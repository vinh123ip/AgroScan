
from datetime import datetime
import os
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QPropertyAnimation, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QFontMetrics, QGuiApplication, QIcon, QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from agroscan.models.inspection_models import (
    BoxCode,
    InspectionRecord,
    InspectionSession,
    Order,
)
from agroscan.models.user_models import AuthSession, User
from agroscan.services.i18n import get_language, language_manager, set_language, tr
from agroscan.services.app_settings import AppSettings
from agroscan.ui.theme import theme_manager
from agroscan.services.evidence_service import configure_evidence_storage
from agroscan.services.mock_auth import MockAuthService
from agroscan.services.mock_repository import MockRepository
from agroscan.services.postgres_repository import PostgresRepository
from agroscan.ui.components.loading_screen import LoadingScreen
from agroscan.ui.components.page_layout import install_no_wheel_filter
from agroscan.ui.navigation import (
    PAGE_SPECS,
    NavSection,
    PageKey,
    can_access,
    get_spec,
    sidebar_specs,
)
from agroscan.ui.pages.assessment_result_page import AssessmentResultPage
from agroscan.ui.pages.box_intake_page import BoxIntakePage, classify_intake_error
from agroscan.ui.pages.catalog_page import CatalogPage
from agroscan.ui.pages.dashboard_page import DashboardPage
from agroscan.ui.pages.data_import_page import DataImportPage
from agroscan.ui.pages.inspection_history_page import InspectionHistoryPage
from agroscan.ui.pages.live_inspection_page import LiveInspectionPage
from agroscan.ui.pages.placeholder_page import PlaceholderPage
from agroscan.ui.pages.reports_page import ReportsPage
from agroscan.ui.pages.review_queue_page import ReviewQueuePage
from agroscan.ui.pages.settings_page import SettingsPage
from agroscan.ui.pages.users_page import UsersPage


_PLACEHOLDERS: dict[PageKey, tuple[str, list[str]]] = {
    PageKey.INSPECTION_HISTORY: (
        "Search past inspection sessions by box code, date, and product.",
        [
            "Search and filter by box code, order, product, status, and date range",
            "Session detail view with evidence images and reviewer decision",
            "Full re-inspection history per box",
        ],
    ),
    PageKey.REPORTS: (
        "Inspection statistics, order-level summaries, and exports.",
        [
            "Order-level aggregation, e.g. \"8/10 boxes passed, 1 pending, 1 failed\"",
            "Daily outcome charts and quality ratios",
            "PDF and Excel export using unified filter criteria",
        ],
    ),
    PageKey.DATA_IMPORT: (
        "Import orders, products, inspection criteria, and users.",
        [
            "Excel (.xlsx) and CSV import with downloadable templates",
            "Row-level validation report prior to database commit",
            "PDF data extraction via the Qwen-VL service",
        ],
    ),
    PageKey.USERS: (
        "Manage user accounts and role assignments.",
        [
            "Admin, Inspector, and Reviewer account management",
            "Account activation and status control",
        ],
    ),
}


def _account_initials(user: User) -> str:
    raw = (user.display_name or user.username or "?").strip()
    parts = [p for p in raw.split() if p]
    if len(parts) >= 2:
        return (parts[0][0] + parts[-1][0]).upper()
    letters = [ch for ch in raw if ch.isalpha()]
    if len(letters) >= 2:
        return (letters[0] + letters[1]).upper()
    return raw[:2].upper()


def _make_help_icon(color_hex: str = "#334155") -> QIcon:
    pixmap = QPixmap(48, 48)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(2.0)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(
        QColor(color_hex),
        1.8,
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.RoundCap,
        Qt.PenJoinStyle.RoundJoin,
    )
    painter.setPen(pen)
    painter.drawEllipse(QRectF(3.0, 3.0, 18.0, 18.0))
    q_font = QFont("Inter")
    q_font.setPixelSize(13)
    q_font.setWeight(QFont.Weight.Bold)
    painter.setFont(q_font)
    painter.drawText(QRectF(3.0, 3.0, 18.0, 18.0), Qt.AlignmentFlag.AlignCenter, "?")
    painter.end()
    return QIcon(pixmap)


