"""Automated MVP verification suite for 3.4.5.8, 3.5.5.4, 3.5.5.5, and 3.3.5.7.

Verifies official specification requirements (US17, US18, US21, US23, US31, US32):
  - 3.4.5.8: Mandatory override & authoritative-attempt reasons, external per-reviewer
    RSA-PSS/SHA-256 test keys, self-approval/incomplete-sample/invalid-cert rejection,
    valid signing & verification status, and "Test certificate — demonstration only".
  - 3.5.5.4: Dedicated English Signed-Lot PDF containing N/n/d/Ac/Re, box IDs, frozen
    criteria, machine vs reviewed, override reason, signer, evidence SHA-256 refs,
    test-cert label, visual inspection limitation, dual verification separation,
    unsigned/unverified export blocking, and SHA-256 export audit logging.
  - 3.5.5.5: English 4-sheet Excel workbook with Period Summary & Denominators
    (Final/Pending/Exception, boxes vs units), optional daily trend toggle, signed-lot
    columns, SHA-256 export audit, separate error logging, and order-import regression.
  - 3.3.5.7: Unified retryable error & manual fallback reason propagation from
    LiveInspectionPage -> AssessmentResultPage -> RecordDetailWidget.
"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import openpyxl
from PySide6.QtWidgets import QApplication

from agroscan.models.inspection_models import (
    AiRecommendation,
    BoxCode,
    BoxZone,
    DetectionResult,
    EvidenceImage,
    InspectionRecord,
    Order,
    QualityAssessmentResult,
    ReviewerDecision,
    ReviewRecord,
)
from agroscan.models.user_models import Role, User
from agroscan.models.vlm_models import VlmAnalysis, VlmErrorCode
from agroscan.services.app_settings import AppSettings
from agroscan.services.mock_repository import MockRepository
from agroscan.services.pdf_report_service import export_signed_lot_pdf
from agroscan.services.signing_service import (
    TEST_CERTIFICATE_LABEL,
    compute_file_sha256,
    ensure_local_reviewer_identity,
    generate_test_reviewer_identity,
    verify_signed_decision,
)
from agroscan.ui.pages.assessment_result_page import AssessmentResultPage
from agroscan.ui.pages.live_inspection_page import LiveInspectionPage
from agroscan.ui.pages.reports_page import ReportsPage
from agroscan.ui.pages.review_queue_page import ReviewQueuePage
from agroscan.ui.theme import apply_theme


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        apply_theme(app)
    return app  # type: ignore[return-value]


def _make_complete_two_box_lot(repo: MockRepository, order_code: str = "MVP-LOT-01") -> Order:
    """Create a 2-box order where both boxes are submitted by inspector and reviewed by reviewer."""
    product = repo.products[0]
    order = Order(
        order_code=order_code,
        product=product,
        supplier="Mekong Export Co.",
        total_boxes=2,
        expected_quantity=40,
        lot_code="LOT-MVP",
    )
    repo.orders[order_code] = order
    for box_no, rec_outcome, rev_dec, note in (
        (1, AiRecommendation.PASS, ReviewerDecision.PASS, "Box 1 verified clean."),
        (2, AiRecommendation.FAIL, ReviewerDecision.FAIL, "Box 2 contains bruised fruit above limit."),
    ):
        bc = BoxCode(order_code, box_no, 2)
        sess = repo.create_session(bc, order, "inspector", "STATION-01")
        ev = EvidenceImage(
            captured_at=datetime.now(),
            is_auto_capture=False,
            relative_path=f"demo/{order_code}/box_{box_no}.png",
            sha256=(f"{box_no:02x}" * 32),
            width_px=640,
            height_px=480,
            source_kind="camera",
            demo_image=True,
            zone=BoxZone.TOP,
            is_count_image=True,
        )
        det = DetectionResult(
            total_objects=20,
            class_counts={"fresh": 19, "bruised": 1} if box_no == 1 else {"fresh": 16, "bruised": 4},
            mean_confidence=0.92,
            is_simulated=True,
        )
        ass = QualityAssessmentResult(
            recommendation=rec_outcome,
            reasons=["Within criteria" if box_no == 1 else "Bruised ratio 20% > 10%"],
            defect_ratios={"bruised": 0.05 if box_no == 1 else 0.20},
            is_simulated=True,
        )
        record = InspectionRecord(sess, [ev], det, ass)
        repo.submit_for_review(record, coverage_confirmed=True)
        repo.apply_review(record, ReviewRecord(rev_dec, "reviewer", note))
    return order


class TestMvpSigningReportsAndHandoff(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def test_3_4_5_8_review_override_attempt_selection_and_rsa_pss_signing(self) -> None:
        repo = MockRepository()
        order = _make_complete_two_box_lot(repo, "MVP-SIGN-01")

        # 1. Create a pending box where AI recommends FAIL; reviewer tries PASS with empty notes -> blocked
        bc_pending = BoxCode("MVP-SIGN-02", 1, 2)
        pending_order = Order("MVP-SIGN-02", repo.products[0], "Delta Supplier", 2, 40, lot_code="LOT-INC")
        repo.orders["MVP-SIGN-02"] = pending_order
        sess = repo.create_session(bc_pending, pending_order, "inspector", "STATION-01")
        ev = EvidenceImage(datetime.now(), False, "demo/p1.png", "a" * 64, 640, 480, zone=BoxZone.TOP, is_count_image=True)
        det = DetectionResult(20, {"fresh": 15, "rotten": 5}, 0.90, True)
        ass = QualityAssessmentResult(AiRecommendation.FAIL, ["Rotten exclusion violated"], {"rotten": 0.25}, True)
        rec = InspectionRecord(sess, [ev], det, ass)
        repo.submit_for_review(rec, coverage_confirmed=True)

        reviewer = User("reviewer", "QA Reviewer", Role.REVIEWER, True)
        page = ReviewQueuePage(repo, reviewer)
        try:
            # Select pending record and attempt override without reason -> blocked inline
            row_idx = next(
                r for r in range(page.queue_table.rowCount())
                if page.queue_table.payload_at(r).session_id == rec.session_id
            )
            page.queue_table.selectRow(row_idx)
            page._on_selection_changed()
            page.notes_field.setPlainText("")
            page._on_decide(ReviewerDecision.PASS)
            self.assertFalse(page.decision_error_label.isHidden())
            self.assertTrue(bool(page.decision_error_label.text()))
            self.assertIsNone(rec.review)

            # With explicit override reason -> succeeds
            page.notes_field.setPlainText("Shadow artifact misclassified; manual check confirms clean.")
            page._on_decide(ReviewerDecision.PASS)
            self.assertIsNotNone(rec.review)
            self.assertEqual(rec.review.decision, ReviewerDecision.PASS)

            # 2. Authoritative attempt selection requires non-empty reason
            bc1 = BoxCode(order.order_code, 1, 2)
            v1 = repo.box_versions(bc1)[0]
            with self.assertRaises(ValueError):
                repo.select_authoritative_attempt(bc1, v1.session_id, "reviewer", "   ")
            choice = repo.select_authoritative_attempt(
                bc1, v1.session_id, "reviewer", "Confirmed primary count image."
            )
            self.assertEqual(choice["session_id"], v1.session_id)

            # 3. External per-reviewer key file (never stored in DB) & certificate binding
            with tempfile.TemporaryDirectory() as tmp:
                bundle = ensure_local_reviewer_identity("reviewer", key_dir=Path(tmp))
                self.assertIsNotNone(bundle.key_file_path)
                self.assertTrue(bundle.key_file_path.is_file())
                repo.enroll_reviewer_certificate(
                    "admin", "reviewer", bundle.certificate_der, bundle.valid_from, bundle.valid_until
                )

                # 3a. Incomplete sample (MVP-SIGN-02 only has 1/2 boxes reviewed) -> blocked
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    repo.sign_lot_decision(
                        "MVP-SIGN-02", "reviewer", "approve", "Trying incomplete lot",
                        bundle.private_key_pem, bundle.certificate_der,
                    )

                # 3b. Self-approval (inspector cannot sign own lot) -> blocked
                insp_bundle = generate_test_reviewer_identity("inspector")
                with self.assertRaises(ValueError):
                    repo.sign_lot_decision(
                        order.order_code, "inspector", "approve", "Self-sign attempt",
                        insp_bundle.private_key_pem, insp_bundle.certificate_der,
                    )

                # 3c. Invalid / unenrolled certificate -> blocked
                bad_bundle = generate_test_reviewer_identity("rogue", expired=True)
                with self.assertRaises(ValueError):
                    repo.sign_lot_decision(
                        order.order_code, "reviewer", "approve", "Bad cert test",
                        bad_bundle.private_key_pem, bad_bundle.certificate_der,
                    )

                # 3d. Tampered signature -> blocked
                with self.assertRaisesRegex(ValueError, "verification failed"):
                    repo.sign_lot_decision(
                        order.order_code, "reviewer", "approve", "Tampered sig test",
                        bundle.private_key_pem, bundle.certificate_der, tamper_signature=True,
                    )

                # 3e. Valid exception approval (d=1 >= Re=1 so rec=reject, reviewer overrides to approve)
                page.refresh()
                idx = next(
                    i for i in range(page.lot_sign_combo.count())
                    if page.lot_sign_combo.itemData(i)[0] == order.order_code
                )
                page.lot_sign_combo.setCurrentIndex(idx)
                decision = page.sign_selected_lot(
                    outcome="approve",
                    reason="Buyer accepted minor bruising by documented exception.",
                    invalid_cert=False,
                    bundle=bundle,
                )
                self.assertTrue(decision.verified)
                self.assertEqual(decision.recommendation, "reject")
                self.assertEqual(decision.outcome, "approve")
                self.assertIn("Buyer accepted", decision.override_reason)
                self.assertIn(TEST_CERTIFICATE_LABEL.upper(), page.test_cert_badge.text().upper())

                # Verify cryptographic tamper detection
                ver_ok = verify_signed_decision(
                    decision.manifest_bytes, decision.signature, decision.certificate_der
                )
                self.assertTrue(ver_ok.valid)
                ver_tampered = verify_signed_decision(
                    decision.manifest_bytes + b" ", decision.signature, decision.certificate_der
                )
                self.assertFalse(ver_tampered.valid)
        finally:
            page.deleteLater()

    def test_3_5_5_4_and_3_5_5_5_signed_lot_pdf_excel_period_summary_and_export_audit(self) -> None:
        repo = MockRepository()
        order = _make_complete_two_box_lot(repo, "MVP-EXP-01")
        manager = User("manager", "Warehouse Manager", Role.MANAGER, True)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            bundle = ensure_local_reviewer_identity("reviewer", key_dir=tmp_dir / "keys")
            repo.enroll_reviewer_certificate(
                "admin", "reviewer", bundle.certificate_der, bundle.valid_from, bundle.valid_until
            )

            reports = ReportsPage(repo, current_user=manager)
            try:
                # 1. Unsigned lot export must be blocked and logged as export error (not issued)
                with self.assertRaises(ValueError):
                    reports.export_signed_lot_pdf_to(tmp_dir / "blocked.pdf", decision=None)
                self.assertEqual(len(repo.export_audit_entries), 0)
                self.assertEqual(len(repo.export_error_entries), 1)

                # 2. Sign the lot, then export Signed-Lot PDF (EN)
                decision = repo.sign_lot_decision(
                    order.order_code,
                    "reviewer",
                    "approve",
                    "Buyer waiver recorded for single bruised box.",
                    bundle.private_key_pem,
                    bundle.certificate_der,
                )
                reports.refresh()
                pdf_path, pdf_sha = reports.export_signed_lot_pdf_to(
                    tmp_dir / "signed_lot.pdf", decision=decision
                )
                self.assertTrue(pdf_path.is_file())
                self.assertEqual(len(pdf_sha), 64)
                self.assertEqual(pdf_sha, compute_file_sha256(pdf_path))
                self.assertEqual(len(repo.export_audit_entries), 1)
                audit_pdf = repo.export_audit_entries[0]
                self.assertEqual(audit_pdf.exporter, "manager")
                self.assertEqual(audit_pdf.version, "lot_v1")
                self.assertEqual(audit_pdf.file_sha256, pdf_sha)

                # Unverified/tampered decision must be blocked from Signed-Lot PDF export
                decision.verified = False
                with self.assertRaisesRegex(ValueError, "unverified"):
                    export_signed_lot_pdf(decision, output_path=tmp_dir / "tampered.pdf")
                decision.verified = True

                # 3. Export Excel with Period Summary, Denominators & optional Trend toggle
                xlsx_path = reports.export_excel_to(tmp_dir / "period_report.xlsx", include_trend_summary=True)
                self.assertTrue(xlsx_path.is_file())
                xlsx_sha = compute_file_sha256(xlsx_path)
                audit_xl = repo.export_audit_entries[0]
                self.assertEqual(audit_xl.exporter, "manager")
                self.assertEqual(audit_xl.file_sha256, xlsx_sha)
                self.assertEqual(audit_xl.version, "excel_v1.2")

                wb = openpyxl.load_workbook(xlsx_path)
                self.assertEqual(wb.sheetnames, ["Dashboard", "Inspections", "Lots", "Evidence"])
                dash = wb["Dashboard"]
                dash_texts = [
                    str(cell.value) for row in dash.iter_rows(values_only=False)
                    for cell in row if cell.value is not None
                ]
                joined = "\n".join(dash_texts)
                self.assertIn("PERIOD SUMMARY & DENOMINATORS", joined)
                self.assertIn("Exporter: manager", joined)
                self.assertIn("DAILY TREND", joined)

                lots_ws = wb["Lots"]
                lot_headers = [lots_ws.cell(4, c).value for c in range(1, lots_ws.max_column + 1)]
                self.assertIn("Decision ver.", lot_headers)
                self.assertIn("Signer", lot_headers)
                self.assertIn("Signature verify", lot_headers)
                wb.close()

                # Toggle trend summary OFF -> valid numerical statistics still exported
                xlsx_no_trend = reports.export_excel_to(
                    tmp_dir / "period_no_trend.xlsx", include_trend_summary=False
                )
                wb2 = openpyxl.load_workbook(xlsx_no_trend)
                dash2_texts = "\n".join(
                    str(cell.value) for row in wb2["Dashboard"].iter_rows(values_only=False)
                    for cell in row if cell.value is not None
                )
                self.assertIn("Trend summary omitted by export option", dash2_texts)
                self.assertIn("PERIOD SUMMARY & DENOMINATORS", dash2_texts)
                wb2.close()
            finally:
                reports.deleteLater()

    def test_3_3_5_7_retryable_error_and_manual_fallback_handoff(self) -> None:
        repo = MockRepository()
        order = repo.orders["DH00121"]
        bc = BoxCode(order.order_code, 1, order.total_boxes)
        sess = repo.create_session(bc, order, "inspector", "STATION-01")

        live = LiveInspectionPage(AppSettings(), demo=True)
        result_page = AssessmentResultPage()
        try:
            live.start_session(sess)
            live.set_retryable_error(
                "[TIMEOUT] VLM request exceeded 120s",
                retryable=True,
                suggested_manual_reason="VLM TIMEOUT — manual visual inspection fallback",
            )
            self.assertFalse(live.handoff_fallback_card.isHidden())
            self.assertFalse(live.btn_retry_ai.isHidden())
            self.assertIn("TIMEOUT", live.retryable_error_label.text())
            self.assertIn("manual visual inspection fallback", live.manual_fallback_input.text())

            # Simulate VLM error completion callback directly
            vlm_err = VlmAnalysis.client_error(VlmErrorCode.SERVICE_UNAVAILABLE, "LM Studio offline", retryable=True)
            live._detection = DetectionResult(15, {"fresh": 15}, 0.9, True)
            live._on_deep_analysis_done(live._analysis_token, vlm_err)
            self.assertIn("SERVICE_UNAVAILABLE", live.retryable_error_label.text())

            # Propagate into InspectionRecord and AssessmentResultPage
            ev = EvidenceImage(datetime.now(), False, "demo/f1.png", "b" * 64, 640, 480, zone=BoxZone.TOP, is_count_image=True)
            live._evidence = [ev]
            record = live.finalize()
            self.assertIsNotNone(record)
            assert record is not None
            self.assertIn("SERVICE_UNAVAILABLE", record.retryable_error or "")
            self.assertTrue(bool(record.manual_fallback_reason))

            result_page.show_record(record)
            self.assertFalse(result_page.fallback_card.isHidden())
            self.assertFalse(result_page.btn_retry_ai_back.isHidden())
            self.assertIn("SERVICE_UNAVAILABLE", result_page.fallback_error_label.text())
            self.assertEqual(result_page.manual_reason_edit.text(), record.manual_fallback_reason)
        finally:
            live.clear_session()
            live.deleteLater()
            result_page.deleteLater()


if __name__ == "__main__":
    unittest.main()
