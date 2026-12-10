"""Order-first Box Intake page with Head Smart autocomplete, Quick Box QR Scan, and QR Demo.

Workflow:
1. Search an Order Code (`Mã đơn hàng`) using **Head Smart** prefix type-ahead (e.g. typing
   ``DH1`` suggests ``DH101``, ``DH102``, ``DH00121``…), OR click **Quét QR** / scan a sample
   crate's QR code directly to auto-fill the Order Code, display that Order card, and highlight
   the scanned box.
2. Scanning a QR code does NOT jump immediately to the Camera Feed — the operator reviews the
   Order/box status and clicks **Bắt đầu kiểm định →** (or **Tiếp tục kiểm định →**) manually.
3. When launched with ``python run.py --demo`` (`MockRepository`), **QR Demo…** (`QrLabelDialog`)
   is available right on the search bar for one-click QR/barcode simulation.
"""

from __future__ import annotations

import re
import time
import unicodedata
from typing import Optional

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QKeyEvent, QMouseEvent, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from agroscan.models.inspection_models import (
    BoxCode,
    InspectionRecord,
    InspectionSession,
    Order,
    ReviewerDecision,
    SessionStatus,
)
from agroscan.services.i18n import language_manager, tr
from agroscan.services.mock_repository import MockRepository
from agroscan.ui.components.page_layout import KeyValueGrid, ScrollPage
from agroscan.ui.components.qr_label_dialog import QrLabelDialog
from agroscan.ui.components.qr_scan_dialog import QrScanDialog
from agroscan.ui.pages.catalog_page import describe_rules

_RETAIL_BARCODE_RE = re.compile(r"^\d{8,14}$")
_BARE_BOX_RE = re.compile(r"^[A-Z0-9][A-Z0-9_:-]*-\d{1,4}/\d{1,4}$")
_ORDER_DASH_BOX_RE = re.compile(r"^(?P<order>[A-Z0-9][A-Z0-9_:-]*)-(?P<box>\d{1,4})$")
_UUID_LIKE_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_LEADING_ZERO_PREFIX_RE = re.compile(r"^([A-Z]+)0+(\d.*)$")
_VALID_ORDER_QUERY_RE = re.compile(r"^[A-Z0-9][A-Z0-9_:-]*$")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")


def normalize_order_query(raw_text: object) -> str:
    """Normalize order search text across case, Vietnamese IME (đ/Đ & accents), full-width, and spaces."""
    if raw_text is None:
        return ""
    text = str(raw_text)
    if not text:
        return ""
    text = _ZERO_WIDTH_RE.sub("", text)
    text = text.replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFKD", text)
    stripped_accents = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    collapsed = re.sub(r"\s+", "", stripped_accents.strip())
    return collapsed.upper()


def _strip_invisible(raw_text: object) -> str:
    if raw_text is None:
        return ""
    text = _ZERO_WIDTH_RE.sub("", str(raw_text)).strip()
    text = text.replace("đ", "d").replace("Đ", "D")
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def _format_sampled_boxes(order: Order) -> str:
    if order.sampled_boxes is None:
        return "All"
    if not order.sampled_boxes:
        return "Not locked"
    width = max(2, len(str(order.total_boxes)))
    return ", ".join(f"{n:0{width}d}" for n in order.sampled_boxes) + f" ({len(order.sampled_boxes)}/{order.total_boxes})"


def _find_exact_order(known_orders: dict[str, Order], candidate: str) -> Optional[Order]:
    """Case-insensitive exact lookup of an ``Order`` by ``order_code``."""
    norm = normalize_order_query(candidate)
    if not norm:
        return None
    direct = known_orders.get(norm)
    if direct is not None and normalize_order_query(direct.order_code) == norm:
        return direct
    for key, order in known_orders.items():
        if normalize_order_query(key) == norm or normalize_order_query(order.order_code) == norm:
            return order
    return None


def classify_intake_error(raw_text: str, exc_message: str) -> tuple[str, str]:
    """Classify a box scan / lookup error into ``(error_code, user_message)``."""
    cleaned = _strip_invisible(raw_text)
    if not cleaned:
        return (
            "ERR_EMPTY_CODE",
            "Scan a box QR code on the crate (e.g. AGS:DH00123-03/10) or enter an Order Code.",
        )
    if _RETAIL_BARCODE_RE.match(cleaned):
        return (
            "ERR_RETAIL_BARCODE",
            f"Retail EAN/GTIN barcode '{cleaned}' detected. Scan the AgroScan box QR label "
            "(AGS:<ORDER>-<BOX>/<TOTAL>) attached to the crate.",
        )
    if not cleaned.upper().startswith("AGS:") and _BARE_BOX_RE.match(cleaned.upper()):
        return (
            "ERR_MISSING_PREFIX",
            f"Missing 'AGS:' prefix. Expected 'AGS:{cleaned.upper()}'.",
        )
    lower = exc_message.lower()
    if "out of range" in lower:
        return ("ERR_BOX_OUT_OF_RANGE", exc_message)
    if "was not found" in lower:
        return ("ERR_ORDER_NOT_FOUND", exc_message)
    if "box code says" in lower:
        return ("ERR_LOT_MISMATCH", exc_message)
    return ("ERR_INVALID_FORMAT", exc_message)


def _looks_like_box_qr_payload(raw_text: object, known_orders: dict[str, Order]) -> bool:
    """Return True when ``raw_text`` looks like a crate QR / barcode rather than an Order code."""
    cleaned = _strip_invisible(raw_text)
    if not cleaned:
        return False
    if _find_exact_order(known_orders, cleaned) is not None:
        return False
    upper = re.sub(r"\s+", "", cleaned).upper()
    if upper.startswith("AGS:") or "/" in upper:
        return True
    if _RETAIL_BARCODE_RE.match(upper) or _UUID_LIKE_RE.match(upper):
        return True
    m = _ORDER_DASH_BOX_RE.match(upper)
    if m:
        ord_obj = _find_exact_order(known_orders, m.group("order"))
        if ord_obj is not None:
            box_no = int(m.group("box"))
            if 1 <= box_no <= ord_obj.total_boxes:
                return True
    return False


# ---------------------------------------------------------------------------
# Crisp HiDPI Vector Icons
# ---------------------------------------------------------------------------


def _make_search_pixmap(size: int = 22, color_hex: str = "#0F172A") -> QPixmap:
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color_hex), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.drawEllipse(QRectF(3.0, 3.0, 12.0, 12.0))
    p.drawLine(QPointF(13.2, 13.2), QPointF(18.8, 18.8))
    p.end()
    return pix


def _make_cube_pixmap(size: int = 28, color_hex: str = "#1D4ED8") -> QPixmap:
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(
        QColor(color_hex),
        1.9,
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.RoundCap,
        Qt.PenJoinStyle.RoundJoin,
    )
    p.setPen(pen)
    cx, top_y, mid_y, bot_y = size * 0.5, 3.5, 10.0, size - 3.5
    lx, rx = 4.0, size - 4.0
    pts = [
        QPointF(cx, top_y),
        QPointF(rx, mid_y),
        QPointF(rx, size - mid_y),
        QPointF(cx, bot_y),
        QPointF(lx, size - mid_y),
        QPointF(lx, mid_y),
    ]
    for i in range(len(pts)):
        p.drawLine(pts[i], pts[(i + 1) % len(pts)])
    center = QPointF(cx, size * 0.52)
    p.drawLine(QPointF(lx, mid_y), center)
    p.drawLine(QPointF(rx, mid_y), center)
    p.drawLine(center, QPointF(cx, bot_y))
    p.drawLine(
        QPointF((cx + lx) * 0.5, (top_y + mid_y) * 0.5),
        QPointF((cx + rx) * 0.5, (mid_y + size * 0.52) * 0.5),
    )
    p.end()
    return pix


