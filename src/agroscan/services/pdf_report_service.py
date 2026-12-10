"""PDF inspection certificate and report export entry points (Database Design v1.2).

The aggregate PDF lives in ``summary_pdf`` and the Excel workbook in
``excel_report``; both share ``report_common`` for theme and statistics.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import logging
from pathlib import Path
from typing import Optional, Sequence, Union
from xml.sax.saxutils import escape, escape as xml_escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Image as RLImage,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from agroscan.models.inspection_models import (
    BoxCode,
    DatabaseReportSnapshot,
    InspectionRecord,
    LotDecisionRecord,
    OrderSummary,
    ReviewerDecision,
    SessionStatus,
)
from agroscan.services.app_settings import AppSettings, ConnectionSettings
from agroscan.services.evidence_service import resolve_evidence_path
from agroscan.services.excel_report import write_excel_report
from agroscan.services.signed_lot_pdf import write_signed_lot_pdf
from agroscan.services.signing_service import compute_file_sha256
from agroscan.services.summary_pdf import page_decorator, write_summary_pdf
from agroscan.services.trend_summary_service import build_trend_aggregate_payload
from agroscan.ui.formatting import final_result_text, fmt_datetime, fmt_percent

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_EXPORTS_DIR = REPO_ROOT / "exports"
_LOG = logging.getLogger(__name__)

_FONT_REGISTERED = False
_BODY_FONT = "Helvetica"
_BOLD_FONT = "Helvetica-Bold"


def _ensure_unicode_font() -> tuple[str, str]:
    """Register a Unicode TTF font (Arial or bundled Inter) so Vietnamese user text renders cleanly."""
    global _FONT_REGISTERED, _BODY_FONT, _BOLD_FONT
    if _FONT_REGISTERED:
        return _BODY_FONT, _BOLD_FONT

    candidates = [
        (
            Path(r"C:\Windows\Fonts\arial.ttf"),
            Path(r"C:\Windows\Fonts\arialbd.ttf"),
        ),
        (
            REPO_ROOT / "src" / "agroscan" / "ui" / "resources" / "fonts" / "Inter-Variable.ttf",
            REPO_ROOT / "src" / "agroscan" / "ui" / "resources" / "fonts" / "Inter-Variable.ttf",
        ),
    ]
    for regular_path, bold_path in candidates:
        if regular_path.is_file():
            try:
                pdfmetrics.registerFont(TTFont("AgroSans", str(regular_path)))
                if bold_path.is_file():
                    pdfmetrics.registerFont(TTFont("AgroSans-Bold", str(bold_path)))
                else:
                    pdfmetrics.registerFont(TTFont("AgroSans-Bold", str(regular_path)))
                _BODY_FONT = "AgroSans"
                _BOLD_FONT = "AgroSans-Bold"
                break
            except Exception:
                continue

    _FONT_REGISTERED = True
    return _BODY_FONT, _BOLD_FONT


def _styles() -> dict[str, ParagraphStyle]:
    body_font, bold_font = _ensure_unicode_font()
    sample = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "AgroTitle",
            parent=sample["Heading1"],
            fontName=bold_font,
            fontSize=15.5,
            leading=19.5,
            textColor=colors.HexColor("#7A0C12"),
            spaceAfter=2 * mm,
        ),
        "subtitle": ParagraphStyle(
            "AgroSubtitle",
            parent=sample["Normal"],
            fontName=body_font,
            fontSize=9,
            leading=12.5,
            textColor=colors.HexColor("#475569"),
            spaceAfter=3.5 * mm,
        ),
        "section": ParagraphStyle(
            "AgroSection",
            parent=sample["Heading2"],
            fontName=bold_font,
            fontSize=11,
            leading=14.5,
            textColor=colors.HexColor("#B3131B"),
            spaceBefore=4 * mm,
            spaceAfter=2 * mm,
        ),
        "body": ParagraphStyle(
            "AgroBody",
            parent=sample["Normal"],
            fontName=body_font,
            fontSize=9,
            leading=12.5,
            textColor=colors.HexColor("#1E293B"),
        ),
        "cell": ParagraphStyle(
            "AgroCell",
            parent=sample["Normal"],
            fontName=body_font,
            fontSize=8,
            leading=10.5,
            textColor=colors.HexColor("#1E293B"),
            wordWrap="CJK",
        ),
        "cell_header": ParagraphStyle(
            "AgroCellHeader",
            parent=sample["Normal"],
            fontName=bold_font,
            fontSize=8.2,
            leading=10.5,
            textColor=colors.white,
        ),
        "mono": ParagraphStyle(
            "AgroMono",
            parent=sample["Code"],
            fontName="Courier",
            fontSize=7.8,
            leading=10,
            textColor=colors.HexColor("#334155"),
            wordWrap="CJK",
        ),
    }


def _p(value: object, style: ParagraphStyle) -> Paragraph:
    text = escape("" if value is None else str(value))
    return Paragraph(text, style)


def _default_table_style(body_font: str, bold_font: str) -> TableStyle:
    return TableStyle(
        [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#B3131B")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), bold_font),
            ("FONTSIZE", (0, 0), (-1, 0), 8.5),
            ("FONTNAME", (0, 1), (-1, -1), body_font),
            ("FONTSIZE", (0, 1), (-1, -1), 8),
            ("ALIGN", (0, 0), (-1, -1), "LEFT"),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7F3F3")]),
            ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#E3D5D6")),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ]
    )


def _wrap_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[object]],
    col_widths: Sequence[float],
    st: dict[str, ParagraphStyle],
    body_font: str,
    bold_font: str,
) -> Table:
    wrapped_rows: list[list[Paragraph]] = [
        [_p(h, st["cell_header"]) for h in headers]
    ]
    for r in rows:
        wrapped_rows.append([_p(cell, st["cell"]) for cell in r])
    tbl = Table(wrapped_rows, colWidths=list(col_widths), repeatRows=1)
    tbl.setStyle(_default_table_style(body_font, bold_font))
    return tbl


def _compute_record_digest(record: InspectionRecord) -> str:
    """Compute a deterministic SHA-256 certificate seal over the inspection record."""
    parts = [
        record.session.session_id,
        f"v{record.version}",
        record.session.box_code.text,
        record.session.order.order_code,
        record.session.order.lot_code or "LOT-01",
        record.session.product.code,
        record.assessment.recommendation.value,
        record.review.decision.value if record.review else "PENDING",
        *(ev.sha256 for ev in record.evidence if ev.sha256),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _fallback_snapshot(
    records: Sequence[InspectionRecord],
    summaries: Sequence[OrderSummary],
) -> DatabaseReportSnapshot:
    """Build a DatabaseReportSnapshot when callers pass only ``records`` and ``summaries``."""
    products_seen = {s.order.product.code: s.order.product for s in summaries}
    for r in records:
        products_seen.setdefault(r.session.product.code, r.session.product)
    total_boxes = sum(s.order.total_boxes for s in summaries)
    total_slots = sum(s.sample_size for s in summaries)
    total_images = sum(len(r.evidence) for r in records)
    total_units = sum(r.detection.total_objects for r in records)
    total_rules = sum(len(p.criteria) for p in products_seen.values())
    signed_lots = [s for s in summaries if s.order.lot_outcome]
    total_audits = sum(len(r.audit_trail) for r in records)

    table_counts = [
        ("users", "BASE TABLE", len({r.session.inspector for r in records} | {r.review.reviewer for r in records if r.review}), "Workstation accounts & reviewer privileges"),
        ("products", "BASE TABLE", len(products_seen), "Agricultural & aquatic product catalog"),
        ("inspection_profiles", "BASE TABLE", len(products_seen), "Versioned product profiles & detector settings"),
        ("quality_rules", "BASE TABLE", total_rules, "Defect ratio & zero-tolerance exclusion rules"),
        ("sampling_rules", "BASE TABLE", 1 if summaries else 0, "Verified AQL lot sampling lookup cells"),
        ("orders", "BASE TABLE", len(summaries), "Imported purchase/shipment orders"),
        ("lots", "BASE TABLE", len(summaries), "Shipment lots, declared boxes & locked sampling plans"),
        ("boxes", "BASE TABLE", total_boxes, "Physical box register & UUID scan tokens"),
        ("sample_selections", "BASE TABLE", total_slots, "Sampled box slots & authorized replacements"),
        ("inspections", "BASE TABLE", len(records), "Versioned inspection attempts & Maker-Checker reviews"),
        ("inspection_batches", "BASE TABLE", sum(1 for r in records if r.evidence), "Physical sub-batches per inspection attempt"),
        ("inspection_images", "BASE TABLE", total_images, "Immutable original & count images with SHA-256"),
        ("observed_products", "BASE TABLE", total_units, "Detected physical units & per-rule AI/review findings"),
        ("lot_decisions", "BASE TABLE", len(signed_lots), "RSA-PSS/SHA-256 signed lot manifests & outcomes"),
        ("audit_logs", "BASE TABLE", total_audits, "Immutable chronological audit & provenance log"),
        ("current_selections", "VIEW", total_slots, "Active non-replaced sample slots for latest plan revision"),
        ("latest_lot_decisions", "VIEW", len(signed_lots), "Most recent signed lot decision per lot"),
        ("box_rule_counts", "VIEW", len(records) * max(1, total_rules // max(1, len(products_seen))), "Distinct counted units & rule violations per inspection"),
    ]

    lot_rows: list[dict[str, object]] = []
    selection_rows: list[dict[str, object]] = []
    decision_rows: list[dict[str, object]] = []
    for s in summaries:
        o = s.order
        active_slots = s.sample_size
        pending_first = max(0, s.pending - s.reinspect)
        lot_rows.append({
            "lot_id": o.lot_id or 0,
            "order_code": o.order_code,
            "lot_code": o.lot_code or "LOT-01",
            "container_ref": "—",
            "product_code": o.product.code,
            "product_name": o.product.name,
            "category": o.product.category,
            "supplier": o.supplier,
            "customer": "—",
            "declared_boxes": o.total_boxes,
            "plan_status": "Unlocked" if s.required_boxes == 0 else "Active",
            "plan_version": 1 if active_slots else None,
            "sample_n": active_slots,
            "aql_spec": "Configured sampling plan" if s.required_boxes is not None else "Full order",
            "ac": 0,
            "re": 1,
            "active_slots": active_slots,
            "passed_slots": s.passed,
            "failed_slots": s.failed,
            "pending_slots": pending_first,
            "reinspect_slots": s.reinspect,
            "draft_slots": s.in_progress,
            "unstarted_slots": s.remaining,
            "total_attempts": sum(1 for r in records if r.session.order.order_code == o.order_code),
            "completion_pct": s.completion_rate,
            "sampling_rec": o.sampling_recommendation or "—",
            "decision_version": o.decision_version,
            "signed_outcome": o.lot_outcome or "—",
            "override_reason": o.override_reason or "",
            "signer": "—",
            "signed_at": None,
        })
        if o.lot_outcome:
            decision_rows.append({
                "decision_id": o.decision_version or 1,
                "order_code": o.order_code,
                "lot_code": o.lot_code or "LOT-01",
                "version": f"v{o.decision_version or 1}",
                "signer": "reviewer",
                "defective_d": s.failed,
                "ac_re": "Ac=0 / Re=1",
                "recommendation": o.sampling_recommendation or "—",
                "outcome": o.lot_outcome,
                "override_reason": o.override_reason or "—",
                "signed_at": o.created_at,
                "manifest_sha256": "",
            })
        for box_no in range(1, o.total_boxes + 1):
            bc = BoxCode(o.order_code, box_no, o.total_boxes)
            is_sampled = box_no <= active_slots
            selection_rows.append({
                "order_code": o.order_code,
                "lot_code": o.lot_code or "LOT-01",
                "box_number": box_no,
                "box_code": f"BOX-{box_no:04d}",
                "qr_label": bc.text,
                "scan_token": "—",
                "selection_id": box_no if is_sampled else None,
                "plan_version": "r1" if is_sampled else "—",
                "slot_no": str(box_no) if is_sampled else "Not sampled",
                "is_active": "Yes" if is_sampled else "Spare",
                "replaces_id": "—",
                "reason": "—",
                "selected_at": o.created_at if is_sampled else None,
            })

    attempt_rows: list[dict[str, object]] = []
    evidence_rows: list[dict[str, object]] = []
    audit_rows: list[dict[str, object]] = []
    for r in records:
        db_state = (
            "reviewed" if (r.review and r.review.decision != ReviewerDecision.RE_INSPECT)
            else "reinspect" if (r.review and r.review.decision == ReviewerDecision.RE_INSPECT)
            else "submitted" if r.status == SessionStatus.PENDING_REVIEW
            else "draft"
        )
        box_res = (
            "conforming" if (r.review and r.review.decision == ReviewerDecision.PASS)
            else "nonconforming" if (r.review and r.review.decision == ReviewerDecision.FAIL)
            else "—"
        )
        attempt_rows.append({
            "inspection_id": r.session_id,
            "attempt_no": f"v{r.version}",
            "previous_id": "—",
            "order_code": r.session.order.order_code,
            "lot_code": r.session.order.lot_code or "LOT-01",
            "slot_no": r.session.box_code.box_number,
            "box_qr": r.session.box_code.text,
            "product_code": r.session.product.code,
            "product_name": r.session.product.name,
            "inspector": r.session.inspector,
            "station_code": r.session.station,
            "db_state": db_state,
            "whole_box_confirmed": "Yes" if r.whole_box_confirmed else "No",
            "batch_count": 1 if r.evidence else 0,
            "image_count": len(r.evidence),
            "counted_units": r.detection.total_objects,
            "rule_summary": ", ".join(f"{k}: {v}" for k, v in r.detection.class_counts.items()) or "—",
            "machine_outcome": r.assessment.recommendation.value.lower(),
            "reviewer": r.review.reviewer if r.review else "—",
            "box_result": box_res,
            "final_outcome": final_result_text(r, lang="en"),
            "in_signed_manifest": "Yes" if r.session_id in r.session.order.signed_attempts else "No",
            "started_at": r.session.started_at,
            "submitted_at": r.session.started_at,
            "reviewed_at": r.review.reviewed_at if r.review else None,
            "review_note": r.review.notes if r.review else "",
        })
        for idx, ev in enumerate(r.evidence, start=1):
            is_cnt = idx == len(r.evidence)
            evidence_rows.append({
                "inspection_id": r.session_id,
                "box_qr": r.session.box_code.text,
                "batch_no": 1,
                "coverage_note": ev.zone.value if ev.zone else "—",
                "image_id": idx,
                "is_count_image": "Yes" if is_cnt else "No",
                "source_kind": ev.source_kind,
                "usage_context": "demo" if ev.demo_image else "operational",
                "dimensions": f"{ev.width_px}x{ev.height_px}" if ev.width_px else "—",
                "counted_units": r.detection.total_objects if is_cnt else 0,
                "warnings": "—",
                "captured_at": ev.captured_at,
                "object_key": ev.relative_path or "(in-memory)",
                "sha256": ev.sha256 or "",
            })
        for ev_log in r.audit_trail:
            audit_rows.append({
                "id": len(audit_rows) + 1,
                "occurred_at": ev_log.timestamp,
                "actor": ev_log.actor,
                "role": ev_log.role,
                "action": ev_log.action,
                "target_type": "inspection",
                "target_key": r.session_id,
            })

    catalog_rule_rows: list[dict[str, object]] = []
    for p in products_seen.values():
        if p.criteria:
            for c in p.criteria:
                catalog_rule_rows.append({
                    "product_code": p.code,
                    "product_name": p.name,
                    "category": p.category,
                    "profile_version": "v1",
                    "reference": f"Profile / {p.code}",
                    "approved": "Yes",
                    "rule_code": c.defect_class,
                    "rule_type": "exclusion" if c.is_critical else "ratio",
                    "operator": "—" if c.is_critical else c.operator,
                    "limit_ratio": "0.0% (Exclusion)" if c.is_critical else f"{c.max_ratio * 100:.1f}%",
                    "source_clause": "Configured",
                })
        else:
            catalog_rule_rows.append({
                "product_code": p.code,
                "product_name": p.name,
                "category": p.category,
                "profile_version": "v1",
                "reference": f"Profile / {p.code}",
                "approved": "Yes",
                "rule_code": "—",
                "rule_type": "—",
                "operator": "—",
                "limit_ratio": "—",
                "source_clause": "—",
            })

    return DatabaseReportSnapshot(
        backend_mode="AgroScan v1.2 Snapshot",
        schema_name="agroscan",
        table_counts=table_counts,
        lot_rows=lot_rows,
        selection_rows=selection_rows,
        attempt_rows=attempt_rows,
        evidence_rows=evidence_rows,
        catalog_rule_rows=catalog_rule_rows,
        sampling_rule_rows=[],
        decision_rows=decision_rows,
        user_rows=[],
        audit_rows=audit_rows,
    )


def export_inspection_record_pdf(
    record: InspectionRecord,
    output_path: Optional[Union[Path, str]] = None,
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
) -> Path:
    """Generate a single-attempt PDF Inspection Certificate aligned with Database Design v1.2."""
    body_font, bold_font = _ensure_unicode_font()
    st = _styles()

    if output_path is None:
        DEFAULT_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
        safe_id = record.session.session_id.replace(":", "_")
        target = DEFAULT_EXPORTS_DIR / f"Certificate_{safe_id}.pdf"
    else:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)

    doc = SimpleDocTemplate(
        str(target),
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=19 * mm,
        bottomMargin=16 * mm,
        title=f"AgroScan Certificate - {record.session.session_id}",
    )

    story = []
    session = record.session
    order = session.order
    product = session.product
    det = record.detection
    ass = record.assessment
    cert_sha256 = _compute_record_digest(record)

    # 1. Header
    story.append(Paragraph("Quality Inspection Certificate", st["title"]))
    story.append(
        Paragraph(
            f"Generated: {fmt_datetime(datetime.now())}   |   "
            f"Attempt: {session.session_id} (v{record.version})   |   "
            f"Final Outcome: {final_result_text(record, lang='en')}",
            st["subtitle"],
        )
    )

    # 2. Order, Lot & Inspection Attempt metadata table
    story.append(Paragraph("1. Order, Lot & Inspection Attempt Metadata", st["section"]))
    signed_lot_str = (
        f"v{order.decision_version} · {order.lot_outcome}"
        + (" (Exception)" if order.override_reason else "")
        if order.lot_outcome
        else "None recorded"
    )
    meta_rows = [
        [
            "Order / Lot Code",
            f"{order.order_code} / {order.lot_code or 'LOT-01'}",
            "Box QR & Attempt",
            f"{session.box_code.text} (v{record.version})",
        ],
        ["Product", f"{product.name} ({product.code})", "Supplier", order.supplier],
        [
            "Declared Lot Size",
            f"{order.total_boxes} boxes"
            + (f" ({order.expected_quantity} units)" if order.expected_quantity is not None else ""),
            "Station / Inspector",
            f"{session.station} / {session.inspector}",
        ],
        [
            "Started At",
            fmt_datetime(session.started_at),
            "Whole-Box Confirmed",
            "Recorded (Yes)" if record.whole_box_confirmed else "Not recorded",
        ],
        [
            "AI Recommendation",
            ass.recommendation.value,
            "Reviewer Decision",
            record.review.decision.value if record.review else "Pending Review",
        ],
        [
            "Signed Lot Decision",
            signed_lot_str,
            "In Signed Manifest",
            "Yes" if record.session_id in order.signed_attempts else "No",
        ],
    ]
    story.append(
        _wrap_table(
            ["Field", "Value", "Field", "Value"],
            meta_rows,
            [36 * mm, 53 * mm, 36 * mm, 53 * mm],
            st,
            body_font,
            bold_font,
        )
    )

    # 3. YOLO Detection & Quality Rules Evaluation Table
    story.append(
        Paragraph(
            f"2. Counted Physical Units & Quality Rules Evaluation "
            f"(Counted Units: {det.total_objects}, Mean Confidence: {fmt_percent(det.mean_confidence)})",
            st["section"],
        )
    )
    criteria_map = {c.defect_class: c for c in product.criteria}
    defect_rows: list[list[str]] = []
    ordered_classes: list[str] = list(product.detect_classes)
    for extra_cls in det.class_counts:
        if extra_cls not in ordered_classes:
            ordered_classes.append(extra_cls)

    seen_rules: set[str] = set()
    for cls in ordered_classes:
        seen_rules.add(cls)
        cnt = det.class_counts.get(cls, 0)
        ratio = det.ratio(cls)
        crit = criteria_map.get(cls)
        if crit is None:
            limit_str, crit_str, status_str = "—", "No", "Counted"
        else:
            limit_str = "0.0% (Exclusion)" if crit.is_critical else f"{crit.operator} {fmt_percent(crit.max_ratio)}"
            crit_str = "YES" if crit.is_critical else "No"
            failed = (crit.is_critical and cnt > 0) or (
                crit.operator == "ge" and ratio >= crit.max_ratio
            ) or (crit.operator != "ge" and ratio > crit.max_ratio)
            status_str = "VIOLATED" if failed else "Within Limit"
        defect_rows.append(
            [cls.replace("_", " ").capitalize(), str(cnt), fmt_percent(ratio), limit_str, crit_str, status_str]
        )

    for rule_code, crit in criteria_map.items():
        if rule_code in seen_rules:
            continue
        ratio = ass.defect_ratios.get(rule_code, 0.0)
        cnt = round(ratio * det.total_objects)
        limit_str = "0.0% (Exclusion)" if crit.is_critical else f"{crit.operator} {fmt_percent(crit.max_ratio)}"
        crit_str = "YES" if crit.is_critical else "No"
        failed = (crit.is_critical and cnt > 0) or (
            crit.operator == "ge" and ratio >= crit.max_ratio
        ) or (crit.operator != "ge" and ratio > crit.max_ratio)
        defect_rows.append(
            [
                f"Rule: {rule_code}",
                str(cnt),
                fmt_percent(ratio),
                limit_str,
                crit_str,
                "VIOLATED" if failed else "Within Limit",
            ]
        )

    if not defect_rows:
        defect_rows.append(["—", "0", "0.0%", "—", "No", "No observations recorded"])

    story.append(
        _wrap_table(
            ["Class / Rule", "Count", "Measured Ratio", "Rule Limit", "Exclusion?", "Evaluation"],
            defect_rows,
            [36 * mm, 18 * mm, 26 * mm, 32 * mm, 22 * mm, 44 * mm],
            st,
            body_font,
            bold_font,
        )
    )
    if ass.reasons:
        story.append(Spacer(1, 2 * mm))
        for reason in ass.reasons:
            story.append(_p(f"• {reason}", st["body"]))

    # 4. Qwen-VL Deep Analysis (if performed)
    if record.deep_analysis is not None and not record.deep_analysis.is_error:
        vlm = record.deep_analysis
        story.append(Paragraph(f"3. Qwen-VL Deep Analysis ({vlm.model or 'Qwen-VL'})", st["section"]))
        story.append(_p(f"Assessment: {vlm.assessment}", st["body"]))
        if vlm.suggestion:
            story.append(_p(f"Suggestion: {vlm.suggestion}", st["body"]))
        for obs in vlm.observations:
            story.append(_p(f"  - {obs}", st["body"]))

    # 5. Reviewer Sign-off
    if record.review is not None:
        rev = record.review
        story.append(Paragraph("4. Independent Maker-Checker Review Sign-Off", st["section"]))
        story.append(
            _p(
                f"Decision: {rev.decision.value}   |   Reviewer: {rev.reviewer}   |   "
                f"Reviewed At: {fmt_datetime(rev.reviewed_at)}",
                st["body"],
            )
        )
        if rev.notes:
            story.append(_p(f"Reviewer Notes: {rev.notes}", st["body"]))

    # 6. Evidence Images & SHA-256 Integrity Hashes
    story.append(Paragraph("5. Evidence Photographs & SHA-256 Integrity Hashes", st["section"]))
    if not record.evidence:
        story.append(Paragraph("No evidence images recorded for this attempt.", st["body"]))
    else:
        ev_rows = []
        embedded_flowables = []
        for idx, ev in enumerate(record.evidence, start=1):
            is_cnt = "Yes" if idx == len(record.evidence) else "No"
            ev_rows.append(
                [
                    str(idx),
                    is_cnt,
                    fmt_datetime(ev.captured_at),
                    ev.relative_path or "(in-memory)",
                    ev.sha256 or "(not hashed)",
                ]
            )
            img_path = resolve_evidence_path(ev, settings=settings)
            if img_path is not None and img_path.is_file():
                try:
                    rl_img = RLImage(
                        str(img_path),
                        width=75 * mm,
                        height=52 * mm,
                        kind="proportional",
                        lazy=0,
                    )
                    _ = (rl_img.imageWidth, rl_img.imageHeight)
                    embedded_flowables.append(rl_img)
                except Exception as exc:
                    _LOG.warning(
                        "Skipping unreadable or corrupt evidence thumbnail %s in PDF export: %s",
                        img_path,
                        exc,
                    )

        story.append(
            _wrap_table(
                ["#", "Count Img", "Captured At", "Object Key / Path", "SHA-256 Digest (64 hex chars)"],
                ev_rows,
                [8 * mm, 18 * mm, 30 * mm, 46 * mm, 76 * mm],
                st,
                body_font,
                bold_font,
            )
        )

        if embedded_flowables:
            story.append(Spacer(1, 3 * mm))
            pairs = [embedded_flowables[i : i + 2] for i in range(0, len(embedded_flowables), 2)]
            for pair in pairs:
                if len(pair) == 1:
                    pair.append(Spacer(1, 1))
            img_table = Table(pairs, colWidths=[88 * mm, 88 * mm])
            story.append(img_table)

    # 7. Certificate SHA-256 Seal
    story.append(Spacer(1, 5 * mm))
    story.append(_p(f"Certificate SHA-256 Seal: {cert_sha256}", st["mono"]))

    draw = page_decorator(body_font, bold_font, "Inspection Certificate")
    doc.build(story, onFirstPage=draw, onLaterPages=draw)
    return target


def export_signed_lot_pdf(
    decision: LotDecisionRecord,
    output_path: Optional[Union[Path, str]] = None,
    *,
    exporter: str = "system",
) -> tuple[Path, str]:
    """Generate an English Signed-Lot PDF for one verified decision and return ``(path, sha256)``."""
    body_font, bold_font = _ensure_unicode_font()
    if output_path is None:
        DEFAULT_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
        safe_order = str(decision.order_code).replace(":", "_").replace("/", "_")
        safe_lot = str(decision.lot_code).replace(":", "_").replace("/", "_")
        target = DEFAULT_EXPORTS_DIR / f"SignedLot_{safe_order}_{safe_lot}_v{decision.version}.pdf"
    else:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
    return write_signed_lot_pdf(decision, target, body_font, bold_font, exporter=exporter)


def export_summary_report_pdf(
    records: Sequence[InspectionRecord],
    summaries: Sequence[OrderSummary],
    output_path: Optional[Union[Path, str]] = None,
    title: str = "Quality Inspection Report",
    filter_description: str = "All Products & Dates",
    snapshot: Optional[DatabaseReportSnapshot] = None,
    trend_summary: str = "",
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
) -> Path:
    """Generate the detailed aggregate PDF report (charts, tables, inspection cards)."""
    body_font, bold_font = _ensure_unicode_font()
    if output_path is None:
        DEFAULT_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
        target = DEFAULT_EXPORTS_DIR / f"AgroScan_Report_{datetime.now():%Y%m%d_%H%M%S}.pdf"
    else:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
    return write_summary_pdf(
        snapshot or _fallback_snapshot(records, summaries),
        records,
        target,
        title,
        filter_description,
        body_font,
        bold_font,
        settings,
        trend_summary=trend_summary,
    )


def export_report_excel(
    records: Sequence[InspectionRecord],
    summaries: Sequence[OrderSummary],
    output_path: Optional[Union[Path, str]] = None,
    snapshot: Optional[DatabaseReportSnapshot] = None,
    trend_summary: str = "",
    filter_description: str = "All Products & Dates",
    *,
    date_range: str = "All dates",
    exporter: str = "system",
    report_version: str = "v1.2",
    include_trend_summary: bool = True,
) -> Path:
    """Export the statistics workbook (Dashboard, Inspections, Lots, Evidence)."""
    if output_path is None:
        DEFAULT_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
        target = DEFAULT_EXPORTS_DIR / f"AgroScan_Report_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    else:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
    snap = snapshot or _fallback_snapshot(records, summaries)
    subtitle = (
        f"Generated {fmt_datetime(datetime.now())}   |   Filter: {filter_description}"
        f"   |   Exporter: {exporter}   |   Source: {snap.backend_mode}"
    )
    extra_trend_payload = build_trend_aggregate_payload(records, summaries) if (trend_summary or "").strip() else None
    return write_excel_report(
        snap,
        target,
        subtitle,
        date_range=date_range,
        filter_summary=filter_description,
        exporter=exporter,
        report_version=report_version,
        include_trend_summary=include_trend_summary,
        trend_summary=trend_summary,
        filter_description=filter_description,
        trend_payload=extra_trend_payload,
    )
