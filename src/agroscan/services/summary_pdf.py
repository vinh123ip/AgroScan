"""Detailed, red-themed PDF inspection report."""

from __future__ import annotations

from datetime import datetime
import hashlib
from io import BytesIO
from pathlib import Path
from typing import Optional, Sequence, Union
from xml.sax.saxutils import escape

from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics.charts.piecharts import Pie
from reportlab.graphics.shapes import Circle, Drawing, Rect, String
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    CondPageBreak, Image as RLImage, KeepTogether, Paragraph, SimpleDocTemplate, Spacer,
    Table, TableStyle,
)

from agroscan.models.inspection_models import DatabaseReportSnapshot, InspectionRecord
from agroscan.services import report_common as rc
from agroscan.services.app_settings import AppSettings, ConnectionSettings
from agroscan.services.evidence_service import resolve_evidence_path
from agroscan.ui.formatting import fmt_datetime

WIDTH = 182 * mm
DETAIL_LIMIT = 30
IMAGES_PER_INSPECTION = 3
NOT_STARTED = "D1D5DB"


def hx(value: str) -> colors.Color:
    return colors.HexColor(f"#{value}")


def _pct(value: Optional[float]) -> str:
    return rc.DASH if value is None else f"{value * 100:.1f}%"


def _when(value: object) -> str:
    return fmt_datetime(value) if isinstance(value, datetime) else rc.DASH


