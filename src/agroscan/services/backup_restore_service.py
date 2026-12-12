"""Venue backup, isolated restore, and integrity verification service (BL-06 / 3.6.5.4).

Provides:
- PostgreSQL 18 CLI discovery (bundled ``03_postgres18_local_db/pgsql/bin`` first,
  PATH fallback for Linux) without ever exposing DB passwords in CLI arguments,
  logs, exception strings, or ``__repr__``.
- Atomic venue backup (``pg_dump --format=custom`` + verified ``captures/`` copy +
  ``backup_manifest.json`` with schema ``agroscan.backup.v1``).
- Hard-guarded isolated restore preventing writes to ``agroscan``,
  ``agroscan_dev``, ``postgres``, template databases, source DB/storage, or
  default ``captures/``, plus strict path-traversal and symlink checks.
- End-to-end verification of table counts (11 core tables), physical image
  objects, PostgreSQL ``decision_payload`` alignment, ``audit_logs`` bindings,
  and pure-Python RFC 8017 RSA-PSS (MGF1-SHA256, salt_len=32) signature checks.
- Reusable pure-Python RSA-2048 X.509 v3 ephemeral signer and transactional DB
  decision signing helper for Phase 3.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import secrets
import shutil
import subprocess
import threading
import time
from typing import Any, Iterable, Mapping, Optional, Union

if os.name == "nt":
    import msvcrt
else:
    import fcntl

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import connection as PgConnection

from agroscan.services.database import DbConfig, get_connection, parse_env_file, resolve_db_config
from agroscan.services.evidence_service import DEFAULT_CAPTURES_DIR
from agroscan.services.khang_ai_adapter import resolve_khang_manifest
from agroscan.services.minio_storage_service import (
    MinioConfig,
    MinioEvidenceClient,
    validate_bucket_name,
)
from agroscan.services.minio_storage_service import (
    MinioConfig,
    MinioEvidenceClient,
    MinioStorageError,
    resolve_minio_config,
    validate_bucket_name,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
LAB_ROOT = Path(__file__).resolve().parents[4]
BUNDLED_PG_BIN_DIR = LAB_ROOT / "03_postgres18_local_db" / "pgsql" / "bin"
GRANT_APP_SQL_PATH = REPO_ROOT / "scripts" / "db_v1_2" / "03_grant_app.sql"

BACKUP_MANIFEST_SCHEMA = "agroscan.backup.v1"
BACKUP_MANIFEST_FILENAME = "backup_manifest.json"
DB_DUMP_FILENAME = "db.dump"
CAPTURES_SUBDIR = "captures"

CORE_TABLES: tuple[str, ...] = (
    "users",
    "orders",
    "lots",
    "boxes",
    "sample_selections",
    "inspections",
    "inspection_batches",
    "inspection_images",
    "observed_products",
    "lot_decisions",
    "audit_logs",
)

PROTECTED_DB_NAMES: frozenset[str] = frozenset(
    {"agroscan", "agroscan_dev", "postgres", "template0", "template1"}
)
PROTECTED_MINIO_BUCKETS: frozenset[str] = frozenset(
    {"agroscan-evidence", "agroscan", "production"}
)
PROTECTED_MINIO_BUCKETS: frozenset[str] = frozenset(
    {"agroscan-evidence", "agroscan", "production"}
)

_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_DEMO_SEED_PREFIX = "demo/v12/"

_OID_RSA_ENCRYPTION = bytes.fromhex("2a864886f70d010101")       # 1.2.840.113549.1.1.1
_OID_RSASSA_PSS = bytes.fromhex("2a864886f70d01010a")           # 1.2.840.113549.1.1.10
_OID_SHA256_WITH_RSA = bytes.fromhex("2a864886f70d01010b")      # 1.2.840.113549.1.1.11
_SHA256_DIGEST_INFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")

# Small odd primes for fast prime pre-filtering during RSA keygen.
_SMALL_PRIMES: tuple[int, ...] = tuple(
    cand
    for cand in range(3, 2000, 2)
    if all(cand % d != 0 for d in range(3, int(cand**0.5) + 1, 2))
)


@dataclass(frozen=True)
class BackupManifest:
    """Metadata describing a self-contained AgroScan venue backup bundle."""

    schema_version: str = BACKUP_MANIFEST_SCHEMA
    created_at: str = ""
    source_dbname: str = ""
    source_storage_root: str = ""
    db_dump_file: str = DB_DUMP_FILENAME
    db_dump_sha256: str = ""
    table_counts: dict[str, int] = field(default_factory=dict)
    khang_ai_manifest_sha256: Optional[str] = None
    images: list[dict[str, Any]] = field(default_factory=list)
    manifest_path: str = ""
    storage_backend: str = "local_smb"
    source_minio_endpoint: Optional[str] = None
    source_minio_bucket: Optional[str] = None


@dataclass(frozen=True)
class RestoreReport:
    """Summary returned after restoring a backup into an isolated target."""

    source_dbname: str
    target_dbname: str
    target_storage_root: str
    restored_image_count: int
    table_counts: dict[str, int]
    restored_at: str
    storage_backend: str = "local_smb"
    target_minio_bucket: Optional[str] = None


@dataclass(frozen=True)
class VerificationReport:
    """Integrity and cryptographic verification report for a restored environment."""

    passed: bool
    target_dbname: str
    target_storage_root: str
    table_counts_checked: int
    table_count_mismatches: list[dict[str, Any]]
    images_checked: int
    missing_objects: list[str]
    corrupted_objects: list[str]
    decisions_checked: int
    signature_failures: list[dict[str, Any]]
    warnings: list[str]
    storage_backend: str = "local_smb"
    target_minio_bucket: Optional[str] = None


@dataclass(frozen=True)
class EphemeralRsaPssSigner:
    """Pure-Python RSA-2048 X.509 v3 signer supporting RSA-PSS (MGF1-SHA256, salt=32)."""

    certificate_der: bytes
    fingerprint: str
    valid_from: datetime
    valid_until: datetime
    subject_cn: str
    modulus_n: int
    public_exponent_e: int
    _private_d: int = field(repr=False)
    _prime_p: int = field(repr=False)
    _prime_q: int = field(repr=False)

    def sign(self, message: bytes) -> bytes:
        """Sign ``message`` using RSASSA-PSS with SHA-256, MGF1-SHA256, and salt_len=32."""
        return rsa_pss_sign_sha256(
            self.modulus_n,
            self._private_d,
            message,
            p=self._prime_p,
            q=self._prime_q,
            salt_len=32,
        )

    def verify(self, message: bytes, signature: bytes) -> bool:
        """Verify ``signature`` over ``message`` against this signer's X.509 DER cert."""
        return verify_rsa_pss_sha256(self.certificate_der, message, signature, salt_len=32)


# ---------------------------------------------------------------------------
# Credential, path, and subprocess safety helpers
# ---------------------------------------------------------------------------


def _safe_db_label(cfg: DbConfig) -> str:
    return f"{cfg.user}@{cfg.host}:{cfg.port}/{cfg.dbname}"


def _scrub_secret(text: str, *secrets_to_mask: str) -> str:
    cleaned = text
    for secret in secrets_to_mask:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _validate_dbname(dbname: str, *, label: str = "dbname") -> str:
    cleaned = (dbname or "").strip()
    if not cleaned:
        raise ValueError(f"{label} must not be empty.")
    if not _DB_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            f"{label} {cleaned!r} is invalid; only ASCII letters, digits, and underscores are allowed."
        )
    if len(cleaned.encode("utf-8")) > 63:
        raise ValueError(
            f"{label} {cleaned!r} exceeds PostgreSQL's 63-byte identifier limit."
        )
    return cleaned


