"""In-memory data store for the UI-shell phase.

Holds the mock catalog, orders, users and inspection history so every page
can render realistic data and the full workflow (intake → live inspection →
review → reports) works end to end without a database. All data is lost when
the application closes. Replace with the PostgreSQL data-access layer later.
"""

import copy
import json
import random
from collections import defaultdict
from dataclasses import fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Union

from agroscan.models.inspection_models import (
    AiRecommendation,
    AttributedNote,
    AuditEvent,
    BoxCode,
    BoxZone,
    DatabaseReportSnapshot,
    DefectCriterion,
    EvidenceImage,
    ExportAuditEntry,
    InspectionRecord,
    InspectionSession,
    LotDecisionRecord,
    Order,
    OrderSummary,
    Product,
    ReviewerDecision,
    ReviewRecord,
    SessionStatus,
)
from agroscan.models.user_models import Role, User
from agroscan.services import mock_ai, rule_engine
from agroscan.services.catalog_validation import validate_product
from agroscan.services.order_import import (
    ImportFileError,
    ImportIssue,
    check_headers,
    parse_order_file,
    validate_rows,
)
from agroscan.services.mock_auth import MockAuthService
from agroscan.services.signing_service import (
    SignatureVerificationResult,
    compute_sha256_bytes,
    sign_manifest_rsa_pss,
    verify_signed_decision,
)


def requires_review_reason(record: InspectionRecord, decision: ReviewerDecision) -> bool:
    """Return True when the reviewer overrides AI recommendation or requests re-inspection."""
    if decision is ReviewerDecision.RE_INSPECT:
        return True
    rec = record.assessment.recommendation
    if rec is AiRecommendation.PASS and decision is not ReviewerDecision.PASS:
        return True
    if rec is AiRecommendation.FAIL and decision is not ReviewerDecision.FAIL:
        return True
    if rec is AiRecommendation.NEEDS_REVIEW:
        return True
    return False


def _default_products() -> list[Product]:
    classes = ["fresh", "bruised", "rotten"]
    return [
        Product(
            "BANANA", "Banana", "Fruit", "banana_defect.onnx", classes,
            [DefectCriterion("bruised", 0.10), DefectCriterion("rotten", 0.0, is_critical=True)],
        ),
        Product(
            "APPLE", "Apple", "Fruit", "apple_defect.onnx", classes,
            [DefectCriterion("bruised", 0.08), DefectCriterion("rotten", 0.0, is_critical=True)],
        ),
        Product(
            "MANGO", "Mango", "Fruit", "mango_defect.onnx", classes,
            [DefectCriterion("bruised", 0.12), DefectCriterion("rotten", 0.0, is_critical=True)],
        ),
    ]


