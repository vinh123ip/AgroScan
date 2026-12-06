"""Box QR scan dialog: live camera preview + "import QR from file".

Scanning a crate QR only identifies the box; the caller (Box Intake page) resolves it to
its order. The dialog closes itself on the first valid read.
"""

from __future__ import annotations

import time
from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtMultimedia import QCamera, QCameraDevice, QMediaCaptureSession, QMediaDevices, QVideoFrame, QVideoSink
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from agroscan.services.i18n import tr
from agroscan.services.qr_decode import decode_qr_from_file, decode_qr_from_qimage
from agroscan.ui.components.evidence_viewer_dialog import _BackdropDialogBase

_IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.bmp *.gif *.webp *.tif *.tiff)"


class QrScanDialog(_BackdropDialogBase):
    """Centered popup that reads a box QR from the camera or from an image file."""

    open_demo_requested = Signal()

    _DECODE_INTERVAL_S = 0.2        # decode at most ~5 frames per second
    _NOT_BOX_NOTICE_S = 1.5         # keep the "not a box label" message from flickering

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        is_demo: bool = False,
        payload_filter: Optional[Callable[[str], bool]] = None,
        use_camera: bool = True,
        camera_id: Optional[str] = None,
    ) -> None:
        super().__init__(parent, dim_alpha=185)
        self.setObjectName("QrScanDialog")
        self._payload = ""
        self._is_demo = is_demo
        self._payload_filter = payload_filter
        self._use_camera = use_camera
        self._camera_id = camera_id
        self._camera: Optional[QCamera] = None
        self._session: Optional[QMediaCaptureSession] = None
        self._sink: Optional[QVideoSink] = None
        self._last_decode_ts = 0.0
        self._last_notice_ts = 0.0

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 24, 24, 24)
        root.setAlignment(Qt.AlignmentFlag.AlignCenter)

        card = QFrame()
        card.setObjectName("FormCard")
        card.setFixedWidth(560)
        self._central_widget = card
        body = QVBoxLayout(card)
        body.setContentsMargins(24, 22, 24, 22)
        body.setSpacing(12)

        self.title_label = QLabel(tr("intake.qr_cam.title"))
        self.title_label.setObjectName("SectionTitle")
        self.subtitle_label = QLabel(tr("intake.qr_cam.subtitle"))
        self.subtitle_label.setObjectName("HintLabel")
        self.subtitle_label.setWordWrap(True)
        body.addWidget(self.title_label)
        body.addWidget(self.subtitle_label)

        self.preview = QLabel()
        self.preview.setObjectName("QrScanPreview")
        self.preview.setFixedSize(512, 288)
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setWordWrap(True)
        self.preview.setStyleSheet(
            "background-color: #0F172A; color: #CBD5E1; border: 1px solid #94A3B8; "
            "border-radius: 10px; font-size: 13px; padding: 16px;"
        )
        body.addWidget(self.preview, 0, Qt.AlignmentFlag.AlignCenter)

        self.status_label = QLabel(tr("intake.qr_cam.hint_scanning"))
        self.status_label.setObjectName("HintLabel")
        self.status_label.setWordWrap(True)
        body.addWidget(self.status_label)

        footer = QHBoxLayout()
        footer.setSpacing(10)
        self.btn_import = QPushButton(tr("intake.qr_cam.import_btn"))
        self.btn_import.setObjectName("SecondaryButton")
        self.btn_import.setFixedHeight(40)
        self.btn_import.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_import.clicked.connect(self._on_import_clicked)
        footer.addWidget(self.btn_import)
        if is_demo:
            self.btn_demo = QPushButton(tr("intake.quick_qr.open_demo"))
            self.btn_demo.setObjectName("SecondaryButton")
            self.btn_demo.setFixedHeight(40)
            self.btn_demo.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_demo.clicked.connect(self._on_open_demo)
            footer.addWidget(self.btn_demo)
        footer.addStretch()
        self.btn_cancel = QPushButton(tr("intake.quick_qr.cancel"))
        self.btn_cancel.setObjectName("SecondaryButton")
        self.btn_cancel.setFixedHeight(40)
        self.btn_cancel.setMinimumWidth(96)
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel.clicked.connect(self.reject)
        footer.addWidget(self.btn_cancel)
        body.addLayout(footer)
        root.addWidget(card)

    # ------------------------------------------------------------------ public

    @property
    def payload(self) -> str:
        return self._payload

    def handle_image(self, image: QImage) -> bool:
        """Try to read a QR from ``image`` (camera frame or file). Returns True when accepted."""
        text = decode_qr_from_qimage(image)
        if not text:
            return False
        return self._consider(text)

    def import_image_file(self, path: str) -> bool:
        """Read a QR from an image file; shows a message and returns False when it cannot."""
        try:
            text = decode_qr_from_file(path)
        except ValueError:
            self._set_status(tr("intake.qr_cam.err_open"), error=True)
            return False
        if not text:
            self._set_status(tr("intake.qr_cam.err_none"), error=True)
            return False
        return self._consider(text, from_file=True)

    # ----------------------------------------------------------------- helpers

    def _consider(self, text: str, *, from_file: bool = False) -> bool:
        text = text.strip()
        if self._payload_filter is not None and not self._payload_filter(text):
            now = time.monotonic()
            if from_file or now - self._last_notice_ts >= self._NOT_BOX_NOTICE_S:
                self._last_notice_ts = now
                self._set_status(tr("intake.qr_cam.err_not_box"), error=True)
            return False
        self._payload = text
        self.accept()
        return True

    def _set_status(self, text: str, *, error: bool = False) -> None:
        self.status_label.setText(f"⚠  {text}" if error else text)
        self.status_label.setObjectName("InlineErrorLabel" if error else "HintLabel")
        self.status_label.style().unpolish(self.status_label)
        self.status_label.style().polish(self.status_label)

    def _on_import_clicked(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, tr("intake.qr_cam.file_title"), "", _IMAGE_FILTER)
        if path:
            self.import_image_file(path)

    def _on_open_demo(self) -> None:
        self.reject()
        self.open_demo_requested.emit()

    # ------------------------------------------------------------------ camera

    def _select_device(self) -> Optional[QCameraDevice]:
        devices = QMediaDevices.videoInputs()
        if not devices:
            return None
        wanted = self._camera_id
        if wanted is None:
            try:
                from agroscan.services.app_settings import AppSettings

                wanted = AppSettings().load().camera_id
            except Exception:  # settings are optional for scanning
                wanted = ""
        for device in devices:
            if wanted and bytes(device.id()).decode(errors="replace") == wanted:
                return device
        default = QMediaDevices.defaultVideoInput()
        return default if not default.isNull() else devices[0]

    def _show_no_camera(self, message: str) -> None:
        self._stop_camera()
        self.preview.setPixmap(QPixmap())
        self.preview.setText(message)
        self._set_status(tr("intake.qr_cam.no_camera_hint"))

    def _start_camera(self) -> None:
        device = self._select_device()
        if device is None:
            self._show_no_camera(tr("intake.qr_cam.no_camera"))
            return
        self._session = QMediaCaptureSession(self)
        self._sink = QVideoSink(self)
        self._session.setVideoSink(self._sink)
        self._sink.videoFrameChanged.connect(self._on_frame)
        self._camera = QCamera(device, self)
        self._camera.errorOccurred.connect(
            lambda _err, message: self._show_no_camera(tr("intake.qr_cam.camera_error", msg=message))
        )
        self._session.setCamera(self._camera)
        self.preview.setText(tr("intake.qr_cam.starting"))
        self._camera.start()

    def _stop_camera(self) -> None:
        if self._sink is not None:
            try:
                self._sink.videoFrameChanged.disconnect(self._on_frame)
            except (RuntimeError, TypeError):
                pass
        if self._camera is not None:
            self._camera.stop()
            if self._session is not None:
                self._session.setCamera(None)
            self._camera.deleteLater()
            self._camera = None
        if self._session is not None:
            self._session.setVideoSink(None)
            self._session.deleteLater()
            self._session = None
        if self._sink is not None:
            self._sink.deleteLater()
            self._sink = None

    def _on_frame(self, frame: QVideoFrame) -> None:
        image = frame.toImage()
        if image.isNull():
            return
        pixmap = QPixmap.fromImage(image).scaled(
            self.preview.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        self.preview.setPixmap(pixmap)
        now = time.monotonic()
        if now - self._last_decode_ts >= self._DECODE_INTERVAL_S:
            self._last_decode_ts = now
            self.handle_image(image)

    # ------------------------------------------------------------------- Qt

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().showEvent(event)
        if self._use_camera and self._camera is None:
            QTimer.singleShot(0, self._start_camera)
        elif not self._use_camera:
            self.preview.setText(tr("intake.qr_cam.no_camera"))

    def done(self, result: int) -> None:  # noqa: A003 — Qt override
        """Always release the camera when the dialog closes (accept, reject, or Esc)."""
        self._stop_camera()
        super().done(result)
