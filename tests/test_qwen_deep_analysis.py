"""Unit tests for multi-hardware Qwen-VL Deep Analysis configuration and inference.

Covers:
1. Configuration precedence: ``os.environ`` > ``.env`` > ``AppSettings.ai_model`` > ``"auto"``.
2. Automatic LM Studio ``/v1/models`` discovery in ``"auto"`` mode (skipping embedding/rerank models)
   and HTTP 400/404 fallback when a developer swaps models without updating config.
3. Hardware profile tuning (4 GB VRAM defaults vs 8 GB+ overrides for image size, tokens, timeout).
4. End-to-end 90s/120s timeout forwarding (no 30s server cap, no 5s Demo Mode clamp) and explicit
   ``VlmErrorCode.TIMEOUT`` reporting.
5. In-memory image downscaling (1080p -> <= 512px JPEG) without mutating raw evidence on disk.
6. Normalization of benign small-VLM JSON omissions (``"85%"``, missing OCR confidence, severity
   aliases) while keeping ``parse_vlm_response`` / ``model_analysis`` strict.
7. Model conflict safety: ONNX on ``CPUExecutionProvider`` + serialized LM Studio calls.
8. ``SettingsPage`` ``ai_model`` persistence and Inspector multi-angle capture -> Deep Analysis UI flow.
"""

from __future__ import annotations

