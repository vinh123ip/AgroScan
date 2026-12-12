"""Data access for AgroScan Database Design v1.2."""

from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
from typing import Optional, Union
from uuid import UUID, uuid4

import psycopg2
from psycopg2.extras import Json

from agroscan.models.inspection_models import (
    AiRecommendation, AttributedNote, AuditEvent, BoxCode, BoxZone, DatabaseReportSnapshot,
    DefectCriterion, DetectionResult, EvidenceImage, ExportAuditEntry,
    InspectionRecord, InspectionSession, LotDecisionRecord, Order, OrderSummary, Product,
    QualityAssessmentResult, ReviewerDecision, ReviewRecord, SessionStatus,
)
from agroscan.models.user_models import Role, User
from agroscan.models.vlm_models import VlmSchemaError, parse_vlm_response
from agroscan.services.catalog_validation import validate_product
from agroscan.services.database import DbConfig, get_connection, resolve_db_config
from agroscan.services.evidence_service import (
    resolve_storage_backend,
    verify_evidence_integrity,
    verify_evidence_status,
)
from agroscan.services.minio_storage_service import (
    MinioEvidenceClient,
    MinioStorageError,
    resolve_minio_config,
)
from agroscan.services.order_import import (
    ImportFileError,
    ImportIssue,
    LotRow,
    as_parsed_rows,
    check_headers,
    order_codes,
    parse_order_file,
    validate_rows,
)
from agroscan.services.passwords import hash_password
from agroscan.services.sampling import DEMO_SAMPLING_EDITION, SAMPLING_ALGORITHM, sample_positions
from agroscan.services.signing_service import (
    SIGNING_ALGORITHM,
    SignatureVerificationResult,
    compute_sha256_bytes,
    sign_manifest_rsa_pss,
    verify_signed_decision,
)


_STATUS = {
    "draft": SessionStatus.IN_PROGRESS,
    "submitted": SessionStatus.PENDING_REVIEW,
    "reviewed": SessionStatus.COMPLETED,
    "reinspect": SessionStatus.COMPLETED,
}
_RECOMMENDATION = {
    "conforming": AiRecommendation.PASS,
    "nonconforming": AiRecommendation.FAIL,
}
_ROLE = {"admin": Role.ADMIN, "inspector": Role.INSPECTOR, "manager": Role.MANAGER}
_TABLES = """
    'users', 'products', 'inspection_profiles', 'quality_rules', 'sampling_rules',
    'orders', 'lots', 'boxes', 'sample_selections', 'inspections', 'inspection_batches',
    'inspection_images', 'observed_products', 'lot_decisions', 'audit_logs'
"""
_BOXES = """
    SELECT b.*, row_number() OVER (PARTITION BY lot_id ORDER BY box_code, id) AS box_number
    FROM agroscan.boxes b
"""


class _ImportRejected(Exception):
    """Abort the import transaction with one reportable issue."""

    def __init__(self, issue: ImportIssue) -> None:
        super().__init__(str(issue))
        self.issue = issue


def _local(value: datetime) -> datetime:
    return value.astimezone().replace(tzinfo=None)


def _user(login: str, role: str, can_review: bool, active: bool,
          display_name: Optional[str] = None) -> User:
    return User(login, display_name or login, Role.REVIEWER if can_review else _ROLE[role], active)


