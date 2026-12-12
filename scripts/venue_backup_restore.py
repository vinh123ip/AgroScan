"""CLI for AgroScan venue backup, isolated restore, and integrity verification (3.6.5.4).

Passwords are NEVER accepted as CLI options; credentials are resolved from
environment variables, ``.env``, or ``03_postgres18_local_db/[runtime/]local-db-dev.env``.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
from typing import Optional

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agroscan.services.backup_restore_service import (  # noqa: E402
    create_venue_backup,
    resolve_admin_db_config,
    restore_to_isolated_target,
    verify_restored_environment,
)
from agroscan.services.database import DbConfig, resolve_db_config  # noqa: E402
from agroscan.services.evidence_service import resolve_storage_backend, resolve_storage_root  # noqa: E402
from agroscan.services.minio_storage_service import (  # noqa: E402
    MinioConfig,
    resolve_minio_config,
    validate_bucket_name,
    validate_minio_endpoint,
)


def _add_shared_db_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db-host", default=None, help="PostgreSQL host (default from .env).")
    parser.add_argument("--db-port", type=int, default=None, help="PostgreSQL port (default from .env).")
    parser.add_argument("--db-user", default=None, help="Application DB username (never pass password on CLI).")
    parser.add_argument("--admin-env", default=None, help="Optional path to local-db-dev.env for admin credentials.")
    parser.add_argument("--backup-dir", required=True, help="Directory holding backup_manifest.json and db.dump.")
    parser.add_argument(
        "--storage-backend",
        choices=("local_smb", "minio"),
        default=None,
        help="Evidence storage backend (default resolved from env/.env/settings).",
    )
    parser.add_argument("--minio-endpoint", default=None, help="MinIO endpoint host:port (credentials stay in .env).")
    parser.add_argument("--minio-bucket", default=None, help="Source MinIO bucket name.")
    parser.add_argument("--minio-secure", action="store_true", default=None, help="Use HTTPS for MinIO connection.")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="venue_backup_restore",
        description="AgroScan venue backup, isolated restore, and cryptographic integrity verification CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_backup = subparsers.add_parser("backup", help="Create a verified venue backup bundle.")
    _add_shared_db_args(p_backup)
    p_backup.add_argument("--db-name", default=None, help="Source database name (default from .env).")
    p_backup.add_argument(
        "--storage-root",
        default=None,
        help="Source captures directory (default resolved from settings/captures).",
    )
    p_backup.add_argument(
        "--ai-manifest",
        default=None,
        help="Optional path to khang_ai_manifest.json to pin SHA-256.",
    )

    p_restore = subparsers.add_parser(
        "restore", help="Restore a backup bundle strictly into an isolated DB & storage root."
    )
    _add_shared_db_args(p_restore)
    p_restore.add_argument(
        "--db-name",
        default=None,
        help="Optional source database name to additionally guard against overwriting.",
    )
    p_restore.add_argument(
        "--storage-root",
        default=None,
        help="Optional source storage root to additionally guard against overwriting.",
    )
    p_restore.add_argument("--target-db", required=True, help="Isolated target database name.")
    p_restore.add_argument(
        "--target-storage-root", required=True, help="Isolated target captures directory."
    )
    p_restore.add_argument(
        "--target-minio-bucket",
        default=None,
        help="Isolated target MinIO bucket name (required when restoring with --storage-backend minio).",
    )

    p_verify = subparsers.add_parser(
        "verify", help="Verify table counts, restored files, and RSA-PSS signatures."
    )
    _add_shared_db_args(p_verify)
    p_verify.add_argument("--target-db", required=True, help="Restored target database name.")
    p_verify.add_argument(
        "--target-storage-root", required=True, help="Restored target captures directory."
    )
    p_verify.add_argument(
        "--target-minio-bucket",
        default=None,
        help="Restored target MinIO bucket name (for MinIO verification).",
    )

    return parser


def _resolve_app_config(
    *,
    db_host: Optional[str],
    db_port: Optional[int],
    db_name: Optional[str],
    db_user: Optional[str],
) -> DbConfig:
    base = resolve_db_config()
    env_pw = os.environ.get("PGPASSWORD", "").strip()
    return DbConfig(
        host=(db_host or base.host).strip(),
        port=int(db_port if db_port is not None else base.port),
        dbname=(db_name or base.dbname).strip(),
        user=(db_user or base.user).strip(),
        password=base.password or env_pw,
        connect_timeout_s=base.connect_timeout_s,
    )


def _resolve_minio_cli_config(
    args: argparse.Namespace,
    *,
    bucket_override: Optional[str] = None,
    require_explicit_target: bool = False,
) -> Optional[MinioConfig]:
    backend = args.storage_backend or resolve_storage_backend()
    if backend != "minio" and not bucket_override and not args.minio_endpoint and not args.minio_bucket:
        return None
    if require_explicit_target and not bucket_override:
        raise ValueError("--target-minio-bucket is required for MinIO restore/verify.")
    base = resolve_minio_config()
    endpoint = validate_minio_endpoint(args.minio_endpoint or base.endpoint)
    bucket = validate_bucket_name(bucket_override or args.minio_bucket or base.bucket)
    secure = bool(args.minio_secure) if args.minio_secure is not None else base.secure
    return MinioConfig(
        endpoint=endpoint,
        bucket=bucket,
        access_key=base.access_key,
        secret_key=base.secret_key,
        secure=secure,
        region=base.region,
        object_lock=base.object_lock,
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "backup":
            src_cfg = _resolve_app_config(
                db_host=args.db_host,
                db_port=args.db_port,
                db_name=args.db_name,
                db_user=args.db_user,
            )
            admin_cfg = resolve_admin_db_config(src_cfg, env_path=args.admin_env)
            minio_cfg = _resolve_minio_cli_config(args)
            storage_root = (
                Path(args.storage_root)
                if args.storage_root
                else (None if minio_cfg is not None else resolve_storage_root())
            )
            manifest = create_venue_backup(
                src_cfg,
                storage_root,
                Path(args.backup_dir),
                admin_db_config=admin_cfg,
                ai_manifest_path=args.ai_manifest,
                minio_config=minio_cfg,
            )
            print(json.dumps({"status": "ok", "command": "backup", "manifest": asdict(manifest)}, indent=2, ensure_ascii=False))
            return 0

        if args.command == "restore":
            src_guard_cfg = (
                _resolve_app_config(
                    db_host=args.db_host,
                    db_port=args.db_port,
                    db_name=args.db_name,
                    db_user=args.db_user,
                )
                if args.db_name
                else None
            )
            target_cfg = _resolve_app_config(
                db_host=args.db_host,
                db_port=args.db_port,
                db_name=args.target_db,
                db_user=args.db_user,
            )
            admin_cfg = resolve_admin_db_config(target_cfg, env_path=args.admin_env)
            backend = args.storage_backend or resolve_storage_backend()
            target_minio_cfg = (
                _resolve_minio_cli_config(
                    args,
                    bucket_override=args.target_minio_bucket,
                    require_explicit_target=True,
                )
                if (backend == "minio" or args.target_minio_bucket)
                else None
            )
            report = restore_to_isolated_target(
                Path(args.backup_dir),
                target_cfg,
                Path(args.target_storage_root),
                source_db_config=src_guard_cfg,
                source_storage_root=args.storage_root,
                admin_db_config=admin_cfg,
                target_minio_config=target_minio_cfg,
                source_minio_bucket=args.minio_bucket,
            )
            print(json.dumps({"status": "ok", "command": "restore", "report": asdict(report)}, indent=2, ensure_ascii=False))
            return 0

        if args.command == "verify":
            target_cfg = _resolve_app_config(
                db_host=args.db_host,
                db_port=args.db_port,
                db_name=args.target_db,
                db_user=args.db_user,
            )
            admin_cfg = resolve_admin_db_config(target_cfg, env_path=args.admin_env)
            backend = args.storage_backend or resolve_storage_backend()
            target_minio_cfg = (
                _resolve_minio_cli_config(
                    args,
                    bucket_override=args.target_minio_bucket,
                    require_explicit_target=True,
                )
                if (backend == "minio" or args.target_minio_bucket)
                else None
            )
            report = verify_restored_environment(
                Path(args.backup_dir),
                target_cfg,
                Path(args.target_storage_root),
                admin_db_config=admin_cfg,
                target_minio_config=target_minio_cfg,
            )
            payload = {
                "status": "ok" if report.passed else "failed",
                "command": "verify",
                "report": asdict(report),
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0 if report.passed else 1

        parser.error(f"Unknown command: {args.command}")
        return 2
    except Exception as exc:
        print(
            json.dumps(
                {
                    "status": "error",
                    "command": getattr(args, "command", None),
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