_PAGE_HELP_CONTENT: dict[PageKey, dict[str, tuple[list[str], list[tuple[str, str]]]]] = {
    PageKey.DASHBOARD: {
        "en": (
            [
                "Overview of today's inspected boxes, review status breakdown, 7-day outcome trends, and sampling progress.",
                "Scroll down to view full Order Progress & Recent Activity tables.",
            ],
            [],
        ),
        "vi": (
            [
                "Tổng quan số hộp kiểm định hôm nay, phân bổ trạng thái duyệt, xu hướng 7 ngày và tiến độ lấy mẫu.",
                "Cuộn xuống để xem đầy đủ bảng Tiến độ đơn hàng và Hoạt động gần đây.",
            ],
            [],
        ),
    },
    PageKey.BOX_INTAKE: {
        "en": (
            [
                "Type an order prefix (e.g. DH1) for instant autocomplete, or click QR Scan to scan a crate QR label.",
                "Scanning a crate QR highlights its row without jumping immediately — click Start/Resume Inspection when ready.",
            ],
            [
                ("Enter", "Search order or confirm selected autocomplete row"),
                ("↑ / ↓", "Navigate matching order suggestions"),
            ],
        ),
        "vi": (
            [
                "Nhập đầu mã đơn (VD: DH1) để gợi ý nhanh hoặc bấm Quét QR để quét nhãn trên thùng hàng.",
                "Quét QR sẽ chọn sẵn dòng thùng để kiểm tra thông tin — bấm Bắt đầu / Tiếp tục kiểm định khi sẵn sàng.",
            ],
            [
                ("Enter", "Tìm đơn hàng hoặc chọn dòng gợi ý"),
                ("↑ / ↓", "Di chuyển danh sách gợi ý đơn hàng"),
            ],
        ),
    },
    PageKey.LIVE_INSPECTION: {
        "en": (
            [
                "Select Physical Camera, Simulation Feed, or Import an image onto the inspection viewport.",
                "Tag required box views (Top, Left, Right, Bottom) and use Sub-Batches when inspecting multi-layer crates.",
                "Scan the next box QR directly in 'Next Box' to submit the current box and open the next one continuously.",
            ],
            [
                ("F5", "Capture Evidence image for active side & batch"),
                ("Enter", "Submit Next Box QR scan (when Next Box input is focused)"),
            ],
        ),
        "vi": (
            [
                "Chọn Camera vật lý, Luồng mô phỏng (Simulation) hoặc Nhập ảnh tĩnh lên khung kiểm định.",
                "Gắn nhãn các góc chụp (Trên, Trái, Phải, Đáy) và dùng Batch phụ khi kiểm tra thùng nhiều lớp.",
                "Quét mã QR thùng kế tiếp tại ô 'Next Box' để nộp nhanh thùng hiện tại và mở liên tục thùng mới.",
            ],
            [
                ("F5", "Chụp ảnh bằng chứng cho góc & batch đang chọn"),
                ("Enter", "Xác nhận mã QR thùng tiếp theo"),
            ],
        ),
    },
    PageKey.ASSESSMENT_RESULT: {
        "en": (
            [
                "Review the rule-engine AI recommendation and per-class defect ratios before sending to the review queue.",
                "Click 'More details' in Session Summary to inspect lot manifest & secondary metadata.",
            ],
            [("Enter", "Scan next box QR to auto-submit current box")],
        ),
        "vi": (
            [
                "Kiểm tra đề xuất của AI và tỷ lệ lỗi từng phân lớp trước khi gửi sang hàng đợi phê duyệt.",
                "Bấm 'Chi tiết khác' trong Thông tin phiên để xem thêm thông tin lô & siêu dữ liệu phụ.",
            ],
            [("Enter", "Quét QR thùng kế tiếp để tự động gửi duyệt thùng hiện tại")],
        ),
    },
    PageKey.REVIEW_QUEUE: {
        "en": (
            [
                "Pending sessions are ordered oldest-first so priority crates are reviewed without delay.",
                "A written reason is mandatory when overriding the AI recommendation or requesting Re-inspect.",
                "Use 'Open lot signing →' at the bottom-left to finalize and digitally sign a completed lot (RSA-PSS/SHA-256).",
            ],
            [
                ("Ctrl+1", "Approve box (Pass)"),
                ("Ctrl+2", "Reject box (Fail)"),
                ("Ctrl+3", "Send box back for Re-inspection"),
            ],
        ),
        "vi": (
            [
                "Các phiên chờ duyệt được xếp cũ nhất lên trước để xử lý đúng thứ tự ưu tiên.",
                "Bắt buộc nhập lý do khi quyết định khác đề xuất AI hoặc yêu cầu Kiểm tra lại.",
                "Dùng nút 'Mở ký lô →' góc dưới trái để chốt lô và ký số RSA-PSS/SHA-256.",
            ],
            [
                ("Ctrl+1", "Phê duyệt Đạt chuẩn (Pass)"),
                ("Ctrl+2", "Từ chối Không đạt (Fail)"),
                ("Ctrl+3", "Yêu cầu Kiểm tra lại (Re-inspect)"),
            ],
        ),
    },
    PageKey.INSPECTION_HISTORY: {
        "en": (
            [
                "Filter sessions by Box Code, Session ID, Product, Status, Outcome, Version mode, or Date range.",
                "Select any session row to inspect its version comparison, evidence thumbnails, audit trail, and attributed notes.",
            ],
            [],
        ),
        "vi": (
            [
                "Lọc hồ sơ theo Mã hộp, Mã phiên, Sản phẩm, Trạng thái, Kết quả, Chế độ phiên bản hoặc Khoảng ngày.",
                "Chọn một dòng phiên để xem lịch sử phiên bản, ảnh bằng chứng, nhật ký kiểm toán và ghi chú định danh.",
            ],
            [],
        ),
    },
    PageKey.REPORTS: {
        "en": (
            [
                "Switch between 'Outcomes' (box pass/fail share) and 'Unit Defects' (root-cause defect classes) on the distribution chart.",
                "Export filtered summary reports to Excel (.xlsx) or PDF, or export a verified Signed-Lot PDF (EN) certificate.",
            ],
            [],
        ),
        "vi": (
            [
                "Chuyển đổi giữa 'Kết quả duyệt' (tỷ lệ thùng đạt/rớt) và 'Phân lớp quả' (nguyên nhân lỗi) ngay trên biểu đồ tròn.",
                "Xuất báo cáo tổng hợp ra Excel (.xlsx) / PDF, hoặc xuất chứng từ PDF Lô đã ký (EN).",
            ],
            [],
        ),
    },
    PageKey.DATA_IMPORT: {
        "en": (
            [
                "Download the CSV or Excel template for pre-formatted columns, then click 'Browse CSV / Excel' to validate rows.",
                "Click the ⓘ icon next to Step 1 for required column rules. Any invalid row blocks commit to keep data consistent.",
            ],
            [],
        ),
        "vi": (
            [
                "Tải file mẫu CSV hoặc Excel có sẵn cột chuẩn, sau đó bấm chọn tệp để kiểm tra hợp lệ từng dòng.",
                "Bấm biểu tượng ⓘ cạnh Bước 1 để xem quy tắc cột. Mọi dòng lỗi sẽ chặn lưu nhằm bảo toàn dữ liệu.",
            ],
            [],
        ),
    },
    PageKey.CATALOG: {
        "en": (
            [
                "Configure each product's dedicated YOLO ONNX model, detection classes, Needs-Review thresholds, and defect limits.",
                "Click ⓘ next to Detect Classes for class ordering rules (healthy class first, comma-separated).",
            ],
            [],
        ),
        "vi": (
            [
                "Cấu hình model YOLO ONNX, danh sách lớp nhận diện, ngưỡng Cần kiểm duyệt và giới hạn tỷ lệ lỗi cho từng sản phẩm.",
                "Bấm biểu tượng ⓘ cạnh Detect Classes để xem quy tắc thứ tự lớp (lớp đạt chuẩn đứng đầu, cách nhau dấu phẩy).",
            ],
            [],
        ),
    },
    PageKey.USERS: {
        "en": (
            [
                "Create and manage Admin, Inspector, and Reviewer workstation accounts.",
                "Disabling an account immediately revokes active tokens for that user.",
            ],
            [],
        ),
        "vi": (
            [
                "Tạo và phân quyền tài khoản Quản trị viên, Kiểm định viên và Người phê duyệt.",
                "Vô hiệu hóa tài khoản sẽ thu hồi ngay phiên đăng nhập đang hoạt động của tài khoản đó.",
            ],
            [],
        ),
    },
    PageKey.SETTINGS: {
        "en": (
            [
                "Adjust Station Name, Camera Device, Language, and Interface Scale directly for daily workstation operation.",
                "Expand 'Infrastructure & Server Connections (Advanced)' only when configuring PostgreSQL, Qwen-VL, or SMB Share.",
            ],
            [],
        ),
        "vi": (
            [
                "Chỉnh Tên trạm, Thiết bị Camera, Ngôn ngữ và Tỷ lệ giao diện trực tiếp cho vận hành hàng ngày.",
                "Chỉ mở rộng mục 'Kết nối Hạ tầng & Máy chủ (Nâng cao)' khi cần cấu hình PostgreSQL, Qwen-VL hoặc SMB Share.",
            ],
            [],
        ),
    },
}


class _QuickHelpDialog(QDialog):
    """Contextual Quick Help & Keyboard Shortcuts dialog opened via Topbar ? or F1."""

    def __init__(self, page_key: Optional[PageKey], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("QuickHelpDialog")
        self.setWindowTitle(tr("help.dialog_title"))
        self.setModal(True)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.setMinimumWidth(480)
        self.setMaximumWidth(560)

        lang = get_language()
        key = page_key or PageKey.DASHBOARD
        page_name = tr(f"nav.page.{key.value}")
        entry = _PAGE_HELP_CONTENT.get(key, _PAGE_HELP_CONTENT[PageKey.DASHBOARD])
        bullets, page_shortcuts = entry.get(lang, entry["en"])

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)

        head_row = QHBoxLayout()
        title_lbl = QLabel(f"{tr('help.dialog_title')}  ·  {page_name}")
        title_lbl.setObjectName("CompactTitle")
        title_lbl.setWordWrap(True)
        head_row.addWidget(title_lbl, 1)
        root.addLayout(head_row)

        guide_hdr = QLabel(tr("help.page_guide_title"))
        guide_hdr.setObjectName("FormSectionTitle")
        root.addWidget(guide_hdr)

        for tip in bullets:
            lbl = QLabel(f"•  {tip}")
            lbl.setObjectName("InfoPopoverBody")
            lbl.setWordWrap(True)
            root.addWidget(lbl)

        global_shortcuts = (
            [
                ("F1 / Shift+?", "Open contextual Quick Help"),
            ]
            if lang == "en"
            else [
                ("F1 / Shift+?", "Mở bảng Trợ giúp nhanh theo trang"),
            ]
        )
        all_shortcuts = list(page_shortcuts) + global_shortcuts

        div = QFrame()
        div.setObjectName("FormDivider")
        div.setFrameShape(QFrame.Shape.HLine)
        root.addWidget(div)

        sc_hdr = QLabel(tr("help.global_shortcuts_title"))
        sc_hdr.setObjectName("FormSectionTitle")
        root.addWidget(sc_hdr)

        for sc_key, sc_desc in all_shortcuts:
            row = QHBoxLayout()
            row.setSpacing(12)
            badge = QLabel(sc_key)
            badge.setObjectName("ShortcutKeyBadge")
            badge.setFixedWidth(132)
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            desc = QLabel(sc_desc)
            desc.setObjectName("InfoPopoverBody")
            desc.setWordWrap(True)
            row.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(desc, 1, Qt.AlignmentFlag.AlignVCenter)
            root.addLayout(row)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_close = QPushButton(tr("common.close"))
        btn_close.setObjectName("PrimaryButton")
        btn_close.setFixedHeight(36)
        btn_close.setMinimumWidth(96)
        btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        root.addLayout(btn_row)


