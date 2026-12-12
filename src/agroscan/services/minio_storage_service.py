"""MinIO S3 Object Storage Service for AgroScan (3.1.4.1, 3.1.5.1, 3.4.5.4, 3.4.5.6).

Zero PySide6 dependency. Handles:
- Localhost / RFC-1918 LAN endpoint validation (PB-PLATFORM-008: no public cloud/SSRF).
- Credential resolution strictly from ``os.environ`` or ``.env`` (never ``AgroScan.ini``).
- Fail-closed immutable object upload with SHA-256 verification and non-overwrite checks.
- Direct remote SHA-256 re-hash verification bypassing any local read cache.
- Bucket bootstrap & versioning CLI (``python -m agroscan.services.minio_storage_service --init-bucket``).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sys
import time
from typing import Any, Literal, Mapping, Optional, Union
from urllib.parse import urlparse

from minio import Minio
from minio.error import S3Error
from minio.versioningconfig import ENABLED, VersioningConfig
import urllib3

from agroscan.services.app_settings import AppSettings, ConnectionSettings
from agroscan.services.database import parse_env_file

REPO_ROOT = Path(__file__).resolve().parents[3]

DEFAULT_MINIO_ENDPOINT = "127.0.0.1:9000"
DEFAULT_MINIO_BUCKET = "agroscan-evidence"
DEFAULT_MINIO_REGION = "us-east-1"

_BUCKET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

EvidenceVerificationStatus = Literal["matching", "missing", "mismatch", "unreachable"]


class MinioStorageError(OSError):
    """Raised when MinIO S3 storage is unreachable, misconfigured, or rejects an operation."""


class MinioImmutableConflictError(MinioStorageError):
    """Raised when attempting to overwrite an already-existing immutable evidence object."""


@dataclass(frozen=True)
class MinioConfig:
    """Validated MinIO S3 client configuration (never exposes ``secret_key`` in repr)."""

    endpoint: str = DEFAULT_MINIO_ENDPOINT
    bucket: str = DEFAULT_MINIO_BUCKET
    access_key: str = ""
    secret_key: str = field(default="", repr=False)
    secure: bool = False
    region: str = DEFAULT_MINIO_REGION
    object_lock: bool = False
    connect_timeout_s: float = 3.0
    read_timeout_s: float = 15.0

    def safe_label(self) -> str:
        scheme = "https" if self.secure else "http"
        return f"{scheme}://{self.endpoint}/{self.bucket}"


@dataclass(frozen=True)
class MinioPutResult:
    """Result returned after an immutable MinIO object upload."""

    bucket: str
    object_key: str
    sha256: str
    size_bytes: int
    etag: str
    version_id: str = ""


@dataclass(frozen=True)
class MinioObjectInfo:
    """Metadata summary for an object listed in a MinIO bucket."""

    object_key: str
    size_bytes: int
    etag: str = ""
    version_id: str = ""
    last_modified: Optional[datetime] = None


def _scrub_secret(text: str, *secrets_to_mask: str) -> str:
    cleaned = str(text)
    for secret in secrets_to_mask:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _coerce_bool(raw: object, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in ("1", "true", "yes", "on"):
            return True
        if val in ("0", "false", "no", "off"):
            return False
    if isinstance(raw, (int, float)):
        return bool(raw)
    return default


def validate_bucket_name(bucket: str) -> str:
    """Validate an S3/MinIO bucket name."""
    cleaned = (bucket or "").strip()
    if not cleaned or not _BUCKET_NAME_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(
            f"Invalid MinIO bucket name {bucket!r}; expected 3-63 lowercase letters, digits, dots, or hyphens."
        )
    return cleaned


def validate_object_key(raw_key: object, *, label: str = "object_key") -> str:
    """Validate and normalize a relative POSIX MinIO object key (anti-traversal)."""
    if not isinstance(raw_key, str):
        raise ValueError(f"{label} must be a string.")
    if not raw_key or not raw_key.strip():
        raise ValueError(f"{label} must not be empty.")
    if "\x00" in raw_key:
        raise ValueError(f"{label} contains null byte.")
    if "\\" in raw_key or ":" in raw_key:
        raise ValueError(f"{label} {raw_key!r} contains disallowed separator or colon.")
    if raw_key.startswith("/"):
        raise ValueError(f"{label} {raw_key!r} must not start with '/'.")
    win_pure = PureWindowsPath(raw_key)
    posix_pure = PurePosixPath(raw_key)
    if win_pure.drive or win_pure.is_absolute() or posix_pure.is_absolute():
        raise ValueError(f"{label} {raw_key!r} must be relative.")
    parts = raw_key.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{label} {raw_key!r} contains empty or traversal segments.")
    return "/".join(parts)


def _is_internal_host(hostname: str) -> bool:
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local
    except ValueError:
        pass
    # Docker Compose service names (single label, e.g. "minio") or mDNS ".local" LAN hosts
    if "." not in host and host.replace("-", "").isalnum():
        return True
    if host.endswith(".local"):
        return True
    return False


def parse_and_validate_minio_endpoint(
    raw_endpoint: str,
    *,
    allow_public: Optional[bool] = None,
) -> tuple[str, Optional[bool]]:
    """Validate MinIO endpoint for localhost/internal LAN use and return ``(host[:port], secure_hint)``.

    Rejects URL paths, query strings, embedded credentials, and non-LAN public hosts
    unless ``allow_public=True`` or ``AGROSCAN_ALLOW_PUBLIC_MINIO=1``.
    """
    cleaned = (raw_endpoint or "").strip()
    if not cleaned:
        raise ValueError("MinIO endpoint must not be empty.")

    secure_hint: Optional[bool] = None
    if "://" in cleaned:
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"Unsupported MinIO URL scheme: {parsed.scheme!r}")
        secure_hint = parsed.scheme == "https"
    else:
        parsed = urlparse(f"http://{cleaned}")

    if parsed.username is not None or parsed.password is not None or "@" in cleaned:
        raise ValueError("MinIO endpoint must not embed credentials.")
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        raise ValueError(f"MinIO endpoint {raw_endpoint!r} must only contain host and port.")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"Invalid MinIO endpoint host: {raw_endpoint!r}")

    effective_allow_public = (
        allow_public
        if allow_public is not None
        else _coerce_bool(os.environ.get("AGROSCAN_ALLOW_PUBLIC_MINIO", ""), False)
    )
    if not effective_allow_public and not _is_internal_host(hostname):
        raise ValueError(
            f"Refusing non-LAN MinIO endpoint {hostname!r} (only localhost/RFC-1918/Docker LAN hosts are allowed)."
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid MinIO port in {raw_endpoint!r}: {exc}") from exc

    host_part = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{host_part}:{port}" if port is not None else host_part
    return netloc, secure_hint


def validate_minio_endpoint(endpoint: str, *, allow_public: Optional[bool] = None) -> str:
    """Validate MinIO endpoint and return normalized ``host[:port]``."""
    netloc, _ = parse_and_validate_minio_endpoint(endpoint, allow_public=allow_public)
    return netloc


def _read_dotenv_map(env_path: Optional[Union[Path, str]] = None) -> dict[str, str]:
    target = Path(env_path) if env_path is not None else (REPO_ROOT / ".env")
    return parse_env_file(target)


def has_minio_credentials(env_path: Optional[Union[Path, str]] = None) -> tuple[bool, bool]:
    """Return ``(has_access_key, has_secret_key)`` from env or ``.env`` without exposing values."""
    file_env = _read_dotenv_map(env_path)
    access = (
        os.environ.get("AGROSCAN_MINIO_ACCESS_KEY", "").strip()
        or file_env.get("AGROSCAN_MINIO_ACCESS_KEY", "").strip()
        or os.environ.get("MINIO_ROOT_USER", "").strip()
        or file_env.get("MINIO_ROOT_USER", "").strip()
    )
    secret = (
        os.environ.get("AGROSCAN_MINIO_SECRET_KEY", "").strip()
        or file_env.get("AGROSCAN_MINIO_SECRET_KEY", "").strip()
        or os.environ.get("MINIO_ROOT_PASSWORD", "").strip()
        or file_env.get("MINIO_ROOT_PASSWORD", "").strip()
    )
    return bool(access), bool(secret)


def resolve_minio_config(
    settings: Optional[Union[AppSettings, ConnectionSettings, MinioConfig]] = None,
    env_path: Optional[Union[Path, str]] = None,
) -> MinioConfig:
    """Resolve MinIO configuration: ``os.environ`` > ``.env`` > ``ConnectionSettings`` > defaults.

    Access and secret keys are NEVER read from ``AgroScan.ini`` / ``ConnectionSettings``.
    """
    if isinstance(settings, MinioConfig):
        validate_minio_endpoint(settings.endpoint)
        validate_bucket_name(settings.bucket)
        return settings

    conn_cfg: Optional[ConnectionSettings] = None
    if isinstance(settings, AppSettings):
        conn_cfg = settings.load()
    elif isinstance(settings, ConnectionSettings):
        conn_cfg = settings

    file_env = _read_dotenv_map(env_path)

    def _pick(key: str, *fallbacks: str) -> str:
        env_val = os.environ.get(key, "").strip()
        if env_val:
            return env_val
        file_val = file_env.get(key, "").strip()
        if file_val:
            return file_val
        for fb in fallbacks:
            if fb and fb.strip():
                return fb.strip()
        return ""

    raw_endpoint = _pick(
        "AGROSCAN_MINIO_ENDPOINT",
        conn_cfg.minio_endpoint if conn_cfg else "",
        DEFAULT_MINIO_ENDPOINT,
    )
    endpoint, secure_hint = parse_and_validate_minio_endpoint(raw_endpoint)

    raw_bucket = _pick(
        "AGROSCAN_MINIO_BUCKET",
        conn_cfg.minio_bucket if conn_cfg else "",
        DEFAULT_MINIO_BUCKET,
    )
    bucket = validate_bucket_name(raw_bucket)

    raw_secure = _pick("AGROSCAN_MINIO_SECURE")
    if raw_secure:
        secure = _coerce_bool(raw_secure, False)
    elif secure_hint is not None:
        secure = secure_hint
    elif conn_cfg is not None:
        secure = bool(conn_cfg.minio_secure)
    else:
        secure = False

    region = _pick(
        "AGROSCAN_MINIO_REGION",
        conn_cfg.minio_region if conn_cfg else "",
        DEFAULT_MINIO_REGION,
    )
    object_lock = _coerce_bool(_pick("AGROSCAN_MINIO_OBJECT_LOCK", "false"), False)

    access_key = _pick("AGROSCAN_MINIO_ACCESS_KEY", _pick("MINIO_ROOT_USER"))
    secret_key = _pick("AGROSCAN_MINIO_SECRET_KEY", _pick("MINIO_ROOT_PASSWORD"))

    return MinioConfig(
        endpoint=endpoint,
        bucket=bucket,
        access_key=access_key,
        secret_key=secret_key,
        secure=secure,
        region=region,
        object_lock=object_lock,
    )


def _sanitize_meta_value(value: object, max_len: int = 240) -> str:
    text = str(value if value is not None else "").strip()
    ascii_safe = text.encode("ascii", errors="replace").decode("ascii")
    ascii_safe = re.sub(r"[\r\n\x00]+", " ", ascii_safe).strip()
    return ascii_safe[:max_len]


def _build_no_proxy_pool(connect_timeout_s: float, read_timeout_s: float) -> urllib3.PoolManager:
    """Create a direct LAN/loopback PoolManager bypassing system HTTP proxies and redirects."""
    retries = urllib3.Retry(
        total=0,
        connect=0,
        read=0,
        redirect=0,
        raise_on_redirect=False,
        raise_on_status=False,
    )
    return urllib3.PoolManager(
        num_pools=4,
        maxsize=8,
        timeout=urllib3.Timeout(connect=connect_timeout_s, read=read_timeout_s),
        retries=retries,
    )


class MinioEvidenceClient:
    """Thread-safe S3 client wrapper around ``minio.Minio`` for AgroScan evidence storage."""

    def __init__(self, config: MinioConfig) -> None:
        validate_minio_endpoint(config.endpoint)
        validate_bucket_name(config.bucket)
        self._config = config
        self._http = _build_no_proxy_pool(config.connect_timeout_s, config.read_timeout_s)
        self._client = Minio(
            config.endpoint,
            access_key=config.access_key or None,
            secret_key=config.secret_key or None,
            secure=config.secure,
            region=config.region or DEFAULT_MINIO_REGION,
            http_client=self._http,
        )

    @property
    def config(self) -> MinioConfig:
        return self._config

    def _wrap_error(self, action: str, exc: Exception) -> MinioStorageError:
        msg = _scrub_secret(str(exc), self._config.secret_key, self._config.access_key)
        return MinioStorageError(f"MinIO {action} failed ({self._config.safe_label()}): {msg}")

    def probe(self, timeout_s: float = 3.0) -> tuple[bool, int, str]:
        """Verify MinIO endpoint reachability, credentials, and bucket accessibility."""
        started = time.perf_counter()
        if not self._config.access_key or not self._config.secret_key:
            return (
                False,
                0,
                "MinIO credentials missing. Set AGROSCAN_MINIO_ACCESS_KEY and AGROSCAN_MINIO_SECRET_KEY in .env.",
            )

        pool = _build_no_proxy_pool(timeout_s, timeout_s)
        scheme = "https" if self._config.secure else "http"
        live_url = f"{scheme}://{self._config.endpoint}/minio/health/live"
        try:
            resp = pool.request("GET", live_url)
            if resp.status >= 500:
                latency = max(1, int((time.perf_counter() - started) * 1000))
                return False, latency, f"MinIO health endpoint returned HTTP {resp.status}."
        except urllib3.exceptions.HTTPError as exc:
            latency = max(1, int((time.perf_counter() - started) * 1000))
            return (
                False,
                latency,
                _scrub_secret(
                    f"Cannot reach MinIO at {self._config.endpoint} — {exc}",
                    self._config.secret_key,
                ),
            )
        finally:
            pool.clear()

        probe_client = Minio(
            self._config.endpoint,
            access_key=self._config.access_key,
            secret_key=self._config.secret_key,
            secure=self._config.secure,
            region=self._config.region or DEFAULT_MINIO_REGION,
            http_client=_build_no_proxy_pool(timeout_s, timeout_s),
        )
        try:
            exists = probe_client.bucket_exists(self._config.bucket)
            if not exists:
                latency = max(1, int((time.perf_counter() - started) * 1000))
                return (
                    False,
                    latency,
                    f"MinIO reachable, but bucket '{self._config.bucket}' does not exist.",
                )
            # Verify ListBucket permission cleanly by consuming at most 1 item.
            it = probe_client.list_objects(self._config.bucket)
            next(iter(it), None)
            latency = max(1, int((time.perf_counter() - started) * 1000))
            return (
                True,
                latency,
                f"MinIO bucket '{self._config.bucket}' at {self._config.endpoint} is reachable ({latency} ms).",
            )
        except Exception as exc:  # noqa: BLE001
            latency = max(1, int((time.perf_counter() - started) * 1000))
            msg = _scrub_secret(str(exc), self._config.secret_key, self._config.access_key)
            return False, latency, f"MinIO check failed ({self._config.safe_label()}) — {msg}"

    def ensure_bucket_ready(self, *, enable_versioning: bool = True) -> None:
        """Create the configured bucket if missing and enable object versioning."""
        if not self._config.access_key or not self._config.secret_key:
            raise MinioStorageError(
                "MinIO credentials missing (AGROSCAN_MINIO_ACCESS_KEY / AGROSCAN_MINIO_SECRET_KEY)."
            )
        try:
            if not self._client.bucket_exists(self._config.bucket):
                self._client.make_bucket(
                    self._config.bucket,
                    location=self._config.region or DEFAULT_MINIO_REGION,
                    object_lock=self._config.object_lock,
                )
            if enable_versioning:
                self._client.set_bucket_versioning(
                    self._config.bucket,
                    VersioningConfig(ENABLED),
                )
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_error("bucket initialization", exc) from exc

    def object_exists(self, object_key: str) -> bool:
        """Return True if ``object_key`` already exists in the configured bucket."""
        clean_key = validate_object_key(object_key)
        try:
            self._client.stat_object(self._config.bucket, clean_key)
            return True
        except S3Error as exc:
            if exc.code in ("NoSuchKey", "NoSuchBucket", "NotFound") or exc.status == 404:
                return False
            raise self._wrap_error(f"stat_object({clean_key})", exc) from exc
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_error(f"stat_object({clean_key})", exc) from exc

    def put_immutable_bytes(
        self,
        object_key: str,
        raw_bytes: bytes,
        *,
        sha256: str,
        content_type: str = "image/png",
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> MinioPutResult:
        """Upload ``raw_bytes`` to ``object_key`` without ever overwriting an existing object."""
        clean_key = validate_object_key(object_key)
        if not isinstance(raw_bytes, (bytes, bytearray, memoryview)) or len(raw_bytes) == 0:
            raise ValueError("raw_bytes must be non-empty bytes.")
        payload = bytes(raw_bytes)
        expected_sha = (sha256 or "").strip().lower()
        if not _HEX64_RE.fullmatch(expected_sha):
            raise ValueError("sha256 must be a 64-char lowercase hex digest.")
        actual_sha = hashlib.sha256(payload).hexdigest()
        if actual_sha != expected_sha:
            raise ValueError(
                f"SHA-256 mismatch before MinIO upload: expected {expected_sha}, got {actual_sha}."
            )

        if self.object_exists(clean_key):
            raise MinioImmutableConflictError(
                f"Refusing to overwrite immutable MinIO object {clean_key!r}."
            )

        safe_meta: dict[str, str] = {"sha256": expected_sha}
        if metadata:
            for k, v in metadata.items():
                clean_k = re.sub(r"[^a-z0-9_-]+", "-", str(k).strip().lower()).strip("-")
                if not clean_k or v is None:
                    continue
                val_str = _sanitize_meta_value(v)
                if val_str:
                    safe_meta[clean_k] = val_str

        try:
            res = self._client.put_object(
                self._config.bucket,
                clean_key,
                io.BytesIO(payload),
                length=len(payload),
                content_type=content_type,
                metadata=safe_meta,
            )
            stat = self._client.stat_object(self._config.bucket, clean_key)
            if stat.size is not None and int(stat.size) != len(payload):
                raise MinioStorageError(
                    f"Uploaded object size mismatch for {clean_key!r}: expected {len(payload)}, got {stat.size}."
                )
            return MinioPutResult(
                bucket=self._config.bucket,
                object_key=clean_key,
                sha256=expected_sha,
                size_bytes=len(payload),
                etag=(getattr(res, "etag", "") or getattr(stat, "etag", "") or "").strip('"'),
                version_id=str(getattr(res, "version_id", "") or getattr(stat, "version_id", "") or ""),
            )
        except MinioStorageError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_error(f"put_object({clean_key})", exc) from exc

    def get_bytes(self, object_key: str) -> bytes:
        """Download full object bytes directly from MinIO."""
        clean_key = validate_object_key(object_key)
        response = None
        try:
            response = self._client.get_object(self._config.bucket, clean_key)
            return response.read()
        except S3Error as exc:
            if exc.code in ("NoSuchKey", "NoSuchBucket", "NotFound") or exc.status == 404:
                raise FileNotFoundError(
                    f"Object {clean_key!r} not found in MinIO bucket {self._config.bucket!r}."
                ) from exc
            raise self._wrap_error(f"get_object({clean_key})", exc) from exc
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_error(f"get_object({clean_key})", exc) from exc
        finally:
            if response is not None:
                try:
                    response.close()
                finally:
                    response.release_conn()

    def verify_object_sha256(
        self, object_key: str, expected_sha256: str
    ) -> EvidenceVerificationStatus:
        """Stream an object from MinIO and compare its SHA-256 against ``expected_sha256``."""
        expected = (expected_sha256 or "").strip().lower()
        if not _HEX64_RE.fullmatch(expected):
            return "mismatch"
        try:
            clean_key = validate_object_key(object_key)
        except ValueError:
            return "mismatch"

        response = None
        try:
            response = self._client.get_object(self._config.bucket, clean_key)
            digest = hashlib.sha256()
            for chunk in response.stream(1 << 20):
                digest.update(chunk)
            return "matching" if digest.hexdigest() == expected else "mismatch"
        except S3Error as exc:
            if exc.code in ("NoSuchKey", "NoSuchBucket", "NotFound") or exc.status == 404:
                return "missing"
            return "unreachable"
        except Exception:  # noqa: BLE001
            return "unreachable"
        finally:
            if response is not None:
                try:
                    response.close()
                finally:
                    response.release_conn()

    def list_objects(self, prefix: str = "") -> list[MinioObjectInfo]:
        """List all objects under ``prefix`` in the configured bucket."""
        try:
            items: list[MinioObjectInfo] = []
            for obj in self._client.list_objects(
                self._config.bucket, prefix=prefix or None, recursive=True
            ):
                if getattr(obj, "is_dir", False):
                    continue
                items.append(
                    MinioObjectInfo(
                        object_key=str(obj.object_name),
                        size_bytes=int(obj.size or 0),
                        etag=str(obj.etag or "").strip('"'),
                        version_id=str(getattr(obj, "version_id", "") or ""),
                        last_modified=getattr(obj, "last_modified", None),
                    )
                )
            return items
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_error("list_objects", exc) from exc

    def download_to_path_verified(
        self,
        object_key: str,
        dst_path: Path,
        expected_sha256: Optional[str] = None,
    ) -> tuple[str, int]:
        """Atomically download ``object_key`` to ``dst_path`` and verify optional SHA-256."""
        raw = self.get_bytes(object_key)
        actual_sha = hashlib.sha256(raw).hexdigest()
        if expected_sha256 is not None and actual_sha != expected_sha256.strip().lower():
            raise MinioStorageError(
                f"MinIO object SHA-256 mismatch for {object_key!r}: expected {expected_sha256}, got {actual_sha}."
            )
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dst_path.with_name(f".{dst_path.name}.{os.getpid()}.tmp")
        try:
            with tmp_path.open("wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, dst_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return actual_sha, len(raw)

    def upload_from_path_verified(
        self,
        src_path: Path,
        object_key: str,
        expected_sha256: str,
        *,
        content_type: str = "application/octet-stream",
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> MinioPutResult:
        """Read ``src_path``, verify ``expected_sha256``, and upload immutably to MinIO."""
        raw = src_path.read_bytes()
        return self.put_immutable_bytes(
            object_key,
            raw,
            sha256=expected_sha256,
            content_type=content_type,
            metadata=metadata,
        )


def _cli_main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agroscan-minio",
        description="AgroScan MinIO S3 bootstrap & connectivity probe CLI.",
    )
    parser.add_argument("--init-bucket", action="store_true", help="Ensure bucket exists and versioning is enabled.")
    parser.add_argument("--probe", action="store_true", help="Probe MinIO reachability and bucket permissions.")
    parser.add_argument("--endpoint", default=None, help="Override MinIO endpoint host:port.")
    parser.add_argument("--bucket", default=None, help="Override MinIO bucket name.")
    args = parser.parse_args(argv)

    try:
        cfg = resolve_minio_config()
        if args.endpoint or args.bucket:
            cfg = MinioConfig(
                endpoint=validate_minio_endpoint(args.endpoint or cfg.endpoint),
                bucket=validate_bucket_name(args.bucket or cfg.bucket),
                access_key=cfg.access_key,
                secret_key=cfg.secret_key,
                secure=cfg.secure,
                region=cfg.region,
                object_lock=cfg.object_lock,
            )
        client = MinioEvidenceClient(cfg)
        if args.init_bucket:
            client.ensure_bucket_ready(enable_versioning=True)
        ok, latency_ms, message = client.probe()
        payload = {
            "status": "ok" if ok else "error",
            "endpoint": cfg.endpoint,
            "bucket": cfg.bucket,
            "secure": cfg.secure,
            "latency_ms": latency_ms,
            "message": message,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0 if ok else 1
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps(
                {"status": "error", "error_type": type(exc).__name__, "message": str(exc)},
                indent=2,
                ensure_ascii=False,
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
