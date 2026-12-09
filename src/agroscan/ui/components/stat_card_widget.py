"""Reusable stat card widget for dashboard and reports metric displays."""

from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QVBoxLayout,
    QWidget,
)


class StatCardWidget(QFrame):
    """Clean metric card showing uppercase title, bold value (with optional semantic tone), and sub-note."""

    def __init__(
        self,
        title: str,
        value: str,
        note: str,
        parent: Optional[QWidget] = None,
        *,
        tone: str = "",
        note_tone: str = "",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("StatCard")
        self.setMinimumWidth(0)
        self._init_ui(title, value, note, tone=tone, note_tone=note_tone)

    def _init_ui(self, title: str, value: str, note: str, *, tone: str = "", note_tone: str = "") -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(4)

        title_label = QLabel(title)
        title_label.setObjectName("CardTitle")
        title_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        title_label.setWordWrap(True)

        value_label = QLabel(value)
        value_label.setObjectName("CardValue")
        if tone:
            value_label.setProperty("tone", tone)
        value_label.setAlignment(Qt.AlignmentFlag.AlignLeft)

        note_label = QLabel(note)
        note_label.setObjectName("CardNote")
        if note_tone:
            note_label.setProperty("tone", note_tone)
        note_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        note_label.setWordWrap(True)

        layout.addWidget(title_label)
        layout.addWidget(value_label)
        layout.addWidget(note_label)
        layout.addStretch()
