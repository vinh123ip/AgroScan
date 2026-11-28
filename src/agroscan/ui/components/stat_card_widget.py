"""Reusable stat card widget for dashboard-style metric displays."""

from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsDropShadowEffect,
    QLabel,
    QVBoxLayout,
    QWidget,
)


class StatCardWidget(QFrame):
    """Thẻ thống kê hiển thị tiêu đề, giá trị và ghi chú với hiệu ứng đổ bóng.

    Dùng chung ở DashboardPage và bất kỳ trang nào cần hiển thị metric dạng card.
    """

    def __init__(
        self,
        title: str,
        value: str,
        note: str,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("StatCard")
        self.setMinimumWidth(0)
        self._init_ui(title, value, note)

    # ------------------------------------------------------------------
    # Private init helpers
    # ------------------------------------------------------------------

    def _init_ui(self, title: str, value: str, note: str) -> None:
        """Khởi tạo layout và các label bên trong thẻ."""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(8)

        title_label = QLabel(title)
        title_label.setObjectName("CardTitle")
        title_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        title_label.setWordWrap(True)

        value_label = QLabel(value)
        value_label.setObjectName("CardValue")
        value_label.setAlignment(Qt.AlignmentFlag.AlignLeft)

        note_label = QLabel(note)
        note_label.setObjectName("CardNote")
        note_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        note_label.setWordWrap(True)

        layout.addWidget(title_label)
        layout.addWidget(value_label)
        layout.addWidget(note_label)
        layout.addStretch()
