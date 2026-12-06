"""Regression tests for window resize responsiveness, vertical Inspection History, and DB v1.2 Reports/Exports."""

from __future__ import annotations

from datetime import date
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
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication, QSplitter

from agroscan.models.user_models import Role, User
from agroscan.services.app_settings import AppSettings
from agroscan.services.mock_auth import MockAuthService
from agroscan.services.mock_repository import MockRepository
from agroscan.services.pdf_report_service import (
    export_inspection_record_pdf,
    export_report_excel,
    export_summary_report_pdf,
)
from agroscan.services.postgres_repository import PostgresRepository
from agroscan.ui.components.page_layout import ScrollPage
from agroscan.ui.main_window import MainWindow
from agroscan.ui.navigation import PageKey
from agroscan.ui.theme import apply_theme


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        apply_theme(app)
    return app  # type: ignore[return-value]


class TestUiResizeHistoryAndReportsV12(unittest.TestCase):
    """Verify fixes for BoxIntake/all-page resize clipping, vertical History scroll, and DB v1.2 Reports."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _ensure_app()

    def test_all_scroll_pages_fit_viewport_without_horizontal_clipping_on_resize(self) -> None:
        repo = MockRepository()
        auth = MockAuthService()
        settings = AppSettings()
        admin = User("admin", "Admin", Role.ADMIN, True)
        win = MainWindow(admin, auth, repo, settings=settings)
        try:
            win.show()
            self.app.processEvents()

            # Load box + active session banner on BoxIntakePage (worst-case horizontal content)
            intake = win.box_intake_page
            self.assertIsNotNone(intake)
            assert intake is not None
            self.assertTrue(intake.load_code("AGS:DH00123-03/10"))
            order = repo.orders["DH00121"]
            active_sess = repo.create_session(
                intake.current_box_code, order, "inspector", "STATION-01"  # type: ignore[arg-type]
            )
            intake.set_active_session(active_sess)

            scroll_keys = (
                PageKey.DASHBOARD,
                PageKey.BOX_INTAKE,
                PageKey.INSPECTION_HISTORY,
                PageKey.REPORTS,
                PageKey.DATA_IMPORT,
                PageKey.USERS,
                PageKey.SETTINGS,
            )

            for width, height in ((1440, 900), (1100, 700), (960, 640)):
                win.resize(width, height)
                self.app.processEvents()
                # Graphics opacity effect must be cleared during resize
                self.assertIsNone(win._fade_target)

                for key in scroll_keys:
                    page = win.page(key)
                    self.assertIsInstance(page, ScrollPage, f"{key} should be a ScrollPage")
                    assert isinstance(page, ScrollPage)
                    win._show_page(key)
                    win._clear_fade_effect()
                    self.app.processEvents()
                    vw = page.scroll.viewport().width()
                    cw = page.scroll_content.width()
                    self.assertLessEqual(
                        cw,
                        vw,
                        f"{key.value} content width ({cw}px) overflowed viewport ({vw}px) at window {width}x{height}",
                    )

                for other_key in (PageKey.REVIEW_QUEUE, PageKey.CATALOG, PageKey.LIVE_INSPECTION):
                    other_page = win.page(other_key)
                    self.assertIsNotNone(other_page)
                    assert other_page is not None
                    win._show_page(other_key)
                    win._clear_fade_effect()
                    self.app.processEvents()
                    self.assertLessEqual(
                        other_page.minimumSizeHint().width(),
                        win.page_stack.width(),
                        f"{other_key.value} minimumSizeHint overflowed page_stack at {width}x{height}",
                    )
        finally:
            win.shutdown()
            win.close()
            win.deleteLater()
            self.app.processEvents()

    def test_inspection_history_is_vertical_and_supports_mouse_wheel_scrolling(self) -> None:
        repo = MockRepository()
        reviewer = User("reviewer", "Reviewer", Role.REVIEWER, True)
        win = MainWindow(reviewer, MockAuthService(), repo, settings=AppSettings())
        try:
            win.resize(1100, 680)
            win.show()
            win._show_page(PageKey.INSPECTION_HISTORY)
            win._clear_fade_effect()
            self.app.processEvents()

            hist = win.inspection_history_page
            self.assertIsNotNone(hist)
            assert hist is not None
            self.assertIsInstance(hist, ScrollPage)
            # No left-right QSplitter should exist in InspectionHistoryPage
            self.assertEqual(hist.findChildren(QSplitter), [])

            # Verify top-to-bottom vertical stacking
            self.assertLess(hist.header.y(), hist.filter_card.y())
            self.assertLess(hist.filter_card.y(), hist.sessions_card.y())
            self.assertLess(hist.sessions_card.y(), hist.detail_widget.y())

            vbar = hist.scroll.verticalScrollBar()
            self.assertGreater(vbar.maximum(), 0, "History page should be vertically scrollable")
            self.assertEqual(vbar.value(), 0)

            # Simulate mouse wheel down on viewport
            wheel = QWheelEvent(
                QPointF(200, 200),
                QPointF(200, 200),
                QPoint(0, -120),
                QPoint(0, -120),
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            )
            QApplication.sendEvent(hist.scroll.viewport(), wheel)
            self.app.processEvents()
            self.assertGreater(vbar.value(), 0, "Mouse wheel down must scroll Inspection History page")

            # DataTable at top/bottom boundary ignores wheel event so parent page scrolls
            det_tbl = hist.detail_widget.detection_table
            up_wheel = QWheelEvent(
                QPointF(20, 20),
                QPointF(20, 20),
                QPoint(0, 120),
                QPoint(0, 120),
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            )
            det_tbl.wheelEvent(up_wheel)
            self.assertFalse(up_wheel.isAccepted())
        finally:
            win.shutdown()
            win.close()
            win.deleteLater()
            self.app.processEvents()

    def test_reports_excel_and_pdf_exports_match_db_v12_tables_and_counts(self) -> None:
        # 1. Verify MockRepository v1.2 snapshot & 9-sheet Excel / PDF export
        mock_repo = MockRepository()
        snap_mock = mock_repo.report_snapshot()
        self.assertEqual(len(snap_mock.table_counts), 18)
        self.assertEqual(sum(1 for _, k, _, _ in snap_mock.table_counts if k == "BASE TABLE"), 15)
        self.assertEqual(sum(1 for _, k, _, _ in snap_mock.table_counts if k == "VIEW"), 3)

        expected_sheets = [
            "Dashboard",
            "Inspections",
            "Lots",
            "Evidence",
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            xlsx_path = export_report_excel(
                records=mock_repo.records,
                summaries=mock_repo.sample_progress(),
                output_path=tmp_dir / "mock_v12.xlsx",
                snapshot=snap_mock,
            )
            pdf_path = export_summary_report_pdf(
                records=mock_repo.records,
                summaries=mock_repo.sample_progress(),
                output_path=tmp_dir / "mock_v12.pdf",
                snapshot=snap_mock,
            )
            cert_path = export_inspection_record_pdf(
                record=mock_repo.records[0],
                output_path=tmp_dir / "cert_v12.pdf",
            )
            self.assertTrue(xlsx_path.is_file() and xlsx_path.stat().st_size > 4000)
            self.assertTrue(pdf_path.is_file() and pdf_path.stat().st_size > 2000)
            self.assertTrue(cert_path.is_file() and cert_path.stat().st_size > 2000)

            wb = openpyxl.load_workbook(str(xlsx_path), read_only=True)
            try:
                self.assertEqual(wb.sheetnames, expected_sheets)
                ws_insp = wb["Inspections"]
                insp_rows = list(ws_insp.iter_rows(values_only=True))
                self.assertEqual(insp_rows[3][0], "Inspection ID")
                self.assertEqual(len(insp_rows), 4 + len(mock_repo.records))
                ws_lots = wb["Lots"]
                lot_rows = list(ws_lots.iter_rows(values_only=True))
                self.assertEqual(lot_rows[3][0], "Order")
                self.assertEqual(len(lot_rows), 4 + len(snap_mock.lot_rows))
            finally:
                wb.close()

        # 2. Verify live PostgreSQL v1.2 read-only snapshot & exports when configured
        pg_repo = PostgresRepository(AppSettings())
        ok, _ = pg_repo.ping()
        if ok:
            snap_pg = pg_repo.report_snapshot(start=date(2026, 11, 1), end=date(2026, 12, 31))
            self.assertEqual(len(snap_pg.table_counts), 18)
            lots_by_order = {str(r["order_code"]): r for r in snap_pg.lot_rows}
            if "DEMO-V12-01" in lots_by_order:
                self.assertEqual(lots_by_order["DEMO-V12-01"]["declared_boxes"], 3)
                self.assertEqual(lots_by_order["DEMO-V12-01"]["active_slots"], 0)
                self.assertEqual(lots_by_order["DEMO-V12-01"]["plan_status"], "Unlocked")
            if "DEMO-V12-02" in lots_by_order:
                self.assertEqual(lots_by_order["DEMO-V12-02"]["declared_boxes"], 4)
                self.assertEqual(lots_by_order["DEMO-V12-02"]["active_slots"], 2)
                self.assertEqual(lots_by_order["DEMO-V12-02"]["plan_status"], "Locked (r2)")
            if "DEMO-V12-05" in lots_by_order:
                self.assertEqual(lots_by_order["DEMO-V12-05"]["active_slots"], 2)
                self.assertEqual(lots_by_order["DEMO-V12-05"]["passed_slots"], 1)
                self.assertEqual(lots_by_order["DEMO-V12-05"]["failed_slots"], 1)
                self.assertEqual(lots_by_order["DEMO-V12-05"]["unstarted_slots"], 0)
                self.assertEqual(lots_by_order["DEMO-V12-05"]["signed_outcome"], "approve")

            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                pg_recs = pg_repo.filter_records(start=date(2026, 11, 1), end=date(2026, 12, 31))
                pg_sums = pg_repo.sample_progress()
                pg_xlsx = export_report_excel(
                    records=pg_recs,
                    summaries=pg_sums,
                    output_path=tmp_dir / "pg_v12.xlsx",
                    snapshot=snap_pg,
                )
                pg_pdf = export_summary_report_pdf(
                    records=pg_recs,
                    summaries=pg_sums,
                    output_path=tmp_dir / "pg_v12.pdf",
                    snapshot=snap_pg,
                )
                self.assertTrue(pg_xlsx.is_file() and pg_xlsx.stat().st_size > 5000)
                self.assertTrue(pg_pdf.is_file() and pg_pdf.stat().st_size > 3000)
                if pg_recs:
                    pg_cert = export_inspection_record_pdf(
                        record=pg_recs[0],
                        output_path=tmp_dir / "pg_cert.pdf",
                    )
                    self.assertTrue(pg_cert.is_file() and pg_cert.stat().st_size > 2000)


if __name__ == "__main__":
    unittest.main()
