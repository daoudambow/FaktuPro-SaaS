"""Migration des données FaktuPro de SQLite vers PostgreSQL.

Prérequis :
    pip install -r requirements-postgres.txt
    Une base PostgreSQL vide et un utilisateur ayant les droits de création.

Exemple :
    python tools/migrate_sqlite_to_postgres.py \
        --sqlite instance/faktupro.sqlite \
        --dsn "postgresql://faktupro:motdepasse@localhost:5432/faktupro" \
        --schema faktupro/schema_postgres.sql

Le script crée le schéma cible, copie toutes les tables dans l'ordre des clés
étrangères et réaligne les séquences. Il est idempotent sur les lignes déjà
présentes (ON CONFLICT DO NOTHING). Sauvegardez toujours SQLite avant migration.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

TABLES = [
    "plans",
    "currencies",
    "users",
    "companies",
    "expenses",
    "suppliers",
    "supplier_invoices",
    "supplier_payments",
    "memberships",
    "settings",
    "company_currencies",
    "subscriptions",
    "billing_transactions",
    "clients",
    "products",
    "invoices",
    "credit_notes",
    "credit_approvals",
    "stock_movements",
    "invoice_items",
    "payments",
    "payment_receipts",
    "activity_log",
    "auth_tokens",
    "invitations",
    "login_attempts",
    "email_outbox",
    "schema_migrations",
    "user_sessions",
    "user_backup_codes",
    "totp_pending",
    "branding_files",
    "public_profiles",
    "quote_requests",
]

TABLES_WITH_ID = [t for t in TABLES if t not in ("settings", "company_currencies", "totp_pending")]


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def migrate(sqlite_path: str, dsn: str, schema_path: str) -> None:
    try:
        import psycopg
    except ImportError:
        raise SystemExit("psycopg est requis : pip install -r requirements-postgres.txt")

    schema = Path(schema_path).read_text(encoding="utf-8")
    src = sqlite3.connect(sqlite_path)
    src.row_factory = sqlite3.Row
    try:
        with psycopg.connect(dsn, autocommit=False) as dst:
            with dst.cursor() as cur:
                cur.execute(schema)
            total = 0
            for table in TABLES:
                columns = _sqlite_columns(src, table)
                if not columns:
                    continue
                rows = src.execute(f"SELECT {', '.join(columns)} FROM {table}").fetchall()
                if not rows:
                    continue
                quoted = ", ".join(f'"{col}"' for col in columns)
                placeholders = ", ".join(["%s"] * len(columns))
                sql = f'INSERT INTO "{table}" ({quoted}) VALUES ({placeholders}) ON CONFLICT DO NOTHING'
                with dst.cursor() as cur:
                    cur.executemany(sql, [tuple(row[col] for col in columns) for row in rows])
                    if table in TABLES_WITH_ID and "id" in columns:
                        cur.execute(
                            f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                            f"COALESCE((SELECT MAX(id) FROM \"{table}\"), 1), true)"
                        )
                total += len(rows)
                print(f"  {table}: {len(rows)} ligne(s)")
            dst.commit()
            print(f"Migration terminée : {total} ligne(s) copiée(s) vers PostgreSQL.")
    finally:
        src.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migre une base FaktuPro SQLite vers PostgreSQL.")
    parser.add_argument("--sqlite", default="instance/faktupro.sqlite", help="Chemin de la base SQLite source.")
    parser.add_argument("--dsn", required=True, help="Chaîne de connexion PostgreSQL (postgresql://user:pass@host/db).")
    parser.add_argument(
        "--schema",
        default=str(Path(__file__).resolve().parent.parent / "faktupro" / "schema_postgres.sql"),
        help="Chemin du schéma PostgreSQL.",
    )
    args = parser.parse_args(argv)
    if not Path(args.sqlite).exists():
        print(f"Base SQLite introuvable : {args.sqlite}", file=sys.stderr)
        return 1
    migrate(args.sqlite, args.dsn, args.schema)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
