"""Comprehensive MinIO S3 Object Storage integration & security tests.

Covers all previously unimplemented MinIO test scenarios across the Capstone matrix:
- PB-PLATFORM-008: Endpoint LAN/loopback SSRF guard (blocks public/traversal hosts).
- PB-PLATFORM-011 / TC-S1-FC06-03 / TC-S3-FC01-04: Settings probe, no secret leakage.
- 3.1.4.1 / 3.4.5.4 / TC-S3-FC07-06: Immutable original upload, metadata, no overwrite,
  fail-closed block on MinIO outage, and separate annotated derivative preserving SHA-256.
- PB-EVIDENCE-004 / TC-S5-FC04-05: Remote MinIO SHA-256 re-hash verification bypassing
  local disk cache (detecting missing or tampered objects) + lot manifest verifier.
- 3.1.5.1 / TC-S1-FC01-07: FastAPI /health & qwen_service /health + Docker Compose layout.
- 3.6.5.4 / 3.6.6.2 / TC-S5-FC07-04 / TC-S6-FC01-04: Coordinated PG + MinIO backup,
  protected bucket guard, isolated restore, and tamper/missing detection.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import formatdate
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.parse
import uuid
import xml.etree.ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from agroscan.models.inspection_models import BoxZone, EvidenceImage  # noqa: E402
from agroscan.services import backup_restore_service as brs  # noqa: E402
from agroscan.services import connection_checker  # noqa: E402
from agroscan.services.app_settings import AppSettings, ConnectionSettings  # noqa: E402
from agroscan.services.database import DbConfig  # noqa: E402
from agroscan.services.evidence_service import (  # noqa: E402
    DEFAULT_CAPTURES_DIR,
    capture_and_save_evidence,
    compute_sha256,
    load_evidence_qimage,
    resolve_evidence_path,
    save_annotated_derivative,
    verify_evidence_integrity,
    verify_evidence_status,
)
from agroscan.services.minio_storage_service import (  # noqa: E402
    MinioConfig,
    MinioEvidenceClient,
    MinioImmutableConflictError,
    MinioStorageError,
    resolve_minio_config,
    validate_minio_endpoint,
    validate_object_key,
)
from agroscan.services.postgres_repository import PostgresRepository  # noqa: E402
from agroscan.services.storage_service import StorageService  # noqa: E402
from agroscan.ui.pages.settings_page import ConnectionSettingsForm  # noqa: E402
from server import health_api, qwen_service  # noqa: E402

_APP = QApplication.instance() or QApplication([])

_SAMPLE_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAGAAAABACAIAAABqVuVZAAAAxElEQVR4nO3boQ0CQRBA0T2Cpjgk"
    "igqw1IClAhSSus6REAqggrufEHDv2dkxP2N3er7nwbLNygyBmgsKAgWBgkBBoCBQECgIFAQK26XB"
    "+X4av3Y5XL9bfD2O4w92+1u+cUFBoCBQECgIFAQKAgWBgkBBoCBQECgIFAQKAgWBgkBBoCBQECgI"
    "FAQKAgWBgkBBoCBQECgIFAQKAgWBwuQzyzoXFAQKAgWBgkBBoCBQECgIFAQKAgWBgkBBoCBQECgI"
    "FAQa6z6ofwwXSzGmLQAAAABJRU5ErkJggg=="
)


class _MockMinioStore:
    """In-memory S3 bucket/object store with fault injection for loopback testing."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.buckets: dict[str, dict[str, Any]] = {}
        self.outage: bool = False
        self.fail_put: bool = False
        self._version_seq = 0

    def ensure_bucket(self, bucket: str) -> None:
        with self.lock:
            self.buckets.setdefault(bucket, {"versioning": False, "objects": {}})

    def put(self, bucket: str, key: str, data: bytes, headers: dict[str, str]) -> tuple[str, str]:
        with self.lock:
            b = self.buckets.get(bucket)
            if b is None:
                raise KeyError("NoSuchBucket")
            self._version_seq += 1
            ver = f"v{self._version_seq}"
            etag = hashlib.md5(data).hexdigest()  # noqa: S324 — S3 ETag format
            meta = {
                k.lower(): v
                for k, v in headers.items()
                if k.lower().startswith("x-amz-meta-")
            }
            b["objects"][key] = {
                "data": data,
                "etag": etag,
                "version_id": ver,
                "content_type": headers.get("Content-Type", "application/octet-stream"),
                "meta": meta,
                "last_modified": datetime.now(timezone.utc),
            }
            return etag, ver

    def tamper_object(self, bucket: str, key: str, new_data: bytes) -> None:
        with self.lock:
            obj = self.buckets[bucket]["objects"][key]
            obj["data"] = new_data
            obj["etag"] = hashlib.md5(new_data).hexdigest()  # noqa: S324

    def delete_object(self, bucket: str, key: str) -> None:
        with self.lock:
            self.buckets[bucket]["objects"].pop(key, None)


