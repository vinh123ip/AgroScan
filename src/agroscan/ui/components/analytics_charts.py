"""Custom High-DPI PySide6 Trends, Progress & Quality Analytics Charts (3.5.5.2).

Provides responsive, zero-dependency QPainter chart widgets harmonized with the
AgroScan Light & Navy-Blue design system and bilingual EN/VI i18n service:
- ``DailyTrendChart``: Stacked daily Pass / Fail / Pending columns with a smooth
  total throughput curve, dynamic X-axis tick decimation, and hover tooltips.
- ``LotProgressChart``: Horizontal segmented AQL sample-slot (n/N) progress bars
  per Order/Lot with unlocked-plan state, signed-decision indicator, and tooltips.
- ``QualityDistributionChart``: Antialiased annular donut chart + breakdown list
  supporting both Review Outcomes and Detected Unit / Defect Class distributions.
- ``AnalyticsCard`` & ``ResponsiveChartRow``: Adaptive card & 2-column reflow
  containers that prevent horizontal clipping across 960px–1920px+ viewports.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
import math
from typing import Callable, Optional, Sequence

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from agroscan.models.inspection_models import (
    InspectionRecord,
    OrderSummary,
    ReviewerDecision,
)
from agroscan.services.i18n import tr
from agroscan.ui.components.stat_card_widget import StatCardWidget
from agroscan.ui.theme import theme_manager

# ---------------------------------------------------------------------------
# Design-System Palette (Harmonized with light_theme.qss)
# ---------------------------------------------------------------------------

COLOR_PASSED = QColor("#16A34A")      # Emerald 600
COLOR_FAILED = QColor("#DC2626")      # Red 600
COLOR_PENDING = QColor("#F59E0B")     # Amber 500
COLOR_REINSPECT = QColor("#7C3AED")   # Violet 600
COLOR_DRAFT = QColor("#3B82F6")       # Blue 500
COLOR_REMAINING = QColor("#E2E8F0")   # Slate 200
COLOR_TREND = QColor("#2563EB")       # Royal Blue 600 (Brand Accent)

COLOR_TEXT_PRIMARY = QColor("#0F172A")
COLOR_TEXT_SECONDARY = QColor("#334155")
COLOR_TEXT_MUTED = QColor("#64748B")
COLOR_GRID = QColor("#EDF2F7")
COLOR_AXIS = QColor("#CBD5E1")
COLOR_HOVER_BAND = QColor(37, 99, 235, 18)
COLOR_ROW_HOVER = QColor("#F8FAFC")
COLOR_SURFACE = QColor("#FFFFFF")


def _set_hex(target: QColor, hex_color: str) -> None:
    target.setRgb(QColor(hex_color).rgb())


def _sync_chart_palette(active_theme: str = "") -> None:
    is_dark = (active_theme or theme_manager().theme) == "dark"
    if is_dark:
        _set_hex(COLOR_REMAINING, "#334155")
        _set_hex(COLOR_TREND, "#38BDF8")
        _set_hex(COLOR_TEXT_PRIMARY, "#F8FAFC")
        _set_hex(COLOR_TEXT_SECONDARY, "#CBD5E1")
        _set_hex(COLOR_TEXT_MUTED, "#94A3B8")
        _set_hex(COLOR_GRID, "#334155")
        _set_hex(COLOR_AXIS, "#475569")
        COLOR_HOVER_BAND.setRgb(56, 189, 248, 28)
        _set_hex(COLOR_ROW_HOVER, "#273449")
        _set_hex(COLOR_SURFACE, "#1E293B")
    else:
        _set_hex(COLOR_REMAINING, "#E2E8F0")
        _set_hex(COLOR_TREND, "#2563EB")
        _set_hex(COLOR_TEXT_PRIMARY, "#0F172A")
        _set_hex(COLOR_TEXT_SECONDARY, "#334155")
        _set_hex(COLOR_TEXT_MUTED, "#64748B")
        _set_hex(COLOR_GRID, "#EDF2F7")
        _set_hex(COLOR_AXIS, "#CBD5E1")
        COLOR_HOVER_BAND.setRgb(37, 99, 235, 18)
        _set_hex(COLOR_ROW_HOVER, "#F8FAFC")
        _set_hex(COLOR_SURFACE, "#FFFFFF")


_PALETTE_HOOKED = False


def _ensure_chart_palette_hook() -> None:
    global _PALETTE_HOOKED
    if not _PALETTE_HOOKED:
        theme_manager().theme_changed.connect(_sync_chart_palette)
        _PALETTE_HOOKED = True
    _sync_chart_palette()

_CONFORMING_CLASSES = frozenset({"fresh", "clear", "good", "healthy", "normal", "grade_a"})
_CRITICAL_CLASSES = frozenset({"rotten", "moldy", "foreign_material", "decayed", "spoiled", "critical"})
_MINOR_DEFECT_CLASSES = frozenset({
    "bruised", "damaged", "visible_damage", "blemished", "scratched", "discolored", "minor",
})
_FALLBACK_SLICE_COLORS = (
    QColor("#0284C7"),
    QColor("#7C3AED"),
    QColor("#EA580C"),
    QColor("#0D9488"),
    QColor("#64748B"),
)


def _font(pixel_size: int, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    f = QFont()
    f.setFamilies(["Inter", "Segoe UI", "Arial", "sans-serif"])
    f.setPixelSize(pixel_size)
    f.setWeight(weight)
    return f


def _smooth_bezier_path(points: Sequence[QPointF]) -> QPainterPath:
    """Construct a smooth monotone-friendly cubic Bezier path through ``points``."""
    path = QPainterPath()
    if not points:
        return path
    path.moveTo(points[0])
    if len(points) == 1:
        return path
    for i in range(len(points) - 1):
        p0 = points[i]
        p1 = points[i + 1]
        mid_x = (p0.x() + p1.x()) * 0.5
        path.cubicTo(QPointF(mid_x, p0.y()), QPointF(mid_x, p1.y()), p1)
    return path


def _nice_int_scale(max_val: int) -> tuple[int, int]:
    """Compute a clean integer Y-axis ``(top_value, tick_step)`` with 3..5 intervals."""
    if max_val <= 0:
        return 4, 1
    target = max(3, math.ceil(max_val * 1.12))
    for step in (1, 2, 3, 5, 10, 15, 20, 25, 50, 100, 200, 500, 1000):
        intervals = math.ceil(target / step)
        if intervals <= 5:
            return max(step * 2, intervals * step), step
    raw_step = max(1, math.ceil(target / 5))
    return raw_step * 5, raw_step


def _translate_defect_class(raw_name: str) -> str:
    norm = raw_name.strip().lower().replace(" ", "_")
    key = f"chart.class.{norm}"
    translated = tr(key)
    if translated != key:
        return translated
    return raw_name.replace("_", " ").strip().title() or "Unknown"


def _color_for_defect_class(raw_name: str, fallback_idx: int) -> QColor:
    norm = raw_name.strip().lower().replace(" ", "_")
    if norm in _CONFORMING_CLASSES:
        return COLOR_PASSED
    if norm in _CRITICAL_CLASSES:
        return COLOR_FAILED
    if norm in _MINOR_DEFECT_CLASSES:
        return COLOR_PENDING
    if norm == "uncertain":
        return COLOR_REINSPECT
    return _FALLBACK_SLICE_COLORS[fallback_idx % len(_FALLBACK_SLICE_COLORS)]


# ---------------------------------------------------------------------------
# Reusable Segmented Pill Toggle & Responsive Containers
# ---------------------------------------------------------------------------


class ChartPillToggle(QFrame):
    """Compact segmented pill selector (e.g. ``7D | 14D | 30D`` or ``Outcomes | Defects``)."""

    selection_changed = Signal(str)

    def __init__(
        self,
        options: Sequence[tuple[str, str]],
        initial_key: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ChartPillGroup")
        self.setMinimumWidth(0)
        self._buttons: dict[str, QPushButton] = {}
        self._active_key: str = initial_key or (options[0][0] if options else "")

        row = QHBoxLayout(self)
        row.setContentsMargins(3, 2, 3, 2)
        row.setSpacing(2)

        for key, label in options:
            btn = QPushButton(label)
            btn.setObjectName("ChartPillButton")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setMinimumWidth(0)
            btn.clicked.connect(lambda _checked=False, k=key: self.set_active(k, emit_signal=True))
            row.addWidget(btn)
            self._buttons[key] = btn

        self._refresh_styles()

    @property
    def active_key(self) -> str:
        return self._active_key

    def set_labels(self, labels: dict[str, str]) -> None:
        for key, text in labels.items():
            btn = self._buttons.get(key)
            if btn is not None:
                btn.setText(text)

    def set_active(self, key: str, *, emit_signal: bool = False) -> None:
        if key not in self._buttons and key != "":
            return
        changed = key != self._active_key
        self._active_key = key
        self._refresh_styles()
        if changed and emit_signal and key:
            self.selection_changed.emit(key)

    def _refresh_styles(self) -> None:
        for key, btn in self._buttons.items():
            is_act = "true" if key == self._active_key else "false"
            if btn.property("active") != is_act:
                btn.setProperty("active", is_act)
                btn.style().unpolish(btn)
                btn.style().polish(btn)


class AnalyticsCard(QFrame):
    """Section card styled identically to ``SectionCard`` with optional header action widget."""

    def __init__(
        self,
        title: str,
        header_Right: Optional[QWidget] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("FormCard")
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(20, 14, 20, 14)
        self.body.setSpacing(8)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(10)

        self.title_label = QLabel(title.upper())
        self.title_label.setObjectName("FormSectionTitle")
        self.title_label.setWordWrap(True)
        self.title_label.setMinimumWidth(0)
        header_row.addWidget(self.title_label, 1)

        if header_Right is not None:
            header_row.addWidget(header_Right, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.body.addLayout(header_row)

    def set_title(self, title: str) -> None:
        self.title_label.setText(title.upper())


class ResponsiveChartRow(QWidget):
    """Adaptive 2-panel container: side-by-side when wide (>= 860px), stacked when narrow."""

    def __init__(
        self,
        left_widget: QWidget,
        right_widget: QWidget,
        left_stretch: int = 6,
        right_stretch: int = 5,
        breakpoint_px: int = 860,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._left = left_widget
        self._right = right_widget
        self._left_stretch = max(1, left_stretch)
        self._right_stretch = max(1, right_stretch)
        self._breakpoint = breakpoint_px
        self._is_stacked: Optional[bool] = None

        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(18)
        self._grid.setVerticalSpacing(18)
        self._apply_mode(stacked=False)

    def sizeHint(self) -> QSize:  # noqa: N802 — Qt override
        return QSize(super().sizeHint().width(), self._computed_height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 — Qt override
        return QSize(0, self._computed_height())

    def _computed_height(self) -> int:
        lh = max(self._left.sizeHint().height(), self._left.minimumSizeHint().height())
        rh = max(self._right.sizeHint().height(), self._right.minimumSizeHint().height())
        if self._is_stacked:
            return lh + rh + self._grid.verticalSpacing()
        return max(lh, rh)

    def _apply_mode(self, stacked: bool) -> None:
        if self._is_stacked is stacked:
            return
        self._is_stacked = stacked
        self._grid.removeWidget(self._left)
        self._grid.removeWidget(self._right)
        if stacked:
            self._grid.addWidget(self._left, 0, 0)
            self._grid.addWidget(self._right, 1, 0)
            self._grid.setColumnStretch(0, 1)
            self._grid.setColumnStretch(1, 0)
        else:
            self._grid.addWidget(self._left, 0, 0)
            self._grid.addWidget(self._right, 0, 1)
            self._grid.setColumnStretch(0, self._left_stretch)
            self._grid.setColumnStretch(1, self._right_stretch)
        self._grid.invalidate()
        self.updateGeometry()
        if self.parentWidget() is not None:
            self.parentWidget().updateGeometry()

    def resizeEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().resizeEvent(event)
        self._apply_mode(stacked=(self.width() < self._breakpoint))


class ResponsiveKpiGrid(QWidget):
    """Adaptive 4-KPI container: 1x4 row when wide (>= 740px), 2x2 grid when narrow."""

    def __init__(self, breakpoint_px: int = 740, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._breakpoint = breakpoint_px
        self._cards: list[StatCardWidget] = []
        self._cols: int = 4
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(18)
        self._grid.setVerticalSpacing(14)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, self._grid.minimumSize().height())

    def set_stats(self, stats: Sequence[tuple]) -> None:
        """Replace KPI cards safely without transient ghost widgets."""
        while self._grid.count():
            item = self._grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        cards: list[StatCardWidget] = []
        for entry in stats:
            title, val, note = entry[0], entry[1], entry[2]
            tone = entry[3] if len(entry) > 3 else ""
            note_tone = entry[4] if len(entry) > 4 else ""
            cards.append(StatCardWidget(title, val, note, self, tone=tone, note_tone=note_tone))
        self._cards = cards
        self._relayout(force=True)

    def _relayout(self, *, force: bool = False) -> None:
        w = self.width()
        target_cols = 2 if (0 < w < self._breakpoint) else 4
        if not force and target_cols == self._cols:
            return
        self._cols = target_cols
        for card in self._cards:
            self._grid.removeWidget(card)
        for col in range(4):
            self._grid.setColumnStretch(col, 1 if col < target_cols else 0)
        for idx, card in enumerate(self._cards):
            r, c = divmod(idx, target_cols)
            self._grid.addWidget(card, r, c)
        self._grid.invalidate()
        self.updateGeometry()
        if self.parentWidget() is not None:
            self.parentWidget().updateGeometry()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._relayout()


# ---------------------------------------------------------------------------
# 1. Daily Inspection Trends Chart (Stacked Columns + Throughput Curve)
# ---------------------------------------------------------------------------


class DailyTrendChart(QWidget):
    """Stacked Pass / Fail / Pending daily columns overlaid with a total trend line."""

    def __init__(self, height: int = 232, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("DailyTrendChart")
        self.setMinimumWidth(0)
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)

        self._data: list[tuple[date, int, int, int]] = []
        self._hover_index: int = -1
        self._plot_rect = QRectF()
        _ensure_chart_palette_hook()
        theme_manager().theme_changed.connect(lambda _t: self.update())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, self.height())

    def set_data(self, daily: Sequence[tuple[date, int, int, int]]) -> None:
        """Update daily outcome tuples ``(day, passed, failed, pending)``."""
        self._data = list(daily)
        if self._hover_index >= len(self._data):
            self._hover_index = -1
        self.update()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        event.ignore()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover_index != -1:
            self._hover_index = -1
            QToolTip.hideText()
            self.update()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position()
        idx = self._index_at(pos)
        if idx != self._hover_index:
            self._hover_index = idx
            self.update()
        if idx >= 0 and idx < len(self._data):
            day, passed, failed, pending = self._data[idx]
            total = passed + failed + pending
            reviewed = passed + failed
            rate_str = f"{(passed / reviewed * 100):.1f}%" if reviewed > 0 else "—"
            tip = (
                f"{tr('chart.tooltip.date')}: {day.isoformat()}\n"
                f"{tr('chart.legend.passed')}: {passed}\n"
                f"{tr('chart.legend.failed')}: {failed}\n"
                f"{tr('chart.legend.pending')}: {pending}\n"
                f"{tr('chart.tooltip.total')}: {total}  ({tr('chart.tooltip.pass_rate')}: {rate_str})"
            )
            QToolTip.showText(event.globalPosition().toPoint(), tip, self)
        else:
            QToolTip.hideText()
        super().mouseMoveEvent(event)

    def _index_at(self, pos: QPointF) -> int:
        n = len(self._data)
        if n == 0 or not self._plot_rect.contains(pos):
            return -1
        rel_x = pos.x() - self._plot_rect.left()
        slot_w = self._plot_rect.width() / n
        if slot_w <= 0:
            return -1
        idx = int(rel_x // slot_w)
        return idx if 0 <= idx < n else -1

    def _draw_top_bar(self, painter: QPainter, width: int, total_all: int, active_days: int) -> None:
        legend_font = _font(11, QFont.Weight.DemiBold)
        painter.setFont(legend_font)
        fm = QFontMetrics(legend_font)

        legend_items = [
            (COLOR_PASSED, tr("chart.legend.passed"), False),
            (COLOR_FAILED, tr("chart.legend.failed"), False),
            (COLOR_PENDING, tr("chart.legend.pending"), False),
            (COLOR_TREND, tr("chart.legend.total"), True),
        ]
        item_gap = 14
        dot_w = 10
        total_legend_w = sum(dot_w + 5 + fm.horizontalAdvance(lbl) for _, lbl, _ in legend_items)
        total_legend_w += item_gap * (len(legend_items) - 1)

        cur_x = float(max(4, width - total_legend_w - 4))
        legend_left = cur_x
        center_y = 11.0

        for color, label, is_line in legend_items:
            if is_line:
                painter.setPen(QPen(color, 1.8))
                painter.drawLine(QPointF(cur_x, center_y), QPointF(cur_x + dot_w + 2, center_y))
                painter.setBrush(COLOR_SURFACE)
                painter.drawEllipse(QPointF(cur_x + (dot_w + 2) / 2.0, center_y), 2.6, 2.6)
                cur_x += dot_w + 6
            else:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawRoundedRect(QRectF(cur_x, center_y - 4.0, 8.0, 8.0), 2.5, 2.5)
                cur_x += 13.0
            painter.setPen(COLOR_TEXT_SECONDARY)
            painter.drawText(QPointF(cur_x, center_y + 4.0), label)
            cur_x += fm.horizontalAdvance(label) + item_gap

        avail_summary_w = int(legend_left - 12)
        if avail_summary_w >= 110:
            summary_font = _font(11, QFont.Weight.Medium)
            painter.setFont(summary_font)
            sfm = QFontMetrics(summary_font)
            summary_txt = tr("chart.trend.summary", total=total_all, days=active_days)
            elided = sfm.elidedText(summary_txt, Qt.TextElideMode.ElideRight, avail_summary_w)
            painter.setPen(COLOR_TEXT_MUTED)
            painter.drawText(QPointF(2.0, center_y + 4.0), elided)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w = self.width()
        h = self.height()
        totals = [p + f + u for _, p, f, u in self._data]
        total_all = sum(totals)
        active_days = sum(1 for t in totals if t > 0)

        self._draw_top_bar(painter, w, total_all, active_days)

        left_pad = 32.0
        right_pad = 8.0
        top_pad = 34.0
        bottom_pad = 24.0
        plot_w = max(40.0, w - left_pad - right_pad)
        plot_h = max(40.0, h - top_pad - bottom_pad)
        plot = QRectF(left_pad, top_pad, plot_w, plot_h)
        self._plot_rect = plot

        max_day_total = max(totals, default=0)
        top_val, y_step = _nice_int_scale(max_day_total)

        axis_font = _font(11, QFont.Weight.Medium)
        painter.setFont(axis_font)
        afm = QFontMetrics(axis_font)

        # Horizontal gridlines & integer Y-axis ticks
        y_val = 0
        while y_val <= top_val:
            ratio = y_val / top_val if top_val > 0 else 0.0
            y_px = plot.bottom() - ratio * plot.height()
            painter.setPen(QPen(COLOR_AXIS if y_val == 0 else COLOR_GRID, 1.0))
            painter.drawLine(QPointF(plot.left(), y_px), QPointF(plot.right(), y_px))

            lbl = str(y_val)
            tw = afm.horizontalAdvance(lbl)
            painter.setPen(COLOR_TEXT_MUTED)
            painter.drawText(QPointF(max(0.0, plot.left() - tw - 8.0), y_px + 4.0), lbl)
            y_val += y_step

        n = len(self._data)
        if n == 0 or total_all == 0:
            # Draw calm empty-state banner centered over clean grid
            empty_txt = tr("chart.empty.trends")
            efm = QFontMetrics(axis_font)
            elided = efm.elidedText(empty_txt, Qt.TextElideMode.ElideRight, int(plot.width() - 24))
            tw = efm.horizontalAdvance(elided)
            pill_rect = QRectF(
                plot.center().x() - tw / 2.0 - 14.0,
                plot.center().y() - 14.0,
                tw + 28.0,
                28.0,
            )
            painter.setPen(QPen(COLOR_REMAINING, 1.0))
            painter.setBrush(QColor(248, 250, 252, 235))
            painter.drawRoundedRect(pill_rect, 8.0, 8.0)
            painter.setPen(COLOR_TEXT_MUTED)
            painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, elided)
            if n > 0:
                self._draw_x_ticks(painter, plot, afm)
            painter.end()
            return

        slot_w = plot.width() / n
        bar_w = max(6.0, min(28.0, slot_w * 0.56))

        # Compute 3-day trailing/centered moving average for statistical SPC trend curve
        ma_values: list[float] = []
        for idx in range(n):
            win_lo = max(0, idx - 1)
            win_hi = min(n, idx + 2)
            window = totals[win_lo:win_hi]
            ma_values.append(sum(window) / len(window))

        trend_points: list[QPointF] = [
            QPointF(
                plot.left() + (idx + 0.5) * slot_w,
                plot.bottom() - (ma_val / top_val) * plot.height(),
            )
            for idx, ma_val in enumerate(ma_values)
        ]

        # Hover vertical band
        if 0 <= self._hover_index < n:
            hcx = plot.left() + (self._hover_index + 0.5) * slot_w
            band_w = max(bar_w + 8.0, min(slot_w * 0.88, 44.0))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(COLOR_HOVER_BAND)
            painter.drawRoundedRect(
                QRectF(hcx - band_w / 2.0, plot.top(), band_w, plot.height()),
                6.0,
                6.0,
            )

        last_callout_right = -999.0

        # Stacked columns per day
        for idx, (_day, passed, failed, pending) in enumerate(self._data):
            cx = plot.left() + (idx + 0.5) * slot_w
            total = passed + failed + pending
            top_y = plot.bottom() - (total / top_val) * plot.height()

            if total <= 0:
                # Subtle baseline tick for zero-activity days
                painter.setPen(QPen(COLOR_AXIS, 1.5))
                painter.drawLine(
                    QPointF(cx - min(3.0, bar_w * 0.3), plot.bottom()),
                    QPointF(cx + min(3.0, bar_w * 0.3), plot.bottom()),
                )
                continue

            total_h = plot.bottom() - top_y
            bar_rect = QRectF(cx - bar_w / 2.0, top_y, bar_w, total_h)
            radius = min(4.5, bar_w * 0.42, total_h * 0.45)

            clip_path = QPainterPath()
            clip_path.addRoundedRect(bar_rect, radius, radius)
            painter.save()
            painter.setClipPath(clip_path)
            painter.setPen(Qt.PenStyle.NoPen)

            cur_bottom = plot.bottom()
            segments = [
                (passed, COLOR_PASSED),
                (failed, COLOR_FAILED),
                (pending, COLOR_PENDING),
            ]
            drawn_boundaries: list[float] = []
            for seg_val, seg_color in segments:
                if seg_val <= 0:
                    continue
                seg_h = (seg_val / top_val) * plot.height()
                seg_top = cur_bottom - seg_h
                painter.setBrush(seg_color)
                painter.drawRect(QRectF(bar_rect.left(), seg_top, bar_w, seg_h + 0.6))
                if cur_bottom < plot.bottom() - 0.5 and seg_h >= 2.5:
                    drawn_boundaries.append(cur_bottom)
                cur_bottom = seg_top

            # Crisp 1px white divider between stacked segments
            if drawn_boundaries:
                painter.setPen(QPen(COLOR_SURFACE, 1.0))
                for by in drawn_boundaries:
                    painter.drawLine(QPointF(bar_rect.left(), by), QPointF(bar_rect.right(), by))
            painter.restore()

            # Non-overlapping count callout above active bars
            if top_y - plot.top() >= 13.0:
                val_font = _font(10, QFont.Weight.Bold)
                painter.setFont(val_font)
                vfm = QFontMetrics(val_font)
                v_str = str(total)
                vw = vfm.horizontalAdvance(v_str)
                vx = cx - vw / 2.0
                if vx >= last_callout_right + 8.0:
                    painter.setPen(COLOR_TEXT_SECONDARY)
                    painter.drawText(QPointF(vx, top_y - 5.0), v_str)
                    last_callout_right = vx + vw

        # Smooth cubic Bezier Moving-Average (MA-3) trend curve
        if len(trend_points) >= 2:
            trend_path = _smooth_bezier_path(trend_points)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(
                QPen(
                    QColor(37, 99, 235, 195),
                    1.9,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            )
            painter.drawPath(trend_path)

        for idx, pt in enumerate(trend_points):
            is_hovered = idx == self._hover_index
            if is_hovered or (n <= 10 and totals[idx] > 0):
                r = 4.2 if is_hovered else 2.8
                painter.setPen(QPen(COLOR_TREND, 1.8))
                painter.setBrush(COLOR_SURFACE)
                painter.drawEllipse(pt, r, r)

        painter.setFont(axis_font)
        self._draw_x_ticks(painter, plot, afm)
        painter.end()

    def _draw_x_ticks(self, painter: QPainter, plot: QRectF, afm: QFontMetrics) -> None:
        n = len(self._data)
        if n == 0:
            return
        slot_w = plot.width() / n
        min_spacing = 54.0
        max_ticks = max(2, int(plot.width() // min_spacing))

        if n <= max_ticks:
            tick_indices = list(range(n))
        else:
            step = max(1, math.ceil((n - 1) / (max_ticks - 1)))
            tick_indices = list(range(0, n, step))
            if tick_indices[-1] != n - 1:
                if (n - 1) - tick_indices[-1] < step * 0.55 and len(tick_indices) > 1:
                    tick_indices[-1] = n - 1
                else:
                    tick_indices.append(n - 1)

        painter.setPen(COLOR_TEXT_MUTED)
        for idx in tick_indices:
            day = self._data[idx][0]
            lbl = f"{day.day:02d}/{day.month:02d}"
            tw = afm.horizontalAdvance(lbl)
            cx = plot.left() + (idx + 0.5) * slot_w
            lx = max(plot.left(), min(plot.right() - tw, cx - tw / 2.0))
            if idx == self._hover_index:
                painter.setPen(COLOR_TREND)
                painter.setFont(_font(11, QFont.Weight.Bold))
                painter.drawText(QPointF(lx, plot.bottom() + 17.0), lbl)
                painter.setFont(_font(11, QFont.Weight.Medium))
                painter.setPen(COLOR_TEXT_MUTED)
            else:
                painter.drawText(QPointF(lx, plot.bottom() + 17.0), lbl)


# ---------------------------------------------------------------------------
# 2. Lot & Order Sampling Progress Chart (Horizontal Segmented n / N Bars)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LotProgressItem:
    """Normalized progress model for a single Order or Shipment Lot (DB v1.2)."""

    code_label: str
    sub_label: str
    supplier: str
    declared_boxes: int
    sample_size: int
    passed: int
    failed: int
    pending: int
    reinspect: int
    draft: int
    remaining: int
    signed_outcome: str = "—"
    has_exception: bool = False

    @property
    def reviewed(self) -> int:
        return self.passed + self.failed

    @property
    def completion_pct(self) -> float:
        if self.sample_size <= 0:
            return 0.0
        return round((self.reviewed / self.sample_size) * 100.0, 1)

    @classmethod
    def from_order_summary(cls, summary: OrderSummary) -> "LotProgressItem":
        order = summary.order
        pending_first = max(0, summary.pending - summary.reinspect)
        code = order.order_code
        if order.lot_code and order.lot_code not in ("LOT-01", ""):
            code = f"{order.order_code} · {order.lot_code}"
        return cls(
            code_label=code,
            sub_label=order.product.name,
            supplier=order.supplier or "—",
            declared_boxes=order.total_boxes,
            sample_size=summary.sample_size,
            passed=summary.passed,
            failed=summary.failed,
            pending=pending_first,
            reinspect=summary.reinspect,
            draft=summary.in_progress,
            remaining=max(0, summary.remaining),
            signed_outcome=order.lot_outcome or "—",
            has_exception=bool(order.override_reason),
        )

    @classmethod
    def from_snapshot_lot_row(cls, row: dict[str, object]) -> "LotProgressItem":
        order_code = str(row.get("order_code") or "")
        lot_code = str(row.get("lot_code") or "")
        code = f"{order_code} · {lot_code}" if lot_code and lot_code != "LOT-01" else order_code
        return cls(
            code_label=code,
            sub_label=str(row.get("product_name") or row.get("product_code") or ""),
            supplier=str(row.get("supplier") or "—"),
            declared_boxes=int(row.get("declared_boxes") or 0),
            sample_size=int(row.get("active_slots") or 0),
            passed=int(row.get("passed_slots") or 0),
            failed=int(row.get("failed_slots") or 0),
            pending=int(row.get("pending_slots") or 0),
            reinspect=int(row.get("reinspect_slots") or 0),
            draft=int(row.get("draft_slots") or 0),
            remaining=int(row.get("unstarted_slots") or 0),
            signed_outcome=str(row.get("signed_outcome") or "—"),
            has_exception=bool(row.get("override_reason")),
        )


class LotProgressChart(QWidget):
    """Horizontal segmented AQL sample-slot progress bars per Order/Lot."""

    _ROW_HEIGHT = 33
    _TOP_BAR_HEIGHT = 28

    def __init__(
        self,
        max_visible: int = 6,
        min_height: int = 232,
        auto_height: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("LotProgressChart")
        self.setMinimumWidth(0)
        self._max_visible = max(1, max_visible)
        self._min_height = min_height
        self._auto_height = auto_height
        self.setFixedHeight(min_height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)

        self._all_items: list[LotProgressItem] = []
        self._visible_items: list[LotProgressItem] = []
        self._hover_row: int = -1
        self._row_rects: list[QRectF] = []
        _ensure_chart_palette_hook()
        theme_manager().theme_changed.connect(lambda _t: self.update())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, self.height())

    def set_items(self, items: Sequence[LotProgressItem]) -> None:
        """Prioritize active/in-progress orders when capping to ``max_visible`` rows."""
        self._all_items = list(items)

        def _sort_key(it: LotProgressItem) -> tuple[int, float, str]:
            has_activity = int((it.passed + it.failed + it.pending + it.reinspect + it.draft) > 0)
            is_incomplete = int(it.sample_size > 0 and it.reviewed < it.sample_size)
            # Active incomplete first, then active completed, then unstarted, then unlocked
            tier = (
                0 if (has_activity and is_incomplete)
                else 1 if has_activity
                else 2 if it.sample_size > 0
                else 3
            )
            return (tier, -it.completion_pct, it.code_label)

        ordered = sorted(self._all_items, key=_sort_key)
        self._visible_items = ordered[: self._max_visible]
        if self._hover_row >= len(self._visible_items):
            self._hover_row = -1

        if self._auto_height:
            footer_h = 20 if len(self._all_items) > len(self._visible_items) else 4
            desired = (
                self._TOP_BAR_HEIGHT
                + max(2, len(self._visible_items)) * self._ROW_HEIGHT
                + footer_h
            )
            self.setFixedHeight(max(self._min_height, min(320, desired)))
        self.update()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        event.ignore()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover_row != -1:
            self._hover_row = -1
            QToolTip.hideText()
            self.update()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position()
        hit = -1
        for idx, rect in enumerate(self._row_rects):
            if rect.contains(pos):
                hit = idx
                break
        if hit != self._hover_row:
            self._hover_row = hit
            self.update()
        if 0 <= hit < len(self._visible_items):
            it = self._visible_items[hit]
            plan_txt = (
                f"{it.sample_size} / N={it.declared_boxes}"
                if it.sample_size > 0
                else tr("chart.progress.unlocked", n=it.declared_boxes)
            )
            lines = [
                f"{it.code_label} — {it.sub_label}",
                f"{tr('chart.tooltip.supplier')}: {it.supplier}",
                f"{tr('chart.tooltip.sample_plan')}: {plan_txt}",
                f"• {tr('chart.legend.passed')}: {it.passed}   • {tr('chart.legend.failed')}: {it.failed}",
                f"• {tr('chart.legend.pending')}: {it.pending}   • {tr('chart.legend.reinspect')}: {it.reinspect}",
            ]
            if it.draft > 0:
                lines.append(f"• {tr('chart.legend.draft')}: {it.draft}")
            lines.append(
                f"• {tr('chart.legend.remaining')}: {it.remaining}   "
                f"({tr('chart.tooltip.completion')}: {it.completion_pct:.0f}%)"
            )
            if it.signed_outcome and it.signed_outcome != "—":
                dec = it.signed_outcome
                if it.has_exception:
                    dec += f" ({tr('dashboard.exception')})"
                lines.append(f"• {tr('chart.tooltip.signed_decision')}: {dec}")
            QToolTip.showText(event.globalPosition().toPoint(), "\n".join(lines), self)
        else:
            QToolTip.hideText()
        super().mouseMoveEvent(event)

    def _draw_top_bar(self, painter: QPainter, width: int) -> None:
        total_slots = sum(it.sample_size for it in self._all_items)
        done_slots = sum(it.reviewed for it in self._all_items)
        pct = round((done_slots / total_slots) * 100) if total_slots > 0 else 0

        any_reinspect = any(it.reinspect > 0 for it in self._all_items)
        any_draft = any(it.draft > 0 for it in self._all_items)

        legend_items: list[tuple[QColor, str]] = [
            (COLOR_PASSED, tr("chart.legend.passed")),
            (COLOR_FAILED, tr("chart.legend.failed")),
            (COLOR_PENDING, tr("chart.legend.pending")),
        ]
        if any_reinspect:
            legend_items.append((COLOR_REINSPECT, tr("chart.legend.reinspect")))
        if any_draft:
            legend_items.append((COLOR_DRAFT, tr("chart.legend.draft")))
        legend_items.append((COLOR_REMAINING, tr("chart.legend.remaining")))

        legend_font = _font(11, QFont.Weight.DemiBold)
        painter.setFont(legend_font)
        fm = QFontMetrics(legend_font)
        gap = 11
        total_leg_w = sum(12 + fm.horizontalAdvance(lbl) for _, lbl in legend_items) + gap * (len(legend_items) - 1)

        cur_x = float(max(4, width - total_leg_w - 4))
        legend_left = cur_x
        cy = 11.0

        for color, lbl in legend_items:
            painter.setPen(QPen(COLOR_AXIS, 0.8) if color == COLOR_REMAINING else Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(cur_x, cy - 4.0, 8.0, 8.0), 2.5, 2.5)
            cur_x += 12.0
            painter.setPen(COLOR_TEXT_SECONDARY)
            painter.drawText(QPointF(cur_x, cy + 4.0), lbl)
            cur_x += fm.horizontalAdvance(lbl) + gap

        avail_w = int(legend_left - 12)
        if avail_w >= 110 and total_slots > 0:
            s_font = _font(11, QFont.Weight.Medium)
            painter.setFont(s_font)
            sfm = QFontMetrics(s_font)
            summary_txt = tr("chart.progress.summary", done=done_slots, total=total_slots, pct=pct)
            elided = sfm.elidedText(summary_txt, Qt.TextElideMode.ElideRight, avail_w)
            painter.setPen(COLOR_TEXT_MUTED)
            painter.drawText(QPointF(2.0, cy + 4.0), elided)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w = self.width()
        h = self.height()
        self._draw_top_bar(painter, w)
        self._row_rects.clear()

        if not self._visible_items:
            empty_font = _font(11, QFont.Weight.Medium)
            painter.setFont(empty_font)
            painter.setPen(COLOR_TEXT_MUTED)
            painter.drawText(
                QRectF(0, self._TOP_BAR_HEIGHT, w, h - self._TOP_BAR_HEIGHT),
                Qt.AlignmentFlag.AlignCenter,
                tr("chart.empty.progress"),
            )
            painter.end()
            return

        has_overflow = len(self._all_items) > len(self._visible_items)
        footer_h = 18.0 if has_overflow else 0.0
        body_top = float(self._TOP_BAR_HEIGHT + 2)
        avail_body_h = max(40.0, h - body_top - footer_h)
        n_vis = len(self._visible_items)
        row_h = min(36.0, max(26.0, avail_body_h / n_vis))

        any_subsampled = any(
            it.sample_size > 0 and it.declared_boxes != it.sample_size
            for it in self._visible_items
        )
        label_w = max(112.0, min(200.0, w * 0.31))
        metric_w = 128.0 if any_subsampled else 96.0
        if w < 440:
            label_w = max(92.0, w * 0.28)
            metric_w = 96.0 if any_subsampled else 78.0

        code_font = _font(12, QFont.Weight.Bold)
        sub_font = _font(11, QFont.Weight.Medium)
        metric_font = _font(11, QFont.Weight.DemiBold)
        cfm = QFontMetrics(code_font)
        sfm = QFontMetrics(sub_font)
        mfm = QFontMetrics(metric_font)

        for idx, it in enumerate(self._visible_items):
            ry = body_top + idx * row_h
            r_rect = QRectF(0.0, ry, float(w), row_h)
            self._row_rects.append(r_rect)

            if idx == self._hover_row:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(COLOR_ROW_HOVER)
                painter.drawRoundedRect(r_rect.adjusted(0, 1, 0, -1), 6.0, 6.0)

            mid_y = ry + row_h / 2.0

            # 1. Left Order/Lot + Product label (elided cleanly)
            painter.setFont(code_font)
            code_txt = cfm.elidedText(it.code_label, Qt.TextElideMode.ElideRight, int(label_w - 6))
            code_adv = cfm.horizontalAdvance(code_txt)
            painter.setPen(COLOR_TEXT_PRIMARY)
            painter.drawText(QPointF(4.0, mid_y + 4.0), code_txt)

            rem_lbl_w = int(label_w - code_adv - 12)
            if rem_lbl_w >= 28 and it.sub_label:
                painter.setFont(sub_font)
                sub_txt = sfm.elidedText(f" · {it.sub_label}", Qt.TextElideMode.ElideRight, rem_lbl_w)
                painter.setPen(COLOR_TEXT_MUTED)
                painter.drawText(QPointF(4.0 + code_adv, mid_y + 4.0), sub_txt)

            # 2. Middle Segmented Progress Pill
            bar_left = label_w + 6.0
            bar_right = max(bar_left + 36.0, w - metric_w - 6.0)
            bar_w = bar_right - bar_left
            bar_h = 11.0
            bar_rect = QRectF(bar_left, mid_y - bar_h / 2.0, bar_w, bar_h)
            radius = bar_h / 2.0

            if it.sample_size <= 0:
                # Unlocked sampling plan state (DB v1.2)
                dash_pen = QPen(COLOR_AXIS, 1.1, Qt.PenStyle.DashLine)
                painter.setPen(dash_pen)
                painter.setBrush(COLOR_ROW_HOVER)
                painter.drawRoundedRect(bar_rect, radius, radius)
            else:
                painter.setPen(QPen(COLOR_REMAINING.darker(104), 0.8))
                painter.setBrush(COLOR_REMAINING)
                painter.drawRoundedRect(bar_rect, radius, radius)

                clip = QPainterPath()
                clip.addRoundedRect(bar_rect, radius, radius)
                painter.save()
                painter.setClipPath(clip)
                painter.setPen(Qt.PenStyle.NoPen)

                denom = max(it.sample_size, it.passed + it.failed + it.pending + it.reinspect + it.draft)
                cur_x = bar_rect.left()
                dividers: list[float] = []
                for seg_cnt, seg_col in (
                    (it.passed, COLOR_PASSED),
                    (it.failed, COLOR_FAILED),
                    (it.pending, COLOR_PENDING),
                    (it.reinspect, COLOR_REINSPECT),
                    (it.draft, COLOR_DRAFT),
                ):
                    if seg_cnt <= 0:
                        continue
                    seg_w = (seg_cnt / denom) * bar_w
                    if cur_x > bar_rect.left() + 0.5 and seg_w >= 2.0:
                        dividers.append(cur_x)
                    painter.setBrush(seg_col)
                    painter.drawRect(QRectF(cur_x, bar_rect.top(), seg_w + 0.5, bar_h))
                    cur_x += seg_w

                if dividers:
                    painter.setPen(QPen(COLOR_SURFACE, 1.2))
                    for dx in dividers:
                        painter.drawLine(QPointF(dx, bar_rect.top()), QPointF(dx, bar_rect.bottom()))
                painter.restore()

            # 3. Right n/N & Completion % metric + vector signed badge
            painter.setFont(metric_font)
            has_signed = bool(it.signed_outcome and it.signed_outcome != "—")
            badge_space = 16.0 if has_signed else 0.0

            if it.sample_size <= 0:
                m_txt = tr("chart.progress.unlocked", n=it.declared_boxes)
                m_color = COLOR_TEXT_MUTED
            else:
                pct_int = int(round(it.completion_pct))
                if it.declared_boxes != it.sample_size and metric_w >= 115.0:
                    m_txt = f"{it.reviewed}/{it.sample_size} (N={it.declared_boxes}) · {pct_int}%"
                else:
                    m_txt = f"{it.reviewed}/{it.sample_size} · {pct_int}%"
                m_color = COLOR_PASSED if pct_int >= 100 and it.failed == 0 else COLOR_TEXT_SECONDARY

            elided_m = mfm.elidedText(m_txt, Qt.TextElideMode.ElideLeft, int(metric_w - badge_space))
            mw = mfm.horizontalAdvance(elided_m)
            text_right = w - 4.0 - badge_space
            painter.setPen(m_color)
            painter.drawText(QPointF(text_right - mw, mid_y + 4.0), elided_m)

            if has_signed:
                outcome_low = it.signed_outcome.lower()
                is_approved = "approve" in outcome_low or "pass" in outcome_low
                badge_col = COLOR_PASSED if is_approved else COLOR_FAILED
                bc = QPointF(w - 9.5, mid_y)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(badge_col)
                painter.drawEllipse(bc, 5.5, 5.5)
                painter.setPen(
                    QPen(
                        QColor("#FFFFFF"),
                        1.4,
                        Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap,
                        Qt.PenJoinStyle.RoundJoin,
                    )
                )
                if is_approved:
                    chk = QPainterPath(QPointF(bc.x() - 2.4, bc.y() + 0.2))
                    chk.lineTo(QPointF(bc.x() - 0.6, bc.y() + 2.1))
                    chk.lineTo(QPointF(bc.x() + 2.6, bc.y() - 1.9))
                    painter.drawPath(chk)
                else:
                    painter.drawLine(QPointF(bc.x() - 2.0, bc.y() - 2.0), QPointF(bc.x() + 2.0, bc.y() + 2.0))
                    painter.drawLine(QPointF(bc.x() + 2.0, bc.y() - 2.0), QPointF(bc.x() - 2.0, bc.y() + 2.0))

        # Subtle overflow caption if more orders exist
        if has_overflow:
            foot_font = _font(11, QFont.Weight.Medium)
            painter.setFont(foot_font)
            ffm = QFontMetrics(foot_font)
            foot_txt = tr(
                "chart.progress.more",
                shown=len(self._visible_items),
                total=len(self._all_items),
            )
            elided_f = ffm.elidedText(foot_txt, Qt.TextElideMode.ElideRight, w - 8)
            painter.setPen(COLOR_TEXT_MUTED)
            painter.drawText(QPointF(4.0, h - 4.0), elided_f)

        painter.end()


# ---------------------------------------------------------------------------
# 3. Quality & Defect Distribution Chart (Annular Donut + Breakdown List)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QualitySlice:
    """Single slice in the Quality / Defect Donut chart."""

    label: str
    count: int
    color: QColor


class QualityDistributionChart(QWidget):
    """Annular donut chart + right-aligned breakdown supporting Outcomes & Unit Defects."""

    def __init__(self, height: int = 232, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("QualityDistributionChart")
        self.setMinimumWidth(0)
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)

        self._mode: str = "outcomes"  # "outcomes" | "defects"
        self._outcome_counts: tuple[int, int, int, int] = (0, 0, 0, 0)  # passed, failed, pending, reinspect
        self._class_counts: dict[str, int] = {}

        self._hover_slice: int = -1
        self._donut_center = QPointF()
        self._outer_r: float = 0.0
        self._inner_r: float = 0.0
        self._slice_angles: list[tuple[float, float]] = []  # (start_deg_cw_from_top, span_deg_cw)
        self._legend_rects: list[QRectF] = []
        _ensure_chart_palette_hook()
        theme_manager().theme_changed.connect(lambda _t: self.update())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, self.height())

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        normalized = "defects" if mode == "defects" else "outcomes"
        if normalized != self._mode:
            self._mode = normalized
            self._hover_slice = -1
            QToolTip.hideText()
            self.update()

    def set_quality_data(
        self,
        *,
        passed: int,
        failed: int,
        pending: int,
        reinspect: int = 0,
        records: Optional[Sequence[InspectionRecord]] = None,
    ) -> None:
        """Feed both slot/session outcome counts and detected unit class counts."""
        self._outcome_counts = (
            max(0, int(passed)),
            max(0, int(failed)),
            max(0, int(pending)),
            max(0, int(reinspect)),
        )
        agg: Counter[str] = Counter()
        if records:
            for rec in records:
                for cls_name, cnt in rec.detection.class_counts.items():
                    if cnt > 0:
                        agg[cls_name] += int(cnt)
        self._class_counts = dict(agg)
        self._hover_slice = -1
        self.update()

    def _active_slices(self) -> tuple[list[QualitySlice], str, str]:
        """Return ``(slices, center_value_text, center_caption_text)`` for active mode."""
        if self._mode == "defects":
            if not self._class_counts:
                return [], "0", tr("chart.quality.units")
            sorted_items = sorted(self._class_counts.items(), key=lambda kv: (-kv[1], kv[0]))
            slices: list[QualitySlice] = []
            for idx, (raw_cls, cnt) in enumerate(sorted_items[:4]):
                slices.append(
                    QualitySlice(
                        label=_translate_defect_class(raw_cls),
                        count=cnt,
                        color=_color_for_defect_class(raw_cls, idx),
                    )
                )
            if len(sorted_items) > 4:
                other_cnt = sum(cnt for _, cnt in sorted_items[4:])
                if other_cnt > 0:
                    slices.append(QualitySlice(tr("chart.quality.other"), other_cnt, COLOR_TEXT_MUTED))
            total_units = sum(s.count for s in slices)
            return slices, str(total_units), tr("chart.quality.units")

        passed, failed, pending, reinspect = self._outcome_counts
        raw_outcomes = [
            (tr("chart.legend.passed"), passed, COLOR_PASSED),
            (tr("chart.legend.failed"), failed, COLOR_FAILED),
            (tr("chart.legend.pending"), pending, COLOR_PENDING),
        ]
        if reinspect > 0:
            raw_outcomes.append((tr("chart.legend.reinspect"), reinspect, COLOR_REINSPECT))
        slices = [QualitySlice(lbl, cnt, col) for lbl, cnt, col in raw_outcomes]
        reviewed = passed + failed
        total = passed + failed + pending + reinspect
        if reviewed > 0:
            center_val = f"{(passed / reviewed * 100):.0f}%"
            center_cap = tr("chart.quality.pass_rate")
        else:
            center_val = str(total)
            center_cap = tr("chart.quality.slots")
        return slices, center_val, center_cap

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        event.ignore()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover_slice != -1:
            self._hover_slice = -1
            QToolTip.hideText()
            self.update()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position()
        slices, _, _ = self._active_slices()
        total = sum(s.count for s in slices)
        hit = -1

        # Check legend row hover first
        for idx, rect in enumerate(self._legend_rects):
            if rect.contains(pos):
                hit = idx
                break

        # Check donut ring hover
        if hit == -1 and total > 0 and self._outer_r > 0:
            dx = pos.x() - self._donut_center.x()
            dy = pos.y() - self._donut_center.y()
            dist = math.hypot(dx, dy)
            if self._inner_r * 0.85 <= dist <= self._outer_r + 6.0:
                # Angle clockwise from 12 o'clock in [0, 360)
                ang = (math.degrees(math.atan2(dx, -dy)) + 360.0) % 360.0
                for idx, (start_cw, span_cw) in enumerate(self._slice_angles):
                    if span_cw > 0 and start_cw <= ang <= start_cw + span_cw:
                        hit = idx
                        break

        if hit != self._hover_slice:
            self._hover_slice = hit
            self.update()

        if 0 <= hit < len(slices) and total > 0:
            sl = slices[hit]
            pct = (sl.count / total) * 100.0
            tip = f"{sl.label}: {sl.count} ({tr('chart.tooltip.share')}: {pct:.1f}%)"
            QToolTip.showText(event.globalPosition().toPoint(), tip, self)
        else:
            QToolTip.hideText()
        super().mouseMoveEvent(event)

    @staticmethod
    def _annular_sector_path(
        center: QPointF,
        inner_r: float,
        outer_r: float,
        start_cw_deg: float,
        span_cw_deg: float,
    ) -> QPainterPath:
        """Build a sharp annular sector clockwise from 12 o'clock."""
        # Qt angles: 0 deg = 3 o'clock, counter-clockwise positive -> qt_deg = 90 - cw_deg
        qt_start = 90.0 - start_cw_deg
        qt_sweep = -span_cw_deg

        outer_rect = QRectF(center.x() - outer_r, center.y() - outer_r, outer_r * 2.0, outer_r * 2.0)
        inner_rect = QRectF(center.x() - inner_r, center.y() - inner_r, inner_r * 2.0, inner_r * 2.0)

        path = QPainterPath()
        if span_cw_deg >= 359.9:
            path.addEllipse(outer_rect)
            hole = QPainterPath()
            hole.addEllipse(inner_rect)
            return path.subtracted(hole)

        start_rad = math.radians(qt_start)
        path.moveTo(
            center.x() + outer_r * math.cos(start_rad),
            center.y() - outer_r * math.sin(start_rad),
        )
        path.arcTo(outer_rect, qt_start, qt_sweep)

        end_qt = qt_start + qt_sweep
        end_rad = math.radians(end_qt)
        path.lineTo(
            center.x() + inner_r * math.cos(end_rad),
            center.y() - inner_r * math.sin(end_rad),
        )
        path.arcTo(inner_rect, end_qt, -qt_sweep)
        path.closeSubpath()
        return path

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w = self.width()
        h = self.height()
        slices, center_val, center_cap = self._active_slices()
        total = sum(s.count for s in slices)
        self._slice_angles.clear()
        self._legend_rects.clear()

        # Left Donut geometry (~42% width)
        donut_zone_w = max(144.0, min(200.0, w * 0.42))
        outer_r = min(76.0, donut_zone_w * 0.43, (h - 20.0) * 0.45)
        inner_r = outer_r * 0.63
        center = QPointF(donut_zone_w * 0.5, h * 0.5)
        self._donut_center = center
        self._outer_r = outer_r
        self._inner_r = inner_r

        if total <= 0:
            empty_ring = self._annular_sector_path(center, inner_r, outer_r, 0.0, 360.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(COLOR_REMAINING)
            painter.drawPath(empty_ring)

            painter.setFont(_font(18, QFont.Weight.ExtraBold))
            painter.setPen(COLOR_TEXT_MUTED)
            painter.drawText(
                QRectF(center.x() - inner_r, center.y() - 16.0, inner_r * 2.0, 32.0),
                Qt.AlignmentFlag.AlignCenter,
                "—",
            )

            painter.setFont(_font(11, QFont.Weight.Medium))
            efm = QFontMetrics(painter.font())
            empty_msg = efm.elidedText(
                tr("chart.empty.quality"),
                Qt.TextElideMode.ElideRight,
                max(80, int(w - donut_zone_w - 16)),
            )
            painter.drawText(
                QRectF(donut_zone_w + 8.0, 0.0, max(60.0, w - donut_zone_w - 12.0), float(h)),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                empty_msg,
            )
            painter.end()
            return

        non_zero_cnt = sum(1 for s in slices if s.count > 0)
        gap_deg = 2.0 if non_zero_cnt > 1 else 0.0
        cur_deg = 0.0

        for idx, sl in enumerate(slices):
            if sl.count <= 0:
                self._slice_angles.append((cur_deg, 0.0))
                continue
            raw_span = (sl.count / total) * 360.0
            draw_span = max(1.2, raw_span - gap_deg)
            start_deg = cur_deg + gap_deg * 0.5
            self._slice_angles.append((cur_deg, raw_span))

            r_out = outer_r + (3.5 if idx == self._hover_slice else 0.0)
            sector = self._annular_sector_path(center, inner_r, r_out, start_deg, draw_span)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(sl.color)
            painter.drawPath(sector)
            cur_deg += raw_span

        # Center KPI inside Donut hole
        val_font = _font(19, QFont.Weight.ExtraBold)
        cap_font = _font(9, QFont.Weight.Bold)
        painter.setFont(val_font)
        painter.setPen(COLOR_TEXT_PRIMARY)
        painter.drawText(
            QRectF(center.x() - inner_r + 4.0, center.y() - 18.0, (inner_r - 4.0) * 2.0, 24.0),
            Qt.AlignmentFlag.AlignCenter,
            center_val,
        )
        painter.setFont(cap_font)
        cfm = QFontMetrics(cap_font)
        cap_elided = cfm.elidedText(center_cap, Qt.TextElideMode.ElideRight, int(inner_r * 1.8))
        painter.setPen(COLOR_TEXT_MUTED)
        painter.drawText(
            QRectF(center.x() - inner_r + 2.0, center.y() + 4.0, (inner_r - 2.0) * 2.0, 16.0),
            Qt.AlignmentFlag.AlignCenter,
            cap_elided,
        )

        # Right-hand clean breakdown list
        list_left = donut_zone_w + 10.0
        list_w = max(80.0, w - list_left - 6.0)
        row_h = 30.0
        block_h = len(slices) * row_h
        start_y = max(8.0, (h - block_h) / 2.0)

        lbl_font = _font(12, QFont.Weight.DemiBold)
        cnt_font = _font(12, QFont.Weight.Bold)
        pct_font = _font(11, QFont.Weight.Medium)
        lfm = QFontMetrics(lbl_font)
        nfm = QFontMetrics(cnt_font)
        pfm = QFontMetrics(pct_font)

        for idx, sl in enumerate(slices):
            ry = start_y + idx * row_h
            r_rect = QRectF(list_left - 4.0, ry, list_w + 6.0, row_h - 2.0)
            self._legend_rects.append(r_rect)

            if idx == self._hover_slice:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(COLOR_ROW_HOVER)
                painter.drawRoundedRect(r_rect, 6.0, 6.0)

            mid_y = ry + (row_h - 2.0) / 2.0
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(sl.color)
            painter.drawRoundedRect(QRectF(list_left + 2.0, mid_y - 4.5, 9.0, 9.0), 2.8, 2.8)

            pct_val = (sl.count / total * 100.0) if total > 0 else 0.0
            pct_txt = f" ({pct_val:.1f}%)"
            cnt_txt = str(sl.count)
            right_w = nfm.horizontalAdvance(cnt_txt) + pfm.horizontalAdvance(pct_txt)

            # Right-aligned count + share %
            pct_w = pfm.horizontalAdvance(pct_txt)
            cnt_w = nfm.horizontalAdvance(cnt_txt)
            right_edge = list_left + list_w - 2.0

            painter.setFont(pct_font)
            painter.setPen(COLOR_TEXT_MUTED)
            painter.drawText(QPointF(right_edge - pct_w, mid_y + 4.0), pct_txt)

            painter.setFont(cnt_font)
            painter.setPen(COLOR_TEXT_PRIMARY)
            painter.drawText(QPointF(right_edge - pct_w - cnt_w, mid_y + 4.0), cnt_txt)

            # Left-aligned slice label (elided before touching numbers)
            avail_lbl_w = max(36, int(list_w - right_w - 24))
            painter.setFont(lbl_font)
            elided_lbl = lfm.elidedText(sl.label, Qt.TextElideMode.ElideRight, avail_lbl_w)
            painter.setPen(COLOR_TEXT_SECONDARY)
            painter.drawText(QPointF(list_left + 17.0, mid_y + 4.0), elided_lbl)

        painter.end()