def _make_bell_icon(color_hex: str = "#334155") -> QIcon:
    pixmap = QPixmap(48, 48)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(2.0)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(
        QColor(color_hex),
        1.9,
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.RoundCap,
        Qt.PenJoinStyle.RoundJoin,
    )
    painter.setPen(pen)
    painter.drawLine(QPointF(12.0, 2.8), QPointF(12.0, 4.3))

    bell = QPainterPath()
    bell.moveTo(12.0, 4.3)
    bell.cubicTo(8.2, 4.3, 6.2, 7.0, 6.2, 10.6)
    bell.cubicTo(6.2, 13.5, 5.0, 15.2, 4.2, 16.5)
    bell.lineTo(19.8, 16.5)
    bell.cubicTo(19.0, 15.2, 17.8, 13.5, 17.8, 10.6)
    bell.cubicTo(17.8, 7.0, 15.8, 4.3, 12.0, 4.3)
    painter.drawPath(bell)

    clapper = QPainterPath()
    clapper.moveTo(9.8, 16.8)
    clapper.cubicTo(10.2, 19.6, 13.8, 19.6, 14.2, 16.8)
    painter.drawPath(clapper)
    painter.end()
    return QIcon(pixmap)


def _make_logout_icon(color_hex: str = "#DC2626") -> QIcon:
    pixmap = QPixmap(40, 40)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(2.0)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(
        QColor(color_hex),
        1.8,
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.RoundCap,
        Qt.PenJoinStyle.RoundJoin,
    )
    painter.setPen(pen)

    door = QPainterPath()
    door.moveTo(9.5, 3.8)
    door.lineTo(5.2, 3.8)
    door.cubicTo(4.4, 3.8, 4.0, 4.2, 4.0, 5.0)
    door.lineTo(4.0, 15.0)
    door.cubicTo(4.0, 15.8, 4.4, 16.2, 5.2, 16.2)
    door.lineTo(9.5, 16.2)
    painter.drawPath(door)

    painter.drawLine(QPointF(8.2, 10.0), QPointF(16.2, 10.0))
    arrow = QPainterPath()
    arrow.moveTo(13.2, 7.0)
    arrow.lineTo(16.2, 10.0)
    arrow.lineTo(13.2, 13.0)
    painter.drawPath(arrow)
    painter.end()
    return QIcon(pixmap)


def _make_chevron_pixmap(color_hex: str = "#93C5FD") -> QPixmap:
    pixmap = QPixmap(32, 32)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(2.0)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(
        QColor(color_hex),
        1.8,
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.RoundCap,
        Qt.PenJoinStyle.RoundJoin,
    )
    painter.setPen(pen)
    chevron = QPainterPath()
    chevron.moveTo(4.5, 10.0)
    chevron.lineTo(8.0, 6.2)
    chevron.lineTo(11.5, 10.0)
    painter.drawPath(chevron)
    painter.end()
    return pixmap


def _make_question_pixmap() -> QPixmap:
    pixmap = QPixmap(80, 80)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(2.0)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#2563EB"))
    painter.drawEllipse(QRectF(2.0, 2.0, 36.0, 36.0))

    q_font = QFont("Inter")
    q_font.setPixelSize(22)
    q_font.setWeight(QFont.Weight.Bold)
    painter.setFont(q_font)
    painter.setPen(QColor("#FFFFFF"))
    painter.drawText(QRectF(2.0, 2.0, 36.0, 36.0), Qt.AlignmentFlag.AlignCenter, "?")
    painter.end()
    return pixmap


class _ConfirmActionDialog(QDialog):
    """DPI-safe modal confirmation dialog that wraps text naturally without clipping."""

    def __init__(
        self,
        title: str,
        message: str,
        parent: Optional[QWidget] = None,
        *,
        ok_text: str = "OK",
        cancel_text: str = "Cancel",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ConfirmActionDialog")
        self.setWindowTitle(title)
        self.setModal(True)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.setMinimumWidth(460)
        self.setMaximumWidth(560)

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(20)

        content_row = QHBoxLayout()
        content_row.setContentsMargins(0, 0, 0, 0)
        content_row.setSpacing(16)

        icon_lbl = QLabel()
        icon_lbl.setFixedSize(40, 40)
        icon_lbl.setPixmap(_make_question_pixmap())
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        content_row.addWidget(icon_lbl, 0, Qt.AlignmentFlag.AlignTop)

        self.message_label = QLabel(message)
        self.message_label.setObjectName("ConfirmDialogMessage")
        self.message_label.setWordWrap(True)
        self.message_label.setMinimumWidth(340)
        self.message_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        self.message_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        content_row.addWidget(self.message_label, 1)
        root.addLayout(content_row)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(10)
        btn_row.addStretch(1)

        self.btn_ok = QPushButton(ok_text)
        self.btn_ok.setObjectName("PrimaryButton")
        self.btn_ok.setFixedHeight(38)
        self.btn_ok.setMinimumWidth(104)
        self.btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_ok.setDefault(True)
        self.btn_ok.clicked.connect(self.accept)

        self.btn_cancel = QPushButton(cancel_text)
        self.btn_cancel.setObjectName("SecondaryButton")
        self.btn_cancel.setFixedHeight(38)
        self.btn_cancel.setMinimumWidth(104)
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel.clicked.connect(self.reject)

        btn_row.addWidget(self.btn_ok)
        btn_row.addWidget(self.btn_cancel)
        root.addLayout(btn_row)


class BreadcrumbBar(QWidget):
    """Windows-Explorer-style clickable breadcrumb navigation bar for the global header."""

    segment_clicked = Signal(object)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("BreadcrumbBar")
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._plain_text = "AgroScan"
        self._full_width = 80
        self._seg_widgets: list[tuple[QWidget, Optional[QWidget]]] = []
        self._badge_widget: Optional[QWidget] = None
        self._ellipsis: Optional[QLabel] = None
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(2)

    def sizeHint(self) -> QSize:  # noqa: N802 — Qt override
        return QSize(self._full_width, 34)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 — Qt override
        return QSize(0, 34)

    def resizeEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        """Collapse the badge, then the leading segments (replaced by '…') when space is tight."""
        if not self._seg_widgets:
            return
        spacing = self._row.spacing()

        def effective_w(w: QWidget) -> int:
            hint_w = w.sizeHint().width()
            max_w = w.maximumWidth()
            if 0 < max_w < 16777215:
                return min(hint_w, max_w)
            return max(w.minimumWidth(), hint_w)

        def width_of(widgets: list[QWidget]) -> int:
            return sum(effective_w(w) for w in widgets) + spacing * max(0, len(widgets) - 1)

        for btn, sep in self._seg_widgets:
            btn.setVisible(True)
            if sep is not None:
                sep.setVisible(True)
        if self._badge_widget is not None:
            self._badge_widget.setVisible(True)
        if self._ellipsis is not None:
            self._ellipsis.setVisible(False)

        def visible_widgets() -> list[QWidget]:
            out: list[QWidget] = []
            if self._ellipsis is not None and self._ellipsis.isVisibleTo(self):
                out.append(self._ellipsis)
            for btn, sep in self._seg_widgets:
                if sep is not None and sep.isVisibleTo(self):
                    out.append(sep)
                if btn.isVisibleTo(self):
                    out.append(btn)
            if self._badge_widget is not None and self._badge_widget.isVisibleTo(self):
                out.append(self._badge_widget)
            return out

        def relayout() -> None:
            self._row.invalidate()
            self._row.activate()

        avail = self.width()
        if width_of(visible_widgets()) <= avail:
            relayout()
            return
        if self._badge_widget is not None:
            self._badge_widget.setVisible(False)
        hidden = 0
        while width_of(visible_widgets()) + (28 if hidden else 0) > avail and len(self._seg_widgets) - hidden > 1:
            btn, sep = self._seg_widgets[hidden]
            btn.setVisible(False)
            if sep is not None:
                sep.setVisible(False)
            nxt_btn, nxt_sep = self._seg_widgets[hidden + 1]
            if nxt_sep is not None:
                nxt_sep.setVisible(False)
            hidden += 1
            if self._ellipsis is not None:
                self._ellipsis.setVisible(True)
        relayout()

    def _clear(self) -> None:
        self._seg_widgets = []
        self._badge_widget = None
        self._ellipsis = None
        while self._row.count():
            w = self._row.takeAt(0).widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def text(self) -> str:
        return self._plain_text

    def set_loading(self, page_label: str) -> None:
        loading_txt = tr("header.loading_page", page=page_label)
        self.set_segments(
            [
                ("AgroScan", PageKey.DASHBOARD, tr("header.breadcrumb_home_tooltip")),
                (loading_txt, None, ""),
            ]
        )

    def set_segments(
        self,
        segments: list[tuple[str, object, str]],
        *,
        session_badge: str = "",
        session_tooltip: str = "",
    ) -> None:
        self._clear()
        labels = [seg[0] for seg in segments]
        self._plain_text = "  /  ".join(labels) + (
            f"   ·   {session_badge}" if session_badge else ""
        )

        last_idx = len(segments) - 1
        ellipsis = QLabel("…")
        ellipsis.setObjectName("BreadcrumbSeparator")
        ellipsis.setVisible(False)
        self._row.addWidget(ellipsis, 0, Qt.AlignmentFlag.AlignVCenter)
        self._ellipsis = ellipsis

        bc_font = QFont("Inter")
        bc_font.setPixelSize(13)
        bc_font.setWeight(QFont.Weight.Bold)
        bc_fm = QFontMetrics(bc_font)

        for idx, (label, target, tooltip) in enumerate(segments):
            sep: Optional[QLabel] = None
            if idx > 0:
                sep = QLabel("/")
                sep.setObjectName("BreadcrumbSeparator")
                sep.setFixedWidth(bc_fm.horizontalAdvance("/") + 4)
                sep.setAlignment(Qt.AlignmentFlag.AlignCenter)
                self._row.addWidget(sep, 0, Qt.AlignmentFlag.AlignVCenter)

            is_current = idx == last_idx
            btn = QPushButton(label.replace("&", "&&"))
            btn.setObjectName("BreadcrumbItem")
            btn.setProperty("current", "true" if is_current else "false")
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setFixedWidth(bc_fm.horizontalAdvance(label) + 18)
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            if target is not None:
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(lambda _checked=False, t=target: self.segment_clicked.emit(t))
            else:
                btn.setEnabled(False)
            if tooltip:
                btn.setToolTip(tooltip)
            self._row.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)
            self._seg_widgets.append((btn, sep))

        if session_badge:
            badge = QLabel(session_badge)
            badge.setObjectName("BreadcrumbSessionBadge")
            badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            if session_tooltip:
                badge.setToolTip(session_tooltip)
            self._row.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
            self._badge_widget = badge

        self._row.addStretch(1)
        # Natural (uncollapsed) width so the header always requests enough room when available.
        all_w: list[QWidget] = []
        for btn, sep in self._seg_widgets:
            if sep is not None:
                all_w.append(sep)
            all_w.append(btn)
        if self._badge_widget is not None:
            all_w.append(self._badge_widget)
        for w in all_w:
            w.ensurePolished()
        self._full_width = (
            sum(min(w.maximumWidth(), w.sizeHint().width()) for w in all_w)
            + self._row.spacing() * max(0, len(all_w) - 1) + 4
        )
        self.updateGeometry()
        self._fit()


