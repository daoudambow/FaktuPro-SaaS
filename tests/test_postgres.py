"""Tests d'intégration PostgreSQL (Neon) — activés uniquement via FAKTUPRO_TEST_DATABASE_URL."""
from __future__ import annotations

import os
import re
import secrets
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from faktupro import create_app  # noqa: E402
from faktupro.db import get_db  # noqa: E402

TEST_DSN = (os.environ.get("FAKTUPRO_TEST_DATABASE_URL") or "").strip()


@unittest.skipUnless(TEST_DSN, "FAKTUPRO_TEST_DATABASE_URL non défini")
class PostgresTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.backup_dir = os.path.join(self._tmp.name, "backups")
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE_URL": TEST_DSN,
                "DATABASE": os.path.join(self._tmp.name, "unused.sqlite"),
                "SECRET_KEY": "test-secret-key-not-for-production",
                "APP_ENV": "testing",
                "IS_PRODUCTION": False,
                "BACKUP_DIR": self.backup_dir,
                "BACKUP_ENCRYPTION_KEY": "test-backup-key",
                "AUTO_BACKUP_ENABLED": False,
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

    def query_one(self, sql, params=()):
        with self.app.app_context():
            row = get_db().execute(sql, params).fetchone()
            return dict(row) if row else None

    def query_all(self, sql, params=()):
        with self.app.app_context():
            return [dict(row) for row in get_db().execute(sql, params).fetchall()]

    def execute(self, sql, params=()):
        with self.app.app_context():
            db = get_db()
            db.execute(sql, params)
            db.commit()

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
    ):
        return self.post(
            "/factures/nouvelle",
            {
                "client_id": str(client_id),
                "issue_date": self.today_iso,
                "due_date": self.due_iso,
                "notes": "",
                "discount": discount,
                "tax_rate": tax_rate,
                "currency_code": currency_code,
                "product_id": [""],
                "description": [description],
                "quantity": [quantity],
                "unit_price": [unit_price],
            },
        )

    # ------------------------------------------------------------------
    # Tests
    # ------------------------------------------------------------------
    def test_health_plans_and_registration(self):
        self.assertEqual(self.get("/sante").status_code, 200)
        self.assertEqual(self.get("/sante").get_json().get("database"), "ok")
        plans = self.query_all("SELECT code FROM plans ORDER BY sort_order")
        self.assertEqual({p["code"] for p in plans}, {"starter", "professional", "business"})
        self.assertGreaterEqual(self.query_one("SELECT COUNT(*) AS n FROM currencies")["n"], 30)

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
        sub = self.query_one("SELECT * FROM subscriptions WHERE company_id = ?", (company["id"],))
        self.assertEqual(sub["plan_code"], "professional")
        self.assertEqual(sub["status"], "trialing")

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

    def test_invoice_payment_search_and_reports(self):
        self.setup_admin()
        cid = self.query_one("SELECT id FROM companies ORDER BY id DESC")["id"]
        client_id = self.create_client("Client Alpha", company="Boulangerie du Plateau")
        resp = self.create_invoice(client_id, description="Prestation Alpha", unit_price="1000")
        self.assertEqual(resp.status_code, 200)
        invoice = self.query_one("SELECT * FROM invoices WHERE company_id = ? ORDER BY id DESC", (cid,))
        self.assertIsNotNone(invoice)
        self.assertEqual(invoice["total"], 1000)

        # Recherche insensible à la casse (LIKE -> ILIKE).
        self.assertEqual(self.get("/clients?q=alpha").status_code, 200)
        self.assertIn("Client Alpha", self.get("/clients?q=alpha").get_data(as_text=True))
        invoices_html = self.get("/factures?q=boulangerie").get_data(as_text=True)
        self.assertIn("Client Alpha", invoices_html)
        self.assertIn(invoice["number"], invoices_html)

        self.assertEqual(self.post(f"/factures/{invoice['id']}/valider").status_code, 200)
        pay = self.post(
            f"/factures/{invoice['id']}/paiements",
            {
                "amount": "400", "method": "Virement", "reference": "VIR-PG-1", "paid_at": self.today_iso,
                "idempotency_key": secrets.token_urlsafe(24),
            },
        )
        self.assertEqual(pay.status_code, 200)
        paid = self.query_one("SELECT amount_paid, status FROM invoices WHERE id = ?", (invoice["id"],))
        self.assertEqual(paid["amount_paid"], 400)
        self.assertEqual(paid["status"], "partial")

        dashboard = self.get("/dashboard")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("1 000 FCFA", dashboard.get_data(as_text=True))
        self.assertIn("400 FCFA", dashboard.get_data(as_text=True))
        self.assertEqual(self.get("/rapports").status_code, 200)
        self.assertEqual(self.get("/rapports/export/factures.csv").status_code, 200)
        self.assertEqual(self.get("/paiements?q=vir-pg").status_code, 200)

    def test_sessions_and_datetime_sql(self):
        from faktupro.auth import _login_attempt_count
        from faktupro.security import touch_session

        self.setup_admin()
        user = self.query_one("SELECT * FROM users WHERE email = ?", ("admin@faktupro.test",))
        sessions = self.query_all("SELECT * FROM user_sessions WHERE user_id = ?", (user["id"],))
        self.assertEqual(len(sessions), 1)
        session_id = sessions[0]["session_id"]

        with self.app.app_context():
            db = get_db()
            self.assertTrue(touch_session(db, user["id"], session_id, 120))
            self.assertEqual(_login_attempt_count(db, "scope-test"), 0)
            db.execute("INSERT INTO login_attempts (scope_key) VALUES (?)", ("scope-test",))
            db.commit()
            self.assertEqual(_login_attempt_count(db, "scope-test", minutes=10), 1)
            db.execute(
                "UPDATE user_sessions SET last_seen_at = datetime('now', '-3 hours') WHERE session_id = ?",
                (session_id,),
            )
            db.commit()
            self.assertFalse(touch_session(db, user["id"], session_id, 120))
            db.rollback()

        self.assertEqual(self.get("/dashboard", follow_redirects=False).status_code, 302)

    def test_pg_backup_verify_restore(self):
        from faktupro.backups import create_backup, restore_backup, verify_backup

        self.setup_admin()
        self.create_client("Client Sauvegarde")
        with self.app.app_context():
            backup = create_backup()
            verified = verify_backup(backup["path"])
            self.assertEqual(verified["size"] > 0, True)
            before = get_db().execute("SELECT COUNT(*) FROM clients").fetchone()[0]
            get_db().execute("DELETE FROM clients")
            get_db().commit()
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM clients").fetchone()[0], 0)
            get_db().rollback()
            restore_backup(backup["path"], safety_copy=False)
            after = get_db().execute("SELECT COUNT(*) FROM clients").fetchone()[0]
            self.assertEqual(after, before)
            names = [row["name"] for row in get_db().execute("SELECT name FROM clients").fetchall()]
            self.assertIn("Client Sauvegarde", names)

    def test_db_logo_storage(self):
        from faktupro.storage import delete_logo, read_logo, save_logo

        self.setup_admin()
        cid = self.query_one("SELECT id FROM companies ORDER BY id DESC")["id"]
        previous = os.environ.get("STORAGE_BACKEND")
        os.environ["STORAGE_BACKEND"] = "db"
        try:
            with self.app.app_context():
                blob = b"\x89PNG\r\n\x1a\nfake-logo-bytes"
                self.assertEqual(save_logo(cid, "logo.png", blob), "logo.png")
                result = read_logo(cid, "logo.png")
                self.assertIsNotNone(result)
                self.assertEqual(result[0], blob)
                self.assertEqual(result[1], "image/png")
                from faktupro.utils import save_settings

                save_settings(get_db(), {"company_logo": "logo.png"}, cid)
                get_db().commit()
            logo_resp = self.get("/branding/logo")
            self.assertEqual(logo_resp.status_code, 200)
            self.assertEqual(logo_resp.data, blob)
            self.assertEqual(logo_resp.mimetype, "image/png")
            with self.app.app_context():
                delete_logo(cid, "logo.png")
                self.assertIsNone(read_logo(cid, "logo.png"))
        finally:
            if previous is None:
                os.environ.pop("STORAGE_BACKEND", None)
            else:
                os.environ["STORAGE_BACKEND"] = previous

    def test_products_admin_invitation_and_seed_demo(self):
        from faktupro.seed import seed_demo
        from faktupro.tokens import create_invitation

        self.setup_admin()
        cid = self.query_one("SELECT id FROM companies ORDER BY id DESC")["id"]
        admin = self.query_one("SELECT id FROM users WHERE email = ?", ("admin@faktupro.test",))

        with self.app.app_context():
            db = get_db()
            created = seed_demo(db, cid)
            db.commit()
        self.assertEqual(created, {"clients": 4, "products": 8, "invoices": 4})
        self.assertEqual(self.get("/dashboard").status_code, 200)
        self.assertEqual(self.get("/rapports").status_code, 200)
        self.assertEqual(self.get("/factures").status_code, 200)
        self.assertEqual(self.get("/paiements").status_code, 200)
        self.assertEqual(self.get("/clients").status_code, 200)

        resp = self.post(
            "/produits/nouveau",
            {
                "name": "Produit Test PG", "sku": "tst-001", "category": "Divers",
                "unit": "pièce", "description": "Test", "price": "12000", "cost": "8000",
                "stock": "2", "stock_alert": "3", "is_active": "1",
            },
        )
        self.assertEqual(resp.status_code, 200)
        product = self.query_one("SELECT * FROM products WHERE sku = ?", ("TST-001",))
        self.assertIsNotNone(product)
        self.assertEqual(product["price"], 12000)
        dup = self.post(
            "/produits/nouveau",
            {"name": "Doublon", "sku": "tst-001", "price": "1000", "stock": "1", "stock_alert": "1", "is_active": "1"},
        )
        self.assertIn("existe déjà", dup.get_data(as_text=True))
        self.assertIn("Produit Test PG", self.get("/produits?stock=low").get_data(as_text=True))

        for path in (
            "/admin/utilisateurs", "/admin/utilisateurs/nouveau", "/admin/journal",
            "/admin/parametres", "/abonnement", "/entreprises", "/profil", "/profil/securite",
        ):
            self.assertEqual(self.get(path).status_code, 200, path)
        self.assertEqual(self.get("/admin/journal/export.csv").status_code, 200)
        self.assertEqual(self.get("/plateforme").status_code, 403)

        # Compte plateforme dédié, distinct de l'admin d'entreprise.
        runner = self.app.test_cli_runner()
        created = runner.invoke(
            args=[
                "create-platform-admin",
                "--name", "Equipe Plateforme",
                "--email", "plateforme@faktupro.test",
                "--password", "PlateformePass123",
            ]
        )
        self.assertEqual(created.exit_code, 0, created.output)
        platform_client = self.app.test_client()
        platform_client.get("/login")
        with platform_client.session_transaction() as sess:
            sess["_csrf"] = "jeton-plateforme"
        platform_client.post(
            "/login",
            data={
                "csrf_token": "jeton-plateforme",
                "email": "plateforme@faktupro.test",
                "password": "PlateformePass123",
            },
        )
        self.assertEqual(platform_client.get("/plateforme").status_code, 200)
        self.assertEqual(platform_client.get("/plateforme/formules").status_code, 200)

        # Abonnement : demande manuelle, activation, annulation et reprise.
        resp = self.post("/abonnement/choisir", {"plan_code": "business", "billing_cycle": "monthly"})
        self.assertEqual(resp.status_code, 200)
        tx = self.query_one("SELECT * FROM billing_transactions WHERE company_id = ? ORDER BY id DESC", (cid,))
        self.assertIsNotNone(tx)
        self.assertEqual(tx["plan_code"], "business")
        self.assertEqual(tx["status"], "pending")
        with self.app.app_context():
            from faktupro.billing import mark_transaction_paid

            db = get_db()
            mark_transaction_paid(db, tx["id"], "MANUAL-PG")
            db.commit()
        sub = self.query_one("SELECT * FROM subscriptions WHERE company_id = ?", (cid,))
        self.assertEqual(sub["plan_code"], "business")
        self.assertEqual(sub["status"], "active")
        self.post("/abonnement/annuler")
        self.assertEqual(
            int(self.query_one("SELECT cancel_at_period_end FROM subscriptions WHERE company_id = ?", (cid,))["cancel_at_period_end"]),
            1,
        )
        self.post("/abonnement/reprendre")
        self.assertEqual(
            int(self.query_one("SELECT cancel_at_period_end FROM subscriptions WHERE company_id = ?", (cid,))["cancel_at_period_end"]),
            0,
        )

        with self.app.app_context():
            db = get_db()
            raw = create_invitation(db, cid, "invite@example.test", "agent", admin["id"])
            db.commit()
        self.logout()
        resp = self.post(
            f"/invitation/{raw}",
            {"name": "Invité Test", "password": "InvitePass1234", "confirm_password": "InvitePass1234"},
        )
        self.assertEqual(resp.status_code, 200)
        user = self.query_one("SELECT * FROM users WHERE email = ?", ("invite@example.test",))
        self.assertIsNotNone(user)
        self.assertIsNotNone(user["email_verified_at"])
        membership = self.query_one(
            "SELECT role FROM memberships WHERE user_id = ? AND company_id = ?", (user["id"], cid)
        )
        self.assertIsNotNone(membership)
        self.assertEqual(membership["role"], "agent")
        self.assertEqual(self.get("/dashboard").status_code, 200)

    def test_2fa_password_reset_and_sessions(self):
        import time

        from faktupro.security import totp_code, unseal_secret

        self.setup_admin()
        resp = self.post("/profil/securite/2fa/activer")
        self.assertEqual(resp.status_code, 200)
        pending = self.query_one(
            "SELECT secret FROM totp_pending WHERE user_id = (SELECT id FROM users WHERE email = 'admin@faktupro.test')"
        )
        self.assertIsNotNone(pending)
        with self.app.app_context():
            secret = unseal_secret(pending["secret"])
        self.assertTrue(secret)
        resp = self.post("/profil/securite/2fa/confirmer", {"code": totp_code(secret)})
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Vos codes de secours", html)
        codes = re.findall(r"[0-9A-F]{5}-[0-9A-F]{5}", html)
        self.assertEqual(len(codes), 8)

        # Connexion avec 2FA puis code de secours.
        self.logout()
        resp = self.post("/login", {"email": "admin@faktupro.test", "password": "AdminPass123"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Code de sécurité", resp.get_data(as_text=True))
        next_code = totp_code(secret, time.time() + 30)
        resp = self.post("/login/2fa", {"code": next_code})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.get("/dashboard").status_code, 200)
        self.assertEqual(self.get("/profil/securite").status_code, 200)
        self.assertEqual(self.post("/profil/securite/sessions/revoquer-tout").status_code, 200)
        self.assertEqual(self.get("/dashboard").status_code, 200)
        self.logout()
        self.post("/login", {"email": "admin@faktupro.test", "password": "AdminPass123"})
        self.post("/login/2fa", {"code": codes[0]})
        self.assertEqual(self.get("/dashboard").status_code, 200)

        # Réinitialisation de mot de passe par e-mail (jeton à usage unique).
        self.logout()
        resp = self.post("/mot-de-passe-oublie", {"email": "admin@faktupro.test"})
        self.assertEqual(resp.status_code, 200)
        outbox = self.query_one(
            "SELECT body FROM email_outbox WHERE to_email = ? ORDER BY id DESC", ("admin@faktupro.test",)
        )
        match = re.search(r"/reinitialiser/([A-Za-z0-9_\-]+)", outbox["body"])
        self.assertIsNotNone(match)
        token = match.group(1)
        self.assertEqual(self.get(f"/reinitialiser/{token}").status_code, 200)
        resp = self.post(
            f"/reinitialiser/{token}",
            {"password": "FactureSolide2026!", "confirm_password": "FactureSolide2026!"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("réinitialisé", resp.get_data(as_text=True))
        self.assertEqual(self.get(f"/reinitialiser/{token}", follow_redirects=True).status_code, 200)
        resp = self.post("/login", {"email": "admin@faktupro.test", "password": "FactureSolide2026!"})
        self.assertIn("Code de sécurité", resp.get_data(as_text=True))
        resp = self.post("/login/2fa", {"code": codes[1]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.get("/dashboard").status_code, 200)


if __name__ == "__main__":
    unittest.main()
