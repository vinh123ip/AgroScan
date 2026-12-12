"""Settings page and connection dialog (D-028, v2 Progressive Disclosure).

``ConnectionSettingsForm`` is shared by the admin Settings page (where workstation
& display settings and service health are prominent and infrastructure settings are
neatly collapsed under ``Infrastructure & Server Connections (Advanced)``) and the
"Connection Settings" dialog on the login screen.
"""

from typing import Callable, Optional
from urllib.parse import urlparse

from PySide6.QtCore import QObject, QPointF, QRectF, QRunnable, QSize, Qt, QThreadPool, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtMultimedia import QMediaDevices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from agroscan.services import connection_checker
from agroscan.services.app_settings import AppSettings, ConnectionSettings
from agroscan.services.connection_checker import CheckResult
from agroscan.services.i18n import SUPPORTED_LANGUAGES, language_manager, set_language, tr
from agroscan.services.minio_storage_service import has_minio_credentials
from agroscan.ui.components.page_layout import (
    LinkButton,
    PageHeader,
    ScrollPage,
    SectionCard,
)
from agroscan.ui.theme import theme_manager


def _make_refresh_icon(color_hex: str = "#334155") -> QIcon:
    pix = QPixmap(36, 36)
    pix.fill(Qt.GlobalColor.transparent)
    pix.setDevicePixelRatio(2.0)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color_hex), 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.drawArc(QRectF(3.5, 3.5, 11.0, 11.0), 40 * 16, 285 * 16)
    head = QPainterPath()
    head.moveTo(11.6, 2.5)
    head.lineTo(14.5, 4.8)
    head.lineTo(11.4, 6.2)
    p.drawPath(head)
    p.end()
    return QIcon(pix)


class _CheckSignals(QObject):
    finished = Signal(str, bool, str)   # check_key, ok, message


class _CheckTask(QRunnable):
    """Run a connection check on the thread pool without blocking the Qt UI thread."""

    def __init__(self, key: str, func: Callable[[], CheckResult], signals: _CheckSignals) -> None:
        super().__init__()
        self._key, self._func, self._signals = key, func, signals

    def run(self) -> None:
        try:
            result = self._func()
        except Exception as exc:  # noqa: BLE001
            result = CheckResult(False, f"Unexpected error — {exc}")
        try:
            self._signals.finished.emit(self._key, result.ok, result.message)
        except RuntimeError:
            pass


