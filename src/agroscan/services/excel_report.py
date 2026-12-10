"""Statistics-oriented Excel report: Dashboard, Inspections, Lots, Evidence."""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Sequence

import openpyxl
from openpyxl.chart import BarChart, DoughnutChart, Reference
from openpyxl.chart.series import DataPoint
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.pagebreak import Break
from openpyxl.worksheet.worksheet import Worksheet

from agroscan.models.inspection_models import DatabaseReportSnapshot
from agroscan.services import report_common as rc

FONT = "Calibri"
_THIN = Side(style="thin", color=rc.LINE)
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_DATE_FORMAT = "dd/mm/yyyy hh:mm"


def _fill(color: str) -> PatternFill:
    return PatternFill(start_color=color, end_color=color, fill_type="solid")


def _sanitize_excel_cell(value: object) -> object:
    if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{value}"
    return value


def _put(ws: Worksheet, row: int, col: int, value: object, *, bold: bool = False,
         size: int = 10, color: str = rc.INK, fill: Optional[str] = None,
         align: str = "left", number_format: Optional[str] = None,
         border: bool = True, wrap: bool = False):
    safe_value = _sanitize_excel_cell(value)
    cell = ws.cell(row=row, column=col, value=safe_value)
    if isinstance(safe_value, str) and safe_value.startswith(("=", "'")):
        cell.data_type = "s"  # imported text must never run as a formula
    cell.font = Font(name=FONT, size=size, bold=bold, color=color)
    cell.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
    if fill:
        cell.fill = _fill(fill)
    if border:
        cell.border = _BORDER
    if number_format:
        cell.number_format = number_format
    return cell


def _banner(ws: Worksheet, title: str, subtitle: str, width: int) -> None:
    for row, text, size, height, fill, color in (
        (1, title, 16, 30, rc.RED, rc.WHITE),
        (2, subtitle, 9, 18, rc.RED_SOFT, rc.RED_DARK),
    ):
        for col in range(1, width + 1):
            ws.cell(row=row, column=col).fill = _fill(fill)
        _put(ws, row, 1, text, bold=row == 1, size=size, color=color, fill=fill, border=False)
        ws.row_dimensions[row].height = height


def _header_row(ws: Worksheet, row: int, headers: Sequence[str]) -> None:
    for col, text in enumerate(headers, start=1):
        _put(ws, row, col, text, bold=True, color=rc.WHITE, fill=rc.RED, align="center", wrap=True)
    ws.row_dimensions[row].height = 28


def _body_row(ws: Worksheet, row: int, values: Sequence[object], index: int,
              formats: dict[int, str], centered: set[int],
              outcome_columns: set[int] = frozenset()) -> None:
    zebra = rc.ZEBRA if index % 2 else rc.WHITE
    for offset, value in enumerate(values):
        fill, color, bold = zebra, rc.INK, False
        if offset in outcome_columns and value in rc.OUTCOME_COLORS:
            _, fill, color = rc.OUTCOME_COLORS[value]
            bold = True
        _put(ws, row, offset + 1, value, fill=fill, color=color, bold=bold,
             align="center" if offset in centered else "left",
             number_format=formats.get(offset))


def _section(ws: Worksheet, row: int, text: str) -> None:
    _put(ws, row, 1, text, bold=True, size=12, color=rc.RED, border=False)


def _widths(ws: Worksheet, widths: Sequence[float]) -> None:
    for index, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(index)].width = width


def _print_setup(ws: Worksheet) -> None:
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True


def _data_sheet(wb, title: str, heading: str, subtitle: str, headers: Sequence[str],
                widths: Sequence[float], rows: Sequence[Sequence[object]], *,
                formats: Optional[dict[int, str]] = None, centered: set[int] = frozenset(),
                outcome_columns: set[int] = frozenset()) -> None:
    """Filterable table with a red header on row 4."""
    ws = wb.create_sheet(title)
    _banner(ws, heading, subtitle, len(headers))
    _header_row(ws, 4, headers)
    for index, row in enumerate(rows):
        _body_row(ws, 5 + index, row, index, formats or {}, centered, outcome_columns)
    if not rows:
        _put(ws, 5, 1, "No records match the selected filter.", color=rc.MUTED, border=False)
    ws.auto_filter.ref = f"A4:{get_column_letter(len(headers))}{4 + max(len(rows), 1)}"
    ws.freeze_panes = "B5"
    _widths(ws, widths)
    _print_setup(ws)
    ws.print_title_rows = "4:4"


def _color_series(chart, colors: Sequence[str]) -> None:
    for series, color in zip(chart.series, colors):
        series.graphicalProperties.solidFill = color
        series.graphicalProperties.line.solidFill = color


