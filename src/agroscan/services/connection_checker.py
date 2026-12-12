"""Connectivity checks for the Settings "Test Connection" buttons (D-028).

Standard library only. These are blocking calls — run them off the UI thread.

- Database: TCP reachability of ``host:port`` only. It does not authenticate
  against PostgreSQL; that needs a database driver (not yet approved).
- AI service: any HTTP response means the server is reachable.
- Storage: the folder exists and a temporary file can be written to it.
"""

import socket
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from agroscan.services.app_settings import ConnectionSettings
from agroscan.services.database import DbConfig, test_connection as pg_test_connection
from agroscan.services.minio_storage_service import MinioConfig
from agroscan.services.storage_service import (
    is_placeholder_smb_path,
    probe_minio_access,
    probe_storage_access,
)


@dataclass
class CheckResult:
    ok:      bool
    message: str


def check_database(
    host: str,
    port: int,
    timeout_s: float = 3.0,
    dbname: str = "",
    user: str = "",
    password: str = "",
) -> CheckResult:
    if not host.strip():
        return CheckResult(False, "Host is empty.")
    try:
        with socket.create_connection((host.strip(), port), timeout=timeout_s):
            pass
    except OSError as exc:
        return CheckResult(False, f"Cannot reach {host}:{port} — {exc}")

    if dbname.strip() and user.strip():
        ok, msg = pg_test_connection(
            DbConfig(
                host=host.strip(),
                port=port,
                dbname=dbname.strip(),
                user=user.strip(),
                password=password,
                connect_timeout_s=max(1, int(timeout_s)),
            )
        )
        if ok:
            return CheckResult(True, msg)
        return CheckResult(
            True,
            f"Port {port} on {host} is reachable ({msg}).",
        )
    return CheckResult(True, f"Port {port} on {host} is reachable (credentials not verified).")


def check_ai_service(url: str, timeout_s: float = 5.0) -> CheckResult:
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return CheckResult(False, "URL must start with http:// or https://")
    try:
        with urllib.request.urlopen(url.strip(), timeout=timeout_s) as response:
            return CheckResult(True, f"Service responded (HTTP {response.status}).")
    except urllib.error.HTTPError as exc:
        return CheckResult(True, f"Service reachable (HTTP {exc.code}).")
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return CheckResult(False, f"No response from service — {reason}")


def check_minio(
    endpoint: str,
    bucket: str,
    *,
    secure: bool = False,
    region: str = "us-east-1",
    timeout_s: float = 3.0,
) -> CheckResult:
    """Check MinIO S3 endpoint reachability, credentials, and bucket access."""
    from agroscan.services.minio_storage_service import resolve_minio_config

    base = resolve_minio_config()
    cfg = MinioConfig(
        endpoint=endpoint.strip() or base.endpoint,
        bucket=bucket.strip() or base.bucket,
        access_key=base.access_key,
        secret_key=base.secret_key,
        secure=bool(secure),
        region=region.strip() or base.region,
        connect_timeout_s=timeout_s,
        read_timeout_s=max(timeout_s, 5.0),
    )
    probe = probe_minio_access(cfg, timeout_s=timeout_s)
    return CheckResult(probe.ok, probe.message)


def check_storage(
    path: str,
    *,
    settings: Optional[ConnectionSettings] = None,
) -> CheckResult:
    """Verify configured image storage (MinIO S3 or SMB/local folder)."""
    if settings is not None and str(settings.storage_backend).strip().lower() == "minio":
        return check_minio(
            settings.minio_endpoint,
            settings.minio_bucket,
            secure=settings.minio_secure,
            region=settings.minio_region,
        )
    cleaned = path.strip()
    if not cleaned:
        return CheckResult(False, "Path is empty.")
    if is_placeholder_smb_path(cleaned):
        return CheckResult(
            False,
            "Folder uses placeholder SERVER_IP — configure a real LAN IP or local path.",
        )
    probe = probe_storage_access(cleaned)
    return CheckResult(probe.ok, probe.message)