import base64
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(ROOT_DIR), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from PIL import Image
from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from agroscan.models.inspection_models import DetectionResult
from agroscan.models.vlm_models import (
    VlmErrorCode,
    VlmSchemaError,
    model_analysis,
    normalize_vlm_findings,
    parse_vlm_response,
)
from agroscan.services.app_settings import AppSettings, ConnectionSettings
from agroscan.services.mock_repository import MockRepository
from agroscan.services import vlm_client, vlm_config
from agroscan.ui.components.evidence_viewer_dialog import CaptureSaveDialog
from agroscan.ui.pages.live_inspection_page import LiveInspectionPage
from agroscan.ui.pages.settings_page import SettingsPage
from server import qwen_service


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _sample_png_b64() -> str:
    buf = BytesIO()
    Image.new("RGB", (64, 64), (210, 180, 70)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _valid_findings() -> dict:
    return {
        "defects": [
            {
                "defect_class": "bruised",
                "count": 2,
                "severity": "major",
                "confidence": 0.85,
                "description": "Minor surface bruising visible.",
            }
        ],
        "ocr": {
            "readable": True,
            "fields": [{"key": "Box Code", "value": "AGS:DH00123-07/10", "confidence": 0.9}],
            "raw_text": "AGS:DH00123-07/10",
        },
        "observations": ["Two bananas show surface bruising."],
        "assessment": "Mild bruising detected.",
        "uncertainty": {"level": "low", "score": 0.2, "reasons": ["Clear lighting."]},
        "suggestion": "Review bruised items.",
    }


class TestQwenDeepAnalysisMultiHardware(unittest.TestCase):
    def setUp(self) -> None:
        vlm_config.clear_model_cache()

    def tearDown(self) -> None:
        vlm_config.clear_model_cache()

    def test_vlm_config_precedence_and_safe_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("AGROSCAN_VLM_")}

            with patch.dict(os.environ, clean_env, clear=True):
                # 1. Pure defaults: safe for 4 GB VRAM and model-agnostic ("auto")
                cfg_default = vlm_config.resolve_vlm_config(env_path=env_file)
                self.assertEqual(cfg_default.model, "auto")
                self.assertEqual(cfg_default.max_image_dim, 512)
                self.assertEqual(cfg_default.max_tokens, 450)
                self.assertGreaterEqual(cfg_default.upstream_timeout_s, 120.0)

                # 2. AppSettings / ConnectionSettings overrides default "auto"
                cfg_settings = vlm_config.resolve_vlm_config(
                    ConnectionSettings(ai_model="qwen2.5-vl-3b-instruct"),
                    env_path=env_file,
                )
                self.assertEqual(cfg_settings.model, "qwen2.5-vl-3b-instruct")

                # 3. Local .env overrides AppSettings (e.g. teammate with 16 GB GPU profile)
                env_file.write_text(
                    "AGROSCAN_VLM_MODEL=qwen2.5-vl-7b-instruct\n"
                    "AGROSCAN_VLM_MAX_IMAGE_DIM=768\n"
                    "AGROSCAN_VLM_MAX_TOKENS=600\n"
                    "AGROSCAN_VLM_UPSTREAM_TIMEOUT_S=90\n",
                    encoding="utf-8",
                )
                cfg_dotenv = vlm_config.resolve_vlm_config(
                    ConnectionSettings(ai_model="qwen2.5-vl-3b-instruct"),
                    env_path=env_file,
                )
                self.assertEqual(cfg_dotenv.model, "qwen2.5-vl-7b-instruct")
                self.assertEqual(cfg_dotenv.max_image_dim, 768)
                self.assertEqual(cfg_dotenv.max_tokens, 600)
                self.assertEqual(cfg_dotenv.upstream_timeout_s, 90.0)

                # 4. Process os.environ beats .env
                with patch.dict(os.environ, {"AGROSCAN_VLM_MODEL": "qwen3-vl-8b-instruct"}):
                    cfg_env = vlm_config.resolve_vlm_config(
                        ConnectionSettings(ai_model="qwen2.5-vl-3b-instruct"),
                        env_path=env_file,
                    )
                    self.assertEqual(cfg_env.model, "qwen3-vl-8b-instruct")

    def test_auto_mode_discovers_any_loaded_vision_model_and_skips_embeddings(self) -> None:
        self.assertEqual(
            vlm_config.pick_lm_studio_vision_model(
                ["text-embedding-nomic-embed-text-v1.5", "qwen2.5-vl-3b-instruct"],
                "auto",
            ),
            "qwen2.5-vl-3b-instruct",
        )
        self.assertEqual(
            vlm_config.pick_lm_studio_vision_model(
                ["bge-reranker-large", "qwen2.5-vl-7b-instruct"],
                "auto",
            ),
            "qwen2.5-vl-7b-instruct",
        )

        # Simulate two different teammates' LM Studio servers under "auto" mode
        for teammate_model in ("qwen2.5-vl-3b-instruct", "qwen2.5-vl-7b-instruct"):
            vlm_config.clear_model_cache()
            called_models: list[str] = []

            class _JsonResp:
                def __init__(self, obj: dict) -> None:
                    self._raw = json.dumps(obj).encode("utf-8")

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self, _n: int = -1) -> bytes:
                    return self._raw

            class _TeammateOpener:
                def open(self, req, timeout=0):
                    if req.full_url.endswith("/models"):
                        return _JsonResp(
                            {
                                "data": [
                                    {"id": "text-embedding-nomic-embed-text-v1.5"},
                                    {"id": teammate_model},
                                ]
                            }
                        )
                    payload = json.loads(req.data.decode("utf-8"))
                    called_models.append(payload["model"])
                    return _JsonResp(
                        {
                            "model": teammate_model,
                            "choices": [{"message": {"content": json.dumps(_valid_findings())}}],
                        }
                    )

            ctx = {"image_mime": "image/png", "timeout_s": 90}
            with patch("server.qwen_service.urllib.request.build_opener", return_value=_TeammateOpener()):
                out = qwen_service._call_lm_studio(
                    _sample_png_b64(),
                    ctx,
                    "http://127.0.0.1:1234/v1/chat/completions",
                    "auto",
                )
            self.assertIsNotNone(out)
            self.assertEqual(called_models, [teammate_model])
            self.assertEqual(ctx.get("resolved_model"), teammate_model)

    def test_explicit_wrong_model_falls_back_to_loaded_vision_model_on_400(self) -> None:
        called_models: list[str] = []

        class _JsonResp:
            def __init__(self, obj: dict) -> None:
                self._raw = json.dumps(obj).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n: int = -1) -> bytes:
                return self._raw

        class _FallbackOpener:
            def open(self, req, timeout=0):
                if req.full_url.endswith("/models"):
                    return _JsonResp(
                        {
                            "data": [
                                {"id": "text-embedding-nomic-embed-text-v1.5"},
                                {"id": "qwen2.5-vl-3b-instruct"},
                            ]
                        }
                    )
                payload = json.loads(req.data.decode("utf-8"))
                called_models.append(payload["model"])
                if payload["model"] != "qwen2.5-vl-3b-instruct":
                    raise urllib.error.HTTPError(
                        req.full_url, 400, "Bad Request", {}, BytesIO(b'{"error":"No models loaded"}')
                    )
                return _JsonResp(
                    {
                        "model": "qwen2.5-vl-3b-instruct",
                        "choices": [{"message": {"content": json.dumps(_valid_findings())}}],
                    }
                )

        with patch("server.qwen_service.urllib.request.build_opener", return_value=_FallbackOpener()):
            out = qwen_service._call_lm_studio(
                _sample_png_b64(),
                {"image_mime": "image/png", "timeout_s": 90},
                "http://127.0.0.1:1234/v1/chat/completions",
                "Qwen2.5-VL-7B-Instruct",
            )
        self.assertIsNotNone(out)
        self.assertEqual(called_models, ["Qwen2.5-VL-7B-Instruct", "qwen2.5-vl-3b-instruct"])

    def test_client_forwards_90s_timeout_and_auto_resolves_via_qwen_service(self) -> None:
        repo = MockRepository()
        box_code, order = repo.resolve_box("AGS:DH00123-07/10")
        session = repo.create_session(box_code, order, "inspector", "STATION-01")
        detection = DetectionResult(total_objects=10, class_counts={"fresh": 9, "bruised": 1}, mean_confidence=0.91)

        seen_timeouts: list[float] = []
        seen_models: list[str] = []

        class _JsonResp:
            def __init__(self, obj: dict) -> None:
                self._raw = json.dumps(obj).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n: int = -1) -> bytes:
                return self._raw

        real_build_opener = urllib.request.build_opener

        class _FakeOpener:
            def __init__(self, real_opener) -> None:
                self._real = real_opener

            def open(self, req, data=None, timeout=0):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if ":1234/" in url:
                    if url.endswith("/models"):
                        return _JsonResp({"data": [{"id": "qwen2.5-vl-3b-instruct"}]})
                    seen_timeouts.append(float(timeout))
                    body = json.loads(req.data.decode("utf-8"))
                    seen_models.append(body["model"])
                    return _JsonResp(
                        {
                            "model": "qwen2.5-vl-3b-instruct",
                            "choices": [{"message": {"content": json.dumps(_valid_findings())}}],
                        }
                    )
                return self._real.open(req, data, timeout)

        srv = qwen_service.create_server(
            "127.0.0.1",
            0,
            lm_studio_url="http://127.0.0.1:1234/v1/chat/completions",
            model_name="auto",
        )
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            cfg = ConnectionSettings(ai_url=f"http://127.0.0.1:{port}", ai_timeout_s=90, ai_model="auto")
            img = QImage(320, 240, QImage.Format.Format_RGB888)
            img.fill(QColor(220, 190, 60))
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("AGROSCAN_VLM_")}
            with (
                patch.dict(os.environ, clean_env, clear=True),
                patch(
                    "server.qwen_service.urllib.request.build_opener",
                    side_effect=lambda *handlers: _FakeOpener(real_build_opener(*handlers)),
                ),
            ):
                result = vlm_client.request_deep_analysis(
                    session, detection, img, settings=cfg, fallback_to_mock=False
                )
        finally:
            srv.shutdown()
            srv.server_close()

        self.assertFalse(result.is_error, f"Expected OK, got error: {result.error}")
        self.assertEqual(seen_timeouts, [90.0])
        self.assertEqual(seen_models, ["qwen2.5-vl-3b-instruct"])
        self.assertEqual(result.model, "qwen2.5-vl-3b-instruct")

    def test_vlm_analysis_thread_does_not_clamp_90s_timeout_in_demo_mode(self) -> None:
        _ensure_qapp()
        repo = MockRepository()
        box_code, order = repo.resolve_box("AGS:DH00123-07/10")
        session = repo.create_session(box_code, order, "inspector", "STATION-01")
        detection = DetectionResult(total_objects=8, class_counts={"fresh": 8}, mean_confidence=0.92)

        with tempfile.TemporaryDirectory() as tmp:
            settings = AppSettings(Path(tmp) / "test.ini")
            settings.save(ConnectionSettings(ai_url="http://127.0.0.1:8000", ai_timeout_s=90))

            captured_timeout: list[float] = []
            completed: list[tuple[int, object]] = []

            def _fake_request(**kwargs):
                captured_timeout.append(float(kwargs["timeout_s"]))
                return model_analysis(_valid_findings(), "req-1", "qwen2.5-vl-3b-instruct", 120)

            worker = vlm_client.VlmAnalysisThread()
            worker.analysis_completed.connect(lambda tok, res: completed.append((tok, res)))
            with patch.object(vlm_client, "request_deep_analysis", side_effect=_fake_request):
                worker.start_request(7, session, detection, None, settings, fallback_to_mock=True)
                self.assertTrue(worker.wait(5000))
            QCoreApplication.processEvents()

        self.assertEqual(captured_timeout, [90.0])
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0][0], 7)

    def test_upstream_timeout_reports_vlm_timeout_error_not_generic_model_error(self) -> None:
        with patch("server.qwen_service._call_lm_studio", side_effect=TimeoutError("timed out")):
            raw = qwen_service.build_vlm_response(
                {"image_base64": _sample_png_b64(), "timeout_s": 90}
            )
        parsed = parse_vlm_response(raw)
        self.assertTrue(parsed.is_error)
        self.assertEqual(parsed.error.code, VlmErrorCode.TIMEOUT)
        self.assertIn("90s", parsed.error.message)

    def test_encode_image_for_vlm_downscales_1080p_without_mutating_source(self) -> None:
        _ensure_qapp()
        src_img = QImage(1920, 1080, QImage.Format.Format_RGB888)
        src_img.fill(QColor(180, 140, 60))

        b64, mime = vlm_client._encode_image_for_vlm(src_img, max_dim=512, jpeg_quality=82)
        self.assertEqual(mime, "image/jpeg")
        self.assertEqual((src_img.width(), src_img.height()), (1920, 1080))

        decoded_bytes = base64.b64decode(b64)
        self.assertTrue(decoded_bytes.startswith(b"\xff\xd8\xff"))
        with Image.open(BytesIO(decoded_bytes)) as pil_img:
            self.assertLessEqual(max(pil_img.size), 512)
            self.assertEqual(pil_img.size, (512, 288))

    def test_normalize_vlm_findings_handles_3b_omissions_while_schema_stays_strict(self) -> None:
        raw_3b_output = {
            "defects": [
                {
                    "defect_class": "bruised",
                    "count": 2,
                    "severity": "moderate",
                    "confidence": "85%",
                    "description": "Minor bruising.",
                }
            ],
            "ocr": {
                "readable": True,
                "fields": [{"key": "Box Code", "value": "AGS:DH00123-07/10"}],
                "raw_text": "AGS:DH00123-07/10",
            },
            "observations": ["Two bruises observed."],
            "assessment": "Mild bruising.",
            "uncertainty": {"level": "low"},
            "suggestion": "Inspect bruised fruits.",
            "extra_commentary": "should be stripped",
        }

        with self.assertRaises(VlmSchemaError):
            model_analysis(raw_3b_output, "req-strict", "qwen2.5-vl-3b-instruct", 100)

        normalized = normalize_vlm_findings(raw_3b_output)
        parsed = model_analysis(normalized, "req-norm", "qwen2.5-vl-3b-instruct", 100)
        self.assertFalse(parsed.is_error)
        self.assertEqual(parsed.defects[0].severity.value, "major")
        self.assertAlmostEqual(parsed.defects[0].confidence, 0.85)
        self.assertEqual(parsed.ocr.fields[0].confidence, 0.5)
        self.assertEqual(parsed.uncertainty.score, 0.2)

    def test_no_vram_conflict_onnx_uses_cpu_and_qwen_serializes_concurrent_calls(self) -> None:
        yolo_src = (SRC_DIR / "agroscan" / "services" / "yolo_engine.py").read_text(encoding="utf-8")
        clf_src = (SRC_DIR / "agroscan" / "services" / "container_classifier.py").read_text(encoding="utf-8")
        self.assertIn('providers=["CPUExecutionProvider"]', yolo_src)
        self.assertIn('providers=["CPUExecutionProvider"]', clf_src)

        in_flight = 0
        max_in_flight = 0
        counter_lock = threading.Lock()

        class _SlowResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n: int = -1) -> bytes:
                return json.dumps(
                    {"choices": [{"message": {"content": json.dumps(_valid_findings())}}]}
                ).encode("utf-8")

        class _SlowOpener:
            def open(self, req, timeout=0):
                nonlocal in_flight, max_in_flight
                with counter_lock:
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                time.sleep(0.08)
                with counter_lock:
                    in_flight -= 1
                return _SlowResp()

        results: list[object] = []

        def _worker() -> None:
            res = qwen_service._call_lm_studio(
                _sample_png_b64(),
                {"image_mime": "image/png", "timeout_s": 30},
                "http://127.0.0.1:1234/v1/chat/completions",
                "qwen2.5-vl-3b-instruct",
            )
            results.append(res)

        with patch("server.qwen_service.urllib.request.build_opener", return_value=_SlowOpener()):
            t1 = threading.Thread(target=_worker)
            t2 = threading.Thread(target=_worker)
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)

        self.assertEqual(len(results), 2)
        self.assertEqual(max_in_flight, 1)

    def test_settings_page_persists_ai_model_and_inspector_flow_works(self) -> None:
        _ensure_qapp()
        repo = MockRepository()
        with tempfile.TemporaryDirectory() as tmp:
            settings = AppSettings(Path(tmp) / "inspector.ini")
            spage = SettingsPage(settings)
            self.assertEqual(spage.form.ai_model.text(), "auto")
            spage.form.ai_url.setText("http://127.0.0.1:8000")
            spage.form.ai_model.setText("qwen2.5-vl-7b-instruct")
            spage.form.ai_timeout.setValue(90)
            spage.form.storage_path.setText(tmp)
            spage.form._on_save()
            self.assertEqual(settings.load().ai_model, "qwen2.5-vl-7b-instruct")
            spage.deleteLater()

            page = LiveInspectionPage(settings, demo=False)
            box_code, order = repo.resolve_box("AGS:DH00123-07/10")
            session = repo.create_session(box_code, order, "inspector", "STATION-01")
            page.start_session(session)
            page.feed_mode_combo.setCurrentIndex(1)

            with patch.object(
                CaptureSaveDialog, "exec", return_value=int(CaptureSaveDialog.DialogCode.Accepted)
            ):
                for _ in range(3):
                    page._on_capture()
            self.assertEqual(len(page._evidence), 3)

            captured_kwargs: dict = {}

            def _fake_deep(**kwargs):
                captured_kwargs.update(kwargs)
                return model_analysis(_valid_findings(), "req-ui", "qwen2.5-vl-7b-instruct", 420)

            with patch.object(vlm_client, "request_deep_analysis", side_effect=_fake_deep):
                page._on_deep_analysis()
                deadline = time.perf_counter() + 5.0
                while page._is_analyzing and time.perf_counter() < deadline:
                    QCoreApplication.processEvents()
                    time.sleep(0.02)

            self.assertFalse(page._is_analyzing)
            self.assertEqual(captured_kwargs.get("timeout_s"), 90)
            self.assertIsNotNone(captured_kwargs.get("image"))
            self.assertEqual(page.vlm_panel.state, "result")
            page.clear_session()
            page.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
