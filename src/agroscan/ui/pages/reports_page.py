"""Reports & Analytics Page — Database Design v1.2 KPIs, 15-table inventory, and PDF/Excel export."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Optional, Union

from PySide6.QtCore import QDate, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QWidget,
)

from agroscan.models.inspection_models import (
    DatabaseReportSnapshot,
    InspectionRecord,
    OrderSummary,
    ReviewerDecision,
)
from agroscan.services.mock_repository import MockRepository
from agroscan.services.pdf_report_service import (
    DEFAULT_EXPORTS_DIR,
    export_report_excel,
    export_summary_report_pdf,
)
from agroscan.ui.components.data_table import DataTable
from agroscan.ui.components.page_layout import PageHeader, ScrollPage, SectionCard
from agroscan.ui.components.stat_card_widget import StatCardWidget
from agroscan.ui.formatting import fmt_datetime


class ReportsPage(ScrollPage):
    """Database Design v1.2 KPI reports, 15-table schema counts, daily stats, and PDF/Excel export."""

    report_exported = Signal(str, str)  # (format, file_path)

    def __init__(self, repo: MockRepository, parent: Optional[QWidget] = None) -> None:
        super().__init__("ReportsPage", parent)
        self._repo = repo
        self._filtered_records: list[InspectionRecord] = []
        self._filtered_summaries: list[OrderSummary] = []
        self._snapshot: Optional[DatabaseReportSnapshot] = None
        self._init_ui()
        self.refresh()

    def _init_ui(self) -> None:
        self.body.addWidget(
            PageHeader(
                "Reports & Analytics",
                "Database Design v1.2 lot sampling progress, 15-table record inventory, daily outcomes, and PDF/Excel exports.",
                is_mock=False,
            )
        )

        # Filter & Export Toolbar (responsive 2-row layout)
        filter_card = SectionCard("Filter & Export Controls")
        row1 = QHBoxLayout()
        row1.setSpacing(10)

        prod_lbl = QLabel("Product:")
        prod_lbl.setObjectName("InlineFormLabel")
        self.product_combo = QComboBox()
        self.product_combo.setObjectName("FormCombo")
        self.product_combo.setMinimumWidth(100)
        self.product_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.product_combo.setMinimumContentsLength(8)
        row1.addWidget(prod_lbl)
        row1.addWidget(self.product_combo, 1)

        from_lbl = QLabel("From:")
        from_lbl.setObjectName("InlineFormLabel")
        self.start_date_edit = QDateEdit()
        self.start_date_edit.setObjectName("FormField")
        self.start_date_edit.setCalendarPopup(True)
        self.start_date_edit.setDisplayFormat("yyyy-MM-dd")
        self.start_date_edit.setDate(QDate.currentDate().addDays(-30))
        row1.addWidget(from_lbl)
        row1.addWidget(self.start_date_edit)

        to_lbl = QLabel("To:")
        to_lbl.setObjectName("InlineFormLabel")
        self.end_date_edit = QDateEdit()
        self.end_date_edit.setObjectName("FormField")
        self.end_date_edit.setCalendarPopup(True)
        self.end_date_edit.setDisplayFormat("yyyy-MM-dd")
        self.end_date_edit.setDate(QDate.currentDate())
        row1.addWidget(to_lbl)
        row1.addWidget(self.end_date_edit)
        filter_card.body.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(10)
        self.scope_label = QLabel("")
        self.scope_label.setObjectName("HintLabel")
        self.scope_label.setWordWrap(True)
        self.scope_label.setMinimumWidth(0)
        row2.addWidget(self.scope_label, 1)

        self.btn_refresh = QPushButton("Apply Filter")
        self.btn_refresh.setObjectName("SecondaryButton")
        self.btn_export_excel = QPushButton("📊  Export Excel (.xlsx)")
        self.btn_export_excel.setObjectName("SecondaryButton")
        self.btn_export_pdf = QPushButton("📄  Export PDF")
        self.btn_export_pdf.setObjectName("PrimaryButton")
        for btn in (self.btn_refresh, self.btn_export_excel, self.btn_export_pdf):
            btn.setFixedHeight(40)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            row2.addWidget(btn)
        filter_card.body.addLayout(row2)

        self.status_label = QLabel("")
        self.status_label.setObjectName("HintLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setVisible(False)
        filter_card.body.addWidget(self.status_label)
        self.body.addWidget(filter_card)

        # KPI Cards
        self._kpi_grid = QGridLayout()
        self._kpi_grid.setSpacing(18)
        for col in range(4):
            self._kpi_grid.setColumnStretch(col, 1)
        self.body.addLayout(self._kpi_grid)

        # 1. Lot & Order Sampling Summaries (DB v1.2)
        order_card = SectionCard("Lot & Order Sampling Summary (Database v1.2)")
        self.order_table = DataTable(
            [
                "Order Code",
                "Lot",
                "Product",
                "Boxes (N)",
                "Sample (n)",
                "Passed",
                "Failed",
                "Pending",
                "Re-inspect",
                "Draft",
                "Rem.",
                "Signed Decision",
            ]
        )
        o_header = self.order_table.horizontalHeader()
        for col_idx in (1, 3, 4, 5, 6, 7, 8, 9, 10):
            o_header.setSectionResizeMode(col_idx, QHeaderView.ResizeMode.ResizeToContents)
        order_card.body.addWidget(self.order_table)
        self.body.addWidget(order_card)

        # 2. Database Design v1.2 Schema Inventory & Live Record Counts (15 Base Tables + 3 Views)
        schema_card = SectionCard("Database Design v1.2 Schema & Record Counts (15 Tables · 3 Views)")
        self.schema_table = DataTable(["#", "Schema Object", "Type", "Records", "Domain Role"])
        s_header = self.schema_table.horizontalHeader()
        s_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        s_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        s_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        s_header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        s_header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        schema_card.body.addWidget(self.schema_table)
        self.body.addWidget(schema_card)

        # 3. Daily Outcomes
        daily_card = SectionCard("Daily Inspection Outcomes")
        self.daily_table = DataTable(["Date", "Passed", "Failed", "Pending / Re-inspect", "Total Attempts"])
        daily_card.body.addWidget(self.daily_table)
        self.body.addWidget(daily_card)

        # 4. Export History
        history_card = SectionCard("Export History")
        self.export_table = DataTable(["Exported At", "Format", "File Path", "Filter Applied"])
        history_card.body.addWidget(self.export_table)
        self.body.addWidget(history_card)
        self.body.addStretch()

        self.product_combo.currentIndexChanged.connect(lambda _: self.refresh())
        self.btn_refresh.clicked.connect(self.refresh)
        self.btn_export_pdf.clicked.connect(self._on_export_pdf_clicked)
        self.btn_export_excel.clicked.connect(self._on_export_excel_clicked)

    def _populate_products(self) -> None:
        current = self.product_combo.currentData()
        self.product_combo.blockSignals(True)
        self.product_combo.clear()
        self.product_combo.addItem("All Products", userData=None)
        for prod in self._repo.products:
            self.product_combo.addItem(f"{prod.name} ({prod.code})", userData=prod.code)
        idx = self.product_combo.findData(current)
        self.product_combo.setCurrentIndex(max(0, idx))
        self.product_combo.blockSignals(False)

    def _current_date_range(self) -> tuple[date, date]:
        q_start = self.start_date_edit.date()
        q_end = self.end_date_edit.date()
        start = date(q_start.year(), q_start.month(), q_start.day())
        end = date(q_end.year(), q_end.month(), q_end.day())
        if end < start:
            start, end = end, start
        return start, end

    def _filter_description(self) -> str:
        prod_code = self.product_combo.currentData()
        start, end = self._current_date_range()
        prod_text = prod_code if prod_code else "All Products"
        return f"{prod_text} ({start.isoformat()} to {end.isoformat()})"

    def refresh(self) -> None:
        self._populate_products()
        prod_code: Optional[str] = self.product_combo.currentData()
        start, end = self._current_date_range()

        self._filtered_records = self._repo.filter_records(
            product_code=prod_code,
            start=start,
            end=end,
        )
        if hasattr(self._repo, "sample_progress"):
            self._filtered_summaries = self._repo.sample_progress(product_code=prod_code)
        else:
            self._filtered_summaries = self._repo.order_summaries(product_code=prod_code)

        if hasattr(self._repo, "report_snapshot"):
            self._snapshot = self._repo.report_snapshot(
                product_code=prod_code, start=start, end=end
            )
        else:
            self._snapshot = None

        snap = self._snapshot
        base_tables_cnt = sum(1 for _, k, _, _ in snap.table_counts if k == "BASE TABLE") if snap else 15
        views_cnt = sum(1 for _, k, _, _ in snap.table_counts if k == "VIEW") if snap else 3
        self.scope_label.setText(
            f"{snap.backend_mode if snap else 'Database v1.2'}  ·  "
            f"{base_tables_cnt} base tables & {views_cnt} views  ·  "
            f"Excel exports 9 sheets, PDF exports 6 sections"
        )

        # KPI Cards (DB v1.2 sample-slot & lot-decision metrics)
        total_lots = len(snap.lot_rows) if snap else len(self._filtered_summaries)
        locked_lots = (
            sum(1 for r in snap.lot_rows if str(r["plan_status"]).startswith("Locked"))
            if snap else total_lots
        )
        signed_lots = (
            sum(1 for r in snap.lot_rows if r["signed_outcome"] != "—")
            if snap else sum(1 for s in self._filtered_summaries if s.order.lot_outcome)
        )
        active_slots = (
            sum(int(r["active_slots"]) for r in snap.lot_rows)
            if snap else sum(s.sample_size for s in self._filtered_summaries)
        )
        passed_slots = (
            sum(int(r["passed_slots"]) for r in snap.lot_rows)
            if snap else sum(s.passed for s in self._filtered_summaries)
        )
        failed_slots = (
            sum(int(r["failed_slots"]) for r in snap.lot_rows)
            if snap else sum(s.failed for s in self._filtered_summaries)
        )
        pending_slots = (
            sum(int(r["pending_slots"]) + int(r["reinspect_slots"]) for r in snap.lot_rows)
            if snap else sum(s.pending for s in self._filtered_summaries)
        )
        reviewed_slots = passed_slots + failed_slots

        total_attempts = len(self._filtered_records)
        reviewed_attempts = sum(
            1 for r in self._filtered_records
            if r.review is not None and r.review.decision != ReviewerDecision.RE_INSPECT
        )
        reinspect_attempts = sum(
            1 for r in self._filtered_records
            if r.review is not None and r.review.decision == ReviewerDecision.RE_INSPECT
        )
        pass_rate_str = (
            f"{(passed_slots / reviewed_slots * 100):.1f}%"
            if reviewed_slots > 0 else "—"
        )

        kpis = [
            (
                "LOTS & ORDERS",
                str(total_lots),
                f"{locked_lots} locked plans · {signed_lots} signed",
            ),
            (
                "ACTIVE SAMPLE SLOTS",
                f"{reviewed_slots}/{active_slots}" if active_slots else "0",
                f"{passed_slots} passed · {failed_slots} failed · {pending_slots} pending",
            ),
            (
                "INSPECTION ATTEMPTS",
                str(total_attempts),
                f"{reviewed_attempts} reviewed · {reinspect_attempts} re-inspect",
            ),
            (
                "SAMPLE PASS RATE",
                pass_rate_str,
                f"{base_tables_cnt} tables · {views_cnt} views synced",
            ),
        ]
        while self._kpi_grid.count():
            w = self._kpi_grid.takeAt(0).widget()
            if w:
                w.deleteLater()
        for col, (title, val, sub) in enumerate(kpis):
            self._kpi_grid.addWidget(StatCardWidget(title, val, sub), 0, col)
            self._kpi_grid.setColumnStretch(col, 1)

        # 1. Lot & Order summary table
        if snap is not None:
            order_rows = []
            for idx, r in enumerate(snap.lot_rows):
                active_s = int(r["active_slots"])
                dec_txt = str(r["signed_outcome"])
                if r.get("decision_version") and dec_txt != "—":
                    dec_txt = f"v{r['decision_version']} · {dec_txt}"
                    if r.get("override_reason"):
                        dec_txt += " (Exception)"
                order_rows.append([
                    str(r["order_code"]),
                    str(r["lot_code"]),
                    f"{r['product_name']} ({r['product_code']})",
                    str(r["declared_boxes"]),
                    str(active_s) if active_s else "— (Unlocked)",
                    str(r["passed_slots"]),
                    str(r["failed_slots"]),
                    str(r["pending_slots"]),
                    str(r["reinspect_slots"]),
                    str(r["draft_slots"]),
                    str(r["unstarted_slots"]) if active_s else "—",
                    dec_txt,
                ])
            self.order_table.set_rows(order_rows, self._filtered_summaries)
        else:
            self.order_table.set_rows(
                [
                    [
                        s.order.order_code,
                        s.order.lot_code or "LOT-01",
                        s.order.product.name,
                        str(s.order.total_boxes),
                        str(s.sample_size) if s.sample_size else "—",
                        str(s.passed),
                        str(s.failed),
                        str(max(0, s.pending - s.reinspect)),
                        str(s.reinspect),
                        str(s.in_progress),
                        str(s.remaining) if s.sample_size else "—",
                        s.order.lot_outcome or "—",
                    ]
                    for s in self._filtered_summaries
                ],
                self._filtered_summaries,
            )
        self.order_table.fit_height_to_rows(min_height=140, max_height=280)

        # 2. Schema table (15 base tables + 3 views)
        if snap is not None:
            self.schema_table.set_rows([
                [str(i), f"{snap.schema_name}.{name}", kind, str(cnt), desc]
                for i, (name, kind, cnt, desc) in enumerate(snap.table_counts, start=1)
            ])
        else:
            self.schema_table.set_rows([])
        self.schema_table.fit_height_to_rows(min_height=160, max_height=340)

        # 3. Daily outcomes table (prioritize days with activity in range, plus recent days)
        daily = self._repo.daily_outcomes(
            start=start,
            end=end,
            product_code=prod_code,
        )
        non_empty_days = [
            [day.isoformat(), str(passed), str(failed), str(pending), str(passed + failed + pending)]
            for day, passed, failed, pending in reversed(daily)
            if (passed + failed + pending) > 0
        ]
        zero_days = [
            [day.isoformat(), "0", "0", "0", "0"]
            for day, passed, failed, pending in reversed(daily)
            if (passed + failed + pending) == 0
        ]
        daily_rows = (non_empty_days + zero_days)[:8]
        self.daily_table.set_rows(daily_rows)
        self.daily_table.fit_height_to_rows(min_height=130, max_height=260)

        # 4. Export history
        history = getattr(self._repo, "export_history", [])
        self.export_table.set_rows(
            [
                [fmt_datetime(ts), fmt, path, flt]
                for ts, fmt, path, flt in history
            ]
        )
        self.export_table.fit_height_to_rows(min_height=120, max_height=240)

    def export_pdf_to(self, output_path: Optional[Union[Path, str]] = None) -> Path:
        """Programmatic PDF export (also called by UI button)."""
        filter_desc = self._filter_description()
        out = export_summary_report_pdf(
            records=self._filtered_records,
            summaries=self._filtered_summaries,
            output_path=output_path,
            filter_description=filter_desc,
            snapshot=self._snapshot,
        )
        if hasattr(self._repo, "record_export"):
            self._repo.record_export("PDF (DB v1.2)", str(out), filter_desc)
        self.status_label.setText(f"✔  Exported PDF report to {out}")
        self.status_label.setVisible(True)
        self.refresh()
        self.report_exported.emit("PDF", str(out))
        return out

    def export_excel_to(self, output_path: Optional[Union[Path, str]] = None) -> Path:
        """Programmatic Excel export (also called by UI button)."""
        filter_desc = self._filter_description()
        out = export_report_excel(
            records=self._filtered_records,
            summaries=self._filtered_summaries,
            output_path=output_path,
            snapshot=self._snapshot,
            filter_description=filter_desc,
        )
        if hasattr(self._repo, "record_export"):
            self._repo.record_export("Excel (.xlsx, DB v1.2)", str(out), filter_desc)
        self.status_label.setText(f"✔  Exported Excel report to {out}")
        self.status_label.setVisible(True)
        self.refresh()
        self.report_exported.emit("EXCEL", str(out))
        return out

    def _on_export_pdf_clicked(self) -> None:
        DEFAULT_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
        default_file = str(DEFAULT_EXPORTS_DIR / "AgroScan_Inspection_Report.pdf")
        path, _ = QFileDialog.getSaveFileName(
            self, "Export PDF Inspection Report", default_file, "PDF Files (*.pdf)"
        )
        if not path:
            return
        try:
            self.export_pdf_to(path)
        except Exception as exc:
            QMessageBox.critical(self, "PDF Export Failed", f"Could not export PDF:\n{exc}")

    def _on_export_excel_clicked(self) -> None:
        DEFAULT_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
        default_file = str(DEFAULT_EXPORTS_DIR / "AgroScan_Inspection_Report.xlsx")
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Excel Inspection Report", default_file, "Excel Workbook (*.xlsx)"
        )
        if not path:
            return
        try:
            self.export_excel_to(path)
        except Exception as exc:
            QMessageBox.critical(self, "Excel Export Failed", f"Could not export Excel:\n{exc}")

    def showEvent(self, event) -> None:  # noqa: N802
        self.refresh()
        super().showEvent(event)
