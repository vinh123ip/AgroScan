"""Tests for LangGraph inspection flow, fallback parity, resume, and async handoff (BL-03)."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import numpy as np
from PySide6.QtGui import QColor, QImage

from agroscan.models.inspection_models import (
    AiRecommendation,
    BoxCode,
    BoxZone,
    DefectCriterion,
    DetectedUnit,
    DetectionResult,
    EvidenceImage,
    InspectionRecord,
    InspectionSession,
    Order,
    Product,
    QualityAssessmentResult,
    ReviewerDecision,
    ReviewRecord,
    SessionStatus,
)
from agroscan.models.user_models import Role
from agroscan.models.vlm_models import VlmAnalysis, VlmErrorCode, parse_vlm_response
from agroscan.services.app_settings import ConnectionSettings
from agroscan.services.container_classifier import ContainerCheckResult
from agroscan.services.evidence_service import capture_and_save_evidence
from agroscan.services.inspection_graph import (
    CHECKPOINT_KEYS,
    CHECKPOINT_SCHEMA_VERSION,
    NODE_ORDER,
    ROUTE_TRACE_KEYS,
    AsyncReviewHandoffCoordinator,
    _SequentialFallbackGraph,
    build_inspection_graph,
    run_inspection_graph,
)
from agroscan.services.khang_ai_adapter import KhangAiAdapter, load_khang_manifest
from agroscan.services.mock_repository import MockRepository
from agroscan.services.yolo_engine import BoundingBox, YoloEngine, YoloInferenceOutput

DATA_DEV_DIR = Path(__file__).resolve().parents[3] / "data" / "development"
APPLE_VAL_DIR = DATA_DEV_DIR / "apple-box-v2" / "val" / "images"
ORANGE_TEST_DIR = DATA_DEV_DIR / "orange-open-box-v3e" / "test" / "images"
BANANA_TEST_DIR = DATA_DEV_DIR / "banana-open-box-v1" / "test" / "images"

_BUNDLE_READY = (
    KhangAiAdapter().is_available("apple")
    and KhangAiAdapter().is_available("orange")
    and KhangAiAdapter().is_available("banana")
    and KhangAiAdapter().is_classifier_available()
)


def _make_sample_image(width: int = 128, height: int = 96) -> QImage:
    img = QImage(width, height, QImage.Format.Format_RGB888)
    img.fill(QColor(36, 128, 64))
    return img


def _make_session(
    code: str = "APPLE",
    name: str = "Apple",
    model_file: str = "apple_defect.onnx",
    *,
    order_code: str = "ORD-LG-01",
    box_no: int = 1,
    total_boxes: int = 4,
    expected_quantity: int = 42,
    detect_classes: list[str] | None = None,
    criteria: list[DefectCriterion] | None = None,
    min_objects: int = 5,
    min_confidence: float = 0.60,
    inspector: str = "inspector",
) -> InspectionSession:
    product = Product(
        code=code,
        name=name,
        category="Fruit",
        model_file=model_file,
        detect_classes=detect_classes or ["fresh", "bruised", "rotten"],
        criteria=criteria
        if criteria is not None
        else [DefectCriterion("bruised", 0.08), DefectCriterion("rotten", 0.0, is_critical=True)],
        min_objects=min_objects,
        min_confidence=min_confidence,
    )
    order = Order(
        order_code=order_code,
        product=product,
        supplier="Test Orchard",
        total_boxes=total_boxes,
        expected_quantity=expected_quantity,
    )
    return InspectionSession(
        session_id=f"RUN-{order_code}-{box_no:02d}",
        box_code=BoxCode(order_code, box_no, total_boxes),
        order=order,
        inspector=inspector,
        station="STATION-01",
    )


def _make_ok_vlm(session: InspectionSession, detection: DetectionResult, _image=None, **_kwargs) -> VlmAnalysis:
    return parse_vlm_response(
        {
            "schema_version": "1.0",
            "request_id": f"req-{session.session_id.lower()}",
            "status": "ok",
            "model": "Qwen3-VL-4B-Instruct-Q4_K_M",
            "latency_ms": 180,
            "analyzed_at": "2026-11-28T10:00:00",
            "defects": [],
            "ocr": {"readable": True, "fields": [], "raw_text": session.box_code.text},
            "observations": [
                f"Detected {detection.total_objects} unit(s); surface visible for screening."
            ],
            "assessment": "Advisory visible-surface screening complete.",
            "uncertainty": {
                "level": "low",
                "score": 0.15,
                "reasons": ["Clear image frame."],
            },
            "suggestion": "Proceed to human reviewer confirmation.",
            "warnings": [],
            "error": None,
        }
    )


def _make_3class_stub(
    *,
    recommendation_mode: str = "pass",
    predicted_label: str = "apple",
    container_status: str = "MATCH",
    container_reason: str = "",
) -> tuple[Mock, Mock]:
    adapter = Mock()
    adapter.available_presets.return_value = ["open_box"]
    adapter.check_container.return_value = ContainerCheckResult(
        predicted_label=predicted_label,
        confidence=0.96,
        probabilities={"apple": 0.96, "other": 0.04},
        status=container_status,
        reason=container_reason,
        model_file="container_4class_resnet18.onnx",
    )

    if recommendation_mode == "pass":
        labels = ["fresh"] * 10
        counts = {"fresh": 10, "bruised": 0, "rotten": 0}
        mean_conf = 0.92
    else:
        labels = ["fresh"] * 8 + ["rotten"] * 2
        counts = {"fresh": 8, "bruised": 0, "rotten": 2}
        mean_conf = 0.90

    boxes = [
        BoundingBox(
            x1=10 + idx * 8,
            y1=10,
            x2=16 + idx * 8,
            y2=24,
            label=lbl,
            confidence=mean_conf,
            class_id=0 if lbl == "fresh" else 2,
        )
        for idx, lbl in enumerate(labels)
    ]
    det = DetectionResult(
        total_objects=len(boxes),
        class_counts=counts,
        mean_confidence=mean_conf,
        is_simulated=False,
        defect_classification_available=True,
    )
    yolo_out = YoloInferenceOutput(
        boxes=boxes,
        detection=det,
        inference_ms=4.2,
        model_path="apple_defect.onnx",
    )

    engine = Mock()
    engine.is_loaded = True
    engine.model_path = Path("apple_defect.onnx")
    engine.infer.return_value = yolo_out
    return adapter, engine


def _strip_timing_for_parity(checkpoint: dict) -> dict:
    cp = json.loads(json.dumps(checkpoint))
    cp.pop("execution_id", None)
    for item in cp.get("route_trace", []):
        item.pop("duration_ms", None)
    if isinstance(cp.get("detection"), dict):
        cp["detection"].pop("inference_ms", None)
    return cp


class TestInspectionGraphArchitectureAndPurity(unittest.TestCase):
    """Verify no QtWidgets import and proper graph/fallback construction."""

    def test_inspection_graph_has_no_qtwidgets_import(self) -> None:
        graph_src = SRC_DIR / "agroscan" / "services" / "inspection_graph.py"
        tree = ast.parse(graph_src.read_text(encoding="utf-8"))
        imported_modules: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.append(node.module)
        self.assertFalse(
            any("QtWidgets" in mod for mod in imported_modules),
            f"QtWidgets must not be imported in inspection_graph.py: {imported_modules}",
        )

    def test_build_inspection_graph_real_langgraph_and_fallback(self) -> None:
        lg_graph = build_inspection_graph(force_fallback=False)
        self.assertNotIsInstance(lg_graph, _SequentialFallbackGraph)
        self.assertTrue(hasattr(lg_graph, "invoke"))

        fb_graph = build_inspection_graph(force_fallback=True)
        self.assertIsInstance(fb_graph, _SequentialFallbackGraph)

        with patch.dict(sys.modules, {"langgraph": None, "langgraph.graph": None}):
            import_err_graph = build_inspection_graph(force_fallback=False)
        self.assertIsInstance(import_err_graph, _SequentialFallbackGraph)


class TestHappyPathRealOnnxV2(unittest.TestCase):
    """Happy path with real V2 ONNX models across apple, orange, and banana."""

    @unittest.skipUnless(
        _BUNDLE_READY
        and APPLE_VAL_DIR.is_dir()
        and ORANGE_TEST_DIR.is_dir()
        and BANANA_TEST_DIR.is_dir(),
        "Khang V2 ONNX bundle or real val/test datasets not present",
    )
    def test_real_v2_onnx_apple_orange_banana_checkpoints(self) -> None:
        manifest, _ = load_khang_manifest()
        apple_img = sorted(APPLE_VAL_DIR.glob("*.jpg"))[0]
        orange_img = sorted(ORANGE_TEST_DIR.glob("lvis_*.jpg"))[0]
        banana_img = sorted(BANANA_TEST_DIR.glob("lvis_*.jpg"))[0]

        cases = [
            ("APPLE", "Apple", "apple_detector_open_box.onnx", apple_img, 42),
            ("ORANGE", "Orange", "orange_detector_open_box.onnx", orange_img, 18),
            ("BANANA", "Banana", "banana_detector_open_box.onnx", banana_img, 24),
        ]

        for code, name, expected_onnx, img_path, declared_n in cases:
            with self.subTest(product=code):
                frame = QImage(str(img_path))
                self.assertFalse(frame.isNull(), f"Failed to load {img_path}")
                session = _make_session(
                    code=code,
                    name=name,
                    model_file=expected_onnx,
                    order_code=f"V2-{code}",
                    expected_quantity=declared_n,
                )
                result = run_inspection_graph(
                    session,
                    frame,
                    enable_vlm=False,
                    preset="open_box",
                    operation_id=f"op-{code.lower()}-001",
                )
                cp = result["checkpoint"]
                dumped = json.dumps(cp, allow_nan=False)
                self.assertIsInstance(dumped, str)

                self.assertEqual(set(cp.keys()), set(CHECKPOINT_KEYS))
                self.assertEqual(cp["schema_version"], CHECKPOINT_SCHEMA_VERSION)
                self.assertEqual(cp["operation_id"], f"op-{code.lower()}-001")
                self.assertEqual(cp["handoff_status"], "ready_for_pending_review")
                self.assertEqual(cp["phase"], "ready_for_submission")
                self.assertFalse(cp["workstation_released"])
                self.assertIsNone(cp["error"])

                # Real ResNet18 + real YOLO V2 outputs & manifest SHA-256 verification
                expected_clf_sha = manifest["classifier"]["sha256"]
                expected_det_sha = manifest["products"][code.lower()]["detectors"]["open_box"]["sha256"]
                self.assertEqual(cp["container_check"]["status"], "MATCH")
                self.assertEqual(cp["container_check"]["predicted_label"], code.lower())
                self.assertEqual(cp["node_versions"]["container_precheck"]["model_sha256"], expected_clf_sha)
                self.assertEqual(cp["node_versions"]["yolo_detect"]["model_file"], expected_onnx)
                self.assertEqual(cp["node_versions"]["yolo_detect"]["model_sha256"], expected_det_sha)
                self.assertFalse(cp["node_versions"]["yolo_detect"]["defect_classification_available"])

                # Exact 7 keys per route_trace entry
                trace_nodes = [entry["node"] for entry in cp["route_trace"]]
                self.assertEqual(trace_nodes, list(NODE_ORDER))
                for entry in cp["route_trace"]:
                    self.assertEqual(set(entry.keys()), set(ROUTE_TRACE_KEYS))

                # Count-only detector triggers NEEDS_REVIEW, and declared N stays independent
                self.assertGreater(result["detection"].total_objects, 0)
                self.assertFalse(result["detection"].is_simulated)
                self.assertFalse(result["detection"].defect_classification_available)
                self.assertEqual(result["assessment"].recommendation, AiRecommendation.NEEDS_REVIEW)
                self.assertEqual(result["session"].order.expected_quantity, declared_n)
                self.assertNotEqual(result["detection"].total_objects, declared_n)

    @unittest.skipUnless(
        _BUNDLE_READY and APPLE_VAL_DIR.is_dir(),
        "Khang V2 ONNX bundle or apple val images not present",
    )
    def test_ndarray_frame_input_works_with_real_v2_apple(self) -> None:
        from PIL import Image

        apple_img = sorted(APPLE_VAL_DIR.glob("*.jpg"))[0]
        with Image.open(apple_img) as pil_img:
            rgb_arr = np.asarray(pil_img.convert("RGB"), dtype=np.uint8)
        session = _make_session("APPLE", "Apple", "apple_detector_open_box.onnx", order_code="NP-APPLE")
        res = run_inspection_graph(session, rgb_arr, enable_vlm=False, preset="open_box")
        self.assertEqual(res["checkpoint"]["container_check"]["status"], "MATCH")
        self.assertGreater(res["detection"].total_objects, 0)
        self.assertEqual(res["handoff_status"], "ready_for_pending_review")


class TestBoundaryAndFallbackParity(unittest.TestCase):
    """Verify LangGraph vs pure-Python fallback parity, conditional VLM, and UNSUPPORTED_PRODUCT."""

    def test_langgraph_and_fallback_produce_identical_outputs(self) -> None:
        session = _make_session("APPLE", "Apple", order_code="PARITY-01")
        frame = _make_sample_image()

        for enable_vlm in (False, True):
            with self.subTest(enable_vlm=enable_vlm):
                adapter_lg, engine_lg = _make_3class_stub(
                    recommendation_mode="pass",
                    container_status="MISMATCH_ADVISORY" if enable_vlm else "MATCH",
                    container_reason="PREDICTED_OTHER_OR_MISMATCH" if enable_vlm else "",
                )
                adapter_fb, engine_fb = _make_3class_stub(
                    recommendation_mode="pass",
                    container_status="MISMATCH_ADVISORY" if enable_vlm else "MATCH",
                    container_reason="PREDICTED_OTHER_OR_MISMATCH" if enable_vlm else "",
                )
                res_lg = run_inspection_graph(
                    session,
                    frame,
                    enable_vlm=enable_vlm,
                    operation_id="op-parity-1",
                    adapter=adapter_lg,
                    yolo_engine=engine_lg,
                    vlm_fn=_make_ok_vlm,
                    force_fallback=False,
                )
                res_fb = run_inspection_graph(
                    session,
                    frame,
                    enable_vlm=enable_vlm,
                    operation_id="op-parity-1",
                    adapter=adapter_fb,
                    yolo_engine=engine_fb,
                    vlm_fn=_make_ok_vlm,
                    force_fallback=True,
                )
                self.assertFalse(res_lg["used_fallback"])
                self.assertTrue(res_fb["used_fallback"])
                self.assertEqual(
                    _strip_timing_for_parity(res_lg["checkpoint"]),
                    _strip_timing_for_parity(res_fb["checkpoint"]),
                )
                self.assertEqual(res_lg["assessment"], res_fb["assessment"])
                self.assertEqual(res_lg["detection"], res_fb["detection"])

    def test_conditional_vlm_skip_when_disabled_or_clean_pass_and_force_vlm(self) -> None:
        session = _make_session("APPLE", "Apple", order_code="VLM-COND-01")
        frame = _make_sample_image()

        # 1. enable_vlm=False skips VLM even when container_check mismatches
        adapter, engine = _make_3class_stub(
            recommendation_mode="pass",
            container_status="MISMATCH_ADVISORY",
            container_reason="PREDICTED_OTHER_OR_MISMATCH",
        )
        vlm_spy = Mock(side_effect=_make_ok_vlm)
        res_off = run_inspection_graph(
            session, frame, enable_vlm=False, adapter=adapter, yolo_engine=engine, vlm_fn=vlm_spy
        )
        vlm_spy.assert_not_called()
        vlm_trace_off = next(
            e for e in res_off["route_trace"] if e["node"] == "vlm_deep_analysis"
        )
        self.assertEqual(vlm_trace_off["status"], "skipped")

        # 2. enable_vlm=True but PASS + defect_classification_available + MATCH -> conditional skip
        adapter_ok, engine_ok = _make_3class_stub(
            recommendation_mode="pass", container_status="MATCH"
        )
        vlm_spy.reset_mock()
        res_skip = run_inspection_graph(
            session,
            frame,
            enable_vlm=True,
            force_vlm=False,
            adapter=adapter_ok,
            yolo_engine=engine_ok,
            vlm_fn=vlm_spy,
        )
        vlm_spy.assert_not_called()
        self.assertEqual(res_skip["assessment"].recommendation, AiRecommendation.PASS)
        vlm_trace_skip = next(
            e for e in res_skip["route_trace"] if e["node"] == "vlm_deep_analysis"
        )
        self.assertEqual(vlm_trace_skip["status"], "skipped")

        # 3. Same clean PASS + force_vlm=True -> triggers VLM
        vlm_spy.reset_mock()
        res_force = run_inspection_graph(
            session,
            frame,
            enable_vlm=True,
            force_vlm=True,
            adapter=adapter_ok,
            yolo_engine=engine_ok,
            vlm_fn=vlm_spy,
        )
        vlm_spy.assert_called_once()
        self.assertIsNotNone(res_force["vlm_analysis"])
        self.assertFalse(res_force["vlm_analysis"].is_error)

    def test_unsupported_product_mango_skips_yolo_and_forces_needs_review(self) -> None:
        # Even with relaxed Product criteria (min_objects=0, no defect criteria),
        # UNSUPPORTED_PRODUCT must NEVER return PASS.
        session = _make_session(
            code="MANGO",
            name="Mango",
            model_file="mango_defect.onnx",
            order_code="ORD-MANGO-01",
            criteria=[],
            min_objects=0,
            min_confidence=0.0,
        )
        frame = _make_sample_image()
        engine_spy = Mock()
        engine_spy.is_loaded = False

        res = run_inspection_graph(
            session,
            frame,
            enable_vlm=False,
            yolo_engine=engine_spy,
        )
        engine_spy.infer.assert_not_called()
        self.assertEqual(res["container_check"].reason, "UNSUPPORTED_PRODUCT")
        self.assertEqual(
            res["detection"],
            DetectionResult(0, {}, 0.0, is_simulated=False, defect_classification_available=False),
        )
        self.assertEqual(res["assessment"].recommendation, AiRecommendation.NEEDS_REVIEW)
        self.assertTrue(
            any("Unsupported product" in reason for reason in res["assessment"].reasons)
        )
        yolo_trace = next(e for e in res["route_trace"] if e["node"] == "yolo_detect")
        self.assertEqual(yolo_trace["status"], "skipped")
        self.assertEqual(res["handoff_status"], "ready_for_pending_review")
        json.dumps(res["checkpoint"], allow_nan=False)


class TestNegativeResumeAndIdempotency(unittest.TestCase):
    """Test error checkpoints, resume without re-running completed nodes, and idempotency."""

    def test_vlm_timeout_writes_retryable_error_checkpoint_and_resumes_only_vlm(self) -> None:
        frame = _make_sample_image()
        for use_fallback in (False, True):
            with self.subTest(force_fallback=use_fallback):
                session = _make_session("APPLE", "Apple", order_code="RESUME-01")
                adapter1, engine1 = _make_3class_stub(
                    recommendation_mode="pass",
                    container_status="MISMATCH_ADVISORY",
                    container_reason="LOW_CONFIDENCE",
                )
                # Force NEEDS_REVIEW via count-only detection
                engine1.infer.return_value.detection.defect_classification_available = False

                vlm_fail = Mock(side_effect=TimeoutError("Qwen-VL read timeout after 10s"))
                res1 = run_inspection_graph(
                    session,
                    frame,
                    enable_vlm=True,
                    operation_id="op-resume-123",
                    adapter=adapter1,
                    yolo_engine=engine1,
                    vlm_fn=vlm_fail,
                    force_fallback=use_fallback,
                )
                cp1 = res1["checkpoint"]
                json.dumps(cp1, allow_nan=False)
                self.assertEqual(cp1["phase"], "paused_vlm_error")
                self.assertEqual(cp1["handoff_status"], "halted_error")
                self.assertEqual(cp1["last_successful_stage"], "rule_assess")
                self.assertIsNotNone(cp1["error"])
                self.assertEqual(cp1["error"]["stage"], "vlm_deep_analysis")
                self.assertTrue(cp1["error"]["retryable"])
                vlm_fail.assert_called_once()

                # Resume run: spy adapter & spy engine MUST NOT be invoked again!
                spy_adapter = Mock()
                spy_engine = Mock()
                spy_vlm = Mock(side_effect=_make_ok_vlm)
                res2 = run_inspection_graph(
                    session,
                    frame,
                    enable_vlm=True,
                    resume_checkpoint=cp1,
                    adapter=spy_adapter,
                    yolo_engine=spy_engine,
                    vlm_fn=spy_vlm,
                    force_fallback=use_fallback,
                )
                spy_adapter.check_container.assert_not_called()
                spy_adapter.load_detector_preset.assert_not_called()
                spy_engine.infer.assert_not_called()
                spy_vlm.assert_called_once()

                cp2 = res2["checkpoint"]
                json.dumps(cp2, allow_nan=False)
                self.assertEqual(cp2["operation_id"], "op-resume-123")
                self.assertEqual(cp2["phase"], "ready_for_submission")
                self.assertEqual(cp2["handoff_status"], "ready_for_pending_review")
                self.assertIsNone(cp2["error"])
                self.assertIsNotNone(res2["vlm_analysis"])
                self.assertFalse(res2["vlm_analysis"].is_error)
                self.assertIsNotNone(res2["record"])
                self.assertIsNotNone(res2["record"].deep_analysis)
                vlm_trace = next(
                    e for e in cp2["route_trace"] if e["node"] == "vlm_deep_analysis"
                )
                self.assertEqual(vlm_trace["status"], "ok")

    def test_missing_model_and_yolo_inference_error_fail_safely(self) -> None:
        session = _make_session("APPLE", "Apple", order_code="ERR-YOLO-01")
        frame = _make_sample_image()

        # 1. Missing model on disk -> halted_error & VLM skipped
        adapter_missing = Mock()
        adapter_missing.available_presets.return_value = ["open_box"]
        adapter_missing.check_container.return_value = ContainerCheckResult(
            "apple", 0.94, {"apple": 0.94}, "MATCH", "", "container_4class_resnet18.onnx"
        )
        adapter_missing.load_detector_preset.side_effect = FileNotFoundError("Missing weights.onnx")
        eng_unloaded = YoloEngine()
        vlm_spy = Mock(side_effect=_make_ok_vlm)

        res_missing = run_inspection_graph(
            session,
            frame,
            enable_vlm=True,
            adapter=adapter_missing,
            yolo_engine=eng_unloaded,
            vlm_fn=vlm_spy,
        )
        vlm_spy.assert_not_called()
        self.assertEqual(res_missing["handoff_status"], "halted_error")
        self.assertEqual(res_missing["phase"], "failed")
        self.assertEqual(res_missing["error"]["code"], "MODEL_MISSING")
        self.assertIsNone(res_missing["record"])

        # 2. Controlled fallback when allow_missing_model_fallback=True
        res_fb = run_inspection_graph(
            session,
            frame,
            enable_vlm=False,
            adapter=adapter_missing,
            yolo_engine=eng_unloaded,
            allow_missing_model_fallback=True,
        )
        self.assertEqual(res_fb["handoff_status"], "ready_for_pending_review")
        self.assertEqual(res_fb["assessment"].recommendation, AiRecommendation.NEEDS_REVIEW)

        # 3. Unexpected inference crash inside yolo_engine.infer
        adapter_ok, engine_crash = _make_3class_stub()
        engine_crash.infer.side_effect = RuntimeError("ORT execution failure")
        res_crash = run_inspection_graph(
            session,
            frame,
            enable_vlm=True,
            adapter=adapter_ok,
            yolo_engine=engine_crash,
            vlm_fn=vlm_spy,
        )
        vlm_spy.assert_not_called()
        self.assertEqual(res_crash["handoff_status"], "halted_error")
        self.assertEqual(res_crash["phase"], "failed")
        self.assertEqual(res_crash["error"]["code"], "INFERENCE_ERROR")

        # 4. Missing classifier bundle in container_precheck does not crash
        adapter_no_bundle = Mock()
        adapter_no_bundle.check_container.side_effect = FileNotFoundError("no manifest")
        adapter_no_bundle.available_presets.return_value = []
        res_no_clf = run_inspection_graph(
            session,
            frame,
            enable_vlm=False,
            adapter=adapter_no_bundle,
            yolo_engine=engine_crash if False else _make_3class_stub()[1],
        )
        cc_trace = next(
            e for e in res_no_clf["route_trace"] if e["node"] == "container_precheck"
        )
        self.assertEqual(cc_trace["status"], "skipped")
        self.assertEqual(res_no_clf["handoff_status"], "ready_for_pending_review")

        # 5. Bad resume_checkpoint schema raises loudly
        with self.assertRaises(ValueError):
            run_inspection_graph(
                session, frame, resume_checkpoint={"schema_version": "unknown.v99"}
            )

    def test_default_vlm_client_fails_closed_without_mock_fallback(self) -> None:
        session = _make_session("APPLE", "Apple", order_code="VLM-OFFLINE-01")
        frame = _make_sample_image()
        adapter, engine = _make_3class_stub(
            recommendation_mode="pass",
            container_status="MISMATCH_ADVISORY",
            container_reason="LOW_CONFIDENCE",
        )
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()

        offline_settings = ConnectionSettings(
            ai_url=f"http://127.0.0.1:{closed_port}",
            ai_timeout_s=1,
        )
        res = run_inspection_graph(
            session,
            frame,
            settings=offline_settings,
            enable_vlm=True,
            adapter=adapter,
            yolo_engine=engine,
        )
        self.assertEqual(res["phase"], "paused_vlm_error")
        self.assertEqual(res["handoff_status"], "halted_error")
        self.assertTrue(res["error"]["retryable"])
        self.assertEqual(res["error"]["code"], VlmErrorCode.SERVICE_UNAVAILABLE.value)
        self.assertTrue(res["vlm_analysis"].is_error)
        self.assertFalse(res["vlm_analysis"].is_simulated)

    def test_duplicate_operation_id_submission_is_idempotent(self) -> None:
        repo = MockRepository(seed=42)
        box_code, order = repo.resolve_box("AGS:DH00122-01/06")
        session1 = repo.create_session(box_code, order, "inspector", "STATION-01")
        frame = _make_sample_image()
        adapter, engine = _make_3class_stub(recommendation_mode="pass")

        with tempfile.TemporaryDirectory() as tmp:
            ev1 = capture_and_save_evidence(frame, session1.session_id, storage_root=tmp, zone=BoxZone.TOP)
            res = run_inspection_graph(
                session1,
                frame,
                evidence=[ev1],
                operation_id="op-idemp-001",
                adapter=adapter,
                yolo_engine=engine,
            )
            record1 = res["record"]
            coordinator = AsyncReviewHandoffCoordinator(repo)
            before_count = len(repo.records)

            first = coordinator.submit_pending_review(
                record1, operation_id="op-idemp-001", checkpoint=res["checkpoint"]
            )
            self.assertFalse(first["idempotent_replay"])
            self.assertEqual(len(repo.records), before_count + 1)
            self.assertTrue(first["checkpoint"]["workstation_released"])

            # Retry with a freshly built duplicate InspectionRecord carrying the same operation_id
            session_dup = repo.create_session(box_code, order, "inspector", "STATION-01")
            ev_dup = capture_and_save_evidence(
                frame, session_dup.session_id, storage_root=tmp, zone=BoxZone.TOP
            )
            record_dup = InspectionRecord(
                session=session_dup,
                evidence=[ev_dup],
                detection=res["detection"],
                assessment=res["assessment"],
            )
            replay = coordinator.submit_pending_review(
                record_dup, operation_id="op-idemp-001", checkpoint=res["checkpoint"]
            )
            self.assertTrue(replay["idempotent_replay"])
            self.assertEqual(len(repo.records), before_count + 1)
            self.assertIs(replay["record"], record1)


class TestAsyncReviewHandoff(unittest.TestCase):
    """Test async Pending Review handoff, workstation release, and independent reviewer flow."""

    def test_submit_box_a_releases_workstation_and_opens_box_b_before_review(self) -> None:
        repo = MockRepository(seed=42)
        box_a, order_a = repo.resolve_box("AGS:DH00122-01/06")
        session_a = repo.create_session(box_a, order_a, "inspector", "STATION-01")
        frame = _make_sample_image()
        adapter, engine = _make_3class_stub(recommendation_mode="pass")

        with tempfile.TemporaryDirectory() as tmp:
            ev_a = capture_and_save_evidence(
                frame, session_a.session_id, storage_root=tmp, zone=BoxZone.TOP
            )
            graph_res = run_inspection_graph(
                session_a,
                frame,
                evidence=[ev_a],
                operation_id="op-async-box-a",
                adapter=adapter,
                yolo_engine=engine,
            )
            record_a = graph_res["record"]
            coordinator = AsyncReviewHandoffCoordinator(repo)

            handoff = coordinator.submit_and_open_next_box(
                record_a,
                "AGS:DH00122-02/06",
                operation_id="op-async-box-a",
                checkpoint=graph_res["checkpoint"],
            )
            self.assertTrue(handoff["workstation_released"])
            self.assertTrue(handoff["checkpoint"]["workstation_released"])
            self.assertEqual(record_a.status, SessionStatus.PENDING_REVIEW)
            self.assertTrue(record_a.whole_box_confirmed)
            self.assertIn(record_a, repo.pending_records())

            # Box B session opened immediately while Box A is still awaiting independent review
            session_b = handoff["next_session"]
            self.assertEqual(session_b.box_code, BoxCode("DH00122", 2, 6))
            self.assertEqual(session_b.status, SessionStatus.IN_PROGRESS)
            self.assertEqual(session_b.inspector, "inspector")
            self.assertNotEqual(session_b.session_id, record_a.session_id)

            # Self-review by inspector on Box A is blocked (Role.INSPECTOR is not Reviewer)
            with self.assertRaisesRegex(ValueError, "active Reviewer"):
                repo.apply_review(
                    record_a, ReviewRecord(ReviewerDecision.PASS, "inspector", "Self approve")
                )

            # Independent Reviewer approves Box A while Box B remains open
            repo.apply_review(
                record_a, ReviewRecord(ReviewerDecision.PASS, "reviewer", "Confirmed independently")
            )
            self.assertEqual(record_a.status, SessionStatus.COMPLETED)
            self.assertEqual(record_a.review.decision, ReviewerDecision.PASS)
            self.assertEqual(session_b.status, SessionStatus.IN_PROGRESS)

            # Even if an account holds Role.REVIEWER, inspecting a box prevents reviewing the same box
            dual_user = repo.save_user("dual_rev", "Dual Reviewer", Role.REVIEWER)
            box_c, order_c = repo.resolve_box("AGS:DH00122-03/06")
            session_c = repo.create_session(box_c, order_c, dual_user.username, "STATION-01")
            ev_c = capture_and_save_evidence(
                frame, session_c.session_id, storage_root=tmp, zone=BoxZone.TOP
            )
            res_c = run_inspection_graph(
                session_c,
                frame,
                evidence=[ev_c],
                operation_id="op-async-box-c",
                adapter=adapter,
                yolo_engine=engine,
            )
            coordinator.submit_pending_review(
                res_c["record"], operation_id="op-async-box-c", checkpoint=res_c["checkpoint"]
            )
            with self.assertRaisesRegex(ValueError, "independent Reviewer"):
                repo.apply_review(
                    res_c["record"],
                    ReviewRecord(ReviewerDecision.PASS, dual_user.username, "Self review"),
                )

    def test_postgres_style_repository_handoff_and_idempotency(self) -> None:
        """Verify AsyncReviewHandoffCoordinator against PostgresRepository-style ID rewrite & checks."""

        class _PostgresStyleRepo:
            def __init__(self) -> None:
                self._seq = 9000
                self._orders = {
                    "PG-ORD-1": Order(
                        "PG-ORD-1",
                        _make_session().product,
                        "PG Orchard",
                        total_boxes=3,
                        expected_quantity=30,
                        lot_id=501,
                    )
                }
                self._by_op: dict[str, InspectionRecord] = {}
                self._records: list[InspectionRecord] = []

            @property
            def records(self) -> list[InspectionRecord]:
                return list(self._records)

            def resolve_box(self, text: str) -> tuple[BoxCode, Order]:
                code = BoxCode.parse(text)
                return code, self._orders[code.order_code]

            def create_session(
                self, box_code: BoxCode, order: Order, inspector: str, station: str
            ) -> InspectionSession:
                self._seq += 1
                return InspectionSession(
                    f"RUN-PG-{self._seq}", box_code, order, inspector, station
                )

            def submit_for_review(
                self, record: InspectionRecord, *, coverage_confirmed: bool = False
            ) -> None:
                if not coverage_confirmed or not record.evidence or not record.evidence[-1].units:
                    raise ValueError("Confirm whole-box coverage and count units.")
                op_key = record.session.session_id
                if op_key in self._by_op:
                    return
                self._seq += 1
                record.session.session_id = f"INS-{self._seq}"
                record.session.status = SessionStatus.PENDING_REVIEW
                record.whole_box_confirmed = True
                self._by_op[op_key] = record
                self._records.append(record)

            def apply_review(self, record: InspectionRecord, review: ReviewRecord) -> None:
                if review.reviewer == record.session.inspector:
                    raise ValueError("Reviewer must be independent.")
                record.review = review
                record.session.status = SessionStatus.COMPLETED

        pg_repo = _PostgresStyleRepo()
        box_a, order_a = pg_repo.resolve_box("AGS:PG-ORD-1-01/03")
        session_a = pg_repo.create_session(box_a, order_a, "inspector", "STATION-PG")
        frame = _make_sample_image()
        adapter, engine = _make_3class_stub(recommendation_mode="pass")

        with tempfile.TemporaryDirectory() as tmp:
            ev_a = capture_and_save_evidence(
                frame, session_a.session_id, storage_root=tmp, zone=BoxZone.TOP
            )
            ev_a.width_px, ev_a.height_px = frame.width(), frame.height()
            graph_res = run_inspection_graph(
                session_a,
                frame,
                evidence=[ev_a],
                operation_id="op-pg-box-1",
                adapter=adapter,
                yolo_engine=engine,
            )
            record_a = graph_res["record"]
            coordinator = AsyncReviewHandoffCoordinator(pg_repo)

            first = coordinator.submit_and_open_next_box(
                record_a,
                "AGS:PG-ORD-1-02/03",
                operation_id="op-pg-box-1",
                checkpoint=graph_res["checkpoint"],
            )
            self.assertTrue(first["session"].session_id.startswith("INS-"))
            self.assertEqual(first["status"], SessionStatus.PENDING_REVIEW)
            self.assertTrue(first["workstation_released"])
            self.assertEqual(first["next_session"].box_code, BoxCode("PG-ORD-1", 2, 3))
            self.assertEqual(len(pg_repo.records), 1)

            # Replay with same operation_id even after session_id was rewritten to INS-*
            replay = coordinator.submit_and_open_next_box(
                record_a,
                "AGS:PG-ORD-1-02/03",
                operation_id="op-pg-box-1",
                checkpoint=graph_res["checkpoint"],
            )
            self.assertTrue(replay["idempotent_replay"])
            self.assertEqual(len(pg_repo.records), 1)

            # Reviewer approves Box A independently; inspector self-review blocked
            with self.assertRaises(ValueError):
                pg_repo.apply_review(
                    record_a, ReviewRecord(ReviewerDecision.PASS, "inspector", "Self")
                )
            pg_repo.apply_review(
                record_a, ReviewRecord(ReviewerDecision.PASS, "reviewer", "PG approved")
            )
            self.assertEqual(record_a.status, SessionStatus.COMPLETED)


class TestCrossAuditRegressions(unittest.TestCase):
    """Regression tests for Codex cross-audit findings on inspection_graph.py."""

    def test_default_preset_reloads_when_loaded_engine_matches_other_product(self) -> None:
        session = _make_session("APPLE", "Apple", "apple_detector_open_box.onnx", order_code="RELOAD-01")
        frame = _make_sample_image()
        adapter, engine = _make_3class_stub(recommendation_mode="pass", predicted_label="apple")
        # Engine currently has Banana model loaded while Apple inspection omits preset (preset=None)
        engine.model_path = Path("banana_detector_open_box.onnx")

        def _fake_load(target_engine, preset_name, *, product_code):
            target_engine.model_path = Path(f"{product_code}_detector_{preset_name}.onnx")
            return {
                "model_file": f"{product_code}_detector_{preset_name}.onnx",
                "sha256": "a" * 64,
            }

        adapter.load_detector_preset.side_effect = _fake_load
        with patch(
            "agroscan.services.inspection_graph._read_manifest_info",
            return_value={
                "schema": "agroscan.khang-ai-onnx-bundle/2",
                "products": {
                    "apple": {
                        "detectors": {
                            "open_box": {
                                "model_file": "apple_detector_open_box.onnx",
                                "sha256": "a" * 64,
                            }
                        }
                    }
                },
            },
        ):
            res = run_inspection_graph(
                session,
                frame,
                enable_vlm=False,
                preset=None,
                adapter=adapter,
                yolo_engine=engine,
            )
        adapter.load_detector_preset.assert_called_once_with(engine, "open_box", product_code="apple")
        self.assertEqual(
            res["checkpoint"]["node_versions"]["yolo_detect"]["model_file"],
            "apple_detector_open_box.onnx",
        )

    def test_stale_checkpoint_rejected_for_new_operation_attempt_or_different_frame(self) -> None:
        session = _make_session("APPLE", "Apple", order_code="STALE-01")
        frame_a = _make_sample_image()
        frame_b = QImage(128, 96, QImage.Format.Format_RGB888)
        frame_b.fill(QColor(200, 30, 30))
        adapter, engine = _make_3class_stub(recommendation_mode="pass")
        res1 = run_inspection_graph(
            session,
            frame_a,
            enable_vlm=False,
            operation_id="op-original-1",
            attempt_no=1,
            adapter=adapter,
            yolo_engine=engine,
        )
        cp1 = res1["checkpoint"]

        with self.assertRaises(ValueError):
            run_inspection_graph(
                session,
                frame_a,
                operation_id="op-different-2",
                resume_checkpoint=cp1,
                adapter=adapter,
                yolo_engine=engine,
            )
        with self.assertRaises(ValueError):
            run_inspection_graph(
                session,
                frame_a,
                operation_id="op-original-1",
                attempt_no=2,
                resume_checkpoint=cp1,
                adapter=adapter,
                yolo_engine=engine,
            )
        with self.assertRaises(ValueError):
            run_inspection_graph(
                session,
                frame_b,
                operation_id="op-original-1",
                attempt_no=1,
                resume_checkpoint=cp1,
                adapter=adapter,
                yolo_engine=engine,
            )

    def test_concurrent_submit_and_open_next_box_creates_single_session(self) -> None:
        class _SlowNextRepo(MockRepository):
            def __init__(self) -> None:
                self._track_ready = False
                self.next_created_calls = 0
                super().__init__(seed=42)
                self._track_ready = True

            def create_session(self, box_code, order, inspector, station):
                if getattr(self, "_track_ready", False) and box_code.text.endswith("-02/06"):
                    time.sleep(0.05)
                    self.next_created_calls += 1
                return super().create_session(box_code, order, inspector, station)

        import time

        repo = _SlowNextRepo()
        box_a, order_a = repo.resolve_box("AGS:DH00122-01/06")
        session_a = repo.create_session(box_a, order_a, "inspector", "STATION-01")
        frame = _make_sample_image()
        adapter, engine = _make_3class_stub(recommendation_mode="pass")

        with tempfile.TemporaryDirectory() as tmp:
            ev_a = capture_and_save_evidence(frame, session_a.session_id, storage_root=tmp, zone=BoxZone.TOP)
            res = run_inspection_graph(
                session_a,
                frame,
                evidence=[ev_a],
                operation_id="op-concurrent-handoff",
                adapter=adapter,
                yolo_engine=engine,
            )
            coordinator = AsyncReviewHandoffCoordinator(repo)
            barrier = threading.Barrier(2)
            results: list[dict] = []

            def _worker() -> None:
                barrier.wait(timeout=3.0)
                out = coordinator.submit_and_open_next_box(
                    res["record"],
                    "AGS:DH00122-02/06",
                    operation_id="op-concurrent-handoff",
                    checkpoint=res["checkpoint"],
                )
                results.append(out)

            t1 = threading.Thread(target=_worker)
            t2 = threading.Thread(target=_worker)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

            self.assertEqual(len(results), 2)
            self.assertEqual(repo.next_created_calls, 1)
            self.assertEqual(
                results[0]["next_session"].session_id,
                results[1]["next_session"].session_id,
            )

    @unittest.skipUnless(_BUNDLE_READY, "Khang ONNX bundle not present")
    def test_codex_v3_preloaded_detector_revalidates_manifest_sha_and_preset(self) -> None:
        from agroscan.services.khang_ai_adapter import load_khang_manifest
        from agroscan.services.yolo_engine import YoloEngine

        manifest, weights_dir = load_khang_manifest()
        apple_entry = manifest["products"]["apple"]["detectors"]["open_box"]
        src_onnx = weights_dir / apple_entry["model_file"]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            copied_onnx = tmp_dir / apple_entry["model_file"]
            copied_onnx.write_bytes(src_onnx.read_bytes())

            manifest_copy = json.loads(json.dumps(manifest))
            manifest_path = tmp_dir / "khang_ai_manifest.json"
            manifest_path.write_text(json.dumps(manifest_copy), encoding="utf-8")

            adapter = KhangAiAdapter(manifest_path=manifest_path)
            engine = YoloEngine()
            self.addCleanup(engine.unload)
            adapter.load_detector_preset(engine, "open_box", product_code="apple")
            self.assertTrue(engine.is_loaded)

            # Case 1: Mutate manifest confidence under same filename & valid SHA -> must reload preset
            new_conf = round(float(apple_entry["confidence"]) + 0.07, 4)
            manifest_copy["products"]["apple"]["detectors"]["open_box"]["confidence"] = new_conf
            manifest_path.write_text(json.dumps(manifest_copy), encoding="utf-8")
            session_ok = _make_session(
                code="APPLE",
                name="Apple",
                model_file=apple_entry["model_file"],
                order_code="PRESET-CHANGE-01",
            )
            res_reload = run_inspection_graph(
                session_ok,
                _make_sample_image(),
                enable_vlm=False,
                preset="open_box",
                adapter=adapter,
                yolo_engine=engine,
            )
            self.assertIsNone(res_reload["error"], res_reload["error"])
            self.assertAlmostEqual(engine._conf_threshold, new_conf, places=4)

            # Case 2: Mutate manifest digest under the exact same model filename -> must reject load
            manifest_copy["products"]["apple"]["detectors"]["open_box"]["sha256"] = "0" * 64
            manifest_path.write_text(json.dumps(manifest_copy), encoding="utf-8")

            session = _make_session(
                code="APPLE",
                name="Apple",
                model_file=apple_entry["model_file"],
                order_code="SHA-TAMPER-01",
            )
            res = run_inspection_graph(
                session,
                _make_sample_image(),
                enable_vlm=False,
                preset="open_box",
                adapter=adapter,
                yolo_engine=engine,
            )
            self.assertIsNotNone(res["error"])
            self.assertEqual(res["error"]["stage"], "yolo_detect")
            self.assertEqual(res["error"]["code"], "MODEL_LOAD_ERROR")
            self.assertEqual(res["checkpoint"]["phase"], "failed")

    def test_codex_v3_vlm_provenance_records_executed_backend_and_prompt_version(self) -> None:
        from agroscan.services.app_settings import ConnectionSettings
        from agroscan.services.vlm_client import request_deep_analysis
        from server.qwen_service import create_server

        fake_lm_findings = {
            "defects": [],
            "ocr": {"readable": False, "fields": [], "raw_text": ""},
            "observations": ["Visible apple surface looks intact."],
            "assessment": "Visible-surface screening only.",
            "uncertainty": {"level": "low", "score": 0.15, "reasons": ["Clear view."]},
            "suggestion": "Verify occluded surfaces manually.",
        }
        fake_br14_findings = dict(fake_lm_findings, warnings=[])

        server = create_server("127.0.0.1", 0, model_name="TestQwenV3")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        frame = _make_sample_image()
        session = _make_session(code="APPLE", name="Apple", order_code="PROV-VLM-01")
        cfg = ConnectionSettings(ai_url=f"http://127.0.0.1:{port}", ai_timeout_s=10)

        # 1. Skipped VLM must NOT claim a prompt_version was executed.
        adapter_skip, engine_skip = _make_3class_stub(recommendation_mode="pass")
        res_skip = run_inspection_graph(
            session,
            frame,
            enable_vlm=False,
            adapter=adapter_skip,
            yolo_engine=engine_skip,
        )
        skip_trace = [e for e in res_skip["checkpoint"]["route_trace"] if e["node"] == "vlm_deep_analysis"][0]
        self.assertIsNone(skip_trace["prompt_version"])
        self.assertIsNone(res_skip["checkpoint"]["node_versions"]["vlm_deep_analysis"]["prompt_version"])

        # 2. Separate provenance for lm_studio, legacy llama_br14, and llama_br14_v3.
        cases = [
            ("lm_studio", "lm_studio_freeform_v1"),
            ("llama_br14", "br14"),
            ("llama_br14_v3", "br14-v3"),
        ]
        for backend_name, expected_prompt in cases:
            with self.subTest(backend=backend_name):
                adapter, engine = _make_3class_stub(recommendation_mode="needs_review")
                with (
                    patch.dict(os.environ, {"AGROSCAN_VLM_BACKEND": backend_name}, clear=False),
                    patch("server.qwen_service._call_lm_studio", return_value=fake_lm_findings),
                    patch("server.qwen_service._call_llama_br14", return_value=fake_br14_findings),
                    patch("server.qwen_service._call_llama_br14_v3", return_value=fake_br14_findings),
                ):
                    res = run_inspection_graph(
                        session,
                        frame,
                        enable_vlm=True,
                        force_vlm=True,
                        settings=cfg,
                        adapter=adapter,
                        yolo_engine=engine,
                        vlm_fn=request_deep_analysis,
                    )
                self.assertIsNone(res["error"], res["error"])
                vlm_trace = [
                    e for e in res["checkpoint"]["route_trace"] if e["node"] == "vlm_deep_analysis"
                ][0]
                self.assertEqual(vlm_trace["prompt_version"], expected_prompt)
                self.assertEqual(
                    res["checkpoint"]["node_versions"]["vlm_deep_analysis"]["prompt_version"],
                    expected_prompt,
                )
                self.assertEqual(
                    res["checkpoint"]["node_versions"]["vlm_deep_analysis"]["backend"],
                    backend_name,
                )


if __name__ == "__main__":
    unittest.main()
