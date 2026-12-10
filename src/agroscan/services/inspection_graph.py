"""LangGraph inspection orchestration and idempotent review handoff (BL-03 / 3.3.5.3).

Orchestrates the 5-stage AgroScan box inspection workflow without any Qt widget
dependency:
1. ``container_precheck``  — advisory ResNet18 container/product verification.
2. ``yolo_detect``         — product-specific ONNX detection (or safe skip on unsupported).
3. ``rule_assess``         — deterministic Python rule-engine assessment.
4. ``vlm_deep_analysis``   — conditional Qwen-VL advisory analysis via ``should_run_vlm``.
5. ``checkpoint_handoff``  — finalizes JSON-serializable ``checkpoint`` payload.

Supports real ``langgraph.graph.StateGraph`` execution, an identical pure-Python
``_SequentialFallbackGraph`` fallback, checkpoint resume without re-running
completed stages, and ``AsyncReviewHandoffCoordinator`` for idempotent
``Pending Review`` submission and immediate next-box opening.
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import math
from pathlib import Path
import socket
import threading
import time
from typing import Any, Callable, Optional, Sequence, TypedDict, Union
import uuid

import numpy as np
from PySide6.QtGui import QImage

from agroscan.models.inspection_models import (
    AiRecommendation,
    AuditEvent,
    BoxCode,
    DetectedUnit,
    DetectionResult,
    EvidenceImage,
    InspectionRecord,
    InspectionSession,
    Order,
    Product,
    QualityAssessmentResult,
)
from agroscan.models.vlm_models import (
    SCHEMA_VERSION as VLM_SCHEMA_VERSION,
    VlmAnalysis,
    VlmErrorCode,
    VlmSchemaError,
    parse_vlm_response,
)
from agroscan.services import rule_engine, vlm_client
from agroscan.services.app_settings import AppSettings, ConnectionSettings
from agroscan.services.container_classifier import ContainerCheckResult
from agroscan.services.khang_ai_adapter import (
    KhangAiAdapter,
    _get_product_detectors,
    _resolve_manifest_relative,
    build_detector_binding,
    load_khang_manifest,
    resolve_khang_manifest,
)
from agroscan.services.yolo_engine import BoundingBox, YoloEngine, YoloInferenceOutput

CHECKPOINT_SCHEMA_VERSION = "agroscan.langgraph.v1"

NODE_ORDER: tuple[str, ...] = (
    "container_precheck",
    "yolo_detect",
    "rule_assess",
    "vlm_deep_analysis",
    "checkpoint_handoff",
)

ROUTE_TRACE_KEYS: tuple[str, ...] = (
    "node",
    "status",
    "duration_ms",
    "model_file",
    "model_sha256",
    "prompt_version",
    "detail",
)

CHECKPOINT_KEYS: tuple[str, ...] = (
    "schema_version",
    "execution_id",
    "operation_id",
    "attempt_no",
    "batch_no",
    "box_code",
    "declared_product",
    "phase",
    "last_completed_node",
    "last_successful_stage",
    "route_trace",
    "node_versions",
    "container_check",
    "detection",
    "assessment",
    "vlm_analysis",
    "handoff_status",
    "workstation_released",
    "error",
)

_SUPPORTED_PRODUCTS = frozenset({"apple", "orange", "banana"})
_VALID_TRACE_STATUSES = frozenset({"ok", "skipped", "error", "review_required"})
_SHA_CACHE_LOCK = threading.Lock()
_SHA_CACHE: dict[tuple[str, int, int], str] = {}


class InspectionGraphState(TypedDict, total=False):
    """Typed graph state combining JSON-serializable checkpoint fields and runtime objects."""

    # JSON-serializable checkpoint fields
    schema_version: str
    execution_id: str
    operation_id: str
    attempt_no: int
    batch_no: int
    box_code: str
    declared_product: str
    phase: str
    last_completed_node: Optional[str]
    last_successful_stage: Optional[str]
    route_trace: list[dict[str, Any]]
    node_versions: dict[str, dict[str, Any]]
    container_check: Optional[dict[str, Any]]
    detection: Optional[dict[str, Any]]
    assessment: Optional[dict[str, Any]]
    vlm_analysis: Optional[dict[str, Any]]
    handoff_status: str
    workstation_released: bool
    error: Optional[dict[str, Any]]

    # Graph internal / runtime fields (never serialized into checkpoint JSON)
    session: InspectionSession
    frame: Any
    evidence: list[EvidenceImage]
    settings: Optional[Union[AppSettings, ConnectionSettings]]
    enable_vlm: bool
    preset: Optional[str]
    resume_checkpoint: Optional[dict[str, Any]]
    runtime_objects: dict[str, Any]


# ---------------------------------------------------------------------------
# Pure serialization & coercion helpers
# ---------------------------------------------------------------------------


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _sha256_file_cached(path: Path) -> str:
    resolved = path.resolve()
    stat = resolved.stat()
    key = (str(resolved), stat.st_mtime_ns, stat.st_size)
    with _SHA_CACHE_LOCK:
        cached = _SHA_CACHE.get(key)
        if cached is not None:
            return cached
    h = hashlib.sha256()
    with resolved.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    digest = h.hexdigest()
    with _SHA_CACHE_LOCK:
        _SHA_CACHE[key] = digest
    return digest


def _read_manifest_info(adapter: Optional[KhangAiAdapter]) -> dict[str, Any]:
    manifest_path = getattr(adapter, "_manifest_path", None) if adapter is not None else None
    try:
        manifest, _base_dir = load_khang_manifest(manifest_path)
        return manifest if isinstance(manifest, dict) else {}
    except Exception:
        return {}


def _ndarray_to_qimage(arr: np.ndarray) -> QImage:
    rgb = np.asarray(arr)
    if rgb.ndim != 3 or rgb.shape[2] < 3:
        raise ValueError("Expected image ndarray with shape (H, W, 3).")
    if rgb.shape[2] > 3:
        rgb = rgb[:, :, :3]
    if rgb.dtype != np.uint8:
        rgb = np.clip(rgb, 0, 255).astype(np.uint8)
    rgb = np.ascontiguousarray(rgb)
    h, w, _ = rgb.shape
    if h <= 0 or w <= 0:
        raise ValueError("Image ndarray must have positive width and height.")
    return QImage(rgb.data, w, h, w * 3, QImage.Format.Format_RGB888).copy()


def _coerce_frame_for_vision(frame: Any) -> Union[QImage, np.ndarray, None]:
    if frame is None:
        return None
    if isinstance(frame, QImage):
        return None if frame.isNull() else frame
    if isinstance(frame, np.ndarray):
        return frame if frame.size > 0 else None
    if isinstance(frame, (bytes, bytearray)):
        img = QImage.fromData(bytes(frame))
        return None if img.isNull() else img
    return frame


def _coerce_frame_for_vlm(frame: Any) -> Union[QImage, bytes, bytearray, None]:
    if frame is None:
        return None
    if isinstance(frame, QImage):
        return None if frame.isNull() else frame
    if isinstance(frame, (bytes, bytearray)):
        return bytes(frame)
    if isinstance(frame, np.ndarray):
        if frame.size == 0:
            return None
        return _ndarray_to_qimage(frame)
    return None


def _frame_dimensions(frame: Any) -> tuple[int, int]:
    if isinstance(frame, QImage) and not frame.isNull():
        return int(frame.width()), int(frame.height())
    if isinstance(frame, np.ndarray) and frame.ndim >= 2:
        return int(frame.shape[1]), int(frame.shape[0])
    return 0, 0


def _compute_frame_fingerprint(frame: Any) -> str:
    """Compute a deterministic SHA-256 fingerprint for a QImage, ndarray, or bytes."""
    if frame is None:
        return ""
    if isinstance(frame, (bytes, bytearray)):
        raw = bytes(frame)
        return hashlib.sha256(raw).hexdigest() if raw else ""
    if isinstance(frame, np.ndarray):
        if frame.size == 0:
            return ""
        arr = np.ascontiguousarray(frame)
        hasher = hashlib.sha256()
        hasher.update(f"ndarray:{arr.shape}:{arr.dtype.str}:".encode("ascii"))
        hasher.update(arr.tobytes())
        return hasher.hexdigest()
    if isinstance(frame, QImage):
        if frame.isNull():
            return ""
        rgb = (
            frame
            if frame.format() == QImage.Format.Format_RGB888
            else frame.convertToFormat(QImage.Format.Format_RGB888)
        )
        w, h = int(rgb.width()), int(rgb.height())
        bpl = int(rgb.bytesPerLine())
        row_bytes = w * 3
        bits = memoryview(rgb.constBits())
        hasher = hashlib.sha256()
        hasher.update(f"qimage:{w}x{h}:".encode("ascii"))
        if bpl == row_bytes:
            hasher.update(bits[: h * row_bytes])
        else:
            for row in range(h):
                start = row * bpl
                hasher.update(bits[start : start + row_bytes])
        return hasher.hexdigest()
    return ""


def _make_trace_entry(
    node: str,
    status: str,
    duration_ms: float,
    *,
    model_file: str = "",
    model_sha256: str = "",
    prompt_version: Optional[str] = None,
    detail: str = "",
) -> dict[str, Any]:
    norm_status = status if status in _VALID_TRACE_STATUSES else "error"
    return {
        "node": str(node),
        "status": norm_status,
        "duration_ms": round(max(0.0, _safe_float(duration_ms, 0.0)), 2),
        "model_file": str(model_file or ""),
        "model_sha256": str(model_sha256 or ""),
        "prompt_version": None if prompt_version is None else str(prompt_version),
        "detail": str(detail or ""),
    }


def _upsert_trace(
    trace: Sequence[dict[str, Any]],
    entry: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return a new route_trace list, replacing any prior entry for the same node."""
    cleaned = [dict(item) for item in trace if item.get("node") != entry["node"]]
    order_index = {name: idx for idx, name in enumerate(NODE_ORDER)}
    cleaned.append(entry)
    cleaned.sort(key=lambda item: order_index.get(str(item.get("node")), len(NODE_ORDER)))
    return cleaned


