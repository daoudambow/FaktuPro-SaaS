"""Tests du lot Acquisition : page publique, annuaire, demandes et devis."""
from __future__ import annotations

import html
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

os.environ["DATABASE_URL"] = ""
os.environ["FAKTUPRO_TEST_DATABASE_URL"] = ""
os.environ["SMTP_HOST"] = "127.0.0.1"
os.environ["SMTP_PORT"] = "1"
try:
    import dotenv

    dotenv.load_dotenv = lambda *args, **kwargs: False
except Exception:  # pragma: no cover - dotenv absent
    pass

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import segno  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

from faktupro import acquisition, backups, create_app, db as db_module  # noqa: E402
from faktupro.currency import amount_input_value  # noqa: E402
from faktupro.db import get_db, init_db  # noqa: E402
from faktupro.tenancy import create_company_for_user  # noqa: E402
from faktupro.utils import format_money  # noqa: E402
from tools import migrate_sqlite_to_postgres as migrate_tool  # noqa: E402

APP_URL = "https://faktupro.watextelecom.com"


def body(resp) -> str:
    return html.unescape(resp.get_data(as_text=True))


class AcquisitionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_acquisition.sqlite")
        self.backup_dir = os.path.join(self._tmp.name, "backups")
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "DATABASE_URL": "",
                "FAKTUPRO_TEST_DATABASE_URL": "",
                "DATABASE_PATH": self.db_path,
                "SMTP_HOST": "127.0.0.1",
                "SMTP_PORT": "1",
                "APP_URL": APP_URL,
            },
            clear=False,
        )
        self._env_patch.start()
        self._mail_patch = mock.patch(
            "faktupro.acquisition.send_email", return_value=True
        )
        self.mail_mock = self._mail_patch.start()
        self.addCleanup(self._mail_patch.stop)
        self._smtp_patch = mock.patch(
            "smtplib.SMTP",
            side_effect=AssertionError("Aucun appel SMTP direct autorisé"),
        )
        self.smtp_mock = self._smtp_patch.start()
        self.addCleanup(self._smtp_patch.stop)
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.db_path,
                "DATABASE_URL": "",
                "BACKUP_DIR": self.backup_dir,
                "SECRET_KEY": "test-secret-key-not-for-production",
                "APP_ENV": "testing",
                "IS_PRODUCTION": False,
                "WTF_CSRF_ENABLED": True,
            }
        )
        self._conn = sqlite3.connect(self.db_path, timeout=20)
        self._conn.row_factory = sqlite3.Row
        self._clients = {}
        self._seed_base_data()

    def tearDown(self):
        try:
            self._conn.close()
        except Exception:
            pass
        self._env_patch.stop()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _seed_base_data(self):
        with self.app.app_context():
            db = get_db()
            password_hash = generate_password_hash("AdminPass123")

            def add_user(name, email, role):
                cur = db.execute(
                    "INSERT INTO users (name, email, password_hash, role, is_active, "
                    "email_verified_at) VALUES (?, ?, ?, ?, 1, datetime('now'))",
                    (name, email, password_hash, role),
                )
                return cur.lastrowid

            self.admin_a_id = add_user("Admin A", "admin-a@faktupro.test", "admin")
            self.company_a = create_company_for_user(
                db, self.admin_a_id, "Entreprise Alpha", "XOF", "Sénégal", "SARL"
            )
            db.execute(
                "UPDATE users SET last_company_id = ? WHERE id = ?",
                (self.company_a, self.admin_a_id),
            )

            self.agent_a_id = add_user("Agent A", "agent-a@faktupro.test", "agent")
            db.execute(
                "INSERT INTO memberships (company_id, user_id, role, is_active) "
                "VALUES (?, ?, 'agent', 1)",
                (self.company_a, self.agent_a_id),
            )
            db.execute(
                "UPDATE users SET last_company_id = ? WHERE id = ?",
                (self.company_a, self.agent_a_id),
            )

            self.cashier_a_id = add_user("Caisse A", "cashier-a@faktupro.test", "cashier")
            db.execute(
                "INSERT INTO memberships (company_id, user_id, role, is_active) "
                "VALUES (?, ?, 'cashier', 1)",
                (self.company_a, self.cashier_a_id),
            )
            db.execute(
                "UPDATE users SET last_company_id = ? WHERE id = ?",
                (self.company_a, self.cashier_a_id),
            )

            self.admin_b_id = add_user("Admin B", "admin-b@faktupro.test", "admin")
            self.company_b = create_company_for_user(
                db, self.admin_b_id, "Entreprise Beta", "XOF", "Sénégal", "SARL"
            )
            db.execute(
                "UPDATE users SET last_company_id = ? WHERE id = ?",
                (self.company_b, self.admin_b_id),
            )
            db.commit()

        def add_product(
            company_id,
            sku,
            name,
            price,
            unit="pièce",
            stock=10,
            stock_alert=2,
            is_service=0,
            is_active=1,
        ):
            cur = self._conn.execute(
                "INSERT INTO products (company_id, sku, name, description, category, "
                "unit, price, cost, stock, stock_alert, is_service, is_active, is_public) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    company_id,
                    sku,
                    name,
                    f"Description de {name}",
                    "Catégorie test",
                    unit,
                    price,
                    max(0, price // 3),
                    stock,
                    stock_alert,
                    is_service,
                    is_active,
                ),
            )
            self._conn.commit()
            return cur.lastrowid

        self.prod_a_public1 = add_product(
            self.company_a, "A-PUB1", "Produit Public Alpha", 1500, "pièce"
        )
        self.prod_a_public2 = add_product(
            self.company_a, "A-PUB2", "Service Public Alpha", 5000, "heure", stock=0, stock_alert=0, is_service=1
        )
        self.prod_a_private = add_product(
            self.company_a, "A-PRIV", "Produit Prive Alpha", 2500, "pièce", stock=5
        )
        self.prod_a_inactive = add_product(
            self.company_a, "A-INACT", "Produit Inactif Alpha", 3000, "pièce", stock=5, is_active=0
        )
        self.prod_b_public = add_product(
            self.company_b, "B-PUB1", "Produit Public Beta", 9000, "jour"
        )

    def _login(self, email):
        if email in self._clients:
            return self._clients[email]
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_csrf"] = "jeton-connexion"
        resp = client.post(
            "/login",
            data={
                "email": email,
                "password": "AdminPass123",
                "csrf_token": "jeton-connexion",
            },
            follow_redirects=False,
        )
        if resp.status_code not in (302, 303):
            raise AssertionError(f"Échec de connexion de {email} : {resp.status_code}")
        self._clients[email] = client
        return client

    @property
    def admin_a(self):
        return self._login("admin-a@faktupro.test")

    @property
    def agent_a(self):
        return self._login("agent-a@faktupro.test")

    @property
    def cashier_a(self):
        return self._login("cashier-a@faktupro.test")

    @property
    def admin_b(self):
        return self._login("admin-b@faktupro.test")

    def token(self, client):
        with client.session_transaction() as sess:
            token = sess.get("_csrf")
            if not token:
                token = secrets.token_urlsafe(32)
                sess["_csrf"] = token
            return token

    def post(self, client, path, data=None, *, follow_redirects=False, **kwargs):
        payload = dict(data or {})
        payload.setdefault("csrf_token", self.token(client))
        return client.post(
            path, data=payload, follow_redirects=follow_redirects, **kwargs
        )

    def query_one(self, sql, params=()):
        return self._conn.execute(sql, params).fetchone()

    def query_all(self, sql, params=()):
        return self._conn.execute(sql, params).fetchall()

    def execute(self, sql, params=()):
        self._conn.execute(sql, params)
        self._conn.commit()

    def _configure_profile(self, company_id, slug, *, selected_products=(), **overrides):
        values = {
            "slug": slug,
            "is_published": 1,
            "sector": "services",
            "headline": "Artisanat et services à Dakar",
            "description": "Présentation de l'entreprise.",
            "public_extra_items": "",
            "city": "Dakar",
            "address": "Rue 10, Dakar",
            "phone": "+221 77 000 00 00",
            "whatsapp": "+221 77 000 00 00",
            "email": "contact@entreprise.test",
            "website": "https://www.entreprise.test",
            "show_prices": 1,
            "accept_requests": 1,
        }
        values.update(overrides)
        columns = [
            "slug", "is_published", "sector", "headline", "description",
            "public_extra_items", "city", "address", "phone", "whatsapp",
            "email", "website", "show_prices", "accept_requests",
        ]
        existing = self.query_one(
            "SELECT id FROM public_profiles WHERE company_id = ?", (company_id,)
        )
        if existing:
            assignments = ", ".join(f"{col} = ?" for col in columns)
            self.execute(
                f"UPDATE public_profiles SET {assignments}, updated_at = datetime('now') "
                "WHERE company_id = ?",
                [values[col] for col in columns] + [company_id],
            )
        else:
            placeholders = ", ".join("?" for _ in columns)
            self.execute(
                f"INSERT INTO public_profiles (company_id, {', '.join(columns)}) "
                f"VALUES (?, {placeholders})",
                [company_id] + [values[col] for col in columns],
            )
        if selected_products is not None:
            self._conn.execute(
                "UPDATE products SET is_public = 0 WHERE company_id = ?", (company_id,)
            )
            for product_id in selected_products:
                self._conn.execute(
                    "UPDATE products SET is_public = 1 WHERE company_id = ? AND id = ?",
                    (company_id, product_id),
                )
            self._conn.commit()
        row = self.query_one(
            "SELECT * FROM public_profiles WHERE company_id = ?", (company_id,)
        )
        return row["id"]

    def _insert_request(self, company_id, **overrides):
        now = "2026-12-27 10:00:00"
        items = overrides.pop("requested_items", "[]")
        if not isinstance(items, str):
            items = json.dumps(items, ensure_ascii=False)
        values = {
            "company_id": company_id,
            "product_id": None,
            "client_id": None,
            "quote_id": None,
            "name": "Prospect Test",
            "company": "Société Test",
            "email": "prospect@example.test",
            "phone": "+221 77 111 11 11",
            "city": "Dakar",
            "message": "Message de test",
            "requested_items": items,
            "source": "web",
            "status": "new",
            "internal_note": "",
            "ip": "10.9.9.9",
            "created_at": now,
            "updated_at": now,
        }
        values.update(overrides)
        columns = list(values)
        placeholders = ", ".join("?" for _ in columns)
        cur = self._conn.execute(
            f"INSERT INTO quote_requests ({', '.join(columns)}) VALUES ({placeholders})",
            [values[col] for col in columns],
        )
        self._conn.commit()
        return cur.lastrowid

    def _snapshot_for(self, product_id):
        row = self.query_one(
            "SELECT id, name, unit, price FROM products WHERE id = ?", (product_id,)
        )
        return {
            "product_id": row["id"],
            "name": row["name"],
            "unit": row["unit"],
            "price": row["price"],
        }

    def _public_payload(self, **overrides):
        data = {
            "name": "Awa Ndiaye",
            "company": "Société Awa",
            "email": "awa@example.test",
            "phone": "+221 76 123 45 67",
            "city": "Dakar",
            "message": "Bonjour, je souhaite recevoir un devis.",
            "product_ids": [str(self.prod_a_public1)],
            "source": "web",
        }
        data.update(overrides)
        return data

    # ------------------------------------------------------------------
    # 1. Schéma SQLite/PostgreSQL, sauvegardes et listes de migration
    # ------------------------------------------------------------------
    def test_schema_backups_and_migration_lists_include_acquisition(self):
        columns = {
            row["name"]: row
            for row in self.query_all("PRAGMA table_info(products)")
        }
        self.assertIn("is_public", columns)
        self.assertEqual(int(columns["is_public"]["notnull"]), 1)
        self.assertEqual(str(columns["is_public"]["dflt_value"]), "0")

        expected_columns = {
            "public_profiles": [
                "id", "company_id", "slug", "is_published", "sector", "headline",
                "description", "public_extra_items", "city", "address", "phone",
                "whatsapp", "email", "website", "show_prices", "accept_requests",
                "created_at", "updated_at",
            ],
            "quote_requests": [
                "id", "company_id", "product_id", "client_id", "quote_id", "name",
                "company", "email", "phone", "city", "message", "requested_items",
                "requested_items_json", "source", "status", "internal_note", "ip",
                "created_at", "updated_at",
            ],
        }
        for table, wanted in expected_columns.items():
            actual = [
                row["name"] for row in self.query_all(f"PRAGMA table_info({table})")
            ]
            self.assertEqual(actual, wanted, table)

        indexes = {
            row["name"]
            for row in self.query_all(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        for index in (
            "idx_public_profiles_published",
            "idx_products_company_public",
            "idx_quote_requests_company_status",
            "idx_quote_requests_company_created",
            "idx_quote_requests_ip_created",
        ):
            self.assertIn(index, indexes)

        sqlite_schema = (ROOT / "faktupro/schema.sql").read_text(encoding="utf-8")
        self.assertIn("slug TEXT NOT NULL UNIQUE COLLATE NOCASE", sqlite_schema)
        self.assertIn("CREATE TABLE IF NOT EXISTS public_profiles", sqlite_schema)
        self.assertIn("CREATE TABLE IF NOT EXISTS quote_requests", sqlite_schema)
        self.assertIn("requested_items_json TEXT", sqlite_schema)
        self.assertIn("public_extra_items TEXT", sqlite_schema)

        pg_schema = (ROOT / "faktupro/schema_postgres.sql").read_text(encoding="utf-8")
        self.assertIn("requested_items_json TEXT", pg_schema)
        self.assertIn("public_extra_items TEXT", pg_schema)
        for line in pg_schema.splitlines():
            if "requested_items_json" in line or "public_extra_items" in line:
                self.assertNotIn("INDEX", line.upper())
                self.assertNotIn("UNIQUE", line.upper())
                self.assertNotIn("CHECK", line.upper())
        self.assertEqual(pg_schema.count("public_extra_items"), 1)
        # Colonne nullable ajoutée de façon idempotente comme requested_items_json.
        columns_sqlite = {row["name"]: row for row in self.query_all("PRAGMA table_info(public_profiles)")}
        self.assertEqual(int(columns_sqlite["public_extra_items"]["notnull"]), 0)
        self.assertIsNone(columns_sqlite["public_extra_items"]["dflt_value"])
        db_module._ensure_columns(self._conn)
        db_module._ensure_columns(self._conn)
        self.assertIn(
            "public_extra_items",
            {row["name"] for row in self.query_all("PRAGMA table_info(public_profiles)")},
        )
        self.assertIn("is_public INTEGER NOT NULL DEFAULT 0", pg_schema)
        self.assertIn("CREATE TABLE IF NOT EXISTS public_profiles", pg_schema)
        self.assertIn("CREATE TABLE IF NOT EXISTS quote_requests", pg_schema)
        self.assertIn("uq_public_profiles_slug_lower", pg_schema)
        self.assertIn("idx_public_profiles_published", pg_schema)
        self.assertIn("idx_products_company_public", pg_schema)
        self.assertIn("idx_quote_requests_ip_created", pg_schema)

        for table in ("public_profiles", "quote_requests"):
            self.assertIn(table, db_module.PG_TABLES_WITH_ID)
            self.assertEqual(backups.PG_TABLES.count(table), 1)
            self.assertIn(table, backups.PG_TABLES_WITH_ID)
            self.assertNotIn(table, backups.PG_REQUIRED_TABLES)
            self.assertEqual(migrate_tool.TABLES.count(table), 1)
            self.assertIn(table, migrate_tool.TABLES_WITH_ID)

        self.assertLess(backups.PG_TABLES.index("companies"), backups.PG_TABLES.index("public_profiles"))
        self.assertLess(backups.PG_TABLES.index("products"), backups.PG_TABLES.index("quote_requests"))
        self.assertLess(backups.PG_TABLES.index("clients"), backups.PG_TABLES.index("quote_requests"))
        self.assertLess(backups.PG_TABLES.index("quotes"), backups.PG_TABLES.index("quote_requests"))
        self.assertLess(backups.PG_TABLES.index("schema_migrations"), backups.PG_TABLES.index("quote_requests"))
        self.assertLess(migrate_tool.TABLES.index("companies"), migrate_tool.TABLES.index("public_profiles"))
        self.assertLess(migrate_tool.TABLES.index("products"), migrate_tool.TABLES.index("quote_requests"))
        self.assertLess(migrate_tool.TABLES.index("clients"), migrate_tool.TABLES.index("quote_requests"))

    # ------------------------------------------------------------------
    # 2. Migration d'une base SQLite ancienne (schéma HEAD 5039495)
    # ------------------------------------------------------------------
    def test_old_sqlite_database_upgrade_adds_acquisition_schema(self):
        old_schema = subprocess.run(
            ["git", "-C", str(ROOT), "show", "5039495:faktupro/schema.sql"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout
        self.assertNotIn("CREATE TABLE IF NOT EXISTS public_profiles", old_schema)
        self.assertNotIn("CREATE TABLE IF NOT EXISTS quote_requests", old_schema)
        self.assertNotIn("is_public", old_schema)

        legacy_path = os.path.join(self._tmp.name, "legacy_schema.sqlite")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.executescript("BEGIN;\n" + old_schema + "\nCOMMIT;")
            conn.execute(
                "INSERT INTO companies (name, slug, base_currency) "
                "VALUES ('Ancienne SARL', 'ancienne-sarl', 'XOF')"
            )
            conn.execute(
                "INSERT INTO products (company_id, sku, name, price) "
                "VALUES (1, 'OLD-1', 'Ancien Produit', 1000)"
            )
            conn.commit()
        finally:
            conn.close()

        init_db(legacy_path)
        conn = sqlite3.connect(legacy_path)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            self.assertIn("public_profiles", tables)
            self.assertIn("quote_requests", tables)
            product_columns = [
                row["name"] for row in conn.execute("PRAGMA table_info(products)")
            ]
            self.assertIn("is_public", product_columns)
            product = conn.execute(
                "SELECT name, is_public FROM products WHERE sku = 'OLD-1'"
            ).fetchone()
            self.assertEqual(product["name"], "Ancien Produit")
            self.assertEqual(int(product["is_public"]), 0)
            indexes = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                ).fetchall()
            }
            for index in (
                "idx_products_company_public",
                "idx_public_profiles_published",
                "idx_quote_requests_company_status",
            ):
                self.assertIn(index, indexes)
            conn.execute(
                "INSERT INTO public_profiles (company_id, slug, is_published) "
                "VALUES (1, 'ancienne-sarl', 1)"
            )
            conn.execute(
                "INSERT INTO quote_requests (company_id, name, source, status) "
                "VALUES (1, 'Ancien Prospect', 'web', 'new')"
            )
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM public_profiles").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM quote_requests").fetchone()[0], 1
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 3. Sauvegardes PostgreSQL anciennes et récentes
    # ------------------------------------------------------------------
    def test_backup_payloads_without_and_with_acquisition_tables_restore(self):
        class FakeRestoreCursor:
            def __init__(self, statements):
                self.statements = statements

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                self.statements.append(("execute", sql, params))

            def executemany(self, sql, rows):
                self.statements.append(("executemany", sql, list(rows)))

        class FakeRestoreConn:
            def __init__(self, statements):
                self.statements = statements

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def cursor(self):
                return FakeRestoreCursor(self.statements)

            def commit(self):
                self.statements.append(("commit", "", None))

        def run_restore(payload_obj):
            statements = []
            fake_psycopg = mock.Mock()
            fake_psycopg.connect.return_value = FakeRestoreConn(statements)
            with mock.patch.dict(sys.modules, {"psycopg": fake_psycopg}):
                backups._pg_restore_payload("postgresql://test/neon", payload_obj)
            return statements

        old_payload = {
            "format": "faktupro-pg-v1",
            "created_at": "2026-12-01T10:00:00+00:00",
            "tables": {
                "users": {"columns": ["id", "name"], "rows": [[1, "Admin"]]},
                "companies": {"columns": ["id", "name"], "rows": [[1, "Mon Entreprise"]]},
                "invoices": {"columns": ["id"], "rows": []},
                "schema_migrations": {"columns": ["version"], "rows": [[2]]},
            },
        }
        old_raw = json.dumps(old_payload).encode("utf-8")
        self.assertEqual(backups._validate_pg_payload(old_raw)["format"], "faktupro-pg-v1")
        old_statements = run_restore(backups._validate_pg_payload(old_raw))
        truncate_sql = next(
            sql for kind, sql, _ in old_statements
            if kind == "execute" and sql.startswith("TRUNCATE ")
        )
        for table in ("public_profiles", "quote_requests"):
            self.assertIn(f'"{table}"', truncate_sql)
        old_insert_tables = [
            sql.split('"')[1]
            for kind, sql, _ in old_statements
            if kind == "executemany" and sql.startswith('INSERT INTO "')
        ]
        self.assertEqual(old_insert_tables, ["users", "companies", "schema_migrations"])
        self.assertFalse(
            any(
                "pg_get_serial_sequence('public_profiles'" in sql
                or "pg_get_serial_sequence('quote_requests'" in sql
                for kind, sql, _ in old_statements
                if kind == "execute"
            )
        )

        profile_columns = [
            "id", "company_id", "slug", "is_published", "sector", "headline",
            "description", "city", "address", "phone", "whatsapp", "email",
            "website", "show_prices", "accept_requests", "created_at", "updated_at",
        ]
        profile_row = [
            1, 1, "alpha-services", 1, "services", "Accroche", "Présentation",
            "Dakar", "Rue 1", "+221770000000", "+221770000000",
            "contact@alpha.test", "https://alpha.test", 1, 1,
            "2026-12-27 10:00:00", "2026-12-27 10:00:00",
        ]
        request_columns = [
            "id", "company_id", "product_id", "client_id", "quote_id", "name",
            "company", "email", "phone", "city", "message", "requested_items",
            "requested_items_json", "source", "status", "internal_note", "ip",
            "created_at", "updated_at",
        ]
        request_row = [
            1, 1, 1, None, None, "Awa Ndiaye", "Société Awa", "awa@example.test",
            "+221761234567", "Dakar", "Bonjour", "2 × Produit Alpha",
            '[{"product_id": 1, "name": "Produit Alpha", "quantity": 2}]',
            "qr", "new", "", "10.0.0.1",
            "2026-12-27 10:00:00", "2026-12-27 10:00:00",
        ]
        new_payload = {
            "format": "faktupro-pg-v1",
            "created_at": "2026-12-27T10:00:00+00:00",
            "tables": {
                "users": {"columns": ["id", "name"], "rows": [[1, "Admin"]]},
                "companies": {"columns": ["id", "name"], "rows": [[1, "Mon Entreprise"]]},
                "invoices": {"columns": ["id"], "rows": []},
                "public_profiles": {"columns": profile_columns, "rows": [profile_row]},
                "quote_requests": {"columns": request_columns, "rows": [request_row]},
                "schema_migrations": {"columns": ["version"], "rows": [[2]]},
            },
        }
        new_raw = json.dumps(new_payload).encode("utf-8")
        new_statements = run_restore(backups._validate_pg_payload(new_raw))
        expected = {
            "public_profiles": (profile_columns, [profile_row]),
            "quote_requests": (request_columns, [request_row]),
        }
        for table, (columns, rows) in expected.items():
            inserts = [
                (sql, inserted_rows)
                for kind, sql, inserted_rows in new_statements
                if kind == "executemany" and sql.startswith(f'INSERT INTO "{table}"')
            ]
            self.assertEqual(len(inserts), 1, table)
            sql, inserted_rows = inserts[0]
            for column in columns:
                self.assertIn(f'"{column}"', sql)
            self.assertEqual([list(row) for row in inserted_rows], rows, table)
            self.assertTrue(
                any(
                    kind == "execute" and f"pg_get_serial_sequence('{table}'" in sql
                    for kind, sql, _ in new_statements
                ),
                table,
            )
        self.assertFalse(os.path.exists(self.backup_dir))

    # ------------------------------------------------------------------
    # 4. Configuration admin de la page publique, validation et rôles
    # ------------------------------------------------------------------
    def test_admin_page_configuration_validation_isolation_and_roles(self):
        anon = self.app.test_client()
        resp = anon.get("/ma-page-publique")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers.get("Location", ""))
        resp = self.post(
            anon,
            "/ma-page-publique",
            {"slug": "alpha-services"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers.get("Location", ""))

        for client in (self.agent_a, self.cashier_a):
            self.assertEqual(client.get("/ma-page-publique").status_code, 403)
            resp = self.post(
                client,
                "/ma-page-publique",
                {"profile_flags_present": "1", "slug": "alpha-services"},
            )
            self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM public_profiles")["n"], 0
        )

        resp = self.admin_a.get("/ma-page-publique")
        self.assertEqual(resp.status_code, 200)
        text = body(resp)
        self.assertIn('action="/ma-page-publique"', text)
        self.assertIn('name="csrf_token"', text)
        self.assertIn('name="profile_flags_present"', text)

        payload = {
            "profile_flags_present": "1",
            "slug": "alpha-services",
            "is_published": "1",
            "sector": "services",
            "headline": "Artisanat et services à Dakar",
            "description": "Présentation de l'entreprise Alpha.",
            "city": "Dakar",
            "address": "Rue 10, Dakar",
            "phone": "+221 77 000 00 00",
            "whatsapp": "+221 77 000 00 00",
            "email": "contact@alpha.test",
            "website": "alpha.test",
            "show_prices": "1",
            "accept_requests": "1",
            "public_product_ids": [
                str(self.prod_a_public1),
                str(self.prod_b_public),
            ],
        }
        resp = self.admin_a.post(
            "/ma-page-publique",
            data={k: v for k, v in payload.items() if k != "csrf_token"},
        )
        self.assertEqual(resp.status_code, 400)

        invalid_cases = [
            ({"slug": "ab"}, "Adresse invalide"),
            ({"slug": "-alpha"}, "Adresse invalide"),
            ({"slug": "Alpha-Services"}, "Adresse invalide"),
            ({"slug": "annuaire"}, "réservée"),
            ({"sector": "inconnu"}, "Secteur d'activité invalide"),
            ({"website": "javascript:alert(1)"}, "Adresse web invalide"),
            ({"email": "pas-un-email"}, "Adresse e-mail invalide"),
            ({"headline": "x" * 161}, "accroche"),
        ]
        for overrides, expected_error in invalid_cases:
            data = dict(payload)
            data.update(overrides)
            resp = self.post(
                self.admin_a, "/ma-page-publique", data, follow_redirects=False
            )
            self.assertEqual(resp.status_code, 200, overrides)
            self.assertIn(expected_error, body(resp), overrides)
            self.assertEqual(
                self.query_one("SELECT COUNT(*) AS n FROM public_profiles")["n"], 0
            )
            self.assertEqual(
                self.query_one(
                    "SELECT is_public FROM products WHERE id = ?",
                    (self.prod_a_public1,),
                )["is_public"],
                0,
            )

        resp = self.post(
            self.admin_a, "/ma-page-publique", payload, follow_redirects=False
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers.get("Location", "").endswith("/ma-page-publique"))

        profile = self.query_one(
            "SELECT * FROM public_profiles WHERE company_id = ?", (self.company_a,)
        )
        self.assertIsNotNone(profile)
        self.assertEqual(profile["slug"], "alpha-services")
        self.assertEqual(profile["website"], "https://alpha.test")
        self.assertEqual(int(profile["is_published"]), 1)
        self.assertEqual(int(profile["show_prices"]), 1)
        self.assertEqual(int(profile["accept_requests"]), 1)
        self.assertEqual(
            int(self.query_one("SELECT is_public FROM products WHERE id = ?", (self.prod_a_public1,))["is_public"]),
            1,
        )
        for hidden_id in (self.prod_a_public2, self.prod_a_private, self.prod_b_public):
            self.assertEqual(
                int(self.query_one("SELECT is_public FROM products WHERE id = ?", (hidden_id,))["is_public"]),
                0,
            )
        log = self.query_one(
            "SELECT * FROM activity_log WHERE company_id = ? AND entity = 'page_publique' "
            "ORDER BY id DESC LIMIT 1",
            (self.company_a,),
        )
        self.assertIsNotNone(log)
        self.assertEqual(log["action"], "creation")
        self.assertEqual(log["user_id"], self.admin_a_id)

        resp = self.admin_a.get("/ma-page-publique")
        text = body(resp)
        self.assertIn(f"{APP_URL}/entreprise/alpha-services", text)
        self.assertNotIn("http://localhost", text)
        self.assertIn('href="/ma-page-publique/qr.svg"', text)

        duplicate = dict(payload)
        duplicate["public_product_ids"] = [str(self.prod_b_public)]
        duplicate["email"] = "contact@beta.test"
        resp = self.post(
            self.admin_b, "/ma-page-publique", duplicate, follow_redirects=False
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("déjà utilisée", body(resp))
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM public_profiles WHERE company_id = ?",
                (self.company_b,),
            )["n"],
            0,
        )

        update_payload = dict(payload)
        for flag in ("is_published", "show_prices", "accept_requests"):
            update_payload.pop(flag)
        update_payload["slug"] = "alpha-services-2"
        update_payload["public_product_ids"] = [str(self.prod_a_public2)]
        resp = self.post(
            self.admin_a, "/ma-page-publique", update_payload, follow_redirects=False
        )
        self.assertEqual(resp.status_code, 302)
        profile = self.query_one(
            "SELECT * FROM public_profiles WHERE company_id = ?", (self.company_a,)
        )
        self.assertEqual(profile["slug"], "alpha-services-2")
        self.assertEqual(int(profile["is_published"]), 0)
        self.assertEqual(int(profile["show_prices"]), 0)
        self.assertEqual(int(profile["accept_requests"]), 0)
        self.assertEqual(
            int(self.query_one("SELECT is_public FROM products WHERE id = ?", (self.prod_a_public1,))["is_public"]),
            0,
        )
        self.assertEqual(
            int(self.query_one("SELECT is_public FROM products WHERE id = ?", (self.prod_a_public2,))["is_public"]),
            1,
        )
        actions = [
            row["action"]
            for row in self.query_all(
                "SELECT action FROM activity_log WHERE company_id = ? AND entity = 'page_publique' "
                "ORDER BY id",
                (self.company_a,),
            )
        ]
        self.assertEqual(actions, ["creation", "modification"])

    # ------------------------------------------------------------------
    # 5. Téléchargement du QR code SVG
    # ------------------------------------------------------------------
    def test_qr_svg_download_admin_only_uses_configured_url(self):
        self.assertEqual(self.admin_a.get("/ma-page-publique/qr.svg").status_code, 404)

        self._configure_profile(self.company_a, "alpha-qr")
        anon = self.app.test_client()
        resp = anon.get("/ma-page-publique/qr.svg")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers.get("Location", ""))
        self.assertEqual(self.agent_a.get("/ma-page-publique/qr.svg").status_code, 403)
        self.assertEqual(self.admin_b.get("/ma-page-publique/qr.svg").status_code, 404)

        calls = []
        original_make = acquisition.segno.make

        def fake_make(target, **kwargs):
            calls.append((target, kwargs))
            return original_make(target, **kwargs)

        with mock.patch.object(acquisition.segno, "make", side_effect=fake_make):
            resp = self.admin_a.get("/ma-page-publique/qr.svg")
            alias = self.admin_a.get("/ma-page-publique/qr")

        expected_target = f"{APP_URL}/entreprise/alpha-qr?src=qr"
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/svg+xml")
        self.assertEqual(
            resp.headers.get("Content-Disposition"),
            'attachment; filename="qr-code-alpha-qr.svg"',
        )
        self.assertTrue(resp.data.startswith(b"<?xml"))
        self.assertIn(b"<svg", resp.data)
        self.assertNotIn(b"\xef\xbb\xbf", resp.data[:3])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], expected_target)
        self.assertEqual(calls[1][0], expected_target)
        self.assertNotIn("localhost", calls[0][0])
        self.assertEqual(alias.status_code, 200)
        self.assertEqual(alias.mimetype, "image/svg+xml")
        self.assertEqual(alias.data[:200], resp.data[:200])

    # ------------------------------------------------------------------
    # 6. Page publique et annuaire : visibilité, filtres, recherche, pagination
    # ------------------------------------------------------------------
    def test_public_profile_directory_visibility_filters_search_and_pagination(self):
        self._configure_profile(
            self.company_a,
            "alpha-services",
            selected_products=(self.prod_a_public1, self.prod_a_public2),
        )
        self._configure_profile(
            self.company_b,
            "beta-commerce",
            selected_products=(self.prod_b_public,),
            sector="commerce",
            city="Thiès",
            show_prices=0,
        )
        self.execute(
            "UPDATE products SET is_public = 1 WHERE id = ?", (self.prod_a_inactive,)
        )

        # Profil non publié : société Gamma.
        cur = self._conn.execute(
            "INSERT INTO companies (name, slug, base_currency, is_active) "
            "VALUES ('Entreprise Gamma', 'entreprise-gamma', 'XOF', 1)"
        )
        gamma_id = cur.lastrowid
        self._conn.execute(
            "INSERT INTO public_profiles (company_id, slug, is_published, sector, city) "
            "VALUES (?, 'gamma-services', 0, 'services', 'Dakar')",
            (gamma_id,),
        )
        # Profil publié mais société inactive : société Delta.
        cur = self._conn.execute(
            "INSERT INTO companies (name, slug, base_currency, is_active) "
            "VALUES ('Entreprise Delta', 'entreprise-delta', 'XOF', 0)"
        )
        delta_id = cur.lastrowid
        self._conn.execute(
            "INSERT INTO public_profiles (company_id, slug, is_published, sector, city) "
            "VALUES (?, 'delta-services', 1, 'services', 'Dakar')",
            (delta_id,),
        )
        for idx in range(1, 13):
            cur = self._conn.execute(
                "INSERT INTO companies (name, slug, base_currency, is_active) "
                "VALUES (?, ?, 'XOF', 1)",
                (f"Societe {idx:02d}", f"societe-{idx:02d}"),
            )
            self._conn.execute(
                "INSERT INTO public_profiles (company_id, slug, is_published, sector, city) "
                "VALUES (?, ?, 1, 'btp', 'Dakar')",
                (cur.lastrowid, f"societe-{idx:02d}"),
            )
        self._conn.commit()

        anon = self.app.test_client()
        resp = anon.get("/entreprise/alpha-services")
        self.assertEqual(resp.status_code, 200)
        text = body(resp)
        self.assertIn("Entreprise Alpha", text)
        self.assertIn("Artisanat et services à Dakar", text)
        self.assertIn("Présentation de l'entreprise.", text)
        self.assertIn("Produit Public Alpha", text)
        self.assertIn("Service Public Alpha", text)
        self.assertIn(format_money(1500, "XOF"), text)
        self.assertNotIn("Produit Prive Alpha", text)
        self.assertNotIn("Produit Inactif Alpha", text)
        self.assertNotIn("Produit Public Beta", text)
        self.assertIn(f'action="/entreprise/alpha-services/demande"', text)
        self.assertIn('name="source" value="web"', text)
        self.assertIn('name="website"', text)
        self.assertIn('name="csrf_token"', text)
        self.assertIn("https://wa.me/221770000000", text)
        self.assertIn("mailto:contact@entreprise.test", text)

        resp = anon.get("/entreprise/alpha-services", query_string={"src": "qr"})
        self.assertIn('name="source" value="qr"', body(resp))
        resp = anon.get("/entreprise/alpha-services", query_string={"src": "directory"})
        self.assertIn('name="source" value="annuaire"', body(resp))
        resp = anon.get("/entreprise/alpha-services", query_string={"src": "inconnu"})
        self.assertIn('name="source" value="web"', body(resp))
        self.assertEqual(anon.get("/entreprise/ALPHA-SERVICES").status_code, 200)

        resp = anon.get("/entreprise/beta-commerce")
        self.assertEqual(resp.status_code, 200)
        beta_text = body(resp)
        self.assertIn("Produit Public Beta", beta_text)
        self.assertIn("Prix sur demande", beta_text)
        self.assertNotIn(format_money(9000, "XOF"), beta_text)

        self.assertEqual(anon.get("/entreprise/gamma-services").status_code, 404)
        self.assertEqual(anon.get("/entreprise/delta-services").status_code, 404)
        self.assertEqual(anon.get("/entreprise/inconnue").status_code, 404)

        # Un admin connecté voit la page publique complète, pas la coque privée.
        resp = self.admin_a.get("/entreprise/alpha-services")
        self.assertEqual(resp.status_code, 200)
        connected_text = body(resp)
        self.assertIn("site-public-body", connected_text)
        self.assertIn("Produit Public Alpha", connected_text)
        self.assertIn("Demander un devis", connected_text)

        resp = anon.get("/annuaire")
        self.assertEqual(resp.status_code, 200)
        directory = body(resp)
        self.assertIn('class="pv-grid pv-grid-3"', directory)
        self.assertIn("Entreprise Alpha", directory)
        self.assertIn("Entreprise Beta", directory)
        self.assertIn("Societe 01", directory)
        self.assertNotIn("Societe 12", directory)
        self.assertNotIn("Entreprise Gamma", directory)
        self.assertNotIn("Entreprise Delta", directory)
        self.assertIn("Page 1 sur 2", directory)
        self.assertIn("page=2", directory)

        resp = anon.get("/annuaire", query_string={"page": 2})
        page2 = body(resp)
        self.assertIn("Societe 12", page2)
        self.assertNotIn("Entreprise Alpha", page2)
        self.assertIn("Page 2 sur 2", page2)
        resp = anon.get("/annuaire", query_string={"page": 999})
        self.assertIn("Page 2 sur 2", body(resp))

        resp = anon.get("/annuaire", query_string={"q": "Thiès"})
        search_city = body(resp)
        self.assertIn("Entreprise Beta", search_city)
        self.assertNotIn("Entreprise Alpha", search_city)

        resp = anon.get(
            "/annuaire", query_string={"q": "Alpha", "secteur": "services"}
        )
        search_sector = body(resp)
        self.assertIn("Entreprise Alpha", search_sector)
        self.assertNotIn("Entreprise Beta", search_sector)

        resp = anon.get("/annuaire", query_string={"secteur": "commerce"})
        commerce = body(resp)
        self.assertIn("Entreprise Beta", commerce)
        self.assertNotIn("Entreprise Alpha", commerce)

        resp = anon.get("/annuaire", query_string={"q": "introuvable-xyz"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Aucune entreprise trouvée", body(resp))

    # ------------------------------------------------------------------
    # 7. Formulaire public : CSRF, honeypot, validation, sources
    # ------------------------------------------------------------------
    def test_public_form_csrf_honeypot_validation_and_source_whitelist(self):
        self._configure_profile(
            self.company_a,
            "alpha-services",
            selected_products=(self.prod_a_public1, self.prod_a_public2),
        )
        self.execute(
            "UPDATE products SET is_public = 1 WHERE id = ?", (self.prod_b_public,)
        )
        anon = self.app.test_client()
        self.token(anon)
        path = "/entreprise/alpha-services/demande"

        resp = anon.post(
            path,
            data=self._public_payload(),
            environ_base={"REMOTE_ADDR": "10.0.0.99"},
        )
        self.assertEqual(resp.status_code, 400)
        resp = anon.post(
            path,
            data=dict(self._public_payload(), csrf_token="mauvais-jeton"),
            environ_base={"REMOTE_ADDR": "10.0.0.99"},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 0
        )

        resp = self.post(
            anon,
            path,
            self._public_payload(website="http://spam.example"),
            environ_base={"REMOTE_ADDR": "10.0.0.98"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers.get("Location", "").endswith("/merci"))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 0
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM activity_log")["n"], 0
        )

        invalid_cases = [
            ({"name": ""}, "Votre nom est obligatoire."),
            (
                {"email": "", "phone": ""},
                "Indiquez au moins un e-mail ou un numéro de téléphone.",
            ),
            ({"email": "pas-un-email", "phone": ""}, "Adresse e-mail invalide"),
            ({"message": "", "product_ids": []}, "Décrivez votre besoin"),
            ({"product_ids": ["abc"]}, "Produit demandé invalide."),
            (
                {"product_ids": [str(self.prod_b_public)]},
                "n'est plus disponible",
            ),
            ({"name": "x" * 121}, "Le nom ne doit pas dépasser 120 caractères."),
        ]
        for overrides, expected in invalid_cases:
            resp = self.post(
                anon,
                path,
                self._public_payload(**overrides),
                environ_base={"REMOTE_ADDR": "10.0.0.97"},
            )
            self.assertEqual(resp.status_code, 200, overrides)
            self.assertIn(expected, body(resp), overrides)
            self.assertEqual(
                self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 0
            )

        raw_xss = anon.post(
            path,
            data=dict(
                self._public_payload(
                    name="<script>alert(1)</script>",
                    message="",
                    product_ids=[],
                ),
                csrf_token=self.token(anon),
            ),
            environ_base={"REMOTE_ADDR": "10.0.0.97"},
        )
        raw_text = raw_xss.get_data(as_text=True)
        self.assertNotIn("<script>alert(1)</script>", raw_text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", raw_text)

        source_cases = [
            ("10.0.0.1", path, "qr", "qr"),
            ("10.0.0.2", "/entreprise/alpha-services/demande-devis", "annuaire", "annuaire"),
            ("10.0.0.3", "/entreprise/alpha-services", "whatsapp", "whatsapp"),
            ("10.0.0.4", path, "form", "web"),
            ("10.0.0.5", path, "<script>alert(1)</script>", "web"),
        ]
        for ip, route, submitted_source, expected_source in source_cases:
            resp = self.post(
                anon,
                route,
                self._public_payload(source=submitted_source),
                environ_base={"REMOTE_ADDR": ip},
            )
            self.assertEqual(resp.status_code, 302, submitted_source)
            self.assertTrue(resp.headers.get("Location", "").endswith("/merci"))
            row = self.query_one(
                "SELECT source, requested_items, requested_items_json "
                "FROM quote_requests WHERE ip = ?",
                (ip,),
            )
            self.assertIsNotNone(row, ip)
            self.assertEqual(row["source"], expected_source, submitted_source)
            items = json.loads(row["requested_items_json"])
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["product_id"], self.prod_a_public1)
            self.assertEqual(items[0]["quantity"], 1)
            self.assertIn("1 × Produit Public Alpha", row["requested_items"])
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 5
        )

    # ------------------------------------------------------------------
    # 8. Demande publique : instantané, rate limit, merci, notification unique
    # ------------------------------------------------------------------
    def test_public_request_snapshot_rate_limit_thankyou_disabled_and_notification(self):
        self._configure_profile(
            self.company_a,
            "alpha-services",
            selected_products=(self.prod_a_public1, self.prod_a_public2),
        )
        anon = self.app.test_client()
        self.token(anon)
        path = "/entreprise/alpha-services/demande"
        ip1 = "10.1.1.1"
        resp = self.post(
            anon,
            path,
            self._public_payload(
                product_ids=[str(self.prod_a_public1), str(self.prod_a_public2)],
                source="qr",
            ),
            environ_base={"REMOTE_ADDR": ip1},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.headers.get("Location"), "/entreprise/alpha-services/merci"
        )
        row = self.query_one("SELECT * FROM quote_requests ORDER BY id LIMIT 1")
        self.assertIsNotNone(row)
        self.assertEqual(row["name"], "Awa Ndiaye")
        self.assertEqual(row["company"], "Société Awa")
        self.assertEqual(row["email"], "awa@example.test")
        self.assertEqual(row["phone"], "+221 76 123 45 67")
        self.assertEqual(row["city"], "Dakar")
        self.assertEqual(row["message"], "Bonjour, je souhaite recevoir un devis.")
        self.assertEqual(row["source"], "qr")
        self.assertEqual(row["status"], "new")
        self.assertEqual(row["internal_note"], "")
        self.assertIsNone(row["client_id"])
        self.assertIsNone(row["quote_id"])
        self.assertEqual(row["product_id"], self.prod_a_public1)
        self.assertEqual(row["ip"], ip1)
        self.assertTrue(row["created_at"])
        self.assertTrue(row["updated_at"])
        expected_items = [
            {
                "product_id": self.prod_a_public1,
                "name": "Produit Public Alpha",
                "quantity": 1,
            },
            {
                "product_id": self.prod_a_public2,
                "name": "Service Public Alpha",
                "quantity": 1,
            },
        ]
        self.assertEqual(json.loads(row["requested_items_json"]), expected_items)
        self.assertEqual(
            row["requested_items"],
            "1 × Produit Public Alpha ; 1 × Service Public Alpha",
        )

        # Le libellé enregistré ne doit pas suivre les modifications ultérieures du catalogue.
        self.execute(
            "UPDATE products SET name = 'Produit Modifié', price = 9999 WHERE id = ?",
            (self.prod_a_public1,),
        )
        row_after = self.query_one(
            "SELECT requested_items, requested_items_json FROM quote_requests WHERE id = ?",
            (row["id"],),
        )
        self.assertEqual(json.loads(row_after["requested_items_json"]), expected_items)
        self.assertEqual(
            row_after["requested_items"],
            "1 × Produit Public Alpha ; 1 × Service Public Alpha",
        )
        self.assertNotIn("price", expected_items[0])

        log = self.query_one(
            "SELECT * FROM activity_log WHERE entity = 'demande_devis' AND entity_id = ?",
            (row["id"],),
        )
        self.assertIsNotNone(log)
        self.assertIsNone(log["user_id"])
        self.assertEqual(log["user_name"], "Visiteur")
        self.assertEqual(log["action"], "creation")
        self.assertIn(str(row["id"]), log["details"])
        self.assertEqual(self.mail_mock.call_count, 1)
        self.assertEqual(self.mail_mock.call_args.args[0], "contact@entreprise.test")

        resp = anon.get("/entreprise/alpha-services/merci")
        self.assertEqual(resp.status_code, 200)
        thanks = body(resp)
        self.assertIn("Merci, votre demande a bien été envoyée.", thanks)
        self.assertIn("Entreprise Alpha", thanks)

        for table in ("quotes", "clients", "invoices", "payments", "stock_movements", "email_outbox"):
            self.assertEqual(
                self.query_one(f"SELECT COUNT(*) AS n FROM {table}")["n"], 0, table
            )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (self.prod_a_public1,))["stock"],
            10,
        )

        # 5 demandes autorisées par heure et par IP, la 6e est refusée en 429.
        for idx in range(4):
            resp = self.post(
                anon,
                path,
                self._public_payload(name=f"Prospect {idx + 2}"),
                environ_base={"REMOTE_ADDR": ip1},
            )
            self.assertEqual(resp.status_code, 302, idx)
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM quote_requests WHERE ip = ?", (ip1,)
            )["n"],
            5,
        )
        self.assertEqual(self.mail_mock.call_count, 5)
        resp = self.post(
            anon,
            path,
            self._public_payload(name="Prospect Trop Nombreux"),
            environ_base={"REMOTE_ADDR": ip1},
        )
        self.assertEqual(resp.status_code, 429)
        self.assertIn("Trop de demandes", body(resp))
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM quote_requests WHERE ip = ?", (ip1,)
            )["n"],
            5,
        )
        self.assertEqual(self.mail_mock.call_count, 5)
        resp = self.post(
            anon,
            path,
            self._public_payload(name="Prospect Autre IP"),
            environ_base={"REMOTE_ADDR": "10.1.1.2"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 6
        )
        self.assertEqual(self.mail_mock.call_count, 6)

        # Formulaire désactivé : page publique sans formulaire, POST et merci en 404.
        self.execute(
            "UPDATE public_profiles SET accept_requests = 0 WHERE company_id = ?",
            (self.company_a,),
        )
        resp = anon.get("/entreprise/alpha-services")
        self.assertEqual(resp.status_code, 200)
        disabled_page = body(resp)
        self.assertIn("Demandes en ligne indisponibles", disabled_page)
        self.assertNotIn('action="/entreprise/alpha-services/demande"', disabled_page)
        resp = self.post(
            anon,
            path,
            self._public_payload(name="Prospect Desactive"),
            environ_base={"REMOTE_ADDR": "10.1.1.3"},
        )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(anon.get("/entreprise/alpha-services/merci").status_code, 404)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 6
        )

        self.execute(
            "UPDATE public_profiles SET is_published = 0 WHERE company_id = ?",
            (self.company_a,),
        )
        self.assertEqual(anon.get("/entreprise/alpha-services").status_code, 404)
        self.assertEqual(anon.get("/entreprise/alpha-services/merci").status_code, 404)

        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"], 0
        )
        self.assertEqual(self.mail_mock.call_count, 6)
        self.assertEqual(
            [call.args[0] for call in self.mail_mock.call_args_list],
            ["contact@entreprise.test"] * 6,
        )
        self.smtp_mock.assert_not_called()

    # ------------------------------------------------------------------
    # 8b. Notification : destinataire, contenu, Host falsifié, injection
    # ------------------------------------------------------------------
    def test_public_request_notification_recipient_content_and_falsified_host(self):
        self._configure_profile(
            self.company_a,
            "alpha-notif",
            selected_products=(self.prod_a_public1,),
            email="contact@alpha.test",
        )
        self._configure_profile(
            self.company_b,
            "beta-notif",
            selected_products=(self.prod_b_public,),
            email="contact@beta.test",
        )
        self.mail_mock.reset_mock()
        anon = self.app.test_client()
        self.assertEqual(anon.get("/entreprise/alpha-notif").status_code, 200)
        self.token(anon)
        cookie = anon.get_cookie("faktupro_session")
        self.assertIsNotNone(cookie)
        anon.set_cookie(
            "faktupro_session",
            cookie.value,
            domain="attaquant.example",
            origin_only=False,
        )
        resp = self.post(
            anon,
            "/entreprise/alpha-notif/demande",
            self._public_payload(
                message="Besoin urgent de 10 pièces.",
                product_ids=[str(self.prod_a_public1)],
            ),
            headers={"Host": "attaquant.example"},
            environ_base={"REMOTE_ADDR": "10.2.0.1"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.headers.get("Location"), "/entreprise/alpha-notif/merci"
        )
        row = self.query_one("SELECT * FROM quote_requests")
        self.assertIsNotNone(row)
        self.mail_mock.assert_called_once()
        to_email, subject, body = self.mail_mock.call_args.args
        self.assertEqual(to_email, "contact@alpha.test")
        self.assertNotEqual(to_email, "awa@example.test")
        self.assertNotEqual(to_email, "contact@beta.test")
        self.assertIn("Nouvelle demande de devis sur votre page publique", subject)
        self.assertNotIn("\r", subject)
        self.assertNotIn("\n", subject)
        for expected in (
            "Awa Ndiaye",
            "Société Awa",
            "+221 76 123 45 67",
            "awa@example.test",
            "Produit Public Alpha",
            "Besoin urgent de 10 pièces.",
            f"{APP_URL}/demandes-devis/{row['id']}",
        ):
            self.assertIn(expected, body)
        self.assertNotIn("attaquant.example", body)
        self.assertNotIn("http://localhost", body)
        self.assertNotIn("contact@beta.test", f"{to_email} {subject} {body}")
        self.smtp_mock.assert_not_called()

    def test_public_request_notification_falls_back_to_company_email_and_skips_when_none(self):
        self._configure_profile(
            self.company_a,
            "alpha-fallback",
            selected_products=(self.prod_a_public1,),
            email="",
        )
        self.execute(
            "INSERT OR REPLACE INTO settings (company_id, key, value) "
            "VALUES (?, 'company_email', ?)",
            (self.company_a, "direction@alpha.test"),
        )
        anon = self.app.test_client()
        self.token(anon)
        resp = self.post(
            anon,
            "/entreprise/alpha-fallback/demande",
            self._public_payload(),
            environ_base={"REMOTE_ADDR": "10.2.0.2"},
        )
        self.assertEqual(resp.status_code, 302)
        self.mail_mock.assert_called_once()
        self.assertEqual(self.mail_mock.call_args.args[0], "direction@alpha.test")

        self.execute(
            "DELETE FROM settings WHERE company_id = ? AND key = 'company_email'",
            (self.company_a,),
        )
        self.mail_mock.reset_mock()
        resp = self.post(
            anon,
            "/entreprise/alpha-fallback/demande",
            self._public_payload(name="Prospect Sans Adresse"),
            environ_base={"REMOTE_ADDR": "10.2.0.3"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.headers.get("Location"), "/entreprise/alpha-fallback/merci"
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 2
        )
        self.mail_mock.assert_not_called()

    def test_public_request_notification_failure_keeps_request_and_thank_you(self):
        self._configure_profile(
            self.company_a,
            "alpha-fail",
            selected_products=(self.prod_a_public1,),
            email="contact@alpha.test",
        )
        anon = self.app.test_client()
        self.token(anon)

        self.mail_mock.return_value = False
        resp = self.post(
            anon,
            "/entreprise/alpha-fail/demande",
            self._public_payload(name="Prospect Retour Faux"),
            environ_base={"REMOTE_ADDR": "10.2.0.4"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers.get("Location"), "/entreprise/alpha-fail/merci")
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 1
        )
        self.mail_mock.assert_called_once()

        self.mail_mock.reset_mock()
        self.mail_mock.side_effect = RuntimeError("SMTP indisponible")
        resp = self.post(
            anon,
            "/entreprise/alpha-fail/demande",
            self._public_payload(name="Prospect Exception"),
            environ_base={"REMOTE_ADDR": "10.2.0.5"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        thanks = body(resp)
        self.assertIn("Merci, votre demande a bien été envoyée.", thanks)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 2
        )
        self.mail_mock.assert_called_once()
        self.assertEqual(self.mail_mock.call_args.args[0], "contact@alpha.test")

    def test_public_request_no_notification_for_rejected_or_limited_requests(self):
        self._configure_profile(
            self.company_a,
            "alpha-rejets",
            selected_products=(self.prod_a_public1,),
            email="contact@alpha.test",
        )
        anon = self.app.test_client()
        self.token(anon)
        path = "/entreprise/alpha-rejets/demande"

        resp = self.post(
            anon,
            path,
            self._public_payload(website="https://robot.example"),
            environ_base={"REMOTE_ADDR": "10.2.1.1"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 0
        )
        self.mail_mock.assert_not_called()

        resp = self.post(
            anon,
            path,
            self._public_payload(name=""),
            environ_base={"REMOTE_ADDR": "10.2.1.2"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 0
        )
        self.mail_mock.assert_not_called()

        for idx in range(5):
            resp = self.post(
                anon,
                path,
                self._public_payload(name=f"Prospect Limite {idx + 1}"),
                environ_base={"REMOTE_ADDR": "10.2.1.3"},
            )
            self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.mail_mock.call_count, 5)
        resp = self.post(
            anon,
            path,
            self._public_payload(name="Prospect Bloqué"),
            environ_base={"REMOTE_ADDR": "10.2.1.3"},
        )
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 5
        )
        self.assertEqual(self.mail_mock.call_count, 5)

        self.mail_mock.reset_mock()
        self.execute(
            "UPDATE public_profiles SET accept_requests = 0 WHERE company_id = ?",
            (self.company_a,),
        )
        resp = self.post(
            anon,
            path,
            self._public_payload(name="Prospect Désactivé"),
            environ_base={"REMOTE_ADDR": "10.2.1.4"},
        )
        self.assertEqual(resp.status_code, 404)
        self.mail_mock.assert_not_called()
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 5
        )

    def test_public_request_notification_sanitizes_header_injection(self):
        self._configure_profile(
            self.company_a,
            "alpha-crlf",
            selected_products=(self.prod_a_public1,),
            email="contact@alpha.test",
        )
        anon = self.app.test_client()
        self.token(anon)
        resp = self.post(
            anon,
            "/entreprise/alpha-crlf/demande",
            self._public_payload(
                name="Awa\r\nBcc: pirate@example.test",
                company="Société\r\nX-Injection: 1",
                message="Bonjour\r\nLigne 2",
            ),
            environ_base={"REMOTE_ADDR": "10.2.2.1"},
        )
        self.assertEqual(resp.status_code, 302)
        row = self.query_one("SELECT * FROM quote_requests")
        self.assertIsNotNone(row)
        self.assertEqual(row["name"], "Awa Bcc: pirate@example.test")
        self.assertEqual(row["company"], "Société X-Injection: 1")
        self.mail_mock.assert_called_once()
        to_email, subject, body = self.mail_mock.call_args.args
        self.assertEqual(to_email, "contact@alpha.test")
        self.assertNotIn("\r", subject)
        self.assertNotIn("\n", subject)
        header_block = body.split("Message :", 1)[0]
        self.assertNotIn("\r", header_block)
        self.assertNotIn("\nBcc:", body)
        self.assertIn("Prospect : Awa Bcc: pirate@example.test\n", body)
        self.assertIn("Entreprise : Société X-Injection: 1\n", body)

    def test_public_form_displays_data_use_information_and_privacy_link(self):
        self._configure_profile(
            self.company_a,
            "alpha-privacy",
            selected_products=(self.prod_a_public1,),
            email="contact@alpha.test",
        )
        anon = self.app.test_client()
        resp = anon.get("/entreprise/alpha-privacy")
        self.assertEqual(resp.status_code, 200)
        text = body(resp)
        self.assertIn(
            "Les informations saisies dans ce formulaire sont reçues uniquement par Entreprise Alpha "
            "(et traitées techniquement par la plateforme Reglano éditée par WATEX TELECOM) "
            "afin de vous répondre concernant votre demande de devis.",
            text,
        )
        self.assertIn(
            "Elles sont utilisées exclusivement pour vous recontacter au sujet de votre demande de devis.",
            text,
        )
        self.assertIn(
            '<a class="link" href="/confidentialite">Consulter la politique de confidentialité</a>',
            text,
        )
        self.assertIn(
            "Votre demande est transmise à Entreprise Alpha, qui peut être notifiée par e-mail afin de vous répondre.",
            text,
        )
        self.assertNotIn("Aucun e-mail automatique n'est envoyé", text)
        self.assertEqual(anon.get("/confidentialite").status_code, 200)

    # ------------------------------------------------------------------
    # 9. Boîte privée : rôles, recherche, statut, note, isolation, menu
    # ------------------------------------------------------------------
    def test_private_requests_inbox_roles_search_status_note_and_isolation(self):
        req1 = self._insert_request(
            self.company_a,
            name="Awa Ndiaye",
            company="Société Awa",
            email="awa@example.test",
            phone="+221 76 123 45 67",
            city="Rufisque",
            message="Besoin de 10 produits",
            source="qr",
            status="new",
            requested_items=[self._snapshot_for(self.prod_a_public1)],
            product_id=self.prod_a_public1,
            updated_at="2020-01-01 00:00:00",
        )
        req2 = self._insert_request(
            self.company_a,
            name="Mamadou Fall",
            company="Fall SARL",
            email="mamadou@example.test",
            city="Thiès",
            message="Service de maintenance",
            source="annuaire",
            status="contacted",
            requested_items=[self._snapshot_for(self.prod_a_public2)],
            product_id=self.prod_a_public2,
        )
        req3 = self._insert_request(
            self.company_a,
            name="Fatou Ba",
            company="Ba & Fils",
            email="fatou@example.test",
            city="Kaolack",
            message="Livraison urgente",
            source="web",
            status="new",
            updated_at="2020-01-01 00:00:00",
        )
        req_b = self._insert_request(
            self.company_b,
            name="Client Beta",
            company="Beta Client",
            email="client@beta.test",
            city="Ziguinchor",
            message="Demande Beta confidentielle",
            source="web",
            status="new",
        )

        anon = self.app.test_client()
        self.token(anon)
        resp = anon.get("/demandes-devis")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers.get("Location", ""))
        resp = anon.get(f"/demandes-devis/{req1}")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers.get("Location", ""))
        resp = self.post(
            anon, f"/demandes-devis/{req1}/statut", {"status": "lost"}
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers.get("Location", ""))

        admin = self.admin_a
        resp = admin.get("/demandes-devis")
        self.assertEqual(resp.status_code, 200)
        inbox = body(resp)
        self.assertIn("Awa Ndiaye", inbox)
        self.assertIn("Mamadou Fall", inbox)
        self.assertIn("Fatou Ba", inbox)
        self.assertNotIn("Client Beta", inbox)
        self.assertNotIn("Demande Beta confidentielle", inbox)
        self.assertIn("Nouvelle", inbox)
        self.assertIn("Contactée", inbox)
        self.assertIn("<td>QR code</td>", inbox)
        self.assertIn("<td>Annuaire</td>", inbox)
        self.assertIn("<td>Formulaire web</td>", inbox)
        self.assertNotIn(">new<", inbox)
        self.assertNotIn(">contacted<", inbox)
        self.assertNotIn("<td>web</td>", inbox)
        self.assertNotIn("<td>qr</td>", inbox)

        resp = admin.get("/demandes-devis", query_string={"q": "Awa"})
        filtered = body(resp)
        self.assertIn("Awa Ndiaye", filtered)
        self.assertNotIn("Mamadou Fall", filtered)
        self.assertNotIn("Fatou Ba", filtered)
        resp = admin.get("/demandes-devis", query_string={"q": "Thiès"})
        self.assertIn("Mamadou Fall", body(resp))
        resp = admin.get("/demandes-devis", query_string={"q": "Livraison urgente"})
        city_search = body(resp)
        self.assertIn("Fatou Ba", city_search)
        self.assertNotIn("Awa Ndiaye", city_search)
        resp = admin.get("/demandes-devis", query_string={"status": "contacted"})
        filtered_status = body(resp)
        self.assertIn("Mamadou Fall", filtered_status)
        self.assertNotIn("Awa Ndiaye", filtered_status)
        resp = admin.get("/demandes-devis", query_string={"status": "invalide"})
        ignored_status = body(resp)
        self.assertIn("Awa Ndiaye", ignored_status)
        self.assertIn("Mamadou Fall", ignored_status)

        resp = admin.get(f"/demandes-devis/{req1}")
        self.assertEqual(resp.status_code, 200)
        detail = body(resp)
        self.assertIn("Awa Ndiaye", detail)
        self.assertIn("Besoin de 10 produits", detail)
        self.assertIn("Produit Public Alpha", detail)
        self.assertIn("QR code", detail)
        self.assertIn("Nouvelle", detail)
        self.assertIn(f'action="/demandes-devis/{req1}/statut"', detail)
        self.assertIn(f'action="/demandes-devis/{req1}/note"', detail)
        self.assertIn(f'href="/demandes-devis/{req1}/preparer"', detail)
        self.assertEqual(admin.get(f"/demandes-devis/{req_b}").status_code, 404)

        # Agent : lecture et écriture autorisées.
        agent = self.agent_a
        self.assertEqual(agent.get("/demandes-devis").status_code, 200)
        self.assertEqual(agent.get(f"/demandes-devis/{req1}").status_code, 200)
        self.assertEqual(agent.get(f"/demandes-devis/{req1}/preparer").status_code, 200)
        resp = self.post(
            agent, f"/demandes-devis/{req3}/statut", {"status": "contacted"}
        )
        self.assertEqual(resp.status_code, 302)
        row3 = self.query_one(
            "SELECT status, updated_at FROM quote_requests WHERE id = ?", (req3,)
        )
        self.assertEqual(row3["status"], "contacted")
        self.assertNotEqual(row3["updated_at"], "2020-01-01 00:00:00")
        log = self.query_one(
            "SELECT * FROM activity_log WHERE action = 'changement_statut' "
            "AND entity = 'demande_devis' AND entity_id = ?",
            (req3,),
        )
        self.assertIsNotNone(log)
        self.assertEqual(log["user_id"], self.agent_a_id)

        resp = self.post(
            agent,
            f"/demandes-devis/{req3}/statut",
            {"status": "statut-bidon"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Statut de demande invalide.", body(resp))
        self.assertEqual(
            self.query_one("SELECT status FROM quote_requests WHERE id = ?", (req3,))["status"],
            "contacted",
        )

        resp = self.post(
            agent, f"/demandes-devis/{req1}/note", {"internal_note": "Relancer lundi"}
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            self.query_one("SELECT internal_note FROM quote_requests WHERE id = ?", (req1,))["internal_note"],
            "Relancer lundi",
        )
        resp = self.post(
            agent,
            f"/demandes-devis/{req1}/note",
            {"internal_note": "x" * 2001},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("2 000 caractères", body(resp))
        self.assertEqual(
            self.query_one("SELECT internal_note FROM quote_requests WHERE id = ?", (req1,))["internal_note"],
            "Relancer lundi",
        )
        resp = self.post(
            agent, f"/demandes-devis/{req1}/notes", {"note": "Note via alias"}
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            self.query_one("SELECT internal_note FROM quote_requests WHERE id = ?", (req1,))["internal_note"],
            "Note via alias",
        )

        # Caisse : lecture seule, mutations interdites.
        cashier = self.cashier_a
        self.assertEqual(cashier.get("/demandes-devis").status_code, 200)
        resp = cashier.get(f"/demandes-devis/{req1}")
        self.assertEqual(resp.status_code, 200)
        cashier_detail = body(resp)
        self.assertIn("Votre rôle permet de consulter", cashier_detail)
        self.assertNotIn(f'action="/demandes-devis/{req1}/statut"', cashier_detail)
        self.assertEqual(
            self.post(cashier, f"/demandes-devis/{req1}/statut", {"status": "won"}).status_code,
            403,
        )
        self.assertEqual(
            self.post(cashier, f"/demandes-devis/{req1}/note", {"internal_note": "Interdit"}).status_code,
            403,
        )
        self.assertEqual(cashier.get(f"/demandes-devis/{req1}/preparer").status_code, 403)
        self.assertEqual(
            self.post(
                cashier,
                f"/demandes-devis/{req1}/preparer",
                {"description": "Test", "quantity": "1", "unit_price": "100"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.query_one("SELECT status FROM quote_requests WHERE id = ?", (req1,))["status"],
            "new",
        )

        # Isolation inter-entreprises : admin B ne voit ni ne modifie les demandes A.
        admin_b = self.admin_b
        resp = admin_b.get("/demandes-devis")
        self.assertEqual(resp.status_code, 200)
        b_inbox = body(resp)
        self.assertIn("Client Beta", b_inbox)
        self.assertNotIn("Awa Ndiaye", b_inbox)
        self.assertEqual(admin_b.get(f"/demandes-devis/{req_b}").status_code, 200)
        self.assertEqual(admin_b.get(f"/demandes-devis/{req1}").status_code, 404)
        self.assertEqual(
            self.post(admin_b, f"/demandes-devis/{req1}/statut", {"status": "lost"}).status_code,
            404,
        )
        self.assertEqual(
            self.post(admin_b, f"/demandes-devis/{req1}/note", {"internal_note": "Intrusion"}).status_code,
            404,
        )
        self.assertEqual(
            self.query_one("SELECT status, internal_note FROM quote_requests WHERE id = ?", (req1,))["internal_note"],
            "Note via alias",
        )

        # Menu, compteur et lien du tableau de bord.
        resp = admin.get("/dashboard")
        self.assertEqual(resp.status_code, 200)
        dash = body(resp)
        self.assertIn('href="/demandes-devis?status=new"', dash)
        self.assertIn('href="/demandes-devis"', dash)
        self.assertRegex(dash, r'class="nav-count"[^>]*>\s*1\s*<')
        self.assertIn('href="/ma-page-publique"', dash)
        resp = agent.get("/dashboard")
        agent_dash = body(resp)
        self.assertIn('href="/demandes-devis?status=new"', agent_dash)
        self.assertNotIn('href="/ma-page-publique"', agent_dash)

        # Admin A peut aussi changer le statut via l'alias /status.
        resp = self.post(admin, f"/demandes-devis/{req1}/status", {"status": "won"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            self.query_one("SELECT status FROM quote_requests WHERE id = ?", (req1,))["status"],
            "won",
        )
        resp = admin.get("/dashboard")
        self.assertNotIn('class="nav-count"', body(resp))

    # ------------------------------------------------------------------
    # 10. Préparation de devis : nouveau client, valeurs par défaut, double POST
    # ------------------------------------------------------------------
    def test_prepare_quote_new_client_defaults_and_atomic_double_post(self):
        message = "Merci de chiffrer 2 unités.\nLivraison souhaitée."
        req_id = self._insert_request(
            self.company_a,
            name="Awa Ndiaye",
            company="Société Awa",
            email="awa@example.test",
            phone="+221 76 123 45 67",
            city="Rufisque",
            message=message,
            status="new",
            requested_items=[self._snapshot_for(self.prod_a_public1)],
            product_id=self.prod_a_public1,
        )
        stock_before = {
            row["id"]: row["stock"]
            for row in self.query_all("SELECT id, stock FROM products")
        }

        admin = self.admin_a
        resp = admin.get(f"/demandes-devis/{req_id}/preparer")
        self.assertEqual(resp.status_code, 200)
        form_html = body(resp)
        self.assertIn('value="Awa Ndiaye"', form_html)
        self.assertIn('value="Produit Public Alpha"', form_html)
        self.assertIn(f'value="{amount_input_value(1500, "XOF")}"', form_html)
        self.assertIn('value="18"', form_html)
        self.assertIn("Merci de chiffrer 2 unités.", form_html)

        # Un changement de catalogue ne modifie pas l'instantané de la demande.
        self.execute(
            "UPDATE products SET name = 'Produit Renommé', price = 9999 WHERE id = ?",
            (self.prod_a_public1,),
        )

        # Champs omis : les valeurs par défaut de la demande sont utilisées.
        resp = self.post(
            admin, f"/demandes-devis/{req_id}/preparer", {"quantity": "2"}
        )
        self.assertEqual(resp.status_code, 302)
        quote_location = resp.headers.get("Location", "")
        self.assertTrue(quote_location.startswith("/devis/"))

        quotes = self.query_all(
            "SELECT * FROM quotes WHERE company_id = ? ORDER BY id", (self.company_a,)
        )
        self.assertEqual(len(quotes), 1)
        quote = quotes[0]
        self.assertTrue(quote["number"].startswith("DEV-"))
        self.assertTrue(quote["number"].endswith("-0001"))
        self.assertEqual(quote["status"], "draft")
        self.assertEqual(quote["subtotal"], 3000)
        self.assertEqual(quote["discount"], 0)
        self.assertEqual(quote["tax_rate"], 18.0)
        self.assertEqual(quote["tax_amount"], 540)
        self.assertEqual(quote["total"], 3540)
        self.assertEqual(quote["currency_code"], "XOF")
        self.assertEqual(quote["exchange_rate"], 1.0)
        self.assertEqual(quote["notes"], message)
        self.assertEqual(quote_location, f"/devis/{quote['id']}")

        clients = self.query_all(
            "SELECT * FROM clients WHERE company_id = ?", (self.company_a,)
        )
        self.assertEqual(len(clients), 1)
        client = clients[0]
        self.assertEqual(client["name"], "Awa Ndiaye")
        self.assertEqual(client["company"], "Société Awa")
        self.assertEqual(client["email"], "awa@example.test")
        self.assertEqual(client["phone"], "+221 76 123 45 67")
        self.assertEqual(client["city"], "Rufisque")
        self.assertEqual(quote["client_id"], client["id"])

        items = self.query_all(
            "SELECT * FROM quote_items WHERE quote_id = ?", (quote["id"],)
        )
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["product_id"], self.prod_a_public1)
        self.assertEqual(item["description"], "Produit Public Alpha")
        self.assertEqual(item["quantity"], 2)
        self.assertEqual(item["unit_price"], 1500)
        self.assertEqual(item["line_total"], 3000)

        request_row = self.query_one(
            "SELECT * FROM quote_requests WHERE id = ?", (req_id,)
        )
        self.assertEqual(request_row["status"], "quote_preparing")
        self.assertEqual(request_row["quote_id"], quote["id"])
        self.assertEqual(request_row["client_id"], client["id"])

        logs = {
            (row["action"], row["entity"])
            for row in self.query_all(
                "SELECT action, entity FROM activity_log WHERE company_id = ?",
                (self.company_a,),
            )
        }
        self.assertIn(("creation", "client"), logs)
        self.assertIn(("creation", "devis"), logs)
        self.assertIn(("preparation", "demande_devis"), logs)

        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 0)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], 0)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM stock_movements")["n"], 0)
        stock_after = {
            row["id"]: row["stock"]
            for row in self.query_all("SELECT id, stock FROM products")
        }
        self.assertEqual(stock_after, stock_before)

        resp_quote = admin.get(quote_location)
        self.assertEqual(resp_quote.status_code, 200)
        self.assertIn(quote["number"], body(resp_quote))

        # Deuxième POST : aucun doublon de devis ni de client.
        resp = self.post(
            admin,
            f"/demandes-devis/{req_id}/preparer",
            {"quantity": "2"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("déjà été préparé", body(resp))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quotes")["n"], 1
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_items")["n"], 1
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM clients")["n"], 1
        )
        row_after = self.query_one(
            "SELECT quote_id, client_id, status FROM quote_requests WHERE id = ?",
            (req_id,),
        )
        self.assertEqual(row_after["quote_id"], quote["id"])
        self.assertEqual(row_after["client_id"], client["id"])
        self.assertEqual(row_after["status"], "quote_preparing")

    # ------------------------------------------------------------------
    # 11. Préparation de devis : client existant, validations, isolation
    # ------------------------------------------------------------------
    def test_prepare_quote_existing_client_validation_and_company_isolation(self):
        cur = self._conn.execute(
            "INSERT INTO clients (company_id, name, company, email, phone, city) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                self.company_a,
                "Client Existant",
                "Existant SARL",
                "existant@example.test",
                "+221 77 222 22 22",
                "Dakar",
            ),
        )
        client_a = cur.lastrowid
        cur = self._conn.execute(
            "INSERT INTO clients (company_id, name, company, email, phone, city) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                self.company_b,
                "Client Beta",
                "Beta SARL",
                "client@beta.test",
                "+221 77 333 33 33",
                "Ziguinchor",
            ),
        )
        client_b = cur.lastrowid
        self._conn.commit()

        req_existing = self._insert_request(
            self.company_a,
            name="Awa Ndiaye",
            requested_items=[self._snapshot_for(self.prod_a_public1)],
            product_id=self.prod_a_public1,
        )
        req_invalid = self._insert_request(
            self.company_a,
            name="Moussa Diop",
            email="moussa@example.test",
            message="Demande à valider",
            requested_items=[self._snapshot_for(self.prod_a_public1)],
            product_id=self.prod_a_public1,
        )
        req_beta = self._insert_request(
            self.company_b,
            name="Client Beta",
            requested_items=[self._snapshot_for(self.prod_b_public)],
            product_id=self.prod_b_public,
        )

        admin = self.admin_a
        resp = self.post(
            admin,
            f"/demandes-devis/{req_existing}/preparer",
            {
                "client_id": str(client_a),
                "new_client_name": "Nom Ignoré",
                "new_client_company": "Société Ignorée",
                "new_client_email": "ignore@example.test",
                "new_client_phone": "+221 00 000 00 00",
                "new_client_city": "Ignored",
                "description": "Prestation sur mesure",
                "quantity": "3",
                "unit_price": "2000",
                "tax_rate": "10",
                "notes": "Note personnalisée",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers.get("Location", "").startswith("/devis/"))
        quotes_a = self.query_all(
            "SELECT * FROM quotes WHERE company_id = ?", (self.company_a,)
        )
        self.assertEqual(len(quotes_a), 1)
        quote = quotes_a[0]
        self.assertEqual(quote["client_id"], client_a)
        self.assertEqual(quote["subtotal"], 6000)
        self.assertEqual(quote["tax_rate"], 10.0)
        self.assertEqual(quote["tax_amount"], 600)
        self.assertEqual(quote["total"], 6600)
        self.assertEqual(quote["notes"], "Note personnalisée")
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM clients WHERE company_id = ?", (self.company_a,)
            )["n"],
            1,
        )
        item = self.query_one(
            "SELECT * FROM quote_items WHERE quote_id = ?", (quote["id"],)
        )
        self.assertEqual(item["product_id"], self.prod_a_public1)
        self.assertEqual(item["description"], "Prestation sur mesure")
        self.assertEqual(item["quantity"], 3)
        self.assertEqual(item["unit_price"], 2000)
        self.assertEqual(item["line_total"], 6000)
        req_row = self.query_one(
            "SELECT status, quote_id, client_id FROM quote_requests WHERE id = ?",
            (req_existing,),
        )
        self.assertEqual(req_row["status"], "quote_preparing")
        self.assertEqual(req_row["quote_id"], quote["id"])
        self.assertEqual(req_row["client_id"], client_a)

        resp = self.post(
            admin,
            f"/demandes-devis/{req_existing}/preparer",
            {"client_id": str(client_a), "description": "Doublon", "quantity": "1", "unit_price": "10"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quotes WHERE company_id = ?", (self.company_a,))["n"],
            1,
        )

        resp = self.post(
            admin,
            f"/demandes-devis/{req_invalid}/preparer",
            {
                "client_id": "",
                "new_client_name": "",
                "new_client_email": "pas-un-email",
                "new_client_company": "",
                "new_client_phone": "",
                "new_client_city": "",
                "description": "",
                "quantity": "0",
                "unit_price": "abc",
                "tax_rate": "150",
                "notes": "",
            },
        )
        self.assertEqual(resp.status_code, 200)
        errors_text = body(resp)
        for expected in (
            "Le nom du client est obligatoire.",
            "Adresse e-mail invalide.",
            "La désignation de la ligne est obligatoire.",
            "Quantité invalide",
            "Prix unitaire invalide.",
            "Taux de TVA invalide",
        ):
            self.assertIn(expected, errors_text)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quotes WHERE company_id = ?", (self.company_a,))["n"],
            1,
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM clients WHERE company_id = ?", (self.company_a,))["n"],
            1,
        )
        self.assertEqual(
            self.query_one("SELECT status, quote_id FROM quote_requests WHERE id = ?", (req_invalid,))["quote_id"],
            None,
        )
        self.assertEqual(
            self.query_one("SELECT status FROM quote_requests WHERE id = ?", (req_invalid,))["status"],
            "new",
        )

        resp = self.post(
            admin,
            f"/demandes-devis/{req_invalid}/preparer",
            {
                "client_id": str(client_b),
                "description": "Test",
                "quantity": "1",
                "unit_price": "1000",
                "tax_rate": "18",
                "notes": "",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Client introuvable.", body(resp))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quotes WHERE company_id = ?", (self.company_a,))["n"],
            1,
        )

        # Isolation : admin B ne peut ni accéder ni préparer une demande A,
        # et ne peut pas utiliser un client A pour sa propre demande.
        admin_b = self.admin_b
        self.assertEqual(admin_b.get(f"/demandes-devis/{req_invalid}/preparer").status_code, 404)
        self.assertEqual(
            self.post(
                admin_b,
                f"/demandes-devis/{req_invalid}/preparer",
                {"description": "Intrusion", "quantity": "1", "unit_price": "100"},
            ).status_code,
            404,
        )
        resp = self.post(
            admin_b,
            f"/demandes-devis/{req_beta}/preparer",
            {
                "client_id": str(client_a),
                "description": "Test Beta",
                "quantity": "1",
                "unit_price": "9000",
                "tax_rate": "18",
                "notes": "",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Client introuvable.", body(resp))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quotes WHERE company_id = ?", (self.company_b,))["n"],
            0,
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quotes")["n"], 1
        )
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 0)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], 0)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM stock_movements")["n"], 0
        )

    # ------------------------------------------------------------------
    # 11b. Lot 2 : quantités par produit demandé
    # ------------------------------------------------------------------
    def test_public_request_quantities_valid_json_readable_and_notification(self):
        self._configure_profile(
            self.company_a,
            "alpha-quantites",
            selected_products=(self.prod_a_public1, self.prod_a_public2),
        )
        anon = self.app.test_client()
        self.token(anon)
        page = anon.get("/entreprise/alpha-quantites")
        self.assertEqual(page.status_code, 200)
        page_text = body(page)
        self.assertIn(f'name="qty_{self.prod_a_public1}"', page_text)
        self.assertIn(f'name="qty_{self.prod_a_public2}"', page_text)
        self.assertIn('min="1"', page_text)
        self.assertIn('max="10000"', page_text)

        payload = self._public_payload(
            product_ids=[str(self.prod_a_public1), str(self.prod_a_public2)],
            source="qr",
        )
        payload[f"qty_{self.prod_a_public1}"] = "5"
        resp = self.post(
            anon,
            "/entreprise/alpha-quantites/demande",
            payload,
            environ_base={"REMOTE_ADDR": "10.3.0.1"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            resp.headers.get("Location"), "/entreprise/alpha-quantites/merci"
        )
        row = self.query_one("SELECT * FROM quote_requests ORDER BY id DESC LIMIT 1")
        self.assertIsNotNone(row)
        self.assertEqual(
            row["requested_items"],
            "5 × Produit Public Alpha ; 1 × Service Public Alpha",
        )
        expected = [
            {
                "product_id": self.prod_a_public1,
                "name": "Produit Public Alpha",
                "quantity": 5,
            },
            {
                "product_id": self.prod_a_public2,
                "name": "Service Public Alpha",
                "quantity": 1,
            },
        ]
        self.assertEqual(json.loads(row["requested_items_json"]), expected)
        self.assertEqual(acquisition.get_request_items_list(row), expected)
        self.assertEqual(self.mail_mock.call_count, 1)
        mail_body = self.mail_mock.call_args.args[2]
        self.assertIn("5 × Produit Public Alpha", mail_body)
        self.assertIn("1 × Service Public Alpha", mail_body)

    def test_public_request_invalid_quantities_rejected_without_insert_or_email(self):
        self._configure_profile(
            self.company_a,
            "alpha-quantites-invalides",
            selected_products=(self.prod_a_public1,),
        )
        anon = self.app.test_client()
        self.token(anon)
        path = "/entreprise/alpha-quantites-invalides/demande"
        for index, bad_quantity in enumerate(("0", "-3", "2.5", "abc", "10001")):
            payload = self._public_payload()
            payload[f"qty_{self.prod_a_public1}"] = bad_quantity
            resp = self.post(
                anon,
                path,
                payload,
                environ_base={"REMOTE_ADDR": f"10.3.1.{index + 1}"},
            )
            self.assertEqual(resp.status_code, 200, bad_quantity)
            self.assertIn(
                "Merci d'indiquer une quantité entière valide pour chaque produit choisi.",
                body(resp),
                bad_quantity,
            )
            self.assertEqual(
                self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"],
                0,
                bad_quantity,
            )
        self.mail_mock.assert_not_called()

    def test_prepare_quote_quantities_catalog_prices_deleted_product_and_double_post(self):
        self._configure_profile(
            self.company_a,
            "alpha-devis-lignes",
            selected_products=(self.prod_a_public1, self.prod_a_public2),
        )
        anon = self.app.test_client()
        self.token(anon)

        def submit_request(ip, product_ids, quantities):
            payload = self._public_payload(product_ids=product_ids)
            for product_id, quantity in quantities.items():
                payload[f"qty_{product_id}"] = str(quantity)
            return self.post(
                anon,
                "/entreprise/alpha-devis-lignes/demande",
                payload,
                environ_base={"REMOTE_ADDR": ip},
            )

        resp = submit_request(
            "10.3.2.1",
            [str(self.prod_a_public1), str(self.prod_a_public2)],
            {self.prod_a_public1: 5, self.prod_a_public2: 2},
        )
        self.assertEqual(resp.status_code, 302)
        req_id = self.query_one(
            "SELECT id FROM quote_requests ORDER BY id DESC LIMIT 1"
        )["id"]

        cur = self._conn.execute(
            "INSERT INTO clients (company_id, name, company, email, phone, city) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                self.company_a,
                "Client Existant",
                "Existant SARL",
                "existant@example.test",
                "+221 77 222 22 22",
                "Dakar",
            ),
        )
        client_a = cur.lastrowid
        self._conn.commit()
        # Prix actuel du catalogue différent de tout instantané antérieur.
        self.execute(
            "UPDATE products SET price = 2000 WHERE id = ?", (self.prod_a_public1,)
        )
        stock_before = {
            row["id"]: row["stock"]
            for row in self.query_all("SELECT id, stock FROM products")
        }
        admin = self.admin_a
        resp = admin.get(f"/demandes-devis/{req_id}/preparer")
        self.assertEqual(resp.status_code, 200)
        form_html = body(resp)
        for expected in (
            'value="Produit Public Alpha"',
            'value="Service Public Alpha"',
            'value="5"',
            'value="2"',
            f'value="{amount_input_value(2000, "XOF")}"',
            f'value="{amount_input_value(5000, "XOF")}"',
        ):
            self.assertIn(expected, form_html)

        invalid_payload = {
            "client_id": str(client_a),
            "product_id": [str(self.prod_a_public1), str(self.prod_a_public2)],
            "description": ["Produit Public Alpha", "Service Public Alpha"],
            "quantity": ["0", "2.5"],
            "unit_price": ["abc", "-10"],
            "tax_rate": "18",
            "notes": "",
        }
        resp = self.post(
            admin, f"/demandes-devis/{req_id}/preparer", invalid_payload
        )
        self.assertEqual(resp.status_code, 200)
        errors_text = body(resp)
        self.assertIn("Quantité invalide", errors_text)
        self.assertIn("Prix unitaire invalide", errors_text)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quotes")["n"], 0
        )
        request_row = self.query_one(
            "SELECT status, quote_id FROM quote_requests WHERE id = ?", (req_id,)
        )
        self.assertEqual(request_row["status"], "new")
        self.assertIsNone(request_row["quote_id"])

        valid_payload = {
            "client_id": str(client_a),
            "product_id": [str(self.prod_a_public1), str(self.prod_a_public2)],
            "description": ["Produit Public Alpha", "Service Public Alpha"],
            "quantity": ["5", "2"],
            "unit_price": [
                amount_input_value(2000, "XOF"),
                amount_input_value(5000, "XOF"),
            ],
            "tax_rate": "18",
            "notes": "Notes multi-lignes",
            "total": "1",
            "line_total": "1",
        }
        resp = self.post(admin, f"/demandes-devis/{req_id}/preparer", valid_payload)
        self.assertEqual(resp.status_code, 302)
        quote_location = resp.headers.get("Location", "")
        self.assertTrue(quote_location.startswith("/devis/"))
        quotes = self.query_all("SELECT * FROM quotes ORDER BY id")
        self.assertEqual(len(quotes), 1)
        quote = quotes[0]
        self.assertEqual(quote["status"], "draft")
        self.assertEqual(quote["client_id"], client_a)
        self.assertEqual(quote["subtotal"], 20000)
        self.assertEqual(quote["tax_rate"], 18.0)
        self.assertEqual(quote["tax_amount"], 3600)
        self.assertEqual(quote["total"], 23600)
        self.assertEqual(quote["notes"], "Notes multi-lignes")
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM clients")["n"], 1
        )
        items = self.query_all(
            "SELECT * FROM quote_items WHERE quote_id = ? ORDER BY position",
            (quote["id"],),
        )
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["product_id"], self.prod_a_public1)
        self.assertEqual(items[0]["quantity"], 5)
        self.assertEqual(items[0]["unit_price"], 2000)
        self.assertEqual(items[0]["line_total"], 10000)
        self.assertEqual(items[1]["product_id"], self.prod_a_public2)
        self.assertEqual(items[1]["quantity"], 2)
        self.assertEqual(items[1]["unit_price"], 5000)
        self.assertEqual(items[1]["line_total"], 10000)
        request_row = self.query_one(
            "SELECT status, quote_id, client_id FROM quote_requests WHERE id = ?",
            (req_id,),
        )
        self.assertEqual(request_row["status"], "quote_preparing")
        self.assertEqual(request_row["quote_id"], quote["id"])
        self.assertEqual(request_row["client_id"], client_a)
        stock_after = {
            row["id"]: row["stock"]
            for row in self.query_all("SELECT id, stock FROM products")
        }
        self.assertEqual(stock_after, stock_before)
        for table in ("invoices", "payments", "stock_movements"):
            self.assertEqual(
                self.query_one(f"SELECT COUNT(*) AS n FROM {table}")["n"], 0, table
            )

        resp = self.post(
            admin, f"/demandes-devis/{req_id}/preparer", valid_payload,
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("déjà été préparé", body(resp))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quotes")["n"], 1
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_items")["n"], 2
        )

        # Produit supprimé du catalogue : ligne libre conservée, aucune erreur 500.
        resp = submit_request(
            "10.3.2.2",
            [str(self.prod_a_public2)],
            {self.prod_a_public2: 3},
        )
        self.assertEqual(resp.status_code, 302)
        deleted_req_id = self.query_one(
            "SELECT id FROM quote_requests ORDER BY id DESC LIMIT 1"
        )["id"]
        self.execute("DELETE FROM products WHERE id = ?", (self.prod_a_public2,))
        resp = admin.get(f"/demandes-devis/{deleted_req_id}/preparer")
        self.assertEqual(resp.status_code, 200)
        deleted_form = body(resp)
        self.assertIn('value="Service Public Alpha"', deleted_form)
        self.assertIn('value="3"', deleted_form)
        resp = self.post(
            admin,
            f"/demandes-devis/{deleted_req_id}/preparer",
            {
                "client_id": str(client_a),
                "description": ["Service Public Alpha"],
                "quantity": ["3"],
                "unit_price": ["5000"],
                "tax_rate": "18",
                "notes": "",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers.get("Location", "").startswith("/devis/"))
        deleted_quote = self.query_one(
            "SELECT * FROM quotes WHERE id = ?",
            (deleted_req_id and self.query_one(
                "SELECT quote_id FROM quote_requests WHERE id = ?", (deleted_req_id,)
            )["quote_id"],),
        )
        deleted_item = self.query_one(
            "SELECT * FROM quote_items WHERE quote_id = ? AND position = 0",
            (deleted_quote["id"],),
        )
        self.assertIsNone(deleted_item["product_id"])
        self.assertEqual(deleted_item["description"], "Service Public Alpha")
        self.assertEqual(deleted_item["quantity"], 3)
        self.assertEqual(deleted_item["unit_price"], 5000)

    def test_probable_duplicates_private_only_and_company_scoped(self):
        req1 = self._insert_request(
            self.company_a,
            name="Contact Un",
            email="Contact@Example.TEST ",
            phone="+221 77 123 45 67",
            status="new",
        )
        req2 = self._insert_request(
            self.company_a,
            name="Contact Deux",
            email=" contact@example.test",
            phone="+221 78 999 99 99",
            status="contacted",
        )
        req3 = self._insert_request(
            self.company_a,
            name="Contact Trois",
            email="autre@example.test",
            phone="221-77-123-45-67",
            status="won",
        )
        req_b = self._insert_request(
            self.company_b,
            name="Contact Beta",
            email="contact@example.test",
            phone="+221 77 123 45 67",
            status="new",
        )
        before = {
            row["id"]: (row["status"], row["quote_id"], row["internal_note"])
            for row in self.query_all("SELECT * FROM quote_requests ORDER BY id")
        }

        admin = self.admin_a
        resp = admin.get("/demandes-devis")
        self.assertEqual(resp.status_code, 200)
        inbox = body(resp)
        self.assertIn("Doublon possible", inbox)
        self.assertEqual(inbox.count("Doublon possible"), 3)
        self.assertNotIn(f"/demandes-devis/{req_b}", inbox)

        resp = admin.get(f"/demandes-devis/{req1}")
        self.assertEqual(resp.status_code, 200)
        detail = body(resp)
        self.assertIn("Doublon probable", detail)
        self.assertIn("même e-mail ou même téléphone", detail)
        self.assertIn("2 autres demandes", detail)
        self.assertIn(f'href="/demandes-devis/{req2}"', detail)
        self.assertIn(f'href="/demandes-devis/{req3}"', detail)
        self.assertNotIn(f"/demandes-devis/{req_b}", detail)

        admin_b = self.admin_b
        resp = admin_b.get("/demandes-devis")
        self.assertEqual(resp.status_code, 200)
        b_inbox = body(resp)
        self.assertIn("Contact Beta", b_inbox)
        self.assertNotIn("Doublon possible", b_inbox)
        resp = admin_b.get(f"/demandes-devis/{req_b}")
        self.assertEqual(resp.status_code, 200)
        b_detail = body(resp)
        self.assertNotIn("Doublon probable", b_detail)
        self.assertNotIn("Doublon", b_detail)
        self.assertNotIn(f"/demandes-devis/{req1}", b_detail)

        after = {
            row["id"]: (row["status"], row["quote_id"], row["internal_note"])
            for row in self.query_all("SELECT * FROM quote_requests ORDER BY id")
        }
        self.assertEqual(after, before)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 4
        )

        self._configure_profile(
            self.company_a,
            "alpha-contacts",
            selected_products=(self.prod_a_public1,),
        )
        anon = self.app.test_client()
        resp = anon.get("/entreprise/alpha-contacts")
        self.assertEqual(resp.status_code, 200)
        public_html = body(resp)
        self.assertNotIn("doublon", public_html.lower())
        self.assertNotIn("Contact Un", public_html)
        self.assertNotIn("Contact Beta", public_html)

    def test_migration_and_backups_for_old_and_new_requested_items(self):
        # Ancien schéma reconstruit de façon déterministe sans les colonnes
        # ajoutées aux lots 2 et 3 (origin/master peut déjà les contenir).
        current_schema = (ROOT / "faktupro/schema.sql").read_text(encoding="utf-8")
        old_schema = "\n".join(
            line
            for line in current_schema.splitlines()
            if "requested_items_json" not in line and "public_extra_items" not in line
        )
        self.assertNotIn("requested_items_json", old_schema)
        self.assertNotIn("public_extra_items", old_schema)
        old_path = os.path.join(self._tmp.name, "old_requests.sqlite")
        old_items = json.dumps(
            [{"product_id": 1, "name": "Ancien Produit", "unit": "pièce", "price": 500}],
            ensure_ascii=False,
        )
        conn = sqlite3.connect(old_path)
        try:
            conn.executescript("BEGIN;\n" + old_schema + "\nCOMMIT;")
            conn.execute(
                "INSERT INTO companies (name, slug, base_currency) "
                "VALUES ('Ancienne SARL', 'ancienne-sarl', 'XOF')"
            )
            conn.execute(
                "INSERT INTO quote_requests "
                "(company_id, name, email, phone, message, requested_items) "
                "VALUES (1, 'Ancien Prospect', 'ancien@example.test', "
                "'+221 77 000 00 00', 'Ancien message', ?)",
                (old_items,),
            )
            conn.commit()
        finally:
            conn.close()

        old_backup_dir = os.path.join(self._tmp.name, "backups_old")
        with self.app.app_context():
            old_backup = backups.create_backup(
                database_path=old_path, backup_dir=old_backup_dir, key="cle-test"
            )

        conn = sqlite3.connect(old_path)
        conn.row_factory = sqlite3.Row
        try:
            before_cols = [
                row["name"] for row in conn.execute("PRAGMA table_info(quote_requests)")
            ]
            self.assertNotIn("requested_items_json", before_cols)
            db_module._ensure_columns(conn)
            conn.commit()
            after_cols = {
                row["name"]: row
                for row in conn.execute("PRAGMA table_info(quote_requests)")
            }
            self.assertIn("requested_items_json", after_cols)
            self.assertEqual(int(after_cols["requested_items_json"]["notnull"]), 0)
            self.assertIsNone(after_cols["requested_items_json"]["dflt_value"])
            row = conn.execute(
                "SELECT * FROM quote_requests WHERE name = 'Ancien Prospect'"
            ).fetchone()
            self.assertEqual(row["requested_items"], old_items)
            self.assertIsNone(row["requested_items_json"])
            self.assertEqual(acquisition.get_request_items_list(row), [])
        finally:
            conn.close()

        restored_old = os.path.join(self._tmp.name, "restored_old.sqlite")
        with self.app.app_context():
            backups.restore_backup(
                old_backup["path"],
                target_path=restored_old,
                key="cle-test",
                safety_copy=False,
            )
        conn = sqlite3.connect(restored_old)
        conn.row_factory = sqlite3.Row
        try:
            restored_cols = [
                row["name"] for row in conn.execute("PRAGMA table_info(quote_requests)")
            ]
            self.assertNotIn("requested_items_json", restored_cols)
            db_module._ensure_columns(conn)
            conn.commit()
            row = conn.execute(
                "SELECT * FROM quote_requests WHERE name = 'Ancien Prospect'"
            ).fetchone()
            self.assertEqual(row["requested_items"], old_items)
            self.assertIsNone(row["requested_items_json"])
        finally:
            conn.close()

        new_items = [
            {"product_id": 1, "name": "Produit Quantité", "quantity": 7}
        ]
        req_id = self._insert_request(
            self.company_a,
            name="Prospect Quantités",
            requested_items="7 × Produit Quantité",
            requested_items_json=json.dumps(new_items, ensure_ascii=False),
        )
        new_backup_dir = os.path.join(self._tmp.name, "backups_new")
        with self.app.app_context():
            new_backup = backups.create_backup(
                database_path=self.db_path, backup_dir=new_backup_dir, key="cle-test"
            )
        restored_new = os.path.join(self._tmp.name, "restored_new.sqlite")
        with self.app.app_context():
            backups.restore_backup(
                new_backup["path"],
                target_path=restored_new,
                key="cle-test",
                safety_copy=False,
            )
        conn = sqlite3.connect(restored_new)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM quote_requests WHERE id = ?", (req_id,)
            ).fetchone()
            self.assertEqual(row["requested_items"], "7 × Produit Quantité")
            self.assertEqual(json.loads(row["requested_items_json"]), new_items)
            self.assertEqual(acquisition.get_request_items_list(row), new_items)
        finally:
            conn.close()

        class FakeCursor:
            def __init__(self, statements):
                self.statements = statements

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                self.statements.append(("execute", sql, params))

            def executemany(self, sql, rows):
                self.statements.append(("executemany", sql, list(rows)))

        class FakeConn:
            def __init__(self, statements):
                self.statements = statements

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def cursor(self):
                return FakeCursor(self.statements)

            def commit(self):
                pass

        def quote_request_inserts(payload_obj):
            statements = []
            fake_psycopg = mock.Mock()
            fake_psycopg.connect.return_value = FakeConn(statements)
            with mock.patch.dict(sys.modules, {"psycopg": fake_psycopg}):
                backups._pg_restore_payload("postgresql://test/neon", payload_obj)
            return [
                (sql, rows)
                for kind, sql, rows in statements
                if kind == "executemany" and sql.startswith('INSERT INTO "quote_requests"')
            ]

        base_tables = {
            "users": {"columns": ["id", "name"], "rows": [[1, "Admin"]]},
            "companies": {"columns": ["id", "name"], "rows": [[1, "Entreprise"]]},
            "invoices": {"columns": ["id"], "rows": []},
            "schema_migrations": {"columns": ["version"], "rows": [[2]]},
        }
        old_columns = [
            "id", "company_id", "name", "email", "phone", "message",
            "requested_items", "source", "status", "created_at", "updated_at",
        ]
        old_row = [
            1, 1, "Ancien", "ancien@example.test", "+221770000000", "Bonjour",
            old_items, "web", "new", "2026-12-27 10:00:00", "2026-12-27 10:00:00",
        ]
        new_columns = old_columns[:7] + ["requested_items_json"] + old_columns[7:]
        new_row = old_row[:7] + [
            json.dumps(new_items, ensure_ascii=False)
        ] + old_row[7:]
        old_payload = {
            "format": "faktupro-pg-v1",
            "created_at": "2026-12-01T10:00:00+00:00",
            "tables": {
                **base_tables,
                "quote_requests": {"columns": old_columns, "rows": [old_row]},
            },
        }
        new_payload = {
            "format": "faktupro-pg-v1",
            "created_at": "2026-12-27T10:00:00+00:00",
            "tables": {
                **base_tables,
                "quote_requests": {"columns": new_columns, "rows": [new_row]},
            },
        }
        old_inserts = quote_request_inserts(old_payload)
        self.assertEqual(len(old_inserts), 1)
        self.assertNotIn('"requested_items_json"', old_inserts[0][0])
        self.assertEqual([list(row) for row in old_inserts[0][1]], [old_row])
        new_inserts = quote_request_inserts(new_payload)
        self.assertEqual(len(new_inserts), 1)
        self.assertIn('"requested_items_json"', new_inserts[0][0])
        self.assertEqual([list(row) for row in new_inserts[0][1]], [new_row])
        restored_row = dict(zip(new_columns, new_inserts[0][1][0]))
        self.assertEqual(
            json.loads(restored_row["requested_items_json"])[0]["quantity"], 7
        )

    # ------------------------------------------------------------------
    # 12. Sécurité des gabarits, CSP, navigation, CSS et encodage
    # ------------------------------------------------------------------
    def test_templates_csp_navigation_css_and_encoding(self):
        templates_dir = ROOT / "faktupro/templates"
        new_templates = [
            templates_dir / "public_site/base.html",
            templates_dir / "public_site/annuaire.html",
            templates_dir / "public_site/company.html",
            templates_dir / "public_site/merci.html",
            templates_dir / "acquisition/ma_page_publique.html",
            templates_dir / "acquisition/demandes.html",
            templates_dir / "acquisition/demande.html",
            templates_dir / "acquisition/preparer_devis.html",
        ]
        for path in new_templates:
            self.assertTrue(path.exists(), path)
        for path in new_templates:
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), path)
            self.assertNotIn(b"\x00", raw, path)
            self.assertNotIn(b"\r", raw, path)
            raw.decode("utf-8")
            text = raw.decode("utf-8")
            lower = text.lower()
            self.assertNotIn("<script", lower, path)
            self.assertNotRegex(text, r"<[^>]*\son[a-z]+\s*=", path)
            self.assertNotRegex(text, r"<[^>]*\sstyle\s*=", path)
            self.assertNotIn("javascript:", lower, path)
            self.assertNotIn("request.host_url", text, path)
            self.assertNotIn("_external", text, path)
            self.assertNotIn("reglano.com", lower, path)
            self.assertGreaterEqual(
                text.count('name="csrf_token"'),
                text.count('method="post"'),
                f"Jeton CSRF manquant dans {path.name}",
            )

        for path in (
            templates_dir / "base.html",
            templates_dir / "dashboard.html",
        ):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"<script(?![^>]*\bsrc=)", path)
            self.assertNotRegex(text, r"<[^>]*\son[a-z]+\s*=", path)
            self.assertNotRegex(text, r"<[^>]*\sstyle\s*=", path)
            self.assertNotIn("javascript:", text.lower(), path)

        company_tpl = (templates_dir / "public_site/company.html").read_text(encoding="utf-8")
        self.assertIn("url_for('acquisition.public_request', slug=profile.slug)", company_tpl)
        self.assertIn("url_for('main.legal_privacy')", company_tpl)
        self.assertIn("Les informations saisies dans ce formulaire sont reçues uniquement par", company_tpl)
        self.assertIn("Consulter la politique de confidentialité", company_tpl)
        self.assertNotIn("Aucun e-mail automatique", company_tpl)
        self.assertIn('name="website"', company_tpl)
        ma_page = (templates_dir / "acquisition/ma_page_publique.html").read_text(encoding="utf-8")
        self.assertIn('name="profile_flags_present"', ma_page)
        self.assertIn("url_for('acquisition.qr_svg')", ma_page)
        for name in ("demandes.html", "demande.html", "preparer_devis.html"):
            text = (templates_dir / "acquisition" / name).read_text(encoding="utf-8")
            self.assertIn("status_labels.get", text, name)
            self.assertIn("source_labels.get", text, name)

        base_tpl = (templates_dir / "base.html").read_text(encoding="utf-8")
        self.assertIn("url_for('acquisition.requests_list')", base_tpl)
        self.assertIn("new_requests_count", base_tpl)
        self.assertIn("url_for('acquisition.ma_page_publique')", base_tpl)
        dash_tpl = (templates_dir / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("acquisition.requests_list", dash_tpl)
        self.assertIn("new_requests_count", dash_tpl)

        css = (ROOT / "faktupro/static/css/app.css").read_text(encoding="utf-8")
        for selector in (
            ".site-public-shell",
            ".site-search-form",
            ".site-directory-grid",
            ".site-company-hero",
            ".site-products-grid",
            ".site-request-card",
            ".site-thanks-card",
            ".hp-field",
            ".acquisition-product-row",
            ".acquisition-facts",
            ".badge-request-new",
            ".badge-request-contacted",
            ".badge-request-quote_preparing",
            ".badge-request-quote_sent",
            ".badge-request-won",
            ".badge-request-lost",
            ".badge-request-spam",
            ".badge-request-archived",
        ):
            self.assertIn(selector, css)

        module_text = (ROOT / "faktupro/acquisition.py").read_text(encoding="utf-8")
        self.assertNotIn("request.host_url", module_text)
        self.assertNotIn("_external", module_text)
        self.assertNotIn("reglano.com", module_text.lower())
        self.assertIn("from .emails import app_base_url, send_email", module_text)
        self.assertIn("send_email(recipient, subject, body)", module_text)
        self.assertIn("app_base_url()", module_text)
        self.assertIn("segno.make", module_text)

        self._configure_profile(
            self.company_a,
            "verif-csp",
            selected_products=(self.prod_a_public1,),
        )
        resp = self.app.test_client().get("/entreprise/verif-csp")
        self.assertEqual(resp.status_code, 200)
        csp = resp.headers.get("Content-Security-Policy", "")
        self.assertTrue(csp)
        self.assertNotIn("unsafe-inline", csp)
        page = resp.get_data(as_text=True)
        self.assertNotIn("<script", page.lower())
        self.assertNotRegex(page, r"<[^>]*\son[a-z]+\s*=")
        self.assertNotRegex(page, r"<[^>]*\sstyle\s*=")
        self.assertNotIn("javascript:", page.lower())

        # Encodage des fichiers modifiés/créés par le lot (BOM, NUL, CRLF).
        project_files = [
            ROOT / "faktupro/acquisition.py",
            ROOT / "faktupro/__init__.py",
            ROOT / "faktupro/backups.py",
            ROOT / "faktupro/db.py",
            ROOT / "faktupro/quotes.py",
            ROOT / "faktupro/schema.sql",
            ROOT / "faktupro/schema_postgres.sql",
            ROOT / "faktupro/static/css/app.css",
            ROOT / "faktupro/templates/base.html",
            ROOT / "faktupro/templates/dashboard.html",
            ROOT / "tools/migrate_sqlite_to_postgres.py",
            ROOT / "tests/test_acquisition.py",
            *new_templates,
        ]
        for path in project_files:
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), path)
            self.assertNotIn(b"\x00", raw, path)
            self.assertNotIn(b"\r", raw, path)
            raw.decode("utf-8")

    # ------------------------------------------------------------------
    # 13. Vitrine riche : texte libre hors catalogue, produits et isolation
    # ------------------------------------------------------------------
    def test_public_showcase_rich_profile_catalog_extra_items_and_isolation(self):
        admin = self.admin_a
        extra_items = (
            "Bobines de câble blindé pour chantier\n"
            "Formation sur mesure pour entreprises\n"
            "Maintenance de serveurs à domicile"
        )
        payload = {
            "profile_flags_present": "1",
            "slug": "alpha-vitrine",
            "is_published": "1",
            "sector": "services",
            "headline": "Solutions techniques pour les entreprises",
            "description": "Présentation complète de l'entreprise Alpha.\nDeuxième ligne.",
            "city": "Dakar",
            "address": "12 avenue Bourguiba, Dakar",
            "phone": "+221 77 123 45 67",
            "whatsapp": "+221 77 123 45 67",
            "email": "contact@alpha-vitrine.test",
            "website": "https://exemple-partenaire.sn",
            "accept_requests": "1",
            "public_product_ids": [str(self.prod_a_public1)],
            "public_extra_items": (
                "  Bobines de câble blindé pour chantier  \n"
                "\n"
                "Formation sur mesure pour entreprises\n"
                "Maintenance de serveurs à domicile\n"
            ),
        }
        # Validation serveur : plus de 40 lignes non vides ou plus de 2 500 caractères.
        too_many_lines = "\n".join(f"Offre {index}" for index in range(41))
        resp = self.post(
            admin, "/ma-page-publique",
            dict(payload, public_extra_items=too_many_lines),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("40 lignes non vides", body(resp))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM public_profiles")["n"], 0
        )
        resp = self.post(
            admin, "/ma-page-publique",
            dict(payload, public_extra_items="A" * 2501),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("2 500 caractères", body(resp))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM public_profiles")["n"], 0
        )

        products_before = {
            row["id"]: row["stock"]
            for row in self.query_all("SELECT id, stock FROM products")
        }
        invoices_before = self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"]
        payments_before = self.query_one("SELECT COUNT(*) AS n FROM payments")["n"]

        resp = self.post(admin, "/ma-page-publique", payload)
        self.assertEqual(resp.status_code, 302)
        profile = self.query_one(
            "SELECT * FROM public_profiles WHERE company_id = ?", (self.company_a,)
        )
        self.assertIsNotNone(profile)
        self.assertEqual(profile["slug"], "alpha-vitrine")
        self.assertEqual(profile["public_extra_items"], extra_items)
        self.assertEqual(int(profile["is_published"]), 1)
        self.assertEqual(int(profile["show_prices"]), 0)
        self.assertEqual(int(profile["accept_requests"]), 1)
        self.assertEqual(profile["website"], "https://exemple-partenaire.sn")

        # Refus de mise à jour invalide : la valeur existante reste intacte.
        resp = self.post(
            admin, "/ma-page-publique",
            dict(payload, public_extra_items=too_many_lines),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("40 lignes non vides", body(resp))
        self.assertEqual(
            self.query_one(
                "SELECT public_extra_items FROM public_profiles WHERE company_id = ?",
                (self.company_a,),
            )["public_extra_items"],
            extra_items,
        )
        resp = self.post(
            admin, "/ma-page-publique",
            dict(payload, public_extra_items="B" * 2501),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("2 500 caractères", body(resp))
        self.assertEqual(
            self.query_one(
                "SELECT public_extra_items FROM public_profiles WHERE company_id = ?",
                (self.company_a,),
            )["public_extra_items"],
            extra_items,
        )

        admin_page = body(admin.get("/ma-page-publique"))
        self.assertIn('name="public_extra_items"', admin_page)
        self.assertIn('rows="7"', admin_page)
        self.assertIn('maxlength="2500"', admin_page)
        self.assertIn(
            "Ce que vous vendez : texte libre (sans lien avec votre stock)",
            admin_page,
        )
        self.assertIn("Bobines de câble blindé pour chantier", admin_page)
        self.assertIn("Maintenance de serveurs à domicile", admin_page)

        anon = self.app.test_client()
        resp = anon.get("/entreprise/alpha-vitrine")
        self.assertEqual(resp.status_code, 200)
        page = body(resp)
        self.assertIn("<title>Entreprise Alpha — Demander un devis</title>", page)
        self.assertIn(
            '<meta name="description" content="Solutions techniques pour les entreprises">',
            page,
        )
        self.assertIn('class="pv-hero"', page)
        self.assertIn('class="pv-card pv-section"', page)
        self.assertIn('class="pv-grid pv-grid-2 pv-extra-grid"', page)
        self.assertIn('class="pv-grid pv-grid-2 pv-catalog-grid"', page)
        self.assertIn('class="pv-brand-badge" aria-hidden="true">EA</span>', page)
        for expected in (
            "Entreprise Alpha",
            "Solutions techniques pour les entreprises",
            "Présentation complète de l'entreprise Alpha.",
            "Dakar",
            "12 avenue Bourguiba, Dakar",
            "+221 77 123 45 67",
            "tel:+221771234567",
            "https://wa.me/221771234567",
            "contact@alpha-vitrine.test",
            "mailto:contact@alpha-vitrine.test",
            'href="https://exemple-partenaire.sn"',
            "Visiter notre site web",
            "Bobines de câble blindé pour chantier",
            "Formation sur mesure pour entreprises",
            "Maintenance de serveurs à domicile",
            "Produit Public Alpha",
            ">Produit<",
            "Prix sur demande",
            "Prix indicatif hors options. Contactez-nous pour les détails et les disponibilités.",
        ):
            self.assertIn(expected, page)
        self.assertNotIn(format_money(1500, "XOF"), page)
        self.assertNotIn(format_money(500, "XOF"), page)
        self.assertNotIn("Prix d'achat", page)
        self.assertNotIn("Coût", page)
        self.assertNotIn("stock", page.lower())
        for hidden in (
            "Service Public Alpha",
            "Produit Prive Alpha",
            "Produit Inactif Alpha",
            "Produit Public Beta",
        ):
            self.assertNotIn(hidden, page)

        products_after = {
            row["id"]: row["stock"]
            for row in self.query_all("SELECT id, stock FROM products")
        }
        self.assertEqual(products_after, products_before)
        self.assertEqual(
            len(products_after), len(products_before)
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], invoices_before
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], payments_before
        )

        # Isolation : l'admin B ne lit ni ne modifie le texte libre de A.
        resp = self.admin_b.get("/ma-page-publique")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Bobines de câble blindé", body(resp))
        beta_payload = {
            "profile_flags_present": "1",
            "slug": "beta-vitrine",
            "is_published": "1",
            "sector": "commerce",
            "headline": "Distribution Beta",
            "description": "Présentation Beta.",
            "city": "Thiès",
            "address": "Route de Thiès",
            "phone": "+221 76 000 00 00",
            "whatsapp": "",
            "email": "contact@beta-vitrine.test",
            "website": "",
            "show_prices": "1",
            "accept_requests": "1",
            "public_product_ids": [str(self.prod_b_public)],
            "public_extra_items": "Offre Beta hors catalogue\nDistribution matériel Beta",
        }
        resp = self.post(self.admin_b, "/ma-page-publique", beta_payload)
        self.assertEqual(resp.status_code, 302)
        profile_a = self.query_one(
            "SELECT * FROM public_profiles WHERE company_id = ?", (self.company_a,)
        )
        self.assertEqual(profile_a["public_extra_items"], extra_items)
        profile_b = self.query_one(
            "SELECT * FROM public_profiles WHERE company_id = ?", (self.company_b,)
        )
        self.assertEqual(
            profile_b["public_extra_items"],
            "Offre Beta hors catalogue\nDistribution matériel Beta",
        )
        beta_admin = body(self.admin_b.get("/ma-page-publique"))
        self.assertIn("Offre Beta hors catalogue", beta_admin)
        self.assertNotIn("Bobines de câble blindé", beta_admin)
        alpha_admin = body(self.admin_a.get("/ma-page-publique"))
        self.assertIn("Bobines de câble blindé", alpha_admin)
        self.assertNotIn("Offre Beta hors catalogue", alpha_admin)

        page_alpha = body(anon.get("/entreprise/alpha-vitrine"))
        self.assertIn("Bobines de câble blindé pour chantier", page_alpha)
        self.assertNotIn("Offre Beta hors catalogue", page_alpha)
        self.assertEqual(
            {
                row["id"]: row["stock"]
                for row in self.query_all("SELECT id, stock FROM products")
            },
            products_before,
        )

    # ------------------------------------------------------------------
    # 14. Demandes désactivées : pas de formulaire, POST refusé, réactivation
    # ------------------------------------------------------------------
    def test_public_requests_disabled_hides_form_rejects_post_and_reactivation(self):
        slug = "alpha-devis-ferme"
        self._configure_profile(
            self.company_a,
            slug,
            selected_products=(self.prod_a_public1,),
            accept_requests=0,
        )
        anon = self.app.test_client()
        self.token(anon)
        resp = anon.get(f"/entreprise/{slug}")
        self.assertEqual(resp.status_code, 200)
        disabled_page = body(resp)
        self.assertIn("Demandes en ligne indisponibles", disabled_page)
        self.assertNotIn(f'action="/entreprise/{slug}/demande"', disabled_page)
        self.assertNotIn('name="message"', disabled_page)
        self.assertIn("Appeler l'entreprise", disabled_page)
        self.assertIn('href="tel:+221770000000"', disabled_page)
        self.assertIn("Contacter sur WhatsApp", disabled_page)
        self.assertIn("https://wa.me/221770000000", disabled_page)

        resp = self.post(
            anon,
            f"/entreprise/{slug}/demande",
            self._public_payload(name="Prospect Desactive"),
            environ_base={"REMOTE_ADDR": "10.4.0.1"},
        )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM quote_requests")["n"], 0
        )
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'demande_devis'"
            )["n"],
            0,
        )
        self.mail_mock.assert_not_called()

        resp = self.post(
            self.admin_a,
            "/ma-page-publique",
            {
                "profile_flags_present": "1",
                "slug": slug,
                "is_published": "1",
                "sector": "services",
                "headline": "Artisanat et services à Dakar",
                "description": "Présentation de l'entreprise.",
                "public_extra_items": "",
                "city": "Dakar",
                "address": "Rue 10, Dakar",
                "phone": "+221 77 000 00 00",
                "whatsapp": "+221 77 000 00 00",
                "email": "contact@entreprise.test",
                "website": "https://www.entreprise.test",
                "show_prices": "1",
                "accept_requests": "1",
                "public_product_ids": [str(self.prod_a_public1)],
            },
        )
        self.assertEqual(resp.status_code, 302)
        active_page = body(anon.get(f"/entreprise/{slug}"))
        self.assertIn(f'action="/entreprise/{slug}/demande"', active_page)
        self.assertIn("Demandez un devis personnalisé", active_page)
        self.assertIn("Votre message ou liste de produits recherchés", active_page)
        self.assertIn("Un besoin qui ne figure pas dans la liste ?", active_page)
        self.assertIn('maxlength="2500"', active_page)

        free_message = (
            "Bonjour, je souhaite un devis pour 20 cartouches non référencées "
            "réf. XC-PRO 88, livraison à Dakar."
        )
        resp = self.post(
            anon,
            f"/entreprise/{slug}/demande",
            self._public_payload(product_ids=[], message=free_message),
            environ_base={"REMOTE_ADDR": "10.4.0.2"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers.get("Location"), f"/entreprise/{slug}/merci")
        row = self.query_one("SELECT * FROM quote_requests ORDER BY id DESC LIMIT 1")
        self.assertIsNotNone(row)
        self.assertEqual(row["message"], free_message)
        self.assertEqual(row["requested_items"], "")
        self.assertEqual(row["requested_items_json"], "[]")
        self.assertEqual(self.mail_mock.call_count, 1)
        self.assertEqual(self.mail_mock.call_args.args[0], "contact@entreprise.test")

    # ------------------------------------------------------------------
    # 15. CSP, marque, confidentialité et accueil connecté
    # ------------------------------------------------------------------
    def test_public_pages_csp_branding_privacy_and_connected_home(self):
        slug = "alpha-securite"
        self._configure_profile(
            self.company_a,
            slug,
            selected_products=(self.prod_a_public1,),
            public_extra_items="Installation réseau\nDépannage informatique",
        )
        anon = self.app.test_client()
        for path in (f"/entreprise/{slug}", "/annuaire", f"/entreprise/{slug}/merci"):
            resp = anon.get(path)
            self.assertEqual(resp.status_code, 200, path)
            text = resp.get_data(as_text=True)
            lower = text.lower()
            self.assertNotIn("<script", lower, path)
            self.assertNotRegex(text, r"<[^>]*\son[a-z]+\s*=", path)
            self.assertNotRegex(text, r"<[^>]*\sstyle\s*=", path)
            self.assertNotIn("javascript:", lower, path)
            self.assertNotIn("faktupro", lower, path)
            self.assertIn("Propulsé par", text, path)
            self.assertIn("<strong>Reglano</strong>", text, path)
            self.assertIn('href="/annuaire"', text, path)
            self.assertIn('href="/confidentialite"', text, path)
            self.assertIn("Politique de confidentialité", text, path)

        company_page = body(anon.get(f"/entreprise/{slug}"))
        self.assertIn(f'action="/entreprise/{slug}/demande"', company_page)
        self.assertIn("Consulter la politique de confidentialité", company_page)
        self.assertIn("https://wa.me/", company_page)

        home = self.admin_a.get("/", follow_redirects=True)
        self.assertEqual(home.status_code, 200)
        dashboard_page = body(home)
        self.assertIn("css/app.css", dashboard_page)
        self.assertIn('href="/demandes-devis"', dashboard_page)


    # ------------------------------------------------------------------
    # 16. Vitrine riche : cartes d'offres libres WhatsApp et boutons
    # ------------------------------------------------------------------
    def test_public_showcase_whatsapp_offer_cards_and_contact_buttons(self):
        slug = "alpha-whatsapp"
        extra_lines = ("Installation réseau", "Dépannage informatique")
        self._configure_profile(
            self.company_a,
            slug,
            selected_products=(self.prod_a_public1,),
            public_extra_items="\n".join(extra_lines),
        )
        anon = self.app.test_client()
        resp = anon.get(f"/entreprise/{slug}")
        self.assertEqual(resp.status_code, 200)
        page = body(resp)

        self.assertIn("Offre de l'entreprise", page)
        wa_links = re.findall(r'href="(https://wa\.me/[^"]+)"', page)
        self.assertGreaterEqual(len(wa_links), 4)
        decoded_texts = []
        for link in wa_links:
            parsed = urlparse(link)
            self.assertEqual(parsed.scheme, "https")
            self.assertEqual(parsed.netloc, "wa.me")
            self.assertTrue(parsed.path.startswith("/221770000000"))
            texts = parse_qs(parsed.query).get("text", [])
            if texts:
                decoded_texts.append(texts[0])
        for line in extra_lines:
            self.assertTrue(
                any(line in text for text in decoded_texts),
                f"Texte WhatsApp manquant pour l'offre libre : {line}",
            )
        self.assertTrue(
            any(
                "Bonjour, je cherche un produit qui ne figure pas sur votre liste publique :"
                in text
                for text in decoded_texts
            )
        )

        for label in (
            "Demander sur WhatsApp",
            "Commande WhatsApp directe",
            "Décrire mon besoin sur mesure",
            "Discuter sur WhatsApp",
            "Appeler maintenant",
            "Envoyer un e-mail",
            "Visiter notre site internet",
        ):
            self.assertIn(label, page)
        self.assertIn('href="tel:+221770000000"', page)
        self.assertIn('href="mailto:contact@entreprise.test"', page)
        self.assertIn(
            '<a class="pv-btn pv-btn-outline pv-btn-block" '
            'href="https://www.entreprise.test" target="_blank" '
            'rel="noopener noreferrer">Visiter notre site internet</a>',
            page,
        )

    # ------------------------------------------------------------------
    # 17. Prix affichés, WhatsApp produit, coût/stock absents, demandes fermées
    # ------------------------------------------------------------------
    def test_public_showcase_show_prices_catalog_whatsapp_and_disabled_requests(self):
        slug = "alpha-prix"
        self._configure_profile(
            self.company_a,
            slug,
            selected_products=(self.prod_a_public1,),
            show_prices=1,
            accept_requests=1,
        )
        anon = self.app.test_client()
        page = body(anon.get(f"/entreprise/{slug}"))
        price_display = format_money(1500, "XOF")
        self.assertIn("Produit Public Alpha", page)
        self.assertIn(price_display, page)
        product_messages = []
        for link in re.findall(r'href="(https://wa\.me/[^"]+)"', page):
            parsed = urlparse(link)
            for text in parse_qs(parsed.query).get("text", []):
                if "Produit Public Alpha" in text:
                    product_messages.append(text)
        self.assertTrue(product_messages)
        for message in product_messages:
            self.assertIn("Produit Public Alpha", message)
            self.assertIn(price_display, message)
        self.assertNotIn("Coût", page)
        self.assertNotIn("Prix d'achat", page)
        self.assertNotIn("stock", page.lower())

        self.execute(
            "UPDATE public_profiles SET accept_requests = 0 WHERE company_id = ?",
            (self.company_a,),
        )
        disabled_page = body(anon.get(f"/entreprise/{slug}"))
        self.assertIn("Demandes en ligne indisponibles", disabled_page)
        self.assertNotIn(f'action="/entreprise/{slug}/demande"', disabled_page)
        self.assertNotIn('action="/entreprise/', disabled_page)
        self.assertNotIn('method="post"', disabled_page)
        self.assertNotIn("#demander-devis", disabled_page)
        self.assertNotIn('name="message"', disabled_page)
        self.assertIn('href="#contact"', disabled_page)
        self.assertIn("https://wa.me/221770000000", disabled_page)


if __name__ == "__main__":
    unittest.main()
