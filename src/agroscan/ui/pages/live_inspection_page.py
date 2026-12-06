"""Live Inspection page — steps 4–5: camera preview, evidence capture, deep analysis.

A live camera is mandatory: without one the page shows a blocking
"No camera detected" state and nothing can be captured.

UI-shell phase: the camera feed and captures are real (QtMultimedia), while
realtime counts, detection results and deep analysis are simulated
(``services.mock_ai``) and labelled as such. Captured images stay in memory
only — saving to SMB with SHA-256 (D-026) comes with the storage layer.
"""

import atexit
from collections import deque
from datetime import datetime
import logging
from pathlib import Path
from typing import Optional
import weakref

from PySide6.QtCore import QBuffer, QIODevice, QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFont, QImage, QImageReader, QKeySequence, QPainter, QPen, QPixmap, QShortcut
from PySide6.QtMultimedia import (
    QCamera,
    QCameraDevice,
    QImageCapture,
    QMediaCaptureSession,
    QMediaDevices,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from agroscan.models.inspection_models import (
    AuditEvent,
    BatchCountSummary,
    DetectedUnit,
    BoxCoverageStatus,
    BoxZone,
    DetectionResult,
    EvidenceImage,
    InspectionRecord,
    InspectionSession,
    REQUIRED_COVERAGE_ZONES,
    aggregate_batch_detections,
    compute_box_coverage,
    summarize_batches,
)
from agroscan.models.vlm_models import VlmAnalysis
from agroscan.services import mock_ai, rule_engine, vlm_client
from agroscan.services.app_settings import AppSettings
from agroscan.services.evidence_service import capture_and_save_evidence, load_evidence_qimage
from agroscan.services.i18n import language_manager, tr
from agroscan.services.container_classifier import ContainerCheckResult
from agroscan.services.khang_ai_adapter import KhangAiAdapter
from agroscan.services.yolo_engine import (
    YoloEngine,
    YoloInferenceOutput,
    YoloInferenceThread,
    draw_detections_on_qimage,
)
from agroscan.ui.components.evidence_strip import EvidenceStrip
from agroscan.ui.components.live_video_overlay import LiveVideoOverlayWidget
from agroscan.ui.components.page_layout import SectionCard, make_hint
from agroscan.ui.components.status_badge import StatusBadge
from agroscan.ui.components.vlm_result_panel import VlmResultPanel


_LOG = logging.getLogger(__name__)
_ACTIVE_PREVIEW_LIFETIMES: weakref.WeakSet["_PreviewLifetime"] = weakref.WeakSet()
_ATEXIT_SHUTTING_DOWN = False


class _PreviewLifetime(QObject):
    """Keep preview QThreads parented safely outside LiveInspectionPage lifetime."""

    def __init__(
        self, engines: tuple[YoloEngine, ...], owner: Optional[QObject] = None
    ) -> None:
        app = QApplication.instance()
        super().__init__(app)
        self.workers = tuple(YoloInferenceThread(engine, self) for engine in engines)
        self._closed = False
        self._signals_disconnected = False
        self._owner_ref = weakref.ref(owner) if owner is not None else None
        _ACTIVE_PREVIEW_LIFETIMES.add(self)
        if owner is not None:
            owner.destroyed.connect(self.shutdown)
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    def stop(self, wait_ms: int = 5000, *, permanent: bool = False) -> None:
        if self._closed:
            return
        for worker in self.workers:
            try:
                worker.stop_worker(wait_ms=0, permanent=permanent)
            except RuntimeError:
                pass
        for worker in self.workers:
            try:
                if not worker.wait(wait_ms):
                    raise RuntimeError("Could not join preview inference worker")
            except RuntimeError as exc:
                if "Could not join" in str(exc):
                    raise

    @Slot()
    def shutdown(self, *, defer_delete: bool = True) -> None:
        if self._closed:
            return
        if not self._signals_disconnected:
            self._signals_disconnected = True
            for worker in self.workers:
                for sig in (worker.inference_ready, worker.inference_error):
                    try:
                        sig.disconnect()
                    except (RuntimeError, TypeError):
                        pass
        unjoined: list[YoloInferenceThread] = []
        for worker in self.workers:
            try:
                worker.stop_worker(wait_ms=0, permanent=True)
            except RuntimeError:
                pass
        for worker in self.workers:
            try:
                if not worker.wait(10000):
                    unjoined.append(worker)
            except RuntimeError:
                pass
        if unjoined:
            raise RuntimeError("Could not join preview inference worker")

        owner = self._owner_ref() if self._owner_ref is not None else None
        if owner is not None:
            try:
                owner.destroyed.disconnect(self.shutdown)
            except (RuntimeError, TypeError):
                pass
        app = QApplication.instance()
        if app is not None:
            try:
                app.aboutToQuit.disconnect(self.shutdown)
            except (RuntimeError, TypeError):
                pass
        self._closed = True
        if (
            defer_delete
            and not _ATEXIT_SHUTTING_DOWN
            and app is not None
            and not QApplication.closingDown()
        ):
            try:
                self.deleteLater()
            except RuntimeError:
                pass


def _shutdown_all_preview_lifetimes() -> None:
    global _ATEXIT_SHUTTING_DOWN
    _ATEXIT_SHUTTING_DOWN = True
    for lifetime in list(_ACTIVE_PREVIEW_LIFETIMES):
        try:
            lifetime.shutdown(defer_delete=False)
        except RuntimeError as exc:
            _LOG.warning("Preview worker did not stop cleanly at exit: %s", exc)


atexit.register(_shutdown_all_preview_lifetimes)


class _ZonePill(QLabel):
    """Clickable side pill (Top / Left / Right / Bottom / Inner)."""

    clicked = Signal()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 — Qt override
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class LiveInspectionPage(QWidget):

    inspection_finished = Signal(object)   # InspectionRecord (chưa gửi duyệt)
    next_box_scanned    = Signal(str)      # D-020: quét hộp mới khi đang kiểm tra
    session_discarded   = Signal()

    _REALTIME_INTERVAL_MS = 400
    _SMOOTHING_FRAMES     = 5

    def __init__(self, settings: AppSettings, parent: Optional[QWidget] = None, *, demo: bool = False) -> None:
        super().__init__(parent)
        self.setObjectName("LiveInspectionPage")
        self._settings = settings
        self._demo = demo

        self._session: Optional[InspectionSession] = None
        self._evidence: list[EvidenceImage] = []
        self._images: list[QImage] = []
        self._detection: Optional[DetectionResult] = None
        self._deep_analysis: Optional[VlmAnalysis] = None
        self._session_audit: list[AuditEvent] = []
        self._analysis_token = 0
        self._is_analyzing = False
        self._frame_history: dict[str, deque] = {}

        # Request/session correlation and capture failure tracking
        self._session_generation = 0
        self._capture_requests: dict[int, tuple[int, str, BoxZone]] = {}
        self._retired_capture_ids: dict[int, None] = {}
        self._preview_revision = 0
        self._preview_request_id = 0
        self._last_completed_preview_id = 0
        self._frame_token = 0
        self._sim_frame_token = 0
        self._preview_requests: dict[int, tuple[int, str, int, Optional[QImage]]] = {}
        self._capture_analysis_error: Optional[str] = None

        # Multi-batch & staged evidence state (3.3.5.6)
        self._active_batch: int = 1
        self._total_batches: int = 1
        self._batch_notes: dict[int, str] = {}
        self._latest_frame_counts: dict[str, int] = {}
        # Pending (unsaved) images added with the "+" tile, per box side:
        # (preview QImage, original bytes, format, file path)
        self._staged: dict[BoxZone, list[tuple[QImage, bytes, str, str]]] = {}
        self._is_sim_mode: bool = False
        self._imported_feed_active: bool = False
        self._imported_file_name: str = ""
        self._custom_original: Optional[tuple[bytes, str]] = None
        self._custom_sim_image: Optional[QImage] = None
        self._current_raw_sim_image: Optional[QImage] = None
        self._current_sim_image: Optional[QImage] = None

        # YOLOv8 ONNX Runtime engine & background QThread worker (T1.4)
        self._yolo_engine = YoloEngine()
        self._khang_adapter = KhangAiAdapter()
        self._khang_apple_engine = YoloEngine()
        self._preview_lifetime = _PreviewLifetime(
            (self._yolo_engine, self._khang_apple_engine),
            owner=self,
        )
        self._yolo_worker, self._khang_yolo_worker = self._preview_lifetime.workers
        self._last_container_check: Optional[ContainerCheckResult] = None
        self._active_khang_presets: tuple[str, ...] = ()
        self._khang_load_error: Optional[str] = None
        self._failed_evidence_items: set[int] = set()

        self._camera: Optional[QCamera] = None
        self._media_devices = QMediaDevices(self)
        self._capture_session = QMediaCaptureSession(self)
        self._image_capture = QImageCapture(self)
        self._capture_session.setImageCapture(self._image_capture)

        self._realtime_timer = QTimer(self)
        self._realtime_timer.setInterval(self._REALTIME_INTERVAL_MS)

        self._init_ui()
        self._connect_signals()
        self._set_session_widgets_enabled(False)

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _init_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        page_scroll = QScrollArea()
        page_scroll.setObjectName("PageScrollArea")
        page_scroll.setFrameShape(QFrame.Shape.NoFrame)
        page_scroll.setWidgetResizable(True)
        page_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        page_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        page_content = QWidget()
        page_content.setObjectName("ScrollContent")
        page_content.setMinimumWidth(0)
        root = QVBoxLayout(page_content)
        root.setContentsMargins(32, 24, 32, 24)
        root.setSpacing(16)

        # Session header
        header = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(6)
        self.page_title_label = QLabel(tr("live.title"))
        self.page_title_label.setObjectName("PageTitleSmall")
        self.page_title_label.setWordWrap(True)
        self.session_label = QLabel("No active session")
        self.session_label.setObjectName("PageSubtitle")
        self.session_label.setWordWrap(True)
        title_col.addWidget(self.page_title_label)
        title_col.addWidget(self.session_label)
        header.addLayout(title_col, 1)
        self.status_badge = StatusBadge()
        header.addWidget(self.status_badge, alignment=Qt.AlignmentFlag.AlignTop)
        root.addLayout(header)

        body = QHBoxLayout()
        body.setSpacing(18)
        body.addLayout(self._build_camera_column(), 3)
        body.addWidget(self._build_side_panel(), 1)
        root.addLayout(body, 1)

        page_scroll.setWidget(page_content)
        outer.addWidget(page_scroll)

    def _build_camera_column(self) -> QVBoxLayout:
        column = QVBoxLayout()
        column.setSpacing(12)

        # Feed Mode & Simulation Controls (D-031)
        source_bar = QHBoxLayout()
        source_bar.setSpacing(10)
        source_lbl = QLabel("Feed Source:")
        source_lbl.setObjectName("InlineFormLabel")
        source_bar.addWidget(source_lbl)

        self.feed_mode_combo = QComboBox()
        self.feed_mode_combo.setObjectName("FormCombo")
        self.feed_mode_combo.addItem("🎥  Physical Camera", userData="camera")
        self.feed_mode_combo.addItem("🧪  Simulation Feed", userData="simulation")
        self.feed_mode_combo.setMinimumWidth(130)
        self.feed_mode_combo.setMaximumWidth(210)
        self.feed_mode_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.feed_mode_combo.setMinimumContentsLength(10)
        source_bar.addWidget(self.feed_mode_combo)

        # Import sits right next to the feed source (loads an image onto the feed only)
        self.btn_import = QPushButton(tr("live.import"))
        self.btn_import.setObjectName("SecondaryButton")
        self.btn_import.setFixedHeight(42)
        self.btn_import.setMinimumWidth(96)
        self.btn_import.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_import.setToolTip("Load an image file onto the inspection feed")
        self.btn_import.clicked.connect(self._import_original)
        source_bar.addWidget(self.btn_import)

        self.sim_controls_widget = QWidget()
        self.sim_controls_widget.setMinimumWidth(0)
        sim_layout = QHBoxLayout(self.sim_controls_widget)
        sim_layout.setContentsMargins(0, 0, 0, 0)
        sim_layout.setSpacing(8)

        sample_lbl = QLabel("Sample:")
        sample_lbl.setObjectName("InlineFormLabel")
        sim_layout.addWidget(sample_lbl)

        self.sim_sample_combo = QComboBox()
        self.sim_sample_combo.setObjectName("FormCombo")
        self.sim_sample_combo.setMinimumWidth(130)
        self.sim_sample_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.sim_sample_combo.setMinimumContentsLength(10)
        self.sim_sample_combo.addItem("🍌 Fresh Bananas (Pass)", userData="fresh")
        self.sim_sample_combo.addItem("🍌 Bruised Bananas (Fail - 15% bruised)", userData="bruised")
        self.sim_sample_combo.addItem("🍌 Rotten Bananas (Fail - 1 critical rotten)", userData="rotten")
        self.sim_sample_combo.addItem("🍎 Fresh Apples (Pass)", userData="apple_fresh")
        sim_layout.addWidget(self.sim_sample_combo, 1)

        self.sim_controls_widget.setVisible(False)
        source_bar.addWidget(self.sim_controls_widget, 1)

        self.apple_preset_label = QLabel("Detector:")
        self.apple_preset_label.setObjectName("FormLabel")
        self.apple_preset_label.setVisible(False)
        self.apple_preset_combo = QComboBox()
        self.apple_preset_combo.setObjectName("FormCombo")
        self.apple_preset_combo.addItem("📦 Open Box (1280)", userData="open_box")
        self.apple_preset_combo.addItem("🥗 Tray (960)", userData="tray")
        self.apple_preset_combo.addItem("🧪 Baseline 3-Class", userData="baseline")
        self.apple_preset_combo.setFixedWidth(185)
        self.apple_preset_combo.setVisible(False)
        source_bar.addWidget(self.apple_preset_label)
        source_bar.addWidget(self.apple_preset_combo)

        source_bar.addStretch()
        self.overlay_toggle_check = QCheckBox(tr("live.overlay_toggle"))
        self.overlay_toggle_check.setChecked(True)
        self.overlay_toggle_check.setToolTip(
            "Toggle live YOLO bounding boxes and cumulative multi-batch count HUD overlays."
        )
        source_bar.addWidget(self.overlay_toggle_check)
        column.addLayout(source_bar)

        self.camera_stack = QStackedWidget()
        self.camera_stack.setObjectName("CameraFrame")
        self.camera_stack.setMinimumHeight(280)

        self.video_widget = LiveVideoOverlayWidget(attach_sink=True)
        self._capture_session.setVideoOutput(self.video_widget.videoSink())
        self.camera_stack.addWidget(self.video_widget)

        no_camera = QWidget()
        no_camera.setObjectName("NoCameraPanel")
        nc_layout = QVBoxLayout(no_camera)
        nc_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        nc_layout.setSpacing(12)
        nc_icon = QLabel("◉")
        nc_icon.setObjectName("NoCameraIcon")
        nc_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.no_camera_title = QLabel("No camera detected")
        self.no_camera_title.setObjectName("NoCameraTitle")
        self.no_camera_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.no_camera_text = QLabel(
            "AgroScan requires an inspection feed. Connect the physical camera, "
            "or switch to Simulation Feed to continue in Demo Mode."
        )
        self.no_camera_text.setObjectName("PageSubtitle")
        self.no_camera_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.no_camera_text.setWordWrap(True)

        nc_btn_row = QHBoxLayout()
        nc_btn_row.setSpacing(10)
        self.btn_retry_camera = QPushButton("Retry")
        self.btn_retry_camera.setObjectName("SecondaryButton")
        self.btn_retry_camera.setFixedSize(110, 40)
        self.btn_switch_sim = QPushButton("🧪  Use Simulation Feed")
        self.btn_switch_sim.setObjectName("PrimaryButton")
        self.btn_switch_sim.setFixedHeight(40)
        self.btn_switch_sim.setCursor(Qt.CursorShape.PointingHandCursor)
        nc_btn_row.addWidget(self.btn_retry_camera)
        nc_btn_row.addWidget(self.btn_switch_sim)

        nc_layout.addWidget(nc_icon)
        nc_layout.addWidget(self.no_camera_title)
        nc_layout.addWidget(self.no_camera_text)
        nc_layout.addLayout(nc_btn_row)
        self.camera_stack.addWidget(no_camera)
        self._no_camera_panel = no_camera

        # Simulation Display Panel
        sim_panel = QWidget()
        sim_panel.setObjectName("SimulationPanel")
        sim_p_layout = QVBoxLayout(sim_panel)
        sim_p_layout.setContentsMargins(0, 0, 0, 0)
        sim_p_layout.setSpacing(0)
        self.sim_frame_label = LiveVideoOverlayWidget(attach_sink=False)
        self.sim_frame_label.setMinimumHeight(280)
        sim_p_layout.addWidget(self.sim_frame_label)
        self.camera_stack.addWidget(sim_panel)
        self._sim_panel = sim_panel

        column.addWidget(self.camera_stack, 1)

        controls = QHBoxLayout()
        controls.setSpacing(8)
        self.camera_label = QLabel("")
        self.camera_label.setObjectName("HintLabel")
        self.camera_label.setWordWrap(True)
        self.camera_label.setMinimumWidth(0)
        controls.addWidget(self.camera_label, 1)
        self.btn_deep = QPushButton(tr("live.deep_btn"))
        self.btn_deep.setObjectName("SecondaryButton")
        self.btn_capture = QPushButton(tr("live.capture_btn"))
        self.btn_capture.setObjectName("PrimaryButton")
        for btn, width in ((self.btn_deep, 140), (self.btn_capture, 150)):
            btn.setFixedHeight(44)
            btn.setMinimumWidth(width)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            controls.addWidget(btn)
        column.addLayout(controls)

        # Physical Sub-Batches & Batch Count Control (3.3.5.6)
        self.batch_card = SectionCard(tr("live.batch.title"))
        batch_top = QHBoxLayout()
        batch_top.setSpacing(8)
        self.batch_select_label = QLabel(tr("live.batch.active"))
        self.batch_select_label.setObjectName("InlineFormLabel")
        self.batch_combo = QComboBox()
        self.batch_combo.setObjectName("FormCombo")
        self.batch_combo.setMinimumWidth(90)
        self.batch_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.batch_combo.setMinimumContentsLength(8)
        self.btn_add_batch = QPushButton(tr("live.batch.add_btn"))
        self.btn_add_batch.setObjectName("SecondaryButton")
        self.btn_add_batch.setFixedHeight(36)
        self.btn_add_batch.setMinimumWidth(0)
        self.btn_add_batch.setCursor(Qt.CursorShape.PointingHandCursor)
        self.count_image_check = QCheckBox(tr("live.batch.mark_count"))
        self.count_image_check.setChecked(True)
        self.count_image_check.setToolTip(
            "When checked, the next captured image is set as the official count image "
            "for the active batch (each batch has at most one count image)."
        )
        batch_top.addWidget(self.batch_select_label)
        batch_top.addWidget(self.batch_combo, 1)
        batch_top.addWidget(self.btn_add_batch)
        batch_top.addWidget(self.count_image_check)
        self.batch_card.body.addLayout(batch_top)

        batch_pills_row = QHBoxLayout()
        batch_pills_row.setSpacing(6)
        self._batch_pills_holder = QWidget()
        self._batch_pills_holder.setMinimumWidth(0)
        self._batch_pills_layout = QHBoxLayout(self._batch_pills_holder)
        self._batch_pills_layout.setContentsMargins(0, 0, 0, 0)
        self._batch_pills_layout.setSpacing(6)
        batch_pills_row.addWidget(self._batch_pills_holder)
        self.batch_summary_label = QLabel("")
        self.batch_summary_label.setObjectName("HintLabel")
        self.batch_summary_label.setWordWrap(True)
        self.batch_summary_label.setMinimumWidth(0)
        batch_pills_row.addWidget(self.batch_summary_label, 1)
        self.batch_card.body.addLayout(batch_pills_row)

        batch_note_row = QHBoxLayout()
        batch_note_row.setSpacing(8)
        self.batch_note_field = QLineEdit()
        self.batch_note_field.setObjectName("FormField")
        self.batch_note_field.setMinimumWidth(0)
        self.batch_note_field.setPlaceholderText(tr("live.batch.note_placeholder"))
        self.btn_remove_batch = QPushButton(tr("live.batch.remove_btn"))
        self.btn_remove_batch.setObjectName("DangerButton")
        self.btn_remove_batch.setFixedHeight(36)
        self.btn_remove_batch.setMinimumWidth(0)
        self.btn_remove_batch.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_remove_batch.setVisible(False)
        batch_note_row.addWidget(self.batch_note_field, 1)
        batch_note_row.addWidget(self.btn_remove_batch)
        self.batch_card.body.addLayout(batch_note_row)
        column.addWidget(self.batch_card)

        # Whole-Box Coverage Panel (3.4.5.1)
        self.coverage_card = SectionCard(tr("live.coverage.title"))
        cov_top = QHBoxLayout()
        cov_top.setSpacing(10)
        self.side_label = QLabel(tr("live.coverage.active_side"))
        self.side_label.setObjectName("InlineFormLabel")
        self.zone_combo = QComboBox()
        self.zone_combo.setObjectName("FormCombo")
        self.zone_combo.setMinimumWidth(130)
        self.zone_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.zone_combo.setMinimumContentsLength(8)
        for z in BoxZone:
            self.zone_combo.addItem(tr(f"zone.{z.value}"), userData=z)
        self.auto_advance_check = QCheckBox(tr("live.coverage.auto_advance"))
        self.auto_advance_check.setChecked(False)
        # Side is now chosen by clicking the pills below; keep legacy controls hidden.
        for hidden in (self.side_label, self.zone_combo, self.auto_advance_check):
            hidden.setVisible(False)
        self.coverage_status_label = QLabel("")
        self.coverage_status_label.setObjectName("HintLabel")
        self.coverage_status_label.setWordWrap(True)
        cov_top.addWidget(self.side_label)
        cov_top.addWidget(self.zone_combo)
        cov_top.addWidget(self.auto_advance_check)
        cov_top.addWidget(self.coverage_status_label, 1)
        self.coverage_card.body.addLayout(cov_top)

        self.coverage_bar = QProgressBar()
        self.coverage_bar.setObjectName("CoverageProgressBar")
        self.coverage_bar.setRange(0, 100)
        self.coverage_bar.setValue(0)
        self.coverage_bar.setTextVisible(False)
        self.coverage_card.body.addWidget(self.coverage_bar)

        pills_row = QHBoxLayout()
        pills_row.setSpacing(8)
        self._zone_pills: dict[BoxZone, QLabel] = {}
        for z in BoxZone:
            pill = _ZonePill("")
            pill.setObjectName("CoveragePill")
            pill.setProperty("covered", "false")
            pill.setProperty("active", "false")
            pill.setCursor(Qt.CursorShape.PointingHandCursor)
            pill.setToolTip("Click to view / add evidence for this side")
            pill.clicked.connect(lambda zone=z: self.set_capture_zone(zone))
            pills_row.addWidget(pill)
            self._zone_pills[z] = pill
        pills_row.addStretch()
        self.coverage_card.body.addLayout(pills_row)
        column.addWidget(self.coverage_card)

        self.evidence_card = SectionCard("Evidence Images")
        self.evidence_strip = EvidenceStrip()
        self.evidence_strip.set_details_items_provider(lambda: self._evidence)
        self.evidence_card.body.addWidget(self.evidence_strip)
        column.addWidget(self.evidence_card)
        self._refresh_coverage_ui()
        self._refresh_batch_ui()
        self._refresh_evidence_strip()
        return column

    def _build_side_panel(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setObjectName("PageScrollArea")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMinimumWidth(280)
        scroll.setMaximumWidth(372)

        panel = QWidget()
        panel.setObjectName("ScrollContent")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 12, 0)
        layout.setSpacing(16)

        # Next box & Session Actions at the very top (level with Camera Feed, D-020)
        self.next_card = SectionCard("Next Box")
        self.next_scan_field = QLineEdit()
        self.next_scan_field.setObjectName("FormField")
        self.next_scan_field.setMinimumWidth(0)
        self.next_scan_field.setPlaceholderText("Scan next box to submit this one")
        self.next_card.body.addWidget(self.next_scan_field)
        self.error_label = QLabel("")
        self.error_label.setObjectName("InlineErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        self.next_card.body.addWidget(self.error_label)
        layout.addWidget(self.next_card)

        self.btn_finish = QPushButton("Finish Inspection  →")
        self.btn_finish.setObjectName("PrimaryButton")
        self.btn_discard = QPushButton("Discard Session")
        self.btn_discard.setObjectName("DangerButton")
        for btn in (self.btn_finish, self.btn_discard):
            btn.setFixedHeight(44)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            layout.addWidget(btn)

        # Unified Recoverable Error & Manual Fallback Handoff Card (3.3.5.7, US17)
        self._last_retryable_error: Optional[str] = None
        self.handoff_fallback_card = SectionCard(tr("handoff.error_banner_title"))
        self.retryable_error_label = QLabel("")
        self.retryable_error_label.setObjectName("InlineErrorLabel")
        self.retryable_error_label.setWordWrap(True)
        self.handoff_fallback_card.body.addWidget(self.retryable_error_label)
        self.btn_retry_ai = QPushButton(tr("handoff.retry_btn"))
        self.btn_retry_ai.setObjectName("SecondaryButton")
        self.btn_retry_ai.setFixedHeight(36)
        self.btn_retry_ai.setCursor(Qt.CursorShape.PointingHandCursor)
        self.handoff_fallback_card.body.addWidget(self.btn_retry_ai)
        self.manual_reason_label = QLabel(tr("handoff.manual_reason_label"))
        self.manual_reason_label.setObjectName("InlineFormLabel")
        self.handoff_fallback_card.body.addWidget(self.manual_reason_label)
        self.manual_fallback_input = QLineEdit()
        self.manual_fallback_input.setObjectName("FormField")
        self.manual_fallback_input.setMinimumWidth(0)
        self.manual_fallback_input.setPlaceholderText(tr("handoff.manual_reason_placeholder"))
        self.handoff_fallback_card.body.addWidget(self.manual_fallback_input)
        self.handoff_fallback_card.setVisible(False)
        layout.addWidget(self.handoff_fallback_card)

        # Realtime & Cumulative Batch metrics
        realtime = SectionCard("Realtime & Batch Counts")
        self.realtime_total = QLabel("—")
        self.realtime_total.setObjectName("RealtimeValue")
        realtime.body.addWidget(QLabel("Objects in frame", objectName="KeyLabel"))
        realtime.body.addWidget(self.realtime_total)
        self.realtime_grid = QGridLayout()
        self.realtime_grid.setVerticalSpacing(8)
        realtime.body.addLayout(self.realtime_grid)
        self._realtime_labels: dict[str, QLabel] = {}
        divider = QFrame()
        divider.setObjectName("FormDivider")
        divider.setFrameShape(QFrame.Shape.HLine)
        realtime.body.addWidget(divider)
        self.cumulative_title_label = QLabel(tr("live.realtime.cumulative_key"))
        self.cumulative_title_label.setObjectName("KeyLabel")
        self.cumulative_title_label.setWordWrap(True)
        realtime.body.addWidget(self.cumulative_title_label)
        self.cumulative_box_label = QLabel("0 items  (0/1 batches counted)")
        self.cumulative_box_label.setObjectName("ValueLabel")
        self.cumulative_box_label.setWordWrap(True)
        realtime.body.addWidget(self.cumulative_box_label)
        self.cumulative_breakdown_label = make_hint("—")
        realtime.body.addWidget(self.cumulative_breakdown_label)
        self.operational_model_label = QLabel("")
        self.operational_model_label.setObjectName("WarningNote")
        self.operational_model_label.setWordWrap(True)
        self.operational_model_label.setVisible(False)
        realtime.body.addWidget(self.operational_model_label)
        self.container_advisory_label = QLabel("")
        self.container_advisory_label.setObjectName("WarningNote")
        self.container_advisory_label.setWordWrap(True)
        self.container_advisory_label.setVisible(False)
        realtime.body.addWidget(self.container_advisory_label)
        layout.addWidget(realtime)

        # Deep analysis (VLM Result Panel, schema 1.0)
        self.deep_card = SectionCard("Deep Analysis")
        self.deep_suggestion = QLabel("▲  Low detection confidence — deep analysis recommended.")
        self.deep_suggestion.setObjectName("WarningNote")
        self.deep_suggestion.setWordWrap(True)
        self.deep_suggestion.setVisible(False)
        self.vlm_panel = VlmResultPanel()
        self.scenario_widget = QWidget()
        scenario_row = QHBoxLayout(self.scenario_widget)
        scenario_row.setContentsMargins(0, 0, 0, 0)
        scenario_row.setSpacing(8)
        scenario_label = QLabel("Demo outcome")
        scenario_label.setObjectName("InlineFormLabel")
        self.scenario_combo = QComboBox()
        self.scenario_combo.setObjectName("FormCombo")
        self.scenario_combo.setMinimumWidth(0)
        self.scenario_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.scenario_combo.setMinimumContentsLength(8)
        self.scenario_combo.setToolTip(
            "DEMO MODE only: choose what the simulated AI service returns, "
            "to preview every state of the result panel."
        )
        for scenario in mock_ai.VlmScenario:
            self.scenario_combo.addItem(scenario.value, userData=scenario)
        scenario_row.addWidget(scenario_label)
        scenario_row.addWidget(self.scenario_combo, 1)
        self.scenario_widget.setVisible(self._demo)
        self.deep_card.body.addWidget(self.deep_suggestion)
        self.deep_card.body.addWidget(self.vlm_panel)
        self.deep_card.body.addWidget(self.scenario_widget)
        layout.addWidget(self.deep_card, 1)
        scroll.setWidget(panel)
        return scroll

    def _connect_signals(self) -> None:
        self._media_devices.videoInputsChanged.connect(self._on_devices_changed)
        self._image_capture.imageCaptured.connect(self._on_image_captured)
        self._image_capture.errorOccurred.connect(self._on_capture_error)
        self._image_capture.readyForCaptureChanged.connect(lambda _: self._update_buttons())
        self._realtime_timer.timeout.connect(self._on_realtime_tick)
        self._yolo_worker.inference_ready.connect(self._on_yolo_inference_ready)
        self._yolo_worker.inference_error.connect(self._on_yolo_inference_error)
        self._khang_yolo_worker.inference_ready.connect(self._on_yolo_inference_ready)
        self._khang_yolo_worker.inference_error.connect(self._on_yolo_inference_error)
        self.btn_retry_camera.clicked.connect(self._start_camera)
        self.btn_switch_sim.clicked.connect(lambda: self.feed_mode_combo.setCurrentIndex(1))
        self.feed_mode_combo.currentIndexChanged.connect(self._on_feed_mode_changed)
        self.apple_preset_combo.currentIndexChanged.connect(self._sync_apple_detector_preset)
        self.sim_sample_combo.currentIndexChanged.connect(self._on_sim_sample_changed)
        self.overlay_toggle_check.toggled.connect(self._on_overlay_toggled)
        self.batch_combo.currentIndexChanged.connect(self._on_batch_combo_changed)
        self.btn_add_batch.clicked.connect(self.add_new_batch)
        self.btn_remove_batch.clicked.connect(self.remove_empty_active_batch)
        self.batch_note_field.textEdited.connect(self._on_batch_note_edited)
        self.zone_combo.currentIndexChanged.connect(self._on_zone_changed)
        self.evidence_strip.add_requested.connect(self._on_strip_add_requested)
        self.evidence_strip.save_requested.connect(self._on_strip_save_requested)
        self.evidence_strip.cancel_requested.connect(self._on_strip_cancel_requested)
        self.btn_capture.clicked.connect(self._on_capture)
        self.btn_deep.clicked.connect(self._on_deep_analysis)
        self.vlm_panel.retry_requested.connect(self._on_deep_analysis)
        self.btn_retry_ai.clicked.connect(self._on_deep_analysis)
        self.vlm_panel.cancel_requested.connect(self._on_cancel_deep_analysis)
        self.btn_finish.clicked.connect(self._on_finish)
        self.btn_discard.clicked.connect(self._on_discard)
        self.next_scan_field.returnPressed.connect(self._on_next_scanned)
        self.next_scan_field.textEdited.connect(lambda: self.error_label.setVisible(False))
        self._capture_shortcut = QShortcut(QKeySequence("F5"), self)
        self._capture_shortcut.activated.connect(self._on_capture)
        language_manager().language_changed.connect(self.retranslate_ui)

    def retranslate_ui(self, _lang: str = "") -> None:
        self.page_title_label.setText(tr("live.title"))
        self.btn_import.setText(tr("live.import"))
        self.btn_capture.setText(tr("live.capture_btn"))
        if not self._is_analyzing:
            self.btn_deep.setText(tr("live.deep_btn"))
        self.btn_finish.setText(tr("live.finish_btn"))
        self.btn_discard.setText(tr("live.discard_btn"))
        self.side_label.setText(tr("live.coverage.active_side"))
        self.auto_advance_check.setText(tr("live.coverage.auto_advance"))
        self.overlay_toggle_check.setText(tr("live.overlay_toggle"))
        self.batch_select_label.setText(tr("live.batch.active"))
        self.btn_add_batch.setText(tr("live.batch.add_btn"))
        self.btn_remove_batch.setText(tr("live.batch.remove_btn"))
        self.count_image_check.setText(tr("live.batch.mark_count"))
        self.batch_note_field.setPlaceholderText(tr("live.batch.note_placeholder"))
        self.cumulative_title_label.setText(tr("live.realtime.cumulative_key"))
        self.btn_retry_ai.setText(tr("handoff.retry_btn"))
        self.manual_reason_label.setText(tr("handoff.manual_reason_label"))
        self.manual_fallback_input.setPlaceholderText(tr("handoff.manual_reason_placeholder"))
        for card, key in (
            (self.batch_card, "live.batch.title"),
            (self.coverage_card, "live.coverage.title"),
            (self.handoff_fallback_card, "handoff.error_banner_title"),
        ):
            title_lbl = card.findChild(QLabel, "FormSectionTitle")
            if title_lbl is not None:
                title_lbl.setText(tr(key).upper())
        current_zone = self.zone_combo.currentData()
        self.zone_combo.blockSignals(True)
        for idx, z in enumerate(BoxZone):
            self.zone_combo.setItemText(idx, tr(f"zone.{z.value}"))
        if current_zone is not None:
            pos = self.zone_combo.findData(current_zone)
            if pos >= 0:
                self.zone_combo.setCurrentIndex(pos)
        self.zone_combo.blockSignals(False)
        self._refresh_coverage_ui()
        self._refresh_batch_ui()

    @property
    def coverage_status(self) -> BoxCoverageStatus:
        """Return current Whole-Box Coverage summary for the active session (3.4.5.1)."""
        return compute_box_coverage(self._evidence)

    @property
    def is_coverage_complete(self) -> bool:
        return self.coverage_status.is_complete

    def current_capture_zone(self) -> BoxZone:
        data = self.zone_combo.currentData()
        return data if isinstance(data, BoxZone) else BoxZone.TOP

    def set_capture_zone(self, zone: BoxZone) -> None:
        idx = self.zone_combo.findData(zone)
        if idx >= 0:
            self.zone_combo.setCurrentIndex(idx)

    def _refresh_coverage_ui(self) -> None:
        cov = self.coverage_status
        pct = int(round(cov.percentage))
        self.coverage_bar.setValue(pct)
        self.coverage_bar.setProperty("complete", "true" if cov.is_complete else "false")
        self.coverage_bar.style().unpolish(self.coverage_bar)
        self.coverage_bar.style().polish(self.coverage_bar)

        if cov.is_complete:
            self.coverage_status_label.setText(
                tr("live.coverage.complete", covered=cov.covered_required, total=len(cov.required_zones))
            )
        else:
            missing_text = ", ".join(tr(f"zone.short.{z.value}") for z in cov.missing_zones)
            self.coverage_status_label.setText(
                tr(
                    "live.coverage.incomplete",
                    pct=pct,
                    covered=cov.covered_required,
                    total=len(cov.required_zones),
                    missing=missing_text,
                )
            )

        active_zone = self.current_capture_zone()
        for z, pill in self._zone_pills.items():
            covered = z in cov.captured_zones
            is_req = z in REQUIRED_COVERAGE_ZONES
            prefix = "✔ " if covered else ("○ " if is_req else "+ ")
            n_zone = sum(1 for ev in self._evidence if ev.zone == z)
            suffix = f" ({n_zone})" if n_zone > 1 else ""
            pill.setText(f"{prefix}{tr(f'zone.short.{z.value}')}{suffix}")
            pill.setProperty("covered", "true" if covered else "false")
            pill.setProperty("active", "true" if z == active_zone else "false")
            pill.style().unpolish(pill)
            pill.style().polish(pill)

    # ------------------------------------------------------------------
    # Per-side Evidence view: saved images, pending "+" images, Save / Cancel
    # ------------------------------------------------------------------

    def _on_zone_changed(self, _index: int = 0) -> None:
        self._refresh_coverage_ui()
        self._refresh_evidence_strip()
        self._sync_viewport_overlays()

    def _refresh_evidence_strip(self) -> None:
        zone = self.current_capture_zone()
        pairs = [
            (ev, img)
            for ev, img in zip(self._evidence, self._images)
            if ev.zone == zone or (ev.zone is None and zone == BoxZone.TOP)
        ]
        staged = [entry[0] for entry in self._staged.get(zone, [])]
        self.evidence_strip.set_zone_view(
            [p[0] for p in pairs],
            [p[1] for p in pairs],
            staged,
            total_count=len(self._evidence),
            allow_add=self._session is not None,
        )
        title = self.evidence_card.findChild(QLabel, "FormSectionTitle")
        if title is not None:
            title.setText(f"EVIDENCE IMAGES · {tr(f'zone.{zone.value}').upper()}")

    def _on_strip_add_requested(self) -> None:
        """"+" tile: add exactly one image (pending until Save)."""
        if self._session is None:
            return
        selected = self._select_original_with_path()
        if selected is None:
            return
        image, data, fmt, path = selected
        self._staged.setdefault(self.current_capture_zone(), []).append((image, data, fmt, path))
        self.error_label.setVisible(False)
        self._refresh_evidence_strip()

    def _on_strip_cancel_requested(self) -> None:
        self._staged.pop(self.current_capture_zone(), None)
        self._refresh_evidence_strip()

    def _on_strip_save_requested(self) -> None:
        zone = self.current_capture_zone()
        entries = self._staged.pop(zone, [])
        for idx, (image, data, fmt, _path) in enumerate(entries):
            before = len(self._evidence)
            self._capture_evidence(image, "imported_image", False, (data, fmt))
            if len(self._evidence) == before:
                # Saving failed (error already shown): keep the rest pending
                self._staged[zone] = entries[idx:]
                break
        self._refresh_evidence_strip()

    def _advance_to_next_uncovered_zone(self) -> None:
        if not self.auto_advance_check.isChecked():
            return
        missing = self.coverage_status.missing_zones
        if missing:
            self.set_capture_zone(missing[0])

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def session(self) -> Optional[InspectionSession]:
        return self._session

    @property
    def captured_images(self) -> list[QImage]:
        return list(self._images)

    @property
    def active_batch(self) -> int:
        return self._active_batch

    @property
    def total_batches(self) -> int:
        return self._total_batches

    @property
    def batch_summaries(self) -> list[BatchCountSummary]:
        return summarize_batches(
            self._evidence,
            total_batches=self._total_batches,
            batch_notes=self._batch_notes,
        )

    def add_new_batch(self) -> int:
        """Create a new physical sub-batch (Batch #k) and make it active (3.3.5.6)."""
        self._total_batches += 1
        self._active_batch = self._total_batches
        self.count_image_check.setChecked(True)
        if self._session is not None:
            self._session_audit.append(
                AuditEvent(
                    action=f"Batch #{self._active_batch} Opened",
                    actor=self._session.inspector,
                    role="Inspector",
                    timestamp=datetime.now(),
                    details=f"Physical sub-batch #{self._active_batch} initialized",
                )
            )
        self.error_label.setVisible(False)
        self._refresh_batch_ui()
        self._sync_viewport_overlays()
        return self._active_batch

    def remove_empty_active_batch(self) -> bool:
        """Remove the currently selected batch if it has 0 captured images and >1 batch exists."""
        if self._total_batches <= 1:
            return False
        target = self._active_batch
        if any(max(1, ev.batch_no) == target for ev in self._evidence):
            return False
        # Shift higher batch numbers down by 1 so sequence stays contiguous 1..N
        for ev in self._evidence:
            if ev.batch_no > target:
                ev.batch_no -= 1
        updated_notes: dict[int, str] = {}
        for b_no, txt in self._batch_notes.items():
            if b_no < target:
                updated_notes[b_no] = txt
            elif b_no > target:
                updated_notes[b_no - 1] = txt
        self._batch_notes = updated_notes
        self._total_batches -= 1
        self._active_batch = min(target, self._total_batches)
        self._refresh_evidence_strip()
        self._recompute_aggregated_detection()
        self._refresh_batch_ui()
        self._sync_viewport_overlays()
        return True

    def set_active_batch(self, batch_no: int) -> None:
        clamped = max(1, min(int(batch_no), self._total_batches))
        self._active_batch = clamped
        idx = self.batch_combo.findData(clamped)
        if idx >= 0 and self.batch_combo.currentIndex() != idx:
            self.batch_combo.blockSignals(True)
            self.batch_combo.setCurrentIndex(idx)
            self.batch_combo.blockSignals(False)
        self.batch_note_field.setText(self._batch_notes.get(clamped, ""))
        self._refresh_batch_ui()
        self._sync_viewport_overlays()

    def mark_evidence_as_count_image(self, evidence_index: int) -> bool:
        """Promote ``_evidence[evidence_index]`` to be the sole official count image of its batch."""
        if not 0 <= evidence_index < len(self._evidence):
            return False
        target = self._evidence[evidence_index]
        b_no = max(1, int(target.batch_no or 1))
        for idx, ev in enumerate(self._evidence):
            if max(1, int(ev.batch_no or 1)) == b_no:
                ev.is_count_image = idx == evidence_index
        self._refresh_evidence_strip()
        self._recompute_aggregated_detection()
        self._refresh_batch_ui()
        self._sync_viewport_overlays()
        return True

    def _on_overlay_toggled(self, checked: bool) -> None:
        self.video_widget.set_overlay_enabled(checked)
        self.sim_frame_label.set_overlay_enabled(checked)

    def _on_batch_combo_changed(self, index: int) -> None:
        b_no = self.batch_combo.itemData(index)
        if isinstance(b_no, int):
            self._active_batch = b_no
            self.batch_note_field.setText(self._batch_notes.get(b_no, ""))
            self._refresh_batch_ui()
            self._sync_viewport_overlays()

    def _on_batch_note_edited(self, text: str) -> None:
        cleaned = text.strip()
        self._batch_notes[self._active_batch] = cleaned
        for ev in self._evidence:
            if max(1, int(ev.batch_no or 1)) == self._active_batch:
                ev.coverage_note = cleaned

    def _recompute_aggregated_detection(self) -> None:
        if not self._evidence or self._capture_analysis_error is not None:
            self._detection = None
            return
        self._detection = aggregate_batch_detections(self._evidence, total_batches=self._total_batches)

    def _refresh_batch_ui(self) -> None:
        summaries = self.batch_summaries
        self.batch_combo.blockSignals(True)
        self.batch_combo.clear()
        for s in summaries:
            mark = "✔" if s.has_count_image and s.total_images > 0 else "○"
            self.batch_combo.addItem(
                f"Batch #{s.batch_no} ({s.total_objects} · {mark})",
                userData=s.batch_no,
            )
        idx = self.batch_combo.findData(self._active_batch)
        self.batch_combo.setCurrentIndex(max(0, idx))
        self.batch_combo.blockSignals(False)

        if self.batch_note_field.text() != self._batch_notes.get(self._active_batch, "") and not self.batch_note_field.hasFocus():
            self.batch_note_field.setText(self._batch_notes.get(self._active_batch, ""))

        while self._batch_pills_layout.count():
            w = self._batch_pills_layout.takeAt(0).widget()
            if w is not None:
                w.deleteLater()

        for s in summaries[:6]:
            pill = QLabel(f"{'✔' if (s.has_count_image and s.total_images > 0) else '○'} B{s.batch_no}: {s.total_objects}")
            pill.setObjectName("CoveragePill")
            pill.setProperty("covered", "true" if (s.has_count_image and s.total_images > 0) else "false")
            self._batch_pills_layout.addWidget(pill)

        counted_batches = sum(1 for s in summaries if s.total_images > 0 and s.has_count_image)
        agg = aggregate_batch_detections(self._evidence, total_batches=self._total_batches)
        self.batch_summary_label.setText(
            tr(
                "live.batch.summary",
                batches=len(summaries),
                counted=counted_batches,
                total=agg.total_objects,
            )
        )

        active_empty = not any(max(1, ev.batch_no) == self._active_batch for ev in self._evidence)
        self.btn_remove_batch.setVisible(self._total_batches > 1 and active_empty)

        if hasattr(self, "cumulative_box_label"):
            self.cumulative_box_label.setText(
                f"{agg.total_objects} items  ({counted_batches}/{len(summaries)} batches)"
            )
            if agg.class_counts:
                parts = [f"{cls.capitalize()}: {cnt}" for cls, cnt in agg.class_counts.items()]
                self.cumulative_breakdown_label.setText("  ·  ".join(parts))
            else:
                self.cumulative_breakdown_label.setText("—")

    def _sync_viewport_overlays(self) -> None:
        summaries = self.batch_summaries
        active_summary = next(
            (s for s in summaries if s.batch_no == self._active_batch),
            summaries[0] if summaries else None,
        )
        agg = aggregate_batch_detections(self._evidence, total_batches=self._total_batches)
        zone_txt = tr(f"zone.short.{self.current_capture_zone().value}")
        batch_counted = bool(active_summary and active_summary.total_images > 0 and active_summary.has_count_image)
        batch_objs = active_summary.total_objects if active_summary else 0

        for vp in (self.video_widget, self.sim_frame_label):
            vp.update_batch_hud(
                active_batch=self._active_batch,
                total_batches=self._total_batches,
                active_zone_text=zone_txt,
                batch_has_count_image=batch_counted,
                frame_counts=self._latest_frame_counts,
                active_batch_objects=batch_objs,
                box_total_objects=agg.total_objects,
                box_class_counts=agg.class_counts,
            )

    def start_session(self, session: InspectionSession) -> None:
        self._stop_camera()
        self._session_generation += 1
        self._capture_analysis_error = None
        self._khang_load_error = None
        self._last_retryable_error = None
        self.retryable_error_label.clear()
        self.manual_fallback_input.clear()
        self.handoff_fallback_card.setVisible(False)
        self._failed_evidence_items.clear()

        self._session = session
        self._evidence, self._images = [], []
        self._detection, self._deep_analysis = None, None
        self._active_batch = 1
        self._total_batches = 1
        self._batch_notes = {}
        self._latest_frame_counts = {}
        self._imported_feed_active = False
        self._imported_file_name = ""
        self._custom_sim_image = None
        self._custom_original = None
        self.count_image_check.setChecked(True)
        self.batch_note_field.clear()
        self.video_widget.clear()
        self.sim_frame_label.clear()
        self._session_audit = [
            AuditEvent(
                action="Session Created",
                actor=session.inspector,
                role="Inspector",
                timestamp=session.started_at,
                details=f"Box {session.box_code.text} at {session.station}",
            )
        ]
        self._analysis_token += 1
        self._is_analyzing = False
        self.btn_deep.setText(tr("live.deep_btn"))
        self.set_capture_zone(BoxZone.TOP)
        self._refresh_coverage_ui()
        self._refresh_batch_ui()
        self._sync_viewport_overlays()

        self.session_label.setText(
            f"{session.session_id}   ·   Box {session.box_code}   ·   {session.product.name}"
            f"   ·   Inspector: {session.inspector}   ·   {session.station}"
        )
        self.status_badge.set_value(session.status)
        product_code = session.product.code.strip().lower()
        avail_presets = self._available_khang_presets(product_code)
        self._active_khang_presets = tuple(avail_presets)
        assigned_model = session.product.model_file.strip()
        assigned_preset = self._preset_for_khang_model_file(product_code, assigned_model, avail_presets)
        if assigned_preset is not None:
            # Never preload a Khang-manifested detector into the baseline engine without SHA-256 verification.
            self._yolo_engine.unload()
        else:
            model_loaded = self._yolo_engine.load_for_product(session.product)
            if not model_loaded:
                self._yolo_engine.unload()
        self._last_container_check = None
        self.container_advisory_label.clear()
        self.container_advisory_label.setVisible(False)
        self._set_operational_model_warning(None)
        has_bundle = bool(avail_presets)
        self.apple_preset_label.setText(f"{session.product.name} Detector:")
        self.apple_preset_label.setVisible(has_bundle)
        self.apple_preset_combo.setVisible(has_bundle)
        self.apple_preset_combo.blockSignals(True)
        self.apple_preset_combo.clear()
        if has_bundle:
            preset_labels = {
                "open_box": "🍎 Open Box (1280)" if product_code == "apple" else "📦 Open Box (1280)",
                "tray": "🍎 Tray (960)" if product_code == "apple" else "🥗 Tray (960)",
            }
            for preset in avail_presets:
                self.apple_preset_combo.addItem(
                    preset_labels.get(preset, preset.replace("_", " ").title()),
                    userData=preset,
                )
            self.apple_preset_combo.addItem("🧪 Baseline 3-Class", userData="baseline")

            if assigned_preset is not None:
                desired_preset = assigned_preset
            elif session.order.lot_id is not None and assigned_model:
                # Operational PostgreSQL profile specifies a non-Khang detector; respect it to avoid submit rejection.
                desired_preset = "baseline"
            elif "open_box" in avail_presets:
                desired_preset = "open_box"
            else:
                desired_preset = avail_presets[0]
            idx = self.apple_preset_combo.findData(desired_preset)
            if idx >= 0:
                self.apple_preset_combo.setCurrentIndex(idx)
        else:
            self.apple_preset_combo.addItem("🧪 Baseline 3-Class", userData="baseline")
        self.apple_preset_combo.blockSignals(False)
        self._sync_apple_detector_preset()
        self._sync_realtime_classes()
        self._staged.clear()
        self._refresh_evidence_strip()
        self.vlm_panel.set_idle()
        self.deep_suggestion.setVisible(False)
        self.next_scan_field.clear()
        self.error_label.setVisible(False)
        self._set_session_widgets_enabled(True)
        if self.isVisible():
            self._start_camera()

    def finalize(self) -> Optional[InspectionRecord]:
        """Đóng phiên hiện tại thành InspectionRecord; None nếu chưa có ảnh bằng chứng."""
        if self._session is None or not self._evidence:
            return None
        self._recompute_aggregated_detection()
        if self._detection is None:
            return None
        model_error = self._submission_model_error()
        if model_error:
            self._set_operational_model_warning(model_error)
            self.show_error(model_error)
            return None
        assessment = rule_engine.assess_quality(self._session.product, self._detection)
        summaries = [s for s in self.batch_summaries if s.total_images > 0]
        audit = list(self._session_audit)
        audit.append(
            AuditEvent(
                action="Assessment Prepared",
                actor=self._session.inspector,
                role="Inspector",
                timestamp=datetime.now(),
                details=(
                    f"AI recommendation: {assessment.recommendation.value} · "
                    f"{len(summaries)} batch(es) ({self._detection.total_objects} items) · "
                    f"coverage {self.coverage_status.percentage:.0f}%"
                ),
            )
        )
        manual_reason = self.manual_fallback_input.text().strip()
        if manual_reason:
            audit.append(
                AuditEvent(
                    action="Manual Fallback Recorded",
                    actor=self._session.inspector,
                    role="Inspector",
                    timestamp=datetime.now(),
                    details=manual_reason,
                )
            )
        record = InspectionRecord(
            session=self._session,
            evidence=list(self._evidence),
            detection=self._detection,
            assessment=assessment,
            deep_analysis=self._deep_analysis,
            audit_trail=audit,
            manual_fallback_reason=manual_reason,
            retryable_error=self._last_retryable_error,
        )
        return record

    def _assigned_operational_model(self) -> Optional[str]:
        if self._session is None or self._session.order.lot_id is None:
            return None
        assigned = self._session.product.model_file.strip()
        return assigned or None

    def _operational_warning_text(self) -> Optional[str]:
        if self._khang_load_error is not None:
            return f"Selected detector failed verification: {self._khang_load_error}"
        assigned = self._assigned_operational_model()
        if assigned is None:
            return None
        engine = self._khang_apple_engine if self._use_khang_apple_detector() else self._yolo_engine
        actual = engine.model_path.name if engine.is_loaded and engine.model_path is not None else None
        if actual == assigned:
            return None
        return (
            f"DB profile expects '{assigned}'; selected detector is "
            f"'{actual or 'not loaded'}'. Select/load the assigned detector "
            "before running operational analysis."
        )

    def _model_assignment_error(self, *, demo: bool) -> Optional[str]:
        if demo:
            return None
        if self._khang_load_error is not None:
            return f"Selected detector failed verification: {self._khang_load_error}"
        return self._operational_warning_text()

    def _submission_model_error(self) -> Optional[str]:
        assigned = self._assigned_operational_model()
        if assigned is None:
            return None
        if self._evidence:
            count_item = self._evidence[-1]
            if id(count_item) in self._failed_evidence_items or (
                (not count_item.demo_image) and count_item.model_file != assigned
            ):
                return (
                    f"DB profile expects '{assigned}'; captured evidence uses "
                    "a different or unverified detector. Recapture with the "
                    "assigned detector before submission."
                )
            if any(
                (not item.demo_image)
                and (id(item) not in self._failed_evidence_items)
                and item.model_file != assigned
                for item in self._evidence[:-1]
            ):
                return (
                    f"DB profile expects '{assigned}'; captured evidence uses "
                    "a different or unverified detector. Recapture with the "
                    "assigned detector before submission."
                )
        return None

    def _set_operational_model_warning(self, message: Optional[str]) -> None:
        self.operational_model_label.setText(message or "")
        self.operational_model_label.setVisible(bool(message))

    def _available_khang_presets(self, product_code: str) -> list[str]:
        code = product_code.strip().lower()
        if not code or not self._khang_adapter.is_available(code):
            return []
        raw = self._khang_adapter.available_presets(code)
        if isinstance(raw, (list, tuple)) and raw:
            return [str(p) for p in raw]
        # Backwards-compatible fallback when unit tests mock adapter.is_available() only.
        if code == "apple":
            return ["open_box", "tray"]
        return ["open_box"]

    @staticmethod
    def _preset_for_khang_model_file(
        product_code: str,
        model_file: str,
        presets: list[str],
    ) -> Optional[str]:
        normalized = model_file.strip()
        if not normalized:
            return None
        for preset in presets:
            if normalized == f"{product_code}_detector_{preset}.onnx":
                return preset
        return None

    def _use_khang_detector(self) -> bool:
        preset = self.apple_preset_combo.currentData()
        return (
            self._session is not None
            and isinstance(preset, str)
            and preset != "baseline"
            and preset in self._active_khang_presets
            and self._khang_apple_engine.is_loaded
        )

    def _use_khang_apple_detector(self) -> bool:
        return self._use_khang_detector()

    def _sync_realtime_classes(self) -> None:
        if self._session is None:
            self._frame_history.clear()
            self._build_realtime_rows([])
            self.realtime_total.setText("—")
            return
        if self._use_khang_detector() and not self._is_sim_mode:
            engine_classes = getattr(self._khang_apple_engine, "class_names", None)
            classes = (
                list(engine_classes)
                if isinstance(engine_classes, (list, tuple)) and engine_classes
                else [self._session.product.code.lower()]
            )
        else:
            classes = list(self._session.product.detect_classes)
        self._frame_history = {cls: deque(maxlen=self._SMOOTHING_FRAMES) for cls in classes}
        self._build_realtime_rows(classes)
        self.realtime_total.setText("—")

    def _sync_apple_detector_preset(self) -> None:
        self._invalidate_preview()
        self._preview_lifetime.stop()
        self._khang_load_error = None
        preset = self.apple_preset_combo.currentData()
        product_code = self._session.product.code.strip().lower() if self._session is not None else ""
        if (
            self._session is None
            or not isinstance(preset, str)
            or preset == "baseline"
            or preset not in self._active_khang_presets
            or not self._khang_adapter.is_available(product_code)
        ):
            self._khang_apple_engine.unload()
            if self._session is not None:
                if (
                    preset == "baseline"
                    and not self._yolo_engine.is_loaded
                    and self._preset_for_khang_model_file(
                        product_code, self._session.product.model_file, list(self._active_khang_presets)
                    )
                    is None
                ):
                    self._yolo_engine.load_for_product(self._session.product)
                self._sync_realtime_classes()
            self._set_operational_model_warning(self._operational_warning_text())
            self._update_buttons()
            return
        try:
            self._khang_adapter.load_detector_preset(
                self._khang_apple_engine,
                preset,
                product_code=product_code,
            )
        except Exception as exc:
            self._khang_apple_engine.unload()
            self._yolo_engine.unload()
            self._khang_load_error = str(exc)
        self._sync_realtime_classes()
        self._set_operational_model_warning(self._operational_warning_text())
        self._update_buttons()

    def clear_session(self) -> None:
        self._stop_camera()
        self._session_generation += 1
        self._capture_analysis_error = None
        self._khang_load_error = None
        self._last_retryable_error = None
        self.retryable_error_label.clear()
        self.manual_fallback_input.clear()
        self.handoff_fallback_card.setVisible(False)
        self._failed_evidence_items.clear()
        self._session = None
        self._evidence.clear()
        self._images.clear()
        self._session_audit.clear()
        self._detection = self._deep_analysis = None
        self._last_container_check = None
        self._active_khang_presets = ()
        self._khang_apple_engine.unload()
        self.apple_preset_label.setVisible(False)
        self.apple_preset_combo.setVisible(False)
        self.container_advisory_label.clear()
        self.container_advisory_label.setVisible(False)
        self._set_operational_model_warning(None)
        self._frame_history.clear()
        self._build_realtime_rows([])
        self.realtime_total.setText("—")
        self._active_batch = 1
        self._total_batches = 1
        self._batch_notes.clear()
        self._latest_frame_counts.clear()
        self._imported_feed_active = False
        self._imported_file_name = ""
        self._custom_sim_image = None
        self._custom_original = None
        self.batch_note_field.clear()
        self.video_widget.clear()
        self.sim_frame_label.clear()
        self._staged.clear()
        self._refresh_evidence_strip()
        self._refresh_coverage_ui()
        self._refresh_batch_ui()
        self._sync_viewport_overlays()
        self._analysis_token += 1
        self._is_analyzing = False
        self.btn_deep.setText(tr("live.deep_btn"))
        self.vlm_panel.set_idle()
        self.session_label.setText("No active session")
        self.status_badge.set_value(None)
        self._set_session_widgets_enabled(False)

    def show_error(self, message: str) -> None:
        self.error_label.setText(f"⚠   {message}")
        self.error_label.setVisible(True)

    # ------------------------------------------------------------------
    # Camera
    # ------------------------------------------------------------------

    def _select_device(self) -> Optional[QCameraDevice]:
        devices = QMediaDevices.videoInputs()
        if not devices:
            return None
        wanted = self._settings.load().camera_id
        for device in devices:
            if wanted and bytes(device.id()).decode(errors="replace") == wanted:
                return device
        default = QMediaDevices.defaultVideoInput()
        return default if not default.isNull() else devices[0]

    def _start_camera(self) -> None:
        self._stop_camera()
        if self._session is None:
            return
        if self._imported_feed_active and self._custom_sim_image is not None:
            self.camera_stack.setCurrentWidget(self._sim_panel)
            self._update_sim_frame()
            self.camera_label.setText(f"Imported: {self._imported_file_name}")
            self._realtime_timer.start()
            self._update_buttons()
            return
        if self._is_sim_mode:
            self.camera_stack.setCurrentWidget(self._sim_panel)
            self._update_sim_frame()
            self.camera_label.setText("Feed: Simulation")
            self._realtime_timer.start()
            self._update_buttons()
            return
        device = self._select_device()
        if device is None:
            self._show_no_camera("No camera detected")
            return
        self._camera = QCamera(device, self)
        self._camera.errorOccurred.connect(
            lambda _err, message: self._show_no_camera(f"Camera error — {message}")
        )
        self._camera.activeChanged.connect(lambda _: self._update_buttons())
        self._capture_session.setCamera(self._camera)
        self._camera.start()
        self.camera_stack.setCurrentWidget(self.video_widget)
        self.camera_label.setText(f"Camera: {device.description()}")
        self._realtime_timer.start()
        self._update_buttons()

    def _retire_capture_id(self, request_id: int) -> None:
        if request_id < 0:
            return
        self._retired_capture_ids.pop(request_id, None)
        self._retired_capture_ids[request_id] = None
        while len(self._retired_capture_ids) > 256:
            oldest = next(iter(self._retired_capture_ids))
            self._retired_capture_ids.pop(oldest, None)

    def _stop_camera(self) -> None:
        self._realtime_timer.stop()
        self._invalidate_preview()
        for rid in self._capture_requests:
            self._retire_capture_id(rid)
        self._capture_requests.clear()
        self._preview_lifetime.stop()
        if self._camera is not None:
            self._camera.stop()
            self._capture_session.setCamera(None)
            self._camera.deleteLater()
            self._camera = None
        self._update_buttons()

    def _show_no_camera(self, title: str) -> None:
        self._stop_camera()
        if self._is_sim_mode:
            return
        self.no_camera_title.setText(title)
        self.camera_stack.setCurrentWidget(self._no_camera_panel)
        self.camera_label.setText("Camera: not available")
        self.realtime_total.setText("—")
        self._update_buttons()

    def _on_devices_changed(self) -> None:
        if self._session is not None and self.isVisible():
            self._start_camera()

    def _camera_active(self) -> bool:
        return self._camera is not None and self._camera.isActive()

    # ------------------------------------------------------------------
    # Realtime metrics (simulated, D-026: frame counts + moving average)
    # ------------------------------------------------------------------

    def _build_realtime_rows(self, classes: list[str]) -> None:
        while self.realtime_grid.count():
            widget = self.realtime_grid.takeAt(0).widget()
            if widget:
                widget.hide()
                widget.deleteLater()
        self._realtime_labels = {}
        for row, cls in enumerate(classes):
            name = QLabel(cls.capitalize())
            name.setObjectName("FormLabel")
            value = QLabel("—")
            value.setObjectName("ValueLabel")
            value.setAlignment(Qt.AlignmentFlag.AlignRight)
            self.realtime_grid.addWidget(name, row, 0)
            self.realtime_grid.addWidget(value, row, 1)
            self._realtime_labels[cls] = value

    def _apply_realtime_counts(self, counts: dict[str, int]) -> None:
        for cls, count in counts.items():
            if cls in self._frame_history:
                self._frame_history[cls].append(count)
        smoothed = {
            cls: sum(h) / len(h) for cls, h in self._frame_history.items() if h
        }
        total = sum(smoothed.values())
        self.realtime_total.setText(f"{total:.0f}")
        for cls, value in smoothed.items():
            if cls in self._realtime_labels:
                share = value / total if total else 0
                self._realtime_labels[cls].setText(f"{value:.0f}   ({share:.0%})")

    def _invalidate_preview(self) -> None:
        self._preview_revision += 1
        self._last_completed_preview_id = 0
        self._preview_requests.clear()

    def _preview_detector_tag(self) -> str:
        if self._use_khang_detector() and not self._is_sim_mode:
            code = self._session.product.code.lower() if self._session is not None else "unknown"
            preset = self.apple_preset_combo.currentData() or "default"
            role = f"khang:{code}:{preset}"
        else:
            role = "baseline"
        return f"{role}:{self._preview_revision}"

    def _submit_preview(self, image: QImage, *, simulation: bool) -> None:
        sim_like = self._is_sim_mode or self._imported_feed_active
        if self._session is None or simulation != sim_like or image.isNull():
            return
        is_demo = self._is_sim_mode and not self._imported_feed_active
        if self._model_assignment_error(demo=is_demo):
            return

        use_khang = self._use_khang_apple_detector() and not is_demo
        engine = self._khang_apple_engine if use_khang else self._yolo_engine
        worker = self._khang_yolo_worker if use_khang else self._yolo_worker
        if not engine.is_loaded:
            return

        tag = self._preview_detector_tag()
        for request_id, context in list(self._preview_requests.items()):
            if context[1] != tag:
                del self._preview_requests[request_id]
        while len(self._preview_requests) >= 8:
            keys = iter(self._preview_requests)
            next(keys)  # Preserve oldest in-flight request while capping pending queue
            self._preview_requests.pop(next(keys), None)

        if simulation:
            frame_token = self._sim_frame_token
            raw_frame = image.copy()
        else:
            self._frame_token += 1
            frame_token = self._frame_token
            raw_frame = None

        self._preview_request_id += 1
        request_id = self._preview_request_id
        self._preview_requests[request_id] = (
            self._session_generation,
            tag,
            frame_token,
            raw_frame,
        )
        try:
            worker.submit_frame(image, track=not use_khang, request_id=request_id)
        except Exception:
            self._preview_requests.pop(request_id, None)
            _LOG.exception("Could not submit preview inference")

    def _show_sim_image(self, image: QImage) -> None:
        self._current_sim_image = image
        self.sim_frame_label.set_static_frame(image, boxes=(), boxes_already_drawn=True)

    def _on_yolo_inference_error(self, *args) -> None:
        _LOG.warning(
            "Preview inference failed: %s",
            " | ".join(str(arg) for arg in args),
        )

    def _on_yolo_inference_ready(self, output: YoloInferenceOutput) -> None:
        context = self._preview_requests.pop(output.request_id, None)
        if context is None or self._session is None:
            return
        if output.request_id < self._last_completed_preview_id:
            return

        generation, detector_tag, frame_token, raw_frame = context
        if (
            generation != self._session_generation
            or detector_tag != self._preview_detector_tag()
        ):
            return

        sim_like = self._is_sim_mode or self._imported_feed_active
        if raw_frame is not None:
            if not sim_like or frame_token != self._sim_frame_token:
                return
        elif sim_like:
            return

        is_demo = (raw_frame is not None) and (not self._imported_feed_active)
        if self._model_assignment_error(demo=is_demo):
            return

        self._last_completed_preview_id = output.request_id
        for stale_id in [rid for rid in self._preview_requests if rid < output.request_id]:
            del self._preview_requests[stale_id]

        self._latest_frame_counts = dict(output.detection.class_counts)
        self._apply_realtime_counts(output.detection.class_counts)
        if raw_frame is not None:
            self._show_sim_image(
                draw_detections_on_qimage(
                    raw_frame,
                    output.boxes,
                    fps_text=f"ONNX · {output.inference_ms:.1f} ms",
                )
            )
            self.sim_frame_label.set_static_frame(
                raw_frame,
                boxes=output.boxes,
            )
        elif not sim_like:
            self.video_widget.update_detections(output.boxes)
        self._sync_viewport_overlays()

    def _on_realtime_tick(self) -> None:
        if self._session is None:
            return
        is_demo = self._is_sim_mode and not self._imported_feed_active
        if self._model_assignment_error(demo=is_demo):
            return
        if not self._camera_active() and not self._is_sim_mode and not self._imported_feed_active:
            return

        use_khang = self._use_khang_detector() and not is_demo
        active_engine = self._khang_apple_engine if use_khang else self._yolo_engine
        if (
            (self._is_sim_mode or self._imported_feed_active)
            and active_engine.is_loaded
            and self._current_raw_sim_image is not None
        ):
            self._submit_preview(self._current_raw_sim_image, simulation=True)
            return

        if not self._is_sim_mode and not self._imported_feed_active:
            raw_cam = self.video_widget.current_raw_frame
            if raw_cam is None or raw_cam.isNull():
                vframe = self.video_widget.videoSink().videoFrame()
                if vframe.isValid():
                    raw_cam = vframe.toImage()
            if raw_cam is not None and not raw_cam.isNull():
                if active_engine.is_loaded:
                    self._submit_preview(raw_cam, simulation=False)
                else:
                    counts = mock_ai.simulate_frame_counts(self._session.product)
                    self._latest_frame_counts = dict(counts)
                    self._apply_realtime_counts(counts)
                    self.video_widget.update_detections([])
                    self._sync_viewport_overlays()
            return
        if self._imported_feed_active:
            return
        scenario = self.sim_sample_combo.currentData()
        if scenario == "rotten":
            counts = {"fresh": 17, "bruised": 2, "rotten": 1}
        elif scenario == "bruised":
            counts = {"fresh": 16, "bruised": 4, "rotten": 0}
        elif scenario in ("fresh", "apple_fresh"):
            counts = {"fresh": 19, "bruised": 1, "rotten": 0}
        else:
            counts = mock_ai.simulate_frame_counts(self._session.product)

        self._latest_frame_counts = dict(counts)
        self._apply_realtime_counts(counts)
        self.sim_frame_label.update_detections([])
        self._sync_viewport_overlays()

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    def _on_capture(self) -> None:
        if self._session is None:
            return
        is_demo = self._is_sim_mode and not self._imported_feed_active
        model_error = self._model_assignment_error(demo=is_demo)
        if model_error:
            self._set_operational_model_warning(model_error)
            self.show_error(model_error)
            return
        if self._imported_feed_active:
            raw_frame = self._custom_sim_image
            if raw_frame is not None and not raw_frame.isNull():
                self._prompt_save_capture(raw_frame, "imported_image", False, self._custom_original)
            return

        if self._is_sim_mode:
            if self._current_raw_sim_image is None:
                self._update_sim_frame()
            raw_frame = self._current_raw_sim_image
            if raw_frame is not None:
                self._prompt_save_capture(raw_frame, "imported_image", True, None)
            return

        if not self._camera_active():
            self.show_error("Camera is not running.")
            return
        if not self._image_capture.isReadyForCapture():
            self.show_error("Camera is not ready yet — try again in a moment.")
            return
        context = (
            self._session_generation,
            self._session.session_id,
            self.current_capture_zone(),
        )
        request_id = self._image_capture.capture()
        if request_id < 0:
            self.show_error("Camera rejected the capture request.")
            return
        self._retired_capture_ids.pop(request_id, None)
        self._capture_requests[request_id] = context

    def _on_image_captured(self, request_id: int, image: QImage) -> None:
        if self._session is None:
            for rid in self._capture_requests:
                self._retire_capture_id(rid)
            self._capture_requests.clear()
            self._retire_capture_id(request_id)
            return
        context = self._capture_requests.pop(request_id, None)
        if context is not None:
            self._retire_capture_id(request_id)
            generation, session_id, captured_zone = context
            if generation != self._session_generation or session_id != self._session.session_id:
                return
            self._capture_evidence(image, "camera", False, captured_zone=captured_zone)
            return
        if (
            self._camera is not None
            or self._is_sim_mode
            or request_id in self._retired_capture_ids
            or bool(self._capture_requests)
        ):
            return
        self._capture_evidence(image, "camera", False)

    def _prompt_save_capture(
        self,
        image: QImage,
        source: str,
        demo: bool,
        original: Optional[tuple[bytes, str]],
    ) -> None:
        """Capture Evidence / F5: medium centered box to pick the side, then Save / Cancel."""
        if self._session is None or image is None or image.isNull():
            return
        from agroscan.ui.components.evidence_viewer_dialog import CaptureSaveDialog

        counts: dict[BoxZone, int] = {}
        for ev in self._evidence:
            if ev.zone is not None:
                counts[ev.zone] = counts.get(ev.zone, 0) + 1
        dialog = CaptureSaveDialog(
            image,
            default_zone=self.current_capture_zone(),
            captured_counts=counts,
            parent=self.window(),
        )
        accepted = dialog.exec() == int(CaptureSaveDialog.DialogCode.Accepted)
        zone = dialog.selected_zone
        dialog.deleteLater()
        if not accepted:
            return
        self.set_capture_zone(zone)
        self._capture_evidence(image, source, demo, original)

    def _on_capture_error(self, request_id: int, _error, message: str) -> None:
        context = self._capture_requests.pop(request_id, None)
        if request_id >= 0:
            self._retire_capture_id(request_id)
        if self._session is None:
            return
        if context is None:
            if request_id < 0:
                self.show_error(f"Capture failed — {message}")
            return
        generation, session_id, _zone = context
        if generation == self._session_generation and session_id == self._session.session_id:
            self.show_error(f"Capture failed — {message}")

    def _capture_evidence(self, image: QImage, source: str, demo: bool,
                          original: Optional[tuple[bytes, str]] = None,
                          *, captured_zone: Optional[BoxZone] = None) -> None:
        if self._session is None:
            return
        model_error = self._model_assignment_error(demo=demo)
        if model_error:
            self._set_operational_model_warning(model_error)
            self.show_error(model_error)
            return

        # T1.6 / D-026 / 3.3.5.6 / 3.4.5.1: Hash SHA-256 on raw image bytes before any overlays
        zone = captured_zone if captured_zone is not None else self.current_capture_zone()
        batch_no = self._active_batch
        is_count = self.count_image_check.isChecked()
        note = self._batch_notes.get(batch_no, "").strip()
        try:
            item = capture_and_save_evidence(
                raw_image=original[0] if original else image,
                image_format=original[1] if original else "PNG",
                session_id=self._session.session_id,
                sequence=len(self._evidence) + 1,
                is_auto_capture=False,
                settings=self._settings,
                zone=zone,
                batch_no=batch_no,
                is_count_image=is_count,
                coverage_note=note,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            self.show_error(f"Could not save original evidence: {exc}")
            return

        superseded_prior = False
        if is_count:
            for prev_ev in self._evidence:
                if max(1, int(prev_ev.batch_no or 1)) == batch_no and prev_ev.is_count_image:
                    prev_ev.is_count_image = False
                    superseded_prior = True

        item.width_px, item.height_px = image.width(), image.height()
        item.source_kind = source
        item.demo_image = demo
        display_image = image
        self._detection = None
        self._last_container_check = None
        self._capture_analysis_error = None
        try:
            if not demo and self._use_khang_detector():
                try:
                    precheck = self._khang_adapter.check_container(
                        image,
                        expected_product=self._session.product.code.lower(),
                        scene_condition="single_product",
                    )
                    self._last_container_check = precheck
                    if precheck.status == "MATCH":
                        self.container_advisory_label.setText(
                            f"ResNet18 Pre-Check: {precheck.predicted_label} ({precheck.confidence:.0%}) · advisory"
                        )
                    else:
                        self.container_advisory_label.setText(
                            f"▲ Advisory Pre-Check: predicted '{precheck.predicted_label}' "
                            f"({precheck.confidence:.0%}, {precheck.status}) — verify container is {self._session.product.code.upper()}."
                        )
                    self.container_advisory_label.setVisible(True)
                    self._session_audit.append(
                        AuditEvent(
                            action="Container Pre-Check (ResNet18)",
                            actor=self._session.inspector,
                            role="Inspector",
                            timestamp=item.captured_at,
                            details=(
                                f"status={precheck.status}, label={precheck.predicted_label}, "
                                f"conf={precheck.confidence:.3f} (advisory)"
                            ),
                        )
                    )
                except Exception as exc:
                    self._last_container_check = None
                    self.container_advisory_label.setText(f"ResNet18 Pre-Check skipped: {exc}")
                    self.container_advisory_label.setVisible(True)

                yolo_out = self._khang_apple_engine.infer(image, track=False)
                if self._khang_apple_engine.model_path is not None:
                    item.model_file = self._khang_apple_engine.model_path.name
                item.defect_classification_available = yolo_out.detection.defect_classification_available
                item.units = [
                    DetectedUnit(box.x1, box.y1, box.width, box.height, box.label, box.confidence)
                    for box in yolo_out.boxes if box.width > 0 and box.height > 0
                ]
                self.realtime_total.setText(str(yolo_out.detection.total_objects))
                display_image = draw_detections_on_qimage(
                    image,
                    yolo_out.boxes,
                    fps_text=f"B{batch_no} · {self._session.product.name} ONNX · {yolo_out.inference_ms:.1f} ms",
                )
            elif self._khang_load_error is None and self._yolo_engine.is_loaded:
                yolo_out = self._yolo_engine.infer(image, track=True)
                if self._yolo_engine.model_path is not None:
                    item.model_file = self._yolo_engine.model_path.name
                item.defect_classification_available = yolo_out.detection.defect_classification_available
                item.units = [
                    DetectedUnit(box.x1, box.y1, box.width, box.height, box.label, box.confidence)
                    for box in yolo_out.boxes if box.width > 0 and box.height > 0
                ]
                if yolo_out.detection.total_objects > 0:
                    display_image = draw_detections_on_qimage(
                        image,
                        yolo_out.boxes,
                        fps_text=f"B{batch_no} · ONNX · {yolo_out.inference_ms:.1f} ms",
                    )
                elif item.demo_image:
                    item.fallback_detection = self._fallback_detection()
            else:
                if item.demo_image:
                    item.fallback_detection = self._fallback_detection()
                else:
                    item.fallback_detection = DetectionResult(0, {}, 0.0, is_simulated=False)
        except Exception as exc:
            self._detection = None
            item.units = []
            display_image = image.copy()
            self._capture_analysis_error = f"{type(exc).__name__}: {exc}"

        self._analysis_token += 1
        self._is_analyzing = False
        self._deep_analysis = None
        self.vlm_panel.set_idle()
        self.btn_deep.setText(tr("live.deep_btn"))
        if self._capture_analysis_error is not None:
            self._failed_evidence_items.add(id(item))
        self._evidence.append(item)
        self._images.append(display_image)
        self._refresh_evidence_strip()
        self._recompute_aggregated_detection()
        role_label = "Count Image" if is_count else "Supplementary"
        if self._capture_analysis_error is None:
            self._session_audit.append(
                AuditEvent(
                    action=f"Evidence Captured (B{batch_no} · {zone.value.upper()} · {role_label})",
                    actor=self._session.inspector,
                    role="Inspector",
                    timestamp=item.captured_at,
                    details=f"SHA-256: {item.sha256[:12]}…" if item.sha256 else "In-memory capture",
                )
            )
        self.error_label.setVisible(False)
        self._refresh_coverage_ui()
        self._refresh_batch_ui()
        self._sync_viewport_overlays()
        self._advance_to_next_uncovered_zone()

        if self._capture_analysis_error is not None:
            message = (
                "Original evidence saved; detection analysis failed. "
                "Capture again before finishing."
            )
            self._session_audit.append(
                AuditEvent(
                    action="Evidence Analysis Failed",
                    actor=self._session.inspector,
                    role="Inspector",
                    timestamp=datetime.now(),
                    details=f"status=FAILED; zone={zone.value}; error={self._capture_analysis_error}",
                )
            )
            self.realtime_total.setText("—")
            self.vlm_panel.set_idle(message)
            self.deep_suggestion.setText(f"▲ {message}")
            self.deep_suggestion.setVisible(True)
            self.show_error(f"{message} {self._capture_analysis_error}")
            self._update_buttons()
            return

        assert self._detection is not None
        low_confidence = self._detection.mean_confidence < self._session.product.min_confidence
        count_only = not self._detection.defect_classification_available
        if count_only:
            self.deep_suggestion.setText(
                f"▲  Count-only {self._session.product.name} detector active — run Deep Analysis (Qwen-VL) / manual review for defects."
            )
        else:
            self.deep_suggestion.setText("▲  Low detection confidence — deep analysis recommended.")
        self.deep_suggestion.setVisible(low_confidence or count_only)
        self._update_buttons()

    def _fallback_detection(self) -> DetectionResult:
        if self._session is None:
            return DetectionResult(total_objects=0, class_counts={}, mean_confidence=0.0)
        scenario = self.sim_sample_combo.currentData() if self._is_sim_mode else None
        if scenario == "rotten":
            counts = {"fresh": 17, "bruised": 2, "rotten": 1}
            return DetectionResult(total_objects=20, class_counts=counts, mean_confidence=0.92)
        if scenario == "bruised":
            counts = {"fresh": 16, "bruised": 4, "rotten": 0}
            return DetectionResult(total_objects=20, class_counts=counts, mean_confidence=0.88)
        if scenario in ("fresh", "apple_fresh"):
            counts = {"fresh": 19, "bruised": 1, "rotten": 0}
            return DetectionResult(total_objects=20, class_counts=counts, mean_confidence=0.95)
        return mock_ai.simulate_detection(self._session.product)

    def _on_deep_analysis(self) -> None:
        if self._session is None or self._detection is None:
            self.show_error("Capture an evidence image before requesting deep analysis.")
            return
        self._analysis_token += 1
        token = self._analysis_token
        self._is_analyzing = True
        self.btn_deep.setEnabled(False)
        self.btn_deep.setText("Analyzing…")
        self.vlm_panel.set_loading()
        original = load_evidence_qimage(self._evidence[-1], settings=self._settings)
        if original is None:
            self._on_cancel_deep_analysis()
            self.show_error("Original evidence is unavailable. Capture again.")
            return
        app = QApplication.instance()
        worker = vlm_client.VlmAnalysisThread(app)
        worker.analysis_completed.connect(self._on_deep_analysis_done)
        worker.finished.connect(worker.deleteLater)
        app.aboutToQuit.connect(worker.wait)
        worker.start_request(token, self._session, self._detection, original, self._settings,
                             self.scenario_combo.currentData() if self._demo else None,
                             fallback_to_mock=self._demo)

    def _on_cancel_deep_analysis(self) -> None:
        self._analysis_token += 1          # Late response is ignored (token mismatch)
        self._is_analyzing = False
        self.btn_deep.setText(tr("live.deep_btn"))
        self._update_buttons()
        if self._deep_analysis is not None:
            self.vlm_panel.set_analysis(self._deep_analysis, self._expected_label_values())
        else:
            self.vlm_panel.set_idle("Deep analysis cancelled. Press Deep Analysis to try again.")

    def _on_deep_analysis_done(self, token: int, result: VlmAnalysis) -> None:
        if token != self._analysis_token:
            return                         # Cancelled or superseded
        self._is_analyzing = False
        self.btn_deep.setText(tr("live.deep_btn"))
        self._update_buttons()
        if self._session is None or self._detection is None:
            return
        self._deep_analysis = None if result.is_error else result
        self.vlm_panel.set_analysis(result, self._expected_label_values())
        if result.is_error and result.error is not None:
            self.set_retryable_error(
                f"[{result.error.code.value}] {result.error.message}",
                retryable=result.error.retryable,
                suggested_manual_reason=(
                    f"VLM {result.error.code.value} — manual visual inspection fallback"
                ),
            )
        else:
            self._last_retryable_error = None
            self.retryable_error_label.clear()
            if not self.manual_fallback_input.text().strip():
                self.handoff_fallback_card.setVisible(False)

    def set_retryable_error(
        self,
        message: str,
        *,
        retryable: bool = True,
        suggested_manual_reason: str = "",
    ) -> None:
        """Surface a unified retryable error & manual fallback banner (3.3.5.7)."""
        self._last_retryable_error = message
        self.retryable_error_label.setText(f"⚠  {message}")
        self.btn_retry_ai.setVisible(bool(retryable))
        if suggested_manual_reason and not self.manual_fallback_input.text().strip():
            self.manual_fallback_input.setText(suggested_manual_reason)
        self.handoff_fallback_card.setVisible(True)

    def _expected_label_values(self) -> dict[str, str]:
        """Giá trị theo đơn hàng để panel đánh dấu nhãn OCR khác khai báo (chỉ hiển thị)."""
        if self._session is None:
            return {}
        return {
            "box_code": self._session.box_code.text,
            "supplier": self._session.order.supplier,
        }

    def _on_finish(self) -> None:
        if not self._evidence:
            self.show_error("Capture at least one evidence image before finishing.")
            return
        empty_batches = [s.batch_no for s in self.batch_summaries if s.total_images == 0]
        if empty_batches:
            b_num = empty_batches[0]
            self.show_error(
                f"Batch #{b_num} has no captured images yet — capture evidence for Batch #{b_num} "
                f"or remove the empty batch."
            )
            return
        record = self.finalize()
        if record is None:
            self.show_error(
                self._submission_model_error()
                or (
                    "Original evidence saved, but detection analysis failed. Capture again."
                    if self._capture_analysis_error
                    else "Capture at least one evidence image before finishing."
                )
            )
            return
        self._stop_camera()
        self.inspection_finished.emit(record)

    def _on_next_scanned(self) -> None:
        text = self.next_scan_field.text().strip()
        if text:
            model_error = self._submission_model_error()
            if model_error:
                self._set_operational_model_warning(model_error)
                self.show_error(model_error)
                return
            self.next_scan_field.clear()
            self.next_box_scanned.emit(text)

    def _on_discard(self) -> None:
        answer = QMessageBox.question(
            self, "Discard Session",
            "Discard this session? Captured images and results will be lost.",
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.clear_session()
            self.session_discarded.emit()

    # ------------------------------------------------------------------
    # State helpers
    # ------------------------------------------------------------------

    def _set_session_widgets_enabled(self, enabled: bool) -> None:
        for widget in (
            self.btn_finish,
            self.btn_discard,
            self.next_scan_field,
            self.batch_combo,
            self.btn_add_batch,
            self.btn_remove_batch,
            self.count_image_check,
            self.batch_note_field,
        ):
            widget.setEnabled(enabled)
        self._update_buttons()

    def _update_buttons(self) -> None:
        has_session = self._session is not None
        can_capture = self._camera_active() or self._is_sim_mode or self._imported_feed_active
        import_error = self._model_assignment_error(demo=False)
        capture_error = self._model_assignment_error(demo=self._is_sim_mode and not self._imported_feed_active)
        self._set_operational_model_warning(self._operational_warning_text())
        self.btn_import.setEnabled(has_session and import_error is None)
        self.btn_capture.setEnabled(has_session and can_capture and capture_error is None)
        self.btn_deep.setEnabled(
            has_session and self._detection is not None and not self._is_analyzing
        )

    # ------------------------------------------------------------------
    # Simulation & Imported Feed Handlers (D-031)
    # ------------------------------------------------------------------

    def _reset_frame_history(self) -> None:
        for history in self._frame_history.values():
            history.clear()

    def _on_feed_mode_changed(self, index: int) -> None:
        mode = self.feed_mode_combo.itemData(index)
        self._is_sim_mode = (mode == "simulation")
        self._imported_feed_active = False
        self._reset_frame_history()
        self.sim_controls_widget.setVisible(self._is_sim_mode)
        if self._session is not None:
            if (
                self._is_sim_mode
                and not self._yolo_engine.is_loaded
                and self._khang_load_error is None
                and self._model_assignment_error(demo=True) is None
            ):
                self._yolo_engine.load_for_product(self._session.product)
            elif not self._is_sim_mode and self._use_khang_detector():
                self._yolo_engine.unload()
        self._sync_realtime_classes()
        if self._session is not None and self.isVisible():
            self._start_camera()
        elif self._is_sim_mode:
            self._stop_camera()
            self.camera_stack.setCurrentWidget(self._sim_panel)
            self._update_sim_frame()
            self.camera_label.setText("Feed: Simulation")
            self._update_buttons()
        else:
            self._stop_camera()
            self.camera_stack.setCurrentWidget(self.video_widget)
            self._update_buttons()

    def _on_sim_sample_changed(self, _index: int) -> None:
        self._imported_feed_active = False
        self._reset_frame_history()
        self._update_sim_frame()

    def _select_original_with_path(self) -> Optional[tuple[QImage, bytes, str, str]]:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Inspection Image",
            "",
            "Images (*.png *.jpg *.jpeg *.bmp *.webp)",
        )
        if not path:
            return None
        try:
            data = Path(path).read_bytes()
            buffer = QBuffer()
            buffer.setData(data)
            buffer.open(QIODevice.OpenModeFlag.ReadOnly)
            reader = QImageReader(buffer)
            reader.setAutoTransform(True)
            fmt = bytes(reader.format()).decode("ascii").lower()
            image = reader.read()
            if fmt not in {"png", "jpeg", "jpg", "bmp", "webp"} or image.isNull():
                raise ValueError("Select a readable PNG, JPEG, BMP or WebP file.")
        except (OSError, ValueError) as exc:
            self.show_error(str(exc))
            return None
        return image, data, fmt, path

    def _import_original(self) -> None:
        """Pick an image file, preview over dimmed backdrop (OK/Cancel), then load onto main feed."""
        if self._session is None:
            return
        model_error = self._model_assignment_error(demo=False)
        if model_error:
            self._set_operational_model_warning(model_error)
            self.show_error(model_error)
            return
        selected = self._select_original_with_path()
        if selected is None:
            return
        image, data, fmt, file_path = selected

        from agroscan.ui.components.evidence_viewer_dialog import ImportPreviewDialog

        preview = ImportPreviewDialog(image, file_path=file_path, parent=self.window())
        accepted = preview.exec() == int(ImportPreviewDialog.DialogCode.Accepted)
        preview.deleteLater()
        if not accepted:
            return

        self._stop_camera()
        self._reset_frame_history()
        self._custom_sim_image = image
        self._custom_original = (data, fmt)
        self._imported_feed_active = True
        self._imported_file_name = Path(file_path).name
        self.error_label.setVisible(False)
        self.camera_stack.setCurrentWidget(self._sim_panel)
        self.camera_label.setText(f"Imported: {self._imported_file_name}")
        self._update_sim_frame()
        self._realtime_timer.start()
        self._update_buttons()

    def _update_sim_frame(self) -> None:
        self._frame_token += 1
        self._sim_frame_token = self._frame_token

        if self._imported_feed_active:
            if self._custom_sim_image is None or self._custom_sim_image.isNull():
                self._current_raw_sim_image = self._current_sim_image = None
                self.sim_frame_label.clear()
                return
            raw_img = self._custom_sim_image
        else:
            scenario = self.sim_sample_combo.currentData() or "fresh"
            raw_img = self._render_raw_sim_image(scenario)
        self._current_raw_sim_image = raw_img

        is_demo = self._is_sim_mode and not self._imported_feed_active
        use_khang = self._use_khang_detector() and not is_demo
        active_engine = self._khang_apple_engine if use_khang else self._yolo_engine
        if active_engine.is_loaded and not self._model_assignment_error(demo=is_demo):
            yolo_out = active_engine.infer(raw_img, track=not use_khang)
            self._current_sim_image = draw_detections_on_qimage(
                raw_img,
                yolo_out.boxes,
            )
            self._latest_frame_counts = dict(yolo_out.detection.class_counts)
            self._apply_realtime_counts(yolo_out.detection.class_counts)
            self.sim_frame_label.set_static_frame(
                raw_img,
                boxes=yolo_out.boxes,
            )
        else:
            self._current_sim_image = raw_img
            self.sim_frame_label.set_static_frame(raw_img, boxes=())
        self._sync_viewport_overlays()

    def _render_raw_sim_image(self, scenario: str) -> QImage:
        """Render an unannotated synthetic fruit crate image BEFORE bounding boxes (T1.6)."""
        img = QImage(800, 480, QImage.Format.Format_RGB32)
        img.fill(QColor(18, 22, 28))
        painter = QPainter(img)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        pen_grid = QPen(QColor(35, 45, 58), 1, Qt.PenStyle.DashLine)
        painter.setPen(pen_grid)
        for x in range(40, 800, 80):
            painter.drawLine(x, 40, x, 440)
        for y in range(40, 480, 80):
            painter.drawLine(40, y, 760, y)

        pen_crate = QPen(QColor(59, 130, 246, 140), 2)
        painter.setPen(pen_crate)
        painter.drawRoundedRect(50, 50, 700, 380, 8, 8)

        painter.setPen(QColor(148, 163, 184))
        painter.setFont(QFont("Inter", 10))
        prod = self._session.product.name if self._session else "Produce Crate"
        painter.drawText(65, 75, f"AGROSCAN INDUSTRIAL QC  ·  FEED: SIMULATION  ·  PRODUCT: {prod.upper()}")

        # 20 fruit positions (5 cols x 4 rows) inside crate
        cols_x = (140, 260, 380, 500, 620)
        rows_y = (100, 180, 260, 340)
        centers = [(cx, cy) for cy in rows_y for cx in cols_x]

        if scenario == "rotten":
            # 17 fresh, 2 bruised, 1 rotten -> critical Fail
            labels = ["fresh"] * 20
            labels[2] = "bruised"
            labels[8] = "rotten"
            labels[14] = "bruised"
        elif scenario == "bruised":
            # 16 fresh, 4 bruised (20% bruised > 10% max) -> Fail
            labels = ["fresh"] * 20
            for idx in (1, 4, 11, 17):
                labels[idx] = "bruised"
        else:
            # 19 fresh, 1 bruised (5% bruised <= 8-10% max) -> Pass
            labels = ["fresh"] * 20
            labels[12] = "bruised"

        painter.setPen(Qt.PenStyle.NoPen)
        for (cx, cy), cls_label in zip(centers, labels):
            if cls_label == "rotten":
                # Desaturated dark necrotic brown-red decay (S ~ 115, V ~ 72) with rot core
                painter.setBrush(QColor(72, 42, 38))
                painter.drawRoundedRect(cx - 20, cy - 20, 40, 40, 8, 8)
                painter.setBrush(QColor(44, 26, 24))
                painter.drawEllipse(cx - 10, cy - 10, 20, 20)
            elif cls_label == "bruised":
                # Desaturated dull oxidized brown skin (S ~ 132, V ~ 128) with darker bruise spot
                painter.setBrush(QColor(128, 98, 60))
                painter.drawRoundedRect(cx - 20, cy - 20, 40, 40, 8, 8)
                painter.setBrush(QColor(94, 70, 42))
                painter.drawEllipse(cx - 9, cy - 8, 18, 16)
            else:
                # Vibrant healthy produce (bright red for apple_fresh, golden-green otherwise)
                fill_color = QColor(232, 48, 54) if scenario == "apple_fresh" else QColor(32, 216, 92)
                painter.setBrush(fill_color)
                painter.drawRoundedRect(cx - 20, cy - 20, 40, 40, 8, 8)

        painter.setPen(QColor(100, 116, 139))
        painter.setFont(QFont("Inter", 9))
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        painter.drawText(65, 415, f"REC ● EVIDENCE CAPTURE READY  ·  {now_str}")

        painter.end()
        return img

    def _render_sim_image(self, scenario: str) -> QImage:
        """Backward-compatible helper returning the annotated simulation frame."""
        raw = self._render_raw_sim_image(scenario)
        if self._yolo_engine.is_loaded and not self._model_assignment_error(demo=True):
            out = self._yolo_engine.infer(raw, track=True)
            return draw_detections_on_qimage(raw, out.boxes)
        return raw

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().showEvent(event)
        if self._session is not None:
            self._start_camera()
            QTimer.singleShot(0, self.next_scan_field.setFocus)

    def hideEvent(self, event) -> None:  # noqa: N802 — Qt override
        self._stop_camera()   # Giải phóng camera khi rời trang
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802 — Qt override
        self._stop_camera()
        super().closeEvent(event)