def _container_result_to_dict(
    res: ContainerCheckResult,
    *,
    model_sha256: str = "",
) -> dict[str, Any]:
    return {
        "predicted_label": str(res.predicted_label),
        "confidence": round(_safe_float(res.confidence, 0.0), 6),
        "probabilities": {
            str(k): round(_safe_float(v, 0.0), 6) for k, v in (res.probabilities or {}).items()
        },
        "status": str(res.status),
        "reason": str(res.reason or ""),
        "model_file": str(res.model_file or ""),
        "model_sha256": str(model_sha256 or ""),
        "development_only": bool(res.development_only),
        "can_make_final_decision": bool(res.can_make_final_decision),
    }


def _container_result_from_dict(data: dict[str, Any]) -> ContainerCheckResult:
    return ContainerCheckResult(
        predicted_label=str(data.get("predicted_label", "unknown")),
        confidence=_safe_float(data.get("confidence", 0.0), 0.0),
        probabilities={
            str(k): _safe_float(v, 0.0)
            for k, v in (data.get("probabilities") or {}).items()
        },
        status=str(data.get("status", "REVIEW_REQUIRED")),
        reason=str(data.get("reason", "")),
        model_file=str(data.get("model_file", "")),
        development_only=bool(data.get("development_only", True)),
        can_make_final_decision=bool(data.get("can_make_final_decision", False)),
    )


def _detection_to_dict(
    detection: DetectionResult,
    *,
    boxes: Sequence[BoundingBox] = (),
    model_file: str = "",
    model_sha256: str = "",
    preset: str = "",
    inference_ms: float = 0.0,
) -> dict[str, Any]:
    return {
        "total_objects": int(detection.total_objects),
        "class_counts": {str(k): int(v) for k, v in (detection.class_counts or {}).items()},
        "mean_confidence": round(_safe_float(detection.mean_confidence, 0.0), 4),
        "is_simulated": bool(detection.is_simulated),
        "defect_classification_available": bool(detection.defect_classification_available),
        "model_file": str(model_file or ""),
        "model_sha256": str(model_sha256 or ""),
        "preset": str(preset or ""),
        "inference_ms": round(_safe_float(inference_ms, 0.0), 2),
        "boxes": [
            {
                "x1": int(b.x1),
                "y1": int(b.y1),
                "x2": int(b.x2),
                "y2": int(b.y2),
                "label": str(b.label),
                "confidence": round(_safe_float(b.confidence, 0.0), 6),
                "class_id": int(b.class_id),
                "track_id": None if b.track_id is None else int(b.track_id),
            }
            for b in boxes
        ],
    }


def _detection_from_dict(
    data: dict[str, Any],
) -> tuple[DetectionResult, list[BoundingBox], Optional[YoloInferenceOutput]]:
    det = DetectionResult(
        total_objects=int(data.get("total_objects", 0)),
        class_counts={str(k): int(v) for k, v in (data.get("class_counts") or {}).items()},
        mean_confidence=_safe_float(data.get("mean_confidence", 0.0), 0.0),
        is_simulated=bool(data.get("is_simulated", False)),
        defect_classification_available=bool(
            data.get("defect_classification_available", True)
        ),
    )
    boxes = [
        BoundingBox(
            x1=int(item.get("x1", 0)),
            y1=int(item.get("y1", 0)),
            x2=int(item.get("x2", 0)),
            y2=int(item.get("y2", 0)),
            label=str(item.get("label", "")),
            confidence=_safe_float(item.get("confidence", 0.0), 0.0),
            class_id=int(item.get("class_id", 0)),
            track_id=item.get("track_id"),
        )
        for item in (data.get("boxes") or [])
    ]
    model_file = str(data.get("model_file") or "")
    yolo_out = (
        YoloInferenceOutput(
            boxes=list(boxes),
            detection=det,
            inference_ms=_safe_float(data.get("inference_ms", 0.0), 0.0),
            model_path=model_file,
        )
        if model_file or boxes
        else None
    )
    return det, boxes, yolo_out


def _assessment_to_dict(assessment: QualityAssessmentResult) -> dict[str, Any]:
    return {
        "recommendation": assessment.recommendation.value,
        "reasons": [str(r) for r in (assessment.reasons or [])],
        "defect_ratios": {
            str(k): round(_safe_float(v, 0.0), 6)
            for k, v in (assessment.defect_ratios or {}).items()
        },
        "is_simulated": bool(assessment.is_simulated),
    }


def _assessment_from_dict(data: dict[str, Any]) -> QualityAssessmentResult:
    rec_raw = str(data.get("recommendation", AiRecommendation.NEEDS_REVIEW.value))
    rec = next(
        (member for member in AiRecommendation if member.value == rec_raw),
        AiRecommendation.NEEDS_REVIEW,
    )
    return QualityAssessmentResult(
        recommendation=rec,
        reasons=[str(r) for r in (data.get("reasons") or [])],
        defect_ratios={
            str(k): _safe_float(v, 0.0)
            for k, v in (data.get("defect_ratios") or {}).items()
        },
        is_simulated=bool(data.get("is_simulated", False)),
    )


def _vlm_from_dict(data: dict[str, Any]) -> Optional[VlmAnalysis]:
    try:
        return parse_vlm_response(data)
    except VlmSchemaError:
        return None


def _build_node_versions(
    state: InspectionGraphState,
    manifest: Optional[dict[str, Any]] = None,
) -> dict[str, dict[str, Any]]:
    manifest = manifest or {}
    vlm_cfg = manifest.get("vlm") if isinstance(manifest.get("vlm"), dict) else {}
    trace_map = {str(item.get("node")): item for item in state.get("route_trace", [])}

    cc_dict = state.get("container_check") or {}
    cc_trace = trace_map.get("container_precheck", {})
    det_dict = state.get("detection") or {}
    det_trace = trace_map.get("yolo_detect", {})
    ass_dict = state.get("assessment") or {}
    ass_trace = trace_map.get("rule_assess", {})
    vlm_dict = state.get("vlm_analysis") or {}
    vlm_trace = trace_map.get("vlm_deep_analysis", {})
    handoff_trace = trace_map.get("checkpoint_handoff", {})

    return {
        "container_precheck": {
            "status": cc_trace.get("status", "skipped"),
            "model_file": str(cc_dict.get("model_file") or cc_trace.get("model_file") or ""),
            "model_sha256": str(
                cc_dict.get("model_sha256") or cc_trace.get("model_sha256") or ""
            ),
            "development_only": bool(cc_dict.get("development_only", True)),
        },
        "yolo_detect": {
            "status": det_trace.get("status", "skipped"),
            "preset": str(det_dict.get("preset") or state.get("preset") or ""),
            "model_file": str(det_dict.get("model_file") or det_trace.get("model_file") or ""),
            "model_sha256": str(
                det_dict.get("model_sha256") or det_trace.get("model_sha256") or ""
            ),
            "defect_classification_available": bool(
                det_dict.get("defect_classification_available", False)
            ),
            "frame_sha256": str(
                (state.get("runtime_objects") or {}).get("frame_sha256") or ""
            ),
        },
        "rule_assess": {
            "status": ass_trace.get("status", "skipped"),
            "engine_version": "rule_engine.v1",
            "recommendation": ass_dict.get("recommendation"),
        },
        "vlm_deep_analysis": {
            "status": vlm_trace.get("status", "skipped"),
            "model_file": str(
                vlm_dict.get("model")
                or vlm_trace.get("model_file")
                or vlm_cfg.get("model_version")
                or ""
            ),
            "model_sha256": str(vlm_trace.get("model_sha256") or ""),
            "backend": (state.get("runtime_objects") or {}).get("vlm_backend"),
            "prompt_version": vlm_trace.get("prompt_version"),
            "schema_version": VLM_SCHEMA_VERSION,
        },
        "checkpoint_handoff": {
            "status": handoff_trace.get("status", "ok"),
            "schema_version": CHECKPOINT_SCHEMA_VERSION,
        },
    }


