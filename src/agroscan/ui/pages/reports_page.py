"""Reports & Analytics Page — Database Design v1.2 KPIs, 15-table inventory, and PDF/Excel export."""

from __future__ import annotations

import atexit
from datetime import date, timedelta
import logging
from pathlib import Path
import threading
from typing import Optional, Union
import weakref

from PySide6.QtCore import QDate, QEvent, QEventLoop, QObject, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QWidget,
)

from agroscan.models.inspection_models import (
    DatabaseReportSnapshot,
    InspectionRecord,
    LotDecisionRecord,
    OrderSummary,
    ReviewerDecision,
)
from agroscan.models.user_models import User
from agroscan.services.app_settings import AppSettings
from agroscan.services.i18n import language_manager, tr
from agroscan.services.mock_repository import MockRepository
from agroscan.services.pdf_report_service import (
    DEFAULT_EXPORTS_DIR,
    export_report_excel,
    export_signed_lot_pdf,
    export_summary_report_pdf,
)
from agroscan.services.signing_service import compute_file_sha256
from agroscan.services.trend_summary_service import (
    TrendAggregatePayload,
    TrendSummaryResult,
    build_trend_aggregate_payload,
    generate_english_trend_summary,
)
from agroscan.ui.components.analytics_charts import (
    AnalyticsCard,
    ChartPillToggle,
    DailyTrendChart,
    LotProgressChart,
    LotProgressItem,
    QualityDistributionChart,
    ResponsiveChartRow,
    ResponsiveKpiGrid,
)
from agroscan.ui.components.data_table import DataTable
from agroscan.ui.components.page_layout import PageHeader, ScrollPage, SectionCard
from agroscan.ui.formatting import fmt_datetime


_LOG = logging.getLogger(__name__)
_ATEXIT_SHUTTING_DOWN = False
_ACTIVE_TREND_WORKERS_LOCK = threading.Lock()
_ACTIVE_TREND_WORKERS: weakref.WeakSet["_TrendSummaryWorker"] = weakref.WeakSet()


def _shutdown_active_trend_workers() -> None:
    """Ensure all background trend workers are disconnected, joined, and unparented before exit."""
    global _ATEXIT_SHUTTING_DOWN
    _ATEXIT_SHUTTING_DOWN = True
    with _ACTIVE_TREND_WORKERS_LOCK:
        workers = list(_ACTIVE_TREND_WORKERS)
    for worker in workers:
        for sig in (worker.summary_completed, worker.finished):
            try:
                sig.disconnect()
            except (RuntimeError, TypeError):
                pass
        try:
            if worker.isRunning() and QThread.currentThread() != worker:
                if not worker.wait(10000):
                    _LOG.warning("_TrendSummaryWorker did not stop within 10s during exit cleanup")
            worker.setParent(None)
        except RuntimeError:
            pass


atexit.register(_shutdown_active_trend_workers)