class _Report:
    def __init__(self, body_font: str, bold_font: str) -> None:
        self.body_font, self.bold_font = body_font, bold_font
        base = ParagraphStyle("base", fontName=body_font, fontSize=8.3, leading=11, textColor=hx(rc.INK))
        self.body = base
        self.cell = ParagraphStyle("cell", parent=base, fontSize=7.6, leading=9.6)
        self.cell_center = ParagraphStyle("cellc", parent=self.cell, alignment=1)
        self.head = ParagraphStyle("head", parent=self.cell, fontName=bold_font, textColor=colors.white)
        self.muted = ParagraphStyle("muted", parent=base, fontSize=7.6, textColor=hx(rc.MUTED))
        self.title = ParagraphStyle("title", parent=base, fontName=bold_font, fontSize=19, leading=23,
                                    textColor=hx(rc.RED_DARK))
        self.section = ParagraphStyle("section", parent=base, fontName=bold_font, fontSize=11.5,
                                      leading=14, textColor=hx(rc.RED))
        self.mono = ParagraphStyle("mono", parent=base, fontName="Courier", fontSize=6.8, leading=8.4)

    def p(self, value: object, style: Optional[ParagraphStyle] = None) -> Paragraph:
        text = escape("" if value is None else str(value)).replace("\n", "<br/>")
        return Paragraph(text, style or self.cell)

    def rich(self, markup: str, style: Optional[ParagraphStyle] = None) -> Paragraph:
        """``markup`` must already be escaped."""
        return Paragraph(markup, style or self.cell)

    def badge(self, outcome: str) -> Paragraph:
        if outcome not in rc.OUTCOME_COLORS:
            return self.p(outcome, self.cell_center)
        text = rc.OUTCOME_COLORS[outcome][2]
        return self.rich(f'<font name="{self.bold_font}" color="#{text}">{escape(outcome)}</font>',
                         self.cell_center)

    def section_title(self, number: int, text: str) -> list:
        bar = Table([[self.p(f"{number}.  {text.upper()}", self.section)]], colWidths=[WIDTH])
        bar.setStyle(TableStyle([
            ("LINEBELOW", (0, 0), (-1, -1), 1.4, hx(rc.RED)),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        return [CondPageBreak(42 * mm), Spacer(1, 5 * mm), bar, Spacer(1, 2.5 * mm)]

    def table(self, headers: Sequence[str], rows: Sequence[Sequence[object]],
              widths: Sequence[float], outcome_columns: set[int] = frozenset(),
              empty: str = "No records match the selected filter.") -> Table:
        data: list[list] = [[self.p(h, self.head) for h in headers]]
        fills = []
        for r, row in enumerate(rows, start=1):
            line = []
            for c, value in enumerate(row):
                if c in outcome_columns:
                    line.append(self.badge(str(value)))
                    if value in rc.OUTCOME_COLORS:
                        fills.append(("BACKGROUND", (c, r), (c, r), hx(rc.OUTCOME_COLORS[value][1])))
                else:
                    line.append(self.p(value))
            data.append(line)
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), hx(rc.RED)),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, hx(rc.ZEBRA)]),
            ("LINEBELOW", (0, 0), (-1, -1), 0.4, hx(rc.LINE)),
            ("BOX", (0, 0), (-1, -1), 0.6, hx(rc.LINE)),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 3.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            *fills,
        ]
        if not rows:
            data.append([self.p(empty, self.muted)] + [""] * (len(headers) - 1))
            style.append(("SPAN", (0, 1), (-1, 1)))
        table = Table(data, colWidths=list(widths), repeatRows=1)
        table.setStyle(TableStyle(style))
        return table

    # -- summary blocks ---------------------------------------------------
    def kpi_cards(self, items: Sequence[tuple[str, str, str]]) -> Table:
        style = ParagraphStyle("kpi", parent=self.body, alignment=1, leading=21)
        cells = [
            self.rich(
                f'<font name="{self.bold_font}" size="17" color="#{color}">{escape(value)}</font><br/>'
                f'<font size="7" color="#{rc.MUTED}">{escape(label.upper())}</font>', style)
            for label, value, color in items
        ]
        table = Table([cells[i:i + 4] for i in range(0, len(cells), 4)], colWidths=[WIDTH / 4] * 4)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), hx(rc.RED_SOFT)),
            ("INNERGRID", (0, 0), (-1, -1), 3, colors.white),
            ("LINEABOVE", (0, 0), (-1, 0), 2, hx(rc.RED)),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
        ]))
        return table

    def text(self, drawing: Drawing, x: float, y: float, value: str, size: float = 7.5,
             bold: bool = False, color: str = rc.INK, anchor: str = "start") -> None:
        drawing.add(String(x, y, value, fontName=self.bold_font if bold else self.body_font,
                           fontSize=size, fillColor=hx(color), textAnchor=anchor))

    def swatch(self, drawing: Drawing, x: float, y: float, label: str, color: str) -> None:
        drawing.add(Rect(x, y, 7, 7, fillColor=hx(color), strokeColor=None))
        self.text(drawing, x + 10, y + 0.8, label)

    def donut(self, stats: rc.ReportStats, width: float, height: float) -> Drawing:
        drawing = Drawing(width, height)
        self.text(drawing, 0, height - 9, "Outcome of all attempts", 8.5, True)
        present = [(n, stats.outcomes[n]) for n in rc.OUTCOMES if stats.outcomes.get(n)]
        if not present:
            self.text(drawing, 0, height / 2, "No inspections in this period.", color=rc.MUTED)
            return drawing
        size = height - 32
        pie = Pie()
        pie.x, pie.y, pie.width, pie.height = 2, 8, size, size
        pie.data = [count for _, count in present]
        pie.labels = None
        pie.slices.strokeColor = colors.white
        pie.slices.strokeWidth = 1.2
        for index, (name, _) in enumerate(present):
            pie.slices[index].fillColor = hx(rc.OUTCOME_COLORS[name][0])
        drawing.add(pie)
        cx, cy = 2 + size / 2, 8 + size / 2
        drawing.add(Circle(cx, cy, size * 0.29, fillColor=colors.white, strokeColor=None))
        self.text(drawing, cx, cy - 4.5, str(stats.inspections), 13, True, rc.RED_DARK, "middle")
        top = cy + len(present) * 6 - 7
        for index, (name, count) in enumerate(present):
            self.swatch(drawing, size + 16, top - index * 12,
                        f"{name}: {count} ({count / stats.inspections:.0%})",
                        rc.OUTCOME_COLORS[name][0])
        return drawing

    def stacked_chart(self, title: str, labels: Sequence[str],
                      series: Sequence[tuple[str, str, Sequence[int]]],
                      width: float, height: float) -> Drawing:
        drawing = Drawing(width, height)
        self.text(drawing, 0, height - 9, title, 8.5, True)
        totals = [sum(values[i] for _, _, values in series) for i in range(len(labels))]
        if not labels or not any(totals):
            self.text(drawing, 0, height / 2, "No data in this period.", color=rc.MUTED)
            return drawing
        chart = VerticalBarChart()
        chart.x, chart.y = 18, 31
        # Keep bars slim when there are only a few categories.
        chart.width, chart.height = min(width - 24, 28 * mm * len(labels)), height - 51
        chart.data = [list(values) for _, _, values in series]
        chart.categoryAxis.categoryNames = list(labels)
        chart.categoryAxis.style = "stacked"
        chart.categoryAxis.labels.fontName = self.body_font
        chart.categoryAxis.labels.fontSize = 7
        chart.categoryAxis.strokeColor = hx(rc.LINE)
        step = max(1, -(-max(totals) // 4))
        chart.valueAxis.valueMin = 0
        chart.valueAxis.valueStep = step
        chart.valueAxis.valueMax = step * -(-max(totals) // step)
        chart.valueAxis.labels.fontName = self.body_font
        chart.valueAxis.labels.fontSize = 7
        chart.valueAxis.visibleGrid = 1
        chart.valueAxis.gridStrokeColor = hx(rc.LINE)
        chart.valueAxis.strokeColor = None
        chart.barWidth = 10
        chart.groupSpacing = 9
        for index, (_, color, _values) in enumerate(series):
            chart.bars[index].fillColor = hx(color)
            chart.bars[index].strokeColor = None
        drawing.add(chart)
        x = 0.0
        for name, color, _values in series:
            self.swatch(drawing, x, 4, name, color)
            x += 21 + len(name) * 4.0
        return drawing

    # -- inspection cards --------------------------------------------------
    def thumbnails(self, record: InspectionRecord, settings) -> list:
        images = []
        for evidence in record.evidence:
            if len(images) >= IMAGES_PER_INSPECTION:
                break
            path = resolve_evidence_path(evidence, settings=settings)
            if path is None or not path.is_file():
                continue
            try:
                from PIL import Image

                with Image.open(path) as source:
                    picture = source.convert("RGB")
                picture.thumbnail((700, 700))
                buffer = BytesIO()
                picture.save(buffer, format="JPEG", quality=82)
                buffer.seek(0)
                images.append(RLImage(buffer, width=56 * mm, height=36 * mm, kind="proportional"))
            except Exception:
                continue
        return images

    def card(self, attempt: dict, record: Optional[InspectionRecord], settings) -> KeepTogether:
        outcome = rc.outcome_of(attempt)
        solid, soft, _ = rc.OUTCOME_COLORS[outcome]
        head = Table(
            [[self.rich(f'<font name="{self.bold_font}" size="9">{escape(str(attempt["inspection_id"]))}'
                        f'</font>  ·  {escape(str(attempt["box_qr"]))}  ·  attempt '
                        f'{escape(str(attempt["attempt_no"]))}'), self.badge(outcome)]],
            colWidths=[WIDTH - 32 * mm, 32 * mm],
        )
        head.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, 0), hx(rc.RED_SOFT)),
            ("BACKGROUND", (1, 0), (1, 0), hx(soft)),
            ("LINEBEFORE", (0, 0), (0, 0), 3, hx(solid)),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))

        def label(text: str) -> Paragraph:
            return self.rich(f'<font color="#{rc.MUTED}">{escape(text)}</font>')

        reviewed = attempt.get("reviewed_at")
        rows = [
            [label("Product"), self.p(attempt["product_name"]),
             label("Order / lot"), self.p(f'{attempt["order_code"]} / {attempt["lot_code"]}')],
            [label("Inspector"), self.p(attempt["inspector"]),
             label("Station"), self.p(attempt["station_code"])],
            [label("Started"), self.p(_when(attempt.get("started_at"))),
             label("Reviewed"), self.p(f'{attempt["reviewer"]} · {_when(reviewed)}'
                                       if isinstance(reviewed, datetime) else rc.DASH)],
            [label("Units counted"), self.p(
                f'{attempt["counted_units"]} unit(s), {attempt["batch_count"]} batch(es), '
                f'{attempt["image_count"]} image(s)'),
             label("AI suggestion"), self.p(rc.machine_label(attempt["machine_outcome"]))],
        ]
        wide = [("Findings", rc.findings_text(attempt["rule_summary"]))]
        if record is not None:
            if record.assessment.reasons:
                wide.append(("Rule engine", "\n".join(record.assessment.reasons)))
            analysis = record.deep_analysis
            if analysis is not None and not analysis.is_error and analysis.assessment:
                source = "simulated" if analysis.is_simulated else analysis.model or "Qwen-VL"
                wide.append((f"Deep analysis ({source})", analysis.assessment))
        if attempt.get("review_note"):
            wide.append(("Review note", attempt["review_note"]))
        spans = []
        for title, text in wide:
            spans.append(("SPAN", (1, len(rows)), (3, len(rows))))
            rows.append([label(title), self.p(text), "", ""])
        body = Table(rows, colWidths=[28 * mm, 63 * mm, 26 * mm, 65 * mm])
        body.setStyle(TableStyle([
            ("LINEBELOW", (0, 0), (-1, -1), 0.35, hx(rc.LINE)),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 2.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
            *spans,
        ]))
        parts: list = [head, body]
        if record is not None:
            images = self.thumbnails(record, settings)
            if images:
                strip = Table([images + [""] * (IMAGES_PER_INSPECTION - len(images))],
                              colWidths=[WIDTH / IMAGES_PER_INSPECTION] * IMAGES_PER_INSPECTION)
                strip.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
                parts += [Spacer(1, 1.5 * mm), strip]
        return KeepTogether(parts + [Spacer(1, 4 * mm)])


