"""Data Import Page — CSV & Excel (.xlsx) order/lot import and database preview (3.1.5.7, D-029)."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Callable, Optional, Union

import openpyxl
from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from agroscan.models.inspection_models import Order
from agroscan.services.mock_repository import MockRepository
from agroscan.services.order_import import (
    DEFAULT_BATCH,
    TEMPLATE_HEADERS,
    ImportFileError,
    ImportIssue,
    ParsedRow,
    as_parsed_rows,
    check_headers,
    parse_order_file,
    validate_rows,
)
from agroscan.services.postgres_repository import PostgresRepository
from agroscan.ui.components.data_table import DataTable
from agroscan.ui.components.page_layout import (
    KeyValueGrid,
    PageHeader,
    ScrollPage,
    SectionCard,
    make_hint,
)
from agroscan.ui.components.status_badge import StatusBadge
from agroscan.ui.formatting import fmt_datetime

# Same order, two batches (lots) — shows the order -> lots relationship.
# Categories default to Database Design v1.2 seed values ('agricultural').
SAMPLE_TEMPLATE_ROWS = [
    ["DH00201", "LOT-A", "BANANA", "agricultural", "Mekong Fresh Supply", "12", "300"],
    ["DH00201", "LOT-B", "BANANA", "agricultural", "Mekong Fresh Supply", "8", "200"],
    ["DH00202", "LOT-01", "APPLE", "agricultural", "Da Lat Orchard Co.", "8", "200"],
]

_COLOR_OK = QColor("#22C55E")
_COLOR_ERR = QColor("#EF4444")


class _TaskSignals(QObject):
    finished = Signal(str, object, object)  # (operation_key, result, error)


class _BackgroundTask(QRunnable):
    """Run repository/file I/O off the UI thread so PySide6 stays responsive."""

    def __init__(self, key: str, fn: Callable[[], object], signals: _TaskSignals) -> None:
        super().__init__()
        self._key, self._fn, self._signals = key, fn, signals

    def run(self) -> None:
        try:
            self._signals.finished.emit(self._key, self._fn(), None)
        except Exception as exc:  # noqa: BLE001 — forward any runtime/DB failure to UI state
            self._signals.finished.emit(self._key, None, exc)


def _sample_rows_for(products=None) -> list[list[str]]:
    if not products:
        return [list(row) for row in SAMPLE_TEMPLATE_ROWS]
    by_code = {p.code.upper(): p.category for p in products}
    return [
        [row[0], row[1], row[2], by_code.get(row[2].upper(), row[3]), row[4], row[5], row[6]]
        for row in SAMPLE_TEMPLATE_ROWS
    ]


def write_order_template(output_path: Union[Path, str], *, products=None) -> Path:
    """Write a sample CSV or Excel (.xlsx) template file for order import."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = _sample_rows_for(products)
    if target.suffix.lower() == ".xlsx":
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Orders"
        ws.append(list(TEMPLATE_HEADERS))
        for row in rows:
            ws.append(row)
        wb.save(str(target))
    else:
        with target.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(TEMPLATE_HEADERS)
            writer.writerows(rows)
    return target


def parse_import_file(file_path: Union[Path, str]) -> list[dict[str, str]]:
    """Parse an order import CSV or Excel file into normalized row dicts."""
    return [row.values for row in as_parsed_rows(parse_order_file(file_path).rows)]


