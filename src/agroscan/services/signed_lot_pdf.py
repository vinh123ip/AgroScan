"""English Signed-Lot Quality Decision PDF report (US31, 3.5.5.4).

Generates an English ReportLab PDF for one specific signed ``LotDecisionRecord``
(chosen by lot and decision version). Refuses to export unsigned or
verification-failed decisions, renders the frozen criteria, sampling plan
(N/n/d/Ac/Re), box IDs, machine vs reviewed outcomes, override reason, signer,
evidence references, ``Test certificate — demonstration only`` label, visual
inspection limitation, and separates cryptographic signature verification from
the exported PDF file SHA-256 hash.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Sequence
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    CondPageBreak,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from agroscan.models.inspection_models import LotDecisionRecord
from agroscan.services import report_common as rc
from agroscan.services.signing_service import (
    SIGNING_ALGORITHM,
    TEST_CERTIFICATE_LABEL,
    VISUAL_LIMITATION_STATEMENT,
    compute_file_sha256,
    verify_signed_decision,
)
from agroscan.services.summary_pdf import page_decorator
from agroscan.ui.formatting import fmt_datetime

WIDTH = 182 * mm


def _hx(value: str) -> colors.Color:
    return colors.HexColor(f"#{value}")


def _p(text: object, style: ParagraphStyle) -> Paragraph:
    safe = escape("" if text is None else str(text)).replace("\n", "<br/>")
    return Paragraph(safe, style)


def _section_bar(num: int, heading: str, style: ParagraphStyle) -> list:
    bar = Table([[_p(f"{num}.  {heading.upper()}", style)]], colWidths=[WIDTH])
    bar.setStyle(TableStyle([
        ("LINEBELOW", (0, 0), (-1, -1), 1.3, _hx(rc.RED)),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
    ]))
    return [CondPageBreak(36 * mm), Spacer(1, 4 * mm), bar, Spacer(1, 2 * mm)]


def _styled_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[object]],
    widths: Sequence[float],
    head_style: ParagraphStyle,
    cell_style: ParagraphStyle,
    muted_style: ParagraphStyle,
    empty: str = "No records.",
) -> Table:
    data: list[list] = [[_p(h, head_style) for h in headers]]
    for row in rows:
        data.append([_p(v, cell_style) for v in row])
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), _hx(rc.RED)),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, _hx(rc.ZEBRA)]),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, _hx(rc.LINE)),
        ("BOX", (0, 0), (-1, -1), 0.6, _hx(rc.LINE)),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]
    if not rows:
        data.append([_p(empty, muted_style)] + [""] * (len(headers) - 1))
        style.append(("SPAN", (0, 1), (-1, 1)))
    tbl = Table(data, colWidths=list(widths), repeatRows=1)
    tbl.setStyle(TableStyle(style))
    return tbl


def write_signed_lot_pdf(
    decision: LotDecisionRecord,
    target: Path,
    body_font: str,
    bold_font: str,
    *,
    exporter: str = "system",
) -> tuple[Path, str]:
    """Generate an English Signed-Lot PDF and return ``(path, file_sha256)``.

    Raises:
        ValueError: If the lot decision is unsigned or fails cryptographic verification.
    """
    if decision is None or not decision.manifest_bytes or not decision.signature or not decision.certificate_der:
        raise ValueError("Cannot export Signed-Lot PDF: lot does not have a signed decision.")

    ver = verify_signed_decision(
        decision.manifest_bytes,
        decision.signature,
        decision.certificate_der,
        expected_fingerprint=decision.certificate_fingerprint or None,
        check_time=decision.signed_at,
    )
    if not decision.verified or not ver.valid:
        reason = ver.error or decision.verification_detail or "Signature verification failed."
        raise ValueError(f"Cannot export Signed-Lot PDF for unverified decision: {reason}")

    base = ParagraphStyle("sl_base", fontName=body_font, fontSize=8.3, leading=11, textColor=_hx(rc.INK))
    title_st = ParagraphStyle("sl_title", parent=base, fontName=bold_font, fontSize=17, leading=21, textColor=_hx(rc.RED_DARK))
    section_st = ParagraphStyle("sl_sec", parent=base, fontName=bold_font, fontSize=10.8, leading=13.5, textColor=_hx(rc.RED))
    cell_st = ParagraphStyle("sl_cell", parent=base, fontSize=7.6, leading=9.8, wordWrap="CJK")
    head_st = ParagraphStyle("sl_head", parent=cell_st, fontName=bold_font, textColor=colors.white)
    muted_st = ParagraphStyle("sl_muted", parent=base, fontSize=7.5, textColor=_hx(rc.MUTED))
    mono_st = ParagraphStyle("sl_mono", parent=base, fontName="Courier", fontSize=6.9, leading=8.8, wordWrap="CJK")
    warn_st = ParagraphStyle("sl_warn", parent=base, fontName=bold_font, fontSize=8.4, leading=11, textColor=_hx("8A5A00"))

    target.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(
        str(target),
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=19 * mm,
        bottomMargin=16 * mm,
        title=f"AgroScan Signed-Lot Report - {decision.order_code} / {decision.lot_code} v{decision.version}",
    )

    manifest = decision.manifest_dict or {}
    criteria_block = manifest.get("criteria") if isinstance(manifest.get("criteria"), dict) else {}
    criteria_rules = criteria_block.get("rules") if isinstance(criteria_block.get("rules"), list) else []
    slots = manifest.get("slots") if isinstance(manifest.get("slots"), list) else []

    is_override = (
        bool(decision.override_reason.strip())
        or (decision.recommendation.lower() in ("approve", "reject") and decision.outcome.lower() != decision.recommendation.lower())
    )
    provenance_text = "Demo / Demonstration Scope" if decision.demo_provenance else "Operational Scope"

    # Prominent Test Certificate & Visual Limitation notice
    notice_rows = [
        [_p(f"CERTIFICATE STATUS: {TEST_CERTIFICATE_LABEL}", warn_st)],
        [_p(f"PROVENANCE: {provenance_text}   |   VISUAL INSPECTION LIMITATION: {VISUAL_LIMITATION_STATEMENT}", cell_st)],
    ]
    notice_box = Table(notice_rows, colWidths=[WIDTH])
    notice_box.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), _hx("FDF0D5")),
        ("BOX", (0, 0), (-1, -1), 0.9, _hx("D98E04")),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 4.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
    ]))

    story: list = [
        _p("Signed Lot Quality Decision Report", title_st),
        Spacer(1, 1.5 * mm),
        _p(
            f"Order / Lot: {decision.order_code} / {decision.lot_code}   |   "
            f"Decision Version: v{decision.version}   |   "
            f"Exported: {fmt_datetime(datetime.now())} by {exporter}",
            muted_st,
        ),
        Spacer(1, 3 * mm),
        notice_box,
    ]

    # 1. Lot, Sampling Plan (N/n/d/Ac/Re) & Box IDs
    story += _section_bar(1, "Lot Identification, Sampling Plan & Box IDs", section_st)
    box_ids_str = ", ".join(decision.box_ids) if decision.box_ids else (
        ", ".join(str(s.get("box_id", "")) for s in slots if isinstance(s, dict)) or rc.DASH
    )
    plan_rows = [
        ["Order Code", decision.order_code, "Lot Code", decision.lot_code],
        ["Product", f"{decision.product_name} ({decision.product_code})", "Supplier", decision.supplier or rc.DASH],
        ["Decision Version", f"v{decision.version}", "Sampling Plan Version", f"r{decision.plan_version}"],
        ["Declared Lot Size (N)", str(decision.declared_boxes or decision.sample_n), "Sample Size (n)", str(decision.sample_n or len(slots))],
        ["Defective Boxes (d)", str(decision.defective_d), "Acceptance / Rejection (Ac / Re)", f"Ac = {decision.ac} / Re = {decision.re}"],
        ["Sampled Box IDs", box_ids_str, "Provenance Scope", provenance_text],
    ]
    story.append(_styled_table(
        ["Field", "Value", "Field", "Value"],
        plan_rows,
        [36 * mm, 55 * mm, 40 * mm, 51 * mm],
        head_st, cell_st, muted_st,
    ))

    # 2. Final Decision, Sampling Recommendation, Override Reason & Signer
    story += _section_bar(2, "Final Decision, Recommendation & Signer Attribution", section_st)
    rec_label = decision.recommendation.upper() if decision.recommendation else rc.DASH
    final_label = decision.outcome.upper() + (" (EXCEPTION OVERRIDE)" if is_override else "")
    decision_meta = [
        ["Original Sampling Recommendation", rec_label, "Final Signed Decision", final_label],
        ["Signer (Independent Reviewer)", decision.signer, "Signed At", fmt_datetime(decision.signed_at)],
        ["Decision / Override Reason", decision.override_reason or decision.reason or rc.DASH,
         "Override Applied?", "Yes — original AQL recommendation preserved" if is_override else "No — agrees with recommendation"],
    ]
    story.append(_styled_table(
        ["Decision Field", "Recorded Value", "Decision Field", "Recorded Value"],
        decision_meta,
        [40 * mm, 51 * mm, 40 * mm, 51 * mm],
        head_st, cell_st, muted_st,
    ))

    # 3. Frozen Quality Criteria (at signing time)
    story += _section_bar(3, "Frozen Quality Criteria Snapshot", section_st)
    story.append(_p(
        f"Profile ID: {criteria_block.get('profile_id', rc.DASH)}   |   "
        f"Profile Version: v{criteria_block.get('version', 1)}   |   "
        f"Reference: {criteria_block.get('reference', rc.DASH)}",
        muted_st,
    ))
    story.append(Spacer(1, 1.5 * mm))
    rule_rows = []
    for rule in criteria_rules:
        if not isinstance(rule, dict):
            continue
        r_type = str(rule.get("type", "ratio"))
        limit_val = rule.get("limit_ratio")
        limit_txt = "0.0% (Zero-tolerance exclusion)" if r_type == "exclusion" else (
            f"{float(limit_val) * 100:.1f}%" if limit_val is not None else rc.DASH
        )
        rule_rows.append([
            str(rule.get("code", rc.DASH)),
            r_type,
            str(rule.get("operator") or rc.DASH),
            limit_txt,
            str(rule.get("source_clause") or rc.DASH),
        ])
    story.append(_styled_table(
        ["Rule Code", "Rule Type", "Operator", "Frozen Limit", "Source Clause"],
        rule_rows,
        [34 * mm, 24 * mm, 20 * mm, 46 * mm, 58 * mm],
        head_st, cell_st, muted_st,
        empty="No frozen rules recorded in manifest.",
    ))

    # 4. Sampled Boxes: Machine vs Reviewed Outcomes
    story += _section_bar(4, "Authoritative Sampled-Box Outcomes (Machine vs Reviewed)", section_st)
    slot_rows = []
    evidence_refs: list[list[object]] = []
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        machine = slot.get("machine")
        machine_out = machine.get("outcome", rc.DASH) if isinstance(machine, dict) else str(machine or rc.DASH)
        slot_no = slot.get("slot", rc.DASH)
        box_id = slot.get("box_id", rc.DASH)
        attempt_id = slot.get("attempt_id", rc.DASH)
        slot_rows.append([
            str(slot_no),
            str(box_id),
            str(attempt_id),
            str(machine_out).upper(),
            str(slot.get("reviewed", rc.DASH)).upper(),
            str(slot.get("choice_reason") or rc.DASH),
            str(slot.get("review_note") or rc.DASH),
        ])
        originals = slot.get("originals")
        if isinstance(originals, list):
            for img in originals:
                if not isinstance(img, dict):
                    continue
                evidence_refs.append([
                    f"Slot {slot_no} / {attempt_id}",
                    str(img.get("image_id", rc.DASH)),
                    str(img.get("object_key", rc.DASH)),
                    str(img.get("sha256", rc.DASH)),
                ])
    story.append(_styled_table(
        ["Slot", "Box ID", "Attempt", "Machine", "Reviewed", "Authoritative Reason", "Review Note"],
        slot_rows,
        [10 * mm, 30 * mm, 22 * mm, 22 * mm, 24 * mm, 37 * mm, 37 * mm],
        head_st, cell_st, muted_st,
        empty="No sampled slots in signed manifest.",
    ))

    # 5. Original Evidence References
    story += _section_bar(5, "Original Evidence References (SHA-256)", section_st)
    story.append(_styled_table(
        ["Slot / Attempt", "Image ID", "Object Key", "Original Image SHA-256"],
        evidence_refs,
        [34 * mm, 16 * mm, 52 * mm, 80 * mm],
        head_st, cell_st, muted_st,
        empty="No evidence references recorded.",
    ))

    # 6. Dual Verification: Cryptographic Signature vs Exported File Hash
    story += _section_bar(6, "Cryptographic Signature & Export File Verification", section_st)
    verify_rows = [
        ["1. Digital Signature Status", f"VERIFIED ({SIGNING_ALGORITHM})"],
        ["Certificate Label", TEST_CERTIFICATE_LABEL],
        ["Certificate Subject (CN)", ver.subject_cn or decision.signer],
        ["Certificate Fingerprint (SHA-256)", ver.fingerprint_sha256],
        ["Signed Manifest SHA-256", ver.manifest_sha256],
        ["RSA-PSS Signature SHA-256", ver.signature_sha256],
        ["2. Exported PDF File Hash (SHA-256)",
         "Computed externally over the final PDF bytes immediately after generation and logged in audit_logs (workstation_export) for independent file-integrity verification."],
    ]
    story.append(KeepTogether([
        _styled_table(
            ["Verification Check", "Value / Status"],
            verify_rows,
            [56 * mm, 126 * mm],
            head_st, mono_st, muted_st,
        ),
        Spacer(1, 3 * mm),
        _p(
            f"Note: Signature verification validates the immutable signed manifest inside PostgreSQL "
            f"(lot_decisions #{decision.decision_id}, v{decision.version}); file-hash verification "
            f"independently validates the exported PDF artifact recorded in export audit logs.",
            muted_st,
        ),
    ]))

    draw = page_decorator(body_font, bold_font, f"Signed-Lot Report · {decision.order_code}/{decision.lot_code} v{decision.version}")
    doc.build(story, onFirstPage=draw, onLaterPages=draw)
    file_sha256 = compute_file_sha256(target)
    return target, file_sha256
