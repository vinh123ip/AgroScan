from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)


class ScrollPage(QWidget):
    """Trang có vùng cuộn; nội dung thêm vào ``self.body``."""

    def __init__(self, object_name: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName(object_name)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.setObjectName("PageScrollArea")

        self.scroll_content = QWidget()
        self.scroll_content.setObjectName("ScrollContent")
        self.scroll_content.setMinimumWidth(0)
        self.body = QVBoxLayout(self.scroll_content)
        self.body.setContentsMargins(36, 30, 36, 36)
        self.body.setSpacing(20)

        self.scroll.setWidget(self.scroll_content)
        root.addWidget(self.scroll)

    def _sync_responsive_margins(self) -> None:
        vw = self.scroll.viewport().width()
        if vw < 900:
            self.body.setContentsMargins(20, 22, 20, 28)
            self.body.setSpacing(16)
        else:
            self.body.setContentsMargins(36, 30, 36, 36)
            self.body.setSpacing(20)

    def resizeEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().resizeEvent(event)
        self._sync_responsive_margins()

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().showEvent(event)
        self._sync_responsive_margins()


class PageHeader(QWidget):
    """Tiêu đề + phụ đề trang, kèm nhãn MOCK DATA khi dữ liệu là giả lập."""

    def __init__(
        self,
        title: str,
        subtitle: str,
        is_mock: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setMinimumWidth(0)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        title_row = QHBoxLayout()
        title_row.setSpacing(16)
        title_label = QLabel(title)
        title_label.setObjectName("PageTitle")
        title_label.setWordWrap(True)
        title_row.addWidget(title_label)
        if is_mock:
            badge = QLabel("MOCK ")
            badge.setObjectName("MockBadge")
            badge.setToolTip("Data on this page is simulated until the database is connected.")
            title_row.addWidget(badge, alignment=Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch()

        subtitle_label = QLabel(subtitle)
        subtitle_label.setObjectName("PageSubtitle")
        subtitle_label.setWordWrap(True)

        layout.addLayout(title_row)
        layout.addWidget(subtitle_label)


class SectionCard(QFrame):
    """Thẻ nội dung có tiêu đề nhỏ; nội dung thêm vào ``self.body``."""

    def __init__(self, title: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("FormCard")
        self.setMinimumWidth(0)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(24, 20, 24, 20)
        self.body.setSpacing(14)
        if title:
            title_label = QLabel(title.upper())
            title_label.setObjectName("FormSectionTitle")
            title_label.setWordWrap(True)
            self.body.addWidget(title_label)


class LinkButton(QPushButton):
    """Text-only blue link-style button; underlined only while the mouse is over it."""

    def __init__(self, text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setObjectName("LinkButton")
        self.setFlat(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def _set_underline(self, on: bool) -> None:
        font = self.font()
        font.setUnderline(on)
        self.setFont(font)

    def enterEvent(self, event) -> None:  # noqa: N802 — Qt override
        self._set_underline(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 — Qt override
        self._set_underline(False)
        super().leaveEvent(event)


class KeyValueGrid(QWidget):
    """Lưới nhãn–giá trị chỉ đọc, ví dụ thông tin đơn hàng."""

    def __init__(self, columns: int = 2, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumWidth(0)
        self._columns = max(1, columns)
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(24)
        self._grid.setVerticalSpacing(14)
        for col in range(self._columns):
            self._grid.setColumnStretch(col, 1)

    def set_items(self, items: list[tuple[str, str]]) -> None:
        while self._grid.count():
            widget = self._grid.takeAt(0).widget()
            if widget:
                widget.hide()  # Prevent ghost overlap before deletion
                widget.deleteLater()
        for col in range(self._columns):
            self._grid.setColumnStretch(col, 1)
        for i, (key, value) in enumerate(items):
            row, col = divmod(i, self._columns)
            cell = QWidget()
            cell.setMinimumWidth(0)
            cell_layout = QVBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            cell_layout.setSpacing(4)
            key_label = QLabel(key.upper())
            key_label.setObjectName("KeyLabel")
            key_label.setWordWrap(True)
            value_label = QLabel(value or "—")
            value_label.setObjectName("ValueLabel")
            value_label.setWordWrap(True)
            value_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            cell_layout.addWidget(key_label)
            cell_layout.addWidget(value_label)
            self._grid.addWidget(cell, row, col)


def make_hint(text: str, object_name: str = "HintLabel") -> QLabel:
    """Nhãn chú thích nhỏ, tự xuống dòng."""
    label = QLabel(text)
    label.setObjectName(object_name)
    label.setWordWrap(True)
    return label
