"""Catalog & Criteria page — step 2: goods categories, products and defect criteria.

Admin only (``navigation.py``). Left: products filtered by goods category.
Right: editor for the selected product — general data, the YOLO model file
(D-024), Needs-Review thresholds and per-defect criteria (D-023), plus a live
plain-English preview of how the rule engine will read them.

UI-shell phase: changes are stored in ``MockRepository`` (RAM only). The
editor configures thresholds; it does not change how they are evaluated.
"""

from typing import Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from agroscan.models.inspection_models import DefectCriterion, Product
from agroscan.services.catalog_validation import parse_class_list, validate_product
from agroscan.services.mock_repository import MockRepository
from agroscan.ui.components.data_table import DataTable
from agroscan.ui.components.page_layout import InfoBadge, PageHeader, SectionCard, make_hint

_ALL_CATEGORIES = "All categories"


def describe_rules(product: Product) -> list[str]:
    """Plain-English reading of a product's criteria, in rule-engine order (D-023)."""
    lines: list[str] = []
    critical = [c for c in product.criteria if c.is_critical]
    ratio = [c for c in product.criteria if not c.is_critical]
    for c in critical:
        lines.append(f"FAIL immediately if any '{c.defect_class}' is detected (critical defect).")
    for c in ratio:
        lines.append(f"FAIL if '{c.defect_class}' exceeds {c.max_ratio:.1%} of detected objects.")
    lines.append(
        f"NEEDS REVIEW if fewer than {product.min_objects} objects are detected "
        f"or mean confidence is below {product.min_confidence:.0%}."
    )
    lines.append("PASS otherwise. The reviewer always confirms the final decision.")
    configured = {c.defect_class for c in product.criteria}
    unchecked = [c for c in product.detect_classes[1:] if c not in configured]
    if unchecked:
        lines.append(f"Not evaluated (no criterion): {', '.join(unchecked)}.")
    return lines


