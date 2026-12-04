"""Read-only table with an optional payload object per row."""

from typing import Any, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)


class DataTable(QTableWidget):
    """Bảng chỉ đọc, chọn theo dòng. Mỗi dòng có thể gắn một object payload."""

    def __init__(self, headers: list[str], parent: Optional[QWidget] = None) -> None:
        super().__init__(0, len(headers), parent)
        self.setObjectName("DataTable")
        self.setMinimumWidth(0)
        self.setHorizontalHeaderLabels(headers)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(40)
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._payloads: list[Any] = []

    def set_rows(self, rows: list[list[str]], payloads: Optional[list[Any]] = None) -> None:
        self.setRowCount(0)
        self.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                item = QTableWidgetItem(value)
                if value:
                    item.setToolTip(value)
                self.setItem(r, c, item)
        self._payloads = list(payloads) if payloads is not None else [None] * len(rows)

    def fit_height_to_rows(self, min_height: int = 110, max_height: int = 320) -> None:
        """Adjust table height to fit current rows within ``[min_height, max_height]``."""
        header_h = max(38, self.horizontalHeader().height())
        row_h = self.verticalHeader().defaultSectionSize()
        desired = header_h + max(1, self.rowCount()) * row_h + 8
        self.setFixedHeight(min(max_height, max(min_height, desired)))

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 — Qt override
        """Bubble vertical wheel events to parent scroll areas when table cannot scroll further."""
        vbar = self.verticalScrollBar()
        delta_y = event.angleDelta().y()
        if delta_y != 0 and vbar is not None:
            if not vbar.isVisible() or vbar.maximum() <= vbar.minimum():
                event.ignore()
                return
            if delta_y < 0 and vbar.value() >= vbar.maximum():
                event.ignore()
                return
            if delta_y > 0 and vbar.value() <= vbar.minimum():
                event.ignore()
                return
        super().wheelEvent(event)

    def payload_at(self, row: int) -> Any:
        return self._payloads[row] if 0 <= row < len(self._payloads) else None

    def selected_payload(self) -> Any:
        return self.payload_at(self.currentRow())
