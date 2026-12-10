from typing import Optional

from PySide6.QtCore import QEvent, QObject, QPoint, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QToolTip,
    QVBoxLayout,
    QWidget,
)


def make_info_icon(size: int = 18, color_hex: str = "#64748B") -> QIcon:
    pix = QPixmap(size * 2, size * 2)
    pix.fill(Qt.GlobalColor.transparent)
    pix.setDevicePixelRatio(2.0)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color_hex), 1.4, Qt.PenStyle.SolidLine)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    rect = QRectF(1.5, 1.5, size - 3.0, size - 3.0)
    painter.drawEllipse(rect)
    font = QFont("Inter")
    font.setPixelSize(max(9, int(size * 0.62)))
    font.setWeight(QFont.Weight.Bold)
    painter.setFont(font)
    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "i")
    painter.end()
    return QIcon(pix)


class _InfoPopover(QDialog):
    """Frameless auto-wrapping popup card for ⓘ contextual field guidance (never clips text)."""

    def __init__(self, title: str, body_text: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint,
        )
        self.setObjectName("InfoPopoverCard")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setMinimumWidth(340)
        self.setMaximumWidth(440)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(8)

        if title:
            t_lbl = QLabel(title)
            t_lbl.setObjectName("InfoPopoverTitle")
            t_lbl.setWordWrap(True)
            outer.addWidget(t_lbl)

        b_lbl = QLabel(body_text)
        b_lbl.setObjectName("InfoPopoverBody")
        b_lbl.setWordWrap(True)
        b_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        outer.addWidget(b_lbl)