def _stacked_bar(ws: Worksheet, header_row: int, last_row: int,
                 first_col: int, last_col: int, anchor: str, colors: Sequence[str]) -> None:
    chart = BarChart()
    chart.grouping = "stacked"
    chart.overlap = 100
    chart.gapWidth = 60
    chart.height, chart.width = 7, 24
    chart.add_data(Reference(ws, min_col=first_col, max_col=last_col, min_row=header_row,
                             max_row=last_row), titles_from_data=True)
    chart.set_categories(Reference(ws, min_col=1, min_row=header_row + 1, max_row=last_row))
    _color_series(chart, colors)
    chart.legend.position = "t"  # keeps the legend clear of the axis labels
    chart.x_axis.delete = False
    chart.y_axis.delete = False
    ws.add_chart(chart, anchor)


def _dashboard(
    ws: Worksheet,
    stats: rc.ReportStats,
    subtitle: str,
    *,
    date_range: str = "All dates",
    filter_summary: str = "All Products & Dates",
    exporter: str = "system",
    report_version: str = "v1.2",
    include_trend_summary: bool = True,
) -> None:
    ws.title = "Dashboard"
    width = 10
    _banner(ws, "AGROSCAN  |  INSPECTION STATISTICS", subtitle, width)
    _widths(ws, [22, 12, 12, 15, 12, 11, 13, 13, 13, 12])

    total = stats.total
    final_boxes = total.passed + total.failed
    standard_signed = max(0, stats.signed_lots - stats.exceptions)
    unsigned_lots = max(0, total.lots - stats.signed_lots)
    cards = [
        ("INSPECTIONS", stats.inspections, "0"),
        ("PASSED BOXES", total.passed, "0"),
        ("FAILED BOXES", total.failed, "0"),
        ("PASS RATE", total.pass_rate if total.pass_rate is not None else rc.DASH, "0.0%"),
        ("COMPLETION", total.completion if total.completion is not None else rc.DASH, "0.0%"),
    ]
    for index, (label, value, number_format) in enumerate(cards):
        col = 1 + index * 2
        for row, text, size, color, fill, fmt in (
            (4, label, 9, rc.WHITE, rc.RED_DARK, None),
            (5, value, 20, rc.RED, rc.RED_SOFT, number_format),
        ):
            _put(ws, row, col + 1, None, fill=fill)
            _put(ws, row, col, text, bold=True, size=size, color=color, fill=fill,
                 align="center", number_format=fmt)
            ws.merge_cells(start_row=row, start_column=col, end_row=row, end_column=col + 1)
    ws.row_dimensions[5].height = 34
    _put(ws, 6, 1,
         f"Period: {date_range}   |   Filter: {filter_summary}   |   Exporter: {exporter}   |   Version: {report_version}",
         size=9, color=rc.INK, border=False)
    _put(ws, 7, 1,
         f"Denominators — Boxes (slots): Final={final_boxes}/{total.sampled}, Pending/Open={total.open}, "
         f"Not started={total.not_started}   |   Lots: Signed standard={standard_signed}, "
         f"Exception={stats.exceptions}, Unsigned={unsigned_lots}   |   Counted physical units: {stats.units}",
         size=9, color=rc.MUTED, border=False)

    chart_colors = [rc.OUTCOME_COLORS[n][0] for n in rc.OUTCOMES]

    _section(ws, 9, "PERIOD SUMMARY & DENOMINATORS")
    ps_header = 10
    _header_row(ws, ps_header, [
        "Scope / Category", "Final", "Pending / Open", "Exception", "Denominator", "Unit",
    ])
    period_rows = [
        ("Sampled Boxes (Active Slots)", final_boxes, total.open, 0, total.sampled, "boxes"),
        ("Reviewed Box Pass Rate", total.passed, total.failed, 0, final_boxes, "reviewed boxes"),
        ("Shipment Lots (Signed Decisions)", standard_signed, unsigned_lots, stats.exceptions, total.lots, "lots"),
        ("Inspection Attempts & Physical Units", stats.inspections, 0, 0, stats.units, "physical units"),
    ]
    for idx, prow in enumerate(period_rows):
        _body_row(ws, ps_header + 1 + idx, prow, idx, {}, {1, 2, 3, 4, 5})

    _section(ws, 16, "RESULTS BY PRODUCT (current sample slots)")
    header = 17
    _header_row(ws, header, ["Product", "Lots", "Boxes", "Sampled", "Passed", "Failed", "Open",
                             "Not started", "Completion", "Pass rate"])
    products = stats.products or [rc.ProductStats(rc.DASH)]
    row = header
    for index, p in enumerate([*products, total]):
        row += 1
        _body_row(
            ws, row,
            [p.name, p.lots, p.boxes, p.sampled, p.passed, p.failed, p.open, p.not_started,
             p.completion if p.completion is not None else rc.DASH,
             p.pass_rate if p.pass_rate is not None else rc.DASH],
            index, {8: "0.0%", 9: "0.0%"}, set(range(1, 10)),
        )
    for col in range(1, width + 1):  # emphasise the total line
        cell = ws.cell(row=row, column=col)
        cell.font = Font(name=FONT, size=10, bold=True, color=rc.RED_DARK)
        cell.fill = _fill(rc.RED_SOFT)
    _stacked_bar(ws, header, header + len(products), 5, 8,
                 f"A{row + 2}",
                 [chart_colors[0], chart_colors[1], chart_colors[2], "D1D5DB"])

    start = row + 17
    ws.row_breaks.append(Break(id=start - 1))  # printed page 2 starts here
    _section(ws, start, "INSPECTION OUTCOMES (all attempts)")
    header = start + 1
    _header_row(ws, header, ["Outcome", "Count", "Share"])
    for index, name in enumerate(rc.OUTCOMES):
        count = stats.outcomes.get(name, 0)
        _body_row(ws, header + 1 + index,
                  [name, count, count / stats.inspections if stats.inspections else 0],
                  index, {2: "0.0%"}, {1, 2}, {0})
    if stats.inspections:
        donut = DoughnutChart()
        donut.holeSize = 55
        donut.height, donut.width = 5.4, 11
        donut.add_data(Reference(ws, min_col=2, min_row=header,
                                 max_row=header + len(rc.OUTCOMES)), titles_from_data=True)
        donut.set_categories(Reference(ws, min_col=1, min_row=header + 1,
                                       max_row=header + len(rc.OUTCOMES)))
        for index, color in enumerate(chart_colors):
            point = DataPoint(idx=index)
            point.graphicalProperties.solidFill = color
            donut.series[0].dPt.append(point)
        ws.add_chart(donut, f"E{start}")

    start = header + len(rc.OUTCOMES) + 7
    _section(ws, start, "DAILY TREND")
    if not include_trend_summary:
        _put(
            ws, start + 1, 1,
            "Trend summary omitted by export option (numerical period statistics remain complete).",
            color=rc.MUTED, border=False,
        )
    else:
        header = start + 1
        _header_row(ws, header, ["Date", *rc.OUTCOMES, "Inspections", "Units counted"])
        for index, day in enumerate(stats.days):
            _body_row(ws, header + 1 + index,
                      [day.day.strftime("%d/%m/%Y"), *(day.outcomes.get(n, 0) for n in rc.OUTCOMES),
                       day.total, day.units],
                      index, {}, set(range(1, 8)))
        if stats.days:
            last = header + len(stats.days)
            _stacked_bar(ws, header, last, 2, 6, f"A{last + 2}", chart_colors)
        else:
            _put(ws, header + 1, 1, "No inspections in this period.", color=rc.MUTED, border=False)
    _print_setup(ws)