def _make_qr_pixmap(size: int = 24, color_hex: str = "#1E3A8A") -> QPixmap:
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    scale = size / 24.0
    p.scale(scale, scale)
    c = QColor(color_hex)
    pen = QPen(c, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.SquareCap, Qt.PenJoinStyle.MiterJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(QRectF(2.5, 2.5, 7.5, 7.5), 1.5, 1.5)
    p.drawRoundedRect(QRectF(14.0, 2.5, 7.5, 7.5), 1.5, 1.5)
    p.drawRoundedRect(QRectF(2.5, 14.0, 7.5, 7.5), 1.5, 1.5)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(c)
    p.drawRect(QRectF(5.2, 5.2, 2.2, 2.2))
    p.drawRect(QRectF(16.7, 5.2, 2.2, 2.2))
    p.drawRect(QRectF(5.2, 16.7, 2.2, 2.2))
    p.drawRect(QRectF(14.0, 14.0, 2.8, 2.8))
    p.drawRect(QRectF(18.5, 14.0, 3.0, 2.8))
    p.drawRect(QRectF(14.0, 18.5, 3.0, 3.0))
    p.drawRect(QRectF(18.8, 18.8, 2.7, 2.7))
    p.end()
    return pix


# ---------------------------------------------------------------------------
# Head Smart (Smart Prefix Autocomplete) Popup
# ---------------------------------------------------------------------------


class _HeadSmartRow(QFrame):
    clicked = Signal(str)
    hovered = Signal(int)

    def __init__(self, index: int, order: Order, selected: bool, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._index = index
        self._order_code = order.order_code
        self.setObjectName("HeadSmartRow")
        self.setProperty("selected", "true" if selected else "false")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 12, 8)
        row.setSpacing(10)

        code_lbl = QLabel(order.order_code)
        code_lbl.setObjectName("HeadSmartCode")
        code_lbl.setMinimumWidth(78)
        row.addWidget(code_lbl)

        meta_lbl = QLabel(f"{order.supplier}  ·  {order.product.name}")
        meta_lbl.setObjectName("HeadSmartMeta")
        row.addWidget(meta_lbl, 1)

        boxes_lbl = QLabel(tr("intake.lot_boxes_only", boxes=order.total_boxes))
        boxes_lbl.setObjectName("HeadSmartBoxesBadge")
        row.addWidget(boxes_lbl)

    def set_selected(self, selected: bool) -> None:
        self.setProperty("selected", "true" if selected else "false")
        self.style().unpolish(self)
        self.style().polish(self)

    def enterEvent(self, event) -> None:  # noqa: N802 — Qt override
        self.hovered.emit(self._index)
        super().enterEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 — Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self._order_code)
            event.accept()
            return
        super().mousePressEvent(event)


class _OrderSuggestPopup(QFrame):
    """Non-focus-stealing dropdown showing Head Smart order prefix matches."""

    order_selected = Signal(str)

    def __init__(self, anchor: QLineEdit) -> None:
        super().__init__(
            anchor.window(),
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint,
        )
        self._anchor = anchor
        self.setObjectName("HeadSmartPopup")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._orders: list[Order] = []
        self._rows: list[_HeadSmartRow] = []
        self._selected_idx: int = 0
        self.user_navigated: bool = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 4)
        outer.setSpacing(0)

        self.header_lbl = QLabel(tr("intake.head_smart_header"))
        self.header_lbl.setObjectName("HeadSmartHeader")
        outer.addWidget(self.header_lbl)

        self._list_holder = QWidget()
        self._list_layout = QVBoxLayout(self._list_holder)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(0)
        outer.addWidget(self._list_holder)

    @property
    def orders(self) -> list[Order]:
        return self._orders

    def current_order_code(self) -> Optional[str]:
        if 0 <= self._selected_idx < len(self._orders):
            return self._orders[self._selected_idx].order_code
        return None

    def show_suggestions(self, orders: list[Order]) -> None:
        self._orders = list(orders)
        self._rows.clear()
        self._selected_idx = 0
        self.user_navigated = False

        while self._list_layout.count():
            w = self._list_layout.takeAt(0).widget()
            if w is not None:
                w.hide()
                w.deleteLater()

        if not self._orders:
            self.hide()
            return

        self.header_lbl.setText(tr("intake.head_smart_header"))
        for idx, order in enumerate(self._orders):
            row = _HeadSmartRow(idx, order, selected=(idx == 0), parent=self._list_holder)
            row.clicked.connect(self._on_row_clicked)
            row.hovered.connect(self._set_selected_index)
            self._list_layout.addWidget(row)
            self._rows.append(row)

        if not self._anchor.isVisible() or not self._anchor.hasFocus():
            return

        width = max(340, self._anchor.width())
        self.setFixedWidth(width)
        self.adjustSize()
        pos = self._anchor.mapToGlobal(QPoint(0, self._anchor.height() + 4))
        self.move(pos)
        self.show()
        self.raise_()

    def move_selection(self, delta: int) -> None:
        if not self._orders:
            return
        self.user_navigated = True
        new_idx = (self._selected_idx + delta) % len(self._orders)
        self._set_selected_index(new_idx)

    def _set_selected_index(self, idx: int) -> None:
        if idx < 0 or idx >= len(self._rows) or idx == self._selected_idx:
            return
        self._rows[self._selected_idx].set_selected(False)
        self._selected_idx = idx
        self._rows[self._selected_idx].set_selected(True)

    def _on_row_clicked(self, code: str) -> None:
        self.hide()
        self.order_selected.emit(code)


# ---------------------------------------------------------------------------
# Expandable Box Row Widget
# ---------------------------------------------------------------------------


