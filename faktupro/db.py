"""Accès base de données : SQLite (défaut) ou PostgreSQL (DATABASE_URL)."""
from __future__ import annotations

import os
import re
import sqlite3
from decimal import Decimal
from pathlib import Path

from flask import current_app, g

from .billing import ensure_subscription, seed_plans, set_subscription_period
from .currency import CURRENCIES

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_POSTGRES_PATH = Path(__file__).with_name("schema_postgres.sql")

# Tables PostgreSQL possédant une colonne identité `id` (BIGSERIAL).
PG_TABLES_WITH_ID = {
    "users", "companies", "memberships", "subscriptions", "billing_transactions",
    "clients", "products", "invoices", "invoice_items", "payments", "activity_log",
    "quotes", "quote_items", "expenses", "credit_notes", "credit_approvals", "stock_movements",
    "suppliers", "supplier_invoices", "supplier_payments",
    "public_profiles", "quote_requests",
    "auth_tokens", "invitations", "login_attempts", "email_outbox", "user_sessions",
    "user_backup_codes",
}


# ---------------------------------------------------------------------------
# Couche de compatibilité PostgreSQL
# ---------------------------------------------------------------------------
class PgRow:
    """Ligne PostgreSQL compatible sqlite3.Row (accès par nom et par index)."""

    __slots__ = ("_columns", "_index", "_values")

    def __init__(self, columns: list[str], values: tuple):
        self._columns = columns
        self._index = {name: i for i, name in enumerate(columns)}
        self._values = tuple(_normalize_value(v) for v in values)

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._values[key]
        try:
            return self._values[self._index[key]]
        except KeyError as exc:
            raise IndexError(key) from exc

    def keys(self) -> list[str]:
        return list(self._columns)

    def get(self, key, default=None):
        index = self._index.get(key)
        return default if index is None else self._values[index]

    def __contains__(self, key) -> bool:
        return key in self._index

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"PgRow({dict(zip(self._columns, self._values))!r})"


def _normalize_value(value):
    """Aligne les types PostgreSQL sur ceux de SQLite (pas de Decimal)."""
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, memoryview):
        return bytes(value)
    return value


def _pg_datetime_literal(modifier: str) -> str:
    return (
        "to_char((now() AT TIME ZONE 'UTC') + interval '"
        + modifier.replace("'", "''")
        + "', 'YYYY-MM-DD HH24:MI:SS')"
    )