class DataImportPage(ScrollPage):
    """CSV / Excel order import page with validation preview, async DB commit, and order list."""

    orders_imported = Signal(int)  # number of imported lots

    def __init__(self, repo: MockRepository | PostgresRepository,
                 parent: Optional[QWidget] = None, *, actor: str = "") -> None:
        super().__init__("DataImportPage", parent)
        self._repo = repo
        self._actor = actor
        self._source_file = ""
        self._selected_path = ""
        self._staged_rows: list[ParsedRow] = []
        self._last_staged_codes: list[str] = []
        self._last_issues: list[ImportIssue] = []
        self._busy = False
        self._closed = False
        self._signals = _TaskSignals(self)
        self._signals.finished.connect(self._on_task_finished)
        self._init_ui()
        self.refresh()

    def _init_ui(self) -> None:
        self.body.addWidget(
            PageHeader(
                "Data Import",
                "",
                is_mock=isinstance(self._repo, MockRepository),
            )
        )

        # 1. Template & File Selection (with subtle ⓘ format rules popover, no clutter paragraph)
        format_rules = (
            "Required columns: order_code, product_code, supplier, lot_size (boxes in lot), expected_quantity.\n"
            "Optional columns: batch (defaults to LOT-01), goods_category (validated against product).\n"
            "One row per batch; rows sharing an order_code form one multi-lot order. "
            "Any invalid row blocks commit atomically. Supports UTF-8 .csv and .xlsx."
        )
        action_card = SectionCard("1. Template & File Selection", info_tooltip=format_rules)

        self._btn_grid = QGridLayout()
        self._btn_grid.setContentsMargins(0, 0, 0, 0)
        self._btn_grid.setHorizontalSpacing(10)
        self._btn_grid.setVerticalSpacing(8)
        self._btns_stacked: Optional[bool] = None

        self._left_btns_holder = QWidget()
        self._left_btns_holder.setMinimumWidth(0)
        l_row = QHBoxLayout(self._left_btns_holder)
        l_row.setContentsMargins(0, 0, 0, 0)
        l_row.setSpacing(8)

        self._right_btns_holder = QWidget()
        self._right_btns_holder.setMinimumWidth(0)
        r_row = QHBoxLayout(self._right_btns_holder)
        r_row.setContentsMargins(0, 0, 0, 0)
        r_row.setSpacing(8)
        r_row.addStretch(1)

        self.btn_template_csv = QPushButton("↓  CSV Template")
        self.btn_template_csv.setObjectName("SecondaryButton")
        self.btn_template_xlsx = QPushButton("↓  Excel Template")
        self.btn_template_xlsx.setObjectName("SecondaryButton")
        self.btn_load_file = QPushButton("Browse CSV / Excel")
        self.btn_load_file.setObjectName("PrimaryButton")
        self.btn_clear = QPushButton("× Clear")
        self.btn_clear.setObjectName("SecondaryButton")
        self.btn_clear.setEnabled(False)
        self.btn_commit = QPushButton("✓ Import File to DB")
        self.btn_commit.setObjectName("PrimaryButton")
        self.btn_commit.setEnabled(False)

        for btn in (
            self.btn_template_csv,
            self.btn_template_xlsx,
            self.btn_load_file,
            self.btn_clear,
            self.btn_commit,
        ):
            btn.setFixedHeight(38)
            btn.setMinimumWidth(0)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)

        l_row.addWidget(self.btn_template_csv)
        l_row.addWidget(self.btn_template_xlsx)
        l_row.addWidget(self.btn_load_file)
        l_row.addStretch(1)
        r_row.addWidget(self.btn_clear)
        r_row.addWidget(self.btn_commit)

        self._btn_grid.addWidget(self._left_btns_holder, 0, 0)
        self._btn_grid.addWidget(self._right_btns_holder, 0, 1)
        self._btn_grid.setColumnStretch(0, 1)
        self._btn_grid.setColumnStretch(1, 0)
        action_card.body.addLayout(self._btn_grid)

        div = QFrame()
        div.setObjectName("FormDivider")
        div.setFrameShape(QFrame.Shape.HLine)
        action_card.body.addWidget(div)

        self.selected_file_label = QLabel("")
        self.selected_file_label.setObjectName("HintLabel")
        self.selected_file_label.setVisible(False)

        status_row = QHBoxLayout()
        status_row.setSpacing(10)
        self.status_badge = StatusBadge()
        self.status_badge.set_tone("neutral", "Ready")
        self.status_label = QLabel("No file selected")
        self.status_label.setObjectName("HintLabel")
        self.status_label.setWordWrap(True)
        self.status_label.setMinimumWidth(0)
        status_row.addWidget(self.status_badge, alignment=Qt.AlignmentFlag.AlignVCenter)
        status_row.addWidget(self.status_label, stretch=1, alignment=Qt.AlignmentFlag.AlignVCenter)
        action_card.body.addLayout(status_row)
        self.body.addWidget(action_card)

        # 2. Staged Preview & Row Validation
        self.preview_summary_label = QLabel("")
        self.preview_summary_label.setObjectName("HintLabel")
        preview_card = SectionCard("2. Staged Preview & Row Validation", header_right=self.preview_summary_label)

        self.preview_table = DataTable(
            [
                "Row",
                "Order Code",
                "Batch",
                "Product",
                "Category",
                "Supplier",
                "Lot Size",
                "Expected Qty",
                "Status",
            ]
        )
        self.preview_table.setAlternatingRowColors(False)
        p_hdr = self.preview_table.horizontalHeader()
        p_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        p_hdr.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        p_hdr.setSectionResizeMode(7, QHeaderView.ResizeMode.ResizeToContents)
        self.preview_table.setFixedHeight(38)
        preview_card.body.addWidget(self.preview_table)

        self.empty_preview_label = QLabel("No rows staged")
        self.empty_preview_label.setObjectName("HintLabel")
        self.empty_preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_preview_label.setFixedHeight(88)
        preview_card.body.addWidget(self.empty_preview_label)
        self.body.addWidget(preview_card)

        # 3. Existing Orders in Database (compact summary header + expandable table)
        orders_card = SectionCard()
        orders_bar = QHBoxLayout()
        orders_bar.setContentsMargins(0, 0, 0, 0)
        orders_bar.setSpacing(12)
        orders_title = QLabel("3. EXISTING ORDERS")
        orders_title.setObjectName("FormSectionTitle")
        self.orders_status_badge = StatusBadge()
        self.orders_status_badge.setVisible(False)
        self.orders_status_label = QLabel("Loading orders…")
        self.orders_status_label.setObjectName("HintLabel")
        self.orders_status_label.setWordWrap(True)
        self.btn_toggle_orders = QPushButton("Show table ⌄")
        self.btn_toggle_orders.setObjectName("LinkButton")
        self.btn_toggle_orders.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh = QPushButton("Refresh")
        self.btn_refresh.setObjectName("SecondaryButton")
        self.btn_refresh.setFixedHeight(34)
        self.btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        orders_bar.addWidget(orders_title)
        orders_bar.addWidget(self.orders_status_label, stretch=1)
        orders_bar.addWidget(self.btn_toggle_orders)
        orders_bar.addWidget(self.btn_refresh)
        orders_card.body.addLayout(orders_bar)

        self.orders_body_container = QWidget()
        ob_lay = QVBoxLayout(self.orders_body_container)
        ob_lay.setContentsMargins(0, 6, 0, 0)
        ob_lay.setSpacing(10)

        self.orders_table = DataTable(
            ["Order Code", "Lot", "Product", "Supplier", "Total Boxes",
             "Sample Boxes", "Expected Qty", "Lot Decision", "Created At"]
        )
        self.orders_table.setMinimumHeight(210)
        ob_lay.addWidget(self.orders_table)

        self.order_detail_label = QLabel("Select an order row above to view its full details and batches.")
        self.order_detail_label.setObjectName("HintLabel")
        self.order_detail_label.setWordWrap(True)
        ob_lay.addWidget(self.order_detail_label)

        self.order_detail_grid = KeyValueGrid(columns=3)
        self.order_detail_grid.setVisible(False)
        ob_lay.addWidget(self.order_detail_grid)

        self.orders_body_container.setVisible(False)
        orders_card.body.addWidget(self.orders_body_container)

        self.body.addWidget(orders_card)
        self.body.addStretch()

        self.btn_template_csv.clicked.connect(lambda: self._on_save_template(".csv"))
        self.btn_template_xlsx.clicked.connect(lambda: self._on_save_template(".xlsx"))
        self.btn_load_file.clicked.connect(self._on_browse_file)
        self.btn_clear.clicked.connect(self.clear_selection)
        self.btn_commit.clicked.connect(self._on_commit_clicked)
        self.btn_refresh.clicked.connect(self._on_refresh_clicked)
        self.btn_toggle_orders.clicked.connect(self._toggle_orders_table)
        self.orders_table.itemSelectionChanged.connect(self._on_order_selected)

    def _toggle_orders_table(self) -> None:
        show = not self.orders_body_container.isVisible()
        self.orders_body_container.setVisible(show)
        self.btn_toggle_orders.setText("Hide table ⌃" if show else "Show table ⌄")

    def _set_operation_status(self, tone: str, badge_text: str, message: str) -> None:
        self.status_badge.set_tone(tone, badge_text)
        self.status_label.setText(message)

    def _set_busy(self, busy: bool, badge_text: str = "", message: str = "") -> None:
        self._busy = busy
        for btn in (self.btn_template_csv, self.btn_template_xlsx, self.btn_load_file, self.btn_refresh):
            btn.setEnabled(not busy)
        self.btn_clear.setEnabled(
            not busy and bool(self._selected_path or self._staged_rows or self._last_issues)
        )
        self.btn_commit.setEnabled(not busy and bool(self._staged_rows) and not self._last_issues)
        if busy and badge_text:
            self._set_operation_status("info", badge_text, message)

    def clear_selection(self) -> None:
        """Cancel the current file selection and reset staged preview state."""
        if self._busy:
            return
        self._source_file = ""
        self._selected_path = ""
        self._staged_rows = []
        self._last_issues = []
        self.selected_file_label.setText("Selected file: None")
        self.preview_summary_label.setText("")
        self.preview_table.set_rows([])
        self.preview_table.setFixedHeight(38)
        self.empty_preview_label.setVisible(True)
        self.btn_clear.setEnabled(False)
        self.btn_commit.setEnabled(False)
        self._set_operation_status("neutral", "Ready", "No file selected")

    def _validate(self, rows: list[ParsedRow]) -> list[ImportIssue]:
        if isinstance(self._repo, PostgresRepository):
            return self._repo.validate_orders(rows)[1]
        products = {p.code: p.category for p in self._repo.products}
        existing = {k.split(":", 1)[0].upper() for k in self._repo.orders}
        return validate_rows(rows, products, existing)[1]

    def _parse_and_validate(self, file_path: Union[Path, str]) -> tuple[Path, list[ParsedRow], list[ImportIssue]]:
        path = Path(file_path)
        parsed = parse_order_file(path)
        rows = as_parsed_rows(parsed.rows)
        issues = check_headers(parsed.headers) or self._validate(rows)
        return path, rows, issues

    def _apply_preview(self, path: Path, rows: list[ParsedRow], issues: list[ImportIssue]) -> None:
        self._source_file = path.name
        self._selected_path = str(path)
        self._last_issues = list(issues)
        self._staged_rows = [] if issues else rows
        self.selected_file_label.setText(f"Selected file: {path.name}")

        by_row: dict[Optional[int], list[ImportIssue]] = {}
        for issue in issues:
            by_row.setdefault(issue.row, []).append(issue)

        preview_rows = []
        invalid_rows = 0
        for row in rows:
            v = row.values
            problems = by_row.get(row.row_number, [])
            if problems:
                invalid_rows += 1
                status = "✖ " + "; ".join(f"{i.field}: {i.message}" if i.field else i.message for i in problems)
            else:
                status = "✔ Ready"
            preview_rows.append([
                str(row.row_number), v.get("order_code", "").upper(),
                v.get("batch", "").upper() or DEFAULT_BATCH,
                v.get("product_code", "").upper(), v.get("goods_category", ""), v.get("supplier", ""),
                v.get("lot_size", ""), v.get("expected_quantity", ""), status,
            ])

        self.preview_table.set_rows(preview_rows, rows)
        if preview_rows:
            self.preview_table.fit_height_to_rows(min_height=120, max_height=280)
        else:
            self.preview_table.setFixedHeight(38)
        self.empty_preview_label.setVisible(len(preview_rows) == 0)
        status_col = self.preview_table.columnCount() - 1
        for r, row in enumerate(rows):
            item = self.preview_table.item(r, status_col)
            if item is None:
                continue
            has_err = bool(by_row.get(row.row_number))
            item.setForeground(_COLOR_ERR if has_err else _COLOR_OK)
            item.setToolTip(item.text())

        valid_rows = len(rows) - invalid_rows
        file_issues = by_row.get(None, [])
        if file_issues:
            summary = "✖ File validation error: " + " | ".join(str(i) for i in file_issues)
        else:
            summary = f"Total rows: {len(rows)}  ·  Valid: {valid_rows}  ·  Invalid: {invalid_rows}"
        self.preview_summary_label.setText(summary)

        self.btn_clear.setEnabled(True)
        self.btn_commit.setEnabled(not issues and bool(rows))

        if issues:
            first = str(file_issues[0]) if file_issues else str(issues[0])
            self._set_operation_status(
                "critical",
                "Validation Failed",
                f"✖ {path.name}: {len(issues)} issue(s) in {len(rows)} row(s); the file will not be imported. {first}",
            )
        else:
            self._set_operation_status(
                "good",
                "Valid",
                f"Loaded {len(rows)} row(s) from {path.name}: all valid, ready to import.",
            )

    def load_file(self, file_path: Union[Path, str]) -> list[ImportIssue]:
        """Parse and validate ``file_path`` into the preview; return all issues found.

        Raises:
            ImportFileError: The file cannot be read as an import table.
        """
        self._set_operation_status("info", "Reading File", f"Reading and validating {Path(file_path).name}…")
        try:
            path, rows, issues = self._parse_and_validate(file_path)
        except ImportFileError as exc:
            self._handle_invalid_file(Path(file_path).name, str(exc))
            raise
        self._apply_preview(path, rows, issues)
        return issues

    def _handle_invalid_file(self, filename: str, reason: str) -> None:
        self._source_file = filename
        self._selected_path = filename
        self._staged_rows = []
        self._last_issues = [ImportIssue(None, None, "", reason)]
        self.selected_file_label.setText(f"Selected file: {filename}")
        self.preview_table.set_rows([])
        self.preview_table.setFixedHeight(38)
        self.empty_preview_label.setVisible(True)
        self.preview_summary_label.setText(f"✖ File error: {reason}")
        self.btn_clear.setEnabled(True)
        self.btn_commit.setEnabled(False)
        self._set_operation_status("critical", "Invalid File", f"✖ Could not read file: {reason}")

    @staticmethod
    def _format_sampled_boxes(order: Order) -> str:
        if order.sampled_boxes is None:
            return "All"
        if not order.sampled_boxes:
            return "Not locked"
        width = max(2, len(str(order.total_boxes)))
        return ", ".join(f"{n:0{width}d}" for n in order.sampled_boxes)

    def _run_import(self, rows: list[ParsedRow], source_file: str) -> tuple[int, list]:
        if isinstance(self._repo, PostgresRepository):
            return self._repo.import_orders(rows, actor=self._actor, source_file=source_file)
        return self._repo.import_orders(rows)

    def _apply_import_result(self, imported: int, errors: list) -> None:
        staged_codes = list(self._last_staged_codes)
        self._last_staged_codes = []
        self._staged_rows = []
        self._last_issues = [e for e in errors if isinstance(e, ImportIssue)]
        if not errors:
            self.preview_table.set_rows([])
            self.preview_table.setFixedHeight(38)
            self.empty_preview_label.setVisible(True)
            self.preview_summary_label.setText(f"✔ Imported {imported} lot row(s) from {self._source_file}.")
        self.btn_commit.setEnabled(False)
        self.btn_clear.setEnabled(bool(self._selected_path))
        self.refresh()
        sample_note = ""
        if imported > 0 and isinstance(self._repo, PostgresRepository) and staged_codes:
            try:
                orders = self._repo.orders
                summaries = [
                    f"{code} → {self._format_sampled_boxes(orders[code])}"
                    for code in staged_codes
                    if code in orders and orders[code].sampled_boxes
                ]
                if summaries:
                    sample_note = " Sample boxes: " + "; ".join(summaries) + "."
            except Exception:  # noqa: BLE001
                pass
        if errors:
            self._set_operation_status(
                "critical",
                "Import Failed",
                f"✖ Import rejected, nothing was stored. {errors[0]}{sample_note}",
            )
        else:
            self._set_operation_status(
                "good",
                "Imported",
                f"✔  Successfully imported {imported} lot row(s) into database.{sample_note}",
            )
        if imported > 0:
            self.orders_imported.emit(imported)

    def commit_staged_orders(self) -> tuple[int, list]:
        """Import the staged file atomically; nothing is stored if any row fails."""
        if self._busy:
            return 0, [ImportIssue(None, None, "", "An import operation is already in progress.")]
        if not self._staged_rows:
            return 0, ["No rows staged."]
        self._last_staged_codes = [
            (row.values.get("order_code") or "").strip().upper()
            for row in self._staged_rows
            if (row.values.get("order_code") or "").strip()
        ]
        self._set_busy(True, "Importing", f"Importing {len(self._staged_rows)} lot row(s) into database…")
        try:
            imported, errors = self._run_import(self._staged_rows, self._source_file)
        except Exception as exc:  # noqa: BLE001 — never crash desktop UI on DB/API failure
            imported, errors = 0, [ImportIssue(None, None, "", f"Database/API error: {exc}")]
        finally:
            self._set_busy(False)
        self._apply_import_result(imported, errors)
        return imported, errors

    def _apply_orders(self, orders: list[Order]) -> None:
        self.orders_table.set_rows(
            [
                [
                    o.order_code,
                    o.lot_code or "—",
                    f"{o.product.name} ({o.product.code})",
                    o.supplier,
                    str(o.total_boxes),
                    self._format_sampled_boxes(o),
                    str(o.expected_quantity) if o.expected_quantity is not None else "—",
                    o.lot_outcome or "—",
                    fmt_datetime(o.created_at),
                ]
                for o in orders
            ],
            orders,
        )
        self.order_detail_grid.setVisible(False)
        if not orders:
            self.orders_status_badge.set_tone("neutral", "Empty")
            self.orders_status_label.setText("No orders found in database.")
            self.order_detail_label.setText("No orders available to inspect.")
            return
        distinct_orders = len({o.order_code.split(":", 1)[0] for o in orders})
        tone = "info" if isinstance(self._repo, MockRepository) else "good"
        badge = "Demo" if isinstance(self._repo, MockRepository) else "Connected"
        self.orders_status_badge.set_tone(tone, badge)
        lot_word = "lot" if len(orders) == 1 else "lots"
        ord_word = "order" if distinct_orders == 1 else "orders"
        self.orders_status_label.setText(f"{len(orders)} {lot_word} across {distinct_orders} {ord_word}")
        self.order_detail_label.setText("Select an order row above to view its full details and batches.")

    def _apply_orders_error(self, message: str) -> None:
        self.orders_table.set_rows([])
        self.order_detail_grid.setVisible(False)
        self.orders_status_badge.set_tone("critical", "DB Error")
        self.orders_status_label.setText(f"✖ Could not load orders from database: {message}")
        self.order_detail_label.setText("Database connection is unavailable. Check Settings and click Refresh.")

    def refresh(self) -> None:
        """Reload the persisted orders list via the repository List Orders API."""
        self.orders_status_badge.set_tone("info", "Loading")
        self.orders_status_label.setText("Loading orders from database…")
        try:
            orders = self._repo.list_orders()
        except Exception as exc:  # noqa: BLE001 — keep UI alive when DB is unreachable
            self._apply_orders_error(str(exc))
            return
        self._apply_orders(orders)

    def show_order_detail(self, order_code: str) -> list[Order]:
        """Fetch full order & batch details via the repository Get Order API."""
        base_code = (order_code or "").split(":", 1)[0].strip()
        if not base_code:
            self.order_detail_grid.setVisible(False)
            return []
        try:
            lots = self._repo.get_order(base_code)
        except Exception as exc:  # noqa: BLE001
            self.order_detail_grid.setVisible(False)
            self.order_detail_label.setText(f"✖ Could not load order '{base_code}': {exc}")
            return []
        if not lots:
            self.order_detail_grid.setVisible(False)
            self.order_detail_label.setText(f"Order '{base_code}' was not found in database.")
            return []

        selected = self.orders_table.selected_payload()
        active = selected if isinstance(selected, Order) and selected.order_code.split(":", 1)[0] == base_code else lots[0]
        batch_summary = ", ".join(f"{o.lot_code or DEFAULT_BATCH} ({o.total_boxes} boxes)" for o in lots)
        self.order_detail_label.setText(f"Order Detail — {base_code} ({len(lots)} batch(es))")
        self.order_detail_grid.set_items([
            ("Order Code", base_code),
            ("Selected Batch", active.lot_code or DEFAULT_BATCH),
            ("All Batches", batch_summary),
            ("Product", f"{active.product.name} ({active.product.code})"),
            ("Goods Category", active.product.category),
            ("Supplier", active.supplier or "—"),
            ("Lot Size (Boxes)", str(active.total_boxes)),
            ("Expected Quantity", str(active.expected_quantity) if active.expected_quantity is not None else "—"),
            ("Lot Decision / Created", f"{active.lot_outcome or 'Pending'}  ·  {fmt_datetime(active.created_at)}"),
        ])
        self.order_detail_grid.setVisible(True)
        return lots

    def _on_order_selected(self) -> None:
        selected = self.orders_table.selected_payload()
        if isinstance(selected, Order):
            self.show_order_detail(selected.order_code)

    def _start_background(self, key: str, badge: str, message: str, fn: Callable[[], object]) -> None:
        if self._busy:
            return
        self._set_busy(True, badge, message)
        QThreadPool.globalInstance().start(_BackgroundTask(key, fn, self._signals))

    def _on_task_finished(self, key: str, result: object, error: object) -> None:
        if self._closed:
            return
        self._set_busy(False)
        if key == "load":
            if isinstance(error, ImportFileError):
                self._handle_invalid_file(Path(self._selected_path).name, str(error))
            elif error is not None:
                self._handle_invalid_file(Path(self._selected_path).name, str(error))
            else:
                path, rows, issues = result  # type: ignore[misc]
                self._apply_preview(path, rows, issues)
        elif key == "import":
            if error is not None:
                self._apply_import_result(0, [ImportIssue(None, None, "", f"Database/API error: {error}")])
            else:
                imported, errors = result  # type: ignore[misc]
                self._apply_import_result(imported, errors)
        elif key == "refresh":
            if error is not None:
                self._apply_orders_error(str(error))
            else:
                self._apply_orders(result)  # type: ignore[arg-type]

    def _on_commit_clicked(self) -> None:
        if self._busy or not self._staged_rows:
            return
        rows = list(self._staged_rows)
        self._last_staged_codes = [
            (row.values.get("order_code") or "").strip().upper()
            for row in rows
            if (row.values.get("order_code") or "").strip()
        ]
        source_file = self._source_file
        self._start_background(
            "import",
            "Importing",
            f"Importing {len(rows)} lot row(s) into database…",
            lambda: self._run_import(rows, source_file),
        )

    def _on_refresh_clicked(self) -> None:
        if self._busy:
            return
        self.orders_status_badge.set_tone("info", "Loading")
        self.orders_status_label.setText("Loading orders from database…")
        self._start_background("refresh", "", "", self._repo.list_orders)

    def _on_save_template(self, ext: str) -> None:
        default_name = f"agroscan_orders_template{ext}"
        flt = "Excel Workbook (*.xlsx)" if ext == ".xlsx" else "CSV Files (*.csv)"
        path, _ = QFileDialog.getSaveFileName(self, "Save Order Import Template", default_name, flt)
        if not path:
            return
        try:
            products = self._repo.products
        except Exception:  # noqa: BLE001 — fall back to v1.2 default categories if DB is offline
            products = None
        try:
            out = write_order_template(path, products=products)
            self._set_operation_status("good", "Template Saved", f"✔  Saved template to {out}")
        except Exception as exc:
            QMessageBox.critical(self, "Template Error", f"Could not write template:\n{exc}")

    def _on_browse_file(self) -> None:
        if self._busy:
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Order CSV or Excel File",
            "",
            "Spreadsheets (*.csv *.xlsx);;CSV Files (*.csv);;Excel Files (*.xlsx)",
        )
        if not path:
            return
        self._selected_path = path
        self.selected_file_label.setText(f"Selected file: {Path(path).name}")
        self._start_background(
            "load",
            "Validating",
            f"Reading and validating {Path(path).name}…",
            lambda: self._parse_and_validate(path),
        )

    def _sync_action_buttons_layout(self) -> None:
        vw = self.scroll.viewport().width()
        win = self.window()
        win_w = win.width() if (win is not None and win is not self and win.width() > 0) else (vw + 248)
        stacked = (0 < vw < 820) or (0 < win_w < 1100)
        if stacked == self._btns_stacked:
            return
        self._btns_stacked = stacked
        self._btn_grid.removeWidget(self._left_btns_holder)
        self._btn_grid.removeWidget(self._right_btns_holder)
        if stacked:
            self._btn_grid.addWidget(self._left_btns_holder, 0, 0)
            self._btn_grid.addWidget(self._right_btns_holder, 1, 0)
            self._btn_grid.setColumnStretch(0, 1)
            self._btn_grid.setColumnStretch(1, 0)
        else:
            self._btn_grid.addWidget(self._left_btns_holder, 0, 0)
            self._btn_grid.addWidget(self._right_btns_holder, 0, 1)
            self._btn_grid.setColumnStretch(0, 1)
            self._btn_grid.setColumnStretch(1, 0)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._sync_action_buttons_layout()

    def showEvent(self, event) -> None:  # noqa: N802
        if not self._busy:
            self.refresh()
        super().showEvent(event)
        self._sync_action_buttons_layout()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closed = True
        super().closeEvent(event)
