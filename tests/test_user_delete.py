"""Deleting workstation accounts from the Users page."""

import os
from pathlib import Path
import sys
import unittest
from unittest import mock
from uuid import uuid4

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PySide6.QtWidgets import QApplication, QMessageBox

from agroscan.models.user_models import Role
from agroscan.services.database import get_connection
from agroscan.services.mock_auth import MockAuthService
from agroscan.services.mock_repository import MockRepository
from agroscan.services.postgres_repository import PostgresRepository
from agroscan.ui.pages.users_page import UsersPage

_APP = QApplication.instance() or QApplication([])


class TestDeleteUserPage(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = MockRepository(seed=1)
        self.auth = MockAuthService()
        admin = next(u for u in self.repo.users if u.username == "admin")
        self.page = UsersPage(self.repo, self.auth, admin)
        self.page.save_account("temp.user", "Temp", Role.INSPECTOR, password="temp-pass-123")

    def tearDown(self) -> None:
        self.page.deleteLater()

    def _select(self, username: str) -> None:
        table = self.page.users_table
        row = next(r for r in range(table.rowCount()) if table.payload_at(r).username == username)
        table.selectRow(row)

    def _names(self) -> list[str]:
        return [u.username for u in self.repo.users]

    def _click_delete(self, answer) -> None:
        with mock.patch.object(QMessageBox, "question", return_value=answer):
            self.page.btn_delete.click()

    def test_confirmed_delete_removes_account_and_login(self) -> None:
        self._select("temp.user")
        self._click_delete(QMessageBox.StandardButton.Yes)
        self.assertNotIn("temp.user", self._names())
        self.assertIsNone(self.auth.authenticate("temp.user", "temp-pass-123"))
        self.assertIn("deleted", self.page.status_label.text())

    def test_cancel_keeps_account(self) -> None:
        self._select("temp.user")
        self._click_delete(QMessageBox.StandardButton.No)
        self.assertIn("temp.user", self._names())

    def test_cannot_delete_own_account(self) -> None:
        self._select("admin")
        self.assertFalse(self.page.btn_delete.isEnabled())
        with self.assertRaises(ValueError):
            self.page.delete_account("admin")

    def test_new_user_form_disables_delete(self) -> None:
        self._select("temp.user")
        self.assertTrue(self.page.btn_delete.isEnabled())
        self.page.btn_new.click()
        self.assertFalse(self.page.btn_delete.isEnabled())

    def test_account_with_history_is_kept(self) -> None:
        self._select("inspector")
        self._click_delete(QMessageBox.StandardButton.Yes)
        self.assertIn("inspector", self._names())
        self.assertIn("Disable it instead", self.page.status_label.text())


class TestDeleteUserPostgres(unittest.TestCase):
    """Writes happen inside one transaction that is always rolled back."""

    def setUp(self) -> None:
        self.repo = PostgresRepository()
        ok, message = self.repo.ping()
        if not ok:
            self.skipTest(message)
        self.connection = get_connection(self.repo.db_config)
        self.addCleanup(self.connection.close)
        self.addCleanup(self.connection.rollback)
        with self.connection.cursor() as cur:
            cur.execute("SELECT has_table_privilege('agroscan.users', 'DELETE')")
            if not cur.fetchone()[0]:
                self.skipTest("Re-run scripts/db_v1_2/03_grant_app.sql to allow account deletion.")
        from contextlib import contextmanager

        @contextmanager
        def shared():
            yield self.connection

        patcher = mock.patch.object(self.repo, "_connection", shared)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.admin = self._account(Role.ADMIN)

    def _account(self, role: Role) -> str:
        name = f"test-{uuid4().hex}"
        self.repo.save_user(name, "Temp", role, password="Temporary-Pass-123")
        return name

    def test_delete_unused_account(self) -> None:
        victim = self._account(Role.INSPECTOR)
        self.repo.delete_user(victim, actor=self.admin)
        self.assertIsNone(self.repo.account(victim))

    def test_refuses_self_fixture_history_and_non_admin(self) -> None:
        victim = self._account(Role.INSPECTOR)
        with self.assertRaisesRegex(ValueError, "your own"):
            self.repo.delete_user(self.admin, actor=self.admin)
        with self.assertRaisesRegex(ValueError, "active administrator"):
            self.repo.delete_user(self.admin, actor=victim)
        with self.assertRaisesRegex(ValueError, "Fixture"):
            self.repo.delete_user("demo12.manager", actor=self.admin)
        other = self._account(Role.ADMIN)
        self.repo.delete_user(victim, actor=other)  # gives `other` audit history
        with self.assertRaisesRegex(ValueError, "Disable it instead"):
            self.repo.delete_user(other, actor=self.admin)


if __name__ == "__main__":
    unittest.main()