def translate_sql(sql: str) -> str:
    """Traduit le dialecte SQLite utilisé par FaktuPro vers PostgreSQL."""
    if not sql:
        return sql
    out = sql
    # Fonctions de date SQLite -> équivalents PostgreSQL (horodatages TEXT UTC).
    out = re.sub(
        r"datetime\(\s*'now'\s*,\s*\?\s*\)",
        "to_char((now() AT TIME ZONE 'UTC') + (?::interval), 'YYYY-MM-DD HH24:MI:SS')",
        out,
        flags=re.I,
    )
    out = re.sub(
        r"datetime\(\s*'now'\s*,\s*'([^']*)'\s*\)",
        lambda m: _pg_datetime_literal(m.group(1)),
        out,
        flags=re.I,
    )
    out = re.sub(r"datetime\(\s*'now'\s*\)", "faktupro_utc_now()", out, flags=re.I)
    out = re.sub(
        r"julianday\(\s*'now'\s*\)\s*-\s*julianday\(\s*([A-Za-z_][\w.]*)\s*\)",
        r"(EXTRACT(EPOCH FROM ((now() AT TIME ZONE 'UTC') - (\1)::timestamp)) / 86400.0)",
        out,
        flags=re.I,
    )
    # COLLATE NOCASE (ORDER BY) -> LOWER(colonne).
    out = re.sub(r"([A-Za-z_][\w.]*)\s+COLLATE\s+NOCASE", r"LOWER(\1)", out, flags=re.I)
    # ROUND(double precision) n'existe pas en PostgreSQL : fonction utilitaire.
    out = re.sub(r"\bROUND\s*\(", "faktupro_round(", out, flags=re.I)
    # LIKE SQLite est insensible à la casse -> ILIKE PostgreSQL.
    out = re.sub(r"\bLIKE\b", "ILIKE", out, flags=re.I)
    # INSERT OR IGNORE -> INSERT ... ON CONFLICT DO NOTHING.
    if re.search(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", out, flags=re.I):
        out = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", out, flags=re.I)
        if "ON CONFLICT" not in out.upper():
            out = out.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    # Placeholders ? -> %s (hors littéraux) et échappement des % littéraux.
    return _pg_placeholders(out)


def _pg_placeholders(sql: str) -> str:
    sql = sql.replace("%", "%%")
    result: list[str] = []
    in_quote = False
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch == "'":
            if in_quote and i + 1 < length and sql[i + 1] == "'":
                result.append("''")
                i += 2
                continue
            in_quote = not in_quote
            result.append(ch)
        elif ch == "?" and not in_quote:
            result.append("%s")
        else:
            result.append(ch)
        i += 1
    return "".join(result)


class PgCursor:
    """Curseur PostgreSQL compatible avec l'API curseur sqlite3."""

    def __init__(self, cursor, lastrowid=None, rows_consumed: bool = False):
        self._cursor = cursor
        self._lastrowid = lastrowid
        self._rows: list[PgRow] = []
        self._pos = 0
        if not rows_consumed and cursor.description is not None:
            columns = [desc.name for desc in cursor.description]
            self._rows = [PgRow(columns, tuple(row)) for row in cursor.fetchall()]

    @property
    def lastrowid(self):
        return self._lastrowid

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def description(self):
        return self._cursor.description

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchall(self) -> list[PgRow]:
        rows = self._rows[self._pos:]
        self._pos = len(self._rows)
        return rows

    def __iter__(self):
        return iter(self.fetchall())

    def close(self) -> None:
        self._cursor.close()


class PgConnection:
    """Connexion PostgreSQL compatible avec l'API connexion sqlite3 utilisée par FaktuPro."""

    def __init__(self, dsn: str):
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - dépend de l'environnement
            raise RuntimeError(
                "psycopg est requis pour DATABASE_URL : pip install -r requirements-postgres.txt"
            ) from exc
        self.dsn = dsn
        # prepare_threshold=None : compatible avec le pooler Neon (PgBouncer).
        self.raw = psycopg.connect(dsn, connect_timeout=20, prepare_threshold=None, autocommit=False)
        self._tables_with_id: set[str] | None = None

    def _has_id_column(self, table: str) -> bool:
        if self._tables_with_id is None:
            rows = self.raw.execute(
                "SELECT table_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND column_name = 'id'"
            ).fetchall()
            self._tables_with_id = {row[0] for row in rows}
        return table in self._tables_with_id

    def _run(self, sql: str, params, many: bool = False) -> PgCursor:
        translated = translate_sql(sql)
        returning_id = False
        if not many and translated.lstrip()[:6].upper() == "INSERT":
            match = re.match(r'\s*INSERT\s+INTO\s+"?([A-Za-z_][\w]*)"?', translated, flags=re.I)
            if (
                match
                and "RETURNING" not in translated.upper()
                and match.group(1).lower() in PG_TABLES_WITH_ID
            ):
                translated = translated.rstrip().rstrip(";") + " RETURNING id"
                returning_id = True
        cursor = self.raw.cursor()
        if many:
            cursor.executemany(translated, list(params))
            return PgCursor(cursor)
        cursor.execute(translated, params if params else None)
        lastrowid = None
        if returning_id:
            row = cursor.fetchone() if cursor.description is not None else None
            lastrowid = row[0] if row else None
        return PgCursor(cursor, lastrowid=lastrowid, rows_consumed=returning_id)

    def execute(self, sql: str, params=()) -> PgCursor:
        return self._run(sql, params)

    def executemany(self, sql: str, seq_of_params) -> PgCursor:
        return self._run(sql, seq_of_params, many=True)

    def commit(self) -> None:
        self.raw.commit()

    def rollback(self) -> None:
        self.raw.rollback()

    def close(self) -> None:
        try:
            self.raw.close()
        except Exception:
            pass

    def cursor(self):
        return self.raw.cursor()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------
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


def _seed_reference(conn) -> None:
    for code, info in CURRENCIES.items():
        conn.execute(
            "INSERT INTO currencies (code, name, symbol, decimals) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(code) DO NOTHING",
            (code, info["name"], info["symbol"], int(info["decimals"])),
        )
    seed_plans(conn)


def _unique_slug(conn, base: str) -> str:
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
            conn.execute(
                "INSERT INTO users (id, name, email, password_hash, role, is_active, session_epoch, created_at, last_login) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["id"], row["name"], row["email"], row["password_hash"], row["role"],
                    row["is_active"], row["session_epoch"], row["created_at"], row["last_login"],
                ),
            )
            if row["role"] == "admin" and first_admin_id is None:
                first_admin_id = row["id"]
        # Aucun superadmin plateforme n'est déduit automatiquement d'une base
        # mono-entreprise : ce rôle doit être créé explicitement en CLI.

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


