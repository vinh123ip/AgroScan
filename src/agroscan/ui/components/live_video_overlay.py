"""Live video viewport with clean color-coded confidence boxes and minimal batch chip (3.3.5.6).

Uses ``QVideoSink`` so bounding boxes render flicker-free on both live physical cameras
and simulation feeds without mutating raw evidence frames prior to SHA-256 hashing (D-026).
Labels show ONLY confidence with class color (no class name or track ID text) and
suppress overlapping badges on dense crates so produce remains clearly visible.
"""

from __future__ import annotations

from typing import Optional, Sequence

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter, QPen, QPixmap
from PySide6.QtMultimedia import QVideoFrame, QVideoSink
from PySide6.QtWidgets import QSizePolicy, QWidget

from agroscan.services.yolo_engine import BoundingBox


def _class_colors(label: str) -> tuple[QColor, QColor, int]:
    """Return ``(stroke_color, fill_color, priority)`` where lower priority number draws badge first."""
    lowered = label.lower()
    if any(k in lowered for k in ("rotten", "mold", "decay", "foreign", "pest")):
        return QColor(239, 68, 68), QColor(239, 68, 68, 30), 0
    if any(k in lowered for k in ("bruised", "blemish", "scratch", "damaged", "unripe")):
        return QColor(245, 158, 11), QColor(245, 158, 11, 28), 1
    return QColor(16, 185, 129), QColor(16, 185, 129, 22), 2


def draw_workstation_overlays(
    painter: QPainter,
    target_rect: QRectF,
    source_width: int,
    source_height: int,
    *,
    boxes: Sequence[BoundingBox] = (),
    fps_text: str = "",  # Kept for signature compatibility; intentionally not rendered
    active_batch: int = 1,
    total_batches: int = 1,
    active_zone_text: str = "",
    batch_has_count_image: bool = False,
    frame_counts: Optional[dict[str, int]] = None,
    active_batch_objects: int = 0,
    box_total_objects: int = 0,
    box_class_counts: Optional[dict[str, int]] = None,
    draw_boxes: bool = True,
) -> None:
    """Paint color-coded bounding boxes + non-overlapping confidence pills onto ``target_rect``."""
    _ = (fps_text, frame_counts, active_batch_objects, box_class_counts)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    sx = (target_rect.width() / source_width) if source_width > 0 else 1.0
    sy = (target_rect.height() / source_height) if source_height > 0 else 1.0

    # 1. Color-coded bounding boxes first (thin & clean so produce stays visible)
    scaled_items: list[tuple[int, float, QRectF, QColor, str]] = []
    if draw_boxes and boxes and source_width > 0 and source_height > 0:
        dense = len(boxes) > 30
        pen_width = 1.4 if dense else 2.0
        for box in boxes:
            stroke, fill, priority = _class_colors(box.label)
            rx = target_rect.x() + box.x1 * sx
            ry = target_rect.y() + box.y1 * sy
            rw = max(4.0, box.width * sx)
            rh = max(4.0, box.height * sy)
            b_rect = QRectF(rx, ry, rw, rh)

            painter.setPen(QPen(stroke, pen_width))
            painter.setBrush(QColor(stroke.red(), stroke.green(), stroke.blue(), 14) if dense else fill)
            painter.drawRoundedRect(b_rect, 4.0, 4.0)
            scaled_items.append((priority, -box.confidence, b_rect, stroke, f"{box.confidence:.2f}"))

        # 2. Non-overlapping confidence-only badges (defects & high-confidence prioritized)
        conf_font = QFont("Inter", 7, QFont.Weight.Bold)
        painter.setFont(conf_font)
        fm = QFontMetrics(conf_font)
        placed_badges: list[QRectF] = []

        # Reserve top-left chip area so box badges never collide with the batch chip
        chip_reserve = QRectF(target_rect.left() + 6.0, target_rect.top() + 6.0, 210.0, 28.0)
        placed_badges.append(chip_reserve)

        for _prio, _neg_conf, b_rect, stroke, conf_txt in sorted(scaled_items, key=lambda t: t[1]):
            # Skip text pill if the box itself is too tiny to hold a readable number
            if b_rect.width() < 22.0 or b_rect.height() < 16.0:
                continue
            badge_w = float(fm.horizontalAdvance(conf_txt) + 8)
            badge_h = 15.0
            bx = min(max(target_rect.left() + 2.0, b_rect.left() + 2.0), target_rect.right() - badge_w - 2.0)
            by = min(max(target_rect.top() + 2.0, b_rect.top() + 2.0), target_rect.bottom() - badge_h - 2.0)
            candidate = QRectF(bx, by, badge_w, badge_h)
            padded = candidate.adjusted(-2.0, -2.0, 2.0, 2.0)

            if any(padded.intersects(existing) for existing in placed_badges):
                continue

            placed_badges.append(candidate)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(stroke.red(), stroke.green(), stroke.blue(), 220))
            painter.drawRoundedRect(candidate, 3.0, 3.0)
            painter.setPen(QColor(255, 255, 255))
            painter.drawText(candidate, Qt.AlignmentFlag.AlignCenter, conf_txt)

    # 3. Compact single-line Batch chip in top-left corner
    chip_font = QFont("Inter", 8, QFont.Weight.Bold)
    painter.setFont(chip_font)
    chip_fm = QFontMetrics(chip_font)
    parts = [f"B{active_batch}/{max(active_batch, total_batches)}"]
    if active_zone_text:
        parts.append(active_zone_text)
    if box_total_objects > 0:
        parts.append(f"Box: {box_total_objects}")
    elif batch_has_count_image:
        parts.append("✔")
    chip_text = "  ·  ".join(parts)
    chip_w = min(max(76.0, float(chip_fm.horizontalAdvance(chip_text) + 18)), target_rect.width() - 16.0)
    chip_rect = QRectF(target_rect.left() + 8.0, target_rect.top() + 8.0, chip_w, 24.0)

    painter.setPen(QPen(QColor(56, 189, 248, 130), 1.0))
    painter.setBrush(QColor(11, 17, 33, 195))
    painter.drawRoundedRect(chip_rect, 6.0, 6.0)
    painter.setPen(QColor(226, 232, 240))
    painter.drawText(chip_rect, Qt.AlignmentFlag.AlignCenter, chip_text)

    painter.restore()


