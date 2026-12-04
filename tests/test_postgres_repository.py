"""Configuration and workstation integration tests for PostgreSQL v1.2."""

from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from agroscan.models.inspection_models import (
    AiRecommendation,
    BoxCode,
    BoxZone,
    DetectedUnit,
    DefectCriterion,
    DetectionResult,
    InspectionRecord,
    Product,
    QualityAssessmentResult,
    ReviewerDecision,
    ReviewRecord,
    SessionStatus,
)
from agroscan.models.user_models import Role
from agroscan.services.app_settings import ConnectionSettings
from agroscan.services.database import get_connection, parse_env_file, resolve_db_config
from agroscan.services.evidence_service import capture_and_save_evidence
from agroscan.services.pdf_report_service import export_inspection_record_pdf, export_report_excel
from agroscan.services.postgres_auth import PostgresAuthService
from agroscan.services.postgres_repository import PostgresRepository
from agroscan.main import create_repository
from agroscan.services.app_settings import AppSettings
from agroscan.ui.main_window import MainWindow
from agroscan.ui.navigation import PageKey
from agroscan.ui.pages.data_import_page import DataImportPage, write_order_template
from agroscan.ui.theme import apply_theme

_APP: QApplication | None = None


def setUpModule() -> None:  # noqa: N802
    global _APP
    _APP = QApplication.instance() or QApplication([])
    apply_theme(_APP)


class TestDatabaseConfigResolution(unittest.TestCase):
    """Verify .env parsing and ConnectionSettings precedence without network."""

    def test_parse_env_and_resolve_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "# comment\n"
                "AGROSCAN_DB_HOST=10.0.0.5\n"
                'AGROSCAN_DB_USER="pg_custom"\n'
                "AGROSCAN_DB_PASSWORD='secret'\n",
                encoding="utf-8",
            )
            parsed = parse_env_file(env_file)
            self.assertEqual(parsed["AGROSCAN_DB_HOST"], "10.0.0.5")
            self.assertEqual(parsed["AGROSCAN_DB_USER"], "pg_custom")
            self.assertEqual(parsed["AGROSCAN_DB_PASSWORD"], "secret")

            settings = ConnectionSettings(db_host="127.0.0.1", db_port=5432, db_name="agroscan", db_user="agroscan")
            old_val = os.environ.pop("AGROSCAN_DB_HOST", None)
            try:
                cfg = resolve_db_config(settings, env_path=env_file)
                self.assertEqual(cfg.host, "10.0.0.5")
                self.assertEqual(cfg.user, "pg_custom")
                self.assertEqual(cfg.password, "secret")

                os.environ["AGROSCAN_DB_HOST"] = "192.168.1.99"
                cfg_override = resolve_db_config(settings, env_path=env_file)
                self.assertEqual(cfg_override.host, "192.168.1.99")
            finally:
                os.environ.pop("AGROSCAN_DB_HOST", None)
                if old_val is not None:
                    os.environ["AGROSCAN_DB_HOST"] = old_val


