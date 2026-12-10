"""Live PostgreSQL 18 integration & security tests for BL-06 / 3.6.5.4.

Covers:
1. Happy path: backup source DB (including RSA-PSS signed lot -120005) + temp PNG
   storage -> isolated restore to ``agroscan_restore_verify_test`` -> full integrity
   verification + CLI ``backup`` / ``restore`` / ``verify`` + pure-Python Phase 3 signing.
2. Boundary: empty storage root (0 images) and long valid filenames with dashes/digits.
3. Negative & Security: missing image, 1-byte image corruption, tampered RSA-PSS signature
   and manifest in isolated DB, non-demo DB image missing, protected DB/storage barriers,
   path traversal rejection, and zero password exposure in CLI commands/repr/errors.
"""

from __future__ import annotations

import base64
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import psycopg2
from psycopg2 import sql

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
LAB_DIR = ROOT_DIR.parent
PG_DIR = LAB_DIR / "03_postgres18_local_db"
CLI_SCRIPT = ROOT_DIR / "scripts" / "venue_backup_restore.py"
DB_V1_2_DIR = ROOT_DIR / "scripts" / "db_v1_2"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agroscan.services.backup_restore_service import (  # noqa: E402
    BACKUP_MANIFEST_FILENAME,
    BACKUP_MANIFEST_SCHEMA,
    CORE_TABLES,
    build_pg_dump_args,
    build_pg_env,
    build_pg_isready_args,
    build_pg_restore_args,
    build_psql_file_args,
    create_venue_backup,
    drop_isolated_database,
    generate_ephemeral_rsa_pss_signer,
    resolve_admin_db_config,
    resolve_pg_tool,
    restore_to_isolated_target,
    sign_lot_decision_in_db,
    verify_restored_environment,
    verify_rsa_pss_sha256,
)
from agroscan.services.database import DbConfig, get_connection, resolve_db_config  # noqa: E402
from agroscan.services.evidence_service import DEFAULT_CAPTURES_DIR  # noqa: E402

ISOLATED_SRC_DB = "agroscan_backup_src_test"
ISOLATED_TEST_DB = "agroscan_restore_verify_test"

# Valid 96x64 PNG bytes matching the demo fixture image format.
_SAMPLE_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAGAAAABACAIAAABqVuVZAAAAxElEQVR4nO3boQ0CQRBA0T2Cpjgk"
    "igqw1IClAhSSus6REAqggrufEHDv2dkxP2N3er7nwbLNygyBmgsKAgWBgkBBoCBQECgIFAQK26XB"
    "+X4av3Y5XL9bfD2O4w92+1u+cUFBoCBQECgIFAQKAgWBgkBBoCBQECgIFAQKAgWBgkBBoCBQECgI"
    "FAQKAgWBgkBBoCBQECgIFAQKAgWBwuQzyzoXFAQKAgWBgkBBoCBQECgIFAQKAgWBgkBBoCBQECgI"
    "FAQa6z6ofwwXSzGmLQAAAABJRU5ErkJggg=="
)


