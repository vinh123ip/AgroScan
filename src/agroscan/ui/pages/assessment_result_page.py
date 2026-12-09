"""Assessment Result page — step 6: show system recommendation, retryable error & manual fallback handoff.

The inspector does not decide here. Submitting moves the session to
Pending Review so the station can continue with the next box (D-020, 3.3.5.7).
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QWidget

from agroscan.models.inspection_models import InspectionRecord
from agroscan.services.i18n import language_manager, tr
from agroscan.ui.components.page_layout import PageHeader, ScrollPage, SectionCard
from agroscan.ui.components.record_detail import RecordDetailWidget


class AssessmentResultPage(ScrollPage):

    submit_requested = Signal(object)   # InspectionRecord
    back_requested   = Signal()
    next_box_scanned = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__("AssessmentResultPage", parent)
        self._record: Optional[InspectionRecord] = None
        self._init_ui()
        language_manager().language_changed.connect(self.retranslate_ui)

    def _init_ui(self) -> None:
        self.header = PageHeader(tr("nav.page.assessment_result"))
        self.btn_back = QPushButton("← Back to Live")
        self.btn_back.setObjectName("SecondaryButton")
        self.btn_submit = QPushButton("Submit for Review →")
        self.btn_submit.setObjectName("PrimaryButton")
        for btn, min_w in ((self.btn_back, 132), (self.btn_submit, 168)):
            btn.setFixedHeight(40)
            btn.setMinimumWidth(min_w)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.header.add_action_widget(btn)
        self.body.addWidget(self.header)

        # Unified Recoverable Error & Manual Fallback Handoff Banner (3.3.5.7, US17)
        self.fallback_card = SectionCard(tr("handoff.error_banner_title"))
        self.fallback_error_label = QLabel("")
        self.fallback_error_label.setObjectName("InlineErrorLabel")
        self.fallback_error_label.setWordWrap(True)
        self.fallback_card.body.addWidget(self.fallback_error_label)

        reason_row = QHBoxLayout()
        reason_row.setSpacing(10)
        self.manual_reason_label = QLabel(tr("handoff.manual_reason_label"))
        self.manual_reason_label.setObjectName("InlineFormLabel")
        self.manual_reason_edit = QLineEdit()
        self.manual_reason_edit.setObjectName("FormField")
        self.manual_reason_edit.setMinimumWidth(0)
        self.manual_reason_edit.setPlaceholderText(tr("handoff.manual_reason_placeholder"))
        self.btn_retry_ai_back = QPushButton(tr("handoff.back_retry_btn"))
        self.btn_retry_ai_back.setObjectName("SecondaryButton")
        self.btn_retry_ai_back.setFixedHeight(36)
        self.btn_retry_ai_back.setCursor(Qt.CursorShape.PointingHandCursor)
        reason_row.addWidget(self.manual_reason_label)
        reason_row.addWidget(self.manual_reason_edit, 1)
        reason_row.addWidget(self.btn_retry_ai_back)
        self.fallback_card.body.addLayout(reason_row)
        self.fallback_card.setVisible(False)
        self.body.addWidget(self.fallback_card)

        self.detail = RecordDetailWidget()
        self.body.addWidget(self.detail)

        next_card = SectionCard("Next Box")
        self.next_scan_field = QLineEdit()
        self.next_scan_field.setObjectName("FormField")
        self.next_scan_field.setMinimumWidth(0)
        self.next_scan_field.setPlaceholderText(
            "Scan next box QR to submit this box and open the next one..."
        )
        next_card.body.addWidget(self.next_scan_field)
        self.error_label = QLabel("")
        self.error_label.setObjectName("InlineErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        next_card.body.addWidget(self.error_label)
        self.body.addWidget(next_card)
        self.body.addStretch()

        self.btn_back.clicked.connect(self.back_requested)
        self.btn_retry_ai_back.clicked.connect(self.back_requested)
        self.btn_submit.clicked.connect(self._on_submit)
        self.manual_reason_edit.textChanged.connect(self._on_manual_reason_changed)
        self.next_scan_field.returnPressed.connect(self._on_next_scanned)
        self.next_scan_field.textEdited.connect(lambda: self.error_label.setVisible(False))

    def retranslate_ui(self, _lang: str = "") -> None:
        self.header.set_text(tr("nav.page.assessment_result"))
        is_vi = language_manager().language == "vi"
        self.btn_back.setText("← Quay lại kiểm định" if is_vi else "← Back to Live")
        self.btn_submit.setText("Gửi phê duyệt →" if is_vi else "Submit for Review →")
        title_lbl = self.fallback_card.findChild(QLabel, "FormSectionTitle")
        if title_lbl is not None:
            title_lbl.setText(tr("handoff.error_banner_title").upper())
        self.manual_reason_label.setText(tr("handoff.manual_reason_label"))
        self.manual_reason_edit.setPlaceholderText(tr("handoff.manual_reason_placeholder"))
        self.btn_retry_ai_back.setText(tr("handoff.back_retry_btn"))

    def show_record(self, record: InspectionRecord, images: Optional[list[QImage]] = None) -> None:
        self._record = record
        self.detail.set_record(record, images)
        self.next_scan_field.clear()
        self.error_label.setVisible(False)
        err_text = record.retryable_error or ""
        if not err_text and record.deep_analysis is not None and record.deep_analysis.is_error and record.deep_analysis.error is not None:
            err_text = f"[{record.deep_analysis.error.code.value}] {record.deep_analysis.error.message}"
        has_fallback = bool(err_text or record.manual_fallback_reason.strip())
        self.fallback_card.setVisible(has_fallback)
        self.fallback_error_label.setText(f"⚠  {err_text}" if err_text else "")
        self.fallback_error_label.setVisible(bool(err_text))
        self.btn_retry_ai_back.setVisible(bool(err_text))
        self.manual_reason_edit.blockSignals(True)
        self.manual_reason_edit.setText(record.manual_fallback_reason)
        self.manual_reason_edit.blockSignals(False)

    def _on_manual_reason_changed(self, text: str) -> None:
        if self._record is not None:
            self._record.manual_fallback_reason = text.strip()

    def show_error(self, message: str) -> None:
        self.error_label.setText(f"⚠   {message}")
        self.error_label.setVisible(True)

    def _on_submit(self) -> None:
        if self._record is not None:
            self._record.manual_fallback_reason = self.manual_reason_edit.text().strip()
            self.submit_requested.emit(self._record)

    def _on_next_scanned(self) -> None:
        text = self.next_scan_field.text().strip()
        if text:
            self.next_scan_field.clear()
            self.next_box_scanned.emit(text)

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().showEvent(event)
        QTimer.singleShot(0, self.next_scan_field.setFocus)
