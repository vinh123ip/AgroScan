"""Windows Share (SMB) & Local Fallback Storage Service for Evidence Images (T2.6, D-018, D-028).

Handles saving and resolving evidence images directly to a Windows SMB network share
(e.g. ``\\\\192.168.1.10\\AgroScan_Data`` or ``\\\\SERVER_IP\\AgroScan_Data``) while storing
only the POSIX relative path in PostgreSQL. Transparently falls back to local
``captures/`` storage when the network share is unconfigured or offline, and provides
a synchronization utility to push offline captures to the SMB share once reconnected.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import time
from typing import Any, Optional, Union

from agroscan.services.app_settings import AppSettings, ConnectionSettings
from agroscan.services.minio_storage_service import (
    MinioConfig,
    MinioEvidenceClient,
    MinioStorageError,
    resolve_minio_config,
    validate_object_key,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
LOCAL_CAPTURES_DIR = REPO_ROOT / "captures"

_PLACEHOLDER_PREFIXES = ("\\\\server_ip\\", "//server_ip/")


@dataclass(frozen=True)
class StorageProbeResult:
    ok: bool
    is_smb: bool
    resolved_path: str
    latency_ms: int
    message: str
    backend: str = "local_smb"


def normalize_storage_path(raw_path: str) -> str:
    """Normalize slash direction for UNC / Windows paths while preserving UNC prefix."""
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("//"):
        return "\\\\" + cleaned[2:].replace("/", "\\")
    if cleaned.startswith("\\\\"):
        return "\\\\" + cleaned[2:].replace("/", "\\")
    return cleaned


def is_smb_unc_path(raw_path: str) -> bool:
    """Return True if ``raw_path`` is a Windows UNC share path (``\\\\HOST\\Share...``)."""
    norm = normalize_storage_path(raw_path)
    return norm.startswith("\\\\") and len(norm.strip("\\").split("\\")) >= 2


def is_placeholder_smb_path(raw_path: str) -> bool:
    """Return True if ``raw_path`` is empty or uses the unconfigured ``SERVER_IP`` placeholder."""
    norm = normalize_storage_path(raw_path).lower()
    if not norm:
        return True
    return any(norm.startswith(p.replace("/", "\\")) for p in _PLACEHOLDER_PREFIXES)


def probe_storage_access(path_or_settings: Union[str, Path, AppSettings, ConnectionSettings]) -> StorageProbeResult:
    """Verify whether the configured storage directory (SMB or local) is reachable and writable."""
    started = time.perf_counter()
    if isinstance(path_or_settings, AppSettings):
        raw = path_or_settings.load().storage_path
    elif isinstance(path_or_settings, ConnectionSettings):
        raw = path_or_settings.storage_path
    else:
        raw = str(path_or_settings)

    norm = normalize_storage_path(raw)
    smb = is_smb_unc_path(norm)
    if not norm:
        return StorageProbeResult(False, False, "", 0, "Storage path is empty.")
    if is_placeholder_smb_path(norm):
        return StorageProbeResult(
            False,
            smb,
            norm,
            0,
            "Storage path uses placeholder SERVER_IP. Enter a real LAN IP or local folder.",
        )

    target = Path(norm)
    try:
        target.mkdir(parents=True, exist_ok=True)
        if not target.is_dir():
            latency = max(1, int((time.perf_counter() - started) * 1000))
            return StorageProbeResult(
                False, smb, str(target), latency, f"Target is not a reachable folder: {target}"
            )
        with tempfile.NamedTemporaryFile(dir=target, prefix=".agroscan_smb_test_", delete=True) as tmp:
            tmp.write(b"agroscan-ok")
            tmp.flush()
        latency = max(1, int((time.perf_counter() - started) * 1000))
        kind = "SMB network share" if smb else "Local/Mapped folder"
        return StorageProbeResult(
            True,
            smb,
            str(target),
            latency,
            f"{kind} is reachable and writable ({latency} ms).",
        )
    except OSError as exc:
        latency = max(1, int((time.perf_counter() - started) * 1000))
        return StorageProbeResult(
            False,
            smb,
            norm,
            latency,
            f"Cannot write to {norm} — {exc}",
        )


def probe_minio_access(
    settings_or_config: Optional[Union[AppSettings, ConnectionSettings, MinioConfig]] = None,
    *,
    timeout_s: float = 3.0,
) -> StorageProbeResult:
    """Verify whether the configured MinIO S3 server and bucket are reachable."""
    try:
        cfg = (
            settings_or_config
            if isinstance(settings_or_config, MinioConfig)
            else resolve_minio_config(settings_or_config)
        )
        client = MinioEvidenceClient(cfg)
        ok, latency_ms, msg = client.probe(timeout_s=timeout_s)
        return StorageProbeResult(
            ok=ok,
            is_smb=False,
            resolved_path=cfg.safe_label(),
            latency_ms=latency_ms,
            message=msg,
            backend="minio",
        )
    except Exception as exc:  # noqa: BLE001
        return StorageProbeResult(
            ok=False,
            is_smb=False,
            resolved_path="",
            latency_ms=0,
            message=f"Invalid MinIO configuration — {exc}",
            backend="minio",
        )


class StorageService:
    """Unified SMB/local & MinIO S3 storage manager for evidence images."""

    def __init__(
        self,
        settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
        local_fallback_dir: Optional[Union[Path, str]] = None,
        minio_config: Optional[MinioConfig] = None,
    ) -> None:
        self._settings = settings
        self._minio_config_override = minio_config
        self._fallback_dir = (
            Path(local_fallback_dir) if local_fallback_dir is not None else LOCAL_CAPTURES_DIR
        )
        self._fallback_dir.mkdir(parents=True, exist_ok=True)
        self._minio_cache_dir = self._fallback_dir / ".minio_cache"

    def backend_mode(self) -> str:
        """Return active storage backend: ``'minio'`` or ``'local_smb'``."""
        if self._minio_config_override is not None:
            return "minio"
        env_backend = os.environ.get("AGROSCAN_STORAGE_BACKEND", "").strip().lower()
        if env_backend in ("minio", "local_smb"):
            return env_backend
        if isinstance(self._settings, AppSettings):
            return self._settings.load().storage_backend
        if isinstance(self._settings, ConnectionSettings):
            return "minio" if self._settings.storage_backend == "minio" else "local_smb"
        return "local_smb"

    def minio_client(self) -> MinioEvidenceClient:
        cfg = self._minio_config_override or resolve_minio_config(self._settings)
        return MinioEvidenceClient(cfg)

    def configured_path(self) -> str:
        env_override = os.environ.get("AGROSCAN_STORAGE_PATH", "").strip()
        if env_override and not is_placeholder_smb_path(env_override):
            return normalize_storage_path(env_override)
        if isinstance(self._settings, AppSettings):
            return normalize_storage_path(self._settings.load().storage_path)
        if isinstance(self._settings, ConnectionSettings):
            return normalize_storage_path(self._settings.storage_path)
        return ""

    def active_root(self) -> tuple[Path, bool]:
        """Return ``(active_directory, using_primary_configured_share)``."""
        cfg_path = self.configured_path()
        if cfg_path and not is_placeholder_smb_path(cfg_path):
            try:
                target = Path(cfg_path)
                target.mkdir(parents=True, exist_ok=True)
                return target, True
            except OSError:
                pass
        self._fallback_dir.mkdir(parents=True, exist_ok=True)
        return self._fallback_dir, False

    def save_bytes(
        self,
        raw_bytes: bytes,
        relative_path: Union[str, Path],
        mirror_to_local: bool = True,
        *,
        sha256: Optional[str] = None,
        content_type: str = "image/png",
        metadata: Optional[dict[str, Any]] = None,
    ) -> Path:
        """Write ``raw_bytes`` to MinIO (fail-closed) or SMB/local fallback without overwriting."""
        if self.backend_mode() == "minio":
            rel_key = validate_object_key(str(relative_path).replace("\\", "/").lstrip("/"))
            digest = (sha256 or hashlib.sha256(raw_bytes).hexdigest()).strip().lower()
            client = self.minio_client()
            client.put_immutable_bytes(
                rel_key,
                raw_bytes,
                sha256=digest,
                content_type=content_type,
                metadata=metadata,
            )
            cache_path = self._minio_cache_dir / Path(rel_key)
            if mirror_to_local:
                try:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    if not cache_path.exists():
                        cache_path.write_bytes(raw_bytes)
                except OSError:
                    pass
            return cache_path

        rel = Path(str(relative_path).lstrip("/\\"))
        root, is_primary = self.active_root()
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw_bytes)

        # Keep a local cache mirror when writing to a remote SMB share for fast LAN viewing
        if is_primary and mirror_to_local and root.resolve() != self._fallback_dir.resolve():
            try:
                local_copy = self._fallback_dir / rel
                local_copy.parent.mkdir(parents=True, exist_ok=True)
                if not local_copy.exists():
                    local_copy.write_bytes(raw_bytes)
            except OSError:
                pass
        return target

    def resolve_file(
        self,
        relative_path: Union[str, Path],
        *,
        expected_sha256: Optional[str] = None,
    ) -> Optional[Path]:
        """Resolve a stored POSIX relative path against MinIO, SMB primary root, and local fallback."""
        rel_str = str(relative_path).strip()
        if not rel_str:
            return None
        direct = Path(rel_str)
        if direct.is_absolute() and direct.is_file():
            return direct

        rel_posix = rel_str.replace("\\", "/").lstrip("/")
        if self.backend_mode() == "minio":
            try:
                clean_key = validate_object_key(rel_posix)
            except ValueError:
                return None
            cache_candidate = self._minio_cache_dir / Path(clean_key)
            if cache_candidate.is_file():
                if expected_sha256 is None:
                    return cache_candidate
                actual = hashlib.sha256(cache_candidate.read_bytes()).hexdigest()
                if actual == expected_sha256.strip().lower():
                    return cache_candidate
            try:
                self.minio_client().download_to_path_verified(
                    clean_key, cache_candidate, expected_sha256=expected_sha256
                )
                return cache_candidate if cache_candidate.is_file() else None
            except (FileNotFoundError, MinioStorageError, ValueError, OSError):
                return None

        rel = Path(rel_str.lstrip("/\\"))
        root, _ = self.active_root()
        primary_candidate = root / rel
        if primary_candidate.is_file():
            return primary_candidate

        fallback_candidate = self._fallback_dir / rel
        if fallback_candidate.is_file():
            return fallback_candidate
        return None

    def read_bytes(
        self,
        relative_path: Union[str, Path],
        *,
        bypass_cache: bool = False,
    ) -> Optional[bytes]:
        """Read raw bytes for ``relative_path``, optionally bypassing local cache on MinIO."""
        rel_str = str(relative_path).strip()
        if not rel_str:
            return None
        if self.backend_mode() == "minio":
            try:
                clean_key = validate_object_key(rel_str.replace("\\", "/").lstrip("/"))
            except ValueError:
                return None
            if not bypass_cache:
                cached = self._minio_cache_dir / Path(clean_key)
                if cached.is_file():
                    return cached.read_bytes()
            try:
                return self.minio_client().get_bytes(clean_key)
            except (FileNotFoundError, MinioStorageError, OSError):
                return None
        path = self.resolve_file(rel_str)
        return path.read_bytes() if path is not None and path.is_file() else None

    def sync_local_to_primary(self) -> tuple[int, int]:
        """Copy any offline evidence files from local ``captures/`` to the configured SMB share.

        Returns:
            ``(copied_count, skipped_or_failed_count)``
        """
        cfg_path = self.configured_path()
        if not cfg_path or is_placeholder_smb_path(cfg_path):
            return 0, 0
        primary_root = Path(cfg_path)
        try:
            primary_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            return 0, 0

        if primary_root.resolve() == self._fallback_dir.resolve():
            return 0, 0

        copied = 0
        skipped = 0
        for src_file in self._fallback_dir.rglob("*"):
            if not src_file.is_file() or src_file.name.startswith("."):
                continue
            rel = src_file.relative_to(self._fallback_dir)
            dst_file = primary_root / rel
            if dst_file.exists():
                skipped += 1
                continue
            try:
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)
                copied += 1
            except OSError:
                skipped += 1
        return copied, skipped