_ROLE_TABLES_SQLITE = {
    "users": """
        CREATE TABLE {name} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'agent'
                CHECK (role IN ('admin', 'agent', 'manager', 'cashier')),
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            session_epoch INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            last_login TEXT,
            is_superadmin INTEGER NOT NULL DEFAULT 0 CHECK (is_superadmin IN (0, 1)),
            email_verified_at TEXT,
            last_company_id INTEGER,
            totp_enabled INTEGER NOT NULL DEFAULT 0 CHECK (totp_enabled IN (0, 1)),
            totp_secret TEXT NOT NULL DEFAULT '',
            totp_confirmed_at TEXT,
            totp_last_step INTEGER NOT NULL DEFAULT 0
        )
    """,
    "memberships": """
        CREATE TABLE {name} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            role TEXT NOT NULL DEFAULT 'agent'
                CHECK (role IN ('admin', 'agent', 'manager', 'cashier')),
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE (company_id, user_id)
        )
    """,
    "invitations": """
        CREATE TABLE {name} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            email TEXT NOT NULL COLLATE NOCASE,
            role TEXT NOT NULL DEFAULT 'agent'
                CHECK (role IN ('admin', 'agent', 'manager', 'cashier')),
            token_hash TEXT NOT NULL UNIQUE,
            invited_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            expires_at TEXT NOT NULL,
            accepted_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """,
}


