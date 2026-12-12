"""Horizontal strip of evidence image thumbnails (click to enlarge)."""

from typing import Optional

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QMouseEvent, QPainter, QPen, QPixmap, QWheelEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from agroscan.models.inspection_models import EvidenceImage
from agroscan.services.evidence_service import load_evidence_qimage, verify_evidence_status
from agroscan.services.i18n import language_manager, tr


class _ThumbLabel(QLabel):
    clicked = Signal()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 — Qt override
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class _StripScrollArea(QScrollArea):
    """Horizontal-only thumbnail scroll area that passes vertical mouse wheel events up."""

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 — Qt override
        if event.angleDelta().y() != 0 and event.angleDelta().x() == 0:
            event.ignore()
            return
        super().wheelEvent(event)


class EvidenceStrip(QWidget):
    """Hiển thị ảnh tĩnh đã chụp; bấm vào ảnh để xem phóng to (T2.4)."""

    thumbnail_clicked = Signal(int)   # index trong danh sách
    add_requested = Signal()          # "+" tile clicked: pick exactly one image
    save_requested = Signal()         # Save staged images into the active zone
    cancel_requested = Signal()       # Discard staged images

    _THUMB_W, _THUMB_H = 168, 112
    _COMPACT_THUMB_W, _COMPACT_THUMB_H = 136, 100
    _COMPACT_VISIBLE = 3

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumWidth(0)
        self._items: list[EvidenceImage] = []
        self._images: list[Optional[QImage]] = []
        self._thumbs: list[QLabel] = []
        self._integrity: list[str] = []
        # Compact mode (Review Queue): show a few large thumbnails, collapse the rest into a "+N more" tile.
        self._compact = False
        self._expanded = False
        self._all_evidence: list[EvidenceImage] = []
        self._all_images: list[QImage] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)

        self._scroll = _StripScrollArea()
        self._scroll.setObjectName("PageScrollArea")
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setMinimumHeight(self._THUMB_H + 16)
        self._scroll.setMaximumHeight(self._THUMB_H + 22)

        holder = QWidget()
        holder.setObjectName("ScrollContent")
        self._layout = QHBoxLayout(holder)
        self._layout.setContentsMargins(0, 2, 0, 4)
        self._layout.setSpacing(12)
        self._layout.addStretch()
        self._scroll.setWidget(holder)
        outer.addWidget(self._scroll)

        style = self.style()
        self._pending_bar = QWidget()
        pending_row = QHBoxLayout(self._pending_bar)
        pending_row.setContentsMargins(0, 0, 0, 0)
        pending_row.setSpacing(8)
        pending_row.addStretch()
        self.btn_save = QPushButton(tr("common.save"))
        self.btn_save.setObjectName("PrimaryButton")
        self.btn_save.setIcon(style.standardIcon(QStyle.StandardPixmap.SP_DialogSaveButton))
        self.btn_save.setFixedHeight(36)
        self.btn_save.setMinimumWidth(104)
        self.btn_save.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel = QPushButton(tr("common.cancel"))
        self.btn_cancel.setObjectName("SecondaryButton")
        self.btn_cancel.setIcon(style.standardIcon(QStyle.StandardPixmap.SP_DialogCancelButton))
        self.btn_cancel.setFixedHeight(36)
        self.btn_cancel.setMinimumWidth(104)
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_save.clicked.connect(self.save_requested)
        self.btn_cancel.clicked.connect(self.cancel_requested)
        pending_row.addWidget(self.btn_save)
        pending_row.addWidget(self.btn_cancel)
        self._pending_bar.setVisible(False)
        outer.addWidget(self._pending_bar)

        details_row = QHBoxLayout()
        details_row.setContentsMargins(0, 0, 0, 0)
        details_row.setSpacing(8)
        self.btn_details = QPushButton(tr("evidence.details_btn"))
        self.btn_details.setObjectName("SecondaryButton")
        self.btn_details.setFixedHeight(32)
        self.btn_details.setMinimumWidth(92)
        self.btn_details.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_details.setVisible(False)
        self.btn_details.clicked.connect(self.open_details_dialog)
        details_row.addWidget(self.btn_details)
        details_row.addStretch()
        outer.addLayout(details_row)

        self._details_items_provider = None
        language_manager().language_changed.connect(self._retranslate_ui)
        self.clear()

    def _retranslate_ui(self, _lang: str = "") -> None:
        self.btn_details.setText(tr("evidence.details_btn"))
        self.btn_save.setText(tr("common.save"))
        self.btn_cancel.setText(tr("common.cancel"))

    def set_compact(self, compact: bool) -> None:
        """Compact review layout: crisp thumbs without inner horizontal scrollbar or duplicate Details btn."""
        self._compact = compact
        if compact:
            self._THUMB_W, self._THUMB_H = self._COMPACT_THUMB_W, self._COMPACT_THUMB_H
            self._scroll.setMinimumHeight(self._THUMB_H + 10)
            self._scroll.setMaximumHeight(self._THUMB_H + 16)
            self.setMinimumWidth(self._THUMB_W + 8)
            self.btn_details.setVisible(False)

    def set_details_items_provider(self, provider) -> None:
        """Callable returning ALL evidence (every side) for the Details popup."""
        self._details_items_provider = provider

    def set_zone_view(
        self,
        items: list[EvidenceImage],
        images: list[Optional[QImage]],
        staged_images: list[QImage],
        *,
        total_count: int,
        allow_add: bool = True,
    ) -> None:
        """Show saved evidence of the active side, pending (unsaved) images, then a ``+`` tile.

        Save / Cancel appear only once at least one pending image has been added.
        """
        self.clear()
        for i, item in enumerate(items):
            self.add_thumbnail(item, images[i] if i < len(images) else None)

        for staged in staged_images:
            pending = _ThumbLabel()
            pending.setObjectName("EvidenceThumb")
            pending.setFixedSize(self._THUMB_W, self._THUMB_H)
            pending.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pending.setToolTip("Pending — press Save to store this image")
            pix = QPixmap.fromImage(staged).scaled(
                self._THUMB_W, self._THUMB_H,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            canvas = QPixmap(self._THUMB_W, self._THUMB_H)
            canvas.fill(QColor(11, 17, 33))
            painter = QPainter(canvas)
            painter.drawPixmap(
                0, 0, pix, max(0, (pix.width() - self._THUMB_W) // 2),
                max(0, (pix.height() - self._THUMB_H) // 2), self._THUMB_W, self._THUMB_H,
            )
            painter.setFont(QFont("Inter", 7, QFont.Weight.Bold))
            chip = QRectF(5.0, 5.0, 64.0, 17.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(37, 99, 235, 225))
            painter.drawRoundedRect(chip, 4.0, 4.0)
            painter.setPen(QColor(255, 255, 255))
            painter.drawText(chip, Qt.AlignmentFlag.AlignCenter, "PENDING")
            painter.end()
            pending.setPixmap(canvas)
            self._layout.insertWidget(self._layout.count() - 1, pending)

        if allow_add:
            plus = QPushButton("+")
            plus.setObjectName("EvidenceAddTile")
            plus.setFixedSize(self._THUMB_W, self._THUMB_H)
            plus.setCursor(Qt.CursorShape.PointingHandCursor)
            plus.setToolTip("Add one image")
            plus.setStyleSheet(
                "QPushButton { border: 2px dashed rgba(100,116,139,0.65); border-radius: 8px; "
                "background: transparent; color: #64748B; font-size: 38px; font-weight: 300; } "
                "QPushButton:hover { border-color: #2563EB; color: #2563EB; "
                "background: rgba(37,99,235,0.08); }"
            )
            plus.clicked.connect(self.add_requested)
            self._layout.insertWidget(self._layout.count() - 1, plus)

        has_pending = bool(staged_images)
        self._pending_bar.setVisible(has_pending)
        self.btn_save.setVisible(has_pending)
        self.btn_cancel.setVisible(has_pending)
        self.btn_details.setVisible(total_count > 0)

    def clear(self) -> None:
        while self._layout.count() > 1:
            widget = self._layout.takeAt(0).widget()
            if widget:
                widget.deleteLater()
        self._items, self._images, self._thumbs = [], [], []
        self._integrity = []
        if hasattr(self, "_pending_bar"):
            self._pending_bar.setVisible(False)
        if hasattr(self, "btn_save"):
            self.btn_save.setVisible(False)
            self.btn_cancel.setVisible(False)
        if hasattr(self, "btn_details"):
            self.btn_details.setVisible(False)

    @property
    def thumbnail_count(self) -> int:
        return len(self._items)

    def set_evidence(
        self, evidence: list[EvidenceImage], images: Optional[list[QImage]] = None
    ) -> None:
        self.clear()
        images = images or []
        self._all_evidence = list(evidence)
        self._all_images = list(images)
        self._expanded = False
        self._build_evidence()

    def _build_evidence(self) -> None:
        self.clear()
        evidence, images = self._all_evidence, self._all_images
        limit = self._COMPACT_VISIBLE
        collapse = self._compact and not self._expanded and len(evidence) > limit
        shown = evidence[:limit] if collapse else evidence
        for i, item in enumerate(shown):
            image = images[i] if i < len(images) else None
            self.add_thumbnail(item, image)
        if collapse:
            self._add_tile(
                tr("evidence.more_tile", n=len(evidence) - limit) + "\n" + tr("evidence.more_tile_hint", total=len(evidence)),
                "EvidenceMoreTile",
                self._on_expand,
            )
        elif self._compact and self._expanded and len(evidence) > limit:
            self._add_tile(tr("evidence.show_fewer"), "EvidenceMoreTile", self._on_collapse)
        if not evidence:
            empty = QLabel("No evidence images yet")
            empty.setObjectName("HintLabel")
            self._layout.insertWidget(0, empty)

    def _add_tile(self, text: str, object_name: str, handler) -> None:
        tile = QPushButton(text)
        tile.setObjectName(object_name)
        tile.setFixedSize(self._THUMB_W, self._THUMB_H)
        tile.setCursor(Qt.CursorShape.PointingHandCursor)
        tile.setStyleSheet(
            "QPushButton { border: 2px dashed rgba(100,116,139,0.65); border-radius: 8px; "
            "background: transparent; color: #2563EB; font-size: 13px; font-weight: 600; } "
            "QPushButton:hover { border-color: #2563EB; background: rgba(37,99,235,0.08); }"
        )
        tile.clicked.connect(handler)
        self._layout.insertWidget(self._layout.count() - 1, tile)

    def _on_expand(self) -> None:
        self._expanded = True
        self._build_evidence()

    def _on_collapse(self) -> None:
        self._expanded = False
        self._build_evidence()

    def add_thumbnail(self, item: EvidenceImage, image: Optional[QImage] = None) -> None:
        if self._layout.count() > 1:
            first = self._layout.itemAt(0).widget()
            if isinstance(first, QLabel) and first.objectName() == "HintLabel":
                first.deleteLater()
                self._layout.takeAt(0)

        thumb = _ThumbLabel()
        thumb.setObjectName("EvidenceThumb")
        thumb.setFixedSize(self._THUMB_W, self._THUMB_H)
        thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        thumb.setCursor(Qt.CursorShape.PointingHandCursor)

        if (image is None or image.isNull()) and item.relative_path:
            image = load_evidence_qimage(item)

        index = len(self._items)
        self._items.append(item)
        self._images.append(image)
        self._thumbs.append(thumb)
        state = "unchecked"
        if self._compact and item.relative_path and item.sha256:
            status = verify_evidence_status(item)
            state = "verified" if status == "matching" else status
        self._integrity.append(state)
        self._render_thumb_visual(index)
        thumb.clicked.connect(lambda i=index: self.open_viewer(i))
        self._layout.insertWidget(self._layout.count() - 1, thumb)
        self.btn_details.setVisible(not self._compact)

    def refresh_badges(self) -> None:
        """Re-render batch/count/zone overlays on existing thumbnails after flag changes."""
        for idx in range(len(self._items)):
            self._render_thumb_visual(idx)

    def _render_thumb_visual(self, index: int) -> None:
        item = self._items[index]
        image = self._images[index]
        thumb = self._thumbs[index]

        source = "AUTO" if item.is_auto_capture else "MANUAL"
        zone_tag = item.zone.value.upper() if item.zone else "VIEW"
        batch_no = max(1, int(getattr(item, "batch_no", 1) or 1))
        role_tag = "COUNT IMAGE" if item.is_count_image else "SUPPLEMENTARY"
        tooltip_lines = [
            f"[Batch #{batch_no} · {zone_tag}] {role_tag}",
            f"{source} capture · {item.captured_at:%H:%M:%S}",
        ]
        if item.units:
            tooltip_lines.append(f"Detected units: {len(item.units)}")
        elif item.fallback_detection is not None:
            tooltip_lines.append(f"Detected units: {item.fallback_detection.total_objects} (simulated)")
        if item.relative_path:
            tooltip_lines.append(f"File: {item.relative_path}")
        if item.sha256:
            tooltip_lines.append(f"SHA-256: {item.sha256[:16]}…{item.sha256[-8:]}")
        tooltip_lines.append("Click to enlarge")
        thumb.setToolTip("\n".join(tooltip_lines))

        if image is not None and not image.isNull():
            pix = QPixmap.fromImage(image).scaled(
                self._THUMB_W, self._THUMB_H,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            canvas = QPixmap(self._THUMB_W, self._THUMB_H)
            canvas.fill(QColor(11, 17, 33))
            painter = QPainter(canvas)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            ox = max(0, (pix.width() - self._THUMB_W) // 2)
            oy = max(0, (pix.height() - self._THUMB_H) // 2)
            painter.drawPixmap(0, 0, pix, ox, oy, self._THUMB_W, self._THUMB_H)

            # Top-left Batch + Zone chip
            chip_text = f"B{batch_no} · {zone_tag}"
            painter.setFont(QFont("Inter", 7, QFont.Weight.Bold))
            chip_rect = QRectF(5.0, 5.0, min(88.0, float(len(chip_text) * 6 + 10)), 17.0)
            painter.setPen(QPen(QColor(56, 189, 248, 170), 1.0))
            painter.setBrush(QColor(15, 23, 42, 215))
            painter.drawRoundedRect(chip_rect, 4.0, 4.0)
            painter.setPen(QColor(226, 232, 240))
            painter.drawText(chip_rect, Qt.AlignmentFlag.AlignCenter, chip_text)

            # Bottom-right Count Image star badge
            if item.is_count_image:
                cnt_val = len(item.units) if item.units else (
                    item.fallback_detection.total_objects if item.fallback_detection else 0
                )
                cnt_txt = f"★ COUNT ({cnt_val})" if cnt_val else "★ COUNT"
                cnt_w = min(92.0, float(len(cnt_txt) * 5.8 + 10))
                cnt_rect = QRectF(self._THUMB_W - cnt_w - 5.0, self._THUMB_H - 22.0, cnt_w, 17.0)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(22, 163, 74, 230))
                painter.drawRoundedRect(cnt_rect, 4.0, 4.0)
                painter.setPen(QColor(255, 255, 255))
                painter.drawText(cnt_rect, Qt.AlignmentFlag.AlignCenter, cnt_txt)

            if self._compact and self._integrity[index] != "unchecked":
                self._paint_integrity_mark(painter, self._integrity[index] == "verified")

            painter.end()
            thumb.setPixmap(canvas)
        else:
            hash_tag = f"\n#{item.sha256[:8]}" if (item.sha256 and not self._compact) else ""
            cnt_line = "\n★ COUNT" if item.is_count_image else ""
            thumb.setText(f"[B{batch_no} · {zone_tag}]{cnt_line}\n{item.captured_at:%H:%M:%S}{hash_tag}")

    def _paint_integrity_mark(self, painter: QPainter, ok: bool) -> None:
        """Small green tick (hash matches) or red mark (hash mismatch) in the top-right corner."""
        size = 18.0
        rect = QRectF(self._THUMB_W - size - 5.0, 5.0, size, size)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(22, 163, 74, 235) if ok else QColor(220, 38, 38, 235))
        painter.drawEllipse(rect)
        painter.setPen(QColor(255, 255, 255))
        painter.setFont(QFont("Inter", 8, QFont.Weight.Bold))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "✓" if ok else "!")

    def open_viewer(self, index: int) -> None:
        """Open the dimmed-backdrop lightbox for the evidence at ``index``."""
        if not 0 <= index < len(self._items):
            return
        self.thumbnail_clicked.emit(index)
        from agroscan.ui.components.evidence_viewer_dialog import EvidenceViewerDialog

        dialog = EvidenceViewerDialog(
            self._items[index],
            self._images[index],
            title=f"Evidence Image {index + 1} of {len(self._all_evidence) or len(self._items)}",
            parent=self.window(),
            simple=self._compact,
        )
        dialog.exec()
        dialog.deleteLater()

    def open_details_dialog(self) -> None:
        """Open the single side-selectable Details popup for all captured evidence."""
        if not self._items and not (self._details_items_provider and self._details_items_provider()):
            return
        from agroscan.ui.components.evidence_viewer_dialog import EvidenceDetailsDialog

        source = self._details_items_provider() if self._details_items_provider else self._items
        dialog = EvidenceDetailsDialog(source or self._items, parent=self.window())
        dialog.exec()
        dialog.deleteLater()
