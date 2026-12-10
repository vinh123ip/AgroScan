"""Tests for Task 3.4.5.7: Versioned History, Audit Filters and Review Notes."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta
import hashlib
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PySide6.QtWidgets import QApplication

from agroscan.models.inspection_models import (
    AiRecommendation,
    DetectionResult,
    EvidenceImage,
    InspectionRecord,
    QualityAssessmentResult,
    ReviewerDecision,
    ReviewRecord,
    SessionStatus,
)
from agroscan.models.user_models import Role, User
from agroscan.services.database import get_connection, resolve_db_config
from agroscan.services.mock_repository import MockRepository
from agroscan.services.postgres_repository import PostgresRepository
from agroscan.ui.pages.inspection_history_page import InspectionHistoryPage
from agroscan.ui.theme import apply_theme

_APP: QApplication | None = None


def setUpModule() -> None:  # noqa: N802
    global _APP
    _APP = QApplication.instance() or QApplication([])
    apply_theme(_APP)


class TestVersionedHistoryAndAuditMock(unittest.TestCase):
    """Covers all 4 checklist items of 3.4.5.7 on MockRepository + InspectionHistoryPage."""

    def setUp(self) -> None:
        self.repo = MockRepository()

    def test_filter_records_by_date_product_status_and_outcome(self) -> None:
        all_recs = self.repo.all_records()
        self.assertGreater(len(all_recs), 0)

        sample = all_recs[0]
        target_day = sample.session.started_at.date()
        target_prod = sample.session.product.code
        target_status = sample.status
        target_outcome = (
            sample.review.decision.value
            if sample.review is not None
            else sample.assessment.recommendation.value
        )

        filtered = self.repo.filter_records(
            product_code=target_prod,
            status=target_status,
            start=target_day,
            end=target_day,
            outcome=target_outcome,
        )
        self.assertIn(sample, filtered)
        for rec in filtered:
            self.assertEqual(rec.session.product.code, target_prod)
            self.assertEqual(rec.status, target_status)
            self.assertEqual(rec.session.started_at.date(), target_day)

        future_day = date.today() + timedelta(days=30)
        self.assertEqual(self.repo.filter_records(start=future_day, end=future_day), [])

    def test_current_version_links_to_previous_version(self) -> None:
        order = next(iter(self.repo.orders.values()))
        box_code, _ = self.repo.resolve_box(f"AGS:{order.order_code}-01/{order.total_boxes}")
        prior = self.repo.box_versions(box_code)
        self.assertGreaterEqual(len(prior), 1)
        prev_latest = prior[-1]

        session2 = self.repo.create_session(box_code, order, "inspector", "STATION-01")
        rec2 = InspectionRecord(
            session=session2,
            evidence=[EvidenceImage()],
            detection=DetectionResult(total_objects=10, class_counts={"fresh": 10}, mean_confidence=0.92),
            assessment=QualityAssessmentResult(AiRecommendation.PASS, ["All fresh"], {"bruised": 0.0}),
        )
        self.repo.submit_for_review(rec2, coverage_confirmed=True)

        versions = self.repo.box_versions(box_code)
        self.assertEqual(len(versions), len(prior) + 1)
        self.assertEqual(versions[-1].session_id, rec2.session_id)
        self.assertEqual(versions[-1].version, len(versions))
        self.assertEqual(versions[-1].previous_session_id, prev_latest.session_id)
        self.assertIsNone(versions[0].previous_session_id)

    def test_filter_audit_events_and_rbac_enforcement(self) -> None:
        # Unauthorized roles are denied
        for denied_role in (Role.INSPECTOR, Role.MANAGER):
            with self.assertRaises(PermissionError):
                self.repo.filter_audit_events(requester_role=denied_role)

        # Authorized roles can filter by actor, lot, action, and time
        target_rec = self.repo.all_records()[0]
        target_order = target_rec.session.order.order_code
        self.repo.add_attributed_note(
            target_rec.session_id, "reviewer", "Reviewer", "Audit filter verification note"
        )

        today = date.today()
        events = self.repo.filter_audit_events(
            actor="reviewer",
            lot=target_order,
            action="Note Added",
            start=today,
            end=today,
            requester_role=Role.ADMIN,
        )
        self.assertGreaterEqual(len(events), 1)
        self.assertTrue(all("reviewer" in ev.actor.lower() for ev in events))
        self.assertTrue(all(target_order in (ev.lot_code, ev.order_code) for ev in events))
        self.assertTrue(any("Audit filter verification note" in ev.details for ev in events))

        # Out-of-range date yields empty
        old_day = date(2020, 1, 1)
        self.assertEqual(
            self.repo.filter_audit_events(start=old_day, end=old_day, requester_role=Role.REVIEWER),
            [],
        )

    def test_history_page_audit_explorer_visibility_and_filtering(self) -> None:
        for role, expected_visible in (
            (Role.ADMIN, True),
            (Role.REVIEWER, True),
            (Role.INSPECTOR, False),
            (Role.MANAGER, False),
        ):
            user = User(f"u_{role.name.lower()}", role.value, role)
            page = InspectionHistoryPage(self.repo, current_user=user)
            self.assertEqual(not page.audit_explorer_card.isHidden(), expected_visible)
            page.close()

        reviewer_user = User("reviewer", "Reviewer", Role.REVIEWER)
        page = InspectionHistoryPage(self.repo, current_user=reviewer_user)
        initial_rows = page.audit_explorer_table.rowCount()
        self.assertGreater(initial_rows, 0)

        # Adding a note via UI handler refreshes the Audit Log Explorer immediately
        selected = page.selected_record()
        self.assertIsNotNone(selected)
        page._on_note_added(selected.session_id, "Reviewer UI audit check")
        page.audit_actor_edit.setText("reviewer")
        page.audit_action_edit.setText("Note Added")
        self.assertGreaterEqual(page.audit_explorer_table.rowCount(), 1)
        page.close()


class TestVersionedHistoryAndAuditPostgres(unittest.TestCase):
    """Live PostgreSQL v1.2 verification for all 4 checklist items (rolled back via isolated_writes)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = resolve_db_config()
        try:
            with get_connection(cls.config) as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1 FROM agroscan.lots l
                    JOIN agroscan.orders o ON o.id = l.order_id
                    WHERE o.order_code = 'DEMO-V12-05'
                    """
                )
                cls.has_seed = cur.fetchone() is not None
        except Exception as exc:
            raise unittest.SkipTest(f"PostgreSQL v1.2 not available: {exc}") from exc
        if not cls.has_seed:
            raise unittest.SkipTest("DEMO-V12-05 seed order/lot not present in PostgreSQL.")

    @contextmanager
    def _isolated_writes(self, repo: PostgresRepository):
        connection = get_connection(repo.db_config)
        try:
            @contextmanager
            def use_transaction():
                with connection.cursor() as cur:
                    cur.execute("SAVEPOINT repository_call")
                    cur.execute("SET CONSTRAINTS ALL DEFERRED")
                try:
                    yield connection
                    with connection.cursor() as cur:
                        cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
                        cur.execute("RELEASE SAVEPOINT repository_call")
                except Exception:
                    with connection.cursor() as cur:
                        cur.execute("ROLLBACK TO SAVEPOINT repository_call")
                        cur.execute("RELEASE SAVEPOINT repository_call")
                    raise

            with patch.object(repo, "_connection", use_transaction):
                yield
        finally:
            connection.rollback()
            connection.close()

    def test_postgres_versioned_history_audit_filters_and_signed_digest_integrity(self) -> None:
        repo = PostgresRepository(self.config)
        with self._isolated_writes(repo):
            # 1. Filter by date, product, status, outcome
            completed_pass = repo.filter_records(
                text="DEMO-V12-05",
                status=SessionStatus.COMPLETED,
                outcome="Pass",
            )
            self.assertGreaterEqual(len(completed_pass), 1)
            signed_attempt = next(r for r in completed_pass if r.session_id == "INS--120512")
            day = signed_attempt.session.started_at.date()
            by_all = repo.filter_records(
                text="DEMO-V12-05",
                product_code=signed_attempt.session.product.code,
                status=SessionStatus.COMPLETED,
                start=day,
                end=day,
                outcome="Pass",
            )
            self.assertIn(signed_attempt.session_id, [r.session_id for r in by_all])

            # 2. Current version + explicit link to previous version
            versions = repo.box_versions(signed_attempt.session.box_code)
            self.assertEqual([v.version for v in versions], [1, 2])
            self.assertIsNone(versions[0].previous_session_id)
            self.assertEqual(versions[1].session_id, "INS--120512")
            self.assertEqual(versions[1].previous_session_id, versions[0].session_id)

            # 3. RBAC check on filter_audit_events
            with self.assertRaises(PermissionError):
                repo.filter_audit_events(requester_role=Role.INSPECTOR)
            with self.assertRaises(PermissionError):
                repo.filter_audit_events(requester_role=Role.MANAGER)

            # 4. Compare signed decision digest before and after adding a reviewer note
            def _signed_digests() -> tuple[str, str]:
                with repo._connection() as conn, conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT d.manifest_bytes, d.signature
                        FROM agroscan.lot_decisions d
                        JOIN agroscan.lots l ON l.id = d.lot_id
                        JOIN agroscan.orders o ON o.id = l.order_id
                        WHERE o.order_code = 'DEMO-V12-05'
                        ORDER BY d.version DESC LIMIT 1
                        """
                    )
                    manifest_bytes, signature = cur.fetchone()
                    return (
                        hashlib.sha256(bytes(manifest_bytes)).hexdigest(),
                        hashlib.sha256(bytes(signature)).hexdigest(),
                    )

            before_manifest_sha, before_sig_sha = _signed_digests()

            # Unauthorized actors cannot append notes
            for bad_actor in ("inspector", "manager", "admin"):
                with self.assertRaises(ValueError):
                    repo.add_attributed_note("INS--120512", bad_actor, bad_actor.title(), "Should fail")

            reviewer_login = next(
                u.username for u in repo.users if u.is_active and u.role is Role.REVIEWER
            )
            note_text = "Post-signature reviewer audit note (3.4.5.7 verification)"
            t0 = datetime.now() - timedelta(minutes=2)
            note = repo.add_attributed_note("INS--120512", reviewer_login, "Reviewer", note_text)
            t1 = datetime.now() + timedelta(minutes=2)
            self.assertEqual(note.author, reviewer_login)
            self.assertEqual(note.role, "Reviewer")

            # Signed decision manifest & signature digests MUST be unchanged
            after_manifest_sha, after_sig_sha = _signed_digests()
            self.assertEqual(before_manifest_sha, after_manifest_sha)
            self.assertEqual(before_sig_sha, after_sig_sha)

            # 3 (continued): Filter audit_logs by actor, lot, action, and time range
            audit_hits = repo.filter_audit_events(
                actor=reviewer_login,
                lot="DEMO-V12-05",
                action="review_note_added",
                start=t0,
                end=t1,
                requester_role=Role.ADMIN,
            )
            self.assertGreaterEqual(len(audit_hits), 1)
            hit = next((ev for ev in audit_hits if ev.details == note_text), None)
            self.assertIsNotNone(hit)
            self.assertEqual(hit.actor, reviewer_login)
            self.assertEqual(hit.order_code, "DEMO-V12-05")
            self.assertEqual(hit.lot_code, "LOT-01")
            self.assertEqual(hit.action, "review_note_added")
            self.assertIn("INS--120512", hit.target_key)
            self.assertIn("(v2)", hit.target_key)
            self.assertEqual(hit.outcome, "recorded")

            # Time window excluding the event returns empty
            past_end = datetime(2020, 1, 1, 0, 0, 0)
            self.assertEqual(
                repo.filter_audit_events(
                    actor=reviewer_login,
                    lot="DEMO-V12-05",
                    action="review_note_added",
                    end=past_end,
                    requester_role=Role.REVIEWER,
                ),
                [],
            )

    def test_filter_audit_events_handles_non_numeric_target_key(self) -> None:
        repo = PostgresRepository(self.config)
        with self._isolated_writes(repo):
            with repo._connection() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO agroscan.audit_logs (action, target_type, target_key, details)
                    VALUES ('seed_loaded', 'lot', 'agroscan-v1.2-five-lots', '{"source": "regression_test"}'::jsonb)
                    """
                )
            events = repo.filter_audit_events(requester_role=Role.ADMIN)
            self.assertTrue(
                any("agroscan-v1.2-five-lots" in ev.target_key for ev in events),
                "Non-numeric target_key row should be returned without InvalidTextRepresentation",
            )


if __name__ == "__main__":
    unittest.main()