class SidebarAccountButton(QPushButton):
   

    def __init__(self, user: User, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._user = user
        self.setObjectName("SidebarAccountButton")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(54)

        row = QHBoxLayout(self)
        row.setContentsMargins(10, 7, 12, 7)
        row.setSpacing(10)

        self.avatar_label = QLabel(_account_initials(user))
        self.avatar_label.setObjectName("SidebarAccountAvatar")
        self.avatar_label.setFixedSize(34, 34)
        self.avatar_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.avatar_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)
        self.title_label = QLabel(tr("sidebar.account"))
        self.title_label.setObjectName("SidebarAccountTitle")
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.user_label = QLabel(user.username)
        self.user_label.setObjectName("SidebarAccountUser")
        self.user_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        text_col.addWidget(self.title_label)
        text_col.addWidget(self.user_label)

        self.chevron_label = QLabel()
        self.chevron_label.setObjectName("SidebarAccountChevron")
        self.chevron_label.setPixmap(_make_chevron_pixmap("#93C5FD"))
        self.chevron_label.setFixedSize(16, 16)
        self.chevron_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.chevron_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        row.addWidget(self.avatar_label)
        row.addLayout(text_col, 1)
        row.addWidget(self.chevron_label)
        self.retranslate()

    def retranslate(self) -> None:
        self.title_label.setText(tr("sidebar.account"))
        self.setToolTip(f"{tr('sidebar.account_tooltip')} — {self._user.username}")


