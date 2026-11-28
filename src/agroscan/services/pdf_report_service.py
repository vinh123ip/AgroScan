"""PDF Inspection Certificate & Excel Summary Export Service (Database Design v1.2).

Uses ``reportlab`` to generate tamper-evident PDF inspection certificates and
Database v1.2 multi-table summary reports, and ``openpyxl`` to generate
multi-sheet Excel workbooks covering all 15 base tables and 3 views of the
``agroscan`` PostgreSQL v1.2 schema.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
from pathlib import Path
from typing import Optional, Sequence, Union
from xml.sax.saxutils import escape

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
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
    OrderSummary,
    ReviewerDecision,
    SessionStatus,
)
from agroscan.services.app_settings import AppSettings, ConnectionSettings
from agroscan.services.evidence_service import resolve_evidence_path
from agroscan.ui.formatting import final_result_text, fmt_datetime, fmt_percent

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_EXPORTS_DIR = REPO_ROOT / "exports"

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
            textColor=colors.HexColor("#0F172A"),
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
            textColor=colors.HexColor("#1E293B"),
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
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E293B")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), bold_font),
            ("FONTSIZE", (0, 0), (-1, 0), 8.5),
            ("FONTNAME", (0, 1), (-1, -1), body_font),
            ("FONTSIZE", (0, 1), (-1, -1), 8),
            ("ALIGN", (0, 0), (-1, -1), "LEFT"),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
            ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#CBD5E1")),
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
        topMargin=16 * mm,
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
    story.append(Paragraph("AGROSCAN — QUALITY INSPECTION CERTIFICATE (DB v1.2)", st["title"]))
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
                    rl_img = RLImage(str(img_path), width=75 * mm, height=52 * mm, kind="proportional")
                    embedded_flowables.append(rl_img)
                except Exception:
                    pass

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

    doc.build(story)
    return target


def export_summary_report_pdf(
    records: Sequence[InspectionRecord],
    summaries: Sequence[OrderSummary],
    output_path: Optional[Union[Path, str]] = None,
    title: str = "AGROSCAN — DATABASE v1.2 INSPECTION & KPI REPORT",
    filter_description: str = "All Products & Dates",
    snapshot: Optional[DatabaseReportSnapshot] = None,
) -> Path:
    """Generate an aggregate PDF report aligned with Database Design v1.2 (15 tables & 3 views)."""
    body_font, bold_font = _ensure_unicode_font()
    st = _styles()
    snap = snapshot or _fallback_snapshot(records, summaries)

    if output_path is None:
        DEFAULT_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
        target = DEFAULT_EXPORTS_DIR / f"AgroScan_Report_{datetime.now():%Y%m%d_%H%M%S}.pdf"
    else:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)

    doc = SimpleDocTemplate(
        str(target),
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=title,
    )

    base_tables_cnt = sum(1 for _, kind, _, _ in snap.table_counts if kind == "BASE TABLE")
    views_cnt = sum(1 for _, kind, _, _ in snap.table_counts if kind == "VIEW")
    total_active_slots = sum(int(r["active_slots"]) for r in snap.lot_rows)
    reviewed_slots = sum(int(r["passed_slots"]) + int(r["failed_slots"]) for r in snap.lot_rows)

    story = [
        Paragraph(title, st["title"]),
        _p(
            f"Generated: {fmt_datetime(datetime.now())}   |   Source: {snap.backend_mode}   |   "
            f"Schema: {snap.schema_name} ({base_tables_cnt} tables, {views_cnt} views)   |   "
            f"Filter: {filter_description}   |   Lots: {len(snap.lot_rows)}   |   "
            f"Sample Slots Reviewed: {reviewed_slots}/{total_active_slots}   |   "
            f"Attempts: {len(snap.attempt_rows)}",
            st["subtitle"],
        ),
    ]

    # Section 1: Database Design v1.2 Schema Inventory (15 Base Tables & 3 Views)
    story.append(
        Paragraph(
            f"1. Database Design v1.2 Schema & Record Counts ({base_tables_cnt} Base Tables · {views_cnt} Views)",
            st["section"],
        )
    )
    inv_rows = [
        [str(idx), f"{snap.schema_name}.{name}", kind, str(cnt), desc]
        for idx, (name, kind, cnt, desc) in enumerate(snap.table_counts, start=1)
    ]
    story.append(
        _wrap_table(
            ["#", "Schema Object", "Type", "Rows", "Domain Role"],
            inv_rows,
            [9 * mm, 46 * mm, 24 * mm, 16 * mm, 87 * mm],
            st,
            body_font,
            bold_font,
        )
    )

    # Section 2: Lot & Order AQL Sampling Summary
    story.append(
        Paragraph(
            "2. Order, Lot & AQL Sampling Summary (orders · lots · sampling_rules · current_selections · latest_lot_decisions)",
            st["section"],
        )
    )
    lot_pdf_rows = []
    for r in snap.lot_rows:
        active_s = int(r["active_slots"])
        dec_txt = str(r["signed_outcome"])
        if r.get("decision_version") and dec_txt != "—":
            dec_txt = f"v{r['decision_version']} · {dec_txt}"
            if r.get("override_reason"):
                dec_txt += " (Exception)"
        lot_pdf_rows.append([
            f"{r['order_code']}\n({r['lot_code']})",
            f"{r['product_name']} ({r['product_code']})",
            str(r["declared_boxes"]),
            f"{active_s} ({r['plan_status']})" if active_s else str(r["plan_status"]),
            str(r["passed_slots"]),
            str(r["failed_slots"]),
            f"{r['pending_slots']}P / {r['reinspect_slots']}R / {r['draft_slots']}D",
            str(r["unstarted_slots"]) if active_s else "—",
            dec_txt,
        ])
    if not lot_pdf_rows:
        lot_pdf_rows.append(["—", "No lots matched", "0", "—", "0", "0", "0", "—", "—"])
    story.append(
        _wrap_table(
            ["Order / Lot", "Product", "Boxes (N)", "Sample (n)", "Pass", "Fail", "Pend/Re/Dr", "Rem.", "Signed Decision"],
            lot_pdf_rows,
            [27 * mm, 27 * mm, 15 * mm, 24 * mm, 11 * mm, 11 * mm, 22 * mm, 12 * mm, 33 * mm],
            st,
            body_font,
            bold_font,
        )
    )

    # Section 3: Sample Selections & Replacements
    story.append(
        Paragraph("3. Box Register & Sample Selections (boxes · sample_selections · current_selections)", st["section"])
    )
    sampled_only = [s for s in snap.selection_rows if s["slot_no"] != "Not sampled"] or snap.selection_rows[:15]
    sel_pdf_rows = [
        [
            f"{s['order_code']} ({s['lot_code']})",
            str(s["qr_label"]),
            str(s["plan_version"]),
            str(s["slot_no"]),
            str(s["is_active"]),
            f"Replaces {s['replaces_id']}: {s['reason']}" if s["replaces_id"] != "—" else str(s["scan_token"])[:18],
        ]
        for s in sampled_only
    ]
    if not sel_pdf_rows:
        sel_pdf_rows.append(["—", "No selections recorded", "—", "—", "—", "—"])
    story.append(
        _wrap_table(
            ["Order / Lot", "Box QR Label", "Plan", "Slot", "Status", "Replacement / Scan Token"],
            sel_pdf_rows,
            [30 * mm, 38 * mm, 14 * mm, 14 * mm, 24 * mm, 62 * mm],
            st,
            body_font,
            bold_font,
        )
    )

    # Section 4: Inspection Attempts, Batches & Rule Counts
    story.append(
        Paragraph(
            "4. Inspection Attempts, Batches & Counted Units (inspections · inspection_batches · observed_products · box_rule_counts)",
            st["section"],
        )
    )
    att_pdf_rows = [
        [
            f"{a['inspection_id']} ({a['attempt_no']})",
            str(a["box_qr"]),
            str(a["db_state"]),
            f"{a['batch_count']}B / {a['image_count']}I / {a['counted_units']}U",
            str(a["rule_summary"]),
            str(a["final_outcome"]),
            fmt_datetime(a["started_at"]) if isinstance(a["started_at"], datetime) else "—",
        ]
        for a in snap.attempt_rows
    ]
    if not att_pdf_rows:
        att_pdf_rows.append(["—", "No inspection attempts matched", "—", "—", "—", "—", "—"])
    story.append(
        _wrap_table(
            ["Attempt (Ver)", "Box QR", "DB State", "Batches/Imgs/Units", "Rule Counts", "Outcome", "Started"],
            att_pdf_rows,
            [28 * mm, 34 * mm, 18 * mm, 24 * mm, 30 * mm, 24 * mm, 24 * mm],
            st,
            body_font,
            bold_font,
        )
    )

    # Section 5: Evidence Images & SHA-256 Hashes
    story.append(Paragraph("5. Evidence Images & SHA-256 Digests (inspection_images)", st["section"]))
    ev_pdf_rows = [
        [
            str(e["inspection_id"]),
            f"B{e['batch_no']}",
            str(e["is_count_image"]),
            f"{e['source_kind']} ({e['usage_context']})",
            str(e["object_key"]),
            (str(e["sha256"])[:20] + "…") if e["sha256"] else "—",
        ]
        for e in snap.evidence_rows
    ]
    if not ev_pdf_rows:
        ev_pdf_rows.append(["—", "—", "—", "—", "No evidence images in scope", "—"])
    story.append(
        _wrap_table(
            ["Attempt", "Batch", "Count?", "Source", "Object Key", "SHA-256 (prefix)"],
            ev_pdf_rows,
            [24 * mm, 14 * mm, 14 * mm, 32 * mm, 52 * mm, 46 * mm],
            st,
            body_font,
            bold_font,
        )
    )

    # Section 6: Signed Lot Decisions
    story.append(Paragraph("6. Signed Lot Decisions (lot_decisions · RSA-PSS / SHA-256)", st["section"]))
    dec_pdf_rows = [
        [
            f"{d['order_code']} ({d['lot_code']})",
            str(d["version"]),
            str(d["signer"]),
            f"d={d['defective_d']} ({d['ac_re']})",
            f"{d['recommendation']} -> {d['outcome']}",
            str(d["override_reason"]),
        ]
        for d in snap.decision_rows
    ]
    if not dec_pdf_rows:
        dec_pdf_rows.append(["—", "—", "—", "—", "No signed lot decisions in scope", "—"])
    story.append(
        _wrap_table(
            ["Order / Lot", "Ver", "Signer", "Defects (AQL)", "Rec -> Signed", "Reason / Override"],
            dec_pdf_rows,
            [30 * mm, 12 * mm, 28 * mm, 28 * mm, 28 * mm, 56 * mm],
            st,
            body_font,
            bold_font,
        )
    )

    report_digest = hashlib.sha256(
        "|".join(
            [*(f"{n}:{c}" for n, _, c, _ in snap.table_counts), *(str(a["inspection_id"]) for a in snap.attempt_rows)]
        ).encode("utf-8")
    ).hexdigest()
    story.append(Spacer(1, 4 * mm))
    story.append(_p(f"Report Batch SHA-256 Digest: {report_digest}", st["mono"]))

    doc.build(story)
    return target


def export_report_excel(
    records: Sequence[InspectionRecord],
    summaries: Sequence[OrderSummary],
    output_path: Optional[Union[Path, str]] = None,
    snapshot: Optional[DatabaseReportSnapshot] = None,
    filter_description: str = "All Products & Dates",
) -> Path:
    """Export Database Design v1.2 schema counts and all 15-table domain data to Excel (.xlsx)."""
    if output_path is None:
        DEFAULT_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
        target = DEFAULT_EXPORTS_DIR / f"AgroScan_Report_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    else:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)

    snap = snapshot or _fallback_snapshot(records, summaries)

    wb = openpyxl.Workbook()
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    alt_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10)
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    def _fmt_cell(val: object) -> object:
        if isinstance(val, datetime):
            return fmt_datetime(val)
        return val

    def _style_sheet(ws, headers: list[str], rows: list[list[object]]) -> None:
        ws.append(headers)
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="left", vertical="center")
            cell.border = thin_border
        for idx, row_data in enumerate(rows):
            ws.append([_fmt_cell(v) for v in row_data])
            r_idx = ws.max_row
            for col_idx in range(1, len(headers) + 1):
                c = ws.cell(row=r_idx, column=col_idx)
                c.font = body_font
                c.border = thin_border
                if idx % 2 == 1:
                    c.fill = alt_fill
        ws.freeze_panes = "A2"
        for col_idx in range(1, len(headers) + 1):
            col_letter = get_column_letter(col_idx)
            max_len = max(
                len(str(ws.cell(row=r, column=col_idx).value or ""))
                for r in range(1, ws.max_row + 1)
            )
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 56)

    # Sheet 1: DB v1.2 Overview (15 Base Tables + 3 Views)
    ws_overview = wb.active
    ws_overview.title = "DB v1.2 Overview"
    overview_rows: list[list[object]] = [
        [idx, f"{snap.schema_name}.{name}", kind, cnt, desc, snap.backend_mode, filter_description]
        for idx, (name, kind, cnt, desc) in enumerate(snap.table_counts, start=1)
    ]
    _style_sheet(
        ws_overview,
        ["#", "Schema Object", "Object Kind", "Row Count", "Domain Description", "Data Source", "Filter Scope"],
        overview_rows,
    )

    # Sheet 2: Lot & Order Summary (orders + lots + sampling_rules + current_selections + latest_lot_decisions)
    ws_lots = wb.create_sheet("Lot & Order Summary")
    lot_excel_rows: list[list[object]] = []
    for r in snap.lot_rows:
        active_s = int(r["active_slots"])
        reviewed_s = int(r["passed_slots"]) + int(r["failed_slots"])
        pass_rate = f"{(int(r['passed_slots']) / reviewed_s * 100):.1f}%" if reviewed_s > 0 else "—"
        lot_excel_rows.append([
            r["order_code"],
            r["lot_code"],
            r["container_ref"],
            r["product_code"],
            r["product_name"],
            r["category"],
            r["supplier"],
            r["declared_boxes"],
            r["plan_status"],
            active_s,
            r["aql_spec"],
            r["passed_slots"],
            r["failed_slots"],
            r["pending_slots"],
            r["reinspect_slots"],
            r["draft_slots"],
            r["unstarted_slots"],
            r["total_attempts"],
            f"{r['completion_pct']:.1f}%" if active_s else "—",
            pass_rate,
            r["sampling_rec"],
            f"v{r['decision_version']} · {r['signed_outcome']}" if r.get("decision_version") else r["signed_outcome"],
            r["override_reason"] or "—",
        ])
    _style_sheet(
        ws_lots,
        [
            "Order Code",
            "Lot Code",
            "Container Ref",
            "Product Code",
            "Product Name",
            "Category",
            "Supplier",
            "Declared Boxes (N)",
            "Sampling Plan Status",
            "Active Sample Slots (n)",
            "AQL Rule",
            "Passed Slots",
            "Failed Slots",
            "Pending Review",
            "Re-inspect",
            "Draft (In Progress)",
            "Unstarted Slots",
            "Total Attempts",
            "Slot Completion",
            "Reviewed Pass Rate",
            "System Lot Rec.",
            "Signed Lot Decision",
            "Override Reason",
        ],
        lot_excel_rows,
    )

    # Sheet 3: Boxes & Sample Plan (boxes + sample_selections + current_selections)
    ws_boxes = wb.create_sheet("Boxes & Sample Plan")
    _style_sheet(
        ws_boxes,
        [
            "Order Code",
            "Lot Code",
            "Box No",
            "Register Code",
            "QR Label",
            "Scan Token (UUID)",
            "Plan Revision",
            "Sample Slot",
            "Slot Status",
            "Replaces Selection ID",
            "Replacement Reason",
            "Selected At",
        ],
        [
            [
                s["order_code"],
                s["lot_code"],
                s["box_number"],
                s["box_code"],
                s["qr_label"],
                s["scan_token"],
                s["plan_version"],
                s["slot_no"],
                s["is_active"],
                s["replaces_id"],
                s["reason"],
                s["selected_at"],
            ]
            for s in snap.selection_rows
        ],
    )

    # Sheet 4: Inspection Attempts (inspections + box_rule_counts)
    ws_attempts = wb.create_sheet("Inspection Attempts")
    _style_sheet(
        ws_attempts,
        [
            "Inspection ID",
            "Attempt Version",
            "Previous Attempt",
            "Order Code",
            "Lot Code",
            "Slot No",
            "Box QR",
            "Product Code",
            "Product Name",
            "Inspector",
            "Station",
            "DB State",
            "Whole-Box Confirmed",
            "Batches",
            "Images",
            "Counted Units",
            "Rule Counts (Affected/Total)",
            "Machine Outcome",
            "Reviewer",
            "Box Result",
            "Final Outcome",
            "In Signed Manifest",
            "Started At",
            "Reviewed At",
            "Review Note",
        ],
        [
            [
                a["inspection_id"],
                a["attempt_no"],
                a["previous_id"],
                a["order_code"],
                a["lot_code"],
                a["slot_no"],
                a["box_qr"],
                a["product_code"],
                a["product_name"],
                a["inspector"],
                a["station_code"],
                a["db_state"],
                a["whole_box_confirmed"],
                a["batch_count"],
                a["image_count"],
                a["counted_units"],
                a["rule_summary"],
                a["machine_outcome"],
                a["reviewer"],
                a["box_result"],
                a["final_outcome"],
                a["in_signed_manifest"],
                a["started_at"],
                a["reviewed_at"],
                a["review_note"],
            ]
            for a in snap.attempt_rows
        ],
    )

    # Sheet 5: Batches, Images & Units (inspection_batches + inspection_images + observed_products)
    ws_ev = wb.create_sheet("Batches Images & Units")
    _style_sheet(
        ws_ev,
        [
            "Inspection ID",
            "Box QR",
            "Batch No",
            "Coverage Note",
            "Image ID",
            "Count Image",
            "Source Kind",
            "Usage Context",
            "Dimensions (px)",
            "Counted Units",
            "Unit Warnings (G/Y/R)",
            "Captured / Received At",
            "Object Key",
            "SHA-256 Digest",
        ],
        [
            [
                e["inspection_id"],
                e["box_qr"],
                e["batch_no"],
                e["coverage_note"],
                e["image_id"],
                e["is_count_image"],
                e["source_kind"],
                e["usage_context"],
                e["dimensions"],
                e["counted_units"],
                e["warnings"],
                e["captured_at"],
                e["object_key"],
                e["sha256"],
            ]
            for e in snap.evidence_rows
        ],
    )

    # Sheet 6: Catalog & Quality Rules (products + inspection_profiles + quality_rules)
    ws_rules = wb.create_sheet("Catalog & Quality Rules")
    _style_sheet(
        ws_rules,
        [
            "Product Code",
            "Product Name",
            "Category",
            "Profile Version",
            "Profile Reference",
            "Approved",
            "Rule Code",
            "Rule Type",
            "Operator",
            "Limit Ratio",
            "Source Clause",
        ],
        [
            [
                c["product_code"],
                c["product_name"],
                c["category"],
                c["profile_version"],
                c["reference"],
                c["approved"],
                c["rule_code"],
                c["rule_type"],
                c["operator"],
                c["limit_ratio"],
                c["source_clause"],
            ]
            for c in snap.catalog_rule_rows
        ],
    )

    # Sheet 7: Sampling Rules (sampling_rules)
    ws_sampling = wb.create_sheet("Sampling Rules (AQL)")
    _style_sheet(
        ws_sampling,
        [
            "Rule ID",
            "Edition",
            "Level",
            "AQL",
            "Lot Min (N_min)",
            "Lot Max (N_max)",
            "Sample Size (n)",
            "Accept (Ac)",
            "Reject (Re)",
            "Verification Status",
        ],
        [
            [
                sr["id"],
                sr["edition"],
                sr["level_code"],
                sr["aql"],
                sr["n_min"],
                sr["n_max"],
                sr["sample_n"],
                sr["ac"],
                sr["re"],
                sr["status"],
            ]
            for sr in snap.sampling_rule_rows
        ],
    )

    # Sheet 8: Signed Lot Decisions (lot_decisions)
    ws_decisions = wb.create_sheet("Signed Lot Decisions")
    _style_sheet(
        ws_decisions,
        [
            "Decision ID",
            "Order Code",
            "Lot Code",
            "Decision Version",
            "Signer",
            "Nonconforming Slots (d)",
            "AQL Threshold (Ac / Re)",
            "System Recommendation",
            "Signed Outcome",
            "Reason / Override",
            "Signed At",
            "Manifest SHA-256",
        ],
        [
            [
                d["decision_id"],
                d["order_code"],
                d["lot_code"],
                d["version"],
                d["signer"],
                d["defective_d"],
                d["ac_re"],
                d["recommendation"],
                d["outcome"],
                d["override_reason"],
                d["signed_at"],
                d["manifest_sha256"],
            ]
            for d in snap.decision_rows
        ],
    )

    # Sheet 9: Users & Audit Trail (users + audit_logs)
    ws_audit = wb.create_sheet("Users & Audit Logs")
    audit_and_users: list[list[object]] = [
        [
            f"USER:{u['login']}",
            "—",
            u["login"],
            u["effective_role"],
            f"account_status:{u['active'].lower()}",
            "user",
            f"db_role={u['db_role']}, can_review={u['can_review']}",
        ]
        for u in snap.user_rows
    ] + [
        [
            a["id"],
            a["occurred_at"],
            a["actor"],
            a["role"],
            a["action"],
            a["target_type"],
            a["target_key"],
        ]
        for a in snap.audit_rows
    ]
    _style_sheet(
        ws_audit,
        ["Event / User ID", "Occurred At", "Actor / Login", "Role", "Action / Status", "Target Type", "Target Key / Flags"],
        audit_and_users,
    )

    wb.save(str(target))
    return target