def extract_checkpoint(state: InspectionGraphState) -> dict[str, Any]:
    """Return a deep-copied, 100% JSON-serializable checkpoint dict from ``state``."""
    payload: dict[str, Any] = {
        "schema_version": str(state.get("schema_version") or CHECKPOINT_SCHEMA_VERSION),
        "execution_id": str(state.get("execution_id") or ""),
        "operation_id": str(state.get("operation_id") or ""),
        "attempt_no": int(state.get("attempt_no", 1)),
        "batch_no": int(state.get("batch_no", 1)),
        "box_code": str(state.get("box_code") or ""),
        "declared_product": str(state.get("declared_product") or ""),
        "phase": str(state.get("phase") or "initialized"),
        "last_completed_node": state.get("last_completed_node"),
        "last_successful_stage": state.get("last_successful_stage"),
        "route_trace": [
            _make_trace_entry(
                item.get("node", ""),
                item.get("status", "ok"),
                item.get("duration_ms", 0.0),
                model_file=item.get("model_file", ""),
                model_sha256=item.get("model_sha256", ""),
                prompt_version=item.get("prompt_version"),
                detail=item.get("detail", ""),
            )
            for item in (state.get("route_trace") or [])
        ],
        "node_versions": copy.deepcopy(state.get("node_versions") or {}),
        "container_check": copy.deepcopy(state.get("container_check")),
        "detection": copy.deepcopy(state.get("detection")),
        "assessment": copy.deepcopy(state.get("assessment")),
        "vlm_analysis": copy.deepcopy(state.get("vlm_analysis")),
        "handoff_status": str(state.get("handoff_status") or "pending"),
        "workstation_released": bool(state.get("workstation_released", False)),
        "error": copy.deepcopy(state.get("error")),
    }
    # Enforce strict JSON compatibility (no NaN/Inf, no non-JSON objects).
    serialized = json.dumps(payload, allow_nan=False)
    return json.loads(serialized)


# ---------------------------------------------------------------------------
# Preset & VLM invocation helpers
# ---------------------------------------------------------------------------


def _resolve_preset(
    product: Product,
    requested_preset: Optional[str],
    adapter: KhangAiAdapter,
) -> str:
    if requested_preset is not None and str(requested_preset).strip():
        return str(requested_preset).strip()

    product_code = (product.code or "").strip().lower()
    model_file = (product.model_file or "").strip()
    try:
        available = adapter.available_presets(product_code)
    except Exception:
        available = []
    for candidate in available:
        if model_file == f"{product_code}_detector_{candidate}.onnx":
            return candidate
    for candidate in ("open_box", "tray"):
        if model_file == f"{product_code}_detector_{candidate}.onnx":
            return candidate
    if "open_box" in available:
        return "open_box"
    return available[0] if available else "open_box"


def _invoke_vlm_callable(
    vlm_fn: Callable[..., VlmAnalysis],
    session: InspectionSession,
    detection: DetectionResult,
    image: Optional[Union[QImage, bytes, bytearray]],
    settings: Optional[Union[AppSettings, ConnectionSettings]],
) -> VlmAnalysis:
    """Invoke ``vlm_fn`` safely, enforcing ``fallback_to_mock=False`` when supported."""
    if vlm_fn is vlm_client.request_deep_analysis:
        return vlm_fn(
            session,
            detection,
            image=image,
            settings=settings,
            fallback_to_mock=False,
        )

    try:
        sig = inspect.signature(vlm_fn)
        params = sig.parameters
        accepts_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        kwargs: dict[str, Any] = {}
        if accepts_var_kw or "settings" in params:
            kwargs["settings"] = settings
        if accepts_var_kw or "fallback_to_mock" in params:
            kwargs["fallback_to_mock"] = False
        return vlm_fn(session, detection, image, **kwargs)
    except (TypeError, ValueError):
        return vlm_fn(session, detection, image)


# ---------------------------------------------------------------------------
# Resume hydration
# ---------------------------------------------------------------------------


def _resumed_stages(state: InspectionGraphState) -> set[str]:
    rt = state.get("runtime_objects") or {}
    resumed = rt.get("resumed_stages")
    return set(resumed) if isinstance(resumed, (set, list, tuple)) else set()


