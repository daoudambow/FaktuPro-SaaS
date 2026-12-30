"""Tests SaaS : isolation multi-entreprises, multidevises, abonnements et plateforme."""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from invite_helper import add_member  # noqa: E402
from faktupro import create_app, invoices, reminders  # noqa: E402
from faktupro.backups import create_backup  # noqa: E402
from faktupro.emails import absolute_url  # noqa: E402
from faktupro.db import get_db, init_db  # noqa: E402
from faktupro.utils import PAYMENT_METHODS  # noqa: E402
from tools.test_restauration import drill  # noqa: E402
from faktupro.tokens import create_invitation  # noqa: E402


class SaaSTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_saas.sqlite")
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.db_path,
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

    def tearDown(self):
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def token(self) -> str:
        with self.client.session_transaction() as sess:
            token = sess.get("_csrf")
            if not token:
                token = secrets.token_urlsafe(32)
                sess["_csrf"] = token
            return token

    def get(self, path, **kwargs):
        return self.client.get(path, **kwargs)

    def post(self, path, data=None, follow_redirects=True, **kwargs):
        payload = dict(data or {})
        payload.setdefault("csrf_token", self.token())
        return self.client.post(path, data=payload, follow_redirects=follow_redirects, **kwargs)

    def post_forged_host(self, path, data=None, host="pirate.test", follow_redirects=True):
        """Envoie une requête avec un en-tête Host forgé tout en gardant la session."""
        payload = dict(data or {})
        payload.setdefault("csrf_token", self.token())
        cookie = self.client.get_cookie("faktupro_session")
        if cookie:
            self.client.set_cookie("faktupro_session", cookie.value, domain=host)
        return self.client.post(
            path, data=payload, headers={"Host": host}, follow_redirects=follow_redirects
        )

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

    def setup_admin(self, name="Awa Ndiaye", email="admin@faktupro.test", password="AdminPass123"):
        self.client.get("/setup")
        resp = self.post(
            "/setup",
            {
                "name": name,
                "email": email,
                "company_name": "Mon Entreprise",
                "country": "Sénégal",
                "base_currency": "XOF",
                "password": password,
                "confirm_password": password,
            },
        )
        self.assertEqual(resp.status_code, 200)
        return resp

    def login(self, email="admin@faktupro.test", password="AdminPass123"):
        self.client.get("/login")
        return self.post("/login", {"email": email, "password": password})

    def logout(self):
        return self.post("/logout")

    def create_platform_admin(self, email="plateforme@faktupro.test", password="PlateformePass123"):
        runner = self.app.test_cli_runner()
        result = runner.invoke(
            args=[
                "create-platform-admin",
                "--name", "Equipe Plateforme",
                "--email", email,
                "--password", password,
            ]
        )
        self.assertEqual(result.exit_code, 0, result.output)
        return email, password

    add_member = add_member

    def company_id(self, name="Mon Entreprise"):
        row = self.query_one("SELECT id FROM companies WHERE name = ? ORDER BY id DESC", (name,))
        self.assertIsNotNone(row, f"Entreprise introuvable : {name}")
        return row["id"]

    def current_company_id(self):
        with self.client.session_transaction() as sess:
            return sess.get("company_id")

    def create_client(self, name="Client Test", **extra):
        data = {
            "name": name, "company": "", "email": "", "phone": "",
            "address": "", "city": "", "ninea": "", "notes": "",
        }
        data.update(extra)
        resp = self.post("/clients/nouveau", data)
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT id FROM clients WHERE name = ? ORDER BY id DESC", (name,))
        self.assertIsNotNone(row, "Le client n'a pas été créé")
        return row["id"]

    def create_invoice(
        self,
        client_id,
        currency_code="XOF",
        unit_price="1000",
        quantity="1",
        tax_rate="0",
        discount="0",
        description="Prestation",
        product_id="",
    ):
        resp = self.post(
            "/factures/nouvelle",
            {
                "client_id": str(client_id),
                "issue_date": self.today_iso,
                "due_date": self.due_iso,
                "notes": "",
                "discount": discount,
                "tax_rate": tax_rate,
                "currency_code": currency_code,
                "product_id": [product_id],
                "description": [description],
                "quantity": [quantity],
                "unit_price": [unit_price],
            },
        )
        return resp

    # ------------------------------------------------------------------
    # Page publique et inscription SaaS
    # ------------------------------------------------------------------
    def test_plan_seed_propagates_new_grid_to_existing_database(self):
        self.setup_admin()
        self.execute(
            "UPDATE plans SET name = 'Ancien', price_monthly = 1, price_yearly = 1 "
            "WHERE code = 'starter'"
        )
        init_db(self.db_path)
        rows = {row["code"]: row for row in self.query_all("SELECT * FROM plans")}
        expected = {
            "starter": ("Essentiel", 4500, 45000),
            "professional": ("Pro / Commerce", 9500, 95000),
            "business": ("Entreprise", 19000, 190000),
        }
        for code, (name, monthly, yearly) in expected.items():
            self.assertEqual(rows[code]["name"], name)
            self.assertEqual(rows[code]["price_monthly"], monthly)
            self.assertEqual(rows[code]["price_yearly"], yearly)

    def test_public_landing_plans_and_registration_page(self):
        self.setup_admin()
        self.logout()
        resp = self.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Facturez, encaissez et pilotez", html)
        for plan in ("Essentiel", "Pro / Commerce", "Entreprise"):
            self.assertIn(plan, html)
        self.assertEqual(self.get("/inscription").status_code, 200)
        self.assertEqual(self.get("/sante").status_code, 200)

    def test_registration_creates_company_trial_and_verification_email(self):
        self.setup_admin()
        self.logout()
        resp = self.post(
            "/inscription",
            {
                "name": "Moussa Diop",
                "email": "moussa@example.test",
                "company_name": "Sahel Conseil",
                "legal_form": "SARL",
                "country": "Sénégal",
                "base_currency": "EUR",
                "password": "MoussaPass123",
                "confirm_password": "MoussaPass123",
            },
        )
        self.assertEqual(resp.status_code, 200)
        user = self.query_one("SELECT * FROM users WHERE email = ?", ("moussa@example.test",))
        self.assertIsNotNone(user)
        self.assertEqual(int(user["is_superadmin"]), 0)
        company = self.query_one("SELECT * FROM companies WHERE owner_user_id = ?", (user["id"],))
        self.assertIsNotNone(company)
        self.assertEqual(company["base_currency"], "EUR")
        membership = self.query_one(
            "SELECT * FROM memberships WHERE user_id = ? AND company_id = ?", (user["id"], company["id"])
        )
        self.assertEqual(membership["role"], "admin")
        sub = self.query_one("SELECT * FROM subscriptions WHERE company_id = ?", (company["id"],))
        self.assertEqual(sub["plan_code"], "professional")
        self.assertEqual(sub["status"], "trialing")
        self.assertIsNotNone(sub["trial_ends_at"])

        outbox = self.query_one(
            "SELECT * FROM email_outbox WHERE to_email = ? ORDER BY id DESC", ("moussa@example.test",)
        )
        self.assertIsNotNone(outbox)
        match = re.search(r"/verifier-email/([A-Za-z0-9_\-]+)", outbox["body"])
        self.assertIsNotNone(match, "Le lien de vérification est absent de l'e-mail")
        verify = self.get(f"/verifier-email/{match.group(1)}", follow_redirects=True)
        self.assertEqual(verify.status_code, 200)
        verified = self.query_one("SELECT email_verified_at FROM users WHERE id = ?", (user["id"],))
        self.assertIsNotNone(verified["email_verified_at"])

    # ------------------------------------------------------------------
    # Isolation multi-entreprises
    # ------------------------------------------------------------------
    def test_company_isolation_clients_and_invoices(self):
        self.setup_admin()
        first_company = self.company_id("Mon Entreprise")
        client_id = self.create_client("Client Alpha")
        invoice_resp = self.create_invoice(client_id, description="Prestation Alpha")
        self.assertEqual(invoice_resp.status_code, 200)
        invoice = self.query_one("SELECT * FROM invoices WHERE company_id = ? ORDER BY id DESC", (first_company,))
        self.assertIsNotNone(invoice)
        invoice_id = invoice["id"]

        resp = self.post(
            "/entreprises/nouvelle",
            {"name": "Beta SARL", "legal_form": "SARL", "country": "Côte d'Ivoire", "base_currency": "XOF"},
        )
        self.assertEqual(resp.status_code, 200)
        second_company = self.company_id("Beta SARL")
        self.assertNotEqual(first_company, second_company)
        self.assertEqual(self.current_company_id(), second_company)

        clients_html = self.get("/clients").get_data(as_text=True)
        self.assertNotIn("Client Alpha", clients_html)
        self.assertEqual(self.get(f"/clients/{client_id}").status_code, 404)
        self.assertEqual(self.get(f"/factures/{invoice_id}").status_code, 404)
        self.assertEqual(self.get(f"/factures/{invoice_id}/impression").status_code, 404)

        # Une facture ne peut pas référencer un client d'une autre entreprise.
        resp = self.create_invoice(client_id, description="Tentative croisée")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Client introuvable", resp.get_data(as_text=True))
        count = self.query_one("SELECT COUNT(*) AS n FROM invoices WHERE company_id = ?", (second_company,))
        self.assertEqual(count["n"], 0)

        # Bascule vers la première entreprise : les données redeviennent visibles.
        resp = self.post(f"/entreprises/{first_company}/selectionner")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Client Alpha", self.get("/clients").get_data(as_text=True))
        self.assertEqual(self.get(f"/factures/{invoice_id}").status_code, 200)

    def test_cannot_select_company_without_membership(self):
        self.setup_admin()
        self.execute("INSERT INTO companies (name, slug, base_currency) VALUES ('Foreign', 'foreign-test', 'XOF')")
        foreign = self.query_one("SELECT id FROM companies WHERE slug = 'foreign-test'")
        self.assertIsNotNone(foreign)
        resp = self.post(f"/entreprises/{foreign['id']}/selectionner")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("pas accès à cette entreprise", resp.get_data(as_text=True))
        self.assertNotEqual(self.current_company_id(), foreign["id"])

    # ------------------------------------------------------------------
    # Multidevises
    # ------------------------------------------------------------------
    def test_multicurrency_invoice_payment_and_dashboard_conversion(self):
        self.setup_admin()
        cid = self.company_id()
        client_id = self.create_client("Client Euro")

        resp = self.post("/admin/devises", {"currency_code": "EUR", "rate_to_base": "655.957"})
        self.assertEqual(resp.status_code, 200)
        currency = self.query_one(
            "SELECT * FROM company_currencies WHERE company_id = ? AND currency_code = 'EUR'", (cid,)
        )
        self.assertIsNotNone(currency)
        self.assertAlmostEqual(float(currency["rate_to_base"]), 655.957, places=3)

        settings_html = self.get("/admin/parametres").get_data(as_text=True)
        self.assertIn('id="devises"', settings_html)
        self.assertIn("EUR", settings_html)

        resp = self.create_invoice(client_id, currency_code="EUR", unit_price="10.00", description="Conseil")
        self.assertEqual(resp.status_code, 200)
        invoice = self.query_one("SELECT * FROM invoices WHERE company_id = ? ORDER BY id DESC", (cid,))
        self.assertIsNotNone(invoice)
        self.assertEqual(invoice["currency_code"], "EUR")
        self.assertEqual(invoice["total"], 1000)
        self.assertAlmostEqual(float(invoice["exchange_rate"]), 655.957, places=3)

        detail = self.get(f"/factures/{invoice['id']}").get_data(as_text=True)
        self.assertIn("10,00 €", detail)
        self.assertIn("EUR", detail)

        # Validation puis paiement partiel dans la devise de la facture.
        self.post(f"/factures/{invoice['id']}/valider")
        pay = self.post(
            f"/factures/{invoice['id']}/paiements",
            {
                "amount": "4.00",
                "method": "Virement",
                "reference": "VIR-EUR-1",
                "paid_at": self.today_iso,
                "idempotency_key": secrets.token_urlsafe(24),
            },
        )
        self.assertEqual(pay.status_code, 200)
        paid = self.query_one("SELECT amount_paid, status FROM invoices WHERE id = ?", (invoice["id"],))
        self.assertEqual(paid["amount_paid"], 400)
        self.assertEqual(paid["status"], "partial")

        dashboard = self.get("/dashboard").get_data(as_text=True)
        # 10 EUR × 655,957 = 6 559,57 XOF, arrondi à 6 560 FCFA.
        self.assertIn("6 560 FCFA", dashboard)
        self.assertIn("2 624 FCFA", dashboard)  # 4 EUR encaissés

        printed = self.get(f"/factures/{invoice['id']}/impression").get_data(as_text=True)
        self.assertIn("dix euros", printed)
        self.assertIn("10,00 €", printed)

    def test_invoice_rejects_unactivated_currency(self):
        self.setup_admin()
        client_id = self.create_client()
        resp = self.create_invoice(client_id, currency_code="USD", unit_price="10.00")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("pas activée pour votre entreprise", resp.get_data(as_text=True))
        count = self.query_one("SELECT COUNT(*) AS n FROM invoices")
        self.assertEqual(count["n"], 0)

    def test_starter_plan_blocks_multi_currency_and_user_quota(self):
        self.setup_admin()
        cid = self.company_id()
        self.execute("UPDATE subscriptions SET plan_code = 'starter' WHERE company_id = ?", (cid,))
        self.post("/admin/devises", {"currency_code": "EUR", "rate_to_base": "655.957"})
        client_id = self.create_client()
        resp = self.create_invoice(client_id, currency_code="EUR", unit_price="10.00")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("ne permet pas les factures multidevises", resp.get_data(as_text=True))

        for index in range(2):
            resp = self.add_member(f"agent{index}@faktupro.test")
            self.assertEqual(resp.status_code, 200)
        resp = self.add_member("agent-trop@faktupro.test")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Limite de la formule Essentiel", resp.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM users WHERE email = 'agent-trop@faktupro.test'"))

    # ------------------------------------------------------------------
    # Abonnements et console plateforme
    # ------------------------------------------------------------------
    def test_billing_request_and_platform_manual_validation(self):
        self.setup_admin()
        cid = self.company_id()
        resp = self.add_member("membre.prive@faktupro.test", "MembrePass123", "Membre Prive")
        self.assertEqual(resp.status_code, 200)

        billing = self.get("/abonnement")
        self.assertEqual(billing.status_code, 200)
        self.assertIn("Essai gratuit", billing.get_data(as_text=True))

        resp = self.post("/abonnement/choisir", {"plan_code": "business", "billing_cycle": "yearly"})
        self.assertEqual(resp.status_code, 200)
        tx = self.query_one(
            "SELECT * FROM billing_transactions WHERE company_id = ? ORDER BY id DESC", (cid,)
        )
        self.assertIsNotNone(tx)
        self.assertEqual(tx["status"], "pending")
        self.assertEqual(tx["amount"], 190000)
        self.assertEqual(tx["currency_code"], "XOF")

        # L'admin d'entreprise n'a aucun accès à la console plateforme.
        self.assertEqual(self.get("/plateforme").status_code, 403)
        self.assertEqual(self.get(f"/plateforme/entreprises/{cid}").status_code, 403)
        self.assertEqual(self.get("/plateforme/formules").status_code, 403)

        self.logout()
        platform_email, platform_password = self.create_platform_admin()
        self.login(platform_email, platform_password)
        platform = self.get("/plateforme")
        self.assertEqual(platform.status_code, 200)
        platform_html = platform.get_data(as_text=True)
        self.assertIn("Console superadmin", platform_html)
        self.assertIn("Mon Entreprise", platform_html)
        self.assertNotIn("admin@faktupro.test", platform_html)
        self.assertNotIn("membre.prive@faktupro.test", platform_html)
        detail = self.get(f"/plateforme/entreprises/{cid}")
        self.assertEqual(detail.status_code, 200)
        detail_html = detail.get_data(as_text=True)
        self.assertNotIn("admin@faktupro.test", detail_html)
        self.assertNotIn("membre.prive@faktupro.test", detail_html)
        self.assertNotIn("Membre Prive", detail_html)
        self.assertNotIn("Journal récent", detail_html)
        self.assertEqual(self.get("/plateforme/formules").status_code, 200)
        self.assertEqual(self.get("/profil").status_code, 200)
        self.assertEqual(self.get("/profil/securite").status_code, 200)

        resp = self.post(
            f"/plateforme/entreprises/{cid}/action",
            {"action": "validate_transaction", "transaction_id": str(tx["id"])},
        )
        self.assertEqual(resp.status_code, 200)
        tx = self.query_one("SELECT * FROM billing_transactions WHERE id = ?", (tx["id"],))
        self.assertEqual(tx["status"], "paid")
        sub = self.query_one("SELECT * FROM subscriptions WHERE company_id = ?", (cid,))
        self.assertEqual(sub["plan_code"], "business")
        self.assertEqual(sub["status"], "active")
        self.assertEqual(sub["billing_cycle"], "yearly")

        # Suspension puis reprise par la plateforme.
        self.post(f"/plateforme/entreprises/{cid}/action", {"action": "suspend"})
        sub = self.query_one("SELECT status FROM subscriptions WHERE company_id = ?", (cid,))
        self.assertEqual(sub["status"], "suspended")
        self.post(f"/plateforme/entreprises/{cid}/action", {"action": "resume"})
        sub = self.query_one("SELECT status FROM subscriptions WHERE company_id = ?", (cid,))
        self.assertEqual(sub["status"], "active")

        resp = self.logout()
        self.assertEqual(resp.request.path, "/login")

    def test_setup_admin_is_enterprise_only_and_sees_no_other_client(self):
        self.setup_admin()
        admin = self.query_one("SELECT * FROM users WHERE email = 'admin@faktupro.test'")
        self.assertEqual(int(admin["is_superadmin"]), 0)
        self.logout()
        resp = self.post(
            "/inscription",
            {
                "name": "Client MHD",
                "email": "client@mhd.test",
                "company_name": "mhdcompany",
                "legal_form": "SARL",
                "country": "Sénégal",
                "base_currency": "XOF",
                "password": "ClientMhdPass123",
                "confirm_password": "ClientMhdPass123",
            },
        )
        self.assertEqual(resp.status_code, 200)
        other = self.query_one("SELECT id FROM companies WHERE name = 'mhdcompany'")
        self.assertIsNotNone(other)
        self.logout()
        login_resp = self.login()
        self.assertEqual(login_resp.status_code, 200)
        for path in ("/plateforme", f"/plateforme/entreprises/{other['id']}", "/plateforme/formules"):
            self.assertEqual(self.get(path).status_code, 403, path)
        home = self.get("/dashboard").get_data(as_text=True)
        self.assertNotIn("mhdcompany", home)
        self.assertNotIn("client@mhd.test", home)
        self.assertNotIn("Console superadmin", home)
        self.assertNotIn("Superadmin", home)

    def test_cli_admin_accounts_are_separated(self):
        self.setup_admin()
        sql = "SELECT name, email, password_hash, role, is_active, is_superadmin, session_epoch FROM users WHERE email = ?"
        before = dict(self.query_one(sql, ("admin@faktupro.test",)))
        runner = self.app.test_cli_runner()
        result = runner.invoke(
            args=[
                "create-admin",
                "--name", "Pirate",
                "--email", "admin@faktupro.test",
                "--password", "PiratePass123",
                "--company", "Pirate SARL",
            ]
        )
        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(dict(self.query_one(sql, ("admin@faktupro.test",))), before)
        result = runner.invoke(
            args=[
                "create-admin",
                "--name", "Admin Entreprise",
                "--email", "entreprise@faktupro.test",
                "--password", "EntreprisePass123",
                "--company", "Entreprise Deux",
            ]
        )
        self.assertEqual(result.exit_code, 0, result.output)
        created = self.query_one("SELECT is_superadmin FROM users WHERE email = ?", ("entreprise@faktupro.test",))
        self.assertEqual(int(created["is_superadmin"]), 0)
        platform = runner.invoke(
            args=[
                "create-platform-admin",
                "--name", "Admin Plateforme",
                "--email", "entreprise@faktupro.test",
                "--password", "PlateformePass123",
            ]
        )
        self.assertNotEqual(platform.exit_code, 0)

    def test_platform_and_admin_permissions_for_agent(self):
        self.setup_admin()
        resp = self.add_member("agent@faktupro.test")
        self.assertEqual(resp.status_code, 200)
        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        self.assertEqual(self.get("/plateforme").status_code, 403)
        self.assertEqual(self.get("/admin/parametres").status_code, 403)
        self.assertEqual(self.get("/admin/utilisateurs").status_code, 403)
        self.assertEqual(self.get("/dashboard").status_code, 200)
        self.assertEqual(self.get("/abonnement").status_code, 200)

    def test_invitation_acceptance_creates_membership(self):
        self.setup_admin()
        cid = self.company_id()
        admin = self.query_one("SELECT id FROM users WHERE email = 'admin@faktupro.test'")
        conn = self.db()
        try:
            raw = create_invitation(conn, cid, "invite@example.test", "agent", admin["id"])
            conn.commit()
        finally:
            conn.close()
        self.logout()

        page = self.get(f"/invitation/{raw}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Mon Entreprise", page.get_data(as_text=True))

        resp = self.post(
            f"/invitation/{raw}",
            {"name": "Invité Test", "password": "InvitePass123", "confirm_password": "InvitePass123"},
        )
        self.assertEqual(resp.status_code, 200)
        user = self.query_one("SELECT * FROM users WHERE email = 'invite@example.test'")
        self.assertIsNotNone(user)
        membership = self.query_one(
            "SELECT * FROM memberships WHERE user_id = ? AND company_id = ?", (user["id"], cid)
        )
        self.assertEqual(membership["role"], "agent")
        self.assertEqual(int(membership["is_active"]), 1)
        invitation = self.query_one("SELECT accepted_at FROM invitations WHERE company_id = ?", (cid,))
        self.assertIsNotNone(invitation["accepted_at"])

        # Le lien d'invitation est à usage unique.
        self.logout()
        reused = self.get(f"/invitation/{raw}", follow_redirects=True)
        self.assertEqual(reused.status_code, 200)
        self.assertIn("Invitation invalide ou expirée", reused.get_data(as_text=True))

    def test_password_reset_invalidates_sessions(self):
        self.setup_admin()
        self.logout()
        resp = self.post("/mot-de-passe-oublie", {"email": "admin@faktupro.test"})
        self.assertEqual(resp.status_code, 200)
        resp = self.post("/mot-de-passe-oublie", {"email": "admin@faktupro.test"})
        self.assertEqual(resp.status_code, 200)
        outbox_rows = self.query_all(
            "SELECT * FROM email_outbox WHERE to_email = 'admin@faktupro.test' ORDER BY id DESC"
        )
        self.assertGreaterEqual(len(outbox_rows), 2)
        match = re.search(r"/reinitialiser/([A-Za-z0-9_\-]+)", outbox_rows[0]["body"])
        self.assertIsNotNone(match)
        token = match.group(1)
        old_match = re.search(r"/reinitialiser/([A-Za-z0-9_\-]+)", outbox_rows[1]["body"])
        self.assertIsNotNone(old_match)
        old_token = old_match.group(1)
        self.assertNotEqual(token, old_token)
        self.assertEqual(self.get(f"/reinitialiser/{token}").status_code, 200)
        resp = self.post(
            f"/reinitialiser/{token}",
            {"password": "NouveauPass123", "confirm_password": "NouveauPass123"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("a été réinitialisé", resp.get_data(as_text=True))
        # Tous les autres jetons de réinitialisation sont invalidés.
        stale = self.get(f"/reinitialiser/{old_token}", follow_redirects=True)
        self.assertIn("invalide ou expiré", stale.get_data(as_text=True))
        remaining = self.query_one(
            "SELECT COUNT(*) AS n FROM auth_tokens WHERE purpose = 'reset_password' AND used_at IS NULL"
        )["n"]
        self.assertEqual(remaining, 0)
        self.login("admin@faktupro.test", "NouveauPass123")
        self.assertEqual(self.get("/dashboard").status_code, 200)

    def test_admin_cannot_change_member_account(self):
        self.setup_admin()
        self.add_member("membre@b.test", "MembrePass123", "Membre")
        sql = "SELECT id, name, email, password_hash, is_active, session_epoch, role FROM users WHERE email = ?"
        before = dict(self.query_one(sql, ("membre@b.test",)))
        for active in ("1", ""):
            self.post(f"/admin/utilisateurs/{before['id']}/modifier", {
                "name": "Pirate", "email": "pirate@a.test", "role": "admin", "is_active": active,
                "password": "Pirate123456", "confirm_password": "Pirate123456",
            })
        self.assertEqual(dict(self.query_one(sql, ("membre@b.test",))), before)

    def test_disabled_member_stays_visible_and_can_be_reactivated(self):
        self.setup_admin()
        self.add_member("membre@b.test", "MembrePass123", "Membre")
        user_id = self.query_one("SELECT id FROM users WHERE email = ?", ("membre@b.test",))["id"]
        self.post(f"/admin/utilisateurs/{user_id}/modifier", {"role": "agent"})
        page = self.get("/admin/utilisateurs").get_data(as_text=True)
        self.assertIn("membre@b.test", page)
        self.assertIn("Désactivé", page)
        # Compte désactivé par l'ancienne gestion (flag global users.is_active = 0).
        self.execute("UPDATE users SET is_active = 0 WHERE id = ?", (user_id,))
        self.assertIn("Désactivé", self.get("/admin/utilisateurs").get_data(as_text=True))
        self.post(f"/admin/utilisateurs/{user_id}/modifier", {"role": "agent", "is_active": "1"})
        member = self.query_one("SELECT m.is_active AS m_active, u.is_active AS u_active "
                                "FROM memberships m JOIN users u ON u.id = m.user_id WHERE u.id = ?", (user_id,))
        self.assertEqual((member["m_active"], member["u_active"]), (1, 1))
        guest = self.app.test_client()
        guest.get("/login")
        with guest.session_transaction() as sess:
            token = sess.get("_csrf") or secrets.token_urlsafe(32)
            sess["_csrf"] = token
        resp = guest.post("/login", data={"csrf_token": token, "email": "membre@b.test",
                                          "password": "MembrePass123"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(guest.get("/clients").status_code, 200)

    # ------------------------------------------------------------------
    # Envois simultanés, factures figées, restauration
    # ------------------------------------------------------------------
    def issued_invoice(self):
        self.setup_admin()
        client_id = self.create_client("Client Origine")
        self.post("/produits/nouveau", {"name": "Routeur", "sku": "R1", "price": "1000", "cost": "500",
                                        "stock": "10", "stock_alert": "1", "is_active": "1"})
        product = self.query_one("SELECT id FROM products")
        self.post("/factures/nouvelle", {
            "client_id": client_id, "issue_date": self.today_iso, "due_date": self.due_iso,
            "tax_rate": "0", "discount": "0", "currency_code": "XOF", "product_id": product["id"],
            "description": "Routeur", "quantity": "4", "unit_price": "1000"})
        invoice_id = self.query_one("SELECT id FROM invoices")["id"]
        self.post(f"/factures/{invoice_id}/valider")
        return invoice_id, client_id

    def send_twice(self, path, data, hook_name, wrap):
        clients = []
        for _ in range(2):
            client = self.app.test_client()
            client.get("/login")
            with client.session_transaction() as sess:
                sess["_csrf"] = "jeton"
            client.post("/login", data={"email": "admin@faktupro.test", "password": "AdminPass123",
                                        "csrf_token": "jeton"})
            with client.session_transaction() as sess:
                sess["_csrf"] = "jeton"
            clients.append(client)
        barrier = threading.Barrier(2, timeout=10)
        original = getattr(invoices, hook_name)
        with mock.patch.object(invoices, hook_name, wrap(original, barrier)):
            threads = [
                threading.Thread(
                    target=c.post,
                    args=(path,),
                    kwargs={"data": dict(data(idx) if callable(data) else data, csrf_token="jeton")},
                )
                for idx, c in enumerate(clients)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

    def _payment_form_hidden_fields(self, invoice_id):
        """Extrait les champs cachés du formulaire de paiement affiché sur la fiche facture."""
        html = self.get(f"/factures/{invoice_id}").get_data(as_text=True)
        match = re.search(
            rf'<form[^>]*action="/factures/{invoice_id}/paiements"[^>]*>(.*?)</form>',
            html,
            flags=re.S,
        )
        self.assertIsNotNone(match, "Formulaire de paiement introuvable")
        return dict(re.findall(r'<input[^>]*type="hidden"[^>]*name="([^"]+)"[^>]*value="([^"]*)"', match.group(1)))

    def test_sequential_duplicate_partial_payment_recorded_once(self):
        self.setup_admin()
        client_id = self.create_client("Client Partiel")
        self.post("/factures/nouvelle", {
            "client_id": client_id, "issue_date": self.today_iso, "due_date": self.due_iso,
            "tax_rate": "0", "discount": "0", "currency_code": "XOF",
            "description": "Prestation", "quantity": "10", "unit_price": "1000",
        })
        invoice_id = self.query_one("SELECT id FROM invoices")["id"]
        self.post(f"/factures/{invoice_id}/valider")

        # Même formulaire envoyé deux fois de suite pour un paiement partiel de 2 000 sur 10 000.
        hidden = self._payment_form_hidden_fields(invoice_id)
        self.assertIn("idempotency_key", hidden)
        payload = {
            **hidden,
            "amount": "2000",
            "method": PAYMENT_METHODS[0],
            "reference": "PART-1",
            "paid_at": self.today_iso,
        }
        first = self.client.post(f"/factures/{invoice_id}/paiements", data=payload, follow_redirects=True)
        second = self.client.post(f"/factures/{invoice_id}/paiements", data=payload, follow_redirects=True)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertIn("déjà été enregistré", second.get_data(as_text=True))

        row = self.query_one("SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS s FROM payments WHERE invoice_id = ?", (invoice_id,))
        inv = self.query_one("SELECT amount_paid, status FROM invoices WHERE id = ?", (invoice_id,))
        self.assertEqual((row["n"], row["s"]), (1, 2000))
        self.assertEqual((inv["amount_paid"], inv["status"]), (2000, "partial"))

        # Un second vrai paiement partiel (nouveau formulaire rechargé) reste accepté.
        hidden2 = self._payment_form_hidden_fields(invoice_id)
        self.assertNotEqual(hidden2["idempotency_key"], hidden["idempotency_key"])
        payload2 = {
            **hidden2,
            "amount": "2000",
            "method": PAYMENT_METHODS[0],
            "reference": "PART-2",
            "paid_at": self.today_iso,
        }
        third = self.client.post(f"/factures/{invoice_id}/paiements", data=payload2, follow_redirects=True)
        self.assertEqual(third.status_code, 200)
        row = self.query_one("SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS s FROM payments WHERE invoice_id = ?", (invoice_id,))
        inv = self.query_one("SELECT amount_paid, status FROM invoices WHERE id = ?", (invoice_id,))
        self.assertEqual((row["n"], row["s"]), (2, 4000))
        self.assertEqual((inv["amount_paid"], inv["status"]), (4000, "partial"))

    def test_simultaneous_duplicate_partial_payment_recorded_once(self):
        self.setup_admin()
        client_id = self.create_client("Client Concurrent Partiel")
        self.post("/factures/nouvelle", {
            "client_id": client_id, "issue_date": self.today_iso, "due_date": self.due_iso,
            "tax_rate": "0", "discount": "0", "currency_code": "XOF",
            "description": "Prestation", "quantity": "10", "unit_price": "1000",
        })
        invoice_id = self.query_one("SELECT id FROM invoices")["id"]
        self.post(f"/factures/{invoice_id}/valider")

        def wrap(original, barrier):
            def parse(value):
                barrier.wait()
                return original(value)
            return parse

        shared_key = secrets.token_urlsafe(32)
        self.send_twice(
            f"/factures/{invoice_id}/paiements",
            {
                "amount": "2000",
                "method": PAYMENT_METHODS[0],
                "paid_at": self.today_iso,
                "idempotency_key": shared_key,
            },
            "parse_date",
            wrap,
        )
        row = self.query_one("SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS s FROM payments WHERE invoice_id = ?", (invoice_id,))
        inv = self.query_one("SELECT amount_paid, status FROM invoices WHERE id = ?", (invoice_id,))
        self.assertEqual((row["n"], row["s"]), (1, 2000))
        self.assertEqual((inv["amount_paid"], inv["status"]), (2000, "partial"))

    def test_payment_requires_valid_idempotency_key_and_handles_paid_replay(self):
        invoice_id, client_id = self.issued_invoice()
        # Absence de jeton ou jeton invalide : paiement refusé.
        for bad_payload in (
            {"amount": "1000", "method": PAYMENT_METHODS[0], "paid_at": self.today_iso},
            {"amount": "1000", "method": PAYMENT_METHODS[0], "paid_at": self.today_iso, "idempotency_key": "court"},
        ):
            resp = self.post(f"/factures/{invoice_id}/paiements", bad_payload)
            self.assertIn("invalide ou expiré", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], 0)

        # Paiement total puis rejeu du même formulaire sur une facture déjà soldée.
        hidden = self._payment_form_hidden_fields(invoice_id)
        payload = {**hidden, "amount": "4000", "method": PAYMENT_METHODS[0], "paid_at": self.today_iso}
        self.client.post(f"/factures/{invoice_id}/paiements", data=payload, follow_redirects=True)
        replay = self.client.post(f"/factures/{invoice_id}/paiements", data=payload, follow_redirects=True)
        self.assertIn("déjà été enregistré", replay.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM payments WHERE invoice_id = ?", (invoice_id,))["n"], 1)

        # Réutilisation du même jeton sur une autre facture de l'entreprise : refusée.
        self.post("/factures/nouvelle", {
            "client_id": client_id, "issue_date": self.today_iso, "due_date": self.due_iso,
            "tax_rate": "0", "discount": "0", "currency_code": "XOF",
            "description": "Autre", "quantity": "1", "unit_price": "1000",
        })
        other_id = self.query_one("SELECT MAX(id) AS i FROM invoices")["i"]
        self.post(f"/factures/{other_id}/valider")
        reused = self.post(
            f"/factures/{other_id}/paiements",
            {"amount": "500", "method": PAYMENT_METHODS[0], "paid_at": self.today_iso, "idempotency_key": hidden["idempotency_key"]},
        )
        self.assertIn("déjà utilisé", reused.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM payments WHERE invoice_id = ?", (other_id,))["n"], 0)

    def test_simultaneous_payments_cannot_overpay(self):
        invoice_id, _ = self.issued_invoice()

        def wrap(original, barrier):
            def parse(value):
                barrier.wait()
                return original(value)
            return parse

        # Deux jetons distincts : vérifie toujours la garde atomique contre le trop-perçu.
        self.send_twice(
            f"/factures/{invoice_id}/paiements",
            lambda idx: {
                "amount": "4000",
                "method": PAYMENT_METHODS[0],
                "paid_at": self.today_iso,
                "idempotency_key": f"overpay-test-key-{idx}-{secrets.token_hex(8)}",
            },
            "parse_date",
            wrap,
        )
        row = self.query_one("SELECT COUNT(*) AS n, SUM(amount) AS s FROM payments")
        self.assertEqual((row["n"], row["s"]), (1, 4000))

    def test_double_cancel_restores_stock_once(self):
        invoice_id, _ = self.issued_invoice()

        def wrap(original, barrier):
            class Proxy:
                def __init__(self, db):
                    self.db = db

                def execute(self, sql, *args):
                    result = self.db.execute(sql, *args)
                    if sql.startswith("SELECT product_id, SUM"):
                        barrier.wait()
                    return result

                def __getattr__(self, name):
                    return getattr(self.db, name)

                def __enter__(self):
                    return self.db.__enter__()

                def __exit__(self, *exc):
                    return self.db.__exit__(*exc)

            return lambda: Proxy(original())

        self.send_twice(f"/factures/{invoice_id}/annuler", {}, "get_db", wrap)
        self.assertEqual(self.query_one("SELECT stock FROM products")["stock"], 10)

    def test_issued_invoice_keeps_client_and_company(self):
        invoice_id, client_id = self.issued_invoice()
        self.post(f"/clients/{client_id}/modifier", {"name": "Nom Changé"})
        self.execute("UPDATE settings SET value = 'Société Renommée' WHERE key = 'company_name'")
        for path in (f"/factures/{invoice_id}", f"/factures/{invoice_id}/impression"):
            self.assertIn("Client Origine", self.get(path).get_data(as_text=True))
        printed = self.get(f"/factures/{invoice_id}/impression").get_data(as_text=True)
        self.assertNotIn("Nom Changé", printed)
        self.assertNotIn("Société Renommée", printed)

    def test_backup_restore_drill(self):
        self.issued_invoice()
        key = "ab" * 32
        self.app.config.update(BACKUP_ENCRYPTION_KEY=key, BACKUP_DIR=os.path.join(self._tmp.name, "b"))
        with self.app.app_context():
            backup = create_backup()
        counts = drill(backup["path"], key=key)
        self.assertEqual((counts["invoices"], counts["clients"]), (1, 1))
        with mock.patch.dict(os.environ, {"BACKUP_ENCRYPTION_KEY": key}):
            self.assertEqual(drill(backup["path"])["invoices"], 1)

    def test_email_links_ignore_forged_host(self):
        with mock.patch.dict(os.environ, {"APP_URL": "https://app.faktupro.test"}):
            with self.app.test_request_context(base_url="http://pirate.test"):
                link = absolute_url("auth.reset_password", token="abc")
        self.assertTrue(link.startswith("https://app.faktupro.test/"))
        self.assertNotIn("pirate.test", link)

    def test_email_links_never_fall_back_to_forged_host(self):
        with mock.patch.dict(os.environ, {"APP_URL": "", "RENDER_EXTERNAL_URL": ""}):
            with self.app.test_request_context(base_url="http://pirate.test"):
                link = absolute_url("auth.reset_password", token="abc")
            self.assertTrue(link.startswith("http://localhost:5000/"))
            self.assertNotIn("pirate.test", link)
            self.app.config["IS_PRODUCTION"] = True
            try:
                with self.app.test_request_context(base_url="http://pirate.test"):
                    with self.assertRaises(RuntimeError):
                        absolute_url("auth.reset_password", token="abc")
            finally:
                self.app.config["IS_PRODUCTION"] = False

    def test_password_reset_and_invitation_emails_ignore_forged_host(self):
        self.setup_admin()
        cid = self.company_id()
        with mock.patch.dict(os.environ, {
            "APP_URL": "https://app.faktupro.test",
            "RENDER_EXTERNAL_URL": "",
            "SMTP_HOST": "",
        }):
            self.post_forged_host(
                "/admin/utilisateurs/nouveau",
                {
                    "email": "invitee@example.test",
                    "role": "agent",
                    "name": "Pirate",
                    "password": "PiratePass123",
                    "confirm_password": "PiratePass123",
                },
            )
            body = self.query_one(
                "SELECT body FROM email_outbox WHERE to_email = 'invitee@example.test' ORDER BY id DESC"
            )["body"]
            self.assertIn("https://app.faktupro.test/invitation/", body)
            self.assertNotIn("pirate.test", body)
            # L'admin ne crée pas de compte : l'invité choisit lui-même son mot de passe.
            self.assertIsNone(
                self.query_one("SELECT id FROM users WHERE email = 'invitee@example.test'")
            )
            self.assertIsNotNone(
                self.query_one("SELECT id FROM invitations WHERE company_id = ? AND email = 'invitee@example.test'", (cid,))
            )
            path = re.search(r"/invitation/[\w-]+", body).group(0)
            guest = self.app.test_client()
            guest.get(path)
            with guest.session_transaction() as sess:
                sess["_csrf"] = "jeton-invite"
            accepted = guest.post(
                path,
                data={
                    "csrf_token": "jeton-invite",
                    "name": "Invitée Choix",
                    "password": "ChoixInvitee123",
                    "confirm_password": "ChoixInvitee123",
                },
                follow_redirects=True,
            )
            self.assertEqual(accepted.status_code, 200)
            from werkzeug.security import check_password_hash

            created = self.query_one(
                "SELECT name, password_hash FROM users WHERE email = 'invitee@example.test'"
            )
            self.assertEqual(created["name"], "Invitée Choix")
            self.assertTrue(check_password_hash(created["password_hash"], "ChoixInvitee123"))

            self.logout()
            self.post_forged_host(
                "/mot-de-passe-oublie",
                {"email": "admin@faktupro.test"},
            )
            reset_body = self.query_one(
                "SELECT body FROM email_outbox WHERE to_email = 'admin@faktupro.test' ORDER BY id DESC"
            )["body"]
            self.assertIn("https://app.faktupro.test/reinitialiser/", reset_body)
            self.assertNotIn("pirate.test", reset_body)

    def test_checkout_urls_ignore_forged_host(self):
        self.setup_admin()
        captured = {}

        def fake_checkout(tx, company, plan, cycle, base_url):
            captured["base_url"] = base_url
            return ""

        with mock.patch.dict(os.environ, {
            "APP_URL": "https://app.faktupro.test",
            "PAYMENT_PROVIDER": "paystack",
        }), mock.patch("faktupro.billing.create_checkout_url", side_effect=fake_checkout):
            resp = self.post_forged_host(
                "/abonnement/choisir",
                {"plan_code": "business", "billing_cycle": "monthly"},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(captured.get("base_url"), "https://app.faktupro.test")

    def test_reminders_sent_once_and_stop(self):
        invoice_id, client_id = self.issued_invoice()
        self.execute("UPDATE clients SET email = 'c@x.test'")
        self.post("/admin/relances", {"enabled": "1"})
        due = date.fromisoformat(self.due_iso)
        with self.app.app_context(), mock.patch.object(reminders, "send_email", return_value=True) as send:
            db = get_db()
            self.assertEqual(reminders.run(db, due + timedelta(days=3)), 1)
            self.assertEqual(reminders.run(db, due + timedelta(days=4)), 0)
            self.post(f"/clients/{client_id}/credit", {"reminders_off": "1"})
            self.assertEqual(reminders.run(db, due + timedelta(days=10)), 0)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(self.client.post("/taches/relances").status_code, 403)

    def test_reminders_schedule_retry_and_cron_secret(self):
        self.assertEqual(reminders._step(-4), None)
        self.assertEqual(reminders._step(-3), -3)
        self.assertEqual(reminders._step(-1), -3)
        self.assertEqual(reminders._step(0), None)
        self.assertEqual(reminders._step(3), 3)
        self.assertEqual(reminders._step(9), 3)
        self.assertEqual(reminders._step(10), 10)

        self.issued_invoice()
        self.execute("UPDATE clients SET email = 'c@x.test'")
        self.post("/admin/relances", {"enabled": "1"})
        due = date.fromisoformat(self.due_iso)
        with self.app.app_context(), mock.patch.object(
            reminders, "send_email", side_effect=[False, True]
        ) as send:
            db = get_db()
            self.assertEqual(reminders.run(db, due + timedelta(days=3)), 0)
            self.assertEqual(reminders.run(db, due + timedelta(days=3)), 1)
            self.assertEqual(send.call_count, 2)

        self.logout()
        with mock.patch.dict(os.environ, {"CRON_SECRET": "secret-test"}):
            self.assertEqual(self.client.post("/taches/relances").status_code, 403)
            self.assertEqual(
                self.client.post("/taches/relances", headers={"X-Cron-Secret": "faux"}).status_code,
                403,
            )
            with mock.patch.object(reminders, "send_email", return_value=True):
                ok = self.client.post("/taches/relances", headers={"X-Cron-Secret": "secret-test"})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.get_json(), {"envoyes": 0})

    def test_credit_limit_blocks_agent_not_admin(self):
        _, client_id = self.issued_invoice()
        self.post(f"/clients/{client_id}/credit", {"credit_limit": "5000"})
        self.post("/factures/nouvelle", {"client_id": client_id, "issue_date": self.today_iso,
                  "due_date": self.due_iso, "tax_rate": "0", "discount": "0", "currency_code": "XOF",
                  "description": "Câble", "quantity": "1", "unit_price": "2000"})
        new = self.query_one("SELECT MAX(id) AS i FROM invoices")["i"]
        self.add_member("agent@faktupro.test")
        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        self.assertIn("Plafond", self.post(f"/factures/{new}/valider").get_data(as_text=True))
        self.logout()
        self.login()
        self.post(f"/factures/{new}/valider")
        self.assertEqual(self.query_one("SELECT status FROM invoices WHERE id = ?", (new,))["status"], "sent")

    # ------------------------------------------------------------------
    # Historique et personnalisation des relances
    # ------------------------------------------------------------------
    def test_reminders_history_success_failure_and_retry(self):
        invoice_id, client_id = self.issued_invoice()
        self.execute("UPDATE clients SET email = ? WHERE id = ?", ("destinataire@exemple.test", client_id))
        self.post("/admin/relances", {"enabled": "1"})
        due = date.fromisoformat(self.due_iso)

        with self.app.app_context(), mock.patch.object(reminders, "send_email", return_value=False):
            self.assertEqual(reminders.run(get_db(), due + timedelta(days=3)), 0)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM reminders")["n"], 0)
        detail = self.get(f"/factures/{invoice_id}").get_data(as_text=True)
        self.assertIn("Aucune relance envoyée pour le moment.", detail)

        with self.app.app_context(), mock.patch.object(
            reminders, "send_email", side_effect=RuntimeError("SMTP indisponible")
        ):
            self.assertEqual(reminders.run(get_db(), due + timedelta(days=3)), 0)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM reminders")["n"], 0)

        before = datetime.now(timezone.utc) - timedelta(seconds=5)
        with self.app.app_context(), mock.patch.object(reminders, "send_email", return_value=True) as send:
            self.assertEqual(reminders.run(get_db(), due + timedelta(days=3)), 1)
        after = datetime.now(timezone.utc) + timedelta(seconds=5)
        self.assertEqual(send.call_count, 1)

        row = self.query_one("SELECT * FROM reminders WHERE invoice_id = ?", (invoice_id,))
        self.assertIsNotNone(row)
        self.assertEqual(row["step"], 3)
        self.assertEqual(row["recipient_email"], "destinataire@exemple.test")
        sent_at = datetime.strptime(row["sent_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        self.assertGreaterEqual(sent_at, before)
        self.assertLessEqual(sent_at, after)

        detail = self.get(f"/factures/{invoice_id}").get_data(as_text=True)
        self.assertIn("Historique des relances", detail)
        self.assertIn("Première relance (J+3)", detail)
        self.assertIn("destinataire@exemple.test", detail)
        self.assertNotIn("Aucune relance envoyée pour le moment.", detail)

        printed = self.get(f"/factures/{invoice_id}/impression").get_data(as_text=True)
        self.assertNotIn("Historique des relances", printed)
        self.assertNotIn("Première relance (J+3)", printed)

    def test_reminders_history_labels_and_duplicate_once(self):
        invoice_id, client_id = self.issued_invoice()
        self.execute("UPDATE clients SET email = ? WHERE id = ?", ("rappels@exemple.test", client_id))
        self.post("/admin/relances", {"enabled": "1"})
        due = date.fromisoformat(self.due_iso)
        with self.app.app_context(), mock.patch.object(reminders, "send_email", return_value=True) as send:
            db = get_db()
            self.assertEqual(reminders.run(db, due - timedelta(days=2)), 1)
            self.assertEqual(reminders.run(db, due - timedelta(days=2)), 0)
            self.assertEqual(reminders.run(db, due + timedelta(days=3)), 1)
            self.assertEqual(reminders.run(db, due + timedelta(days=3)), 0)
            self.assertEqual(reminders.run(db, due + timedelta(days=10)), 1)
            self.assertEqual(reminders.run(db, due + timedelta(days=10)), 0)
        self.assertEqual(send.call_count, 3)
        rows = self.query_all("SELECT step FROM reminders WHERE invoice_id = ? ORDER BY step", (invoice_id,))
        self.assertEqual([r["step"] for r in rows], [-3, 3, 10])

        labels = (
            "Rappel avant échéance (J-3)",
            "Première relance (J+3)",
            "Deuxième relance (J+10)",
        )
        detail = self.get(f"/factures/{invoice_id}").get_data(as_text=True)
        for label in labels:
            self.assertEqual(detail.count(label), 1, label)
        history = self.get("/relances").get_data(as_text=True)
        for label in labels:
            self.assertEqual(history.count(label), 1, label)
        invoice = self.query_one("SELECT number FROM invoices WHERE id = ?", (invoice_id,))
        self.assertIn(invoice["number"], history)
        self.assertIn("Client Origine", history)
        self.assertIn("4 000 FCFA", history)
        self.assertIn("Client Origine", self.get("/relances?q=Origine").get_data(as_text=True))
        self.assertNotIn("Client Origine", self.get("/relances?q=Introuvable").get_data(as_text=True))

    def test_reminders_custom_message_in_email(self):
        invoice_id, client_id = self.issued_invoice()
        self.execute("UPDATE clients SET email = ? WHERE id = ?", ("client@exemple.test", client_id))
        custom = "Merci de régler par virement ou Wave à l’attention du service comptable."
        self.post("/admin/relances", {"enabled": "1", "reminders_custom_message": custom})
        cid = self.company_id()
        saved = self.query_one(
            "SELECT value FROM settings WHERE company_id = ? AND key = 'reminders_custom_message'", (cid,)
        )
        self.assertEqual(saved["value"], custom)
        page = self.get("/admin/parametres").get_data(as_text=True)
        self.assertIn("Message ajouté en fin des e-mails de rappel (facultatif)", page)
        self.assertIn(custom, page)
        self.assertIn("Ne pas relancer ce client", page)

        due = date.fromisoformat(self.due_iso)
        with self.app.app_context(), mock.patch.object(reminders, "send_email", return_value=True) as send:
            self.assertEqual(reminders.run(get_db(), due + timedelta(days=3)), 1)
        body = send.call_args[0][2]
        self.assertIn(custom, body)
        self.assertIn("facture", body)

        self.post("/admin/relances", {"enabled": "1", "reminders_custom_message": ""})
        with self.app.app_context(), mock.patch.object(reminders, "send_email", return_value=True) as send2:
            self.assertEqual(reminders.run(get_db(), due + timedelta(days=10)), 1)
        body2 = send2.call_args[0][2]
        self.assertNotIn(custom, body2)
        self.assertIn("facture", body2)

        self.post("/admin/relances", {"enabled": "1", "reminders_custom_message": '<script>alert("x")</script>'})
        page = self.get("/admin/parametres").get_data(as_text=True)
        self.assertNotIn('<script>alert("x")</script>', page)
        self.assertIn("&lt;script&gt;", page)

    def test_reminders_history_access_roles_and_company_isolation(self):
        invoice_id, client_id = self.issued_invoice()
        self.execute("UPDATE clients SET email = ? WHERE id = ?", ("client-a@exemple.test", client_id))
        invoice = self.query_one("SELECT number FROM invoices WHERE id = ?", (invoice_id,))
        self.post("/admin/relances", {"enabled": "1"})
        due = date.fromisoformat(self.due_iso)
        with self.app.app_context(), mock.patch.object(reminders, "send_email", return_value=True):
            self.assertEqual(reminders.run(get_db(), due + timedelta(days=3)), 1)

        admin_page = self.get("/relances")
        self.assertEqual(admin_page.status_code, 200)
        admin_html = admin_page.get_data(as_text=True)
        self.assertIn("Première relance (J+3)", admin_html)
        self.assertIn(invoice["number"], admin_html)
        self.assertIn("client-a@exemple.test", admin_html)

        self.add_member("agent-a@faktupro.test")
        self.logout()
        self.login("agent-a@faktupro.test", "AgentPass123")
        agent_page = self.get("/relances")
        self.assertEqual(agent_page.status_code, 200)
        self.assertIn("Première relance (J+3)", agent_page.get_data(as_text=True))
        agent_detail = self.get(f"/factures/{invoice_id}")
        self.assertEqual(agent_detail.status_code, 200)
        self.assertIn("Première relance (J+3)", agent_detail.get_data(as_text=True))

        self.logout()
        self.login()
        resp = self.post(
            "/entreprises/nouvelle",
            {"name": "Beta SARL", "legal_form": "SARL", "country": "Côte d'Ivoire", "base_currency": "XOF"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.current_company_id(), self.company_id("Beta SARL"))
        b_page = self.get("/relances")
        self.assertEqual(b_page.status_code, 200)
        b_html = b_page.get_data(as_text=True)
        self.assertNotIn("client-a@exemple.test", b_html)
        self.assertNotIn(invoice["number"], b_html)
        self.assertNotIn("Première relance (J+3)", b_html)
        self.assertIn("Aucune relance envoyée pour le moment.", b_html)
        self.assertNotIn(
            "client-a@exemple.test",
            self.get(f"/relances?q={invoice['number']}").get_data(as_text=True),
        )
        self.assertNotIn("Client Origine", self.get("/relances?q=Origine").get_data(as_text=True))
        self.assertEqual(self.get(f"/factures/{invoice_id}").status_code, 404)

        self.add_member("agent-b@faktupro.test")
        self.logout()
        self.login("agent-b@faktupro.test", "AgentPass123")
        b_agent_html = self.get("/relances").get_data(as_text=True)
        self.assertNotIn("client-a@exemple.test", b_agent_html)
        self.assertNotIn(invoice["number"], b_agent_html)
        self.assertEqual(self.get(f"/factures/{invoice_id}").status_code, 404)

        self.logout()
        anonymous = self.app.test_client().get("/relances")
        self.assertEqual(anonymous.status_code, 302)
        self.assertIn("/login", anonymous.headers["Location"])

    def test_reminders_migration_is_idempotent_and_preserves_rows(self):
        from faktupro.utils import DEFAULT_SETTINGS

        self.assertEqual(DEFAULT_SETTINGS.get("reminders_custom_message"), "")
        legacy = os.path.join(self._tmp.name, "legacy_reminders.sqlite")
        conn = sqlite3.connect(legacy)
        try:
            conn.execute(
                "CREATE TABLE settings (company_id INTEGER NOT NULL, key TEXT NOT NULL, "
                "value TEXT NOT NULL DEFAULT '', PRIMARY KEY (company_id, key))"
            )
            conn.execute(
                "CREATE TABLE reminders (invoice_id INTEGER NOT NULL, step INTEGER NOT NULL, "
                "sent_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE (invoice_id, step))"
            )
            conn.execute(
                "INSERT INTO settings (company_id, key, value) VALUES (1, 'reminders_enabled', '1')"
            )
            conn.execute(
                "INSERT INTO settings (company_id, key, value) "
                "VALUES (1, 'reminders_custom_message', 'Message existant')"
            )
            conn.execute(
                "INSERT INTO reminders (invoice_id, step, sent_at) VALUES (1, 3, '2026-12-01 10:00:00')"
            )
            conn.commit()
        finally:
            conn.close()

        init_db(legacy)
        init_db(legacy)
        conn = sqlite3.connect(legacy)
        conn.row_factory = sqlite3.Row
        try:
            columns = {row["name"]: row for row in conn.execute("PRAGMA table_info(reminders)").fetchall()}
            self.assertIn("sent_at", columns)
            self.assertIn("recipient_email", columns)
            self.assertEqual(columns["recipient_email"]["type"], "TEXT")
            self.assertEqual(columns["recipient_email"]["notnull"], 0)
            self.assertIsNone(columns["recipient_email"]["dflt_value"])
            reminder_rows = conn.execute("SELECT * FROM reminders").fetchall()
            self.assertEqual(len(reminder_rows), 1)
            self.assertEqual(reminder_rows[0]["sent_at"], "2026-12-01 10:00:00")
            self.assertIsNone(reminder_rows[0]["recipient_email"])
            settings_rows = conn.execute(
                "SELECT key, value FROM settings WHERE company_id = 1 ORDER BY key"
            ).fetchall()
            self.assertEqual(
                [(row["key"], row["value"]) for row in settings_rows],
                [("reminders_custom_message", "Message existant"), ("reminders_enabled", "1")],
            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
