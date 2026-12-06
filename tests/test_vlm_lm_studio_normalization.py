"""Unit & integration tests for LM Studio OCR normalization and dynamic max_tokens (BL-02)."""

from __future__ import annotations

import base64
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from PIL import Image
from PySide6.QtWidgets import QApplication

from agroscan.models.vlm_models import VlmErrorCode, VlmStatus, parse_vlm_response
from agroscan.ui.components.vlm_result_panel import VlmResultPanel
from agroscan.ui.theme import apply_theme
import server.qwen_service as qwen_srv
from server.qwen_service import (
    DEFAULT_LM_STUDIO_MAX_TOKENS,
    _call_lm_studio,
    _normalize_lm_studio_findings,
    build_vlm_response,
    map_br14_to_vlm_findings,
)

_APP: QApplication | None = None


def setUpModule() -> None:
    global _APP
    _APP = QApplication.instance() or QApplication([])
    apply_theme(_APP)


def _make_image_b64(width: int = 32, height: int = 32, fmt: str = "PNG") -> str:
    buf = BytesIO()
    Image.new("RGB", (width, height), (220, 120, 30)).save(buf, format=fmt)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _base_findings(ocr: object) -> dict:
    return {
        "defects": [
            {
                "defect_class": "bruised",
                "count": 1,
                "severity": "minor",
                "confidence": 0.82,
                "description": "Minor handling mark.",
            }
        ],
        "ocr": ocr,
        "observations": ["Surface inspection completed."],
        "assessment": "Minor surface blemish noted.",
        "uncertainty": {"level": "low", "score": 0.18, "reasons": ["Clear frame."]},
        "suggestion": "Proceed to standard human review.",
    }