def _sqlite_role_check_needs_migration(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if not row or not row["sql"]:
        return False
    sql = " ".join(str(row["sql"]).lower().split())
    if "role" not in _columns(conn, table):
        return False
    if "check" not in sql or "role in" not in sql:
        return False
    return "'manager'" not in sql or "'cashier'" not in sql


def _migrate_role_checks_sqlite(conn: sqlite3.Connection) -> None:
    """Élargit les contraintes CHECK de rôle sans perdre données ni relations."""
    tables = [t for t in _ROLE_TABLES_SQLITE if _sqlite_role_check_needs_migration(conn, t)]
    if not tables:
        return
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for table in tables:
            temp = f"__migration_{table}"
            columns = [
                row["name"] if isinstance(row, sqlite3.Row) else row[1]
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            ]
            indexes = [
                row["sql"]
                for row in conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL",
                    (table,),
                ).fetchall()
            ]
            conn.execute(f"DROP TABLE IF EXISTS {temp}")
            conn.execute(_ROLE_TABLES_SQLITE[table].format(name=temp))
            col_list = ", ".join(f'"{c}"' for c in columns)
            conn.execute(
                f'INSERT INTO {temp} ({col_list}) SELECT {col_list} FROM "{table}"'
            )
            conn.execute(f'DROP TABLE "{table}"')
            conn.execute(f'ALTER TABLE {temp} RENAME TO "{table}"')
            for index_sql in indexes:
                conn.execute(index_sql)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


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
        "clients": {
            "credit_limit": "BIGINT NOT NULL DEFAULT 0",
            "reminders_off": "INTEGER NOT NULL DEFAULT 0",
        },
        "invoices": {
            "currency_code": "TEXT NOT NULL DEFAULT 'XOF'",
            "exchange_rate": "REAL NOT NULL DEFAULT 1",
            "snapshot": "TEXT",
        },
        "payments": {
            "currency_code": "TEXT NOT NULL DEFAULT 'XOF'",
            "idempotency_key": "TEXT",
        },
        "reminders": {
            "sent_at": "TEXT",
            "recipient_email": "TEXT",
        },
        "products": {
            "is_public": "INTEGER NOT NULL DEFAULT 0",
        },
        "public_profiles": {
            "public_extra_items": "TEXT",
        },
        "quote_requests": {
            "requested_items_json": "TEXT",
        },
    }
    for table, cols in additions.items():
        if not _table_exists(conn, table):
            continue
        current = _columns(conn, table)
        for col, ddl in cols.items():
            if col not in current:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    if _table_exists(conn, "products"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_products_company_public "
            "ON products(company_id, is_public)"
        )
    if _table_exists(conn, "payments"):
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_company_idempotency "
            "ON payments(company_id, idempotency_key)"
        )
    if _table_exists(conn, "invoices"):
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_invoices_id_company "
            "ON invoices(id, company_id)"
        )
    if _table_exists(conn, "quotes"):
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_quotes_company_invoice "
            "ON quotes(company_id, invoice_id) WHERE invoice_id IS NOT NULL"
        )
    if _table_exists(conn, "companies"):
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
                expense_date TEXT NOT NULL,
                category TEXT NOT NULL,
                label TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                payment_method TEXT NOT NULL,
                reference TEXT NOT NULL DEFAULT '',
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_expenses_company_date "
            "ON expenses(company_id, expense_date)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS credit_approvals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
                invoice_id INTEGER NOT NULL,
                requested_by INTEGER NOT NULL,
                requested_at TEXT NOT NULL DEFAULT (datetime('now')),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected')),
                decided_by INTEGER,
                decided_at TEXT,
                decision_note TEXT NOT NULL DEFAULT '',
                invoice_total INTEGER NOT NULL DEFAULT 0 CHECK (invoice_total >= 0),
                client_exposure INTEGER NOT NULL DEFAULT 0 CHECK (client_exposure >= 0),
                fingerprint TEXT NOT NULL,
                consumed_at TEXT,
                consumed_by INTEGER
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_approvals_pending_invoice "
            "ON credit_approvals(company_id, invoice_id) WHERE status = 'pending'"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_approvals_approved_invoice "
            "ON credit_approvals(company_id, invoice_id) "
            "WHERE status = 'approved' AND consumed_at IS NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_credit_approvals_company_status "
            "ON credit_approvals(company_id, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_credit_approvals_invoice "
            "ON credit_approvals(invoice_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS credit_notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
                invoice_id INTEGER NOT NULL,
                number TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                currency_code TEXT NOT NULL DEFAULT 'XOF',
                exchange_rate REAL NOT NULL DEFAULT 1 CHECK (exchange_rate > 0),
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'valid'
                    CHECK (status IN ('valid', 'cancelled')),
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                cancelled_by INTEGER,
                cancelled_at TEXT,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_notes_company_number "
            "ON credit_notes(company_id, number)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_credit_notes_company_invoice "
            "ON credit_notes(company_id, invoice_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_credit_notes_company "
            "ON credit_notes(company_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stock_movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
                product_id INTEGER NOT NULL,
                product_label TEXT NOT NULL,
                movement_type TEXT NOT NULL
                    CHECK (movement_type IN ('initial', 'adjustment', 'invoice_sale', 'invoice_cancel')),
                quantity_delta INTEGER NOT NULL CHECK (quantity_delta <> 0),
                stock_after INTEGER NOT NULL,
                invoice_id INTEGER,
                note TEXT DEFAULT '' CHECK (note IS NULL OR length(note) <= 300),
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stock_movements_company_product "
            "ON stock_movements(company_id, product_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stock_movements_company_created "
            "ON stock_movements(company_id, created_at)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS suppliers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                contact_name TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                address TEXT NOT NULL DEFAULT '',
                tax_id TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_suppliers_company "
            "ON suppliers(company_id, name COLLATE NOCASE)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS supplier_invoices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
                supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
                supplier_invoice_number TEXT NOT NULL,
                issue_date TEXT NOT NULL,
                due_date TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                amount_paid INTEGER NOT NULL DEFAULT 0 CHECK (amount_paid >= 0),
                status TEXT NOT NULL DEFAULT 'draft'
                    CHECK (status IN ('draft', 'open', 'partial', 'paid', 'cancelled')),
                notes TEXT NOT NULL DEFAULT '',
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                CHECK (amount_paid <= amount)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_supplier_invoices_company_supplier "
            "ON supplier_invoices(company_id, supplier_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_supplier_invoices_company_status_due "
            "ON supplier_invoices(company_id, status, due_date)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS supplier_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
                supplier_invoice_id INTEGER NOT NULL REFERENCES supplier_invoices(id) ON DELETE CASCADE,
                supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
                amount INTEGER NOT NULL CHECK (amount > 0),
                payment_method TEXT NOT NULL,
                payment_date TEXT NOT NULL,
                reference TEXT NOT NULL DEFAULT '',
                created_by INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_supplier_payments_company_invoice "
            "ON supplier_payments(company_id, supplier_invoice_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_supplier_payments_company_supplier_date "
            "ON supplier_payments(company_id, supplier_id, payment_date)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payment_receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
                payment_id INTEGER NOT NULL,
                number TEXT NOT NULL,
                issued_at TEXT NOT NULL DEFAULT (datetime('now')),
                issued_by INTEGER,
                note TEXT NOT NULL DEFAULT '' CHECK (note IS NULL OR length(note) <= 200)
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_receipts_company_number "
            "ON payment_receipts(company_id, number)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_receipts_company_payment "
            "ON payment_receipts(company_id, payment_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS public_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL UNIQUE REFERENCES companies(id) ON DELETE CASCADE,
                slug TEXT NOT NULL UNIQUE COLLATE NOCASE,
                is_published INTEGER NOT NULL DEFAULT 0 CHECK (is_published IN (0, 1)),
                sector TEXT NOT NULL DEFAULT '',
                headline TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                public_extra_items TEXT,
                city TEXT NOT NULL DEFAULT '',
                address TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                whatsapp TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                website TEXT NOT NULL DEFAULT '',
                show_prices INTEGER NOT NULL DEFAULT 1 CHECK (show_prices IN (0, 1)),
                accept_requests INTEGER NOT NULL DEFAULT 1 CHECK (accept_requests IN (0, 1)),
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_public_profiles_published "
            "ON public_profiles(is_published, sector)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS quote_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
                product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
                client_id INTEGER REFERENCES clients(id) ON DELETE SET NULL,
                quote_id INTEGER REFERENCES quotes(id) ON DELETE SET NULL,
                name TEXT NOT NULL,
                company TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                city TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL DEFAULT '',
                requested_items TEXT NOT NULL DEFAULT '[]',
                requested_items_json TEXT,
                source TEXT NOT NULL DEFAULT 'web'
                    CHECK (source IN ('web', 'qr', 'annuaire', 'whatsapp', 'manual', 'other')),
                status TEXT NOT NULL DEFAULT 'new'
                    CHECK (status IN ('new', 'contacted', 'quote_preparing', 'quote_sent', 'won', 'lost', 'spam', 'archived')),
                internal_note TEXT NOT NULL DEFAULT '',
                ip TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_quote_requests_company_status "
            "ON quote_requests(company_id, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_quote_requests_company_created "
            "ON quote_requests(company_id, created_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_quote_requests_ip_created "
            "ON quote_requests(ip, created_at)"
        )
    _migrate_role_checks_sqlite(conn)