class PostgresRepository:
    """Read and update the agroscan namespace from the workstation."""

    def __init__(self, settings=None, db_config: Optional[DbConfig] = None) -> None:
        self._config = db_config or (
            settings if isinstance(settings, DbConfig) else resolve_db_config(settings)
        )

    @property
    def db_config(self) -> DbConfig:
        return self._config

    @contextmanager
    def _connection(self):
        try:
            conn = get_connection(self._config)
            try:
                with conn:
                    yield conn
            finally:
                conn.close()
        except psycopg2.Error as exc:
            msg = exc.diag.message_primary or str(exc)
            if "An active inspector must open a draft attempt" in msg:
                msg += (
                    " (Update PostgreSQL trigger functions from scripts/db_v1_2/01_schema.sql "
                    "in pgAdmin 4 to allow Admin submissions.)"
                )
            raise ValueError(msg) from exc

    def ping(self) -> tuple[bool, str]:
        try:
            with self._connection() as conn, conn.cursor() as cur:
                cur.execute("SELECT has_schema_privilege(to_regnamespace('agroscan'), 'USAGE')")
                if not cur.fetchone()[0]:
                    return False, (
                        f"Schema agroscan is missing or {self._config.user} lacks USAGE "
                        f"in {self._config.dbname}. See scripts/db_v1_2/README.md."
                    )
                cur.execute(f"""
                    SELECT count(*) FROM information_schema.tables
                    WHERE table_schema = 'agroscan' AND table_type = 'BASE TABLE'
                      AND table_name IN ({_TABLES})
                      AND has_table_privilege(format('%I.%I', table_schema, table_name), 'SELECT')
                """)
                if cur.fetchone()[0] != 15:
                    return False, "AgroScan v1.2 requires read access to all 15 agroscan tables."
                cur.execute("SELECT id FROM agroscan.current_selections LIMIT 0")
                cur.execute("SELECT lot_id FROM agroscan.latest_lot_decisions LIMIT 0")
                cur.execute("SELECT inspection_id FROM agroscan.box_rule_counts LIMIT 0")
            return True, f"Connected to {self._config.dbname} (agroscan v1.2)."
        except ValueError as exc:
            return False, str(exc)

    def account(self, login: str):
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT u.login, u.role, u.can_review, u.active, a.details->>'display_name',
                       u.password_hash
                FROM agroscan.users u
                LEFT JOIN LATERAL (
                    SELECT details FROM agroscan.audit_logs
                    WHERE target_type = 'user' AND target_key = u.id::text
                      AND action = 'workstation_account_saved'
                    ORDER BY id DESC LIMIT 1
                ) a ON true
                WHERE u.login = %s
            """, (login,))
            row = cur.fetchone()
        return (_user(*row[:-1]), row[-1]) if row else None

    @property
    def users(self) -> list[User]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT u.login, u.role, u.can_review, u.active, a.details->>'display_name'
                FROM agroscan.users u
                LEFT JOIN LATERAL (
                    SELECT details FROM agroscan.audit_logs
                    WHERE target_type = 'user' AND target_key = u.id::text
                      AND action = 'workstation_account_saved'
                    ORDER BY id DESC LIMIT 1
                ) a ON true
                ORDER BY u.login
            """)
            return [_user(*row) for row in cur.fetchall()]

    def save_user(self, username, display_name, role, is_active=True, password=None, *, create_only=False) -> User:
        name, label = username.strip().lower(), display_name.strip()
        if not name or not label:
            raise ValueError("Enter a username and display name.")
        digest = hash_password(password) if password else None
        db_role = "inspector" if role is Role.REVIEWER else role.name.lower()
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT id, password_hash FROM agroscan.users WHERE login = %s FOR UPDATE
            """, (name,))
            existing = cur.fetchone()
            if create_only and existing:
                raise ValueError(f"Account {name} already exists.")
            if existing and existing[0] < 0:
                raise ValueError("Fixture accounts identify historical actors and cannot be edited here.")
            if existing is None and digest is None:
                raise ValueError("A new account requires a password.")
            cur.execute("""
                INSERT INTO agroscan.users (login, role, can_review, active, password_hash)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (login) DO UPDATE
                SET role = EXCLUDED.role, can_review = EXCLUDED.can_review,
                    active = EXCLUDED.active, password_hash = EXCLUDED.password_hash
                WHERE users.id > 0 AND NOT %s
                RETURNING id
            """, (name, db_role, role is Role.REVIEWER, is_active, digest or existing[1], create_only))
            saved = cur.fetchone()
            if not saved:
                raise ValueError(f"Account {name} already exists or is reserved.")
            cur.execute("""
                INSERT INTO agroscan.audit_logs (action, target_type, target_key, details)
                VALUES ('workstation_account_saved', 'user', %s, %s)
            """, (str(saved[0]), Json({"display_name": label})))
        return User(name, label, role, is_active)

    def delete_user(self, username: str, *, actor: str) -> None:
        """Permanently delete an account that has no history; others must be disabled."""
        name, admin = username.strip().lower(), actor.strip().lower()
        if name == admin:
            raise ValueError("You cannot delete your own administrator account.")
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM agroscan.users WHERE login=%s AND role='admin' AND active", (admin,))
            admin_row = cur.fetchone()
            if not admin_row:
                raise ValueError("An active administrator is required to delete accounts.")
            cur.execute("SELECT has_table_privilege('agroscan.users', 'DELETE')")
            if not cur.fetchone()[0]:
                raise ValueError(
                    "The database role may not delete accounts yet. "
                    "Re-run scripts/db_v1_2/03_grant_app.sql."
                )
            cur.execute("SELECT id FROM agroscan.users WHERE login=%s FOR UPDATE", (name,))
            row = cur.fetchone()
            if not row:
                raise ValueError(f"Account {name} was not found.")
            user_id = row[0]
            if user_id < 0:
                raise ValueError("Fixture accounts identify historical actors and cannot be deleted.")
            cur.execute("""
                SELECT EXISTS (SELECT 1 FROM agroscan.inspections
                               WHERE inspector_id=%(id)s OR reviewer_id=%(id)s)
                    OR EXISTS (SELECT 1 FROM agroscan.lot_decisions WHERE reviewer_id=%(id)s)
                    OR EXISTS (SELECT 1 FROM agroscan.audit_logs WHERE actor_id=%(id)s)
            """, {"id": user_id})
            if cur.fetchone()[0]:
                raise ValueError(
                    f"Account {name} has inspection or audit history and cannot be deleted. "
                    "Disable it instead."
                )
            cur.execute("DELETE FROM agroscan.users WHERE id=%s", (user_id,))
            cur.execute("""
                INSERT INTO agroscan.audit_logs (actor_id, action, target_type, target_key, details)
                VALUES (%s, 'workstation_account_deleted', 'user', %s, %s)
            """, (admin_row[0], str(user_id), Json({"login": name})))

    @staticmethod
    def _product(code, name, category, settings, rules) -> Product:
        config = (settings or {}).get("workstation_detector", {})
        criteria = [
            DefectCriterion(rule[0], float(rule[2] or 0), rule[1] == "exclusion", rule[3] or "gt")
            for rule in rules
        ]
        return Product(
            code.upper(), name, category, config.get("model_file", ""),
            config.get("detect_classes", []), criteria, config.get("min_objects", 5),
            config.get("min_confidence", 0.60),
        )

    def _fetch_products(self, conn):
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.code, p.name, p.category, f.applicability,
                       coalesce(r.rules, '[]'::jsonb)
                FROM agroscan.products p
                LEFT JOIN LATERAL (
                    SELECT id, applicability FROM agroscan.inspection_profiles
                    WHERE product_id = p.id AND retired_at IS NULL
                    ORDER BY version DESC LIMIT 1
                ) f ON true
                LEFT JOIN LATERAL (
                    SELECT jsonb_agg(jsonb_build_array(code, rule_type, limit_ratio, operator)
                                     ORDER BY id) AS rules
                    FROM agroscan.quality_rules WHERE profile_id = f.id
                ) r ON true
                ORDER BY p.code
            """)
            return [self._product(*row) for row in cur.fetchall()]

    @property
    def products(self) -> list[Product]:
        with self._connection() as conn:
            return self._fetch_products(conn)

    def find_product(self, code: str) -> Optional[Product]:
        return next((p for p in self.products if p.code == code.strip().upper()), None)

    def categories(self) -> list[str]:
        return sorted({p.category for p in self.products})

    def orders_for_product(self, code: str) -> list[Order]:
        return [order for order in self.orders.values() if order.product.code == code]

    def save_product(
        self,
        product: Product,
        original_code: Optional[str] = None,
        *,
        product_form: str = "fresh_whole",
        source_edition: str = "AgroScan Workstation ",
        approve: bool = False,
    ) -> Product:
        original = (original_code or product.code).upper()
        errors = validate_product(product, [p.code for p in self.products if p.code != original])
        if errors:
            raise ValueError("\n".join(errors))
        clean_form = (product_form or "").strip() or "fresh_whole"
        clean_edition = (source_edition or "").strip() or "AgroScan Workstation v1.2"
        if approve and not product.criteria:
            raise ValueError("Approval requires at least one quality rule.")
        detector = {key: getattr(product, key) for key in (
            "model_file", "detect_classes", "min_objects", "min_confidence"
        )}
        applicability = {
            "form": clean_form,
            "source_edition": clean_edition,
            "workstation_detector": detector,
        }
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, code FROM agroscan.products WHERE upper(code)=%s FOR UPDATE", (original,))
            row = cur.fetchone()
            if row:
                product_id = row[0]
                code = row[1] if original == product.code else product.code
                cur.execute("""
                    UPDATE agroscan.products SET code=%s, name=%s, category=%s WHERE id=%s
                """, (code, product.name, product.category, product_id))
            else:
                cur.execute("""
                    INSERT INTO agroscan.products (code, name, category) VALUES (%s,%s,%s) RETURNING id
                """, (product.code, product.name, product.category))
                product_id = cur.fetchone()[0]
            cur.execute("""
                INSERT INTO agroscan.inspection_profiles
                    (product_id, version, reference, applicability)
                SELECT %s, coalesce(max(version),0)+1, %s, %s
                FROM agroscan.inspection_profiles WHERE product_id=%s
                RETURNING id
            """, (product_id, clean_edition, Json(applicability), product_id))
            profile_id = cur.fetchone()[0]
            cur.executemany("""
                INSERT INTO agroscan.quality_rules
                    (profile_id, code, rule_type, operator, limit_ratio, source_clause)
                VALUES (%s,%s,%s,%s,%s,%s)
            """, [
                (profile_id, c.defect_class, "exclusion" if c.is_critical else "ratio",
                 None if c.is_critical else c.operator, None if c.is_critical else c.max_ratio,
                 clean_edition)
                for c in product.criteria
            ])
            if approve:
                try:
                    cur.execute(
                        "UPDATE agroscan.inspection_profiles SET approved=TRUE WHERE id=%s",
                        (profile_id,),
                    )
                except psycopg2.Error as exc:
                    if exc.pgcode == "42501":
                        raise ValueError(
                            "Database role lacks permission to approve profiles. "
                            "Re-run scripts/db_v1_2/03_grant_app.sql."
                        ) from exc
                    raise ValueError(exc.diag.message_primary or str(exc)) from exc
        return product

    def product_profile_metadata(self, code: str) -> dict:
        """Return approval status and metadata for the latest inspection profile of ``code``."""
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT f.approved,
                       coalesce(f.applicability->>'form', ''),
                       coalesce(f.applicability->>'source_edition', ''),
                       (SELECT count(*) FROM agroscan.quality_rules q WHERE q.profile_id = f.id)
                FROM agroscan.products p
                JOIN agroscan.inspection_profiles f ON f.product_id = p.id
                WHERE upper(p.code) = %s AND f.retired_at IS NULL
                ORDER BY f.approved DESC, f.version DESC
                LIMIT 1
            """, (code.upper(),))
            row = cur.fetchone()
        if not row:
            return {"approved": False, "form": "fresh_whole", "source_edition": "AgroScan Workstation v1.2", "rule_count": 0}
        return {
            "approved": bool(row[0]),
            "form": row[1] or "fresh_whole",
            "source_edition": row[2] or "AgroScan Workstation v1.2",
            "rule_count": int(row[3] or 0),
        }

    def approve_product_profile(
        self,
        code: str,
        *,
        product_form: str = "",
        source_edition: str = "",
    ) -> None:
        """Approve the latest draft inspection profile for ``code`` so orders can be imported."""
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT f.id, f.approved, f.applicability,
                       (SELECT count(*) FROM agroscan.quality_rules q WHERE q.profile_id = f.id)
                FROM agroscan.products p
                JOIN agroscan.inspection_profiles f ON f.product_id = p.id
                WHERE upper(p.code) = %s AND f.retired_at IS NULL
                ORDER BY f.version DESC
                LIMIT 1
                FOR UPDATE OF f
            """, (code.upper(),))
            row = cur.fetchone()
            if not row:
                raise ValueError(f"Product {code} has no active inspection profile.")
            profile_id, already_approved, applicability, rule_count = row
            if already_approved:
                return
            if int(rule_count or 0) <= 0:
                raise ValueError("Approval requires at least one quality rule.")
            app_dict = dict(applicability or {})
            clean_form = (product_form or app_dict.get("form") or "").strip() or "fresh_whole"
            clean_edition = (
                source_edition or app_dict.get("source_edition") or ""
            ).strip() or "AgroScan Workstation v1.2"
            app_dict["form"] = clean_form
            app_dict["source_edition"] = clean_edition
            try:
                cur.execute(
                    "UPDATE agroscan.inspection_profiles SET applicability=%s, approved=TRUE WHERE id=%s",
                    (Json(app_dict), profile_id),
                )
            except psycopg2.Error as exc:
                if exc.pgcode == "42501":
                    raise ValueError(
                        "Database role lacks permission to approve profiles. "
                        "Re-run scripts/db_v1_2/03_grant_app.sql."
                    ) from exc
                raise ValueError(exc.diag.message_primary or str(exc)) from exc

    def delete_product(self, code: str) -> None:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM agroscan.products WHERE upper(code)=%s FOR UPDATE", (code.upper(),))
            row = cur.fetchone()
            if not row:
                raise ValueError(f"Product {code} was not found.")
            product_id = row[0]
            cur.execute("""
                SELECT 1 FROM agroscan.inspection_profiles f
                WHERE f.product_id=%s AND (f.approved OR EXISTS (
                    SELECT FROM agroscan.lots WHERE profile_id=f.id
                ))
            """, (product_id,))
            if cur.fetchone():
                raise ValueError("This product has an approved or assigned profile.")
            cur.execute("""
                DELETE FROM agroscan.quality_rules WHERE profile_id IN (
                    SELECT id FROM agroscan.inspection_profiles WHERE product_id=%s
                )
            """, (product_id,))
            cur.execute("DELETE FROM agroscan.inspection_profiles WHERE product_id=%s", (product_id,))
            cur.execute("DELETE FROM agroscan.products WHERE id=%s", (product_id,))

    def _fetch_orders(self, conn, order_code: Optional[str] = None) -> dict[str, Order]:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT l.id, o.order_code, l.lot_code, count(*) OVER (PARTITION BY o.id),
                       o.supplier, l.declared_boxes, o.imported_at, p.code, p.name, p.category,
                       f.applicability, coalesce(r.rules, '[]'::jsonb),
                       (a.details->>'expected_quantity')::int, d.outcome, d.version,
                       convert_from(d.manifest_bytes,'UTF8')::jsonb,
                       l.locked_at IS NOT NULL, sm.sampled
                FROM agroscan.lots l JOIN agroscan.orders o ON o.id=l.order_id
                JOIN agroscan.inspection_profiles f ON f.id=l.profile_id
                JOIN agroscan.products p ON p.id=f.product_id
                LEFT JOIN agroscan.latest_lot_decisions d ON d.lot_id=l.id
                LEFT JOIN LATERAL (
                    SELECT jsonb_agg(jsonb_build_array(code, rule_type, limit_ratio, operator)
                                     ORDER BY id) AS rules
                    FROM agroscan.quality_rules WHERE profile_id=f.id
                ) r ON true
                LEFT JOIN LATERAL (
                    SELECT details FROM agroscan.audit_logs
                    WHERE target_type='order' AND target_key=o.id::text AND action='order_imported'
                      AND details->'lot_id'=to_jsonb(l.id)
                    ORDER BY id DESC LIMIT 1
                ) a ON true
                LEFT JOIN LATERAL (
                    SELECT array_agg(nb.box_number ORDER BY nb.box_number) AS sampled
                    FROM agroscan.current_selections s
                    JOIN (SELECT id, row_number() OVER (ORDER BY box_code, id) AS box_number
                          FROM agroscan.boxes WHERE lot_id = l.id) nb ON nb.id = s.box_id
                ) sm ON true
                WHERE %(code)s::text IS NULL OR upper(o.order_code) = %(code)s
                ORDER BY o.order_code, l.lot_code
            """, {"code": order_code.strip().upper() if order_code else None})
            orders = {}
            for lot_id, order_code, lot_code, count, supplier, boxes, imported, code, name, category, config, rules, quantity, outcome, decision_version, manifest, locked, sampled in cur.fetchall():
                key = order_code if count == 1 else f"{order_code}:{lot_code}"
                orders[key.upper()] = Order(
                    key, self._product(code, name, category, config, rules),
                    supplier or "", boxes, quantity, _local(imported),
                    lot_id=lot_id, lot_code=lot_code, lot_outcome=outcome,
                    decision_version=decision_version, sampling_recommendation=(manifest or {}).get("recommendation"),
                    override_reason=(manifest or {}).get("override_reason"),
                    signed_attempts=tuple(f"INS-{slot['attempt_id']}" for slot in (manifest or {}).get("slots", [])),
                    sampled_boxes=tuple(sampled or ()) if locked else (),
                )
            return orders

    @property
    def orders(self) -> dict[str, Order]:
        with self._connection() as conn:
            return self._fetch_orders(conn)

    def list_orders(self) -> list[Order]:
        """Return every imported order lot, sorted by order code and batch."""
        return list(self.orders.values())

    def get_order(self, order_code: str, *, lot_code: Optional[str] = None) -> list[Order]:
        """Return lots matching ``order_code`` (or ``ORDER:BATCH``); empty when not found."""
        code = (order_code or "").strip().upper()
        if not code:
            return []
        target_lot = (lot_code or "").strip().upper() or None
        if target_lot is None and ":" in code:
            code, target_lot = code.split(":", 1)
        with self._connection() as conn:
            lots = list(self._fetch_orders(conn, code).values())
        if target_lot is not None:
            return [o for o in lots if (o.lot_code or "").upper() == target_lot]
        return lots

    def import_order_file(self, file_path: Union[Path, str], *, actor: str = "") -> tuple[int, list[ImportIssue]]:
        """Parse, validate and atomically import a CSV or Excel order file."""
        path = Path(file_path)
        try:
            parsed = parse_order_file(path)
        except ImportFileError as exc:
            return 0, [ImportIssue(None, None, "", str(exc))]
        header_issues = check_headers(parsed.headers)
        if header_issues:
            return 0, header_issues
        return self.import_orders(parsed.rows, actor=actor, source_file=path.name)

    @staticmethod
    def _importable_products(cur) -> dict[str, tuple[int, str]]:
        """Product code -> (latest approved, active profile id, category)."""
        cur.execute("""
            SELECT DISTINCT ON (p.id) upper(p.code), f.id, p.category
            FROM agroscan.products p JOIN agroscan.inspection_profiles f ON f.product_id=p.id
            WHERE f.approved AND f.retired_at IS NULL
            ORDER BY p.id, f.version DESC
        """)
        return {code: (profile_id, category) for code, profile_id, category in cur.fetchall()}

    def _validate_orders(self, cur, rows):
        parsed = as_parsed_rows(rows)
        products = self._importable_products(cur)
        cur.execute(
            "SELECT upper(order_code) FROM agroscan.orders WHERE upper(order_code) = ANY(%s)",
            (sorted(order_codes(parsed)),),
        )
        existing = [row[0] for row in cur.fetchall()]
        lots, issues = validate_rows(parsed, {c: v[1] for c, v in products.items()}, existing)
        return lots, issues, products

    def validate_orders(self, rows) -> tuple[list[LotRow], list[ImportIssue]]:
        """Dry-run the import checks against the database without writing."""
        try:
            with self._connection() as conn, conn.cursor() as cur:
                return self._validate_orders(cur, rows)[:2]
        except ValueError as exc:
            return [], [ImportIssue(None, None, "", f"Database error: {exc}")]

    def import_orders(
        self,
        rows,
        *,
        actor="",
        source_file="",
        sample_seed_prefix: Optional[str] = None,
    ) -> tuple[int, list[ImportIssue]]:
        """Validate all rows, then store every order and lot in one transaction.

        All-or-nothing: any validation or database issue stores nothing and
        returns ``(0, issues)``. Rows sharing an Order Code become one order
        with one lot per Batch. Returns ``(lots_imported, [])`` on success.
        """
        if not source_file.strip():
            return 0, [ImportIssue(None, None, "", "A source file name is required.")]
        try:
            with self._connection() as conn, conn.cursor() as cur:
                cur.execute("SELECT id FROM agroscan.users WHERE login=%s AND role='admin' AND active", (actor,))
                user = cur.fetchone()
                if not user:
                    return 0, [ImportIssue(None, None, "", "An active administrator is required to import orders.")]
                lots, issues, products = self._validate_orders(cur, rows)
                if issues:
                    return 0, issues
                order_ids: dict[str, int] = {}
                for lot in lots:
                    if lot.order_code not in order_ids:
                        cur.execute("""
                            INSERT INTO agroscan.orders (order_code,supplier,source_file)
                            VALUES (%s,%s,%s) ON CONFLICT (order_code) DO NOTHING RETURNING id
                        """, (lot.order_code, lot.supplier, source_file))
                        saved = cur.fetchone()
                        if not saved:
                            raise _ImportRejected(ImportIssue(
                                lot.row_number, "Order Code", lot.order_code,
                                "Order Code already exists in the database.",
                            ))
                        order_ids[lot.order_code] = saved[0]
                    cur.execute("""
                        INSERT INTO agroscan.lots (order_id,profile_id,lot_code,declared_boxes)
                        VALUES (%s,%s,%s,%s) RETURNING id
                    """, (order_ids[lot.order_code], products[lot.product_code][0], lot.batch, lot.lot_size))
                    lot_id = cur.fetchone()[0]
                    cur.execute("""
                        INSERT INTO agroscan.boxes (lot_id,box_code)
                        SELECT %s, 'BOX-' || lpad(n::text,4,'0') FROM generate_series(1,%s) n
                    """, (lot_id, lot.lot_size))
                    cur.execute("""
                        SELECT id, sample_n, ac, re, level_code, aql, edition
                        FROM agroscan.sampling_rules
                        WHERE edition = %s AND %s BETWEEN n_min AND n_max
                          AND verification->>'status' = 'verified'
                        LIMIT 1
                    """, (DEMO_SAMPLING_EDITION, lot.lot_size))
                    rule = cur.fetchone()
                    if not rule:
                        raise ValueError(
                            f"No verified sampling rule covers {lot.lot_size} boxes. "
                            "Re-run scripts/db_v1_2/02_seed.sql and 03_grant_app.sql."
                        )
                    rule_id, sample_n, ac, re, level_code, aql, edition = rule
                    cur.execute(
                        "SELECT id FROM agroscan.boxes WHERE lot_id=%s ORDER BY box_code, id",
                        (lot_id,),
                    )
                    box_ids = [r[0] for r in cur.fetchall()]
                    seed = (
                        f"{sample_seed_prefix}-{lot.order_code}"
                        if sample_seed_prefix
                        else secrets.token_hex(16)
                    )
                    positions = sample_positions(seed, lot.lot_size, sample_n)
                    selected = [box_ids[pos - 1] for pos in positions]
                    cur.execute("SELECT agroscan.register_digest(%s)", (lot_id,))
                    digest = cur.fetchone()[0]
                    rev = {
                        "version": 1,
                        "N": lot.lot_size,
                        "level": level_code,
                        "aql": float(aql),
                        "lookup_table": edition,
                        "lookup_cell": rule_id,
                        "n": sample_n,
                        "Ac": ac,
                        "Re": re,
                        "register_sha256": digest,
                        "seed": seed,
                        "algorithm_version": SAMPLING_ALGORITHM,
                        "selected_box_ids": selected,
                    }
                    cur.execute("""
                        UPDATE agroscan.lots
                        SET sampling_rule_id=%s, locked_at=now(), plan_snapshot=%s
                        WHERE id=%s
                    """, (rule_id, Json({"active_version": 1, "revisions": [rev]}), lot_id))
                    cur.executemany("""
                        INSERT INTO agroscan.sample_selections (box_id, slot_no, plan_version)
                        VALUES (%s, %s, 1)
                    """, [(bid, slot) for slot, bid in enumerate(selected, 1)])
                    cur.execute("""
                        INSERT INTO agroscan.audit_logs (actor_id,action,target_type,target_key,details)
                        VALUES (%s,'order_imported','order',%s,%s)
                    """, (user[0], str(order_ids[lot.order_code]), Json({
                        "lot_id": lot_id,
                        "declared_boxes": lot.lot_size,
                        "expected_quantity": lot.expected_quantity,
                        "sampled_boxes": sorted(positions),
                        "seed": seed,
                    })))
                return len(lots), []
        except _ImportRejected as exc:
            return 0, [exc.issue]
        except (ValueError, psycopg2.Error) as exc:
            message = getattr(getattr(exc, "diag", None), "message_primary", None) or str(exc)
            return 0, [ImportIssue(None, None, "", f"Database error, nothing was imported: {message}")]

    def resolve_box(self, text: str) -> tuple[BoxCode, Order]:
        with self._connection() as conn, conn.cursor() as cur:
            orders = self._fetch_orders(conn)
            try:
                token = str(UUID(text.strip()))
            except ValueError:
                code = BoxCode.parse(text)
                order = orders.get(code.order_code)
                if order is None:
                    raise ValueError(f"Order {code.order_code} was not found.")
                if code.total_boxes != order.total_boxes:
                    raise ValueError(f"Box code says {code.total_boxes} boxes but order has {order.total_boxes}.")
                cur.execute(f"""
                    WITH boxes AS ({_BOXES})
                    SELECT 1 FROM boxes WHERE lot_id=%s AND box_number=%s
                """, (order.lot_id, code.box_number))
                if not cur.fetchone():
                    raise ValueError("Box was not found in the lot register.")
                return code, order
            cur.execute(f"""
                WITH boxes AS ({_BOXES})
                SELECT lot_id,box_number FROM boxes WHERE scan_token=%s AND lot_id=ANY(%s)
            """, (token, [order.lot_id for order in orders.values()]))
            row = cur.fetchone()
            if not row:
                raise ValueError("Box scan token was not found.")
            order = next(o for o in orders.values() if o.lot_id == row[0])
            return BoxCode(order.order_code.upper(), row[1], order.total_boxes), order

    @property
    def records(self) -> list[InspectionRecord]:
        with self._connection() as conn, conn.cursor() as cur:
            orders = {order.lot_id: order for order in self._fetch_orders(conn).values()}
            cur.execute(f"""
                WITH boxes AS ({_BOXES})
                SELECT i.id,b.lot_id,b.box_number,creator.login,i.station_code,i.state,
                       coalesce((i.checkpoint->>'started_at')::timestamptz,
                                ev.first_image,i.submitted_at,s.selected_at),
                       i.machine_box_result,reviewer.login,i.review_note,i.reviewed_at,i.box_result,
                       ev.images,coalesce(stats.num_objects,0), coalesce(stats.ratios,'{{}}'::jsonb),
                       i.checkpoint->>'notes', submitted.details->'workstation_vlm_analysis',
                       submitted.details->'workstation_vlm_simulated', ev.demo, i.attempt_no,
                       i.coverage->>'confirmed', submitted.details->'view_zones',
                       submitted.details->>'manual_fallback_reason',
                       submitted.details->>'retryable_error', i.previous_id
                FROM agroscan.inspections i
                JOIN agroscan.sample_selections s ON s.id=i.selection_id
                JOIN boxes b ON b.id=s.box_id
                JOIN agroscan.users creator ON creator.id=i.inspector_id
                LEFT JOIN agroscan.users reviewer ON reviewer.id=i.reviewer_id
                LEFT JOIN LATERAL (
                    SELECT min(im.received_at) AS first_image,
                           bool_or(im.usage_context='demo') AS demo,
                           array_agg(im.id ORDER BY g.batch_no, im.is_count_image DESC, im.id) AS images
                    FROM agroscan.inspection_batches g
                    JOIN agroscan.inspection_images im ON im.batch_id=g.id
                    WHERE g.inspection_id=i.id
                ) ev ON true
                LEFT JOIN LATERAL (
                    SELECT max(denominator) AS num_objects,
                           jsonb_object_agg(code,machine_affected::numeric/nullif(denominator,0)) AS ratios
                    FROM agroscan.box_rule_counts WHERE inspection_id=i.id
                ) stats ON true
                LEFT JOIN agroscan.audit_logs submitted
                    ON submitted.target_type='inspection' AND submitted.target_key=i.id::text
                       AND submitted.action='inspection_submitted'
                WHERE b.lot_id=ANY(%s)
                ORDER BY 7 DESC,i.attempt_no DESC,i.id DESC
            """, (list(orders),))
            rows = cur.fetchall()
            cur.execute("""
                SELECT im.id, coalesce(im.captured_at,im.received_at), im.object_key, im.sha256,
                       im.width_px, im.height_px, im.source_kind, im.usage_context,
                       g.batch_no, im.is_count_image, coalesce(g.coverage_note, ''),
                       coalesce(im.annotated_key, '')
                FROM agroscan.inspection_images im
                JOIN agroscan.inspection_batches g ON g.id=im.batch_id
                WHERE im.id=ANY(%s)
            """, ([image for row in rows for image in (row[12] or [])],))
            images = {
                image_id: EvidenceImage(
                    _local(ts), False, key, digest, width, height,
                    source, context == "demo",
                    batch_no=batch_no, is_count_image=bool(is_count), coverage_note=cov_note,
                    annotated_key=annot_key or "",
                )
                for image_id, ts, key, digest, width, height, source, context, batch_no, is_count, cov_note, annot_key in cur.fetchall()
            }
            cur.execute("""
                SELECT a.target_key,a.id,a.occurred_at,a.action,u.login,u.role,u.can_review,
                       a.details->>'text'
                FROM agroscan.audit_logs a LEFT JOIN agroscan.users u ON u.id=a.actor_id
                WHERE a.target_type='inspection' AND a.target_key=ANY(%s)
                ORDER BY a.occurred_at,a.id
            """, ([str(row[0]) for row in rows],))
            events, notes_by_id = defaultdict(list), defaultdict(list)
            for key, event_id, ts, action, actor, role, can_review, message in cur.fetchall():
                label = "Reviewer" if can_review else (role or "system").title()
                if action == "review_note_added":
                    label = "Reviewer"
                    notes_by_id[key].append(AttributedNote(actor, label, message, _local(ts), str(event_id)))
                events[key].append(AuditEvent(action, actor or "System", label, _local(ts), message or ""))
        records = []
        known_zones = {zone.value: zone for zone in BoxZone}
        for row in rows:
            (identifier, lot_id, number, inspector, station, state, started, result,
             reviewer, notes, reviewed, verdict, image_ids, observed, ratios,
             inspection_notes, vlm_payload, vlm_simulated, demo, attempt, confirmed, zones,
             manual_fallback_reason, retryable_error, previous_id) = row
            order = orders[lot_id]
            session = InspectionSession(
                f"INS-{identifier}", BoxCode(order.order_code.upper(), number, order.total_boxes),
                order, inspector, station, _STATUS[state],
                notes=inspection_notes or "", started_at=_local(started),
            )
            result = result or {}
            evaluation = QualityAssessmentResult(
                _RECOMMENDATION.get(result.get("outcome"), AiRecommendation.NEEDS_REVIEW),
                self._extract_reasons(result),
                {key: float(ratio) for key, ratio in ratios.items() if ratio is not None},
                bool(demo),
            )
            decision = None
            if reviewed:
                outcome = {"conforming": ReviewerDecision.PASS, "nonconforming": ReviewerDecision.FAIL}
                decision = ReviewRecord(outcome.get(verdict, ReviewerDecision.RE_INSPECT),
                                        reviewer, notes or "", _local(reviewed))
            detection = DetectionResult(
                result.get("denominator", observed), result.get("class_counts", {}),
                float(result.get("mean_confidence", 0.0)), is_simulated=bool(demo),
            )
            try:
                vlm = parse_vlm_response(vlm_payload) if vlm_payload else None
            except VlmSchemaError:
                vlm = None
            if vlm:
                vlm.is_simulated = bool(vlm_simulated)
            evidence = [images[x] for x in image_ids or []]
            for image in evidence:
                tag = (zones or {}).get(image.relative_path)
                if tag in known_zones:
                    image.zone = known_zones[tag]
            records.append(InspectionRecord(
                session, evidence, detection, evaluation,
                deep_analysis=vlm, review=decision, version=attempt,
                whole_box_confirmed=confirmed == "true", audit_trail=events[str(identifier)],
                attributed_notes=notes_by_id[str(identifier)],
                manual_fallback_reason=manual_fallback_reason or "",
                retryable_error=retryable_error or None,
                previous_session_id=(f"INS-{previous_id}" if previous_id is not None else None),
            ))
        return records

    def records_for_box(self, box_code: BoxCode) -> list[InspectionRecord]:
        return [record for record in self.records if record.session.box_code == box_code]

    def box_versions(self, box_code: BoxCode) -> list[InspectionRecord]:
        return sorted(self.records_for_box(box_code), key=lambda record: record.session.started_at)

    def add_attributed_note(self, session_id: str, author: str, role: str, text: str) -> AttributedNote:
        message = text.strip()
        if not message:
            raise ValueError("Enter a review note.")
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                INSERT INTO agroscan.audit_logs (actor_id,action,target_type,target_key,details)
                SELECT u.id,'review_note_added','inspection',i.id::text,
                       jsonb_build_object('text',%s::text,'attempt_no',i.attempt_no)
                FROM agroscan.inspections i CROSS JOIN agroscan.users u
                WHERE i.id::text=%s AND u.login=%s AND u.active AND u.can_review
                RETURNING id, occurred_at
            """, (message, session_id.removeprefix("INS-"), author))
            row = cur.fetchone()
            if row is None:
                raise ValueError("An active Reviewer and an existing inspection are required.")
            return AttributedNote(author, Role.REVIEWER.value, message, _local(row[1]), str(row[0]))

    def _active_attempt(self, cur, order, box_code, inspector):
        cur.execute(f"""
            WITH boxes AS ({_BOXES})
            SELECT s.id, u.id, i.id, i.attempt_no, i.state,
                   (p.applicability->>'scope'='demo' OR sr.verification->>'scope'='demo') IS TRUE,
                   p.applicability
            FROM boxes b JOIN agroscan.lots l ON l.id=b.lot_id
            JOIN agroscan.current_selections s ON s.box_id=b.id
            JOIN agroscan.inspection_profiles p ON p.id=l.profile_id
            JOIN agroscan.sampling_rules sr ON sr.id=l.sampling_rule_id
            JOIN agroscan.users u ON u.login=%s AND u.active AND u.role IN ('inspector', 'admin')
            LEFT JOIN LATERAL (
                SELECT id,attempt_no,state FROM agroscan.inspections WHERE selection_id=s.id
                ORDER BY attempt_no DESC LIMIT 1
            ) i ON true
            WHERE l.id=%s AND b.box_number=%s AND l.declared_boxes=%s
        """, (inspector, order.lot_id, box_code.box_number, box_code.total_boxes))
        row = cur.fetchone()
        if row is None:
            cur.execute(
                "SELECT 1 FROM agroscan.users WHERE login=%s AND active AND role IN ('inspector', 'admin')",
                (inspector,),
            )
            if cur.fetchone() is None:
                raise ValueError("An active inspector or admin account is required.")
            cur.execute("""
                SELECT l.locked_at IS NOT NULL,
                       array(
                           SELECT nb.box_number
                           FROM agroscan.current_selections s
                           JOIN (SELECT id, row_number() OVER (ORDER BY box_code, id) AS box_number
                                 FROM agroscan.boxes WHERE lot_id = l.id) nb ON nb.id = s.box_id
                           ORDER BY nb.box_number
                       )
                FROM agroscan.lots l
                WHERE l.id=%s AND l.declared_boxes=%s
            """, (order.lot_id, box_code.total_boxes))
            lot_row = cur.fetchone()
            if lot_row is not None:
                locked, sampled = lot_row
                if not locked:
                    raise ValueError("[ERR_PLAN_NOT_LOCKED] The sampling plan for this lot is not locked yet.")
                width = max(2, len(str(box_code.total_boxes)))
                sampled_text = ", ".join(f"{n:0{width}d}" for n in (sampled or [])) or "none"
                raise ValueError(
                    f"[ERR_BOX_NOT_SAMPLED] Box {box_code.box_number:0{width}d}/{box_code.total_boxes:0{width}d} "
                    f"is not in the locked sample (sampled boxes: {sampled_text})."
                )
            raise ValueError("An active inspector and a box in the current sampling plan are required.")
        return row

    def create_session(self, box_code, order, inspector, station) -> InspectionSession:
        with self._connection() as conn, conn.cursor() as cur:
            _, _, _, _, state, demo, config = self._active_attempt(cur, order, box_code, inspector)
            if state and state != "reinspect":
                if state == "reviewed":
                    raise ValueError(
                        "[ERR_BOX_RESOLVED] This box already has a reviewed inspection; "
                        "a new attempt is allowed only after the Reviewer chooses Re-inspect."
                    )
                raise ValueError(
                    "[ERR_SESSION_ALREADY_OPEN] This box has a draft/submitted inspection "
                    "awaiting completion or review."
                )
            if not demo and not config.get("workstation_detector", {}).get("model_file"):
                raise ValueError("The assigned profile needs a configured detector.")
        return InspectionSession(f"RUN-{uuid4().hex}", box_code, order, inspector, station)

    @staticmethod
    def _group_evidence_batches(items: list[EvidenceImage]) -> list[tuple[int, list[EvidenceImage], EvidenceImage]]:
        by_batch: dict[int, list[EvidenceImage]] = defaultdict(list)
        for item in items:
            by_batch[max(1, int(getattr(item, "batch_no", 1) or 1))].append(item)
        grouped: list[tuple[int, list[EvidenceImage], EvidenceImage]] = []
        for seq_no, orig_no in enumerate(sorted(by_batch), start=1):
            batch_items = by_batch[orig_no]
            explicit = [im for im in batch_items if getattr(im, "is_count_image", False)]
            count_img = explicit[-1] if explicit else batch_items[-1]
            grouped.append((seq_no, batch_items, count_img))
        return grouped

    def _insert_batch_evidence(self, cur, inspection_id, items, scope, model, product, operation):
        grouped = self._group_evidence_batches(items)
        batch_ids: list[int] = []
        total_classes: Counter = Counter()
        weighted_conf_sum = 0.0
        total_units = 0

        for seq_no, batch_items, count in grouped:
            cov_note = next((im.coverage_note for im in reversed(batch_items) if im.coverage_note), None)
            cur.execute("""
                INSERT INTO agroscan.inspection_batches (inspection_id,batch_no,coverage_note)
                VALUES (%s,%s,%s) RETURNING id
            """, (inspection_id, seq_no, cov_note))
            batch = cur.fetchone()[0]
            batch_ids.append(batch)

            storage_mode = resolve_storage_backend()
            minio_client = (
                MinioEvidenceClient(resolve_minio_config())
                if (storage_mode == "minio" and scope != "demo")
                else None
            )
            count_image_id = None
            for image in batch_items:
                is_cnt = image is count
                if minio_client is not None and not image.demo_image:
                    if not (image.relative_path or "").strip():
                        raise MinioStorageError("Cannot submit inspection without a persisted MinIO object_key.")
                    if not minio_client.object_exists(image.relative_path):
                        raise MinioStorageError(
                            f"MinIO evidence object missing before DB submission: {image.relative_path}"
                        )
                annot_val = (image.annotated_key or "").strip() or None
                cur.execute("""
                    INSERT INTO agroscan.inspection_images
                        (batch_id,is_count_image,object_key,sha256,width_px,height_px,captured_at,
                         annotated_key,source_kind,usage_context)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
                """, (batch, is_cnt, image.relative_path, image.sha256, image.width_px,
                      image.height_px, image.captured_at.astimezone(), annot_val, image.source_kind, scope))
                image_id = cur.fetchone()[0]
                if is_cnt:
                    count_image_id = image_id

            trusted = count.model_file == model and bool(model)
            batch_classes = Counter(unit.label for unit in count.units)
            batch_conf = sum(unit.confidence for unit in count.units) / len(count.units)
            total_classes.update(batch_classes)
            weighted_conf_sum += sum(unit.confidence for unit in count.units)
            total_units += len(count.units)

            exec_id = f"{operation}-detector" if len(grouped) == 1 else f"{operation}-detector-b{seq_no}"
            cur.execute("""
                INSERT INTO agroscan.audit_logs (action,target_type,target_key,details)
                VALUES ('inference_result','image',%s,%s)
            """, (str(count_image_id), Json({
                "inspection_id": inspection_id, "execution_id": exec_id,
                "image_sha256": count.sha256, "stage": "detector", "model_version": count.model_file,
                "prompt_version": None, "predicted_label": None, "route": "workstation_onnx",
                "explanation_en": "Object detector executed on the count image.",
                "confidence": batch_conf, "ocr": {"readability": "not_applicable"},
                "schema_version": "1", "validation": "valid", "error": None,
            })))
            observations = []
            for index, unit in enumerate(count.units, 1):
                findings = []
                for rule in product.criteria:
                    if trusted and unit.confidence >= product.min_confidence:
                        assessment = "present" if unit.label == rule.defect_class else "absent"
                    else:
                        assessment = "uncertain"
                    findings.append({
                        "code": rule.defect_class, "assessment": assessment,
                        "detail": f"Detector class: {unit.label}, confidence: {unit.confidence:.3f}.",
                    })
                if any(f["assessment"] == "present" for f in findings):
                    warning = "red"
                elif any(f["assessment"] == "uncertain" for f in findings):
                    warning = "yellow"
                else:
                    warning = "green"
                observations.append((
                    batch, count_image_id, index, unit.x, unit.y, unit.width, unit.height, Json(findings), warning,
                ))
            cur.executemany("""
                INSERT INTO agroscan.observed_products
                    (batch_id,count_image_id,unit_no,x,y,width,height,ai_findings,warning)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, observations)

        mean_conf = (weighted_conf_sum / total_units) if total_units else 0.0
        return sorted(batch_ids), dict(total_classes), mean_conf, total_units

    @staticmethod
    def _extract_reasons(result: dict) -> list[str]:
        """Return stored assessment reasons, or derive concise fallbacks from DB fields."""
        stored = [str(r).strip() for r in (result.get("reasons") or []) if str(r).strip()]
        if stored:
            return stored
        fallback: list[str] = []
        for ex in result.get("exclusions") or []:
            if ex.get("present"):
                fallback.append(f"Critical defect detected: {ex.get('code', 'unknown')}.")
        for comp in result.get("comparisons") or []:
            ratio = float(comp.get("ratio", 0.0))
            limit = float(comp.get("limit_ratio", 0.0))
            op = comp.get("operator", "gt")
            exceeded = ratio > limit if op == "gt" else ratio >= limit
            if exceeded:
                fallback.append(
                    f"{str(comp.get('code', 'defect')).capitalize()} ratio {ratio:.0%} exceeds limit {limit:.0%}."
                )
        if not fallback:
            outcome = result.get("outcome")
            if outcome == "conforming":
                fallback.append("All defect ratios are within limits.")
            elif outcome == "needs_review":
                fallback.append("Uncertain model findings require human review.")
        return fallback

    @staticmethod
    def _machine_result(
        cur,
        inspection_id,
        classes,
        confidence,
        denominator,
        too_few,
        *,
        min_confidence: float = 0.0,
        min_objects: int = 1,
    ):
        cur.execute("""
            SELECT code,rule_type,operator,limit_ratio,machine_affected,
                   CASE WHEN rule_type='exclusion' THEN machine_affected>0
                        WHEN operator='gt' THEN machine_affected>limit_ratio*denominator
                        ELSE machine_affected>=limit_ratio*denominator END
            FROM agroscan.box_rule_counts WHERE inspection_id=%s ORDER BY code
        """, (inspection_id,))
        comparisons, exclusions, reasons = [], [], []
        violated = False
        for code, rule_type, operator, limit, affected, exceeds in cur.fetchall():
            exceeds_bool = bool(exceeds)
            violated |= exceeds_bool
            if rule_type == "exclusion":
                exclusions.append({"code": code, "present": exceeds_bool})
                if exceeds_bool:
                    reasons.append(f"Critical defect detected: {code} ({affected}).")
            else:
                ratio = affected / denominator if denominator else 0.0
                comparisons.append({
                    "code": code, "affected": affected, "operator": operator,
                    "limit_ratio": float(limit), "ratio": ratio,
                })
                if exceeds_bool:
                    reasons.append(
                        f"{code.capitalize()} ratio {ratio:.0%} exceeds limit {float(limit):.0%}."
                    )
        cur.execute("""
            SELECT EXISTS (
                SELECT FROM agroscan.inspection_batches g
                JOIN agroscan.observed_products o ON o.batch_id = g.id
                WHERE g.inspection_id = %s AND o.counted AND (
                    o.ai_findings @> '[{"assessment":"uncertain"}]'
                    OR jsonb_array_length(o.ai_findings) <> (
                        SELECT count(*) FROM agroscan.box_rule_counts r
                        WHERE r.inspection_id = %s
                    )
                )
            )
        """, (inspection_id, inspection_id))
        unresolved = bool(cur.fetchone()[0])
        low_conf = float(confidence) < float(min_confidence)

        if violated and not too_few:
            outcome = "nonconforming"
        elif too_few:
            outcome = "needs_review"
            reasons.append(f"Only {denominator} objects detected (minimum {min_objects}).")
        elif low_conf:
            outcome = "needs_review"
            reasons.append(
                f"Detection confidence {float(confidence):.0%} is below {float(min_confidence):.0%}."
            )
        elif unresolved:
            outcome = "needs_review"
            reasons.append("Uncertain model findings require human review.")
        else:
            outcome = "conforming"
            reasons.append("All defect ratios are within limits.")

        return {
            "class_counts": classes, "denominator": denominator, "mean_confidence": confidence,
            "comparisons": comparisons, "exclusions": exclusions,
            "outcome": outcome, "reasons": reasons,
        }

    def submit_for_review(self, record: InspectionRecord, *, coverage_confirmed=False) -> None:
        items, session = record.evidence, record.session
        if session.status == SessionStatus.PENDING_REVIEW:
            return
        grouped = self._group_evidence_batches(items) if items else []
        if not coverage_confirmed or not grouped or any(not c.units for _, _, c in grouped):
            raise ValueError("Confirm whole-box coverage and capture a count image with detected objects.")
        if any(image.width_px <= 0 or image.height_px <= 0 or not verify_evidence_integrity(image)
               for image in items):
            raise ValueError("Every original image must be saved and match its recorded SHA-256.")
        with self._connection() as conn, conn.cursor() as cur:
            # Lock the lot before re-reading the current selection and latest attempt.
            cur.execute("SELECT id FROM agroscan.lots WHERE id=%s FOR UPDATE", (session.order.lot_id,))
            selection, actor, previous, attempt_no, state, demo, config = self._active_attempt(
                cur, session.order, session.box_code, session.inspector,
            )
            cur.execute("""
                SELECT id, machine_box_result FROM agroscan.inspections
                WHERE selection_id=%s AND checkpoint->>'operation_id'=%s AND state='submitted'
            """, (selection, session.session_id))
            saved = cur.fetchone()
            if saved:
                inspection_id, result = saved
            else:
                if state and state != "reinspect":
                    raise ValueError("The current sample already has an open or resolved inspection.")
                expected_model = config.get("workstation_detector", {}).get("model_file")
                if not demo and (any(image.demo_image for image in items) or not expected_model
                                 or any(c.model_file != expected_model for _, _, c in grouped)):
                    raise ValueError("Operational inspections require original evidence and the assigned detector.")
                detector = grouped[-1][2].model_file
                if any(not c.model_file for _, _, c in grouped):
                    raise ValueError("A real detector execution is required on the count image.")
                checkpoint = {
                    "phase": "submitted", "operation_id": session.session_id,
                    "started_at": session.started_at.astimezone().isoformat(), "notes": session.notes,
                    "last_successful_stage": "rule_evaluation",
                }
                cur.execute("""
                    INSERT INTO agroscan.inspections
                        (selection_id,previous_id,inspector_id,attempt_no,station_code,ai_versions,checkpoint)
                    VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id
                """, (selection, previous, actor, (attempt_no or 0) + 1, session.station,
                      Json({"detector": detector, "evaluation": "workstation-v1.2"}), Json(checkpoint)))
                inspection_id = cur.fetchone()[0]
                batch_ids, classes, confidence, denominator = self._insert_batch_evidence(
                    cur, inspection_id, items, "demo" if demo else "operational", expected_model,
                    session.product, session.session_id,
                )
                result = self._machine_result(
                    cur, inspection_id, classes, confidence, denominator,
                    denominator < session.product.min_objects,
                    min_confidence=session.product.min_confidence,
                    min_objects=session.product.min_objects,
                )
                cur.execute("SELECT clock_timestamp()")
                submitted = cur.fetchone()[0]
                coverage = {
                    "confirmed": True, "inspector_id": actor, "confirmed_at": submitted.isoformat(),
                    "batch_ids": batch_ids,
                }
                cur.execute("""
                    UPDATE agroscan.inspections
                    SET state='submitted',submitted_at=%s,coverage=%s,machine_box_result=%s
                    WHERE id=%s
                """, (submitted, Json(coverage), Json(result), inspection_id))
                details = {"operation_id": session.session_id, "view_zones": {
                    im.relative_path: im.zone.value for im in items if im.zone is not None
                }}
                if record.deep_analysis:
                    details["workstation_vlm_analysis"] = record.deep_analysis.to_dict()
                    details["workstation_vlm_simulated"] = record.deep_analysis.is_simulated
                if record.manual_fallback_reason.strip():
                    details["manual_fallback_reason"] = record.manual_fallback_reason.strip()
                if record.retryable_error:
                    details["retryable_error"] = str(record.retryable_error)
                cur.execute("""
                    INSERT INTO agroscan.audit_logs (actor_id,action,target_type,target_key,details,occurred_at)
                    VALUES (%s,'inspection_submitted','inspection',%s,%s,%s)
                """, (actor, str(inspection_id), Json(details), submitted))
        session.session_id = f"INS-{inspection_id}"
        session.status = SessionStatus.PENDING_REVIEW
        record.whole_box_confirmed = True
        record.assessment.recommendation = _RECOMMENDATION.get(
            result["outcome"], AiRecommendation.NEEDS_REVIEW,
        )
        record.assessment.reasons = self._extract_reasons(result)

    def apply_review(self, record: InspectionRecord, review: ReviewRecord) -> None:
        if not review.notes.strip():
            raise ValueError("Enter a reason for this review.")
        result = {ReviewerDecision.PASS: "conforming", ReviewerDecision.FAIL: "nonconforming"}
        box_result = result.get(review.decision)
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                UPDATE agroscan.inspections i
                SET state=%s, reviewer_id=u.id, reviewed_at=clock_timestamp(), box_result=%s, review_note=%s
                FROM agroscan.users u
                WHERE i.id=%s AND i.state='submitted' AND u.login=%s AND u.active AND u.can_review
                RETURNING i.reviewed_at,u.id,i.id,i.attempt_no
            """, ("reviewed" if box_result else "reinspect", box_result, review.notes.strip(),
                  int(record.session_id.removeprefix("INS-")), review.reviewer))
            row = cur.fetchone()
            if not row:
                raise ValueError("The attempt is no longer pending or this reviewer is unauthorized.")
            cur.execute("""
                INSERT INTO agroscan.audit_logs (actor_id,action,target_type,target_key,details,occurred_at)
                VALUES (%s,'inspection_reviewed','inspection',%s,%s,%s)
            """, (row[1], str(row[2]), Json({"decision": review.decision.value, "text": review.notes.strip(),
                                           "attempt_no": row[3]}), row[0]))
            if box_result is not None:
                cur.execute("SELECT selection_id FROM agroscan.inspections WHERE id=%s", (row[2],))
                sel_row = cur.fetchone()
                if sel_row:
                    cur.execute("""
                        INSERT INTO agroscan.audit_logs (actor_id,action,target_type,target_key,details,occurred_at)
                        VALUES (%s,'attempt_selected','selection',%s,%s,%s)
                    """, (
                        row[1],
                        str(sel_row[0]),
                        Json({"inspection_id": row[2], "reason": review.notes.strip()}),
                        row[0],
                    ))
        review.reviewed_at = _local(row[0])
        record.review = review
        record.session.status = SessionStatus.COMPLETED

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
        """Record an explicit ``attempt_selected`` audit decision for a box selection."""
        clean_reason = (reason or "").strip()
        if not clean_reason:
            raise ValueError("A non-empty reason is required when selecting an authoritative attempt.")
        insp_id = int(str(session_id).removeprefix("INS-"))
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM agroscan.users WHERE login=%s AND active AND can_review",
                (reviewer_login,),
            )
            u_row = cur.fetchone()
            if not u_row:
                raise ValueError("An active Reviewer is required to select an authoritative attempt.")
            cur.execute("SELECT selection_id FROM agroscan.inspections WHERE id=%s", (insp_id,))
            i_row = cur.fetchone()
            if not i_row:
                raise ValueError(f"Attempt {session_id} was not found.")
            try:
                cur.execute("""
                    INSERT INTO agroscan.audit_logs (actor_id,action,target_type,target_key,details)
                    VALUES (%s,'attempt_selected','selection',%s,%s)
                    RETURNING occurred_at
                """, (u_row[0], str(i_row[0]), Json({"inspection_id": insp_id, "reason": clean_reason})))
                ts = cur.fetchone()[0]
            except psycopg2.Error as exc:
                raise ValueError(exc.diag.message_primary or str(exc)) from exc
        return {
            "session_id": f"INS-{insp_id}",
            "reviewer": reviewer_login,
            "reason": clean_reason,
            "selected_at": _local(ts),
        }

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
        """Bind a Reviewer's individual X.509 test certificate fingerprint via Admin audit event."""
        fingerprint = compute_sha256_bytes(certificate_der)
        vf = (valid_from if valid_from.tzinfo else valid_from.replace(tzinfo=timezone.utc)).isoformat()
        vu = (valid_until if valid_until.tzinfo else valid_until.replace(tzinfo=timezone.utc)).isoformat()
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM agroscan.users WHERE login=%s AND role='admin' AND active", (admin_login,))
            a_row = cur.fetchone()
            if not a_row:
                raise ValueError("Certificate binding requires an active Admin.")
            cur.execute("SELECT id FROM agroscan.users WHERE login=%s AND can_review AND active", (reviewer_login,))
            r_row = cur.fetchone()
            if not r_row:
                raise ValueError("Certificate binding requires an active Reviewer.")
            try:
                cur.execute("""
                    INSERT INTO agroscan.audit_logs (actor_id,action,target_type,target_key,details)
                    VALUES (%s,'certificate_binding','user',%s,%s)
                """, (
                    a_row[0],
                    str(r_row[0]),
                    Json({
                        "fingerprint": fingerprint,
                        "status": status,
                        "valid_from": vf,
                        "valid_until": vu,
                        "usage": "demonstration only",
                    }),
                ))
            except psycopg2.Error as exc:
                raise ValueError(exc.diag.message_primary or str(exc)) from exc
        return fingerprint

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
        """Sign and verify a canonical DB v1.2 lot decision manifest in one atomic transaction."""
        clean_outcome = (outcome or "").strip().lower()
        if clean_outcome not in ("approve", "reject"):
            raise ValueError("Lot decision outcome must be 'approve' or 'reject'.")
        clean_reason = (reason or "").strip()
        if not clean_reason:
            raise ValueError("A non-empty reason is required to sign a final lot decision.")

        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM agroscan.users WHERE login=%s AND active AND can_review",
                (reviewer_login,),
            )
            u_row = cur.fetchone()
            if not u_row:
                raise ValueError("Finalization requires an active Reviewer.")
            signer_id = u_row[0]

            target_order = order_code.strip().upper()
            target_lot = lot_code.strip().upper() if lot_code else None
            if target_lot is None and ":" in target_order:
                target_order, target_lot = target_order.split(":", 1)

            cur.execute("""
                SELECT l.id, o.order_code, l.lot_code
                FROM agroscan.lots l
                JOIN agroscan.orders o ON o.id = l.order_id
                WHERE upper(o.order_code) = %s
                  AND (%s::text IS NULL OR upper(l.lot_code) = %s)
                ORDER BY l.id
                LIMIT 1
            """, (target_order, target_lot, target_lot))
            lot_row = cur.fetchone()
            if not lot_row:
                raise ValueError(f"Lot for order {order_code} was not found.")
            lot_id = lot_row[0]

            cur.execute(
                "SELECT coalesce(max(version), 0) + 1 FROM agroscan.lot_decisions WHERE lot_id=%s",
                (lot_id,),
            )
            next_version = int(cur.fetchone()[0])

            try:
                cur.execute(
                    "SELECT agroscan.decision_payload(%s,%s,%s,%s,%s)::text",
                    (lot_id, signer_id, next_version, clean_outcome, clean_reason),
                )
                payload_text = cur.fetchone()[0]
            except psycopg2.Error as exc:
                raise ValueError(exc.diag.message_primary or str(exc)) from exc

            manifest_bytes = payload_text.encode("utf-8")
            signature = sign_manifest_rsa_pss(manifest_bytes, private_key_pem)
            if tamper_signature:
                signature = bytes([signature[0] ^ 0xFF]) + signature[1:]

            cert_fp = compute_sha256_bytes(certificate_der)
            cur.execute("SELECT clock_timestamp()")
            signed_at = cur.fetchone()[0]

            ver = verify_signed_decision(
                manifest_bytes,
                signature,
                certificate_der,
                expected_fingerprint=cert_fp,
                check_time=signed_at,
            )
            if not ver.valid:
                raise ValueError(f"Signature verification failed: {ver.error}")

            try:
                cur.execute("""
                    INSERT INTO agroscan.lot_decisions
                        (lot_id, reviewer_id, version, outcome, reason, manifest_bytes, signature, certificate_der, signed_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    RETURNING id
                """, (
                    lot_id, signer_id, next_version, clean_outcome, clean_reason,
                    psycopg2.Binary(manifest_bytes), psycopg2.Binary(signature),
                    psycopg2.Binary(certificate_der), signed_at,
                ))
                decision_id = int(cur.fetchone()[0])
                cur.execute("""
                    INSERT INTO agroscan.audit_logs (actor_id,action,target_type,target_key,details,occurred_at)
                    VALUES (%s,'signature_verified','decision',%s,%s,%s)
                """, (
                    signer_id,
                    str(decision_id),
                    Json({
                        "verifier": "AgroScan Desktop / Python cryptography",
                        "success": True,
                        "algorithm": SIGNING_ALGORITHM,
                        "fingerprint": cert_fp,
                        "manifest_sha256": ver.manifest_sha256,
                        "signature_sha256": ver.signature_sha256,
                        "scope": "demo",
                    }),
                    signed_at,
                ))
            except psycopg2.Error as exc:
                raise ValueError(exc.diag.message_primary or str(exc)) from exc

        decisions = self.list_lot_decisions(order_code=lot_row[1], lot_code=lot_row[2])
        for dec in decisions:
            if dec.decision_id == decision_id:
                return dec
        raise ValueError("Signed lot decision could not be reloaded.")

    def list_lot_decisions(
        self,
        *,
        order_code: Optional[str] = None,
        lot_code: Optional[str] = None,
    ) -> list[LotDecisionRecord]:
        """Return signed lot decisions with live cryptographic verification status."""
        o_filter = order_code.strip().upper() if order_code else None
        l_filter = lot_code.strip().upper() if lot_code else None
        if l_filter is None and o_filter and ":" in o_filter:
            o_filter, l_filter = o_filter.split(":", 1)

        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT d.id, d.lot_id, o.order_code, l.lot_code, d.version, u.login,
                       d.outcome, d.reason, d.signed_at,
                       d.manifest_bytes, d.signature, d.certificate_der,
                       p.code, p.name, coalesce(o.supplier, ''), l.declared_boxes,
                       exists(
                           SELECT 1 FROM agroscan.audit_logs a
                           WHERE a.action = 'signature_verified'
                             AND a.target_type = 'decision'
                             AND a.target_key = d.id::text
                             AND (a.details->>'success')::boolean IS TRUE
                       ) AS audit_verified
                FROM agroscan.lot_decisions d
                JOIN agroscan.lots l ON l.id = d.lot_id
                JOIN agroscan.orders o ON o.id = l.order_id
                JOIN agroscan.inspection_profiles f ON f.id = l.profile_id
                JOIN agroscan.products p ON p.id = f.product_id
                JOIN agroscan.users u ON u.id = d.reviewer_id
                WHERE (%s::text IS NULL OR upper(o.order_code) = %s)
                  AND (%s::text IS NULL OR upper(l.lot_code) = %s)
                ORDER BY d.signed_at DESC, d.id DESC
            """, (o_filter, o_filter, l_filter, l_filter))
            rows = cur.fetchall()

        results: list[LotDecisionRecord] = []
        for (
            d_id, lot_id, o_code, l_code, d_ver, signer_login,
            out_val, reason_txt, s_at, m_bytes, sig_bytes, cert_bytes,
            p_code, p_name, supplier, declared_boxes, audit_verified,
        ) in rows:
            raw_manifest = bytes(m_bytes)
            raw_sig = bytes(sig_bytes)
            raw_cert = bytes(cert_bytes)
            try:
                m_dict = json.loads(raw_manifest.decode("utf-8"))
            except Exception:
                m_dict = {}
            ver = verify_signed_decision(raw_manifest, raw_sig, raw_cert, check_time=s_at)
            slots = m_dict.get("slots") or []
            box_ids = [str(s.get("box_id", "")) for s in slots if isinstance(s, dict)]
            demo_flag = (
                (m_dict.get("criteria") or {}).get("applicability", {}).get("scope") == "demo"
                if isinstance(m_dict.get("criteria"), dict)
                else False
            )
            results.append(
                LotDecisionRecord(
                    decision_id=int(d_id),
                    lot_id=int(lot_id),
                    order_code=o_code,
                    lot_code=l_code,
                    version=int(d_ver),
                    signer=signer_login,
                    outcome=out_val,
                    recommendation=str(m_dict.get("recommendation") or "—"),
                    reason=reason_txt,
                    override_reason=str(m_dict.get("override_reason") or ""),
                    product_code=p_code,
                    product_name=p_name,
                    supplier=supplier,
                    declared_boxes=int(declared_boxes),
                    plan_version=int(m_dict.get("plan_version") or 1),
                    sample_n=len(slots),
                    defective_d=int(m_dict.get("d") or 0),
                    ac=int(m_dict.get("Ac") or 0),
                    re=int(m_dict.get("Re") or 1),
                    box_ids=box_ids,
                    manifest_bytes=raw_manifest,
                    manifest_sha256=ver.manifest_sha256,
                    signature=raw_sig,
                    signature_sha256=ver.signature_sha256,
                    certificate_der=raw_cert,
                    certificate_fingerprint=ver.fingerprint_sha256,
                    signed_at=_local(s_at),
                    verified=bool(ver.valid and audit_verified),
                    verification_detail=(
                        "Verified (RSA-PSS/SHA-256)"
                        if (ver.valid and audit_verified)
                        else (ver.error or "Missing signature_verified audit event")
                    ),
                    is_test_certificate=ver.is_test_certificate,
                    demo_provenance=bool(demo_flag),
                    manifest_dict=m_dict if isinstance(m_dict, dict) else {},
                )
            )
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

    @property
    def export_history(self) -> list[tuple[datetime, str, str, str]]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT occurred_at,details->>'format',details->>'path',details->>'filter'
                FROM agroscan.audit_logs WHERE action='workstation_export' ORDER BY id DESC
            """)
            return [(_local(ts), fmt, path, filters) for ts, fmt, path, filters in cur.fetchall()]

    @property
    def export_audit_entries(self) -> list[ExportAuditEntry]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT a.occurred_at, coalesce(u.login, a.details->>'exporter', 'system'),
                       a.details->>'format', a.details->>'path', a.details->>'filter',
                       coalesce(a.details->>'version', 'v1.2'),
                       coalesce(a.details->>'file_sha256', ''),
                       coalesce(a.details->>'lot_code', '')
                FROM agroscan.audit_logs a
                LEFT JOIN agroscan.users u ON u.id = a.actor_id
                WHERE a.action = 'workstation_export'
                ORDER BY a.id DESC
            """)
            return [
                ExportAuditEntry(
                    exported_at=_local(ts),
                    fmt=fmt or "",
                    file_path=path or "",
                    filter_summary=flt or "",
                    exporter=exporter or "system",
                    version=ver or "v1.2",
                    file_sha256=sha or "",
                    lot_code=lot_c or "",
                    status="success",
                )
                for ts, exporter, fmt, path, flt, ver, sha, lot_c in cur.fetchall()
            ]

    @property
    def export_error_entries(self) -> list[ExportAuditEntry]:
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT a.occurred_at, coalesce(u.login, a.details->>'exporter', 'system'),
                       a.details->>'format', a.details->>'filter',
                       coalesce(a.details->>'version', 'v1.2'),
                       coalesce(a.details->>'lot_code', ''),
                       coalesce(a.details->>'error', '')
                FROM agroscan.audit_logs a
                LEFT JOIN agroscan.users u ON u.id = a.actor_id
                WHERE a.action = 'workstation_export_failed'
                ORDER BY a.id DESC
            """)
            return [
                ExportAuditEntry(
                    exported_at=_local(ts),
                    fmt=fmt or "",
                    file_path="",
                    filter_summary=flt or "",
                    exporter=exporter or "system",
                    version=ver or "v1.2",
                    file_sha256="",
                    lot_code=lot_c or "",
                    status="failed",
                    error=err or "",
                )
                for ts, exporter, fmt, flt, ver, lot_c, err in cur.fetchall()
            ]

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
        with self._connection() as conn, conn.cursor() as cur:
            actor_id = None
            if exporter and exporter != "system":
                cur.execute("SELECT id FROM agroscan.users WHERE login=%s", (exporter,))
                row = cur.fetchone()
                actor_id = row[0] if row else None
            cur.execute("""
                INSERT INTO agroscan.audit_logs (actor_id,action,target_type,target_key,details)
                VALUES (%s,'workstation_export','export',%s,%s)
                RETURNING occurred_at
            """, (
                actor_id,
                file_path,
                Json({
                    "format": fmt,
                    "path": file_path,
                    "filter": filter_summary,
                    "exporter": exporter or "system",
                    "version": version or "v1.2",
                    "file_sha256": file_sha256,
                    "lot_code": lot_code,
                    "status": "success",
                }),
            ))
            ts = cur.fetchone()[0]
        return ExportAuditEntry(
            exported_at=_local(ts),
            fmt=fmt,
            file_path=file_path,
            filter_summary=filter_summary,
            exporter=exporter or "system",
            version=version or "v1.2",
            file_sha256=file_sha256,
            lot_code=lot_code,
            status="success",
        )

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
        with self._connection() as conn, conn.cursor() as cur:
            actor_id = None
            if exporter and exporter != "system":
                cur.execute("SELECT id FROM agroscan.users WHERE login=%s", (exporter,))
                row = cur.fetchone()
                actor_id = row[0] if row else None
            cur.execute("""
                INSERT INTO agroscan.audit_logs (actor_id,action,target_type,target_key,details)
                VALUES (%s,'workstation_export_failed','export',%s,%s)
                RETURNING occurred_at
            """, (
                actor_id,
                lot_code or fmt,
                Json({
                    "format": fmt,
                    "filter": filter_summary,
                    "exporter": exporter or "system",
                    "version": version or "v1.2",
                    "lot_code": lot_code,
                    "error": str(error_message),
                    "status": "failed",
                }),
            ))
            ts = cur.fetchone()[0]
        return ExportAuditEntry(
            exported_at=_local(ts),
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
        """Count each active sample slot once, using its latest inspection attempt."""
        with self._connection() as conn, conn.cursor() as cur:
            orders = self._fetch_orders(conn)
            cur.execute("""
                SELECT b.lot_id, count(*),
                       count(*) FILTER (WHERE i.state='reviewed' AND i.box_result='conforming'),
                       count(*) FILTER (WHERE i.state='reviewed' AND i.box_result='nonconforming'),
                       count(*) FILTER (WHERE i.state IN ('submitted','reinspect')),
                       count(*) FILTER (WHERE i.state='reinspect'),
                       count(*) FILTER (WHERE i.state='draft')
                FROM agroscan.current_selections s JOIN agroscan.boxes b ON b.id=s.box_id
                LEFT JOIN LATERAL (
                    SELECT state,box_result FROM agroscan.inspections WHERE selection_id=s.id
                    ORDER BY attempt_no DESC LIMIT 1
                ) i ON true
                GROUP BY b.lot_id
            """)
            counts = {lot: values for lot, *values in cur.fetchall()}
        result = []
        target_code = product_code.strip().upper() if product_code else None
        for order in orders.values():
            if target_code and order.product.code.upper() != target_code:
                continue
            total, passed, failed, pending, reinspect, draft = counts.get(order.lot_id, (0, 0, 0, 0, 0, 0))
            result.append(OrderSummary(
                order, passed, failed, pending, total - passed - failed - pending,
                reinspect, required_boxes=total, in_progress=draft,
            ))
        return result

    def report_snapshot(
        self,
        product_code: Optional[str] = None,
        start: Optional[date] = None,
        end: Optional[date] = None,
    ) -> DatabaseReportSnapshot:
        """Query all 15 base tables and 3 views of agroscan v1.2 for Reports, PDF, and Excel."""
        target_prod = product_code.strip().upper() if product_code else None
        schema_objects = [
            ("users", "BASE TABLE", "Workstation accounts & reviewer privileges (RBAC)"),
            ("products", "BASE TABLE", "Agricultural & aquatic product catalog"),
            ("inspection_profiles", "BASE TABLE", "Versioned product profiles & detector settings"),
            ("quality_rules", "BASE TABLE", "Defect ratio & zero-tolerance exclusion rules"),
            ("sampling_rules", "BASE TABLE", "Verified AQL lot sampling lookup cells (n, Ac, Re)"),
            ("orders", "BASE TABLE", "Imported purchase/shipment orders"),
            ("lots", "BASE TABLE", "Shipment lots, declared boxes & locked sampling plans"),
            ("boxes", "BASE TABLE", "Physical box register & UUID scan tokens"),
            ("sample_selections", "BASE TABLE", "Sampled box slots & authorized replacements"),
            ("inspections", "BASE TABLE", "Versioned inspection attempts & Maker-Checker reviews"),
            ("inspection_batches", "BASE TABLE", "Physical sub-batches per inspection attempt"),
            ("inspection_images", "BASE TABLE", "Immutable original & count images with SHA-256"),
            ("observed_products", "BASE TABLE", "Detected physical units & per-rule AI/review findings"),
            ("lot_decisions", "BASE TABLE", "RSA-PSS/SHA-256 signed lot manifests & outcomes"),
            ("audit_logs", "BASE TABLE", "Immutable chronological audit & provenance log"),
            ("current_selections", "VIEW", "Active non-replaced sample slots for latest plan revision"),
            ("latest_lot_decisions", "VIEW", "Most recent signed lot decision per lot"),
            ("box_rule_counts", "VIEW", "Distinct counted units & rule violations per inspection"),
        ]

        with self._connection() as conn, conn.cursor() as cur:
            # 1. Exact counts across all 15 base tables and 3 views
            union_sql = " UNION ALL ".join(
                f"SELECT {idx} AS ord, '{name}' AS obj_name, (SELECT count(*) FROM agroscan.{name}) AS cnt"
                for idx, (name, _, _) in enumerate(schema_objects)
            )
            cur.execute(f"SELECT ord, cnt FROM ({union_sql}) q ORDER BY ord")
            raw_counts = {ord_idx: int(cnt) for ord_idx, cnt in cur.fetchall()}
            table_counts = [
                (name, kind, raw_counts.get(idx, 0), desc)
                for idx, (name, kind, desc) in enumerate(schema_objects)
            ]

            # 2. Lots + Orders + Sampling Rules + Current Selections + Latest Lot Decisions
            cur.execute("""
                SELECT l.id, o.order_code, l.lot_code, coalesce(l.container_ref, ''),
                       upper(p.code), p.name, p.category, coalesce(o.supplier, ''), coalesce(o.customer, ''),
                       l.declared_boxes, l.locked_at,
                       (l.plan_snapshot->>'active_version')::int,
                       sr.edition, sr.level_code, sr.aql, sr.sample_n, sr.ac, sr.re,
                       coalesce(slot_stats.active_slots, 0),
                       coalesce(slot_stats.passed_slots, 0),
                       coalesce(slot_stats.failed_slots, 0),
                       coalesce(slot_stats.pending_slots, 0),
                       coalesce(slot_stats.reinspect_slots, 0),
                       coalesce(slot_stats.draft_slots, 0),
                       coalesce(att_stats.total_attempts, 0),
                       d.version, d.outcome, d.signed_at, signer.login,
                       convert_from(d.manifest_bytes, 'UTF8')::jsonb
                FROM agroscan.lots l
                JOIN agroscan.orders o ON o.id = l.order_id
                JOIN agroscan.inspection_profiles ip ON ip.id = l.profile_id
                JOIN agroscan.products p ON p.id = ip.product_id
                LEFT JOIN agroscan.sampling_rules sr ON sr.id = l.sampling_rule_id
                LEFT JOIN LATERAL (
                    SELECT count(*) AS active_slots,
                           count(*) FILTER (WHERE i.state='reviewed' AND i.box_result='conforming') AS passed_slots,
                           count(*) FILTER (WHERE i.state='reviewed' AND i.box_result='nonconforming') AS failed_slots,
                           count(*) FILTER (WHERE i.state='submitted') AS pending_slots,
                           count(*) FILTER (WHERE i.state='reinspect') AS reinspect_slots,
                           count(*) FILTER (WHERE i.state='draft') AS draft_slots
                    FROM agroscan.current_selections cs
                    JOIN agroscan.boxes b ON b.id = cs.box_id
                    LEFT JOIN LATERAL (
                        SELECT state, box_result FROM agroscan.inspections
                        WHERE selection_id = cs.id ORDER BY attempt_no DESC LIMIT 1
                    ) i ON true
                    WHERE b.lot_id = l.id
                ) slot_stats ON true
                LEFT JOIN LATERAL (
                    SELECT count(*) AS total_attempts
                    FROM agroscan.inspections i2
                    JOIN agroscan.sample_selections s2 ON s2.id = i2.selection_id
                    JOIN agroscan.boxes b2 ON b2.id = s2.box_id
                    WHERE b2.lot_id = l.id
                ) att_stats ON true
                LEFT JOIN agroscan.latest_lot_decisions d ON d.lot_id = l.id
                LEFT JOIN agroscan.users signer ON signer.id = d.reviewer_id
                ORDER BY o.order_code, l.lot_code
            """)
            lot_rows: list[dict[str, object]] = []
            scoped_lot_ids: list[int] = []
            signed_attempt_ids_by_lot: dict[int, set[int]] = defaultdict(set)
            for row in cur.fetchall():
                (
                    lot_id, order_code, lot_code, container_ref, p_code, p_name, p_cat,
                    supplier, customer, declared_boxes, locked_at, plan_ver,
                    sr_edition, sr_level, sr_aql, sr_n, sr_ac, sr_re,
                    active_slots, passed_slots, failed_slots, pending_slots, reinspect_slots, draft_slots,
                    total_attempts, dec_ver, dec_outcome, signed_at, signer_login, manifest,
                ) = row
                if target_prod and p_code != target_prod:
                    continue
                scoped_lot_ids.append(lot_id)
                manifest_dict = manifest or {}
                for slot_entry in manifest_dict.get("slots", []):
                    if "attempt_id" in slot_entry:
                        signed_attempt_ids_by_lot[lot_id].add(int(slot_entry["attempt_id"]))
                unstarted = max(
                    0,
                    active_slots - passed_slots - failed_slots - pending_slots - reinspect_slots - draft_slots,
                )
                completion = round(((passed_slots + failed_slots) / active_slots) * 100.0, 1) if active_slots > 0 else 0.0
                lot_rows.append({
                    "lot_id": lot_id,
                    "order_code": order_code,
                    "lot_code": lot_code,
                    "container_ref": container_ref or "—",
                    "product_code": p_code,
                    "product_name": p_name,
                    "category": p_cat,
                    "supplier": supplier or "—",
                    "customer": customer or "—",
                    "declared_boxes": int(declared_boxes),
                    "plan_status": f"Locked (r{plan_ver})" if locked_at and plan_ver else "Unlocked",
                    "plan_version": plan_ver,
                    "sample_n": int(sr_n) if sr_n is not None else int(active_slots),
                    "aql_spec": (
                        f"{sr_edition} · {sr_level} · AQL {sr_aql} (Ac={sr_ac}/Re={sr_re})"
                        if sr_edition else "—"
                    ),
                    "ac": sr_ac,
                    "re": sr_re,
                    "active_slots": int(active_slots),
                    "passed_slots": int(passed_slots),
                    "failed_slots": int(failed_slots),
                    "pending_slots": int(pending_slots),
                    "reinspect_slots": int(reinspect_slots),
                    "draft_slots": int(draft_slots),
                    "unstarted_slots": int(unstarted),
                    "total_attempts": int(total_attempts),
                    "completion_pct": completion,
                    "sampling_rec": manifest_dict.get("recommendation") or "—",
                    "decision_version": dec_ver,
                    "signed_outcome": dec_outcome or "—",
                    "override_reason": manifest_dict.get("override_reason") or "",
                    "signer": signer_login or "—",
                    "signed_at": _local(signed_at) if signed_at else None,
                })

            # 3. Boxes & Sample Selections (with current_selections & replacements)
            selection_rows: list[dict[str, object]] = []
            if scoped_lot_ids:
                cur.execute(f"""
                    WITH boxes AS ({_BOXES})
                    SELECT o.order_code, l.lot_code, b.box_number, l.declared_boxes,
                           b.box_code, b.scan_token::text,
                           s.id, s.plan_version, s.slot_no,
                           (cs.id IS NOT NULL) AS is_active,
                           s.replaces_id, coalesce(s.reason, ''), s.selected_at
                    FROM boxes b
                    JOIN agroscan.lots l ON l.id = b.lot_id
                    JOIN agroscan.orders o ON o.id = l.order_id
                    LEFT JOIN agroscan.sample_selections s ON s.box_id = b.id
                    LEFT JOIN agroscan.current_selections cs ON cs.id = s.id
                    WHERE b.lot_id = ANY(%s)
                    ORDER BY o.order_code, l.lot_code, b.box_number, s.plan_version NULLS LAST, s.id NULLS LAST
                """, (scoped_lot_ids,))
                for (
                    order_code, lot_code, box_no, total_boxes, raw_box_code, scan_token,
                    sel_id, plan_ver, slot_no, is_active, replaces_id, reason, selected_at,
                ) in cur.fetchall():
                    qr_label = BoxCode(order_code.upper(), int(box_no), int(total_boxes)).text
                    selection_rows.append({
                        "order_code": order_code,
                        "lot_code": lot_code,
                        "box_number": int(box_no),
                        "box_code": raw_box_code,
                        "qr_label": qr_label,
                        "scan_token": scan_token,
                        "selection_id": sel_id,
                        "plan_version": f"r{plan_ver}" if plan_ver is not None else "—",
                        "slot_no": str(slot_no) if slot_no is not None else "Not sampled",
                        "is_active": "Yes" if is_active else ("Replaced/Prior" if sel_id is not None else "Spare"),
                        "replaces_id": str(replaces_id) if replaces_id is not None else "—",
                        "reason": reason or "—",
                        "selected_at": _local(selected_at) if selected_at else None,
                    })

            # 4. Inspection Attempts + Batches + Observed Units + Box Rule Counts
            attempt_rows: list[dict[str, object]] = []
            scoped_inspection_ids: list[int] = []
            if scoped_lot_ids:
                cur.execute(f"""
                    WITH boxes AS ({_BOXES})
                    SELECT i.id, i.attempt_no, i.previous_id, b.lot_id, o.order_code, l.lot_code,
                           s.slot_no, b.box_number, l.declared_boxes, upper(p.code), p.name,
                           creator.login, i.station_code, i.state,
                           coalesce((i.coverage->>'confirmed')::boolean, false),
                           coalesce(batch_stats.batch_cnt, 0),
                           coalesce(batch_stats.img_cnt, 0),
                           coalesce(unit_stats.unit_cnt, 0),
                           coalesce(rule_stats.rule_summary, '—'),
                           coalesce(i.machine_box_result->>'outcome', 'draft'),
                           coalesce(reviewer.login, '—'),
                           coalesce(i.box_result, '—'),
                           coalesce(i.review_note, ''),
                           coalesce((i.checkpoint->>'started_at')::timestamptz,
                                    batch_stats.first_img, i.submitted_at, s.selected_at),
                           i.submitted_at, i.reviewed_at
                    FROM agroscan.inspections i
                    JOIN agroscan.sample_selections s ON s.id = i.selection_id
                    JOIN boxes b ON b.id = s.box_id
                    JOIN agroscan.lots l ON l.id = b.lot_id
                    JOIN agroscan.orders o ON o.id = l.order_id
                    JOIN agroscan.inspection_profiles ip ON ip.id = l.profile_id
                    JOIN agroscan.products p ON p.id = ip.product_id
                    JOIN agroscan.users creator ON creator.id = i.inspector_id
                    LEFT JOIN agroscan.users reviewer ON reviewer.id = i.reviewer_id
                    LEFT JOIN LATERAL (
                        SELECT count(DISTINCT g.id) AS batch_cnt,
                               count(im.id) AS img_cnt,
                               min(im.received_at) AS first_img
                        FROM agroscan.inspection_batches g
                        LEFT JOIN agroscan.inspection_images im ON im.batch_id = g.id
                        WHERE g.inspection_id = i.id
                    ) batch_stats ON true
                    LEFT JOIN LATERAL (
                        SELECT count(*) AS unit_cnt
                        FROM agroscan.inspection_batches g2
                        JOIN agroscan.observed_products op ON op.batch_id = g2.id AND op.counted
                        WHERE g2.inspection_id = i.id
                    ) unit_stats ON true
                    LEFT JOIN LATERAL (
                        SELECT string_agg(
                            code || ': ' || reviewed_affected || '/' || denominator, ', ' ORDER BY code
                        ) AS rule_summary
                        FROM agroscan.box_rule_counts WHERE inspection_id = i.id
                    ) rule_stats ON true
                    WHERE b.lot_id = ANY(%s)
                    ORDER BY 24 DESC, i.attempt_no DESC, i.id DESC
                """, (scoped_lot_ids,))
                for (
                    insp_id, attempt_no, prev_id, lot_id, order_code, lot_code,
                    slot_no, box_no, total_boxes, p_code, p_name,
                    inspector, station, state, confirmed, batch_cnt, img_cnt, unit_cnt,
                    rule_summary, machine_outcome, reviewer_login, box_result, review_note,
                    started_ts, submitted_ts, reviewed_ts,
                ) in cur.fetchall():
                    started_local = _local(started_ts)
                    day = started_local.date()
                    if start and day < start:
                        continue
                    if end and day > end:
                        continue
                    scoped_inspection_ids.append(insp_id)
                    qr_label = BoxCode(order_code.upper(), int(box_no), int(total_boxes)).text
                    final_out = (
                        "Pass (conforming)" if box_result == "conforming"
                        else "Fail (nonconforming)" if box_result == "nonconforming"
                        else "Re-inspect" if state == "reinspect"
                        else f"Pending ({machine_outcome})" if state == "submitted"
                        else "Draft (in progress)"
                    )
                    attempt_rows.append({
                        "inspection_id": f"INS-{insp_id}",
                        "attempt_no": f"v{attempt_no}",
                        "previous_id": f"INS-{prev_id}" if prev_id is not None else "—",
                        "order_code": order_code,
                        "lot_code": lot_code,
                        "slot_no": int(slot_no),
                        "box_qr": qr_label,
                        "product_code": p_code,
                        "product_name": p_name,
                        "inspector": inspector,
                        "station_code": station,
                        "db_state": state,
                        "whole_box_confirmed": "Yes" if confirmed else "No",
                        "batch_count": int(batch_cnt),
                        "image_count": int(img_cnt),
                        "counted_units": int(unit_cnt),
                        "rule_summary": rule_summary or "—",
                        "machine_outcome": machine_outcome,
                        "reviewer": reviewer_login,
                        "box_result": box_result,
                        "final_outcome": final_out,
                        "in_signed_manifest": "Yes" if insp_id in signed_attempt_ids_by_lot.get(lot_id, set()) else "No",
                        "started_at": started_local,
                        "submitted_at": _local(submitted_ts) if submitted_ts else None,
                        "reviewed_at": _local(reviewed_ts) if reviewed_ts else None,
                        "review_note": review_note,
                    })

            # 5. Batches, Images & Observed Units
            evidence_rows: list[dict[str, object]] = []
            if scoped_inspection_ids:
                cur.execute(f"""
                    WITH boxes AS ({_BOXES})
                    SELECT i.id, o.order_code, b.box_number, l.declared_boxes,
                           g.batch_no, coalesce(g.coverage_note, ''),
                           im.id, im.is_count_image, im.source_kind, im.usage_context,
                           im.width_px, im.height_px,
                           coalesce(im.captured_at, im.received_at),
                           im.object_key, coalesce(im.annotated_key, ''), im.sha256,
                           coalesce(u.total_units, 0),
                           coalesce(u.green_cnt, 0), coalesce(u.yellow_cnt, 0), coalesce(u.red_cnt, 0)
                    FROM agroscan.inspection_images im
                    JOIN agroscan.inspection_batches g ON g.id = im.batch_id
                    JOIN agroscan.inspections i ON i.id = g.inspection_id
                    JOIN agroscan.sample_selections s ON s.id = i.selection_id
                    JOIN boxes b ON b.id = s.box_id
                    JOIN agroscan.lots l ON l.id = b.lot_id
                    JOIN agroscan.orders o ON o.id = l.order_id
                    LEFT JOIN LATERAL (
                        SELECT count(*) FILTER (WHERE counted) AS total_units,
                               count(*) FILTER (WHERE warning='green') AS green_cnt,
                               count(*) FILTER (WHERE warning='yellow') AS yellow_cnt,
                               count(*) FILTER (WHERE warning='red') AS red_cnt
                        FROM agroscan.observed_products op WHERE op.count_image_id = im.id
                    ) u ON true
                    WHERE i.id = ANY(%s)
                    ORDER BY i.id DESC, g.batch_no, im.is_count_image DESC, im.id
                """, (scoped_inspection_ids,))
                for (
                    insp_id, order_code, box_no, total_boxes, batch_no, cov_note,
                    img_id, is_count, src_kind, usage_ctx, w_px, h_px, ts, obj_key, annot_key, sha,
                    u_tot, g_cnt, y_cnt, r_cnt,
                ) in cur.fetchall():
                    qr_label = BoxCode(order_code.upper(), int(box_no), int(total_boxes)).text
                    evidence_rows.append({
                        "inspection_id": f"INS-{insp_id}",
                        "box_qr": qr_label,
                        "batch_no": int(batch_no),
                        "coverage_note": cov_note or "—",
                        "image_id": int(img_id),
                        "is_count_image": "Yes" if is_count else "No",
                        "source_kind": src_kind,
                        "usage_context": usage_ctx,
                        "dimensions": f"{w_px}x{h_px}",
                        "counted_units": int(u_tot),
                        "warnings": f"G:{g_cnt} / Y:{y_cnt} / R:{r_cnt}" if is_count else "Supporting view",
                        "captured_at": _local(ts) if ts else None,
                        "object_key": obj_key,
                        "annotated_key": annot_key or "—",
                        "sha256": sha,
                    })

            # 6. Products, Profiles & Quality Rules
            cur.execute("""
                SELECT upper(p.code), p.name, p.category, ip.version, ip.reference, ip.approved,
                       coalesce(qr.code, '—'), coalesce(qr.rule_type, '—'),
                       coalesce(qr.operator, '—'), qr.limit_ratio, coalesce(qr.source_clause, '—')
                FROM agroscan.products p
                LEFT JOIN agroscan.inspection_profiles ip ON ip.product_id = p.id AND ip.retired_at IS NULL
                LEFT JOIN agroscan.quality_rules qr ON qr.profile_id = ip.id
                ORDER BY upper(p.code), ip.version DESC, qr.id
            """)
            catalog_rule_rows = [
                {
                    "product_code": p_code,
                    "product_name": p_name,
                    "category": p_cat,
                    "profile_version": f"v{prof_ver}" if prof_ver is not None else "—",
                    "reference": ref or "—",
                    "approved": "Yes" if approved else "No",
                    "rule_code": r_code,
                    "rule_type": r_type,
                    "operator": op,
                    "limit_ratio": f"{float(lim) * 100:.1f}%" if lim is not None else ("0.0% (Exclusion)" if r_type == "exclusion" else "—"),
                    "source_clause": clause,
                }
                for p_code, p_name, p_cat, prof_ver, ref, approved, r_code, r_type, op, lim, clause in cur.fetchall()
                if not target_prod or p_code == target_prod
            ]

            # 7. Sampling Rules (AQL)
            cur.execute("""
                SELECT id, edition, level_code, aql, n_min, n_max, sample_n, ac, re,
                       coalesce(verification->>'status', '—'), coalesce(verification->>'scope', 'operational')
                FROM agroscan.sampling_rules ORDER BY id
            """)
            sampling_rule_rows = [
                {
                    "id": int(r_id),
                    "edition": edition,
                    "level_code": lvl,
                    "aql": float(aql),
                    "n_min": int(n_min),
                    "n_max": int(n_max),
                    "sample_n": int(s_n),
                    "ac": int(ac),
                    "re": int(re),
                    "status": f"{ver_status} ({scope})",
                }
                for r_id, edition, lvl, aql, n_min, n_max, s_n, ac, re, ver_status, scope in cur.fetchall()
            ]

            # 8. Signed Lot Decisions
            decision_rows: list[dict[str, object]] = []
            if scoped_lot_ids:
                cur.execute("""
                    SELECT d.id, o.order_code, l.lot_code, d.version, u.login,
                           d.outcome, d.reason, d.signed_at,
                           encode(sha256(d.manifest_bytes), 'hex'),
                           convert_from(d.manifest_bytes, 'UTF8')::jsonb
                    FROM agroscan.lot_decisions d
                    JOIN agroscan.lots l ON l.id = d.lot_id
                    JOIN agroscan.orders o ON o.id = l.order_id
                    JOIN agroscan.users u ON u.id = d.reviewer_id
                    WHERE d.lot_id = ANY(%s)
                    ORDER BY d.signed_at DESC, d.id DESC
                """, (scoped_lot_ids,))
                for d_id, o_code, l_code, d_ver, signer_login, out_val, reason_txt, s_at, m_sha, m_json in cur.fetchall():
                    m_dict = m_json or {}
                    decision_rows.append({
                        "decision_id": int(d_id),
                        "order_code": o_code,
                        "lot_code": l_code,
                        "version": f"v{d_ver}",
                        "signer": signer_login,
                        "defective_d": m_dict.get("d", 0),
                        "ac_re": f"Ac={m_dict.get('Ac', 0)} / Re={m_dict.get('Re', 1)}",
                        "recommendation": m_dict.get("recommendation", "—"),
                        "outcome": out_val,
                        "override_reason": m_dict.get("override_reason") or reason_txt,
                        "signed_at": _local(s_at),
                        "manifest_sha256": m_sha,
                    })

            # 9. Users & Recent Audit Logs
            cur.execute("""
                SELECT login, role, can_review, active FROM agroscan.users ORDER BY id
            """)
            user_rows = [
                {
                    "login": login,
                    "effective_role": "Reviewer" if can_rev else role.title(),
                    "db_role": role,
                    "can_review": "Yes" if can_rev else "No",
                    "active": "Active" if active else "Disabled",
                }
                for login, role, can_rev, active in cur.fetchall()
            ]

            cur.execute("""
                SELECT a.id, a.occurred_at, coalesce(u.login, 'system'),
                       CASE WHEN u.can_review THEN 'Reviewer' ELSE initcap(coalesce(u.role, 'system')) END,
                       a.action, a.target_type, a.target_key
                FROM agroscan.audit_logs a
                LEFT JOIN agroscan.users u ON u.id = a.actor_id
                ORDER BY a.occurred_at DESC, a.id DESC
                LIMIT 100
            """)
            audit_rows = [
                {
                    "id": int(a_id),
                    "occurred_at": _local(occ_at),
                    "actor": actor_login,
                    "role": actor_role,
                    "action": action,
                    "target_type": t_type,
                    "target_key": t_key,
                }
                for a_id, occ_at, actor_login, actor_role, action, t_type, t_key in cur.fetchall()
            ]

        return DatabaseReportSnapshot(
            backend_mode=f"PostgreSQL v1.2 ({self._config.dbname})",
            schema_name="agroscan",
            table_counts=table_counts,
            lot_rows=lot_rows,
            selection_rows=selection_rows,
            attempt_rows=attempt_rows,
            evidence_rows=evidence_rows,
            catalog_rule_rows=catalog_rule_rows,
            sampling_rule_rows=sampling_rule_rows,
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
        result = []
        for record in self.all_records():
            session = record.session
            day = session.started_at.date()
            identifiers = (session.box_code.text, session.session_id, session.order.lot_code or "")
            if needle and not any(needle in value.upper() for value in identifiers):
                continue
            decision = record.review.decision if record.review else record.assessment.recommendation
            if outcome and decision.value.casefold() != outcome.casefold():
                continue
            if product_code and session.product.code != product_code:
                continue
            if status and session.status != status:
                continue
            if start and day < start:
                continue
            if end and day > end:
                continue
            result.append(record)
        return result

    def filter_audit_events(
        self,
        *,
        actor: Optional[str] = None,
        lot: Optional[str] = None,
        action: Optional[str] = None,
        start: Optional[Union[date, datetime]] = None,
        end: Optional[Union[date, datetime]] = None,
        requester_role: Optional[Role] = None,
        limit: int = 200,
    ) -> list[AuditEvent]:
        """Query audit_logs filtered by actor, lot/order, action, and time range (3.4.5.7 / US28).

        Only Admin and Reviewer roles are permitted when ``requester_role`` is supplied.
        """
        if requester_role is not None and requester_role not in (Role.ADMIN, Role.REVIEWER):
            raise PermissionError("Only Admin or Reviewer roles can query audit logs.")

        actor_needle = (actor or "").strip()
        lot_needle = (lot or "").strip()
        action_needle = (action or "").strip()
        row_limit = max(1, int(limit or 200))

        conditions: list[str] = []
        params: list[object] = []
        if actor_needle:
            conditions.append("actor_login ILIKE %s")
            params.append(f"%{actor_needle}%")
        if lot_needle:
            conditions.append(
                "(lot_code ILIKE %s OR order_code ILIKE %s OR coalesce(resolved_lot_id::text, '') = %s)"
            )
            params.extend([f"%{lot_needle}%", f"%{lot_needle}%", lot_needle])
        if action_needle:
            conditions.append("action ILIKE %s")
            params.append(f"%{action_needle}%")

        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = f"""
            WITH resolved AS (
                SELECT a.id,
                       a.occurred_at,
                       a.action,
                       coalesce(u.login, 'System') AS actor_login,
                       CASE
                           WHEN u.can_review THEN 'Reviewer'
                           WHEN u.role IS NOT NULL THEN initcap(u.role)
                           ELSE 'System'
                       END AS actor_role,
                       a.target_type,
                       a.target_key,
                       a.details,
                       coalesce(
                           l_direct.lot_code,
                           l_insp.lot_code,
                           l_sel.lot_code,
                           l_img.lot_code,
                           l_dec.lot_code,
                           l_ord.lot_code,
                           a.details->>'lot_code',
                           ''
                       ) AS lot_code,
                       coalesce(
                           o_direct.order_code,
                           o_insp.order_code,
                           o_sel.order_code,
                           o_img.order_code,
                           o_dec.order_code,
                           o_ord.order_code,
                           a.details->>'order_code',
                           ''
                       ) AS order_code,
                       coalesce(
                           l_direct.id,
                           l_insp.id,
                           l_sel.id,
                           l_img.id,
                           l_dec.id,
                           l_ord.id
                       ) AS resolved_lot_id,
                       coalesce(
                           CASE WHEN i_direct.id IS NOT NULL
                                THEN 'INS-' || i_direct.id || ' (v' || i_direct.attempt_no || ')' END,
                           CASE WHEN d_direct.id IS NOT NULL
                                THEN 'DEC-' || d_direct.id || ' (v' || d_direct.version || ')' END,
                           a.target_type || ':' || a.target_key
                       ) AS record_ref,
                       coalesce(
                           a.details->>'outcome',
                           a.details->>'decision',
                           a.details->>'validation',
                           CASE WHEN a.action = 'signature_verified' THEN 'verified' END,
                           CASE WHEN a.action = 'review_note_added' THEN 'recorded' END,
                           i_direct.box_result,
                           d_direct.outcome,
                           ''
                       ) AS outcome
                FROM agroscan.audit_logs a
                LEFT JOIN agroscan.users u ON u.id = a.actor_id
                LEFT JOIN agroscan.lots l_direct
                    ON a.target_type = 'lot'
                       AND l_direct.id = CASE
                           WHEN a.target_key ~ '^-?[0-9]+$' AND length(a.target_key) <= 18 THEN a.target_key::bigint
                       END
                LEFT JOIN agroscan.orders o_direct ON o_direct.id = l_direct.order_id
                LEFT JOIN agroscan.inspections i_direct
                    ON a.target_type = 'inspection'
                       AND i_direct.id = CASE
                           WHEN a.target_key ~ '^-?[0-9]+$' AND length(a.target_key) <= 18 THEN a.target_key::bigint
                       END
                LEFT JOIN agroscan.sample_selections s_insp ON s_insp.id = i_direct.selection_id
                LEFT JOIN agroscan.boxes b_insp ON b_insp.id = s_insp.box_id
                LEFT JOIN agroscan.lots l_insp ON l_insp.id = b_insp.lot_id
                LEFT JOIN agroscan.orders o_insp ON o_insp.id = l_insp.order_id
                LEFT JOIN agroscan.sample_selections s_direct
                    ON a.target_type = 'selection'
                       AND s_direct.id = CASE
                           WHEN a.target_key ~ '^-?[0-9]+$' AND length(a.target_key) <= 18 THEN a.target_key::bigint
                       END
                LEFT JOIN agroscan.boxes b_sel ON b_sel.id = s_direct.box_id
                LEFT JOIN agroscan.lots l_sel ON l_sel.id = b_sel.lot_id
                LEFT JOIN agroscan.orders o_sel ON o_sel.id = l_sel.order_id
                LEFT JOIN agroscan.inspection_images im_direct
                    ON a.target_type = 'image'
                       AND im_direct.id = CASE
                           WHEN a.target_key ~ '^-?[0-9]+$' AND length(a.target_key) <= 18 THEN a.target_key::bigint
                       END
                LEFT JOIN agroscan.inspection_batches g_img ON g_img.id = im_direct.batch_id
                LEFT JOIN agroscan.inspections i_img ON i_img.id = g_img.inspection_id
                LEFT JOIN agroscan.sample_selections s_img ON s_img.id = i_img.selection_id
                LEFT JOIN agroscan.boxes b_img ON b_img.id = s_img.box_id
                LEFT JOIN agroscan.lots l_img ON l_img.id = b_img.lot_id
                LEFT JOIN agroscan.orders o_img ON o_img.id = l_img.order_id
                LEFT JOIN agroscan.lot_decisions d_direct
                    ON a.target_type = 'decision'
                       AND d_direct.id = CASE
                           WHEN a.target_key ~ '^-?[0-9]+$' AND length(a.target_key) <= 18 THEN a.target_key::bigint
                       END
                LEFT JOIN agroscan.lots l_dec ON l_dec.id = d_direct.lot_id
                LEFT JOIN agroscan.orders o_dec ON o_dec.id = l_dec.order_id
                LEFT JOIN agroscan.orders o_ord
                    ON a.target_type = 'order'
                       AND o_ord.id = CASE
                           WHEN a.target_key ~ '^-?[0-9]+$' AND length(a.target_key) <= 18 THEN a.target_key::bigint
                       END
                LEFT JOIN LATERAL (
                    SELECT id, lot_code FROM agroscan.lots
                    WHERE order_id = o_ord.id ORDER BY id LIMIT 1
                ) l_ord ON o_ord.id IS NOT NULL
            )
            SELECT id, occurred_at, action, actor_login, actor_role, target_type, target_key,
                   lot_code, order_code, record_ref, outcome, details
            FROM resolved
            {where_sql}
            ORDER BY occurred_at DESC, id DESC
        """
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
        events: list[AuditEvent] = []
        with self._connection() as conn, conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            for (
                event_id, occurred_at, ev_action, actor_login, actor_role,
                target_type, target_key, lot_code, order_code, record_ref, outcome, details,
            ) in cur.fetchall():
                ts = _local(occurred_at)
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
                detail_dict = details if isinstance(details, dict) else {}
                summary = (
                    detail_dict.get("text")
                    or detail_dict.get("reason")
                    or detail_dict.get("explanation_en")
                    or detail_dict.get("note")
                    or ""
                )
                if not summary:
                    parts = [
                        f"{k}={detail_dict[k]}"
                        for k in ("outcome", "decision", "state", "box_result", "plan_version", "stage")
                        if detail_dict.get(k) not in (None, "")
                    ]
                    summary = ", ".join(parts)
                events.append(
                    AuditEvent(
                        action=ev_action,
                        actor=actor_login or "System",
                        role=actor_role or "System",
                        timestamp=ts,
                        details=str(summary),
                        target_type=target_type or "",
                        target_key=record_ref or target_key or "",
                        lot_code=lot_code or "",
                        order_code=order_code or "",
                        outcome=outcome or "",
                        event_id=str(event_id),
                    )
                )
                if len(events) >= row_limit:
                    break
        return events

    def verify_lot_decision_evidence(
        self,
        lot_id: int,
        decision_version: Optional[int] = None,
        *,
        settings=None,
        storage_root: Optional[Union[Path, str]] = None,
    ) -> dict[str, object]:
        """Re-hash every original object referenced by a signed ``lot_decisions`` manifest."""
        with self._connection() as conn, conn.cursor() as cur:
            if decision_version is None:
                cur.execute("""
                    SELECT version, manifest_bytes
                    FROM agroscan.latest_lot_decisions
                    WHERE lot_id = %s
                """, (lot_id,))
            else:
                cur.execute("""
                    SELECT version, manifest_bytes
                    FROM agroscan.lot_decisions
                    WHERE lot_id = %s AND version = %s
                """, (lot_id, int(decision_version)))
            row = cur.fetchone()
            if row is None:
                raise ValueError(f"Signed lot decision not found for lot_id={lot_id}, version={decision_version}.")
            ver, manifest_raw = int(row[0]), bytes(row[1])

        manifest = json.loads(manifest_raw.decode("utf-8"))
        items: list[dict[str, object]] = []
        counts = {"matching": 0, "missing": 0, "mismatch": 0, "unreachable": 0}
        for slot in manifest.get("slots", []) or []:
            if not isinstance(slot, dict):
                continue
            for orig in slot.get("originals", []) or []:
                if not isinstance(orig, dict):
                    continue
                obj_key = str(orig.get("object_key", "")).strip()
                expected_sha = str(orig.get("sha256", "")).strip().lower()
                ev = EvidenceImage(relative_path=obj_key, sha256=expected_sha)
                status = verify_evidence_status(ev, storage_root=storage_root, settings=settings)
                bucket_key = status if status in counts else "mismatch"
                counts[bucket_key] += 1
                items.append({
                    "slot": slot.get("slot"),
                    "attempt_id": slot.get("attempt_id"),
                    "image_id": orig.get("image_id"),
                    "object_key": obj_key,
                    "expected_sha256": expected_sha,
                    "status": status,
                })
        total = len(items)
        return {
            "lot_id": int(lot_id),
            "decision_version": ver,
            "passed": total > 0 and counts["matching"] == total,
            "total": total,
            **counts,
            "items": items,
        }