class TestBackupRestore3654(unittest.TestCase):
    """End-to-end backup, isolated restore, and verification tests against PostgreSQL 18."""

    _started_postgres: bool = False
    _user_dbname: str = ""
    source_db_cfg: DbConfig
    admin_db_cfg: DbConfig

    @classmethod
    def _is_pg_ready(cls, host: str, port: int) -> bool:
        pg_isready = resolve_pg_tool("pg_isready")
        proc = subprocess.run(
            build_pg_isready_args(pg_isready, host, port),
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0

    @classmethod
    def _run_psql_script(cls, db_cfg: DbConfig, sql_file: Path) -> None:
        if not sql_file.is_file():
            raise FileNotFoundError(f"Missing SQL seed script: {sql_file}")
        psql_bin = resolve_pg_tool("psql")
        proc = subprocess.run(
            build_psql_file_args(psql_bin, db_cfg, sql_file),
            env=build_pg_env(db_cfg.password),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "").strip()
            if db_cfg.password:
                err_msg = err_msg.replace(db_cfg.password, "[REDACTED]")
            raise RuntimeError(f"psql failed on {sql_file.name} (exit {proc.returncode}): {err_msg}")

    @classmethod
    def _stop_postgres_if_started(cls) -> None:
        if cls._started_postgres:
            stop_ps1 = PG_DIR / "Stop-Postgres18.ps1"
            if stop_ps1.is_file():
                subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(stop_ps1),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )

    @classmethod
    def setUpClass(cls) -> None:
        base_db_cfg = resolve_db_config()
        cls._user_dbname = base_db_cfg.dbname
        cls.source_db_cfg = replace(base_db_cfg, dbname=ISOLATED_SRC_DB)
        cls.admin_db_cfg = resolve_admin_db_config(cls.source_db_cfg)
        cls._started_postgres = False

        if not cls._is_pg_ready(cls.source_db_cfg.host, cls.source_db_cfg.port):
            start_ps1 = PG_DIR / "Start-Postgres18.ps1"
            if not start_ps1.is_file():
                raise unittest.SkipTest(
                    f"PostgreSQL 18 is not reachable at {cls.source_db_cfg.host}:{cls.source_db_cfg.port} "
                    f"and {start_ps1} is not present."
                )
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(start_ps1),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0 or not cls._is_pg_ready(
                cls.source_db_cfg.host, cls.source_db_cfg.port
            ):
                raise RuntimeError(
                    f"Failed to start PostgreSQL 18 (exit {proc.returncode}): {proc.stderr or proc.stdout}"
                )
            cls._started_postgres = True

        try:
            drop_isolated_database(
                ISOLATED_TEST_DB,
                cls.admin_db_cfg,
                forbidden_names=[cls._user_dbname],
            )
            drop_isolated_database(
                ISOLATED_SRC_DB,
                cls.admin_db_cfg,
                forbidden_names=[cls._user_dbname],
            )

            admin_maint_cfg = replace(cls.admin_db_cfg, dbname="postgres")
            conn = get_connection(admin_maint_cfg)
            try:
                conn.autocommit = True
                with conn.cursor() as cur:
                    cur.execute(
                        sql.SQL("CREATE DATABASE {} ENCODING 'UTF8'").format(
                            sql.Identifier(ISOLATED_SRC_DB)
                        )
                    )
            finally:
                conn.close()

            cls._run_psql_script(cls.admin_db_cfg, DB_V1_2_DIR / "01_schema.sql")
            cls._run_psql_script(cls.admin_db_cfg, DB_V1_2_DIR / "02_seed.sql")

            with get_connection(cls.admin_db_cfg) as src_conn:
                with src_conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'agro_user'")
                    has_agro_user = cur.fetchone() is not None
                src_conn.rollback()

            if has_agro_user and (DB_V1_2_DIR / "03_grant_app.sql").is_file():
                cls._run_psql_script(cls.admin_db_cfg, DB_V1_2_DIR / "03_grant_app.sql")
        except psycopg2.errors.InsufficientPrivilege as exc:
            try:
                drop_isolated_database(
                    ISOLATED_TEST_DB,
                    cls.admin_db_cfg,
                    forbidden_names=[cls._user_dbname],
                )
            finally:
                try:
                    drop_isolated_database(
                        ISOLATED_SRC_DB,
                        cls.admin_db_cfg,
                        forbidden_names=[cls._user_dbname],
                    )
                finally:
                    cls._stop_postgres_if_started()
            raise unittest.SkipTest(
                "PostgreSQL admin user with CREATEDB privilege is required for isolated "
                "backup/restore tests (configure AGROSCAN_DB_ADMIN_USER / "
                f"AGROSCAN_DB_ADMIN_PASSWORD or PGUSER_ADMIN / PGPASSWORD_ADMIN): {exc}"
            ) from exc
        except Exception:
            try:
                drop_isolated_database(
                    ISOLATED_TEST_DB,
                    cls.admin_db_cfg,
                    forbidden_names=[cls._user_dbname],
                )
            finally:
                try:
                    drop_isolated_database(
                        ISOLATED_SRC_DB,
                        cls.admin_db_cfg,
                        forbidden_names=[cls._user_dbname],
                    )
                finally:
                    cls._stop_postgres_if_started()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            try:
                drop_isolated_database(
                    ISOLATED_TEST_DB,
                    cls.admin_db_cfg,
                    forbidden_names=[cls._user_dbname],
                )
            finally:
                drop_isolated_database(
                    ISOLATED_SRC_DB,
                    cls.admin_db_cfg,
                    forbidden_names=[cls._user_dbname],
                )
        finally:
            cls._stop_postgres_if_started()

    def setUp(self) -> None:
        self.target_db_cfg = replace(self.source_db_cfg, dbname=ISOLATED_TEST_DB)
        self.addCleanup(self._cleanup_isolated_db)

    def _cleanup_isolated_db(self) -> None:
        drop_isolated_database(
            ISOLATED_TEST_DB,
            self.admin_db_cfg,
            forbidden_names=[self._user_dbname, self.source_db_cfg.dbname],
        )

    def _run_cli(self, cli_args: list[str]) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["QT_QPA_PLATFORM"] = "offscreen"
        return subprocess.run(
            [sys.executable, "-B", str(CLI_SCRIPT), *cli_args],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    def test_happy_path_backup_restore_verify_cli_and_ephemeral_signer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_storage = root / "src_captures"
            backup_dir = root / "backup_bundle"
            dst_storage = root / "dst_captures"
            src_img = src_storage / "2026-11-28" / "INS-HAPPY-01" / "ev_01_sample.png"
            src_img.parent.mkdir(parents=True, exist_ok=True)
            src_img.write_bytes(_SAMPLE_PNG_BYTES)

            manifest = create_venue_backup(
                self.source_db_cfg,
                src_storage,
                backup_dir,
                admin_db_config=self.admin_db_cfg,
            )
            self.assertEqual(manifest.schema_version, BACKUP_MANIFEST_SCHEMA)
            self.assertEqual(manifest.source_dbname, self.source_db_cfg.dbname)
            self.assertEqual(set(manifest.table_counts.keys()), set(CORE_TABLES))
            self.assertGreaterEqual(manifest.table_counts["lot_decisions"], 1)
            self.assertEqual(len(manifest.images), 1)
            self.assertEqual(manifest.images[0]["relative_path"], "2026-11-28/INS-HAPPY-01/ev_01_sample.png")
            self.assertIsNotNone(manifest.khang_ai_manifest_sha256)

            restore_report = restore_to_isolated_target(
                backup_dir,
                self.target_db_cfg,
                dst_storage,
                source_db_config=self.source_db_cfg,
                source_storage_root=src_storage,
                admin_db_config=self.admin_db_cfg,
            )
            self.assertEqual(restore_report.target_dbname, ISOLATED_TEST_DB)
            self.assertEqual(restore_report.restored_image_count, 1)
            self.assertEqual(restore_report.table_counts, manifest.table_counts)

            verify_report = verify_restored_environment(
                backup_dir,
                self.target_db_cfg,
                dst_storage,
                admin_db_config=self.admin_db_cfg,
            )
            self.assertTrue(verify_report.passed, verify_report)
            self.assertEqual(verify_report.table_counts_checked, 11)
            self.assertEqual(verify_report.table_count_mismatches, [])
            self.assertEqual(verify_report.images_checked, 1)
            self.assertEqual(verify_report.missing_objects, [])
            self.assertEqual(verify_report.corrupted_objects, [])
            self.assertGreaterEqual(verify_report.decisions_checked, 1)
            self.assertEqual(verify_report.signature_failures, [])

            # Exercise Phase-3 reusable pure-Python RSA-PSS signer strictly inside isolated DB.
            admin_target_cfg = replace(self.admin_db_cfg, dbname=ISOLATED_TEST_DB)
            signer = generate_ephemeral_rsa_pss_signer()
            signed_info = sign_lot_decision_in_db(
                admin_target_cfg,
                lot_id=-120005,
                reviewer_id=-120004,
                outcome="reject",
                reason="Phase 3 ephemeral RSA-PSS isolated verification",
                signer=signer,
            )
            self.assertEqual(signed_info["version"], 2)

            # Re-verify using backup of the isolated DB to prove version 2 passes RFC 8017 verify too,
            # and verify without explicit admin_db_config so agro_user grants from 03_grant_app.sql are tested.
            backup_dir_v2 = root / "backup_v2"
            create_venue_backup(
                self.target_db_cfg,
                dst_storage,
                backup_dir_v2,
                admin_db_config=admin_target_cfg,
            )
            verify_v2 = verify_restored_environment(
                backup_dir_v2,
                self.target_db_cfg,
                dst_storage,
            )
            self.assertTrue(verify_v2.passed, verify_v2)
            self.assertEqual(verify_v2.decisions_checked, 2)
            self.assertEqual(verify_v2.signature_failures, [])

            # Verify CLI backup -> restore -> verify end-to-end.
            cli_backup_dir = root / "cli_backup"
            cli_dst_storage = root / "cli_dst"
            res_b = self._run_cli(
                [
                    "backup",
                    "--db-name",
                    self.source_db_cfg.dbname,
                    "--storage-root",
                    str(src_storage),
                    "--backup-dir",
                    str(cli_backup_dir),
                ]
            )
            self.assertEqual(res_b.returncode, 0, res_b.stdout + res_b.stderr)
            self.assertEqual(json.loads(res_b.stdout)["status"], "ok")

            res_r = self._run_cli(
                [
                    "restore",
                    "--db-name",
                    self.source_db_cfg.dbname,
                    "--storage-root",
                    str(src_storage),
                    "--backup-dir",
                    str(cli_backup_dir),
                    "--target-db",
                    ISOLATED_TEST_DB,
                    "--target-storage-root",
                    str(cli_dst_storage),
                ]
            )
            self.assertEqual(res_r.returncode, 0, res_r.stdout + res_r.stderr)
            self.assertEqual(json.loads(res_r.stdout)["status"], "ok")

            res_v = self._run_cli(
                [
                    "verify",
                    "--backup-dir",
                    str(cli_backup_dir),
                    "--target-db",
                    ISOLATED_TEST_DB,
                    "--target-storage-root",
                    str(cli_dst_storage),
                ]
            )
            self.assertEqual(res_v.returncode, 0, res_v.stdout + res_v.stderr)
            parsed_v = json.loads(res_v.stdout)
            self.assertTrue(parsed_v["report"]["passed"])
            self.assertGreaterEqual(parsed_v["report"]["decisions_checked"], 1)
            self.assertEqual(parsed_v["report"]["signature_failures"], [])

    def test_boundary_empty_storage_and_long_filenames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_src = root / "empty_src"
            empty_src.mkdir()
            empty_backup = root / "empty_backup"
            empty_dst = root / "empty_dst"

            manifest_empty = create_venue_backup(
                self.source_db_cfg,
                empty_src,
                empty_backup,
                admin_db_config=self.admin_db_cfg,
            )
            self.assertEqual(manifest_empty.images, [])
            restore_to_isolated_target(
                empty_backup,
                self.target_db_cfg,
                empty_dst,
                source_db_config=self.source_db_cfg,
                source_storage_root=empty_src,
                admin_db_config=self.admin_db_cfg,
            )
            verify_empty = verify_restored_environment(
                empty_backup,
                self.target_db_cfg,
                empty_dst,
                admin_db_config=self.admin_db_cfg,
            )
            self.assertTrue(verify_empty.passed, verify_empty)
            self.assertEqual(verify_empty.images_checked, 0)

            # Long filename with dashes and digits.
            long_src = root / "long_src"
            long_rel = (
                "2026-11-28/INS-20261128-999999/"
                "lot-001_box-0042_seq-000123456789_sha-0123456789abcdef0123456789abcdef.png"
            )
            long_file = long_src / long_rel
            long_file.parent.mkdir(parents=True, exist_ok=True)
            long_file.write_bytes(_SAMPLE_PNG_BYTES)

            long_backup = root / "long_backup"
            long_dst = root / "long_dst"
            create_venue_backup(
                self.source_db_cfg,
                long_src,
                long_backup,
                admin_db_config=self.admin_db_cfg,
            )
            restore_to_isolated_target(
                long_backup,
                self.target_db_cfg,
                long_dst,
                source_db_config=self.source_db_cfg,
                source_storage_root=long_src,
                admin_db_config=self.admin_db_cfg,
            )
            verify_long = verify_restored_environment(
                long_backup,
                self.target_db_cfg,
                long_dst,
                admin_db_config=self.admin_db_cfg,
            )
            self.assertTrue(verify_long.passed, verify_long)
            self.assertEqual(verify_long.images_checked, 1)
            self.assertTrue((long_dst / long_rel).is_file())

    def test_negative_missing_and_corrupted_images_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_storage = root / "src"
            backup_dir = root / "backup"
            dst_storage = root / "dst"
            rel = "2026-11-28/INS-NEG-01/ev_01.png"
            img_path = src_storage / rel
            img_path.parent.mkdir(parents=True, exist_ok=True)
            img_path.write_bytes(_SAMPLE_PNG_BYTES)

            create_venue_backup(
                self.source_db_cfg,
                src_storage,
                backup_dir,
                admin_db_config=self.admin_db_cfg,
            )
            restore_to_isolated_target(
                backup_dir,
                self.target_db_cfg,
                dst_storage,
                source_db_config=self.source_db_cfg,
                source_storage_root=src_storage,
                admin_db_config=self.admin_db_cfg,
            )

            restored_file = dst_storage / rel
            # 1. Corrupt 1 byte -> verify fails with 1 corrupted object.
            corrupted = bytearray(restored_file.read_bytes())
            corrupted[-1] ^= 0xFF
            restored_file.write_bytes(bytes(corrupted))

            rep_corrupt = verify_restored_environment(
                backup_dir,
                self.target_db_cfg,
                dst_storage,
                admin_db_config=self.admin_db_cfg,
            )
            self.assertFalse(rep_corrupt.passed)
            self.assertEqual(len(rep_corrupt.corrupted_objects), 1)
            self.assertEqual(rep_corrupt.missing_objects, [])

            # 2. Delete the file -> verify fails with 1 missing object & CLI returns non-zero.
            restored_file.unlink()
            rep_missing = verify_restored_environment(
                backup_dir,
                self.target_db_cfg,
                dst_storage,
                admin_db_config=self.admin_db_cfg,
            )
            self.assertFalse(rep_missing.passed)
            self.assertEqual(len(rep_missing.missing_objects), 1)
            self.assertEqual(rep_missing.corrupted_objects, [])

            cli_fail = self._run_cli(
                [
                    "verify",
                    "--backup-dir",
                    str(backup_dir),
                    "--target-db",
                    ISOLATED_TEST_DB,
                    "--target-storage-root",
                    str(dst_storage),
                ]
            )
            self.assertNotEqual(cli_fail.returncode, 0)
            self.assertFalse(json.loads(cli_fail.stdout)["report"]["passed"])

    def test_negative_tampered_signature_in_isolated_db_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_storage = root / "src"
            src_storage.mkdir()
            backup_dir = root / "backup"
            dst_storage = root / "dst"

            create_venue_backup(
                self.source_db_cfg,
                src_storage,
                backup_dir,
                admin_db_config=self.admin_db_cfg,
            )
            restore_to_isolated_target(
                backup_dir,
                self.target_db_cfg,
                dst_storage,
                source_db_config=self.source_db_cfg,
                source_storage_root=src_storage,
                admin_db_config=self.admin_db_cfg,
            )

            admin_target_cfg = replace(self.admin_db_cfg, dbname=ISOLATED_TEST_DB)
            with get_connection(admin_target_cfg) as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT signature, certificate_der, manifest_bytes FROM agroscan.lot_decisions WHERE lot_id = -120005"
                )
                orig_sig, orig_cert, orig_manifest = (bytes(x) for x in cur.fetchone())
                self.assertTrue(verify_rsa_pss_sha256(orig_cert, orig_manifest, orig_sig))

                tampered_sig = bytearray(orig_sig)
                tampered_sig[0] ^= 0x01
                self.assertFalse(
                    verify_rsa_pss_sha256(orig_cert, orig_manifest, bytes(tampered_sig))
                )

                # Temporarily disable immutability trigger ONLY on the isolated test DB, then re-enable.
                cur.execute("ALTER TABLE agroscan.lot_decisions DISABLE TRIGGER retain_decisions")
                try:
                    cur.execute(
                        "UPDATE agroscan.lot_decisions SET signature = %s WHERE lot_id = -120005",
                        (bytes(tampered_sig),),
                    )
                finally:
                    cur.execute("ALTER TABLE agroscan.lot_decisions ENABLE TRIGGER retain_decisions")
                conn.commit()

            rep_tampered = verify_restored_environment(
                backup_dir,
                self.target_db_cfg,
                dst_storage,
                admin_db_config=admin_target_cfg,
            )
            self.assertFalse(rep_tampered.passed)
            self.assertGreaterEqual(len(rep_tampered.signature_failures), 1)
            self.assertTrue(
                any(f["check"] == "rsa_pss_crypto" for f in rep_tampered.signature_failures)
            )

            # Also test tampering manifest_bytes while keeping signature unchanged -> catches payload & crypto mismatch.
            tampered_manifest = orig_manifest.replace(b'"d":1', b'"d":0', 1)
            self.assertNotEqual(tampered_manifest, orig_manifest)
            with get_connection(admin_target_cfg) as conn, conn.cursor() as cur:
                cur.execute("ALTER TABLE agroscan.lot_decisions DISABLE TRIGGER retain_decisions")
                try:
                    cur.execute(
                        "UPDATE agroscan.lot_decisions SET signature = %s, manifest_bytes = %s WHERE lot_id = -120005",
                        (orig_sig, tampered_manifest),
                    )
                finally:
                    cur.execute("ALTER TABLE agroscan.lot_decisions ENABLE TRIGGER retain_decisions")
                conn.commit()

            rep_manifest_tampered = verify_restored_environment(
                backup_dir,
                self.target_db_cfg,
                dst_storage,
                admin_db_config=admin_target_cfg,
            )
            self.assertFalse(rep_manifest_tampered.passed)
            checks_failed = {f["check"] for f in rep_manifest_tampered.signature_failures}
            self.assertIn("decision_payload", checks_failed)
            self.assertIn("rsa_pss_crypto", checks_failed)

    def test_security_barriers_path_traversal_and_no_password_in_cli_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_storage = root / "src"
            src_storage.mkdir()
            nested_backup = src_storage / "nested_backup"
            with self.assertRaises(ValueError):
                create_venue_backup(
                    self.source_db_cfg,
                    src_storage,
                    nested_backup,
                    admin_db_config=self.admin_db_cfg,
                )

            backup_dir = root / "backup"
            dst_storage = root / "dst"
            img_path = src_storage / "2026-11-28" / "ok.png"
            img_path.parent.mkdir(parents=True, exist_ok=True)
            img_path.write_bytes(_SAMPLE_PNG_BYTES)

            create_venue_backup(
                self.source_db_cfg,
                src_storage,
                backup_dir,
                admin_db_config=self.admin_db_cfg,
            )

            # 1. Forbidden target DB names (including agroscan, agroscan_dev, source_dbname, invalid chars).
            for bad_db in (
                "agroscan",
                "AGROSCAN",
                "agroscan_dev",
                self.source_db_cfg.dbname,
                "postgres",
                "template0",
                "template1",
                "",
                "bad-db;drop",
            ):
                with self.assertRaises(ValueError, msg=f"Should reject target_dbname={bad_db!r}"):
                    restore_to_isolated_target(
                        backup_dir,
                        replace(self.source_db_cfg, dbname=bad_db),
                        dst_storage,
                        source_db_config=self.source_db_cfg,
                        source_storage_root=src_storage,
                        admin_db_config=self.admin_db_cfg,
                    )

            # 2. Forbidden storage roots (source_storage_root and DEFAULT_CAPTURES_DIR).
            for bad_storage in (src_storage, DEFAULT_CAPTURES_DIR):
                with self.assertRaises(ValueError):
                    restore_to_isolated_target(
                        backup_dir,
                        self.target_db_cfg,
                        bad_storage,
                        source_db_config=self.source_db_cfg,
                        source_storage_root=src_storage,
                        admin_db_config=self.admin_db_cfg,
                    )

            # 3. Path traversal in backup_manifest.json must fail BEFORE writing any files.
            manifest_file = backup_dir / BACKUP_MANIFEST_FILENAME
            original_manifest_text = manifest_file.read_text(encoding="utf-8")
            evil_target = root / "evil.png"
            try:
                for bad_rel in ("../../evil.png", "/abs/evil.png", r"C:\evil.png", "a/../b.png"):
                    tampered = json.loads(original_manifest_text)
                    tampered["images"] = [
                        {
                            "relative_path": bad_rel,
                            "size_bytes": len(_SAMPLE_PNG_BYTES),
                            "sha256": hashlib.sha256(_SAMPLE_PNG_BYTES).hexdigest(),
                        }
                    ]
                    manifest_file.write_text(json.dumps(tampered), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        restore_to_isolated_target(
                            backup_dir,
                            self.target_db_cfg,
                            dst_storage,
                            source_db_config=self.source_db_cfg,
                            source_storage_root=src_storage,
                            admin_db_config=self.admin_db_cfg,
                        )
                    self.assertFalse(evil_target.exists())
                    self.assertFalse(dst_storage.exists())
            finally:
                manifest_file.write_text(original_manifest_text, encoding="utf-8")

            # 4. Verify CLI arg builders & signer repr NEVER leak secrets/passwords.
            secret_pw = "SuperSecret_Db_Pass_987654"
            secret_cfg = DbConfig("127.0.0.1", 5432, ISOLATED_TEST_DB, "postgres", secret_pw)
            cmd_lists = [
                build_pg_dump_args("pg_dump", secret_cfg, root / "d.dump"),
                build_pg_restore_args("pg_restore", secret_cfg, root / "d.dump"),
                build_psql_file_args("psql", secret_cfg, root / "grant.sql"),
                build_pg_isready_args("pg_isready", "127.0.0.1", 5432),
            ]
            for argv in cmd_lists:
                joined = " ".join(argv)
                self.assertNotIn(secret_pw, joined)
                self.assertNotIn("PGPASSWORD", joined)

            # Ensure CLI rejects --password flag on the command line.
            bad_cli = self._run_cli(
                [
                    "verify",
                    "--backup-dir",
                    str(backup_dir),
                    "--target-db",
                    ISOLATED_TEST_DB,
                    "--target-storage-root",
                    str(dst_storage),
                    "--password",
                    secret_pw,
                ]
            )
            self.assertNotEqual(bad_cli.returncode, 0)

    def test_cross_audit_overlong_db_atomic_refresh_and_concurrent_snapshot(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_storage = root / "src"
            backup_dir = root / "backup"
            dst_storage = root / "dst"
            img_1 = src_storage / "2026-11-28" / "ev_01.png"
            img_1.parent.mkdir(parents=True, exist_ok=True)
            img_1.write_bytes(_SAMPLE_PNG_BYTES)

            manifest_v1 = create_venue_backup(
                self.source_db_cfg,
                src_storage,
                backup_dir,
                admin_db_config=self.admin_db_cfg,
            )

            # 1. PostgreSQL 63-byte identifier truncation guard on restore targets and source names.
            long_src = "a" * 63
            with self.assertRaises(ValueError):
                restore_to_isolated_target(
                    backup_dir,
                    replace(self.source_db_cfg, dbname=long_src + "_restore"),
                    dst_storage,
                    source_db_config=replace(self.source_db_cfg, dbname=long_src),
                    source_storage_root=src_storage,
                    admin_db_config=self.admin_db_cfg,
                )

            # 2. Failed refresh after dump creation must preserve previous usable backup bundle.
            img_2 = src_storage / "2026-11-28" / "ev_02.png"
            img_2.write_bytes(_SAMPLE_PNG_BYTES + b"NEW")
            with patch(
                "agroscan.services.backup_restore_service._atomic_copy_verified",
                side_effect=OSError("Simulated disk full during capture copy"),
            ):
                with self.assertRaises(OSError):
                    create_venue_backup(
                        self.source_db_cfg,
                        src_storage,
                        backup_dir,
                        admin_db_config=self.admin_db_cfg,
                    )

            restore_to_isolated_target(
                backup_dir,
                self.target_db_cfg,
                dst_storage,
                source_db_config=self.source_db_cfg,
                source_storage_root=src_storage,
                admin_db_config=self.admin_db_cfg,
            )
            verify_prev = verify_restored_environment(
                backup_dir,
                self.target_db_cfg,
                dst_storage,
                admin_db_config=self.admin_db_cfg,
            )
            self.assertTrue(verify_prev.passed, verify_prev)
            self.assertEqual(len(manifest_v1.images), 1)
            self.assertEqual(verify_prev.images_checked, 1)

            # 3. Concurrent DB commit between table_counts and pg_dump must NOT cause snapshot skew.
            iso_src_db = "agroscan_restore_src_test"
            self.addCleanup(
                drop_isolated_database,
                iso_src_db,
                self.admin_db_cfg,
                forbidden_names=[self.source_db_cfg.dbname],
            )
            iso_src_cfg = replace(self.source_db_cfg, dbname=iso_src_db)
            iso_src_admin_cfg = replace(self.admin_db_cfg, dbname=iso_src_db)
            iso_src_storage = root / "iso_src_captures"
            restore_to_isolated_target(
                backup_dir,
                iso_src_cfg,
                iso_src_storage,
                source_db_config=self.source_db_cfg,
                source_storage_root=src_storage,
                admin_db_config=self.admin_db_cfg,
            )

            import agroscan.services.backup_restore_service as br_mod

            orig_count_tables = br_mod._count_core_tables
            committed_during_backup = {"done": False}

            def _counting_with_concurrent_write(conn):
                counts = orig_count_tables(conn)
                if not committed_during_backup["done"]:
                    committed_during_backup["done"] = True
                    with get_connection(iso_src_admin_cfg) as wconn, wconn.cursor() as wcur:
                        wcur.execute(
                            """
                            INSERT INTO agroscan.audit_logs (
                                actor_id, action, target_type, target_key, details
                            )
                            VALUES (%s, %s, %s, %s, %s::jsonb)
                            """,
                            (
                                -120001,
                                "CONCURRENT_TEST",
                                "system",
                                "snapshot_skew",
                                json.dumps({"note": "concurrent write mid-backup"}),
                            ),
                        )
                        wconn.commit()
                return counts

            concurrent_backup = root / "concurrent_backup"
            concurrent_dst = root / "concurrent_dst"
            with patch.object(
                br_mod, "_count_core_tables", side_effect=_counting_with_concurrent_write
            ):
                conc_manifest = create_venue_backup(
                    iso_src_cfg,
                    iso_src_storage,
                    concurrent_backup,
                    admin_db_config=iso_src_admin_cfg,
                )

            conc_restore = restore_to_isolated_target(
                concurrent_backup,
                self.target_db_cfg,
                concurrent_dst,
                source_db_config=iso_src_cfg,
                source_storage_root=iso_src_storage,
                admin_db_config=self.admin_db_cfg,
            )
            self.assertEqual(conc_restore.table_counts, conc_manifest.table_counts)

    def test_codex_v3_ancestor_backup_dir_rejected_and_concurrent_publish_consistent(self) -> None:
        import threading
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Ancestor backup_dir (X) above source storage_root (X/captures/subdir) MUST be rejected
            #    before touching or deleting source/sibling files.
            ancestor_backup = root / "ancestor_root"
            src_subdir = ancestor_backup / "captures" / "subdir"
            sibling_file = ancestor_backup / "captures" / "sibling.txt"
            src_subdir.mkdir(parents=True, exist_ok=True)
            src_img = src_subdir / "ev_keep.png"
            src_img.write_bytes(_SAMPLE_PNG_BYTES)
            sibling_file.write_text("keep-sibling", encoding="utf-8")

            with self.assertRaises(ValueError):
                create_venue_backup(
                    self.source_db_cfg,
                    src_subdir,
                    ancestor_backup,
                    admin_db_config=self.admin_db_cfg,
                )
            self.assertTrue(src_img.is_file(), "Source capture file was destroyed")
            self.assertEqual(sibling_file.read_text(encoding="utf-8"), "keep-sibling")
            self.assertFalse((ancestor_backup / "backup_manifest.json").exists())

            # 2. Concurrent writers targeting the same backup_dir must serialize publication
            #    so db.dump, captures/, and backup_manifest.json always belong to one writer.
            src_a = root / "src_a"
            src_b = root / "src_b"
            shared_backup = root / "shared_backup"
            (src_a / "batch_a").mkdir(parents=True, exist_ok=True)
            (src_b / "batch_b").mkdir(parents=True, exist_ok=True)
            (src_a / "batch_a" / "a.png").write_bytes(_SAMPLE_PNG_BYTES + b"WRITER_A")
            (src_b / "batch_b" / "b.png").write_bytes(_SAMPLE_PNG_BYTES + b"WRITER_B")

            import agroscan.services.backup_restore_service as br_mod

            orig_replace = os.replace
            entered_pub = threading.Event()
            release_writer_a = threading.Event()
            writer_a_tid = {"id": None}
            errors: list[BaseException] = []

            def _interleaving_replace(src, dst):
                res = orig_replace(src, dst)
                if Path(dst) == shared_backup / "db.dump" and threading.get_ident() == writer_a_tid["id"]:
                    entered_pub.set()
                    release_writer_a.wait(timeout=1.5)
                return res

            def _run_writer(storage_dir: Path, is_a: bool) -> None:
                try:
                    if is_a:
                        writer_a_tid["id"] = threading.get_ident()
                    else:
                        entered_pub.wait(timeout=5.0)
                    create_venue_backup(
                        self.source_db_cfg,
                        storage_dir,
                        shared_backup,
                        admin_db_config=self.admin_db_cfg,
                    )
                except BaseException as exc:  # pragma: no cover - surfaced via assertion
                    errors.append(exc)
                finally:
                    if not is_a:
                        release_writer_a.set()

            with patch.object(br_mod.os, "replace", side_effect=_interleaving_replace):
                t_a = threading.Thread(target=_run_writer, args=(src_a, True))
                t_b = threading.Thread(target=_run_writer, args=(src_b, False))
                t_a.start()
                t_b.start()
                t_a.join(timeout=30.0)
                t_b.join(timeout=30.0)

            self.assertEqual(errors, [], f"Concurrent backup failed: {errors}")

            # Verify final bundle is 100% internally consistent (db.dump + captures + manifest).
            manifest_data = json.loads(
                (shared_backup / "backup_manifest.json").read_text(encoding="utf-8")
            )
            dump_sha = hashlib.sha256((shared_backup / "db.dump").read_bytes()).hexdigest()
            self.assertEqual(dump_sha, manifest_data["db_dump_sha256"])
            self.assertEqual(len(manifest_data["images"]), 1)
            rel_img = manifest_data["images"][0]["relative_path"]
            expected_img_sha = manifest_data["images"][0]["sha256"]
            actual_img = shared_backup / "captures" / Path(rel_img)
            self.assertTrue(actual_img.is_file(), f"Missing image {rel_img} from manifest")
            self.assertEqual(hashlib.sha256(actual_img.read_bytes()).hexdigest(), expected_img_sha)


if __name__ == "__main__":
    unittest.main()