class _MockUpstreamServer:
    """Loopback HTTP server mimicking LM Studio / llama.cpp OpenAI chat endpoint."""

    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.requests: list[dict] = []
        self.auth_headers: list[str] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                outer.requests.append(json.loads(raw))
                outer.auth_headers.append(self.headers.get("Authorization", ""))
                body = json.dumps(
                    {
                        "id": "chatcmpl-mock",
                        "choices": [{"message": {"content": outer.reply_text}}],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1/chat/completions"

    def __enter__(self) -> "_MockUpstreamServer":
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()


class TestVlmLmStudioNormalization(unittest.TestCase):
    """4-quadrant test suite for LM Studio OCR normalization & max_tokens configurability."""

    # ------------------------------------------------------------------
    # 1. Happy Path
    # ------------------------------------------------------------------

    def test_canonicalize_ocr_keys_merges_duplicates_and_preserves_other_sections(self) -> None:
        raw = _base_findings(
            {
                "readable": True,
                "fields": [
                    {"key": "BOX:", "value": "AGS:WRONG99-04/04", "confidence": 0.90},
                    {"key": "crate_code", "value": "AGS:WRONG99-04/04", "confidence": 0.96},
                    {"key": "SUPPLIER:", "value": "Rival Citrus Co.", "confidence": 0.92},
                    {"key": "PRODUCT", "value": "Valencia Oranges", "confidence": 0.91},
                    {"key": "pack_date", "value": "2026-11-20", "confidence": 0.87},
                    {"key": "batch_no", "value": "LOT-B9", "confidence": 0.86},
                    {"key": "country", "value": "Vietnam", "confidence": 0.93},
                    {"key": "weight", "value": "10 kg", "confidence": 0.88},
                    {"key": "", "value": "Grade A", "confidence": 0.80},
                    {"key": "notes", "value": "Keep Cool", "confidence": 0.85},
                ],
                "raw_text": "BOX: AGS:WRONG99-04/04\nSUPPLIER: Rival Citrus Co.\nGrade A",
            }
        )
        ctx = {
            "box_code": "AGS:UNC018-01/04",
            "product_name": "Orange",
            "supplier": "Da Lat Orchard Co.",
            "class_counts": {"orange": 10},
        }
        snapshot = json.loads(json.dumps(raw))

        norm = _normalize_lm_studio_findings(raw, ctx)
        # Input dict was not mutated and non-OCR fields stayed intact
        self.assertEqual(raw, snapshot)
        for section in ("defects", "observations", "assessment", "uncertainty", "suggestion"):
            self.assertEqual(norm[section], snapshot[section])

        by_key = {f["key"]: f for f in norm["ocr"]["fields"]}
        self.assertEqual(len(norm["ocr"]["fields"]), 8)
        self.assertEqual(by_key["box_code"]["value"], "AGS:WRONG99-04/04")
        self.assertEqual(by_key["box_code"]["confidence"], 0.96)
        self.assertEqual(by_key["supplier"]["value"], "Rival Citrus Co.")
        self.assertEqual(by_key["product_name"]["value"], "Valencia Oranges")
        self.assertEqual(by_key["packed_date"]["value"], "2026-11-20")
        self.assertEqual(by_key["lot_number"]["value"], "LOT-B9")
        self.assertEqual(by_key["origin"]["value"], "Vietnam")
        self.assertEqual(by_key["net_weight"]["value"], "10 kg")
        self.assertEqual(by_key["label_text"]["value"], "Grade A | Keep Cool")
        self.assertEqual(by_key["label_text"]["confidence"], 0.85)

        # Idempotency check + schema 1.0 round-trip
        norm2 = _normalize_lm_studio_findings(norm, ctx)
        self.assertEqual(norm2, norm)
        parsed = parse_vlm_response(
            {
                **norm,
                "schema_version": "1.0",
                "request_id": "req-happy-1",
                "status": "ok",
                "model": "qwen",
                "latency_ms": 100,
                "analyzed_at": "2026-11-28T10:00:00",
            }
        )
        self.assertEqual(parsed.status, VlmStatus.OK)
        self.assertEqual(parsed.ocr.value("box_code"), "AGS:WRONG99-04/04")

    def test_lm_studio_max_tokens_default_900_and_dynamic_env_in_http_payload(self) -> None:
        self.assertEqual(DEFAULT_LM_STUDIO_MAX_TOKENS, 900)
        reply = json.dumps(
            _base_findings({"readable": False, "fields": [], "raw_text": ""})
        )
        img_b64 = _make_image_b64()
        ctx = {
            "box_code": "AGS:UNC001-01/04",
            "product_name": "Orange",
            "supplier": "Da Lat Orchard Co.",
            "class_counts": {"orange": 8},
            "image_mime": "image/png",
        }

        with _MockUpstreamServer(reply) as srv:
            env_default = {k: v for k, v in os.environ.items() if k != "AGROSCAN_LM_STUDIO_MAX_TOKENS"}
            with patch.dict(os.environ, env_default, clear=True):
                res_default = _call_lm_studio(img_b64, ctx, srv.url, "Qwen3-VL")
            self.assertIsNotNone(res_default)
            self.assertEqual(srv.requests[-1]["max_tokens"], 900)

            with patch.dict(os.environ, {"AGROSCAN_LM_STUDIO_MAX_TOKENS": "1350"}, clear=False):
                res_custom = _call_lm_studio(img_b64, ctx, srv.url, "Qwen3-VL")
            self.assertIsNotNone(res_custom)
            self.assertEqual(srv.requests[-1]["max_tokens"], 1350)

            with patch.dict(os.environ, {"AGROSCAN_LM_STUDIO_MAX_TOKENS": "invalid"}, clear=False):
                res_fallback = _call_lm_studio(img_b64, ctx, srv.url, "Qwen3-VL")
            self.assertIsNotNone(res_fallback)
            self.assertEqual(srv.requests[-1]["max_tokens"], 900)

    def test_vlm_result_panel_triggers_mismatch_for_normalized_box_and_supplier(self) -> None:
        raw_reply = json.dumps(
            _base_findings(
                {
                    "readable": True,
                    "fields": [
                        {"key": "BOX:", "value": "AGS:WRONG99-04/04", "confidence": 0.95},
                        {"key": "SUPPLIER:", "value": "Rival Citrus Co.", "confidence": 0.92},
                    ],
                    "raw_text": "BOX: AGS:WRONG99-04/04 SUPPLIER: Rival Citrus Co.",
                }
            )
        )
        img_b64 = _make_image_b64()
        with _MockUpstreamServer(raw_reply) as srv:
            response = build_vlm_response(
                {
                    "image_base64": img_b64,
                    "box_code": "AGS:UNC018-01/04",
                    "product_code": "ORANGE",
                    "product_name": "Orange",
                    "supplier": "Da Lat Orchard Co.",
                    "detection": {"class_counts": {"orange": 10}},
                },
                lm_studio_url=srv.url,
                model_name="Qwen3-VL",
            )
        parsed = parse_vlm_response(response)
        self.assertIsNotNone(parsed.ocr)
        self.assertTrue(parsed.ocr.readable)
        self.assertEqual(parsed.ocr.value("box_code"), "AGS:WRONG99-04/04")
        self.assertEqual(parsed.ocr.value("supplier"), "Rival Citrus Co.")

        panel = VlmResultPanel()
        try:
            panel.set_analysis(
                parsed,
                expected={
                    "box_code": "AGS:UNC018-01/04",
                    "supplier": "Da Lat Orchard Co.",
                },
            )
            self.assertEqual(panel.state, "result")
            self.assertTrue(panel.ocr_note.isHidden())
            mismatch_texts = [
                lbl.text()
                for i in range(panel.ocr_grid.count())
                if (lbl := panel.ocr_grid.itemAt(i).widget()) is not None
                and lbl.objectName() == "VlmMismatch"
            ]
            self.assertEqual(len(mismatch_texts), 2)
            self.assertTrue(any("AGS:UNC018-01/04" in t for t in mismatch_texts))
            self.assertTrue(any("Da Lat Orchard Co." in t for t in mismatch_texts))
        finally:
            panel.deleteLater()

    # ------------------------------------------------------------------
    # 2. Boundary & Edge Cases
    # ------------------------------------------------------------------

    def test_empty_placeholders_and_malformed_ocr_containers_normalize_safely(self) -> None:
        for weird_ocr in (
            None,
            {},
            [],
            "N/A",
            {"readable": True, "fields": [], "raw_text": "not_present"},
            {
                "readable": True,
                "fields": [
                    {"key": "box_code", "value": "null", "confidence": 0.9},
                    {"key": "supplier", "value": "unknown", "confidence": 0.9},
                    {"key": "product", "value": "unreadable", "confidence": 0.9},
                    {"key": "origin", "value": "N/A", "confidence": 0.9},
                    "none",
                ],
                "raw_text": "None",
                "unexpected_extra": 42,
            },
        ):
            with self.subTest(ocr=weird_ocr):
                res = _normalize_lm_studio_findings(_base_findings(weird_ocr), {"box_code": "AGS:01"})
                self.assertEqual(res["ocr"], {"readable": False, "fields": [], "raw_text": ""})
                parsed = parse_vlm_response(
                    {
                        **res,
                        "schema_version": "1.0",
                        "request_id": "req-empty",
                        "status": "ok",
                        "model": "qwen",
                        "latency_ms": 50,
                        "analyzed_at": "2026-11-28T10:00:00",
                    }
                )
                self.assertFalse(parsed.ocr.readable)
                self.assertEqual(parsed.ocr.fields, [])
                self.assertEqual(parsed.ocr.raw_text, "")

        # Coerce non-standard confidence/extra keys when valid label value exists
        noisy = _base_findings(
            {
                "readable": False,
                "fields": [
                    {
                        "key": "  _origin_: ",
                        "value": 2026,
                        "confidence": "92%",
                        "extra_prop": "strip_me",
                    },
                ],
                "raw_text": "",
                "extra_top": True,
            }
        )
        cleaned = _normalize_lm_studio_findings(noisy, None)
        self.assertTrue(cleaned["ocr"]["readable"])
        self.assertEqual(
            cleaned["ocr"]["fields"],
            [{"key": "origin", "value": "2026", "confidence": 0.92}],
        )
        parsed_noisy = parse_vlm_response(
            {
                **cleaned,
                "schema_version": "1.0",
                "request_id": "req-noisy",
                "status": "ok",
                "model": "qwen",
                "latency_ms": 50,
                "analyzed_at": "2026-11-28T10:00:00",
            }
        )
        self.assertTrue(parsed_noisy.ocr.readable)

    def test_vietnamese_unicode_and_colon_dash_whitespace_keys(self) -> None:
        raw = _base_findings(
            {
                "readable": True,
                "fields": [
                    {"key": "Box Code:: ", "value": "AGS:VN-09/12", "confidence": 0.94},
                    {
                        "key": "Supplier - ",
                        "value": "Hợp tác xã Đắk Lắk — Lô A12",
                        "confidence": 0.91,
                    },
                    {"key": "Supplier/Packer", "value": "Hợp tác xã Đắk Lắk — Lô A12", "confidence": 0.95},
                    {"key": "  --  ", "value": "Táo hữu cơ loại 1", "confidence": 0.89},
                ],
                "raw_text": "Hợp tác xã Đắk Lắk — Lô A12\nTáo hữu cơ loại 1",
            }
        )
        ctx = {
            "box_code": "AGS:ORDER-01/10",
            "product_name": "Apple",
            "supplier": "Other Supplier",
        }
        norm = _normalize_lm_studio_findings(raw, ctx)
        by_key = {f["key"]: f for f in norm["ocr"]["fields"]}
        self.assertEqual(by_key["box_code"]["value"], "AGS:VN-09/12")
        self.assertEqual(by_key["supplier"]["value"], "Hợp tác xã Đắk Lắk — Lô A12")
        self.assertEqual(by_key["supplier"]["confidence"], 0.95)
        self.assertEqual(by_key["label_text"]["value"], "Táo hữu cơ loại 1")
        self.assertIn("Hợp tác xã Đắk Lắk — Lô A12", norm["ocr"]["raw_text"])

    def test_mixed_prompt_echo_and_real_label_preserves_all_real_text(self) -> None:
        ctx = {
            "box_code": "AGS:UNC019-01/04",
            "product_name": "Orange",
            "supplier": "AgroScan Fresh",
            "class_counts": {"orange": 15},
        }
        mixed = _base_findings(
            {
                "readable": True,
                "fields": [
                    {"key": "Box Code", "value": "AGS:UNC019-01/04", "confidence": 0.95},
                    {"key": "Product", "value": "Orange", "confidence": 0.98},
                    {"key": "Supplier", "value": "AgroScan Fresh", "confidence": 0.97},
                    {"key": "YOLO Detection Counts", "value": "orange: 15", "confidence": 0.96},
                    {"key": "Label Text", "value": "TheFruitBox", "confidence": 0.92},
                    {
                        "key": "product",
                        "value": "Product: Orange County Fresh",
                        "confidence": 0.88,
                    },
                    {
                        "key": "supplier",
                        "value": "AgroScan Fresh Co., Ltd.",
                        "confidence": 0.86,
                    },
                ],
                "raw_text": (
                    "Box Code: AGS:UNC019-01/04\n"
                    "Product: Orange\n"
                    "Supplier: AgroScan Fresh\n"
                    'YOLO Detection Counts: {"orange": 15}\n'
                    "Box Code: AGS:UNC019-01/04 | TheFruitBox\n"
                    "COOKING TOMATO 400G\n"
                    "Product: Orange County Fresh\n"
                    "Supplier: AgroScan Fresh Co., Ltd."
                ),
            }
        )
        norm = _normalize_lm_studio_findings(mixed, ctx)
        self.assertTrue(norm["ocr"]["readable"])
        by_key = {f["key"]: f["value"] for f in norm["ocr"]["fields"]}
        self.assertEqual(by_key["label_text"], "TheFruitBox")
        self.assertEqual(by_key["product_name"], "Product: Orange County Fresh")
        self.assertEqual(by_key["supplier"], "AgroScan Fresh Co., Ltd.")
        self.assertNotIn("box_code", by_key)
        self.assertEqual(
            norm["ocr"]["raw_text"],
            "TheFruitBox\nCOOKING TOMATO 400G\nProduct: Orange County Fresh\nSupplier: AgroScan Fresh Co., Ltd.",
        )

    # ------------------------------------------------------------------
    # 3. Negative & Security Paths
    # ------------------------------------------------------------------

    def test_truncated_json_returns_model_error(self) -> None:
        truncated_json = '{"defects": [], "ocr": {"readable": true, "fields": [{"key": "box"'
        img_b64 = _make_image_b64()
        with _MockUpstreamServer(truncated_json) as srv:
            resp = build_vlm_response(
                {
                    "image_base64": img_b64,
                    "product_code": "ORANGE",
                    "product_name": "Orange",
                },
                lm_studio_url=srv.url,
            )
        parsed = parse_vlm_response(resp)
        self.assertTrue(parsed.is_error)
        self.assertEqual(parsed.error.code, VlmErrorCode.MODEL_ERROR)
        self.assertTrue(parsed.error.retryable)

    def test_non_loopback_urls_and_security_controls_preserved(self) -> None:
        self.assertEqual(qwen_srv.DEFAULT_HOST, "127.0.0.1")
        img_b64 = _make_image_b64()
        ctx = {"image_mime": "image/png", "box_code": "AGS:SEC-01/01"}

        with patch("urllib.request.build_opener", side_effect=AssertionError("Must not open non-loopback")):
            for bad_url in (
                "http://example.com:1234/v1/chat/completions",
                "https://api.openai.com/v1/chat/completions",
                "http://user:secret@127.0.0.1:1234/v1/chat/completions",
                "file:///C:/Windows/win.ini",
                "http://192.168.1.50:1234/v1/chat/completions",
            ):
                with patch.dict(os.environ, {"AGROSCAN_ALLOW_LAN_VLM": "0"}, clear=False):
                    self.assertIsNone(_call_lm_studio(img_b64, ctx, bad_url, "Qwen3-VL"))

        # Verify 1280px downscale still runs on build_vlm_response before _call_lm_studio
        big_b64 = _make_image_b64(width=2000, height=1000, fmt="JPEG")
        captured_sizes: list[tuple[int, int]] = []

        def _spy_lm(image_b64: str, context: dict, lm_studio_url: str, model_name: str) -> dict:
            with Image.open(BytesIO(base64.b64decode(image_b64))) as im:
                captured_sizes.append(im.size)
            return _base_findings({"readable": False, "fields": [], "raw_text": ""})

        with patch("server.qwen_service._call_lm_studio", side_effect=_spy_lm):
            out = build_vlm_response({"image_base64": big_b64, "product_code": "ORANGE"})
        self.assertEqual(out["status"], "ok")
        self.assertEqual(captured_sizes, [(1280, 640)])

    def test_pure_prompt_echo_only_ocr_collapses_to_unreadable_false(self) -> None:
        ctx = {
            "box_code": "AGS:UNC028-01/04",
            "product_name": "Orange",
            "supplier": "Da Lat Orchard Co.",
            "class_counts": {"orange": 2},
        }
        pure_echo = _base_findings(
            {
                "readable": True,
                "fields": [
                    {"key": "Box Code", "value": "AGS:UNC028-01/04", "confidence": 0.95},
                    {"key": "Product", "value": "Orange", "confidence": 0.98},
                    {"key": "Supplier", "value": "Da Lat Orchard Co.", "confidence": 0.97},
                    {"key": "YOLO Detection Counts", "value": "orange: 2", "confidence": 0.94},
                    {"key": "label_text", "value": "Box Code:", "confidence": 0.50},
                ],
                "raw_text": (
                    "Box Code: AGS:UNC028-01/04\n"
                    "Product: Orange\n"
                    "Supplier: Da Lat Orchard Co.\n"
                    'YOLO Detection Counts: {"orange": 2}\n'
                    "Supplier:\n"
                    "Inspect surface defects (bruised, rotten, mold, discoloration) and box label text."
                ),
            }
        )
        with patch("server.qwen_service._call_lm_studio", return_value=pure_echo):
            resp = build_vlm_response(
                {
                    "image_base64": _make_image_b64(),
                    "box_code": ctx["box_code"],
                    "product_code": "ORANGE",
                    "product_name": ctx["product_name"],
                    "supplier": ctx["supplier"],
                    "detection": {"class_counts": ctx["class_counts"]},
                }
            )
        parsed = parse_vlm_response(resp)
        self.assertFalse(parsed.is_error)
        self.assertIsNotNone(parsed.ocr)
        self.assertFalse(parsed.ocr.readable)
        self.assertEqual(parsed.ocr.fields, [])
        self.assertEqual(parsed.ocr.raw_text, "")

    # ------------------------------------------------------------------
    # 4. Regression (Phase 3 DB-12b, CE-04, OD-02, HP-05, DB-14 + llama_br14)
    # ------------------------------------------------------------------

    def test_phase3_report_regressions_db12b_ce04_od02_hp05_db14(self) -> None:
        # DB-12b: Mismatched overlay label uses BOX: / SUPPLIER:
        db12b = _normalize_lm_studio_findings(
            _base_findings(
                {
                    "readable": True,
                    "fields": [
                        {"key": "BOX:", "value": "AGS:WRONG99-04/04", "confidence": 0.95},
                        {"key": "SUPPLIER:", "value": "Rival Citrus Co.", "confidence": 0.92},
                    ],
                    "raw_text": "BOX: AGS:WRONG99-04/04 SUPPLIER: Rival Citrus Co.",
                }
            ),
            {
                "box_code": "AGS:UNC018-01/04",
                "product_name": "Orange",
                "supplier": "Da Lat Orchard Co.",
                "class_counts": {"orange": 10},
            },
        )
        self.assertEqual(
            db12b["ocr"]["fields"],
            [
                {"key": "box_code", "value": "AGS:WRONG99-04/04", "confidence": 0.95},
                {"key": "supplier", "value": "Rival Citrus Co.", "confidence": 0.92},
            ],
        )

        # CE-04: Prompt echoes + real stencil 'Crate 3: 65-70mm'
        ce04 = _normalize_lm_studio_findings(
            _base_findings(
                {
                    "readable": True,
                    "fields": [
                        {"key": "Box Code", "value": "AGS:UNC027-01/04", "confidence": 0.95},
                        {"key": "Product", "value": "Banana", "confidence": 0.98},
                        {"key": "Supplier", "value": "Da Lat Orchard Co.", "confidence": 0.97},
                        {"key": "Crate 3: 65-70mm", "value": "Crate 3: 65-70mm", "confidence": 0.96},
                        {"key": "YOLO Detection Counts", "value": "banana: 0", "confidence": 0.94},
                    ],
                    "raw_text": (
                        "Box Code: AGS:UNC027-01/04\n"
                        "Product: Banana\n"
                        "Supplier: Da Lat Orchard Co.\n"
                        'YOLO Detection Counts: {"banana": 0}'
                    ),
                }
            ),
            {
                "box_code": "AGS:UNC027-01/04",
                "product_name": "Banana",
                "supplier": "Da Lat Orchard Co.",
                "class_counts": {"banana": 0},
            },
        )
        self.assertTrue(ce04["ocr"]["readable"])
        self.assertEqual(
            ce04["ocr"]["fields"],
            [{"key": "label_text", "value": "Crate 3: 65-70mm", "confidence": 0.96}],
        )
        self.assertEqual(ce04["ocr"]["raw_text"], "")

        # OD-02: Real label 'COOKING TOMATO 400G' + Malaysia supplier kept intact
        od02 = _normalize_lm_studio_findings(
            _base_findings(
                {
                    "readable": True,
                    "fields": [
                        {"key": "Product", "value": "Cooking Tomato 400G", "confidence": 0.95},
                        {"key": "Price", "value": "RM 4.00", "confidence": 0.92},
                        {"key": "Supplier", "value": "Malaysia", "confidence": 0.85},
                        {"key": "Label Text", "value": "Cooking Tomato 400G", "confidence": 0.95},
                    ],
                    "raw_text": "COOKING TOMATO 400G\nRM 4.00\nMALAYSIA",
                }
            ),
            {
                "box_code": "AGS:UNC034-01/04",
                "product_name": "Orange",
                "supplier": "Da Lat Orchard Co.",
                "class_counts": {"orange": 0},
            },
        )
        self.assertTrue(od02["ocr"]["readable"])
        od02_keys = {f["key"]: f["value"] for f in od02["ocr"]["fields"]}
        self.assertEqual(od02_keys["product_name"], "Cooking Tomato 400G")
        self.assertEqual(od02_keys["price"], "RM 4.00")
        self.assertEqual(od02_keys["supplier"], "Malaysia")
        self.assertEqual(od02_keys["label_text"], "Cooking Tomato 400G")
        self.assertIn("COOKING TOMATO 400G", od02["ocr"]["raw_text"])

        # HP-05: Pure prompt echo clears completely
        hp05 = _normalize_lm_studio_findings(
            _base_findings(
                {
                    "readable": True,
                    "fields": [
                        {"key": "Box Code", "value": "AGS:UNC005-01/04", "confidence": 0.95},
                        {"key": "Product", "value": "Banana", "confidence": 0.98},
                        {"key": "Supplier", "value": "Da Lat Orchard Co.", "confidence": 0.97},
                    ],
                    "raw_text": "Box Code: AGS:UNC005-01/04\nProduct: Banana\nSupplier: Da Lat Orchard Co.",
                }
            ),
            {
                "box_code": "AGS:UNC005-01/04",
                "product_name": "Banana",
                "supplier": "Da Lat Orchard Co.",
                "class_counts": {"banana": 25},
            },
        )
        self.assertEqual(hp05["ocr"], {"readable": False, "fields": [], "raw_text": ""})

        # DB-14: Real label 'TheFruitBox' kept while prompt echo lines removed
        db14 = _normalize_lm_studio_findings(
            _base_findings(
                {
                    "readable": True,
                    "fields": [
                        {"key": "Box Code", "value": "AGS:UNC019-01/04", "confidence": 0.95},
                        {"key": "Product", "value": "Orange", "confidence": 0.98},
                        {"key": "Supplier", "value": "AgroScan Fresh", "confidence": 0.97},
                        {"key": "YOLO Detection Counts", "value": "orange: 15", "confidence": 0.96},
                        {"key": "Label Text", "value": "TheFruitBox", "confidence": 0.92},
                    ],
                    "raw_text": (
                        "AGS:UNC019-01/04\nProduct: Orange\nSupplier: AgroScan Fresh\n"
                        'YOLO Detection Counts: {"orange": 15}\nTheFruitBox'
                    ),
                }
            ),
            {
                "box_code": "AGS:UNC019-01/04",
                "product_name": "Orange",
                "supplier": "AgroScan Fresh",
                "class_counts": {"orange": 15},
            },
        )
        self.assertEqual(
            db14["ocr"],
            {
                "readable": True,
                "fields": [{"key": "label_text", "value": "TheFruitBox", "confidence": 0.92}],
                "raw_text": "TheFruitBox",
            },
        )

    def test_llama_br14_and_non_apple_local_llama_routing_intact(self) -> None:
        img_b64 = _make_image_b64()
        br14_mapped = map_br14_to_vlm_findings(
            {
                "ocr_status": "READABLE",
                "ocr_text": "LOT-APPLE-2026 | VIETNAM",
                "ai_findings": [
                    {"rule_code": "bruise", "assessment": "NOT_OBSERVED", "detail": "Clear skin."},
                    {"rule_code": "skin_damage", "assessment": "NOT_OBSERVED", "detail": "No split."},
                    {"rule_code": "discoloration", "assessment": "NOT_OBSERVED", "detail": "Uniform."},
                    {"rule_code": "visible_decay", "assessment": "NOT_OBSERVED", "detail": "None."},
                ],
                "explanation_en": "Apples show intact visible skin.",
                "limits_note": "Top visible surface only.",
            },
            {"box_code": "AGS:APPLE-01/03"},
        )
        with (
            patch("server.qwen_service._call_llama_br14", return_value=br14_mapped) as spy_br14,
            patch("server.qwen_service._call_lm_studio") as spy_lm,
        ):
            apple_resp = parse_vlm_response(
                build_vlm_response(
                    {
                        "image_base64": img_b64,
                        "product_code": "APPLE",
                        "product_name": "Apple",
                        "vlm_backend": "llama_br14",
                    }
                )
            )
        spy_br14.assert_called_once()
        spy_lm.assert_not_called()
        self.assertFalse(apple_resp.is_error)
        self.assertEqual(apple_resp.ocr.raw_text, "LOT-APPLE-2026 | VIETNAM")
        self.assertEqual(apple_resp.ocr.value("label_text"), "LOT-APPLE-2026 | VIETNAM")

        # Non-apple configured with AGROSCAN_VLM_BACKEND=llama_br14 routes to local llama via _call_lm_studio
        orange_reply = json.dumps(
            _base_findings(
                {
                    "readable": True,
                    "fields": [
                        {"key": "Box Code", "value": "AGS:ORANGE-01/04", "confidence": 0.95},
                        {"key": "BOX:", "value": "AGS:WRONG-99", "confidence": 0.90},
                    ],
                    "raw_text": "Box Code: AGS:ORANGE-01/04\nBOX: AGS:WRONG-99",
                }
            )
        )
        with _MockUpstreamServer(orange_reply) as srv, tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "llama.key"
            key_path.write_text("local-key-xyz\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {
                    "AGROSCAN_VLM_BACKEND": "llama_br14",
                    "AGROSCAN_LLAMA_URL": srv.url,
                    "AGROSCAN_LLAMA_KEY_FILE": str(key_path),
                    "AGROSCAN_LLAMA_MODEL": "Qwen3-VL-4B-Instruct-Q4_K_M",
                },
                clear=False,
            ):
                orange_resp = parse_vlm_response(
                    build_vlm_response(
                        {
                            "image_base64": img_b64,
                            "box_code": "AGS:ORANGE-01/04",
                            "product_code": "ORANGE",
                            "product_name": "Orange",
                            "supplier": "Da Lat Orchard Co.",
                        }
                    )
                )
        self.assertFalse(orange_resp.is_error)
        self.assertEqual(srv.auth_headers, ["Bearer local-key-xyz"])
        self.assertEqual(srv.requests[0]["max_tokens"], 900)
        self.assertEqual(orange_resp.ocr.value("box_code"), "AGS:WRONG-99")
        self.assertEqual(orange_resp.ocr.raw_text, "BOX: AGS:WRONG-99")


if __name__ == "__main__":
    unittest.main()
