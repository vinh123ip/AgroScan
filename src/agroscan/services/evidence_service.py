"""Evidence image capture, disk persistence, and SHA-256 hashing service (T1.6, D-008, D-018, D-026).

Responsibilities:
1. Encode raw captured frames (`QImage` or raw image bytes) into lossless PNG bytes
   BEFORE any detection bounding boxes or UI overlays are drawn.
2. Compute a 64-character lowercase hexadecimal SHA-256 digest on the exact raw bytes.
3. Persist the raw image file to the configured storage root (SMB share when reachable,
   falling back to the local ``captures/`` directory) without ever overwriting existing
   evidence files (D-008).
4. Return a populated ``EvidenceImage`` domain object (`relative_path`, `sha256`,
   `captured_at`, `is_auto_capture`) ready for PostgreSQL persistence.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import os
from pathlib import Path
import re
from typing import Literal, Optional, Union

from PySide6.QtCore import QBuffer, QByteArray, QIODevice
from PySide6.QtGui import QImage

from agroscan.models.inspection_models import BoxZone, EvidenceImage
from agroscan.services.app_settings import AppSettings, ConnectionSettings
from agroscan.services.minio_storage_service import (
    MinioImmutableConflictError,
    MinioStorageError,
    resolve_minio_config,
    MinioEvidenceClient,
)
from agroscan.services.storage_service import StorageService

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CAPTURES_DIR = REPO_ROOT / "captures"
MINIO_CACHE_DIR = DEFAULT_CAPTURES_DIR / ".minio_cache"

_PLACEHOLDER_HOSTS = ("\\\\server_ip\\", "//server_ip/")
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")
EvidenceIntegrityStatus = Literal["matching", "missing", "mismatch", "unreachable", "unsaved"]

# Workstation settings used when a caller (e.g. a thumbnail widget) does not pass any.
_default_settings: Optional[Union[AppSettings, ConnectionSettings]] = None


def configure_evidence_storage(
    settings: Optional[Union[AppSettings, ConnectionSettings]],
) -> None:
    """Set (or clear with ``None``) the settings used to locate evidence files by default.

    ``MainWindow`` calls this so every page resolves ``relative_path`` against the
    storage path configured on the Settings screen (D-018, D-028).
    """
    global _default_settings
    _default_settings = settings


def compute_sha256(raw_bytes: bytes) -> str:
    """Return the 64-character lowercase hex SHA-256 digest of ``raw_bytes``."""
    if not isinstance(raw_bytes, (bytes, bytearray, memoryview)):
        raise TypeError("raw_bytes must be a bytes-like object.")
    return hashlib.sha256(raw_bytes).hexdigest()


def encode_qimage_bytes(image: QImage, image_format: str = "PNG") -> bytes:
    """Serialize a ``QImage`` into raw image file bytes (default: lossless PNG)."""
    if image.isNull():
        raise ValueError("Cannot encode a null QImage.")
    byte_array = QByteArray()
    buffer = QBuffer(byte_array)
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
        raise RuntimeError("Failed to open QBuffer for encoding QImage.")
    try:
        ok = image.save(buffer, image_format)
    finally:
        buffer.close()
    if not ok or byte_array.isEmpty():
        raise RuntimeError(f"Failed to encode QImage as {image_format}.")
    return bytes(byte_array.data())


def _is_placeholder_storage_path(raw_path: str) -> bool:
    cleaned = raw_path.strip()
    if not cleaned:
        return True
    lowered = cleaned.lower().replace("/", "\\")
    return any(lowered.startswith(prefix.replace("/", "\\")) for prefix in _PLACEHOLDER_HOSTS)


def resolve_storage_root(
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
    storage_root: Optional[Union[Path, str]] = None,
    fallback_dir: Optional[Union[Path, str]] = None,
) -> Path:
    """Resolve the active directory where evidence images are stored.

    Priority:
    1. Explicit ``storage_root`` parameter if provided.
    2. ``AGROSCAN_STORAGE_PATH`` environment variable if set.
    3. ``storage_path`` from ``settings`` if it is not the default ``\\\\SERVER_IP\\...``
       placeholder and can be created/accessed.
    4. ``fallback_dir`` (defaults to ``<repo_root>/captures``).
    """
    if storage_root is not None and str(storage_root).strip():
        target = Path(storage_root)
        target.mkdir(parents=True, exist_ok=True)
        return target

    env_path = os.environ.get("AGROSCAN_STORAGE_PATH", "").strip()
    if env_path and not _is_placeholder_storage_path(env_path):
        try:
            target = Path(env_path)
            target.mkdir(parents=True, exist_ok=True)
            return target
        except OSError:
            pass

    configured = ""
    effective_settings = settings if settings is not None else _default_settings
    if isinstance(effective_settings, AppSettings):
        configured = effective_settings.load().storage_path
    elif isinstance(effective_settings, ConnectionSettings):
        configured = effective_settings.storage_path

    if configured and not _is_placeholder_storage_path(configured):
        try:
            target = Path(configured)
            target.mkdir(parents=True, exist_ok=True)
            return target
        except OSError:
            pass

    fallback = Path(fallback_dir) if fallback_dir is not None else DEFAULT_CAPTURES_DIR
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _sanitize_token(value: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", value.strip())
    return cleaned.strip("_") or "session"


def resolve_storage_backend(
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
    storage_root: Optional[Union[Path, str]] = None,
) -> str:
    """Resolve active evidence backend: ``'minio'`` or ``'local_smb'``.

    Passing an explicit ``storage_root`` always forces ``'local_smb'`` so isolated
    unit tests using temporary directories remain deterministic regardless of ``.env``.
    """
    if storage_root is not None and str(storage_root).strip():
        return "local_smb"
    env_backend = os.environ.get("AGROSCAN_STORAGE_BACKEND", "").strip().lower()
    if env_backend in ("minio", "local_smb"):
        return env_backend
    effective_settings = settings if settings is not None else _default_settings
    if isinstance(effective_settings, AppSettings):
        return effective_settings.load().storage_backend
    if isinstance(effective_settings, ConnectionSettings):
        return "minio" if effective_settings.storage_backend == "minio" else "local_smb"
    return "local_smb"


def _mime_for_format(ext: str) -> str:
    lowered = ext.strip().lower()
    if lowered in ("jpg", "jpeg"):
        return "image/jpeg"
    if lowered == "webp":
        return "image/webp"
    return "image/png"


def capture_and_save_evidence(
    raw_image: Union[QImage, bytes, bytearray],
    session_id: str,
    sequence: int = 1,
    is_auto_capture: bool = False,
    captured_at: Optional[datetime] = None,
    storage_root: Optional[Union[Path, str]] = None,
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
    image_format: str = "PNG",
    zone: Optional[BoxZone] = None,
    batch_no: int = 1,
    is_count_image: bool = False,
    coverage_note: str = "",
    *,
    usage_context: str = "operational",
    source_kind: str = "camera",
    model_version: str = "",
    profile_version: str = "",
) -> EvidenceImage:
    """Hash raw image bytes with SHA-256 and write the unannotated file to MinIO or disk.

    In ``'minio'`` mode, uploads fail-closed to MinIO S3 (raising ``MinioStorageError`` on
    outage/error so the caller blocks submission) and never overwrite existing object keys.
    """
    timestamp = captured_at or datetime.now()
    if isinstance(raw_image, QImage):
        raw_bytes = encode_qimage_bytes(raw_image, image_format=image_format)
        ext = image_format.lower()
    elif isinstance(raw_image, (bytes, bytearray)):
        if len(raw_image) == 0:
            raise ValueError("Cannot save empty raw_image bytes.")
        raw_bytes = bytes(raw_image)
        ext = image_format.lower()
    else:
        raise TypeError("raw_image must be a QImage or bytes.")

    digest = compute_sha256(raw_bytes)
    date_folder = timestamp.strftime("%Y-%m-%d")
    safe_session = _sanitize_token(session_id)
    time_token = timestamp.strftime("%H%M%S_%f")[:10]
    seq_num = max(1, int(sequence))
    seq_batch = max(1, int(batch_no))
    effective_settings = settings if settings is not None else _default_settings
    backend = resolve_storage_backend(settings=effective_settings, storage_root=storage_root)

    if backend == "minio":
        usage_norm = "demo" if str(usage_context).strip().lower() == "demo" else "operational"
        src_norm = "imported_image" if str(source_kind).strip().lower() == "imported_image" else "camera"
        cfg = resolve_minio_config(effective_settings)
        client = MinioEvidenceClient(cfg)
        base_stem = f"b{seq_batch:02d}_ev{seq_num:02d}_{time_token}_{digest[:8]}"
        prefix = f"originals/{usage_norm}/{date_folder}/{safe_session}"
        meta = {
            "session-id": safe_session,
            "batch-no": seq_batch,
            "sequence": seq_num,
            "source-kind": src_norm,
            "usage-context": usage_norm,
            "captured-at": timestamp.isoformat(timespec="seconds"),
            "is-count-image": bool(is_count_image),
            "model-version": model_version,
            "profile-version": profile_version,
        }
        collision_idx = 2
        candidate_key = f"{prefix}/{base_stem}.{ext}"
        while True:
            try:
                put_res = client.put_immutable_bytes(
                    candidate_key,
                    raw_bytes,
                    sha256=digest,
                    content_type=_mime_for_format(ext),
                    metadata=meta,
                )
                break
            except MinioImmutableConflictError:
                candidate_key = f"{prefix}/{base_stem}_{collision_idx}.{ext}"
                collision_idx += 1

        # Mirror local read-through cache for fast PySide6 thumbnail & PDF rendering.
        try:
            cache_file = MINIO_CACHE_DIR / Path(put_res.object_key)
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            if not cache_file.exists():
                cache_file.write_bytes(raw_bytes)
        except OSError:
            pass

        return EvidenceImage(
            captured_at=timestamp,
            is_auto_capture=is_auto_capture,
            relative_path=put_res.object_key,
            sha256=digest,
            source_kind=src_norm,
            demo_image=(usage_norm == "demo"),
            model_file=model_version,
            zone=zone,
            batch_no=seq_batch,
            is_count_image=bool(is_count_image),
            coverage_note=coverage_note,
            storage_backend="minio",
            minio_version_id=put_res.version_id,
        )

    root = resolve_storage_root(settings=effective_settings, storage_root=storage_root)
    rel_dir = Path(date_folder) / safe_session
    abs_dir = root / rel_dir
    abs_dir.mkdir(parents=True, exist_ok=True)

    base_stem = f"ev_{seq_num:02d}_{time_token}_{digest[:8]}"
    candidate_name = f"{base_stem}.{ext}"
    abs_path = abs_dir / candidate_name

    # D-008: Never overwrite an existing evidence file
    collision_idx = 2
    while True:
        try:
            stream = abs_path.open("xb")
        except FileExistsError:
            candidate_name = f"{base_stem}_{collision_idx}.{ext}"
            abs_path = abs_dir / candidate_name
            collision_idx += 1
            continue
        try:
            with stream:
                stream.write(raw_bytes)
        except OSError:
            abs_path.unlink(missing_ok=True)
            raise
        break

    rel_posix = (rel_dir / candidate_name).as_posix()
    return EvidenceImage(
        captured_at=timestamp,
        is_auto_capture=is_auto_capture,
        relative_path=rel_posix,
        sha256=digest,
        zone=zone,
        batch_no=seq_batch,
        is_count_image=bool(is_count_image),
        coverage_note=coverage_note,
        storage_backend="local_smb",
    )


def _derive_annotated_key(original_key: str, ext: str = "png") -> str:
    clean = original_key.strip().replace("\\", "/").lstrip("/")
    if clean.startswith("originals/"):
        tail = clean[len("originals/"):]
    else:
        tail = clean or "evidence"
    stem = tail.rsplit(".", 1)[0]
    return f"annotated/{stem}_annot.{ext.lower()}"


def save_annotated_derivative(
    annotated_image: Union[QImage, bytes, bytearray],
    original_item: EvidenceImage,
    *,
    storage_root: Optional[Union[Path, str]] = None,
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
    image_format: str = "PNG",
) -> str:
    """Persist an annotated derivative image under a separate key without mutating original evidence."""
    if isinstance(annotated_image, QImage):
        raw_bytes = encode_qimage_bytes(annotated_image, image_format=image_format)
        ext = image_format.lower()
    elif isinstance(annotated_image, (bytes, bytearray)) and len(annotated_image) > 0:
        raw_bytes = bytes(annotated_image)
        ext = image_format.lower()
    else:
        raise ValueError("annotated_image must be a non-null QImage or non-empty bytes.")

    annot_sha = compute_sha256(raw_bytes)
    effective_settings = settings if settings is not None else _default_settings
    backend = resolve_storage_backend(settings=effective_settings, storage_root=storage_root)
    if backend != "minio" and original_item.storage_backend == "minio" and storage_root is None:
        backend = "minio"

    base_key = _derive_annotated_key(original_item.relative_path, ext=ext)
    if backend == "minio":
        cfg = resolve_minio_config(effective_settings)
        client = MinioEvidenceClient(cfg)
        stem, suffix = base_key.rsplit(".", 1)
        candidate = base_key
        idx = 2
        while True:
            try:
                put_res = client.put_immutable_bytes(
                    candidate,
                    raw_bytes,
                    sha256=annot_sha,
                    content_type=_mime_for_format(ext),
                    metadata={
                        "kind": "annotated_derivative",
                        "original-object-key": original_item.relative_path,
                        "original-sha256": original_item.sha256,
                    },
                )
                break
            except MinioImmutableConflictError:
                candidate = f"{stem}_{idx}.{suffix}"
                idx += 1
        try:
            cache_file = MINIO_CACHE_DIR / Path(put_res.object_key)
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_bytes(raw_bytes)
        except OSError:
            pass
        original_item.annotated_key = put_res.object_key
        return put_res.object_key

    root = resolve_storage_root(settings=effective_settings, storage_root=storage_root)
    abs_path = root / Path(base_key)
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    stem_path = abs_path.stem
    collision_idx = 2
    final_key = base_key
    while True:
        try:
            stream = abs_path.open("xb")
        except FileExistsError:
            final_name = f"{stem_path}_{collision_idx}.{ext}"
            abs_path = abs_path.with_name(final_name)
            final_key = (Path(base_key).parent / final_name).as_posix()
            collision_idx += 1
            continue
        with stream:
            stream.write(raw_bytes)
        break
    original_item.annotated_key = final_key
    return final_key


def resolve_evidence_path(
    item: Union[EvidenceImage, str],
    storage_root: Optional[Union[Path, str]] = None,
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
    *,
    use_annotated: bool = False,
) -> Optional[Path]:
    """Locate an evidence image file on disk or fetch from MinIO into local read cache."""
    if isinstance(item, EvidenceImage):
        rel = (item.annotated_key if use_annotated else item.relative_path).strip()
        expected_sha = None if use_annotated else (item.sha256.strip().lower() or None)
        item_backend = item.storage_backend
    else:
        rel = str(item).strip()
        expected_sha = None
        item_backend = "local_smb"
    if not rel:
        return None

    direct = Path(rel)
    if direct.is_absolute() and direct.is_file():
        return direct

    effective_settings = settings if settings is not None else _default_settings
    backend = resolve_storage_backend(settings=effective_settings, storage_root=storage_root)
    if backend != "minio" and item_backend == "minio" and storage_root is None:
        backend = "minio"

    if backend == "minio":
        service = StorageService(settings=effective_settings, local_fallback_dir=DEFAULT_CAPTURES_DIR)
        cached = service.resolve_file(rel, expected_sha256=expected_sha)
        if cached is not None:
            return cached

    root = resolve_storage_root(settings=effective_settings, storage_root=storage_root)
    candidate = root / Path(rel)
    if candidate.is_file():
        return candidate

    fallback_candidate = DEFAULT_CAPTURES_DIR / Path(rel)
    if fallback_candidate.is_file():
        return fallback_candidate

    return None


def verify_evidence_status(
    item: EvidenceImage,
    storage_root: Optional[Union[Path, str]] = None,
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
) -> EvidenceIntegrityStatus:
    """Verify integrity and return ``matching | missing | mismatch | unreachable | unsaved``."""
    if not item.sha256 or not item.relative_path:
        return "unsaved"

    effective_settings = settings if settings is not None else _default_settings
    backend = resolve_storage_backend(settings=effective_settings, storage_root=storage_root)
    if backend != "minio" and item.storage_backend == "minio" and storage_root is None:
        backend = "minio"

    if backend == "minio":
        try:
            cfg = resolve_minio_config(effective_settings)
            client = MinioEvidenceClient(cfg)
            return client.verify_object_sha256(item.relative_path, item.sha256)
        except Exception:  # noqa: BLE001
            return "unreachable"

    path = resolve_evidence_path(item, storage_root=storage_root, settings=effective_settings)
    if path is None or not path.is_file():
        return "missing"
    actual_sha256 = compute_sha256(path.read_bytes())
    return "matching" if actual_sha256.lower() == item.sha256.strip().lower() else "mismatch"


def verify_evidence_integrity(
    item: EvidenceImage,
    storage_root: Optional[Union[Path, str]] = None,
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
) -> bool:
    """Verify that the evidence object/file exists and matches ``item.sha256``."""
    return (
        verify_evidence_status(item, storage_root=storage_root, settings=settings)
        == "matching"
    )


def load_evidence_qimage(
    item: Union[EvidenceImage, str],
    storage_root: Optional[Union[Path, str]] = None,
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
    *,
    use_annotated: bool = False,
) -> Optional[QImage]:
    """Load an ``EvidenceImage`` (original or annotated) as a ``QImage`` if present."""
    path = resolve_evidence_path(
        item,
        storage_root=storage_root,
        settings=settings,
        use_annotated=use_annotated,
    )
    if path is None:
        return None
    img = QImage(str(path))
    return img if not img.isNull() else None

