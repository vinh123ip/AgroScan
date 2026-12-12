"""Read-only + interactive detail view of one inspection record (3.4.4.2, 3.4.5.9).

Shared by AssessmentResultPage, ReviewQueuePage, and InspectionHistoryPage.
Includes:
  - Session metadata & version badge
  - Box Version History table (v1, v2, ...) with version-to-version diff banner
  - AI Recommendation, Detection Table, Qwen-VL Panel, Evidence Strip, Reviewer Decision
  - Audit Detail (chronological event timeline)
  - Attributed Notes (multi-entry author/role/timestamp list + inline add note)
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from agroscan.models.inspection_models import InspectionRecord
from agroscan.models.user_models import Role
from agroscan.services.i18n import language_manager, tr
from agroscan.ui.components.data_table import DataTable
from agroscan.ui.components.evidence_strip import EvidenceStrip
from agroscan.ui.components.page_layout import KeyValueGrid, LinkButton, SectionCard, make_hint
from agroscan.ui.components.status_badge import StatusBadge
from agroscan.ui.components.vlm_result_panel import VlmResultPanel
from agroscan.ui.formatting import defect_summary, final_result_text, fmt_datetime, fmt_percent, fmt_status
from agroscan.ui.theme import theme_manager



class RecordDetailWidget(QWidget):
    """Comprehensive inspection detail view with Versioned History, Audit Trail & Attributed Notes."""

    version_selected = Signal(object)      # InspectionRecord when user clicks another version
    note_added       = Signal(str, str)    # (session_id, note_text)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        role: Optional[Role] = None,
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        # ``compact`` (Review Queue): header + Evidence / Audit tabs, everything else behind "More details".
        self._compact = compact
        self._compact_sid = ""
        self._record: Optional[InspectionRecord] = None
        self._versions: list[InspectionRecord] = []
        self._images: Optional[list[QImage]] = None
        self._cov_lbl: Optional[QLabel] = None
        self._cov_complete: bool = False
        self._exceeded_rows: set[int] = set()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        # 1. Session Summary (8 core fields + expandable "More details (6) ▾")
        self.btn_extra_session_fields = LinkButton("")
        self.btn_extra_session_fields.clicked.connect(self._toggle_extra_session_fields)
        self.session_card = SectionCard(
            tr("detail.session_summary"),
            header_right=self.btn_extra_session_fields,
        )
        self.session_grid = KeyValueGrid(columns=4)
        self.session_card.body.addWidget(self.session_grid)

        self.extra_session_container = QWidget()
        extra_lay = QVBoxLayout(self.extra_session_container)
        extra_lay.setContentsMargins(0, 4, 0, 0)
        extra_lay.setSpacing(10)
        extra_div = QFrame()
        extra_div.setObjectName("FormDivider")
        extra_div.setFrameShape(QFrame.Shape.HLine)
        self.extra_session_grid = KeyValueGrid(columns=3)
        extra_lay.addWidget(extra_div)
        extra_lay.addWidget(self.extra_session_grid)
        self.extra_session_container.setVisible(False)
        self.session_card.body.addWidget(self.extra_session_container)
        self._extra_field_count = 6
        layout.addWidget(self.session_card)

        # 2. Box Version History (3.4.4.2)
        self.versions_card = SectionCard(tr("detail.versions"))
        self.version_diff_label = QLabel("")
        self.version_diff_label.setObjectName("VersionDiffBanner")
        self.version_diff_label.setWordWrap(True)
        self.version_diff_label.setVisible(False)
        self.versions_card.body.addWidget(self.version_diff_label)
        self.version_table = DataTable(["Ver", "Session ID", "Started", "AI Rec.", "Outcome", "Defects"])
        self.version_table.setMinimumHeight(110)
        self.version_table.cellClicked.connect(self._on_version_clicked)
        self.versions_card.body.addWidget(self.version_table)
        self.versions_card.setVisible(False)
        layout.addWidget(self.versions_card)

        # 3. AI Recommendation (crisp horizontal bar without redundant subtitle clutter)
        self.rec_card = SectionCard(tr("detail.ai_rec"))
        rec_row = QHBoxLayout()
        rec_row.setSpacing(10)
        self.recommendation_badge = StatusBadge()
        rec_row.addWidget(self.recommendation_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        self.simulated_label = QLabel("SIMULATED")
        self.simulated_label.setObjectName("MockBadge")
        rec_row.addWidget(self.simulated_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.reasons_label = QLabel("")
        self.reasons_label.setObjectName("CompactSummary")
        self.reasons_label.setWordWrap(True)
        self.reasons_label.setMinimumWidth(0)
        rec_row.addWidget(self.reasons_label, 1, Qt.AlignmentFlag.AlignVCenter)
        self.pending_signoff_label = QLabel(tr("detail.pending_signoff"))
        self.pending_signoff_label.setObjectName("HintLabel")
        self.pending_signoff_label.setWordWrap(True)
        self.pending_signoff_label.setMinimumWidth(0)
        self.pending_signoff_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        rec_row.addWidget(self.pending_signoff_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.rec_card.body.addLayout(rec_row)
        layout.addWidget(self.rec_card)

        # 4. Detection on Evidence Image (summary right-aligned in card header)
        self.detection_summary = QLabel("")
        self.detection_summary.setObjectName("HintLabel")
        self.detection_summary.setWordWrap(True)
        self.detection_summary.setMinimumWidth(0)
        self.detection_summary.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.det_card = SectionCard(tr("detail.detection"), header_right=self.detection_summary)
        self.detection_table = DataTable(["Class", "Count", "Ratio", "Limit", "Critical"])
        self.detection_table.setAlternatingRowColors(False)
        self.detection_table.setMinimumHeight(110)
        self.det_card.body.addWidget(self.detection_table)
        layout.addWidget(self.det_card)

        # 5. Deep analysis
        self.deep_card = SectionCard(tr("detail.deep_analysis"))
        self.vlm_panel = VlmResultPanel()
        self.deep_card.body.addWidget(self.vlm_panel)
        layout.addWidget(self.deep_card)

        # 6. Evidence
        self.evidence_card = SectionCard(tr("detail.evidence"))
        self.evidence_strip = EvidenceStrip()
        self.evidence_card.body.addWidget(self.evidence_strip)
        layout.addWidget(self.evidence_card)

        # 7. Review
        self.review_card = SectionCard(tr("detail.review"))
        review_row = QHBoxLayout()
        self.review_badge = StatusBadge()
        review_row.addWidget(self.review_badge)
        review_row.addStretch()
        self.review_card.body.addLayout(review_row)
        self.review_label = QLabel("")
        self.review_label.setObjectName("ValueLabel")
        self.review_label.setWordWrap(True)
        self.review_card.body.addWidget(self.review_label)
        layout.addWidget(self.review_card)

        # 8. Audit Detail / Chronological Timeline (3.4.5.9)
        self.audit_card = SectionCard(tr("detail.audit"))
        self.audit_filter = QLineEdit()
        self.audit_filter.setObjectName("FormField")
        self.audit_filter.setMinimumWidth(0)
        self.audit_filter.setPlaceholderText(tr("detail.audit_filter"))
        self.audit_filter.textChanged.connect(self._filter_audit)
        self.audit_card.body.addWidget(self.audit_filter)
        self.audit_table = DataTable(["Timestamp", "Action", "Actor", "Role", "Details"])
        self.audit_table.setMinimumHeight(120)
        self.audit_card.body.addWidget(self.audit_table)
        layout.addWidget(self.audit_card)

        # 9. Attributed Notes (3.4.5.9)
        self.notes_card = SectionCard(tr("detail.notes"))
        self._notes_container = QVBoxLayout()
        self._notes_container.setSpacing(8)
        self.notes_card.body.addLayout(self._notes_container)

        add_row = QHBoxLayout()
        add_row.setSpacing(8)
        self.note_input = QLineEdit()
        self.note_input.setObjectName("FormField")
        self.note_input.setMinimumWidth(0)
        self.note_input.setPlaceholderText(tr("detail.notes_placeholder"))
        self.btn_add_note = QPushButton(tr("detail.notes_add"))
        self.btn_add_note.setObjectName("SecondaryButton")
        self.btn_add_note.setFixedHeight(38)
        self.btn_add_note.setCursor(Qt.CursorShape.PointingHandCursor)
        add_row.addWidget(self.note_input, 1)
        add_row.addWidget(self.btn_add_note)
        self.notes_card.body.addLayout(add_row)
        layout.addWidget(self.notes_card)
        self.audit_card.setVisible(role in (Role.ADMIN, Role.REVIEWER))
        self.notes_card.setVisible(role in (Role.ADMIN, Role.REVIEWER))
        self.note_input.setVisible(role is Role.REVIEWER)
        self.btn_add_note.setVisible(role is Role.REVIEWER)

        self.btn_add_note.clicked.connect(self._on_add_note)
        self.note_input.returnPressed.connect(self._on_add_note)
        if compact:
            self._apply_compact_layout()
        language_manager().language_changed.connect(self.retranslate_ui)
        theme_manager().theme_changed.connect(self._apply_theme_colors)

    def _apply_compact_layout(self) -> None:
        """Re-home the existing cards: fixed header bar, two scrollable tabs, collapsible "More details"."""
        layout = self.layout()
        cards = (
            self.session_card, self.versions_card, self.rec_card, self.det_card, self.deep_card,
            self.evidence_card, self.review_card, self.audit_card, self.notes_card,
        )
        for card in cards:
            layout.removeWidget(card)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 2-Tier Header bar: Tier 1 = Session ID + Product/Order/Date; Tier 2 = AI & Simulated badges.
        header = QFrame()
        header.setObjectName("ReviewDetailHeader")
        head_col = QVBoxLayout(header)
        head_col.setContentsMargins(18, 14, 18, 12)
        head_col.setSpacing(8)

        tier1 = QHBoxLayout()
        tier1.setContentsMargins(0, 0, 0, 0)
        tier1.setSpacing(10)
        self.compact_title = QLabel("")
        self.compact_title.setObjectName("CompactTitle")
        self.compact_meta = QLabel("")
        self.compact_meta.setObjectName("CompactMeta")
        self.compact_meta.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        tier1.addWidget(self.compact_title, 0, Qt.AlignmentFlag.AlignVCenter)
        tier1.addStretch(1)
        tier1.addWidget(self.compact_meta, 0, Qt.AlignmentFlag.AlignVCenter)

        tier2 = QHBoxLayout()
        tier2.setContentsMargins(0, 0, 0, 0)
        tier2.setSpacing(8)
        self.compact_ai_badge = StatusBadge()
        self.compact_sim_badge = QLabel("SIMULATED")
        self.compact_sim_badge.setObjectName("MockBadge")
        self.compact_ai_badge.setFixedHeight(26)
        self.compact_sim_badge.setFixedHeight(24)
        tier2.addWidget(self.compact_ai_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        tier2.addWidget(self.compact_sim_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        tier2.addStretch(1)

        head_col.addLayout(tier1)
        head_col.addLayout(tier2)
        layout.addWidget(header)

        self.detail_tabs = QTabWidget()
        self.detail_tabs.setObjectName("DetailTabs")
        self.detail_tabs.tabBar().setDrawBase(False)
        self.detail_tabs.tabBar().setExpanding(False)

        evidence_page = QWidget()
        ev = QVBoxLayout(evidence_page)
        ev.setContentsMargins(18, 14, 18, 14)
        ev.setSpacing(12)
        self.evidence_hint = QLabel("")
        self.evidence_hint.setVisible(False)
        self.evidence_strip.set_compact(True)
        self.evidence_card.setVisible(False)

        ev_top_row = QHBoxLayout()
        ev_top_row.setContentsMargins(0, 0, 0, 0)
        ev_top_row.setSpacing(16)
        ev_top_row.addWidget(self.evidence_strip, 0, Qt.AlignmentFlag.AlignTop)

        ev_info_col = QVBoxLayout()
        ev_info_col.setContentsMargins(0, 4, 0, 0)
        ev_info_col.setSpacing(8)
        self.compact_summary = QLabel("")
        self.compact_summary.setObjectName("CompactSummary")
        self.compact_summary.setWordWrap(True)
        ev_info_col.addWidget(self.compact_summary)

        self.btn_more_details = LinkButton(tr("detail.more_details"))
        self.btn_more_details.clicked.connect(self._toggle_more_details)
        ev_info_col.addWidget(self.btn_more_details, 0, Qt.AlignmentFlag.AlignLeft)

        self.btn_inspect_evidence = QPushButton(tr("detail.inspect_evidence"))
        self.btn_inspect_evidence.setObjectName("SecondaryButton")
        self.btn_inspect_evidence.setFixedHeight(36)
        self.btn_inspect_evidence.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_inspect_evidence.clicked.connect(self._on_inspect_evidence_clicked)
        ev_info_col.addWidget(self.btn_inspect_evidence, 0, Qt.AlignmentFlag.AlignLeft)
        ev_info_col.addStretch(1)

        ev_top_row.addLayout(ev_info_col, 1)
        ev.addLayout(ev_top_row)

        self.more_container = QWidget()
        more = QVBoxLayout(self.more_container)
        more.setContentsMargins(0, 6, 0, 0)
        more.setSpacing(12)
        for card in (self.session_card, self.versions_card, self.rec_card,
                     self.det_card, self.deep_card, self.review_card):
            more.addWidget(card)
        self.more_container.setVisible(False)
        ev.addWidget(self.more_container)
        ev.addStretch(1)
        self.detail_tabs.addTab(self._scroll_page(evidence_page), tr("detail.tab_evidence").replace("&", "&&"))

        audit_page = QWidget()
        au = QVBoxLayout(audit_page)
        au.setContentsMargins(16, 14, 16, 14)
        au.setSpacing(14)
        au.addWidget(self.audit_card)
        au.addWidget(self.notes_card)
        au.addStretch(1)
        self.detail_tabs.addTab(self._scroll_page(audit_page), tr("detail.tab_audit").replace("&", "&&"))
        layout.addWidget(self.detail_tabs, 1)

    @staticmethod
    def _scroll_page(inner: QWidget) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setObjectName("PageScrollArea")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        inner.setObjectName("ScrollContent")
        scroll.setWidget(inner)
        return scroll

    def _toggle_extra_session_fields(self) -> None:
        show = not self.extra_session_container.isVisible()
        self.extra_session_container.setVisible(show)
        self._sync_extra_fields_btn_text()

    def _sync_extra_fields_btn_text(self) -> None:
        if self.extra_session_container.isVisible():
            self.btn_extra_session_fields.setText(tr("detail.fewer_fields"))
        else:
            self.btn_extra_session_fields.setText(tr("detail.more_fields", n=self._extra_field_count))

    def _on_inspect_evidence_clicked(self) -> None:
        if self.evidence_strip.thumbnail_count > 0:
            self.evidence_strip.open_viewer(0)

    def _toggle_more_details(self) -> None:
        show = not self.more_container.isVisible()
        self.more_container.setVisible(show)
        self.btn_more_details.setText(tr("detail.fewer_details" if show else "detail.more_details"))

    def _refresh_compact_header(self, record: InspectionRecord) -> None:
        session = record.session
        assessment = record.assessment
        self.compact_title.setText(session.session_id)
        self.compact_ai_badge.set_value(assessment.recommendation, f"AI: {assessment.recommendation.value}")
        self.compact_sim_badge.setVisible(assessment.is_simulated)
        date_short = session.started_at.strftime("%d %b %H:%M")
        self.compact_meta.setText(
            f"{session.product.name} · {session.order.order_code} · {date_short}"
        )
        detection = record.detection
        total = detection.total_objects
        good_names = {"clear", "fresh", "good", "ok", "normal"}
        good = sum(v for k, v in detection.class_counts.items() if k.lower() in good_names)
        issues = [
            f"{v} {k.replace('_', ' ').lower()}"
            for k, v in detection.class_counts.items()
            if k.lower() not in good_names and v > 0
        ]
        if good and total:
            clear_txt = fmt_percent(good / total)
            key = "detail.objects_summary_issues" if issues else "detail.objects_summary"
            text = tr(key, n=total, clear=clear_txt, issues=", ".join(issues))
        elif issues:
            text = f"{total} objects · " + ", ".join(issues)
        else:
            text = f"{total} objects"
        self.compact_summary.setText(text)

    def retranslate_ui(self, _lang: str = "") -> None:
        mapping = (
            (self.session_card, "detail.session_summary"),
            (self.versions_card, "detail.versions"),
            (self.rec_card, "detail.ai_rec"),
            (self.det_card, "detail.detection"),
            (self.deep_card, "detail.deep_analysis"),
            (self.evidence_card, "detail.evidence"),
            (self.review_card, "detail.review"),
            (self.audit_card, "detail.audit"),
            (self.notes_card, "detail.notes"),
        )
        for card, key in mapping:
            lbl = card.findChild(QLabel, "FormSectionTitle")
            if lbl is not None:
                lbl.setText(tr(key).upper())
        self.pending_signoff_label.setText(tr("detail.pending_signoff"))
        self._sync_extra_fields_btn_text()
        self.audit_filter.setPlaceholderText(tr("detail.audit_filter"))
        self.note_input.setPlaceholderText(tr("detail.notes_placeholder"))
        self.btn_add_note.setText(tr("detail.notes_add"))
        if self._compact:
            self.btn_inspect_evidence.setText(tr("detail.inspect_evidence"))
            self.btn_more_details.setText(
                tr("detail.fewer_details" if self.more_container.isVisible() else "detail.more_details")
            )
            self.detail_tabs.setTabText(0, tr("detail.tab_evidence").replace("&", "&&"))
            self.detail_tabs.setTabText(1, tr("detail.tab_audit").replace("&", "&&"))
        if self._record is not None:
            self.set_record(self._record, self._images, self._versions)

    def set_record(
        self,
        record: InspectionRecord,
        images: Optional[list[QImage]] = None,
        versions: Optional[list[InspectionRecord]] = None,
    ) -> None:
        self._record = record
        self._images = images
        self._versions = list(versions) if versions is not None else [record]

        session = record.session
        cov = record.coverage
        ver_text = f"v{record.version} of {len(self._versions)}" if len(self._versions) > 1 else f"v{record.version}"

        status_pill = StatusBadge(session.status)
        status_pill.setText(fmt_status(session.status.value))

        cov_text = (
            f"✓ Recorded ({cov.covered_required}/{len(cov.required_zones)})"
            if record.whole_box_confirmed or cov.is_complete
            else f"{cov.covered_required}/{len(cov.required_zones)} views"
        )
        cov_lbl = QLabel(cov_text)
        cov_lbl.setObjectName("ValueLabel")
        self._cov_lbl = cov_lbl
        self._cov_complete = bool(record.whole_box_confirmed or cov.is_complete)
        if self._cov_complete:
            cov_col = "#4ADE80" if theme_manager().is_dark else "#15803D"
            cov_lbl.setStyleSheet(f"color: {cov_col}; font-weight: 700;")

        self.session_grid.set_items([
            ("Session",            session.session_id),
            ("Box",                f"{session.box_code.text} ({ver_text})"),
            ("Status",             status_pill),
            ("Started",            fmt_datetime(session.started_at)),
            ("Product",            session.product.name),
            ("Supplier",           session.order.supplier),
            ("Inspector",          f"{session.inspector} · {session.station}"),
            ("Whole-Box Coverage", cov_lbl),
        ])

        extra_items = [
            ("Previous version", record.previous_session_id or "—"),
            ("Lot", session.order.lot_code or session.order.order_code),
            ("Signed lot decision", f"v{session.order.decision_version} · {session.order.lot_outcome}"
             if session.order.lot_outcome else "None recorded"),
            ("Attempt in signed manifest", "Yes" if record.session_id in session.order.signed_attempts else "No"),
            ("Sampling recommendation", session.order.sampling_recommendation or "—"),
            ("Override reason", session.order.override_reason or "—"),
            (tr("detail.manual_fallback"), record.manual_fallback_reason or "—"),
        ]
        self._extra_field_count = len(extra_items)
        self.extra_session_grid.set_items(extra_items)
        self._sync_extra_fields_btn_text()

        # Box Version History & Diff (3.4.4.2)
        show_versions = len(self._versions) > 1
        self.versions_card.setVisible(show_versions)
        if show_versions:
            ordered = sorted(self._versions, key=lambda r: (r.version, r.session.started_at), reverse=True)
            self.version_table.set_rows(
                [
                    [
                        f"v{r.version}" + (" ★" if r.session_id == record.session_id else ""),
                        r.session_id,
                        fmt_datetime(r.session.started_at),
                        r.assessment.recommendation.value,
                        final_result_text(r),
                        defect_summary(r),
                    ]
                    for r in ordered
                ],
                ordered,
            )
            self.version_table.fit_height_to_rows(min_height=110, max_height=240)
            prev = next((r for r in self._versions if r.version == record.version - 1), None)
            if prev is not None:
                obj_delta = record.detection.total_objects - prev.detection.total_objects
                sign = "+" if obj_delta >= 0 else ""
                diff_str = (
                    f"Objects {prev.detection.total_objects}→{record.detection.total_objects} ({sign}{obj_delta}), "
                    f"Outcome {final_result_text(prev)}→{final_result_text(record)}"
                )
                self.version_diff_label.setText(
                    tr("detail.versions_diff", prev=f"v{prev.version}", curr=f"v{record.version}", diff=diff_str)
                )
                self.version_diff_label.setVisible(True)
            else:
                self.version_diff_label.setVisible(False)

        assessment = record.assessment
        self.recommendation_badge.set_value(assessment.recommendation)
        self.simulated_label.setVisible(assessment.is_simulated)
        self.reasons_label.setText("  ·  ".join(assessment.reasons) if assessment.reasons else "")
        self.pending_signoff_label.setVisible(record.review is None)

        detection = record.detection
        active_batches = [b for b in record.batches if b.total_images > 0]
        if len(active_batches) > 1:
            per_batch_txt = ", ".join(f"B{b.batch_no}: {b.total_objects}" for b in active_batches)
            batch_part = f" across {len(active_batches)} batches ({per_batch_txt})"
        elif len(active_batches) == 1:
            batch_part = " (1 batch)"
        else:
            batch_part = ""
        self.detection_summary.setText(
            f"{detection.total_objects} objects{batch_part}  ·  mean confidence "
            f"{fmt_percent(detection.mean_confidence)}"
        )
        criteria = {c.defect_class: c for c in session.product.criteria}
        rows = []
        exceeded_rows: set[int] = set()
        seen_classes: set[str] = set()
        for cls, count in detection.class_counts.items():
            seen_classes.add(cls)
            criterion = criteria.get(cls)
            ratio_val = detection.ratio(cls)
            if criterion is not None:
                limit_txt = "≤ 0%" if criterion.is_critical else f"≤ {fmt_percent(criterion.max_ratio)}"
                crit_txt = "Yes" if criterion.is_critical else "No"
                is_exceeded = (count > 0) if criterion.is_critical else (ratio_val > criterion.max_ratio)
                if is_exceeded:
                    exceeded_rows.add(len(rows))
            else:
                limit_txt = "—"
                crit_txt = "No"
            rows.append([
                cls.replace("_", " ").capitalize(),
                str(count),
                fmt_percent(ratio_val),
                limit_txt,
                crit_txt,
            ])
        for rule_code, criterion in criteria.items():
            if rule_code in seen_classes:
                continue
            measured_ratio = assessment.defect_ratios.get(rule_code, 0.0)
            est_count = round(measured_ratio * detection.total_objects)
            is_exceeded = (est_count > 0) if criterion.is_critical else (measured_ratio > criterion.max_ratio)
            if is_exceeded:
                exceeded_rows.add(len(rows))
            rows.append([
                f"Rule: {rule_code}",
                str(est_count),
                fmt_percent(measured_ratio),
                "≤ 0%" if criterion.is_critical else f"≤ {fmt_percent(criterion.max_ratio)}",
                "Yes" if criterion.is_critical else "No",
            ])
        self.detection_table.set_rows(rows)
        self._exceeded_rows = exceeded_rows
        bold_font = QFont("Inter", 10, QFont.Weight.Bold)
        for r_idx in range(self.detection_table.rowCount()):
            cls_item = self.detection_table.item(r_idx, 0)
            if cls_item is not None:
                cls_item.setFont(bold_font)
        self._apply_theme_colors()
        self.detection_table.fit_height_to_rows(min_height=110, max_height=260)

        self.deep_card.setVisible(record.deep_analysis is not None)
        if record.deep_analysis is not None:
            self.vlm_panel.set_analysis(record.deep_analysis, {
                "box_code": session.box_code.text,
                "supplier": session.order.supplier,
            })
        self.evidence_strip.set_evidence(record.evidence, images)
        if self._compact:
            self._refresh_compact_header(record)
            if self._compact_sid != record.session_id:
                # New session selected: start collapsed on the Evidence tab.
                self._compact_sid = record.session_id
                self.more_container.setVisible(False)
                self.btn_more_details.setText(tr("detail.more_details"))
                self.detail_tabs.setCurrentIndex(0)

        self.review_card.setVisible(record.review is not None)
        if record.review:
            self.review_badge.set_value(record.review.decision)
            notes = f"\nNotes: {record.review.notes}" if record.review.notes else ""
            self.review_label.setText(
                f"By {record.review.reviewer} on {fmt_datetime(record.review.reviewed_at)}{notes}"
            )

        # Audit Trail Timeline (3.4.5.9)
        audit_events = sorted(record.audit_trail, key=lambda e: e.timestamp)
        self.audit_table.set_rows(
            [
                [
                    fmt_datetime(ev.timestamp),
                    ev.action,
                    ev.actor,
                    ev.role,
                    ev.details,
                ]
                for ev in audit_events
            ]
        )
        self.audit_table.fit_height_to_rows(min_height=120, max_height=280)

        # Attributed Notes (3.4.5.9)
        self._filter_audit(self.audit_filter.text())
        self._render_notes(record)

    def _apply_theme_colors(self, _theme: str = "") -> None:
        is_dark = theme_manager().is_dark
        if self._cov_lbl is not None and self._cov_complete:
            try:
                cov_col = "#4ADE80" if is_dark else "#15803D"
                self._cov_lbl.setStyleSheet(f"color: {cov_col}; font-weight: 700;")
            except RuntimeError:
                self._cov_lbl = None
        bold_font = QFont("Inter", 10, QFont.Weight.Bold)
        red_color = QColor("#F87171" if is_dark else "#B91C1C")
        for r_idx in self._exceeded_rows:
            if r_idx < self.detection_table.rowCount():
                for col_i in (0, 2):
                    it = self.detection_table.item(r_idx, col_i)
                    if it is not None:
                        it.setForeground(red_color)
                        it.setFont(bold_font)

    def _filter_audit(self, text: str) -> None:
        terms = text.casefold().split()
        for row in range(self.audit_table.rowCount()):
            event = " ".join(self.audit_table.item(row, col).text()
                             for col in range(self.audit_table.columnCount())).casefold()
            self.audit_table.setRowHidden(row, not all(term in event for term in terms))

    def _render_notes(self, record: InspectionRecord) -> None:
        while self._notes_container.count():
            item = self._notes_container.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        notes = list(record.attributed_notes)
        if not notes:
            empty = QLabel(tr("detail.notes_empty"))
            empty.setObjectName("HintLabel")
            self._notes_container.addWidget(empty)
            return

        for note in notes:
            card = QFrame()
            card.setObjectName("NoteItemCard")
            v = QVBoxLayout(card)
            v.setContentsMargins(12, 8, 12, 8)
            v.setSpacing(4)
            meta = QLabel(f"[{note.role.upper()}]  {note.author}   ·   {fmt_datetime(note.created_at)}")
            meta.setObjectName("NoteAuthorMeta")
            body = QLabel(note.text)
            body.setTextFormat(Qt.TextFormat.PlainText)
            body.setObjectName("NoteBodyText")
            body.setWordWrap(True)
            v.addWidget(meta)
            v.addWidget(body)
            self._notes_container.addWidget(card)

    def _on_version_clicked(self, row: int, _col: int) -> None:
        selected = self.version_table.payload_at(row)
        if isinstance(selected, InspectionRecord) and self._record is not None:
            if selected.session_id != self._record.session_id:
                self.version_selected.emit(selected)

    def _on_add_note(self) -> None:
        if self._record is None:
            return
        text = self.note_input.text().strip()
        if not text:
            return
        self.note_input.clear()
        self.note_added.emit(self._record.session_id, text)

    def set_narrow_mode(self, narrow: bool) -> None:
        if not self._compact:
            self.session_grid.set_columns(2 if narrow else 4)
            self.extra_session_grid.set_columns(2 if narrow else 3)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        win = self.window()
        ref_w = win.width() if win is not None and win is not self else self.width()
        if ref_w > 0 and not self._compact:
            narrow = ref_w < 1040 or (0 < self.width() < 680)
            self.set_narrow_mode(narrow)