def page_decorator(body_font: str, bold_font: str, document_label: str):
    """Red header band and footer drawn on every page."""

    def draw(canvas, doc) -> None:
        width, height = doc.pagesize
        canvas.saveState()
        canvas.setFillColor(hx(rc.RED))
        canvas.rect(0, height - 12 * mm, width, 12 * mm, stroke=0, fill=1)
        canvas.setFillColor(hx(rc.RED_DARK))
        canvas.rect(0, height - 13 * mm, width, 1 * mm, stroke=0, fill=1)
        canvas.setFillColor(colors.white)
        canvas.setFont(bold_font, 11)
        canvas.drawString(14 * mm, height - 7.8 * mm, "AGROSCAN")
        canvas.setFont(body_font, 8)
        canvas.drawRightString(width - 14 * mm, height - 7.6 * mm, document_label)
        canvas.setStrokeColor(hx(rc.LINE))
        canvas.line(14 * mm, 11 * mm, width - 14 * mm, 11 * mm)
        canvas.setFillColor(hx(rc.MUTED))
        canvas.setFont(body_font, 7)
        canvas.drawString(14 * mm, 7 * mm, "Duy Tan University · Capstone C2SE.07 · AgroScan")
        canvas.drawRightString(width - 14 * mm, 7 * mm, f"Page {doc.page}")
        canvas.restoreState()

    return draw


