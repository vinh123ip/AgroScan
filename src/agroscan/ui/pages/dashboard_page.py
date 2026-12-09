"""Bilingual Order Progress & Review Status Dashboard (3.4.5.2)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QSizePolicy,
    QWidget,
)

from agroscan.services.i18n import language_manager, tr
from agroscan.services.mock_repository import MockRepository
from agroscan.ui.components.analytics_charts import (
    AnalyticsCard,
    DailyTrendChart,
    LotProgressChart,
    LotProgressItem,
    ResponsiveChartRow,
    ResponsiveKpiGrid,
)
from agroscan.ui.components.data_table import DataTable
from agroscan.ui.components.page_layout import PageHeader, ScrollPage, SectionCard
from agroscan.ui.formatting import final_result_text, fmt_datetime, fmt_status
from agroscan.ui.theme import theme_manager


class DashboardPage(ScrollPage):
    """Bilingual (EN/VI) operational dashboard: KPIs, Review Status breakdown,
    7-Day Trends, Sampling Progress, Order Progress table, and Recent Activity.
    """

    _RECENT_LIMIT = 8

    def __init__(self, repo: MockRepository, parent: Optional[QWidget] = None) -> None:
        super().__init__("DashboardPage", parent)
        self._repo = repo
        self._review_bar_stacked: Optional[bool] = None
        self._init_ui()
        language_manager().language_changed.connect(self.retranslate_ui)
        theme_manager().theme_changed.connect(self._apply_order_table_colors)
        self.refresh()

    def _init_ui(self) -> None:
        self.body.setSpacing(12)
        self.header = PageHeader(tr("dashboard.title"), tr("dashboard.subtitle"), is_mock=False)
        self.body.addWidget(self.header)

        self.kpi_grid = ResponsiveKpiGrid(breakpoint_px=740)
        self.body.addWidget(self.kpi_grid)

        # Compact Review Status Breakdown Bar (single sleek horizontal bar on wide screens, wraps on narrow)
        self.review_status_card = QFrame()
        self.review_status_card.setObjectName("FormCard")
        self.review_status_card.setMinimumWidth(0)
        self._review_bar_grid = QGridLayout(self.review_status_card)
        self._review_bar_grid.setContentsMargins(18, 10, 18, 10)
        self._review_bar_grid.setHorizontalSpacing(12)
        self._review_bar_grid.setVerticalSpacing(8)

        self.review_status_title = QLabel(tr("dashboard.review_status_section").upper())
        self.review_status_title.setObjectName("FormSectionTitle")
        self.review_status_title.setWordWrap(True)
        self.review_status_title.setMinimumWidth(0)

        self._pills_holder = QWidget()
        self._pills_holder.setMinimumWidth(0)
        self._pills_grid = QGridLayout(self._pills_holder)
        self._pills_grid.setContentsMargins(0, 0, 0, 0)
        self._pills_grid.setHorizontalSpacing(8)
        self._pills_grid.setVerticalSpacing(6)

        self.pill_pending = QLabel("")
        self.pill_pending.setObjectName("ReviewPill")
        self.pill_pending.setProperty("kind", "pending")
        self.pill_reinspect = QLabel("")
        self.pill_reinspect.setObjectName("ReviewPill")
        self.pill_reinspect.setProperty("kind", "reinspect")
        self.pill_passed = QLabel("")
        self.pill_passed.setObjectName("ReviewPill")
        self.pill_passed.setProperty("kind", "passed")
        self.pill_failed = QLabel("")
        self.pill_failed.setObjectName("ReviewPill")
        self.pill_failed.setProperty("kind", "failed")

        for idx, pill in enumerate((self.pill_pending, self.pill_reinspect, self.pill_passed, self.pill_failed)):
            pill.setWordWrap(False)
            pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pill.setMinimumWidth(0)
            pill.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            pill.setStyleSheet("padding: 5px 12px; font-size: 12px; border-radius: 12px;")
            self._pills_grid.addWidget(pill, 0, idx)

        self._review_bar_grid.addWidget(self.review_status_title, 0, 0, Qt.AlignmentFlag.AlignVCenter)
        self._review_bar_grid.addWidget(
            self._pills_holder, 0, 1, Qt.AlignmentFlag.AlignVCenter
        )
        self._review_bar_grid.setColumnStretch(0, 0)
        self._review_bar_grid.setColumnStretch(1, 1)
        self.body.addWidget(self.review_status_card)

        # Trends & Order Sampling Progress Charts (sleek 192px height so Order Progress table sits above the fold)
        self.trend_chart_card = AnalyticsCard(tr("dashboard.trend_chart_section"))
        self.trend_chart = DailyTrendChart(height=192)
        self.trend_chart_card.body.addWidget(self.trend_chart)

        self.progress_chart_card = AnalyticsCard(tr("dashboard.progress_chart_section"))
        self.progress_chart = LotProgressChart(max_visible=5, min_height=192, auto_height=False)
        self.progress_chart_card.body.addWidget(self.progress_chart)

        self.charts_row = ResponsiveChartRow(
            self.trend_chart_card,
            self.progress_chart_card,
            left_stretch=6,
            right_stretch=5,
            breakpoint_px=860,
        )
        self.body.addWidget(self.charts_row)

        # Order Progress Table (3.4.5.2)
        self.order_card = SectionCard(tr("dashboard.order_progress_section"))
        self.order_progress_table = DataTable(self._order_headers())
        self.order_progress_table.setAlternatingRowColors(False)
        o_header = self.order_progress_table.horizontalHeader()
        o_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        o_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        o_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for col_idx in (3, 4, 5, 6, 7, 8):
            o_header.setSectionResizeMode(col_idx, QHeaderView.ResizeMode.ResizeToContents)
        self.order_progress_table.setMinimumHeight(175)
        self.order_card.body.addWidget(self.order_progress_table)
        self.body.addWidget(self.order_card)

        # Recent Activity Table
        self.recent_card = SectionCard(tr("dashboard.recent_section"))
        self.recent_table = DataTable(self._recent_headers())
        self.recent_table.setMinimumHeight(200)
        self.recent_card.body.addWidget(self.recent_table)
        self.body.addWidget(self.recent_card)
        self.body.addStretch()

    @staticmethod
    def _order_headers() -> list[str]:
        return [
            tr("dashboard.col.order"),
            tr("dashboard.col.product"),
            tr("dashboard.col.supplier"),
            tr("dashboard.col.progress"),
            tr("dashboard.col.passed"),
            tr("dashboard.col.failed"),
            tr("dashboard.col.pending"),
            tr("dashboard.col.completion"),
            tr("dashboard.lot_decision"),
        ]

    @staticmethod
    def _recent_headers() -> list[str]:
        return [
            tr("dashboard.col.session"),
            tr("dashboard.col.box"),
            tr("dashboard.col.product"),
            tr("dashboard.col.status"),
            tr("dashboard.col.result"),
            tr("dashboard.col.started"),
        ]

    def _sync_review_bar(self, *, force: bool = False) -> None:
        vw = self.scroll.viewport().width()
        if vw <= 0:
            return
        pills = (self.pill_pending, self.pill_reinspect, self.pill_passed, self.pill_failed)
        title_w = self.review_status_title.sizeHint().width()
        pills_w = (
            sum(p.sizeHint().width() for p in pills)
            + self._pills_grid.horizontalSpacing() * (len(pills) - 1)
        )
        page_m = self.body.contentsMargins()
        bar_m = self._review_bar_grid.contentsMargins()
        needed_w = (
            page_m.left() + page_m.right()
            + bar_m.left() + bar_m.right()
            + title_w + self._review_bar_grid.horizontalSpacing() + pills_w + 16
        )
        stacked = vw < max(920, needed_w)
        if not force and stacked == self._review_bar_stacked:
            return
        self._review_bar_stacked = stacked
        self._review_bar_grid.removeWidget(self.review_status_title)
        self._review_bar_grid.removeWidget(self._pills_holder)
        for p in pills:
            self._pills_grid.removeWidget(p)
        if stacked:
            self.review_status_title.setWordWrap(True)
            for idx, p in enumerate(pills):
                p.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
                self._pills_grid.addWidget(p, idx // 2, idx % 2)
            self._pills_grid.setColumnStretch(0, 1)
            self._pills_grid.setColumnStretch(1, 1)
            self._pills_grid.setColumnStretch(2, 0)
            self._pills_grid.setColumnStretch(3, 0)
            self._review_bar_grid.addWidget(self.review_status_title, 0, 0)
            self._review_bar_grid.addWidget(self._pills_holder, 1, 0)
            self._review_bar_grid.setColumnStretch(0, 1)
            self._review_bar_grid.setColumnStretch(1, 0)
        else:
            self.review_status_title.setWordWrap(False)
            for idx, p in enumerate(pills):
                p.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
                self._pills_grid.addWidget(p, 0, idx)
                self._pills_grid.setColumnStretch(idx, 0)
            self._review_bar_grid.addWidget(self.review_status_title, 0, 0, Qt.AlignmentFlag.AlignVCenter)
            self._review_bar_grid.addWidget(
                self._pills_holder, 0, 1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self._review_bar_grid.setColumnStretch(0, 1)
            self._review_bar_grid.setColumnStretch(1, 0)

    def _sync_responsive_margins(self) -> None:
        vw = self.scroll.viewport().width()
        if vw < 860:
            self.body.setContentsMargins(18, 14, 18, 18)
            self.body.setSpacing(12)
        else:
            self.body.setContentsMargins(28, 16, 28, 22)
            self.body.setSpacing(12)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_review_bar()

    def retranslate_ui(self, _lang: str = "") -> None:
        self.header.set_text(tr("dashboard.title"), tr("dashboard.subtitle"))
        self.review_status_title.setText(tr("dashboard.review_status_section").upper())
        for card, key in (
            (self.order_card, "dashboard.order_progress_section"),
            (self.recent_card, "dashboard.recent_section"),
        ):
            title_lbl = card.findChild(QLabel, "FormSectionTitle")
            if title_lbl is not None:
                title_lbl.setText(tr(key).upper())
        self.trend_chart_card.set_title(tr("dashboard.trend_chart_section"))
        self.progress_chart_card.set_title(tr("dashboard.progress_chart_section"))
        self.order_progress_table.setHorizontalHeaderLabels(self._order_headers())
        self.recent_table.setHorizontalHeaderLabels(self._recent_headers())
        self.refresh()

    def refresh(self) -> None:
        """Recompute KPIs, Review Status breakdown, Order Progress, and Recent Activity."""
        all_recs = self._repo.records
        today = date.today()
        todays = [r for r in all_recs if r.session.started_at.date() == today]
        summaries = self._repo.sample_progress()
        pending_first = sum(s.pending - s.reinspect for s in summaries)
        passed_total = sum(s.passed for s in summaries)
        failed_total = sum(s.failed for s in summaries)
        reinspect_total = sum(s.reinspect for s in summaries)

        stats = [
            (
                tr("dashboard.kpi.today"),
                str(len(todays)),
                tr("dashboard.kpi.today_note", total=len(all_recs)),
            ),
            (
                tr("dashboard.kpi.pending"),
                str(pending_first),
                tr("dashboard.kpi.pending_note", reinspect=reinspect_total),
            ),
            (
                tr("dashboard.kpi.passed"),
                str(passed_total),
                tr("dashboard.kpi.confirmed"),
                "good",
            ),
            (
                tr("dashboard.kpi.failed"),
                str(failed_total),
                tr("dashboard.kpi.confirmed"),
                "critical",
            ),
        ]
        self.kpi_grid.set_stats(stats)

        # Review status breakdown pills
        self.pill_pending.setText(tr("dashboard.review_status.pending", n=pending_first))
        self.pill_reinspect.setText(tr("dashboard.review_status.reinspect", n=reinspect_total))
        self.pill_passed.setText(tr("dashboard.review_status.passed", n=passed_total))
        self.pill_failed.setText(tr("dashboard.review_status.failed", n=failed_total))
        self._sync_review_bar()

        # 7-day daily outcome trend & order sampling progress charts
        daily_7d = self._repo.daily_outcomes(
            start=today - timedelta(days=6),
            end=today,
        )
        self.trend_chart.set_data(daily_7d)
        self.progress_chart.set_items(
            [LotProgressItem.from_order_summary(s) for s in summaries]
        )

        # Order progress table
        unsigned_txt = "Chưa ký" if language_manager().language == "vi" else "Unsigned"
        self.order_progress_table.set_rows(
            [
                [
                    s.order.order_code,
                    s.order.product.name,
                    s.order.supplier,
                    f"{s.passed + s.failed}/{s.sample_size}" if s.sample_size else "—",
                    str(s.passed),
                    str(s.failed),
                    str(max(0, s.pending)),
                    f"{s.completion_rate:.0f}%" if s.sample_size else "—",
                    (s.order.lot_outcome or unsigned_txt)
                    + (f" ({tr('dashboard.exception')})" if s.order.override_reason else ""),
                ]
                for s in summaries
            ],
            summaries,
        )
        self._apply_order_table_colors()
        self.order_progress_table.fit_height_to_rows(min_height=175, max_height=280)

        # Recent activity table
        recent = sorted(all_recs, key=lambda r: r.session.started_at, reverse=True)[:self._RECENT_LIMIT]
        self.recent_table.set_rows(
            [
                [
                    r.session_id,
                    r.session.box_code.text,
                    r.session.product.name,
                    fmt_status(r.status.value),
                    final_result_text(r),
                    fmt_datetime(r.session.started_at),
                ]
                for r in recent
            ],
            recent,
        )
        self.recent_table.fit_height_to_rows(min_height=180, max_height=320)

    def _apply_order_table_colors(self, _theme: str = "") -> None:
        is_dark = theme_manager().is_dark
        bold_font = QFont("Inter", 10, QFont.Weight.Bold)
        green_col = QColor("#4ADE80" if is_dark else "#15803D")
        red_col = QColor("#F87171" if is_dark else "#B91C1C")
        amber_col = QColor("#FBBF24" if is_dark else "#B45309")
        for r_idx in range(self.order_progress_table.rowCount()):
            s = self.order_progress_table.payload_at(r_idx)
            it_order = self.order_progress_table.item(r_idx, 0)
            if it_order is not None:
                it_order.setFont(bold_font)
            it_pass = self.order_progress_table.item(r_idx, 4)
            if it_pass is not None and s is not None and s.passed > 0:
                it_pass.setForeground(green_col)
                it_pass.setFont(bold_font)
            it_fail = self.order_progress_table.item(r_idx, 5)
            if it_fail is not None and s is not None and s.failed > 0:
                it_fail.setForeground(red_col)
                it_fail.setFont(bold_font)
            it_pend = self.order_progress_table.item(r_idx, 6)
            if it_pend is not None and s is not None and s.pending > 0:
                it_pend.setForeground(amber_col)
                it_pend.setFont(bold_font)

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        self.refresh()
        self._sync_review_bar()
        super().showEvent(event)