class _ServiceHealthTile(QFrame):
    """Clean status card inside SERVICE HEALTH (PostgreSQL / Qwen-VL AI / Image Storage)."""

    def __init__(self, title: str, subtitle: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("HealthTile")
        self.setMinimumWidth(0)
        col = QVBoxLayout(self)
        col.setContentsMargins(14, 12, 14, 12)
        col.setSpacing(6)

        self.title_lbl = QLabel(title)
        self.title_lbl.setObjectName("HealthTitle")
        self.sub_lbl = QLabel(subtitle)
        self.sub_lbl.setObjectName("HealthSub")
        self.sub_lbl.setWordWrap(True)
        self.badge_lbl = QLabel("Not tested")
        self.badge_lbl.setObjectName("HealthBadge")
        self.badge_lbl.setProperty("state", "idle")

        col.addWidget(self.title_lbl)
        col.addWidget(self.sub_lbl)
        col.addWidget(self.badge_lbl, 0, Qt.AlignmentFlag.AlignLeft)

    def set_subtitle(self, text: str) -> None:
        self.sub_lbl.setText(text)

    def set_badge(self, state: str, text: str, tooltip: str = "") -> None:
        self.badge_lbl.setText(text)
        self.badge_lbl.setProperty("state", state)
        if tooltip:
            self.badge_lbl.setToolTip(tooltip)
        self.badge_lbl.style().unpolish(self.badge_lbl)
        self.badge_lbl.style().polish(self.badge_lbl)


class ConnectionSettingsForm(QWidget):
    """Workstation & Display + Service Health + Collapsible Infrastructure Settings."""

    saved = Signal()

    def __init__(
        self,
        settings: AppSettings,
        parent: Optional[QWidget] = None,
        *,
        advanced_expanded: bool = False,
        show_bottom_actions: bool = True,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._advanced_expanded = advanced_expanded
        self._show_bottom_actions = show_bottom_actions
        self._signals = _CheckSignals(self)
        self._signals.finished.connect(self._on_check_finished)
        self._status_labels: dict[str, QLabel] = {}
        self._test_buttons: dict[str, QPushButton] = {}
        self._health_tiles: dict[str, _ServiceHealthTile] = {}

        self._init_ui()
        language_manager().language_changed.connect(self.retranslate_ui)
        theme_manager().theme_changed.connect(self._sync_theme_combo)
        self.load()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _init_ui(self) -> None:
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        container = QWidget()
        container.setMinimumWidth(0)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        # 1. Workstation & Display (Always Open)
        self.station_card = SectionCard(tr("settings.workstation_section"))
        ws_grid = QGridLayout()
        ws_grid.setContentsMargins(0, 0, 0, 0)
        ws_grid.setHorizontalSpacing(18)
        ws_grid.setVerticalSpacing(14)
        ws_grid.setColumnStretch(0, 1)
        ws_grid.setColumnStretch(1, 1)

        self.station_name = self._make_line("STATION-01")
        self.station_name.setFixedHeight(38)

        self.language_combo = QComboBox()
        self.language_combo.setObjectName("FormCombo")
        self.language_combo.setFixedHeight(38)
        self.language_combo.setMinimumWidth(0)
        self.language_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.language_combo.setMinimumContentsLength(8)
        for code, label in SUPPORTED_LANGUAGES:
            self.language_combo.addItem(label, userData=code)

        self.camera_combo = QComboBox()
        self.camera_combo.setObjectName("FormCombo")
        self.camera_combo.setFixedHeight(38)
        self.camera_combo.setMinimumWidth(0)
        self.camera_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.camera_combo.setMinimumContentsLength(10)
        self.btn_refresh_cam = QPushButton()
        self.btn_refresh_cam.setObjectName("SecondaryButton")
        self.btn_refresh_cam.setStyleSheet("padding: 0px;")
        self.btn_refresh_cam.setIcon(_make_refresh_icon("#334155"))
        self.btn_refresh_cam.setIconSize(QSize(16, 16))
        self.btn_refresh_cam.setFixedSize(38, 38)
        self.btn_refresh_cam.setToolTip("Refresh connected camera devices")
        self.btn_refresh_cam.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh_cam.clicked.connect(lambda: self._fill_cameras(self._current_camera_id()))
        cam_holder = QWidget()
        cam_row = QHBoxLayout(cam_holder)
        cam_row.setContentsMargins(0, 0, 0, 0)
        cam_row.setSpacing(8)
        cam_row.addWidget(self.camera_combo, 1)
        cam_row.addWidget(self.btn_refresh_cam)

        self.theme_combo = QComboBox()
        self.theme_combo.setObjectName("FormCombo")
        self.theme_combo.setFixedHeight(38)
        self.theme_combo.setMinimumWidth(0)
        self.theme_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.theme_combo.setMinimumContentsLength(8)
        self.theme_combo.addItem(tr("settings.theme.light"), userData="light")
        self.theme_combo.addItem(tr("settings.theme.dark"), userData="dark")
        self.theme_combo.currentIndexChanged.connect(self._on_theme_combo_changed)

        self.lbl_station_name = QLabel("Station Name", objectName="InlineFormLabel")
        self.lbl_language = QLabel(tr("settings.language_label"), objectName="InlineFormLabel")
        self.lbl_camera = QLabel("Camera Device", objectName="InlineFormLabel")
        self.lbl_theme = QLabel(tr("settings.theme_label"), objectName="InlineFormLabel")

        ws_grid.addWidget(self._wrap_field(self.lbl_station_name, self.station_name), 0, 0)
        ws_grid.addWidget(self._wrap_field(self.lbl_language, self.language_combo), 0, 1)
        ws_grid.addWidget(self._wrap_field(self.lbl_camera, cam_holder), 1, 0)
        ws_grid.addWidget(self._wrap_field(self.lbl_theme, self.theme_combo), 1, 1)
        self.station_card.body.addLayout(ws_grid)
        layout.addWidget(self.station_card)

        # 2. Service Health (Always Open)
        self.health_card = SectionCard(tr("settings.health_section"))
        h_row = QHBoxLayout()
        h_row.setSpacing(12)
        self._health_tiles["db"] = _ServiceHealthTile("PostgreSQL", "127.0.0.1:5432")
        self._health_tiles["ai"] = _ServiceHealthTile("Qwen-VL AI", "127.0.0.1:8000")
        self._health_tiles["storage"] = _ServiceHealthTile("Image Storage", "Local / SMB Share")
        for tile in self._health_tiles.values():
            h_row.addWidget(tile, 1)
        self.health_card.body.addLayout(h_row)
        layout.addWidget(self.health_card)

        # 3. Collapsible Infrastructure & Server Connections (Advanced)
        self.adv_header_card = QFrame()
        self.adv_header_card.setObjectName("FormCard")
        adv_head_row = QHBoxLayout(self.adv_header_card)
        adv_head_row.setContentsMargins(18, 14, 18, 14)
        adv_head_row.setSpacing(10)

        self.adv_chevron_lbl = QLabel("›")
        self.adv_chevron_lbl.setObjectName("InlineFormLabel")
        self.adv_title_lbl = QLabel(tr("settings.advanced_title"))
        self.adv_title_lbl.setObjectName("InlineFormLabel")
        self.adv_env_badge = QLabel(tr("settings.env_badge"))
        self.adv_env_badge.setObjectName("NeutralBadge")
        self.btn_toggle_advanced = LinkButton(tr("settings.expand_edit"))
        self.btn_toggle_advanced.clicked.connect(self._toggle_advanced)

        adv_head_row.addWidget(self.adv_chevron_lbl)
        adv_head_row.addWidget(self.adv_title_lbl)
        adv_head_row.addWidget(self.adv_env_badge)
        adv_head_row.addStretch(1)
        adv_head_row.addWidget(self.btn_toggle_advanced)
        layout.addWidget(self.adv_header_card)

        self.advanced_container = QWidget()
        adv_layout = QVBoxLayout(self.advanced_container)
        adv_layout.setContentsMargins(0, 0, 0, 0)
        adv_layout.setSpacing(14)

        # Database server
        db_card = SectionCard("Database Server (PostgreSQL)")
        db_form = self._make_form()
        self.db_host = self._make_line("e.g. 192.168.1.10")
        self.db_port = QSpinBox()
        self.db_port.setObjectName("FormSpin")
        self.db_port.setRange(1, 65535)
        self.db_name = self._make_line("agroscan")
        self.db_user = self._make_line("agroscan")
        db_form.addRow(self._label("Server IP / Host"), self.db_host)
        db_form.addRow(self._label("Port"), self.db_port)
        db_form.addRow(self._label("Database"), self.db_name)
        db_form.addRow(self._label("User"), self.db_user)
        db_card.body.addLayout(db_form)
        db_card.body.addLayout(self._make_test_row("db", "Test Connection"))
        adv_layout.addWidget(db_card)

        # AI service
        ai_card = SectionCard("AI Service (Qwen-VL)")
        ai_form = self._make_form()
        self.ai_url = self._make_line("e.g. http://192.168.1.10:8000")
        self.ai_model = self._make_line("auto (detect loaded LM Studio model)")
        self.ai_timeout = QSpinBox()
        self.ai_timeout.setObjectName("FormSpin")
        self.ai_timeout.setRange(1, 120)
        self.ai_timeout.setSuffix(" s")
        ai_form.addRow(self._label("Service URL"), self.ai_url)
        ai_form.addRow(self._label("Model ID"), self.ai_model)
        ai_form.addRow(self._label("Timeout"), self.ai_timeout)
        ai_card.body.addLayout(ai_form)
        ai_card.body.addLayout(self._make_test_row("ai", "Test Connection"))
        adv_layout.addWidget(ai_card)

        # Image storage (Local/SMB or MinIO S3)
        self.storage_card = SectionCard("Image Storage (MinIO S3 / SMB Share)")
        storage_form = self._make_form()

        self.storage_backend_combo = QComboBox()
        self.storage_backend_combo.setObjectName("FormCombo")
        self.storage_backend_combo.setMinimumWidth(0)
        self.storage_backend_combo.addItem(tr("settings.storage_backend.local_smb"), userData="local_smb")
        self.storage_backend_combo.addItem(tr("settings.storage_backend.minio"), userData="minio")
        self.lbl_storage_backend = self._label(tr("settings.storage_backend"))
        storage_form.addRow(self.lbl_storage_backend, self.storage_backend_combo)

        self.smb_path_row_widget = QWidget()
        path_row = QHBoxLayout(self.smb_path_row_widget)
        path_row.setContentsMargins(0, 0, 0, 0)
        path_row.setSpacing(8)
        self.storage_path = self._make_line(r"e.g. \\SERVER_IP\AgroScan_Data")
        browse = QPushButton("Browse…")
        browse.setObjectName("SecondaryButton")
        browse.setFixedHeight(38)
        browse.clicked.connect(self._on_browse_storage)
        path_row.addWidget(self.storage_path)
        path_row.addWidget(browse)
        self.lbl_storage_folder = self._label("Folder")
        storage_form.addRow(self.lbl_storage_folder, self.smb_path_row_widget)

        self.minio_endpoint = self._make_line("e.g. 192.168.1.10:9000")
        self.minio_bucket = self._make_line("agroscan-evidence")
        self.minio_secure = QCheckBox(tr("settings.minio_tls"))
        self.minio_creds_status = QLabel("")
        self.minio_creds_status.setObjectName("HintLabel")
        self.minio_creds_status.setWordWrap(True)
        self.lbl_minio_endpoint = self._label(tr("settings.minio_endpoint"))
        self.lbl_minio_bucket = self._label(tr("settings.minio_bucket"))
        self.lbl_minio_creds = self._label(tr("settings.minio_creds"))
        storage_form.addRow(self.lbl_minio_endpoint, self.minio_endpoint)
        storage_form.addRow(self.lbl_minio_bucket, self.minio_bucket)
        storage_form.addRow(self._label(""), self.minio_secure)
        storage_form.addRow(self.lbl_minio_creds, self.minio_creds_status)

        self.storage_card.body.addLayout(storage_form)
        self.storage_card.body.addLayout(self._make_test_row("storage", "Test Access"))
        adv_layout.addWidget(self.storage_card)

        layout.addWidget(self.advanced_container)
        self._apply_advanced_visibility()

        # Status & Action buttons
        actions = QHBoxLayout()
        self.saved_label = QLabel("")
        self.saved_label.setObjectName("HintLabel")
        self.saved_label.setWordWrap(True)
        self.saved_label.setMinimumWidth(0)
        actions.addWidget(self.saved_label, 1)

        self.btn_test_all = QPushButton(tr("settings.test_all"))
        self.btn_test_all.setObjectName("SecondaryButton")
        self.btn_reset = QPushButton(tr("settings.revert"))
        self.btn_reset.setObjectName("SecondaryButton")
        self.btn_save = QPushButton(tr("settings.save"))
        self.btn_save.setObjectName("PrimaryButton")
        for btn in (self.btn_test_all, self.btn_reset, self.btn_save):
            btn.setFixedHeight(40)
            btn.setMinimumWidth(104)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if self._show_bottom_actions:
                actions.addWidget(btn)
        if not self._show_bottom_actions:
            self.btn_reset.setFixedHeight(36)
            adv_reset_row = QHBoxLayout()
            adv_reset_row.addStretch(1)
            adv_reset_row.addWidget(self.btn_reset)
            adv_layout.addLayout(adv_reset_row)
        layout.addLayout(actions)

        outer.addWidget(container, 1)
        outer.addStretch(0)

        self.db_host.textChanged.connect(self._refresh_health_subtitles)
        self.db_port.valueChanged.connect(lambda _: self._refresh_health_subtitles())
        self.ai_url.textChanged.connect(self._refresh_health_subtitles)
        self.storage_path.textChanged.connect(self._refresh_health_subtitles)
        self.storage_backend_combo.currentIndexChanged.connect(self._on_storage_backend_changed)
        self.minio_endpoint.textChanged.connect(self._refresh_health_subtitles)
        self.minio_bucket.textChanged.connect(self._refresh_health_subtitles)

        self.btn_test_all.clicked.connect(self._on_test_all)
        self.btn_reset.clicked.connect(self.load)
        self.btn_save.clicked.connect(self._on_save)

    @staticmethod
    def _wrap_field(label: QLabel, widget: QWidget) -> QWidget:
        cell = QWidget()
        cell.setMinimumWidth(0)
        lay = QVBoxLayout(cell)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(label)
        lay.addWidget(widget)
        return cell

    def _toggle_advanced(self) -> None:
        self._advanced_expanded = not self._advanced_expanded
        self._apply_advanced_visibility()

    def _apply_advanced_visibility(self) -> None:
        self.advanced_container.setVisible(self._advanced_expanded)
        self.adv_chevron_lbl.setText("⌄" if self._advanced_expanded else "›")
        self.btn_toggle_advanced.setText(
            tr("settings.collapse_edit") if self._advanced_expanded else tr("settings.expand_edit")
        )

    def _on_storage_backend_changed(self, _index: int = 0) -> None:
        is_minio = (self.storage_backend_combo.currentData() or "local_smb") == "minio"
        for widget in (self.lbl_storage_folder, self.smb_path_row_widget):
            widget.setVisible(not is_minio)
        for widget in (
            self.lbl_minio_endpoint,
            self.minio_endpoint,
            self.lbl_minio_bucket,
            self.minio_bucket,
            self.minio_secure,
            self.lbl_minio_creds,
            self.minio_creds_status,
        ):
            widget.setVisible(is_minio)
        has_ak, has_sk = has_minio_credentials()
        self.minio_creds_status.setText(
            tr("settings.minio_creds_ok") if (has_ak and has_sk) else tr("settings.minio_creds_missing")
        )
        self._refresh_health_subtitles()

    def _refresh_health_subtitles(self) -> None:
        host = self.db_host.text().strip() or "127.0.0.1"
        self._health_tiles["db"].set_subtitle(f"{host}:{self.db_port.value()}")
        raw_ai = self.ai_url.text().strip() or "http://127.0.0.1:8000"
        parsed = urlparse(raw_ai)
        ai_sub = parsed.netloc or raw_ai
        self._health_tiles["ai"].set_subtitle(ai_sub)
        if (self.storage_backend_combo.currentData() or "local_smb") == "minio":
            ep = self.minio_endpoint.text().strip() or "127.0.0.1:9000"
            bkt = self.minio_bucket.text().strip() or "agroscan-evidence"
            st_sub = f"MinIO · {ep}/{bkt}"
        else:
            raw_st = self.storage_path.text().strip()
            if not raw_st or "SERVER_IP" in raw_st:
                st_sub = "Local / SMB Share"
            else:
                st_sub = raw_st if len(raw_st) <= 28 else f"…{raw_st[-26:]}"
        self._health_tiles["storage"].set_subtitle(st_sub)

    def retranslate_ui(self, _lang: str = "") -> None:
        for card, key in (
            (self.station_card, "settings.workstation_section"),
            (self.health_card, "settings.health_section"),
        ):
            t_lbl = card.findChild(QLabel, "FormSectionTitle")
            if t_lbl is not None:
                t_lbl.setText(tr(key).upper())
        self.lbl_language.setText(tr("settings.language_label"))
        self.lbl_theme.setText(tr("settings.theme_label"))
        self.theme_combo.setItemText(0, tr("settings.theme.light"))
        self.theme_combo.setItemText(1, tr("settings.theme.dark"))
        self.adv_title_lbl.setText(tr("settings.advanced_title"))
        self.adv_env_badge.setText(tr("settings.env_badge"))
        self.lbl_storage_backend.setText(tr("settings.storage_backend"))
        self.storage_backend_combo.setItemText(0, tr("settings.storage_backend.local_smb"))
        self.storage_backend_combo.setItemText(1, tr("settings.storage_backend.minio"))
        self.lbl_minio_endpoint.setText(tr("settings.minio_endpoint"))
        self.lbl_minio_bucket.setText(tr("settings.minio_bucket"))
        self.minio_secure.setText(tr("settings.minio_tls"))
        self.lbl_minio_creds.setText(tr("settings.minio_creds"))
        self._apply_advanced_visibility()
        self.btn_test_all.setText(tr("settings.test_all"))
        self.btn_reset.setText(tr("settings.revert"))
        self.btn_save.setText(tr("settings.save"))

    def _make_test_row(self, key: str, text: str) -> QHBoxLayout:
        row = QHBoxLayout()
        button = QPushButton(text)
        button.setObjectName("SecondaryButton")
        button.setFixedHeight(36)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(lambda: self._run_check(key))
        status = QLabel("Not tested")
        status.setObjectName("CheckStatus")
        status.setProperty("state", "idle")
        status.setWordWrap(True)
        row.addWidget(button)
        row.addWidget(status, 1)
        self._test_buttons[key] = button
        self._status_labels[key] = status
        return row

    @staticmethod
    def _make_form() -> QFormLayout:
        form = QFormLayout()
        form.setSpacing(12)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        return form

    @staticmethod
    def _make_line(placeholder: str) -> QLineEdit:
        field = QLineEdit()
        field.setObjectName("FormField")
        field.setMinimumWidth(0)
        field.setPlaceholderText(placeholder)
        return field

    @staticmethod
    def _label(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("FormLabel")
        return label

    # ------------------------------------------------------------------
    # Load / save
    # ------------------------------------------------------------------

    def load(self) -> None:
        cfg = self._settings.load()
        self.db_host.setText(cfg.db_host)
        self.db_port.setValue(cfg.db_port)
        self.db_name.setText(cfg.db_name)
        self.db_user.setText(cfg.db_user)
        self.ai_url.setText(cfg.ai_url)
        self.ai_model.setText(cfg.ai_model or "auto")
        self.ai_timeout.setValue(cfg.ai_timeout_s)
        self.storage_path.setText(cfg.storage_path)
        backend_idx = self.storage_backend_combo.findData(cfg.storage_backend)
        self.storage_backend_combo.blockSignals(True)
        self.storage_backend_combo.setCurrentIndex(max(backend_idx, 0))
        self.storage_backend_combo.blockSignals(False)
        self.minio_endpoint.setText(cfg.minio_endpoint)
        self.minio_bucket.setText(cfg.minio_bucket)
        self.minio_secure.setChecked(bool(cfg.minio_secure))
        self.station_name.setText(cfg.station_name)
        self._fill_cameras(cfg.camera_id)
        lang_idx = self.language_combo.findData(cfg.language)
        self.language_combo.setCurrentIndex(max(lang_idx, 0))
        self._sync_theme_combo(cfg.theme)
        self._on_storage_backend_changed()
        self.saved_label.setText("")

    def current_settings(self) -> ConnectionSettings:
        return ConnectionSettings(
            db_host=self.db_host.text().strip(),
            db_port=self.db_port.value(),
            db_name=self.db_name.text().strip(),
            db_user=self.db_user.text().strip(),
            ai_url=self.ai_url.text().strip(),
            ai_timeout_s=self.ai_timeout.value(),
            ai_model=self.ai_model.text().strip() or "auto",
            storage_path=self.storage_path.text().strip(),
            storage_backend=str(self.storage_backend_combo.currentData() or "local_smb"),
            minio_endpoint=self.minio_endpoint.text().strip() or "127.0.0.1:9000",
            minio_bucket=self.minio_bucket.text().strip() or "agroscan-evidence",
            minio_secure=self.minio_secure.isChecked(),
            camera_id=self._current_camera_id(),
            station_name=self.station_name.text().strip() or "STATION-01",
            language=self.language_combo.currentData() or "en",
            ui_scale=100,
            theme=self.theme_combo.currentData() or "light",
        )

    def _on_theme_combo_changed(self, _index: int) -> None:
        chosen = self.theme_combo.currentData() or "light"
        if chosen != theme_manager().theme:
            theme_manager().set_theme(chosen)
            cfg = self._settings.load()
            if cfg.theme != chosen:
                cfg.theme = chosen
                self._settings.save(cfg)

    def _sync_theme_combo(self, active_theme: str) -> None:
        idx = self.theme_combo.findData(active_theme)
        self.theme_combo.blockSignals(True)
        self.theme_combo.setCurrentIndex(max(idx, 0))
        self.theme_combo.blockSignals(False)
        self.btn_refresh_cam.setIcon(
            _make_refresh_icon("#CBD5E1" if active_theme == "dark" else "#334155")
        )

    def _on_save(self) -> None:
        cfg = self.current_settings()
        self._settings.save(cfg)
        set_language(cfg.language)
        theme_manager().set_theme(cfg.theme)
        self.saved_label.setText("✓  Settings saved.")
        self.saved.emit()

    def _fill_cameras(self, selected_id: str) -> None:
        self.camera_combo.clear()
        self.camera_combo.addItem("System default camera", userData="")
        for device in QMediaDevices.videoInputs():
            device_id = bytes(device.id()).decode(errors="replace")
            self.camera_combo.addItem(device.description(), userData=device_id)
        index = self.camera_combo.findData(selected_id)
        self.camera_combo.setCurrentIndex(max(index, 0))

    def _current_camera_id(self) -> str:
        return self.camera_combo.currentData() or ""

    def _on_browse_storage(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select image storage folder")
        if folder:
            self.storage_path.setText(folder)

    # ------------------------------------------------------------------
    # Connection checks
    # ------------------------------------------------------------------

    def _on_test_all(self) -> None:
        for key in self._test_buttons:
            self._run_check(key)

    def _run_check(self, key: str) -> None:
        cfg = self.current_settings()
        checks: dict[str, Callable[[], CheckResult]] = {
            "db": lambda: connection_checker.check_database(
                cfg.db_host,
                cfg.db_port,
                dbname=cfg.db_name,
                user=cfg.db_user,
            ),
            "ai": lambda: connection_checker.check_ai_service(cfg.ai_url, cfg.ai_timeout_s),
            "storage": lambda: connection_checker.check_storage(cfg.storage_path, settings=cfg),
        }
        self._test_buttons[key].setEnabled(False)
        self._set_status(key, "running", "Testing…")
        QThreadPool.globalInstance().start(_CheckTask(key, checks[key], self._signals))

    def _on_check_finished(self, key: str, ok: bool, message: str) -> None:
        self._test_buttons[key].setEnabled(True)
        self._set_status(key, "ok" if ok else "error", ("✓  " if ok else "×  ") + message, raw_msg=message)

    def _set_status(self, key: str, state: str, text: str, *, raw_msg: str = "") -> None:
        label = self._status_labels[key]
        label.setText(text)
        label.setProperty("state", state)
        label.style().unpolish(label)
        label.style().polish(label)

        tile = self._health_tiles.get(key)
        if tile is not None:
            if state == "running":
                badge_txt = "● Testing…"
            elif state == "ok":
                badge_txt = "● Connected" if key == "db" else ("● Online" if key == "ai" else "● Ready")
            elif state == "error":
                badge_txt = "× Offline"
            else:
                badge_txt = "Not tested"
            tile.set_badge(state, badge_txt, tooltip=raw_msg or text)


class SettingsPage(ScrollPage):
    """Admin Settings page — Workstation & Display, Service Health, and collapsible Advanced Infrastructure."""

    settings_saved = Signal()

    def __init__(self, settings: AppSettings, parent: Optional[QWidget] = None) -> None:
        super().__init__("SettingsPage", parent)
        self.form = ConnectionSettingsForm(
            settings,
            advanced_expanded=False,
            show_bottom_actions=False,
        )

        self.header = PageHeader(tr("settings.title"), tr("settings.subtitle"), is_mock=False)
        self.header.add_action_widget(self.form.btn_test_all)
        self.header.add_action_widget(self.form.btn_save)

        self.body.addWidget(self.header)
        self.form.saved.connect(self.settings_saved)
        self.body.addWidget(self.form)
        self.body.addStretch()
        language_manager().language_changed.connect(self._retranslate_header)

    def _retranslate_header(self, _lang: str = "") -> None:
        self.header.set_text(tr("settings.title"), tr("settings.subtitle"))


class ConnectionSettingsDialog(QDialog):
    """Connection configuration dialog opened from LoginDialog before signing in."""

    def __init__(self, settings: AppSettings, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("AppDialog")
        self.setWindowTitle("AgroScan — Connection Settings")
        self.resize(760, 820)

        page = ScrollPage("DialogPage")
        page.body.addWidget(PageHeader("Connection Settings", "", is_mock=False))
        self.form = ConnectionSettingsForm(
            settings,
            advanced_expanded=True,
            show_bottom_actions=True,
        )
        self.form.saved.connect(self.accept)
        page.body.addWidget(self.form)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(page)