class _TrendSummaryWorker(QThread):
    """Background worker so optional local LLM trend generation never blocks the UI."""

    summary_completed = Signal(int, object)  # (generation, TrendSummaryResult)

    def __init__(
        self,
        generation: int,
        payload: TrendAggregatePayload,
        endpoint_url: Optional[str] = None,
        timeout_s: float = 8.0,
        settings: Optional[AppSettings] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._generation = generation
        self._payload = payload
        self._endpoint_url = endpoint_url
        self._timeout_s = timeout_s
        self._settings = settings
        with _ACTIVE_TREND_WORKERS_LOCK:
            _ACTIVE_TREND_WORKERS.add(self)

    def run(self) -> None:
        result = generate_english_trend_summary(
            self._payload,
            endpoint_url=self._endpoint_url,
            timeout_s=self._timeout_s,
            settings=self._settings,
        )
        self.summary_completed.emit(self._generation, result)


class ReportsPage(ScrollPage):
    """Database Design v1.2 KPI reports, 15-table schema counts, daily stats, and PDF/Excel export."""

    report_exported = Signal(str, str)  # (format, file_path)
    trend_summary_finished = Signal(int, object)  # (generation, TrendSummaryResult)

    def __init__(
        self,
        repo: MockRepository,
        current_user: Optional[User] = None,
        parent: Optional[QWidget] = None,
        settings: Optional[AppSettings] = None,
    ) -> None:
        super().__init__("ReportsPage", parent)
        self._repo = repo
        self._current_user = current_user
        self._settings = settings
        self._filtered_records: list[InspectionRecord] = []
        self._filtered_summaries: list[OrderSummary] = []
        self._signed_decisions: list[LotDecisionRecord] = []
        self._snapshot: Optional[DatabaseReportSnapshot] = None
        self._trend_endpoint_url: Optional[str] = None
        self._trend_generation: int = 0
        self._trend_state: str = "idle"
        self._trend_summary_text: str = ""
        self._trend_warning_text: str = ""
        self._active_trend_workers: list[_TrendSummaryWorker] = []
        self._last_filter_signature: Optional[tuple[object, ...]] = None
        self._init_ui()
        language_manager().language_changed.connect(self.retranslate_ui)
        self.refresh()

    def _exporter_name(self) -> str:
        return self._current_user.username if self._current_user is not None else "system"

    def _init_ui(self) -> None:
        self.header = PageHeader(
            tr("reports.title"),
            tr("reports.subtitle"),
            is_mock=False,
        )
        self.dataset_badge = QLabel(
            tr("reports.demo_dataset") if isinstance(self._repo, MockRepository) else tr("reports.live_dataset")
        )
        self.dataset_badge.setObjectName("NeutralBadge")
        self.header.add_action_widget(self.dataset_badge)
        self.body.addWidget(self.header)

        # Filter & Export Toolbar (clean 2-row responsive layout matching v2 design)
        self.filter_card = SectionCard(tr("reports.filter_card"))
        self._filter_top_grid = QGridLayout()
        self._filter_top_grid.setContentsMargins(0, 0, 0, 0)
        self._filter_top_grid.setHorizontalSpacing(10)
        self._filter_top_grid.setVerticalSpacing(10)

        self._filter_inputs_holder = QWidget()
        self._filter_inputs_holder.setMinimumWidth(0)
        in_row = QHBoxLayout(self._filter_inputs_holder)
        in_row.setContentsMargins(0, 0, 0, 0)
        in_row.setSpacing(10)

        self.prod_lbl = QLabel(tr("reports.product_label"))
        self.prod_lbl.setObjectName("InlineFormLabel")
        self.product_combo = QComboBox()
        self.product_combo.setObjectName("FormCombo")
        self.product_combo.setFixedHeight(38)
        self.product_combo.setMinimumWidth(60)
        self.product_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.product_combo.setMinimumContentsLength(6)
        in_row.addWidget(self.prod_lbl)
        in_row.addWidget(self.product_combo, 1)

        self.from_lbl = QLabel(tr("reports.from_label"))
        self.from_lbl.setObjectName("InlineFormLabel")
        self.start_date_edit = QDateEdit()
        self.start_date_edit.setObjectName("FormField")
        self.start_date_edit.setFixedHeight(38)
        self.start_date_edit.setCalendarPopup(True)
        self.start_date_edit.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.start_date_edit.setDisplayFormat("yyyy-MM-dd")
        self.start_date_edit.setDate(QDate.currentDate().addDays(-30))
        in_row.addWidget(self.from_lbl)
        in_row.addWidget(self.start_date_edit)

        self.to_lbl = QLabel(tr("reports.to_label"))
        self.to_lbl.setObjectName("InlineFormLabel")
        self.end_date_edit = QDateEdit()
        self.end_date_edit.setObjectName("FormField")
        self.end_date_edit.setFixedHeight(38)
        self.end_date_edit.setCalendarPopup(True)
        self.end_date_edit.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.end_date_edit.setDisplayFormat("yyyy-MM-dd")
        self.end_date_edit.setDate(QDate.currentDate())
        in_row.addWidget(self.to_lbl)
        in_row.addWidget(self.end_date_edit)

        self._filter_btns_holder = QWidget()
        self._filter_btns_holder.setMinimumWidth(0)
        btns_row = QHBoxLayout(self._filter_btns_holder)
        btns_row.setContentsMargins(0, 0, 0, 0)
        btns_row.setSpacing(8)
        btns_row.addStretch(1)

        self.btn_refresh = QPushButton(tr("reports.apply_filter"))
        self.btn_refresh.setObjectName("SecondaryButton")
        self.btn_export_excel = QPushButton(tr("reports.export_excel"))
        self.btn_export_excel.setObjectName("SecondaryButton")
        self.btn_export_pdf = QPushButton(tr("reports.export_pdf"))
        self.btn_export_pdf.setObjectName("PrimaryButton")
        for btn in (self.btn_refresh, self.btn_export_excel, self.btn_export_pdf):
            btn.setFixedHeight(38)
            btn.setMinimumWidth(0)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btns_row.addWidget(btn)

        self._filter_top_grid.addWidget(self._filter_inputs_holder, 0, 0)
        self._filter_top_grid.addWidget(self._filter_btns_holder, 0, 1)
        self._filter_top_grid.setColumnStretch(0, 1)
        self._filter_top_grid.setColumnStretch(1, 0)
        self.filter_card.body.addLayout(self._filter_top_grid)
        self._filter_stacked: Optional[bool] = None

        self.scope_label = QLabel("")
        self.scope_label.setObjectName("HintLabel")
        self.scope_label.setVisible(False)

        self._signed_grid = QGridLayout()
        self._signed_grid.setContentsMargins(0, 0, 0, 0)
        self._signed_grid.setHorizontalSpacing(10)
        self._signed_grid.setVerticalSpacing(8)

        self._signed_left_holder = QWidget()
        self._signed_left_holder.setMinimumWidth(0)
        sl_row = QHBoxLayout(self._signed_left_holder)
        sl_row.setContentsMargins(0, 0, 0, 0)
        sl_row.setSpacing(10)
        self.signed_lot_lbl = QLabel(tr("reports.signed_lot_label"))
        self.signed_lot_lbl.setObjectName("InlineFormLabel")
        self.signed_lot_combo = QComboBox()
        self.signed_lot_combo.setObjectName("FormCombo")
        self.signed_lot_combo.setFixedHeight(38)
        self.signed_lot_combo.setMinimumWidth(0)
        self.signed_lot_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.signed_lot_combo.setMinimumContentsLength(6)
        sl_row.addWidget(self.signed_lot_lbl)
        sl_row.addWidget(self.signed_lot_combo, 1)

        self._signed_right_holder = QWidget()
        self._signed_right_holder.setMinimumWidth(0)
        sr_row = QHBoxLayout(self._signed_right_holder)
        sr_row.setContentsMargins(0, 0, 0, 0)
        sr_row.setSpacing(10)
        sr_row.addStretch(1)
        self.include_trend_check = QCheckBox(tr("reports.include_trend"))
        self.include_trend_check.setChecked(True)
        self.btn_export_signed_pdf = QPushButton(tr("reports.export_signed_pdf"))
        self.btn_export_signed_pdf.setObjectName("PrimaryButton")
        self.btn_export_signed_pdf.setFixedHeight(38)
        self.btn_export_signed_pdf.setMinimumWidth(0)
        self.btn_export_signed_pdf.setCursor(Qt.CursorShape.PointingHandCursor)
        sr_row.addWidget(self.include_trend_check)
        sr_row.addWidget(self.btn_export_signed_pdf)

        self._signed_grid.addWidget(self._signed_left_holder, 0, 0)
        self._signed_grid.addWidget(self._signed_right_holder, 0, 1)
        self._signed_grid.setColumnStretch(0, 1)
        self._signed_grid.setColumnStretch(1, 0)
        self.filter_card.body.addLayout(self._signed_grid)

        self.status_label = QLabel("")
        self.status_label.setObjectName("HintLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setVisible(False)
        self.filter_card.body.addWidget(self.status_label)
        self.body.addWidget(self.filter_card)

        # KPI Cards
        self.kpi_grid = ResponsiveKpiGrid(breakpoint_px=740)
        self.body.addWidget(self.kpi_grid)

        # Visual Analytics Suite (3.5.5.2): Trends + Quality Distribution + Lot Progress
        self.range_pills = ChartPillToggle(
            [("7", "7D"), ("14", "14D"), ("30", "30D")],
            initial_key="30",
        )
        self.trend_card = AnalyticsCard(
            tr("reports.trend_chart_section"),
            header_Right=self.range_pills,
        )
        self.trend_chart = DailyTrendChart(height=232)
        self.trend_card.body.addWidget(self.trend_chart)

        self.quality_mode_pills = ChartPillToggle(
            [
                ("outcomes", tr("chart.quality.mode_outcomes")),
                ("defects", tr("chart.quality.mode_defects")),
            ],
            initial_key="outcomes",
        )
        self.quality_card = AnalyticsCard(
            tr("reports.quality_chart_section"),
            header_Right=self.quality_mode_pills,
        )
        self.quality_chart = QualityDistributionChart(height=232)
        self.quality_card.body.addWidget(self.quality_chart)

        self.analytics_top_row = ResponsiveChartRow(
            self.trend_card,
            self.quality_card,
            left_stretch=6,
            right_stretch=5,
            breakpoint_px=860,
        )
        self.body.addWidget(self.analytics_top_row)

        self.progress_card = AnalyticsCard(tr("reports.progress_chart_section"))
        self.progress_chart = LotProgressChart(
            max_visible=8,
            min_height=185,
            auto_height=True,
        )
        self.progress_card.body.addWidget(self.progress_chart)
        self.body.addWidget(self.progress_card)

        # Optional Local AI Trend Summary (English)
        self.trend_summary_card = SectionCard("Optional Local AI Trend Summary (English)")
        trend_top = QHBoxLayout()
        trend_top.setSpacing(12)

        self.trend_status_badge = QLabel("Idle")
        self.trend_status_badge.setObjectName("StatusBadge")
        self.trend_status_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.trend_meta_label = QLabel("")
        self.trend_meta_label.setObjectName("HintLabel")
        self.trend_meta_label.setWordWrap(True)

        self.btn_generate_summary = QPushButton("Generate English Summary")
        self.btn_generate_summary.setObjectName("SecondaryButton")
        self.btn_generate_summary.setFixedHeight(38)
        self.btn_generate_summary.setCursor(Qt.CursorShape.PointingHandCursor)

        trend_top.addWidget(self.trend_status_badge)
        trend_top.addWidget(self.trend_meta_label, 1)
        trend_top.addWidget(self.btn_generate_summary)
        self.trend_summary_card.body.addLayout(trend_top)

        self.trend_warning_label = QLabel("")
        self.trend_warning_label.setObjectName("WarningNote")
        self.trend_warning_label.setWordWrap(True)
        self.trend_warning_label.hide()
        self.trend_summary_card.body.addWidget(self.trend_warning_label)

        self.trend_summary_preview = QPlainTextEdit()
        self.trend_summary_preview.setObjectName("NotesField")
        self.trend_summary_preview.setReadOnly(True)
        self.trend_summary_preview.setMinimumHeight(88)
        self.trend_summary_preview.setMaximumHeight(140)
        self.trend_summary_preview.setPlaceholderText(
            "Click 'Generate English Summary' to draft an English quality trend summary "
            "for the active filter using local AI (with verified deterministic fallback)."
        )
        self.trend_summary_card.body.addWidget(self.trend_summary_preview)
        self._apply_trend_ui_state("idle")
        self.body.addWidget(self.trend_summary_card)

        # 1. Lot & Order Sampling Summaries (DB v1.2)
        self.order_card = SectionCard(tr("reports.lot_summary_section"))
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
        self.order_card.body.addWidget(self.order_table)
        self.body.addWidget(self.order_card)

        # 2. Internal schema diagnostics table (kept populated for programmatic checks, hidden from operational UI)
        self.schema_card = SectionCard(tr("reports.schema_section"))
        self.schema_table = DataTable(["#", "Schema Object", "Type", "Records", "Domain Role"])
        s_header = self.schema_table.horizontalHeader()
        s_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        s_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        s_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        s_header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        s_header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.schema_card.body.addWidget(self.schema_table)
        self.schema_card.setVisible(False)
        self.body.addWidget(self.schema_card)

        # 3. Daily Outcomes
        self.daily_card = SectionCard(tr("reports.daily_section"))
        self.daily_table = DataTable(["Date", "Passed", "Failed", "Pending / Re-inspect", "Total Attempts"])
        self.daily_card.body.addWidget(self.daily_table)
        self.body.addWidget(self.daily_card)

        # 4. Export History
        self.history_card = SectionCard(tr("reports.history_section"))
        self.export_table = DataTable(
            ["Exported At", "Format", "Exporter", "Version", "File SHA-256", "File Path", "Filter Applied"]
        )
        self.history_card.body.addWidget(self.export_table)
        self.body.addWidget(self.history_card)
        self.body.addStretch()

        self.product_combo.currentIndexChanged.connect(self._on_filter_changed)
        self.start_date_edit.dateChanged.connect(self._on_filter_changed)
        self.end_date_edit.dateChanged.connect(self._on_filter_changed)
        self.range_pills.selection_changed.connect(self._on_range_preset_selected)
        self.quality_mode_pills.selection_changed.connect(self.quality_chart.set_mode)
        self.btn_refresh.clicked.connect(self.refresh)
        self.btn_generate_summary.clicked.connect(self._on_generate_summary_clicked)
        self.btn_export_pdf.clicked.connect(self._on_export_pdf_clicked)
        self.btn_export_excel.clicked.connect(self._on_export_excel_clicked)
        self.btn_export_signed_pdf.clicked.connect(self._on_export_signed_pdf_clicked)

    def _populate_products(self) -> None:
        current = self.product_combo.currentData()
        self.product_combo.blockSignals(True)
        self.product_combo.clear()
        self.product_combo.addItem(tr("reports.all_products"), userData=None)
        for prod in self._repo.products:
            self.product_combo.addItem(f"{prod.name} ({prod.code})", userData=prod.code)
        idx = self.product_combo.findData(current)
        self.product_combo.setCurrentIndex(max(0, idx))
        self.product_combo.blockSignals(False)

    def _on_range_preset_selected(self, days_key: str) -> None:
        try:
            days = int(days_key)
        except ValueError:
            return
        end_q = self.end_date_edit.date()
        offset = 30 if days == 30 else max(0, days - 1)
        self.start_date_edit.blockSignals(True)
        self.start_date_edit.setDate(end_q.addDays(-offset))
        self.start_date_edit.blockSignals(False)
        self.refresh()

    def _sync_range_pills(self) -> None:
        start, end = self._current_date_range()
        span = (end - start).days
        if span in (6, 7):
            self.range_pills.set_active("7")
        elif span in (13, 14):
            self.range_pills.set_active("14")
        elif span in (29, 30):
            self.range_pills.set_active("30")
        else:
            self.range_pills.set_active("")

    def retranslate_ui(self, _lang: str = "") -> None:
        self.header.set_text(tr("reports.title"), tr("reports.subtitle"))
        self.dataset_badge.setText(
            tr("reports.demo_dataset") if isinstance(self._repo, MockRepository) else tr("reports.live_dataset")
        )
        self.prod_lbl.setText(tr("reports.product_label"))
        self.from_lbl.setText(tr("reports.from_label"))
        self.to_lbl.setText(tr("reports.to_label"))
        self.btn_refresh.setText(tr("reports.apply_filter"))
        self.btn_export_excel.setText(tr("reports.export_excel"))
        self.btn_export_pdf.setText(tr("reports.export_pdf"))
        self.signed_lot_lbl.setText(tr("reports.signed_lot_label"))
        self.btn_export_signed_pdf.setText(tr("reports.export_signed_pdf"))
        self.include_trend_check.setText(tr("reports.include_trend"))

        for card, key in (
            (self.filter_card, "reports.filter_card"),
            (self.order_card, "reports.lot_summary_section"),
            (self.schema_card, "reports.schema_section"),
            (self.daily_card, "reports.daily_section"),
            (self.history_card, "reports.history_section"),
        ):
            title_lbl = card.findChild(QLabel, "FormSectionTitle")
            if title_lbl is not None:
                title_lbl.setText(tr(key).upper())

        self.trend_card.set_title(tr("reports.trend_chart_section"))
        self.quality_card.set_title(tr("reports.quality_chart_section"))
        self.progress_card.set_title(tr("reports.progress_chart_section"))
        self.quality_mode_pills.set_labels(
            {
                "outcomes": tr("chart.quality.mode_outcomes"),
                "defects": tr("chart.quality.mode_defects"),
            }
        )
        self.refresh()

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

    def _populate_signed_lots(self) -> None:
        current = self.signed_lot_combo.currentData()
        self.signed_lot_combo.blockSignals(True)
        self.signed_lot_combo.clear()
        self._signed_decisions = (
            self._repo.list_lot_decisions()
            if hasattr(self._repo, "list_lot_decisions")
            else []
        )
        if not self._signed_decisions:
            self.signed_lot_combo.addItem(tr("reports.no_signed_lots"), userData=None)
        else:
            for dec in self._signed_decisions:
                status_tag = "Verified" if dec.verified else "UNVERIFIED"
                label = (
                    f"{dec.order_code} / {dec.lot_code} v{dec.version} · "
                    f"{dec.outcome.upper()} ({dec.signer}) [{status_tag}]"
                )
                self.signed_lot_combo.addItem(label, userData=dec.decision_id)
        idx = self.signed_lot_combo.findData(current)
        self.signed_lot_combo.setCurrentIndex(max(0, idx))
        self.signed_lot_combo.blockSignals(False)

    def refresh(self) -> None:
        self._populate_products()
        self._populate_signed_lots()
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
            tr(
                "reports.scope_summary",
                backend=(snap.backend_mode if snap else "Database v1.2"),
                tables=base_tables_cnt,
                views=views_cnt,
            )
        )
        self._sync_range_pills()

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
                tr("reports.kpi.lots"),
                str(total_lots),
                tr("reports.kpi.lots_sub", locked=locked_lots, signed=signed_lots),
            ),
            (
                tr("reports.kpi.slots"),
                f"{reviewed_slots}/{active_slots}" if active_slots else "0",
                tr(
                    "reports.kpi.slots_sub",
                    passed=passed_slots,
                    failed=failed_slots,
                    pending=pending_slots,
                ),
            ),
            (
                tr("reports.kpi.attempts"),
                str(total_attempts),
                tr(
                    "reports.kpi.attempts_sub",
                    reviewed=reviewed_attempts,
                    reinspect=reinspect_attempts,
                ),
            ),
            (
                tr("reports.kpi.pass_rate"),
                pass_rate_str,
                tr("reports.kpi.pass_rate_sub", passed=passed_slots, reviewed=reviewed_slots),
                "",
                "good" if reviewed_slots > 0 else "",
            ),
        ]
        self.kpi_grid.set_stats(kpis)

        # Update Trends, Quality Distribution & Lot Progress Charts (3.5.5.2)
        daily = self._repo.daily_outcomes(
            start=start,
            end=end,
            product_code=prod_code,
        )
        self.trend_chart.set_data(daily)

        if self._filtered_records:
            rec_passed = sum(
                1 for r in self._filtered_records
                if r.review is not None and r.review.decision == ReviewerDecision.PASS
            )
            rec_failed = sum(
                1 for r in self._filtered_records
                if r.review is not None and r.review.decision == ReviewerDecision.FAIL
            )
            rec_reinspect = sum(
                1 for r in self._filtered_records
                if r.review is not None and r.review.decision == ReviewerDecision.RE_INSPECT
            )
            rec_pending = sum(1 for r in self._filtered_records if r.review is None)
            self.quality_chart.set_quality_data(
                passed=rec_passed,
                failed=rec_failed,
                pending=rec_pending,
                reinspect=rec_reinspect,
                records=self._filtered_records,
            )
        else:
            reinspect_slots = (
                sum(int(r["reinspect_slots"]) for r in snap.lot_rows)
                if snap else sum(s.reinspect for s in self._filtered_summaries)
            )
            first_pending_slots = max(0, pending_slots - reinspect_slots)
            self.quality_chart.set_quality_data(
                passed=passed_slots,
                failed=failed_slots,
                pending=first_pending_slots,
                reinspect=reinspect_slots,
                records=[],
            )

        if snap is not None:
            progress_items = [LotProgressItem.from_snapshot_lot_row(r) for r in snap.lot_rows]
        else:
            progress_items = [LotProgressItem.from_order_summary(s) for s in self._filtered_summaries]
        self.progress_chart.set_items(progress_items)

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

        # 4. Export history (with exporter, version & file SHA-256)
        audit_entries = getattr(self._repo, "export_audit_entries", None)
        if audit_entries:
            self.export_table.set_rows(
                [
                    [
                        fmt_datetime(e.exported_at),
                        e.fmt,
                        e.exporter,
                        e.version,
                        (e.file_sha256[:16] + "…") if e.file_sha256 else "—",
                        e.file_path,
                        e.filter_summary,
                    ]
                    for e in audit_entries
                ]
            )
        else:
            history = getattr(self._repo, "export_history", [])
            self.export_table.set_rows(
                [
                    [fmt_datetime(ts), fmt, "system", "v1.2", "—", path, flt]
                    for ts, fmt, path, flt in history
                ]
            )
        self.export_table.fit_height_to_rows(min_height=120, max_height=240)

        # Invalidate/reset optional AI trend summary when filter or filtered scope changes.
        filter_sig = (
            prod_code or "ALL",
            start.isoformat(),
            end.isoformat(),
            tuple(
                (
                    r.session_id,
                    r.status.value,
                    r.review.decision.value if r.review is not None else "",
                )
                for r in self._filtered_records
            ),
            len(self._filtered_summaries),
        )
        filter_changed = (
            self._last_filter_signature is not None
            and filter_sig != self._last_filter_signature
        )
        self._last_filter_signature = filter_sig

        if len(self._filtered_records) == 0:
            if self._trend_state != "empty" or filter_changed:
                self._reset_trend_summary_state(empty=True)
        elif filter_changed or self._trend_state == "empty":
            self._reset_trend_summary_state(empty=False)

    def export_signed_lot_pdf_to(
        self,
        output_path: Optional[Union[Path, str]] = None,
        decision: Optional[LotDecisionRecord] = None,
    ) -> tuple[Path, str]:
        """Export an English Signed-Lot PDF for a verified signed decision and record SHA-256 audit."""
        target_dec = decision
        if target_dec is None:
            dec_id = self.signed_lot_combo.currentData()
            target_dec = next((d for d in self._signed_decisions if d.decision_id == dec_id), None)
        exporter = self._exporter_name()
        if target_dec is None:
            msg = "No signed lot decision selected; unsigned lots cannot be exported as Signed-Lot PDF."
            if hasattr(self._repo, "record_export_error"):
                self._repo.record_export_error("Signed-Lot PDF (EN)", "unsigned", msg, exporter=exporter)
            raise ValueError(msg)
        lot_ref = f"{target_dec.order_code}/{target_dec.lot_code}"
        version_tag = f"lot_v{target_dec.version}"
        try:
            out, file_sha = export_signed_lot_pdf(target_dec, output_path=output_path, exporter=exporter)
        except Exception as exc:
            if hasattr(self._repo, "record_export_error"):
                self._repo.record_export_error(
                    "Signed-Lot PDF (EN)", lot_ref, str(exc),
                    exporter=exporter, version=version_tag, lot_code=lot_ref,
                )
            raise
        if hasattr(self._repo, "record_export"):
            self._repo.record_export(
                "Signed-Lot PDF (EN)",
                str(out),
                f"{lot_ref} ({version_tag})",
                exporter=exporter,
                version=version_tag,
                file_sha256=file_sha,
                lot_code=lot_ref,
            )
        self.status_label.setText(f"✔  Exported Signed-Lot PDF to {out}  [SHA-256: {file_sha[:16]}…]")
        self.status_label.setVisible(True)
        self.refresh()
        self.report_exported.emit("SIGNED_LOT_PDF", str(out))
        return out, file_sha

    def _set_trend_badge(self, text: str, tone: str) -> None:
        self.trend_status_badge.setText(text)
        self.trend_status_badge.setProperty("tone", tone)
        self.trend_status_badge.style().unpolish(self.trend_status_badge)
        self.trend_status_badge.style().polish(self.trend_status_badge)

    def _apply_trend_ui_state(
        self,
        state: str,
        *,
        meta: str = "",
        warning: str = "",
    ) -> None:
        self._trend_state = state
        if state == "empty":
            self._set_trend_badge("Empty", "info")
            self.trend_meta_label.setText(
                meta or "No inspection sessions match the active filter."
            )
            self.trend_warning_label.hide()
            self.trend_warning_label.setText("")
            self.btn_generate_summary.setEnabled(True)
        elif state == "loading":
            self._set_trend_badge("Loading", "info")
            self.trend_meta_label.setText(
                meta or "Generating English trend summary via local AI..."
            )
            self.trend_warning_label.hide()
            self.trend_warning_label.setText("")
            self.btn_generate_summary.setEnabled(False)
        elif state == "fallback_warning":
            self._set_trend_badge("Fallback Warning", "warning")
            self.trend_meta_label.setText(
                meta or "Deterministic fallback active · Numbers verified"
            )
            self._trend_warning_text = (
                warning or "Local AI unavailable; using verified deterministic summary."
            )
            self.trend_warning_label.setText(self._trend_warning_text)
            self.trend_warning_label.show()
            self.btn_generate_summary.setEnabled(True)
        elif state == "verified":
            self._set_trend_badge("Verified AI Summary", "good")
            self.trend_meta_label.setText(
                meta or "Local AI English summary · Numbers verified"
            )
            self.trend_warning_label.hide()
            self.trend_warning_label.setText("")
            self.btn_generate_summary.setEnabled(True)
        else:
            self._trend_state = "idle"
            self._set_trend_badge("Idle", "")
            self.trend_meta_label.setText(
                meta or "Ready to generate an optional local English trend summary."
            )
            self.trend_warning_label.hide()
            self.trend_warning_label.setText("")
            self.btn_generate_summary.setEnabled(True)

    def _reset_trend_summary_state(self, *, empty: bool) -> None:
        self._trend_generation += 1
        self._trend_summary_text = ""
        self._trend_warning_text = ""
        self.trend_summary_preview.setPlainText("")
        self._apply_trend_ui_state("empty" if empty else "idle")

    @Slot()
    def _on_filter_changed(self, *_args: object) -> None:
        self.refresh()

    @Slot()
    def _on_generate_summary_clicked(self) -> None:
        self.generate_trend_summary_async()

    def set_trend_endpoint_url(self, endpoint_url: Optional[str]) -> None:
        """Configure an optional local LLM URL override for this page."""
        self._trend_endpoint_url = endpoint_url

    def set_trend_summary_text(
        self,
        text: str,
        *,
        state: str = "verified",
        warning: str = "",
    ) -> None:
        """Set trend summary text and UI state explicitly (useful for tests/automation)."""
        cleaned = (text or "").strip()
        self._trend_generation += 1
        self._trend_summary_text = cleaned
        self._trend_warning_text = warning.strip()
        self.trend_summary_preview.setPlainText(cleaned)
        if not cleaned:
            self._apply_trend_ui_state(
                "empty" if len(self._filtered_records) == 0 else "idle"
            )
        else:
            self._apply_trend_ui_state(state, warning=self._trend_warning_text)

    def trend_summary_text(self) -> str:
        """Return the active verified English trend summary text for exports."""
        return self._trend_summary_text

    def trend_summary_state(self) -> str:
        """Return current UI state: idle, empty, loading, fallback_warning, or verified."""
        return self._trend_state

    def current_trend_payload(self) -> TrendAggregatePayload:
        """Build the aggregate payload matching the page's current filter."""
        prod_code: Optional[str] = self.product_combo.currentData()
        start, end = self._current_date_range()
        return build_trend_aggregate_payload(
            self._filtered_records,
            self._filtered_summaries,
            product_code=prod_code or "ALL",
            start_date=start.isoformat(),
            end_date=end.isoformat(),
        )

    def generate_trend_summary_async(
        self,
        endpoint_url: Optional[str] = None,
        timeout_s: float = 8.0,
    ) -> int:
        """Start background English trend summary generation and return generation id."""
        self._trend_generation += 1
        generation = self._trend_generation
        payload = self.current_trend_payload()
        self._trend_summary_text = ""
        self._trend_warning_text = ""
        self.trend_summary_preview.setPlainText("")
        self._apply_trend_ui_state("loading")

        resolved_url = endpoint_url if endpoint_url is not None else self._trend_endpoint_url
        worker = _TrendSummaryWorker(
            generation=generation,
            payload=payload,
            endpoint_url=resolved_url,
            timeout_s=timeout_s,
            settings=self._settings,
            parent=None,
        )
        self._active_trend_workers.append(worker)
        worker.summary_completed.connect(self._on_trend_summary_completed)
        worker.finished.connect(self._on_trend_worker_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()
        return generation

    @Slot()
    def _on_trend_worker_finished(self) -> None:
        worker = self.sender()
        if isinstance(worker, _TrendSummaryWorker):
            if worker in self._active_trend_workers:
                self._active_trend_workers.remove(worker)

    def _on_trend_summary_completed(
        self,
        generation: int,
        result: TrendSummaryResult,
    ) -> None:
        if generation != self._trend_generation:
            return
        if result.source == "local_llm":
            self._trend_summary_text = result.text_en
            self.trend_summary_preview.setPlainText(result.text_en)
            meta = (
                f"Source: Local AI ({result.model or 'local-llm'})"
                f" · {result.latency_ms} ms · Numbers verified"
            )
            self._apply_trend_ui_state("verified", meta=meta)
        elif result.source == "deterministic_fallback":
            self._trend_summary_text = result.text_en
            self.trend_summary_preview.setPlainText(result.text_en)
            meta = f"Source: Deterministic fallback · {result.latency_ms} ms · Numbers verified"
            self._apply_trend_ui_state(
                "fallback_warning",
                meta=meta,
                warning=result.warning,
            )
        else:
            self._trend_summary_text = ""
            self.trend_summary_preview.setPlainText(result.text_en)
            self._apply_trend_ui_state(
                "empty",
                meta="No inspection sessions matched the active filter (0 network calls).",
            )
        self.trend_summary_finished.emit(generation, result)

    def wait_for_trend_summary(self, timeout_ms: int = 5000) -> bool:
        """Block via local QEventLoop until active trend generation completes or times out."""
        if self._trend_state != "loading":
            return True
        loop = QEventLoop(self)
        completed = {"done": False}

        def _on_done(_gen: int, _res: object) -> None:
            completed["done"] = True
            loop.quit()

        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        self.trend_summary_finished.connect(_on_done)
        try:
            timer.start(max(50, timeout_ms))
            if self._trend_state == "loading":
                loop.exec()
        finally:
            timer.stop()
            try:
                self.trend_summary_finished.disconnect(_on_done)
            except (RuntimeError, TypeError):
                pass
        return completed["done"] or self._trend_state != "loading"

    def shutdown(self, wait_ms: int = 5000) -> None:
        """Disconnect active worker signals and join running background QThreads."""
        self._trend_generation += 1
        app = QApplication.instance()
        for worker in list(self._active_trend_workers):
            for sig, slot in (
                (worker.summary_completed, self._on_trend_summary_completed),
                (worker.finished, self._on_trend_worker_finished),
                (worker.finished, worker.deleteLater),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
            try:
                if worker.isRunning() and QThread.currentThread() != worker:
                    worker.wait(wait_ms)
                still_running = bool(worker.isRunning())
            except RuntimeError:
                still_running = False

            if still_running:
                if (
                    not _ATEXIT_SHUTTING_DOWN
                    and app is not None
                    and not QApplication.closingDown()
                ):
                    try:
                        worker.finished.connect(worker.deleteLater)
                    except (RuntimeError, TypeError):
                        pass
                continue

            try:
                worker.setParent(None)
                if (
                    not _ATEXIT_SHUTTING_DOWN
                    and app is not None
                    and not QApplication.closingDown()
                ):
                    worker.deleteLater()
            except RuntimeError:
                pass
            if worker in self._active_trend_workers:
                self._active_trend_workers.remove(worker)
        if (
            not _ATEXIT_SHUTTING_DOWN
            and app is not None
            and not QApplication.closingDown()
        ):
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def export_pdf_to(self, output_path: Optional[Union[Path, str]] = None) -> Path:
        """Programmatic PDF export (also called by UI button)."""
        filter_desc = self._filter_description()
        exporter = self._exporter_name()
        try:
            out = export_summary_report_pdf(
                records=self._filtered_records,
                summaries=self._filtered_summaries,
                output_path=output_path,
                filter_description=filter_desc,
                snapshot=self._snapshot,
                trend_summary=self._trend_summary_text,
            )
            file_sha = compute_file_sha256(out)
        except Exception as exc:
            if hasattr(self._repo, "record_export_error"):
                self._repo.record_export_error("PDF (DB v1.2)", filter_desc, str(exc), exporter=exporter)
            raise
        if hasattr(self._repo, "record_export"):
            self._repo.record_export(
                "PDF (DB v1.2)",
                str(out),
                filter_desc,
                exporter=exporter,
                version="report_v1.2",
                file_sha256=file_sha,
            )
        self.status_label.setText(f"✔  Exported PDF report to {out}  [SHA-256: {file_sha[:16]}…]")
        self.status_label.setVisible(True)
        self.refresh()
        self.report_exported.emit("PDF", str(out))
        return out

    def export_excel_to(
        self,
        output_path: Optional[Union[Path, str]] = None,
        *,
        include_trend_summary: Optional[bool] = None,
    ) -> Path:
        """Programmatic Excel export (also called by UI button)."""
        filter_desc = self._filter_description()
        start, end = self._current_date_range()
        date_range = f"{start.isoformat()} to {end.isoformat()}"
        exporter = self._exporter_name()
        include_trend = (
            self.include_trend_check.isChecked()
            if include_trend_summary is None
            else bool(include_trend_summary)
        )
        try:
            out = export_report_excel(
                records=self._filtered_records,
                summaries=self._filtered_summaries,
                output_path=output_path,
                snapshot=self._snapshot,
                trend_summary=self._trend_summary_text,
                filter_description=filter_desc,
                date_range=date_range,
                exporter=exporter,
                report_version="excel_v1.2",
                include_trend_summary=include_trend,
            )
            file_sha = compute_file_sha256(out)
        except Exception as exc:
            if hasattr(self._repo, "record_export_error"):
                self._repo.record_export_error("Excel (.xlsx, DB v1.2)", filter_desc, str(exc), exporter=exporter)
            raise
        if hasattr(self._repo, "record_export"):
            self._repo.record_export(
                "Excel (.xlsx, DB v1.2)",
                str(out),
                filter_desc,
                exporter=exporter,
                version="excel_v1.2",
                file_sha256=file_sha,
            )
        self.status_label.setText(f"✔  Exported Excel report to {out}  [SHA-256: {file_sha[:16]}…]")
        self.status_label.setVisible(True)
        self.refresh()
        self.report_exported.emit("EXCEL", str(out))
        return out

    def _sync_filter_bar_layout(self) -> None:
        vw = self.scroll.viewport().width()
        win = self.window()
        win_w = win.width() if (win is not None and win is not self and win.width() > 0) else (vw + 248)
        stacked = (0 < vw < 980) or (0 < win_w < 1260)
        if stacked == self._filter_stacked:
            return
        self._filter_stacked = stacked
        self._filter_top_grid.removeWidget(self._filter_inputs_holder)
        self._filter_top_grid.removeWidget(self._filter_btns_holder)
        self._signed_grid.removeWidget(self._signed_left_holder)
        self._signed_grid.removeWidget(self._signed_right_holder)
        if stacked:
            self._filter_top_grid.addWidget(self._filter_inputs_holder, 0, 0)
            self._filter_top_grid.addWidget(self._filter_btns_holder, 1, 0)
            self._filter_top_grid.setColumnStretch(0, 1)
            self._filter_top_grid.setColumnStretch(1, 0)
            self._signed_grid.addWidget(self._signed_left_holder, 0, 0)
            self._signed_grid.addWidget(self._signed_right_holder, 1, 0)
            self._signed_grid.setColumnStretch(0, 1)
            self._signed_grid.setColumnStretch(1, 0)
        else:
            self._filter_top_grid.addWidget(self._filter_inputs_holder, 0, 0)
            self._filter_top_grid.addWidget(self._filter_btns_holder, 0, 1)
            self._filter_top_grid.setColumnStretch(0, 1)
            self._filter_top_grid.setColumnStretch(1, 0)
            self._signed_grid.addWidget(self._signed_left_holder, 0, 0)
            self._signed_grid.addWidget(self._signed_right_holder, 0, 1)
            self._signed_grid.setColumnStretch(0, 1)
            self._signed_grid.setColumnStretch(1, 0)

    def showEvent(self, event) -> None:  # noqa: N802
        self.refresh()
        super().showEvent(event)
        self._sync_filter_bar_layout()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_filter_bar_layout()

    def _on_export_signed_pdf_clicked(self) -> None:
        dec_id = self.signed_lot_combo.currentData()
        target_dec = next((d for d in self._signed_decisions if d.decision_id == dec_id), None)
        if target_dec is None:
            try:
                self.export_signed_lot_pdf_to(decision=None)
            except ValueError as exc:
                QMessageBox.warning(self, "Signed-Lot PDF Blocked", str(exc))
            return
        DEFAULT_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
        default_file = str(
            DEFAULT_EXPORTS_DIR / f"SignedLot_{target_dec.order_code}_{target_dec.lot_code}_v{target_dec.version}.pdf"
        )
        path, _ = QFileDialog.getSaveFileName(
            self, "Export English Signed-Lot PDF", default_file, "PDF Files (*.pdf)"
        )
        if not path:
            return
        try:
            self.export_signed_lot_pdf_to(path, decision=target_dec)
        except Exception as exc:
            QMessageBox.critical(self, "Signed-Lot PDF Export Failed", f"Could not export Signed-Lot PDF:\n{exc}")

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

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)
