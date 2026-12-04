"""Bilingual Order Progress & Review Status Dashboard (3.4.5.2)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

from PySide6.QtWidgets import QGridLayout, QHeaderView, QLabel, QWidget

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


class DashboardPage(ScrollPage):
    """Bilingual (EN/VI) operational dashboard: KPIs, Review Status breakdown,
    Order Progress table (via ``repo.order_summaries()``), and Recent Activity.
    """

    _RECENT_LIMIT = 8

    def __init__(self, repo: MockRepository, parent: Optional[QWidget] = None) -> None:
        super().__init__("DashboardPage", parent)
        self._repo = repo
        self._init_ui()
        language_manager().language_changed.connect(self.retranslate_ui)
        self.refresh()

    def _init_ui(self) -> None:
        self.header = PageHeader(tr("dashboard.title"), tr("dashboard.subtitle"), is_mock=False)
        self.body.addWidget(self.header)

        self.kpi_grid = ResponsiveKpiGrid(breakpoint_px=740)
        self.body.addWidget(self.kpi_grid)

        # Review Status Breakdown (3.4.5.2)
        self.review_status_card = SectionCard(tr("dashboard.review_status_section"))
        pills_grid = QGridLayout()
        pills_grid.setSpacing(10)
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
            pill.setWordWrap(True)
            pill.setMinimumWidth(0)
            pills_grid.addWidget(pill, idx // 4, idx % 4)
            pills_grid.setColumnStretch(idx % 4, 1)
        self.review_status_card.body.addLayout(pills_grid)
        self.body.addWidget(self.review_status_card)

        # Trends & Order Sampling Progress Charts (3.5.5.2)
        self.trend_chart_card = AnalyticsCard(tr("dashboard.trend_chart_section"))
        self.trend_chart = DailyTrendChart(height=232)
        self.trend_chart_card.body.addWidget(self.trend_chart)

        self.progress_chart_card = AnalyticsCard(tr("dashboard.progress_chart_section"))
        self.progress_chart = LotProgressChart(max_visible=6, min_height=232, auto_height=False)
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
        o_header = self.order_progress_table.horizontalHeader()
        for col_idx in (0, 3, 4, 5, 6, 7, 8, 9):
            o_header.setSectionResizeMode(col_idx, QHeaderView.ResizeMode.ResizeToContents)
        self.order_progress_table.setMinimumHeight(180)
        self.order_card.body.addWidget(self.order_progress_table)
        self.body.addWidget(self.order_card)

        # Recent Activity Table
        self.recent_card = SectionCard(tr("dashboard.recent_section"))
        self.recent_table = DataTable(self._recent_headers())
        self.recent_table.setMinimumHeight(220)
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
            tr("dashboard.col.reinspect"),
            tr("dashboard.col.remaining"),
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

    def retranslate_ui(self, _lang: str = "") -> None:
        # Update PageHeader title & subtitle labels
        labels = self.header.findChildren(QLabel)
        if len(labels) >= 2:
            labels[0].setText(tr("dashboard.title"))
            labels[1].setText(tr("dashboard.subtitle"))
        for card, key in (
            (self.review_status_card, "dashboard.review_status_section"),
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
            ),
            (
                tr("dashboard.kpi.failed"),
                str(failed_total),
                tr("dashboard.kpi.confirmed"),
            ),
        ]
        self.kpi_grid.set_stats(stats)

        # Review status breakdown pills
        self.pill_pending.setText(tr("dashboard.review_status.pending", n=pending_first))
        self.pill_reinspect.setText(tr("dashboard.review_status.reinspect", n=reinspect_total))
        self.pill_passed.setText(tr("dashboard.review_status.passed", n=passed_total))
        self.pill_failed.setText(tr("dashboard.review_status.failed", n=failed_total))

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
        self.order_progress_table.set_rows(
            [
                [
                    s.order.order_code,
                    s.order.product.name,
                    s.order.supplier,
                    f"{s.passed + s.failed}/{s.sample_size}" if s.sample_size else "—",
                    str(s.passed),
                    str(s.failed),
                    str(max(0, s.pending - s.reinspect)),
                    str(s.reinspect),
                    str(s.remaining),
                    f"{s.completion_rate:.0f}%" if s.sample_size else "—",
                    (s.order.lot_outcome or "—") + (f" ({tr('dashboard.exception')})" if s.order.override_reason else ""),
                ]
                for s in summaries
            ],
            summaries,
        )
        self.order_progress_table.fit_height_to_rows(min_height=160, max_height=280)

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

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        self.refresh()
        super().showEvent(event)