def _ensure_columns_postgres(conn: PgConnection) -> None:
    additions = {
        "users": {
            "is_superadmin": "INTEGER NOT NULL DEFAULT 0",
            "email_verified_at": "TEXT",
            "last_company_id": "BIGINT",
            "totp_enabled": "INTEGER NOT NULL DEFAULT 0",
            "totp_secret": "TEXT NOT NULL DEFAULT ''",
            "totp_confirmed_at": "TEXT",
            "totp_last_step": "BIGINT NOT NULL DEFAULT 0",
        },
        "companies": {
            "timezone": "TEXT NOT NULL DEFAULT 'Africa/Dakar'",
            "locale": "TEXT NOT NULL DEFAULT 'fr'",
        },
        "clients": {
            "credit_limit": "BIGINT NOT NULL DEFAULT 0",
            "reminders_off": "INTEGER NOT NULL DEFAULT 0",
        },
        "invoices": {
            "currency_code": "TEXT NOT NULL DEFAULT 'XOF'",
            "exchange_rate": "DOUBLE PRECISION NOT NULL DEFAULT 1",
            "snapshot": "TEXT",
        },
        "payments": {
            "currency_code": "TEXT NOT NULL DEFAULT 'XOF'",
            "idempotency_key": "TEXT",
        },
        "reminders": {
            "sent_at": "TEXT",
            "recipient_email": "TEXT",
        },
        "products": {
            "is_public": "INTEGER NOT NULL DEFAULT 0",
        },
        "public_profiles": {
            "public_extra_items": "TEXT",
        },
        "quote_requests": {
            "requested_items_json": "TEXT",
        },
    }
    for table, cols in additions.items():
        for col, ddl in cols.items():
            conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {ddl}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_products_company_public "
        "ON products(company_id, is_public)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_company_idempotency "
        "ON payments(company_id, idempotency_key)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_invoices_id_company "
        "ON invoices(id, company_id)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_quotes_company_invoice "
        "ON quotes(company_id, invoice_id) WHERE invoice_id IS NOT NULL"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS expenses (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            expense_date TEXT NOT NULL,
            category TEXT NOT NULL,
            label TEXT NOT NULL,
            amount BIGINT NOT NULL CHECK (amount > 0),
            payment_method TEXT NOT NULL,
            reference TEXT NOT NULL DEFAULT '',
            created_by BIGINT,
            created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
            updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_expenses_company_date "
        "ON expenses(company_id, expense_date)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS credit_approvals (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            invoice_id BIGINT NOT NULL,
            requested_by BIGINT NOT NULL,
            requested_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'rejected')),
            decided_by BIGINT,
            decided_at TEXT,
            decision_note TEXT NOT NULL DEFAULT '',
            invoice_total BIGINT NOT NULL DEFAULT 0 CHECK (invoice_total >= 0),
            client_exposure BIGINT NOT NULL DEFAULT 0 CHECK (client_exposure >= 0),
            fingerprint TEXT NOT NULL,
            consumed_at TEXT,
            consumed_by BIGINT
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_approvals_pending_invoice "
        "ON credit_approvals(company_id, invoice_id) WHERE status = 'pending'"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_approvals_approved_invoice "
        "ON credit_approvals(company_id, invoice_id) "
        "WHERE status = 'approved' AND consumed_at IS NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_credit_approvals_company_status "
        "ON credit_approvals(company_id, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_credit_approvals_invoice "
        "ON credit_approvals(invoice_id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS credit_notes (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            invoice_id BIGINT NOT NULL,
            number TEXT NOT NULL,
            amount BIGINT NOT NULL CHECK (amount > 0),
            currency_code TEXT NOT NULL DEFAULT 'XOF',
            exchange_rate DOUBLE PRECISION NOT NULL DEFAULT 1 CHECK (exchange_rate > 0),
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'valid'
                CHECK (status IN ('valid', 'cancelled')),
            created_by BIGINT,
            created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
            cancelled_by BIGINT,
            cancelled_at TEXT,
            updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_credit_notes_company_number "
        "ON credit_notes(company_id, number)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_credit_notes_company_invoice "
        "ON credit_notes(company_id, invoice_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_credit_notes_company "
        "ON credit_notes(company_id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stock_movements (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            product_id BIGINT NOT NULL,
            product_label TEXT NOT NULL,
            movement_type TEXT NOT NULL
                CHECK (movement_type IN ('initial', 'adjustment', 'invoice_sale', 'invoice_cancel')),
            quantity_delta INTEGER NOT NULL CHECK (quantity_delta <> 0),
            stock_after INTEGER NOT NULL,
            invoice_id BIGINT,
            note TEXT DEFAULT '' CHECK (note IS NULL OR length(note) <= 300),
            created_by BIGINT,
            created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_stock_movements_company_product "
        "ON stock_movements(company_id, product_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_stock_movements_company_created "
        "ON stock_movements(company_id, created_at)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS suppliers (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            contact_name TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            address TEXT NOT NULL DEFAULT '',
            tax_id TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
            updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_suppliers_company "
        "ON suppliers(company_id, LOWER(name))"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS supplier_invoices (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            supplier_id BIGINT NOT NULL REFERENCES suppliers(id),
            supplier_invoice_number TEXT NOT NULL,
            issue_date TEXT NOT NULL,
            due_date TEXT NOT NULL,
            amount BIGINT NOT NULL CHECK (amount > 0),
            amount_paid BIGINT NOT NULL DEFAULT 0 CHECK (amount_paid >= 0),
            status TEXT NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'open', 'partial', 'paid', 'cancelled')),
            notes TEXT NOT NULL DEFAULT '',
            created_by BIGINT,
            created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
            updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
            CHECK (amount_paid <= amount)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_supplier_invoices_company_supplier "
        "ON supplier_invoices(company_id, supplier_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_supplier_invoices_company_status_due "
        "ON supplier_invoices(company_id, status, due_date)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS supplier_payments (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            supplier_invoice_id BIGINT NOT NULL REFERENCES supplier_invoices(id) ON DELETE CASCADE,
            supplier_id BIGINT NOT NULL REFERENCES suppliers(id),
            amount BIGINT NOT NULL CHECK (amount > 0),
            payment_method TEXT NOT NULL,
            payment_date TEXT NOT NULL,
            reference TEXT NOT NULL DEFAULT '',
            created_by BIGINT,
            created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_supplier_payments_company_invoice "
        "ON supplier_payments(company_id, supplier_invoice_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_supplier_payments_company_supplier_date "
        "ON supplier_payments(company_id, supplier_id, payment_date)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS payment_receipts (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            payment_id BIGINT NOT NULL,
            number TEXT NOT NULL,
            issued_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
            issued_by BIGINT,
            note TEXT NOT NULL DEFAULT '' CHECK (note IS NULL OR length(note) <= 200)
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_receipts_company_number "
        "ON payment_receipts(company_id, number)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_receipts_company_payment "
        "ON payment_receipts(company_id, payment_id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS public_profiles (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL UNIQUE REFERENCES companies(id) ON DELETE CASCADE,
            slug TEXT NOT NULL,
            is_published INTEGER NOT NULL DEFAULT 0 CHECK (is_published IN (0, 1)),
            sector TEXT NOT NULL DEFAULT '',
            headline TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            public_extra_items TEXT,
            city TEXT NOT NULL DEFAULT '',
            address TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            whatsapp TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            website TEXT NOT NULL DEFAULT '',
            show_prices INTEGER NOT NULL DEFAULT 1 CHECK (show_prices IN (0, 1)),
            accept_requests INTEGER NOT NULL DEFAULT 1 CHECK (accept_requests IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
            updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_public_profiles_slug_lower "
        "ON public_profiles (LOWER(slug))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_public_profiles_published "
        "ON public_profiles(is_published, sector)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS quote_requests (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            product_id BIGINT REFERENCES products(id) ON DELETE SET NULL,
            client_id BIGINT REFERENCES clients(id) ON DELETE SET NULL,
            quote_id BIGINT REFERENCES quotes(id) ON DELETE SET NULL,
            name TEXT NOT NULL,
            company TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL DEFAULT '',
            requested_items TEXT NOT NULL DEFAULT '[]',
            requested_items_json TEXT,
            source TEXT NOT NULL DEFAULT 'web'
                CHECK (source IN ('web', 'qr', 'annuaire', 'whatsapp', 'manual', 'other')),
            status TEXT NOT NULL DEFAULT 'new'
                CHECK (status IN ('new', 'contacted', 'quote_preparing', 'quote_sent', 'won', 'lost', 'spam', 'archived')),
            internal_note TEXT NOT NULL DEFAULT '',
            ip TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (faktupro_utc_now()),
            updated_at TEXT NOT NULL DEFAULT (faktupro_utc_now())
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quote_requests_company_status "
        "ON quote_requests(company_id, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quote_requests_company_created "
        "ON quote_requests(company_id, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quote_requests_ip_created "
        "ON quote_requests(ip, created_at)"
    )
    for table in ("users", "memberships", "invitations"):
        constraint = f"{table}_role_check"
        conn.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {constraint}")
        conn.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {constraint} "
            "CHECK (role IN ('admin', 'agent', 'manager', 'cashier'))"
        )


