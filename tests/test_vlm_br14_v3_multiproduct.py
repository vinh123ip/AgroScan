"""4-quadrant test suite for multi-product llama_br14_v3 backend (BL-02)."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.request

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from PIL import Image

from agroscan.models.vlm_models import VlmErrorCode, VlmSchemaError, VlmStatus, parse_vlm_response
from server.qwen_service import (
    BR14_APPLE_RULES,
    BR14_V3_PRODUCT_SPECS,
    _NoRedirectHandler,
    _br14_response_schema,
    _br14_v3_response_schema,
    _call_llama_br14,
    _call_llama_br14_v3,
    build_vlm_response,
    map_br14_to_vlm_findings,
    map_br14_v3_to_vlm_findings,
)


def _make_png_b64(width: int = 32, height: int = 32) -> str:
    buf = BytesIO()
    Image.new("RGB", (width, height), (215, 95, 40)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _sample_br14_v3_payload(
    product_code: str,
    *,
    observed_rules: set[str] | None = None,
    uncertain_rules: set[str] | None = None,
    ocr_status: str = "NOT_PRESENT",
    ocr_text: str | None = None,
    explanation_en: str = "Visible fruit surfaces show clear inspection detail.",
    limits_note: str = "Visible upper surfaces only; occluded undersides cannot be assessed.",
) -> dict:
    observed = observed_rules or set()
    uncertain = uncertain_rules or set()
    rules = BR14_V3_PRODUCT_SPECS[product_code]["rules"]
    findings = []
    for rule in rules:
        if rule in observed:
            assessment = "OBSERVED"
            detail = f"Clear {rule} defect observed on at least one fruit."
        elif rule in uncertain:
            assessment = "UNCERTAIN"
            detail = f"Possible {rule} partially shadowed near crate edge."
        else:
            assessment = "NOT_OBSERVED"
            detail = f"No {rule} defect visible on exposed surfaces."
        findings.append({"rule_code": rule, "assessment": assessment, "detail": detail})
    return {
        "ocr_status": ocr_status,
        "ocr_text": ocr_text,
        "ai_findings": findings,
        "explanation_en": explanation_en,
        "limits_note": limits_note,
    }


class _MockLlamaServer:
    """Loopback HTTP server mimicking llama.cpp OpenAI chat/completions endpoint."""

    def __init__(self, content_factory) -> None:
        self._content_factory = content_factory
        self.requests: list[dict] = []
        self.auth_headers: list[str] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                payload = json.loads(raw)
                outer.requests.append(payload)
                outer.auth_headers.append(self.headers.get("Authorization", ""))
                content = outer._content_factory(payload)
                body = json.dumps(
                    {
                        "id": "chatcmpl-mock-v3",
                        "choices": [{"message": {"content": content}}],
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

    def __enter__(self) -> "_MockLlamaServer":
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()


class TestVlmBr14V3MultiProduct(unittest.TestCase):
    """4-quadrant tests for llama_br14_v3 (APPLE, ORANGE, BANANA) & llama_br14 regression."""

    # ------------------------------------------------------------------
    # 1. Happy Path
    # ------------------------------------------------------------------

    def test_happy_apple_orange_banana_end_to_end_via_mock_http_and_bearer(self) -> None:
        img_b64 = _make_png_b64()

        def _reply_for_request(req_payload: dict) -> str:
            schema_name = req_payload["response_format"]["json_schema"]["name"]
            if schema_name == "local_apple_quality_br14_v3":
                return json.dumps(
                    _sample_br14_v3_payload(
                        "APPLE",
                        observed_rules={"bruise", "skin_damage", "discoloration", "visible_decay"},
                        ocr_status="READABLE",
                        ocr_text="LOT-APPLE-2026 | VIETNAM",
                    )
                )
            if schema_name == "local_orange_quality_br14_v3":
                return json.dumps(
                    _sample_br14_v3_payload(
                        "ORANGE",
                        observed_rules={"bruise_or_soft_spot", "peel_damage", "mold_or_stem_rot", "discoloration"},
                        ocr_status="NOT_PRESENT",
                        ocr_text=None,
                    )
                )
            if schema_name == "local_banana_quality_br14_v3":
                return json.dumps(
                    _sample_br14_v3_payload(
                        "BANANA",
                        observed_rules={"bruise_or_compression", "peel_split_or_scar", "crown_rot_or_mold", "overripe_blackening"},
                        ocr_status="NOT_PRESENT",
                        ocr_text=None,
                    )
                )
            raise AssertionError(f"Unexpected schema name: {schema_name}")

        expected_defect_maps = {
            "APPLE": {
                ("bruised", "minor"),
                ("skin_damage", "critical"),
                ("discoloration", "major"),
                ("rotten", "critical"),
            },
            "ORANGE": {
                ("bruised", "minor"),
                ("skin_damage", "major"),
                ("mold", "critical"),
                ("discoloration", "minor"),
            },
            "BANANA": {
                ("bruised", "minor"),
                ("skin_damage", "major"),
                ("rotten", "critical"),
                ("discoloration", "major"),
            },
        }

        with _MockLlamaServer(_reply_for_request) as srv, tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "llama.key"
            key_file.write_text("v3-local-bearer-secret\n", encoding="utf-8")
            env_patch = {
                "AGROSCAN_LLAMA_URL": srv.url,
                "AGROSCAN_LLAMA_KEY_FILE": str(key_file),
                "AGROSCAN_LLAMA_MODEL": "Qwen3-VL-4B-Instruct-Q4_K_M",
            }
            with patch.dict(os.environ, env_patch, clear=False):
                env_clean = {k: v for k, v in os.environ.items() if k != "AGROSCAN_LLAMA_MAX_TOKENS"}
                with patch.dict(os.environ, env_clean, clear=True):
                    for code, name in (("APPLE", "Apple"), ("ORANGE", "Orange"), ("BANANA", "Banana")):
                        raw = build_vlm_response(
                            {
                                "image_base64": img_b64,
                                "product_code": code,
                                "product_name": name,
                                "box_code": f"AGS:{code}-01/04",
                                "vlm_backend": "llama_br14_v3",
                            }
                        )
                        parsed = parse_vlm_response(raw)
                        self.assertEqual(parsed.status, VlmStatus.OK)
                        self.assertEqual(parsed.model, "Qwen3-VL-4B-Instruct-Q4_K_M")
                        actual_pairs = {(d.defect_class, d.severity.value) for d in parsed.defects}
                        self.assertEqual(actual_pairs, expected_defect_maps[code])
                        self.assertTrue(all(d.count == 0 and d.confidence == 0.0 for d in parsed.defects))
                        self.assertTrue(parsed.warnings)

        self.assertEqual(srv.auth_headers, ["Bearer v3-local-bearer-secret"] * 3)
        self.assertEqual(
            [r["response_format"]["json_schema"]["name"] for r in srv.requests],
            [
                "local_apple_quality_br14_v3",
                "local_orange_quality_br14_v3",
                "local_banana_quality_br14_v3",
            ],
        )
        for req in srv.requests:
            self.assertEqual(req["temperature"], 0)
            self.assertEqual(req["max_tokens"], 900)
            sys_prompt = req["messages"][0]["content"]
            self.assertIn(">= 1", sys_prompt)
            self.assertIn("OBSERVED", sys_prompt)
            self.assertIn("220", sys_prompt)

    def test_br14_v3_schema_structure_strictness_for_all_products(self) -> None:
        for code, spec in BR14_V3_PRODUCT_SPECS.items():
            schema = _br14_v3_response_schema(code)
            self.assertIn("oneOf", schema)
            self.assertEqual(len(schema["oneOf"]), 2)
            null_branch, text_branch = schema["oneOf"]
            self.assertEqual(null_branch["properties"]["ocr_status"]["enum"], ["NOT_PRESENT", "UNREADABLE"])
            self.assertEqual(null_branch["properties"]["ocr_text"], {"type": "null"})
            self.assertEqual(text_branch["properties"]["ocr_status"]["enum"], ["READABLE"])
            self.assertEqual(text_branch["properties"]["ocr_text"]["maxLength"], 600)
            for branch in (null_branch, text_branch):
                self.assertFalse(branch["additionalProperties"])
                findings = branch["properties"]["ai_findings"]
                self.assertEqual(findings["minItems"], 4)
                self.assertEqual(findings["maxItems"], 4)
                item = findings["items"]
                self.assertFalse(item["additionalProperties"])
                self.assertEqual(item["properties"]["rule_code"]["enum"], list(spec["rules"]))
                self.assertEqual(item["properties"]["detail"]["maxLength"], 320)
                self.assertEqual(branch["properties"]["explanation_en"]["maxLength"], 800)
                self.assertEqual(branch["properties"]["limits_note"]["maxLength"], 500)

    def test_br14_v3_ocr_normalization_separates_fields_and_filters_prompt_echo(self) -> None:
        ctx = {
            "box_code": "AGS:UNC018-01/04",
            "product_name": "Orange",
            "supplier": "Da Lat Orchard Co.",
        }
        # Real mismatched label + real extra lot text + echoed box code
        mixed = _sample_br14_v3_payload(
            "ORANGE",
            ocr_status="READABLE",
            ocr_text="BOX: AGS:WRONG99-04/04 | SUPPLIER: Rival Citrus Co. | LOT-2026 | Box Code: AGS:UNC018-01/04",
        )
        mapped = map_br14_v3_to_vlm_findings(mixed, "ORANGE", ctx)
        self.assertTrue(mapped["ocr"]["readable"])
        by_key = {f["key"]: f["value"] for f in mapped["ocr"]["fields"]}
        self.assertEqual(by_key["box_code"], "AGS:WRONG99-04/04")
        self.assertEqual(by_key["supplier"], "Rival Citrus Co.")
        self.assertEqual(by_key["label_text"], "LOT-2026")
        self.assertNotIn("AGS:UNC018-01/04", mapped["ocr"]["raw_text"])

        # Pure prompt echo only -> collapses to readable=False
        echo_only = _sample_br14_v3_payload(
            "BANANA",
            ocr_status="READABLE",
            ocr_text="Box Code: AGS:UNC018-01/04 | Supplier: Da Lat Orchard Co.",
        )
        mapped_echo = map_br14_v3_to_vlm_findings(echo_only, "BANANA", ctx)
        self.assertEqual(mapped_echo["ocr"], {"readable": False, "fields": [], "raw_text": ""})

    def test_env_llama_br14_v3_routes_unsupported_product_mango_to_lm_studio_on_llama_url(self) -> None:
        img_b64 = _make_png_b64()
        mango_reply = json.dumps(
            {
                "defects": [],
                "ocr": {"readable": False, "fields": [], "raw_text": ""},
                "observations": ["Mango skin appears clean."],
                "assessment": "No visible mango surface defects.",
                "uncertainty": {"level": "low", "score": 0.18, "reasons": ["Clear lighting."]},
                "suggestion": "Proceed to manual review.",
            }
        )
        with _MockLlamaServer(lambda _req: mango_reply) as srv, tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "llama.key"
            key_path.write_text("env-mango-key\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {
                    "AGROSCAN_VLM_BACKEND": "llama_br14_v3",
                    "AGROSCAN_LLAMA_URL": srv.url,
                    "AGROSCAN_LLAMA_KEY_FILE": str(key_path),
                    "AGROSCAN_LLAMA_MODEL": "Qwen3-VL-4B-Instruct-Q4_K_M",
                },
                clear=False,
            ):
                resp = parse_vlm_response(
                    build_vlm_response(
                        {
                            "image_base64": img_b64,
                            "product_code": "MANGO",
                            "product_name": "Mango",
                            "box_code": "AGS:MANGO-01/02",
                        }
                    )
                )
        self.assertFalse(resp.is_error)
        self.assertEqual(resp.model, "Qwen3-VL-4B-Instruct-Q4_K_M")
        self.assertEqual(srv.auth_headers, ["Bearer env-mango-key"])
        self.assertNotIn("response_format", srv.requests[0])

    # ------------------------------------------------------------------
    # 2. Boundary & Edge Cases
    # ------------------------------------------------------------------

    def test_boundary_product_inference_from_product_name_when_code_omitted(self) -> None:
        img_b64 = _make_png_b64()
        cases = [
            ("Red Fuji Apple", "APPLE"),
            ("Fresh Valencia Orange", "ORANGE"),
            ("Cavendish Banana", "BANANA"),
        ]
        for prod_name, expected_code in cases:
            with self.subTest(product_name=prod_name):
                mock_mapped = map_br14_v3_to_vlm_findings(
                    _sample_br14_v3_payload(expected_code), expected_code
                )
                with patch("server.qwen_service._call_llama_br14_v3", return_value=mock_mapped) as spy_v3:
                    resp = parse_vlm_response(
                        build_vlm_response(
                            {
                                "image_base64": img_b64,
                                "product_name": prod_name,
                                "vlm_backend": "llama_br14_v3",
                            }
                        )
                    )
                self.assertFalse(resp.is_error)
                self.assertEqual(spy_v3.call_args.kwargs["product_code"], expected_code)

    def test_boundary_max_lengths_and_dynamic_llama_max_tokens_env(self) -> None:
        img_b64 = _make_png_b64()
        long_detail = ("A" * 319) + "."
        long_exp = ("B" * 799) + "."
        long_lim = ("C" * 499) + "."
        long_ocr = "L" * 600
        payload = _sample_br14_v3_payload(
            "ORANGE",
            ocr_status="READABLE",
            ocr_text=long_ocr,
            explanation_en=long_exp,
            limits_note=long_lim,
        )
        payload["ai_findings"][0]["detail"] = long_detail
        mapped = map_br14_v3_to_vlm_findings(payload, "ORANGE")
        self.assertEqual(mapped["ocr"]["raw_text"], long_ocr)
        self.assertIn(long_detail, mapped["observations"][1])

        with _MockLlamaServer(lambda _req: json.dumps(_sample_br14_v3_payload("BANANA"))) as srv:
            with patch.dict(os.environ, {"AGROSCAN_LLAMA_MAX_TOKENS": "1350"}, clear=False):
                _call_llama_br14_v3(img_b64, {"image_mime": "image/png"}, "BANANA", llama_url=srv.url)
            self.assertEqual(srv.requests[-1]["max_tokens"], 1350)

            for bad_tok in ("invalid", "0", "-20"):
                with patch.dict(os.environ, {"AGROSCAN_LLAMA_MAX_TOKENS": bad_tok}, clear=False):
                    _call_llama_br14_v3(img_b64, {"image_mime": "image/png"}, "BANANA", llama_url=srv.url)
                self.assertEqual(srv.requests[-1]["max_tokens"], 900)

    def test_boundary_sentence_completion_and_truncation_warnings(self) -> None:
        # Missing terminal period on complete phrase -> lightly adds '.', no truncation warning
        missing_period = _sample_br14_v3_payload(
            "APPLE",
            explanation_en="Apples appear intact on visible upper surfaces",
            limits_note="Visible top surface only",
        )
        missing_period["ai_findings"][0]["detail"] = "No bruise observed"
        mapped_clean = map_br14_v3_to_vlm_findings(missing_period, "APPLE")
        self.assertEqual(mapped_clean["warnings"], [])
        self.assertTrue(mapped_clean["observations"][0].endswith("."))
        self.assertTrue(mapped_clean["observations"][1].endswith("."))
        self.assertTrue(mapped_clean["uncertainty"]["reasons"][0].endswith("."))

        # Mid-phrase cut -> normalized + warning emitted
        truncated = _sample_br14_v3_payload(
            "APPLE",
            explanation_en="Dark soft rot visible on the",
            limits_note="Visible upper surfaces only,",
        )
        truncated["ai_findings"][1]["detail"] = "Peel split near stem-"
        mapped_warn = map_br14_v3_to_vlm_findings(truncated, "APPLE")
        self.assertGreaterEqual(len(mapped_warn["warnings"]), 3)
        self.assertTrue(any("explanation_en" in w for w in mapped_warn["warnings"]))
        self.assertTrue(any("limits_note" in w for w in mapped_warn["warnings"]))
        self.assertTrue(any("skin_damage" in w for w in mapped_warn["warnings"]))

    def test_boundary_unicode_vietnamese_ocr_and_inspection_notes(self) -> None:
        img_b64 = _make_png_b64()
        vn_payload = _sample_br14_v3_payload(
            "BANANA",
            ocr_status="READABLE",
            ocr_text="BOX: AGS:VN-ĐL-09/12 | SUPPLIER: Hợp tác xã Đắk Lắk — Lô A12 | Chuối già Nam Mỹ",
        )
        with _MockLlamaServer(lambda _req: json.dumps(vn_payload)) as srv:
            res = _call_llama_br14_v3(
                img_b64,
                {
                    "image_mime": "image/png",
                    "box_code": "AGS:ORDER-01",
                    "supplier": "Other Supplier",
                    "inspection_notes": "Kiểm tra cuống chuối và vết dập.",
                },
                "BANANA",
                llama_url=srv.url,
            )
        self.assertIsNotNone(res)
        by_key = {f["key"]: f["value"] for f in res["ocr"]["fields"]}
        self.assertEqual(by_key["box_code"], "AGS:VN-ĐL-09/12")
        self.assertEqual(by_key["supplier"], "Hợp tác xã Đắk Lắk — Lô A12")
        self.assertEqual(by_key["label_text"], "Chuối già Nam Mỹ")
        self.assertIn("Kiểm tra cuống chuối", srv.requests[0]["messages"][1]["content"][0]["text"])

    def test_boundary_uncertainty_levels_and_unreadable_ocr_status(self) -> None:
        low_res = map_br14_v3_to_vlm_findings(_sample_br14_v3_payload("ORANGE"), "ORANGE")
        self.assertEqual(low_res["uncertainty"]["level"], "low")
        self.assertEqual(low_res["uncertainty"]["score"], 0.20)

        unreadable_res = map_br14_v3_to_vlm_findings(
            _sample_br14_v3_payload("ORANGE", ocr_status="UNREADABLE", ocr_text=None), "ORANGE"
        )
        self.assertEqual(unreadable_res["uncertainty"]["level"], "medium")
        self.assertEqual(unreadable_res["uncertainty"]["score"], 0.45)

        one_unc = map_br14_v3_to_vlm_findings(
            _sample_br14_v3_payload("ORANGE", uncertain_rules={"peel_damage"}), "ORANGE"
        )
        self.assertEqual(one_unc["uncertainty"]["level"], "medium")

        two_unc = map_br14_v3_to_vlm_findings(
            _sample_br14_v3_payload("ORANGE", uncertain_rules={"peel_damage", "discoloration"}),
            "ORANGE",
        )
        self.assertEqual(two_unc["uncertainty"]["level"], "high")
        self.assertEqual(two_unc["uncertainty"]["score"], 0.75)

    # ------------------------------------------------------------------
    # 3. Negative & Security Paths
    # ------------------------------------------------------------------

    def test_security_non_loopback_and_credentialed_urls_blocked_and_proxy_disabled(self) -> None:
        img_b64 = _make_png_b64()
        ctx = {"image_mime": "image/png"}
        with patch("urllib.request.build_opener", side_effect=AssertionError("Must not open unsafe URL")):
            for bad_url in (
                "http://example.com:18080/v1/chat/completions",
                "https://api.openai.com/v1/chat/completions",
                "http://user:secret@127.0.0.1:18080/v1/chat/completions",
                "file:///C:/Windows/win.ini",
                "http://192.168.1.50:18080/v1/chat/completions",
            ):
                with self.subTest(url=bad_url):
                    with self.assertRaises(ValueError):
                        _call_llama_br14_v3(img_b64, ctx, "ORANGE", llama_url=bad_url, api_key="secret")

        # Loopback call must pass ProxyHandler({}) and _NoRedirectHandler
        seen_handlers: list = []

        class _OfflineOpener:
            def open(self, req, timeout=0):
                raise OSError("offline")

        def _capture_opener(*handlers):
            seen_handlers.extend(handlers)
            return _OfflineOpener()

        with patch("urllib.request.build_opener", side_effect=_capture_opener):
            out = _call_llama_br14_v3(
                img_b64,
                ctx,
                "ORANGE",
                llama_url="http://127.0.0.1:18080/v1/chat/completions",
                api_key="secret",
            )
        self.assertIsNone(out)
        self.assertTrue(
            any(isinstance(h, urllib.request.ProxyHandler) and h.proxies == {} for h in seen_handlers)
        )
        self.assertTrue(any(isinstance(h, _NoRedirectHandler) for h in seen_handlers))

    def test_negative_explicit_backend_rejects_mango_with_non_retryable_model_error(self) -> None:
        img_b64 = _make_png_b64()
        with patch("server.qwen_service._call_llama_br14_v3") as spy_v3, patch(
            "server.qwen_service._call_lm_studio"
        ) as spy_lm:
            res = parse_vlm_response(
                build_vlm_response(
                    {
                        "image_base64": img_b64,
                        "product_code": "MANGO",
                        "product_name": "Mango",
                        "vlm_backend": "llama_br14_v3",
                    }
                )
            )
        spy_v3.assert_not_called()
        spy_lm.assert_not_called()
        self.assertTrue(res.is_error)
        self.assertEqual(res.error.code, VlmErrorCode.MODEL_ERROR)
        self.assertFalse(res.error.retryable)

    def test_negative_invalid_swapped_duplicate_missing_rules_and_bad_ocr_raise_schema_error(self) -> None:
        # Unsupported product code in schema & mapper
        with self.assertRaises(VlmSchemaError):
            _br14_v3_response_schema("MANGO")
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(_sample_br14_v3_payload("APPLE"), "MANGO")

        # Swapped product rules (APPLE rules passed to ORANGE)
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(_sample_br14_v3_payload("APPLE"), "ORANGE")

        # Missing rule (<4 items)
        missing = _sample_br14_v3_payload("BANANA")
        missing["ai_findings"] = missing["ai_findings"][:3]
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(missing, "BANANA")

        # Duplicate rule
        dup = _sample_br14_v3_payload("BANANA")
        dup["ai_findings"][1]["rule_code"] = dup["ai_findings"][0]["rule_code"]
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(dup, "BANANA")

        # Empty detail / explanation / limits
        empty_detail = _sample_br14_v3_payload("ORANGE")
        empty_detail["ai_findings"][0]["detail"] = "   "
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(empty_detail, "ORANGE")

        empty_exp = _sample_br14_v3_payload("ORANGE", explanation_en="  ")
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(empty_exp, "ORANGE")

        empty_lim = _sample_br14_v3_payload("ORANGE", limits_note="")
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(empty_lim, "ORANGE")

        # Bad OCR combinations
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(
                _sample_br14_v3_payload("ORANGE", ocr_status="READABLE", ocr_text="N/A"), "ORANGE"
            )
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(
                _sample_br14_v3_payload("ORANGE", ocr_status="NOT_PRESENT", ocr_text="LOT-1"), "ORANGE"
            )

    def test_negative_non_json_and_offline_llama_v3_endpoint(self) -> None:
        img_b64 = _make_png_b64()
        with _MockLlamaServer(lambda _req: "not json at all") as srv:
            with patch.dict(os.environ, {"AGROSCAN_LLAMA_URL": srv.url}, clear=False):
                bad_resp = parse_vlm_response(
                    build_vlm_response(
                        {
                            "image_base64": img_b64,
                            "product_code": "ORANGE",
                            "vlm_backend": "llama_br14_v3",
                        }
                    )
                )
        self.assertTrue(bad_resp.is_error)
        self.assertEqual(bad_resp.error.code, VlmErrorCode.INVALID_RESPONSE)

        with patch.dict(
            os.environ,
            {"AGROSCAN_LLAMA_URL": "http://127.0.0.1:1/v1/chat/completions"},
            clear=False,
        ):
            offline_resp = parse_vlm_response(
                build_vlm_response(
                    {
                        "image_base64": img_b64,
                        "product_code": "BANANA",
                        "vlm_backend": "llama_br14_v3",
                    }
                )
            )
        self.assertTrue(offline_resp.is_error)
        self.assertEqual(offline_resp.error.code, VlmErrorCode.MODEL_ERROR)
        self.assertTrue(offline_resp.error.retryable)

    # ------------------------------------------------------------------
    # 4. Regression (llama_br14 legacy contract & relaxed limits)
    # ------------------------------------------------------------------

    def test_regression_legacy_llama_br14_schema_limits_and_routing_preserved(self) -> None:
        legacy_schema = _br14_response_schema()
        null_branch, text_branch = legacy_schema["oneOf"]
        self.assertEqual(
            null_branch["properties"]["ai_findings"]["items"]["properties"]["rule_code"]["enum"],
            list(BR14_APPLE_RULES),
        )
        self.assertEqual(
            null_branch["properties"]["ai_findings"]["items"]["properties"]["detail"]["maxLength"],
            320,
        )
        self.assertEqual(null_branch["properties"]["explanation_en"]["maxLength"], 800)
        self.assertEqual(null_branch["properties"]["limits_note"]["maxLength"], 500)
        self.assertEqual(text_branch["properties"]["ocr_text"]["maxLength"], 600)

        img_b64 = _make_png_b64()
        apple_reply = json.dumps(_sample_br14_v3_payload("APPLE"))
        with _MockLlamaServer(lambda _req: apple_reply) as srv:
            env_clean = {k: v for k, v in os.environ.items() if k != "AGROSCAN_LLAMA_MAX_TOKENS"}
            with patch.dict(os.environ, env_clean, clear=True):
                res = _call_llama_br14(img_b64, {"image_mime": "image/png"}, llama_url=srv.url)
        self.assertIsNotNone(res)
        self.assertEqual(srv.requests[0]["max_tokens"], 900)
        self.assertIn("OBSERVED", srv.requests[0]["messages"][0]["content"])
        self.assertIn("1-2 sentences", srv.requests[0]["messages"][0]["content"])

        # Explicit llama_br14 still rejects ORANGE/BANANA with MODEL_ERROR
        for non_apple in ("ORANGE", "BANANA"):
            err = parse_vlm_response(
                build_vlm_response(
                    {
                        "image_base64": img_b64,
                        "product_code": non_apple,
                        "vlm_backend": "llama_br14",
                    }
                )
            )
            self.assertTrue(err.is_error)
            self.assertEqual(err.error.code, VlmErrorCode.MODEL_ERROR)
            self.assertFalse(err.error.retryable)

        # Env AGROSCAN_VLM_BACKEND=llama_br14 still routes non-APPLE via _call_lm_studio to AGROSCAN_LLAMA_URL
        with patch("server.qwen_service._call_lm_studio") as spy_lm:
            spy_lm.return_value = map_br14_to_vlm_findings(_sample_br14_v3_payload("APPLE"))
            with patch.dict(
                os.environ,
                {
                    "AGROSCAN_VLM_BACKEND": "llama_br14",
                    "AGROSCAN_LLAMA_URL": "http://127.0.0.1:18080/v1/chat/completions",
                },
                clear=False,
            ):
                ok_orange = parse_vlm_response(
                    build_vlm_response({"image_base64": img_b64, "product_code": "ORANGE"})
                )
        self.assertFalse(ok_orange.is_error)
        spy_lm.assert_called_once()

    # ------------------------------------------------------------------
    # 5. Codex Cross-Audit Regression Guards (Findings #4, #6, #7)
    # ------------------------------------------------------------------

    def test_codex_v3_pineapple_and_omitted_product_rejected_without_inference(self) -> None:
        img_b64 = _make_png_b64()
        rejected_payloads = [
            {"image_base64": img_b64, "product_name": "Pineapple", "vlm_backend": "llama_br14_v3"},
            {"image_base64": img_b64, "product_name": "Custard Apple", "vlm_backend": "llama_br14_v3"},
            {"image_base64": img_b64, "vlm_backend": "llama_br14_v3"},
            {"image_base64": img_b64, "product_name": "Pineapple", "vlm_backend": "llama_br14"},
        ]
        for req_payload in rejected_payloads:
            with self.subTest(payload={k: v for k, v in req_payload.items() if k != "image_base64"}):
                with (
                    patch("server.qwen_service._call_llama_br14_v3") as spy_v3,
                    patch("server.qwen_service._call_llama_br14") as spy_v1,
                    patch("server.qwen_service._call_lm_studio") as spy_lm,
                ):
                    parsed = parse_vlm_response(build_vlm_response(req_payload))
                spy_v3.assert_not_called()
                spy_v1.assert_not_called()
                spy_lm.assert_not_called()
                self.assertTrue(parsed.is_error)
                self.assertEqual(parsed.error.code, VlmErrorCode.MODEL_ERROR)
                self.assertFalse(parsed.error.retryable)

    def test_codex_v3_corrupted_png_header_rejected_as_image_unusable(self) -> None:
        corrupt_png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode("ascii")
        for max_edge in (None, "0"):
            with self.subTest(max_edge=max_edge):
                env_patch = {"AGROSCAN_VLM_MAX_IMAGE_EDGE": max_edge} if max_edge is not None else {}
                with (
                    patch.dict(os.environ, env_patch, clear=False),
                    patch("server.qwen_service._call_llama_br14_v3") as spy_v3,
                    patch("server.qwen_service._call_lm_studio") as spy_lm,
                ):
                    parsed = parse_vlm_response(
                        build_vlm_response(
                            {
                                "image_base64": corrupt_png_b64,
                                "product_code": "APPLE",
                                "vlm_backend": "llama_br14_v3",
                            }
                        )
                    )
                spy_v3.assert_not_called()
                spy_lm.assert_not_called()
                self.assertTrue(parsed.is_error)
                self.assertEqual(parsed.error.code, VlmErrorCode.IMAGE_UNUSABLE)
                self.assertFalse(parsed.error.retryable)

    def test_codex_v3_schema_max_lengths_enforced_locally_at_max_plus_one(self) -> None:
        too_long_detail = _sample_br14_v3_payload("ORANGE")
        too_long_detail["ai_findings"][0]["detail"] = "A" * 321
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(too_long_detail, "ORANGE")

        too_long_exp = _sample_br14_v3_payload("ORANGE", explanation_en="B" * 801)
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(too_long_exp, "ORANGE")

        too_long_lim = _sample_br14_v3_payload("ORANGE", limits_note="C" * 501)
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(too_long_lim, "ORANGE")

        too_long_ocr = _sample_br14_v3_payload("ORANGE", ocr_status="READABLE", ocr_text="D" * 601)
        with self.assertRaises(VlmSchemaError):
            map_br14_v3_to_vlm_findings(too_long_ocr, "ORANGE")


if __name__ == "__main__":
    unittest.main()