def _make_mock_s3_handler(store: _MockMinioStore):
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send(self, code: int, body: bytes = b"", *, content_type: str = "application/xml", headers: Optional[dict[str, str]] = None) -> None:
            self.send_response(code)
            hdrs = dict(headers or {})
            self.send_header("Content-Type", content_type)
            if not any(k.lower() == "content-length" for k in hdrs):
                self.send_header("Content-Length", str(len(body)))
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)

        def _send_s3_error(self, code: int, err_code: str, message: str) -> None:
            xml = (
                f'<?xml version="1.0" encoding="UTF-8"?>'
                f"<Error><Code>{err_code}</Code><Message>{message}</Message></Error>"
            ).encode("utf-8")
            self._send(code, xml)

        def _parse_bucket_key(self) -> tuple[str, str]:
            parsed = urllib.parse.urlparse(self.path)
            parts = parsed.path.lstrip("/").split("/", 1)
            bucket = urllib.parse.unquote(parts[0]) if parts and parts[0] else ""
            key = urllib.parse.unquote(parts[1]) if len(parts) > 1 else ""
            return bucket, key

        def do_HEAD(self) -> None:  # noqa: N802
            if store.outage:
                self._send(503, b"")
                return
            bucket, key = self._parse_bucket_key()
            with store.lock:
                b = store.buckets.get(bucket)
                if b is None:
                    self._send(404, b"")
                    return
                if not key:
                    self._send(200, b"")
                    return
                obj = b["objects"].get(key)
                if obj is None:
                    self._send(404, b"")
                    return
                hdrs = {
                    "Content-Length": str(len(obj["data"])),
                    "ETag": f'"{obj["etag"]}"',
                    "Last-Modified": formatdate(obj["last_modified"].timestamp(), usegmt=True),
                    "x-amz-version-id": obj["version_id"],
                }
                hdrs.update(obj["meta"])
                self._send(200, b"", content_type=obj["content_type"], headers=hdrs)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/minio/health/live":
                if store.outage:
                    self._send(503, b"unavailable", content_type="text/plain")
                else:
                    self._send(200, b"OK", content_type="text/plain")
                return

            if store.outage:
                self._send_s3_error(503, "ServiceUnavailable", "Simulated MinIO outage")
                return

            bucket, key = self._parse_bucket_key()
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            with store.lock:
                b = store.buckets.get(bucket)
                if b is None:
                    self._send_s3_error(404, "NoSuchBucket", f"Bucket {bucket} not found")
                    return

                if not key:
                    if "location" in qs:
                        loc_xml = (
                            '<?xml version="1.0" encoding="UTF-8"?>'
                            '<LocationConstraint xmlns="http://s3.amazonaws.com/doc/2006-03-01/">us-east-1</LocationConstraint>'
                        ).encode("utf-8")
                        self._send(200, loc_xml)
                        return

                    prefix = qs.get("prefix", [""])[0]
                    max_keys = int(qs.get("max-keys", ["1000"])[0])
                    keys = sorted(k for k in b["objects"] if k.startswith(prefix))[:max_keys]
                    root = ET.Element("ListBucketResult", xmlns="http://s3.amazonaws.com/doc/2006-03-01/")
                    ET.SubElement(root, "Name").text = bucket
                    ET.SubElement(root, "Prefix").text = prefix
                    ET.SubElement(root, "KeyCount").text = str(len(keys))
                    ET.SubElement(root, "MaxKeys").text = str(max_keys)
                    ET.SubElement(root, "IsTruncated").text = "false"
                    for k in keys:
                        obj = b["objects"][k]
                        c = ET.SubElement(root, "Contents")
                        ET.SubElement(c, "Key").text = k
                        ET.SubElement(c, "LastModified").text = obj["last_modified"].strftime("%Y-%m-%dT%H:%M:%S.000Z")
                        ET.SubElement(c, "ETag").text = f'"{obj["etag"]}"'
                        ET.SubElement(c, "Size").text = str(len(obj["data"]))
                    self._send(200, ET.tostring(root, encoding="utf-8", xml_declaration=True))
                    return

                obj = b["objects"].get(key)
                if obj is None:
                    self._send_s3_error(404, "NoSuchKey", f"Key {key} not found")
                    return
                hdrs = {
                    "Content-Length": str(len(obj["data"])),
                    "ETag": f'"{obj["etag"]}"',
                    "Last-Modified": formatdate(obj["last_modified"].timestamp(), usegmt=True),
                    "x-amz-version-id": obj["version_id"],
                }
                hdrs.update(obj["meta"])
                self._send(200, obj["data"], content_type=obj["content_type"], headers=hdrs)

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            if store.outage or store.fail_put:
                self._send_s3_error(503, "ServiceUnavailable", "Simulated MinIO write failure")
                return
            bucket, key = self._parse_bucket_key()
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            if not key:
                store.ensure_bucket(bucket)
                if "versioning" in qs:
                    with store.lock:
                        store.buckets[bucket]["versioning"] = True
                self._send(200, b"")
                return
            try:
                etag, ver = store.put(bucket, key, body, dict(self.headers.items()))
                self._send(
                    200,
                    b"",
                    headers={"ETag": f'"{etag}"', "x-amz-version-id": ver},
                )
            except KeyError:
                self._send_s3_error(404, "NoSuchBucket", f"Bucket {bucket} not found")

    return _Handler


