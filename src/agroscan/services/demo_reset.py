"""One-command dev PostgreSQL database reset for AgroScan demos."""

from getpass import getpass
import os
from pathlib import Path

import psycopg2
from psycopg2.extensions import quote_ident

from agroscan.models.inspection_models import BoxCode
from agroscan.models.user_models import Role
from agroscan.services.database import parse_env_file, resolve_db_config
from agroscan.services.postgres_repository import PostgresRepository
from agroscan.services.sampling import (
    DEMO_FRESH_ORDERS,
    DEMO_FRESH_SEED_PREFIX,
    demo_rule_n,
    sample_positions,
)

_SQL_DIR = Path(__file__).resolve().parents[3] / "scripts" / "db_v1_2"

_DEMO_ACCOUNTS: tuple[tuple[str, str, Role, str], ...] = (
    ("admin", "Demo Admin", Role.ADMIN, "admin123"),
    ("inspector", "Demo Inspector", Role.INSPECTOR, "inspector123"),
    ("reviewer", "Demo Reviewer", Role.REVIEWER, "reviewer123"),
)


def _env_or_file(key: str, file_env: dict[str, str], default: str = "") -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    return file_env.get(key, "").strip() or default


def reset_demo_database(settings) -> None:
    """Drop and re-seed the ``*_dev`` PostgreSQL ``agroscan`` schema with demo accounts and fresh orders."""
    cfg = resolve_db_config(settings)
    if not cfg.dbname.endswith("_dev"):
        raise ValueError(
            f"Refusing to reset database '{cfg.dbname}': "
            "reset is only allowed on a database whose name ends with '_dev'."
        )

    file_env = parse_env_file()
    admin_user = _env_or_file("AGROSCAN_DB_ADMIN_USER", file_env, "postgres")
    admin_password = _env_or_file("AGROSCAN_DB_ADMIN_PASSWORD", file_env)
    if not admin_password:
        admin_password = getpass(f"PostgreSQL password for admin user '{admin_user}': ")

    print(f"Target dev database: {cfg.host}:{cfg.port}/{cfg.dbname} (app role: {cfg.user})")
    print("WARNING: This will DROP SCHEMA agroscan CASCADE and recreate all demo data.")
    confirm = input("Type RESET to drop schema agroscan: ").strip()
    if confirm != "RESET":
        raise ValueError("Reset aborted by user.")

    conn = psycopg2.connect(
        host=cfg.host,
        port=cfg.port,
        dbname=cfg.dbname,
        user=admin_user,
        password=admin_password,
    )
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("DROP SCHEMA IF EXISTS agroscan CASCADE")
            for filename in ("01_schema.sql", "02_seed.sql", "03_grant_app.sql"):
                sql_text = (_SQL_DIR / filename).read_text(encoding="utf-8")
                if filename == "03_grant_app.sql" and cfg.user != "agro_user":
                    sql_text = sql_text.replace("agro_user", quote_ident(cfg.user, conn))
                cur.execute(sql_text)
    finally:
        conn.close()

    repo = PostgresRepository(settings)
    for login, display, role, password in _DEMO_ACCOUNTS:
        repo.save_user(login, display, role, password=password, create_only=True)

    imported, errors = repo.import_orders(
        DEMO_FRESH_ORDERS,
        actor="admin",
        source_file="demo/fresh-orders.csv",
        sample_seed_prefix=DEMO_FRESH_SEED_PREFIX,
    )
    if errors or imported != len(DEMO_FRESH_ORDERS):
        raise ValueError(f"Failed to seed fresh demo orders: {errors}")

    print("\nDemo database reset complete. Accounts created (for dev DB only):")
    for login, _, role, password in _DEMO_ACCOUNTS:
        print(f"  - {role.value:<9} {login} / {password}")

    print("\nFresh pre-locked orders (deterministic sampled QR codes):")
    for row in DEMO_FRESH_ORDERS:
        order_code = str(row["order_code"])
        total = int(row["total_boxes"])
        n = demo_rule_n(total)
        seed = f"{DEMO_FRESH_SEED_PREFIX}-{order_code}"
        positions = sorted(sample_positions(seed, total, n))
        qrs = ", ".join(BoxCode(order_code, pos, total).text for pos in positions)
        print(f"  - {order_code} ({row['product_code']}, {n}/{total}): {qrs}")
    print("\nWARNING: Accounts above use fixed demo passwords — use on a dev DB only.")
