"""Accès base de données SQLite, schéma SaaS et migration depuis l'ancienne version."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from flask import current_app, g

from .billing import ensure_subscription, seed_plans, set_subscription_period
from .currency import CURRENCIES

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if path != ":memory:":
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
    return row is not None


def _seed_reference(conn: sqlite3.Connection) -> None:
    for code, info in CURRENCIES.items():
        conn.execute(
            "INSERT INTO currencies (code, name, symbol, decimals) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(code) DO NOTHING",
            (code, info["name"], info["symbol"], int(info["decimals"])),
        )
    seed_plans(conn)


def _unique_slug(conn: sqlite3.Connection, base: str) -> str:
    slug = base or "entreprise"
    candidate = slug
    suffix = 2
    while conn.execute("SELECT 1 FROM companies WHERE slug = ?", (candidate,)).fetchone():
        candidate = f"{slug}-{suffix}"
        suffix += 1
    return candidate


def _migrate_legacy(conn: sqlite3.Connection) -> bool:
    """Migre une base FaktuPro mono-entreprise vers le schéma SaaS multi-entreprises."""
    if not _table_exists(conn, "clients") or "company_id" in _columns(conn, "clients"):
        return False

    legacy_tables = [
        "activity_log", "payments", "invoice_items", "invoices", "products", "clients", "settings", "users",
    ]
    existing = [t for t in legacy_tables if _table_exists(conn, t)]
    legacy_settings = {}
    if "settings" in existing:
        for row in conn.execute("SELECT key, value FROM settings").fetchall():
            legacy_settings[row[0]] = row[1]

    conn.execute("PRAGMA foreign_keys = OFF")
    conn.commit()
    for table in existing:
        conn.execute(f"ALTER TABLE {table} RENAME TO legacy_{table}")
    conn.commit()

    script = SCHEMA_PATH.read_text(encoding="utf-8")
    conn.executescript(script)
    _seed_reference(conn)

    # Utilisateurs
    first_admin_id = None
    if "users" in existing:
        for row in conn.execute("SELECT * FROM legacy_users ORDER BY id").fetchall():
            cur = conn.execute(
                "INSERT INTO users (id, name, email, password_hash, role, is_active, session_epoch, created_at, last_login) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["id"], row["name"], row["email"], row["password_hash"], row["role"],
                    row["is_active"], row["session_epoch"], row["created_at"], row["last_login"],
                ),
            )
            if row["role"] == "admin" and first_admin_id is None:
                first_admin_id = row["id"]
        if first_admin_id is not None:
            conn.execute("UPDATE users SET is_superadmin = 1 WHERE id = ?", (first_admin_id,))

    company_name = (legacy_settings.get("company_name") or "Mon Entreprise").strip() or "Mon Entreprise"
    legal_form = legacy_settings.get("company_legal_form") or ""
    country = legacy_settings.get("company_country") or ""
    cur = conn.execute(
        "INSERT INTO companies (name, slug, legal_form, base_currency, country, owner_user_id) VALUES (?, ?, ?, 'XOF', ?, ?)",
        (company_name, _unique_slug(conn, "entreprise-principale"), legal_form, country, first_admin_id),
    )
    company_id = cur.lastrowid

    if "settings" in existing:
        for key, value in legacy_settings.items():
            conn.execute(
                "INSERT INTO settings (company_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(company_id, key) DO UPDATE SET value = excluded.value",
                (company_id, key, value),
            )

    if "users" in existing:
        for row in conn.execute("SELECT id, role FROM legacy_users ORDER BY id").fetchall():
            conn.execute(
                "INSERT INTO memberships (company_id, user_id, role, is_active) VALUES (?, ?, ?, 1)",
                (company_id, row["id"], row["role"]),
            )
            conn.execute("UPDATE users SET last_company_id = ? WHERE id = ?", (company_id, row["id"]))

    if "clients" in existing:
        conn.execute(
            "INSERT INTO clients (id, company_id, name, company, email, phone, address, city, ninea, notes, created_at, updated_at) "
            "SELECT id, ?, name, company, email, phone, address, city, ninea, notes, created_at, updated_at FROM legacy_clients",
            (company_id,),
        )
    if "products" in existing:
        conn.execute(
            "INSERT INTO products (id, company_id, sku, name, description, category, unit, price, cost, stock, "
            "stock_alert, is_service, is_active, created_at, updated_at) "
            "SELECT id, ?, sku, name, description, category, unit, price, cost, stock, stock_alert, is_service, "
            "is_active, created_at, updated_at FROM legacy_products",
            (company_id,),
        )
    if "invoices" in existing:
        conn.execute(
            "INSERT INTO invoices (id, company_id, number, client_id, status, issue_date, due_date, notes, subtotal, "
            "discount, tax_rate, tax_amount, total, amount_paid, currency_code, exchange_rate, created_by, created_at, "
            "updated_at, sent_at, cancelled_at) "
            "SELECT id, ?, number, client_id, status, issue_date, due_date, notes, subtotal, discount, tax_rate, "
            "tax_amount, total, amount_paid, 'XOF', 1, created_by, created_at, updated_at, sent_at, cancelled_at "
            "FROM legacy_invoices",
            (company_id,),
        )
    if "invoice_items" in existing:
        conn.execute(
            "INSERT INTO invoice_items (id, company_id, invoice_id, product_id, description, quantity, unit_price, "
            "line_total, position) "
            "SELECT id, ?, invoice_id, product_id, description, quantity, unit_price, line_total, position "
            "FROM legacy_invoice_items",
            (company_id,),
        )
    if "payments" in existing:
        conn.execute(
            "INSERT INTO payments (id, company_id, invoice_id, amount, currency_code, method, reference, paid_at, "
            "created_by, created_at) "
            "SELECT id, ?, invoice_id, amount, 'XOF', method, reference, paid_at, created_by, created_at "
            "FROM legacy_payments",
            (company_id,),
        )
    if "activity_log" in existing:
        conn.execute(
            "INSERT INTO activity_log (id, company_id, user_id, user_name, action, entity, entity_id, details, ip, created_at) "
            "SELECT id, ?, user_id, user_name, action, entity, entity_id, details, ip, created_at FROM legacy_activity_log",
            (company_id,),
        )

    for table in existing:
        conn.execute(f"DROP TABLE legacy_{table}")

    ensure_subscription(conn, company_id, "professional", 14)
    set_subscription_period(conn, company_id, "professional", "yearly")
    conn.execute("INSERT OR IGNORE INTO schema_migrations (version) VALUES (2)")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")
    return True


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Ajoute les colonnes manquantes sur une base déjà migrée partiellement."""
    additions = {
        "users": {
            "is_superadmin": "INTEGER NOT NULL DEFAULT 0",
            "email_verified_at": "TEXT",
            "last_company_id": "INTEGER",
            "totp_enabled": "INTEGER NOT NULL DEFAULT 0",
            "totp_secret": "TEXT NOT NULL DEFAULT ''",
            "totp_confirmed_at": "TEXT",
            "totp_last_step": "INTEGER NOT NULL DEFAULT 0",
        },
        "companies": {
            "timezone": "TEXT NOT NULL DEFAULT 'Africa/Dakar'",
            "locale": "TEXT NOT NULL DEFAULT 'fr'",
        },
        "invoices": {
            "currency_code": "TEXT NOT NULL DEFAULT 'XOF'",
            "exchange_rate": "REAL NOT NULL DEFAULT 1",
        },
        "payments": {"currency_code": "TEXT NOT NULL DEFAULT 'XOF'"},
    }
    for table, cols in additions.items():
        if not _table_exists(conn, table):
            continue
        current = _columns(conn, table)
        for col, ddl in cols.items():
            if col not in current:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def init_db(path: str) -> None:
    """Crée ou migre le schéma (idempotent, ne supprime aucune donnée métier)."""
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=20)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        migrated = _migrate_legacy(conn)
        if not migrated:
            script = SCHEMA_PATH.read_text(encoding="utf-8")
            conn.executescript("BEGIN;\n" + script + "\nCOMMIT;")
            _seed_reference(conn)
            _ensure_columns(conn)
            conn.execute("INSERT OR IGNORE INTO schema_migrations (version) VALUES (2)")
            conn.commit()
    finally:
        conn.close()


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(_exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()