@contextmanager
def _running_mock_minio(bucket: str = "agroscan-evidence"):
    store = _MockMinioStore()
    store.ensure_bucket(bucket)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_mock_s3_handler(store))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield store, f"127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


class TestMinioStorageIntegration(unittest.TestCase):
    """End-to-end tests for MinIO S3 client, evidence immutability, health, UI, and backup."""

    def test_endpoint_validation_blocks_public_hosts_and_traversal(self) -> None:
        self.assertEqual(validate_minio_endpoint("127.0.0.1:9000"), "127.0.0.1:9000")
        self.assertEqual(validate_minio_endpoint("http://192.168.1.10:9000"), "192.168.1.10:9000")
        self.assertEqual(validate_minio_endpoint("minio:9000"), "minio:9000")

        for bad in (
            "",
            "s3.amazonaws.com:443",
            "https://evil.example.com:9000",
            "http://user:pass@127.0.0.1:9000",
            "127.0.0.1:9000/extra/path",
            "ftp://127.0.0.1:9000",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_minio_endpoint(bad)

        for bad_key in ("", "/abs/path.png", r"a\b.png", "a/../b.png", "C:drive.png"):
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(ValueError):
                    validate_object_key(bad_key)

    def test_minio_credentials_never_leaked_in_ini_or_repr(self) -> None:
        secret = "SuperSecretMinioKey_DoNotLeak!"
        cfg = MinioConfig(
            endpoint="127.0.0.1:9000",
            bucket="agroscan-evidence",
            access_key="agroscan_minio",
            secret_key=secret,
        )
        self.assertNotIn(secret, repr(cfg))
        self.assertNotIn(secret, cfg.safe_label())

        with tempfile.TemporaryDirectory() as tmp:
            ini_path = Path(tmp) / "AgroScan.ini"
            app_settings = AppSettings(QSettings(str(ini_path), QSettings.Format.IniFormat))
            app_settings.save(
                ConnectionSettings(
                    storage_backend="minio",
                    minio_endpoint="192.168.1.25:9000",
                    minio_bucket="agroscan-evidence",
                    minio_secure=False,
                )
            )
            loaded = app_settings.load()
            self.assertEqual(loaded.storage_backend, "minio")
            self.assertFalse(loaded.minio_secure)
            ini_text = ini_path.read_text(encoding="utf-8", errors="ignore")
            self.assertNotIn("secret", ini_text.lower())
            self.assertNotIn(secret, ini_text)

            with patch.dict(
                os.environ,
                {
                    "AGROSCAN_MINIO_ACCESS_KEY": "agroscan_minio",
                    "AGROSCAN_MINIO_SECRET_KEY": secret,
                },
                clear=False,
            ):
                resolved = resolve_minio_config(app_settings)
                self.assertEqual(resolved.endpoint, "192.168.1.25:9000")
                self.assertEqual(resolved.secret_key, secret)

    def test_minio_probe_success_and_outage(self) -> None:
        with _running_mock_minio("agroscan-evidence") as (store, endpoint):
            env = {
                "AGROSCAN_STORAGE_BACKEND": "minio",
                "AGROSCAN_MINIO_ENDPOINT": endpoint,
                "AGROSCAN_MINIO_BUCKET": "agroscan-evidence",
                "AGROSCAN_MINIO_ACCESS_KEY": "minioadmin",
                "AGROSCAN_MINIO_SECRET_KEY": "minioadmin123",
                "AGROSCAN_MINIO_SECURE": "false",
            }
            with patch.dict(os.environ, env, clear=False):
                res_ok = connection_checker.check_minio(endpoint, "agroscan-evidence")
                self.assertTrue(res_ok.ok, res_ok.message)
                self.assertIn("agroscan-evidence", res_ok.message)

                res_missing_bucket = connection_checker.check_minio(endpoint, "nonexistent-bucket-99")
                self.assertFalse(res_missing_bucket.ok)
                self.assertIn("does not exist", res_missing_bucket.message)

                store.outage = True
                res_down = connection_checker.check_minio(endpoint, "agroscan-evidence")
                self.assertFalse(res_down.ok)

    def test_immutable_original_upload_metadata_and_no_overwrite(self) -> None:
        with _running_mock_minio("agroscan-evidence") as (store, endpoint):
            cfg = MinioConfig(
                endpoint=endpoint,
                bucket="agroscan-evidence",
                access_key="minioadmin",
                secret_key="minioadmin123",
            )
            client = MinioEvidenceClient(cfg)
            digest = compute_sha256(_SAMPLE_PNG_BYTES)
            put_res = client.put_immutable_bytes(
                "originals/operational/2026-12-12/INS-01/b01_ev01.png",
                _SAMPLE_PNG_BYTES,
                sha256=digest,
                metadata={"session-id": "INS-01", "usage-context": "operational"},
            )
            self.assertEqual(put_res.sha256, digest)
            self.assertEqual(put_res.size_bytes, len(_SAMPLE_PNG_BYTES))
            stored_obj = store.buckets["agroscan-evidence"]["objects"]["originals/operational/2026-12-12/INS-01/b01_ev01.png"]
            self.assertEqual(stored_obj["meta"].get("x-amz-meta-sha256"), digest)
            self.assertEqual(stored_obj["meta"].get("x-amz-meta-session-id"), "INS-01")

            with self.assertRaises(MinioImmutableConflictError):
                client.put_immutable_bytes(
                    "originals/operational/2026-12-12/INS-01/b01_ev01.png",
                    _SAMPLE_PNG_BYTES,
                    sha256=digest,
                )

    def test_minio_outage_blocks_capture_fail_closed_and_preserves_derivative(self) -> None:
        with _running_mock_minio("agroscan-evidence") as (store, endpoint):
            env = {
                "AGROSCAN_STORAGE_BACKEND": "minio",
                "AGROSCAN_MINIO_ENDPOINT": endpoint,
                "AGROSCAN_MINIO_BUCKET": "agroscan-evidence",
                "AGROSCAN_MINIO_ACCESS_KEY": "minioadmin",
                "AGROSCAN_MINIO_SECRET_KEY": "minioadmin123",
                "AGROSCAN_MINIO_SECURE": "false",
            }
            settings = ConnectionSettings(
                storage_backend="minio",
                minio_endpoint=endpoint,
                minio_bucket="agroscan-evidence",
                minio_secure=False,
            )
            with patch.dict(os.environ, env, clear=False):
                # 1. Fail-closed on MinIO outage (TC-S3-FC07-06)
                store.outage = True
                with self.assertRaises(MinioStorageError):
                    capture_and_save_evidence(
                        _SAMPLE_PNG_BYTES,
                        "INS-20261212-FAIL",
                        sequence=1,
                        settings=settings,
                    )

                # 2. Recover MinIO -> capture original + save separate annotated derivative
                store.outage = False
                item = capture_and_save_evidence(
                    _SAMPLE_PNG_BYTES,
                    "INS-20261212-0009",
                    sequence=1,
                    settings=settings,
                    zone=BoxZone.TOP,
                    batch_no=1,
                    is_count_image=True,
                    usage_context="operational",
                    source_kind="camera",
                    model_version="apple_yolo11s.onnx",
                )
                self.assertEqual(item.storage_backend, "minio")
                self.assertTrue(item.relative_path.startswith("originals/operational/"))
                self.assertEqual(item.sha256, compute_sha256(_SAMPLE_PNG_BYTES))

                annot_img = QImage(32, 32, QImage.Format.Format_RGB32)
                annot_img.fill(QColor(220, 38, 38))
                annot_key = save_annotated_derivative(annot_img, item, settings=settings)
                self.assertTrue(annot_key.startswith("annotated/operational/"))
                self.assertEqual(item.annotated_key, annot_key)
                # Original key and SHA-256 remain completely unchanged
                self.assertTrue(item.relative_path.startswith("originals/operational/"))
                self.assertEqual(item.sha256, compute_sha256(_SAMPLE_PNG_BYTES))

                # 3. Verify remote cache-bypassing integrity check (TC-S5-FC04-05)
                self.assertEqual(verify_evidence_status(item, settings=settings), "matching")
                self.assertTrue(verify_evidence_integrity(item, settings=settings))

                # Delete local cache to verify S3 download-through works for UI & PDF
                cache_path = DEFAULT_CAPTURES_DIR / ".minio_cache" / Path(item.relative_path)
                if cache_path.exists():
                    cache_path.unlink()
                resolved = resolve_evidence_path(item, settings=settings)
                self.assertIsNotNone(resolved)
                self.assertIsNotNone(load_evidence_qimage(item, settings=settings))
                self.assertIsNotNone(load_evidence_qimage(item, settings=settings, use_annotated=True))

                # Corrupt 1 byte directly on MinIO while local cache still holds clean copy!
                store.tamper_object("agroscan-evidence", item.relative_path, _SAMPLE_PNG_BYTES[:-1] + b"\x00")
                self.assertEqual(verify_evidence_status(item, settings=settings), "mismatch")
                self.assertFalse(verify_evidence_integrity(item, settings=settings))

                # Delete object on MinIO -> must report missing
                store.delete_object("agroscan-evidence", item.relative_path)
                self.assertEqual(verify_evidence_status(item, settings=settings), "missing")

    def test_fastapi_health_endpoint_and_qwen_bridge_health(self) -> None:
        with _running_mock_minio("agroscan-evidence") as (store, endpoint):
            env = {
                "AGROSCAN_STORAGE_BACKEND": "minio",
                "AGROSCAN_MINIO_ENDPOINT": endpoint,
                "AGROSCAN_MINIO_BUCKET": "agroscan-evidence",
                "AGROSCAN_MINIO_ACCESS_KEY": "minioadmin",
                "AGROSCAN_MINIO_SECRET_KEY": "minioadmin123",
                "AGROSCAN_MINIO_SECURE": "false",
            }
            with patch.dict(os.environ, env, clear=False):
                with patch.object(health_api, "_probe_postgresql", return_value={"status": "ok", "latency_ms": 2}):
                    with patch.object(health_api, "_probe_vlm_bridge", return_value={"status": "ok", "latency_ms": 3}):
                        resp = health_api.health()
                        self.assertEqual(resp.status_code, 200)
                        body = json.loads(resp.body.decode("utf-8"))
                        self.assertEqual(body["status"], "ok")
                        self.assertEqual(body["services"]["minio"]["status"], "ok")
                        self.assertNotIn("minioadmin123", resp.body.decode("utf-8"))

                        store.outage = True
                        resp_down = health_api.health()
                        self.assertEqual(resp_down.status_code, 503)
                        self.assertEqual(json.loads(resp_down.body.decode("utf-8"))["status"], "degraded")

                store.outage = False
                srv = qwen_service.create_server("127.0.0.1", 0)
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    import urllib.request

                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    with opener.open(f"http://127.0.0.1:{srv.server_address[1]}/health", timeout=3) as r:
                        q_body = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(q_body["status"], "ok")
                    self.assertEqual(q_body["storage_backend"], "minio")
                    self.assertEqual(q_body["minio"]["status"], "ok")
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_docker_compose_and_init_scripts_structure_valid(self) -> None:
        compose_path = ROOT_DIR / "docker-compose.yml"
        self.assertTrue(compose_path.is_file())
        compose_txt = compose_path.read_text(encoding="utf-8")
        for needle in ("postgres:", "minio:", "minio-init:", "health-api:", "agroscan-evidence", "/minio_init.sh"):
            self.assertIn(needle, compose_txt)
        self.assertTrue((ROOT_DIR / "Dockerfile.health").is_file())
        self.assertTrue((ROOT_DIR / "scripts" / "minio_init.sh").is_file())
        self.assertTrue((ROOT_DIR / "scripts" / "run_minio_local.ps1").is_file())

    def test_coordinated_pg_and_minio_backup_isolated_restore_and_tamper_detection(self) -> None:
        with _running_mock_minio("agroscan-evidence") as (store, endpoint):
            src_cfg = MinioConfig(
                endpoint=endpoint,
                bucket="agroscan-evidence",
                access_key="minioadmin",
                secret_key="minioadmin123",
            )
            dst_cfg = MinioConfig(
                endpoint=endpoint,
                bucket="agroscan-restore-verify-20261212",
                access_key="minioadmin",
                secret_key="minioadmin123",
            )
            obj_key = "originals/operational/2026-12-12/INS-100/b01_ev01.png"
            sha = compute_sha256(_SAMPLE_PNG_BYTES)
            MinioEvidenceClient(src_cfg).put_immutable_bytes(obj_key, _SAMPLE_PNG_BYTES, sha256=sha)

            class _FakeCursor:
                def __init__(self, mode: str) -> None:
                    self._mode = mode
                    self._last = ""

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def execute(self, query, params=None) -> None:
                    self._last = str(query)

                def fetchone(self):
                    if "pg_export_snapshot" in self._last:
                        return ("00000001-1", )
                    if "pg_roles" in self._last:
                        return None
                    if "SELECT count(*)" in self._last:
                        return (1 if "inspection_images" in self._last and "NOT" not in self._last else 0,)
                    return (0,)

                def fetchall(self):
                    if "FROM agroscan.inspection_images" in self._last and "sha256" in self._last:
                        if "annotated_key" in self._last:
                            return [(obj_key, sha, None)]
                        return [(obj_key, sha)]
                    if "FROM agroscan.lot_decisions" in self._last:
                        return []
                    return []

            class _FakeConn:
                def __init__(self, mode: str = "src") -> None:
                    self._mode = mode
                    self.autocommit = False

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def cursor(self):
                    return _FakeCursor(self._mode)

                def rollback(self) -> None:
                    pass

                def close(self) -> None:
                    pass

            def _fake_pg_cmd(args, password, *, timeout_s=180):
                # Write dummy db.dump when pg_dump runs
                if "-f" in args:
                    idx = args.index("-f")
                    Path(args[idx + 1]).write_bytes(b"PGDMP-MOCK-12345")
                return None

            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                backup_dir = tmp_path / "bundle"
                restore_disk = tmp_path / "restored_disk"
                src_db = DbConfig("127.0.0.1", 5432, "agroscan_src_sim", "agro_user", "")
                dst_db = DbConfig("127.0.0.1", 5432, "agroscan_restore_sim", "agro_user", "")

                with (
                    patch.object(brs, "_open_readonly_or_admin_connection", side_effect=lambda *a, **kw: _FakeConn("src")),
                    patch.object(brs, "get_connection", side_effect=lambda *a, **kw: _FakeConn("dst")),
                    patch.object(brs, "resolve_pg_tool", return_value="pg_tool"),
                    patch.object(brs, "_run_pg_command", side_effect=_fake_pg_cmd),
                    patch.object(brs, "_count_core_tables", return_value={t: (1 if t == "inspection_images" else 0) for t in brs.CORE_TABLES}),
                ):
                    manifest = brs.create_venue_backup(
                        src_db,
                        tmp_path / "unused_local",
                        backup_dir,
                        admin_db_config=src_db,
                        minio_config=src_cfg,
                    )
                    self.assertEqual(manifest.storage_backend, "minio")
                    self.assertEqual(manifest.source_minio_bucket, "agroscan-evidence")
                    self.assertEqual(len(manifest.images), 1)
                    self.assertEqual(manifest.images[0]["sha256"], sha)

                    # Hard guard: refusing restore into protected/source MinIO bucket
                    with self.assertRaises(ValueError):
                        brs.restore_to_isolated_target(
                            backup_dir,
                            dst_db,
                            restore_disk,
                            source_db_config=src_db,
                            admin_db_config=dst_db,
                            target_minio_config=src_cfg,
                        )

                    report = brs.restore_to_isolated_target(
                        backup_dir,
                        dst_db,
                        restore_disk,
                        source_db_config=src_db,
                        admin_db_config=dst_db,
                        target_minio_config=dst_cfg,
                    )
                    self.assertEqual(report.storage_backend, "minio")
                    self.assertEqual(report.target_minio_bucket, "agroscan-restore-verify-20261212")

                    ver_ok = brs.verify_restored_environment(
                        backup_dir,
                        dst_db,
                        restore_disk,
                        admin_db_config=dst_db,
                        target_minio_config=dst_cfg,
                    )
                    self.assertTrue(ver_ok.passed, f"Expected verification pass: {ver_ok}")

                    # Tamper 1 byte in target MinIO bucket -> verification must fail!
                    store.tamper_object(dst_cfg.bucket, obj_key, _SAMPLE_PNG_BYTES[:-1] + b"\xff")
                    ver_tampered = brs.verify_restored_environment(
                        backup_dir,
                        dst_db,
                        restore_disk,
                        admin_db_config=dst_db,
                        target_minio_config=dst_cfg,
                    )
                    self.assertFalse(ver_tampered.passed)
                    self.assertIn(obj_key, ver_tampered.corrupted_objects)

                    # Delete object in target MinIO bucket -> verification must report missing!
                    store.delete_object(dst_cfg.bucket, obj_key)
                    ver_missing = brs.verify_restored_environment(
                        backup_dir,
                        dst_db,
                        restore_disk,
                        admin_db_config=dst_db,
                        target_minio_config=dst_cfg,
                    )
                    self.assertFalse(ver_missing.passed)
                    self.assertIn(obj_key, ver_missing.missing_objects)

    def test_settings_page_minio_ui_toggle_and_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ini_path = Path(tmp) / "AgroScan.ini"
            app_settings = AppSettings(QSettings(str(ini_path), QSettings.Format.IniFormat))
            form = ConnectionSettingsForm(app_settings, advanced_expanded=True)
            try:
                idx_minio = form.storage_backend_combo.findData("minio")
                self.assertGreaterEqual(idx_minio, 0)
                form.storage_backend_combo.setCurrentIndex(idx_minio)
                _APP.processEvents()
                self.assertFalse(form.minio_endpoint.isHidden())
                self.assertTrue(form.smb_path_row_widget.isHidden())

                form.minio_endpoint.setText("192.168.1.50:9000")
                form.minio_bucket.setText("agroscan-evidence")
                form.minio_secure.setChecked(True)
                form._on_save()

                reloaded = app_settings.load()
                self.assertEqual(reloaded.storage_backend, "minio")
                self.assertEqual(reloaded.minio_endpoint, "192.168.1.50:9000")
                self.assertTrue(reloaded.minio_secure)
            finally:
                form.deleteLater()

    def test_verify_lot_decision_evidence_reports_matching_and_mismatch(self) -> None:
        with _running_mock_minio("agroscan-evidence") as (store, endpoint):
            settings = ConnectionSettings(
                storage_backend="minio",
                minio_endpoint=endpoint,
                minio_bucket="agroscan-evidence",
            )
            env = {
                "AGROSCAN_STORAGE_BACKEND": "minio",
                "AGROSCAN_MINIO_ENDPOINT": endpoint,
                "AGROSCAN_MINIO_BUCKET": "agroscan-evidence",
                "AGROSCAN_MINIO_ACCESS_KEY": "minioadmin",
                "AGROSCAN_MINIO_SECRET_KEY": "minioadmin123",
            }
            with patch.dict(os.environ, env, clear=False):
                ev = capture_and_save_evidence(
                    _SAMPLE_PNG_BYTES, "INS-DEC-1", sequence=1, settings=settings
                )
                manifest_payload = json.dumps({
                    "schema_version": 1,
                    "lot_id": 10,
                    "slots": [{
                        "slot": 1,
                        "attempt_id": 100,
                        "originals": [{
                            "image_id": 1,
                            "object_key": ev.relative_path,
                            "sha256": ev.sha256,
                        }],
                    }],
                }).encode("utf-8")

                class _FakeCur:
                    def __enter__(self): return self
                    def __exit__(self, *a): return False
                    def execute(self, *a, **kw): pass
                    def fetchone(self): return (1, manifest_payload)

                class _FakeConn:
                    def __enter__(self): return self
                    def __exit__(self, *a): return False
                    def cursor(self): return _FakeCur()

                repo = PostgresRepository(DbConfig("127.0.0.1", 5432, "agroscan_dev", "agro_user", ""))
                with patch.object(repo, "_connection", return_value=_FakeConn()):
                    res_ok = repo.verify_lot_decision_evidence(10, settings=settings)
                    self.assertTrue(res_ok["passed"])
                    self.assertEqual(res_ok["matching"], 1)

                    store.tamper_object("agroscan-evidence", ev.relative_path, b"corrupted")
                    res_bad = repo.verify_lot_decision_evidence(10, settings=settings)
                    self.assertFalse(res_bad["passed"])
                    self.assertEqual(res_bad["mismatch"], 1)

    def test_evidence_viewer_annotated_toggle_and_unreachable_state(self) -> None:
        """3.4.5.4 / 3.4.5.6: EvidenceViewerDialog toggles Original/Annotated and reports unreachable."""
        from agroscan.services import evidence_service
        from agroscan.ui.components.evidence_viewer_dialog import EvidenceViewerDialog

        with _running_mock_minio("agroscan-evidence") as (store, endpoint):
            env = {
                "AGROSCAN_STORAGE_BACKEND": "minio",
                "AGROSCAN_MINIO_ENDPOINT": endpoint,
                "AGROSCAN_MINIO_BUCKET": "agroscan-evidence",
                "AGROSCAN_MINIO_ACCESS_KEY": "minioadmin",
                "AGROSCAN_MINIO_SECRET_KEY": "minioadmin123",
                "AGROSCAN_MINIO_SECURE": "false",
            }
            with tempfile.TemporaryDirectory() as tmp:
                cache_dir = Path(tmp) / "captures_viewer"
                with (
                    patch.dict(os.environ, env, clear=False),
                    patch.object(evidence_service, "DEFAULT_CAPTURES_DIR", cache_dir),
                    patch.object(evidence_service, "MINIO_CACHE_DIR", cache_dir / ".minio_cache"),
                ):
                    orig = evidence_service.capture_and_save_evidence(
                        _SAMPLE_PNG_BYTES, "INS-VIEW-1", usage_context="operational"
                    )
                    evidence_service.save_annotated_derivative(_SAMPLE_PNG_BYTES, orig)
                    dlg = EvidenceViewerDialog(orig)
                    try:
                        self.assertEqual(dlg.integrity_state, "verified")
                        self.assertIsNotNone(dlg.btn_toggle_view)
                        dlg._toggle_annotated_view()
                        self.assertTrue(dlg._showing_annotated)
                    finally:
                        dlg.deleteLater()

                    store.outage = True
                    self.assertEqual(EvidenceViewerDialog._compute_integrity(orig), "unreachable")

    def test_venue_backup_restore_cli_minio_flags(self) -> None:
        """3.6.5.4: CLI parser accepts --storage-backend minio and --target-minio-bucket without secrets."""
        from scripts import venue_backup_restore as vbr

        parser = vbr._build_parser()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            parsed = parser.parse_args([
                "restore",
                "--backup-dir", str(tmp_dir / "bk"),
                "--target-db", "agroscan_restore_test",
                "--target-storage-root", str(tmp_dir / "rst"),
                "--storage-backend", "minio",
                "--minio-endpoint", "192.168.1.10:9000",
                "--minio-bucket", "agroscan-evidence",
                "--target-minio-bucket", "agroscan-restore-test",
            ])
            self.assertEqual(parsed.storage_backend, "minio")
            self.assertEqual(parsed.target_minio_bucket, "agroscan-restore-test")
            # Secret key is never exposed as a CLI flag
            self.assertFalse(any("secret" in opt for action in parser._actions for opt in action.option_strings))


@unittest.skipUnless(
    os.environ.get("AGROSCAN_LIVE_MINIO") == "1",
    "Set AGROSCAN_LIVE_MINIO=1 with a running MinIO server to run live S3 checks",
)
class TestLiveMinioIntegration(unittest.TestCase):
    """Opt-in smoke test against a live MinIO instance configured via env/.env."""

    def test_live_minio_probe_upload_conflict_and_verify(self) -> None:
        client = MinioEvidenceClient(resolve_minio_config())
        client.ensure_bucket_ready(enable_versioning=True)
        ok, _, detail = client.probe()
        self.assertTrue(ok, detail)

        sha = hashlib.sha256(_SAMPLE_PNG_BYTES).hexdigest()
        object_key = f"originals/demo/live_smoke/{uuid.uuid4().hex}_{sha[:8]}.png"
        put_res = client.put_immutable_bytes(
            object_key,
            _SAMPLE_PNG_BYTES,
            sha256=sha,
            content_type="image/png",
            metadata={"usage-context": "demo", "source-kind": "imported_image"},
        )
        self.assertEqual(put_res.sha256, sha)
        with self.assertRaises(MinioImmutableConflictError):
            client.put_immutable_bytes(
                object_key,
                _SAMPLE_PNG_BYTES,
                sha256=sha,
                content_type="image/png",
            )
        self.assertEqual(client.verify_object_sha256(object_key, sha), "matching")
        self.assertEqual(client.verify_object_sha256(f"{object_key}.missing", sha), "missing")


if __name__ == "__main__":
    unittest.main(verbosity=2)
