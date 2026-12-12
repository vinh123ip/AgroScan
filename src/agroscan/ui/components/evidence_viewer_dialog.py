"""Dimmed-backdrop popups for Evidence Lightbox, Zone Details, and Import Preview.

1. ``EvidenceViewerDialog``: Frameless dimmed-backdrop lightbox preserving original
   raw image crispness (HiDPI-aware, never auto-upscaled >100% on open), mouse-wheel
   zoom, drag-to-pan, and Facebook-style progressive click-to-zoom up to 500%
   (clicking again at 500% resets to 100%).
2. ``EvidenceDetailsDialog``: Single popup box accessed from the ``Details`` button
   beneath ``EvidenceStrip``, allowing side selection (Top / Left / Right / Bottom /
   Inner) to inspect SHA-256, file path, resolution, batch role, and integrity status.
3. ``ImportPreviewDialog``: Dimmed-backdrop preview card with ``OK`` / ``Cancel``
   buttons before loading an imported image onto the live workstation feed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Sequence

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPen,
    QShortcut,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from agroscan.models.inspection_models import BoxZone, EvidenceImage
from agroscan.services.evidence_service import (
    load_evidence_qimage,
    resolve_evidence_path,
    verify_evidence_status,
)
from agroscan.services.i18n import tr


class _BackdropDialogBase(QDialog):
    """Frameless modal overlay that dims the host window behind a central popup."""

    def __init__(self, parent: Optional[QWidget] = None, *, dim_alpha: int = 195) -> None:
        host = parent.window() if parent is not None else QApplication.activeWindow()
        super().__init__(host)
        self._host = host
        self._dim_alpha = dim_alpha
        self._central_widget: Optional[QWidget] = None

        self.setModal(True)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self.reject)

    def _sync_to_host(self) -> None:
        if self._host is not None and self._host.isVisible():
            top_left = self._host.mapToGlobal(QPoint(0, 0))
            self.setGeometry(QRect(top_left, self._host.size()))
        else:
            screen = QApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                self.setGeometry(avail)
            else:
                self.resize(1100, 760)

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        self._sync_to_host()
        super().showEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802 — Qt override
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(2, 6, 23, self._dim_alpha))
        painter.end()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 — Qt override
        if event.button() == Qt.MouseButton.LeftButton and self._central_widget is not None:
            if not self._central_widget.geometry().contains(event.position().toPoint()):
                self.reject()
                return
        super().mousePressEvent(event)


# ---------------------------------------------------------------------------
# 1. Interactive Original-Quality Lightbox (Facebook-style Click & Wheel Zoom)
# ---------------------------------------------------------------------------


class _LightboxCanvas(QWidget):
    """Direct HiDPI QImage canvas supporting wheel zoom, pan, and click-to-zoom -> 500% -> 100%."""

    _CLICK_STOPS: tuple[float, ...] = (1.0, 2.0, 3.0, 4.0, 5.0)
    _MIN_ZOOM = 0.25
    _MAX_ZOOM = 5.0

    def __init__(self, image: Optional[QImage], parent: "EvidenceViewerDialog") -> None:
        super().__init__(parent)
        self._dialog = parent
        self._image = image
        self._zoom: float = 1.0
        self._initial_zoom: float = 1.0
        self._fit_mode: bool = True
        self._pan = QPointF(0.0, 0.0)
        self._press_pos: Optional[QPointF] = None
        self._drag_last: Optional[QPointF] = None
        self._dragged: bool = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)

    @property
    def zoom(self) -> float:
        return self._zoom

    @property
    def is_fit(self) -> bool:
        return self._fit_mode

    def compute_initial_zoom(self) -> float:
        """Fit down if image exceeds 84% of viewport; NEVER upscale >100% on initial open."""
        if self._image is None or self._image.width() <= 0 or self._image.height() <= 0:
            return 1.0
        avail_w = max(120.0, self.width() * 0.84)
        avail_h = max(120.0, self.height() * 0.84)
        ratio = min(avail_w / self._image.width(), avail_h / self._image.height())
        return max(self._MIN_ZOOM, min(1.0, ratio))

    def reset_initial_view(self) -> None:
        self._fit_mode = True
        self._initial_zoom = self.compute_initial_zoom()
        self._zoom = self._initial_zoom
        self._pan = QPointF(0.0, 0.0)
        self._update_cursor()
        self._dialog._update_zoom_badge()
        self.update()

    def set_zoom(self, new_zoom: float, anchor: Optional[QPointF] = None) -> None:
        if self._image is None or self._image.isNull():
            return
        old_zoom = self._zoom
        clamped = max(min(self._MIN_ZOOM, self._initial_zoom), min(self._MAX_ZOOM, new_zoom))
        if abs(clamped - old_zoom) < 1e-4:
            return

        center = QPointF(self.width() * 0.5, self.height() * 0.5)
        pivot = anchor if anchor is not None else center
        # Keep the image point under `pivot` stationary while scaling
        rel = pivot - center - self._pan
        scale_ratio = clamped / max(old_zoom, 1e-6)
        self._pan = pivot - center - rel * scale_ratio
        self._zoom = clamped
        self._fit_mode = False
        self._clamp_pan()
        self._update_cursor()
        self._dialog._update_zoom_badge()
        self.update()

    def _clamp_pan(self) -> None:
        if self._image is None:
            self._pan = QPointF(0.0, 0.0)
            return
        disp_w = self._image.width() * self._zoom
        disp_h = self._image.height() * self._zoom
        max_dx = max(0.0, (disp_w - self.width() * 0.88) * 0.5)
        max_dy = max(0.0, (disp_h - self.height() * 0.88) * 0.5)
        if disp_w <= self.width() * 0.88:
            max_dx = 0.0
        if disp_h <= self.height() * 0.88:
            max_dy = 0.0
        self._pan.setX(max(-max_dx, min(max_dx, self._pan.x())))
        self._pan.setY(max(-max_dy, min(max_dy, self._pan.y())))

    def _image_draw_rect(self) -> QRectF:
        if self._image is None or self._image.isNull():
            return QRectF()
        dw = self._image.width() * self._zoom
        dh = self._image.height() * self._zoom
        cx = self.width() * 0.5 + self._pan.x()
        cy = self.height() * 0.5 + self._pan.y()
        return QRectF(cx - dw * 0.5, cy - dh * 0.5, dw, dh)

    def _update_cursor(self) -> None:
        if self._dragged:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif self._zoom >= self._MAX_ZOOM - 0.01:
            self.setCursor(Qt.CursorShape.ZoomOutCursor if hasattr(Qt.CursorShape, "ZoomOutCursor") else Qt.CursorShape.PointingHandCursor)
        else:
            self.setCursor(Qt.CursorShape.PointingHandCursor)

    def resizeEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().resizeEvent(event)
        self._initial_zoom = self.compute_initial_zoom()
        if self._fit_mode:
            self._zoom = self._initial_zoom
            self._pan = QPointF(0.0, 0.0)
            self._dialog._update_zoom_badge()
        else:
            self._clamp_pan()

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 — Qt override
        if self._dialog.simple:
            event.accept()
            return
        delta = event.angleDelta().y()
        if delta == 0 or self._image is None:
            return
        factor = 1.22 if delta > 0 else (1.0 / 1.22)
        self.set_zoom(self._zoom * factor, anchor=event.position())
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 — Qt override
        if self._dialog.simple:
            # View-only lightbox: any click, anywhere, closes it.
            self._dialog.accept()
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            img_rect = self._image_draw_rect()
            if not img_rect.contains(pos):
                self._dialog.reject()
                return
            self._press_pos = pos
            self._drag_last = pos
            self._dragged = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 — Qt override
        if self._press_pos is not None and self._drag_last is not None:
            pos = event.position()
            if not self._dragged and (pos - self._press_pos).manhattanLength() >= 6.0:
                self._dragged = True
                self._update_cursor()
            if self._dragged:
                delta = pos - self._drag_last
                self._drag_last = pos
                self._pan += delta
                self._clamp_pan()
                self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 — Qt override
        if event.button() == Qt.MouseButton.LeftButton and self._press_pos is not None:
            was_drag = self._dragged
            click_pos = event.position()
            self._press_pos = None
            self._drag_last = None
            self._dragged = False
            self._update_cursor()

            if not was_drag:
                # Facebook-style progressive click zoom: 100% -> 200% -> 300% -> 400% -> 500% -> 100%
                if self._zoom >= self._MAX_ZOOM - 0.02:
                    self._pan = QPointF(0.0, 0.0)
                    self.set_zoom(1.0)
                else:
                    next_stop = self._MAX_ZOOM
                    for stop in self._CLICK_STOPS:
                        if stop > self._zoom + 0.05:
                            next_stop = stop
                            break
                    self.set_zoom(next_stop, anchor=click_pos)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802 — Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # Keep crisp pixel fidelity at >= 200%, smooth downsampling when <= 150%
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, self._zoom < 2.0)

        if self._image is None or self._image.isNull():
            painter.setPen(QColor(226, 232, 240))
            painter.setFont(QFont("Inter", 13, QFont.Weight.DemiBold))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Image not available")
            painter.end()
            return

        target = self._image_draw_rect()
        # Subtle dark backing & thin frame around the image
        frame_rect = target.adjusted(-1.0, -1.0, 1.0, 1.0)
        painter.fillRect(target, QColor(11, 17, 33))
        painter.drawImage(target, self._image)
        painter.setPen(QPen(QColor(148, 163, 184, 120), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(frame_rect)
        painter.end()


class EvidenceViewerDialog(_BackdropDialogBase):
    """Frameless dimmed-backdrop lightbox for inspecting original evidence images."""

    def __init__(
        self,
        item: EvidenceImage,
        image: Optional[QImage] = None,
        title: str = "Evidence Image",
        parent: Optional[QWidget] = None,
        *,
        simple: bool = False,
    ) -> None:
        super().__init__(parent, dim_alpha=210)
        self.setObjectName("EvidenceViewerDialog")
        self.setWindowTitle(title)
        # ``simple`` = view-only lightbox: no zoom, no close button, click anywhere to close.
        self.simple = simple

        self._item = item
        self._original_fallback = image
        self._showing_annotated = False
        self._image = self._load_original_image(item, image)
        self.integrity_state = self._compute_integrity(item)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(0)

        # Minimal floating top-right HUD (zoom % badge + close button)
        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(8, 4, 8, 4)
        top_bar.setSpacing(10)

        self.btn_toggle_view: Optional[QPushButton] = None
        if item.annotated_key:
            self.btn_toggle_view = QPushButton(tr("evidence.view_annotated"), self)
            self.btn_toggle_view.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_toggle_view.setStyleSheet(
                "background-color: rgba(15, 23, 42, 215); color: #F8FAFC; "
                "border: 1px solid rgba(148, 163, 184, 110); border-radius: 14px; "
                "padding: 5px 14px; font-size: 12px; font-weight: 600;"
            )
            self.btn_toggle_view.clicked.connect(self._toggle_annotated_view)
            top_bar.addWidget(self.btn_toggle_view)

        top_bar.addStretch()

        self.zoom_label = QLabel("100%", self)
        self.zoom_label.setStyleSheet(
            "background-color: rgba(15, 23, 42, 215); color: #F8FAFC; "
            "border: 1px solid rgba(148, 163, 184, 110); border-radius: 14px; "
            "padding: 5px 14px; font-size: 12px; font-weight: 700;"
        )
        if simple:
            self.zoom_label.hide()
            self.btn_close = None
            chip_style = (
                "background-color: rgba(15, 23, 42, 215); color: #F8FAFC; "
                "border: 1px solid rgba(148, 163, 184, 110); border-radius: 14px; "
                "padding: 5px 14px; font-size: 12px; font-weight: 600;"
            )
            self.title_chip = QLabel(title)
            self.title_chip.setStyleSheet(chip_style)
            self.integrity_chip = QLabel(self._integrity_text())
            tone = "#86EFAC" if self.integrity_state == "verified" else "#FCA5A5"
            self.integrity_chip.setStyleSheet(chip_style + f" color: {tone};")
            top_bar.insertWidget(0, self.title_chip)
            top_bar.insertWidget(1, self.integrity_chip)
        else:
            top_bar.addWidget(self.zoom_label)

        self._build_close_button(top_bar, simple)
        root.addLayout(top_bar)

        self._canvas = _LightboxCanvas(self._image, self)
        self._central_widget = self._canvas
        root.addWidget(self._canvas, 1)

        if simple:
            hint = QLabel(tr("evidence.click_to_close"))
            hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hint.setStyleSheet("color: #CBD5E1; font-size: 12px; padding: 4px;")
            hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            root.addWidget(hint)

    def _integrity_text(self) -> str:
        return {
            "verified": tr("evidence.integrity_verified"),
            "mismatch": tr("evidence.integrity_mismatch"),
            "missing": tr("evidence.integrity_missing"),
            "unreachable": tr("evidence.integrity_unreachable"),
        }.get(self.integrity_state, tr("evidence.integrity_unsaved"))

    def _toggle_annotated_view(self) -> None:
        if not self._item.annotated_key:
            return
        self._showing_annotated = not self._showing_annotated
        loaded = load_evidence_qimage(self._item, use_annotated=self._showing_annotated)
        if loaded is not None and not loaded.isNull():
            self._image = loaded
            self._canvas._image = loaded
            self._canvas.reset_initial_view()
        if self.btn_toggle_view is not None:
            self.btn_toggle_view.setText(
                tr("evidence.view_original") if self._showing_annotated else tr("evidence.view_annotated")
            )

    def _build_close_button(self, top_bar: QHBoxLayout, simple: bool) -> None:
        if simple:
            return
        self.btn_close = QPushButton("✕")
        self.btn_close.setFixedSize(34, 34)
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.setToolTip(tr("common.close"))
        self.btn_close.setStyleSheet(
            "QPushButton { background-color: rgba(15, 23, 42, 215); color: #F8FAFC; "
            "border: 1px solid rgba(148, 163, 184, 110); border-radius: 17px; "
            "font-size: 14px; font-weight: 800; } "
            "QPushButton:hover { background-color: rgba(239, 68, 68, 210); border-color: #EF4444; }"
        )
        self.btn_close.clicked.connect(self.accept)
        top_bar.addWidget(self.btn_close)

    @staticmethod
    def _load_original_image(item: EvidenceImage, fallback: Optional[QImage]) -> Optional[QImage]:
        if item.relative_path:
            from_disk = load_evidence_qimage(item)
            if from_disk is not None and not from_disk.isNull():
                return from_disk
        if fallback is not None and not fallback.isNull():
            return fallback
        return None

    @staticmethod
    def _compute_integrity(item: EvidenceImage) -> str:
        status = verify_evidence_status(item)
        if status == "matching":
            return "verified"
        if status in ("missing", "mismatch", "unreachable", "unsaved"):
            return status
        return "missing" if resolve_evidence_path(item) is None else "mismatch"

    @property
    def zoom(self) -> float:
        return self._canvas.zoom

    @property
    def is_fit(self) -> bool:
        return self._canvas.is_fit

    @property
    def has_image(self) -> bool:
        return self._image is not None and not self._image.isNull()

    def fit_to_window(self) -> None:
        self._canvas.reset_initial_view()

    def actual_size(self) -> None:
        self._canvas._fit_mode = False
        self._canvas.set_zoom(1.0)
        self._update_zoom_badge()

    def zoom_by(self, factor: float) -> None:
        self._canvas.set_zoom(self._canvas.zoom * factor)

    def _update_zoom_badge(self) -> None:
        pct = int(round(self._canvas.zoom * 100))
        self.zoom_label.setText(f"{pct}%")

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().showEvent(event)
        self._canvas.reset_initial_view()


# ---------------------------------------------------------------------------
# 2. Import Image Preview Modal (Dimmed Backdrop + OK / Cancel)
# ---------------------------------------------------------------------------


class _PreviewImageCanvas(QWidget):
    """Crisp non-upscaled preview widget for ImportPreviewDialog."""

    def __init__(self, image: QImage, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._image = image
        self.setMinimumSize(360, 260)

    def paintEvent(self, _event) -> None:  # noqa: N802 — Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        bounds = QRectF(self.rect())
        painter.setPen(QPen(QColor(51, 65, 85), 1.0))
        painter.setBrush(QColor(2, 6, 23))
        painter.drawRoundedRect(bounds.adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)

        if not self._image.isNull():
            pad = 12.0
            avail_w = max(40.0, bounds.width() - 2 * pad)
            avail_h = max(40.0, bounds.height() - 2 * pad)
            iw = float(self._image.width())
            ih = float(self._image.height())
            # Fit down if larger than box; never upscale > 1.0 so small images stay razor sharp
            scale = min(1.0, avail_w / max(1.0, iw), avail_h / max(1.0, ih))
            tw = iw * scale
            th = ih * scale
            tx = bounds.left() + (bounds.width() - tw) * 0.5
            ty = bounds.top() + (bounds.height() - th) * 0.5
            painter.drawImage(QRectF(tx, ty, tw, th), self._image)
        painter.end()


class ImportPreviewDialog(_BackdropDialogBase):
    """Dimmed-backdrop preview modal with OK / Cancel before loading image onto feed."""

    def __init__(
        self,
        image: QImage,
        file_path: str = "",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent, dim_alpha=190)
        self.setObjectName("ImportPreviewDialog")

        outer = QVBoxLayout(self)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.setContentsMargins(32, 32, 32, 32)

        card = QFrame()
        card.setObjectName("FormCard")
        card.setMinimumWidth(520)
        card.setMaximumSize(760, 580)
        self._central_widget = card

        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(24, 20, 24, 20)
        card_layout.setSpacing(14)

        title_lbl = QLabel(tr("live.import_preview.title"))
        title_lbl.setObjectName("FormSectionTitle")
        card_layout.addWidget(title_lbl)

        name_txt = Path(file_path).name if file_path else "image"
        meta_lbl = QLabel(f"{name_txt}   ·   {image.width()} × {image.height()} px")
        meta_lbl.setObjectName("HintLabel")
        meta_lbl.setWordWrap(True)
        card_layout.addWidget(meta_lbl)

        preview = _PreviewImageCanvas(image, card)
        card_layout.addWidget(preview, 1)

        hint_lbl = QLabel(tr("live.import_preview.hint"))
        hint_lbl.setObjectName("HintLabel")
        hint_lbl.setWordWrap(True)
        card_layout.addWidget(hint_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        btn_row.addStretch()

        self.btn_cancel = QPushButton(tr("common.cancel"))
        self.btn_cancel.setObjectName("SecondaryButton")
        self.btn_cancel.setFixedHeight(40)
        self.btn_cancel.setMinimumWidth(110)
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)

        self.btn_ok = QPushButton(tr("common.ok"))
        self.btn_ok.setObjectName("PrimaryButton")
        self.btn_ok.setFixedHeight(40)
        self.btn_ok.setMinimumWidth(110)
        self.btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_ok.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_ok)
        card_layout.addLayout(btn_row)

        outer.addWidget(card)


# ---------------------------------------------------------------------------
# 3. Single Evidence Details Popup (Side Selector: Top / Left / Right / Bottom / Inner)
# ---------------------------------------------------------------------------


class EvidenceDetailsDialog(_BackdropDialogBase):
    """Dimmed-backdrop popup displaying technical & SHA-256 details selectable by side."""

    def __init__(
        self,
        items: Sequence[EvidenceImage],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent, dim_alpha=190)
        self.setObjectName("EvidenceDetailsDialog")
        self._items = list(items)
        self._active_zone: BoxZone = BoxZone.TOP

        outer = QVBoxLayout(self)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.setContentsMargins(32, 32, 32, 32)

        card = QFrame()
        card.setObjectName("FormCard")
        card.setMinimumWidth(540)
        card.setMaximumWidth(720)
        self._central_widget = card

        layout = QVBoxLayout(card)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        header_row = QHBoxLayout()
        title_lbl = QLabel(tr("evidence.details_title").upper())
        title_lbl.setObjectName("FormSectionTitle")
        header_row.addWidget(title_lbl, 1)
        btn_x = QPushButton("✕")
        btn_x.setObjectName("SecondaryButton")
        btn_x.setFixedSize(32, 32)
        btn_x.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_x.clicked.connect(self.accept)
        header_row.addWidget(btn_x)
        layout.addLayout(header_row)

        # Zone selector buttons: Top | Left | Right | Bottom | Inner (+ Unassigned if any)
        zones_row = QHBoxLayout()
        zones_row.setSpacing(8)
        self._zone_buttons: dict[BoxZone, QPushButton] = {}
        first_populated: Optional[BoxZone] = None

        for z in BoxZone:
            cnt = sum(1 for it in self._items if it.zone == z)
            if cnt > 0 and first_populated is None:
                first_populated = z
            label_txt = f"{'✔ ' if cnt > 0 else ''}{tr(f'zone.short.{z.value}')}"
            if cnt > 1:
                label_txt += f" ({cnt})"
            btn = QPushButton(label_txt)
            btn.setObjectName("PrimaryButton" if False else "SecondaryButton")
            btn.setFixedHeight(34)
            btn.setMinimumWidth(0)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, zone=z: self.select_zone(zone))
            zones_row.addWidget(btn)
            self._zone_buttons[z] = btn
        zones_row.addStretch()
        layout.addLayout(zones_row)

        # Secondary selector when multiple shots exist for the same zone (e.g. across batches)
        self.shot_combo = QComboBox()
        self.shot_combo.setObjectName("FormCombo")
        self.shot_combo.setVisible(False)
        self.shot_combo.currentIndexChanged.connect(self._render_selected_shot)
        layout.addWidget(self.shot_combo)

        # Technical metadata box
        self.details_label = QLabel("")
        self.details_label.setObjectName("ValueLabel")
        self.details_label.setWordWrap(True)
        self.details_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.details_label)

        self.integrity_label = QLabel("")
        self.integrity_label.setWordWrap(True)
        layout.addWidget(self.integrity_label)

        footer = QHBoxLayout()
        footer.addStretch()
        self.btn_close = QPushButton(tr("common.close"))
        self.btn_close.setObjectName("PrimaryButton")
        self.btn_close.setFixedHeight(38)
        self.btn_close.setMinimumWidth(100)
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.clicked.connect(self.accept)
        footer.addWidget(self.btn_close)
        layout.addLayout(footer)

        outer.addWidget(card)

        # Default to first zone that has captured evidence (or fallback to any item's zone)
        if first_populated is not None:
            self.select_zone(first_populated)
        elif self._items and self._items[0].zone is not None:
            self.select_zone(self._items[0].zone)
        else:
            self.select_zone(BoxZone.TOP)

    def select_zone(self, zone: BoxZone) -> None:
        self._active_zone = zone
        for z, btn in self._zone_buttons.items():
            btn.setObjectName("PrimaryButton" if z == zone else "SecondaryButton")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

        matching = [it for it in self._items if it.zone == zone]
        # Fallback: if legacy items had zone=None and TOP is selected, include unassigned items
        if not matching and zone == BoxZone.TOP:
            matching = [it for it in self._items if it.zone is None]

        self.shot_combo.blockSignals(True)
        self.shot_combo.clear()
        for idx, it in enumerate(matching, start=1):
            b_no = max(1, int(getattr(it, "batch_no", 1) or 1))
            role = "★ Count Image" if it.is_count_image else "Supplementary"
            self.shot_combo.addItem(
                f"#{idx}  ·  Batch #{b_no} ({role})  ·  {it.captured_at:%H:%M:%S}",
                userData=it,
            )
        self.shot_combo.blockSignals(False)
        self.shot_combo.setVisible(len(matching) > 1)
        self._render_selected_shot()

    def _render_selected_shot(self) -> None:
        if self.shot_combo.count() == 0:
            zone_name = tr(f"zone.{self._active_zone.value}")
            self.details_label.setText(tr("evidence.no_zone_image", zone=zone_name))
            self.integrity_label.setVisible(False)
            return

        item: EvidenceImage = self.shot_combo.currentData()
        b_no = max(1, int(getattr(item, "batch_no", 1) or 1))
        role = "★ Official Count Image" if item.is_count_image else "Supplementary View"
        source = "AUTO" if item.is_auto_capture else "MANUAL"
        zone_name = tr(f"zone.{item.zone.value}") if item.zone else "Unassigned"

        w_px, h_px = item.width_px, item.height_px
        if (w_px <= 0 or h_px <= 0) and item.relative_path:
            loaded = load_evidence_qimage(item)
            if loaded is not None:
                w_px, h_px = loaded.width(), loaded.height()

        lines = [
            f"Side / Batch:  {zone_name}  ·  Batch #{b_no}  ·  {role}",
            f"Capture:       {source} ({item.source_kind})  ·  {item.captured_at:%Y-%m-%d %H:%M:%S}",
        ]
        if w_px > 0 and h_px > 0:
            lines.append(f"Resolution:    {w_px} × {h_px} px")
        if item.units:
            counts: dict[str, int] = {}
            for u in item.units:
                counts[u.label] = counts.get(u.label, 0) + 1
            summary = ", ".join(f"{k.capitalize()}: {v}" for k, v in counts.items())
            lines.append(f"Detections:    {len(item.units)} objects ({summary})")
        elif item.fallback_detection is not None:
            fb = item.fallback_detection
            summary = ", ".join(f"{k.capitalize()}: {v}" for k, v in fb.class_counts.items())
            lines.append(f"Detections:    {fb.total_objects} objects ({summary})")
        if item.relative_path:
            lines.append(f"File:          {item.relative_path}")
        if item.annotated_key:
            lines.append(f"Annotated:     {item.annotated_key}")
        if item.sha256:
            lines.append(f"SHA-256:       {item.sha256}")

        self.details_label.setText("\n".join(lines))

        state = EvidenceViewerDialog._compute_integrity(item)
        integrity_msg = {
            "verified": "✔  Integrity verified — object/file matches the stored SHA-256.",
            "mismatch": "✖  Integrity check FAILED — object/file does not match stored SHA-256.",
            "missing": "✖  Image object/file not found in configured storage.",
            "unreachable": "✖  Image storage (MinIO/SMB) is currently unreachable.",
            "unsaved": "No stored file or hash for this image (in-memory only).",
        }.get(state, "Unknown integrity status.")
        self.integrity_label.setObjectName(
            "InlineErrorLabel" if state in ("mismatch", "missing", "unreachable") else "HintLabel"
        )
        self.integrity_label.style().unpolish(self.integrity_label)
        self.integrity_label.style().polish(self.integrity_label)
        self.integrity_label.setText(integrity_msg)
        self.integrity_label.setVisible(True)


# ---------------------------------------------------------------------------
# 4. Capture Save Box (Capture Evidence / F5): choose the box side + Save / Cancel
# ---------------------------------------------------------------------------


class CaptureSaveDialog(_BackdropDialogBase):
    """Medium centered box shown after Capture Evidence (F5).

    Lets the inspector pick which side (Top / Left / Right / Bottom / Inner) the captured
    frame belongs to, then Save or Cancel. Nothing is stored until Save is pressed.
    """

    def __init__(
        self,
        image: QImage,
        default_zone: BoxZone = BoxZone.TOP,
        captured_counts: Optional[dict[BoxZone, int]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent, dim_alpha=190)
        self.setObjectName("CaptureSaveDialog")
        self._zone: BoxZone = default_zone
        counts = captured_counts or {}

        outer = QVBoxLayout(self)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.setContentsMargins(32, 32, 32, 32)

        card = QFrame()
        card.setObjectName("FormCard")
        card.setMinimumWidth(520)
        card.setMaximumSize(680, 560)
        self._central_widget = card

        layout = QVBoxLayout(card)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        title_lbl = QLabel(tr("capture.save_title").upper())
        title_lbl.setObjectName("FormSectionTitle")
        layout.addWidget(title_lbl)

        layout.addWidget(_PreviewImageCanvas(image, card), 1)

        hint = QLabel(tr("capture.save_hint"))
        hint.setObjectName("HintLabel")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        zone_row = QHBoxLayout()
        zone_row.setSpacing(8)
        self._zone_buttons: dict[BoxZone, QPushButton] = {}
        for z in BoxZone:
            n = counts.get(z, 0)
            text = f"{'✔ ' if n else ''}{tr(f'zone.short.{z.value}')}"
            btn = QPushButton(text)
            btn.setFixedHeight(34)
            btn.setMinimumWidth(0)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _c=False, zone=z: self._select(zone))
            zone_row.addWidget(btn)
            self._zone_buttons[z] = btn
        zone_row.addStretch()
        layout.addLayout(zone_row)

        style = self.style()
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        btn_row.addStretch()
        self.btn_cancel = QPushButton(tr("common.cancel"))
        self.btn_cancel.setObjectName("SecondaryButton")
        self.btn_cancel.setIcon(style.standardIcon(QStyle.StandardPixmap.SP_DialogCancelButton))
        self.btn_save = QPushButton(tr("common.save"))
        self.btn_save.setObjectName("PrimaryButton")
        self.btn_save.setIcon(style.standardIcon(QStyle.StandardPixmap.SP_DialogSaveButton))
        for b in (self.btn_cancel, self.btn_save):
            b.setFixedHeight(40)
            b.setMinimumWidth(116)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_row.addWidget(b)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_save.clicked.connect(self.accept)
        layout.addLayout(btn_row)

        outer.addWidget(card)
        self._select(default_zone)

    @property
    def selected_zone(self) -> BoxZone:
        return self._zone

    def _select(self, zone: BoxZone) -> None:
        self._zone = zone
        for z, btn in self._zone_buttons.items():
            btn.setObjectName("PrimaryButton" if z == zone else "SecondaryButton")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