def _summary_sentences(stats: rc.ReportStats) -> list[str]:
    total = stats.total
    if not stats.inspections and not total.lots:
        return ["No lots or inspections match the selected filter."]
    lines = [
        f"{stats.inspections} inspection attempt(s) recorded, counting {stats.units} unit(s).",
        f"{total.passed + total.failed} of {total.sampled} sample slot(s) have a final box result "
        f"(completion {_pct(total.completion)}). Pass rate among reviewed boxes: {_pct(total.pass_rate)}.",
    ]
    if total.open or total.not_started:
        lines.append(f"{total.open} slot(s) are still open and {total.not_started} have not been started.")
    if stats.signed_lots:
        lines.append(f"{stats.signed_lots} lot(s) have a signed decision, "
                     f"{stats.exceptions} of them by documented exception.")
    return lines


def write_summary_pdf(
    snapshot: DatabaseReportSnapshot,
    records: Sequence[InspectionRecord],
    target: Path,
    title: str,
    filter_description: str,
    body_font: str,
    bold_font: str,
    settings: Optional[Union[AppSettings, ConnectionSettings]] = None,
    *,
    trend_summary: str = "",
) -> Path:
    r = _Report(body_font, bold_font)
    stats = rc.build_stats(snapshot)
    total = stats.total
    attempts = rc.sorted_attempts(snapshot)
    by_id = {record.session_id: record for record in records}
    green = rc.OUTCOME_COLORS[rc.PASS][0]
    amber = rc.OUTCOME_COLORS[rc.PENDING][0]

    doc = SimpleDocTemplate(str(target), pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=19 * mm, bottomMargin=16 * mm, title=title)
    story: list = [
        r.p(title, r.title),
        Spacer(1, 1.5 * mm),
        r.p(f"Generated {fmt_datetime(datetime.now())}   |   Filter: {filter_description}   |   "
            f"Source: {snapshot.backend_mode}", r.muted),
        Spacer(1, 4 * mm),
        r.kpi_cards([
            ("Inspections", str(stats.inspections), rc.RED_DARK),
            ("Passed boxes", str(total.passed), green),
            ("Failed boxes", str(total.failed), rc.RED),
            ("Pass rate", _pct(total.pass_rate), rc.RED_DARK),
            ("Lots", str(total.lots), rc.INK),
            ("Sampled / declared boxes", f"{total.sampled} / {total.boxes}", rc.INK),
            ("Completion", _pct(total.completion), rc.INK),
            ("Units counted", str(stats.units), rc.INK),
        ]),
    ]

    story += r.section_title(1, "Executive summary")
    story += [r.p(f"•  {line}", r.body) for line in _summary_sentences(stats)]
    products = stats.products[:8]
    charts = Table(
        [[
            r.donut(stats, 90 * mm, 50 * mm),
            r.stacked_chart(
                "Sample slots by product", [p.name[:10] for p in products],
                [("Passed", green, [p.passed for p in products]),
                 ("Failed", rc.RED, [p.failed for p in products]),
                 ("Open", amber, [p.open for p in products]),
                 ("Not started", NOT_STARTED, [p.not_started for p in products])],
                90 * mm, 50 * mm),
        ]],
        colWidths=[WIDTH / 2] * 2,
    )
    charts.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0),
                                ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
    story += [Spacer(1, 3 * mm), charts]
    days = stats.days[-14:]
    if days:
        story += [Spacer(1, 4 * mm), r.stacked_chart(
            "Inspections per day (latest 14 active days)", [d.day.strftime("%d/%m") for d in days],
            [(n, rc.OUTCOME_COLORS[n][0], [d.outcomes.get(n, 0) for d in days]) for n in rc.OUTCOMES],
            WIDTH, 48 * mm)]

    story += r.section_title(2, "Results by product")
    story.append(r.table(
        ["Product", "Lots", "Boxes", "Sampled", "Passed", "Failed", "Open", "Not started",
         "Completion", "Pass rate"],
        [[p.name, p.lots, p.boxes, p.sampled, p.passed, p.failed, p.open, p.not_started,
          _pct(p.completion), _pct(p.pass_rate)]
         for p in ([*stats.products, total] if stats.products else [])],
        [32 * mm, 12 * mm, 15 * mm, 18 * mm, 16 * mm, 15 * mm, 13 * mm, 20 * mm, 22 * mm, 19 * mm],
    ))

    story += r.section_title(3, "Lot and sampling overview")
    story.append(r.table(
        ["Order / lot", "Product", "Supplier", "Boxes", "Sample", "Pass", "Fail", "Open",
         "Left", "Lot decision"],
        [[f'{lot["order_code"]}\n{lot["lot_code"]}', lot["product_name"], lot["supplier"],
          lot["declared_boxes"],
          lot["active_slots"] if int(lot["active_slots"]) else "Not locked",
          lot["passed_slots"], lot["failed_slots"], rc.lot_open_slots(lot),
          lot["unstarted_slots"] if int(lot["active_slots"]) else rc.DASH,
          rc.lot_decision_text(lot)]
         for lot in snapshot.lot_rows],
        [31 * mm, 18 * mm, 31 * mm, 13 * mm, 18 * mm, 11 * mm, 10 * mm, 12 * mm, 10 * mm, 28 * mm],
    ))

    attention = [a for a in attempts if rc.outcome_of(a) in (rc.FAIL, rc.PENDING, rc.REINSPECT)]
    story += r.section_title(4, "Items needing attention")
    story.append(r.table(
        ["Inspection", "Box QR", "Product", "Status", "Findings", "Review note"],
        [[a["inspection_id"], a["box_qr"], a["product_name"], rc.outcome_of(a),
          rc.findings_text(a["rule_summary"]), a.get("review_note") or rc.DASH]
         for a in attention],
        [29 * mm, 36 * mm, 15 * mm, 24 * mm, 40 * mm, 38 * mm],
        outcome_columns={3}, empty="Nothing is failed, awaiting review or marked for re-inspection.",
    ))

    story += r.section_title(5, "Inspection register")
    story.append(r.table(
        ["Inspection", "Date & time", "Product", "Box QR", "Inspector", "Reviewer", "Units",
         "AI", "Result"],
        [[f'{a["inspection_id"]}\n{a["attempt_no"]}', _when(a.get("started_at")),
          a["product_name"], a["box_qr"], a["inspector"], a["reviewer"], a["counted_units"],
          rc.machine_label(a["machine_outcome"]), rc.outcome_of(a)]
         for a in attempts],
        [28 * mm, 20 * mm, 14 * mm, 34 * mm, 21 * mm, 20 * mm, 12 * mm, 13 * mm, 20 * mm],
        outcome_columns={8},
    ))

    story += r.section_title(6, "Inspection details")
    if len(attempts) > DETAIL_LIMIT:
        story += [r.p(f"Detail cards cover {DETAIL_LIMIT} of {len(attempts)} attempts, attention "
                      "items first. The register above lists all of them.", r.muted), Spacer(1, 2 * mm)]
    detailed = (attention + [a for a in attempts if a not in attention])[:DETAIL_LIMIT]
    if not detailed:
        story.append(r.p("No inspection attempts match the selected filter.", r.muted))
    story += [r.card(a, by_id.get(str(a["inspection_id"])), settings) for a in detailed]

    story += r.section_title(7, "Signed lot decisions")
    story.append(r.table(
        ["Order / lot", "Ver", "Signer", "Defects (Ac / Re)", "System", "Signed", "Reason",
         "Signed at"],
        [[f'{d["order_code"]}\n{d["lot_code"]}', d["version"], d["signer"],
          f'{d["defective_d"]}  ({d["ac_re"]})', d["recommendation"], d["outcome"],
          d["override_reason"], _when(d.get("signed_at"))]
         for d in snapshot.decision_rows],
        [27 * mm, 9 * mm, 24 * mm, 25 * mm, 15 * mm, 16 * mm, 44 * mm, 22 * mm],
        empty="No signed lot decisions in this scope.",
    ))

    story += r.section_title(8, "Evidence integrity")
    story.append(r.table(
        ["Inspection", "Batch", "Count image", "Source", "SHA-256 digest"],
        [[e["inspection_id"], e["batch_no"], e["is_count_image"],
          str(e["source_kind"]).replace("_", " "), e["sha256"] or "Not hashed"]
         for e in snapshot.evidence_rows],
        [26 * mm, 13 * mm, 19 * mm, 25 * mm, 99 * mm],
        empty="No evidence images in this scope.",
    ))

    cleaned_summary = (trend_summary or "").strip()
    if cleaned_summary:
        story += r.section_title(9, "Optional Local English Trend Summary")
        story.append(r.p(cleaned_summary, r.body))

    digest = hashlib.sha256("|".join(
        [*(f'{a["inspection_id"]}:{rc.outcome_of(a)}' for a in attempts),
         *(str(e["sha256"]) for e in snapshot.evidence_rows)]
    ).encode("utf-8")).hexdigest()
    sign = Table(
        [[r.p("Prepared by", r.body), r.p("Reviewed by", r.body), r.p("Approved by", r.body)],
         [r.p("Name / signature / date", r.muted)] * 3],
        colWidths=[WIDTH / 3] * 3, rowHeights=[20 * mm, 6 * mm],
    )
    sign.setStyle(TableStyle([
        ("LINEABOVE", (0, 1), (-1, 1), 0.7, hx(rc.INK)),
        ("VALIGN", (0, 0), (-1, 0), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 14),
    ]))
    story += [Spacer(1, 7 * mm), KeepTogether(
        [sign, Spacer(1, 4 * mm), r.p(f"Report SHA-256 digest: {digest}", r.mono)])]

    draw = page_decorator(body_font, bold_font, "Quality Inspection Report")
    doc.build(story, onFirstPage=draw, onLaterPages=draw)
    return target
