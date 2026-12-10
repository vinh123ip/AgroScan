"""HTTP REST client for the Qwen-VL Deep Analysis service (T2.5, D-017).

Supports:
1. AgroScan Qwen-VL REST Server (``POST <ai_url>/api/v1/vlm/analyze``)
2. Direct LM Studio OpenAI-compatible Server (``POST <ai_url>/v1/chat/completions``)
3. Automatic fallback to ``mock_ai.simulate_deep_analysis`` when running in offline
   demo mode and the remote server is not started.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import socket
import time
from typing import Any, Optional, Union
import urllib.error
import urllib.parse
import urllib.request
import uuid

from PySide6.QtCore import QBuffer, QIODevice, QThread, Qt, Signal
from PySide6.QtGui import QImage

from agroscan.models.inspection_models import DetectionResult, InspectionSession
from agroscan.models.vlm_models import (
    SCHEMA_VERSION,
    model_analysis,
    normalize_vlm_findings,
    VlmAnalysis,
    VlmErrorCode,
    VlmSchemaError,
    parse_vlm_response,
)
from agroscan.services import mock_ai
from agroscan.services.app_settings import AppSettings, ConnectionSettings
from agroscan.services.evidence_service import encode_qimage_bytes
from agroscan.services.vlm_config import (
    AUTO_MODEL_VALUE,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_MAX_IMAGE_DIM,
    discover_lm_studio_model,
    is_auto_model,
    resolve_effective_lm_studio_model,
    resolve_vlm_config,
)

DEFAULT_LM_STUDIO_MODEL = AUTO_MODEL_VALUE


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({msg})", headers, fp)


def _validate_local_endpoint_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"Unsupported VLM URL scheme (expected http/https): {url!r}")
    if parts.username or parts.password:
        raise ValueError("Embedded credentials are not permitted in VLM URL.")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise ValueError("VLM URL is missing a valid hostname.")
    if host == "localhost":
        return url.strip()
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if ip_obj.is_loopback:
            return url.strip()
        allow_lan = os.environ.get("AGROSCAN_ALLOW_LAN_VLM", "").strip() == "1"
        if allow_lan and ip_obj.is_private and not ip_obj.is_unspecified and not ip_obj.is_multicast:
            return url.strip()
    raise ValueError(
        f"Refusing non-loopback VLM host {host!r} (local-only policy; set AGROSCAN_ALLOW_LAN_VLM=1 for private LAN)."
    )


def _extract_json_block(text: str) -> Optional[dict[str, Any]]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _encode_image_for_vlm(
    image: Optional[Union[QImage, bytes, bytearray]],
    *,
    max_dim: int = DEFAULT_MAX_IMAGE_DIM,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> tuple[str, str]:
    """Encode an in-memory copy of ``image`` sized for local VLM inference (never mutates evidence)."""
    if image is None:
        return "", "image/png"
    if isinstance(image, QImage):
        if image.isNull():
            return "", "image/png"
        scaled = image
        if max_dim > 0 and (image.width() > max_dim or image.height() > max_dim):
            scaled = image.scaled(
                max_dim,
                max_dim,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        saved = scaled.save(buf, "JPG", max(50, min(95, int(jpeg_quality))))
        raw = bytes(buf.data()) if saved else b""
        buf.close()
        if raw:
            return base64.b64encode(raw).decode("ascii"), "image/jpeg"
        return base64.b64encode(encode_qimage_bytes(scaled, "PNG")).decode("ascii"), "image/png"
    if isinstance(image, (bytes, bytearray)):
        raw = bytes(image)
        if not raw:
            return "", "image/png"
        mime = "image/jpeg" if raw.startswith(b"\xff\xd8\xff") else "image/png"
        return base64.b64encode(raw).decode("ascii"), mime
    return "", "image/png"


def _encode_image_base64(image: Optional[Union[QImage, bytes, bytearray]]) -> str:
    b64, _ = _encode_image_for_vlm(image)
    return b64


def _build_analyze_url(base_url: str) -> tuple[str, bool]:
    """Return ``(endpoint_url, is_direct_openai_chat)`` from user-configured ``ai_url``."""
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        cleaned = "http://127.0.0.1:8000"
    if cleaned.endswith("/v1/chat/completions"):
        return cleaned, True
    if cleaned.endswith("/v1"):
        return f"{cleaned}/chat/completions", True
    if cleaned.endswith("/api/v1/vlm/analyze"):
        return cleaned, False
    # Port 1234 is LM Studio's default local server port
    if ":1234" in cleaned and "/api/" not in cleaned:
        return f"{cleaned}/v1/chat/completions", True
    return f"{cleaned}/api/v1/vlm/analyze", False


def request_deep_analysis(
    session: InspectionSession,
    detection: DetectionResult,
    image: Optional[Union[QImage, bytes, bytearray]] = None,
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
    scenario: Optional[mock_ai.VlmScenario] = None,
    timeout_s: Optional[float] = None,
    fallback_to_mock: bool = False,
) -> VlmAnalysis:
    """Send an evidence image and detection context to Qwen-VL over HTTP POST."""
    # If the user explicitly selected an error simulation scenario in the UI combo box,
    # honor it directly so all 5 error states remain testable in Demo Mode.
    if scenario is not None and scenario != mock_ai.VlmScenario.NORMAL:
        res = mock_ai.simulate_deep_analysis(
            session=session,
            detection=detection,
            scenario=scenario,
            timeout_s=int(timeout_s or 10),
        )
        res.backend = "mock_ai"
        res.prompt_version = "mock_v1"
        return res

    cfg = (
        settings.load()
        if isinstance(settings, AppSettings)
        else (settings or ConnectionSettings())
    )
    effective_timeout = float(timeout_s if timeout_s is not None else cfg.ai_timeout_s)
    vlm_cfg = resolve_vlm_config(cfg)
    endpoint_url, is_openai_chat = _build_analyze_url(cfg.ai_url)
    req_id = f"req-{session.session_id.lower()}-{uuid.uuid4().hex[:6]}"
    try:
        endpoint_url = _validate_local_endpoint_url(endpoint_url)
    except ValueError as exc:
        return VlmAnalysis.client_error(
            VlmErrorCode.SERVICE_UNAVAILABLE,
            str(exc),
            retryable=False,
            request_id=req_id,
        )
    image_b64, image_mime = _encode_image_for_vlm(
        image,
        max_dim=vlm_cfg.max_image_dim,
        jpeg_quality=vlm_cfg.jpeg_quality,
    )

    started = time.perf_counter()
    target_model = (
        resolve_effective_lm_studio_model(endpoint_url, vlm_cfg.model)
        if is_openai_chat
        else vlm_cfg.model
    )

    def _build_payload(model_id: str) -> dict[str, Any]:
        if is_openai_chat:
            # Direct call to LM Studio /v1/chat/completions
            prompt = (
                "Return ONLY a valid JSON object with fields: defects (list of {defect_class, count, severity: minor|major|critical, confidence: 0..1, description}), "
                "observations (list of str), assessment (str), suggestion (str), "
                "ocr ({readable: bool, fields: [{key, value, confidence: 0..1}], raw_text}), "
                "uncertainty ({level: low|medium|high, score: 0..1, reasons}). Use English and report only visible evidence. "
                f"Context: Box={session.box_code.text}, Product={session.product.name}, "
                f"Supplier={session.order.supplier}, Counts={detection.class_counts}."
            )
            content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
            if image_b64:
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{image_mime};base64,{image_b64}"},
                    }
                )
            return {
                "model": model_id,
                "temperature": 0.2,
                "max_tokens": vlm_cfg.max_tokens,
                "messages": [{"role": "user", "content": content}],
            }
        rest_payload: dict[str, Any] = {
            "request_id": req_id,
            "session_id": session.session_id,
            "box_code": session.box_code.text,
            "product_code": session.product.code,
            "product_name": session.product.name,
            "supplier": session.order.supplier,
            "timeout_s": effective_timeout,
            "max_tokens": vlm_cfg.max_tokens,
            "detection": {
                "total_objects": detection.total_objects,
                "class_counts": detection.class_counts,
                "mean_confidence": detection.mean_confidence,
            },
            "image_base64": image_b64,
        }
        if not is_auto_model(model_id):
            rest_payload["model"] = model_id
        return rest_payload

    resp_headers = None

    def _send(model_id: str) -> dict[str, Any]:
        nonlocal resp_headers
        req = urllib.request.Request(
            endpoint_url,
            data=json.dumps(_build_payload(model_id)).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        if getattr(urllib.request.urlopen, "__module__", "") != "urllib.request":
            open_fn = urllib.request.urlopen
        else:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                _NoRedirectHandler(),
            )
            open_fn = opener.open
        with open_fn(req, timeout=effective_timeout) as resp:
            resp_headers = getattr(resp, "headers", None)
            raw_text = resp.read().decode("utf-8")
            return json.loads(raw_text)

    try:
        try:
            decoded = _send(target_model)
        except urllib.error.HTTPError as exc:
            if is_openai_chat and exc.code in (400, 404):
                discovered = discover_lm_studio_model(
                    endpoint_url, AUTO_MODEL_VALUE, force_refresh=True
                )
                if discovered and discovered != target_model:
                    target_model = discovered
                    decoded = _send(target_model)
                else:
                    raise
            else:
                raise
    except (socket.timeout, TimeoutError):
        if fallback_to_mock:
            res = mock_ai.simulate_deep_analysis(
                session, detection, scenario=mock_ai.VlmScenario.NORMAL, timeout_s=int(effective_timeout)
            )
            res.backend = "mock_ai"
            res.prompt_version = "mock_v1"
            return res
        return VlmAnalysis.client_error(
            VlmErrorCode.TIMEOUT,
            f"Qwen-VL server did not respond within {effective_timeout:.0f}s.",
            retryable=True,
            request_id=req_id,
        )
    except (urllib.error.URLError, OSError) as exc:
        if fallback_to_mock:
            res = mock_ai.simulate_deep_analysis(
                session, detection, scenario=mock_ai.VlmScenario.NORMAL, timeout_s=int(effective_timeout)
            )
            res.backend = "mock_ai"
            res.prompt_version = "mock_v1"
            return res
        return VlmAnalysis.client_error(
            VlmErrorCode.SERVICE_UNAVAILABLE,
            f"Cannot reach Qwen-VL service at {endpoint_url} — {exc}",
            retryable=True,
            request_id=req_id,
        )
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return VlmAnalysis.client_error(
            VlmErrorCode.INVALID_RESPONSE,
            f"Qwen-VL service returned non-JSON or invalid UTF-8 response: {exc}",
            retryable=True,
            request_id=req_id,
        )

    try:
        if is_openai_chat:
            try:
                content = decoded["choices"][0]["message"]["content"]
                if not isinstance(content, str):
                    raise TypeError("Model content must be a JSON string.")
                findings = _extract_json_block(content)
                if findings is None:
                    raise ValueError("No valid JSON object in model reply.")
            except (KeyError, IndexError, TypeError, ValueError):
                raise VlmSchemaError("Missing or invalid model JSON.") from None
            findings = normalize_vlm_findings(findings)
            analysis = model_analysis(findings, req_id, str(decoded.get("model") or target_model),
                                      max(1, int((time.perf_counter() - started) * 1000)))
            analysis.backend = "lm_studio_direct"
            analysis.prompt_version = "lm_studio_direct_v1"
        else:
            analysis = parse_vlm_response(decoded)
            if (
                analysis.is_error
                and fallback_to_mock
                and (scenario is None or scenario == mock_ai.VlmScenario.NORMAL)
                and analysis.error is not None
                and analysis.error.code in (
                    VlmErrorCode.MODEL_ERROR,
                    VlmErrorCode.SERVICE_UNAVAILABLE,
                    VlmErrorCode.TIMEOUT,
                )
            ):
                res = mock_ai.simulate_deep_analysis(
                    session,
                    detection,
                    scenario=mock_ai.VlmScenario.NORMAL,
                    timeout_s=int(effective_timeout),
                )
                res.backend = "mock_ai"
                res.prompt_version = "mock_v1"
                return res
            if resp_headers is not None:
                backend_hdr = resp_headers.get("X-AgroScan-VLM-Backend")
                prompt_hdr = resp_headers.get("X-AgroScan-VLM-Prompt-Version")
                analysis.backend = str(backend_hdr).strip() if backend_hdr else None
                analysis.prompt_version = str(prompt_hdr).strip() if prompt_hdr else None
        analysis.is_simulated = False
        return analysis
    except VlmSchemaError as exc:
        return VlmAnalysis.client_error(
            VlmErrorCode.INVALID_RESPONSE,
            f"VLM response violated schema {SCHEMA_VERSION}: {exc}",
            retryable=False,
            request_id=req_id,
        )


class VlmAnalysisThread(QThread):
    """Background worker so HTTP calls to Qwen-VL never freeze the PySide6 UI."""

    analysis_completed = Signal(int, object)  # (token, VlmAnalysis)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._token: int = 0
        self._session: Optional[InspectionSession] = None
        self._detection: Optional[DetectionResult] = None
        self._image: Optional[QImage] = None
        self._settings: Optional[ConnectionSettings] = None
        self._fallback_to_mock = False
        self._scenario: Optional[mock_ai.VlmScenario] = None

    def start_request(
        self,
        token: int,
        session: InspectionSession,
        detection: DetectionResult,
        image: Optional[QImage],
        settings: AppSettings,
        scenario: Optional[mock_ai.VlmScenario] = None,
        *, fallback_to_mock: bool = False,
    ) -> None:
        if self.isRunning():
            raise RuntimeError("An analysis request is already running.")
        self._token = token
        self._session = session
        self._detection = detection
        self._image = image.copy() if image is not None and not image.isNull() else None
        self._settings = settings.load()
        self._fallback_to_mock = fallback_to_mock
        self._scenario = scenario
        self.start()

    def run(self) -> None:
        if self._session is None or self._detection is None or self._settings is None:
            return
        try:
            result = request_deep_analysis(
                session=self._session,
                detection=self._detection,
                image=self._image,
                settings=self._settings,
                scenario=self._scenario,
                timeout_s=self._settings.ai_timeout_s,
                fallback_to_mock=self._fallback_to_mock,
            )
        except Exception as exc:
            result = VlmAnalysis.client_error(
                VlmErrorCode.INVALID_RESPONSE,
                f"Unexpected VLM analysis client failure: {exc}",
                retryable=True,
            )
        self.analysis_completed.emit(self._token, result)