class LiveVideoOverlayWidget(QWidget):
    """Viewport widget rendering either ``QVideoSink`` frames or static simulation frames
    with clean color-coded confidence badges.
    """

    frame_received = Signal()

    def __init__(self, parent: Optional[QWidget] = None, *, attach_sink: bool = False) -> None:
        super().__init__(parent)
        self.setMinimumSize(0, 280)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

        self._video_sink: Optional[QVideoSink] = QVideoSink(self) if attach_sink else None
        if self._video_sink is not None:
            self._video_sink.videoFrameChanged.connect(self._on_video_frame)

        self._raw_frame: Optional[QImage] = None
        self._boxes: list[BoundingBox] = []
        self._fps_text: str = ""
        self._overlay_enabled: bool = True
        self._draw_boxes_in_paint: bool = True

        self._active_batch: int = 1
        self._total_batches: int = 1
        self._active_zone_text: str = ""
        self._batch_has_count_image: bool = False
        self._frame_counts: dict[str, int] = {}
        self._active_batch_objects: int = 0
        self._box_total_objects: int = 0
        self._box_class_counts: dict[str, int] = {}

    def videoSink(self) -> QVideoSink:  # noqa: N802 — matches QVideoWidget API
        if self._video_sink is None:
            self._video_sink = QVideoSink(self)
            self._video_sink.videoFrameChanged.connect(self._on_video_frame)
        return self._video_sink

    @property
    def current_raw_frame(self) -> Optional[QImage]:
        return self._raw_frame

    @property
    def overlay_enabled(self) -> bool:
        return self._overlay_enabled

    def set_overlay_enabled(self, enabled: bool) -> None:
        self._overlay_enabled = bool(enabled)
        self.update()

    def set_static_frame(
        self,
        image: Optional[QImage],
        *,
        boxes: Sequence[BoundingBox] = (),
        fps_text: str = "",
        boxes_already_drawn: bool = False,
    ) -> None:
        self._raw_frame = image
        self._boxes = list(boxes)
        self._fps_text = fps_text
        self._draw_boxes_in_paint = not boxes_already_drawn
        self.update()

    def setPixmap(self, pixmap: QPixmap) -> None:  # noqa: N802 — QLabel drop-in compatibility
        self._raw_frame = None if pixmap.isNull() else pixmap.toImage()
        self.update()

    def clear(self) -> None:
        self._raw_frame = None
        self._boxes = []
        self._fps_text = ""
        self.update()

    def update_detections(self, boxes: Sequence[BoundingBox], fps_text: str = "") -> None:
        self._boxes = list(boxes)
        self._fps_text = fps_text
        self.update()

    def update_batch_hud(
        self,
        *,
        active_batch: int,
        total_batches: int,
        active_zone_text: str = "",
        batch_has_count_image: bool = False,
        frame_counts: Optional[dict[str, int]] = None,
        active_batch_objects: int = 0,
        box_total_objects: int = 0,
        box_class_counts: Optional[dict[str, int]] = None,
    ) -> None:
        self._active_batch = max(1, int(active_batch))
        self._total_batches = max(self._active_batch, int(total_batches))
        self._active_zone_text = active_zone_text
        self._batch_has_count_image = bool(batch_has_count_image)
        if frame_counts is not None:
            self._frame_counts = dict(frame_counts)
        self._active_batch_objects = max(0, int(active_batch_objects))
        self._box_total_objects = max(0, int(box_total_objects))
        if box_class_counts is not None:
            self._box_class_counts = dict(box_class_counts)
        self.update()

    def render_snapshot(self) -> Optional[QImage]:
        if self._raw_frame is None or self._raw_frame.isNull():
            return None
        out = self._raw_frame.copy()
        if self._overlay_enabled:
            painter = QPainter(out)
            draw_workstation_overlays(
                painter,
                QRectF(0, 0, out.width(), out.height()),
                out.width(),
                out.height(),
                boxes=self._boxes,
                fps_text=self._fps_text,
                active_batch=self._active_batch,
                total_batches=self._total_batches,
                active_zone_text=self._active_zone_text,
                batch_has_count_image=self._batch_has_count_image,
                frame_counts=self._frame_counts,
                active_batch_objects=self._active_batch_objects,
                box_total_objects=self._box_total_objects,
                box_class_counts=self._box_class_counts,
                draw_boxes=self._draw_boxes_in_paint,
            )
            painter.end()
        return out

    def _on_video_frame(self, frame: QVideoFrame) -> None:
        if not frame.isValid():
            return
        img = frame.toImage()
        if not img.isNull():
            self._raw_frame = img
            self._draw_boxes_in_paint = True
            self.frame_received.emit()
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802 — Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        bounds = QRectF(self.rect())
        painter.fillRect(bounds, QColor(2, 6, 23))

        if self._raw_frame is not None and not self._raw_frame.isNull():
            iw = float(self._raw_frame.width())
            ih = float(self._raw_frame.height())
            if iw > 0 and ih > 0 and bounds.width() > 0 and bounds.height() > 0:
                scale = min(bounds.width() / iw, bounds.height() / ih)
                tw = iw * scale
                th = ih * scale
                tx = bounds.left() + (bounds.width() - tw) * 0.5
                ty = bounds.top() + (bounds.height() - th) * 0.5
                target = QRectF(tx, ty, tw, th)
                painter.drawImage(target, self._raw_frame)
            else:
                target = bounds
            src_w, src_h = self._raw_frame.width(), self._raw_frame.height()
        else:
            target = bounds
            src_w, src_h = int(bounds.width()), int(bounds.height())

        if self._overlay_enabled and (self._raw_frame is not None and not self._raw_frame.isNull()):
            draw_workstation_overlays(
                painter,
                target,
                src_w,
                src_h,
                boxes=self._boxes,
                fps_text=self._fps_text,
                active_batch=self._active_batch,
                total_batches=self._total_batches,
                active_zone_text=self._active_zone_text,
                batch_has_count_image=self._batch_has_count_image,
                frame_counts=self._frame_counts,
                active_batch_objects=self._active_batch_objects,
                box_total_objects=self._box_total_objects,
                box_class_counts=self._box_class_counts,
                draw_boxes=self._draw_boxes_in_paint,
            )
        painter.end()
