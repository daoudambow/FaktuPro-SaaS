"""Tests SaaS : isolation multi-entreprises, multidevises, abonnements et plateforme."""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from faktupro import create_app  # noqa: E402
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
    def test_public_landing_plans_and_registration_page(self):
        self.setup_admin()
        self.logout()
        resp = self.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Facturez, encaissez et pilotez", html)
        for plan in ("Starter", "Professional", "Business"):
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
            resp = self.post(
                "/admin/utilisateurs/nouveau",
                {
                    "name": f"Agent {index}",
                    "email": f"agent{index}@faktupro.test",
                    "role": "agent",
                    "is_active": "1",
                    "password": "AgentPass123",
                    "confirm_password": "AgentPass123",
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn("Limite de la formule Starter", resp.get_data(as_text=True))

        resp = self.post(
            "/admin/utilisateurs/nouveau",
            {
                "name": "Agent Trop",
                "email": "agent-trop@faktupro.test",
                "role": "agent",
                "is_active": "1",
                "password": "AgentPass123",
                "confirm_password": "AgentPass123",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Limite de la formule Starter", resp.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM users WHERE email = 'agent-trop@faktupro.test'"))

    # ------------------------------------------------------------------
    # Abonnements et console plateforme
    # ------------------------------------------------------------------
    def test_billing_request_and_platform_manual_validation(self):
        self.setup_admin()
        cid = self.company_id()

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
        self.assertEqual(tx["amount"], 599000)
        self.assertEqual(tx["currency_code"], "XOF")

        platform = self.get("/plateforme")
        self.assertEqual(platform.status_code, 200)
        self.assertIn("Console superadmin", platform.get_data(as_text=True))
        self.assertEqual(self.get(f"/plateforme/entreprises/{cid}").status_code, 200)
        self.assertEqual(self.get("/plateforme/formules").status_code, 200)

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

    def test_platform_and_admin_permissions_for_agent(self):
        self.setup_admin()
        resp = self.post(
            "/admin/utilisateurs/nouveau",
            {
                "name": "Agent Simple",
                "email": "agent@faktupro.test",
                "role": "agent",
                "is_active": "1",
                "password": "AgentPass123",
                "confirm_password": "AgentPass123",
            },
        )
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


if __name__ == "__main__":
    unittest.main()