def write_excel_report(
    snapshot: DatabaseReportSnapshot,
    target: Path,
    subtitle: str,
    *,
    date_range: str = "All dates",
    filter_summary: str = "All Products & Dates",
    exporter: str = "system",
    report_version: str = "v1.2",
    include_trend_summary: bool = True,
    trend_summary: str = "",
    filter_description: str = "All Products & Dates",
    trend_payload=None,
) -> Path:
    wb = openpyxl.Workbook()
    _dashboard(
        wb.active,
        rc.build_stats(snapshot),
        subtitle,
        date_range=date_range,
        filter_summary=filter_summary,
        exporter=exporter,
        report_version=report_version,
        include_trend_summary=include_trend_summary,
    )

    _data_sheet(
        wb, "Inspections", "INSPECTION REGISTER", subtitle,
        ["Inspection ID", "Date & time", "Order", "Lot", "Product", "Box QR", "Attempt",
         "Inspector", "Reviewer", "Units", "AI suggestion", "Final result", "Findings",
         "Review note"],
        [18, 18, 17, 10, 12, 26, 9, 20, 18, 8, 15, 17, 40, 55],
        [
            [a["inspection_id"], rc.naive(a.get("started_at")) or rc.DASH, a["order_code"],
             a["lot_code"], a["product_name"], a["box_qr"], a["attempt_no"], a["inspector"],
             a["reviewer"], int(a.get("counted_units") or 0), rc.machine_label(a["machine_outcome"]),
             rc.outcome_of(a), rc.findings_text(a["rule_summary"]), a.get("review_note") or rc.DASH]
            for a in rc.sorted_attempts(snapshot)
        ],
        formats={1: _DATE_FORMAT}, centered={1, 3, 6, 9, 10, 11}, outcome_columns={10, 11},
    )

    lot_rows = []
    decision_lookup = {
        (str(d["order_code"]), str(d["lot_code"])): d for d in snapshot.decision_rows
    }
    for lot in snapshot.lot_rows:
        sampled = int(lot["active_slots"])
        passed, failed = int(lot["passed_slots"]), int(lot["failed_slots"])
        reviewed = passed + failed
        reason = lot.get("override_reason")
        dec_row = decision_lookup.get((str(lot["order_code"]), str(lot["lot_code"])))
        dec_ver = f"v{lot['decision_version']}" if lot.get("decision_version") else (
            str(dec_row["version"]) if dec_row else rc.DASH
        )
        signer = str(lot.get("signer") or (dec_row["signer"] if dec_row else rc.DASH))
        if dec_row is not None or lot.get("signed_outcome") not in (None, "", rc.DASH):
            is_ver = bool(lot.get("verified", dec_row.get("verified", True) if dec_row else True))
            verify_txt = "Verified" if is_ver else "Unverified"
        else:
            verify_txt = "Unsigned"
        lot_rows.append([
            lot["order_code"], lot["lot_code"], lot["product_name"], lot["supplier"],
            int(lot["declared_boxes"]), sampled, passed, failed, rc.lot_open_slots(lot),
            int(lot["unstarted_slots"]) if sampled else 0,
            reviewed / sampled if sampled else rc.DASH,
            passed / reviewed if reviewed else rc.DASH,
            rc.lot_decision_text(lot), dec_ver, signer, verify_txt,
            reason if reason not in (None, "") else rc.DASH,
        ])
    _data_sheet(
        wb, "Lots", "LOT & SAMPLING SUMMARY", subtitle,
        ["Order", "Lot", "Product", "Supplier", "Boxes", "Sampled", "Passed", "Failed", "Open",
         "Not started", "Completion", "Pass rate", "Lot decision", "Decision ver.", "Signer",
         "Signature verify", "Exception reason"],
        [17, 10, 12, 24, 8, 10, 9, 9, 8, 12, 13, 11, 22, 13, 16, 16, 55],
        lot_rows, formats={10: "0.0%", 11: "0.0%"}, centered={1, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15},
    )

    _data_sheet(
        wb, "Evidence", "EVIDENCE INTEGRITY (SHA-256)", subtitle,
        ["Inspection ID", "Box QR", "Batch", "Count image", "Source", "Captured at",
         "SHA-256 digest"],
        [18, 26, 8, 13, 18, 18, 72],
        [
            [e["inspection_id"], e["box_qr"], e["batch_no"], e["is_count_image"],
             str(e["source_kind"]).replace("_", " "), rc.naive(e.get("captured_at")) or rc.DASH,
             e["sha256"] or "Not hashed"]
            for e in snapshot.evidence_rows
        ],
        formats={5: _DATE_FORMAT}, centered={2, 3, 5},
    )

    cleaned_summary = (trend_summary or "").strip()
    if cleaned_summary and trend_payload is not None:
        ws_ai = wb.create_sheet("AI Trend Summary")
        _banner(ws_ai, "AI TREND SUMMARY", subtitle, 2)
        _header_row(ws_ai, 4, ["Metric", "Value"])
        ai_rows: list[list[object]] = [
            ["Filter Scope", (filter_description or "").strip() or "All Products & Dates"],
            ["Total Orders", trend_payload.total_orders],
            ["Total Sessions", trend_payload.total_sessions],
            ["Reviewed Sessions", trend_payload.reviewed_sessions],
            ["Passed Boxes", trend_payload.passed_boxes],
            ["Failed Boxes", trend_payload.failed_boxes],
            ["Pending Boxes", trend_payload.pending_boxes],
            ["Pass Rate", f"{trend_payload.pass_rate_pct:.1f}%"],
            ["English Trend Summary", cleaned_summary],
        ]
        for idx, row_vals in enumerate(ai_rows):
            _body_row(ws_ai, 5 + idx, row_vals, idx, {}, set())
        summary_cell = ws_ai.cell(row=5 + len(ai_rows) - 1, column=2)
        summary_cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
        _widths(ws_ai, [28, 84])
        _print_setup(ws_ai)

    wb.active = 0
    wb.save(str(target))
    return target
