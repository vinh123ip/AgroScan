"""Versioned History Explorer, Audit Detail & Attributed Notes Page (3.4.4.2, 3.4.5.9)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Optional, Union

from PySide6.QtCore import QDate, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QWidget,
)

from agroscan.models.inspection_models import InspectionRecord, SessionStatus
from agroscan.models.user_models import Role, User
from agroscan.services.app_settings import AppSettings
from agroscan.services.i18n import language_manager, tr
from agroscan.services.mock_repository import MockRepository
try:
    from agroscan.services.pdf_report_service import (
        DEFAULT_EXPORTS_DIR,
        export_inspection_record_pdf,
    )
except ImportError:
    DEFAULT_EXPORTS_DIR = Path.cwd() / "exports"
    export_inspection_record_pdf = None  # type: ignore[assignment]
from agroscan.ui.components.data_table import DataTable
from agroscan.ui.components.page_layout import PageHeader, ScrollPage, SectionCard, make_hint
from agroscan.ui.components.record_detail import RecordDetailWidget
from agroscan.ui.formatting import final_result_text, fmt_datetime, fmt_status
from agroscan.ui.theme import theme_manager


class InspectionHistoryPage(ScrollPage):
    """Vertical scrollable history explorer with Versioned History, Date/Outcome filters,
    Audit Trail timeline, and interactive Attributed Notes.
    """

    certificate_exported = Signal(str)  # exported PDF path

    def __init__(
        self,
        repo: MockRepository,
        settings: Optional[AppSettings] = None,
        current_user: Optional[User] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__("InspectionHistoryPage", parent)
        self._repo = repo
        self._settings = settings or AppSettings()
        self._current_user = current_user
        self._records: list[InspectionRecord] = []
        self._displayed_record: Optional[InspectionRecord] = None
        self._filter_stacked: Optional[bool] = None
        self._init_ui()
        self._sync_filter_layout(force=True)
        language_manager().language_changed.connect(self.retranslate_ui)
        theme_manager().theme_changed.connect(self._apply_outcome_colors)
        self.refresh()

    def _init_ui(self) -> None:
        self.header = PageHeader(tr("history.title"), tr("history.subtitle"), is_mock=False)
        self.btn_export_cert = QPushButton(tr("history.export_cert"))
        self.btn_export_cert.setObjectName("PrimaryButton")
        self.btn_export_cert.setFixedHeight(38)
        self.btn_export_cert.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header.add_action_widget(self.btn_export_cert)
        self.btn_export_cert.setVisible(export_inspection_record_pdf is not None)
        self.body.addWidget(self.header)

        # 1. Clean 2-Row Search & Filter Card (3.4.5.9)
        self.filter_card = SectionCard()

        row1 = QHBoxLayout()
        row1.setSpacing(10)
        self.search_field = QLineEdit()
        self.search_field.setObjectName("FormField")
        self.search_field.setFixedHeight(38)
        self.search_field.setMinimumWidth(0)
        self.search_field.setPlaceholderText(tr("history.search_placeholder"))
        row1.addWidget(self.search_field, 2)

        self.product_combo = QComboBox()
        self.product_combo.setObjectName("FormCombo")
        self.status_combo = QComboBox()
        self.status_combo.setObjectName("FormCombo")
        self.status_combo.addItem(tr("history.all_statuses"), userData=None)
        for st in SessionStatus:
            self.status_combo.addItem(fmt_status(st.value), userData=st)

        self.outcome_combo = QComboBox()
        self.outcome_combo.setObjectName("FormCombo")
        self.outcome_combo.addItem(tr("history.all_outcomes"), userData=None)
        for outcome_val in ("Pass", "Fail", "Re-inspect", "Needs Review"):
            self.outcome_combo.addItem(outcome_val, userData=outcome_val)

        for combo in (self.product_combo, self.status_combo, self.outcome_combo):
            combo.setFixedHeight(38)
            combo.setMinimumWidth(80)
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
            combo.setMinimumContentsLength(5)
            row1.addWidget(combo, 1)
        self.filter_card.body.addLayout(row1)

        self._row2_grid = QGridLayout()
        self._row2_grid.setContentsMargins(0, 0, 0, 0)
        self._row2_grid.setHorizontalSpacing(10)
        self._row2_grid.setVerticalSpacing(8)

        self.view_mode_combo = QComboBox()
        self.view_mode_combo.setObjectName("FormCombo")
        self.view_mode_combo.setFixedHeight(38)
        self.view_mode_combo.setMinimumWidth(140)
        self.view_mode_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.view_mode_combo.setMinimumContentsLength(12)
        self.view_mode_combo.addItem(tr("history.view.all"), userData="all")
        self.view_mode_combo.addItem(tr("history.view.grouped"), userData="grouped")

        self._date_group = QWidget()
        self._date_group.setMinimumWidth(0)
        date_row = QHBoxLayout(self._date_group)
        date_row.setContentsMargins(0, 0, 0, 0)
        date_row.setSpacing(8)

        self.date_filter_check = QCheckBox(tr("history.date_filter"))
        self.date_filter_check.setChecked(False)
        date_row.addWidget(self.date_filter_check)

        self.start_date_edit = QDateEdit()
        self.start_date_edit.setObjectName("FormField")
        self.start_date_edit.setFixedHeight(38)
        self.start_date_edit.setCalendarPopup(True)
        self.start_date_edit.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.start_date_edit.setDisplayFormat("yyyy-MM-dd")
        self.start_date_edit.setDate(QDate.currentDate().addDays(-14))
        self.start_date_edit.setEnabled(False)
        date_row.addWidget(self.start_date_edit)

        self.end_date_edit = QDateEdit()
        self.end_date_edit.setObjectName("FormField")
        self.end_date_edit.setFixedHeight(38)
        self.end_date_edit.setCalendarPopup(True)
        self.end_date_edit.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.end_date_edit.setDisplayFormat("yyyy-MM-dd")
        self.end_date_edit.setDate(QDate.currentDate())
        self.end_date_edit.setEnabled(False)
        date_row.addWidget(self.end_date_edit)

        self.btn_clear = QPushButton(tr("history.reset"))
        self.btn_clear.setObjectName("SecondaryButton")
        self.btn_clear.setFixedHeight(38)
        self.btn_clear.setCursor(Qt.CursorShape.PointingHandCursor)
        date_row.addWidget(self.btn_clear)

        self.filter_card.body.addLayout(self._row2_grid)

        self.notice_label = QLabel("")
        self.notice_label.setObjectName("HintLabel")
        self.notice_label.setWordWrap(True)
        self.notice_label.setMinimumWidth(0)
        self.notice_label.setVisible(False)
        self.filter_card.body.addWidget(self.notice_label)
        self.body.addWidget(self.filter_card)

        # 2. Full-width Sessions Table Card
        self.sessions_card = SectionCard()
        self.count_label = QLabel("0 SESSIONS")
        self.count_label.setObjectName("FormSectionTitle")
        self.scroll_hint_label = make_hint("")
        self.scroll_hint_label.setVisible(False)
        self.sessions_card.body.addWidget(self.count_label)

        self.history_table = DataTable(self._table_headers())
        self.history_table.setAlternatingRowColors(False)
        h_header = self.history_table.horizontalHeader()
        h_header.setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
        self.history_table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.history_table.setWordWrap(False)
        self.history_table.setMinimumWidth(0)
        h_header.setStretchLastSection(False)
        for col in range(7):
            h_header.setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
        self._sync_table_column_widths()
        self.sessions_card.body.addWidget(self.history_table)
        self.body.addWidget(self.sessions_card)

        # 3. Full-width Selected Session Detail below the table
        self.empty_label = QLabel(tr("history.empty"))
        self.empty_label.setObjectName("PageSubtitle")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.body.addWidget(self.empty_label)

        self.detail_widget = RecordDetailWidget(role=self._current_user.role if self._current_user else None)
        self.body.addWidget(self.detail_widget)

        # 4. Role-scoped Audit Log Explorer (3.4.5.7 / US28: Admin & Reviewer only)
        self.audit_explorer_card = SectionCard(tr("history.audit.title"))
        audit_row1 = QHBoxLayout()
        audit_row1.setSpacing(10)
        self.audit_actor_edit = QLineEdit()
        self.audit_actor_edit.setObjectName("FormField")
        self.audit_actor_edit.setMinimumWidth(0)
        self.audit_actor_edit.setPlaceholderText(tr("history.audit.actor_placeholder"))
        audit_row1.addWidget(self.audit_actor_edit, 1)

        self.audit_lot_edit = QLineEdit()
        self.audit_lot_edit.setObjectName("FormField")
        self.audit_lot_edit.setMinimumWidth(0)
        self.audit_lot_edit.setPlaceholderText(tr("history.audit.lot_placeholder"))
        audit_row1.addWidget(self.audit_lot_edit, 1)

        self.audit_action_edit = QLineEdit()
        self.audit_action_edit.setObjectName("FormField")
        self.audit_action_edit.setMinimumWidth(0)
        self.audit_action_edit.setPlaceholderText(tr("history.audit.action_placeholder"))
        audit_row1.addWidget(self.audit_action_edit, 1)
        self.audit_explorer_card.body.addLayout(audit_row1)

        audit_row2 = QHBoxLayout()
        audit_row2.setSpacing(10)
        self.audit_date_check = QCheckBox(tr("history.audit.date_filter"))
        self.audit_date_check.setChecked(False)
        audit_row2.addWidget(self.audit_date_check)

        self.audit_start_date = QDateEdit()
        self.audit_start_date.setObjectName("FormField")
        self.audit_start_date.setCalendarPopup(True)
        self.audit_start_date.setDisplayFormat("yyyy-MM-dd")
        self.audit_start_date.setDate(QDate.currentDate().addDays(-14))
        self.audit_start_date.setEnabled(False)
        audit_row2.addWidget(self.audit_start_date)

        self.audit_end_date = QDateEdit()
        self.audit_end_date.setObjectName("FormField")
        self.audit_end_date.setCalendarPopup(True)
        self.audit_end_date.setDisplayFormat("yyyy-MM-dd")
        self.audit_end_date.setDate(QDate.currentDate())
        self.audit_end_date.setEnabled(False)
        audit_row2.addWidget(self.audit_end_date)

        audit_row2.addStretch()
        self.btn_audit_reset = QPushButton(tr("history.reset"))
        self.btn_audit_reset.setObjectName("SecondaryButton")
        self.btn_audit_reset.setFixedHeight(38)
        self.btn_audit_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        audit_row2.addWidget(self.btn_audit_reset)
        self.audit_explorer_card.body.addLayout(audit_row2)

        self.audit_count_label = QLabel(tr("history.audit.count", n=0))
        self.audit_count_label.setObjectName("FormSectionTitle")
        self.audit_explorer_card.body.addWidget(self.audit_count_label)

        self.audit_explorer_table = DataTable(self._audit_headers())
        self.audit_explorer_table.setMinimumHeight(140)
        self.audit_explorer_card.body.addWidget(self.audit_explorer_table)
        self.audit_explorer_card.setVisible(self._can_view_audit())
        self.body.addWidget(self.audit_explorer_card)
        self.body.addStretch()

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(180)
        self._search_timer.timeout.connect(self._apply_filters)
        self._all_records_cache: Optional[list[InspectionRecord]] = None

        self.search_field.textChanged.connect(lambda _: self._search_timer.start())
        self.search_field.returnPressed.connect(self._apply_filters_now)
        self.product_combo.currentIndexChanged.connect(lambda _: self._apply_filters())
        self.status_combo.currentIndexChanged.connect(lambda _: self._apply_filters())
        self.outcome_combo.currentIndexChanged.connect(lambda _: self._apply_filters())
        self.view_mode_combo.currentIndexChanged.connect(lambda _: self._apply_filters())
        self.date_filter_check.toggled.connect(self._on_date_filter_toggled)
        self.start_date_edit.dateChanged.connect(lambda _: self._apply_filters())
        self.end_date_edit.dateChanged.connect(lambda _: self._apply_filters())
        self.btn_clear.clicked.connect(self._on_reset_filters)
        self.history_table.itemSelectionChanged.connect(self._on_selection_changed)
        self.btn_export_cert.clicked.connect(self._on_export_certificate_clicked)
        self.detail_widget.version_selected.connect(self._on_version_selected)
        self.detail_widget.note_added.connect(self._on_note_added)
        self.audit_actor_edit.textChanged.connect(lambda _: self._apply_audit_filters())
        self.audit_lot_edit.textChanged.connect(lambda _: self._apply_audit_filters())
        self.audit_action_edit.textChanged.connect(lambda _: self._apply_audit_filters())
        self.audit_date_check.toggled.connect(self._on_audit_date_toggled)
        self.audit_start_date.dateChanged.connect(lambda _: self._apply_audit_filters())
        self.audit_end_date.dateChanged.connect(lambda _: self._apply_audit_filters())
        self.btn_audit_reset.clicked.connect(self._on_reset_audit_filters)

    def _can_view_audit(self) -> bool:
        return self._current_user is not None and self._current_user.role in (
            Role.ADMIN,
            Role.REVIEWER,
        )

    @staticmethod
    def _audit_headers() -> list[str]:
        return [
            tr("history.audit.col.time"),
            tr("history.audit.col.actor"),
            tr("history.audit.col.role"),
            tr("history.audit.col.lot"),
            tr("history.audit.col.action"),
            tr("history.audit.col.target"),
            tr("history.audit.col.outcome"),
            tr("history.audit.col.details"),
        ]

    @staticmethod
    def _table_headers() -> list[str]:
        return [
            tr("history.col.ver"),
            tr("history.col.session"),
            tr("history.col.box"),
            tr("history.col.product"),
            tr("history.col.status"),
            tr("history.col.outcome"),
            tr("history.col.started"),
        ]

    def retranslate_ui(self, _lang: str = "") -> None:
        self.header.set_text(tr("history.title"), tr("history.subtitle"))
        self.search_field.setPlaceholderText(tr("history.search_placeholder"))
        self.date_filter_check.setText(tr("history.date_filter"))
        self.btn_clear.setText(tr("history.reset"))
        self.btn_export_cert.setText(tr("history.export_cert"))
        self.scroll_hint_label.setText(tr("history.scroll_hint"))
        self.empty_label.setText(tr("history.empty"))
        self.view_mode_combo.setItemText(0, tr("history.view.all"))
        self.view_mode_combo.setItemText(1, tr("history.view.grouped"))
        self.status_combo.setItemText(0, tr("history.all_statuses"))
        self.outcome_combo.setItemText(0, tr("history.all_outcomes"))
        for idx, status in enumerate(SessionStatus, 1):
            self.status_combo.setItemText(idx, fmt_status(status.value))
        self.history_table.setHorizontalHeaderLabels(self._table_headers())
        audit_title_lbl = self.audit_explorer_card.findChild(QLabel, "FormSectionTitle")
        if audit_title_lbl is not None:
            audit_title_lbl.setText(tr("history.audit.title").upper())
        self.audit_actor_edit.setPlaceholderText(tr("history.audit.actor_placeholder"))
        self.audit_lot_edit.setPlaceholderText(tr("history.audit.lot_placeholder"))
        self.audit_action_edit.setPlaceholderText(tr("history.audit.action_placeholder"))
        self.audit_date_check.setText(tr("history.audit.date_filter"))
        self.btn_audit_reset.setText(tr("history.reset"))
        self.audit_explorer_table.setHorizontalHeaderLabels(self._audit_headers())
        selected = self.selected_record()
        self.refresh()
        if selected:
            self._on_version_selected(selected)

    def _on_audit_date_toggled(self, enabled: bool) -> None:
        self.audit_start_date.setEnabled(enabled)
        self.audit_end_date.setEnabled(enabled)
        self._apply_audit_filters()

    def _on_reset_audit_filters(self) -> None:
        for widget in (
            self.audit_actor_edit,
            self.audit_lot_edit,
            self.audit_action_edit,
            self.audit_date_check,
        ):
            widget.blockSignals(True)
        self.audit_actor_edit.clear()
        self.audit_lot_edit.clear()
        self.audit_action_edit.clear()
        self.audit_date_check.setChecked(False)
        self.audit_start_date.setEnabled(False)
        self.audit_end_date.setEnabled(False)
        for widget in (
            self.audit_actor_edit,
            self.audit_lot_edit,
            self.audit_action_edit,
            self.audit_date_check,
        ):
            widget.blockSignals(False)
        self._apply_audit_filters()

    def _apply_audit_filters(self) -> None:
        if not self._can_view_audit() or not hasattr(self._repo, "filter_audit_events"):
            return
        start_d: Optional[date] = None
        end_d: Optional[date] = None
        if self.audit_date_check.isChecked():
            qs = self.audit_start_date.date()
            qe = self.audit_end_date.date()
            start_d = date(qs.year(), qs.month(), qs.day())
            end_d = date(qe.year(), qe.month(), qe.day())
            if end_d < start_d:
                start_d, end_d = end_d, start_d
        events = self._repo.filter_audit_events(
            actor=self.audit_actor_edit.text().strip() or None,
            lot=self.audit_lot_edit.text().strip() or None,
            action=self.audit_action_edit.text().strip() or None,
            start=start_d,
            end=end_d,
            requester_role=self._current_user.role if self._current_user else None,
        )
        self.audit_count_label.setText(tr("history.audit.count", n=len(events)))
        self.audit_explorer_table.set_rows(
            [
                [
                    fmt_datetime(ev.timestamp),
                    ev.actor,
                    ev.role,
                    ev.lot_code or ev.order_code or "—",
                    ev.action,
                    ev.target_key or ev.target_type or "—",
                    ev.outcome or "—",
                    ev.details,
                ]
                for ev in events
            ],
            events,
        )
        self.audit_explorer_table.fit_height_to_rows(min_height=120, max_height=280)

    def _on_date_filter_toggled(self, enabled: bool) -> None:
        self.start_date_edit.setEnabled(enabled)
        self.end_date_edit.setEnabled(enabled)
        self._apply_filters()

    def _populate_products(self) -> None:
        current = self.product_combo.currentData()
        self.product_combo.blockSignals(True)
        self.product_combo.clear()
        self.product_combo.addItem(tr("history.all_products"), userData=None)
        for p in self._repo.products:
            self.product_combo.addItem(f"{p.name} ({p.code})", userData=p.code)
        idx = self.product_combo.findData(current)
        self.product_combo.setCurrentIndex(max(0, idx))
        self.product_combo.blockSignals(False)

    def _apply_filters_now(self) -> None:
        self._search_timer.stop()
        self._apply_filters()

    def refresh(self) -> None:
        self._search_timer.stop()
        self._populate_products()
        self._all_records_cache = (
            list(self._repo.all_records())
            if hasattr(self._repo, "all_records")
            else list(self._repo.records)
        )
        self._apply_filters()
        self._apply_audit_filters()

    def _on_reset_filters(self) -> None:
        for widget in (
            self.search_field,
            self.product_combo,
            self.status_combo,
            self.outcome_combo,
            self.view_mode_combo,
            self.date_filter_check,
        ):
            widget.blockSignals(True)
        self.search_field.clear()
        self.product_combo.setCurrentIndex(0)
        self.status_combo.setCurrentIndex(0)
        self.outcome_combo.setCurrentIndex(0)
        self.view_mode_combo.setCurrentIndex(0)
        self.date_filter_check.setChecked(False)
        self.start_date_edit.setEnabled(False)
        self.end_date_edit.setEnabled(False)
        for widget in (
            self.search_field,
            self.product_combo,
            self.status_combo,
            self.outcome_combo,
            self.view_mode_combo,
            self.date_filter_check,
        ):
            widget.blockSignals(False)
        self._apply_filters()

    def open_box_history(self, box_code_text: str) -> None:
        """Reset all hiding filters and search directly for ``box_code_text``."""
        for widget in (
            self.search_field,
            self.product_combo,
            self.status_combo,
            self.outcome_combo,
            self.view_mode_combo,
            self.date_filter_check,
        ):
            widget.blockSignals(True)
        self.product_combo.setCurrentIndex(0)
        self.status_combo.setCurrentIndex(0)
        self.outcome_combo.setCurrentIndex(0)
        self.view_mode_combo.setCurrentIndex(0)
        self.date_filter_check.setChecked(False)
        self.start_date_edit.setEnabled(False)
        self.end_date_edit.setEnabled(False)
        self.search_field.setText(box_code_text)
        for widget in (
            self.search_field,
            self.product_combo,
            self.status_combo,
            self.outcome_combo,
            self.view_mode_combo,
            self.date_filter_check,
        ):
            widget.blockSignals(False)
        self.refresh()

    def _apply_filters(self) -> None:
        query = self.search_field.text().strip()
        prod_code = self.product_combo.currentData()
        status = self.status_combo.currentData()
        outcome = self.outcome_combo.currentData()
        start_d: Optional[date] = None
        end_d: Optional[date] = None
        if self.date_filter_check.isChecked():
            qs = self.start_date_edit.date()
            qe = self.end_date_edit.date()
            start_d = date(qs.year(), qs.month(), qs.day())
            end_d = date(qe.year(), qe.month(), qe.day())
            if end_d < start_d:
                start_d, end_d = end_d, start_d

        if self._all_records_cache is None:
            filtered = self._repo.filter_records(
                text=query,
                product_code=prod_code,
                status=status,
                start=start_d,
                end=end_d,
                outcome=outcome,
            )
        else:
            needle = query.strip().upper()
            outcome_filter = outcome.strip().lower() if outcome else None
            filtered = []
            for rec in self._all_records_cache:
                sess = rec.session
                day = sess.started_at.date()
                if needle:
                    haystack = " ".join((
                        sess.box_code.text,
                        sess.session_id,
                        sess.order.order_code,
                        sess.product.name,
                        sess.product.code,
                        sess.order.supplier,
                        sess.inspector,
                        sess.station,
                        sess.status.value,
                        rec.review.decision.value if rec.review is not None else rec.assessment.recommendation.value,
                    )).upper()
                    if needle not in haystack:
                        continue
                if prod_code and sess.product.code != prod_code:
                    continue
                if status and sess.status != status:
                    continue
                if start_d and day < start_d:
                    continue
                if end_d and day > end_d:
                    continue
                if outcome_filter:
                    actual = (
                        rec.review.decision.value.lower()
                        if rec.review is not None
                        else rec.assessment.recommendation.value.lower()
                    )
                    if actual != outcome_filter:
                        continue
                filtered.append(rec)

        # Version labels use the stored attempt number, independent of the current filter.
        if self.view_mode_combo.currentData() == "grouped":
            latest_by_box: dict[str, InspectionRecord] = {}
            for rec in filtered:
                key = rec.session.box_code.text
                if key not in latest_by_box or rec.version > latest_by_box[key].version:
                    latest_by_box[key] = rec
            self._records = list(latest_by_box.values())
        else:
            self._records = filtered

        unique_boxes = len({r.session.box_code.text for r in self._records})
        self.setUpdatesEnabled(False)
        try:
            self.count_label.setText(tr("history.count_found", n=len(self._records), boxes=unique_boxes))
            self.history_table.set_rows(
                [
                    [
                        f"v{r.version}",
                        r.session_id,
                        r.session.box_code.text,
                        r.session.product.name,
                        fmt_status(r.status.value),
                        final_result_text(r),
                        fmt_datetime(r.session.started_at),
                    ]
                    for r in self._records
                ],
                self._records,
            )
            self._apply_outcome_colors()
            self.history_table.setFixedHeight(252)
            if self._records:
                self.history_table.selectRow(0)
            self._on_selection_changed()
        finally:
            self.setUpdatesEnabled(True)

    def _apply_outcome_colors(self, _theme: str = "") -> None:
        is_dark = theme_manager().is_dark
        red_col = QColor("#F87171" if is_dark else "#B91C1C")
        green_col = QColor("#4ADE80" if is_dark else "#15803D")
        amber_col = QColor("#FBBF24" if is_dark else "#B45309")
        bold_font = QFont("Inter", 10, QFont.Weight.Bold)
        for row_i in range(self.history_table.rowCount()):
            for col_i in range(self.history_table.columnCount()):
                cell = self.history_table.item(row_i, col_i)
                if cell is not None:
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if cell.text():
                        cell.setToolTip(cell.text())
            out_item = self.history_table.item(row_i, 5)
            if out_item is not None:
                out_txt = out_item.text().lower()
                out_item.setFont(bold_font)
                if "fail" in out_txt or "lỗi" in out_txt or "không đạt" in out_txt:
                    out_item.setForeground(red_col)
                elif "pass" in out_txt or "đạt" in out_txt:
                    out_item.setForeground(green_col)
                else:
                    out_item.setForeground(amber_col)

    def selected_record(self) -> Optional[InspectionRecord]:
        return self._displayed_record

    def _cached_box_versions(self, box_code) -> list[InspectionRecord]:
        if self._all_records_cache is not None:
            return sorted(
                (r for r in self._all_records_cache if r.session.box_code == box_code),
                key=lambda r: r.session.started_at,
            )
        return self._repo.box_versions(box_code)

    def _on_selection_changed(self) -> None:
        record = self.history_table.selected_payload()
        self._displayed_record = record
        has_rec = record is not None
        self.empty_label.setVisible(not has_rec)
        self.detail_widget.setVisible(has_rec)
        self.btn_export_cert.setEnabled(has_rec)
        if record is not None:
            versions = self._cached_box_versions(record.session.box_code)
            self.detail_widget.set_record(record, versions=versions)

    def _on_version_selected(self, target: InspectionRecord) -> None:
        for row, rec in enumerate(self._records):
            if rec.session_id == target.session_id:
                self.history_table.selectRow(row)
                return
        versions = self._cached_box_versions(target.session.box_code)
        self._displayed_record = target
        self.detail_widget.set_record(target, versions=versions)

    def _on_note_added(self, session_id: str, text: str) -> None:
        if not self._current_user or self._current_user.role is not Role.REVIEWER:
            return
        author, role = self._current_user.username, self._current_user.role.value
        try:
            self._repo.add_attributed_note(session_id, author, role, text)
            self.notice_label.setText(f"✓  Attributed note saved by {author} ({role}).")
            self.notice_label.setVisible(True)
            # Refresh current detail view
            current = self.selected_record()
            if current is not None:
                updated_versions = self._repo.box_versions(current.session.box_code)
                updated_rec = next(
                    (r for r in updated_versions if r.session_id == session_id),
                    current,
                )
                self._displayed_record = updated_rec
                self.detail_widget.set_record(updated_rec, versions=updated_versions)
            self._apply_audit_filters()
        except ValueError as exc:
            self.notice_label.setText(f"⚠  {exc}")
            self.notice_label.setVisible(True)

    def export_selected_certificate(
        self, output_path: Optional[Union[Path, str]] = None
    ) -> Optional[Path]:
        """Export a PDF Inspection Certificate for the currently selected record."""
        record = self.selected_record()
        if record is None:
            return None
        out = export_inspection_record_pdf(
            record=record,
            output_path=output_path,
            settings=self._settings,
        )
        if hasattr(self._repo, "record_export"):
            self._repo.record_export("Certificate PDF", str(out), record.session_id)
        self.notice_label.setText(f"✓  Exported certificate for {record.session_id} to {out}")
        self.notice_label.setVisible(True)
        self.certificate_exported.emit(str(out))
        return out

    def _on_export_certificate_clicked(self) -> None:
        record = self.selected_record()
        if record is None:
            return
        DEFAULT_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
        default_file = str(DEFAULT_EXPORTS_DIR / f"Certificate_{record.session_id}.pdf")
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Inspection Certificate PDF",
            default_file,
            "PDF Files (*.pdf)",
        )
        if not path:
            return
        try:
            self.export_selected_certificate(path)
        except Exception as exc:
            QMessageBox.critical(self, "Certificate Export Failed", f"Could not generate PDF:\n{exc}")

    def _sync_filter_layout(self, *, force: bool = False) -> None:
        page_w = self.width()
        vp_w = self.scroll.viewport().width() if self.scroll.viewport() is not None else 0
        eff_w = min(w for w in (page_w, vp_w) if w > 0) if (page_w > 0 or vp_w > 0) else 0
        stacked = 0 < eff_w < 820
        self.detail_widget.set_narrow_mode(stacked)
        if not force and stacked == self._filter_stacked:
            return
        self._filter_stacked = stacked
        while self._row2_grid.count():
            self._row2_grid.takeAt(0)
        for col in range(3):
            self._row2_grid.setColumnStretch(col, 0)
        if stacked:
            self._row2_grid.addWidget(self.view_mode_combo, 0, 0)
            self._row2_grid.addWidget(self._date_group, 1, 0, 1, 2, Qt.AlignmentFlag.AlignLeft)
            self._row2_grid.setColumnStretch(1, 1)
        else:
            self._row2_grid.addWidget(self.view_mode_combo, 0, 0)
            self._row2_grid.setColumnStretch(1, 1)
            self._row2_grid.addWidget(self._date_group, 0, 2, Qt.AlignmentFlag.AlignRight)

    def _sync_table_column_widths(self) -> None:
        """Distribute fixed column widths proportionally across 100% of the table viewport."""
        avail = max(self.history_table.viewport().width(), 680)
        h_header = self.history_table.horizontalHeader()
        specs = (
            (0, 0.06, 48),   # Ver
            (1, 0.14, 118),  # Session ID
            (2, 0.23, 165),  # Box Code
            (3, 0.11, 90),   # Product
            (4, 0.13, 108),  # Status
            (5, 0.17, 125),  # Outcome
        )
        used = 0
        for col, ratio, min_w in specs:
            w = max(min_w, int(round(avail * ratio)))
            h_header.resizeSection(col, w)
            used += w
        h_header.resizeSection(6, max(140, avail - used))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_filter_layout()
        self._sync_table_column_widths()

    def showEvent(self, event) -> None:  # noqa: N802
        self._sync_filter_layout()
        self._sync_table_column_widths()
        self.refresh()
        super().showEvent(event)
        QTimer.singleShot(0, self._sync_table_column_widths)
