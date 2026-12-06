"""4-Quadrant coexistence tests for commit 9915728 (vlm_config) + Khang V3 (llama_br14_v3, LangGraph, reports)."""

from __future__ import annotations

import base64
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import urllib.request

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
for p in (str(ROOT_DIR), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from openpyxl import load_workbook
from PIL import Image
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from agroscan.models.inspection_models import (
    DetectionResult,
    ReviewerDecision,
)
from agroscan.models.vlm_models import VlmErrorCode, parse_vlm_response
from agroscan.services import vlm_client, vlm_config
from agroscan.services.app_settings import ConnectionSettings
from agroscan.services.container_classifier import ContainerCheckResult
from agroscan.services.evidence_service import encode_qimage_bytes
from agroscan.services.inspection_graph import run_inspection_graph
from agroscan.services.mock_repository import MockRepository
from agroscan.services.pdf_report_service import export_report_excel
from agroscan.services.yolo_engine import BoundingBox, YoloInferenceOutput
from server import qwen_service

_APP = QApplication.instance() or QApplication([])


class _JsonResp:
    def __init__(self, obj: dict) -> None:
        self._raw = json.dumps(obj).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, _n: int = -1) -> bytes:
        return self._raw


def _sample_findings(assessment: str = "Surface clean.") -> dict:
    return {
        "defects": [],
        "ocr": {"readable": False, "fields": [], "raw_text": ""},
        "observations": [assessment],
        "assessment": assessment,
        "uncertainty": {"level": "low", "score": 0.15, "reasons": ["Clear frame."]},
        "suggestion": "Proceed to human review.",
    }