class TestPostgresRepositoryLive(unittest.TestCase):
    """Exercise the seeded schema, including writes that roll back after each test."""

    def setUp(self) -> None:
        self.repo = PostgresRepository()
        ok, message = self.repo.ping()
        self.assertTrue(ok, message)

    @contextmanager
    def isolated_writes(self):
        connection = get_connection(self.repo.db_config)
        try:
            @contextmanager
            def use_transaction():
                with connection.cursor() as cur:
                    cur.execute("SAVEPOINT repository_call")
                    cur.execute("SET CONSTRAINTS ALL DEFERRED")
                try:
                    yield connection
                    with connection.cursor() as cur:
                        cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
                        cur.execute("RELEASE SAVEPOINT repository_call")
                except Exception:
                    with connection.cursor() as cur:
                        cur.execute("ROLLBACK TO SAVEPOINT repository_call")
                        cur.execute("RELEASE SAVEPOINT repository_call")
                    raise

            with patch.object(self.repo, "_connection", use_transaction):
                yield
        finally:
            connection.rollback()
            connection.close()

    def test_seeded_lots_and_scan_tokens(self) -> None:
        orders = self.repo.orders
        seeded = [orders[f"DEMO-V12-{index:02d}"] for index in range(1, 6)]
        self.assertEqual([o.product.code for o in seeded], ["APPLE", "ORANGE", "BANANA", "SHRIMP", "SQUID"])
        self.assertEqual([o.total_boxes for o in seeded], [3, 4, 3, 3, 3])
        self.assertEqual(seeded[-1].lot_outcome, "approve")
        box, order = self.repo.resolve_box("00000000-0000-4000-8000-000000120024")
        self.assertEqual(box, BoxCode("DEMO-V12-02", 4, 4))
        self.assertEqual(self.repo.resolve_box(box.text), (box, order))
        with self.assertRaises(ValueError):
            self.repo.resolve_box("AGS:DEMO-V12-02-01/3")

    def test_seeded_history_and_historical_accounts(self) -> None:
        entries = {r.session_id: r for r in self.repo.records}
        self.assertEqual(entries["INS--120311"].status, SessionStatus.IN_PROGRESS)
        self.assertEqual(len(entries["INS--120411"].evidence), 3)
        self.assertEqual(entries["INS--120511"].review.decision, ReviewerDecision.RE_INSPECT)
        auth = PostgresAuthService(self.repo)
        self.assertIsNone(auth.authenticate("demo12.admin", "!"))

    def test_account_catalog_and_order_import(self) -> None:
        with self.isolated_writes():
            admin = self.repo.save_user(
                f"test-{uuid4().hex}", "Test Admin", Role.ADMIN, password="Temporary-Pass-123",
            )
            self.assertEqual(PostgresAuthService(self.repo).authenticate(admin.username, "Temporary-Pass-123"), admin)
            code = f"TST{uuid4().hex[:10].upper()}"
            product = Product(code, "Test Kiwi", "Fruit", "fruit_defect.onnx",
                              ["fresh", "bruised"], [DefectCriterion("bruised", 0.15)])
            self.repo.save_product(product)
            self.assertEqual(self.repo.find_product(code), product)
            self.repo.delete_product(code)
            self.assertIsNone(self.repo.find_product(code))

            order_code = f"TEST-{uuid4().hex.upper()}"
            data = [{"order_code": order_code, "product_code": "APPLE", "supplier": "Test",
                     "total_boxes": 3, "expected_quantity": 15}]
            result = self.repo.import_orders(data, actor=admin.username, source_file="test.csv")
            self.assertEqual(result, (1, []))
            order = self.repo.orders[order_code]
            self.assertEqual(order.expected_quantity, 15)
            self.assertIsNotNone(order.sampled_boxes)
            self.assertEqual(len(order.sampled_boxes), 2)
            sampled_box_no = order.sampled_boxes[0]
            non_sampled_box_no = next(n for n in range(1, 4) if n not in order.sampled_boxes)
            sampled_box, sampled_order = self.repo.resolve_box(f"AGS:{order_code}-{sampled_box_no:02d}/03")
            self.assertEqual(sampled_order, order)

            maker = self.repo.save_user(
                f"insp-{uuid4().hex}", "Test Inspector", Role.INSPECTOR, password="Temporary-Pass-123",
            )
            session = self.repo.create_session(sampled_box, sampled_order, maker.username, "STATION-TEST")
            self.assertEqual(session.box_code, sampled_box)
            non_sampled_box, _ = self.repo.resolve_box(f"AGS:{order_code}-{non_sampled_box_no:02d}/03")
            with self.assertRaisesRegex(ValueError, "ERR_BOX_NOT_SAMPLED"):
                self.repo.create_session(non_sampled_box, sampled_order, maker.username, "STATION-TEST")

    def test_inspection_submission_and_independent_review(self) -> None:
        with self.isolated_writes(), tempfile.TemporaryDirectory() as tmp:
            maker = self.repo.save_user(f"test-{uuid4().hex}", "Maker", Role.INSPECTOR, password="Temporary-Pass-123")
            reviewer = self.repo.save_user(f"test-{uuid4().hex}", "Reviewer", Role.REVIEWER, password="Temporary-Pass-123")
            box, order = self.repo.resolve_box("AGS:DEMO-V12-04-02/03")
            session = self.repo.create_session(box, order, maker.username, "STATION-TEST")
            original = QImage(12, 12, QImage.Format.Format_RGB32)
            original.fill(0xFFFFFFFF)
            image = capture_and_save_evidence(original, session.session_id, storage_root=tmp)
            image.zone = BoxZone.LEFT
            image.width_px = image.height_px = 12
            image.model_file = "fruit_defect.onnx"
            image.units = [DetectedUnit(1, 1, 5, 5, "fresh", 0.9)]
            record = InspectionRecord(
                session, [image], DetectionResult(1, {"fresh": 1}, 0.9, False),
                QualityAssessmentResult(AiRecommendation.NEEDS_REVIEW, [], {}),
            )
            with self.assertRaisesRegex(ValueError, "Confirm whole-box coverage"):
                self.repo.submit_for_review(record)
            with patch("agroscan.services.postgres_repository.verify_evidence_integrity", return_value=True):
                self.repo.submit_for_review(record, coverage_confirmed=True)
                self.repo.submit_for_review(record, coverage_confirmed=True)
            self.assertEqual(record.status, SessionStatus.PENDING_REVIEW)
            reloaded = next(r for r in self.repo.pending_records() if r.session_id == record.session_id)
            self.assertEqual(reloaded.evidence[0].sha256, image.sha256)
            self.assertEqual(reloaded.evidence[0].zone, BoxZone.LEFT)
            self.assertTrue(reloaded.whole_box_confirmed)
            self.assertFalse(reloaded.coverage.is_complete)
            self.assertEqual(reloaded.detection.total_objects, 1)
            with self.assertRaises(ValueError):
                self.repo.apply_review(reloaded, ReviewRecord(ReviewerDecision.PASS, maker.username, "Test"))
            self.repo.apply_review(reloaded, ReviewRecord(ReviewerDecision.PASS, reviewer.username, "Verified"))
            reread = next(r for r in self.repo.records if r.session_id == record.session_id)
            self.assertEqual(reread.status, SessionStatus.COMPLETED)
            self.assertEqual(reread.review.reviewer, reviewer.username)

    def test_signed_history_note_permissions_and_frozen_manifest(self) -> None:
        with self.isolated_writes():
            session_id = "INS--120512"
            record, = self.repo.filter_records(text=session_id, outcome="Pass")
            versions = self.repo.box_versions(record.session.box_code)
            self.assertEqual([r.version for r in versions], [1, 2])
            self.assertTrue(record.whole_box_confirmed)
            self.assertEqual(record.session.order.lot_outcome, "approve")
            self.assertEqual(record.session.order.sampling_recommendation, "reject")
            self.assertIn(record.session_id, record.session.order.signed_attempts)
            self.assertNotIn(versions[0].session_id, record.session.order.signed_attempts)
            self.assertEqual(self.repo.filter_records(text=session_id, outcome="Fail"), [])

            def signed_payload():
                with self.repo._connection() as conn, conn.cursor() as cur:
                    cur.execute("""SELECT manifest_bytes,signature FROM agroscan.latest_lot_decisions
                                   WHERE lot_id=%s""", (record.session.order.lot_id,))
                    return tuple(bytes(field) for field in cur.fetchone())

            original = signed_payload()
            reviewer = self.repo.save_user("review-" + uuid4().hex, "Reviewer", Role.REVIEWER,
                                           password="Temporary-Pass-123")
            with self.assertRaisesRegex(ValueError, "Reviewer"):
                self.repo.add_attributed_note(session_id, "demo12.admin", "Reviewer", "Unauthorized")
            self.repo.add_attributed_note(session_id, reviewer.username, reviewer.role.value, "Follow-up")
            reloaded, = self.repo.filter_records(text=session_id)
            self.assertEqual(reloaded.attributed_notes[-1].author, reviewer.username)
            self.assertEqual(reloaded.attributed_notes[-1].text, "Follow-up")
            self.assertTrue(any(e.action == "review_note_added" for e in reloaded.audit_trail))
            self.assertEqual(reloaded.assessment, record.assessment)
            self.assertEqual(reloaded.review, record.review)
            self.assertEqual(signed_payload(), original)

    def test_dashboard_counts_current_slots_only(self) -> None:
        summaries = {row.order.order_code: row for row in self.repo.sample_progress()}
        self.assertEqual(summaries["DEMO-V12-01"].sample_size, 0)
        squid = summaries["DEMO-V12-05"]
        self.assertEqual((squid.sample_size, squid.passed, squid.failed, squid.reinspect), (2, 1, 1, 0))
        self.assertEqual(squid.completion_rate, 100)

    def test_default_workstation_loads_the_new_schema(self) -> None:
        self.assertIsInstance(create_repository(AppSettings()), PostgresRepository)
        with self.isolated_writes():
            admin = self.repo.save_user(f"test-{uuid4().hex}", "Admin", Role.ADMIN, password="Temporary-Pass-123")
            auth = PostgresAuthService(self.repo)
            window = MainWindow(admin, auth_service=auth, repo=self.repo)
            try:
                window.navigate_to(PageKey.BOX_INTAKE)
                self.assertTrue(window.box_intake_page.load_code("AGS:DEMO-V12-02-04/04"))
            finally:
                window.close()

    def test_five_seed_scenarios_and_manifest_details(self) -> None:
        with self.repo._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT o.order_code, p.name, l.declared_boxes,
                       (l.plan_snapshot->>'active_version')::int,
                       (SELECT count(*) FROM agroscan.current_selections s
                        JOIN agroscan.boxes b ON b.id = s.box_id WHERE b.lot_id = l.id),
                       d.version, d.outcome
                FROM agroscan.orders o
                JOIN agroscan.lots l ON l.order_id = o.id
                JOIN agroscan.inspection_profiles ip ON ip.id = l.profile_id
                JOIN agroscan.products p ON p.id = ip.product_id
                LEFT JOIN agroscan.latest_lot_decisions d ON d.lot_id = l.id
                WHERE o.order_code LIKE 'DEMO-V12-%'
                ORDER BY o.order_code
            """)
            summary_rows = cur.fetchall()
            self.assertEqual(
                summary_rows,
                [
                    ("DEMO-V12-01", "Apple", 3, None, 0, None, None),
                    ("DEMO-V12-02", "Orange", 4, 2, 2, None, None),
                    ("DEMO-V12-03", "Banana", 3, 1, 2, None, None),
                    ("DEMO-V12-04", "Shrimp", 3, 1, 2, None, None),
                    ("DEMO-V12-05", "Squid", 3, 1, 2, 1, "approve"),
                ],
            )
            cur.execute("""
                SELECT s.replaces_id, s.reason
                FROM agroscan.sample_selections s
                JOIN agroscan.boxes b ON b.id = s.box_id
                WHERE b.lot_id = -120002 AND s.replaces_id IS NOT NULL
            """)
            replacement = cur.fetchone()
            self.assertIsNotNone(replacement)
            self.assertEqual(replacement[0], -120211)
            self.assertIn("inaccessible", replacement[1].lower())

            cur.execute("""
                SELECT convert_from(d.manifest_bytes, 'UTF8')::jsonb
                FROM agroscan.latest_lot_decisions d
                WHERE d.lot_id = -120005
            """)
            manifest_raw = cur.fetchone()[0]
            manifest = json.loads(manifest_raw) if isinstance(manifest_raw, str) else manifest_raw
            self.assertEqual(manifest["d"], 1)
            self.assertEqual(manifest["Ac"], 0)
            self.assertEqual(manifest["Re"], 1)
            self.assertEqual(manifest["recommendation"], "reject")
            self.assertEqual(manifest["outcome"], "approve")
            self.assertTrue(manifest["override_reason"])

            cur.execute("""
                SELECT inspection_id, code, machine_affected, denominator
                FROM agroscan.box_rule_counts
                WHERE inspection_id IN (-120512, -120521)
                ORDER BY inspection_id, code
            """)
            rule_counts = cur.fetchall()
            self.assertGreaterEqual(len(rule_counts), 4)

    def test_submitted_seed_review_and_pdf_excel_export(self) -> None:
        with self.isolated_writes(), tempfile.TemporaryDirectory() as tmp:
            shrimp_seed, = self.repo.filter_records(text="INS--120411")
            self.assertEqual(len(shrimp_seed.evidence), 3)
            self.assertEqual(shrimp_seed.detection.total_objects, 4)

            maker = self.repo.save_user(
                f"insp-{uuid4().hex}", "Seed Inspector", Role.INSPECTOR, password="Temporary-Pass-123",
            )
            reviewer = self.repo.save_user(
                f"rev-{uuid4().hex}", "Seed Reviewer", Role.REVIEWER, password="Temporary-Pass-123",
            )
            box, order = self.repo.resolve_box("AGS:DEMO-V12-04-02/03")
            session = self.repo.create_session(box, order, maker.username, "STATION-SEED")
            img = QImage(16, 16, QImage.Format.Format_RGB32)
            img.fill(0xFF22AA44)
            evidence = capture_and_save_evidence(img, session.session_id, storage_root=tmp)
            evidence.zone = BoxZone.TOP
            evidence.width_px = evidence.height_px = 16
            evidence.model_file = "fruit_defect.onnx"
            evidence.units = [DetectedUnit(2, 2, 6, 6, "fresh", 0.95)]
            record = InspectionRecord(
                session, [evidence], DetectionResult(1, {"fresh": 1}, 0.95, False),
                QualityAssessmentResult(AiRecommendation.PASS, [], {}),
            )
            with patch("agroscan.services.postgres_repository.verify_evidence_integrity", return_value=True):
                self.repo.submit_for_review(record, coverage_confirmed=True)
            pending = next(r for r in self.repo.pending_records() if r.session_id == record.session_id)
            self.repo.apply_review(
                pending,
                ReviewRecord(ReviewerDecision.PASS, reviewer.username, "Verified shrimp batches against seed."),
            )
            reread, = self.repo.filter_records(text=record.session_id)
            self.assertEqual(reread.status, SessionStatus.COMPLETED)
            self.assertEqual(reread.review.decision, ReviewerDecision.PASS)

            squid_signed, = self.repo.filter_records(text="INS--120512")
            pdf_path = export_inspection_record_pdf(
                squid_signed, output_path=Path(tmp) / "squid_cert.pdf",
            )
            xlsx_path = export_report_excel(
                [reread, squid_signed],
                self.repo.sample_progress(),
                output_path=Path(tmp) / "v12_report.xlsx",
            )
            self.assertTrue(pdf_path.is_file() and pdf_path.stat().st_size > 1000)
            self.assertTrue(xlsx_path.is_file() and xlsx_path.stat().st_size > 1000)

    def test_multi_batch_excel_import_list_get_and_rollback(self) -> None:
        import openpyxl

        with self.isolated_writes(), tempfile.TemporaryDirectory() as tmp:
            admin = self.repo.save_user(
                f"imp-{uuid4().hex}", "Import Admin", Role.ADMIN, password="Temporary-Pass-123",
            )
            # Draft (unapproved) product must be rejected on import
            draft_code = f"DRF{uuid4().hex[:8].upper()}"
            self.repo.save_product(
                Product(draft_code, "Draft Mango", "agricultural", "fruit_defect.onnx",
                        ["fresh", "bruised"], [DefectCriterion("bruised", 0.10)])
            )

            order_a = f"IMP-{uuid4().hex[:8].upper()}"
            order_b = f"IMP-{uuid4().hex[:8].upper()}"
            order_c = f"IMP-{uuid4().hex[:8].upper()}"

            # 1. File with valid row + mismatched goods_category -> all-or-nothing rejection
            bad_cat_csv = Path(tmp) / "bad_category.csv"
            bad_cat_csv.write_text(
                "order_code,batch,product_code,goods_category,supplier,lot_size,expected_quantity\n"
                f"{order_a},LOT-A,APPLE,agricultural,Da Lat,3,30\n"
                f"{order_b},LOT-01,APPLE,aquatic,Da Lat,2,20\n",
                encoding="utf-8",
            )
            imported, issues = self.repo.import_order_file(bad_cat_csv, actor=admin.username)
            self.assertEqual(imported, 0)
            self.assertEqual([(i.row, i.field) for i in issues], [(3, "Goods Category")])
            self.assertEqual(self.repo.get_order(order_a), [])
            self.assertEqual(self.repo.get_order(order_b), [])

            # 2. Duplicate batch within same order, unknown product, and unapproved profile
            bad_rules_csv = Path(tmp) / "bad_rules.csv"
            bad_rules_csv.write_text(
                "order_code,batch,product_code,goods_category,supplier,lot_size,expected_quantity\n"
                f"{order_a},LOT-A,APPLE,agricultural,Da Lat,3,30\n"
                f"{order_a},LOT-A,BANANA,agricultural,Da Lat,2,20\n"
                f"{order_b},LOT-01,NO_SUCH_PROD,agricultural,Da Lat,2,20\n"
                f"{order_c},LOT-01,{draft_code},agricultural,Da Lat,2,20\n",
                encoding="utf-8",
            )
            imported, issues = self.repo.import_order_file(bad_rules_csv, actor=admin.username)
            self.assertEqual(imported, 0)
            self.assertEqual(
                {(i.row, i.field) for i in issues},
                {(3, "Batch"), (4, "Product Code"), (5, "Product Code")},
            )
            self.assertEqual(self.repo.get_order(order_a), [])

            # 3. Valid multi-batch CSV -> 1 order, 2 lots, 5 boxes, 2 audit_logs
            good_csv = Path(tmp) / "good.csv"
            good_csv.write_text(
                "order_code,batch,product_code,goods_category,supplier,lot_size,expected_quantity\n"
                f"{order_a},LOT-A,APPLE,agricultural,Da Lat,3,30\n"
                f"{order_a},LOT-B,BANANA,agricultural,Da Lat,2,20\n",
                encoding="utf-8",
            )
            imported, issues = self.repo.import_order_file(good_csv, actor=admin.username)
            self.assertEqual((imported, issues), (2, []))

            lots = self.repo.get_order(order_a)
            self.assertEqual([o.lot_code for o in lots], ["LOT-A", "LOT-B"])
            self.assertEqual([o.total_boxes for o in lots], [3, 2])
            self.assertEqual([o.expected_quantity for o in lots], [30, 20])
            self.assertEqual(len(self.repo.get_order(f"{order_a}:LOT-A")), 1)
            self.assertEqual(self.repo.get_order(order_a, lot_code="LOT-B")[0].lot_code, "LOT-B")
            self.assertIn(f"{order_a}:LOT-A", {o.order_code for o in self.repo.list_orders()})
            self.assertEqual(self.repo.resolve_box(f"AGS:{order_a}:LOT-A-01/03")[1].lot_code, "LOT-A")

            with self.repo._connection() as conn, conn.cursor() as cur:
                cur.execute("SELECT id FROM agroscan.orders WHERE order_code=%s", (order_a,))
                order_rows = cur.fetchall()
                self.assertEqual(len(order_rows), 1)
                order_id = order_rows[0][0]
                cur.execute(
                    "SELECT lot_code, declared_boxes FROM agroscan.lots WHERE order_id=%s ORDER BY lot_code",
                    (order_id,),
                )
                self.assertEqual(cur.fetchall(), [("LOT-A", 3), ("LOT-B", 2)])
                cur.execute(
                    "SELECT count(*) FROM agroscan.boxes b JOIN agroscan.lots l ON l.id=b.lot_id WHERE l.order_id=%s",
                    (order_id,),
                )
                self.assertEqual(cur.fetchone()[0], 5)
                cur.execute(
                    "SELECT count(*) FROM agroscan.audit_logs WHERE action='order_imported' AND target_key=%s",
                    (str(order_id),),
                )
                self.assertEqual(cur.fetchone()[0], 2)

            # 4. Valid Excel (.xlsx) import
            good_xlsx = Path(tmp) / "good.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["order_code", "batch", "product_code", "goods_category", "supplier", "lot_size", "expected_quantity"])
            ws.append([order_b, "LOT-X", "SHRIMP", "aquatic", "Ca Mau Seafood", 4, 100])
            wb.save(good_xlsx)
            imported_xlsx, issues_xlsx = self.repo.import_order_file(good_xlsx, actor=admin.username)
            self.assertEqual((imported_xlsx, issues_xlsx), (1, []))
            xlsx_lots = self.repo.get_order(order_b)
            self.assertEqual((xlsx_lots[0].lot_code, xlsx_lots[0].total_boxes, xlsx_lots[0].expected_quantity), ("LOT-X", 4, 100))

            # 5. Re-importing duplicate order code is rejected without creating duplicates
            dup_imported, dup_issues = self.repo.import_order_file(good_csv, actor=admin.username)
            self.assertEqual(dup_imported, 0)
            self.assertTrue(dup_issues and all(i.field == "Order Code" for i in dup_issues))

            # 6. Mid-transaction DB conflict rolls back earlier inserts in the same batch
            rollback_order = f"IMP-{uuid4().hex[:8].upper()}"
            with patch("agroscan.services.postgres_repository.order_codes", return_value=set()):
                rb_imported, rb_issues = self.repo.import_orders(
                    [
                        {
                            "order_code": rollback_order, "batch": "LOT-01", "product_code": "APPLE",
                            "goods_category": "agricultural", "supplier": "Da Lat", "lot_size": 2, "expected_quantity": 20,
                        },
                        {
                            "order_code": order_a, "batch": "LOT-C", "product_code": "APPLE",
                            "goods_category": "agricultural", "supplier": "Da Lat", "lot_size": 2, "expected_quantity": 20,
                        },
                    ],
                    actor=admin.username,
                    source_file="conflict.csv",
                )
            self.assertEqual(rb_imported, 0)
            self.assertEqual(len(rb_issues), 1)
            self.assertEqual(rb_issues[0].field, "Order Code")
            self.assertEqual(self.repo.get_order(rollback_order), [])

    def test_data_import_page_live_postgres_flow(self) -> None:
        import openpyxl

        with self.isolated_writes(), tempfile.TemporaryDirectory() as tmp:
            admin = self.repo.save_user(
                f"uiimp-{uuid4().hex}", "UI Import Admin", Role.ADMIN, password="Temporary-Pass-123",
            )
            page = DataImportPage(self.repo, actor=admin.username)
            try:
                initial_count = page.orders_table.rowCount()

                # Template saved from live PostgreSQL mode uses real DB categories ('agricultural')
                tpl_xlsx = write_order_template(Path(tmp) / "tpl.xlsx", products=self.repo.products)
                tpl_wb = openpyxl.load_workbook(tpl_xlsx, read_only=True, data_only=True)
                try:
                    tpl_rows = list(tpl_wb.active.iter_rows(values_only=True))
                finally:
                    tpl_wb.close()
                self.assertEqual(len(tpl_rows), 4)
                self.assertEqual(tpl_rows[1][3], "agricultural")

                # Invalid file locks Import button and shows row/column error
                bad_csv = Path(tmp) / "bad_ui.csv"
                bad_csv.write_text(
                    "order_code,batch,product_code,goods_category,supplier,lot_size,expected_quantity\n"
                    f"UIBAD-{uuid4().hex[:6].upper()},LOT-01,APPLE,aquatic,Da Lat,3,30\n",
                    encoding="utf-8",
                )
                issues = page.load_file(bad_csv)
                self.assertEqual([(i.row, i.field) for i in issues], [(2, "Goods Category")])
                self.assertFalse(page.btn_commit.isEnabled())
                self.assertIn("Goods Category", page.status_label.text())

                # Load valid unique multi-batch Excel and commit to PostgreSQL (rolled back by isolated_writes)
                ui_order = f"UI-{uuid4().hex[:8].upper()}"
                good_xlsx = Path(tmp) / "good_ui.xlsx"
                wb = openpyxl.Workbook()
                ws = wb.active
                ws.append(["order_code", "batch", "product_code", "goods_category", "supplier", "lot_size", "expected_quantity"])
                ws.append([ui_order, "LOT-A", "BANANA", "agricultural", "Mekong Fresh Supply", 4, 80])
                ws.append([ui_order, "LOT-B", "APPLE", "agricultural", "Mekong Fresh Supply", 2, 40])
                wb.save(good_xlsx)

                self.assertEqual(page.load_file(good_xlsx), [])
                self.assertEqual(page.selected_file_label.text(), "Selected file: good_ui.xlsx")
                self.assertIn("Valid: 2", page.preview_summary_label.text())
                self.assertTrue(page.btn_commit.isEnabled())
                self.assertEqual(page.preview_table.rowCount(), 2)
                imported, errors = page.commit_staged_orders()
                self.assertEqual((imported, errors), (2, []))
                self.assertIn("IMPORTED", page.status_badge.text())
                self.assertIn("Successfully imported 2", page.status_label.text())
                self.assertIn("CONNECTED", page.orders_status_badge.text())
                self.assertEqual(page.orders_table.rowCount(), initial_count + 2)
                self.assertEqual([o.lot_code for o in self.repo.get_order(ui_order)], ["LOT-A", "LOT-B"])
                detail_lots = page.show_order_detail(f"{ui_order}:LOT-A")
                self.assertEqual([o.lot_code for o in detail_lots], ["LOT-A", "LOT-B"])
                self.assertFalse(page.order_detail_grid.isHidden())
                page.clear_selection()
                self.assertEqual(page.selected_file_label.text(), "Selected file: None")
            finally:
                page.close()
                page.deleteLater()
                QApplication.processEvents()


if __name__ == "__main__":
    unittest.main()