class _ClickableHeader(QWidget):
    clicked = Signal()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 — Qt override
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class _BoxRowWidget(QFrame):
    """Single expandable box row inside the Order Intake table."""

    toggle_requested = Signal(int)         # box_number
    start_requested = Signal(object)       # BoxCode
    resume_requested = Signal()
    history_requested = Signal(str)        # box_code.text

    def __init__(
        self,
        box_code: BoxCode,
        state_key: str,
        expanded: bool,
        is_scanned: bool,
        session_id_text: str,
        has_history: bool,
        can_start: bool,
        is_active_session: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("BoxRowFrame")
        self.setProperty("active", "true" if state_key == "in_progress" else "false")
        self.setProperty("selected", "true" if (is_scanned and state_key != "in_progress") else "false")
        self.setMinimumWidth(0)
        self._box_code = box_code

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(10)

        # Main row: [Chevron + Box short code (+ QR Scanned tag)] | [Status pill] | [Manual Action Button]
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(12)

        left_click = _ClickableHeader()
        left_click.setCursor(Qt.CursorShape.PointingHandCursor)
        left_click.setMinimumWidth(0)
        left_layout = QHBoxLayout(left_click)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(10)

        chevron = QLabel("⌄" if expanded else "›")
        chevron.setObjectName("BoxChevron")
        chevron.setFixedWidth(16)
        chevron.setAlignment(Qt.AlignmentFlag.AlignCenter)
        code_lbl = QLabel(f"{box_code.order_code}-{box_code.box_number}")
        code_lbl.setObjectName("BoxCodeText")
        left_layout.addWidget(chevron)
        left_layout.addWidget(code_lbl)

        if is_scanned:
            scanned_tag = QLabel(tr("intake.scanned_tag"))
            scanned_tag.setObjectName("BoxScannedPill")
            left_layout.addWidget(scanned_tag)

        left_layout.addStretch(1)
        left_click.clicked.connect(lambda: self.toggle_requested.emit(box_code.box_number))
        top_row.addWidget(left_click, 4)

        status_wrap = _ClickableHeader()
        status_wrap.setCursor(Qt.CursorShape.PointingHandCursor)
        st_layout = QHBoxLayout(status_wrap)
        st_layout.setContentsMargins(0, 0, 0, 0)
        pill = QLabel(tr(f"intake.box_status.{state_key}"))
        pill.setObjectName("BoxStatusPill")
        pill.setProperty("state", state_key)
        st_layout.addWidget(pill)
        st_layout.addStretch()
        status_wrap.clicked.connect(lambda: self.toggle_requested.emit(box_code.box_number))
        top_row.addWidget(status_wrap, 3)

        action_holder = QWidget()
        act_layout = QHBoxLayout(action_holder)
        act_layout.setContentsMargins(0, 0, 0, 0)
        act_layout.addStretch()

        def _lock_primary_btn_width(btn: QPushButton) -> None:
            f = QFont("Inter")
            f.setPixelSize(13)
            f.setWeight(QFont.Weight.Bold)
            text_w = QFontMetrics(f).horizontalAdvance(btn.text())
            btn.setMinimumWidth(text_w + 42)

        has_action_btn = False
        if state_key == "in_progress" and is_active_session:
            btn_resume = QPushButton(tr("intake.resume_btn"))
            btn_resume.setObjectName("PrimaryButton")
            btn_resume.setFixedHeight(38)
            _lock_primary_btn_width(btn_resume)
            btn_resume.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_resume.clicked.connect(self.resume_requested)
            act_layout.addWidget(btn_resume)
            has_action_btn = True
        elif can_start and (expanded or is_scanned):
            # Manual button to transition into Camera Feed (LiveInspectionPage)
            btn_start_top = QPushButton(tr("intake.start_btn"))
            btn_start_top.setObjectName("PrimaryButton")
            btn_start_top.setFixedHeight(38)
            _lock_primary_btn_width(btn_start_top)
            btn_start_top.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_start_top.clicked.connect(lambda: self.start_requested.emit(box_code))
            act_layout.addWidget(btn_start_top)
            has_action_btn = True
        top_row.addWidget(action_holder, 0 if has_action_btn else 3)
        outer.addLayout(top_row)

        # Expanded sub-strip
        if expanded:
            sub_card = QFrame()
            sub_card.setObjectName("BoxSubCard")
            sub_card.setMinimumWidth(0)
            sub_layout = QHBoxLayout(sub_card)
            sub_layout.setContentsMargins(16, 10, 16, 10)
            sub_layout.setSpacing(12)

            val_stretch = 0
            if state_key == "in_progress" and session_id_text:
                key_lbl = QLabel(tr("intake.current_session"))
                val_lbl = QLabel(session_id_text)
            elif state_key == "draft_locked":
                key_lbl = QLabel(tr("intake.draft_locked_key"))
                val_lbl = QLabel(tr("intake.draft_locked_hint", session=session_id_text))
                val_lbl.setWordWrap(True)
                val_lbl.setMinimumWidth(0)
                val_stretch = 1
            elif session_id_text:
                key_lbl = QLabel(tr("intake.latest_session"))
                val_lbl = QLabel(f"{session_id_text}   ·   {box_code.text}")
            else:
                key_lbl = QLabel(tr("intake.box_qr_label"))
                val_lbl = QLabel(box_code.text)

            key_lbl.setObjectName("BoxSubKey")
            val_lbl.setObjectName("BoxSubVal")
            sub_layout.addWidget(key_lbl)
            sub_layout.addWidget(val_lbl, val_stretch)
            if not val_stretch:
                sub_layout.addStretch()

            if has_history or state_key == "in_progress":
                btn_hist = QPushButton(tr("intake.view_history"))
                btn_hist.setObjectName("LinkButton")
                btn_hist.setCursor(Qt.CursorShape.PointingHandCursor)
                btn_hist.clicked.connect(lambda: self.history_requested.emit(box_code.text))
                sub_layout.addWidget(btn_hist)

            outer.addWidget(sub_card)


# ---------------------------------------------------------------------------
# Box Intake Page
# ---------------------------------------------------------------------------


class BoxIntakePage(ScrollPage):
    """Order-first intake page with Head Smart autocomplete, Quick QR Scan, and QR Demo."""

    session_requested = Signal(object, object, str)   # BoxCode, Order, notes
    resume_requested = Signal()                       # Row-level resume (direct navigation)
    continue_inspecting_requested = Signal()          # Top widget button (confirmation dialog)
    order_context_changed = Signal()                  # Emitted when loaded order changes
    history_requested = Signal(str)                   # BoxCode.text for History lookup

    _SCAN_DEBOUNCE_S = 0.35
    _INITIAL_VISIBLE_BOXES = 3

    def __init__(self, repo: MockRepository, parent: Optional[QWidget] = None) -> None:
        super().__init__("BoxIntakePage", parent)
        self._repo = repo
        self._is_demo: bool = isinstance(repo, MockRepository)
        self._box_code: Optional[BoxCode] = None
        self._scanned_box_code: Optional[BoxCode] = None
        self._order: Optional[Order] = None
        self._active_session: Optional[InspectionSession] = None
        self._expanded_boxes: set[int] = set()
        self._show_all_boxes: bool = False
        self._details_open: bool = False

        self._last_hw_scan_code: str = ""
        self._last_hw_scan_ts: float = 0.0
        self._starting_session: bool = False
        self._setting_order_text: bool = False
        self._search_two_rows: Optional[bool] = None
        self.suppressed_scan_bounces: int = 0
        self.last_error_code: Optional[str] = None

        self._init_ui()
        self._sync_search_layout(force=True)
        self._suggest_popup = _OrderSuggestPopup(self.order_code_field)
        self._suggest_popup.order_selected.connect(self._on_head_smart_picked)
        self.order_code_field.installEventFilter(self)

        self._connect_signals()
        language_manager().language_changed.connect(self.retranslate_ui)
        from agroscan.ui.theme import theme_manager
        theme_manager().theme_changed.connect(self._sync_theme_icons)
        self._sync_theme_icons(theme_manager().theme)
        self.reset_form()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _init_ui(self) -> None:
        top_header = QHBoxLayout()
        top_header.setContentsMargins(0, 0, 0, 0)
        top_header.setSpacing(16)

        title_stack = QVBoxLayout()
        title_stack.setContentsMargins(0, 0, 0, 0)
        title_stack.setSpacing(4)

        self.unfinished_session_label = QLabel("")
        self.unfinished_session_label.setObjectName("IntakeUnfinishedHint")
        self.unfinished_session_label.setWordWrap(True)
        self.unfinished_session_label.setMinimumWidth(0)
        self.unfinished_session_label.setVisible(False)
        title_stack.addWidget(self.unfinished_session_label)

        self.title_label = QLabel(tr("intake.title"))
        self.title_label.setObjectName("PageTitle")
        self.title_label.setWordWrap(True)
        self.title_label.setMinimumWidth(0)
        title_stack.addWidget(self.title_label)

        top_header.addLayout(title_stack, 1)

        self.btn_continue_inspecting = QPushButton(tr("intake.continue_inspecting_btn"))
        self.btn_continue_inspecting.setObjectName("ContinueInspectWidgetBtn")
        self.btn_continue_inspecting.setFixedHeight(42)
        self.btn_continue_inspecting.setMinimumWidth(216)
        self.btn_continue_inspecting.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_continue_inspecting.setVisible(False)
        top_header.addWidget(
            self.btn_continue_inspecting,
            0,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
        )

        self.body.addLayout(top_header)

        # 1. Order Code Search Card (+ Head Smart + Quick QR Scan + QR Demo in --demo mode)
        # Responsive: 1 spacious row when wide, 2 clean rows when compact (< 820px viewport / 960x640)
        self.search_card = QFrame()
        self.search_card.setObjectName("FormCard")
        self.search_card.setMinimumWidth(0)
        self._search_grid = QGridLayout(self.search_card)
        self._search_grid.setContentsMargins(18, 14, 18, 14)
        self._search_grid.setHorizontalSpacing(10)
        self._search_grid.setVerticalSpacing(10)

        self._search_input_group = QWidget()
        self._search_input_group.setMinimumWidth(0)
        in_row = QHBoxLayout(self._search_input_group)
        in_row.setContentsMargins(0, 0, 0, 0)
        in_row.setSpacing(10)

        self.search_icon_label = QLabel()
        self.search_icon_label.setFixedSize(22, 22)
        self.search_icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.search_icon_label.setPixmap(_make_search_pixmap(20, "#0F172A"))
        in_row.addWidget(self.search_icon_label)

        self.order_code_label = QLabel(tr("intake.order_code_label"))
        self.order_code_label.setObjectName("IntakeSearchLabel")
        in_row.addWidget(self.order_code_label)

        self.order_code_field = QLineEdit()
        self.order_code_field.setObjectName("FormField")
        self.order_code_field.setMinimumWidth(0)
        self.order_code_field.setFixedHeight(40)
        self.order_code_field.setPlaceholderText(tr("intake.order_placeholder"))
        self.order_code_field.setClearButtonEnabled(True)
        in_row.addWidget(self.order_code_field, 1)

        self.btn_find_order = QPushButton(tr("intake.find_order_btn"))
        self.btn_find_order.setObjectName("PrimaryButton")
        self.btn_find_order.setFixedHeight(40)
        self.btn_find_order.setMinimumWidth(104)
        self.btn_find_order.setCursor(Qt.CursorShape.PointingHandCursor)
        in_row.addWidget(self.btn_find_order)

        self._search_qr_group = QWidget()
        self._search_qr_group.setMinimumWidth(0)
        qr_btns_row = QHBoxLayout(self._search_qr_group)
        qr_btns_row.setContentsMargins(0, 0, 0, 0)
        qr_btns_row.setSpacing(10)
        self._qr_group_stretch_holder = QWidget()
        qr_btns_row.addStretch(1)

        self.btn_qr_scan = QPushButton(tr("intake.qr_scan_btn"))
        self.btn_qr_scan.setObjectName("SecondaryButton")
        self.btn_qr_scan.setIcon(QIcon(_make_qr_pixmap(18, "#1E3A8A")))
        self.btn_qr_scan.setFixedHeight(40)
        self.btn_qr_scan.setMinimumWidth(108)
        self.btn_qr_scan.setCursor(Qt.CursorShape.PointingHandCursor)
        qr_btns_row.addWidget(self.btn_qr_scan)

        self.btn_qr_preview = QPushButton(tr("intake.qr_demo_btn"))
        self.btn_qr_preview.setObjectName("SecondaryButton")
        self.btn_qr_preview.setFixedHeight(40)
        self.btn_qr_preview.setMinimumWidth(104)
        self.btn_qr_preview.setCursor(Qt.CursorShape.PointingHandCursor)
        qr_btns_row.addWidget(self.btn_qr_preview)
        self.btn_qr_preview.setVisible(self._is_demo)

        self._search_grid.addWidget(self._search_input_group, 0, 0)
        self._search_grid.addWidget(self._search_qr_group, 0, 1)
        self._search_grid.setColumnStretch(0, 1)
        self._search_grid.setColumnStretch(1, 0)

        self.body.addWidget(self.search_card)

        # Inline validation error
        self.error_label = QLabel("")
        self.error_label.setObjectName("InlineErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.error_label.setVisible(False)
        self.body.addWidget(self.error_label)

        # 2. Loaded Order Card (Header + Collapsible Details + Box QR Bar + Box Table)
        self.order_card = QFrame()
        self.order_card.setObjectName("FormCard")
        self.order_card.setMinimumWidth(0)
        order_layout = QVBoxLayout(self.order_card)
        order_layout.setContentsMargins(24, 22, 24, 20)
        order_layout.setSpacing(16)

        # 2a. Order Header
        header_row = QHBoxLayout()
        header_row.setSpacing(14)

        cube_badge = QFrame()
        cube_badge.setObjectName("OrderCubeBadge")
        cube_badge.setFixedSize(48, 48)
        cb_layout = QVBoxLayout(cube_badge)
        cb_layout.setContentsMargins(0, 0, 0, 0)
        cb_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cube_icon = QLabel()
        self._order_cube_icon = cube_icon
        cube_icon.setPixmap(_make_cube_pixmap(28, "#1D4ED8"))
        cube_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cb_layout.addWidget(cube_icon)
        header_row.addWidget(cube_badge)

        title_stack = QVBoxLayout()
        title_stack.setSpacing(3)
        self.order_heading_label = QLabel("")
        self.order_heading_label.setObjectName("OrderHeadingTitle")
        self.order_heading_label.setWordWrap(True)
        self.order_sub_label = QLabel("")
        self.order_sub_label.setObjectName("OrderSubMeta")
        self.order_sub_label.setWordWrap(True)
        title_stack.addWidget(self.order_heading_label)
        title_stack.addWidget(self.order_sub_label)
        header_row.addLayout(title_stack, 1)

        right_meta_stack = QVBoxLayout()
        right_meta_stack.setSpacing(2)
        self.order_lot_summary_label = QLabel("")
        self.order_lot_summary_label.setObjectName("OrderLotSummary")
        self.order_lot_summary_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        right_meta_stack.addWidget(self.order_lot_summary_label)

        self.btn_order_details = QPushButton(tr("intake.order_details_expand"))
        self.btn_order_details.setObjectName("LinkButton")
        self.btn_order_details.setCursor(Qt.CursorShape.PointingHandCursor)
        right_meta_stack.addWidget(self.btn_order_details, 0, Qt.AlignmentFlag.AlignRight)
        header_row.addLayout(right_meta_stack)
        order_layout.addLayout(header_row)

        # 2b. Collapsible Order & Criteria Drawer (hidden by default)
        self.details_drawer = QFrame()
        self.details_drawer.setObjectName("OrderDetailsDrawer")
        self.details_drawer.setMinimumWidth(0)
        drawer_layout = QVBoxLayout(self.details_drawer)
        drawer_layout.setContentsMargins(18, 14, 18, 14)
        drawer_layout.setSpacing(10)
        self.details_grid = KeyValueGrid(columns=3)
        drawer_layout.addWidget(self.details_grid)
        self.details_rules_label = QLabel("")
        self.details_rules_label.setObjectName("HintLabel")
        self.details_rules_label.setWordWrap(True)
        drawer_layout.addWidget(self.details_rules_label)
        self.details_drawer.setVisible(False)
        order_layout.addWidget(self.details_drawer)

        # 2c. Box QR Scan Bar inside the Order card (clean single-line without duplicate label)
        self.qr_scan_bar = QFrame()
        self.qr_scan_bar.setObjectName("BoxQrScanBar")
        self.qr_scan_bar.setMinimumWidth(0)
        qr_row = QHBoxLayout(self.qr_scan_bar)
        qr_row.setContentsMargins(16, 10, 16, 10)
        qr_row.setSpacing(12)

        qr_icon_lbl = QLabel()
        self._qr_bar_icon = qr_icon_lbl
        qr_icon_lbl.setFixedSize(24, 24)
        qr_icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        qr_icon_lbl.setPixmap(_make_qr_pixmap(22, "#1E3A8A"))
        qr_row.addWidget(qr_icon_lbl)

        self.working_on_label = QLabel("")
        self.working_on_label.setObjectName("IntakeQrLabel")
        qr_row.addWidget(self.working_on_label)

        self.scan_box_label = QLabel(tr("intake.scan_box_label"))
        self.scan_box_label.setObjectName("IntakeQrLabel")
        self.scan_box_label.setVisible(False)
        qr_row.addWidget(self.scan_box_label)

        self.scan_field = QLineEdit()
        self.scan_field.setObjectName("BoxQrScanInput")
        self.scan_field.setMinimumWidth(0)
        self.scan_field.setPlaceholderText(tr("intake.scan_box_placeholder"))
        self.scan_field.setClearButtonEnabled(True)
        qr_row.addWidget(self.scan_field, 1)

        self.btn_scan_cam = QPushButton()
        self.btn_scan_cam.setObjectName("SecondaryButton")
        self.btn_scan_cam.setIcon(QIcon(_make_qr_pixmap(18, "#1E3A8A")))
        self.btn_scan_cam.setFixedSize(40, 36)
        self.btn_scan_cam.setToolTip(tr("intake.scan_cam_tip"))
        self.btn_scan_cam.setCursor(Qt.CursorShape.PointingHandCursor)
        qr_row.addWidget(self.btn_scan_cam)
        order_layout.addWidget(self.qr_scan_bar)

        # 2d. Box List Container
        self.box_list_frame = QFrame()
        self.box_list_frame.setObjectName("BoxListContainer")
        self.box_list_frame.setMinimumWidth(0)
        box_list_outer = QVBoxLayout(self.box_list_frame)
        box_list_outer.setContentsMargins(0, 0, 0, 0)
        box_list_outer.setSpacing(0)

        table_header = QFrame()
        table_header.setObjectName("BoxListHeader")
        th_row = QHBoxLayout(table_header)
        th_row.setContentsMargins(16, 10, 16, 10)
        th_row.setSpacing(12)
        self.col_box_lbl = QLabel(tr("intake.col.box_code"))
        self.col_box_lbl.setObjectName("BoxColHeader")
        self.col_status_lbl = QLabel(tr("intake.col.status"))
        self.col_status_lbl.setObjectName("BoxColHeader")
        self.col_action_lbl = QLabel(tr("intake.col.action"))
        self.col_action_lbl.setObjectName("BoxColHeader")
        self.col_action_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        th_row.addWidget(self.col_box_lbl, 4)
        th_row.addWidget(self.col_status_lbl, 3)
        th_row.addWidget(self.col_action_lbl, 3)
        box_list_outer.addWidget(table_header)

        self._rows_holder = QWidget()
        self._rows_holder.setMinimumWidth(0)
        self._rows_layout = QVBoxLayout(self._rows_holder)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(0)
        box_list_outer.addWidget(self._rows_holder)
        order_layout.addWidget(self.box_list_frame)

        # 2e. "Xem N thùng còn lại" progressive disclosure button
        more_row = QHBoxLayout()
        more_row.addStretch()
        self.btn_show_more = QPushButton("")
        self.btn_show_more.setObjectName("ShowMoreBoxesButton")
        self.btn_show_more.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_show_more.setVisible(False)
        more_row.addWidget(self.btn_show_more)
        more_row.addStretch()
        order_layout.addLayout(more_row)

        self.order_card.setVisible(False)
        self.body.addWidget(self.order_card)
        self.body.addStretch()

    def _connect_signals(self) -> None:
        self._orders_cache: Optional[dict[str, Order]] = None
        self._orders_cache_ts: float = 0.0
        self._order_suggest_timer = QTimer(self)
        self._order_suggest_timer.setSingleShot(True)
        self._order_suggest_timer.setInterval(150)
        self._order_suggest_timer.timeout.connect(self._flush_order_suggestions)

        self.btn_continue_inspecting.clicked.connect(self.continue_inspecting_requested)
        self.order_code_field.returnPressed.connect(self._on_find_order_clicked)
        self.order_code_field.textChanged.connect(self._on_order_field_edited)
        self.btn_find_order.clicked.connect(self._on_find_order_clicked)
        self.btn_qr_scan.clicked.connect(self._on_open_quick_qr_scan)
        self.btn_scan_cam.clicked.connect(self._on_scan_cam_clicked)
        self.btn_qr_preview.clicked.connect(self._on_open_qr_demo_dialog)

        self.btn_order_details.clicked.connect(self._toggle_order_details)
        self.btn_show_more.clicked.connect(self._toggle_show_all_boxes)

        self.scan_field.returnPressed.connect(self._on_box_qr_scanned)
        self.scan_field.textEdited.connect(self._hide_error)

    def _set_order_field_text(self, value: str) -> None:
        self._setting_order_text = True
        try:
            self.order_code_field.setText(value)
        finally:
            self._setting_order_text = False

    # ------------------------------------------------------------------
    # Prefix Order Autocomplete Logic & Event Filter
    # ------------------------------------------------------------------

    def _get_orders(self, *, force_refresh: bool = False) -> dict[str, Order]:
        """Return orders using a short-lived cache so typing in the search box never stalls on DB."""
        now = time.monotonic()
        if force_refresh or self._orders_cache is None or (now - self._orders_cache_ts) > 5.0:
            self._orders_cache = self._repo.orders
            self._orders_cache_ts = now
        return self._orders_cache

    def suggest_orders(self, query: object, *, limit: int = 8) -> list[Order]:
        """Return prefix-matched orders ranked across case, accents, leading zeros, and separators."""
        if limit <= 0:
            return []
        cleaned = _strip_invisible(query)
        if not cleaned or len(cleaned) > 128:
            return []
        orders = self._get_orders()
        if _looks_like_box_qr_payload(cleaned, orders):
            return []

        q = normalize_order_query(cleaned)
        if not q or not _VALID_ORDER_QUERY_RE.match(q):
            return []
        q_alnum = _NON_ALNUM_RE.sub("", q)
        if not q_alnum:
            return []

        unique_orders: dict[str, Order] = {}
        for order in orders.values():
            norm_code = normalize_order_query(order.order_code)
            if norm_code and norm_code not in unique_orders:
                unique_orders[norm_code] = order
        all_orders = sorted(
            unique_orders.values(),
            key=lambda o: (normalize_order_query(o.order_code), o.order_code),
        )

        tier_exact: list[Order] = []
        tier_exact_prefix: list[Order] = []
        tier_zero_compressed: list[Order] = []
        tier_alnum_prefix: list[Order] = []
        tier_numeric_prefix: list[Order] = []
        tier_meta_match: list[Order] = []

        for order in all_orders:
            code_up = normalize_order_query(order.order_code)
            if code_up == q:
                tier_exact.append(order)
                continue
            if code_up.startswith(q):
                tier_exact_prefix.append(order)
                continue

            compressed = _LEADING_ZERO_PREFIX_RE.sub(r"\1\2", code_up)
            if compressed != code_up and (compressed == q or compressed.startswith(q)):
                tier_zero_compressed.append(order)
                continue

            code_alnum = _NON_ALNUM_RE.sub("", code_up)
            comp_alnum = _LEADING_ZERO_PREFIX_RE.sub(r"\1\2", code_alnum)
            if code_alnum.startswith(q_alnum) or (
                comp_alnum != code_alnum and comp_alnum.startswith(q_alnum)
            ):
                tier_alnum_prefix.append(order)
                continue

            if q.isdigit() and len(q) <= 7:
                digits = "".join(ch for ch in code_up if ch.isdigit())
                if digits:
                    digits_no_zero = digits.lstrip("0") or digits
                    if digits.startswith(q) or digits_no_zero.startswith(q):
                        tier_numeric_prefix.append(order)
                        continue

            meta_haystack = " ".join((
                normalize_order_query(order.product.name),
                normalize_order_query(order.product.code),
                normalize_order_query(order.supplier),
                code_up,
            ))
            if q in meta_haystack:
                tier_meta_match.append(order)

        combined = (
            tier_exact
            + tier_exact_prefix
            + tier_zero_compressed
            + tier_alnum_prefix
            + tier_numeric_prefix
            + tier_meta_match
        )
        return combined[:limit]

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 — Qt override
        if watched is self.order_code_field:
            if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
                key = event.key()
                if key == Qt.Key.Key_Down:
                    if self._suggest_popup.isVisible():
                        self._suggest_popup.move_selection(1)
                    else:
                        text = self.order_code_field.text()
                        matches = (
                            self.suggest_orders(text)
                            if _strip_invisible(text)
                            else sorted(
                                self._repo.orders.values(),
                                key=lambda o: normalize_order_query(o.order_code),
                            )[:8]
                        )
                        self._suggest_popup.show_suggestions(matches)
                    return True
                if key == Qt.Key.Key_Up and self._suggest_popup.isVisible():
                    self._suggest_popup.move_selection(-1)
                    return True
                if key == Qt.Key.Key_Escape and self._suggest_popup.isVisible():
                    self._suggest_popup.hide()
                    return True
                if key == Qt.Key.Key_Tab and self._suggest_popup.isVisible():
                    picked = self._suggest_popup.current_order_code()
                    if picked:
                        self._set_order_field_text(picked)
                        self._suggest_popup.hide()
                        return True
                if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._suggest_popup.isVisible():
                    picked = self._suggest_popup.current_order_code()
                    self._suggest_popup.hide()
                    if picked:
                        self._on_head_smart_picked(picked)
                        return True
            elif event.type() == QEvent.Type.MouseButtonPress:
                text = self.order_code_field.text()
                norm = normalize_order_query(text)
                if norm and (
                    self._order is None or normalize_order_query(self._order.order_code) != norm
                ):
                    QTimer.singleShot(0, lambda: self._refresh_popup_for_current_text())
            elif event.type() == QEvent.Type.FocusOut:
                QTimer.singleShot(80, self._suggest_popup.hide)
        return super().eventFilter(watched, event)

    def _refresh_popup_for_current_text(self) -> None:
        if not self.order_code_field.hasFocus():
            return
        matches = self.suggest_orders(self.order_code_field.text())
        if matches:
            self._suggest_popup.show_suggestions(matches)

    def _on_order_field_edited(self, text: str) -> None:
        if self._setting_order_text:
            return
        self._hide_error()
        if not _strip_invisible(text):
            self._order_suggest_timer.stop()
            self._suggest_popup.hide()
            return
        self._order_suggest_timer.start()

    def _flush_order_suggestions(self) -> None:
        if not self.order_code_field.hasFocus():
            return
        matches = self.suggest_orders(self.order_code_field.text())
        if matches:
            self._suggest_popup.show_suggestions(matches)
        else:
            self._suggest_popup.hide()

    def _on_head_smart_picked(self, order_code: str) -> None:
        self._suggest_popup.hide()
        self._set_order_field_text(order_code)
        self.load_order(order_code)

    # ------------------------------------------------------------------
    # Localization
    # ------------------------------------------------------------------

    def retranslate_ui(self, _lang: str = "") -> None:
        self.title_label.setText(tr("intake.title"))
        self.order_code_label.setText(tr("intake.order_code_label"))
        self.order_code_field.setPlaceholderText(tr("intake.order_placeholder"))
        self.btn_find_order.setText(tr("intake.find_order_btn"))
        self.btn_qr_scan.setText(tr("intake.qr_scan_btn"))
        self.btn_qr_preview.setText(tr("intake.qr_demo_btn"))
        self.scan_box_label.setText(tr("intake.scan_box_label"))
        self.scan_field.setPlaceholderText(tr("intake.scan_box_placeholder"))
        self.btn_scan_cam.setToolTip(tr("intake.scan_cam_tip"))
        self.col_box_lbl.setText(tr("intake.col.box_code"))
        self.col_status_lbl.setText(tr("intake.col.status"))
        self.col_action_lbl.setText(tr("intake.col.action"))
        self._refresh_active_session_ui()
        self._suggest_popup.header_lbl.setText(tr("intake.head_smart_header"))
        if self._suggest_popup.isVisible() and self._suggest_popup.orders:
            self._suggest_popup.show_suggestions(self._suggest_popup.orders)
        self._sync_scaled_buttons()
        if self._order is not None:
            self._render_order_card(self._order)

    def _sync_scaled_buttons(self) -> None:
        f_btn = QFont("Inter")
        f_btn.setPixelSize(13)
        f_btn.setWeight(QFont.Weight.Bold)
        fm = QFontMetrics(f_btn)
        self.btn_continue_inspecting.setMinimumWidth(
            max(200, fm.horizontalAdvance(self.btn_continue_inspecting.text()) + 52)
        )
        self.btn_find_order.setMinimumWidth(max(96, fm.horizontalAdvance(self.btn_find_order.text()) + 38))
        self.btn_qr_scan.setMinimumWidth(max(104, fm.horizontalAdvance(self.btn_qr_scan.text()) + 54))
        self.btn_qr_preview.setMinimumWidth(max(96, fm.horizontalAdvance(self.btn_qr_preview.text()) + 38))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def current_box_code(self) -> Optional[BoxCode]:
        return self._box_code

    @property
    def current_order(self) -> Optional[Order]:
        return self._order

    def reset_form(self) -> None:
        self._suggest_popup.hide()
        self._box_code = None
        self._scanned_box_code = None
        self._order = None
        self._expanded_boxes.clear()
        self._show_all_boxes = False
        self._details_open = False
        self._starting_session = False
        self._last_hw_scan_code = ""
        self._last_hw_scan_ts = 0.0
        self.scan_field.clear()
        self._set_order_field_text("")
        self._hide_error()
        self._refresh_active_session_ui()
        if self._active_session is not None:
            self._load_order_object(
                self._active_session.order,
                expand_box=self._active_session.box_code.box_number,
            )
        else:
            self.order_card.setVisible(False)
            self.order_context_changed.emit()
            QTimer.singleShot(0, self.order_code_field.setFocus)

    def clear_loaded_order(self) -> None:
        """Close the currently displayed Order card while keeping any active session banner."""
        self._suggest_popup.hide()
        self._box_code = None
        self._scanned_box_code = None
        self._order = None
        self._expanded_boxes.clear()
        self._show_all_boxes = False
        self._details_open = False
        self.scan_field.clear()
        self._set_order_field_text("")
        self._hide_error()
        self.order_card.setVisible(False)
        self.order_context_changed.emit()
        QTimer.singleShot(0, self.order_code_field.setFocus)

    def _refresh_active_session_ui(self) -> None:
        session = self._active_session
        has_active = session is not None
        self.unfinished_session_label.setVisible(has_active)
        self.btn_continue_inspecting.setVisible(has_active)
        if session is not None:
            self.unfinished_session_label.setText(
                tr("intake.unfinished_session_hint", box=session.box_code.text)
            )
            self.btn_continue_inspecting.setText(tr("intake.continue_inspecting_btn"))
            self.btn_continue_inspecting.setToolTip(
                tr(
                    "intake.continue_inspecting_tooltip",
                    session=session.session_id,
                    box=session.box_code.text,
                    product=session.product.name,
                )
            )
        else:
            self.unfinished_session_label.clear()
            self.btn_continue_inspecting.setToolTip("")

    def set_active_session(self, session: Optional[InspectionSession]) -> None:
        """Sync active in-progress session state and highlight its box row."""
        self._active_session = session
        self._refresh_active_session_ui()
        if session is not None:
            if self._order is None or self._order.order_code == session.order.order_code:
                self._load_order_object(session.order, expand_box=session.box_code.box_number)
                return
        if self._order is not None:
            self._render_order_card(self._order)

    def refresh_catalog_data(self) -> None:
        orders = self._get_orders(force_refresh=True)
        if self._order is not None:
            refreshed = _find_exact_order(orders, self._order.order_code)
            if refreshed is not None:
                self._order = refreshed
                self._render_order_card(refreshed)

    def load_order(self, order_code_text: str) -> bool:
        """Search & open an Order by ``order_code_text`` (or auto-resolve if a Box QR was scanned)."""
        self._suggest_popup.hide()
        cleaned = _strip_invisible(order_code_text)
        if not cleaned:
            self._show_error(tr("intake.err_empty_order"), code="ERR_EMPTY_CODE")
            return False

        orders = self._repo.orders
        # Shortcut: if operator scanned a crate's QR into the Order search field, auto-fill & load Order!
        if _looks_like_box_qr_payload(cleaned, orders):
            return self.load_code(cleaned, auto_open_session=False)

        raw = normalize_order_query(cleaned)
        order = _find_exact_order(orders, raw)
        if order is None:
            # Check unique separator-agnostic exact match (e.g. "dh-101" -> "DH101")
            raw_alnum = _NON_ALNUM_RE.sub("", raw)
            if raw_alnum:
                alnum_exact = [
                    o
                    for o in orders.values()
                    if _NON_ALNUM_RE.sub("", normalize_order_query(o.order_code)) == raw_alnum
                ]
                if len(alnum_exact) == 1:
                    order = alnum_exact[0]

        if order is None:
            matches = self.suggest_orders(cleaned)
            if len(matches) == 1:
                order = matches[0]
            else:
                avail = ", ".join(sorted(o.order_code for o in orders.values())) or "—"
                self._show_error(
                    tr("intake.err_order_not_found", code=raw or cleaned, avail=avail),
                    code="ERR_ORDER_NOT_FOUND",
                )
                self.order_card.setVisible(False)
                self._order = None
                self._box_code = None
                self._scanned_box_code = None
                self.order_context_changed.emit()
                return False

        self._hide_error()
        self._scanned_box_code = None
        self.scan_field.clear()
        active_box_no: Optional[int] = None
        if self._active_session is not None and self._active_session.order.order_code == order.order_code:
            active_box_no = self._active_session.box_code.box_number
        self._load_order_object(order, expand_box=active_box_no)
        QTimer.singleShot(0, self.scan_field.setFocus)
        return True

    def lookup_by_order_code(self, order_code_text: str, box_number: Optional[int] = None) -> bool:
        cleaned = _strip_invisible(order_code_text)
        if not cleaned.upper().startswith("AGS:") and _BARE_BOX_RE.match(cleaned.upper()):
            return self.load_code(f"AGS:{cleaned.upper()}", auto_open_session=False)
        ok = self.load_order(order_code_text)
        if ok and box_number is not None and self._order is not None:
            if 1 <= box_number <= self._order.total_boxes:
                self._box_code = BoxCode(self._order.order_code, box_number, self._order.total_boxes)
                self._expanded_boxes.add(box_number)
                self._render_order_card(self._order)
        return ok

    def load_code(self, text: str, *, auto_open_session: bool = False) -> bool:
        """Resolve a box QR string, auto-fill & display its Order, and highlight that box.

        By default ``auto_open_session=False`` so scanning a QR code does NOT immediately
        switch to the Camera Feed — the operator triggers inspection manually via the row button.
        """
        self._suggest_popup.hide()
        self._starting_session = False
        cleaned = _strip_invisible(text)
        if not cleaned:
            err_code, err_msg = classify_intake_error(str(text or ""), "")
            self._show_error(err_msg, code=err_code)
            return False

        normalized_payload = self._expand_short_box_input(cleaned)
        try:
            box_code, resolved_order = self._repo.resolve_box(normalized_payload)
        except ValueError as exc:
            err_code, err_msg = classify_intake_error(cleaned, str(exc))
            self._show_error(err_msg, code=err_code)
            return False

        self._hide_error()
        self._box_code = box_code
        self._scanned_box_code = box_code
        self._set_order_field_text(resolved_order.order_code)
        self.scan_field.setText(box_code.text)
        self._load_order_object(resolved_order, expand_box=box_code.box_number)

        if resolved_order.sampled_boxes is not None and box_code.box_number not in resolved_order.sampled_boxes:
            width = max(2, len(str(resolved_order.total_boxes)))
            if not resolved_order.sampled_boxes:
                msg = (
                    f"[ERR_PLAN_NOT_LOCKED] Order {resolved_order.order_code} does not have a locked "
                    "sampling plan yet — no boxes can be inspected."
                )
                err_code = "ERR_PLAN_NOT_LOCKED"
            else:
                sampled_txt = ", ".join(f"{n:0{width}d}" for n in resolved_order.sampled_boxes)
                msg = (
                    f"[ERR_BOX_NOT_SAMPLED] Box {box_code.box_number:0{width}d}/{box_code.total_boxes:0{width}d} "
                    f"is NOT in the locked AQL sample for {resolved_order.order_code}. "
                    f"Only sampled boxes ({sampled_txt}) can be inspected."
                )
                err_code = "ERR_BOX_NOT_SAMPLED"
            self._show_error(msg, code=err_code)
            return True

        if auto_open_session:
            self.scan_field.clear()
            if self._active_session is not None and self._active_session.box_code == box_code:
                self.resume_requested.emit()
            else:
                self._request_start_box(box_code)
        return True

    # ------------------------------------------------------------------
    # Internal helpers & Rendering
    # ------------------------------------------------------------------

    def _expand_short_box_input(self, raw: str) -> str:
        """Allow scanning full ``AGS:...``, UUID ``scan_token``, ``<ORDER>-<BOX>``, or ``<BOX>``."""
        cleaned = re.sub(r"\s+", "", _strip_invisible(raw))
        upper = cleaned.upper()
        if self._order is not None and upper.isdigit():
            box_no = int(upper)
            if 1 <= box_no <= self._order.total_boxes:
                return BoxCode(self._order.order_code, box_no, self._order.total_boxes).text
        m = _ORDER_DASH_BOX_RE.match(upper)
        if m:
            ord_code = m.group("order")
            box_no = int(m.group("box"))
            target_order = _find_exact_order(self._repo.orders, ord_code)
            if target_order is not None and 1 <= box_no <= target_order.total_boxes:
                return BoxCode(target_order.order_code, box_no, target_order.total_boxes).text
        return cleaned

    def _load_order_object(self, order: Order, *, expand_box: Optional[int] = None) -> None:
        same_order = self._order is not None and self._order.order_code == order.order_code
        self._order = order
        self._set_order_field_text(order.order_code)
        if not same_order:
            self._expanded_boxes.clear()
            self._show_all_boxes = False
            self._details_open = False
        if expand_box is not None:
            self._expanded_boxes.add(expand_box)
            if expand_box > self._INITIAL_VISIBLE_BOXES:
                self._show_all_boxes = True
        self._render_order_card(order)
        self.order_card.setVisible(True)
        if not same_order:
            self.order_context_changed.emit()

    def _records_by_box_for_order(self, order: Order) -> dict[BoxCode, list[InspectionRecord]]:
        """Fetch records once and group them by ``BoxCode`` for ``order`` to avoid N+1 DB queries."""
        grouped: dict[BoxCode, list[InspectionRecord]] = {}
        for record in self._repo.records:
            if record.session.order.order_code == order.order_code:
                grouped.setdefault(record.session.box_code, []).append(record)
        return grouped

    def _box_state_info(
        self,
        order: Order,
        box_code: BoxCode,
        *,
        records_by_box: Optional[dict[BoxCode, list[InspectionRecord]]] = None,
    ) -> tuple[str, str, bool, bool]:
        """Return ``(state_key, session_id_text, has_history, can_start)`` for ``box_code``."""
        prior = (
            records_by_box.get(box_code, [])
            if records_by_box is not None
            else self._repo.records_for_box(box_code)
        )
        has_history = len(prior) > 0
        is_sampled = order.sampled_boxes is None or box_code.box_number in order.sampled_boxes

        if self._active_session is not None and self._active_session.box_code == box_code:
            return ("in_progress", self._active_session.session_id, has_history, False)

        if not prior:
            if not is_sampled:
                return ("not_sampled", "", False, False)
            return ("uninspected", "", False, True)

        latest = sorted(prior, key=lambda r: r.session.started_at)[-1]
        sid = latest.session_id
        if latest.status == SessionStatus.IN_PROGRESS:
            # A stored draft that is not the session open on this workstation.
            return ("draft_locked", sid, True, False)
        if latest.status == SessionStatus.PENDING_REVIEW or latest.review is None:
            return ("pending", sid, True, False)
        if latest.review.decision == ReviewerDecision.RE_INSPECT:
            return ("reinspect", sid, True, is_sampled)
        if latest.review.decision == ReviewerDecision.PASS:
            return ("passed", sid, True, False)
        return ("failed", sid, True, False)

    def _render_order_card(self, order: Order) -> None:
        product = order.product
        self.order_heading_label.setText(tr("intake.order_heading", code=order.order_code))
        self.working_on_label.setText(tr("intake.working_on", order=order.order_code))
        self.order_sub_label.setText(f"{order.supplier}  ·  {product.name}")

        if order.expected_quantity is not None:
            self.order_lot_summary_label.setText(
                tr("intake.lot_boxes_and_qty", boxes=order.total_boxes, qty=order.expected_quantity)
            )
        else:
            self.order_lot_summary_label.setText(
                tr("intake.lot_boxes_only", boxes=order.total_boxes)
            )

        self.btn_order_details.setText(
            tr("intake.order_details_collapse" if self._details_open else "intake.order_details_expand")
        )
        self.details_drawer.setVisible(self._details_open)
        if self._details_open:
            progress_txt = self._order_progress_text(order.order_code)
            detail_items = [
                (tr("intake.detail.category"), product.category),
                (tr("intake.detail.product"), f"{product.name} ({product.code})"),
                (tr("intake.detail.progress"), progress_txt),
            ]
            if order.sampled_boxes is not None:
                detail_items.append((tr("intake.detail.sample_boxes"), _format_sampled_boxes(order)))
            self.details_grid.set_items(detail_items)
            self.details_rules_label.setText("  ·  ".join(describe_rules(product)))

        # Clear existing box rows
        while self._rows_layout.count():
            w = self._rows_layout.takeAt(0).widget()
            if w is not None:
                w.hide()
                w.deleteLater()

        total = max(1, order.total_boxes)
        visible_count = total if self._show_all_boxes else min(total, self._INITIAL_VISIBLE_BOXES)
        records_by_box = self._records_by_box_for_order(order)

        for box_no in range(1, visible_count + 1):
            bc = BoxCode(order.order_code, box_no, total)
            state_key, sid_txt, has_hist, can_start = self._box_state_info(
                order, bc, records_by_box=records_by_box
            )
            is_scanned = self._scanned_box_code is not None and self._scanned_box_code == bc
            is_active_row = self._active_session is not None and self._active_session.box_code == bc
            row_widget = _BoxRowWidget(
                box_code=bc,
                state_key=state_key,
                expanded=(box_no in self._expanded_boxes),
                is_scanned=is_scanned,
                session_id_text=sid_txt,
                has_history=has_hist,
                can_start=can_start,
                is_active_session=is_active_row,
                parent=self._rows_holder,
            )
            row_widget.toggle_requested.connect(self._on_toggle_box_row)
            row_widget.start_requested.connect(self._request_start_box)
            row_widget.resume_requested.connect(self.resume_requested)
            row_widget.history_requested.connect(self.history_requested)
            self._rows_layout.addWidget(row_widget)

        remaining = max(0, total - self._INITIAL_VISIBLE_BOXES)
        if remaining > 0:
            self.btn_show_more.setVisible(True)
            self.btn_show_more.setText(
                tr("intake.show_less_boxes")
                if self._show_all_boxes
                else tr("intake.show_more_boxes", n=remaining)
            )
        else:
            self.btn_show_more.setVisible(False)

    def _order_progress_text(self, order_code: str) -> str:
        summaries = (
            self._repo.sample_progress()
            if hasattr(self._repo, "sample_progress")
            else self._repo.order_summaries()
        )
        for summary in summaries:
            if summary.order.order_code == order_code:
                return summary.text
        return "0 inspected"

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    def _on_find_order_clicked(self) -> None:
        text = self.order_code_field.text()
        cleaned = _strip_invisible(text)
        if cleaned:
            orders = self._repo.orders
            if (
                not _looks_like_box_qr_payload(cleaned, orders)
                and _find_exact_order(orders, cleaned) is None
            ):
                matches = self.suggest_orders(cleaned)
                if len(matches) > 1 and self.isVisible():
                    self._hide_error()
                    self.order_code_field.setFocus()
                    self._suggest_popup.show_suggestions(matches)
                    return
        self._suggest_popup.hide()
        self.load_order(text)

    def _is_box_payload(self, text: str) -> bool:
        """Scan filter: a crate label, not some other QR (e.g. a web link) seen by the camera."""
        return "://" not in text and _looks_like_box_qr_payload(text, self._repo.orders)

    def _run_scan_dialog(self) -> str:
        """Show the camera / import-from-file scan dialog; return the scanned text ('' if cancelled)."""
        self._suggest_popup.hide()
        dialog = QrScanDialog(parent=self, is_demo=self._is_demo, payload_filter=self._is_box_payload)
        dialog.open_demo_requested.connect(self._on_open_qr_demo_dialog)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        payload = dialog.payload if accepted else ""
        dialog.deleteLater()
        return payload

    def _on_open_quick_qr_scan(self) -> None:
        """Top "QR Scan" button: opens the order that contains the scanned box (any order)."""
        payload = self._run_scan_dialog()
        if payload:
            self.load_code(payload, auto_open_session=False)

    def _on_scan_cam_clicked(self) -> None:
        """Camera button in the order card: keep scanning boxes of the order being worked on."""
        payload = self._run_scan_dialog()
        if payload:
            self.scan_in_current_order(payload)

    def _current_order_complete(self) -> bool:
        """True when every sampled box of the loaded order has been inspected (pending, passed or failed)."""
        order = self._order
        if order is None or not order.sampled_boxes:
            return False
        records_by_box = self._records_by_box_for_order(order)
        for number in order.sampled_boxes:
            state = self._box_state_info(
                order,
                BoxCode(order.order_code, number, order.total_boxes),
                records_by_box=records_by_box,
            )[0]
            if state in ("uninspected", "reinspect", "in_progress", "draft_locked"):
                return False
        return True

    def _confirm_switch_order(self, current_code: str, new_code: str) -> bool:
        """Ask whether to leave the current order for the order of a scanned box (default: stay)."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(tr("intake.switch_order.title"))
        box.setText(tr("intake.switch_order.text", new=new_code, current=current_code))
        switch_btn = box.addButton(tr("intake.switch_order.switch", new=new_code), QMessageBox.ButtonRole.AcceptRole)
        stay_btn = box.addButton(tr("intake.switch_order.stay", current=current_code), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(stay_btn)
        box.exec()
        return box.clickedButton() is switch_btn

    def scan_in_current_order(self, raw: str) -> bool:
        """Scan a box while an order is open.

        A box of the same order is simply selected. A box of another order asks before switching,
        unless the current order has no sampled box left to inspect (then it switches directly).
        Returns False when the scan was declined or could not be resolved.
        """
        if self._order is None:
            return self.load_code(raw, auto_open_session=False)
        cleaned = _strip_invisible(raw)
        try:
            _box, resolved = self._repo.resolve_box(self._expand_short_box_input(cleaned))
        except ValueError:
            return self.load_code(raw, auto_open_session=False)   # shows the usual scan error
        current_code = self._order.order_code
        if (
            resolved.order_code != current_code
            and not self._current_order_complete()
            and not self._confirm_switch_order(current_code, resolved.order_code)
        ):
            self.scan_field.clear()
            self.scan_field.setFocus()
            return False
        return self.load_code(raw, auto_open_session=False)

    def _on_open_qr_demo_dialog(self) -> None:
        """Open QR / Barcode generator & USB scanner simulator (available in ``--demo`` mode)."""
        self._suggest_popup.hide()
        initial = ""
        if self._box_code is not None:
            initial = self._box_code.text
        elif self._order is not None:
            initial = BoxCode(self._order.order_code, 1, self._order.total_boxes).text
        dialog = QrLabelDialog(self._repo, initial_code=initial, parent=self)
        dialog.code_scanned.connect(self._on_simulated_qr_scan)
        dialog.exec()
        dialog.deleteLater()

    def _on_simulated_qr_scan(self, payload: str) -> None:
        self.load_code(payload, auto_open_session=False)

    def _toggle_order_details(self) -> None:
        self._details_open = not self._details_open
        if self._order is not None:
            self._render_order_card(self._order)

    def _toggle_show_all_boxes(self) -> None:
        self._show_all_boxes = not self._show_all_boxes
        if self._order is not None:
            self._render_order_card(self._order)

    def _on_toggle_box_row(self, box_number: int) -> None:
        if box_number in self._expanded_boxes:
            self._expanded_boxes.discard(box_number)
        else:
            self._expanded_boxes.add(box_number)
        if self._order is not None:
            self._box_code = BoxCode(self._order.order_code, box_number, self._order.total_boxes)
            self._render_order_card(self._order)

    def _on_box_qr_scanned(self) -> None:
        raw = self.scan_field.text()
        normalized = raw.strip().upper()
        now = time.monotonic()
        if (
            normalized
            and normalized == self._last_hw_scan_code
            and (now - self._last_hw_scan_ts) < self._SCAN_DEBOUNCE_S
        ):
            self.suppressed_scan_bounces += 1
            return
        self._last_hw_scan_code = normalized
        self._last_hw_scan_ts = now
        # Do NOT auto-switch to Camera Feed — load Order & select box, require manual button click
        self.scan_in_current_order(raw)

    def _request_start_box(self, box_code: BoxCode) -> None:
        if self._starting_session or self._order is None:
            return
        if self._active_session is not None and self._active_session.box_code == box_code:
            self.resume_requested.emit()
            return
        state_key, sid_txt, _has_hist, can_start = self._box_state_info(self._order, box_code)
        if not can_start:
            if state_key == "not_sampled":
                width = max(2, len(str(self._order.total_boxes)))
                sampled_txt = ", ".join(
                    f"{n:0{width}d}" for n in (self._order.sampled_boxes or ())
                ) or "none"
                self._show_error(
                    f"[ERR_BOX_NOT_SAMPLED] Box {box_code.box_number:0{width}d}/{box_code.total_boxes:0{width}d} "
                    f"is NOT in the locked AQL sample for {self._order.order_code} "
                    f"(sampled boxes: {sampled_txt}).",
                    code="ERR_BOX_NOT_SAMPLED",
                )
            elif state_key in ("passed", "failed"):
                self._show_error(
                    f"[ERR_BOX_RESOLVED] Box {box_code.text} already completed ({sid_txt}).",
                    code="ERR_BOX_RESOLVED",
                )
            else:
                self._show_error(
                    f"[ERR_SESSION_ALREADY_OPEN] Box {box_code.text} already has session {sid_txt}.",
                    code="ERR_SESSION_ALREADY_OPEN",
                )
            return
        self._starting_session = True
        self._box_code = box_code
        try:
            self.session_requested.emit(box_code, self._order, "")
        finally:
            self._starting_session = False

    def _show_error(self, message: str, code: str = "ERR_INVALID_FORMAT") -> None:
        self.last_error_code = code
        self.error_label.setText(f"⚠   {message}")
        self.error_label.setVisible(True)

    def _hide_error(self) -> None:
        self.last_error_code = None
        self.error_label.setVisible(False)

    def _sync_search_layout(self, *, force: bool = False) -> None:
        vw = self.scroll.viewport().width()
        win = self.window()
        win_w = win.width() if (win is not None and win is not self and win.width() > 0) else (vw + 248)
        two_rows = (0 < vw < 820) or (0 < win_w < 1100)
        if not force and two_rows == self._search_two_rows:
            return
        self._search_two_rows = two_rows
        self._search_grid.removeWidget(self._search_input_group)
        self._search_grid.removeWidget(self._search_qr_group)
        if two_rows:
            self._search_grid.addWidget(self._search_input_group, 0, 0)
            self._search_grid.addWidget(self._search_qr_group, 1, 0)
            self._search_grid.setColumnStretch(0, 1)
            self._search_grid.setColumnStretch(1, 0)
        else:
            self._search_grid.addWidget(self._search_input_group, 0, 0)
            self._search_grid.addWidget(self._search_qr_group, 0, 1)
            self._search_grid.setColumnStretch(0, 1)
            self._search_grid.setColumnStretch(1, 0)

    def _sync_theme_icons(self, active_theme: str = "") -> None:
        is_dark = active_theme == "dark"
        search_col = "#E2E8F0" if is_dark else "#0F172A"
        qr_col = "#7DD3FC" if is_dark else "#1E3A8A"
        cube_col = "#38BDF8" if is_dark else "#1D4ED8"
        self.search_icon_label.setPixmap(_make_search_pixmap(20, search_col))
        self.btn_qr_scan.setIcon(QIcon(_make_qr_pixmap(18, qr_col)))
        self._order_cube_icon.setPixmap(_make_cube_pixmap(28, cube_col))
        self._qr_bar_icon.setPixmap(_make_qr_pixmap(22, qr_col))
        self.btn_scan_cam.setIcon(QIcon(_make_qr_pixmap(18, qr_col)))

    def resizeEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().resizeEvent(event)
        self._sync_search_layout()

    def hideEvent(self, event) -> None:  # noqa: N802 — Qt override
        self._suggest_popup.hide()
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().showEvent(event)
        self._sync_search_layout()
        self.refresh_catalog_data()
        target_focus = self.scan_field if self._order is not None else self.order_code_field
        QTimer.singleShot(0, target_focus.setFocus)