class InfoBadge(QPushButton):
    """Subtle ⓘ contextual help button next to labels/headers (progressive disclosure)."""

    def __init__(
        self,
        help_text: str,
        *,
        title: str = "",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._title = title
        self._help_text = help_text
        self.setObjectName("InfoIconButton")
        self.setFlat(True)
        self.setFixedSize(20, 20)
        self.setIcon(make_info_icon(16, "#64748B"))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip(help_text)
        self.clicked.connect(self._show_popover)

    def set_help_text(self, help_text: str, title: Optional[str] = None) -> None:
        self._help_text = help_text
        if title is not None:
            self._title = title
        self.setToolTip(help_text)

    def enterEvent(self, event) -> None:  # noqa: N802
        self.setIcon(make_info_icon(16, "#2563EB"))
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self.setIcon(make_info_icon(16, "#64748B"))
        super().leaveEvent(event)

    def _show_popover(self) -> None:
        if not self._help_text:
            return
        pop = _InfoPopover(self._title, self._help_text, self.window())
        pop.adjustSize()
        pos = self.mapToGlobal(QPoint(0, self.height() + 6))
        screen = self.screen()
        if screen is not None:
            avail = screen.availableGeometry()
            if pos.x() + pop.width() > avail.right() - 12:
                pos.setX(max(avail.left() + 12, avail.right() - pop.width() - 12))
            if pos.y() + pop.height() > avail.bottom() - 12:
                pos.setY(max(avail.top() + 12, self.mapToGlobal(QPoint(0, -pop.height() - 6)).y()))
        pop.move(pos)
        pop.exec()
        pop.deleteLater()


class ScrollPage(QWidget):
    """Trang có vùng cuộn dọc mượt, không cuộn ngang; nội dung thêm vào ``self.body``."""

    def __init__(self, object_name: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName(object_name)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.setObjectName("PageScrollArea")

        self.scroll_content = QWidget()
        self.scroll_content.setObjectName("ScrollContent")
        self.scroll_content.setMinimumWidth(0)
        self.body = QVBoxLayout(self.scroll_content)
        self.body.setContentsMargins(28, 20, 28, 24)
        self.body.setSpacing(16)

        self.scroll.setWidget(self.scroll_content)
        root.addWidget(self.scroll)

    def _sync_responsive_margins(self) -> None:
        vw = self.scroll.viewport().width()
        if vw < 860:
            self.body.setContentsMargins(18, 16, 18, 20)
            self.body.setSpacing(14)
        else:
            self.body.setContentsMargins(28, 20, 28, 24)
            self.body.setSpacing(16)

    def resizeEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().resizeEvent(event)
        self._sync_responsive_margins()

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().showEvent(event)
        self._sync_responsive_margins()


class PageHeader(QWidget):
    """Tiêu đề trang tối giản (Zero Clutter): tự ẩn subtitle rỗng và hỗ trợ nút hành động góc phải."""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        is_mock: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setMinimumWidth(0)
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self._root.setSpacing(4 if subtitle.strip() else 0)

        self.title_row = QHBoxLayout()
        self.title_row.setContentsMargins(0, 0, 0, 0)
        self.title_row.setSpacing(12)

        self.title_label = QLabel(title)
        self.title_label.setObjectName("PageTitle")
        self.title_label.setWordWrap(False)
        self.title_label.setMinimumWidth(0)
        self.title_row.addWidget(self.title_label)

        self.subtitle_label = QLabel(subtitle)
        self.subtitle_label.setObjectName("PageSubtitle")
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setVisible(bool(subtitle.strip()))

        if is_mock:
            badge = QLabel("DEMO")
            badge.setObjectName("MockBadge")
            badge.setToolTip("Simulated demo dataset active on this workstation.")
            self.title_row.addWidget(badge, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.title_row.addStretch(1)

        self.actions_layout = QHBoxLayout()
        self.actions_layout.setContentsMargins(0, 0, 0, 0)
        self.actions_layout.setSpacing(10)
        self.title_row.addLayout(self.actions_layout)

        self._root.addLayout(self.title_row)
        self._root.addWidget(self.subtitle_label)

    def add_action_widget(self, widget: QWidget) -> None:
        self.actions_layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)

    def set_text(self, title: str, subtitle: str = "") -> None:
        self.title_label.setText(title)
        self.title_label.updateGeometry()
        self.subtitle_label.setText(subtitle)
        has_sub = bool(subtitle.strip())
        self.subtitle_label.setVisible(has_sub)
        self._root.setSpacing(4 if has_sub else 0)


class SectionCard(QFrame):
    """Thẻ nội dung có tiêu đề nhỏ (tùy chọn kèm icon ⓘ hoặc widget góc phải); nội dung thêm vào ``self.body``."""

    def __init__(
        self,
        title: str = "",
        parent: Optional[QWidget] = None,
        *,
        info_tooltip: str = "",
        header_right: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("FormCard")
        self.setMinimumWidth(0)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(20, 16, 20, 16)
        self.body.setSpacing(12)
        self.title_label: Optional[QLabel] = None
        self.info_badge: Optional[InfoBadge] = None
        self.header_row: Optional[QHBoxLayout] = None

        if title or info_tooltip or header_right is not None:
            h_row = QHBoxLayout()
            h_row.setContentsMargins(0, 0, 0, 0)
            h_row.setSpacing(6)
            if title:
                title_label = QLabel(title.upper())
                title_label.setObjectName("FormSectionTitle")
                title_label.setWordWrap(False)
                title_label.setMinimumWidth(0)
                h_row.addWidget(title_label)
                self.title_label = title_label
            if info_tooltip:
                info = InfoBadge(info_tooltip, title=title)
                h_row.addWidget(info, 0, Qt.AlignmentFlag.AlignVCenter)
                self.info_badge = info
            if header_right is not None:
                h_row.addStretch(1)
                h_row.addWidget(header_right, 0, Qt.AlignmentFlag.AlignVCenter)
            elif info_tooltip:
                h_row.addStretch(1)
            self.header_row = h_row
            self.body.addLayout(h_row)


class LinkButton(QPushButton):
    """Text-only blue link-style button; underlined only while the mouse is over it."""

    def __init__(self, text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("LinkButton")
        self.setFlat(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def _set_underline(self, on: bool) -> None:
        font = self.font()
        font.setUnderline(on)
        self.setFont(font)

    def enterEvent(self, event) -> None:  # noqa: N802 — Qt override
        self._set_underline(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 — Qt override
        self._set_underline(False)
        super().leaveEvent(event)


class KeyValueGrid(QWidget):
    """Lưới nhãn–giá trị chỉ đọc, hỗ trợ truyền QWidget trực tiếp làm giá trị (ví dụ StatusBadge)."""

    def __init__(self, columns: int = 2, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumWidth(0)
        self._columns = max(1, columns)
        self._last_items: Optional[list[tuple[str, object]]] = None
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(22)
        self._grid.setVerticalSpacing(12)
        for col in range(self._columns):
            self._grid.setColumnStretch(col, 1)

    def set_columns(self, columns: int) -> None:
        cols = max(1, columns)
        if cols == self._columns:
            return
        for col in range(self._columns):
            self._grid.setColumnStretch(col, 0)
        self._columns = cols
        if self._last_items is not None:
            self.set_items(self._last_items, _preserve_widgets=True)

    def set_items(self, items: list[tuple[str, object]], *, _preserve_widgets: bool = False) -> None:
        self._last_items = list(items)
        kept_widgets = {val for _, val in items if isinstance(val, QWidget)} if _preserve_widgets else set()
        while self._grid.count():
            cell = self._grid.takeAt(0).widget()
            if cell:
                if kept_widgets:
                    for w in kept_widgets:
                        if w.parent() is cell:
                            w.setParent(self)
                cell.hide()
                cell.deleteLater()
        for col in range(self._columns):
            self._grid.setColumnStretch(col, 1)
        for i, (key, value) in enumerate(items):
            row, col = divmod(i, self._columns)
            cell = QWidget(self)
            cell.setMinimumWidth(0)
            cell_layout = QVBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            cell_layout.setSpacing(4)
            key_label = QLabel(key.upper(), cell)
            key_label.setObjectName("KeyLabel")
            key_label.setWordWrap(True)
            key_label.setMinimumWidth(0)
            cell_layout.addWidget(key_label)
            if isinstance(value, QWidget):
                value.setParent(cell)
                cell_layout.addWidget(value, 0, Qt.AlignmentFlag.AlignLeft)
                if _preserve_widgets:
                    value.setVisible(True)
            else:
                text_val = str(value) if value not in (None, "") else "—"
                value_label = QLabel(text_val, cell)
                value_label.setObjectName("ValueLabel")
                value_label.setWordWrap(True)
                value_label.setMinimumWidth(0)
                value_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                cell_layout.addWidget(value_label)
            self._grid.addWidget(cell, row, col)


def make_hint(text: str, object_name: str = "HintLabel") -> QLabel:
    """Nhãn chú thích nhỏ, tự xuống dòng."""
    label = QLabel(text)
    label.setObjectName(object_name)
    label.setWordWrap(True)
    return label


class NoWheelValueChangeFilter(QObject):
    """Block mouse-wheel value/category changes on combos, spinboxes and sliders,
    while always keeping page scrolling active (even when a combobox dropdown is open)."""

    @staticmethod
    def _find_scroll_area(widget: Optional[QWidget]) -> Optional[QAbstractScrollArea]:
        parent = widget.parentWidget() if widget is not None else None
        fallback_scroll: Optional[QAbstractScrollArea] = None
        while parent is not None:
            if isinstance(parent, QAbstractScrollArea):
                if fallback_scroll is None:
                    fallback_scroll = parent
                vbar = parent.verticalScrollBar()
                if vbar is not None and vbar.maximum() > vbar.minimum():
                    return parent
            parent = parent.parentWidget()
        return fallback_scroll

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt override
        if event.type() == QEvent.Type.Wheel:
            # 1. If a QComboBox dropdown popup is open, forward wheel to the enclosing page scroll area
            #    so page scrolling keeps working instead of being locked by Qt's modal popup grab.
            popup = QApplication.activePopupWidget()
            if popup is not None and isinstance(popup.parentWidget(), QComboBox):
                combo = popup.parentWidget()
                scroll: Optional[QAbstractScrollArea] = None
                if hasattr(event, "globalPosition"):
                    gpos = event.globalPosition().toPoint()
                    under = QApplication.widgetAt(gpos)
                    if under is not None and not popup.isAncestorOf(under) and under is not popup:
                        scroll = (
                            under
                            if isinstance(under, QAbstractScrollArea)
                            else self._find_scroll_area(under)
                        )
                if scroll is None:
                    scroll = self._find_scroll_area(combo)
                if scroll is not None and scroll.viewport() is not None and watched is not scroll.viewport():
                    event.ignore()
                    before = combo.mapToGlobal(QPoint(0, 0))
                    QApplication.sendEvent(scroll.viewport(), event)
                    after = combo.mapToGlobal(QPoint(0, 0))
                    delta = after - before
                    if not delta.isNull():
                        popup.move(popup.pos() + delta)
                    return True
                if scroll is None or watched is not scroll.viewport():
                    event.ignore()
                    return True

            # 2. Block wheel value/category changes on closed combos, spinboxes, and sliders.
            if isinstance(watched, (QComboBox, QAbstractSpinBox, QSlider)):
                event.ignore()
                scroll = self._find_scroll_area(watched)
                if scroll is not None and scroll.viewport() is not None:
                    QApplication.sendEvent(scroll.viewport(), event)
                return True
        return super().eventFilter(watched, event)


def install_no_wheel_filter(app: Optional[QApplication] = None) -> Optional[NoWheelValueChangeFilter]:
    """Install ``NoWheelValueChangeFilter`` once on the running ``QApplication``."""
    target = app or QApplication.instance()
    if not isinstance(target, QApplication):
        return None
    existing = getattr(target, "_agroscan_no_wheel_filter", None)
    if isinstance(existing, NoWheelValueChangeFilter):
        return existing
    flt = NoWheelValueChangeFilter(target)
    target.installEventFilter(flt)
    setattr(target, "_agroscan_no_wheel_filter", flt)
    return flt