def _init_postgres(dsn: str, reset: bool = False) -> None:
    import psycopg

    schema = SCHEMA_POSTGRES_PATH.read_text(encoding="utf-8-sig")
    # Verrou consultatif transactionnel (compatible pooler Neon/PgBouncer) :
    # deux workers Gunicorn peuvent démarrer en même temps.
    with psycopg.connect(dsn, connect_timeout=20, autocommit=False, prepare_threshold=None) as raw:
        raw.execute("SELECT pg_advisory_xact_lock(hashtext('faktupro_init_db'))")
        if reset:
            raw.execute("DROP SCHEMA IF EXISTS public CASCADE")
            raw.execute("CREATE SCHEMA public")
        raw.execute(
            """
            DO $$
            BEGIN
                IF to_regclass('public.products') IS NOT NULL THEN
                    ALTER TABLE products
                        ADD COLUMN IF NOT EXISTS is_public INTEGER NOT NULL DEFAULT 0;
                END IF;
            END $$;
            """
        )
        raw.execute(schema)
        raw.commit()

    conn = PgConnection(dsn)
    try:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('faktupro_init_db_seed'))")
        _seed_reference(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version) VALUES (?) ON CONFLICT(version) DO NOTHING",
            (2,),
        )
        _ensure_columns_postgres(conn)
        from .snapshot import backfill

        backfill(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(path: str, dsn: str | None = None, reset: bool = False) -> None:
    """Crée ou migre le schéma (idempotent, ne supprime aucune donnée métier)."""
    if dsn:
        _init_postgres(dsn, reset=reset)
        return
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
            if (
                _table_exists(conn, "products")
                and "is_public" not in _columns(conn, "products")
            ):
                conn.execute(
                    "ALTER TABLE products ADD COLUMN is_public INTEGER NOT NULL DEFAULT 0"
                )
                conn.commit()
            script = SCHEMA_PATH.read_text(encoding="utf-8")
            conn.executescript("BEGIN;\n" + script + "\nCOMMIT;")
            _seed_reference(conn)
            conn.execute("INSERT OR IGNORE INTO schema_migrations (version) VALUES (2)")
            conn.commit()
        from .snapshot import backfill

        _ensure_columns(conn)
        backfill(conn)
        conn.commit()
    finally:
        conn.close()


def database_dsn() -> str:
    """Chaîne PostgreSQL active (vide si SQLite)."""
    return (current_app.config.get("DATABASE_URL") or "").strip()


def is_postgres() -> bool:
    return bool(database_dsn())


def get_db():
    if "db" not in g:
        dsn = database_dsn()
        if dsn:
            g.db = PgConnection(dsn)
        else:
            g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(_exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()
