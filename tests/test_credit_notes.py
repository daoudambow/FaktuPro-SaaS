"""Tests du lot « Avoirs simples et correction traçable des factures émises »."""
from __future__ import annotations

import csv
import html
import io
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

# Neutralise toute lecture de .env ou connexion externe avant l'import de l'application.
os.environ["DATABASE_URL"] = ""
os.environ["FAKTUPRO_TEST_DATABASE_URL"] = ""
os.environ["SMTP_HOST"] = ""
os.environ["SMTP_PORT"] = "1"
try:
    import dotenv

    dotenv.load_dotenv = lambda *args, **kwargs: False
except Exception:  # pragma: no cover - dotenv absent
    pass

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
for _path in (str(ROOT), str(TESTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from invite_helper import add_member  # noqa: E402
from faktupro import (  # noqa: E402
    assistant,
    backups,
    create_app,
    credit_notes,
    db as db_module,
    reminders,
)
from faktupro.credit_approvals import client_exposure_base  # noqa: E402
from faktupro.currency import amount_to_words_currency, format_money  # noqa: E402
from faktupro.db import get_db, init_db  # noqa: E402
from faktupro.utils import PAYMENT_METHODS  # noqa: E402
from tools import migrate_sqlite_to_postgres as migrate_tool  # noqa: E402


def body(resp) -> str:
    return html.unescape(resp.get_data(as_text=True))


class CreditNotes(unittest.TestCase):
    add_member = add_member

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_credit_notes.sqlite")
        self.backup_dir = os.path.join(self._tmp.name, "backups")
        with mock.patch.dict(
            os.environ,
            {
                "DATABASE_URL": "",
                "FAKTUPRO_TEST_DATABASE_URL": "",
                "SMTP_HOST": "",
                "SMTP_PORT": "1",
            },
            clear=False,
        ):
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
        self.client = self.app.test_client()
        self.today = date.today()
        self.today_iso = self.today.isoformat()
        self.due_iso = (self.today + timedelta(days=10)).isoformat()
        self.year = str(self.today.year)

    def tearDown(self):
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def token(self, client=None) -> str:
        client = client or self.client
        with client.session_transaction() as sess:
            token = sess.get("_csrf")
            if not token:
                token = secrets.token_urlsafe(32)
                sess["_csrf"] = token
            return token

    def get(self, path, **kwargs):
        return self.client.get(path, **kwargs)

    def post(self, path, data=None, follow_redirects=True, client=None):
        client = client or self.client
        payload = dict(data or {})
        payload.setdefault("csrf_token", self.token(client))
        return client.post(path, data=payload, follow_redirects=follow_redirects)

    def db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def query_one(self, sql, params=()):
        conn = self.db()
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.close()

    def query_all(self, sql, params=()):
        conn = self.db()
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def execute(self, sql, params=()):
        conn = self.db()
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def setup_admin(self):
        self.client.get("/setup")
        resp = self.post(
            "/setup",
            {
                "name": "Awa Ndiaye",
                "email": "admin@faktupro.test",
                "company_name": "Mon Entreprise",
                "country": "Sénégal",
                "base_currency": "XOF",
                "password": "AdminPass123",
                "confirm_password": "AdminPass123",
            },
        )
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT id FROM companies WHERE name = 'Mon Entreprise'")
        self.assertIsNotNone(row)
        return row["id"]

    def login(self, email="admin@faktupro.test", password="AdminPass123"):
        self.client.get("/login")
        return self.post("/login", {"email": email, "password": password})

    def logout(self):
        return self.post("/logout")

    def admin_id(self):
        return self.query_one("SELECT id FROM users WHERE email = 'admin@faktupro.test'")["id"]

    def company_id(self):
        return self.query_one("SELECT id FROM companies WHERE name = 'Mon Entreprise'")["id"]

    def create_client(self, name="Client Test", email="", credit_limit=None):
        resp = self.post(
            "/clients/nouveau",
            {
                "name": name,
                "company": "",
                "email": email,
                "phone": "",
                "address": "",
                "city": "",
                "ninea": "",
                "notes": "",
            },
        )
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT id FROM clients WHERE name = ? ORDER BY id DESC", (name,))
        self.assertIsNotNone(row)
        if credit_limit is not None:
            resp = self.post(f"/clients/{row['id']}/credit", {"credit_limit": str(credit_limit)})
            self.assertEqual(resp.status_code, 200)
        return row["id"]

    def create_product(self, name="Produit Test", price="1000", stock="10"):
        resp = self.post(
            "/produits/nouveau",
            {
                "name": name,
                "sku": "",
                "category": "Divers",
                "unit": "pièce",
                "description": "Description de test",
                "price": price,
                "cost": "500",
                "stock": stock,
                "stock_alert": "1",
                "is_active": "1",
            },
        )
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT id FROM products WHERE name = ? ORDER BY id DESC", (name,))
        self.assertIsNotNone(row)
        return row["id"]

    def _line(self, product_id, quantity="1", unit_price="1000", description="Produit Test"):
        return {
            "product_id": product_id,
            "description": description,
            "quantity": quantity,
            "unit_price": unit_price,
        }

    def create_invoice(self, client_id, lines, *, tax_rate="0", discount="0", due_date=None):
        data = {
            "client_id": str(client_id),
            "issue_date": self.today_iso,
            "due_date": due_date or self.due_iso,
            "notes": "",
            "discount": discount,
            "tax_rate": tax_rate,
            "currency_code": "XOF",
            "product_id": [str(line.get("product_id") or "") for line in lines],
            "description": [line["description"] for line in lines],
            "quantity": [str(line["quantity"]) for line in lines],
            "unit_price": [str(line["unit_price"]) for line in lines],
        }
        resp = self.post("/factures/nouvelle", data)
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT id FROM invoices ORDER BY id DESC LIMIT 1")
        self.assertIsNotNone(row)
        return row["id"]

    def issue_invoice(self, client_id, lines, **kwargs):
        invoice_id = self.create_invoice(client_id, lines, **kwargs)
        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "sent",
        )
        return invoice_id

    def add_payment(self, invoice_id, amount, method=None, reference="TEST"):
        resp = self.post(
            f"/factures/{invoice_id}/paiements",
            {
                "amount": str(amount),
                "method": method or PAYMENT_METHODS[0],
                "reference": reference,
                "paid_at": self.today_iso,
                "idempotency_key": secrets.token_urlsafe(24),
            },
        )
        self.assertEqual(resp.status_code, 200)
        return resp

    def create_credit_note(self, invoice_id, amount, reason="Motif valide", follow_redirects=True):
        return self.post(
            "/avoirs/nouvelle",
            {
                "invoice_id": str(invoice_id),
                "amount": str(amount),
                "reason": reason,
            },
            follow_redirects=follow_redirects,
        )

    def notes_for(self, invoice_id):
        return self.query_all(
            "SELECT * FROM credit_notes WHERE invoice_id = ? ORDER BY id", (invoice_id,)
        )

    def switch_to_agent(self, email="agent@faktupro.test", name="Agent Test"):
        self.add_member(email, "AgentPass123", name)
        self.logout()
        resp = self.login(email, "AgentPass123")
        self.assertEqual(resp.status_code, 200)

    def switch_to_role(self, role, email=None, name=None):
        email = email or f"{role}@faktupro.test"
        self.add_member(email, "RolePass1234", name or f"{role.title()} Test", role=role)
        self.logout()
        resp = self.login(email, "RolePass1234")
        self.assertEqual(resp.status_code, 200)
        with self.client.session_transaction() as sess:
            self.assertEqual(sess.get("user_id"), self.query_one("SELECT id FROM users WHERE email = ?", (email,))["id"])

    # ------------------------------------------------------------------
    # 1. Schéma, migration idempotente, sauvegardes et templates sans script inline
    # ------------------------------------------------------------------
    def test_schema_migration_backup_lists_and_template_hygiene(self):
        path = os.path.join(self._tmp.name, "migration_credit_notes.sqlite")
        init_db(path)
        init_db(path)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(credit_notes)")]
            self.assertEqual(
                columns,
                [
                    "id", "company_id", "invoice_id", "number", "amount", "currency_code",
                    "exchange_rate", "reason", "status", "created_by", "created_at",
                    "cancelled_by", "cancelled_at", "updated_at",
                ],
            )
            fks = conn.execute("PRAGMA foreign_key_list(credit_notes)").fetchall()
            self.assertEqual({(fk["table"], fk["from"]) for fk in fks}, {("companies", "company_id")})
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'credit_notes'"
            ).fetchone()["sql"]
            self.assertIn("CHECK (amount > 0)", ddl)
            self.assertIn("CHECK (status IN ('valid', 'cancelled'))", ddl)
            self.assertIn("CHECK (exchange_rate > 0)", ddl)
            indexes = {
                row["name"]: row
                for row in conn.execute("PRAGMA index_list(credit_notes)").fetchall()
            }
            self.assertIn("uq_credit_notes_company_number", indexes)
            self.assertEqual(int(indexes["uq_credit_notes_company_number"]["unique"]), 1)
            self.assertIn("idx_credit_notes_company_invoice", indexes)
            self.assertIn("idx_credit_notes_company", indexes)
            self.assertEqual(
                [row["name"] for row in conn.execute(
                    "PRAGMA index_info(uq_credit_notes_company_number)"
                ).fetchall()],
                ["company_id", "number"],
            )
            conn.execute(
                "INSERT INTO companies (name, slug, base_currency) VALUES ('Ancienne SARL', 'ancienne', 'XOF')"
            )
            company_id = conn.execute(
                "SELECT id FROM companies WHERE slug = 'ancienne'"
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO credit_notes (company_id, invoice_id, number, amount, reason) "
                "VALUES (?, 1, 'AV-2026-0001', 1000, 'Test migration')",
                (company_id,),
            )
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO credit_notes (company_id, invoice_id, number, amount, reason) "
                    "VALUES (?, 2, 'AV-2026-0001', 1000, 'Doublon')",
                    (company_id,),
                )
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO credit_notes (company_id, invoice_id, number, amount, reason) "
                    "VALUES (?, 3, 'AV-2026-0002', 0, 'Montant nul')",
                    (company_id,),
                )
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO credit_notes (company_id, invoice_id, number, amount, reason, status) "
                    "VALUES (?, 4, 'AV-2026-0003', 100, 'Statut interdit', 'draft')",
                    (company_id,),
                )
            conn.rollback()
        finally:
            conn.close()

        # Ancienne base sans la table : _ensure_columns la recrée (idempotent).
        legacy_path = os.path.join(self._tmp.name, "legacy_credit_notes.sqlite")
        init_db(legacy_path)
        conn = sqlite3.connect(legacy_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("DROP TABLE credit_notes")
            conn.commit()
            db_module._ensure_columns(conn)
            db_module._ensure_columns(conn)
            conn.commit()
            self.assertIsNotNone(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'credit_notes'"
                ).fetchone()
            )
            self.assertIsNotNone(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' "
                    "AND name = 'uq_credit_notes_company_number'"
                ).fetchone()
            )
        finally:
            conn.close()
        init_db(legacy_path)
        init_db(legacy_path)
        conn = sqlite3.connect(legacy_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_notes").fetchone()[0], 0)
        finally:
            conn.close()

        # Listes PostgreSQL / sauvegardes / migration / schémas.
        self.assertIn("credit_notes", db_module.PG_TABLES_WITH_ID)
        self.assertEqual(backups.PG_TABLES.count("credit_notes"), 1)
        self.assertIn("credit_notes", backups.PG_TABLES_WITH_ID)
        self.assertNotIn("credit_notes", backups.PG_REQUIRED_TABLES)
        self.assertLess(
            backups.PG_TABLES.index("invoices"), backups.PG_TABLES.index("credit_notes")
        )
        self.assertIn("credit_notes", migrate_tool.TABLES)
        self.assertIn("credit_notes", migrate_tool.TABLES_WITH_ID)
        self.assertLess(
            migrate_tool.TABLES.index("invoices"), migrate_tool.TABLES.index("credit_notes")
        )
        for schema_name in ("schema.sql", "schema_postgres.sql"):
            schema = (ROOT / "faktupro" / schema_name).read_text(encoding="utf-8")
            self.assertIn("CREATE TABLE IF NOT EXISTS credit_notes", schema)
            self.assertIn("uq_credit_notes_company_number", schema)
            self.assertIn("CHECK (status IN ('valid', 'cancelled'))", schema)

        # Templates du lot : aucun script inline, aucun onclick ni style inline.
        for rel in (
            "credit_notes/index.html",
            "credit_notes/form.html",
            "credit_notes/print.html",
        ):
            source = (ROOT / "faktupro" / "templates" / rel).read_text(encoding="utf-8")
            self.assertNotIn("<script>", source)
            self.assertNotIn("onclick", source)
            self.assertNotIn(" style=", source)
            self.assertEqual(re.findall(r"<script\b[^>]*>", source), [
                match for match in re.findall(r"<script\b[^>]*>", source) if "src=" in match
            ])

    # ------------------------------------------------------------------
    # 2. Accès admin uniquement, boutons admin, CSRF et rôles
    # ------------------------------------------------------------------
    def test_admin_only_access_buttons_csrf_and_roles(self):
        self.setup_admin()
        client_id = self.create_client("Client Avoirs")
        product_id = self.create_product("Produit Avoirs", stock="10")
        invoice_id = self.issue_invoice(
            client_id, [self._line(product_id, quantity="3", unit_price="1000")]
        )
        resp = self.create_credit_note(invoice_id, "1000", "Remise commerciale")
        self.assertEqual(resp.status_code, 200)
        note = self.notes_for(invoice_id)[0]

        # Admin : page avoirs, menu, détail facture et boutons.
        page = body(self.get("/avoirs"))
        self.assertEqual(self.get("/avoirs").status_code, 200)
        self.assertIn("Avoirs de correction", page)
        self.assertIn(note["number"], page)
        self.assertIn("Client Avoirs", page)
        self.assertIn("En vigueur", page)
        self.assertIn("Remise commerciale", page)
        dash = body(self.get("/dashboard"))
        self.assertIn('href="/avoirs"', dash)
        self.assertIn("Avoirs", dash)
        detail = body(self.get(f"/factures/{invoice_id}"))
        self.assertIn("Avoirs émis sur cette facture", detail)
        self.assertIn("Reste net", detail)
        self.assertIn("Avoirs validés", detail)
        self.assertIn("Créer un avoir", detail)
        self.assertIn(f"/avoirs/{note['id']}/impression", detail)
        self.assertIn(f"/avoirs/{note['id']}/annuler", detail)

        # Agent, manager, cashier : accès refusé aux 4 routes avoirs et aucun bouton admin.
        for role in ("agent", "manager", "cashier"):
            self.switch_to_role(role)
            role_dash = body(self.get("/dashboard"))
            self.assertNotIn('href="/avoirs"', role_dash, role)
            self.assertEqual(self.get("/avoirs").status_code, 403, role)
            self.assertEqual(self.get("/avoirs/nouvelle").status_code, 403, role)
            self.assertEqual(
                self.get(f"/avoirs/{note['id']}/impression").status_code, 403, role
            )
            resp = self.create_credit_note(invoice_id, "500", f"Tentative {role}")
            self.assertEqual(resp.status_code, 403, role)
            resp = self.post(f"/avoirs/{note['id']}/annuler")
            self.assertEqual(resp.status_code, 403, role)
            self.assertEqual(len(self.notes_for(invoice_id)), 1, role)
            self.assertEqual(
                self.query_one("SELECT status FROM credit_notes WHERE id = ?", (note["id"],))["status"],
                "valid",
                role,
            )
            role_detail = body(self.get(f"/factures/{invoice_id}"))
            self.assertIn("Reste net", role_detail, role)
            self.assertIn("Avoirs émis sur cette facture", role_detail, role)
            self.assertIn(note["number"], role_detail, role)
            self.assertIn(format_money(2000, "XOF"), role_detail, role)
            self.assertNotIn("Créer un avoir", role_detail, role)
            self.assertNotIn(f"/avoirs/{note['id']}/impression", role_detail, role)
            self.assertNotIn(f"/avoirs/{note['id']}/annuler", role_detail, role)
            self.logout()
            self.login()

        # Anonyme : redirection /login sur les GET.
        anon = self.app.test_client()
        for path in (
            "/avoirs",
            "/avoirs/nouvelle",
            f"/avoirs/{note['id']}/impression",
        ):
            resp = anon.get(path)
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login", resp.headers["Location"])

        # Admin : CSRF obligatoire en création et en annulation.
        self.logout()
        self.login()
        resp = self.client.post(
            "/avoirs/nouvelle",
            data={"invoice_id": str(invoice_id), "amount": "500", "reason": "Sans jeton"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(len(self.notes_for(invoice_id)), 1)
        resp = self.client.post(f"/avoirs/{note['id']}/annuler", data={}, follow_redirects=False)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            self.query_one("SELECT status FROM credit_notes WHERE id = ?", (note["id"],))["status"],
            "valid",
        )

    # ------------------------------------------------------------------
    # 3. Création, numérotation, montants/statuts immuables et devise
    # ------------------------------------------------------------------
    def test_creation_numbering_immutability_and_currency(self):
        self.setup_admin()
        client_id = self.create_client("Client Création")
        product_id = self.create_product("Produit Création", stock="10")
        invoice_id = self.issue_invoice(
            client_id, [self._line(product_id, quantity="5", unit_price="1000")]
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 5
        )
        self.add_payment(invoice_id, "1000", reference="ACOMPTE-1")
        before = dict(self.query_one("SELECT * FROM invoices WHERE id = ?", (invoice_id,)))
        self.assertEqual(before["status"], "partial")
        self.assertEqual(before["amount_paid"], 1000)
        self.assertEqual(before["total"], 5000)
        outbox_before = self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"]

        resp = self.create_credit_note(invoice_id, "1500", "  Erreur de facturation  ")
        self.assertEqual(resp.status_code, 200)
        page = body(resp)
        self.assertIn("AVOIR", page)
        self.assertIn(f"AV-{self.year}-0001", page)
        self.assertIn("Erreur de facturation", page)
        notes = self.notes_for(invoice_id)
        self.assertEqual(len(notes), 1)
        note = notes[0]
        self.assertEqual(note["number"], f"AV-{self.year}-0001")
        self.assertEqual(note["amount"], 1500)
        self.assertEqual(note["currency_code"], "XOF")
        self.assertEqual(note["exchange_rate"], before["exchange_rate"])
        self.assertEqual(note["status"], "valid")
        self.assertEqual(note["reason"], "Erreur de facturation")
        self.assertEqual(note["created_by"], self.admin_id())
        self.assertIsNone(note["cancelled_at"])

        after = dict(self.query_one("SELECT * FROM invoices WHERE id = ?", (invoice_id,)))
        for field in ("total", "amount_paid", "snapshot", "currency_code", "exchange_rate", "number", "issue_date", "due_date"):
            self.assertEqual(after[field], before[field])
        self.assertEqual(after["status"], "partial")
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], 1
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 5
        )
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"], outbox_before)

        # Numérotation séquentielle par entreprise et année, y compris autres factures.
        resp = self.create_credit_note(invoice_id, "1500", "Deuxième correction")
        self.assertEqual(resp.status_code, 200)
        second_invoice = self.issue_invoice(
            client_id, [self._line(product_id, quantity="1", unit_price="2000")]
        )
        resp = self.create_credit_note(second_invoice, "500", "Geste commercial")
        self.assertEqual(resp.status_code, 200)
        numbers = [row["number"] for row in self.query_all(
            "SELECT number FROM credit_notes ORDER BY id"
        )]
        self.assertEqual(
            numbers,
            [f"AV-{self.year}-0001", f"AV-{self.year}-0002", f"AV-{self.year}-0003"],
        )

        # Dernier avoir soldant la facture : seul le statut évolue.
        resp = self.create_credit_note(invoice_id, "1000", "Solde en avoir")
        self.assertEqual(resp.status_code, 200)
        final = dict(self.query_one("SELECT * FROM invoices WHERE id = ?", (invoice_id,)))
        self.assertEqual(final["status"], "paid")
        self.assertEqual(final["total"], 5000)
        self.assertEqual(final["amount_paid"], 1000)
        self.assertEqual(final["snapshot"], before["snapshot"])
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 4
        )

        # Devise et taux repris exactement de la facture, montant en unités mineures.
        fx_invoice = self.issue_invoice(
            client_id, [self._line(product_id, quantity="1", unit_price="10000", description="Prestation EUR")]
        )
        self.execute(
            "UPDATE invoices SET currency_code = 'EUR', exchange_rate = 655.957 WHERE id = ?",
            (fx_invoice,),
        )
        resp = self.create_credit_note(fx_invoice, "10.50", "Correction en euros")
        self.assertEqual(resp.status_code, 200)
        fx_note = self.notes_for(fx_invoice)[0]
        self.assertEqual(fx_note["amount"], 1050)
        self.assertEqual(fx_note["currency_code"], "EUR")
        self.assertAlmostEqual(fx_note["exchange_rate"], 655.957, places=3)
        self.assertIn(format_money(1050, "EUR"), body(resp))
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (fx_invoice,))["status"],
            "sent",
        )

    # ------------------------------------------------------------------
    # 4. Validations montant/motif/cumul et refus sur statuts inéligibles
    # ------------------------------------------------------------------
    def test_validation_rules_cumulative_limit_and_eligibility(self):
        self.setup_admin()
        client_id = self.create_client("Client Validation")
        product_id = self.create_product("Produit Validation", stock="20")
        invoice_id = self.issue_invoice(
            client_id, [self._line(product_id, quantity="10", unit_price="1000")]
        )
        self.add_payment(invoice_id, "3000", reference="ACOMPTE")
        self.assertEqual(
            self.query_one("SELECT status, amount_paid FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "partial",
        )

        # Brouillon refusé.
        draft_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="1", unit_price="1000")]
        )
        resp = self.create_credit_note(draft_id, "500", "Brouillon")
        self.assertIn("brouillon non validé", body(resp))
        self.assertEqual(self.notes_for(draft_id), [])

        # Facture annulée refusée.
        cancelled_id = self.issue_invoice(
            client_id, [self._line(product_id, quantity="1", unit_price="1000")]
        )
        self.post(f"/factures/{cancelled_id}/annuler")
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (cancelled_id,))["status"],
            "cancelled",
        )
        resp = self.create_credit_note(cancelled_id, "500", "Annulée")
        self.assertIn("facture annulée", body(resp))
        self.assertEqual(self.notes_for(cancelled_id), [])

        # Facture soldée refusée avec message spécifique.
        paid_id = self.issue_invoice(
            client_id, [self._line(product_id, quantity="2", unit_price="1000")]
        )
        self.add_payment(paid_id, "2000", reference="SOLDE")
        resp = self.create_credit_note(paid_id, "500", "Déjà payée")
        self.assertIn("cette facture est soldée", body(resp))
        self.assertEqual(self.notes_for(paid_id), [])

        # Erreurs de montant et de motif : aucune ligne créée.
        invalid_cases = [
            ("0", "Motif valide", "strictement positif"),
            ("-100", "Motif valide", "strictement positif"),
            ("10.5", "Motif valide", "Montant de l'avoir invalide"),
            ("abc", "Motif valide", "Montant de l'avoir invalide"),
            ("1000", "", "3 caractères minimum"),
            ("1000", "  ab  ", "3 caractères minimum"),
            ("1000", "x" * 301, "300 caractères"),
            ("7001", "Trop élevé", "dépasse le reste net"),
        ]
        for amount_raw, reason_raw, expected in invalid_cases:
            resp = self.create_credit_note(invoice_id, amount_raw, reason_raw)
            self.assertEqual(resp.status_code, 200)
            self.assertIn(expected, body(resp), (amount_raw, reason_raw))
            self.assertEqual(self.notes_for(invoice_id), [])
        unchanged = self.query_one(
            "SELECT status, amount_paid, total FROM invoices WHERE id = ?", (invoice_id,)
        )
        self.assertEqual(tuple(unchanged), ("partial", 3000, 10000))

        # Cumul contrôlé : reste net 7000 puis 3000.
        resp = self.create_credit_note(invoice_id, "4000", "Avoir partiel")
        self.assertEqual(resp.status_code, 200)
        first = self.notes_for(invoice_id)[0]
        self.assertEqual(first["reason"], "Avoir partiel")
        resp = self.create_credit_note(invoice_id, "3001", "Trop grand cumul")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("dépasse le reste net", body(resp))
        self.assertEqual(len(self.notes_for(invoice_id)), 1)
        resp = self.create_credit_note(invoice_id, "3000", "Solde en avoir")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.notes_for(invoice_id)), 2)
        settled = self.query_one(
            "SELECT status, amount_paid, total FROM invoices WHERE id = ?", (invoice_id,)
        )
        self.assertEqual(tuple(settled), ("paid", 3000, 10000))
        # Facture désormais soldée : nouveau refus spécifique.
        resp = self.create_credit_note(invoice_id, "1", "Encore un")
        self.assertIn("cette facture est soldée", body(resp))
        self.assertEqual(len(self.notes_for(invoice_id)), 2)

    # ------------------------------------------------------------------
    # 5. Annulation : recalcul du statut, jamais de suppression, pas de double traitement
    # ------------------------------------------------------------------
    def test_cancellation_recalculates_status_and_keeps_audit_trail(self):
        self.setup_admin()
        client_id = self.create_client("Client Annulation")
        product_id = self.create_product("Produit Annulation", stock="10")
        invoice_id = self.issue_invoice(
            client_id, [self._line(product_id, quantity="5", unit_price="1000")]
        )
        self.add_payment(invoice_id, "2000", reference="ACOMPTE")
        outbox_before = self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"]

        resp = self.create_credit_note(invoice_id, "3000", "Avoir à annuler")
        self.assertEqual(resp.status_code, 200)
        note = self.notes_for(invoice_id)[0]
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "paid",
        )

        resp = self.post(f"/avoirs/{note['id']}/annuler")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("a été recalculé", body(resp))
        cancelled = self.query_one("SELECT * FROM credit_notes WHERE id = ?", (note["id"],))
        self.assertIsNotNone(cancelled)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["cancelled_by"], self.admin_id())
        self.assertTrue(cancelled["cancelled_at"])
        self.assertEqual(cancelled["amount"], 3000)
        self.assertEqual(cancelled["reason"], "Avoir à annuler")
        invoice = self.query_one(
            "SELECT status, amount_paid, total FROM invoices WHERE id = ?", (invoice_id,)
        )
        self.assertEqual(tuple(invoice), ("partial", 2000, 5000))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], 1)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM credit_notes WHERE invoice_id = ?", (invoice_id,))["n"],
            1,
        )
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"], outbox_before)

        # Double annulation : message clair, aucune nouvelle écriture ni activité.
        cancelled_at = cancelled["cancelled_at"]
        log_count = self.query_one(
            "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'avoir' AND entity_id = ? AND action = 'annulation'",
            (note["id"],),
        )["n"]
        resp = self.post(f"/avoirs/{note['id']}/annuler")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("déjà annulé", body(resp))
        again = self.query_one("SELECT * FROM credit_notes WHERE id = ?", (note["id"],))
        self.assertEqual(again["status"], "cancelled")
        self.assertEqual(again["cancelled_at"], cancelled_at)
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'avoir' AND entity_id = ? AND action = 'annulation'",
                (note["id"],),
            )["n"],
            log_count,
        )
        creations = self.query_one(
            "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'avoir' AND entity_id = ? AND action = 'creation'",
            (note["id"],),
        )["n"]
        self.assertEqual(creations, 1)

        # Avoir annulé ignoré dans le reste net et signalé « Annulé ».
        detail = body(self.get(f"/factures/{invoice_id}"))
        self.assertIn(note["number"], detail)
        self.assertIn("Annulé", detail)
        self.assertNotIn("Avoirs validés", detail)
        self.assertIn(format_money(3000, "XOF"), detail)  # reste net = 5000 - 2000
        printed = body(self.get(f"/avoirs/{note['id']}/impression"))
        self.assertIn("AVOIR ANNULÉ", printed)
        self.assertIn("Annulé", printed)
        self.assertIn("Avoir à annuler", printed)

        # Facture sans paiement : paid -> sent après annulation de l'avoir total.
        invoice2 = self.issue_invoice(
            client_id, [self._line(product_id, quantity="4", unit_price="1000")]
        )
        resp = self.create_credit_note(invoice2, "4000", "Avoir total")
        self.assertEqual(resp.status_code, 200)
        note2 = self.notes_for(invoice2)[0]
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice2,))["status"],
            "paid",
        )
        self.post(f"/avoirs/{note2['id']}/annuler")
        inv2 = self.query_one(
            "SELECT status, amount_paid FROM invoices WHERE id = ?", (invoice2,)
        )
        self.assertEqual((inv2["status"], inv2["amount_paid"]), ("sent", 0))
        self.assertEqual(
            credit_notes.status_for_net(5000, 2000, 3000), "paid"
        )
        self.assertEqual(credit_notes.status_for_net(5000, 2000, 1000), "partial")
        self.assertEqual(credit_notes.status_for_net(5000, 0, 1000), "sent")
        self.assertEqual(credit_notes.net_remaining(5000, 2000, 4000), 0)

    # ------------------------------------------------------------------
    # 6. Protections facture, suppression, paiements et plafond de crédit
    # ------------------------------------------------------------------
    def test_invoice_protections_payment_cap_and_credit_limit_with_credit_notes(self):
        self.setup_admin()
        client_id = self.create_client("Client Protections", credit_limit=3500)
        product_id = self.create_product("Produit Protections", stock="10")
        invoice_id = self.issue_invoice(
            client_id, [self._line(product_id, quantity="5", unit_price="1000")]
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 5
        )
        resp = self.create_credit_note(invoice_id, "2000", "Correction facture")
        self.assertEqual(resp.status_code, 200)

        # Encours client net = 3000 : une facture brouillon de 500 reste sous le plafond 3500.
        draft_under_limit = self.create_invoice(
            client_id,
            [{"product_id": "", "description": "Prestation", "quantity": "1", "unit_price": "500"}],
        )
        self.switch_to_agent()
        resp = self.post(f"/factures/{draft_under_limit}/valider")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (draft_under_limit,))["status"],
            "sent",
        )
        self.logout()
        self.login()

        # Annulation facture bloquée tant qu'un avoir est lié (même annulé).
        resp = self.post(f"/factures/{invoice_id}/annuler")
        self.assertIn("annulez d'abord les avoirs", body(resp))
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "sent",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 5
        )

        note = self.notes_for(invoice_id)[0]
        self.post(f"/avoirs/{note['id']}/annuler")
        resp = self.post(f"/factures/{invoice_id}/annuler")
        self.assertIn("annulez d'abord les avoirs", body(resp))
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "sent",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 5
        )
        # Nouvel avoir valide : net 3000.
        resp = self.create_credit_note(invoice_id, "2000", "Nouvel avoir valide")
        self.assertEqual(resp.status_code, 200)

        # Paiement plafonné par le reste net (3000) : 3500 refusé.
        resp = self.add_payment(invoice_id, "3500", reference="TROP")
        self.assertIn("dépasse le reste à payer", body(resp))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], 0)
        self.add_payment(invoice_id, "3000", reference="SOLDE")
        paid = self.query_one(
            "SELECT status, amount_paid, total FROM invoices WHERE id = ?", (invoice_id,)
        )
        self.assertEqual(tuple(paid), ("paid", 3000, 5000))
        payment = self.query_one("SELECT id FROM payments WHERE invoice_id = ?", (invoice_id,))
        self.assertIsNotNone(payment)

        # Suppression du paiement : recalcul avec avoirs => sent (reste net 3000).
        resp = self.post(f"/paiements/{payment['id']}/supprimer")
        self.assertEqual(resp.status_code, 200)
        after_delete = self.query_one(
            "SELECT status, amount_paid, total FROM invoices WHERE id = ?", (invoice_id,)
        )
        self.assertEqual(tuple(after_delete), ("sent", 0, 5000))
        self.assertEqual(
            [row["status"] for row in self.notes_for(invoice_id)], ["cancelled", "valid"]
        )

        # Brouillon lié à un avoir (trace) : suppression protégée.
        draft_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="1", unit_price="1000")]
        )
        self.execute(
            "INSERT INTO credit_notes (company_id, invoice_id, number, amount, currency_code, "
            "exchange_rate, reason, status, created_by) VALUES (?, ?, ?, ?, 'XOF', 1, ?, 'valid', ?)",
            (
                self.company_id(),
                draft_id,
                f"AV-{self.year}-9999",
                100,
                "Trace liée au brouillon",
                self.admin_id(),
            ),
        )
        resp = self.post(f"/factures/{draft_id}/supprimer")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("elle possède des avoirs", body(resp))
        self.assertIsNotNone(self.query_one("SELECT id FROM invoices WHERE id = ?", (draft_id,)))
        self.assertEqual(len(self.notes_for(draft_id)), 1)
        resp = self.post(f"/factures/{draft_id}/annuler")
        self.assertIn("annulez d'abord les avoirs", body(resp))

    # ------------------------------------------------------------------
    # 7. Reste net dans dashboard, clients, rapports, encours, assistant et relances
    # ------------------------------------------------------------------
    def test_net_remaining_across_dashboard_clients_reports_exposure_assistant_reminders(self):
        cid = self.setup_admin()
        client_id = self.create_client("Client Net", email="client@net.test")
        product_id = self.create_product("Produit Net", stock="50")

        inv_over = self.issue_invoice(
            client_id, [self._line(product_id, quantity="10", unit_price="1000", description="En retard")]
        )
        inv_future = self.issue_invoice(
            client_id, [self._line(product_id, quantity="5", unit_price="1000", description="À venir")]
        )
        inv_paid_note = self.issue_invoice(
            client_id, [self._line(product_id, quantity="3", unit_price="1000", description="Soldée par avoir")]
        )
        due_past = (self.today - timedelta(days=5)).isoformat()
        self.execute("UPDATE invoices SET due_date = ? WHERE id = ?", (due_past, inv_over))
        self.execute("UPDATE invoices SET due_date = ? WHERE id = ?", (due_past, inv_paid_note))

        self.assertEqual(self.create_credit_note(inv_over, "4000", "Avoir retard").status_code, 200)
        self.assertEqual(self.create_credit_note(inv_paid_note, "3000", "Avoir total").status_code, 200)

        inv_over_number = self.query_one("SELECT number FROM invoices WHERE id = ?", (inv_over,))["number"]
        self.assertEqual(
            format_money(11000, "XOF"), "11 000 FCFA"
        )
        # Dashboard : reste à recouvrer net = 6000 + 5000 = 11000, retard = 6000.
        dash = body(self.get("/dashboard"))
        self.assertIn(format_money(11000, "XOF"), dash)
        self.assertIn("1 facture(s) en retard", dash)
        self.assertIn(format_money(6000, "XOF"), dash)

        # Clients : solde net sur liste et fiche.
        clients_page = body(self.get("/clients"))
        self.assertIn(format_money(11000, "XOF"), clients_page)
        client_detail = body(self.get(f"/clients/{client_id}"))
        self.assertIn(format_money(11000, "XOF"), client_detail)
        self.assertIn(format_money(6000, "XOF"), client_detail)
        self.assertIn(format_money(5000, "XOF"), client_detail)

        # Détail facture et liste factures.
        inv_detail = body(self.get(f"/factures/{inv_over}"))
        self.assertIn("Reste net", inv_detail)
        self.assertIn(format_money(6000, "XOF"), inv_detail)
        self.assertIn(format_money(4000, "XOF"), inv_detail)
        invoices_page = body(self.get("/factures"))
        self.assertIn(format_money(6000, "XOF"), invoices_page)
        self.assertIn(format_money(5000, "XOF"), invoices_page)

        # Rapports : encours net et export CSV.
        reports_page = body(self.get("/rapports"))
        self.assertIn(format_money(11000, "XOF"), reports_page)
        csv_resp = self.get("/rapports/export/factures.csv")
        self.assertEqual(csv_resp.status_code, 200)
        csv_text = csv_resp.get_data(as_text=True).lstrip("\ufeff")
        reader = csv.reader(io.StringIO(csv_text), delimiter=";")
        rows_csv = list(reader)
        header = rows_csv[0]
        index_number = header.index("Numéro")
        index_due = header.index("Reste dû")
        by_number = {row[index_number]: row for row in rows_csv[1:]}
        numbers = {
            invoice_id: self.query_one("SELECT number FROM invoices WHERE id = ?", (invoice_id,))["number"]
            for invoice_id in (inv_over, inv_future, inv_paid_note)
        }
        self.assertEqual(by_number[numbers[inv_over]][index_due], "6000")
        self.assertEqual(by_number[numbers[inv_future]][index_due], "5000")
        self.assertEqual(by_number[numbers[inv_paid_note]][index_due], "0")

        # Balance âgée : lignes nettes.
        aging = body(self.get("/rapports/balance-agee"))
        self.assertIn(format_money(11000, "XOF"), aging)
        self.assertIn(format_money(6000, "XOF"), aging)

        # Encours client partagé (approbations / validation) et assistant.
        with self.app.app_context():
            db = get_db()
            self.assertEqual(client_exposure_base(db, cid, client_id), 11000)
            receivables = assistant._receivables_result(db, cid, "XOF", self.today_iso)
            self.assertEqual(receivables["total"], 11000)
            self.assertEqual(receivables["debtors"][0]["total"], 11000)
            self.assertEqual(receivables["debtors"][0]["invoices"], 2)
            overdue = assistant._overdue_result(db, cid, "XOF", self.today_iso)
            self.assertEqual(overdue["count"], 1)
            self.assertEqual(overdue["amount"], 6000)
            self.assertEqual(overdue["invoices"][0]["remaining"], 6000)
            expected = assistant._expected_result(db, cid, "XOF", self.today_iso)
            windows = {item["key"]: item for item in expected["windows"]}
            self.assertEqual((windows["overdue"]["count"], windows["overdue"]["amount"]), (1, 6000))
            self.assertEqual((windows["next30"]["count"], windows["next30"]["amount"]), (1, 5000))

        # E-mail facture : reste net dans le récapitulatif (SMTP neutralisé).
        with mock.patch("faktupro.invoices.send_email", return_value=True) as fake_mail:
            resp = self.post(
                f"/factures/{inv_over}/envoyer-email", {"to_email": "client@net.test"}
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(fake_mail.call_count, 1)
            mail_body = fake_mail.call_args.args[2]
            self.assertIn(f"Reste à régler : {format_money(6000, 'XOF')}", mail_body)

        # Relances : texte et historique basés sur le reste net ; facture soldée ignorée.
        resp = self.post("/admin/relances", {"enabled": "1"})
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context(), mock.patch.object(
            reminders, "send_email", return_value=True
        ) as fake_send:
            db = get_db()
            sent = reminders.run(db, self.today)
            self.assertEqual(sent, 1)
            self.assertEqual(fake_send.call_count, 1)
            reminder_body = fake_send.call_args.args[2]
            self.assertIn(inv_over_number, reminder_body)
            self.assertIn(format_money(6000, "XOF"), reminder_body)
            self.assertNotIn(format_money(10000, "XOF"), reminder_body)
            claims = self.query_all("SELECT invoice_id FROM reminders")
            self.assertEqual([row["invoice_id"] for row in claims], [inv_over])

    # ------------------------------------------------------------------
    # 8. Impression, échappement XSS, absence d'e-mail et isolation multi-entreprises
    # ------------------------------------------------------------------
    def test_print_escaping_no_email_and_company_isolation(self):
        cid_a = self.setup_admin()
        client_a = self.create_client("Client Alpha Avoirs")
        product_a = self.create_product("Produit Alpha Avoirs", stock="10")
        invoice_a = self.issue_invoice(
            client_a, [self._line(product_a, quantity="5", unit_price="1000")]
        )
        outbox_before = self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"]
        xss_reason = "<script>alert('x')</script>"
        resp = self.create_credit_note(invoice_a, "1000", xss_reason)
        self.assertEqual(resp.status_code, 200)
        note_a = self.notes_for(invoice_a)[0]
        self.assertEqual(note_a["number"], f"AV-{self.year}-0001")

        # Impression avoir : contenu attendu et échappement du motif.
        print_resp = self.get(f"/avoirs/{note_a['id']}/impression")
        self.assertEqual(print_resp.status_code, 200)
        raw_print = print_resp.get_data(as_text=True)
        self.assertNotIn("<script>alert", raw_print)
        self.assertIn("&lt;script&gt;alert", raw_print)
        self.assertEqual(raw_print.count("<script"), 1)
        self.assertIn("AVOIR", raw_print)
        self.assertIn(note_a["number"], raw_print)
        self.assertIn("ne constitue pas une facture", raw_print)
        self.assertIn(amount_to_words_currency(1000, "XOF"), body(print_resp))
        self.assertNotIn("onclick", raw_print)
        self.assertNotIn(" style=", raw_print)

        # Page détail facture : motif échappé et aucune injection.
        detail_raw = self.get(f"/factures/{invoice_a}").get_data(as_text=True)
        self.assertNotIn("<script>alert", detail_raw)
        self.assertIn("&lt;script&gt;alert", detail_raw)
        self.assertNotIn("<script>alert", self.get(f"/factures/{invoice_a}/impression").get_data(as_text=True))

        # Pages avoirs : aucun script inline, onclick ou style inline.
        for path in ("/avoirs", "/avoirs/nouvelle", f"/avoirs/nouvelle?invoice_id={invoice_a}"):
            page_resp = self.get(path)
            self.assertEqual(page_resp.status_code, 200)
            raw_page = page_resp.get_data(as_text=True)
            self.assertNotIn("onclick", raw_page)
            self.assertNotIn(" style=", raw_page)
            scripts = re.findall(r"<script\b[^>]*>", raw_page)
            self.assertTrue(all("src=" in tag for tag in scripts))

        # Aucun e-mail déclenché par la création ou l'annulation d'avoir.
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"], outbox_before)
        self.post(f"/avoirs/{note_a['id']}/annuler")
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"], outbox_before)
        resp = self.create_credit_note(invoice_a, "500", "Motif alpha secret")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"], outbox_before)
        note_a2 = self.notes_for(invoice_a)[-1]
        self.assertEqual(note_a2["number"], f"AV-{self.year}-0002")
        self.assertEqual(note_a2["status"], "valid")

        # Nouvelle entreprise : isolation et numérotation repartant à 0001.
        resp = self.post(
            "/entreprises/nouvelle",
            {
                "name": "Beta SARL",
                "legal_form": "SARL",
                "country": "Côte d'Ivoire",
                "base_currency": "XOF",
            },
        )
        self.assertEqual(resp.status_code, 200)
        with self.client.session_transaction() as sess:
            cid_b = sess.get("company_id")
        self.assertNotEqual(int(cid_b), int(cid_a))

        page_b = body(self.get("/avoirs"))
        self.assertEqual(self.get("/avoirs").status_code, 200)
        self.assertNotIn("Client Alpha Avoirs", page_b)
        self.assertNotIn("Motif alpha secret", page_b)
        self.assertEqual(self.get(f"/avoirs/{note_a['id']}/impression").status_code, 404)
        self.assertEqual(self.get(f"/avoirs/{note_a2['id']}/impression").status_code, 404)
        self.assertEqual(self.post(f"/avoirs/{note_a2['id']}/annuler").status_code, 404)
        self.assertEqual(
            self.query_one("SELECT status FROM credit_notes WHERE id = ?", (note_a2["id"],))["status"],
            "valid",
        )
        self.assertEqual(self.get(f"/avoirs/nouvelle?invoice_id={invoice_a}").status_code, 404)
        self.assertEqual(
            self.create_credit_note(invoice_a, "100", "Intrusion").status_code, 404
        )

        client_b = self.create_client("Client Beta Avoirs")
        product_b = self.create_product("Produit Beta Avoirs", stock="10")
        invoice_b = self.issue_invoice(
            client_b, [self._line(product_b, quantity="2", unit_price="1000")]
        )
        resp = self.create_credit_note(invoice_b, "500", "Motif bêta")
        self.assertEqual(resp.status_code, 200)
        note_b = self.notes_for(invoice_b)[0]
        self.assertEqual(note_b["number"], f"AV-{self.year}-0001")
        page_b = body(self.get("/avoirs"))
        self.assertIn("Client Beta Avoirs", page_b)
        self.assertIn("Motif bêta", page_b)
        self.assertNotIn("Motif alpha secret", page_b)

        # Retour entreprise A : données A intactes, numérotation A poursuit à 0003.
        resp = self.post(f"/entreprises/{cid_a}/selectionner")
        self.assertEqual(resp.status_code, 200)
        page_a = body(self.get("/avoirs"))
        self.assertIn("Motif alpha secret", page_a)
        self.assertNotIn("Motif bêta", page_a)
        self.assertNotIn("Client Beta Avoirs", page_a)
        resp = self.create_credit_note(invoice_a, "500", "Suite entreprise A")
        self.assertEqual(resp.status_code, 200)
        last_a = self.query_one(
            "SELECT number FROM credit_notes WHERE invoice_id = ? ORDER BY id DESC LIMIT 1",
            (invoice_a,),
        )
        self.assertEqual(last_a["number"], f"AV-{self.year}-0003")


if __name__ == "__main__":
    unittest.main()