def _hydrate_resume_state(
    resume_checkpoint: Optional[dict[str, Any]],
    *,
    fallback_operation_id: str,
    explicit_operation_id: Optional[str] = None,
    fallback_attempt_no: int,
    fallback_batch_no: int,
    session: InspectionSession,
    preset: Optional[str],
    current_frame_sha256: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extract prior completed stage outputs from ``resume_checkpoint``."""
    if resume_checkpoint is None:
        return {
            "schema_version": CHECKPOINT_SCHEMA_VERSION,
            "operation_id": fallback_operation_id,
            "attempt_no": fallback_attempt_no,
            "batch_no": fallback_batch_no,
            "route_trace": [],
            "node_versions": {},
            "container_check": None,
            "detection": None,
            "assessment": None,
            "vlm_analysis": None,
            "last_completed_node": None,
            "last_successful_stage": None,
            "error": None,
            "phase": "initialized",
            "handoff_status": "pending",
            "workstation_released": False,
        }, {"resumed_stages": set()}

    if not isinstance(resume_checkpoint, dict):
        raise ValueError("resume_checkpoint must be a dict.")
    schema = resume_checkpoint.get("schema_version")
    if schema is not None and schema != CHECKPOINT_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported checkpoint schema_version {schema!r}; expected {CHECKPOINT_SCHEMA_VERSION!r}."
        )

    cp_box = resume_checkpoint.get("box_code")
    if cp_box and cp_box != session.box_code.text:
        raise ValueError(
            f"Checkpoint box_code {cp_box!r} does not match session box {session.box_code.text!r}."
        )

    cp_op = resume_checkpoint.get("operation_id")
    if explicit_operation_id is not None and cp_op and str(cp_op) != explicit_operation_id:
        raise ValueError(
            f"Checkpoint operation_id {cp_op!r} does not match requested operation_id {explicit_operation_id!r}."
        )

    cp_attempt = resume_checkpoint.get("attempt_no")
    if cp_attempt is not None and int(cp_attempt) != int(fallback_attempt_no):
        raise ValueError(
            f"Checkpoint attempt_no {cp_attempt!r} does not match attempt_no {fallback_attempt_no!r}."
        )

    cp_node_versions = resume_checkpoint.get("node_versions") or {}
    cp_frame_sha = str(
        (cp_node_versions.get("yolo_detect") or {}).get("frame_sha256") or ""
    ).strip()
    if cp_frame_sha and current_frame_sha256 and cp_frame_sha != current_frame_sha256:
        raise ValueError(
            "Checkpoint frame_sha256 does not match the current inspection frame."
        )

    raw_trace = resume_checkpoint.get("route_trace") or []
    latest_by_node: dict[str, dict[str, Any]] = {}
    for entry in raw_trace:
        if isinstance(entry, dict) and entry.get("node"):
            latest_by_node[str(entry["node"])] = dict(entry)

    resumed_stages: set[str] = set()
    kept_trace: list[dict[str, Any]] = []
    rt_updates: dict[str, Any] = {}

    cc_dict = resume_checkpoint.get("container_check")
    cc_trace = latest_by_node.get("container_precheck")
    if cc_trace and cc_trace.get("status") in ("ok", "review_required") and isinstance(cc_dict, dict):
        resumed_stages.add("container_precheck")
        kept_trace.append(cc_trace)
        cc_obj = _container_result_from_dict(cc_dict)
        rt_updates["container_check"] = cc_obj
        rt_updates["unsupported_product"] = cc_obj.reason == "UNSUPPORTED_PRODUCT"
    elif cc_trace and cc_trace.get("status") == "skipped":
        resumed_stages.add("container_precheck")
        kept_trace.append(cc_trace)
        rt_updates["container_check"] = None
        rt_updates["unsupported_product"] = (
            (session.product.code or "").strip().lower() not in _SUPPORTED_PRODUCTS
        )

    det_dict = resume_checkpoint.get("detection")
    det_trace = latest_by_node.get("yolo_detect")
    is_unsupported = bool(rt_updates.get("unsupported_product", False))
    if (
        det_trace
        and isinstance(det_dict, dict)
        and (det_trace.get("status") == "ok" or (det_trace.get("status") == "skipped" and is_unsupported))
    ):
        resumed_stages.add("yolo_detect")
        kept_trace.append(det_trace)
        det_obj, boxes, yolo_out = _detection_from_dict(det_dict)
        rt_updates["detection"] = det_obj
        rt_updates["boxes"] = boxes
        rt_updates["yolo_output"] = yolo_out

    ass_dict = resume_checkpoint.get("assessment")
    ass_trace = latest_by_node.get("rule_assess")
    if ass_trace and ass_trace.get("status") in ("ok", "review_required") and isinstance(ass_dict, dict):
        resumed_stages.add("rule_assess")
        kept_trace.append(ass_trace)
        rt_updates["assessment"] = _assessment_from_dict(ass_dict)

    vlm_dict = resume_checkpoint.get("vlm_analysis")
    vlm_trace = latest_by_node.get("vlm_deep_analysis")
    restored_vlm: Optional[dict[str, Any]] = None
    if vlm_trace and vlm_trace.get("status") == "ok" and isinstance(vlm_dict, dict):
        parsed_vlm = _vlm_from_dict(vlm_dict)
        if parsed_vlm is not None and not parsed_vlm.is_error:
            resumed_stages.add("vlm_deep_analysis")
            kept_trace.append(vlm_trace)
            rt_updates["vlm_analysis"] = parsed_vlm
            restored_vlm = copy.deepcopy(vlm_dict)

    prior_err = copy.deepcopy(resume_checkpoint.get("error"))
    # A retryable VLM error from the prior attempt is meant to be retried on resume,
    # so it must not act as an upstream fatal blocker against should_run_vlm.
    if (
        isinstance(prior_err, dict)
        and prior_err.get("stage") == "vlm_deep_analysis"
        and "vlm_deep_analysis" not in resumed_stages
    ):
        prior_err = None

    last_ok_stage: Optional[str] = None
    for candidate_stage in ("container_precheck", "yolo_detect", "rule_assess", "vlm_deep_analysis"):
        if candidate_stage in resumed_stages:
            last_ok_stage = candidate_stage

    rt_updates["resumed_stages"] = resumed_stages
    hydrated = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "operation_id": str(resume_checkpoint.get("operation_id") or fallback_operation_id),
        "attempt_no": int(resume_checkpoint.get("attempt_no") or fallback_attempt_no),
        "batch_no": int(resume_checkpoint.get("batch_no") or fallback_batch_no),
        "route_trace": kept_trace,
        "node_versions": copy.deepcopy(resume_checkpoint.get("node_versions") or {}),
        "container_check": copy.deepcopy(cc_dict) if "container_precheck" in resumed_stages else None,
        "detection": copy.deepcopy(det_dict) if "yolo_detect" in resumed_stages else None,
        "assessment": copy.deepcopy(ass_dict) if "rule_assess" in resumed_stages else None,
        "vlm_analysis": restored_vlm,
        "last_completed_node": last_ok_stage,
        "last_successful_stage": last_ok_stage,
        "error": prior_err,
        "phase": "resuming",
        "handoff_status": "pending",
        "workstation_released": bool(resume_checkpoint.get("workstation_released", False)),
        "preset": preset or (det_dict.get("preset") if isinstance(det_dict, dict) else None),
    }
    return hydrated, rt_updates


# ---------------------------------------------------------------------------
# Conditional edge function
# ---------------------------------------------------------------------------


def should_run_vlm(state: InspectionGraphState) -> str:
    """Conditional edge router deciding whether to execute ``vlm_deep_analysis``."""
    if "vlm_deep_analysis" in _resumed_stages(state):
        return "checkpoint_handoff"

    if not bool(state.get("enable_vlm", False)):
        return "checkpoint_handoff"

    err = state.get("error")
    if isinstance(err, dict) and err and err.get("stage") != "vlm_deep_analysis":
        return "checkpoint_handoff"

    assessment = state.get("assessment")
    detection = state.get("detection")
    if not isinstance(assessment, dict) or not isinstance(detection, dict):
        return "checkpoint_handoff"

    rt = state.get("runtime_objects") or {}
    if bool(rt.get("force_vlm", False)):
        return "vlm_deep_analysis"

    if assessment.get("recommendation") == AiRecommendation.NEEDS_REVIEW.value:
        return "vlm_deep_analysis"

    if not bool(detection.get("defect_classification_available", True)):
        return "vlm_deep_analysis"

    container_check = state.get("container_check")
    if isinstance(container_check, dict) and container_check.get("status") != "MATCH":
        return "vlm_deep_analysis"

    return "checkpoint_handoff"


# ---------------------------------------------------------------------------
# Graph Builder & Sequential Fallback
# ---------------------------------------------------------------------------


class _SequentialFallbackGraph:
    """Pure-Python sequential executor matching ``StateGraph`` behavior 100%."""

    is_fallback = True

    def __init__(
        self,
        nodes: dict[str, Callable[[InspectionGraphState], dict[str, Any]]],
        router: Callable[[InspectionGraphState], str],
    ) -> None:
        self._nodes = nodes
        self._router = router

    def invoke(self, initial_state: InspectionGraphState) -> InspectionGraphState:
        state: InspectionGraphState = dict(initial_state)  # type: ignore[assignment]
        for name in ("container_precheck", "yolo_detect", "rule_assess"):
            updates = self._nodes[name](state)
            if updates:
                state.update(updates)  # type: ignore[arg-type]

        next_node = self._router(state)
        if next_node == "vlm_deep_analysis":
            updates = self._nodes["vlm_deep_analysis"](state)
            if updates:
                state.update(updates)  # type: ignore[arg-type]

        final_updates = self._nodes["checkpoint_handoff"](state)
        if final_updates:
            state.update(final_updates)  # type: ignore[arg-type]
        return state


def build_inspection_graph(
    adapter: Optional[KhangAiAdapter] = None,
    yolo_engine: Optional[YoloEngine] = None,
    vlm_fn: Optional[Callable[..., VlmAnalysis]] = None,
    force_fallback: bool = False,
):
    """Compile the 5-node inspection ``StateGraph`` (or ``_SequentialFallbackGraph``)."""
    default_adapter = adapter
    default_engine = yolo_engine
    default_vlm_fn = vlm_fn

    def container_precheck(state: InspectionGraphState) -> dict[str, Any]:
        if "container_precheck" in _resumed_stages(state):
            return {}

        t0 = time.perf_counter()
        rt = dict(state.get("runtime_objects") or {})
        active_adapter = rt.get("adapter") or default_adapter or KhangAiAdapter()
        session = state["session"]
        product_code = (session.product.code or "").strip().lower()
        scene_condition = str(rt.get("scene_condition") or "single_product")
        manifest = _read_manifest_info(active_adapter)
        clf_cfg = manifest.get("classifier") if isinstance(manifest.get("classifier"), dict) else {}
        clf_sha = str(clf_cfg.get("sha256") or "")
        clf_model = Path(str(clf_cfg.get("model_file") or "")).name if clf_cfg.get("model_file") else ""

        vision_frame = _coerce_frame_for_vision(state.get("frame"))
        if vision_frame is None:
            is_unsupported = product_code not in _SUPPORTED_PRODUCTS
            res = ContainerCheckResult(
                predicted_label="unknown",
                confidence=0.0,
                probabilities={},
                status="REVIEW_REQUIRED",
                reason="UNSUPPORTED_PRODUCT" if is_unsupported else "NO_FRAME",
                model_file=clf_model,
                development_only=True,
                can_make_final_decision=False,
            )
            rt["container_check"] = res
            rt["unsupported_product"] = is_unsupported
            elapsed = (time.perf_counter() - t0) * 1000.0
            entry = _make_trace_entry(
                "container_precheck",
                "review_required" if is_unsupported else "skipped",
                elapsed,
                model_file=res.model_file,
                model_sha256=clf_sha if res.model_file else "",
                detail=f"{res.status} ({res.reason})",
            )
            return {
                "runtime_objects": rt,
                "container_check": _container_result_to_dict(
                    res, model_sha256=clf_sha if res.model_file else ""
                ),
                "last_completed_node": "container_precheck",
                "last_successful_stage": "container_precheck",
                "route_trace": _upsert_trace(state.get("route_trace", []), entry),
            }

        try:
            res = active_adapter.check_container(
                vision_frame,
                expected_product=product_code,
                scene_condition=scene_condition,
            )
            elapsed = (time.perf_counter() - t0) * 1000.0
            is_unsupported = res.reason == "UNSUPPORTED_PRODUCT"
            rt["container_check"] = res
            rt["unsupported_product"] = is_unsupported
            trace_status = "ok" if res.status == "MATCH" else "review_required"
            sha = clf_sha if res.model_file else ""
            detail = f"{res.status}: predicted={res.predicted_label} ({res.confidence:.3f})"
            if res.reason:
                detail = f"{detail} [{res.reason}]"
            entry = _make_trace_entry(
                "container_precheck",
                trace_status,
                elapsed,
                model_file=res.model_file,
                model_sha256=sha,
                detail=detail,
            )
            return {
                "runtime_objects": rt,
                "container_check": _container_result_to_dict(res, model_sha256=sha),
                "last_completed_node": "container_precheck",
                "last_successful_stage": "container_precheck",
                "route_trace": _upsert_trace(state.get("route_trace", []), entry),
            }
        except FileNotFoundError as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            is_unsupported = product_code not in _SUPPORTED_PRODUCTS
            if is_unsupported:
                res = ContainerCheckResult(
                    predicted_label="unknown",
                    confidence=0.0,
                    probabilities={},
                    status="REVIEW_REQUIRED",
                    reason="UNSUPPORTED_PRODUCT",
                    model_file="",
                    development_only=True,
                    can_make_final_decision=False,
                )
                rt["container_check"] = res
                rt["unsupported_product"] = True
                cc_payload = _container_result_to_dict(res)
                trace_status = "review_required"
                detail = f"UNSUPPORTED_PRODUCT (bundle absent: {exc})"
            else:
                rt["container_check"] = None
                rt["unsupported_product"] = False
                cc_payload = None
                trace_status = "skipped"
                detail = f"Classifier bundle unavailable: {exc}"
            entry = _make_trace_entry(
                "container_precheck",
                trace_status,
                elapsed,
                model_file="",
                model_sha256="",
                detail=detail,
            )
            return {
                "runtime_objects": rt,
                "container_check": cc_payload,
                "last_completed_node": "container_precheck",
                "last_successful_stage": "container_precheck",
                "route_trace": _upsert_trace(state.get("route_trace", []), entry),
            }
        except Exception as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            is_unsupported = product_code not in _SUPPORTED_PRODUCTS
            res = ContainerCheckResult(
                predicted_label="unknown",
                confidence=0.0,
                probabilities={},
                status="REVIEW_REQUIRED",
                reason="UNSUPPORTED_PRODUCT" if is_unsupported else "ADAPTER_UNAVAILABLE",
                model_file="",
                development_only=True,
                can_make_final_decision=False,
            )
            rt["container_check"] = res
            rt["unsupported_product"] = is_unsupported
            entry = _make_trace_entry(
                "container_precheck",
                "review_required" if is_unsupported else "skipped",
                elapsed,
                detail=f"Advisory pre-check skipped safely: {type(exc).__name__}: {exc}",
            )
            return {
                "runtime_objects": rt,
                "container_check": _container_result_to_dict(res),
                "last_completed_node": "container_precheck",
                "last_successful_stage": "container_precheck",
                "route_trace": _upsert_trace(state.get("route_trace", []), entry),
            }

    def yolo_detect(state: InspectionGraphState) -> dict[str, Any]:
        if "yolo_detect" in _resumed_stages(state):
            return {}

        t0 = time.perf_counter()
        rt = dict(state.get("runtime_objects") or {})
        session = state["session"]
        product_code = (session.product.code or "").strip().lower()
        cc_dict = state.get("container_check") or {}
        is_unsupported = bool(rt.get("unsupported_product", False)) or (
            cc_dict.get("reason") == "UNSUPPORTED_PRODUCT"
        ) or (product_code not in _SUPPORTED_PRODUCTS)

        if is_unsupported:
            rt["unsupported_product"] = True
            det = DetectionResult(
                0,
                {},
                0.0,
                is_simulated=False,
                defect_classification_available=False,
            )
            rt["detection"] = det
            rt["boxes"] = []
            rt["yolo_output"] = None
            elapsed = (time.perf_counter() - t0) * 1000.0
            entry = _make_trace_entry(
                "yolo_detect",
                "skipped",
                elapsed,
                detail=f"Skipped YOLO detector: UNSUPPORTED_PRODUCT ({session.product.code})",
            )
            return {
                "runtime_objects": rt,
                "detection": _detection_to_dict(det),
                "last_completed_node": "yolo_detect",
                "last_successful_stage": "yolo_detect",
                "route_trace": _upsert_trace(state.get("route_trace", []), entry),
            }

        active_adapter = rt.get("adapter") or default_adapter or KhangAiAdapter()
        engine = rt.get("yolo_engine") or default_engine or YoloEngine()
        resolved_preset = _resolve_preset(session.product, state.get("preset"), active_adapter)
        manifest_path_arg = getattr(active_adapter, "_manifest_path", None)
        manifest = _read_manifest_info(active_adapter)
        detectors = _get_product_detectors(manifest, product_code)
        preset_cfg = detectors.get(resolved_preset) if isinstance(detectors, dict) else None
        expected_model_file = (
            Path(str(preset_cfg.get("model_file"))).name
            if isinstance(preset_cfg, dict) and preset_cfg.get("model_file")
            else ""
        )
        expected_sha = (
            str(preset_cfg.get("sha256") or "").strip().lower()
            if isinstance(preset_cfg, dict)
            else ""
        )

        vision_frame = _coerce_frame_for_vision(state.get("frame"))
        if vision_frame is None:
            elapsed = (time.perf_counter() - t0) * 1000.0
            err = {
                "stage": "yolo_detect",
                "code": "INVALID_FRAME",
                "message": "Input frame is null or empty.",
                "retryable": False,
            }
            entry = _make_trace_entry(
                "yolo_detect",
                "error",
                elapsed,
                model_file=expected_model_file,
                model_sha256=expected_sha,
                detail=err["message"],
            )
            return {
                "runtime_objects": rt,
                "error": err,
                "phase": "halted_error",
                "route_trace": _upsert_trace(state.get("route_trace", []), entry),
            }

        model_file = ""
        model_sha = ""
        try:
            current_model_name = (
                engine.model_path.name if getattr(engine, "model_path", None) is not None else ""
            )
            need_load = (not bool(getattr(engine, "is_loaded", False))) or (
                bool(expected_model_file)
                and bool(current_model_name)
                and current_model_name != expected_model_file
            )
            if not need_load and isinstance(preset_cfg, dict) and expected_model_file:
                manifest_dir = resolve_khang_manifest(manifest_path_arg).parent
                expected_model_path = _resolve_manifest_relative(
                    preset_cfg.get("model_file"),
                    manifest_dir,
                    f"detectors.{product_code}.{resolved_preset}.model_file",
                )
                expected_binding = build_detector_binding(
                    expected_model_path,
                    expected_sha,
                    product_code,
                    resolved_preset,
                    preset_cfg,
                )
                if (
                    not expected_sha
                    or getattr(engine, "_khang_loaded_binding", None) != expected_binding
                    or not expected_model_path.is_file()
                    or _sha256_file_cached(expected_model_path).lower() != expected_sha
                ):
                    need_load = True
            if need_load:
                meta = active_adapter.load_detector_preset(
                    engine,
                    resolved_preset,
                    product_code=product_code,
                )
                model_file = str(meta.get("model_file") or "")
                model_sha = str(meta.get("sha256") or "")
            else:
                model_file = current_model_name or expected_model_file
                if getattr(engine, "model_path", None) is not None and Path(engine.model_path).is_file():
                    model_sha = _sha256_file_cached(Path(engine.model_path))
                elif model_file == expected_model_file:
                    model_sha = expected_sha
        except (FileNotFoundError, ValueError, RuntimeError, OSError) as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            if bool(rt.get("allow_missing_model_fallback", False)):
                det = DetectionResult(
                    0, {}, 0.0, is_simulated=False, defect_classification_available=False
                )
                rt["detection"] = det
                rt["boxes"] = []
                rt["yolo_output"] = None
                entry = _make_trace_entry(
                    "yolo_detect",
                    "skipped",
                    elapsed,
                    model_file=expected_model_file,
                    model_sha256=expected_sha,
                    detail=f"Controlled fallback (missing/unloaded model): {exc}",
                )
                return {
                    "runtime_objects": rt,
                    "preset": resolved_preset,
                    "detection": _detection_to_dict(det, preset=resolved_preset),
                    "last_completed_node": "yolo_detect",
                    "last_successful_stage": "yolo_detect",
                    "route_trace": _upsert_trace(state.get("route_trace", []), entry),
                }
            code = "MODEL_MISSING" if isinstance(exc, FileNotFoundError) else "MODEL_LOAD_ERROR"
            err = {
                "stage": "yolo_detect",
                "code": code,
                "message": str(exc),
                "retryable": False,
            }
            entry = _make_trace_entry(
                "yolo_detect",
                "error",
                elapsed,
                model_file=expected_model_file,
                model_sha256=expected_sha,
                detail=f"{type(exc).__name__}: {exc}",
            )
            return {
                "runtime_objects": rt,
                "preset": resolved_preset,
                "error": err,
                "phase": "halted_error",
                "route_trace": _upsert_trace(state.get("route_trace", []), entry),
            }

        try:
            yolo_out = engine.infer(vision_frame, track=False)
        except Exception as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            err = {
                "stage": "yolo_detect",
                "code": "INFERENCE_ERROR",
                "message": f"{type(exc).__name__}: {exc}",
                "retryable": True,
            }
            entry = _make_trace_entry(
                "yolo_detect",
                "error",
                elapsed,
                model_file=model_file,
                model_sha256=model_sha,
                detail=err["message"],
            )
            return {
                "runtime_objects": rt,
                "preset": resolved_preset,
                "error": err,
                "phase": "halted_error",
                "route_trace": _upsert_trace(state.get("route_trace", []), entry),
            }

        if not model_file and getattr(yolo_out, "model_path", ""):
            model_file = Path(yolo_out.model_path).name
        if not model_sha and getattr(yolo_out, "model_path", ""):
            candidate_path = Path(yolo_out.model_path)
            if candidate_path.is_file():
                model_sha = _sha256_file_cached(candidate_path)
        if not model_sha and model_file == expected_model_file:
            model_sha = expected_sha

        ev_list = list(state.get("evidence") or [])
        if ev_list:
            count_ev = ev_list[-1]
            if not count_ev.model_file and model_file:
                count_ev.model_file = model_file
            if not count_ev.units:
                count_ev.units = [
                    DetectedUnit(b.x1, b.y1, b.width, b.height, b.label, b.confidence)
                    for b in yolo_out.boxes
                    if b.width > 0 and b.height > 0
                ]
            if count_ev.width_px <= 0 or count_ev.height_px <= 0:
                w_px, h_px = _frame_dimensions(vision_frame)
                if w_px > 0 and h_px > 0:
                    count_ev.width_px, count_ev.height_px = w_px, h_px

        rt["yolo_output"] = yolo_out
        rt["boxes"] = list(yolo_out.boxes)
        rt["detection"] = yolo_out.detection
        elapsed = (time.perf_counter() - t0) * 1000.0
        entry = _make_trace_entry(
            "yolo_detect",
            "ok",
            elapsed,
            model_file=model_file,
            model_sha256=model_sha,
            detail=(
                f"preset={resolved_preset}; objects={yolo_out.detection.total_objects}; "
                f"mean_conf={yolo_out.detection.mean_confidence:.3f}"
            ),
        )
        return {
            "runtime_objects": rt,
            "preset": resolved_preset,
            "detection": _detection_to_dict(
                yolo_out.detection,
                boxes=yolo_out.boxes,
                model_file=model_file,
                model_sha256=model_sha,
                preset=resolved_preset,
                inference_ms=yolo_out.inference_ms,
            ),
            "error": None,
            "last_completed_node": "yolo_detect",
            "last_successful_stage": "yolo_detect",
            "route_trace": _upsert_trace(state.get("route_trace", []), entry),
        }

    def rule_assess(state: InspectionGraphState) -> dict[str, Any]:
        if "rule_assess" in _resumed_stages(state):
            return {}

        t0 = time.perf_counter()
        rt = dict(state.get("runtime_objects") or {})
        err = state.get("error")
        detection_obj: Optional[DetectionResult] = rt.get("detection")
        if (isinstance(err, dict) and err) or detection_obj is None:
            elapsed = (time.perf_counter() - t0) * 1000.0
            entry = _make_trace_entry(
                "rule_assess",
                "skipped",
                elapsed,
                detail="Skipped rule assessment due to upstream detection error.",
            )
            return {
                "route_trace": _upsert_trace(state.get("route_trace", []), entry),
            }

        session = state["session"]
        assessment = rule_engine.assess_quality(session.product, detection_obj)
        cc_dict = state.get("container_check") or {}
        is_unsupported = bool(rt.get("unsupported_product", False)) or (
            cc_dict.get("reason") == "UNSUPPORTED_PRODUCT"
        )
        if is_unsupported:
            unsupported_reason = (
                f"Unsupported product '{session.product.code}': "
                "no verified ONNX detector/classifier bundle; manual review required."
            )
            reasons = [unsupported_reason] + [
                r for r in assessment.reasons if "Unsupported product" not in r
            ]
            assessment = QualityAssessmentResult(
                recommendation=AiRecommendation.NEEDS_REVIEW,
                reasons=reasons,
                defect_ratios=dict(assessment.defect_ratios),
                is_simulated=False,
            )

        rt["assessment"] = assessment
        elapsed = (time.perf_counter() - t0) * 1000.0
        entry = _make_trace_entry(
            "rule_assess",
            "ok",
            elapsed,
            detail=f"recommendation={assessment.recommendation.value}; reasons={len(assessment.reasons)}",
        )
        return {
            "runtime_objects": rt,
            "assessment": _assessment_to_dict(assessment),
            "last_completed_node": "rule_assess",
            "last_successful_stage": "rule_assess",
            "route_trace": _upsert_trace(state.get("route_trace", []), entry),
        }

    def vlm_deep_analysis(state: InspectionGraphState) -> dict[str, Any]:
        if "vlm_deep_analysis" in _resumed_stages(state):
            return {}

        t0 = time.perf_counter()
        rt = dict(state.get("runtime_objects") or {})
        active_adapter = rt.get("adapter") or default_adapter
        manifest = _read_manifest_info(active_adapter)
        vlm_cfg = manifest.get("vlm") if isinstance(manifest.get("vlm"), dict) else {}
        default_vlm_model = str(vlm_cfg.get("model_version") or "Qwen3-VL-4B-Instruct-Q4_K_M")

        session = state["session"]
        detection_obj: Optional[DetectionResult] = rt.get("detection")
        if detection_obj is None and isinstance(state.get("detection"), dict):
            detection_obj, _, _ = _detection_from_dict(state["detection"])  # type: ignore[arg-type]
        if detection_obj is None:
            detection_obj = DetectionResult(
                0, {}, 0.0, is_simulated=False, defect_classification_available=False
            )

        active_vlm_fn = rt.get("vlm_fn") or default_vlm_fn or vlm_client.request_deep_analysis
        vlm_image = _coerce_frame_for_vlm(state.get("frame"))
        settings = state.get("settings")

        try:
            analysis = _invoke_vlm_callable(
                active_vlm_fn,
                session,
                detection_obj,
                vlm_image,
                settings,
            )
        except Exception as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            err_code = (
                VlmErrorCode.TIMEOUT
                if isinstance(exc, (socket.timeout, TimeoutError))
                else VlmErrorCode.SERVICE_UNAVAILABLE
            )
            err_analysis = VlmAnalysis.client_error(
                err_code,
                f"{type(exc).__name__}: {exc}",
                retryable=True,
            )
            rt["vlm_analysis"] = err_analysis
            err = {
                "stage": "vlm_deep_analysis",
                "code": err_code.value,
                "message": f"{type(exc).__name__}: {exc}",
                "retryable": True,
            }
            entry = _make_trace_entry(
                "vlm_deep_analysis",
                "error",
                elapsed,
                model_file=default_vlm_model,
                prompt_version=None,
                detail=err["message"],
            )
            return {
                "runtime_objects": rt,
                "vlm_analysis": err_analysis.to_dict(),
                "error": err,
                "phase": "paused_vlm_error",
                "route_trace": _upsert_trace(state.get("route_trace", []), entry),
            }

        elapsed = (time.perf_counter() - t0) * 1000.0
        rt["vlm_analysis"] = analysis
        executed_backend = getattr(analysis, "backend", None)
        executed_prompt_version = getattr(analysis, "prompt_version", None)
        if executed_backend:
            rt["vlm_backend"] = executed_backend
        model_label = analysis.model or default_vlm_model

        if analysis.is_error:
            err_obj = analysis.error
            retryable = True if err_obj is None else bool(err_obj.retryable)
            err_code_str = err_obj.code.value if err_obj is not None else "VLM_ERROR"
            err_msg = err_obj.message if err_obj is not None else "VLM deep analysis failed."
            err = {
                "stage": "vlm_deep_analysis",
                "code": err_code_str,
                "message": err_msg,
                "retryable": retryable,
            }
            entry = _make_trace_entry(
                "vlm_deep_analysis",
                "error",
                elapsed,
                model_file=model_label,
                prompt_version=executed_prompt_version,
                detail=err_msg,
            )
            return {
                "runtime_objects": rt,
                "vlm_analysis": analysis.to_dict(),
                "error": err,
                "phase": "paused_vlm_error" if retryable else "halted_error",
                "route_trace": _upsert_trace(state.get("route_trace", []), entry),
            }

        entry = _make_trace_entry(
            "vlm_deep_analysis",
            "ok",
            elapsed,
            model_file=model_label,
            prompt_version=executed_prompt_version,
            detail=f"status={analysis.status.value}; defects={len(analysis.defects)}",
        )
        return {
            "runtime_objects": rt,
            "vlm_analysis": analysis.to_dict(),
            "error": None,
            "last_completed_node": "vlm_deep_analysis",
            "last_successful_stage": "vlm_deep_analysis",
            "route_trace": _upsert_trace(state.get("route_trace", []), entry),
        }

    def checkpoint_handoff(state: InspectionGraphState) -> dict[str, Any]:
        t0 = time.perf_counter()
        rt = dict(state.get("runtime_objects") or {})
        active_adapter = rt.get("adapter") or default_adapter
        manifest = _read_manifest_info(active_adapter)
        vlm_cfg = manifest.get("vlm") if isinstance(manifest.get("vlm"), dict) else {}

        trace = list(state.get("route_trace") or [])
        has_vlm_trace = any(item.get("node") == "vlm_deep_analysis" for item in trace)
        if not has_vlm_trace:
            if not bool(state.get("enable_vlm", False)):
                skip_reason = "Skipped: enable_vlm=False"
            elif isinstance(state.get("error"), dict) and state.get("error"):
                skip_reason = "Skipped due to prior stage error"
            else:
                skip_reason = "Skipped by conditional policy (PASS with defect classes and MATCH pre-check)"
            vlm_skip_entry = _make_trace_entry(
                "vlm_deep_analysis",
                "skipped",
                0.0,
                model_file=str(vlm_cfg.get("model_version") or ""),
                prompt_version=None,
                detail=skip_reason,
            )
            trace = _upsert_trace(trace, vlm_skip_entry)

        err = state.get("error")
        has_error = isinstance(err, dict) and bool(err)
        if has_error:
            handoff_status = "halted_error"
            if err.get("stage") == "vlm_deep_analysis" and bool(err.get("retryable", True)):
                phase = "paused_vlm_error"
            else:
                phase = "failed"
            handoff_trace_status = "error"
            last_completed = state.get("last_completed_node")
            last_successful = state.get("last_successful_stage")
            detail = f"Halted with error at {err.get('stage')}: {err.get('message')}"
        else:
            handoff_status = "ready_for_pending_review"
            phase = "ready_for_submission"
            handoff_trace_status = "ok"
            last_completed = "checkpoint_handoff"
            last_successful = "checkpoint_handoff"
            detail = f"Ready for pending review handoff (operation_id={state.get('operation_id')})"

        elapsed = (time.perf_counter() - t0) * 1000.0
        handoff_entry = _make_trace_entry(
            "checkpoint_handoff",
            handoff_trace_status,
            elapsed,
            detail=detail,
        )
        trace = _upsert_trace(trace, handoff_entry)

        temp_state: InspectionGraphState = dict(state)  # type: ignore[assignment]
        temp_state["route_trace"] = trace
        temp_state["phase"] = phase
        temp_state["handoff_status"] = handoff_status
        node_versions = _build_node_versions(temp_state, manifest)

        return {
            "route_trace": trace,
            "node_versions": node_versions,
            "handoff_status": handoff_status,
            "phase": phase,
            "workstation_released": bool(state.get("workstation_released", False)),
            "last_completed_node": last_completed,
            "last_successful_stage": last_successful,
        }

    nodes = {
        "container_precheck": container_precheck,
        "yolo_detect": yolo_detect,
        "rule_assess": rule_assess,
        "vlm_deep_analysis": vlm_deep_analysis,
        "checkpoint_handoff": checkpoint_handoff,
    }

    if not force_fallback:
        try:
            from langgraph.graph import END, START, StateGraph

            graph = StateGraph(InspectionGraphState)
            for name, fn in nodes.items():
                graph.add_node(name, fn)
            graph.add_edge(START, "container_precheck")
            graph.add_edge("container_precheck", "yolo_detect")
            graph.add_edge("yolo_detect", "rule_assess")
            graph.add_conditional_edges(
                "rule_assess",
                should_run_vlm,
                {
                    "vlm_deep_analysis": "vlm_deep_analysis",
                    "checkpoint_handoff": "checkpoint_handoff",
                },
            )
            graph.add_edge("vlm_deep_analysis", "checkpoint_handoff")
            graph.add_edge("checkpoint_handoff", END)
            return graph.compile()
        except ImportError:
            pass

    return _SequentialFallbackGraph(nodes=nodes, router=should_run_vlm)


def run_inspection_graph(
    session: InspectionSession,
    frame: Union[QImage, np.ndarray, bytes, None],
    *,
    evidence: Optional[Union[EvidenceImage, Sequence[EvidenceImage]]] = None,
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
    enable_vlm: bool = False,
    preset: Optional[str] = None,
    operation_id: Optional[str] = None,
    attempt_no: int = 1,
    batch_no: int = 1,
    resume_checkpoint: Optional[dict[str, Any]] = None,
    adapter: Optional[KhangAiAdapter] = None,
    yolo_engine: Optional[YoloEngine] = None,
    vlm_fn: Optional[Callable[..., VlmAnalysis]] = None,
    force_vlm: bool = False,
    force_fallback: bool = False,
    scene_condition: str = "single_product",
    allow_missing_model_fallback: bool = False,
) -> dict[str, Any]:
    """Execute the 5-node inspection graph and return checkpoint + domain objects."""
    if session is None:
        raise ValueError("session is required.")

    if evidence is None:
        evidence_list: list[EvidenceImage] = []
    elif isinstance(evidence, EvidenceImage):
        evidence_list = [evidence]
    else:
        evidence_list = list(evidence)

    explicit_op_id = (
        str(operation_id).strip()
        if operation_id is not None and str(operation_id).strip()
        else None
    )
    op_id = explicit_op_id or str(session.session_id)
    frame_sha256 = _compute_frame_fingerprint(frame)
    execution_id = f"exec-{uuid.uuid4().hex[:12]}"

    hydrated, rt_updates = _hydrate_resume_state(
        resume_checkpoint,
        fallback_operation_id=op_id,
        explicit_operation_id=explicit_op_id,
        fallback_attempt_no=int(attempt_no),
        fallback_batch_no=int(batch_no),
        session=session,
        preset=preset,
        current_frame_sha256=frame_sha256,
    )

    active_adapter = adapter or KhangAiAdapter()
    active_vlm_fn = vlm_fn or vlm_client.request_deep_analysis
    runtime_objects: dict[str, Any] = {
        **rt_updates,
        "adapter": active_adapter,
        "yolo_engine": yolo_engine,
        "vlm_fn": active_vlm_fn,
        "force_vlm": bool(force_vlm),
        "scene_condition": scene_condition,
        "allow_missing_model_fallback": bool(allow_missing_model_fallback),
        "frame_sha256": frame_sha256,
    }

    initial_state: InspectionGraphState = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "execution_id": execution_id,
        "operation_id": hydrated["operation_id"],
        "attempt_no": hydrated["attempt_no"],
        "batch_no": hydrated["batch_no"],
        "box_code": session.box_code.text,
        "declared_product": session.product.code,
        "phase": hydrated["phase"],
        "last_completed_node": hydrated["last_completed_node"],
        "last_successful_stage": hydrated["last_successful_stage"],
        "route_trace": hydrated["route_trace"],
        "node_versions": hydrated["node_versions"],
        "container_check": hydrated["container_check"],
        "detection": hydrated["detection"],
        "assessment": hydrated["assessment"],
        "vlm_analysis": hydrated["vlm_analysis"],
        "handoff_status": hydrated["handoff_status"],
        "workstation_released": hydrated["workstation_released"],
        "error": hydrated["error"],
        "session": session,
        "frame": frame,
        "evidence": evidence_list,
        "settings": settings,
        "enable_vlm": bool(enable_vlm),
        "preset": hydrated.get("preset", preset),
        "resume_checkpoint": resume_checkpoint,
        "runtime_objects": runtime_objects,
    }

    compiled = build_inspection_graph(
        adapter=active_adapter,
        yolo_engine=yolo_engine,
        vlm_fn=active_vlm_fn,
        force_fallback=force_fallback,
    )
    final_state: InspectionGraphState = compiled.invoke(initial_state)

    rt = final_state.get("runtime_objects") or {}
    container_check_obj: Optional[ContainerCheckResult] = rt.get("container_check")
    detection_obj: Optional[DetectionResult] = rt.get("detection")
    assessment_obj: Optional[QualityAssessmentResult] = rt.get("assessment")
    vlm_obj: Optional[VlmAnalysis] = rt.get("vlm_analysis")
    yolo_out: Optional[YoloInferenceOutput] = rt.get("yolo_output")
    boxes: list[BoundingBox] = list(rt.get("boxes") or [])

    # Sync resumed detection units onto evidence count image if provided after resume.
    if evidence_list and detection_obj is not None:
        count_ev = evidence_list[-1]
        det_dict = final_state.get("detection") or {}
        if not count_ev.model_file and det_dict.get("model_file"):
            count_ev.model_file = str(det_dict["model_file"])
        if not count_ev.units and boxes:
            count_ev.units = [
                DetectedUnit(b.x1, b.y1, b.width, b.height, b.label, b.confidence)
                for b in boxes
                if b.width > 0 and b.height > 0
            ]

    record: Optional[InspectionRecord] = None
    if detection_obj is not None and assessment_obj is not None:
        record = InspectionRecord(
            session=session,
            evidence=list(evidence_list),
            detection=detection_obj,
            assessment=assessment_obj,
            deep_analysis=None if (vlm_obj is None or vlm_obj.is_error) else vlm_obj,
        )

    checkpoint = extract_checkpoint(final_state)
    return {
        "checkpoint": checkpoint,
        "execution_id": checkpoint["execution_id"],
        "operation_id": checkpoint["operation_id"],
        "phase": checkpoint["phase"],
        "handoff_status": checkpoint["handoff_status"],
        "workstation_released": checkpoint["workstation_released"],
        "last_completed_node": checkpoint["last_completed_node"],
        "last_successful_stage": checkpoint["last_successful_stage"],
        "route_trace": checkpoint["route_trace"],
        "node_versions": checkpoint["node_versions"],
        "error": checkpoint["error"],
        "session": session,
        "evidence": evidence_list,
        "container_check": container_check_obj,
        "yolo_output": yolo_out,
        "boxes": boxes,
        "detection": detection_obj,
        "assessment": assessment_obj,
        "vlm_analysis": vlm_obj,
        "record": record,
        "used_fallback": bool(getattr(compiled, "is_fallback", False)),
    }


# ---------------------------------------------------------------------------
# Async Review Handoff Coordinator (idempotent by operation_id)
# ---------------------------------------------------------------------------


class AsyncReviewHandoffCoordinator:
    """Coordinate idempotent ``Pending Review`` submission and immediate next-box opening.

    Supports both ``MockRepository`` and ``PostgresRepository``-style repository APIs
    (``resolve_box``, ``create_session``, ``submit_for_review(..., coverage_confirmed=True)``).
    """

    def __init__(self, repo: Optional[Any] = None) -> None:
        self._repo = repo
        self._lock = threading.Lock()
        self._submitted_by_op: dict[tuple[int, str], dict[str, Any]] = {}
        self._next_session_by_op: dict[tuple[int, str, str], dict[str, Any]] = {}
        self._next_locks: dict[tuple[int, str, str], threading.Lock] = {}

    def _resolve_repo(self, repo: Optional[Any]) -> Any:
        target = repo if repo is not None else self._repo
        if target is None:
            raise ValueError("A repository instance is required.")
        return target

    @staticmethod
    def _resolve_operation_id(
        record: InspectionRecord,
        operation_id: Optional[str],
        checkpoint: Optional[dict[str, Any]],
    ) -> str:
        if operation_id is not None and str(operation_id).strip():
            return str(operation_id).strip()
        if isinstance(checkpoint, dict) and str(checkpoint.get("operation_id") or "").strip():
            return str(checkpoint["operation_id"]).strip()
        return str(record.session.session_id)

    @staticmethod
    def _find_in_memory_record(repo: Any, op_id: str) -> Optional[InspectionRecord]:
        # Only inspect `repo.records` automatically when it is an in-memory attribute (MockRepository),
        # not a @property that executes a full PostgreSQL query.
        if isinstance(getattr(type(repo), "records", None), property):
            return None
        records = getattr(repo, "records", None)
        if not isinstance(records, list):
            return None
        marker = f"operation_id={op_id}"
        for existing in records:
            if existing.session_id == op_id:
                return existing
            if any(marker in (ev.details or "") for ev in (existing.audit_trail or [])):
                return existing
        return None

    @staticmethod
    def _finalize_handoff_checkpoint(
        checkpoint: Optional[dict[str, Any]],
        *,
        operation_id: str,
        record: InspectionRecord,
    ) -> dict[str, Any]:
        cp = copy.deepcopy(checkpoint) if isinstance(checkpoint, dict) else {}
        cp.setdefault("schema_version", CHECKPOINT_SCHEMA_VERSION)
        cp["operation_id"] = operation_id
        cp["box_code"] = record.session.box_code.text
        cp["declared_product"] = record.session.product.code
        cp["phase"] = "submitted"
        cp["handoff_status"] = "pending_review"
        cp["workstation_released"] = True
        cp["session_id"] = record.session_id
        return cp

    def is_submitted(self, operation_id: str, *, repo: Optional[Any] = None) -> bool:
        target_repo = self._resolve_repo(repo)
        op_id = str(operation_id).strip()
        with self._lock:
            if (id(target_repo), op_id) in self._submitted_by_op:
                return True
        return self._find_in_memory_record(target_repo, op_id) is not None

    def get_submission(
        self, operation_id: str, *, repo: Optional[Any] = None
    ) -> Optional[dict[str, Any]]:
        target_repo = self._resolve_repo(repo)
        op_id = str(operation_id).strip()
        with self._lock:
            cached = self._submitted_by_op.get((id(target_repo), op_id))
            if cached is not None:
                return {**cached, "checkpoint": copy.deepcopy(cached["checkpoint"])}
        return None

    def submit_pending_review(
        self,
        record: InspectionRecord,
        *,
        operation_id: Optional[str] = None,
        checkpoint: Optional[dict[str, Any]] = None,
        coverage_confirmed: bool = True,
        repo: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Submit ``record`` to ``Pending Review`` idempotently by ``operation_id``."""
        target_repo = self._resolve_repo(repo)
        op_id = self._resolve_operation_id(record, operation_id, checkpoint)
        cache_key = (id(target_repo), op_id)

        with self._lock:
            cached = self._submitted_by_op.get(cache_key)
            if cached is not None:
                return {
                    **cached,
                    "checkpoint": copy.deepcopy(cached["checkpoint"]),
                    "idempotent_replay": True,
                }

            existing = self._find_in_memory_record(target_repo, op_id)
            if existing is not None:
                cp = self._finalize_handoff_checkpoint(
                    checkpoint, operation_id=op_id, record=existing
                )
                result = {
                    "operation_id": op_id,
                    "record": existing,
                    "submitted_record": existing,
                    "session": existing.session,
                    "checkpoint": cp,
                    "workstation_released": True,
                    "handoff_status": "pending_review",
                    "status": existing.session.status,
                    "idempotent_replay": True,
                }
                self._submitted_by_op[cache_key] = result
                return {**result, "checkpoint": copy.deepcopy(cp)}

            target_repo.submit_for_review(record, coverage_confirmed=coverage_confirmed)
            marker = f"operation_id={op_id}"
            if not any(marker in (ev.details or "") for ev in record.audit_trail):
                record.audit_trail.append(
                    AuditEvent(
                        action="Async Handoff (Pending Review)",
                        actor=record.session.inspector,
                        role="Inspector",
                        details=f"{marker}; workstation_released=True",
                    )
                )

            cp = self._finalize_handoff_checkpoint(
                checkpoint, operation_id=op_id, record=record
            )
            result = {
                "operation_id": op_id,
                "record": record,
                "submitted_record": record,
                "session": record.session,
                "checkpoint": cp,
                "workstation_released": True,
                "handoff_status": "pending_review",
                "status": record.session.status,
                "idempotent_replay": False,
            }
            self._submitted_by_op[cache_key] = result
            return {**result, "checkpoint": copy.deepcopy(cp)}

    def submit_and_open_next_box(
        self,
        record: InspectionRecord,
        next_box: Optional[Union[BoxCode, str]] = None,
        *,
        next_box_code: Optional[Union[BoxCode, str]] = None,
        next_order: Optional[Order] = None,
        inspector: Optional[str] = None,
        station: Optional[str] = None,
        operation_id: Optional[str] = None,
        checkpoint: Optional[dict[str, Any]] = None,
        coverage_confirmed: bool = True,
        repo: Optional[Any] = None,
    ) -> dict[str, Any]:
        """Submit box A to ``Pending Review`` and immediately open a new session for box B."""
        if next_box is not None and next_box_code is not None:
            raise ValueError("Pass either next_box or next_box_code, not both.")
        target_next = next_box if next_box is not None else next_box_code
        if target_next is None:
            raise ValueError("next_box (or next_box_code) is required.")

        target_repo = self._resolve_repo(repo)
        submitted = self.submit_pending_review(
            record,
            operation_id=operation_id,
            checkpoint=checkpoint,
            coverage_confirmed=coverage_confirmed,
            repo=target_repo,
        )
        op_id = submitted["operation_id"]

        if isinstance(target_next, BoxCode):
            box_key = target_next.text
        else:
            box_key = str(target_next).strip().upper()
        next_cache_key = (id(target_repo), op_id, box_key)

        with self._lock:
            key_lock = self._next_locks.setdefault(next_cache_key, threading.Lock())

        with key_lock:
            with self._lock:
                cached_next = self._next_session_by_op.get(next_cache_key)
                if cached_next is not None:
                    return {**submitted, **cached_next}

            if isinstance(target_next, BoxCode) and next_order is not None:
                box_b, order_b = target_next, next_order
            else:
                code_text = target_next.text if isinstance(target_next, BoxCode) else str(target_next)
                box_b, order_b = target_repo.resolve_box(code_text)

            next_inspector = inspector or record.session.inspector
            next_station = station or record.session.station
            next_session = target_repo.create_session(box_b, order_b, next_inspector, next_station)

            next_payload = {
                "next_session": next_session,
                "next_box_code": box_b,
                "next_order": order_b,
            }
            with self._lock:
                self._next_session_by_op[next_cache_key] = next_payload
            return {**submitted, **next_payload}