class MainWindow(QMainWindow):

    logout_requested = Signal()
    session_expired  = Signal(str)

    _NOTICE_MS = 4500
    _LOADING_TRANSITION_MS = 280
    _LOADING_ESTIMATE_MS = 2000
    _SESSION_CHECK_MS = 30_000

    def __init__(
        self,
        user: User,
        auth_service: MockAuthService,
        repo: MockRepository,
        settings: Optional[AppSettings] = None,
        auth_session: Optional[AuthSession] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        install_no_wheel_filter()
        self._user = user
        self._auth = auth_service
        self._repo = repo
        self._settings = settings or AppSettings()
        loaded_cfg = self._settings.load()
        set_language(loaded_cfg.language)
        theme_manager().set_theme(loaded_cfg.theme)
        configure_evidence_storage(self._settings)
        if auth_session is not None:
            self._auth_session = auth_session
        elif (
            self._auth.current_session is not None
            and self._auth.current_session.user.username == user.username
        ):
            self._auth_session = self._auth.current_session
        else:
            self._auth_session = self._auth.issue_session(
                user, station_name=self._settings.load().station_name
            )

        self.setWindowTitle(f"AgroScan — {user.display_name}")
        self.setMinimumSize(960, 640)
        init_w, init_h = 1440, 900
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            if avail.width() >= 960 and avail.height() >= 640:
                init_w = min(init_w, max(960, avail.width() - 24))
                init_h = min(init_h, max(640, avail.height() - 24))
        self.resize(init_w, init_h)

        self._location_name = os.environ.get("AGROSCAN_LOCATION", "").strip() or "Đà Nẵng"
        self._pages: dict[PageKey, QWidget] = {}
        self._nav_items: dict[PageKey, QListWidgetItem] = {}
        self._current_key: Optional[PageKey] = None
        self._pending_key: Optional[PageKey] = None
        self._is_loading = False
        self._assessment_record: Optional[InspectionRecord] = None
        self._fade_target: Optional[QWidget] = None
        self._page_transition_anim: Optional[QPropertyAnimation] = None
        self._sidebar_compact: bool = False

        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._session_timer = QTimer(self)
        self._session_timer.setInterval(self._SESSION_CHECK_MS)
        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(1000)

        self._init_ui()
        theme_manager().attach(self)
        self._connect_signals()
        language_manager().language_changed.connect(self._translate_header)
        theme_manager().theme_changed.connect(self._sync_theme_icons)
        self._setup_global_shortcuts()
        self._translate_header()
        self._sync_theme_icons(theme_manager().theme)
        self._sync_sidebar_density()
        self._update_location_time()
        self._clock_timer.start()
        self._session_timer.start()
        self.navigate_to(PageKey.DASHBOARD)

    @property
    def user(self) -> User:
        return self._user

    @property
    def auth_session(self) -> AuthSession:
        return self._auth_session

    @property
    def current_page(self) -> Optional[PageKey]:
        return self._current_key

    def page(self, key: PageKey) -> Optional[QWidget]:
        """Return the widget for ``key``, or ``None`` if inaccessible to the current role."""
        return self._pages.get(key)

    def navigate_to(self, key: PageKey) -> bool:
        """Switch to ``key`` if permitted for the signed-in role."""
        if key not in self._pages:
            return False

        if (
            self._current_key == PageKey.CATALOG
            and key != PageKey.CATALOG
            and self.catalog_page is not None
            and self.catalog_page.is_dirty
        ):
            if not self.catalog_page.confirm_discard_changes():
                self._sync_sidebar(PageKey.CATALOG)
                return False
            self.catalog_page._on_revert()

        if self._is_loading:
            if key == self._pending_key:
                return True
            self._cancel_loading()

        if key == self._current_key and self.page_stack.currentWidget() is self._pages[key]:
            self._sync_sidebar(key)
            return True

        if get_spec(key).is_heavy:
            self._start_loading(key)
        else:
            self._show_page(key)
        return True

    def _init_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_sidebar())
        root.addWidget(self._build_content_area(), 1)

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(248)
        self._sidebar_frame = sidebar

        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(24, 28, 24, 20)
        layout.setSpacing(10)
        self._sidebar_layout = layout

        brand = QLabel("AgroScan")
        brand.setObjectName("Brand")
        self.brand_subtitle = QLabel(tr("header.brand_subtitle"))
        self.brand_subtitle.setObjectName("BrandSubtitle")
        self.brand_subtitle.setWordWrap(True)
        layout.addWidget(brand)
        layout.addWidget(self.brand_subtitle)
        self._brand_spacer_widget = QWidget()
        self._brand_spacer_widget.setFixedHeight(14)
        layout.addWidget(self._brand_spacer_widget)

        self.navigation = QListWidget()
        self.navigation.setObjectName("Navigation")
        self.navigation.setProperty("compact", "false")
        self.navigation.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.navigation.setCursor(Qt.CursorShape.PointingHandCursor)
        self.navigation.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.navigation.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._populate_sidebar()
        layout.addWidget(self.navigation, 1)

        self.account_button = SidebarAccountButton(self._user, sidebar)
        self.account_menu = QMenu(self)
        self.account_menu.setObjectName("AccountMenu")
        self.account_menu.setCursor(Qt.CursorShape.PointingHandCursor)
        self.account_logout_action = QAction(
            _make_logout_icon(), tr("header.logout"), self.account_menu
        )
        self.account_menu.addAction(self.account_logout_action)
        layout.addWidget(self.account_button)
        return sidebar

    def _open_account_menu(self) -> None:
        self.account_menu.setMinimumWidth(self.account_button.width())
        self.account_menu.adjustSize()
        menu_height = self.account_menu.sizeHint().height()
        above_pos = self.account_button.mapToGlobal(QPoint(0, -menu_height - 6))
        if above_pos.y() < 0:
            above_pos = self.account_button.mapToGlobal(
                QPoint(0, self.account_button.height() + 4)
            )
        self.account_menu.exec(above_pos)

    def _populate_sidebar(self) -> None:
        """Build sidebar items from ``sidebar_specs(role)``; unauthorized items are omitted (D-032)."""
        self.navigation.clear()
        self._nav_items.clear()

        section_font = QFont("Inter")
        section_font.setPixelSize(14 if self._sidebar_compact else 15)
        section_font.setWeight(QFont.Weight.ExtraBold)
        section_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.8)

        item_font = QFont("Inter")
        item_font.setPixelSize(13 if self._sidebar_compact else 14)
        item_font.setWeight(QFont.Weight.Medium)

        first_hdr_h = 22 if self._sidebar_compact else 30
        next_hdr_h = 28 if self._sidebar_compact else 40

        current_section: Optional[NavSection] = None
        for spec in sidebar_specs(self._user.role):
            if spec.section != current_section:
                is_first_section = current_section is None
                current_section = spec.section
                header = QListWidgetItem(tr(f"nav.section.{current_section.name}"))
                header.setFlags(Qt.ItemFlag.NoItemFlags)
                header.setFont(section_font)
                header.setForeground(QColor("#FFFFFF"))
                header.setTextAlignment(Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignLeft)
                header.setSizeHint(QSize(0, first_hdr_h if is_first_section else next_hdr_h))
                self.navigation.addItem(header)
            item = QListWidgetItem(tr(f"nav.page.{spec.key.value}"))
            item.setFont(item_font)
            item.setData(Qt.ItemDataRole.UserRole, spec.key)
            item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
            item.setSizeHint(QSize(0, 33 if self._sidebar_compact else 42))
            self.navigation.addItem(item)
            self._nav_items[spec.key] = item

    def _build_content_area(self) -> QWidget:
        content = QWidget()
        content.setObjectName("Content")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._build_header())
        layout.addWidget(self._build_page_stack(), 1)
        return content

    def _build_header(self) -> QFrame:
        header = QFrame()
        header.setObjectName("Header")
        header.setFixedHeight(64)

        layout = QHBoxLayout(header)
        layout.setContentsMargins(24, 0, 24, 0)
        layout.setSpacing(8)
        self._header_layout = layout

        self.breadcrumb = BreadcrumbBar(header)
        layout.addWidget(self.breadcrumb, 1, Qt.AlignmentFlag.AlignVCenter)

        self.notice_label = QLabel("")
        self.notice_label.setObjectName("HeaderNotice")
        self.notice_label.setVisible(False)
        layout.addWidget(self.notice_label, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.language_button = QPushButton("EN | VI")
        self.language_button.setObjectName("LangToggleButton")
        self.language_button.setFixedHeight(34)
        self.language_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.language_button.clicked.connect(self._toggle_language)

        self.btn_theme = QPushButton()
        self.btn_theme.setObjectName("ThemeToggleButton")
        self.btn_theme.setIconSize(QSize(17, 17))
        self.btn_theme.setFixedSize(34, 34)
        self.btn_theme.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_theme.clicked.connect(self._toggle_theme)

        self.btn_help = QPushButton()
        self.btn_help.setObjectName("HelpButton")
        self.btn_help.setIcon(_make_help_icon("#334155"))
        self.btn_help.setIconSize(QSize(18, 18))
        self.btn_help.setFixedSize(34, 34)
        self.btn_help.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_help.clicked.connect(self.open_quick_help)

        self.btn_notification = QPushButton()
        self.btn_notification.setObjectName("NotificationButton")
        self.btn_notification.setIcon(_make_bell_icon("#334155"))
        self.btn_notification.setIconSize(QSize(18, 18))
        self.btn_notification.setFixedSize(34, 34)
        self.btn_notification.setCursor(Qt.CursorShape.PointingHandCursor)

        self.location_time_label = QLabel("")
        self.location_time_label.setObjectName("LocationTimeLabel")
        self.location_time_label.setFixedHeight(34)
        self.location_time_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.date_label = QLabel("")
        self.date_label.setObjectName("DateLabel")
        self.date_label.setFixedHeight(34)
        self.date_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        for widget in (
            self.language_button,
            self.btn_theme,
            self.btn_help,
            self.btn_notification,
            self.location_time_label,
            self.date_label,
        ):
            layout.addWidget(widget, alignment=Qt.AlignmentFlag.AlignVCenter)
        return header

    def _setup_global_shortcuts(self) -> None:
        self._sc_help_f1 = QShortcut(QKeySequence("F1"), self)
        self._sc_help_f1.activated.connect(self.open_quick_help)
        self._sc_help_q = QShortcut(QKeySequence("Shift+?"), self)
        self._sc_help_q.activated.connect(self.open_quick_help)

    def open_quick_help(self) -> None:
        dlg = _QuickHelpDialog(self._current_key, self)
        dlg.exec()
        dlg.deleteLater()

    def _sync_sidebar_density(self) -> None:
        compact = self.height() <= 685
        if compact == self._sidebar_compact:
            return
        self._sidebar_compact = compact
        if compact:
            self._sidebar_layout.setContentsMargins(20, 16, 20, 12)
            self._sidebar_layout.setSpacing(4)
            self._brand_spacer_widget.setFixedHeight(4)
            self.account_button.setFixedHeight(46)
        else:
            self._sidebar_layout.setContentsMargins(24, 28, 24, 20)
            self._sidebar_layout.setSpacing(10)
            self._brand_spacer_widget.setFixedHeight(14)
            self.account_button.setFixedHeight(54)
        self.navigation.setProperty("compact", "true" if compact else "false")
        self.navigation.style().unpolish(self.navigation)
        self.navigation.style().polish(self.navigation)
        self._populate_sidebar()
        if self._current_key is not None:
            self._sync_sidebar(self._current_key)

    def _update_location_time(self) -> None:
        now = datetime.now()
        compact_clock = 0 < self.width() < 1120
        if hasattr(self, "_header_layout"):
            if compact_clock:
                self._header_layout.setContentsMargins(14, 0, 14, 0)
                self._header_layout.setSpacing(5)
            else:
                self._header_layout.setContentsMargins(24, 0, 24, 0)
                self._header_layout.setSpacing(8)

        chip_font = QFont("Inter")
        chip_font.setPixelSize(12)
        chip_font.setWeight(QFont.Weight.DemiBold)
        fm = QFontMetrics(chip_font)
        pad_px = 18 if compact_clock else 20

        if compact_clock:
            self.location_time_label.setText(f"{self._location_name}, {now:%H:%M}")
            sample = f"{self._location_name}, 88:88"
        else:
            self.location_time_label.setText(f"{self._location_name}, {now:%H:%M:%S}")
            sample = f"{self._location_name}, 88:88:88"
        self.location_time_label.setMinimumWidth(fm.horizontalAdvance(sample) + pad_px)
        date_str = f"{now:%d/%m/%Y}"
        self.date_label.setText(date_str)
        self.date_label.setMinimumWidth(fm.horizontalAdvance("88/88/8888") + pad_px)

    def _toggle_language(self) -> None:
        cfg = self._settings.load()
        cfg.language = language_manager().toggle_language()
        self._settings.save(cfg)

    def _toggle_theme(self) -> None:
        new_theme = theme_manager().toggle_theme()
        cfg = self._settings.load()
        if cfg.theme != new_theme:
            cfg.theme = new_theme
            self._settings.save(cfg)

    def _sync_theme_icons(self, active_theme: str = "") -> None:
        is_dark = (active_theme or theme_manager().theme) == "dark"
        styles_dir = Path(__file__).parent / "styles"
        icon_file = styles_dir / ("lucide_sun.svg" if is_dark else "lucide_moon.svg")
        self.btn_theme.setIcon(QIcon(str(icon_file)))
        self.btn_theme.setToolTip(
            tr("header.theme_to_light") if is_dark else tr("header.theme_to_dark")
        )
        icon_color = "#CBD5E1" if is_dark else "#334155"
        self.btn_help.setIcon(_make_help_icon(icon_color))
        self.btn_notification.setIcon(_make_bell_icon(icon_color))

    def _translate_header(self, _language: str = "") -> None:
        self.brand_subtitle.setText(tr("header.brand_subtitle"))
        self.account_logout_action.setText(tr("header.logout"))
        self.account_button.retranslate()
        self.btn_help.setToolTip(tr("header.help_tooltip"))
        self.btn_theme.setToolTip(
            tr("header.theme_to_light") if theme_manager().is_dark else tr("header.theme_to_dark")
        )
        self.btn_notification.setToolTip(tr("header.notifications_tooltip"))
        self.language_button.setText(
            "VI | EN" if language_manager().language == "vi" else "EN | VI"
        )
        self.language_button.setToolTip(tr("header.language_tooltip"))
        self._populate_sidebar()
        if self._current_key is not None:
            self._update_breadcrumb(self._current_key)
            self._sync_sidebar(self._current_key)

    def _build_page_stack(self) -> QStackedWidget:
        self.page_stack = QStackedWidget()
        self.loading_screen = LoadingScreen()
        self.page_stack.addWidget(self.loading_screen)

        for spec in PAGE_SPECS:
            if not can_access(self._user.role, spec.key):
                continue
            page = self._create_page(spec.key)
            self._pages[spec.key] = page
            self.page_stack.addWidget(page)
        return self.page_stack

    def _create_page(self, key: PageKey) -> QWidget:
        if key == PageKey.DASHBOARD:
            return DashboardPage(self._repo)
        if key == PageKey.BOX_INTAKE:
            return BoxIntakePage(self._repo)
        if key == PageKey.LIVE_INSPECTION:
            return LiveInspectionPage(self._settings, demo=isinstance(self._repo, MockRepository))
        if key == PageKey.ASSESSMENT_RESULT:
            return AssessmentResultPage()
        if key == PageKey.REVIEW_QUEUE:
            return ReviewQueuePage(self._repo, self._user)
        if key == PageKey.INSPECTION_HISTORY:
            return InspectionHistoryPage(self._repo, self._settings, current_user=self._user)
        if key == PageKey.REPORTS:
            return ReportsPage(self._repo, current_user=self._user)
        if key == PageKey.CATALOG:
            return CatalogPage(self._repo)
        if key == PageKey.DATA_IMPORT:
            return DataImportPage(self._repo, actor=self._user.username)
        if key == PageKey.USERS:
            return UsersPage(self._repo, self._auth, self._user)
        if key == PageKey.SETTINGS:
            return SettingsPage(self._settings)
        description, planned = _PLACEHOLDERS.get(key, ("This module is not built yet.", []))
        return PlaceholderPage(get_spec(key).label, description, planned)

    @property
    def inspection_history_page(self) -> Optional[InspectionHistoryPage]:
        return self._pages.get(PageKey.INSPECTION_HISTORY)  # type: ignore[return-value]

    @property
    def reports_page(self) -> Optional[ReportsPage]:
        return self._pages.get(PageKey.REPORTS)  # type: ignore[return-value]

    @property
    def data_import_page(self) -> Optional[DataImportPage]:
        return self._pages.get(PageKey.DATA_IMPORT)  # type: ignore[return-value]

    @property
    def users_page(self) -> Optional[UsersPage]:
        return self._pages.get(PageKey.USERS)  # type: ignore[return-value]

    @property
    def box_intake_page(self) -> Optional[BoxIntakePage]:
        return self._pages.get(PageKey.BOX_INTAKE)  # type: ignore[return-value]

    @property
    def live_inspection_page(self) -> Optional[LiveInspectionPage]:
        return self._pages.get(PageKey.LIVE_INSPECTION)  # type: ignore[return-value]

    @property
    def assessment_result_page(self) -> Optional[AssessmentResultPage]:
        return self._pages.get(PageKey.ASSESSMENT_RESULT)  # type: ignore[return-value]

    @property
    def review_queue_page(self) -> Optional[ReviewQueuePage]:
        return self._pages.get(PageKey.REVIEW_QUEUE)  # type: ignore[return-value]

    @property
    def catalog_page(self) -> Optional[CatalogPage]:
        return self._pages.get(PageKey.CATALOG)  # type: ignore[return-value]

    def _connect_signals(self) -> None:
        self.breadcrumb.segment_clicked.connect(self._on_breadcrumb_clicked)
        self.navigation.itemClicked.connect(self._on_nav_item_clicked)
        self.account_button.clicked.connect(self._open_account_menu)
        self.account_logout_action.triggered.connect(self._on_logout_clicked)
        self._clock_timer.timeout.connect(self._update_location_time)
        self._notice_timer.timeout.connect(lambda: self.notice_label.setVisible(False))
        self._session_timer.timeout.connect(lambda: self.verify_auth_session())

        review_queue = self.review_queue_page
        if review_queue is not None:
            review_queue.review_submitted.connect(self._on_review_submitted)

        catalog = self.catalog_page
        intake = self.box_intake_page
        if intake is not None:
            intake.order_context_changed.connect(self._refresh_current_breadcrumb)
        if catalog is not None and intake is not None:
            catalog.catalog_changed.connect(intake.refresh_catalog_data)

        live = self.live_inspection_page
        result = self.assessment_result_page
        if intake is None or live is None or result is None:
            return

        intake.session_requested.connect(self._on_session_requested)
        intake.resume_requested.connect(lambda: self.navigate_to(PageKey.LIVE_INSPECTION))
        intake.continue_inspecting_requested.connect(self._on_continue_inspecting_clicked)
        intake.history_requested.connect(self._on_box_history_requested)

        live.inspection_finished.connect(self._on_inspection_finished)
        live.next_box_scanned.connect(lambda text: self._on_next_box(text, live.show_error))
        live.session_discarded.connect(self._on_session_discarded)

        result.submit_requested.connect(self._on_submit_requested)
        result.back_requested.connect(self._on_back_to_live)
        result.next_box_scanned.connect(lambda text: self._on_next_box(text, result.show_error))

    def _on_nav_item_clicked(self, item: QListWidgetItem) -> None:
        key = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(key, PageKey):
            self.navigate_to(key)

    def _on_box_history_requested(self, box_code_text: str) -> None:
        hist = self.inspection_history_page
        if hist is not None:
            hist.open_box_history(box_code_text)
        self.navigate_to(PageKey.INSPECTION_HISTORY)

    def _on_review_submitted(self, record: InspectionRecord) -> None:
        if self.box_intake_page is not None:
            self.box_intake_page.refresh_catalog_data()
        if record.review is not None:
            self._show_notice(
                f"✔  Box {record.session.box_code} marked as {record.review.decision.value}"
            )

    def _ask_ok_cancel(self, title: str, message: str) -> bool:
        dialog = _ConfirmActionDialog(
            title,
            message,
            self,
            ok_text=tr("common.ok"),
            cancel_text=tr("common.cancel"),
        )
        accepted = dialog.exec() == int(QDialog.DialogCode.Accepted)
        dialog.deleteLater()
        return accepted

    def _discard_active_session_silently(self) -> None:
        self._assessment_record = None
        if self.live_inspection_page is not None:
            self.live_inspection_page.clear_session()
        if self.box_intake_page is not None:
            self.box_intake_page.set_active_session(None)

    def _on_continue_inspecting_clicked(self) -> None:
        session = self._active_session()
        if session is None:
            return
        if self._ask_ok_cancel(
            tr("intake.dialog.resume_title"),
            tr("intake.dialog.resume_body", box=session.box_code.text),
        ):
            self.navigate_to(PageKey.LIVE_INSPECTION)

    def _on_session_requested(self, box_code: BoxCode, order: Order, notes: str) -> None:
        current = self._active_session()
        if current is not None and current.box_code == box_code:
            self.navigate_to(PageKey.LIVE_INSPECTION)
            return
        # Make sure the new box can be opened before anything is thrown away.
        session = self._create_session(box_code, order)
        if session is None:
            return
        if current is not None:
            if not self._ask_ok_cancel(
                tr("intake.dialog.switch_title"),
                tr("intake.dialog.switch_body", box=current.box_code.text),
            ):
                return
            self._discard_active_session_silently()
        self._activate_session(session, notes)

    def _on_next_box(self, text: str, on_error: Callable[[str], None]) -> None:
        """Handle continuous scanning (D-020): submit current session and open the next box."""
        try:
            box_code, order = self._repo.resolve_box(text)
        except ValueError as exc:
            _, message = classify_intake_error(text, str(exc))
            on_error(message)
            return
        if self._release_active_session(box_code, on_error):
            self._open_session(box_code, order, "")

    def _release_active_session(
        self, next_box: BoxCode, on_error: Callable[[str], None]
    ) -> bool:
        """Ensure the current session can be closed before opening ``next_box``."""
        live = self.live_inspection_page
        current = live.session if live else None
        if current is None:
            return True
        if current.box_code == next_box:
            on_error(
                f"Box {next_box} is already open in session {current.session_id}. "
                "Only one session per box can be open at a time."
            )
            return False

        record = self._assessment_record
        if record is None or record.session is not current:
            record = live.finalize()
        if record is None:
            on_error(
                f"Box {current.box_code} has no evidence image yet. Capture evidence "
                "or discard that session before opening another box."
            )
            return False
        return self._submit_record(record, on_error)

    def _create_session(self, box_code: BoxCode, order: Order) -> Optional[InspectionSession]:
        """Validate the box and build its session; nothing is stored until submission."""
        station = self._settings.load().station_name
        try:
            return self._repo.create_session(box_code, order, self._user.username, station)
        except ValueError as exc:
            QMessageBox.warning(self, "Inspection could not be opened", str(exc))
            return None

    def _open_session(self, box_code: BoxCode, order: Order, notes: str) -> None:
        session = self._create_session(box_code, order)
        if session is not None:
            self._activate_session(session, notes)

    def _activate_session(self, session: InspectionSession, notes: str) -> None:
        session.notes = notes
        self._assessment_record = None
        self.live_inspection_page.start_session(session)
        self.box_intake_page.reset_form()
        self.box_intake_page.set_active_session(session)
        self.navigate_to(PageKey.LIVE_INSPECTION)

    def _submit_record(self, record: InspectionRecord, on_error: Optional[Callable[[str], None]] = None) -> bool:
        """Persist AI recommendation and transition the session to Pending Review (D-020)."""
        answer = QMessageBox.question(
            self, "Confirm whole-box coverage",
            "The last captured image must show every distinct item in this box for counting. "
            "Earlier images will be attached as supporting views of the same batch. "
            "Does the last image cover the whole box?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        try:
            self._repo.submit_for_review(record, coverage_confirmed=True)
        except ValueError as exc:
            if on_error:
                on_error(str(exc))
            else:
                QMessageBox.warning(self, "Inspection could not be submitted", str(exc))
            return False
        self._assessment_record = None
        self.live_inspection_page.clear_session()
        self.box_intake_page.set_active_session(None)
        self._show_notice(f"✔  Box {record.session.box_code} submitted for review")
        return True

    def _on_inspection_finished(self, record: InspectionRecord) -> None:
        self._assessment_record = record
        self.assessment_result_page.show_record(
            record, self.live_inspection_page.captured_images
        )
        self.navigate_to(PageKey.ASSESSMENT_RESULT)

    def _on_back_to_live(self) -> None:
        # Recompute assessment on next Finish in case new captures were taken
        self._assessment_record = None
        self.navigate_to(PageKey.LIVE_INSPECTION)

    def _on_submit_requested(self, record: InspectionRecord) -> None:
        if not self._submit_record(record):
            return
        self.box_intake_page.reset_form()
        self.box_intake_page.load_order(record.session.order.order_code)
        self.navigate_to(PageKey.BOX_INTAKE)

    def _on_session_discarded(self) -> None:
        self._assessment_record = None
        self.box_intake_page.set_active_session(None)
        self.navigate_to(PageKey.BOX_INTAKE)

    def _active_session(self) -> Optional[InspectionSession]:
        live = self.live_inspection_page
        return live.session if live else None

    # ------------------------------------------------------------------
    # Page switching
    # ------------------------------------------------------------------

    def _start_loading(self, key: PageKey) -> None:
        label = tr(f"nav.page.{key.value}")
        self._pending_key = key
        self._is_loading = True
        self.breadcrumb.set_loading(label)
        self._sync_sidebar(key)
        self.page_stack.setCurrentWidget(self.loading_screen)
        self.loading_screen.start(
            page_name=label,
            on_complete=lambda: self._on_loading_complete(key),
            estimated_ms=self._LOADING_ESTIMATE_MS,
            transition_ms=self._LOADING_TRANSITION_MS,
        )

    def _on_loading_complete(self, key: PageKey) -> None:
        if not self._is_loading or key != self._pending_key:
            return
        self._is_loading = False
        self._pending_key = None
        self._show_page(key)

    def _cancel_loading(self) -> None:
        self.loading_screen.stop()
        self._is_loading = False
        self._pending_key = None
        if self._current_key is not None:
            self.page_stack.setCurrentWidget(self._pages[self._current_key])
            self._update_breadcrumb(self._current_key)
            self._sync_sidebar(self._current_key)

    def _show_page(self, key: PageKey) -> None:
        if key == PageKey.BOX_INTAKE and self.box_intake_page is not None:
            self.box_intake_page.set_active_session(self._active_session())
        self._current_key = key
        self._update_breadcrumb(key)
        self._sync_sidebar(key)
        self._fade_to(self._pages[key])

    def _refresh_current_breadcrumb(self) -> None:
        if not self._is_loading and self._current_key is not None:
            self._update_breadcrumb(self._current_key)

    def _on_breadcrumb_clicked(self, target: object) -> None:
        if target == "box_intake_root":
            if self._current_key != PageKey.BOX_INTAKE or self._is_loading:
                self.navigate_to(PageKey.BOX_INTAKE)
            elif self.box_intake_page is not None:
                self.box_intake_page.clear_loaded_order()
                self.box_intake_page.scroll.verticalScrollBar().setValue(0)
            return

        if target == "box_intake_order":
            if self.box_intake_page is not None:
                self.box_intake_page.scroll.verticalScrollBar().setValue(0)
            return

        if target == "back_to_live":
            self._on_back_to_live()
            return

        if isinstance(target, PageKey):
            if self._current_key != target or self._is_loading:
                self.navigate_to(target)
                return
            page = self._pages.get(target)
            if target == PageKey.INSPECTION_HISTORY and self.inspection_history_page is not None:
                if self.inspection_history_page.search_field.text().strip():
                    self.inspection_history_page._on_reset_filters()
            scroll = getattr(page, "scroll", None)
            if not isinstance(scroll, QAbstractScrollArea) and page is not None:
                scroll = page.findChild(QAbstractScrollArea)
            if isinstance(scroll, QAbstractScrollArea):
                scroll.verticalScrollBar().setValue(0)

    def _update_breadcrumb(self, key: PageKey) -> None:
        spec = get_spec(key)
        segments: list[tuple[str, object, str]] = [
            ("AgroScan", PageKey.DASHBOARD, tr("header.breadcrumb_home_tooltip")),
        ]
        if key == PageKey.BOX_INTAKE:
            intake_lbl = tr("nav.page.box_intake")
            segments.append(
                (intake_lbl, "box_intake_root", tr("header.breadcrumb_nav_tooltip", page=intake_lbl))
            )
            if self.box_intake_page is not None and self.box_intake_page.current_order is not None:
                code = self.box_intake_page.current_order.order_code
                segments.append((code, "box_intake_order", code))
        elif key == PageKey.LIVE_INSPECTION:
            intake_lbl = tr("nav.page.box_intake")
            live_lbl = tr("nav.page.live_inspection")
            segments.append(
                (intake_lbl, PageKey.BOX_INTAKE, tr("header.breadcrumb_nav_tooltip", page=intake_lbl))
            )
            segments.append(
                (live_lbl, PageKey.LIVE_INSPECTION, tr("header.breadcrumb_nav_tooltip", page=live_lbl))
            )
        elif key == PageKey.ASSESSMENT_RESULT:
            intake_lbl = tr("nav.page.box_intake")
            live_lbl = tr("nav.page.live_inspection")
            res_lbl = tr("nav.page.assessment_result")
            segments.append(
                (intake_lbl, PageKey.BOX_INTAKE, tr("header.breadcrumb_nav_tooltip", page=intake_lbl))
            )
            segments.append(
                (live_lbl, "back_to_live", tr("header.breadcrumb_nav_tooltip", page=live_lbl))
            )
            segments.append(
                (res_lbl, PageKey.ASSESSMENT_RESULT, tr("header.breadcrumb_nav_tooltip", page=res_lbl))
            )
        else:
            if spec.parent is not None:
                parent_lbl = tr(f"nav.page.{spec.parent.value}")
                segments.append(
                    (parent_lbl, spec.parent, tr("header.breadcrumb_nav_tooltip", page=parent_lbl))
                )
            page_lbl = tr(f"nav.page.{key.value}")
            segments.append(
                (page_lbl, key, tr("header.breadcrumb_nav_tooltip", page=page_lbl))
            )

        self.breadcrumb.set_segments(segments)

    def _sync_sidebar(self, key: PageKey) -> None:
        """Highlight the corresponding sidebar item (or parent item for workflow steps)."""
        spec = get_spec(key)
        item = self._nav_items.get(spec.parent or key)
        self.navigation.blockSignals(True)
        if item is not None:
            self.navigation.setCurrentItem(item)
        else:
            self.navigation.clearSelection()
        self.navigation.blockSignals(False)

    def _clear_fade_effect(self) -> None:
        if self._page_transition_anim is not None:
            try:
                self._page_transition_anim.stop()
            except RuntimeError:
                pass
            self._page_transition_anim = None
        if self._fade_target is not None:
            try:
                self._fade_target.setGraphicsEffect(None)
                self._fade_target.update()
            except RuntimeError:
                pass
            self._fade_target = None

    def _fade_to(self, target: QWidget) -> None:
        self._clear_fade_effect()
        self.page_stack.setCurrentWidget(target)
        effect = QGraphicsOpacityEffect(target)
        target.setGraphicsEffect(effect)
        self._fade_target = target
        anim = QPropertyAnimation(effect, b"opacity", self)
        anim.setDuration(200)
        anim.setStartValue(0.2)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.finished.connect(self._clear_fade_effect)
        self._page_transition_anim = anim
        anim.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def resizeEvent(self, event) -> None:  # noqa: N802 — Qt override
        # Prevent QGraphicsOpacityEffect offscreen buffer clipping during interactive window stretch
        if self._fade_target is not None:
            self._clear_fade_effect()
        super().resizeEvent(event)
        self._sync_sidebar_density()
        self._update_location_time()

    def _show_notice(self, text: str) -> None:
        self.notice_label.setText(text)
        self.notice_label.setVisible(True)
        self._notice_timer.start(self._NOTICE_MS)

    # ------------------------------------------------------------------
    # Logout & shutdown
    # ------------------------------------------------------------------

    def verify_auth_session(self, now: Optional[datetime] = None) -> bool:
        """Check whether the bearer session token is still valid; force re-login if expired."""
        valid = self._auth.validate_token(self._auth_session.token, now=now)
        if valid is not None:
            return True
        self.shutdown()
        self._auth.logout(self._auth_session.token)
        self._settings.clear_session_state()
        message = "Session expired or revoked. Please sign in again."
        self.session_expired.emit(message)
        self.logout_requested.emit()
        return False

    def _confirm_discard_active_session(self, action: str) -> bool:
        if self.catalog_page is not None and self.catalog_page.is_dirty:
            if not self.catalog_page.confirm_discard_changes():
                return False
        session = self._active_session()
        if session is None:
            return True
        action_label = (
            tr("main.action_logout")
            if action == "Log Out"
            else tr("main.action_exit")
            if action == "Exit"
            else action
        )
        answer = QMessageBox.question(
            self,
            action_label,
            tr(
                "main.discard_on_action",
                session=session.session_id,
                box=session.box_code,
                action=action_label.lower() if language_manager().language == "vi" else action_label,
            ),
        )
        return answer == QMessageBox.StandardButton.Yes

    def shutdown(self) -> None:
        """Release camera, loading animation, and active timers prior to teardown."""
        self._clear_fade_effect()
        self.loading_screen.stop()
        self._clock_timer.stop()
        self._notice_timer.stop()
        self._session_timer.stop()
        if self.live_inspection_page is not None:
            self.live_inspection_page.clear_session()

    def _on_logout_clicked(self) -> None:
        if not self._confirm_discard_active_session("Log Out"):
            return
        self.shutdown()
        self._auth.logout(self._auth_session.token)
        self._settings.clear_session_state()
        self.logout_requested.emit()

    def closeEvent(self, event) -> None:  # noqa: N802 — Qt override
        if not self._confirm_discard_active_session("Exit"):
            event.ignore()
            return
        self.shutdown()
        super().closeEvent(event)
