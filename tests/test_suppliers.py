"""Tests du lot « Fournisseurs et suivi des factures fournisseurs »."""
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
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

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

from werkzeug.security import generate_password_hash  # noqa: E402

from faktupro import backups, create_app, db as db_module, suppliers  # noqa: E402
from faktupro.db import get_db, init_db  # noqa: E402
from faktupro.tenancy import create_company_for_user  # noqa: E402
from faktupro.utils import PAYMENT_METHODS, format_money  # noqa: E402
from tools import migrate_sqlite_to_postgres as migrate_tool  # noqa: E402


def body(resp) -> str:
    return html.unescape(resp.get_data(as_text=True))


class SupplierTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_suppliers.sqlite")
        self.backup_dir = os.path.join(self._tmp.name, "backups")
        with mock.patch.dict(
            os.environ,
            {
                "DATABASE_URL": "",
                "FAKTUPRO_TEST_DATABASE_URL": "",
                "SMTP_HOST": "127.0.0.1",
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
        self.today = date.today()
        self.today_iso = self.today.isoformat()
        self.yesterday_iso = (self.today - timedelta(days=1)).isoformat()
        self.tomorrow_iso = (self.today + timedelta(days=1)).isoformat()
        self._conn = sqlite3.connect(self.db_path, timeout=20)
        self._conn.row_factory = sqlite3.Row
        self._seed_users()
        self._admin_client = None
        self._agent_client = None
        self._admin_b_client = None

    def tearDown(self):
        try:
            self._conn.close()
        except Exception:
            pass
        self._tmp.cleanup()

    @property
    def admin(self):
        if self._admin_client is None:
            self._admin_client = self._login("admin-a@faktupro.test")
        return self._admin_client

    @property
    def agent(self):
        if self._agent_client is None:
            self._agent_client = self._login("agent-a@faktupro.test")
        return self._agent_client

    @property
    def admin_b(self):
        if self._admin_b_client is None:
            self._admin_b_client = self._login("admin-b@faktupro.test")
        return self._admin_b_client

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _seed_users(self):
        with self.app.app_context():
            db = get_db()
            password_hash = generate_password_hash("AdminPass123")

            def add_user(name, email, role, company_name=None, currency="XOF"):
                cur = db.execute(
                    "INSERT INTO users (name, email, password_hash, role, is_active, "
                    "email_verified_at) VALUES (?, ?, ?, ?, 1, datetime('now'))",
                    (name, email, password_hash, role),
                )
                user_id = cur.lastrowid
                company_id = None
                if company_name:
                    company_id = create_company_for_user(
                        db, user_id, company_name, currency, "Sénégal", "SARL"
                    )
                return user_id, company_id

            self.admin_a_id, self.company_a = add_user(
                "Admin A", "admin-a@faktupro.test", "admin", "Entreprise Alpha", "XOF"
            )
            self.agent_a_id, _ = add_user("Agent A", "agent-a@faktupro.test", "agent")
            db.execute(
                "INSERT INTO memberships (company_id, user_id, role, is_active) "
                "VALUES (?, ?, 'agent', 1)",
                (self.company_a, self.agent_a_id),
            )
            db.execute(
                "UPDATE users SET last_company_id = ? WHERE id = ?",
                (self.company_a, self.agent_a_id),
            )
            self.admin_b_id, self.company_b = add_user(
                "Admin B", "admin-b@faktupro.test", "admin", "Entreprise Beta", "XOF"
            )
            db.commit()

    def _create_extra_admin(self, email, company_name, currency):
        with self.app.app_context():
            db = get_db()
            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, "
                "email_verified_at) VALUES (?, ?, ?, 'admin', 1, datetime('now'))",
                ("Admin Extra", email, generate_password_hash("AdminPass123")),
            )
            user_id = cur.lastrowid
            company_id = create_company_for_user(
                db, user_id, company_name, currency, "Sénégal", "SARL"
            )
            db.commit()
        return user_id, company_id

    def _login(self, email):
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
        return client

    def token(self, client=None) -> str:
        client = client or self.admin
        with client.session_transaction() as sess:
            token = sess.get("_csrf")
            if not token:
                token = secrets.token_urlsafe(32)
                sess["_csrf"] = token
            return token

    def post(self, path, data=None, client=None, follow_redirects=True):
        client = client or self.admin
        payload = dict(data or {})
        payload.setdefault("csrf_token", self.token(client))
        return client.post(path, data=payload, follow_redirects=follow_redirects)

    def query_one(self, sql, params=()):
        return self._conn.execute(sql, params).fetchone()

    def query_all(self, sql, params=()):
        return self._conn.execute(sql, params).fetchall()

    def execute(self, sql, params=()):
        self._conn.execute(sql, params)
        self._conn.commit()

    def snapshot(self):
        tables = ("invoices", "invoice_items", "payments", "expenses", "products", "clients")
        return {
            table: [dict(row) for row in self.query_all(f"SELECT * FROM {table} ORDER BY id")]
            for table in tables
        }

    def _supplier_payload(self, name, **overrides):
        payload = {
            "name": name,
            "contact_name": "",
            "phone": "",
            "email": "",
            "address": "",
            "tax_id": "",
            "notes": "",
        }
        payload.update(overrides)
        return payload

    def create_supplier(self, name, client=None, company_id=None, **fields):
        company_id = company_id or self.company_a
        client = client or self.admin
        resp = self.post(
            "/fournisseurs/nouveau",
            self._supplier_payload(name, **fields),
            client=client,
        )
        self.assertIn(resp.status_code, (200, 302))
        row = self.query_one(
            "SELECT id FROM suppliers WHERE name = ? AND company_id = ? ORDER BY id DESC LIMIT 1",
            (name, company_id),
        )
        if row is None:
            raise AssertionError(f"Fournisseur non créé : {name}")
        return row["id"]

    def create_invoice(
        self,
        supplier_id,
        number,
        amount="10000",
        *,
        issue_date=None,
        due_date=None,
        notes="",
        client=None,
        company_id=None,
        expected_status=(200,),
    ):
        company_id = company_id or self.company_a
        client = client or self.admin
        issue = issue_date or self.today_iso
        due = due_date or issue
        previous = self.query_one(
            "SELECT COALESCE(MAX(id), 0) AS max_id FROM supplier_invoices WHERE company_id = ?",
            (company_id,),
        )["max_id"]
        resp = self.post(
            "/factures-fournisseurs/nouvelle",
            {
                "supplier_id": str(supplier_id),
                "supplier_invoice_number": number,
                "issue_date": issue,
                "due_date": due,
                "amount": amount,
                "notes": notes,
            },
            client=client,
        )
        self.assertIn(resp.status_code, expected_status)
        row = self.query_one(
            "SELECT id FROM supplier_invoices WHERE company_id = ? AND supplier_id = ? "
            "AND supplier_invoice_number = ? AND id > ? ORDER BY id DESC LIMIT 1",
            (company_id, supplier_id, number, previous),
        )
        return resp, (row["id"] if row else None)

    def create_invoice_id(self, supplier_id, number, amount="10000", **kwargs):
        resp, invoice_id = self.create_invoice(supplier_id, number, amount, **kwargs)
        if invoice_id is None:
            raise AssertionError(f"Facture fournisseur non créée : {number}")
        return invoice_id

    def validate_invoice(self, invoice_id, client=None, follow_redirects=True):
        return self.post(
            f"/factures-fournisseurs/{invoice_id}/valider",
            client=client,
            follow_redirects=follow_redirects,
        )

    def add_payment(
        self,
        invoice_id,
        amount,
        *,
        method="Espèces",
        payment_date=None,
        reference="",
        client=None,
        follow_redirects=True,
    ):
        return self.post(
            f"/factures-fournisseurs/{invoice_id}/paiements",
            {
                "amount": str(amount),
                "payment_method": method,
                "payment_date": payment_date or self.today_iso,
                "reference": reference,
            },
            client=client,
            follow_redirects=follow_redirects,
        )

    # ------------------------------------------------------------------
    # 1. Fournisseurs : création, validation, modification, activation
    # ------------------------------------------------------------------
    def test_supplier_crud_validation_toggle_search_and_cross_company_404(self):
        page = body(self.admin.get("/fournisseurs"))
        self.assertIn("Nouveau fournisseur", page)
        self.assertIn("Factures fournisseurs à payer", page)
        self.assertIn('href="/factures-fournisseurs"', page)

        invalid_cases = [
            ({"name": ""}, "Le nom du fournisseur est obligatoire."),
            ({"name": "   "}, "Le nom du fournisseur est obligatoire."),
            ({"name": "x" * 201}, "200 caractères"),
            ({"name": "Valide", "email": "pas-un-email"}, "Adresse e-mail invalide."),
            ({"name": "Valide", "phone": "1" * 51}, "50 caractères"),
            ({"name": "Valide", "tax_id": "T" * 51}, "50 caractères"),
            ({"name": "Valide", "notes": "N" * 501}, "500 caractères"),
        ]
        for overrides, expected in invalid_cases:
            payload = self._supplier_payload(overrides.pop("name", "Valide"), **overrides)
            resp = self.post("/fournisseurs/nouveau", payload)
            self.assertEqual(resp.status_code, 200)
            text = body(resp)
            self.assertIn(expected, text)
            self.assertNotIn("fournisseur enregistré.", text.lower())
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM suppliers WHERE company_id = ?", (self.company_a,))["n"],
            0,
        )

        # Création valide avec company_id forgé : reste dans l'entreprise A.
        resp = self.post(
            "/fournisseurs/nouveau",
            self._supplier_payload(
                "Société Sénégal Distribution",
                contact_name="Moussa Diop",
                phone="+221 77 000 00 00",
                email="contact@sdd.test",
                address="Dakar Plateau",
                tax_id="NINEA-123",
                notes="Fournisseur prioritaire",
                company_id=str(self.company_b),
            ),
        )
        self.assertEqual(resp.status_code, 200)
        text = body(resp)
        self.assertIn("Société Sénégal Distribution", text)
        self.assertIn("Moussa Diop", text)
        self.assertIn("Fournisseur enregistré", text)
        row = self.query_one(
            "SELECT * FROM suppliers WHERE name = 'Société Sénégal Distribution'"
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["company_id"], self.company_a)
        self.assertEqual(row["contact_name"], "Moussa Diop")
        self.assertEqual(row["phone"], "+221 77 000 00 00")
        self.assertEqual(row["email"], "contact@sdd.test")
        self.assertEqual(row["address"], "Dakar Plateau")
        self.assertEqual(row["tax_id"], "NINEA-123")
        self.assertEqual(row["notes"], "Fournisseur prioritaire")
        self.assertEqual(row["is_active"], 1)
        supplier_id = row["id"]
        self.assertIn("Factures fournisseurs récentes", text)

        # Un second fournisseur pour la recherche.
        other_id = self.create_supplier("Autre Fournisseur", phone="+221 76 111 22 33", tax_id="NINEA-999")
        search = body(self.admin.get("/fournisseurs?q=NINEA-123"))
        self.assertIn("Société Sénégal Distribution", search)
        self.assertNotIn("Autre Fournisseur", search)
        search = body(self.admin.get("/fournisseurs?q=77%20000"))
        self.assertIn("Société Sénégal Distribution", search)
        self.assertNotIn("Autre Fournisseur", search)
        search = body(self.admin.get("/fournisseurs?q=Autre"))
        self.assertIn("Autre Fournisseur", search)
        self.assertNotIn("Société Sénégal Distribution", search)

        # Modification : validation serveur puis mise à jour.
        edit_page = body(self.admin.get(f"/fournisseurs/{supplier_id}/modifier"))
        self.assertIn("Modifier le fournisseur", edit_page)
        self.assertIn("contact@sdd.test", edit_page)
        resp = self.post(
            f"/fournisseurs/{supplier_id}/modifier",
            self._supplier_payload("", phone="000"),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Le nom du fournisseur est obligatoire.", body(resp))
        self.assertEqual(
            self.query_one("SELECT name FROM suppliers WHERE id = ?", (supplier_id,))["name"],
            "Société Sénégal Distribution",
        )
        resp = self.post(
            f"/fournisseurs/{supplier_id}/modifier",
            self._supplier_payload(
                "Société Sénégal Distribution SAS",
                contact_name="Awa Fall",
                phone="+221 33 000 00 00",
                email="factures@sdd.test",
                tax_id="NINEA-123",
                notes="Mis à jour",
            ),
        )
        self.assertEqual(resp.status_code, 200)
        updated = self.query_one("SELECT * FROM suppliers WHERE id = ?", (supplier_id,))
        self.assertEqual(updated["name"], "Société Sénégal Distribution SAS")
        self.assertEqual(updated["contact_name"], "Awa Fall")
        self.assertEqual(updated["email"], "factures@sdd.test")
        self.assertEqual(updated["is_active"], 1)

        # Désactivation / réactivation (pas de suppression physique).
        resp = self.post(f"/fournisseurs/{supplier_id}/toggle-actif")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT is_active FROM suppliers WHERE id = ?", (supplier_id,))["is_active"],
            0,
        )
        detail = body(self.admin.get(f"/fournisseurs/{supplier_id}"))
        self.assertIn("Désactivé", detail)
        resp = self.post(f"/fournisseurs/{supplier_id}/toggle-actif")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT is_active FROM suppliers WHERE id = ?", (supplier_id,))["is_active"],
            1,
        )
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM suppliers WHERE company_id = ?", (self.company_a,))["n"], 2)

        # Journal d'activité.
        logs = self.query_all(
            "SELECT action, details FROM activity_log WHERE entity = 'fournisseur' AND entity_id = ? "
            "ORDER BY id",
            (supplier_id,),
        )
        actions = [log["action"] for log in logs]
        self.assertEqual(actions.count("creation"), 1)
        self.assertGreaterEqual(actions.count("modification"), 3)
        self.assertTrue(any("Société Sénégal Distribution SAS" in log["details"] for log in logs))

        # Isolation : fournisseur de l'entreprise B inaccessible à A (404).
        foreign_id = self.create_supplier(
            "Fournisseur Beta", client=self.admin_b, company_id=self.company_b
        )
        self.assertEqual(self.admin.get(f"/fournisseurs/{foreign_id}").status_code, 404)
        self.assertEqual(self.admin.get(f"/fournisseurs/{foreign_id}/modifier").status_code, 404)
        self.assertEqual(
            self.post(
                f"/fournisseurs/{foreign_id}/modifier",
                self._supplier_payload("Piraté"),
            ).status_code,
            404,
        )
        self.assertEqual(self.post(f"/fournisseurs/{foreign_id}/toggle-actif").status_code, 404)
        self.assertEqual(
            self.query_one("SELECT name FROM suppliers WHERE id = ?", (foreign_id,))["name"],
            "Fournisseur Beta",
        )
        self.assertEqual(self.admin.get("/fournisseurs/999999").status_code, 404)
        self.assertNotEqual(foreign_id, other_id)

    # ------------------------------------------------------------------
    # 2. Permissions, tableau de bord, navigation, CSRF, anonyme
    # ------------------------------------------------------------------
    def test_permissions_dashboard_nav_anonymous_and_csrf(self):
        supplier_id = self.create_supplier("Fournisseur Permissions")
        invoice_id = self.create_invoice_id(
            supplier_id, "FA-PERM", "50000", due_date=self.tomorrow_iso
        )
        self.validate_invoice(invoice_id)
        payment_resp = self.add_payment(invoice_id, "10000", reference="PERM-1")
        self.assertEqual(payment_resp.status_code, 200)
        payment_id = self.query_one(
            "SELECT id FROM supplier_payments WHERE supplier_invoice_id = ?", (invoice_id,)
        )["id"]

        # Tableau de bord admin : carte, montant exact, lien.
        detail = body(self.admin.get("/factures-fournisseurs"))
        self.assertIn("Total à payer aux fournisseurs", detail)
        self.assertIn(format_money(40000, "XOF"), detail)
        self.assertIn("Montants dus à vos fournisseurs (hors dépenses simples enregistrées ailleurs dans Dépenses). Ces informations sont informatives : elles ne modifient pas la trésorerie automatiquement.", detail)
        dash = body(self.admin.get("/dashboard"))
        self.assertIn("À payer à vos fournisseurs", dash)
        self.assertIn(format_money(40000, "XOF"), dash)
        self.assertIn("Factures reçues non soldées", dash)
        self.assertIn("Voir les factures fournisseurs", dash)
        self.assertIn('href="/factures-fournisseurs"', dash)
        self.assertIn('href="/fournisseurs"', dash)

        # Agent : 403 sur toutes les routes GET/POST, rien sur le dashboard.
        get_paths = [
            "/fournisseurs",
            "/fournisseurs/nouveau",
            f"/fournisseurs/{supplier_id}",
            f"/fournisseurs/{supplier_id}/modifier",
            "/factures-fournisseurs",
            "/factures-fournisseurs/nouvelle",
            f"/factures-fournisseurs/{invoice_id}",
        ]
        for path in get_paths:
            self.assertEqual(self.agent.get(path).status_code, 403, path)
        post_cases = [
            ("/fournisseurs/nouveau", self._supplier_payload("Agent Interdit")),
            (f"/fournisseurs/{supplier_id}/modifier", self._supplier_payload("Agent Modif")),
            (f"/fournisseurs/{supplier_id}/toggle-actif", {}),
            (
                "/factures-fournisseurs/nouvelle",
                {
                    "supplier_id": str(supplier_id),
                    "supplier_invoice_number": "FA-AGENT",
                    "issue_date": self.today_iso,
                    "due_date": self.tomorrow_iso,
                    "amount": "1000",
                    "notes": "",
                },
            ),
            (f"/factures-fournisseurs/{invoice_id}/valider", {}),
            (f"/factures-fournisseurs/{invoice_id}/annuler", {}),
            (f"/factures-fournisseurs/{invoice_id}/supprimer", {}),
            (f"/factures-fournisseurs/{invoice_id}/paiements", {"amount": "1000", "payment_method": "Espèces", "payment_date": self.today_iso}),
            (f"/factures-fournisseurs/paiements/{payment_id}/supprimer", {}),
        ]
        for path, payload in post_cases:
            self.assertEqual(
                self.post(path, payload, client=self.agent).status_code, 403, path
            )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM suppliers WHERE company_id = ?", (self.company_a,))["n"],
            1,
        )
        self.assertEqual(
            self.query_one("SELECT amount_paid, status FROM supplier_invoices WHERE id = ?", (invoice_id,))["amount_paid"],
            10000,
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_payments WHERE supplier_invoice_id = ?", (invoice_id,))["n"],
            1,
        )
        agent_dash = body(self.agent.get("/dashboard"))
        self.assertNotIn("À payer à vos fournisseurs", agent_dash)
        self.assertNotIn(format_money(40000, "XOF"), agent_dash)
        self.assertNotIn("Voir les factures fournisseurs", agent_dash)
        self.assertNotIn('href="/fournisseurs"', agent_dash)
        self.assertNotIn('href="/factures-fournisseurs"', agent_dash)
        self.assertNotIn("FA-PERM", agent_dash)
        self.assertNotIn("Fournisseur Permissions", agent_dash)

        # Anonyme : GET -> /login?next=..., POST -> /login.
        anon = self.app.test_client()
        for path in (
            "/fournisseurs",
            "/fournisseurs/nouveau",
            f"/fournisseurs/{supplier_id}",
            "/factures-fournisseurs",
            "/factures-fournisseurs/nouvelle",
            f"/factures-fournisseurs/{invoice_id}",
        ):
            resp = anon.get(path)
            self.assertEqual(resp.status_code, 302, path)
            location = resp.headers["Location"]
            self.assertIn("/login", location)
            self.assertIn("next=", location)
        self.token(anon)
        for path, payload in (
            ("/fournisseurs/nouveau", self._supplier_payload("Anonyme")),
            (f"/fournisseurs/{supplier_id}/toggle-actif", {}),
            ("/factures-fournisseurs/nouvelle", {"supplier_id": str(supplier_id)}),
            (f"/factures-fournisseurs/{invoice_id}/valider", {}),
            (f"/factures-fournisseurs/{invoice_id}/paiements", {"amount": "1000"}),
        ):
            resp = self.post(path, payload, client=anon, follow_redirects=False)
            self.assertEqual(resp.status_code, 302, path)
            location = resp.headers["Location"]
            self.assertIn("/login", location)
            self.assertNotIn("next=", location)

        # CSRF obligatoire sur tous les POST.
        csrf_cases = [
            ("/fournisseurs/nouveau", self._supplier_payload("Sans CSRF")),
            (f"/fournisseurs/{supplier_id}/modifier", self._supplier_payload("Sans CSRF")),
            (f"/fournisseurs/{supplier_id}/toggle-actif", {}),
            (
                "/factures-fournisseurs/nouvelle",
                {
                    "supplier_id": str(supplier_id),
                    "supplier_invoice_number": "FA-CSRF",
                    "issue_date": self.today_iso,
                    "due_date": self.tomorrow_iso,
                    "amount": "1000",
                },
            ),
            (f"/factures-fournisseurs/{invoice_id}/valider", {}),
            (f"/factures-fournisseurs/{invoice_id}/annuler", {}),
            (f"/factures-fournisseurs/{invoice_id}/supprimer", {}),
            (f"/factures-fournisseurs/{invoice_id}/paiements", {"amount": "1000", "payment_method": "Espèces", "payment_date": self.today_iso}),
            (f"/factures-fournisseurs/paiements/{payment_id}/supprimer", {}),
        ]
        for path, payload in csrf_cases:
            resp = self.admin.post(path, data=payload)
            self.assertEqual(resp.status_code, 400, path)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM suppliers WHERE company_id = ?", (self.company_a,))["n"],
            1,
        )
        invoice = self.query_one("SELECT status, amount_paid FROM supplier_invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(invoice["status"], "partial")
        self.assertEqual(invoice["amount_paid"], 10000)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_invoices WHERE company_id = ?", (self.company_a,))["n"],
            1,
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_payments WHERE supplier_invoice_id = ?", (invoice_id,))["n"],
            1,
        )

    # ------------------------------------------------------------------
    # 3. Brouillon : création, exclusion des totaux, aucun effet collatéral
    # ------------------------------------------------------------------
    def test_draft_creation_excluded_from_totals_and_no_side_effects(self):
        before = self.snapshot()
        supplier_id = self.create_supplier("Fournisseur Brouillon")
        form_page = body(self.admin.get(f"/factures-fournisseurs/nouvelle?supplier_id={supplier_id}"))
        self.assertIn("Nouvelle facture fournisseur", form_page)
        self.assertIn("Fournisseur Brouillon", form_page)
        self.assertIn("Brouillon", form_page)
        self.assertIn("Aucune dépense, aucun stock et aucune facture client ne sont modifiés.", form_page)

        invoice_id = self.create_invoice_id(
            supplier_id,
            "FA-BROUILLON-01",
            "10000",
            due_date=self.tomorrow_iso,
            notes="Facture reçue au comptoir",
        )
        row = self.query_one("SELECT * FROM supplier_invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(row["company_id"], self.company_a)
        self.assertEqual(row["supplier_id"], supplier_id)
        self.assertEqual(row["supplier_invoice_number"], "FA-BROUILLON-01")
        self.assertEqual(row["issue_date"], self.today_iso)
        self.assertEqual(row["due_date"], self.tomorrow_iso)
        self.assertEqual(row["amount"], 10000)
        self.assertEqual(row["amount_paid"], 0)
        self.assertEqual(row["status"], "draft")
        self.assertEqual(row["notes"], "Facture reçue au comptoir")
        self.assertEqual(row["created_by"], self.admin_a_id)

        listing = body(self.admin.get("/factures-fournisseurs"))
        self.assertIn("FA-BROUILLON-01", listing)
        self.assertIn("Brouillon", listing)
        self.assertIn("Total à payer aux fournisseurs", listing)
        self.assertIn(format_money(0, "XOF"), listing)
        self.assertNotIn("En retard", listing)
        supplier_list = body(self.admin.get("/fournisseurs"))
        self.assertIn("Fournisseur Brouillon", supplier_list)
        self.assertIn(format_money(0, "XOF"), supplier_list)
        detail = body(self.admin.get(f"/factures-fournisseurs/{invoice_id}"))
        self.assertIn("FA-BROUILLON-01", detail)
        self.assertIn("Valider", detail)
        self.assertIn("Supprimer le brouillon", detail)

        logs = self.query_all(
            "SELECT action, entity, entity_id FROM activity_log WHERE entity = 'facture_fournisseur' "
            "AND entity_id = ? ORDER BY id",
            (invoice_id,),
        )
        self.assertEqual([(log["action"], log["entity_id"]) for log in logs], [("creation", invoice_id)])

        self.assertEqual(self.snapshot(), before)

    # ------------------------------------------------------------------
    # 4. Validation brouillon -> à payer, doublons et refus serveur
    # ------------------------------------------------------------------
    def test_validation_draft_to_open_duplicate_number_and_invalid_payloads(self):
        supplier_id = self.create_supplier("Fournisseur Validation")
        disabled_id = self.create_supplier("Fournisseur Désactivé")
        self.post(f"/fournisseurs/{disabled_id}/toggle-actif")
        foreign_id = self.create_supplier(
            "Fournisseur Étranger", client=self.admin_b, company_id=self.company_b
        )
        other_active_id = self.create_supplier("Fournisseur Autre")
        base = {
            "supplier_id": str(supplier_id),
            "supplier_invoice_number": "FA-VALID",
            "issue_date": self.today_iso,
            "due_date": self.tomorrow_iso,
            "amount": "15000",
            "notes": "",
        }
        invalid_cases = [
            ({"supplier_id": ""}, "Choisissez un fournisseur actif."),
            ({"supplier_id": str(foreign_id)}, "Choisissez un fournisseur actif."),
            ({"supplier_id": str(disabled_id)}, "Ce fournisseur est désactivé"),
            ({"due_date": self.yesterday_iso}, "doit être égale ou postérieure"),
            ({"amount": "0"}, "Montant invalide"),
            ({"amount": "-500"}, "Montant invalide"),
            ({"amount": "abc"}, "Montant invalide"),
            ({"amount": "10.5"}, "Montant invalide"),
            ({"supplier_invoice_number": ""}, "Le numéro de facture fournisseur est obligatoire."),
            ({"supplier_invoice_number": "X" * 81}, "80 caractères"),
            ({"notes": "N" * 501}, "500 caractères"),
            ({"issue_date": "2026-02-31"}, "Date de facture invalide"),
            ({"due_date": "27/12/2026"}, "Date d'échéance invalide"),
        ]
        for overrides, expected in invalid_cases:
            payload = dict(base)
            payload.update(overrides)
            resp = self.post("/factures-fournisseurs/nouvelle", payload)
            self.assertEqual(resp.status_code, 200)
            self.assertIn(expected, body(resp))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_invoices WHERE company_id = ?", (self.company_a,))["n"],
            0,
        )

        draft_id = self.create_invoice_id(
            supplier_id, "FA-VALID", "15000", due_date=self.tomorrow_iso
        )
        self.assertEqual(
            self.query_one("SELECT status FROM supplier_invoices WHERE id = ?", (draft_id,))["status"],
            "draft",
        )
        resp = self.validate_invoice(draft_id)
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT status, amount_paid FROM supplier_invoices WHERE id = ?", (draft_id,))
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["amount_paid"], 0)
        validation_logs = self.query_one(
            "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'facture_fournisseur' "
            "AND entity_id = ? AND action = 'validation'",
            (draft_id,),
        )["n"]
        self.assertEqual(validation_logs, 1)
        listing = body(self.admin.get("/factures-fournisseurs"))
        self.assertIn(format_money(15000, "XOF"), listing)
        self.assertIn("À payer", listing)

        # Double validation : aucun effet, aucun nouveau log.
        resp = self.validate_invoice(draft_id)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("n'est plus en brouillon", body(resp))
        self.assertEqual(
            self.query_one("SELECT status FROM supplier_invoices WHERE id = ?", (draft_id,))["status"],
            "open",
        )
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'facture_fournisseur' "
                "AND entity_id = ? AND action = 'validation'",
                (draft_id,),
            )["n"],
            1,
        )

        # Doublon même fournisseur refusé proprement (HTTP 200 + message, pas de 500).
        resp, duplicate_id = self.create_invoice(
            supplier_id, "FA-VALID", "20000", due_date=self.tomorrow_iso
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(duplicate_id)
        self.assertIn(
            "Cette facture est déjà enregistrée pour ce fournisseur", body(resp)
        )
        resp2, duplicate_id2 = self.create_invoice(
            supplier_id, "fa-valid", "20000", due_date=self.tomorrow_iso
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertIsNone(duplicate_id2)
        self.assertIn(
            "Cette facture est déjà enregistrée pour ce fournisseur", body(resp2)
        )
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM supplier_invoices WHERE company_id = ? AND supplier_id = ?",
                (self.company_a, supplier_id),
            )["n"],
            1,
        )

        # Même numéro pour un autre fournisseur : autorisé et validable.
        other_invoice_id = self.create_invoice_id(
            other_active_id, "FA-VALID", "20000", due_date=self.tomorrow_iso
        )
        self.validate_invoice(other_invoice_id)
        self.assertEqual(
            self.query_one("SELECT status FROM supplier_invoices WHERE id = ?", (other_invoice_id,))["status"],
            "open",
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_invoices WHERE company_id = ?", (self.company_a,))["n"],
            2,
        )

    # ------------------------------------------------------------------
    # 5. Paiements fournisseurs : partiel, complet, dépassement, suppression
    # ------------------------------------------------------------------
    def test_supplier_payments_partial_full_overpay_reject_and_delete_recalc(self):
        supplier_id = self.create_supplier("Fournisseur Paiements")
        draft_id = self.create_invoice_id(
            supplier_id, "FA-PAY-DRAFT", "5000", due_date=self.tomorrow_iso
        )
        resp = self.add_payment(draft_id, "1000")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("paiements ne sont acceptés", body(resp))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_payments WHERE supplier_invoice_id = ?", (draft_id,))["n"],
            0,
        )

        invoice_id = self.create_invoice_id(
            supplier_id, "FA-PAY-01", "10000", due_date=self.tomorrow_iso
        )
        self.validate_invoice(invoice_id)
        resp = self.add_payment(
            invoice_id, "4000", method="Virement", reference="VIR-001"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("partiellement payée", body(resp))
        invoice = self.query_one("SELECT * FROM supplier_invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(invoice["amount_paid"], 4000)
        self.assertEqual(invoice["status"], "partial")
        payment = self.query_one(
            "SELECT * FROM supplier_payments WHERE supplier_invoice_id = ? ORDER BY id",
            (invoice_id,),
        )
        self.assertEqual(payment["company_id"], self.company_a)
        self.assertEqual(payment["supplier_invoice_id"], invoice_id)
        self.assertEqual(payment["supplier_id"], supplier_id)
        self.assertEqual(payment["amount"], 4000)
        self.assertEqual(payment["payment_method"], "Virement")
        self.assertEqual(payment["payment_date"], self.today_iso)
        self.assertEqual(payment["reference"], "VIR-001")
        self.assertEqual(payment["created_by"], self.admin_a_id)
        first_payment_id = payment["id"]
        detail = body(self.admin.get(f"/factures-fournisseurs/{invoice_id}"))
        self.assertIn("VIR-001", detail)
        self.assertIn("Partiellement payée", detail)
        self.assertIn(format_money(6000, "XOF"), detail)
        for method in PAYMENT_METHODS:
            self.assertIn(method, detail)
        totals = body(self.admin.get("/factures-fournisseurs"))
        self.assertIn(format_money(6000, "XOF"), totals)

        # Dépassement refusé sans aucune modification.
        resp = self.add_payment(invoice_id, "7000")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("dépasse le reste à payer", body(resp))
        invoice = self.query_one("SELECT amount_paid, status FROM supplier_invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(invoice["amount_paid"], 4000)
        self.assertEqual(invoice["status"], "partial")
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_payments WHERE supplier_invoice_id = ?", (invoice_id,))["n"],
            1,
        )

        # Montants / moyen / référence invalides refusés.
        for payload, expected in (
            ({"amount": "0"}, "Montant de paiement invalide."),
            ({"amount": "-10"}, "Montant de paiement invalide."),
            ({"amount": "abc"}, "Montant de paiement invalide."),
            ({"payment_method": "Bitcoin"}, "moyen de paiement valide"),
            ({"reference": "R" * 101}, "100 caractères"),
        ):
            base = {
                "amount": "1000",
                "payment_method": "Espèces",
                "payment_date": self.today_iso,
                "reference": "OK",
            }
            base.update(payload)
            resp = self.post(f"/factures-fournisseurs/{invoice_id}/paiements", base)
            self.assertEqual(resp.status_code, 200)
            self.assertIn(expected, body(resp))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_payments WHERE supplier_invoice_id = ?", (invoice_id,))["n"],
            1,
        )

        # Solde complet -> payée.
        resp = self.add_payment(invoice_id, "6000", method="Wave", reference="WAVE-002")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("payée", body(resp))
        invoice = self.query_one("SELECT amount_paid, status FROM supplier_invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(invoice["amount_paid"], 10000)
        self.assertEqual(invoice["status"], "paid")
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_payments WHERE supplier_invoice_id = ?", (invoice_id,))["n"],
            2,
        )
        self.assertIn(format_money(0, "XOF"), body(self.admin.get("/factures-fournisseurs")))
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'facture_fournisseur' "
                "AND entity_id = ? AND action = 'paiement'",
                (invoice_id,),
            )["n"],
            2,
        )

        # Paiement refusé sur facture payée, annulée, ou brouillon.
        resp = self.add_payment(invoice_id, "100")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("paiements ne sont acceptés", body(resp))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_payments WHERE supplier_invoice_id = ?", (invoice_id,))["n"],
            2,
        )
        cancelled_id = self.create_invoice_id(
            supplier_id, "FA-PAY-CANCEL", "5000", due_date=self.tomorrow_iso
        )
        self.validate_invoice(cancelled_id)
        self.post(f"/factures-fournisseurs/{cancelled_id}/annuler")
        self.assertEqual(
            self.query_one("SELECT status FROM supplier_invoices WHERE id = ?", (cancelled_id,))["status"],
            "cancelled",
        )
        resp = self.add_payment(cancelled_id, "1000")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("paiements ne sont acceptés", body(resp))
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_payments WHERE supplier_invoice_id = ?", (cancelled_id,))["n"],
            0,
        )
        self.assertEqual(suppliers.recalculate_supplier_invoice_payments.__name__, "recalculate_supplier_invoice_payments")

        # Suppression admin des paiements : recalcul amount_paid et statut.
        second_payment_id = self.query_one(
            "SELECT id FROM supplier_payments WHERE supplier_invoice_id = ? ORDER BY id DESC LIMIT 1",
            (invoice_id,),
        )["id"]
        resp = self.post(f"/factures-fournisseurs/paiements/{first_payment_id}/supprimer")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("recalculée", body(resp))
        invoice = self.query_one("SELECT amount_paid, status FROM supplier_invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(invoice["amount_paid"], 6000)
        self.assertEqual(invoice["status"], "partial")
        self.assertIsNone(
            self.query_one("SELECT id FROM supplier_payments WHERE id = ?", (first_payment_id,))
        )
        resp = self.post(f"/factures-fournisseurs/paiements/{second_payment_id}/supprimer")
        self.assertEqual(resp.status_code, 200)
        invoice = self.query_one("SELECT amount_paid, status FROM supplier_invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(invoice["amount_paid"], 0)
        self.assertEqual(invoice["status"], "open")
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_payments WHERE supplier_invoice_id = ?", (invoice_id,))["n"],
            0,
        )
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'facture_fournisseur' "
                "AND entity_id = ? AND action = 'suppression_paiement'",
                (invoice_id,),
            )["n"],
            2,
        )
        self.assertEqual(self.post("/factures-fournisseurs/paiements/999999/supprimer").status_code, 404)

    # ------------------------------------------------------------------
    # 6. Annulation et suppression
    # ------------------------------------------------------------------
    def test_cancel_and_delete_rules(self):
        supplier_id = self.create_supplier("Fournisseur Annulation")

        # Brouillon : suppression autorisée.
        draft_id = self.create_invoice_id(
            supplier_id, "FA-DEL-DRAFT", "3000", due_date=self.tomorrow_iso
        )
        resp = self.post(f"/factures-fournisseurs/{draft_id}/supprimer")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(
            self.query_one("SELECT id FROM supplier_invoices WHERE id = ?", (draft_id,))
        )
        self.assertEqual(self.admin.get(f"/factures-fournisseurs/{draft_id}").status_code, 404)
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'facture_fournisseur' "
                "AND entity_id = ? AND action = 'suppression'",
                (draft_id,),
            )["n"],
            1,
        )

        # Brouillon avec paiement rattaché (données incohérentes) : suppression refusée.
        protected_draft = self.create_invoice_id(
            supplier_id, "FA-DEL-PROTECTED", "4000", due_date=self.tomorrow_iso
        )
        self.execute(
            "INSERT INTO supplier_payments (company_id, supplier_invoice_id, supplier_id, amount, "
            "payment_method, payment_date, reference, created_by) VALUES (?, ?, ?, 1000, 'Espèces', ?, '', ?)",
            (self.company_a, protected_draft, supplier_id, self.today_iso, self.admin_a_id),
        )
        resp = self.post(f"/factures-fournisseurs/{protected_draft}/supprimer")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("possède des paiements", body(resp))
        self.assertIsNotNone(
            self.query_one("SELECT id FROM supplier_invoices WHERE id = ?", (protected_draft,))
        )
        self.execute("DELETE FROM supplier_payments WHERE supplier_invoice_id = ?", (protected_draft,))
        self.assertEqual(
            self.post(f"/factures-fournisseurs/{protected_draft}/supprimer").status_code, 200
        )
        self.assertIsNone(
            self.query_one("SELECT id FROM supplier_invoices WHERE id = ?", (protected_draft,))
        )

        # Facture à payer non payée : annulation possible.
        open_id = self.create_invoice_id(
            supplier_id, "FA-CANCEL-OPEN", "8000", due_date=self.tomorrow_iso
        )
        self.validate_invoice(open_id)
        resp = self.post(f"/factures-fournisseurs/{open_id}/annuler")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("annulée", body(resp))
        open_inv = self.query_one("SELECT status, amount_paid FROM supplier_invoices WHERE id = ?", (open_id,))
        self.assertEqual(open_inv["status"], "cancelled")
        self.assertEqual(open_inv["amount_paid"], 0)
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'facture_fournisseur' "
                "AND entity_id = ? AND action = 'annulation'",
                (open_id,),
            )["n"],
            1,
        )
        self.assertIn("Annulée", body(self.admin.get(f"/factures-fournisseurs/{open_id}")))

        # Facture annulée : ni re-validation, ni nouvelle annulation, ni suppression, ni paiement.
        self.assertIn("n'est plus en brouillon", body(self.validate_invoice(open_id)))
        self.assertEqual(
            self.query_one("SELECT status FROM supplier_invoices WHERE id = ?", (open_id,))["status"],
            "cancelled",
        )
        self.assertIn("ne peut pas être annulée", body(self.post(f"/factures-fournisseurs/{open_id}/annuler")))
        self.assertIn("Seuls les brouillons peuvent être supprimés", body(self.post(f"/factures-fournisseurs/{open_id}/supprimer")))
        self.assertIn("paiements ne sont acceptés", body(self.add_payment(open_id, "1000")))
        self.assertIsNotNone(
            self.query_one("SELECT id FROM supplier_invoices WHERE id = ?", (open_id,))
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_payments WHERE supplier_invoice_id = ?", (open_id,))["n"],
            0,
        )

        # Facture partiellement payée : annulation et suppression refusées.
        partial_id = self.create_invoice_id(
            supplier_id, "FA-CANCEL-PARTIAL", "10000", due_date=self.tomorrow_iso
        )
        self.validate_invoice(partial_id)
        self.add_payment(partial_id, "3000")
        resp = self.post(f"/factures-fournisseurs/{partial_id}/annuler")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("supprimez-les d'abord", body(resp))
        partial = self.query_one("SELECT status, amount_paid FROM supplier_invoices WHERE id = ?", (partial_id,))
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["amount_paid"], 3000)
        self.assertIn("Seuls les brouillons peuvent être supprimés", body(self.post(f"/factures-fournisseurs/{partial_id}/supprimer")))
        self.assertEqual(
            self.query_one("SELECT status FROM supplier_invoices WHERE id = ?", (partial_id,))["status"],
            "partial",
        )

        # Facture payée : annulation et suppression refusées.
        paid_id = self.create_invoice_id(
            supplier_id, "FA-CANCEL-PAID", "5000", due_date=self.tomorrow_iso
        )
        self.validate_invoice(paid_id)
        self.add_payment(paid_id, "5000")
        self.assertIn("ne peut pas être annulée", body(self.post(f"/factures-fournisseurs/{paid_id}/annuler")))
        self.assertIn("Seuls les brouillons peuvent être supprimés", body(self.post(f"/factures-fournisseurs/{paid_id}/supprimer")))
        self.assertEqual(
            self.query_one("SELECT status FROM supplier_invoices WHERE id = ?", (paid_id,))["status"],
            "paid",
        )

    # ------------------------------------------------------------------
    # 7. Retard, totaux, filtres et restes dus par fournisseur
    # ------------------------------------------------------------------
    def test_overdue_totals_filters_labels_and_supplier_balance(self):
        s1 = self.create_supplier(
            "Fournisseur Alpha Un", phone="+221 70 111 11 11", tax_id="TAX-S1"
        )
        s2 = self.create_supplier(
            "Fournisseur Beta Deux", phone="+221 70 222 22 22", tax_id="TAX-S2"
        )
        issue_past = (self.today - timedelta(days=10)).isoformat()
        two_days_ago = (self.today - timedelta(days=2)).isoformat()

        open_overdue = self.create_invoice_id(
            s1, "FA-OPEN-OVERDUE", "30000", issue_date=issue_past, due_date=self.yesterday_iso
        )
        self.validate_invoice(open_overdue)

        open_today = self.create_invoice_id(
            s1, "FA-OPEN-TODAY", "20000", issue_date=self.today_iso, due_date=self.today_iso
        )
        self.validate_invoice(open_today)

        partial_future = self.create_invoice_id(
            s2, "FA-PARTIAL-FUTURE", "50000", issue_date=self.today_iso, due_date=self.tomorrow_iso
        )
        self.validate_invoice(partial_future)
        self.add_payment(partial_future, "10000")

        partial_overdue = self.create_invoice_id(
            s2, "FA-PARTIAL-OVERDUE", "40000", issue_date=issue_past, due_date=two_days_ago
        )
        self.validate_invoice(partial_overdue)
        self.add_payment(partial_overdue, "15000")

        # Brouillon / annulée / payée avec échéance passée : jamais dans les totaux ni le retard.
        self.create_invoice_id(
            s1, "FA-DRAFT-PAST", "99999", issue_date=issue_past, due_date=self.yesterday_iso
        )
        cancelled = self.create_invoice_id(
            s1, "FA-CANCELLED-PAST", "88888", issue_date=issue_past, due_date=self.yesterday_iso
        )
        self.validate_invoice(cancelled)
        self.post(f"/factures-fournisseurs/{cancelled}/annuler")
        paid = self.create_invoice_id(
            s2, "FA-PAID-PAST", "70000", issue_date=issue_past, due_date=self.yesterday_iso
        )
        self.validate_invoice(paid)
        self.add_payment(paid, "70000")

        page = body(self.admin.get("/factures-fournisseurs"))
        self.assertIn("Total à payer aux fournisseurs", page)
        self.assertIn("Dont en retard", page)
        self.assertIn(format_money(115000, "XOF"), page)
        self.assertIn(format_money(55000, "XOF"), page)
        self.assertIn(">4<", page)
        self.assertEqual(page.count(">En retard<"), 2)
        self.assertIn("Montants dus à vos fournisseurs (hors dépenses simples enregistrées ailleurs dans Dépenses). Ces informations sont informatives : elles ne modifient pas la trésorerie automatiquement.", page)
        for label in ("Brouillon", "À payer", "Partiellement payée", "Payée", "Annulée"):
            self.assertIn(label, page)

        # Les filtres ne changent pas les indicateurs globaux.
        open_page = body(self.admin.get("/factures-fournisseurs?status=open"))
        self.assertIn("FA-OPEN-OVERDUE", open_page)
        self.assertIn("FA-OPEN-TODAY", open_page)
        self.assertNotIn("FA-PARTIAL-FUTURE", open_page)
        self.assertNotIn("FA-DRAFT-PAST", open_page)
        self.assertIn(format_money(115000, "XOF"), open_page)
        self.assertIn(format_money(55000, "XOF"), open_page)
        self.assertIn(">4<", open_page)

        paid_page = body(self.admin.get("/factures-fournisseurs?status=paid"))
        self.assertIn("FA-PAID-PAST", paid_page)
        self.assertNotIn("FA-OPEN-OVERDUE", paid_page)
        self.assertIn(format_money(115000, "XOF"), paid_page)

        q_number = body(self.admin.get("/factures-fournisseurs?q=FA-PARTIAL-OVERDUE"))
        self.assertIn("FA-PARTIAL-OVERDUE", q_number)
        self.assertNotIn("FA-OPEN-TODAY", q_number)
        self.assertIn(format_money(115000, "XOF"), q_number)

        q_supplier = body(self.admin.get("/factures-fournisseurs?q=Fournisseur%20Beta"))
        self.assertIn("FA-PARTIAL-FUTURE", q_supplier)
        self.assertNotIn("FA-OPEN-TODAY", q_supplier)

        # Reste dû exact par fournisseur sur /fournisseurs.
        suppliers_page = body(self.admin.get("/fournisseurs"))
        row_s1 = suppliers_page.split(f'href="/fournisseurs/{s1}"')[1].split("</tr>")[0]
        row_s2 = suppliers_page.split(f'href="/fournisseurs/{s2}"')[1].split("</tr>")[0]
        self.assertIn(format_money(50000, "XOF"), row_s1)
        self.assertNotIn(format_money(65000, "XOF"), row_s1)
        self.assertIn(format_money(65000, "XOF"), row_s2)
        self.assertNotIn(format_money(50000, "XOF"), row_s2)
        self.assertIn("Actif", row_s1)

        search_phone = body(self.admin.get("/fournisseurs?q=70%20111"))
        self.assertIn("Fournisseur Alpha Un", search_phone)
        self.assertNotIn("Fournisseur Beta Deux", search_phone)
        search_tax = body(self.admin.get("/fournisseurs?q=TAX-S2"))
        self.assertIn("Fournisseur Beta Deux", search_tax)
        self.assertNotIn("Fournisseur Alpha Un", search_tax)

        # Page détail en retard.
        overdue_detail = body(self.admin.get(f"/factures-fournisseurs/{open_overdue}"))
        self.assertIn("est en retard", overdue_detail)
        self.assertIn("En retard", overdue_detail)

    # ------------------------------------------------------------------
    # 8. Isolation stricte entre entreprises
    # ------------------------------------------------------------------
    def test_company_isolation_totals_dashboard_and_cross_company_refusals(self):
        s_a = self.create_supplier("Fournisseur A Isolation")
        i_a = self.create_invoice_id(
            s_a, "FA-ISO-A", "40000", due_date=self.tomorrow_iso
        )
        self.validate_invoice(i_a)
        self.add_payment(i_a, "10000")
        p_a = self.query_one(
            "SELECT id FROM supplier_payments WHERE supplier_invoice_id = ?", (i_a,)
        )["id"]

        s_b = self.create_supplier(
            "Fournisseur B Isolation", client=self.admin_b, company_id=self.company_b
        )
        i_b = self.create_invoice_id(
            s_b,
            "FA-ISO-B",
            "60000",
            due_date=self.tomorrow_iso,
            client=self.admin_b,
            company_id=self.company_b,
        )
        resp = self.validate_invoice(i_b, client=self.admin_b)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT status FROM supplier_invoices WHERE id = ?", (i_b,))["status"],
            "open",
        )

        # Totaux et tableaux de bord séparés.
        page_a = body(self.admin.get("/factures-fournisseurs"))
        self.assertIn(format_money(30000, "XOF"), page_a)
        self.assertNotIn(format_money(60000, "XOF"), page_a)
        self.assertNotIn("FA-ISO-B", page_a)
        self.assertNotIn("Fournisseur B Isolation", page_a)
        page_b = body(self.admin_b.get("/factures-fournisseurs"))
        self.assertIn(format_money(60000, "XOF"), page_b)
        self.assertNotIn(format_money(30000, "XOF"), page_b)
        self.assertNotIn("FA-ISO-A", page_b)
        dash_a = body(self.admin.get("/dashboard"))
        self.assertIn(format_money(30000, "XOF"), dash_a)
        self.assertNotIn(format_money(60000, "XOF"), dash_a)
        dash_b = body(self.admin_b.get("/dashboard"))
        self.assertIn(format_money(60000, "XOF"), dash_b)
        self.assertNotIn(format_money(30000, "XOF"), dash_b)
        list_a = body(self.admin.get("/fournisseurs"))
        list_b = body(self.admin_b.get("/fournisseurs"))
        self.assertIn("Fournisseur A Isolation", list_a)
        self.assertNotIn("Fournisseur B Isolation", list_a)
        self.assertIn("Fournisseur B Isolation", list_b)
        self.assertNotIn("Fournisseur A Isolation", list_b)

        # Accès direct inter-entreprises : 404 et aucun effet.
        self.assertEqual(self.admin_b.get(f"/fournisseurs/{s_a}").status_code, 404)
        self.assertEqual(self.admin_b.get(f"/fournisseurs/{s_a}/modifier").status_code, 404)
        self.assertEqual(
            self.post(
                f"/fournisseurs/{s_a}/modifier",
                self._supplier_payload("Piraté B"),
                client=self.admin_b,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.post(f"/fournisseurs/{s_a}/toggle-actif", client=self.admin_b).status_code, 404
        )
        self.assertEqual(self.admin_b.get(f"/factures-fournisseurs/{i_a}").status_code, 404)
        for path, payload in (
            (f"/factures-fournisseurs/{i_a}/valider", {}),
            (f"/factures-fournisseurs/{i_a}/annuler", {}),
            (f"/factures-fournisseurs/{i_a}/supprimer", {}),
            (
                f"/factures-fournisseurs/{i_a}/paiements",
                {"amount": "1000", "payment_method": "Espèces", "payment_date": self.today_iso},
            ),
            (f"/factures-fournisseurs/paiements/{p_a}/supprimer", {}),
        ):
            self.assertEqual(
                self.post(path, payload, client=self.admin_b).status_code, 404, path
            )
        row_a = self.query_one("SELECT * FROM suppliers WHERE id = ?", (s_a,))
        self.assertEqual(row_a["name"], "Fournisseur A Isolation")
        self.assertEqual(row_a["is_active"], 1)
        inv_a = self.query_one("SELECT status, amount_paid FROM supplier_invoices WHERE id = ?", (i_a,))
        self.assertEqual(inv_a["status"], "partial")
        self.assertEqual(inv_a["amount_paid"], 10000)
        self.assertIsNotNone(
            self.query_one("SELECT id FROM supplier_payments WHERE id = ?", (p_a,))
        )

        # POST avec un supplier_id d'une autre entreprise refusé, aucune ligne créée.
        resp = self.post(
            "/factures-fournisseurs/nouvelle",
            {
                "supplier_id": str(s_b),
                "supplier_invoice_number": "FA-FORGED",
                "issue_date": self.today_iso,
                "due_date": self.tomorrow_iso,
                "amount": "5000",
                "notes": "",
                "company_id": str(self.company_b),
            },
            client=self.admin,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Choisissez un fournisseur actif.", body(resp))
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM supplier_invoices WHERE company_id = ? AND supplier_id = ?",
                (self.company_a, s_b),
            )["n"],
            0,
        )
        resp = self.post(
            "/factures-fournisseurs/nouvelle",
            {
                "supplier_id": str(s_a),
                "supplier_invoice_number": "FA-FORGED-B",
                "issue_date": self.today_iso,
                "due_date": self.tomorrow_iso,
                "amount": "5000",
                "notes": "",
                "company_id": str(self.company_a),
            },
            client=self.admin_b,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Choisissez un fournisseur actif.", body(resp))
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM supplier_invoices WHERE company_id = ? AND supplier_id = ?",
                (self.company_b, s_a),
            )["n"],
            0,
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_invoices WHERE company_id = ?", (self.company_a,))["n"],
            1,
        )
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM supplier_invoices WHERE company_id = ?", (self.company_b,))["n"],
            1,
        )

    # ------------------------------------------------------------------
    # 9. Invariants inter-modules : aucune table métier existante modifiée
    # ------------------------------------------------------------------
    def test_no_effect_on_clients_invoices_payments_stock_and_expenses(self):
        resp = self.post(
            "/clients/nouveau", {"name": "Client Témoin Fournisseur", "email": "client@test.local"}
        )
        self.assertEqual(resp.status_code, 200)
        client_id = self.query_one("SELECT id FROM clients WHERE name = 'Client Témoin Fournisseur'")["id"]
        resp = self.post(
            "/produits/nouveau",
            {
                "name": "Produit Témoin Fournisseur",
                "sku": "SKU-SUP",
                "category": "Divers",
                "unit": "pièce",
                "description": "Produit de test",
                "price": "1000",
                "cost": "500",
                "stock": "10",
                "stock_alert": "2",
                "is_active": "1",
            },
        )
        self.assertEqual(resp.status_code, 200)
        product_id = self.query_one(
            "SELECT id FROM products WHERE name = 'Produit Témoin Fournisseur'"
        )["id"]
        resp = self.post(
            "/factures/nouvelle",
            {
                "client_id": str(client_id),
                "issue_date": self.today_iso,
                "due_date": (self.today + timedelta(days=10)).isoformat(),
                "notes": "",
                "discount": "0",
                "tax_rate": "0",
                "currency_code": "XOF",
                "product_id": [str(product_id)],
                "description": ["Produit Témoin Fournisseur"],
                "quantity": ["2"],
                "unit_price": ["1000"],
            },
        )
        self.assertEqual(resp.status_code, 200)
        invoice_id = self.query_one("SELECT id FROM invoices ORDER BY id DESC LIMIT 1")["id"]
        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertEqual(resp.status_code, 200)
        resp = self.post(
            f"/factures/{invoice_id}/paiements",
            {
                "amount": "700",
                "method": "Wave",
                "reference": "WAVE-CLIENT",
                "paid_at": self.today_iso,
                "idempotency_key": secrets.token_urlsafe(24),
            },
        )
        self.assertEqual(resp.status_code, 200)
        resp = self.post(
            "/depenses/nouvelle",
            {
                "label": "Dépense Témoin Fournisseur",
                "category": "autre",
                "expense_date": self.today_iso,
                "amount": "2500",
                "payment_method": "Espèces",
                "reference": "DEP-SUP",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self.snapshot()["expenses"])
        self.assertTrue(self.snapshot()["payments"])
        self.assertTrue(self.snapshot()["invoice_items"])
        before = self.snapshot()

        supplier_id = self.create_supplier("Fournisseur Invariants", phone="+221 77 999 99 99")
        draft_id = self.create_invoice_id(
            supplier_id, "FA-INV-DRAFT", "2000", due_date=self.tomorrow_iso
        )
        self.assertEqual(self.post(f"/factures-fournisseurs/{draft_id}/supprimer").status_code, 200)
        inv_id = self.create_invoice_id(
            supplier_id, "FA-INV-01", "12000", due_date=self.tomorrow_iso
        )
        self.validate_invoice(inv_id)
        self.add_payment(inv_id, "5000")
        self.add_payment(inv_id, "7000")
        payment_ids = [
            row["id"]
            for row in self.query_all(
                "SELECT id FROM supplier_payments WHERE supplier_invoice_id = ? ORDER BY id",
                (inv_id,),
            )
        ]
        self.assertEqual(len(payment_ids), 2)
        self.assertEqual(
            self.post(f"/factures-fournisseurs/paiements/{payment_ids[0]}/supprimer").status_code,
            200,
        )
        self.add_payment(inv_id, "5000")
        other_id = self.create_invoice_id(
            supplier_id, "FA-INV-CANCEL", "3000", due_date=self.tomorrow_iso
        )
        self.validate_invoice(other_id)
        self.assertEqual(
            self.post(f"/factures-fournisseurs/{other_id}/annuler").status_code, 200
        )
        self.assertEqual(
            self.post(f"/fournisseurs/{supplier_id}/toggle-actif").status_code, 200
        )
        self.assertEqual(
            self.post(f"/fournisseurs/{supplier_id}/toggle-actif").status_code, 200
        )
        self.assertEqual(self.snapshot(), before)

    # ------------------------------------------------------------------
    # 10. Devise de base dynamique (montants en unités mineures)
    # ------------------------------------------------------------------
    def test_base_currency_decimals_are_dynamic(self):
        _, company_eur = self._create_extra_admin(
            "admin-eur@faktupro.test", "Entreprise Euro", "EUR"
        )
        admin_eur = self._login("admin-eur@faktupro.test")
        supplier_eur = self.create_supplier(
            "Fournisseur Europe",
            client=admin_eur,
            company_id=company_eur,
            email="contact@europe.test",
        )
        invoice_id = self.create_invoice_id(
            supplier_eur,
            "FA-EUR-01",
            "10.50",
            due_date=self.tomorrow_iso,
            client=admin_eur,
            company_id=company_eur,
        )
        row = self.query_one("SELECT * FROM supplier_invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(row["amount"], 1050)
        self.assertEqual(row["amount_paid"], 0)
        listing = body(admin_eur.get("/factures-fournisseurs"))
        self.assertIn(format_money(1050, "EUR"), listing)
        self.assertNotIn("FCFA", listing)
        form_page = body(admin_eur.get("/factures-fournisseurs/nouvelle"))
        self.assertIn("EUR", form_page)
        invalid_resp, invalid_id = self.create_invoice(
            supplier_eur, "FA-EUR-BAD", "10.123", due_date=self.tomorrow_iso,
            client=admin_eur, company_id=company_eur,
        )
        self.assertEqual(invalid_resp.status_code, 200)
        self.assertIsNone(invalid_id)
        self.assertIn("Montant invalide", body(invalid_resp))
        self.validate_invoice(invoice_id, client=admin_eur)
        self.add_payment(invoice_id, "5.25", client=admin_eur)
        row = self.query_one("SELECT amount_paid, status FROM supplier_invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(row["amount_paid"], 525)
        self.assertEqual(row["status"], "partial")
        dash_eur = body(admin_eur.get("/dashboard"))
        self.assertIn(format_money(525, "EUR"), dash_eur)
        self.assertNotIn("FCFA", dash_eur)

    # ------------------------------------------------------------------
    # 11. Sauvegardes : ancien payload sans les tables et payload récent
    # ------------------------------------------------------------------
    def test_backup_payloads_old_and_new_restore_without_keyerror(self):
        for table in ("suppliers", "supplier_invoices", "supplier_payments"):
            self.assertEqual(backups.PG_TABLES.count(table), 1)
            self.assertIn(table, backups.PG_TABLES_WITH_ID)
            self.assertNotIn(table, backups.PG_REQUIRED_TABLES)
        ordered = [
            backups.PG_TABLES.index("suppliers"),
            backups.PG_TABLES.index("supplier_invoices"),
            backups.PG_TABLES.index("supplier_payments"),
        ]
        self.assertEqual(ordered, sorted(ordered))
        self.assertLess(backups.PG_TABLES.index("suppliers"), backups.PG_TABLES.index("supplier_payments"))

        class FakeDescription:
            def __init__(self, name):
                self.name = name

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
            sql for kind, sql, _ in old_statements if kind == "execute" and sql.startswith("TRUNCATE ")
        )
        for table in ("suppliers", "supplier_invoices", "supplier_payments"):
            self.assertIn(f'"{table}"', truncate_sql)
        old_insert_tables = [
            sql.split('"')[1]
            for kind, sql, _ in old_statements
            if kind == "executemany" and sql.startswith('INSERT INTO "')
        ]
        self.assertEqual(old_insert_tables, ["users", "companies", "schema_migrations"])
        self.assertFalse(
            any(
                "pg_get_serial_sequence('suppliers'" in sql
                or "pg_get_serial_sequence('supplier_invoices'" in sql
                or "pg_get_serial_sequence('supplier_payments'" in sql
                for kind, sql, _ in old_statements
                if kind == "execute"
            )
        )
        self.assertTrue(any(kind == "commit" for kind, _, _ in old_statements))

        supplier_columns = [
            "id", "company_id", "name", "contact_name", "phone", "email",
            "address", "tax_id", "notes", "is_active", "created_at", "updated_at",
        ]
        supplier_row = [
            1, 1, "Fournisseur Sauvegarde", "", "", "", "", "", "", 1,
            "2026-12-27 10:00:00", "2026-12-27 10:00:00",
        ]
        invoice_columns = [
            "id", "company_id", "supplier_id", "supplier_invoice_number", "issue_date",
            "due_date", "amount", "amount_paid", "status", "notes", "created_by",
            "created_at", "updated_at",
        ]
        invoice_row = [
            1, 1, 1, "FA-SAVE", "2026-12-27", "2027-01-05", 10000, 2000, "partial",
            "", 1, "2026-12-27 10:00:00", "2026-12-27 10:00:00",
        ]
        payment_columns = [
            "id", "company_id", "supplier_invoice_id", "supplier_id", "amount",
            "payment_method", "payment_date", "reference", "created_by", "created_at",
        ]
        payment_row = [
            1, 1, 1, 1, 2000, "Espèces", "2026-12-27", "REC-1", 1, "2026-12-27 10:00:00",
        ]
        new_payload = {
            "format": "faktupro-pg-v1",
            "created_at": "2026-12-27T10:00:00+00:00",
            "tables": {
                "users": {"columns": ["id", "name"], "rows": [[1, "Admin"]]},
                "companies": {"columns": ["id", "name"], "rows": [[1, "Mon Entreprise"]]},
                "invoices": {"columns": ["id"], "rows": []},
                "suppliers": {"columns": supplier_columns, "rows": [supplier_row]},
                "supplier_invoices": {"columns": invoice_columns, "rows": [invoice_row]},
                "supplier_payments": {"columns": payment_columns, "rows": [payment_row]},
                "schema_migrations": {"columns": ["version"], "rows": [[2]]},
            },
        }
        new_raw = json.dumps(new_payload).encode("utf-8")
        new_payload_valid = backups._validate_pg_payload(new_raw)
        new_statements = run_restore(new_payload_valid)
        new_truncate = next(
            sql for kind, sql, _ in new_statements if kind == "execute" and sql.startswith("TRUNCATE ")
        )
        for table in ("suppliers", "supplier_invoices", "supplier_payments"):
            self.assertIn(f'"{table}"', new_truncate)
        expected = {
            "suppliers": (supplier_columns, [supplier_row]),
            "supplier_invoices": (invoice_columns, [invoice_row]),
            "supplier_payments": (payment_columns, [payment_row]),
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
        # Aucune sauvegarde réelle n'est écrite dans instance/backups par ce test.
        self.assertFalse(os.path.exists(self.backup_dir))

    # ------------------------------------------------------------------
    # 12. Migration ancienne base + idempotence + listes de migration
    # ------------------------------------------------------------------
    def test_migration_from_head_schema_idempotent_and_migration_lists(self):
        result = subprocess.run(
            ["git", "-C", str(ROOT), "show", "HEAD:faktupro/schema.sql"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        old_schema = result.stdout
        # Si HEAD contient déjà le lot Fournisseurs (commit local), on retire son bloc
        # pour simuler l'ancienne base et vérifier la migration.
        old_schema = re.sub(
            r"\nCREATE TABLE IF NOT EXISTS suppliers \([\s\S]*?"
            r"CREATE INDEX IF NOT EXISTS idx_supplier_payments_company_supplier_date\s+"
            r"ON supplier_payments\(company_id, supplier_id, payment_date\);",
            "",
            old_schema,
        )
        self.assertNotIn("CREATE TABLE IF NOT EXISTS suppliers", old_schema)
        legacy_path = os.path.join(self._tmp.name, "legacy_schema.sqlite")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.executescript("BEGIN;\n" + old_schema + "\nCOMMIT;")
            conn.execute(
                "INSERT INTO companies (name, slug, base_currency) VALUES ('Ancienne SARL', 'ancienne', 'XOF')"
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
            for table in ("suppliers", "supplier_invoices", "supplier_payments"):
                self.assertIn(table, tables)
            indexes = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                ).fetchall()
            }
            for index in (
                "idx_suppliers_company",
                "idx_supplier_invoices_company_supplier",
                "idx_supplier_invoices_company_status_due",
                "idx_supplier_payments_company_invoice",
                "idx_supplier_payments_company_supplier_date",
            ):
                self.assertIn(index, indexes)
            supplier_columns = [
                row["name"] for row in conn.execute("PRAGMA table_info(suppliers)").fetchall()
            ]
            self.assertEqual(
                supplier_columns,
                [
                    "id", "company_id", "name", "contact_name", "phone", "email",
                    "address", "tax_id", "notes", "is_active", "created_at", "updated_at",
                ],
            )
            invoice_columns = [
                row["name"] for row in conn.execute("PRAGMA table_info(supplier_invoices)").fetchall()
            ]
            self.assertEqual(
                invoice_columns,
                [
                    "id", "company_id", "supplier_id", "supplier_invoice_number",
                    "issue_date", "due_date", "amount", "amount_paid", "status",
                    "notes", "created_by", "created_at", "updated_at",
                ],
            )
            payment_columns = [
                row["name"] for row in conn.execute("PRAGMA table_info(supplier_payments)").fetchall()
            ]
            self.assertEqual(
                payment_columns,
                [
                    "id", "company_id", "supplier_invoice_id", "supplier_id", "amount",
                    "payment_method", "payment_date", "reference", "created_by",
                    "created_at",
                ],
            )
            invoice_ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'supplier_invoices'"
            ).fetchone()["sql"]
            self.assertIn("CHECK (status IN ('draft', 'open', 'partial', 'paid', 'cancelled'))", invoice_ddl)
            self.assertIn("CHECK (amount > 0)", invoice_ddl)
            payment_ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'supplier_payments'"
            ).fetchone()["sql"]
            self.assertIn("CHECK (amount > 0)", payment_ddl)
            supplier_ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'suppliers'"
            ).fetchone()["sql"]
            self.assertIn("is_active INTEGER NOT NULL DEFAULT 1", supplier_ddl)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM companies WHERE slug = 'ancienne'").fetchone()[0],
                1,
            )
            company_id = conn.execute(
                "SELECT id FROM companies WHERE slug = 'ancienne'"
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO suppliers (company_id, name) VALUES (?, 'Conservé')",
                (company_id,),
            )
            conn.commit()
        finally:
            conn.close()

        # Second passage : idempotence et données conservées.
        init_db(legacy_path)
        conn = sqlite3.connect(legacy_path)
        try:
            self.assertEqual(
                conn.execute("SELECT name FROM suppliers WHERE name = 'Conservé'").fetchone()[0],
                "Conservé",
            )
        finally:
            conn.close()

        # _ensure_columns recrée aussi les tables absentes (2x).
        conn = sqlite3.connect(legacy_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("DROP TABLE supplier_payments")
            conn.execute("DROP TABLE supplier_invoices")
            conn.execute("DROP TABLE suppliers")
            conn.commit()
            db_module._ensure_columns(conn)
            db_module._ensure_columns(conn)
            conn.commit()
            for table in ("suppliers", "supplier_invoices", "supplier_payments"):
                self.assertIsNotNone(
                    conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (table,),
                    ).fetchone()
                )
            for index in (
                "idx_suppliers_company",
                "idx_supplier_invoices_company_supplier",
                "idx_supplier_invoices_company_status_due",
                "idx_supplier_payments_company_invoice",
                "idx_supplier_payments_company_supplier_date",
            ):
                self.assertIsNotNone(
                    conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index' AND name = ?",
                        (index,),
                    ).fetchone()
                )
        finally:
            conn.close()

        # _ensure_columns_postgres contient les 3 tables + index (sans connexion réelle).
        class Recorder:
            def __init__(self):
                self.sql = []

            def execute(self, sql, params=None):
                self.sql.append(sql)

        recorder = Recorder()
        db_module._ensure_columns_postgres(recorder)
        joined = "\n".join(recorder.sql)
        for table in ("suppliers", "supplier_invoices", "supplier_payments"):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table}", joined)
        for index in (
            "idx_suppliers_company",
            "idx_supplier_invoices_company_supplier",
            "idx_supplier_invoices_company_status_due",
            "idx_supplier_payments_company_invoice",
            "idx_supplier_payments_company_supplier_date",
        ):
            self.assertIn(index, joined)
        self.assertIn("faktupro_utc_now()", joined)
        self.assertIn("BIGSERIAL", joined)
        self.assertIn("BIGINT", joined)

        # Schéma PostgreSQL, listes de sauvegarde et outil de migration.
        pg_schema = (ROOT / "faktupro" / "schema_postgres.sql").read_text(encoding="utf-8")
        for table in ("suppliers", "supplier_invoices", "supplier_payments"):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table}", pg_schema)
            self.assertIn(table, db_module.PG_TABLES_WITH_ID)
            self.assertIn(table, migrate_tool.TABLES)
            self.assertIn(table, migrate_tool.TABLES_WITH_ID)
        self.assertIn("CHECK (status IN ('draft', 'open', 'partial', 'paid', 'cancelled'))", pg_schema)
        pg_order = [
            migrate_tool.TABLES.index("suppliers"),
            migrate_tool.TABLES.index("supplier_invoices"),
            migrate_tool.TABLES.index("supplier_payments"),
        ]
        self.assertEqual(pg_order, sorted(pg_order))
        self.assertIn("idx_suppliers_company", pg_schema)
        self.assertIn("idx_supplier_invoices_company_status_due", pg_schema)
        self.assertIn("idx_supplier_payments_company_supplier_date", pg_schema)


if __name__ == "__main__":
    unittest.main()