def _compute_sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with tmp_path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_copy_verified(src: Path, dst: Path, expected_sha256: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.with_name(f".{dst.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    hasher = hashlib.sha256()
    try:
        with src.open("rb") as in_fh, tmp_path.open("wb") as out_fh:
            while True:
                chunk = in_fh.read(1 << 20)
                if not chunk:
                    break
                hasher.update(chunk)
                out_fh.write(chunk)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        copied_digest = hasher.hexdigest()
        if copied_digest != expected_sha256.lower():
            raise ValueError(
                f"SHA-256 mismatch while copying {src.name}: expected {expected_sha256}, got {copied_digest}."
            )
        os.replace(tmp_path, dst)
        if _compute_sha256_file(dst) != expected_sha256.lower():
            raise ValueError(f"Post-replace SHA-256 verification failed for {dst}.")
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _validate_relative_posix_path(
    raw_path: object, *, label: str = "relative_path"
) -> tuple[str, tuple[str, ...]]:
    if not isinstance(raw_path, str):
        raise ValueError(f"{label} must be a string.")
    if not raw_path or not raw_path.strip():
        raise ValueError(f"{label} must not be empty.")
    if "\x00" in raw_path:
        raise ValueError(f"{label} contains null byte.")
    if "\\" in raw_path or ":" in raw_path:
        raise ValueError(f"{label} {raw_path!r} contains disallowed Windows separator or drive/stream colon.")
    if raw_path.startswith("/"):
        raise ValueError(f"{label} {raw_path!r} must not be absolute.")
    win_pure = PureWindowsPath(raw_path)
    posix_pure = PurePosixPath(raw_path)
    if win_pure.drive or win_pure.is_absolute() or posix_pure.is_absolute():
        raise ValueError(f"{label} {raw_path!r} must be a relative path.")

    parts = raw_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{label} {raw_path!r} contains empty or traversal segments.")
    return "/".join(parts), tuple(parts)


def _assert_no_symlinks_on_path(root_dir: Path, parts: tuple[str, ...]) -> None:
    if root_dir.is_symlink():
        raise ValueError(f"Root directory {root_dir} must not be a symlink.")
    cursor = root_dir
    for part in parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"Symlink detected along protected path: {cursor}")


def _resolve_safe_child(
    root_dir: Path, parts: tuple[str, ...], *, check_existing_symlinks: bool = True
) -> Path:
    resolved_root = root_dir.resolve()
    if check_existing_symlinks:
        _assert_no_symlinks_on_path(root_dir, parts)
    candidate = root_dir.joinpath(*parts)
    resolved_candidate = candidate.resolve(strict=False)
    if not resolved_candidate.is_relative_to(resolved_root):
        raise ValueError(f"Resolved path {resolved_candidate} escapes root {resolved_root}.")
    return candidate


def _default_admin_env_candidates() -> tuple[Path, ...]:
    pg_root = LAB_ROOT / "03_postgres18_local_db"
    return (
        pg_root / "runtime" / "local-db-dev.env",
        pg_root / "local-db-dev.env",
        REPO_ROOT / ".env",
    )


def resolve_admin_db_config(
    base_config: Optional[DbConfig] = None,
    env_path: Optional[Union[Path, str]] = None,
) -> DbConfig:
    """Resolve admin PostgreSQL credentials without ever exposing passwords.

    Reads ``PGUSER_ADMIN``, ``PGPASSWORD_ADMIN``, ``AGROSCAN_DB_ADMIN_USER``,
    ``AGROSCAN_DB_ADMIN_PASSWORD``, ``PGHOST``, ``PGPORT``, and ``PGDATABASE``
    from ``env_path`` (or ``03_postgres18_local_db/[runtime/]local-db-dev.env``
    or repo ``.env``), overlaying ``os.environ`` and falling back to
    ``base_config`` / ``resolve_db_config()``.
    """
    base = base_config if base_config is not None else resolve_db_config()

    target_env: Optional[Path]
    if env_path is not None:
        target_env = Path(env_path)
    else:
        target_env = next((p for p in _default_admin_env_candidates() if p.is_file()), None)

    file_env = parse_env_file(target_env) if target_env is not None else {}

    def _pick(env_key: str, fallback: str) -> str:
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
        fval = file_env.get(env_key, "").strip()
        if fval:
            return fval
        return fallback

    if base_config is not None and base_config.host.strip():
        host = base_config.host.strip()
    else:
        host = _pick("PGHOST", base.host)

    if base_config is not None and base_config.port:
        port = int(base_config.port)
    else:
        raw_port = _pick("PGPORT", str(base.port))
        try:
            port = int(raw_port)
        except ValueError:
            port = base.port

    if base_config is not None and base_config.dbname.strip():
        dbname = base_config.dbname.strip()
    else:
        dbname = _pick("PGDATABASE", base.dbname)

    user = _pick("PGUSER_ADMIN", _pick("AGROSCAN_DB_ADMIN_USER", base.user))
    password = _pick("PGPASSWORD_ADMIN", _pick("AGROSCAN_DB_ADMIN_PASSWORD", base.password))

    return DbConfig(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        password=password,
        connect_timeout_s=base.connect_timeout_s,
    )


def resolve_pg_tool(tool_name: str, *, bundled_bin_dir: Optional[Path] = None) -> str:
    """Locate a PostgreSQL 18 CLI binary, preferring the bundled pgsql/bin directory."""
    bin_dir = bundled_bin_dir or BUNDLED_PG_BIN_DIR
    candidates = [bin_dir / f"{tool_name}.exe", bin_dir / tool_name] if os.name == "nt" else [
        bin_dir / tool_name,
        bin_dir / f"{tool_name}.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    found = shutil.which(tool_name)
    if found:
        return found
    raise FileNotFoundError(
        f"PostgreSQL CLI tool {tool_name!r} was not found in {bin_dir} or on PATH."
    )


def build_pg_env(password: str, base_env: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Return a child environment dict passing ``PGPASSWORD`` out-of-band from CLI args."""
    child_env = dict(base_env) if base_env is not None else os.environ.copy()
    child_env["PGCLIENTENCODING"] = "UTF8"
    if password:
        child_env["PGPASSWORD"] = password
    else:
        child_env.pop("PGPASSWORD", None)
    return child_env


def build_pg_dump_args(
    pg_dump_bin: str,
    db_config: DbConfig,
    output_path: Path,
    *,
    snapshot_id: Optional[str] = None,
) -> list[str]:
    """Build ``pg_dump`` argument list without any password argument."""
    dbname = _validate_dbname(db_config.dbname, label="source_dbname")
    args = [
        pg_dump_bin,
        "--format=custom",
        "--no-owner",
        "--no-privileges",
    ]
    if snapshot_id is not None:
        cleaned_snap = str(snapshot_id).strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]+", cleaned_snap):
            raise ValueError(f"Invalid PostgreSQL snapshot identifier: {snapshot_id!r}")
        args.extend(["--snapshot", cleaned_snap])
    args.extend(
        [
            "--host",
            db_config.host,
            "--port",
            str(db_config.port),
            "--username",
            db_config.user,
            "-f",
            str(output_path),
            dbname,
        ]
    )
    return args


def build_pg_restore_args(
    pg_restore_bin: str, db_config: DbConfig, dump_path: Path
) -> list[str]:
    """Build ``pg_restore`` argument list without any password argument."""
    dbname = _validate_dbname(db_config.dbname, label="target_dbname")
    return [
        pg_restore_bin,
        "--no-owner",
        "--no-privileges",
        "--exit-on-error",
        "--host",
        db_config.host,
        "--port",
        str(db_config.port),
        "--username",
        db_config.user,
        "-d",
        dbname,
        str(dump_path),
    ]


def build_psql_file_args(psql_bin: str, db_config: DbConfig, sql_file: Path) -> list[str]:
    """Build ``psql`` file execution arguments without any password argument."""
    dbname = _validate_dbname(db_config.dbname, label="dbname")
    return [
        psql_bin,
        "--no-psqlrc",
        "-v",
        "ON_ERROR_STOP=1",
        "--host",
        db_config.host,
        "--port",
        str(db_config.port),
        "--username",
        db_config.user,
        "--dbname",
        dbname,
        "-f",
        str(sql_file),
    ]


def build_pg_isready_args(pg_isready_bin: str, host: str, port: int) -> list[str]:
    """Build ``pg_isready`` arguments without any password argument."""
    return [pg_isready_bin, "-h", host, "-p", str(port), "-q"]


def _run_pg_command(
    args: list[str], password: str, *, timeout_s: int = 180
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        args,
        env=build_pg_env(password),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        check=False,
    )
    if proc.returncode != 0:
        err_text = _scrub_secret((proc.stderr or proc.stdout or "").strip(), password)
        raise RuntimeError(
            f"PostgreSQL tool {Path(args[0]).name} exited with code {proc.returncode}: {err_text}"
        )
    return proc


# ---------------------------------------------------------------------------
# Pure-Python ASN.1 DER, X.509 parser, and RFC 8017 RSA-PSS (MGF1-SHA256)
# ---------------------------------------------------------------------------


def _der_encode_length(length: int) -> bytes:
    if length < 0:
        raise ValueError("DER length cannot be negative.")
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _der_encode_tlv(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + _der_encode_length(len(content)) + content


def _der_encode_integer(value: int) -> bytes:
    if value < 0:
        raise ValueError("Negative integer encoding is not supported here.")
    if value == 0:
        raw = b"\x00"
    else:
        raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
        if raw[0] & 0x80:
            raw = b"\x00" + raw
    return _der_encode_tlv(0x02, raw)


def _der_encode_sequence(items: Iterable[bytes]) -> bytes:
    return _der_encode_tlv(0x30, b"".join(items))


def _der_encode_set(items: Iterable[bytes]) -> bytes:
    return _der_encode_tlv(0x31, b"".join(items))


def _der_encode_bit_string(payload: bytes) -> bytes:
    return _der_encode_tlv(0x03, b"\x00" + payload)


def _der_encode_oid(arcs: tuple[int, ...]) -> bytes:
    if len(arcs) < 2:
        raise ValueError("OID requires at least two arcs.")
    out = bytearray([40 * arcs[0] + arcs[1]])
    for arc in arcs[2:]:
        if arc < 0:
            raise ValueError("Negative OID arc.")
        if arc == 0:
            out.append(0)
            continue
        chunks: list[int] = []
        val = arc
        while val > 0:
            chunks.append(val & 0x7F)
            val >>= 7
        for i in range(len(chunks) - 1, -1, -1):
            b = chunks[i] | (0x80 if i > 0 else 0)
            out.append(b)
    return _der_encode_tlv(0x06, bytes(out))


def _der_encode_utc_time(dt: datetime) -> bytes:
    utc = dt.astimezone(timezone.utc)
    if 1950 <= utc.year <= 2049:
        return _der_encode_tlv(0x17, utc.strftime("%y%m%d%H%M%SZ").encode("ascii"))
    return _der_encode_tlv(0x18, utc.strftime("%Y%m%d%H%M%SZ").encode("ascii"))


def _parse_der_tlv(buf: bytes, offset: int = 0) -> tuple[int, bytes, int]:
    if offset >= len(buf):
        raise ValueError("Unexpected end of DER input.")
    tag = buf[offset]
    offset += 1
    if (tag & 0x1F) == 0x1F:
        raise ValueError("Multi-byte DER tags are unsupported in X.509 SPKI.")
    if offset >= len(buf):
        raise ValueError("Truncated DER length.")
    first_len = buf[offset]
    offset += 1
    if first_len < 0x80:
        length = first_len
    elif first_len == 0x80:
        raise ValueError("Indefinite DER length is invalid.")
    else:
        num_octets = first_len & 0x7F
        if num_octets == 0 or offset + num_octets > len(buf):
            raise ValueError("Truncated long-form DER length.")
        len_bytes = buf[offset : offset + num_octets]
        if len_bytes[0] == 0:
            raise ValueError("Non-canonical leading zero in DER length.")
        length = int.from_bytes(len_bytes, "big")
        if length < 0x80:
            raise ValueError("Non-canonical long-form DER length.")
        offset += num_octets
    end = offset + length
    if end > len(buf):
        raise ValueError("DER value exceeds buffer length.")
    return tag, buf[offset:end], end


def _parse_der_children(container_bytes: bytes) -> list[tuple[int, bytes]]:
    items: list[tuple[int, bytes]] = []
    pos = 0
    while pos < len(container_bytes):
        tag, value, pos = _parse_der_tlv(container_bytes, pos)
        items.append((tag, value))
    return items


def extract_rsa_public_key_from_x509_der(cert_der: bytes) -> tuple[int, int]:
    """Extract RSA ``(modulus_n, public_exponent_e)`` from an X.509 DER certificate."""
    if not isinstance(cert_der, (bytes, bytearray, memoryview)) or len(cert_der) == 0:
        raise ValueError("certificate_der must be non-empty bytes.")
    raw = bytes(cert_der)
    cert_tag, cert_body, cert_end = _parse_der_tlv(raw, 0)
    if cert_tag != 0x30 or cert_end != len(raw):
        raise ValueError("Invalid X.509 Certificate outer SEQUENCE.")
    cert_children = _parse_der_children(cert_body)
    if len(cert_children) < 3 or cert_children[0][0] != 0x30:
        raise ValueError("Invalid X.509 Certificate structure.")

    tbs_children = _parse_der_children(cert_children[0][1])
    cursor = 1 if tbs_children and tbs_children[0][0] == 0xA0 else 0
    # TBSCertificate order: [version], serialNumber, signature, issuer, validity, subject, spki
    spki_idx = cursor + 5
    if spki_idx >= len(tbs_children) or tbs_children[spki_idx][0] != 0x30:
        raise ValueError("TBSCertificate missing SubjectPublicKeyInfo SEQUENCE.")

    spki_children = _parse_der_children(tbs_children[spki_idx][1])
    if len(spki_children) != 2 or spki_children[0][0] != 0x30 or spki_children[1][0] != 0x03:
        raise ValueError("Invalid SubjectPublicKeyInfo layout.")

    alg_children = _parse_der_children(spki_children[0][1])
    if not alg_children or alg_children[0][0] != 0x06:
        raise ValueError("SubjectPublicKeyInfo missing algorithm OID.")
    oid_bytes = alg_children[0][1]
    if oid_bytes not in (_OID_RSA_ENCRYPTION, _OID_RSASSA_PSS):
        raise ValueError(f"Unsupported public key OID: {oid_bytes.hex()}")

    bit_string = spki_children[1][1]
    if len(bit_string) < 2 or bit_string[0] != 0:
        raise ValueError("Invalid BIT STRING padding in SubjectPublicKeyInfo.")

    rsa_tag, rsa_seq, rsa_end = _parse_der_tlv(bit_string[1:], 0)
    if rsa_tag != 0x30 or rsa_end != len(bit_string) - 1:
        raise ValueError("Invalid RSAPublicKey SEQUENCE.")
    rsa_items = _parse_der_children(rsa_seq)
    if len(rsa_items) != 2 or rsa_items[0][0] != 0x02 or rsa_items[1][0] != 0x02:
        raise ValueError("Invalid RSAPublicKey (modulus, exponent) integers.")

    n = int.from_bytes(rsa_items[0][1], "big", signed=True)
    e = int.from_bytes(rsa_items[1][1], "big", signed=True)
    if n <= 0 or (n & 1) == 0 or e < 3 or (e & 1) == 0:
        raise ValueError("Invalid RSA public key parameters.")
    return n, e


def _mgf1_sha256(seed: bytes, mask_len: int) -> bytes:
    if mask_len < 0:
        raise ValueError("mask_len must be non-negative.")
    out = bytearray()
    counter = 0
    while len(out) < mask_len:
        out.extend(hashlib.sha256(seed + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(out[:mask_len])


def emsa_pss_encode_sha256(message: bytes, em_bits: int, *, salt_len: int = 32) -> bytes:
    """RFC 8017 Section 9.1.1 EMSA-PSS-ENCODE with SHA-256 and MGF1-SHA256."""
    em_len = (em_bits + 7) // 8
    h_len = 32
    if em_len < h_len + salt_len + 2:
        raise ValueError("Encoding error: modulus too short for PSS SHA-256 + salt.")
    m_hash = hashlib.sha256(message).digest()
    salt = secrets.token_bytes(salt_len)
    m_prime = b"\x00" * 8 + m_hash + salt
    h = hashlib.sha256(m_prime).digest()
    ps_len = em_len - salt_len - h_len - 2
    db = (b"\x00" * ps_len) + b"\x01" + salt
    db_mask = _mgf1_sha256(h, em_len - h_len - 1)
    masked_db = bytearray(a ^ b for a, b in zip(db, db_mask))
    top_unused = 8 * em_len - em_bits
    if top_unused > 0:
        masked_db[0] &= 0xFF >> top_unused
    return bytes(masked_db) + h + b"\xbc"


def emsa_pss_verify_sha256(
    message: bytes, em: bytes, em_bits: int, *, salt_len: int = 32
) -> bool:
    """RFC 8017 Section 9.1.2 EMSA-PSS-VERIFY with SHA-256 and MGF1-SHA256."""
    em_len = (em_bits + 7) // 8
    h_len = 32
    if len(em) != em_len or em_len < h_len + salt_len + 2:
        return False
    if em[-1] != 0xBC:
        return False
    masked_db_len = em_len - h_len - 1
    masked_db = em[:masked_db_len]
    h = em[masked_db_len : em_len - 1]
    top_unused = 8 * em_len - em_bits
    if top_unused > 0:
        unused_mask = (0xFF << (8 - top_unused)) & 0xFF
        if masked_db[0] & unused_mask:
            return False

    db_mask = _mgf1_sha256(h, masked_db_len)
    db = bytearray(a ^ b for a, b in zip(masked_db, db_mask))
    if top_unused > 0:
        db[0] &= 0xFF >> top_unused

    ps_len = em_len - h_len - salt_len - 2
    if any(b != 0 for b in db[:ps_len]) or db[ps_len] != 0x01:
        return False
    salt = bytes(db[ps_len + 1 :])
    if len(salt) != salt_len:
        return False
    m_hash = hashlib.sha256(message).digest()
    h_prime = hashlib.sha256(b"\x00" * 8 + m_hash + salt).digest()
    return hmac.compare_digest(h, h_prime)


def rsa_pss_sign_sha256(
    modulus_n: int,
    private_d: int,
    message: bytes,
    *,
    p: Optional[int] = None,
    q: Optional[int] = None,
    salt_len: int = 32,
) -> bytes:
    """Sign ``message`` with RSASSA-PSS (SHA-256, MGF1-SHA256, ``salt_len=32``)."""
    mod_bits = modulus_n.bit_length()
    em_bits = mod_bits - 1
    k = (mod_bits + 7) // 8
    em = emsa_pss_encode_sha256(message, em_bits, salt_len=salt_len)
    m = int.from_bytes(em, "big")
    if m >= modulus_n:
        raise ValueError("Encoded message representative exceeds RSA modulus.")
    if p is not None and q is not None:
        dp = private_d % (p - 1)
        dq = private_d % (q - 1)
        qinv = pow(q, -1, p)
        m1 = pow(m % p, dp, p)
        m2 = pow(m % q, dq, q)
        h = (qinv * (m1 - m2)) % p
        s = m2 + h * q
    else:
        s = pow(m, private_d, modulus_n)
    return s.to_bytes(k, "big")


def verify_rsa_pss_sha256(
    certificate_der: bytes,
    message: bytes,
    signature: bytes,
    *,
    salt_len: int = 32,
) -> bool:
    """Verify RSA-PSS (MGF1-SHA256, ``salt_len=32``) signature using X.509 DER cert."""
    try:
        n, e = extract_rsa_public_key_from_x509_der(certificate_der)
    except (ValueError, IndexError):
        return False
    mod_bits = n.bit_length()
    em_bits = mod_bits - 1
    k = (mod_bits + 7) // 8
    em_len = (em_bits + 7) // 8
    if not isinstance(signature, (bytes, bytearray, memoryview)) or len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s < 0 or s >= n:
        return False
    m = pow(s, e, n)
    try:
        em = m.to_bytes(em_len, "big")
    except OverflowError:
        return False
    return emsa_pss_verify_sha256(message, em, em_bits, salt_len=salt_len)


def _is_probable_prime(candidate: int, rounds: int = 40) -> bool:
    if candidate < 2:
        return False
    for sp in _SMALL_PRIMES:
        if candidate == sp:
            return True
        if candidate % sp == 0:
            return False
    d = candidate - 1
    s = 0
    while (d & 1) == 0:
        d >>= 1
        s += 1
    for _ in range(rounds):
        a = secrets.randbelow(candidate - 3) + 2
        x = pow(a, d, candidate)
        if x == 1 or x == candidate - 1:
            continue
        for _ in range(s - 1):
            x = pow(x, 2, candidate)
            if x == candidate - 1:
                break
        else:
            return False
    return True


def _generate_rsa_prime(bits: int, exponent: int) -> int:
    while True:
        candidate = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if math.gcd(candidate - 1, exponent) != 1:
            continue
        if _is_probable_prime(candidate):
            return candidate


def _build_self_signed_x509_der(
    n: int,
    e: int,
    d: int,
    p: int,
    q: int,
    *,
    subject_cn: str,
    org_name: str,
    valid_from: datetime,
    valid_until: datetime,
) -> bytes:
    serial = int.from_bytes(secrets.token_bytes(16), "big") & ((1 << 127) - 1)
    if serial == 0:
        serial = 1

    sig_alg = _der_encode_sequence([_der_encode_tlv(0x06, _OID_SHA256_WITH_RSA), b"\x05\x00"])
    name = _der_encode_sequence(
        [
            _der_encode_set(
                [
                    _der_encode_sequence(
                        [
                            _der_encode_oid((2, 5, 4, 10)),
                            _der_encode_tlv(0x0C, org_name.encode("utf-8")),
                        ]
                    )
                ]
            ),
            _der_encode_set(
                [
                    _der_encode_sequence(
                        [
                            _der_encode_oid((2, 5, 4, 3)),
                            _der_encode_tlv(0x0C, subject_cn.encode("utf-8")),
                        ]
                    )
                ]
            ),
        ]
    )
    validity = _der_encode_sequence(
        [_der_encode_utc_time(valid_from), _der_encode_utc_time(valid_until)]
    )
    rsa_pubkey_der = _der_encode_sequence([_der_encode_integer(n), _der_encode_integer(e)])
    spki = _der_encode_sequence(
        [
            _der_encode_sequence([_der_encode_tlv(0x06, _OID_RSA_ENCRYPTION), b"\x05\x00"]),
            _der_encode_bit_string(rsa_pubkey_der),
        ]
    )
    ext_basic_constraints = _der_encode_sequence(
        [
            _der_encode_oid((2, 5, 29, 19)),
            _der_encode_tlv(0x01, b"\xff"),
            _der_encode_tlv(0x04, _der_encode_sequence([])),
        ]
    )
    ext_key_usage = _der_encode_sequence(
        [
            _der_encode_oid((2, 5, 29, 15)),
            _der_encode_tlv(0x01, b"\xff"),
            _der_encode_tlv(0x04, _der_encode_tlv(0x03, b"\x07\x80")),  # digitalSignature
        ]
    )
    extensions = _der_encode_tlv(0xA3, _der_encode_sequence([ext_basic_constraints, ext_key_usage]))
    tbs = _der_encode_sequence(
        [
            _der_encode_tlv(0xA0, _der_encode_integer(2)),  # v3
            _der_encode_integer(serial),
            sig_alg,
            name,
            validity,
            name,
            spki,
            extensions,
        ]
    )

    # RSASSA-PKCS1-v1_5 SHA-256 signature on tbsCertificate (standard X.509 v3 self-sign)
    k = (n.bit_length() + 7) // 8
    t = _SHA256_DIGEST_INFO_PREFIX + hashlib.sha256(tbs).digest()
    ps_len = k - len(t) - 3
    if ps_len < 8:
        raise ValueError("RSA key too short for X.509 signature.")
    em = b"\x00\x01" + (b"\xff" * ps_len) + b"\x00" + t
    m = int.from_bytes(em, "big")
    dp = d % (p - 1)
    dq = d % (q - 1)
    qinv = pow(q, -1, p)
    m1 = pow(m % p, dp, p)
    m2 = pow(m % q, dq, q)
    s = m2 + ((qinv * (m1 - m2)) % p) * q
    cert_sig = s.to_bytes(k, "big")

    return _der_encode_sequence([tbs, sig_alg, _der_encode_bit_string(cert_sig)])


def generate_ephemeral_rsa_pss_signer(
    *,
    subject_cn: str = "agroscan.reviewer.ephemeral",
    org_name: str = "AgroScan Local Verification",
    validity_days: int = 365,
    key_bits: int = 2048,
) -> EphemeralRsaPssSigner:
    """Generate a pure-Python RSA-2048 keypair + self-signed X.509 v3 DER certificate."""
    if key_bits < 2048:
        raise ValueError("RSA key size must be at least 2048 bits.")
    e = 65537
    half = key_bits // 2
    while True:
        p = _generate_rsa_prime(half, e)
        q = _generate_rsa_prime(key_bits - half, e)
        if p == q:
            continue
        if abs(p - q) >> (half - 100) == 0:
            continue
        n = p * q
        if n.bit_length() != key_bits:
            continue
        phi = (p - 1) * (q - 1)
        if math.gcd(e, phi) == 1:
            d = pow(e, -1, phi)
            break

    now = datetime.now(timezone.utc).replace(microsecond=0)
    valid_from = now - timedelta(days=1)
    valid_until = now + timedelta(days=max(1, int(validity_days)))
    cert_der = _build_self_signed_x509_der(
        n,
        e,
        d,
        p,
        q,
        subject_cn=subject_cn,
        org_name=org_name,
        valid_from=valid_from,
        valid_until=valid_until,
    )
    return EphemeralRsaPssSigner(
        certificate_der=cert_der,
        fingerprint=hashlib.sha256(cert_der).hexdigest(),
        valid_from=valid_from,
        valid_until=valid_until,
        subject_cn=subject_cn,
        modulus_n=n,
        public_exponent_e=e,
        _private_d=d,
        _prime_p=p,
        _prime_q=q,
    )


def sign_lot_decision_in_db(
    db_config: DbConfig,
    lot_id: int,
    reviewer_id: int,
    outcome: str,
    reason: str,
    *,
    admin_actor_id: Optional[int] = None,
    signer: Optional[EphemeralRsaPssSigner] = None,
    version: Optional[int] = None,
    signed_at: Optional[datetime] = None,
    verifier_name: str = "AgroScan Pure-Python RSA-PSS Verifier",
) -> dict[str, Any]:
    """Sign and persist a ``lot_decisions`` row plus audit bindings in one transaction."""
    if outcome not in ("approve", "reject"):
        raise ValueError("outcome must be 'approve' or 'reject'.")
    cleaned_reason = (reason or "").strip()
    if not cleaned_reason:
        raise ValueError("reason must not be empty.")
    active_signer = signer or generate_ephemeral_rsa_pss_signer()

    with get_connection(db_config) as conn:
        with conn.cursor() as cur:
            if admin_actor_id is None:
                cur.execute(
                    "SELECT id FROM agroscan.users WHERE role = 'admin' AND active ORDER BY id LIMIT 1"
                )
                admin_row = cur.fetchone()
                if admin_row is None:
                    raise ValueError("No active admin user found to authorize certificate_binding.")
                resolved_admin_id = int(admin_row[0])
            else:
                resolved_admin_id = int(admin_actor_id)

            if version is None:
                cur.execute(
                    "SELECT 1 + coalesce(max(version), 0) FROM agroscan.lot_decisions WHERE lot_id = %s",
                    (lot_id,),
                )
                decision_version = int(cur.fetchone()[0])
            else:
                decision_version = int(version)

            if signed_at is None:
                cur.execute("SELECT clock_timestamp()")
                ts_signed = cur.fetchone()[0]
            else:
                ts_signed = signed_at

            cur.execute(
                "SELECT convert_to(agroscan.decision_payload(%s, %s, %s, %s, %s)::text, 'UTF8')",
                (lot_id, reviewer_id, decision_version, outcome, cleaned_reason),
            )
            payload_row = cur.fetchone()
            if payload_row is None or payload_row[0] is None:
                raise RuntimeError("agroscan.decision_payload returned NULL.")

            payload_obj = json.loads(bytes(payload_row[0]).decode("utf-8"))
            manifest_bytes = json.dumps(
                payload_obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False
            ).encode("utf-8")
            signature = active_signer.sign(manifest_bytes)
            if not verify_rsa_pss_sha256(active_signer.certificate_der, manifest_bytes, signature):
                raise RuntimeError("Self-check of newly generated RSA-PSS signature failed.")

            binding_ts = ts_signed - timedelta(seconds=1)
            cur.execute(
                """
                SELECT a.id FROM agroscan.audit_logs a
                WHERE a.action = 'certificate_binding'
                  AND a.target_type = 'user'
                  AND a.target_key = %s
                  AND a.details->>'fingerprint' = %s
                  AND a.details->>'status' = 'active'
                  AND a.occurred_at <= %s
                LIMIT 1
                """,
                (str(reviewer_id), active_signer.fingerprint, ts_signed),
            )
            if cur.fetchone() is None:
                cur.execute(
                    """
                    INSERT INTO agroscan.audit_logs (actor_id, action, target_type, target_key, details, occurred_at)
                    VALUES (%s, 'certificate_binding', 'user', %s, %s::jsonb, %s)
                    """,
                    (
                        resolved_admin_id,
                        str(reviewer_id),
                        json.dumps(
                            {
                                "fingerprint": active_signer.fingerprint,
                                "status": "active",
                                "valid_from": active_signer.valid_from.isoformat(),
                                "valid_until": active_signer.valid_until.isoformat(),
                                "subject_cn": active_signer.subject_cn,
                            }
                        ),
                        binding_ts,
                    ),
                )

            cur.execute(
                """
                INSERT INTO agroscan.lot_decisions
                    (lot_id, reviewer_id, version, outcome, reason, manifest_bytes, signature, certificate_der, signed_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    lot_id,
                    reviewer_id,
                    decision_version,
                    outcome,
                    cleaned_reason,
                    psycopg2.Binary(manifest_bytes),
                    psycopg2.Binary(signature),
                    psycopg2.Binary(active_signer.certificate_der),
                    ts_signed,
                ),
            )
            decision_id = int(cur.fetchone()[0])

            manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
            signature_sha = hashlib.sha256(signature).hexdigest()
            cur.execute(
                """
                INSERT INTO agroscan.audit_logs (actor_id, action, target_type, target_key, details, occurred_at)
                VALUES (%s, 'signature_verified', 'decision', %s, %s::jsonb, %s)
                """,
                (
                    reviewer_id,
                    str(decision_id),
                    json.dumps(
                        {
                            "verifier": verifier_name,
                            "success": True,
                            "algorithm": "RSA-PSS/SHA-256",
                            "fingerprint": active_signer.fingerprint,
                            "manifest_sha256": manifest_sha,
                            "signature_sha256": signature_sha,
                        }
                    ),
                    ts_signed,
                ),
            )
        conn.commit()

    return {
        "decision_id": decision_id,
        "lot_id": lot_id,
        "reviewer_id": reviewer_id,
        "version": decision_version,
        "outcome": outcome,
        "fingerprint": active_signer.fingerprint,
        "manifest_sha256": manifest_sha,
        "signature_sha256": signature_sha,
        "signed_at": ts_signed.isoformat(),
    }


# ---------------------------------------------------------------------------
# Database queries, backup, isolated restore, and verification
# ---------------------------------------------------------------------------


def _count_core_tables(conn: PgConnection) -> dict[str, int]:
    counts: dict[str, int] = {}
    with conn.cursor() as cur:
        for table in CORE_TABLES:
            query = sql.SQL("SELECT count(*) FROM {}.{}").format(
                sql.Identifier("agroscan"), sql.Identifier(table)
            )
            cur.execute(query)
            counts[table] = int(cur.fetchone()[0])
    return counts


def _open_readonly_or_admin_connection(
    primary: DbConfig, fallback_admin: Optional[DbConfig]
) -> PgConnection:
    try:
        return get_connection(primary)
    except psycopg2.Error:
        if fallback_admin is not None and _safe_db_label(fallback_admin) != _safe_db_label(primary):
            admin_on_target = DbConfig(
                host=primary.host or fallback_admin.host,
                port=primary.port or fallback_admin.port,
                dbname=primary.dbname,
                user=fallback_admin.user,
                password=fallback_admin.password,
                connect_timeout_s=primary.connect_timeout_s,
            )
            return get_connection(admin_on_target)
        raise


def _collect_storage_files(storage_root: Path) -> list[tuple[str, Path]]:
    if storage_root.is_symlink():
        raise ValueError(f"storage_root {storage_root} must not be a symlink.")
    collected: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(storage_root, topdown=True, followlinks=False):
        dir_obj = Path(dirpath)
        for dname in dirnames:
            sub = dir_obj / dname
            if sub.is_symlink():
                raise ValueError(f"Symlink directory detected inside storage_root: {sub}")
        dirnames.sort()
        for fname in sorted(filenames):
            file_path = dir_obj / fname
            if file_path.is_symlink():
                raise ValueError(f"Symlink file detected inside storage_root: {file_path}")
            if not file_path.is_file():
                continue
            rel_posix = file_path.relative_to(storage_root).as_posix()
            norm_rel, _ = _validate_relative_posix_path(rel_posix, label="storage_file")
            collected.append((norm_rel, file_path))
    collected.sort(key=lambda item: item[0])
    return collected


_PUBLICATION_LOCKS_GUARD = threading.Lock()
_PUBLICATION_LOCKS: dict[str, threading.Lock] = {}


@contextmanager
def _backup_publication_lock(resolved_backup: Path):
    """Serialize backup publication across threads and processes without touching backup_dir contents."""
    lock_key = str(resolved_backup).casefold()
    with _PUBLICATION_LOCKS_GUARD:
        thread_lock = _PUBLICATION_LOCKS.setdefault(lock_key, threading.Lock())
    lock_path = resolved_backup.parent / f".{resolved_backup.name}.agroscan_publish.lock"
    with thread_lock:
        fh = lock_path.open("a+b")
        locked = False
        try:
            if os.name == "nt":
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\x00")
                    fh.flush()
                deadline = time.monotonic() + 30.0
                while True:
                    fh.seek(0)
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out acquiring backup publication lock: {lock_path}"
                            )
                        time.sleep(0.02)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                locked = True
            yield
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            fh.close()
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def create_venue_backup(
    db_config: DbConfig,
    storage_root: Optional[Union[Path, str]],
    backup_dir: Union[Path, str],
    *,
    admin_db_config: Optional[DbConfig] = None,
    ai_manifest_path: Optional[Union[Path, str]] = None,
    minio_config: Optional[MinioConfig] = None,
) -> BackupManifest:
    """Create an immutable backup bundle (``db.dump``, ``captures/``, ``backup_manifest.json``)."""
    source_dbname = _validate_dbname(db_config.dbname, label="source_dbname")
    dst_backup = Path(backup_dir)
    resolved_backup = dst_backup.resolve()

    src_storage: Optional[Path] = None
    resolved_storage_str = ""
    if minio_config is None:
        if storage_root is None or not str(storage_root).strip():
            raise FileNotFoundError("Source storage_root must be provided for local_smb backup.")
        src_storage = Path(storage_root)
        if not src_storage.is_dir():
            raise FileNotFoundError(f"Source storage_root does not exist: {src_storage}")
        resolved_storage = src_storage.resolve()
        resolved_storage_str = str(resolved_storage)
        if (
            resolved_backup == resolved_storage
            or resolved_backup.is_relative_to(resolved_storage)
            or resolved_storage.is_relative_to(resolved_backup)
        ):
            raise ValueError(
                f"backup_dir ({resolved_backup}) must not overlap source storage_root ({resolved_storage})."
            )
    else:
        resolved_storage_str = minio_config.safe_label()
        if storage_root is not None and str(storage_root).strip():
            cand_storage = Path(storage_root).resolve()
            if (
                resolved_backup == cand_storage
                or resolved_backup.is_relative_to(cand_storage)
                or cand_storage.is_relative_to(resolved_backup)
            ):
                raise ValueError(
                    f"backup_dir ({resolved_backup}) must not overlap source storage_root ({cand_storage})."
                )

    effective_admin = admin_db_config or resolve_admin_db_config(db_config)
    effective_admin = DbConfig(
        host=db_config.host or effective_admin.host,
        port=db_config.port or effective_admin.port,
        dbname=source_dbname,
        user=effective_admin.user,
        password=effective_admin.password,
        connect_timeout_s=db_config.connect_timeout_s,
    )

    if ai_manifest_path is not None:
        ai_path = Path(ai_manifest_path).resolve()
        if not ai_path.is_file():
            raise FileNotFoundError(f"AI manifest not found: {ai_path}")
        ai_manifest_sha256: Optional[str] = _compute_sha256_file(ai_path)
    else:
        default_ai_path = resolve_khang_manifest()
        ai_manifest_sha256 = (
            _compute_sha256_file(default_ai_path) if default_ai_path.is_file() else None
        )

    dst_backup.mkdir(parents=True, exist_ok=True)
    captures_backup_dir = dst_backup / CAPTURES_SUBDIR
    captures_stage_dir = dst_backup / f".{CAPTURES_SUBDIR}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    dump_path = dst_backup / DB_DUMP_FILENAME
    tmp_dump_path = dst_backup / f".{DB_DUMP_FILENAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    manifest_path = dst_backup / BACKUP_MANIFEST_FILENAME

    try:
        dump_cfg = effective_admin
        try:
            snap_conn = _open_readonly_or_admin_connection(effective_admin, effective_admin)
        except psycopg2.Error:
            snap_conn = _open_readonly_or_admin_connection(db_config, effective_admin)
            dump_cfg = db_config

        try:
            snap_conn.rollback()
            if hasattr(snap_conn, "set_session"):
                snap_conn.set_session(isolation_level="repeatable read", readonly=True)
            snapshot_id: Optional[str] = None
            with snap_conn.cursor() as cur:
                table_counts = _count_core_tables(snap_conn)
                try:
                    cur.execute("SELECT pg_export_snapshot()")
                    row = cur.fetchone()
                    if row and row[0]:
                        snapshot_id = str(row[0]).strip()
                except psycopg2.Error:
                    snapshot_id = None

            storage_files: list[tuple[str, Path]] = []
            db_image_rows: list[tuple[str, str, str]] = []
            if minio_config is None:
                assert src_storage is not None
                storage_files = _collect_storage_files(src_storage)
            else:
                with snap_conn.cursor() as im_cur:
                    im_cur.execute(
                        """
                        SELECT object_key, sha256, coalesce(annotated_key, '')
                        FROM agroscan.inspection_images
                        WHERE object_key NOT LIKE %s
                        ORDER BY id
                        """,
                        (_DEMO_SEED_PREFIX + "%",),
                    )
                    db_image_rows = [
                        (str(obj_k), str(sha).strip().lower(), str(ann_k).strip())
                        for obj_k, sha, ann_k in im_cur.fetchall()
                    ]
            pg_dump_bin = resolve_pg_tool("pg_dump")
            dump_args = build_pg_dump_args(
                pg_dump_bin, dump_cfg, tmp_dump_path, snapshot_id=snapshot_id
            )
            _run_pg_command(dump_args, dump_cfg.password)
        finally:
            try:
                snap_conn.rollback()
            finally:
                snap_conn.close()

        db_dump_sha256 = _compute_sha256_file(tmp_dump_path)

        captures_stage_dir.mkdir(parents=True, exist_ok=True)
        images_meta: list[dict[str, Any]] = []
        if minio_config is None:
            for rel_posix, src_file in storage_files:
                _, parts = _validate_relative_posix_path(rel_posix, label="storage_file")
                dst_file = _resolve_safe_child(captures_stage_dir, parts, check_existing_symlinks=False)
                sha = _compute_sha256_file(src_file)
                size_bytes = src_file.stat().st_size
                _atomic_copy_verified(src_file, dst_file, sha)
                images_meta.append(
                    {
                        "relative_path": rel_posix,
                        "size_bytes": size_bytes,
                        "sha256": sha,
                    }
                )
        else:
            minio_client = MinioEvidenceClient(minio_config)
            bucket_objects = {
                obj.object_key: obj for obj in minio_client.list_objects()
            }
            seen_keys: set[str] = set()
            plan_entries: list[tuple[str, Optional[str], str]] = []
            for obj_key, db_sha, ann_key in db_image_rows:
                norm_obj, _ = _validate_relative_posix_path(obj_key, label="object_key")
                if norm_obj not in seen_keys:
                    seen_keys.add(norm_obj)
                    plan_entries.append((norm_obj, db_sha, "original"))
                if ann_key:
                    norm_ann, _ = _validate_relative_posix_path(ann_key, label="annotated_key")
                    if norm_ann not in seen_keys and norm_ann in bucket_objects:
                        seen_keys.add(norm_ann)
                        plan_entries.append((norm_ann, None, "annotated"))
            for obj_key in sorted(bucket_objects):
                if obj_key.startswith(".") or "/." in obj_key:
                    continue
                norm_key, _ = _validate_relative_posix_path(obj_key, label="minio_object")
                if norm_key not in seen_keys:
                    seen_keys.add(norm_key)
                    kind = "annotated" if norm_key.startswith("annotated/") else (
                        "original" if norm_key.startswith("originals/") else "other"
                    )
                    plan_entries.append((norm_key, None, kind))

            for rel_posix, expected_sha, kind in plan_entries:
                _, parts = _validate_relative_posix_path(rel_posix, label="minio_object")
                dst_file = _resolve_safe_child(captures_stage_dir, parts, check_existing_symlinks=False)
                actual_sha, size_bytes = minio_client.download_to_path_verified(
                    rel_posix, dst_file, expected_sha256=expected_sha
                )
                obj_info = bucket_objects.get(rel_posix)
                images_meta.append(
                    {
                        "relative_path": rel_posix,
                        "size_bytes": size_bytes,
                        "sha256": actual_sha,
                        "kind": kind,
                        "minio_version_id": obj_info.version_id if obj_info else "",
                    }
                )

        manifest = BackupManifest(
            schema_version=BACKUP_MANIFEST_SCHEMA,
            created_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            source_dbname=source_dbname,
            source_storage_root=resolved_storage_str,
            db_dump_file=DB_DUMP_FILENAME,
            db_dump_sha256=db_dump_sha256,
            table_counts=table_counts,
            khang_ai_manifest_sha256=ai_manifest_sha256,
            images=images_meta,
            manifest_path=str(manifest_path.resolve()),
            storage_backend="minio" if minio_config is not None else "local_smb",
            source_minio_endpoint=minio_config.endpoint if minio_config is not None else None,
            source_minio_bucket=minio_config.bucket if minio_config is not None else None,
        )
        manifest_bytes = (
            json.dumps(asdict(manifest), indent=2, sort_keys=False, ensure_ascii=False) + "\n"
        ).encode("utf-8")

        # Commit staged dump, captures, and manifest together with publication lock & rollback safety.
        with _backup_publication_lock(resolved_backup):
            suffix = f".old.{os.getpid()}.{secrets.token_hex(4)}"
            old_dump_path: Optional[Path] = None
            old_captures_path: Optional[Path] = None
            moved_new_dump = False
            moved_new_captures = False
            try:
                if dump_path.exists():
                    old_dump_path = dst_backup / f".{DB_DUMP_FILENAME}{suffix}"
                    os.replace(dump_path, old_dump_path)
                os.replace(tmp_dump_path, dump_path)
                moved_new_dump = True

                if captures_backup_dir.exists():
                    old_captures_path = dst_backup / f".{CAPTURES_SUBDIR}{suffix}"
                    os.replace(captures_backup_dir, old_captures_path)
                os.replace(captures_stage_dir, captures_backup_dir)
                moved_new_captures = True

                _atomic_write_bytes(manifest_path, manifest_bytes)
            except Exception:
                if moved_new_captures and captures_backup_dir.exists():
                    shutil.rmtree(captures_backup_dir, ignore_errors=True)
                if old_captures_path is not None and old_captures_path.exists():
                    os.replace(old_captures_path, captures_backup_dir)
                if moved_new_dump and dump_path.exists():
                    dump_path.unlink(missing_ok=True)
                if old_dump_path is not None and old_dump_path.exists():
                    os.replace(old_dump_path, dump_path)
                raise

            if old_dump_path is not None:
                old_dump_path.unlink(missing_ok=True)
            if old_captures_path is not None:
                shutil.rmtree(old_captures_path, ignore_errors=True)
            return manifest
    except Exception:
        tmp_dump_path.unlink(missing_ok=True)
        shutil.rmtree(captures_stage_dir, ignore_errors=True)
        raise


def _load_and_validate_backup_manifest(backup_root: Path) -> tuple[dict[str, Any], Path]:
    if not backup_root.is_dir():
        raise FileNotFoundError(f"Backup directory does not exist: {backup_root}")
    manifest_file = backup_root / BACKUP_MANIFEST_FILENAME
    if manifest_file.is_symlink() or not manifest_file.is_file():
        raise FileNotFoundError(f"Backup manifest missing or invalid: {manifest_file}")

    try:
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid backup_manifest.json: {exc}") from exc

    if not isinstance(data, dict) or data.get("schema_version") != BACKUP_MANIFEST_SCHEMA:
        raise ValueError("Unsupported or invalid backup_manifest.json schema_version.")

    dump_rel, dump_parts = _validate_relative_posix_path(
        data.get("db_dump_file"), label="db_dump_file"
    )
    if len(dump_parts) != 1 or dump_rel != DB_DUMP_FILENAME:
        raise ValueError(f"Unexpected db_dump_file in manifest: {dump_rel!r}")
    dump_path = _resolve_safe_child(backup_root, dump_parts, check_existing_symlinks=True)
    if not dump_path.is_file():
        raise FileNotFoundError(f"Database dump file not found: {dump_path}")

    expected_dump_sha = str(data.get("db_dump_sha256", "")).strip().lower()
    if not _HEX64_RE.fullmatch(expected_dump_sha):
        raise ValueError("Manifest db_dump_sha256 must be a valid 64-char hex digest.")
    actual_dump_sha = _compute_sha256_file(dump_path)
    if actual_dump_sha != expected_dump_sha:
        raise ValueError(
            f"Backup db.dump SHA-256 mismatch: expected {expected_dump_sha}, got {actual_dump_sha}."
        )

    if not isinstance(data.get("table_counts"), dict):
        raise ValueError("Manifest table_counts must be an object.")
    if not isinstance(data.get("images"), list):
        raise ValueError("Manifest images must be a list.")

    return data, dump_path


def _assert_isolated_target_db(
    target_dbname: str,
    *,
    manifest_source_dbname: Optional[str] = None,
    source_db_config: Optional[DbConfig] = None,
) -> str:
    cleaned = _validate_dbname(target_dbname, label="target_dbname")
    forbidden = {name.casefold() for name in PROTECTED_DB_NAMES}
    if manifest_source_dbname and manifest_source_dbname.strip():
        forbidden.add(manifest_source_dbname.strip().casefold())
    if source_db_config is not None and source_db_config.dbname.strip():
        forbidden.add(source_db_config.dbname.strip().casefold())
    if cleaned.casefold() in forbidden:
        raise ValueError(
            f"Refusing destructive operation on protected/source database {cleaned!r}."
        )
    return cleaned


def _assert_isolated_target_bucket(
    target_bucket: str,
    *,
    manifest_source_bucket: Optional[str] = None,
    source_bucket: Optional[str] = None,
) -> str:
    cleaned = validate_bucket_name(target_bucket)
    forbidden = {b.casefold() for b in PROTECTED_MINIO_BUCKETS}
    if manifest_source_bucket and str(manifest_source_bucket).strip():
        forbidden.add(str(manifest_source_bucket).strip().casefold())
    if source_bucket and str(source_bucket).strip():
        forbidden.add(str(source_bucket).strip().casefold())
    if cleaned.casefold() in forbidden:
        raise ValueError(
            f"Refusing destructive restore into protected or source MinIO bucket {cleaned!r}."
        )
    return cleaned


def _assert_isolated_target_storage(
    target_storage_root: Path,
    backup_root: Path,
    *,
    manifest_source_storage: Optional[str] = None,
    source_storage_root: Optional[Union[Path, str]] = None,
) -> Path:
    resolved_target = target_storage_root.resolve()
    forbidden_roots: list[Path] = [
        DEFAULT_CAPTURES_DIR.resolve(),
        backup_root.resolve(),
        (backup_root / CAPTURES_SUBDIR).resolve(),
    ]
    if (
        manifest_source_storage
        and str(manifest_source_storage).strip()
        and not str(manifest_source_storage).strip().lower().startswith(("http://", "https://", "minio://"))
    ):
        forbidden_roots.append(Path(manifest_source_storage).resolve())
    if source_storage_root is not None and str(source_storage_root).strip():
        forbidden_roots.append(Path(source_storage_root).resolve())

    for forbidden in forbidden_roots:
        if (
            resolved_target == forbidden
            or resolved_target.is_relative_to(forbidden)
            or forbidden.is_relative_to(resolved_target)
        ):
            raise ValueError(
                f"Refusing restore into protected or overlapping storage root: {resolved_target} (conflicts with {forbidden})."
            )
    return resolved_target


def drop_isolated_database(
    target_dbname: str,
    admin_db_config: DbConfig,
    *,
    forbidden_names: Iterable[str] = (),
) -> None:
    """Safely terminate connections and drop an isolated test/verify database."""
    cleaned = _assert_isolated_target_db(target_dbname)
    extra_forbidden = {name.strip().casefold() for name in forbidden_names if name and name.strip()}
    if cleaned.casefold() in extra_forbidden:
        raise ValueError(f"Refusing to drop protected database {cleaned!r}.")

    maint_cfg = DbConfig(
        host=admin_db_config.host,
        port=admin_db_config.port,
        dbname="postgres",
        user=admin_db_config.user,
        password=admin_db_config.password,
        connect_timeout_s=admin_db_config.connect_timeout_s,
    )
    conn = get_connection(maint_cfg)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid()
                """,
                (cleaned,),
            )
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(cleaned)))
    finally:
        conn.close()


def restore_to_isolated_target(
    backup_dir: Union[Path, str],
    target_db_config: DbConfig,
    target_storage_root: Union[Path, str],
    *,
    source_db_config: Optional[DbConfig] = None,
    source_storage_root: Optional[Union[Path, str]] = None,
    admin_db_config: Optional[DbConfig] = None,
    target_minio_config: Optional[MinioConfig] = None,
    source_minio_bucket: Optional[str] = None,
) -> RestoreReport:
    """Restore a backup bundle strictly into an isolated DB and storage/MinIO target."""
    backup_root = Path(backup_dir)
    manifest, dump_path = _load_and_validate_backup_manifest(backup_root)

    manifest_source_db = str(manifest.get("source_dbname", "")).strip()
    target_dbname = _assert_isolated_target_db(
        target_db_config.dbname,
        manifest_source_dbname=manifest_source_db,
        source_db_config=source_db_config,
    )

    if target_minio_config is not None:
        _assert_isolated_target_bucket(
            target_minio_config.bucket,
            manifest_source_bucket=manifest.get("source_minio_bucket"),
            source_bucket=source_minio_bucket,
        )

    resolved_target_storage = _assert_isolated_target_storage(
        Path(target_storage_root),
        backup_root,
        manifest_source_storage=manifest.get("source_storage_root"),
        source_storage_root=source_storage_root,
    )

    # Pre-validate EVERY manifest image path, symlink status, and SHA-256 before writing anything.
    backup_captures_dir = backup_root / CAPTURES_SUBDIR
    if not backup_captures_dir.is_dir():
        raise FileNotFoundError(f"Backup captures directory missing: {backup_captures_dir}")

    validated_transfers: list[tuple[str, Path, Path, str, int]] = []
    seen_rel_paths: set[str] = set()
    for idx, entry in enumerate(manifest["images"]):
        if not isinstance(entry, dict):
            raise ValueError(f"Manifest image entry #{idx} must be an object.")
        norm_rel, parts = _validate_relative_posix_path(
            entry.get("relative_path"), label=f"images[{idx}].relative_path"
        )
        if norm_rel in seen_rel_paths:
            raise ValueError(f"Duplicate relative_path in manifest: {norm_rel!r}")
        seen_rel_paths.add(norm_rel)

        expected_sha = str(entry.get("sha256", "")).strip().lower()
        if not _HEX64_RE.fullmatch(expected_sha):
            raise ValueError(f"Invalid sha256 for manifest image {norm_rel!r}.")
        expected_size = int(entry.get("size_bytes", -1))
        if expected_size < 0:
            raise ValueError(f"Invalid size_bytes for manifest image {norm_rel!r}.")

        src_file = _resolve_safe_child(backup_captures_dir, parts, check_existing_symlinks=True)
        if not src_file.is_file():
            raise FileNotFoundError(f"Backup image missing: {src_file}")
        if src_file.stat().st_size != expected_size:
            raise ValueError(f"Backup image size mismatch for {norm_rel!r}.")
        if _compute_sha256_file(src_file) != expected_sha:
            raise ValueError(f"Backup image SHA-256 mismatch for {norm_rel!r}.")

        dst_file = _resolve_safe_child(
            resolved_target_storage,
            parts,
            check_existing_symlinks=resolved_target_storage.exists(),
        )
        validated_transfers.append((norm_rel, src_file, dst_file, expected_sha, expected_size))

    effective_admin = admin_db_config or resolve_admin_db_config(target_db_config)
    admin_maint_cfg = DbConfig(
        host=target_db_config.host or effective_admin.host,
        port=target_db_config.port or effective_admin.port,
        dbname="postgres",
        user=effective_admin.user,
        password=effective_admin.password,
        connect_timeout_s=target_db_config.connect_timeout_s,
    )
    admin_target_cfg = DbConfig(
        host=admin_maint_cfg.host,
        port=admin_maint_cfg.port,
        dbname=target_dbname,
        user=admin_maint_cfg.user,
        password=admin_maint_cfg.password,
        connect_timeout_s=target_db_config.connect_timeout_s,
    )

    drop_isolated_database(
        target_dbname,
        admin_maint_cfg,
        forbidden_names=[manifest_source_db, source_db_config.dbname if source_db_config else ""],
    )

    conn = get_connection(admin_maint_cfg)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("CREATE DATABASE {} ENCODING 'UTF8'").format(sql.Identifier(target_dbname))
            )
    finally:
        conn.close()

    pg_restore_bin = resolve_pg_tool("pg_restore")
    restore_args = build_pg_restore_args(pg_restore_bin, admin_target_cfg, dump_path)
    _run_pg_command(restore_args, admin_target_cfg.password)

    # Re-grant application role permissions from 03_grant_app.sql if agro_user exists.
    with get_connection(admin_target_cfg) as target_conn:
        with target_conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'agro_user'")
            has_agro_user = cur.fetchone() is not None
        target_conn.rollback()

    if has_agro_user and GRANT_APP_SQL_PATH.is_file():
        psql_bin = resolve_pg_tool("psql")
        grant_args = build_psql_file_args(psql_bin, admin_target_cfg, GRANT_APP_SQL_PATH)
        _run_pg_command(grant_args, admin_target_cfg.password)

    resolved_target_storage.mkdir(parents=True, exist_ok=True)
    for _, src_file, dst_file, expected_sha, _ in validated_transfers:
        _atomic_copy_verified(src_file, dst_file, expected_sha)

    if target_minio_config is not None:
        target_minio_client = MinioEvidenceClient(target_minio_config)
        target_minio_client.ensure_bucket_ready(enable_versioning=True)
        for norm_rel, src_file, _, expected_sha, _ in validated_transfers:
            if target_minio_client.object_exists(norm_rel):
                status = target_minio_client.verify_object_sha256(norm_rel, expected_sha)
                if status != "matching":
                    raise ValueError(
                        f"Isolated MinIO bucket {target_minio_config.bucket!r} already contains {norm_rel!r} with mismatched hash ({status})."
                    )
            else:
                target_minio_client.upload_from_path_verified(
                    src_file,
                    norm_rel,
                    expected_sha,
                    metadata={"restored-from-db": manifest_source_db or "unknown"},
                )

    with _open_readonly_or_admin_connection(target_db_config, admin_target_cfg) as verify_conn:
        table_counts = _count_core_tables(verify_conn)
        verify_conn.rollback()

    return RestoreReport(
        source_dbname=manifest_source_db,
        target_dbname=target_dbname,
        target_storage_root=(
            target_minio_config.safe_label()
            if target_minio_config is not None
            else str(resolved_target_storage)
        ),
        restored_image_count=len(validated_transfers),
        table_counts=table_counts,
        restored_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        storage_backend="minio" if target_minio_config is not None else "local_smb",
        target_minio_bucket=target_minio_config.bucket if target_minio_config is not None else None,
    )


def _parse_iso_timestamptz(raw: object) -> datetime:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    text = str(raw).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _verify_single_decision(cur: Any, row: tuple[Any, ...]) -> list[dict[str, Any]]:
    (
        decision_id,
        lot_id,
        reviewer_id,
        version,
        outcome,
        reason,
        manifest_raw,
        signature_raw,
        cert_raw,
        signed_at,
    ) = row
    failures: list[dict[str, Any]] = []

    manifest_bytes = bytes(manifest_raw)
    signature_bytes = bytes(signature_raw)
    cert_bytes = bytes(cert_raw)
    cert_fp = hashlib.sha256(cert_bytes).hexdigest()
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    signature_sha = hashlib.sha256(signature_bytes).hexdigest()

    # 1. Compare manifest_bytes against agroscan.decision_payload(...)
    # Note: decision_payload() enforces p_version == 1 + max(version) as an insert guard.
    # For already-persisted rows, compute with next_version and verify decision_version == version.
    try:
        cur.execute("SAVEPOINT verify_decision_payload")
        cur.execute(
            "SELECT 1 + coalesce(max(version), 0) FROM agroscan.lot_decisions WHERE lot_id = %s",
            (lot_id,),
        )
        next_version = int(cur.fetchone()[0])
        cur.execute(
            "SELECT convert_to(agroscan.decision_payload(%s, %s, %s, %s, %s)::text, 'UTF8')",
            (lot_id, reviewer_id, next_version, outcome, reason),
        )
        expected_row = cur.fetchone()
        cur.execute("RELEASE SAVEPOINT verify_decision_payload")
        if expected_row is None or expected_row[0] is None:
            failures.append(
                {
                    "decision_id": decision_id,
                    "lot_id": lot_id,
                    "check": "decision_payload",
                    "detail": "agroscan.decision_payload returned NULL.",
                }
            )
        else:
            actual_json = json.loads(manifest_bytes.decode("utf-8"))
            expected_json = json.loads(bytes(expected_row[0]).decode("utf-8"))
            if actual_json.get("decision_version") != version:
                failures.append(
                    {
                        "decision_id": decision_id,
                        "lot_id": lot_id,
                        "check": "decision_payload",
                        "detail": (
                            f"manifest_bytes decision_version {actual_json.get('decision_version')!r} "
                            f"differs from row version {version!r}."
                        ),
                    }
                )
            else:
                expected_json["decision_version"] = version
                if actual_json != expected_json:
                    failures.append(
                        {
                            "decision_id": decision_id,
                            "lot_id": lot_id,
                            "check": "decision_payload",
                            "detail": "manifest_bytes JSON differs from agroscan.decision_payload output.",
                        }
                    )
    except Exception as exc:
        try:
            cur.execute("ROLLBACK TO SAVEPOINT verify_decision_payload")
            cur.execute("RELEASE SAVEPOINT verify_decision_payload")
        except Exception:
            pass
        failures.append(
            {
                "decision_id": decision_id,
                "lot_id": lot_id,
                "check": "decision_payload",
                "detail": f"decision_payload verification failed: {exc}",
            }
        )

    # 2. Check certificate_binding in audit_logs
    cur.execute(
        """
        SELECT a.details
        FROM agroscan.audit_logs a
        WHERE a.action = 'certificate_binding'
          AND a.target_type = 'user'
          AND a.target_key = %s
          AND a.details->>'fingerprint' = %s
          AND a.occurred_at <= %s
        ORDER BY a.occurred_at DESC, a.id DESC
        LIMIT 1
        """,
        (str(reviewer_id), cert_fp, signed_at),
    )
    binding_row = cur.fetchone()
    if binding_row is None:
        failures.append(
            {
                "decision_id": decision_id,
                "lot_id": lot_id,
                "check": "certificate_binding",
                "detail": f"No certificate_binding found for reviewer {reviewer_id} and fingerprint {cert_fp}.",
            }
        )
    else:
        binding = binding_row[0] if isinstance(binding_row[0], dict) else json.loads(binding_row[0])
        status = binding.get("status")
        fp_logged = binding.get("fingerprint")
        try:
            v_from = _parse_iso_timestamptz(binding.get("valid_from"))
            v_until = _parse_iso_timestamptz(binding.get("valid_until"))
            s_at = _parse_iso_timestamptz(signed_at)
            within_window = v_from <= s_at <= v_until
        except Exception:
            within_window = False
        if status != "active" or fp_logged != cert_fp or not within_window:
            failures.append(
                {
                    "decision_id": decision_id,
                    "lot_id": lot_id,
                    "check": "certificate_binding",
                    "detail": (
                        f"Invalid certificate_binding state (status={status!r}, "
                        f"within_window={within_window})."
                    ),
                }
            )

    # 3. Check signature_verified in audit_logs
    cur.execute(
        """
        SELECT a.details
        FROM agroscan.audit_logs a
        WHERE a.action = 'signature_verified'
          AND a.target_type = 'decision'
          AND a.target_key = %s
          AND a.occurred_at >= %s
        ORDER BY a.id DESC
        LIMIT 1
        """,
        (str(decision_id), signed_at),
    )
    verified_row = cur.fetchone()
    if verified_row is None:
        failures.append(
            {
                "decision_id": decision_id,
                "lot_id": lot_id,
                "check": "signature_verified_audit",
                "detail": f"Missing signature_verified audit_logs record for decision {decision_id}.",
            }
        )
    else:
        v_details = (
            verified_row[0] if isinstance(verified_row[0], dict) else json.loads(verified_row[0])
        )
        ok_audit = (
            v_details.get("success") is True
            and v_details.get("fingerprint") == cert_fp
            and v_details.get("manifest_sha256") == manifest_sha
            and v_details.get("signature_sha256") == signature_sha
            and v_details.get("algorithm") == "RSA-PSS/SHA-256"
            and bool(str(v_details.get("verifier", "")).strip())
        )
        if not ok_audit:
            failures.append(
                {
                    "decision_id": decision_id,
                    "lot_id": lot_id,
                    "check": "signature_verified_audit",
                    "detail": "signature_verified audit_logs fields mismatch stored decision artifacts.",
                }
            )

    # 4. Pure-Python RFC 8017 RSA-PSS (MGF1-SHA256, salt_len=32) cryptographic check
    if not verify_rsa_pss_sha256(cert_bytes, manifest_bytes, signature_bytes, salt_len=32):
        failures.append(
            {
                "decision_id": decision_id,
                "lot_id": lot_id,
                "check": "rsa_pss_crypto",
                "detail": "RSA-PSS (MGF1-SHA256, salt_len=32) signature verification failed.",
            }
        )

    return failures


def verify_restored_environment(
    backup_dir: Union[Path, str],
    target_db_config: DbConfig,
    target_storage_root: Union[Path, str],
    *,
    admin_db_config: Optional[DbConfig] = None,
    target_minio_config: Optional[MinioConfig] = None,
) -> VerificationReport:
    """Verify DB table counts, restored physical images (disk or MinIO), and RSA-PSS signatures."""
    backup_root = Path(backup_dir)
    manifest, _ = _load_and_validate_backup_manifest(backup_root)
    target_dbname = _validate_dbname(target_db_config.dbname, label="target_dbname")
    storage_root = Path(target_storage_root)
    resolved_storage = storage_root.resolve()
    target_minio_client = MinioEvidenceClient(target_minio_config) if target_minio_config is not None else None

    effective_admin = admin_db_config or resolve_admin_db_config(target_db_config)
    effective_admin = DbConfig(
        host=target_db_config.host or effective_admin.host,
        port=target_db_config.port or effective_admin.port,
        dbname=target_dbname,
        user=effective_admin.user,
        password=effective_admin.password,
        connect_timeout_s=target_db_config.connect_timeout_s,
    )

    warnings: list[str] = []
    manifest_ai_sha = manifest.get("khang_ai_manifest_sha256")
    local_ai_path = resolve_khang_manifest()
    if manifest_ai_sha and local_ai_path.is_file():
        actual_ai_sha = _compute_sha256_file(local_ai_path)
        if actual_ai_sha != str(manifest_ai_sha).lower():
            warnings.append(
                "Local khang_ai_manifest.json SHA-256 differs from backup manifest."
            )

    table_count_mismatches: list[dict[str, Any]] = []
    missing_objects: list[str] = []
    missing_set: set[str] = set()
    corrupted_objects: list[str] = []
    corrupted_set: set[str] = set()
    checked_image_keys: set[str] = set()
    signature_failures: list[dict[str, Any]] = []
    decisions_checked = 0

    def _record_missing(key: str) -> None:
        if key not in missing_set:
            missing_set.add(key)
            missing_objects.append(key)

    def _record_corrupted(key: str) -> None:
        if key not in corrupted_set:
            corrupted_set.add(key)
            corrupted_objects.append(key)

    def _check_disk_image(key: str, expected_sha: str, expected_size: Optional[int] = None) -> None:
        checked_image_keys.add(key)
        try:
            norm_rel, parts = _validate_relative_posix_path(key, label="object_key")
        except ValueError:
            _record_corrupted(key)
            return

        if target_minio_client is not None:
            status = target_minio_client.verify_object_sha256(norm_rel, expected_sha)
            if status == "matching":
                return
            if status == "missing":
                _record_missing(norm_rel)
            else:
                _record_corrupted(norm_rel)
            return

        try:
            candidate = _resolve_safe_child(
                storage_root, parts, check_existing_symlinks=storage_root.exists()
            )
        except ValueError:
            _record_corrupted(key)
            return

        if not candidate.is_file():
            _record_missing(norm_rel)
            return
        if expected_size is not None and candidate.stat().st_size != expected_size:
            _record_corrupted(norm_rel)
            return
        if _compute_sha256_file(candidate) != expected_sha.lower():
            _record_corrupted(norm_rel)

    # (a) Check 100% of files listed in backup_manifest.json["images"]
    for idx, entry in enumerate(manifest["images"]):
        if not isinstance(entry, dict):
            _record_corrupted(f"<invalid-entry-{idx}>")
            continue
        rel = str(entry.get("relative_path", ""))
        sha = str(entry.get("sha256", "")).strip().lower()
        size_val = entry.get("size_bytes")
        expected_size = int(size_val) if isinstance(size_val, int) else None
        _check_disk_image(rel, sha, expected_size=expected_size)

    with _open_readonly_or_admin_connection(target_db_config, effective_admin) as conn:
        actual_counts = _count_core_tables(conn)
        expected_counts: dict[str, Any] = manifest["table_counts"]
        for table in CORE_TABLES:
            exp = expected_counts.get(table)
            act = actual_counts.get(table)
            if exp != act:
                table_count_mismatches.append(
                    {"table": table, "expected": exp, "actual": act}
                )

        with conn.cursor() as cur:
            # (b) Check 100% of non-demo inspection_images records on disk
            cur.execute(
                "SELECT count(*) FROM agroscan.inspection_images WHERE object_key LIKE %s",
                (_DEMO_SEED_PREFIX + "%",),
            )
            demo_count = int(cur.fetchone()[0])
            if demo_count > 0:
                warnings.append(
                    f"Skipped physical disk check for {demo_count} seeded demo image row(s) matching '{_DEMO_SEED_PREFIX}%'."
                )

            cur.execute(
                """
                SELECT object_key, sha256
                FROM agroscan.inspection_images
                WHERE object_key NOT LIKE %s
                ORDER BY id
                """,
                (_DEMO_SEED_PREFIX + "%",),
            )
            for object_key, db_sha256 in cur.fetchall():
                _check_disk_image(str(object_key), str(db_sha256))

            # (c) Check every row in agroscan.lot_decisions
            cur.execute(
                """
                SELECT id, lot_id, reviewer_id, version, outcome, reason,
                       manifest_bytes, signature, certificate_der, signed_at
                FROM agroscan.lot_decisions
                ORDER BY id
                """
            )
            decision_rows = cur.fetchall()
            if not decision_rows:
                warnings.append("No lot_decisions rows found in target database.")
            for dec_row in decision_rows:
                decisions_checked += 1
                signature_failures.extend(_verify_single_decision(cur, dec_row))

        conn.rollback()

    passed = (
        not table_count_mismatches
        and not missing_objects
        and not corrupted_objects
        and not signature_failures
    )

    return VerificationReport(
        passed=passed,
        target_dbname=target_dbname,
        target_storage_root=(
            target_minio_config.safe_label()
            if target_minio_config is not None
            else str(resolved_storage)
        ),
        table_counts_checked=len(CORE_TABLES),
        table_count_mismatches=table_count_mismatches,
        images_checked=len(checked_image_keys),
        missing_objects=missing_objects,
        corrupted_objects=corrupted_objects,
        decisions_checked=decisions_checked,
        signature_failures=signature_failures,
        warnings=warnings,
        storage_backend="minio" if target_minio_config is not None else "local_smb",
        target_minio_bucket=target_minio_config.bucket if target_minio_config is not None else None,
    )