class TestVlmV3And9915728Coexistence(unittest.TestCase):
    def setUp(self) -> None:
        vlm_config.clear_model_cache()

    def tearDown(self) -> None:
        vlm_config.clear_model_cache()

    def test_happy_path_8gb_env_auto_discovery_with_provenance_and_langgraph(self) -> None:
        repo = MockRepository(seed=1)
        box_code, order = repo.resolve_box("AGS:DH00123-07/10")
        session = repo.create_session(box_code, order, "inspector", "STATION-01")
        detection = DetectionResult(
            total_objects=6,
            class_counts={"fresh": 6},
            mean_confidence=0.92,
            is_simulated=False,
        )

        seen_models: list[str] = []
        seen_max_tokens: list[int] = []
        real_build_opener = urllib.request.build_opener

        class _FakeLmOpener:
            def __init__(self, real_opener) -> None:
                self._real = real_opener

            def open(self, req, data=None, timeout=0):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if ":1234/" in url:
                    if url.endswith("/models"):
                        return _JsonResp(
                            {
                                "data": [
                                    {"id": "text-embedding-nomic-embed-text-v1.5"},
                                    {"id": "qwen2.5-vl-7b-instruct"},
                                ]
                            }
                        )
                    payload = json.loads(req.data.decode("utf-8"))
                    seen_models.append(payload["model"])
                    seen_max_tokens.append(payload["max_tokens"])
                    return _JsonResp(
                        {
                            "model": "qwen2.5-vl-7b-instruct",
                            "choices": [
                                {"message": {"content": json.dumps(_sample_findings())}}
                            ],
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
            with tempfile.TemporaryDirectory() as tmp:
                env_file = Path(tmp) / ".env"
                env_file.write_text(
                    "AGROSCAN_VLM_MODEL=auto\n"
                    "AGROSCAN_VLM_MAX_IMAGE_DIM=768\n"
                    "AGROSCAN_VLM_JPEG_QUALITY=85\n"
                    "AGROSCAN_VLM_MAX_TOKENS=600\n"
                    "AGROSCAN_VLM_UPSTREAM_TIMEOUT_S=90\n",
                    encoding="utf-8",
                )
                clean_env = {k: v for k, v in os.environ.items() if not k.startswith("AGROSCAN_VLM_")}
                with (
                    patch.dict(os.environ, clean_env, clear=True),
                    patch(
                        "server.qwen_service.urllib.request.build_opener",
                        side_effect=lambda *h: _FakeLmOpener(real_build_opener(*h)),
                    ),
                ):
                    cfg_resolved = vlm_config.resolve_vlm_config(env_path=env_file)
                    self.assertEqual(cfg_resolved.max_image_dim, 768)
                    self.assertEqual(cfg_resolved.jpeg_quality, 85)
                    self.assertEqual(cfg_resolved.max_tokens, 600)
                    self.assertEqual(cfg_resolved.upstream_timeout_s, 90.0)

                    # Inject resolved values via process env to mirror repo-root .env
                    with patch.dict(
                        os.environ,
                        {
                            "AGROSCAN_VLM_MODEL": "auto",
                            "AGROSCAN_VLM_MAX_IMAGE_DIM": "768",
                            "AGROSCAN_VLM_JPEG_QUALITY": "85",
                            "AGROSCAN_VLM_MAX_TOKENS": "600",
                            "AGROSCAN_VLM_UPSTREAM_TIMEOUT_S": "90",
                        },
                        clear=False,
                    ):
                        img = QImage(320, 240, QImage.Format.Format_RGB888)
                        img.fill(QColor(220, 190, 60))
                        conn = ConnectionSettings(
                            ai_url=f"http://127.0.0.1:{port}",
                            ai_timeout_s=90,
                            ai_model="auto",
                        )
                        vlm_res = vlm_client.request_deep_analysis(
                            session, detection, img, settings=conn, fallback_to_mock=False
                        )
                        self.assertFalse(vlm_res.is_error, str(vlm_res.error))
                        self.assertEqual(vlm_res.model, "qwen2.5-vl-7b-instruct")
                        self.assertEqual(vlm_res.backend, "lm_studio")
                        self.assertEqual(vlm_res.prompt_version, "lm_studio_freeform_v1")

                        fake_adapter = Mock()
                        fake_adapter.is_available.return_value = True
                        fake_adapter.available_presets.return_value = ["open_box"]
                        fake_adapter.manifest = {}
                        fake_adapter.check_container.return_value = ContainerCheckResult(
                            predicted_label="banana",
                            confidence=0.96,
                            probabilities={"banana": 0.96, "other": 0.04},
                            status="MATCH",
                            reason="Matched",
                            model_file="container_4class_resnet18.onnx",
                        )
                        fake_engine = Mock()
                        fake_engine.is_loaded = True
                        fake_engine.model_path = Path("banana_defect.onnx")
                        fake_engine.infer.return_value = YoloInferenceOutput(
                            boxes=[
                                BoundingBox(10, 10, 40, 40, "fresh", 0.92, class_id=0)
                                for _ in range(6)
                            ],
                            detection=detection,
                            inference_ms=10.0,
                            model_path="banana_defect.onnx",
                        )

                        def _graph_vlm(sess, det, img_arg=None, settings=None):
                            return vlm_client.request_deep_analysis(
                                sess,
                                det,
                                img_arg,
                                settings=conn,
                                fallback_to_mock=False,
                            )

                        graph_state = run_inspection_graph(
                            session=session,
                            frame=img,
                            settings=conn,
                            enable_vlm=True,
                            force_vlm=True,
                            preset="open_box",
                            adapter=fake_adapter,
                            yolo_engine=fake_engine,
                            vlm_fn=_graph_vlm,
                        )
                        cp = graph_state["checkpoint"]
                        vlm_trace = next(
                            e for e in cp["route_trace"] if e.get("node") == "vlm_deep_analysis"
                        )
                        self.assertEqual(vlm_trace["status"], "ok")
                        self.assertEqual(vlm_trace["model_file"], "qwen2.5-vl-7b-instruct")
                        self.assertEqual(vlm_trace["prompt_version"], "lm_studio_freeform_v1")
                        self.assertEqual(graph_state["vlm_analysis"].backend, "lm_studio")
                        self.assertEqual(
                            graph_state["vlm_analysis"].prompt_version,
                            "lm_studio_freeform_v1",
                        )
        finally:
            srv.shutdown()
            srv.server_close()

        self.assertEqual(seen_models, ["qwen2.5-vl-7b-instruct", "qwen2.5-vl-7b-instruct"])
        self.assertEqual(seen_max_tokens, [600, 600])

    def test_boundary_768px_ram_resize_preserves_evidence_sha256_and_br14_v3_intact(self) -> None:
        raw_img = QImage(1920, 1080, QImage.Format.Format_RGB32)
        raw_img.fill(QColor(180, 90, 40))
        sha_before = hashlib.sha256(encode_qimage_bytes(raw_img, "PNG")).hexdigest()

        b64, mime = vlm_client._encode_image_for_vlm(raw_img, max_dim=768, jpeg_quality=85)
        sha_after = hashlib.sha256(encode_qimage_bytes(raw_img, "PNG")).hexdigest()
        self.assertEqual(sha_before, sha_after)
        self.assertEqual(mime, "image/jpeg")
        with Image.open(BytesIO(base64.b64decode(b64))) as pil_img:
            self.assertEqual(pil_img.size, (768, 432))

        for product_code in ("APPLE", "ORANGE", "BANANA"):
            spec = qwen_service.BR14_V3_PRODUCT_SPECS[product_code]
            self.assertEqual(len(spec["rules"]), 4)

    def test_negative_non_loopback_discovery_embedding_only_and_corrupt_image(self) -> None:
        with patch("urllib.request.urlopen", side_effect=AssertionError("No network for non-loopback")):
            self.assertIsNone(
                vlm_config.discover_lm_studio_model(
                    "http://example.com:1234/v1/chat/completions",
                    force_refresh=True,
                )
            )

        self.assertIsNone(
            vlm_config.pick_lm_studio_vision_model(
                ["text-embedding-nomic-embed-text-v1.5", "bge-reranker-v2-m3"],
                "auto",
            )
        )

        bad_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"NOT_A_VALID_PNG" * 8).decode("ascii")
        parsed = parse_vlm_response(qwen_service.build_vlm_response({"image_base64": bad_b64}))
        self.assertTrue(parsed.is_error)
        self.assertEqual(parsed.error.code, VlmErrorCode.IMAGE_UNUSABLE)

    def test_regression_excel_keeps_4_sheets_by_default_and_neutralizes_formulas(self) -> None:
        repo = MockRepository(seed=2)
        records = list(repo.records)
        summaries = list(repo.order_summaries())
        with tempfile.TemporaryDirectory() as tmp:
            default_xlsx = export_report_excel(
                records,
                summaries,
                output_path=Path(tmp) / "default.xlsx",
            )
            wb_def = load_workbook(default_xlsx, read_only=True)
            try:
                self.assertEqual(wb_def.sheetnames, ["Dashboard", "Inspections", "Lots", "Evidence"])
            finally:
                wb_def.close()

            formula_xlsx = export_report_excel(
                records,
                summaries,
                output_path=Path(tmp) / "formula.xlsx",
                trend_summary="=HYPERLINK(\"http://evil.example\",\"click\")",
            )
            wb_ai = load_workbook(formula_xlsx, read_only=False)
            try:
                self.assertEqual(
                    wb_ai.sheetnames,
                    ["Dashboard", "Inspections", "Lots", "Evidence", "AI Trend Summary"],
                )
                ws_ai = wb_ai["AI Trend Summary"]
                cell = ws_ai.cell(row=ws_ai.max_row, column=2)
                self.assertNotEqual(cell.data_type, "f")
                self.assertTrue(str(cell.value).startswith("'="))
            finally:
                wb_ai.close()


if __name__ == "__main__":
    unittest.main()