class _ProductCellWidget(QWidget):
    """Two-line cell for Catalog product list: 'Banana · BANANA' + 'banana_defect.onnx'."""

    def __init__(self, product: Product, selected: bool = False, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        col = QVBoxLayout(self)
        col.setContentsMargins(10, 6, 8, 6)
        col.setSpacing(2)
        self.top_lbl = QLabel()
        self.top_lbl.setTextFormat(Qt.TextFormat.RichText)
        self._product = product
        self.sub_lbl = QLabel(product.model_file or "—")
        col.addWidget(self.top_lbl)
        col.addWidget(self.sub_lbl)
        self.set_selected(selected)

    def set_selected(self, selected: bool) -> None:
        from agroscan.ui.theme import theme_manager
        if theme_manager().is_dark:
            name_color = "#7DD3FC" if selected else "#F8FAFC"
            code_color = "#38BDF8" if selected else "#94A3B8"
            sub_color = "#7DD3FC" if selected else "#94A3B8"
        else:
            name_color = "#1D4ED8" if selected else "#0F172A"
            code_color = "#2563EB" if selected else "#64748B"
            sub_color = "#3B82F6" if selected else "#64748B"
        self.top_lbl.setText(
            f"<span style='font-size:13px; font-weight:700; color:{name_color};'>{self._product.name}</span>"
            f" <span style='font-size:12px; font-weight:500; color:{code_color};'>· {self._product.code}</span>"
        )
        self.sub_lbl.setStyleSheet(f"font-size: 11px; color: {sub_color}; background: transparent;")


class CatalogPage(QWidget):
    """Goods Category & Criteria Editor."""

    catalog_changed = Signal()

    _COL_CLASS, _COL_RATIO, _COL_CRITICAL = range(3)

    def __init__(self, repo: MockRepository, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("CatalogPage")
        self._repo = repo
        self._original: Optional[Product] = None   # Product being edited (None = new)
        self._baseline: Optional[Product] = None   # Form state at load, for dirty check
        self._loading = False
        self._product_cells: list[_ProductCellWidget] = []
        self._init_ui()
        self._connect_signals()
        from agroscan.ui.theme import theme_manager
        theme_manager().theme_changed.connect(lambda _t: self._sync_product_cell_selection())
        self.refresh()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _init_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 20, 28, 22)
        root.setSpacing(14)
        root.addWidget(PageHeader("Catalog & Criteria"))

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("ReviewSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(24)
        splitter.addWidget(self._build_list_panel())
        splitter.addWidget(self._build_editor_panel())
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([380, 760])
        root.addWidget(splitter, 1)

    def _build_list_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("FormCard")
        panel.setMinimumWidth(290)
        panel.setMaximumWidth(440)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(10)
        filter_label = QLabel("Category")
        filter_label.setObjectName("InlineFormLabel")
        self.category_filter = QComboBox()
        self.category_filter.setObjectName("FormCombo")
        self.category_filter.setMinimumWidth(0)
        self.category_filter.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.category_filter.setMinimumContentsLength(8)
        filter_row.addWidget(filter_label)
        filter_row.addWidget(self.category_filter, 1)
        layout.addLayout(filter_row)

        self.search_field = QLineEdit()
        self.search_field.setObjectName("FormField")
        self.search_field.setMinimumWidth(0)
        self.search_field.setPlaceholderText("Search product, code, or model...")
        self.search_field.setClearButtonEnabled(True)
        layout.addWidget(self.search_field)

        self.count_label = QLabel("")
        self.count_label.setObjectName("FormSectionTitle")
        layout.addWidget(self.count_label)

        self.product_table = DataTable(["Product", "Category", "Criteria"])
        self.product_table.setAlternatingRowColors(False)
        self.product_table.verticalHeader().setDefaultSectionSize(54)
        p_hdr = self.product_table.horizontalHeader()
        p_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        p_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        p_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        p_hdr.resizeSection(2, 76)
        hdr2 = self.product_table.horizontalHeaderItem(2)
        if hdr2 is not None:
            hdr2.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.product_table, 1)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        self.btn_new = QPushButton("+ New Product")
        self.btn_new.setObjectName("PrimaryButton")
        self.btn_new.setFixedHeight(40)
        self.btn_new.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_delete = QPushButton("Delete")
        self.btn_delete.setObjectName("DangerButton")
        self.btn_delete.setFixedHeight(40)
        self.btn_delete.setMinimumWidth(78)
        self.btn_delete.setCursor(Qt.CursorShape.PointingHandCursor)
        buttons.addWidget(self.btn_new, 1)
        buttons.addWidget(self.btn_delete, 0)
        layout.addLayout(buttons)
        return panel

    def _build_editor_panel(self) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setObjectName("PageScrollArea")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(340)

        outer_content = QWidget()
        outer_content.setObjectName("ScrollContent")
        outer_content.setMinimumWidth(0)
        outer_layout = QHBoxLayout(outer_content)
        outer_layout.setContentsMargins(0, 0, 8, 0)
        outer_layout.setSpacing(0)

        content = QWidget()
        content.setObjectName("ScrollContent")
        content.setMinimumWidth(0)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 12)
        layout.setSpacing(14)

        head_row = QHBoxLayout()
        head_row.setSpacing(12)
        self.editor_title = QLabel("")
        self.editor_title.setObjectName("PageTitleSmall")
        self.editor_title.setWordWrap(True)
        head_row.addWidget(self.editor_title, 1)
        self.usage_label = QLabel("")
        self.usage_label.setObjectName("MockBadge")
        self.usage_label.setStyleSheet("padding: 6px 12px; border-radius: 12px; font-size: 11px; letter-spacing: 0.2px;")
        self.usage_label.setWordWrap(False)
        head_row.addWidget(self.usage_label, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(head_row)

        # Product Configuration (clean 2-column grid + Detect Classes ⓘ)
        general = SectionCard("Product Configuration")
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        self.code_field = self._line("e.g. BANANA")
        self.name_field = self._line("e.g. Banana")
        self.category_field = QComboBox()
        self.category_field.setObjectName("FormCombo")
        self.category_field.setMinimumWidth(0)
        self.category_field.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.category_filter.setMinimumContentsLength(8)
        self.category_field.setEditable(True)
        self.category_field.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.category_field.lineEdit().setPlaceholderText("Choose or type category")
        self.model_field = self._line("e.g. banana_defect.onnx")
        self.classes_field = self._line("e.g. fresh, bruised, rotten")
        self.form_field = self._line("e.g. fresh_whole")
        self.source_edition_field = self._line("e.g. AgroScan Workstation v1.2")

        grid.addWidget(self._field_cell("Code", self.code_field), 0, 0)
        grid.addWidget(self._field_cell("Goods Category", self.category_field), 0, 1)
        grid.addWidget(self._field_cell("Name", self.name_field), 1, 0)
        grid.addWidget(self._field_cell("YOLO Model File", self.model_field), 1, 1)

        classes_cell = QWidget()
        cc_lay = QVBoxLayout(classes_cell)
        cc_lay.setContentsMargins(0, 0, 0, 0)
        cc_lay.setSpacing(6)
        cc_hdr = QHBoxLayout()
        cc_hdr.setContentsMargins(0, 0, 0, 0)
        cc_hdr.setSpacing(6)
        cc_lbl = QLabel("Detect Classes")
        cc_lbl.setObjectName("InlineFormLabel")
        cc_info = InfoBadge(
            "Detect classes must match the exact class names returned by the YOLO ONNX model.\n"
            "List the healthy/conforming class first, followed by defect classes (comma-separated, e.g. fresh, bruised, rotten).",
            title="Detect Classes Rule",
        )
        cc_hdr.addWidget(cc_lbl)
        cc_hdr.addWidget(cc_info)
        cc_hdr.addStretch(1)
        cc_lay.addLayout(cc_hdr)
        cc_lay.addWidget(self.classes_field)
        grid.addWidget(classes_cell, 2, 0, 1, 2)
        grid.addWidget(self._field_cell("Product Form", self.form_field), 3, 0)
        grid.addWidget(self._field_cell("Source Edition", self.source_edition_field), 3, 1)

        general.body.addLayout(grid)
        layout.addWidget(general)

        # Needs Review thresholds (clean 2-column row + ⓘ info tooltip)
        review = SectionCard(
            "Needs Review Thresholds",
            info_tooltip=(
                "If detected objects fall below Minimum Objects or mean confidence is below "
                "Minimum Mean Confidence, the box is flagged as Needs Review and deep analysis is suggested."
            ),
        )
        rev_grid = QGridLayout()
        rev_grid.setContentsMargins(0, 0, 0, 0)
        rev_grid.setHorizontalSpacing(16)
        rev_grid.setColumnStretch(0, 1)
        rev_grid.setColumnStretch(1, 1)
        self.min_objects_spin = QSpinBox()
        self.min_objects_spin.setObjectName("FormSpin")
        self.min_objects_spin.setRange(1, 500)
        self.min_conf_spin = QSpinBox()
        self.min_conf_spin.setObjectName("FormSpin")
        self.min_conf_spin.setRange(0, 100)
        self.min_conf_spin.setSuffix(" %")
        rev_grid.addWidget(self._field_cell("Minimum Objects", self.min_objects_spin), 0, 0)
        rev_grid.addWidget(self._field_cell("Minimum Mean Confidence", self.min_conf_spin), 0, 1)
        review.body.addLayout(rev_grid)
        layout.addWidget(review)

        # Defect criteria
        criteria = SectionCard(
            "Defect Criteria",
            info_tooltip=(
                "Max Ratio: box is proposed as Fail when that defect's share of detected objects exceeds the limit.\n"
                "Critical: any occurrence proposes Fail immediately (Max Ratio is ignored)."
            ),
        )
        self.criteria_table = QTableWidget(0, 3)
        self.criteria_table.setObjectName("DataTable")
        self.criteria_table.setHorizontalHeaderLabels(["Defect Class", "Max Ratio", "Critical"])
        self.criteria_table.verticalHeader().setVisible(False)
        self.criteria_table.verticalHeader().setDefaultSectionSize(44)
        self.criteria_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.criteria_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.criteria_table.setShowGrid(False)
        self.criteria_table.setMinimumHeight(148)
        header = self.criteria_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        criteria.body.addWidget(self.criteria_table)
        crit_buttons = QHBoxLayout()
        self.btn_add_criterion = QPushButton("+ Add Criterion")
        self.btn_add_criterion.setObjectName("SecondaryButton")
        self.btn_remove_criterion = QPushButton("Remove Selected")
        self.btn_remove_criterion.setObjectName("SecondaryButton")
        for btn in (self.btn_add_criterion, self.btn_remove_criterion):
            btn.setFixedHeight(36)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            crit_buttons.addWidget(btn)
        crit_buttons.addStretch()
        criteria.body.addLayout(crit_buttons)
        self.conflict_label = QLabel("")
        self.conflict_label.setObjectName("WarningNote")
        self.conflict_label.setWordWrap(True)
        self.conflict_label.setVisible(False)
        criteria.body.addWidget(self.conflict_label)
        layout.addWidget(criteria)

        # Preview
        preview = SectionCard("Rule Preview")
        self.preview_label = QLabel("")
        self.preview_label.setObjectName("VlmValue")
        self.preview_label.setWordWrap(True)
        preview.body.addWidget(self.preview_label)
        layout.addWidget(preview)

        self.error_label = QLabel("")
        self.error_label.setObjectName("InlineErrorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        actions = QHBoxLayout()
        self.status_label = QLabel("")
        self.status_label.setObjectName("HintLabel")
        self.status_label.setWordWrap(True)
        actions.addWidget(self.status_label, 1)
        self.btn_revert = QPushButton("Revert")
        self.btn_revert.setObjectName("SecondaryButton")
        self.btn_approve = QPushButton("Approve for Import")
        self.btn_approve.setObjectName("SecondaryButton")
        self.btn_save = QPushButton("Save Changes")
        self.btn_save.setObjectName("PrimaryButton")
        for btn in (self.btn_revert, self.btn_approve, self.btn_save):
            btn.setFixedHeight(40)
            btn.setMinimumWidth(115)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            actions.addWidget(btn)
        layout.addLayout(actions)
        layout.addStretch()

        outer_layout.addWidget(content, 1)
        outer_layout.addStretch(0)
        scroll.setWidget(outer_content)
        return scroll

    @staticmethod
    def _field_cell(label_text: str, field_widget: QWidget) -> QWidget:
        cell = QWidget()
        cell.setMinimumWidth(0)
        lay = QVBoxLayout(cell)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lbl = QLabel(label_text)
        lbl.setObjectName("InlineFormLabel")
        lay.addWidget(lbl)
        lay.addWidget(field_widget)
        return cell

    @staticmethod
    def _line(placeholder: str) -> QLineEdit:
        field = QLineEdit()
        field.setObjectName("FormField")
        field.setMinimumWidth(0)
        field.setPlaceholderText(placeholder)
        return field

    @staticmethod
    def _label(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("FormLabel")
        return label

    def _connect_signals(self) -> None:
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self._fill_table)
        self._cached_products: Optional[list[Product]] = None

        self.category_filter.currentIndexChanged.connect(lambda _: self._fill_table())
        self.search_field.textChanged.connect(lambda _: (self._search_timer.stop(), self._fill_table()))
        self.search_field.returnPressed.connect(lambda: (self._search_timer.stop(), self._fill_table()))
        self.product_table.itemSelectionChanged.connect(self._on_selection_changed)
        self.btn_new.clicked.connect(self._on_new)
        self.btn_delete.clicked.connect(self._on_delete)
        self.btn_add_criterion.clicked.connect(lambda: self._add_criterion_row())
        self.btn_remove_criterion.clicked.connect(self._on_remove_criterion)
        self.btn_revert.clicked.connect(self._on_revert)
        self.btn_approve.clicked.connect(self._on_approve_profile)
        self.btn_save.clicked.connect(self._on_save)

        for field in (self.code_field, self.name_field, self.model_field, self.form_field, self.source_edition_field):
            field.textChanged.connect(self._on_form_changed)
        self.classes_field.textChanged.connect(self._on_classes_changed)
        self.category_field.currentTextChanged.connect(self._on_form_changed)
        self.min_objects_spin.valueChanged.connect(self._on_form_changed)
        self.min_conf_spin.valueChanged.connect(self._on_form_changed)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def is_dirty(self) -> bool:
        return self._baseline is not None and self.form_product() != self._baseline

    def confirm_discard_changes(self) -> bool:
        """Ask the user before leaving the page when unsaved edits exist."""
        return self._confirm_discard()

    def refresh(self, select_code: Optional[str] = None) -> None:
        """Reload categories and products; keep or set the selected product."""
        self._search_timer.stop()
        self._cached_products = list(self._repo.products)
        current = select_code or (self._original.code if self._original else None)
        self.category_filter.blockSignals(True)
        wanted = self.category_filter.currentText() or _ALL_CATEGORIES
        self.category_filter.clear()
        self.category_filter.addItem(_ALL_CATEGORIES)
        cats = sorted({p.category for p in self._cached_products if p.category})
        self.category_filter.addItems(cats)
        index = self.category_filter.findText(wanted)
        self.category_filter.setCurrentIndex(max(index, 0))
        self.category_filter.blockSignals(False)
        self._fill_table(current)

    def form_product(self) -> Product:
        """Product built from the current form values (not validated)."""
        criteria = []
        for row in range(self.criteria_table.rowCount()):
            combo: QComboBox = self.criteria_table.cellWidget(row, self._COL_CLASS)
            spin: QDoubleSpinBox = self.criteria_table.cellWidget(row, self._COL_RATIO)
            check = self._row_checkbox(row)
            criteria.append(DefectCriterion(
                defect_class=combo.currentText().strip(),
                max_ratio=round(spin.value() / 100, 4),
                is_critical=check.isChecked(),
            ))
        return Product(
            code=self.code_field.text().strip().upper(),
            name=self.name_field.text().strip(),
            category=self.category_field.currentText().strip(),
            model_file=self.model_field.text().strip(),
            detect_classes=parse_class_list(self.classes_field.text()),
            criteria=criteria,
            min_objects=self.min_objects_spin.value(),
            min_confidence=round(self.min_conf_spin.value() / 100, 2),
        )

    # ------------------------------------------------------------------
    # Product list
    # ------------------------------------------------------------------

    def _visible_products(self) -> list[Product]:
        category = self.category_filter.currentText()
        all_products = self._cached_products if self._cached_products is not None else list(self._repo.products)
        items = (
            list(all_products)
            if not category or category == _ALL_CATEGORIES
            else [p for p in all_products if p.category == category]
        )
        needle = self.search_field.text().strip().lower()
        if not needle:
            return items
        return [
            p for p in items
            if needle in p.code.lower()
            or needle in p.name.lower()
            or needle in p.category.lower()
            or needle in p.model_file.lower()
        ]

    def _fill_table(self, select_code: Optional[str] = None) -> None:
        products = self._visible_products()
        self.count_label.setText(f"{len(products)} PRODUCTS")
        self._product_cells.clear()
        self.product_table.blockSignals(True)
        self.product_table.set_rows([
            ["", p.category, str(len(p.criteria))] for p in products
        ], products)
        for row_idx, p in enumerate(products):
            it0 = self.product_table.item(row_idx, 0)
            if it0 is not None:
                it0.setToolTip(f"{p.name} ({p.code}) — {p.model_file}")
            it2 = self.product_table.item(row_idx, 2)
            if it2 is not None:
                it2.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                f = QFont("Inter", 10, QFont.Weight.Bold)
                it2.setFont(f)
            cell = _ProductCellWidget(p, selected=False, parent=self.product_table)
            self.product_table.setCellWidget(row_idx, 0, cell)
            self._product_cells.append(cell)
        self.product_table.blockSignals(False)

        codes = [p.code for p in products]
        if select_code in codes:
            self._select_row(codes.index(select_code))
        elif self._original is None and self._baseline is not None:
            self._sync_product_cell_selection()
            return                                  # Keep a "new product" form open
        elif products:
            self._select_row(0)
        else:
            self._load_product(None)

    def _sync_product_cell_selection(self) -> None:
        cur = self.product_table.currentRow()
        for idx, cell in enumerate(self._product_cells):
            cell.set_selected(idx == cur)

    def _select_row(self, row: int) -> None:
        self.product_table.blockSignals(True)
        self.product_table.selectRow(row)
        self.product_table.blockSignals(False)
        self._sync_product_cell_selection()
        product: Optional[Product] = self.product_table.payload_at(row)
        if product is not None and (self._original is None or product.code != self._original.code
                                    or self._baseline is None):
            self._load_product(product)

    def _on_selection_changed(self) -> None:
        self._sync_product_cell_selection()
        product: Optional[Product] = self.product_table.selected_payload()
        if product is None or (self._original is not None and product.code == self._original.code):
            return
        if not self._confirm_discard():
            self._reselect_current()
            self._sync_product_cell_selection()
            return
        self._load_product(product)

    def _reselect_current(self) -> None:
        self.product_table.blockSignals(True)
        self.product_table.clearSelection()
        if self._original is not None:
            for row in range(self.product_table.rowCount()):
                payload = self.product_table.payload_at(row)
                if payload is not None and payload.code == self._original.code:
                    self.product_table.selectRow(row)
                    break
        self.product_table.blockSignals(False)

    def _confirm_discard(self) -> bool:
        if not self.is_dirty:
            return True
        answer = QMessageBox.question(
            self, "Unsaved Changes",
            "You have unsaved changes to this product. Discard them?",
        )
        return answer == QMessageBox.StandardButton.Yes

    # ------------------------------------------------------------------
    # Editor
    # ------------------------------------------------------------------

    def _load_product(self, product: Optional[Product]) -> None:
        """Fill the editor with ``product``; ``None`` opens an empty new-product form."""
        self._loading = True
        self._original = product
        is_new = product is None
        draft = product or Product(
            code="", name="",
            category=(self.category_filter.currentText()
                      if self.category_filter.currentText() != _ALL_CATEGORIES else ""),
            model_file="", detect_classes=["fresh"], criteria=[],
        )

        self.editor_title.setTextFormat(Qt.TextFormat.RichText)
        if is_new:
            self.editor_title.setText("New Product")
        else:
            self.editor_title.setText(
                f"{draft.name} <span style='color:#64748B; font-weight:600; font-size:20px;'>· {draft.code}</span>"
            )
        self.code_field.setText(draft.code)
        self.code_field.setReadOnly(not is_new)
        self.code_field.setObjectName("FormField" if is_new else "ReadOnlyField")
        self.code_field.style().unpolish(self.code_field)
        self.code_field.style().polish(self.code_field)
        self.name_field.setText(draft.name)
        self.category_field.clear()
        self.category_field.addItems(self._repo.categories())
        self.category_field.setEditText(draft.category)
        self.model_field.setText(draft.model_file)
        self.classes_field.setText(", ".join(draft.detect_classes))
        self.min_objects_spin.setValue(draft.min_objects)
        self.min_conf_spin.setValue(round(draft.min_confidence * 100))

        meta = (
            self._repo.product_profile_metadata(draft.code)
            if (not is_new and hasattr(self._repo, "product_profile_metadata"))
            else {"approved": False, "form": "fresh_whole", "source_edition": "AgroScan Workstation v1.2", "rule_count": 0}
        )
        self._profile_approved = bool(meta.get("approved", False))
        self.form_field.setText(str(meta.get("form") or "fresh_whole"))
        self.source_edition_field.setText(str(meta.get("source_edition") or "AgroScan Workstation v1.2"))

        self.criteria_table.setRowCount(0)
        for criterion in draft.criteria:
            self._add_criterion_row(criterion)

        orders = [] if is_new else self._repo.orders_for_product(draft.code)
        self.usage_label.setVisible(bool(orders))
        if orders:
            codes_str = ", ".join(o.order_code for o in orders)
            self.usage_label.setText(f"Used by {len(orders)} orders ({codes_str})")
            self.usage_label.setToolTip(
                f"Used by {len(orders)} order(s): {codes_str}. Saved changes apply to inspections started afterwards."
            )
        self.btn_delete.setEnabled(not is_new)
        self.error_label.setVisible(False)
        self.status_label.setText("")
        self._loading = False
        self._baseline = self.form_product()
        self._on_form_changed()
        if is_new:
            QTimer.singleShot(0, self.code_field.setFocus)

    def _defect_options(self) -> list[str]:
        return parse_class_list(self.classes_field.text())[1:]

    def _add_criterion_row(self, criterion: Optional[DefectCriterion] = None) -> None:
        options = self._defect_options()
        if criterion is None:
            used = {self.criteria_table.cellWidget(r, self._COL_CLASS).currentText()
                    for r in range(self.criteria_table.rowCount())}
            free = [o for o in options if o not in used]
            if not free:
                self._show_errors(["Every defect class already has a criterion. "
                                   "Add a defect class to Detect Classes first."])
                return
            criterion = DefectCriterion(free[0], 0.10)

        row = self.criteria_table.rowCount()
        self.criteria_table.insertRow(row)

        combo = QComboBox()
        combo.setObjectName("FormCombo")
        self._set_combo_options(combo, options, criterion.defect_class)
        combo.currentTextChanged.connect(self._on_form_changed)

        spin = QDoubleSpinBox()
        spin.setObjectName("FormSpin")
        spin.setRange(0.0, 100.0)
        spin.setDecimals(1)
        spin.setSingleStep(0.5)
        spin.setSuffix("  %")
        spin.setValue(criterion.max_ratio * 100)
        spin.valueChanged.connect(self._on_form_changed)

        check = QCheckBox("Fail immediately")
        check.setChecked(criterion.is_critical)
        check.toggled.connect(lambda checked, s=spin: s.setEnabled(not checked))
        check.toggled.connect(self._on_form_changed)
        spin.setEnabled(not criterion.is_critical)
        holder = QWidget()
        holder_layout = QHBoxLayout(holder)
        holder_layout.setContentsMargins(8, 0, 0, 0)
        holder_layout.addWidget(check)

        self.criteria_table.setCellWidget(row, self._COL_CLASS, combo)
        self.criteria_table.setCellWidget(row, self._COL_RATIO, spin)
        self.criteria_table.setCellWidget(row, self._COL_CRITICAL, holder)
        self._on_form_changed()

    def _row_checkbox(self, row: int) -> QCheckBox:
        return self.criteria_table.cellWidget(row, self._COL_CRITICAL).findChild(QCheckBox)

    @staticmethod
    def _set_combo_options(combo: QComboBox, options: list[str], current: str) -> None:
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(options)
        if current and current not in options:
            combo.addItem(current)               # Keep invalid value visible; validation flags it
        combo.setCurrentText(current)
        combo.blockSignals(False)

    def _on_remove_criterion(self) -> None:
        row = self.criteria_table.currentRow()
        if row < 0 and self.criteria_table.rowCount():
            row = self.criteria_table.rowCount() - 1
        if row >= 0:
            self.criteria_table.removeRow(row)
            self._on_form_changed()

    def _on_classes_changed(self) -> None:
        options = self._defect_options()
        for row in range(self.criteria_table.rowCount()):
            combo: QComboBox = self.criteria_table.cellWidget(row, self._COL_CLASS)
            self._set_combo_options(combo, options, combo.currentText())
        self._on_form_changed()

    def _on_form_changed(self) -> None:
        if self._loading:
            return
        product = self.form_product()
        self.preview_label.setText("\n".join(f"•  {line}" for line in describe_rules(product)))
        seen_classes: list[str] = []
        duplicates: list[str] = []
        for criterion in product.criteria:
            if criterion.defect_class in seen_classes and criterion.defect_class not in duplicates:
                duplicates.append(criterion.defect_class)
            seen_classes.append(criterion.defect_class)
        self.conflict_label.setVisible(bool(duplicates))
        if duplicates:
            self.conflict_label.setText(
                f"▲  Duplicate criterion row(s) for {', '.join(repr(d) for d in duplicates)}. "
                "Each defect class must have at most one threshold."
            )
        dirty = self.is_dirty
        self.btn_save.setEnabled(dirty or self._original is None)
        self.btn_revert.setEnabled(dirty)
        approved = getattr(self, "_profile_approved", False)
        if approved and not dirty and self._original is not None:
            self.btn_approve.setText("Approved ✓")
            self.btn_approve.setEnabled(False)
            self.btn_approve.setToolTip("Profile is approved and ready for Data Import.")
        else:
            self.btn_approve.setText("Approve for Import")
            self.btn_approve.setEnabled(self._original is not None and not dirty and bool(product.criteria))
            self.btn_approve.setToolTip(
                "Approve this saved product profile (with form, source edition, and quality rules) "
                "so orders for this product can be imported."
            )
        if dirty:
            self.status_label.setText("●  Unsaved changes")
        elif self.status_label.text().startswith("●"):
            self.status_label.setText("")

    def _existing_codes(self) -> list[str]:
        original = self._original.code if self._original else None
        return [p.code for p in self._repo.products if p.code != original]

    def _show_errors(self, errors: list[str]) -> None:
        self.error_label.setText("\n".join(f"⚠   {e}" for e in errors))
        self.error_label.setVisible(bool(errors))

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _on_new(self) -> None:
        if not self._confirm_discard():
            return
        self.product_table.blockSignals(True)
        self.product_table.clearSelection()
        self.product_table.blockSignals(False)
        self._load_product(None)

    def _on_revert(self) -> None:
        self._load_product(self._original)

    def _on_save(self) -> None:
        product = self.form_product()
        errors = validate_product(product, self._existing_codes())
        if errors:
            self._show_errors(errors)
            return
        original_code = self._original.code if self._original else None
        try:
            saved = self._repo.save_product(
                product,
                original_code,
                product_form=self.form_field.text().strip() or "fresh_whole",
                source_edition=self.source_edition_field.text().strip() or "AgroScan Workstation v1.2",
            )
        except ValueError as exc:
            self._show_errors(str(exc).splitlines())
            return
        self._show_errors([])
        self._original = saved
        self._baseline = None
        self.refresh(select_code=saved.code)
        self._load_product(saved)
        self.status_label.setText(f"✔  {saved.name} saved.")
        self.catalog_changed.emit()

    def _on_approve_profile(self) -> None:
        if self._original is None:
            return
        if self.is_dirty:
            self._show_errors(["Save changes before approving the product profile."])
            return
        if not hasattr(self._repo, "approve_product_profile"):
            return
        try:
            self._repo.approve_product_profile(
                self._original.code,
                product_form=self.form_field.text().strip() or "fresh_whole",
                source_edition=self.source_edition_field.text().strip() or "AgroScan Workstation v1.2",
            )
        except ValueError as exc:
            self._show_errors(str(exc).splitlines())
            return
        self._show_errors([])
        self._load_product(self._original)
        self.status_label.setText(f"✔  {self._original.name} profile approved for Order Import.")
        self.catalog_changed.emit()

    def _on_delete(self) -> None:
        if self._original is None:
            return
        product = self._original
        answer = QMessageBox.question(
            self, "Delete Product",
            f"Delete {product.name} ({product.code}) and its defect criteria?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self._repo.delete_product(product.code)
        except ValueError as exc:
            self._show_errors([str(exc)])
            return
        self._original, self._baseline = None, None
        self.refresh()
        self.status_label.setText(f"✔  {product.name} deleted.")
        self.catalog_changed.emit()

    def showEvent(self, event) -> None:  # noqa: N802 — Qt override
        super().showEvent(event)
        if not self.is_dirty:
            self.refresh()

