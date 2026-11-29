
from datetime import datetime
import os
from typing import Callable, Optional

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QPropertyAnimation, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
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
from agroscan.services.i18n import language_manager, set_language, tr
from agroscan.services.app_settings import AppSettings
from agroscan.services.evidence_service import configure_evidence_storage
from agroscan.services.mock_auth import MockAuthService
from agroscan.services.mock_repository import MockRepository
from agroscan.services.postgres_repository import PostgresRepository
from agroscan.ui.components.loading_screen import LoadingScreen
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
        self._user = user
        self._auth = auth_service
        self._repo = repo
        self._settings = settings or AppSettings()
        set_language(self._settings.load().language)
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
        self.resize(1440, 900)
        self.setMinimumSize(960, 640)

        self._location_name = os.environ.get("AGROSCAN_LOCATION", "").strip() or "Đà Nẵng"
        self._pages: dict[PageKey, QWidget] = {}
        self._nav_items: dict[PageKey, QListWidgetItem] = {}
        self._current_key: Optional[PageKey] = None
        self._pending_key: Optional[PageKey] = None
        self._is_loading = False
        self._assessment_record: Optional[InspectionRecord] = None
        self._fade_target: Optional[QWidget] = None
        self._page_transition_anim: Optional[QPropertyAnimation] = None

        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._session_timer = QTimer(self)
        self._session_timer.setInterval(self._SESSION_CHECK_MS)
        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(1000)

        self._init_ui()
        self._connect_signals()
        language_manager().language_changed.connect(self._translate_header)
        self._translate_header()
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

        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(24, 32, 24, 24)
        layout.setSpacing(12)

        brand = QLabel("AgroScan")
        brand.setObjectName("Brand")
        self.brand_subtitle = QLabel(tr("header.brand_subtitle"))
        self.brand_subtitle.setObjectName("BrandSubtitle")
        layout.addWidget(brand)
        layout.addWidget(self.brand_subtitle)
        layout.addSpacing(20)

        self.navigation = QListWidget()
        self.navigation.setObjectName("Navigation")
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
        section_font.setPixelSize(15)
        section_font.setWeight(QFont.Weight.ExtraBold)
        section_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.8)

        item_font = QFont("Inter")
        item_font.setPixelSize(14)
        item_font.setWeight(QFont.Weight.Medium)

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
                header.setSizeHint(QSize(0, 32 if is_first_section else 42))
                self.navigation.addItem(header)
            item = QListWidgetItem(tr(f"nav.page.{spec.key.value}"))
            item.setFont(item_font)
            item.setData(Qt.ItemDataRole.UserRole, spec.key)
            item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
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
        header.setFixedHeight(72)

        layout = QHBoxLayout(header)
        layout.setContentsMargins(24, 0, 24, 0)
        layout.setSpacing(10)

        self.breadcrumb = QLabel("AgroScan")
        self.breadcrumb.setObjectName("Breadcrumb")
        self.breadcrumb.setMinimumWidth(80)
        layout.addWidget(self.breadcrumb)
        layout.addStretch()

        self.notice_label = QLabel("")
        self.notice_label.setObjectName("HeaderNotice")
        self.notice_label.setVisible(False)
        layout.addWidget(self.notice_label, alignment=Qt.AlignmentFlag.AlignVCenter)
        layout.addSpacing(8)

        self.language_button = QPushButton("EN  |  VI")
        self.language_button.setObjectName("LangToggleButton")
        self.language_button.setFixedHeight(34)
        self.language_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.language_button.clicked.connect(self._toggle_language)

        self.btn_notification = QPushButton()
        self.btn_notification.setObjectName("NotificationButton")
        self.btn_notification.setIcon(_make_bell_icon("#334155"))
        self.btn_notification.setIconSize(QSize(18, 18))
        self.btn_notification.setFixedSize(36, 36)
        self.btn_notification.setCursor(Qt.CursorShape.PointingHandCursor)

        self.location_time_label = QLabel("")
        self.location_time_label.setObjectName("LocationTimeLabel")
        self.location_time_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sample_time_text = f"{self._location_name}, 88:88:88"
        self.location_time_label.setMinimumWidth(
            self.location_time_label.fontMetrics().horizontalAdvance(sample_time_text) + 28
        )

        self.date_label = QLabel("")
        self.date_label.setObjectName("DateLabel")
        self.date_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.date_label.setMinimumWidth(
            self.date_label.fontMetrics().horizontalAdvance("88/88/8888") + 28
        )

        for widget in (
            self.language_button,
            self.btn_notification,
            self.location_time_label,
            self.date_label,
        ):
            layout.addWidget(widget, alignment=Qt.AlignmentFlag.AlignVCenter)
        return header

    def _update_location_time(self) -> None:
        now = datetime.now()
        self.location_time_label.setText(f"{self._location_name}, {now:%H:%M:%S}")
        self.date_label.setText(f"{now:%d/%m/%Y}")

    def _toggle_language(self) -> None:
        cfg = self._settings.load()
        cfg.language = language_manager().toggle_language()
        self._settings.save(cfg)

    def _translate_header(self, _language: str = "") -> None:
        self.brand_subtitle.setText(tr("header.brand_subtitle"))
        self.account_logout_action.setText(tr("header.logout"))
        self.account_button.retranslate()
        self.btn_notification.setToolTip(tr("header.notifications_tooltip"))
        self.language_button.setText(
            "VI  |  EN" if language_manager().language == "vi" else "EN  |  VI"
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
            return ReportsPage(self._repo)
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
        if catalog is not None and intake is not None:
            catalog.catalog_changed.connect(intake.refresh_catalog_data)

        live = self.live_inspection_page
        result = self.assessment_result_page
        if intake is None or live is None or result is None:
            return

        intake.session_requested.connect(self._on_session_requested)
        intake.resume_requested.connect(lambda: self.navigate_to(PageKey.LIVE_INSPECTION))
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
            hist.search_field.setText(box_code_text)
            hist.refresh()
        self.navigate_to(PageKey.INSPECTION_HISTORY)

    def _on_review_submitted(self, record: InspectionRecord) -> None:
        if self.box_intake_page is not None:
            self.box_intake_page.refresh_catalog_data()
        if record.review is not None:
            self._show_notice(
                f"✔  Box {record.session.box_code} marked as {record.review.decision.value}"
            )

    def _on_session_requested(self, box_code: BoxCode, order: Order, notes: str) -> None:
        def warn(message: str) -> None:
            QMessageBox.warning(self, "Session In Progress", message)

        if self._release_active_session(box_code, warn):
            self._open_session(box_code, order, notes)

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

    def _open_session(self, box_code: BoxCode, order: Order, notes: str) -> None:
        station = self._settings.load().station_name
        try:
            session = self._repo.create_session(box_code, order, self._user.username, station)
        except ValueError as exc:
            QMessageBox.warning(self, "Inspection could not be opened", str(exc))
            return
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
        label = get_spec(key).label
        self._pending_key = key
        self._is_loading = True
        self.breadcrumb.setText(f"AgroScan  /  Loading {label}…")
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

    def _update_breadcrumb(self, key: PageKey) -> None:
        spec = get_spec(key)
        parts = ["AgroScan"]
        if spec.parent is not None:
            parts.append(tr(f"nav.page.{spec.parent.value}"))
        parts.append(tr(f"nav.page.{key.value}"))
        session = self._active_session()
        text = "  /  ".join(parts)
        if spec.parent is not None and session is not None:
            text += f"   ·   {session.session_id}"
        self.breadcrumb.setText(text)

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
        answer = QMessageBox.question(
            self, action,
            f"Session {session.session_id} for box {session.box_code} has not been "
            f"submitted and will be discarded. {action} anyway?",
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
