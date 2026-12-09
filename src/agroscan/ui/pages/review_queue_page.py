"""Review Queue page — step 7: independent review, attempt selection & RSA-PSS lot signing (3.4.5.8)."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from agroscan.models.inspection_models import (
    InspectionRecord,
    LotDecisionRecord,
    ReviewerDecision,
    ReviewRecord,
)
from agroscan.models.user_models import Role, User
from agroscan.services.i18n import language_manager, tr
from agroscan.services.mock_repository import MockRepository, requires_review_reason
from agroscan.services.signing_service import (
    TEST_CERTIFICATE_LABEL,
    ReviewerKeyBundle,
    ensure_local_reviewer_identity,
    generate_test_reviewer_identity,
)
from agroscan.ui.components.data_table import DataTable
from agroscan.ui.components.page_layout import PageHeader, SectionCard
from agroscan.ui.components.record_detail import RecordDetailWidget
from agroscan.ui.components.status_badge import StatusBadge, tone_of
from agroscan.ui.formatting import fmt_datetime


class _QueueRowCard(QFrame):
    """Two-line pending session card inside Review Queue table (never truncates box code)."""

    def __init__(
        self,
        box_code_text: str,
        meta_text: str,
        ai_text: str,
        ai_tone: str,
        selected: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("QueueItemCard")
        self.setProperty("selected", "true" if selected else "false")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        row = QHBoxLayout(self)
        row.setContentsMargins(10, 8, 10, 8)
        row.setSpacing(6)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        self.code_lbl = QLabel(box_code_text)
        self.code_lbl.setObjectName("QueueItemCode")
        self.meta_lbl = QLabel(meta_text)
        self.meta_lbl.setObjectName("QueueItemMeta")
        text_col.addWidget(self.code_lbl)
        text_col.addWidget(self.meta_lbl)
        row.addLayout(text_col, 1)

        self.pill = QLabel(ai_text)
        self.pill.setObjectName("QueueAiPill")
        self.pill.setProperty("tone", ai_tone)
        self.pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignVCenter)

    def set_selected(self, selected: bool) -> None:
        val = "true" if selected else "false"
        if self.property("selected") != val:
            self.setProperty("selected", val)
            self.style().unpolish(self)
            self.style().polish(self)
            self.code_lbl.style().unpolish(self.code_lbl)
            self.code_lbl.style().polish(self.code_lbl)


class ReviewQueuePage(QWidget):

    # Both panel footers (lot signing card / decision bar) share this height so their rules line up.
    _FOOTER_HEIGHT = 132

    review_submitted = Signal(object)   # InspectionRecord
    lot_signed = Signal(object)         # LotDecisionRecord

    def __init__(
        self, repo: MockRepository, user: User, parent: Optional[QWidget] = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ReviewQueuePage")
        self._repo = repo
        self._user = user
        self._local_bundle: Optional[ReviewerKeyBundle] = None
        self._queue_cards: list[_QueueRowCard] = []
        self._init_ui()
        self.refresh()

    def _init_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 20)
        root.setSpacing(12)
        self.header = PageHeader(tr("review.title"), tr("review.subtitle"), is_mock=False)
        root.addWidget(self.header)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("ReviewSplitter")
        splitter.setChildrenCollapsible(False)

        # ── Left column: 2-line queue cards + lot signing summary card ──
        list_panel = QFrame()
        list_panel.setObjectName("ReviewPanel")
        list_panel.setMinimumWidth(252)
        list_layout = QVBoxLayout(list_panel)
        list_layout.setContentsMargins(0, 0, 0, 0)
        list_layout.setSpacing(0)
        list_header = QFrame()
        list_header.setObjectName("ReviewPanelHeader")
        list_header.setFixedHeight(42)
        list_header_row = QHBoxLayout(list_header)
        list_header_row.setContentsMargins(16, 8, 16, 4)
        self.count_label = QLabel("")
        self.count_label.setObjectName("FormSectionTitle")
        list_header_row.addWidget(self.count_label)
        list_layout.addWidget(list_header)

        self.queue_table = DataTable([tr("review.col_box"), tr("review.col_product"), tr("review.col_ai")])
        self.queue_table.setProperty("panelTable", True)
        self.queue_table.setAlternatingRowColors(False)
        self.queue_table.horizontalHeader().setVisible(False)
        self.queue_table.setColumnHidden(1, True)
        self.queue_table.setColumnHidden(2, True)
        self.queue_table.verticalHeader().setDefaultSectionSize(64)
        self.queue_table.setMinimumHeight(180)
        header = self.queue_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        list_layout.addWidget(self.queue_table, 1)

        self.lot_mini_card = QFrame()
        self.lot_mini_card.setObjectName("ReviewPanelFooter")
        mini = QVBoxLayout(self.lot_mini_card)
        mini.setContentsMargins(16, 12, 16, 14)
        self.lot_mini_card.setFixedHeight(self._FOOTER_HEIGHT)
        mini.setSpacing(6)
        mini_head = QHBoxLayout()
        self.lot_mini_title = QLabel(tr("review.lot_mini_title"))
        self.lot_mini_title.setObjectName("InlineFormLabel")
        self.lot_mini_badge = StatusBadge()
        self.lot_mini_badge.set_tone("neutral", tr("review.lot_unsigned_short"))
        mini_head.addWidget(self.lot_mini_title, 1)
        mini_head.addWidget(self.lot_mini_badge)
        mini.addLayout(mini_head)
        self.lot_mini_hint = QLabel("")
        self.lot_mini_hint.setObjectName("HintLabel")
        self.lot_mini_hint.setWordWrap(True)
        mini.addWidget(self.lot_mini_hint)
        self.btn_open_lot = QPushButton(tr("review.lot_open_btn"))
        self.btn_open_lot.setObjectName("SecondaryButton")
        self.btn_open_lot.setFixedHeight(42)
        self.btn_open_lot.setCursor(Qt.CursorShape.PointingHandCursor)
        mini.addStretch(1)                      # button sits at the bottom, level with Pass / Fail
        mini.addWidget(self.btn_open_lot)
        list_layout.addWidget(self.lot_mini_card)
        splitter.addWidget(list_panel)

        # ── Right column: scrollable detail + decision bar pinned at the bottom ──
        right_panel = QFrame()
        right_panel.setObjectName("ReviewPanel")
        right_panel.setMinimumWidth(340)
        right = QVBoxLayout(right_panel)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)

        self.empty_label = QLabel(tr("review.empty"))
        self.empty_label.setObjectName("PageSubtitle")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        right.addWidget(self.empty_label, 1)

        self.detail = RecordDetailWidget(role=self._user.role, compact=True)
        right.addWidget(self.detail, 1)

        # Box-level decision bar (always visible; Pass / Fail / Re-inspect)
        self.decision_card = QFrame()
        self.decision_card.setObjectName("DecisionBar")
        bar = QVBoxLayout(self.decision_card)
        bar.setContentsMargins(16, 12, 16, 14)
        self.decision_card.setMinimumHeight(self._FOOTER_HEIGHT)
        bar.setSpacing(8)

        # Authoritative attempt choice (shown only when multiple reviewed versions exist for the box)
        self.attempt_section = QWidget()
        att_layout = QVBoxLayout(self.attempt_section)
        att_layout.setContentsMargins(0, 0, 0, 0)
        att_layout.setSpacing(6)
        self.attempt_title = QLabel(tr("review.attempt_card"))
        self.attempt_title.setObjectName("InlineFormLabel")
        att_layout.addWidget(self.attempt_title)
        att_row = QHBoxLayout()
        att_row.setSpacing(8)
        self.attempt_combo = QComboBox()
        self.attempt_combo.setObjectName("FormCombo")
        self.attempt_reason_field = QLineEdit()
        self.attempt_reason_field.setObjectName("FormField")
        self.attempt_reason_field.setPlaceholderText(tr("review.attempt_reason_placeholder"))
        self.btn_select_attempt = QPushButton(tr("review.attempt_apply_btn"))
        self.btn_select_attempt.setObjectName("SecondaryButton")
        self.btn_select_attempt.setFixedHeight(36)
        self.btn_select_attempt.setCursor(Qt.CursorShape.PointingHandCursor)
        att_row.addWidget(self.attempt_combo, 1)
        att_row.addWidget(self.attempt_reason_field, 2)
        att_row.addWidget(self.btn_select_attempt)
        att_layout.addLayout(att_row)
        self.attempt_section.setVisible(False)
        bar.addWidget(self.attempt_section)

        self.notes_field = QPlainTextEdit()
        self.notes_field.setObjectName("NotesField")
        self.notes_field.setPlaceholderText(tr("review.reason_placeholder"))
        self.notes_field.setFixedHeight(56)
        bar.addWidget(self.notes_field)

        self.decision_error_label = QLabel("")
        self.decision_error_label.setObjectName("InlineErrorLabel")
        self.decision_error_label.setWordWrap(True)
        self.decision_error_label.setVisible(False)
        bar.addWidget(self.decision_error_label)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        self._decision_buttons: dict[ReviewerDecision, QPushButton] = {}
        self._decision_shortcuts: dict[ReviewerDecision, str] = {
            ReviewerDecision.PASS: "Ctrl+1",
            ReviewerDecision.FAIL: "Ctrl+2",
            ReviewerDecision.RE_INSPECT: "Ctrl+3",
        }
        for decision, name in (
            (ReviewerDecision.PASS,       "PassButton"),
            (ReviewerDecision.FAIL,       "DangerButton"),
            (ReviewerDecision.RE_INSPECT, "SecondaryButton"),
        ):
            lbl = tr(f"decision.{decision.value}")
            sc = self._decision_shortcuts[decision]
            btn = QPushButton(lbl)
            btn.setObjectName(name)
            btn.setFixedHeight(40)
            btn.setToolTip(f"{lbl} ({sc})")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, d=decision: self._on_decide(d))
            buttons.addWidget(btn, 1)
            self._decision_buttons[decision] = btn
        bar.addLayout(buttons)
        right.addWidget(self.decision_card)

        splitter.addWidget(right_panel)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([258, 860])
        splitter.setHandleWidth(12)
        root.addWidget(splitter, 1)

        self._build_lot_dialog()

        self.queue_table.itemSelectionChanged.connect(self._on_selection_changed)
        self.detail.note_added.connect(self._on_note_added)
        self.notes_field.textChanged.connect(lambda: self.decision_error_label.setVisible(False))
        self.btn_select_attempt.clicked.connect(self._on_select_authoritative_attempt_clicked)
        self.btn_open_lot.clicked.connect(self.open_lot_dialog)
        self.lot_sign_combo.currentIndexChanged.connect(lambda _: self._refresh_selected_lot_status())
        self.btn_sign_lot.clicked.connect(self._on_sign_lot_clicked)
        self.lot_signed.connect(lambda _d: self._refresh_lot_mini())

        # Station Usability keyboard shortcuts (3.4.6.2)
        self._sc_pass = QShortcut(QKeySequence("Ctrl+1"), self)
        self._sc_fail = QShortcut(QKeySequence("Ctrl+2"), self)
        self._sc_re = QShortcut(QKeySequence("Ctrl+3"), self)
        self._sc_pass.activated.connect(lambda: self._on_decide(ReviewerDecision.PASS))
        self._sc_fail.activated.connect(lambda: self._on_decide(ReviewerDecision.FAIL))
        self._sc_re.activated.connect(lambda: self._on_decide(ReviewerDecision.RE_INSPECT))
        language_manager().language_changed.connect(self.retranslate_ui)

    def _build_lot_dialog(self) -> None:
        """Lot finalization & RSA-PSS signature (3.4.5.8) lives in its own dialog, opened from the lot card."""
        self.lot_dialog = QDialog(self)
        self.lot_dialog.setObjectName("LotSigningDialog")
        self.lot_dialog.setWindowTitle(tr("review.lot_dialog_title"))
        self.lot_dialog.setMinimumWidth(640)
        dialog_layout = QVBoxLayout(self.lot_dialog)
        dialog_layout.setContentsMargins(16, 16, 16, 16)

        self.lot_sign_card = SectionCard(tr("review.lot_sign_card"))

        cert_row = QHBoxLayout()
        cert_row.setSpacing(8)
        self.test_cert_badge = StatusBadge()
        self.test_cert_badge.set_tone("warning", TEST_CERTIFICATE_LABEL)
        self.verify_status_badge = StatusBadge()
        self.verify_status_badge.set_tone("neutral", tr("review.verify_unsigned"))
        cert_row.addWidget(self.test_cert_badge)
        cert_row.addWidget(self.verify_status_badge)
        cert_row.addStretch()
        self.lot_sign_card.body.addLayout(cert_row)

        lot_row = QHBoxLayout()
        lot_row.setSpacing(10)
        self.lot_select_label = QLabel(tr("review.lot_select_label"))
        self.lot_select_label.setObjectName("InlineFormLabel")
        self.lot_sign_combo = QComboBox()
        self.lot_sign_combo.setObjectName("FormCombo")
        self.lot_sign_combo.setMinimumWidth(140)
        lot_row.addWidget(self.lot_select_label)
        lot_row.addWidget(self.lot_sign_combo, 1)
        self.lot_sign_card.body.addLayout(lot_row)

        self.lot_facts_label = QLabel("")
        self.lot_facts_label.setObjectName("HintLabel")
        self.lot_facts_label.setWordWrap(True)
        self.lot_sign_card.body.addWidget(self.lot_facts_label)

        sign_opts = QHBoxLayout()
        sign_opts.setSpacing(10)
        self.lot_outcome_label = QLabel(tr("review.lot_outcome_label"))
        self.lot_outcome_label.setObjectName("InlineFormLabel")
        self.lot_outcome_combo = QComboBox()
        self.lot_outcome_combo.setObjectName("FormCombo")
        self.lot_outcome_combo.addItem(tr("review.lot_outcome_approve"), userData="approve")
        self.lot_outcome_combo.addItem(tr("review.lot_outcome_reject"), userData="reject")
        self.lot_cert_label = QLabel(tr("review.lot_cert_label"))
        self.lot_cert_label.setObjectName("InlineFormLabel")
        self.lot_cert_combo = QComboBox()
        self.lot_cert_combo.setObjectName("FormCombo")
        self.lot_cert_combo.addItem(tr("review.lot_cert_valid"), userData="valid")
        self.lot_cert_combo.addItem(tr("review.lot_cert_invalid"), userData="invalid")
        sign_opts.addWidget(self.lot_outcome_label)
        sign_opts.addWidget(self.lot_outcome_combo, 1)
        sign_opts.addWidget(self.lot_cert_label)
        sign_opts.addWidget(self.lot_cert_combo, 1)
        self.lot_sign_card.body.addLayout(sign_opts)

        self.lot_reason_field = QLineEdit()
        self.lot_reason_field.setObjectName("FormField")
        self.lot_reason_field.setPlaceholderText(tr("review.lot_reason_placeholder"))
        self.lot_sign_card.body.addWidget(self.lot_reason_field)

        sign_action_row = QHBoxLayout()
        self.lot_status_label = QLabel("")
        self.lot_status_label.setObjectName("HintLabel")
        self.lot_status_label.setWordWrap(True)
        self.btn_sign_lot = QPushButton(tr("review.lot_sign_btn"))
        self.btn_sign_lot.setObjectName("PrimaryButton")
        self.btn_sign_lot.setFixedHeight(40)
        self.btn_sign_lot.setCursor(Qt.CursorShape.PointingHandCursor)
        sign_action_row.addWidget(self.lot_status_label, 1)
        sign_action_row.addWidget(self.btn_sign_lot)
        self.lot_sign_card.body.addLayout(sign_action_row)

        dialog_layout.addWidget(self.lot_sign_card)

    def open_lot_dialog(self) -> None:
        """Open the lot signing dialog, pre-selecting the lot of the box currently under review."""
        self._select_lot_of_current_record()
        self._refresh_selected_lot_status()
        self.lot_dialog.exec()
        self._refresh_lot_mini()

    def _select_lot_of_current_record(self) -> None:
        record: Optional[InspectionRecord] = self.queue_table.selected_payload()
        if record is None:
            return
        key = (record.session.order.order_code, record.session.order.lot_code or "LOT-01")
        for idx in range(self.lot_sign_combo.count()):
            data = self.lot_sign_combo.itemData(idx)
            if data is not None and tuple(data) == key:
                self.lot_sign_combo.setCurrentIndex(idx)
                break

    def _refresh_lot_mini(self) -> None:
        record: Optional[InspectionRecord] = self.queue_table.selected_payload()
        self.lot_mini_card.setVisible(True)
        if record is None:
            self.lot_mini_hint.setText("")
            self.lot_mini_badge.set_tone("neutral", tr("review.lot_unsigned_short"))
            return
        order = record.session.order
        lot_code = order.lot_code or "LOT-01"
        summaries = (
            self._repo.sample_progress() if hasattr(self._repo, "sample_progress") else self._repo.order_summaries()
        )
        summary = next(
            (s for s in summaries if s.order.order_code == order.order_code and (s.order.lot_code or "LOT-01") == lot_code),
            None,
        )
        done, total = (summary.passed + summary.failed, summary.sample_size) if summary else (0, 0)
        self.lot_mini_hint.setText(
            tr("review.lot_card_hint", lot=f"{order.order_code} / {lot_code}", done=done, total=total)
        )
        decisions = (
            self._repo.list_lot_decisions(order_code=order.order_code, lot_code=lot_code)
            if hasattr(self._repo, "list_lot_decisions") else []
        )
        latest = decisions[0] if decisions else None
        if latest is None:
            self.lot_mini_badge.set_tone("neutral", tr("review.lot_unsigned_short"))
        elif latest.verified:
            self.lot_mini_badge.set_tone("good", f"v{latest.version} {latest.outcome}")
        else:
            self.lot_mini_badge.set_tone("critical", tr("review.verify_failed"))

    def retranslate_ui(self, _lang: str = "") -> None:
        self.header.set_text(tr("review.title"), tr("review.subtitle"))
        self.empty_label.setText(tr("review.empty"))
        self.notes_field.setPlaceholderText(tr("review.reason_placeholder"))
        self.queue_table.setHorizontalHeaderLabels(
            [tr("review.col_box"), tr("review.col_product"), tr("review.col_ai")]
        )
        title_lbl = self.lot_sign_card.findChild(QLabel, "FormSectionTitle")
        if title_lbl is not None:
            title_lbl.setText(tr("review.lot_sign_card").upper())
        self.lot_mini_title.setText(tr("review.lot_mini_title"))
        self.btn_open_lot.setText(tr("review.lot_open_btn"))
        self.lot_dialog.setWindowTitle(tr("review.lot_dialog_title"))
        for decision, btn in self._decision_buttons.items():
            lbl = tr(f"decision.{decision.value}")
            sc = self._decision_shortcuts[decision]
            btn.setText(lbl)
            btn.setToolTip(f"{lbl} ({sc})")
        self.attempt_title.setText(tr("review.attempt_card"))
        self.attempt_reason_field.setPlaceholderText(tr("review.attempt_reason_placeholder"))
        self.btn_select_attempt.setText(tr("review.attempt_apply_btn"))
        self.lot_select_label.setText(tr("review.lot_select_label"))
        self.lot_outcome_label.setText(tr("review.lot_outcome_label"))
        self.lot_outcome_combo.setItemText(0, tr("review.lot_outcome_approve"))
        self.lot_outcome_combo.setItemText(1, tr("review.lot_outcome_reject"))
        self.lot_cert_label.setText(tr("review.lot_cert_label"))
        self.lot_cert_combo.setItemText(0, tr("review.lot_cert_valid"))
        self.lot_cert_combo.setItemText(1, tr("review.lot_cert_invalid"))
        self.lot_reason_field.setPlaceholderText(tr("review.lot_reason_placeholder"))
        self.btn_sign_lot.setText(tr("review.lot_sign_btn"))
        self.test_cert_badge.set_tone("warning", TEST_CERTIFICATE_LABEL)
        self.count_label.setText(tr("review.pending_count", n=self.queue_table.rowCount()))
        self._refresh_selected_lot_status()
        self._refresh_lot_mini()

    def refresh(self) -> None:
        pending = self._repo.pending_records()
        self.count_label.setText(tr("review.pending_count", n=len(pending)))
        self._queue_cards.clear()
        self.queue_table.set_rows([
            [
                r.session.box_code.text,
                r.session.product.name,
                r.assessment.recommendation.value,
            ]
            for r in pending
        ], pending)
        tone_colors = {"good": "#059669", "critical": "#DC2626", "warning": "#B45309"}
        for row, r in enumerate(pending):
            box_item = self.queue_table.item(row, 0)
            if box_item is not None:
                # Hide underlying plain text so custom 2-line card renders cleanly without ghost text
                box_item.setForeground(QColor(0, 0, 0, 0))
                box_item.setToolTip(
                    f"{r.session.box_code.text} · {r.session.inspector} · {fmt_datetime(r.session.started_at)}"
                )
            ai_tone = tone_of(r.assessment.recommendation)
            ai_item = self.queue_table.item(row, 2)
            color = tone_colors.get(ai_tone)
            if ai_item is not None and color:
                ai_item.setForeground(QColor(color))

            time_short = r.session.started_at.strftime("%H:%M")
            card = _QueueRowCard(
                box_code_text=r.session.box_code.text,
                meta_text=f"{r.session.product.name} · {time_short}",
                ai_text=tr(f"rec.{r.assessment.recommendation.value}"),
                ai_tone=ai_tone,
                selected=(row == 0),
                parent=self.queue_table,
            )
            holder = QWidget()
            h_lay = QVBoxLayout(holder)
            h_lay.setContentsMargins(6, 3, 6, 3)
            h_lay.addWidget(card)
            self.queue_table.setCellWidget(row, 0, holder)
            self._queue_cards.append(card)
        if pending:
            self.queue_table.selectRow(0)
        self._on_selection_changed()
        self._refresh_lot_selector()

    def _on_selection_changed(self) -> None:
        sel_row = self.queue_table.currentRow()
        for idx, card in enumerate(self._queue_cards):
            card.set_selected(idx == sel_row)
        record: Optional[InspectionRecord] = self.queue_table.selected_payload()
        has_record = record is not None
        self.empty_label.setVisible(not has_record)
        self.detail.setVisible(has_record)
        self.decision_card.setVisible(has_record)
        self.notes_field.clear()
        self.decision_error_label.setVisible(False)
        if record:
            versions = self._repo.box_versions(record.session.box_code)
            self.detail.set_record(record, versions=versions)
            reviewed_versions = [
                v for v in versions
                if v.review is not None and v.review.decision in (ReviewerDecision.PASS, ReviewerDecision.FAIL)
            ]
            self.attempt_combo.clear()
            for v in reviewed_versions:
                self.attempt_combo.addItem(
                    f"v{v.version} · {v.session_id} ({v.review.decision.value})",
                    userData=v.session_id,
                )
            self.attempt_section.setVisible(bool(reviewed_versions))
            self.attempt_reason_field.clear()
        self._refresh_lot_mini()

    def _refresh_lot_selector(self) -> None:
        current = self.lot_sign_combo.currentData()
        self.lot_sign_combo.blockSignals(True)
        self.lot_sign_combo.clear()
        summaries = (
            self._repo.sample_progress()
            if hasattr(self._repo, "sample_progress")
            else self._repo.order_summaries()
        )
        for s in summaries:
            o = s.order
            lot_tag = o.lot_code or "LOT-01"
            signed_tag = f" [Signed v{o.decision_version}: {o.lot_outcome}]" if o.lot_outcome else " [Pending]"
            label = f"{o.order_code} / {lot_tag} — {o.product.name} ({s.passed + s.failed}/{s.sample_size}){signed_tag}"
            self.lot_sign_combo.addItem(label, userData=(o.order_code, lot_tag))
        idx = self.lot_sign_combo.findData(current)
        self.lot_sign_combo.setCurrentIndex(max(0, idx))
        self.lot_sign_combo.blockSignals(False)
        self._refresh_selected_lot_status()

    def _refresh_selected_lot_status(self) -> None:
        data = self.lot_sign_combo.currentData()
        if not data:
            self.lot_facts_label.setText("")
            self.verify_status_badge.set_tone("neutral", tr("review.verify_unsigned"))
            return
        order_code, lot_code = data
        summaries = (
            self._repo.sample_progress()
            if hasattr(self._repo, "sample_progress")
            else self._repo.order_summaries()
        )
        summary = next(
            (s for s in summaries if s.order.order_code == order_code and (s.order.lot_code or "LOT-01") == lot_code),
            None,
        )
        decisions: list[LotDecisionRecord] = (
            self._repo.list_lot_decisions(order_code=order_code, lot_code=lot_code)
            if hasattr(self._repo, "list_lot_decisions")
            else []
        )
        latest = decisions[0] if decisions else None
        if summary is not None:
            rec = "reject" if summary.failed >= 1 else "approve"
            facts = (
                f"N={summary.order.total_boxes} · n={summary.sample_size} · "
                f"Reviewed={summary.passed + summary.failed} (Pass={summary.passed}, d={summary.failed}) · "
                f"Sampling Rec: {summary.order.sampling_recommendation or rec.upper()}"
            )
            if latest is not None:
                facts += (
                    f"  |  Latest Signed: v{latest.version} {latest.outcome.upper()} by {latest.signer}"
                    + (f" (Override: {latest.override_reason})" if latest.override_reason else "")
                )
            self.lot_facts_label.setText(facts)
        if latest is None:
            self.verify_status_badge.set_tone("neutral", tr("review.verify_unsigned"))
        elif latest.verified:
            self.verify_status_badge.set_tone("good", tr("review.verify_verified"))
        else:
            self.verify_status_badge.set_tone("critical", tr("review.verify_failed"))

    def _ensure_reviewer_bundle(self) -> ReviewerKeyBundle:
        if self._local_bundle is None or self._local_bundle.username != self._user.username.lower():
            self._local_bundle = ensure_local_reviewer_identity(self._user.username)
        if hasattr(self._repo, "enroll_reviewer_certificate"):
            try:
                self._repo.enroll_reviewer_certificate(
                    "admin",
                    self._user.username,
                    self._local_bundle.certificate_der,
                    self._local_bundle.valid_from,
                    self._local_bundle.valid_until,
                    status="active",
                )
            except ValueError:
                pass
        return self._local_bundle

    def select_authoritative_attempt(self, session_id: str, reason: str) -> dict[str, object]:
        """Programmatic / UI helper to record an authoritative attempt with mandatory reason."""
        record: Optional[InspectionRecord] = self.queue_table.selected_payload()
        if record is None:
            raise ValueError("No box selected.")
        if not reason.strip():
            raise ValueError("A non-empty reason is required when selecting an authoritative attempt.")
        if not hasattr(self._repo, "select_authoritative_attempt"):
            raise ValueError("Repository does not support authoritative attempt selection.")
        return self._repo.select_authoritative_attempt(
            record.session.box_code, session_id, self._user.username, reason.strip()
        )

    def _on_select_authoritative_attempt_clicked(self) -> None:
        session_id = self.attempt_combo.currentData()
        reason = self.attempt_reason_field.text().strip()
        if not session_id:
            return
        try:
            self.select_authoritative_attempt(str(session_id), reason)
        except ValueError as exc:
            self.decision_error_label.setText(f"⚠  {exc}")
            self.decision_error_label.setVisible(True)
            return
        self.decision_error_label.setVisible(False)
        self.attempt_reason_field.clear()
        self.lot_status_label.setText(f"✔  Authoritative attempt {session_id} recorded.")

    def sign_selected_lot(
        self,
        outcome: Optional[str] = None,
        reason: Optional[str] = None,
        *,
        invalid_cert: Optional[bool] = None,
        bundle: Optional[ReviewerKeyBundle] = None,
    ) -> LotDecisionRecord:
        """Sign and verify the currently selected lot decision (3.4.5.8)."""
        data = self.lot_sign_combo.currentData()
        if not data:
            raise ValueError("Select a lot before signing.")
        order_code, lot_code = data
        chosen_outcome = outcome if outcome is not None else str(self.lot_outcome_combo.currentData() or "approve")
        chosen_reason = (reason if reason is not None else self.lot_reason_field.text()).strip()
        if not chosen_reason:
            raise ValueError("A non-empty reason is required to sign a final lot decision.")
        use_invalid = (
            invalid_cert
            if invalid_cert is not None
            else (self.lot_cert_combo.currentData() == "invalid")
        )
        if use_invalid:
            bad = generate_test_reviewer_identity(f"untrusted_{self._user.username}", expired=True)
            key_pem, cert_der = bad.private_key_pem, bad.certificate_der
        else:
            active = bundle or self._ensure_reviewer_bundle()
            key_pem, cert_der = active.private_key_pem, active.certificate_der

        decision = self._repo.sign_lot_decision(
            order_code,
            self._user.username,
            chosen_outcome,
            chosen_reason,
            key_pem,
            cert_der,
            lot_code=lot_code,
        )
        self.lot_reason_field.clear()
        self.lot_status_label.setText(
            f"✔  Signed {decision.order_code}/{decision.lot_code} v{decision.version} "
            f"({decision.outcome.upper()}) — {decision.verification_detail}"
        )
        self._refresh_lot_selector()
        self.lot_signed.emit(decision)
        return decision

    def _on_sign_lot_clicked(self) -> None:
        try:
            self.sign_selected_lot()
        except ValueError as exc:
            self.verify_status_badge.set_tone("critical", tr("review.verify_failed"))
            self.lot_status_label.setText(f"⚠  {exc}")

    def _on_note_added(self, session_id: str, text: str) -> None:
        if self._user.role is not Role.REVIEWER:
            return
        try:
            self._repo.add_attributed_note(session_id, self._user.username, self._user.role.value, text)
        except ValueError as exc:
            QMessageBox.warning(self, "Review note could not be saved", str(exc))
            return
        record: Optional[InspectionRecord] = self.queue_table.selected_payload()
        if record is not None:
            versions = self._repo.box_versions(record.session.box_code)
            updated = next((r for r in versions if r.session_id == session_id), record)
            self.detail.set_record(updated, versions=versions)

    def _on_decide(self, decision: ReviewerDecision) -> None:
        record: Optional[InspectionRecord] = self.queue_table.selected_payload()
        if record is None:
            return
        notes = self.notes_field.toPlainText().strip()
        if requires_review_reason(record, decision) and not notes:
            self.decision_error_label.setText(f"⚠  {tr('review.reason_required')}")
            self.decision_error_label.setVisible(True)
            self.notes_field.setFocus()
            return
        try:
            self._repo.apply_review(record, ReviewRecord(decision, self._user.username, notes))
        except ValueError as exc:
            self.decision_error_label.setText(f"⚠  {exc}")
            self.decision_error_label.setVisible(True)
            return
        self.decision_error_label.setVisible(False)
        self.review_submitted.emit(record)
        self.refresh()

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        self.refresh()
        super().showEvent(event)