class MockRepository:
    """Kho dữ liệu trong RAM, mô phỏng tầng truy cập dữ liệu."""

    def __init__(self, seed: int = 42) -> None:
        self._rng = random.Random(seed)
        self._session_counter = 0

        self.products: list[Product] = _default_products()
        self.users: list[User] = MockAuthService.default_users() + [
            User("inspector2", "Night Shift Inspector", Role.INSPECTOR, is_active=False),
        ]
        self.orders: dict[str, Order] = {}
        self.records: list[InspectionRecord] = []
        self.export_history: list[tuple[datetime, str, str, str]] = []
        self.export_audit_entries: list[ExportAuditEntry] = []
        self.export_error_entries: list[ExportAuditEntry] = []
        self._authoritative_attempts: dict[str, dict[str, object]] = {}
        self._certificate_bindings: dict[str, list[dict[str, object]]] = defaultdict(list)
        self._lot_decisions: list[LotDecisionRecord] = []
        self._decision_counter = 0

        self._seed_orders()
        self._seed_history()

    # ------------------------------------------------------------------
    # Catalog & orders
    # ------------------------------------------------------------------

    def find_product(self, code: str) -> Optional[Product]:
        return next((p for p in self.products if p.code == code), None)

    def categories(self) -> list[str]:
        """Danh mục hàng hóa (Goods Category) đang dùng, sắp xếp A–Z."""
        return sorted({p.category for p in self.products if p.category})

    def orders_for_product(self, code: str) -> list[Order]:
        return [o for o in self.orders.values() if o.product.code == code]

    def save_product(
        self,
        product: Product,
        original_code: Optional[str] = None,
        *,
        product_form: str = "fresh_whole",
        source_edition: str = "AgroScan Workstation v1.2",
        approve: bool = False,
    ) -> Product:
        """Thêm mới (``original_code=None``) hoặc cập nhật sản phẩm theo mã gốc.

        Cập nhật tại chỗ để các đơn hàng đang tham chiếu dùng ngay tiêu chí mới
        cho phiên kiểm tra kế tiếp. Mã sản phẩm không đổi được sau khi tạo.

        Raises:
            ValueError: Cấu hình không hợp lệ (thông điệp gồm mọi lỗi, mỗi lỗi một dòng).
        """
        if original_code is not None and product.code != original_code:
            raise ValueError("Product code cannot be changed after creation.")
        others = [p.code for p in self.products if p.code != original_code]
        errors = validate_product(product, others)
        if errors:
            raise ValueError("\n".join(errors))

        stored = copy.deepcopy(product)
        meta_store = getattr(self, "_product_profile_meta", None)
        if meta_store is None:
            meta_store = {}
            self._product_profile_meta = meta_store
        meta_store[stored.code.upper()] = {
            "approved": True if approve else meta_store.get(stored.code.upper(), {}).get("approved", True),
            "form": (product_form or "").strip() or "fresh_whole",
            "source_edition": (source_edition or "").strip() or "AgroScan Workstation v1.2",
            "rule_count": len(stored.criteria),
        }
        if original_code is None:
            self.products.append(stored)
            return stored
        target = self.find_product(original_code)
        if target is None:
            raise ValueError(f"Product {original_code} was not found.")
        for f in fields(Product):
            setattr(target, f.name, getattr(stored, f.name))
        return target

    def product_profile_metadata(self, code: str) -> dict:
        """Return profile metadata for ``code`` in Demo mode."""
        product = self.find_product(code)
        meta_store = getattr(self, "_product_profile_meta", {})
        existing = meta_store.get(code.upper())
        if existing is not None:
            return dict(existing)
        return {
            "approved": product is not None,
            "form": "fresh_whole",
            "source_edition": "AgroScan Workstation v1.2",
            "rule_count": len(product.criteria) if product else 0,
        }

    def approve_product_profile(
        self,
        code: str,
        *,
        product_form: str = "",
        source_edition: str = "",
    ) -> None:
        """Mark a product profile approved in Demo mode."""
        product = self.find_product(code)
        if product is None:
            raise ValueError(f"Product {code} was not found.")
        if not product.criteria:
            raise ValueError("Approval requires at least one quality rule.")
        meta_store = getattr(self, "_product_profile_meta", None)
        if meta_store is None:
            meta_store = {}
            self._product_profile_meta = meta_store
        cur_meta = meta_store.get(code.upper(), {})
        meta_store[code.upper()] = {
            "approved": True,
            "form": (product_form or cur_meta.get("form") or "").strip() or "fresh_whole",
            "source_edition": (
                source_edition or cur_meta.get("source_edition") or ""
            ).strip() or "AgroScan Workstation v1.2",
            "rule_count": len(product.criteria),
        }

    def delete_product(self, code: str) -> None:
        """Xóa sản phẩm chưa có đơn hàng nào tham chiếu.

        Raises:
            ValueError: Không tìm thấy, hoặc còn đơn hàng dùng sản phẩm này.
        """
        product = self.find_product(code)
        if product is None:
            raise ValueError(f"Product {code} was not found.")
        orders = self.orders_for_product(code)
        if orders:
            raise ValueError(
                f"{product.name} is used by {len(orders)} order(s) "
                f"({', '.join(o.order_code for o in orders)}) and cannot be deleted."
            )
        self.products.remove(product)

    def save_order(self, order: Order) -> Order:
        """Insert or update an Order in the repository (T3.4)."""
        code = order.order_code.strip().upper()
        if not code:
            raise ValueError("Order code cannot be empty.")
        if order.total_boxes < 1:
            raise ValueError("Total boxes must be >= 1.")
        if order.expected_quantity < 1:
            raise ValueError("Expected quantity must be >= 1.")
        stored = Order(
            order_code=code,
            product=order.product,
            supplier=order.supplier.strip() or "Unknown Supplier",
            total_boxes=int(order.total_boxes),
            expected_quantity=int(order.expected_quantity),
            created_at=order.created_at,
        )
        self.orders[code] = stored
        return stored

    def list_orders(self) -> list[Order]:
        """Return every order/lot in the in-memory store."""
        return list(self.orders.values())

    def get_order(self, order_code: str, *, lot_code: Optional[str] = None) -> list[Order]:
        """Return orders/lots matching ``order_code`` (or ``ORDER:BATCH``)."""
        code = (order_code or "").strip().upper()
        if not code:
            return []
        target_lot = (lot_code or "").strip().upper() or None
        if target_lot is None and ":" in code:
            code, target_lot = code.split(":", 1)
        matches = []
        for key, order in self.orders.items():
            base = key.split(":", 1)[0].upper()
            if base != code:
                continue
            if target_lot is not None and (order.lot_code or "").upper() != target_lot:
                continue
            matches.append(order)
        return matches

    def import_order_file(self, file_path: Union[Path, str]) -> tuple[int, list[ImportIssue]]:
        """Parse, validate and atomically import a CSV or Excel order file."""
        try:
            parsed = parse_order_file(file_path)
        except ImportFileError as exc:
            return 0, [ImportIssue(None, None, "", str(exc))]
        header_issues = check_headers(parsed.headers)
        if header_issues:
            return 0, header_issues
        return self.import_orders(parsed.rows)

    def import_orders(self, rows) -> tuple[int, list[ImportIssue]]:
        """Validate all rows and import atomically into the in-memory store."""
        products = {p.code: p.category for p in self.products}
        existing = {k.split(":", 1)[0].upper() for k in self.orders}
        lots, issues = validate_rows(rows, products, existing)
        if issues:
            return 0, issues
        counts = defaultdict(int)
        for lot in lots:
            counts[lot.order_code] += 1
        for lot in lots:
            key = lot.order_code if counts[lot.order_code] == 1 else f"{lot.order_code}:{lot.batch}"
            product = self.find_product(lot.product_code)
            assert product is not None
            self.orders[key] = Order(
                order_code=key,
                product=product,
                supplier=lot.supplier,
                total_boxes=lot.lot_size,
                expected_quantity=lot.expected_quantity,
                lot_code=lot.batch,
            )
        return len(lots), []

    def save_user(
        self,
        username: str,
        display_name: str,
        role: Role,
        is_active: bool = True,
        password: Optional[str] = None,
    ) -> User:
        """Create or update a user account in the repository (T3.5)."""
        name = username.strip().lower()
        if not name:
            raise ValueError("Username cannot be empty.")
        if not display_name.strip():
            raise ValueError("Display name cannot be empty.")
        existing = next((u for u in self.users if u.username == name), None)
        if existing is None:
            new_user = User(name, display_name.strip(), role, is_active=is_active)
            self.users.append(new_user)
            return copy.deepcopy(new_user)
        existing.display_name = display_name.strip()
        existing.role = role
        existing.is_active = is_active
        return copy.deepcopy(existing)

    def delete_user(self, username: str, *, actor: str = "") -> None:
        """Delete an account that has no inspection history (demo mode)."""
        name = username.strip().lower()
        if name == actor.strip().lower():
            raise ValueError("You cannot delete your own administrator account.")
        existing = next((u for u in self.users if u.username == name), None)
        if existing is None:
            raise ValueError(f"Account {name} was not found.")
        if any(
            r.session.inspector == name or (r.review is not None and r.review.reviewer == name)
            for r in self.records
        ):
            raise ValueError(
                f"Account {name} has inspection or audit history and cannot be deleted. "
                "Disable it instead."
            )
        self.users.remove(existing)

    def record_export(
        self,
        fmt: str,
        file_path: str,
        filter_summary: str = "All",
        *,
        exporter: str = "system",
        version: str = "v1.2",
        file_sha256: str = "",
        lot_code: str = "",
    ) -> ExportAuditEntry:
        """Record a successful export with provenance metadata and file SHA-256 (3.5.5.4/3.5.5.5)."""
        now = datetime.now()
        self.export_history.insert(0, (now, fmt, file_path, filter_summary))
        entry = ExportAuditEntry(
            exported_at=now,
            fmt=fmt,
            file_path=file_path,
            filter_summary=filter_summary,
            exporter=exporter or "system",
            version=version or "v1.2",
            file_sha256=file_sha256,
            lot_code=lot_code,
            status="success",
            error="",
        )
        self.export_audit_entries.insert(0, entry)
        return entry

    def record_export_error(
        self,
        fmt: str,
        filter_summary: str,
        error_message: str,
        *,
        exporter: str = "system",
        version: str = "v1.2",
        lot_code: str = "",
    ) -> ExportAuditEntry:
        """Record a failed export separately so failed attempts never appear as issued files."""
        entry = ExportAuditEntry(
            exported_at=datetime.now(),
            fmt=fmt,
            file_path="",
            filter_summary=filter_summary,
            exporter=exporter or "system",
            version=version or "v1.2",
            file_sha256="",
            lot_code=lot_code,
            status="failed",
            error=str(error_message),
        )
        self.export_error_entries.insert(0, entry)
        return entry

    def resolve_box(self, text: str) -> tuple[BoxCode, Order]:
        """Xác thực mã hộp quét được với danh sách đơn hàng.

        Raises:
            ValueError: Sai định dạng, không có đơn, hoặc tổng số hộp không khớp.
        """
        box_code = BoxCode.parse(text)
        order = self.orders.get(box_code.order_code)
        if order is None:
            needle = box_code.order_code.upper()
            order = next(
                (o for k, o in self.orders.items() if k.upper() == needle or o.order_code.upper() == needle),
                None,
            )
            if order is not None and order.order_code != box_code.order_code:
                box_code = BoxCode(order.order_code, box_code.box_number, box_code.total_boxes)
        if order is None:
            raise ValueError(f"Order {box_code.order_code} was not found.")
        if order.total_boxes != box_code.total_boxes:
            raise ValueError(
                f"Box code says {box_code.total_boxes} boxes but order "
                f"{order.order_code} has {order.total_boxes}."
            )
        return box_code, order

    # ------------------------------------------------------------------
    # Sessions & records
    # ------------------------------------------------------------------

    def create_session(
        self, box_code: BoxCode, order: Order, inspector: str, station: str
    ) -> InspectionSession:
        self._session_counter += 1
        session_id = f"INS-{datetime.now():%Y%m%d}-{self._session_counter:04d}"
        return InspectionSession(session_id, box_code, order, inspector, station)

    def records_for_box(self, box_code: BoxCode) -> list[InspectionRecord]:
        return sorted(
            (r for r in self.records if r.session.box_code == box_code),
            key=lambda r: r.session.started_at,
        )

    def box_versions(self, box_code: BoxCode) -> list[InspectionRecord]:
        """Return chronological versioned inspection records (v1, v2, ...) for ``box_code``."""
        versions = self.records_for_box(box_code)
        for idx, rec in enumerate(versions, start=1):
            rec.version = idx
            rec.previous_session_id = versions[idx - 2].session_id if idx > 1 else None
        return versions

    def _ensure_record_metadata(self, record: InspectionRecord) -> None:
        session = record.session
        account = next((u for u in self.users if u.username == session.inspector), None)
        actor_role = account.role.value if account is not None else "Inspector"
        if not record.audit_trail:
            record.audit_trail.append(
                AuditEvent(
                    action="Session Created",
                    actor=session.inspector,
                    role=actor_role,
                    timestamp=session.started_at,
                    details=f"Box {session.box_code.text} at {session.station}",
                )
            )
            if record.evidence:
                zones = ", ".join(sorted({ev.zone.value for ev in record.evidence if ev.zone is not None}))
                record.audit_trail.append(
                    AuditEvent(
                        action="Evidence Captured",
                        actor=session.inspector,
                        role=actor_role,
                        timestamp=record.evidence[-1].captured_at,
                        details=f"{len(record.evidence)} image(s) [{zones}] · coverage {record.coverage.percentage:.0f}%",
                    )
                )
            if record.deep_analysis is not None:
                record.audit_trail.append(
                    AuditEvent(
                        action="Deep Analysis (Qwen-VL)",
                        actor=session.inspector,
                        role=actor_role,
                        timestamp=record.deep_analysis.analyzed_at,
                        details=f"Model {record.deep_analysis.model} ({record.deep_analysis.status.value})",
                    )
                )
            record.audit_trail.append(
                AuditEvent(
                    action="Submitted for Review",
                    actor=session.inspector,
                    role=actor_role,
                    timestamp=record.evidence[-1].captured_at if record.evidence else session.started_at,
                    details=f"AI recommendation: {record.assessment.recommendation.value}",
                )
            )
        if session.notes.strip() and not any(
            n.text == session.notes.strip() and n.author == session.inspector
            for n in record.attributed_notes
        ):
            record.attributed_notes.append(
                AttributedNote(
                    author=session.inspector,
                    role=actor_role,
                    text=session.notes.strip(),
                    created_at=session.started_at,
                    note_id=f"note-{session.session_id}-init",
                )
            )

    def submit_for_review(self, record: InspectionRecord, *, coverage_confirmed: bool = False) -> None:
        if not coverage_confirmed or not record.evidence:
            raise ValueError("Confirm whole-box coverage before submitting evidence.")
        existing = next((r for r in self.records if r.session_id == record.session_id), None)
        if existing:
            if existing.review:
                raise ValueError("A reviewed attempt is frozen.")
            return
        record.whole_box_confirmed = True
        record.session.status = SessionStatus.PENDING_REVIEW
        prior = self.records_for_box(record.session.box_code)
        if record not in prior:
            record.version = len(prior) + 1
            record.previous_session_id = prior[-1].session_id if prior else None
            self._ensure_record_metadata(record)
            self.records.append(record)
        else:
            self._ensure_record_metadata(record)

    def apply_review(self, record: InspectionRecord, review: ReviewRecord) -> None:
        account = next((u for u in self.users if u.username == review.reviewer), None)
        if not account or not account.is_active or account.role is not Role.REVIEWER:
            raise ValueError("An active Reviewer is required.")
        if record.review or record.status is not SessionStatus.PENDING_REVIEW:
            raise ValueError("This inspection is no longer pending.")
        if any(r.session.inspector == review.reviewer for r in self.records_for_box(record.session.box_code)):
            raise ValueError("An independent Reviewer is required.")
        if requires_review_reason(record, review.decision) and not review.notes.strip():
            raise ValueError(
                "A non-empty reason is required when overriding the AI recommendation or requesting re-inspection."
            )
        record.review = review
        record.session.status = SessionStatus.COMPLETED
        record.audit_trail.append(
            AuditEvent(
                action=f"Reviewer Decision: {review.decision.value}",
                actor=review.reviewer,
                role="Reviewer",
                timestamp=review.reviewed_at,
                details=review.notes or f"Marked as {review.decision.value}",
            )
        )
        if review.notes.strip():
            record.attributed_notes.append(
                AttributedNote(
                    author=review.reviewer,
                    role="Reviewer",
                    text=review.notes.strip(),
                    created_at=review.reviewed_at,
                    note_id=f"note-{record.session_id}-rev-{len(record.attributed_notes) + 1}",
                )
            )
        if review.decision in (ReviewerDecision.PASS, ReviewerDecision.FAIL):
            self._authoritative_attempts[record.session.box_code.text] = {
                "session_id": record.session_id,
                "reviewer": review.reviewer,
                "reason": review.notes.strip() or "Latest complete independently reviewed attempt",
                "selected_at": review.reviewed_at,
            }

    # ------------------------------------------------------------------
    # Authoritative attempt selection & RSA-PSS lot signing (3.4.5.8)
    # ------------------------------------------------------------------

    def select_authoritative_attempt(
        self,
        box_code: BoxCode | str,
        session_id: str,
        reviewer_login: str,
        reason: str,
    ) -> dict[str, object]:
        """Choose the authoritative reviewed attempt for a box with a mandatory reason."""
        clean_reason = (reason or "").strip()
        if not clean_reason:
            raise ValueError("A non-empty reason is required when selecting an authoritative attempt.")
        account = next((u for u in self.users if u.username == reviewer_login), None)
        if not account or not account.is_active or account.role is not Role.REVIEWER:
            raise ValueError("An active Reviewer is required to select an authoritative attempt.")

        key = box_code.text if isinstance(box_code, BoxCode) else str(box_code).strip().upper()
        target = next(
            (r for r in self.records if r.session_id == session_id and r.session.box_code.text == key),
            None,
        )
        if target is None:
            raise ValueError(f"Attempt {session_id} was not found for box {key}.")
        if target.review is None or target.review.decision not in (ReviewerDecision.PASS, ReviewerDecision.FAIL):
            raise ValueError("Authoritative selection requires a reviewed Pass/Fail attempt.")
        if any(r.session.inspector == reviewer_login for r in self.records_for_box(target.session.box_code)):
            raise ValueError("An independent Reviewer is required; the inspector cannot self-approve.")

        choice = {
            "session_id": target.session_id,
            "reviewer": reviewer_login,
            "reason": clean_reason,
            "selected_at": datetime.now(),
        }
        self._authoritative_attempts[key] = choice
        target.audit_trail.append(
            AuditEvent(
                action="attempt_selected",
                actor=reviewer_login,
                role="Reviewer",
                timestamp=choice["selected_at"],
                details=f"Selected {target.session_id} as authoritative attempt: {clean_reason}",
            )
        )
        return dict(choice)

    def get_authoritative_attempt(self, box_code: BoxCode | str) -> Optional[dict[str, object]]:
        key = box_code.text if isinstance(box_code, BoxCode) else str(box_code).strip().upper()
        entry = self._authoritative_attempts.get(key)
        return dict(entry) if entry is not None else None

    def enroll_reviewer_certificate(
        self,
        admin_login: str,
        reviewer_login: str,
        certificate_der: bytes,
        valid_from: datetime,
        valid_until: datetime,
        *,
        status: str = "active",
    ) -> str:
        """Bind a Reviewer's individual X.509 test certificate fingerprint."""
        admin = next((u for u in self.users if u.username == admin_login), None)
        if not admin or not admin.is_active or admin.role is not Role.ADMIN:
            raise ValueError("Certificate binding requires an active Admin.")
        reviewer = next((u for u in self.users if u.username == reviewer_login), None)
        if not reviewer or not reviewer.is_active or reviewer.role is not Role.REVIEWER:
            raise ValueError("Certificate binding requires an active Reviewer.")
        if status not in ("active", "revoked"):
            raise ValueError("Certificate status must be 'active' or 'revoked'.")
        fingerprint = compute_sha256_bytes(certificate_der)
        self._certificate_bindings[reviewer_login].append(
            {
                "fingerprint": fingerprint,
                "status": status,
                "valid_from": valid_from if valid_from.tzinfo else valid_from.replace(tzinfo=timezone.utc),
                "valid_until": valid_until if valid_until.tzinfo else valid_until.replace(tzinfo=timezone.utc),
                "enrolled_by": admin_login,
                "occurred_at": datetime.now(timezone.utc),
            }
        )
        return fingerprint

    def _active_certificate_binding(self, reviewer_login: str, fingerprint: str) -> Optional[dict[str, object]]:
        matches = [
            b for b in self._certificate_bindings.get(reviewer_login, [])
            if b["fingerprint"] == fingerprint
        ]
        return matches[-1] if matches else None

    def sign_lot_decision(
        self,
        order_code: str,
        reviewer_login: str,
        outcome: str,
        reason: str,
        private_key_pem: bytes,
        certificate_der: bytes,
        *,
        lot_code: Optional[str] = None,
        tamper_signature: bool = False,
    ) -> LotDecisionRecord:
        """Build canonical lot manifest, sign with RSA-PSS/SHA-256, verify, and store."""
        clean_outcome = (outcome or "").strip().lower()
        if clean_outcome not in ("approve", "reject"):
            raise ValueError("Lot decision outcome must be 'approve' or 'reject'.")
        clean_reason = (reason or "").strip()
        if not clean_reason:
            raise ValueError("A non-empty reason is required to sign a final lot decision.")

        signer = next((u for u in self.users if u.username == reviewer_login), None)
        if not signer or not signer.is_active or signer.role is not Role.REVIEWER:
            raise ValueError("Finalization requires an active Reviewer.")

        order = self.orders.get(order_code) or next(
            (o for o in self.orders.values() if o.order_code.upper() == order_code.strip().upper()),
            None,
        )
        if order is None:
            raise ValueError(f"Order / lot {order_code} was not found.")
        effective_lot = lot_code or order.lot_code or "LOT-01"

        slots_payload: list[dict[str, object]] = []
        box_ids: list[str] = []
        defects = 0
        demo_provenance = False
        signed_attempts: list[str] = []

        for box_no in range(1, order.total_boxes + 1):
            bc = BoxCode(order.order_code, box_no, order.total_boxes)
            box_versions = self.records_for_box(bc)
            choice = self._authoritative_attempts.get(bc.text)
            chosen_rec: Optional[InspectionRecord] = None
            if choice is not None:
                chosen_rec = next((r for r in box_versions if r.session_id == choice["session_id"]), None)
            if chosen_rec is None:
                reviewed = [
                    r for r in box_versions
                    if r.review is not None and r.review.decision in (ReviewerDecision.PASS, ReviewerDecision.FAIL)
                ]
                if reviewed:
                    chosen_rec = reviewed[-1]
                    choice = {
                        "session_id": chosen_rec.session_id,
                        "reviewer": chosen_rec.review.reviewer,
                        "reason": chosen_rec.review.notes.strip() or "Latest reviewed attempt",
                    }
            if chosen_rec is None or chosen_rec.review is None:
                raise ValueError(
                    f"Active sample is incomplete: box {bc.text} does not have a reviewed attempt."
                )
            if chosen_rec.session.inspector == reviewer_login:
                raise ValueError(
                    f"Self-approval is prohibited: reviewer '{reviewer_login}' inspected box {bc.text}."
                )
            box_res = "conforming" if chosen_rec.review.decision == ReviewerDecision.PASS else "nonconforming"
            if box_res == "nonconforming":
                defects += 1
            if any(ev.demo_image for ev in chosen_rec.evidence) or chosen_rec.detection.is_simulated:
                demo_provenance = True
            originals = [
                {
                    "image_id": idx,
                    "object_key": ev.relative_path or f"demo/{chosen_rec.session_id}/img_{idx}.png",
                    "sha256": ev.sha256 or "",
                }
                for idx, ev in enumerate(chosen_rec.evidence, start=1)
            ]
            slots_payload.append(
                {
                    "slot": box_no,
                    "selection_id": box_no,
                    "box_id": bc.text,
                    "attempt_id": chosen_rec.session_id,
                    "originals": originals,
                    "machine": {
                        "outcome": chosen_rec.assessment.recommendation.value.lower(),
                        "reasons": list(chosen_rec.assessment.reasons),
                    },
                    "reviewed": box_res,
                    "review_note": chosen_rec.review.notes,
                    "choice_reviewer": choice["reviewer"],
                    "choice_reason": choice["reason"],
                }
            )
            box_ids.append(bc.text)
            signed_attempts.append(chosen_rec.session_id)

        ac, re_limit = 0, 1
        recommendation = "reject" if defects >= re_limit else "approve"
        if clean_outcome != recommendation and not clean_reason:
            raise ValueError("An override reason is required when disagreeing with the sampling recommendation.")

        prev_versions = [
            d.version for d in self._lot_decisions
            if d.order_code == order.order_code and d.lot_code == effective_lot
        ]
        next_version = (max(prev_versions) + 1) if prev_versions else 1
        rules_payload = [
            {
                "code": c.defect_class,
                "type": "exclusion" if c.is_critical else "ratio",
                "operator": None if c.is_critical else c.operator,
                "limit_ratio": None if c.is_critical else c.max_ratio,
                "source_clause": "Configured profile v1",
            }
            for c in order.product.criteria
        ]
        manifest_dict: dict[str, object] = {
            "schema_version": 1,
            "lot_id": order.lot_id or 0,
            "order_code": order.order_code,
            "lot_code": effective_lot,
            "decision_version": next_version,
            "plan_version": 1,
            "sample_n": order.total_boxes,
            "criteria": {
                "profile_id": 1,
                "version": 1,
                "reference": f"Profile / {order.product.code}",
                "applicability": {"scope": "demo" if demo_provenance else "operational", "form": order.product.category},
                "rules": rules_payload,
            },
            "slots": slots_payload,
            "d": defects,
            "Ac": ac,
            "Re": re_limit,
            "recommendation": recommendation,
            "outcome": clean_outcome,
            "reason": clean_reason,
            "override_reason": clean_reason if clean_outcome != recommendation else None,
            "signer_id": reviewer_login,
        }
        manifest_bytes = json.dumps(manifest_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
        cert_fp = compute_sha256_bytes(certificate_der)
        binding = self._active_certificate_binding(reviewer_login, cert_fp)
        now_utc = datetime.now(timezone.utc)
        if binding is None or binding["status"] != "active":
            raise ValueError(
                "Signed decision requires an active enrolled certificate bound to this Reviewer."
            )
        if not (binding["valid_from"] <= now_utc <= binding["valid_until"]):
            raise ValueError("Enrolled reviewer certificate is expired or outside its validity window.")

        signature = sign_manifest_rsa_pss(manifest_bytes, private_key_pem)
        if tamper_signature:
            signature = bytes([signature[0] ^ 0xFF]) + signature[1:]

        ver = verify_signed_decision(
            manifest_bytes,
            signature,
            certificate_der,
            expected_fingerprint=cert_fp,
            check_time=now_utc,
        )
        if not ver.valid:
            raise ValueError(f"Signature verification failed: {ver.error}")

        self._decision_counter += 1
        decision = LotDecisionRecord(
            decision_id=self._decision_counter,
            order_code=order.order_code,
            lot_code=effective_lot,
            version=next_version,
            signer=reviewer_login,
            outcome=clean_outcome,
            recommendation=recommendation,
            reason=clean_reason,
            override_reason=clean_reason if clean_outcome != recommendation else "",
            lot_id=order.lot_id,
            product_code=order.product.code,
            product_name=order.product.name,
            supplier=order.supplier,
            declared_boxes=order.total_boxes,
            plan_version=1,
            sample_n=order.total_boxes,
            defective_d=defects,
            ac=ac,
            re=re_limit,
            box_ids=box_ids,
            manifest_bytes=manifest_bytes,
            manifest_sha256=ver.manifest_sha256,
            signature=signature,
            signature_sha256=ver.signature_sha256,
            certificate_der=certificate_der,
            certificate_fingerprint=cert_fp,
            signed_at=datetime.now(),
            verified=True,
            verification_detail="Verified (RSA-PSS/SHA-256)",
            is_test_certificate=ver.is_test_certificate,
            demo_provenance=demo_provenance,
            manifest_dict=manifest_dict,
        )
        self._lot_decisions.insert(0, decision)
        order.lot_outcome = clean_outcome
        order.decision_version = next_version
        order.sampling_recommendation = recommendation
        order.override_reason = decision.override_reason or None
        order.signed_attempts = tuple(signed_attempts)
        return decision

    def list_lot_decisions(
        self,
        *,
        order_code: Optional[str] = None,
        lot_code: Optional[str] = None,
    ) -> list[LotDecisionRecord]:
        results = []
        for dec in self._lot_decisions:
            if order_code and dec.order_code.upper() != order_code.strip().upper():
                continue
            if lot_code and dec.lot_code.upper() != lot_code.strip().upper():
                continue
            results.append(dec)
        return results

    def verify_lot_decision(self, decision: LotDecisionRecord) -> SignatureVerificationResult:
        check_t = decision.signed_at
        if check_t.tzinfo is None:
            check_t = check_t.replace(tzinfo=timezone.utc)
        return verify_signed_decision(
            decision.manifest_bytes,
            decision.signature,
            decision.certificate_der,
            expected_fingerprint=decision.certificate_fingerprint or None,
            check_time=check_t,
        )

    def add_attributed_note(
        self,
        session_id: str,
        author: str,
        role: str,
        text: str,
        created_at: Optional[datetime] = None,
    ) -> AttributedNote:
        """Append an attributed note to an existing inspection record (3.4.5.9)."""
        account = next((user for user in self.users if user.username == author), None)
        if account is None or not account.is_active or account.role is not Role.REVIEWER:
            raise ValueError("An active Reviewer is required to append a note.")
        role = account.role.value
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Note text cannot be empty.")
        record = next((r for r in self.records if r.session_id == session_id), None)
        if record is None:
            raise ValueError(f"Session '{session_id}' was not found.")
        ts = created_at or datetime.now()
        note = AttributedNote(
            author=author.strip() or "unknown",
            role=role.strip() or "User",
            text=cleaned,
            created_at=ts,
            note_id=f"note-{session_id}-{len(record.attributed_notes) + 1}",
        )
        record.attributed_notes.append(note)
        record.audit_trail.append(
            AuditEvent(
                action="Note Added",
                actor=note.author,
                role=note.role,
                timestamp=ts,
                details=cleaned[:120],
            )
        )
        return note

    def record_audit_event(
        self,
        session_id: str,
        action: str,
        actor: str,
        role: str,
        details: str = "",
        timestamp: Optional[datetime] = None,
    ) -> AuditEvent:
        """Append a chronological audit event to an existing session (3.4.5.9)."""
        record = next((r for r in self.records if r.session_id == session_id), None)
        if record is None:
            raise ValueError(f"Session '{session_id}' was not found.")
        event = AuditEvent(
            action=action,
            actor=actor,
            role=role,
            timestamp=timestamp or datetime.now(),
            details=details,
        )
        record.audit_trail.append(event)
        return event

    def pending_records(self) -> list[InspectionRecord]:
        pending = [r for r in self.records if r.status == SessionStatus.PENDING_REVIEW]
        return sorted(pending, key=lambda r: r.session.started_at)

    def all_records(self) -> list[InspectionRecord]:
        return sorted(self.records, key=lambda r: r.session.started_at, reverse=True)

    # ------------------------------------------------------------------
    # Aggregates (D-022)
    # ------------------------------------------------------------------

    def order_summaries(self, product_code: Optional[str] = None) -> list[OrderSummary]:
        latest: dict[BoxCode, InspectionRecord] = {}
        for record in sorted(self.records, key=lambda r: r.session.started_at):
            latest[record.session.box_code] = record

        summaries: list[OrderSummary] = []
        for order in self.orders.values():
            if product_code and order.product.code != product_code:
                continue
            summary = OrderSummary(order)
            for box_no in range(1, order.total_boxes + 1):
                record = latest.get(BoxCode(order.order_code, box_no, order.total_boxes))
                if record is None:
                    summary.remaining += 1
                elif record.review is None:
                    summary.pending += 1
                elif record.review.decision == ReviewerDecision.RE_INSPECT:
                    summary.pending += 1
                    summary.reinspect += 1
                elif record.review.decision == ReviewerDecision.PASS:
                    summary.passed += 1
                else:
                    summary.failed += 1
            summaries.append(summary)
        return summaries

    def sample_progress(self, product_code: Optional[str] = None) -> list[OrderSummary]:
        summaries = self.order_summaries(product_code=product_code)
        for s in summaries:
            s.required_boxes = s.order.total_boxes
        return summaries

    def report_snapshot(
        self,
        product_code: Optional[str] = None,
        start: Optional[date] = None,
        end: Optional[date] = None,
    ) -> DatabaseReportSnapshot:
        """Synthesize a v1.2-compatible report snapshot from in-memory Demo state."""
        summaries = self.sample_progress(product_code=product_code)
        filtered = self.filter_records(product_code=product_code, start=start, end=end)
        total_boxes = sum(o.total_boxes for o in self.orders.values())
        total_images = sum(len(r.evidence) for r in self.records)
        total_units = sum(r.detection.total_objects for r in self.records)
        total_rules = sum(len(p.criteria) for p in self.products)
        total_audits = sum(len(r.audit_trail) for r in self.records) + len(self.export_history)

        table_counts = [
            ("users", "BASE TABLE", len(self.users), "Workstation accounts & reviewer privileges (RBAC)"),
            ("products", "BASE TABLE", len(self.products), "Agricultural & aquatic product catalog"),
            ("inspection_profiles", "BASE TABLE", len(self.products), "Versioned product profiles & detector settings"),
            ("quality_rules", "BASE TABLE", total_rules, "Defect ratio & zero-tolerance exclusion rules"),
            ("sampling_rules", "BASE TABLE", 1, "Verified AQL lot sampling lookup cells (n, Ac, Re)"),
            ("orders", "BASE TABLE", len(self.orders), "Imported purchase/shipment orders"),
            ("lots", "BASE TABLE", len(self.orders), "Shipment lots, declared boxes & locked sampling plans"),
            ("boxes", "BASE TABLE", total_boxes, "Physical box register & UUID scan tokens"),
            ("sample_selections", "BASE TABLE", total_boxes, "Sampled box slots & authorized replacements"),
            ("inspections", "BASE TABLE", len(self.records), "Versioned inspection attempts & Maker-Checker reviews"),
            ("inspection_batches", "BASE TABLE", len(self.records), "Physical sub-batches per inspection attempt"),
            ("inspection_images", "BASE TABLE", total_images, "Immutable original & count images with SHA-256"),
            ("observed_products", "BASE TABLE", total_units, "Detected physical units & per-rule AI/review findings"),
            ("lot_decisions", "BASE TABLE", len(self._lot_decisions), "RSA-PSS/SHA-256 signed lot manifests & outcomes"),
            ("audit_logs", "BASE TABLE", total_audits, "Immutable chronological audit & provenance log"),
            ("current_selections", "VIEW", total_boxes, "Active non-replaced sample slots for latest plan revision"),
            ("latest_lot_decisions", "VIEW", len({(d.order_code, d.lot_code) for d in self._lot_decisions}), "Most recent signed lot decision per lot"),
            ("box_rule_counts", "VIEW", len(self.records) * max(1, total_rules // max(1, len(self.products))), "Distinct counted units & rule violations per inspection"),
        ]

        lot_rows = []
        selection_rows = []
        decision_rows = []
        latest_dec_map: dict[tuple[str, str], LotDecisionRecord] = {}
        for dec in self._lot_decisions:
            latest_dec_map.setdefault((dec.order_code, dec.lot_code), dec)
        for s in summaries:
            o = s.order
            eff_lot = o.lot_code or "LOT-01"
            latest_dec = latest_dec_map.get((o.order_code, eff_lot))
            lot_rows.append({
                "lot_id": o.lot_id or 0,
                "order_code": o.order_code,
                "lot_code": eff_lot,
                "container_ref": "DEMO",
                "product_code": o.product.code,
                "product_name": o.product.name,
                "category": o.product.category,
                "supplier": o.supplier,
                "customer": "Demo Buyer",
                "declared_boxes": o.total_boxes,
                "plan_status": "Demo (100% boxes)",
                "plan_version": 1,
                "sample_n": s.sample_size,
                "aql_spec": "Demo full-lot inspection",
                "ac": 0,
                "re": 1,
                "active_slots": s.sample_size,
                "passed_slots": s.passed,
                "failed_slots": s.failed,
                "pending_slots": max(0, s.pending - s.reinspect),
                "reinspect_slots": s.reinspect,
                "draft_slots": s.in_progress,
                "unstarted_slots": s.remaining,
                "total_attempts": len([r for r in self.records if r.session.order.order_code == o.order_code]),
                "completion_pct": s.completion_rate,
                "sampling_rec": o.sampling_recommendation or "—",
                "decision_version": o.decision_version,
                "signed_outcome": o.lot_outcome or "—",
                "override_reason": o.override_reason or "",
                "signer": latest_dec.signer if latest_dec else "—",
                "signed_at": latest_dec.signed_at if latest_dec else None,
                "verified": latest_dec.verified if latest_dec else False,
            })
            for box_no in range(1, o.total_boxes + 1):
                bc = BoxCode(o.order_code, box_no, o.total_boxes)
                selection_rows.append({
                    "order_code": o.order_code,
                    "lot_code": o.lot_code or "LOT-01",
                    "box_number": box_no,
                    "box_code": f"BOX-{box_no:04d}",
                    "qr_label": bc.text,
                    "scan_token": "—",
                    "selection_id": box_no,
                    "plan_version": "r1",
                    "slot_no": str(box_no),
                    "is_active": "Yes",
                    "replaces_id": "—",
                    "reason": "—",
                    "selected_at": o.created_at,
                })

        scoped_orders = {s.order.order_code for s in summaries}
        for dec in self._lot_decisions:
            if dec.order_code not in scoped_orders:
                continue
            decision_rows.append({
                "decision_id": dec.decision_id,
                "order_code": dec.order_code,
                "lot_code": dec.lot_code,
                "version": f"v{dec.version}",
                "signer": dec.signer,
                "defective_d": dec.defective_d,
                "ac_re": f"Ac={dec.ac} / Re={dec.re}",
                "recommendation": dec.recommendation,
                "outcome": dec.outcome,
                "override_reason": dec.override_reason or dec.reason,
                "signed_at": dec.signed_at,
                "manifest_sha256": dec.manifest_sha256,
                "verified": dec.verified,
            })

        attempt_rows = []
        evidence_rows = []
        for r in filtered:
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
                "final_outcome": r.review.decision.value if r.review else f"AI: {r.assessment.recommendation.value}",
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
                    "coverage_note": ev.zone.value if ev.zone else "demo",
                    "image_id": idx,
                    "is_count_image": "Yes" if is_cnt else "No",
                    "source_kind": ev.source_kind,
                    "usage_context": "demo",
                    "dimensions": f"{ev.width_px}x{ev.height_px}" if ev.width_px else "—",
                    "counted_units": r.detection.total_objects if is_cnt else 0,
                    "warnings": "Demo simulation",
                    "captured_at": ev.captured_at,
                    "object_key": ev.relative_path or "(in-memory)",
                    "sha256": ev.sha256 or "",
                })

        catalog_rule_rows = []
        for p in self.products:
            if product_code and p.code.upper() != product_code.strip().upper():
                continue
            for c in p.criteria or [DefectCriterion("—", 0.0)]:
                catalog_rule_rows.append({
                    "product_code": p.code,
                    "product_name": p.name,
                    "category": p.category,
                    "profile_version": "v1",
                    "reference": f"Demo profile / {p.code}",
                    "approved": "Yes",
                    "rule_code": c.defect_class,
                    "rule_type": "exclusion" if c.is_critical else "ratio",
                    "operator": "—" if c.is_critical else c.operator,
                    "limit_ratio": "0.0% (Exclusion)" if c.is_critical else f"{c.max_ratio * 100:.1f}%",
                    "source_clause": "DEMO",
                })

        user_rows = [
            {
                "login": u.username,
                "effective_role": u.role.value,
                "db_role": "inspector" if u.role == Role.REVIEWER else u.role.name.lower(),
                "can_review": "Yes" if u.role == Role.REVIEWER else "No",
                "active": "Active" if u.is_active else "Disabled",
            }
            for u in self.users
        ]
        audit_rows = [
            {
                "id": idx,
                "occurred_at": ev.timestamp,
                "actor": ev.actor,
                "role": ev.role,
                "action": ev.action,
                "target_type": "inspection",
                "target_key": r.session_id,
            }
            for idx, (r, ev) in enumerate(
                [(rec, e) for rec in filtered for e in rec.audit_trail][:100], start=1
            )
        ]

        return DatabaseReportSnapshot(
            backend_mode="Demo Mode (In-Memory)",
            schema_name="agroscan (simulated v1.2)",
            table_counts=table_counts,
            lot_rows=lot_rows,
            selection_rows=selection_rows,
            attempt_rows=attempt_rows,
            evidence_rows=evidence_rows,
            catalog_rule_rows=catalog_rule_rows,
            sampling_rule_rows=[{
                "id": 1, "edition": "DEMO", "level_code": "FULL", "aql": 2.5,
                "n_min": 1, "n_max": 9999, "sample_n": 10, "ac": 0, "re": 1, "status": "demo",
            }],
            decision_rows=decision_rows,
            user_rows=user_rows,
            audit_rows=audit_rows,
        )

    def daily_outcomes(
        self, start: date, end: date, product_code: Optional[str] = None
    ) -> list[tuple[date, int, int, int]]:
        """(ngày, passed, failed, pending) theo ngày bắt đầu phiên."""
        buckets: dict[date, list[int]] = defaultdict(lambda: [0, 0, 0])
        for record in self.filter_records(start=start, end=end, product_code=product_code):
            bucket = buckets[record.session.started_at.date()]
            if record.review is None or record.review.decision == ReviewerDecision.RE_INSPECT:
                bucket[2] += 1
            elif record.review.decision == ReviewerDecision.PASS:
                bucket[0] += 1
            else:
                bucket[1] += 1
        days = (end - start).days + 1
        return [
            (day, *buckets[day])
            for day in (start + timedelta(n) for n in range(max(days, 0)))
        ]

    def filter_records(
        self,
        text: str = "",
        product_code: Optional[str] = None,
        status: Optional[SessionStatus] = None,
        start: Optional[date] = None,
        end: Optional[date] = None,
        outcome: Optional[str] = None,
    ) -> list[InspectionRecord]:
        needle = text.strip().upper()
        outcome_filter = outcome.strip().lower() if outcome else None
        result = []
        for record in self.all_records():
            session = record.session
            day = session.started_at.date()
            if needle:
                haystack = " ".join((
                    session.box_code.text,
                    session.session_id,
                    session.order.order_code,
                    session.product.name,
                    session.product.code,
                    session.order.supplier,
                    session.inspector,
                    session.station,
                    session.status.value,
                    record.review.decision.value if record.review is not None else record.assessment.recommendation.value,
                )).upper()
                if needle not in haystack:
                    continue
            if product_code and session.product.code != product_code:
                continue
            if status and session.status != status:
                continue
            if start and day < start:
                continue
            if end and day > end:
                continue
            if outcome_filter:
                actual = (
                    record.review.decision.value.lower()
                    if record.review is not None
                    else record.assessment.recommendation.value.lower()
                )
                if actual != outcome_filter:
                    continue
            result.append(record)
        return result

    def filter_audit_events(
        self,
        *,
        actor: Optional[str] = None,
        lot: Optional[str] = None,
        action: Optional[str] = None,
        start: Optional[date] = None,
        end: Optional[date] = None,
        requester_role: Optional[Role] = None,
        limit: int = 200,
    ) -> list[AuditEvent]:
        """Query in-memory audit events filtered by actor, lot/order, action, and time range."""
        if requester_role is not None and requester_role not in (Role.ADMIN, Role.REVIEWER):
            raise PermissionError("Only Admin or Reviewer roles can query audit logs.")

        actor_needle = (actor or "").strip().casefold()
        lot_needle = (lot or "").strip().casefold()
        action_needle = (action or "").strip().casefold()
        row_limit = max(1, int(limit or 200))

        start_dt = (
            start.astimezone().replace(tzinfo=None)
            if isinstance(start, datetime) and start.tzinfo is not None
            else start
        )
        end_dt = (
            end.astimezone().replace(tzinfo=None)
            if isinstance(end, datetime) and end.tzinfo is not None
            else end
        )

        collected: list[AuditEvent] = []
        for record in self.records:
            order = record.session.order
            lot_code = order.lot_code or order.order_code
            order_code = order.order_code
            rec_outcome = (
                record.review.decision.value
                if record.review is not None
                else record.assessment.recommendation.value
            )
            for ev in record.audit_trail:
                collected.append(
                    AuditEvent(
                        action=ev.action,
                        actor=ev.actor,
                        role=ev.role,
                        timestamp=ev.timestamp,
                        details=ev.details,
                        target_type=ev.target_type or "inspection",
                        target_key=ev.target_key or f"{record.session_id} (v{record.version})",
                        lot_code=ev.lot_code or lot_code,
                        order_code=ev.order_code or order_code,
                        outcome=ev.outcome or rec_outcome,
                        event_id=ev.event_id,
                    )
                )

        for entry in getattr(self, "_audit_events", []):
            details_map = entry.get("details") if isinstance(entry.get("details"), dict) else {}
            collected.append(
                AuditEvent(
                    action=str(entry.get("action") or ""),
                    actor=str(entry.get("actor") or "System"),
                    role=str(entry.get("role") or "System"),
                    timestamp=entry.get("occurred_at") or datetime.now(),
                    details=str(details_map.get("text") or details_map.get("reason") or ""),
                    target_type=str(entry.get("target_type") or ""),
                    target_key=str(entry.get("target_key") or ""),
                    lot_code=str(details_map.get("lot_code") or ""),
                    order_code=str(details_map.get("order_code") or ""),
                    outcome=str(details_map.get("outcome") or ""),
                )
            )

        collected.sort(key=lambda e: e.timestamp, reverse=True)
        filtered: list[AuditEvent] = []
        for ev in collected:
            if actor_needle and actor_needle not in ev.actor.casefold():
                continue
            if lot_needle and not (
                lot_needle in ev.lot_code.casefold() or lot_needle in ev.order_code.casefold()
            ):
                continue
            if action_needle and action_needle not in ev.action.casefold():
                continue
            ts = ev.timestamp.astimezone().replace(tzinfo=None) if ev.timestamp.tzinfo else ev.timestamp
            if start_dt is not None:
                if isinstance(start_dt, datetime):
                    if ts < start_dt:
                        continue
                elif ts.date() < start_dt:
                    continue
            if end_dt is not None:
                if isinstance(end_dt, datetime):
                    if ts > end_dt:
                        continue
                elif ts.date() > end_dt:
                    continue
            filtered.append(ev)
            if len(filtered) >= row_limit:
                break
        return filtered

    # ------------------------------------------------------------------
    # Seed data
    # ------------------------------------------------------------------

    def _seed_orders(self) -> None:
        now = datetime.now()
        banana, apple, mango = self.products
        for code, product, supplier, boxes, qty, days_ago in [
            ("DH00121", banana, "Green Valley Farm",     10, 240, 6),
            ("DH00122", apple,  "Da Lat Orchard Co.",     6, 150, 4),
            ("DH00123", banana, "Mekong Fresh Supply",   10, 250, 1),
            ("DH00124", mango,  "Cam Ranh Mango Coop",    8, 180, 0),
            ("DH101",   banana, "Highland Organic Farm",  8, 192, 2),
            ("DH102",   apple,  "Phu Yen Fresh Fruit",    6, 144, 0),
        ]:
            self.orders[code] = Order(code, product, supplier, boxes, qty, now - timedelta(days=days_ago))

    def _seed_history(self) -> None:
        """Sinh lịch sử kiểm tra demo nhất quán với kết quả rule engine giả lập."""
        plan = [("DH00121", 10, 6), ("DH00122", 6, 4), ("DH00123", 6, 1)]
        for order_code, inspected, days_ago in plan:
            order = self.orders[order_code]
            for box_no in range(1, inspected + 1):
                started = (datetime.now() - timedelta(days=days_ago)).replace(
                    hour=8 + box_no // 2, minute=self._rng.randint(0, 59)
                )
                is_pending = order_code == "DH00123" and box_no > 3
                self._seed_record(order, box_no, started, review=not is_pending)

    def _seed_record(self, order: Order, box_no: int, started: datetime, review: bool) -> None:
        box_code = BoxCode(order.order_code, box_no, order.total_boxes)
        session = self.create_session(box_code, order, "inspector", "STATION-01")
        session.session_id = f"INS-{started:%Y%m%d}-{self._session_counter:04d}"
        session.started_at = started

        detection = mock_ai.simulate_detection(order.product, self._rng)
        assessment = rule_engine.assess_quality(order.product, detection)
        deep_analysis = (
            mock_ai.simulate_deep_analysis(session, detection, rng=self._rng)
            if assessment.recommendation != AiRecommendation.PASS or not review
            else None
        )
        record = InspectionRecord(
            session,
            [EvidenceImage(started + timedelta(minutes=2))],
            detection,
            assessment,
            deep_analysis=deep_analysis,
        )
        self.submit_for_review(record, coverage_confirmed=True)
        if review:
            decision = {
                AiRecommendation.PASS: ReviewerDecision.PASS,
                AiRecommendation.FAIL: ReviewerDecision.FAIL,
            }.get(assessment.recommendation) or self._rng.choice(
                [ReviewerDecision.PASS, ReviewerDecision.RE_INSPECT]
            )
            self.apply_review(
                record,
                ReviewRecord(
                    decision,
                    "reviewer",
                    notes="Seeded demo review confirmation.",
                    reviewed_at=started + timedelta(minutes=30),
                ),
            )
