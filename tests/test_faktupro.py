"""Tests automatisés FaktuPro (unittest + base SQLite temporaire isolée)."""
from __future__ import annotations

import base64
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

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from invite_helper import add_member  # noqa: E402
from faktupro import create_app  # noqa: E402
from faktupro.utils import amount_to_words_fr  # noqa: E402


class FaktuProTestCase(unittest.TestCase):
    add_member = add_member

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_faktupro.sqlite")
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
                import secrets

                token = secrets.token_urlsafe(32)
                sess["_csrf"] = token
            return token

    def get(self, path, **kwargs):
        return self.client.get(path, **kwargs)

    def post(self, path, data=None, follow_redirects=True, **kwargs):
        payload = dict(data or {})
        payload.setdefault("csrf_token", self.token())
        return self.client.post(path, data=payload, follow_redirects=follow_redirects, **kwargs)

    def setup_admin(self, name="Awa Ndiaye", email="admin@faktupro.test", password="AdminPass123"):
        self.client.get("/setup")
        resp = self.post(
            "/setup",
            {
                "name": name,
                "email": email,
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
        resp = self.post("/logout")
        return resp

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

    def user_id(self, email="admin@faktupro.test"):
        row = self.query_one("SELECT id FROM users WHERE email = ?", (email,))
        self.assertIsNotNone(row)
        return row["id"]

    def create_client(self, name="Client Test", **extra):
        data = {
            "name": name,
            "company": "",
            "email": "",
            "phone": "",
            "address": "",
            "city": "",
            "ninea": "",
            "notes": "",
        }
        data.update(extra)
        resp = self.post("/clients/nouveau", data)
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT id FROM clients WHERE name = ? ORDER BY id DESC", (name,))
        self.assertIsNotNone(row, "Le client n'a pas été créé")
        return row["id"]

    def create_product(
        self,
        name="Produit Test",
        price="1000",
        stock="10",
        stock_alert="3",
        sku="",
        is_service=False,
        cost="500",
    ):
        data = {
            "name": name,
            "sku": sku,
            "category": "Divers",
            "unit": "pièce",
            "description": "Description de test",
            "price": price,
            "cost": cost,
            "stock": stock,
            "stock_alert": stock_alert,
            "is_active": "1",
        }
        if is_service:
            data["is_service"] = "1"
        resp = self.post("/produits/nouveau", data)
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT id FROM products WHERE name = ? ORDER BY id DESC", (name,))
        self.assertIsNotNone(row, "Le produit n'a pas été créé")
        return row["id"]

    def create_invoice(
        self,
        client_id,
        lines,
        *,
        issue_date=None,
        due_date=None,
        discount="0",
        tax_rate="10",
        notes="",
        follow=True,
    ):
        """lines: liste de dicts {product_id?, description, quantity, unit_price}."""
        data = {
            "client_id": str(client_id),
            "issue_date": issue_date or self.today_iso,
            "due_date": due_date or self.due_iso,
            "notes": notes,
            "discount": discount,
            "tax_rate": tax_rate,
            "product_id": [str(line.get("product_id") or "") for line in lines],
            "description": [line["description"] for line in lines],
            "quantity": [str(line["quantity"]) for line in lines],
            "unit_price": [str(line["unit_price"]) for line in lines],
        }
        return self.post("/factures/nouvelle", data, follow_redirects=follow)

    def last_invoice(self):
        row = self.query_one("SELECT * FROM invoices ORDER BY id DESC LIMIT 1")
        self.assertIsNotNone(row)
        return row


class SecurityAndAuthTests(FaktuProTestCase):
    def test_first_run_redirects_to_setup(self):
        resp = self.get("/")
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers["Location"].endswith("/setup"))
        resp = self.get("/dashboard")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/setup", resp.headers["Location"])

    def test_setup_creates_admin_and_logs_in(self):
        resp = self.setup_admin()
        self.assertIn("Bienvenue", resp.get_data(as_text=True))
        row = self.query_one("SELECT role, is_active, password_hash FROM users WHERE email = ?", ("admin@faktupro.test",))
        self.assertEqual(row["role"], "admin")
        self.assertEqual(row["is_active"], 1)
        self.assertNotIn("AdminPass123", row["password_hash"])
        resp = self.get("/dashboard")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Tableau de bord", resp.get_data(as_text=True))
        # Setup fermé une fois un admin créé
        resp = self.get("/setup")
        self.assertEqual(resp.status_code, 302)

    def test_setup_requires_csrf(self):
        self.client.get("/setup")
        resp = self.client.post(
            "/setup",
            data={
                "name": "Test",
                "email": "test@example.com",
                "password": "Password123",
                "confirm_password": "Password123",
            },
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIsNone(self.query_one("SELECT id FROM users"))

    def test_login_logout_and_bad_password(self):
        self.setup_admin()
        self.logout()
        resp = self.get("/dashboard")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

        resp = self.post("/login", {"email": "admin@faktupro.test", "password": "Mauvais123"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("incorrect", resp.get_data(as_text=True))

        resp = self.login()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Bon retour", resp.get_data(as_text=True))
        self.assertEqual(self.get("/dashboard").status_code, 200)

        resp = self.logout()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("déconnecté", resp.get_data(as_text=True))
        resp = self.get("/dashboard")
        self.assertEqual(resp.status_code, 302)

    def test_security_headers_and_no_inline_handlers(self):
        self.setup_admin()
        self.logout()
        resp = self.get("/login")
        self.assertEqual(resp.status_code, 200)
        csp = resp.headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("Referrer-Policy", resp.headers)
        html = resp.get_data(as_text=True)
        self.assertNotRegex(html, r"\son[a-z]+\s*=")
        self.assertNotRegex(html, r"\sstyle\s*=")
        self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)[^>]*>")
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)

    def test_csrf_required_on_posts(self):
        self.setup_admin()
        resp = self.client.post("/clients/nouveau", data={"name": "Sans CSRF"})
        self.assertEqual(resp.status_code, 400)
        self.assertIsNone(self.query_one("SELECT id FROM clients"))
        resp = self.client.post("/logout", data={})
        self.assertEqual(resp.status_code, 400)

    def test_404_and_error_pages(self):
        self.setup_admin()
        resp = self.get("/page-qui-nexiste-pas")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("Page introuvable", resp.get_data(as_text=True))
        resp = self.get("/factures/99999")
        self.assertEqual(resp.status_code, 404)

    def test_profile_update_and_password_change_invalidates_other_session(self):
        self.setup_admin()
        other = self.app.test_client()
        other.get("/login")
        with other.session_transaction() as sess:
            token = sess["_csrf"]
        other.post("/login", data={"email": "admin@faktupro.test", "password": "AdminPass123", "csrf_token": token})
        self.assertEqual(other.get("/dashboard").status_code, 200)

        resp = self.post("/profil", {"name": "Awa N."})
        self.assertIn("mises à jour", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT name FROM users WHERE id = ?", (self.user_id(),))["name"], "Awa N.")

        resp = self.post(
            "/profil/mot-de-passe",
            {
                "current_password": "AdminPass123",
                "new_password": "NouveauPass456",
                "confirm_password": "NouveauPass456",
            },
        )
        self.assertIn("Mot de passe modifié", resp.get_data(as_text=True))
        # Session courante conservée, autre session invalidée
        self.assertEqual(self.get("/dashboard").status_code, 200)
        resp = other.get("/dashboard")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])


class ClientProductTests(FaktuProTestCase):
    def setUp(self):
        super().setUp()
        self.setup_admin()

    def test_client_crud_validation_and_search(self):
        resp = self.post("/clients/nouveau", {"name": "", "email": "pas-un-email"})
        self.assertIn("obligatoire", resp.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM clients"))

        resp = self.post("/clients/nouveau", {"name": "Awa", "email": "invalide"})
        self.assertIn("Adresse e-mail invalide", resp.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM clients"))

        client_id = self.create_client(
            "Awa Ndiaye", company="Boulangerie", email="awa@example.com", phone="+221 77 000 00 00", city="Dakar"
        )
        resp = self.get(f"/clients/{client_id}")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Awa Ndiaye", resp.get_data(as_text=True))
        self.assertIn("Boulangerie du Plateau" if False else "Boulangerie", resp.get_data(as_text=True))

        resp = self.get("/clients?q=Boulangerie")
        self.assertIn("Awa Ndiaye", resp.get_data(as_text=True))
        resp = self.get("/clients?q=introuvable-xyz")
        self.assertIn("Aucun résultat", resp.get_data(as_text=True))

        resp = self.post(f"/clients/{client_id}/modifier", {"name": "Awa Ndiaye Modifiée", "email": "awa2@example.com"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Awa Ndiaye Modifiée", resp.get_data(as_text=True))

        resp = self.post(f"/clients/{client_id}/modifier", {"name": "Awa", "email": "bad"})
        self.assertIn("Adresse e-mail invalide", resp.get_data(as_text=True))
        self.assertEqual(
            self.query_one("SELECT name FROM clients WHERE id = ?", (client_id,))["name"], "Awa Ndiaye Modifiée"
        )

        resp = self.post(f"/clients/{client_id}/supprimer")
        self.assertIn("supprimé", resp.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM clients WHERE id = ?", (client_id,)))

    def test_client_xss_is_escaped(self):
        payload = '<script>alert("xss")</script>'
        client_id = self.create_client(payload, notes="<img src=x onerror=alert(1)>")
        html = self.get(f"/clients/{client_id}").get_data(as_text=True)
        self.assertNotIn(payload, html)
        self.assertIn("&lt;script&gt;alert", html)
        self.assertNotIn("<img src=x onerror", html)

    def test_client_with_invoices_cannot_be_deleted(self):
        client_id = self.create_client()
        self.create_invoice(client_id, [{"description": "Ligne libre", "quantity": 1, "unit_price": 500}])
        resp = self.post(f"/clients/{client_id}/supprimer")
        self.assertIn("Impossible de supprimer", resp.get_data(as_text=True))
        self.assertIsNotNone(self.query_one("SELECT id FROM clients WHERE id = ?", (client_id,)))

    def test_live_search_hooks_and_progressive_fallback(self):
        self.create_client(
            "Awa Ndiaye", company="Boulangerie du Plateau", city="Dakar", ninea="SN123"
        )
        self.create_product("Routeur Wi-Fi", sku="RTR-200")

        html = self.get("/clients").get_data(as_text=True)
        self.assertIn('data-live-search data-live-search-pages="1" data-live-search-total="1" data-live-search-item="client"', html)
        self.assertIn("data-live-search-input", html)
        self.assertIn("data-live-search-table", html)
        self.assertIn("data-live-search-status", html)
        self.assertIn("data-live-search-reset hidden", html)
        self.assertIn('data-search-text="Awa Ndiaye Boulangerie du Plateau Dakar SN123"', html)
        self.assertIn('class="search-empty-row" hidden', html)
        filtered = self.get("/clients?q=Awa").get_data(as_text=True)
        self.assertIn("data-live-search-reset>Réinitialiser</a>", filtered)
        self.assertNotIn("data-live-search-reset hidden", filtered)

        html = self.get("/produits").get_data(as_text=True)
        self.assertIn('data-live-search data-live-search-pages="1" data-live-search-total="1" data-live-search-item="produit"', html)
        self.assertIn('data-search-text="Routeur Wi-Fi RTR-200 Divers Description de test"', html)
        self.assertIn("data-live-search-reset hidden", html)

    def test_product_crud_duplicate_sku_and_filters(self):
        resp = self.post("/produits/nouveau", {"name": "", "price": "abc"})
        self.assertIn("obligatoire", resp.get_data(as_text=True))
        self.assertIn("Prix invalide", resp.get_data(as_text=True))

        product_id = self.create_product(
            "Ordinateur portable", price="485000", cost="410000", stock="8", stock_alert="3", sku="prd-101"
        )
        row = self.query_one("SELECT * FROM products WHERE id = ?", (product_id,))
        self.assertEqual(row["sku"], "PRD-101")
        self.assertEqual(row["price"], 485000)
        self.assertEqual(row["stock"], 8)

        resp = self.post(
            "/produits/nouveau",
            {"name": "Doublon", "sku": "PRD-101", "price": "1000", "stock": "1", "stock_alert": "1", "is_active": "1"},
        )
        self.assertIn("existe déjà", resp.get_data(as_text=True))

        resp = self.post(
            f"/produits/{product_id}/modifier",
            {
                "name": "Ordinateur portable Pro",
                "sku": "PRD-101",
                "price": "500000",
                "cost": "410000",
                "stock": "2",
                "stock_alert": "3",
                "is_active": "1",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Ordinateur portable Pro", resp.get_data(as_text=True))
        row = self.query_one("SELECT * FROM products WHERE id = ?", (product_id,))
        self.assertEqual(row["price"], 500000)
        self.assertEqual(row["stock"], 2)

        html = self.get("/produits?stock=low").get_data(as_text=True)
        self.assertIn("Ordinateur portable Pro", html)
        self.assertIn("Stock bas", html)

        service_id = self.create_product("Prestation", price="75000", stock="0", stock_alert="0", is_service=True)
        html = self.get("/produits?stock=services").get_data(as_text=True)
        self.assertIn("Prestation", html)
        self.assertNotIn("Ordinateur portable Pro", html)

        resp = self.post(f"/produits/{service_id}/supprimer")
        self.assertIn("supprimé", resp.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM products WHERE id = ?", (service_id,)))

    def test_product_used_on_invoice_cannot_be_deleted(self):
        client_id = self.create_client()
        product_id = self.create_product(sku="PRD-USED")
        self.create_invoice(
            client_id,
            [{"product_id": product_id, "description": "Produit Test", "quantity": 1, "unit_price": 1000}],
        )
        resp = self.post(f"/produits/{product_id}/supprimer")
        self.assertIn("désactivez-le", resp.get_data(as_text=True))
        self.assertIsNotNone(self.query_one("SELECT id FROM products WHERE id = ?", (product_id,)))


class InvoiceFlowTests(FaktuProTestCase):
    def setUp(self):
        super().setUp()
        self.setup_admin()
        self.client_id = self.create_client("Awa Ndiaye", company="Boulangerie du Plateau")
        self.product_id = self.create_product("Produit A", price="1000", stock="10", stock_alert="3", sku="PRD-A")
        self.service_id = self.create_product("Prestation", price="5000", stock="0", stock_alert="0", is_service=True)

    def test_invoice_validation_payment_and_cancel_flow(self):
        resp = self.create_invoice(
            self.client_id,
            [
                {"product_id": self.product_id, "description": "Produit A", "quantity": 2, "unit_price": 1000},
                {"product_id": self.service_id, "description": "Prestation", "quantity": 1, "unit_price": 5000},
            ],
            discount="100",
            tax_rate="10",
            notes="Merci pour votre commande",
        )
        html = resp.get_data(as_text=True)
        self.assertIn("Facture", html)
        self.assertIn("Brouillon", html)
        self.assertIn("7 590 FCFA", html)
        invoice = self.last_invoice()
        year = self.today.year
        self.assertEqual(invoice["number"], f"FAC-{year}-0001")
        self.assertEqual(invoice["status"], "draft")
        self.assertEqual(invoice["subtotal"], 7000)
        self.assertEqual(invoice["discount"], 100)
        self.assertEqual(invoice["tax_amount"], 690)
        self.assertEqual(invoice["total"], 7590)
        # Stock inchangé tant que le brouillon n'est pas validé
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 10)

        # Paiement impossible sur un brouillon
        resp = self.post(f"/factures/{invoice['id']}/paiements", {"amount": "1000", "method": "Espèces"})
        self.assertIn("ne sont acceptés", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], 0)

        # Validation : stock décrémenté, statut envoyée
        resp = self.post(f"/factures/{invoice['id']}/valider")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Envoyée", html)
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 8)
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.service_id,))["stock"], 0)
        self.assertEqual(self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice["id"],))["status"], "sent")

        # Paiement partiel
        resp = self.post(
            f"/factures/{invoice['id']}/paiements",
            {
                "amount": "3000", "method": "Wave", "reference": "WAVE-001", "paid_at": self.today_iso,
                "idempotency_key": secrets.token_urlsafe(24),
            },
        )
        self.assertIn("partiellement payée", resp.get_data(as_text=True))
        row = self.query_one("SELECT status, amount_paid FROM invoices WHERE id = ?", (invoice["id"],))
        self.assertEqual(row["status"], "partial")
        self.assertEqual(row["amount_paid"], 3000)
        self.assertIn("WAVE-001", resp.get_data(as_text=True))

        # Paiement supérieur au reste dû refusé
        resp = self.post(f"/factures/{invoice['id']}/paiements", {"amount": "999999", "method": "Virement"})
        self.assertIn("dépasse le reste à payer", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT amount_paid FROM invoices WHERE id = ?", (invoice["id"],))["amount_paid"], 3000)

        # Mode de paiement invalide refusé
        resp = self.post(f"/factures/{invoice['id']}/paiements", {"amount": "100", "method": "Bitcoin"})
        self.assertIn("Mode de paiement invalide", resp.get_data(as_text=True))

        # Solde
        resp = self.post(
            f"/factures/{invoice['id']}/paiements",
            {
                "amount": "4590", "method": "Virement", "reference": "VIR-77",
                "idempotency_key": secrets.token_urlsafe(24),
            },
        )
        self.assertIn("payée", resp.get_data(as_text=True))
        row = self.query_one("SELECT status, amount_paid FROM invoices WHERE id = ?", (invoice["id"],))
        self.assertEqual(row["status"], "paid")
        self.assertEqual(row["amount_paid"], 7590)

        # Annulation impossible une fois payée
        resp = self.post(f"/factures/{invoice['id']}/annuler")
        self.assertIn("ne peut pas être annulée", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice["id"],))["status"], "paid")

        # Suppression d'un paiement par l'admin : statut recalculé
        payment = self.query_one("SELECT id FROM payments WHERE invoice_id = ? ORDER BY id LIMIT 1", (invoice["id"],))
        resp = self.post(f"/paiements/{payment['id']}/supprimer")
        self.assertIn("Paiement supprimé", resp.get_data(as_text=True))
        row = self.query_one("SELECT status, amount_paid FROM invoices WHERE id = ?", (invoice["id"],))
        self.assertEqual(row["status"], "partial")
        self.assertEqual(row["amount_paid"], 4590)

        # Paiements listés
        resp = self.get("/paiements")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(invoice["number"], resp.get_data(as_text=True))
        resp = self.get("/paiements?q=WAVE")
        self.assertIn("Aucun paiement", resp.get_data(as_text=True))
        resp = self.get("/paiements?q=VIR-77")
        self.assertIn("VIR-77", resp.get_data(as_text=True))

        # Impression
        resp = self.get(f"/factures/{invoice['id']}/impression")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Montant en lettres", html)
        self.assertIn("sept mille cinq cent quatre-vingt-dix francs CFA", html)
        self.assertIn("Boulangerie du Plateau", html)

        # Détail
        resp = self.get(f"/factures/{invoice['id']}")
        self.assertEqual(resp.status_code, 200)

    def test_invoice_cancel_restores_stock(self):
        self.create_invoice(
            self.client_id,
            [{"product_id": self.product_id, "description": "Produit A", "quantity": 3, "unit_price": 1000}],
            tax_rate="0",
        )
        invoice = self.last_invoice()
        self.post(f"/factures/{invoice['id']}/valider")
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 7)

        # Annulation sans paiement : stock restauré
        resp = self.post(f"/factures/{invoice['id']}/annuler")
        self.assertIn("stock a été restauré", resp.get_data(as_text=True))
        row = self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice["id"],))
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 10)

        # Paiement refusé sur facture annulée
        resp = self.post(f"/factures/{invoice['id']}/paiements", {"amount": "1000", "method": "Espèces"})
        self.assertIn("ne sont acceptés", resp.get_data(as_text=True))

    def test_invoice_with_payment_cannot_be_cancelled(self):
        self.create_invoice(
            self.client_id,
            [{"product_id": self.product_id, "description": "Produit A", "quantity": 1, "unit_price": 1000}],
            tax_rate="0",
        )
        invoice = self.last_invoice()
        self.post(f"/factures/{invoice['id']}/valider")
        self.post(
            f"/factures/{invoice['id']}/paiements",
            {"amount": "500", "method": "Espèces", "idempotency_key": secrets.token_urlsafe(24)},
        )
        resp = self.post(f"/factures/{invoice['id']}/annuler")
        self.assertIn("supprimez-les d'abord", html.unescape(resp.get_data(as_text=True)))
        self.assertEqual(self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice["id"],))["status"], "partial")

    def test_invoice_validation_fails_on_insufficient_stock(self):
        self.create_invoice(
            self.client_id,
            [{"product_id": self.product_id, "description": "Produit A", "quantity": 11, "unit_price": 1000}],
            tax_rate="0",
        )
        invoice = self.last_invoice()
        resp = self.post(f"/factures/{invoice['id']}/valider")
        self.assertIn("Stock insuffisant", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice["id"],))["status"], "draft")
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 10)

    def test_invoice_form_validation_errors(self):
        resp = self.post(
            "/factures/nouvelle",
            {
                "client_id": "",
                "issue_date": "pas-une-date",
                "due_date": "",
                "discount": "abc",
                "tax_rate": "150",
                "product_id": [""],
                "description": [""],
                "quantity": ["1"],
                "unit_price": [""],
            },
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Sélectionnez un client", html)
        self.assertIn("Date de facture invalide", html)
        self.assertIn("Remise invalide", html)
        self.assertIn("Taux de TVA invalide", html)
        self.assertIn("Ajoutez au moins une ligne", html)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 0)

        # Remise supérieure au sous-total
        resp = self.create_invoice(
            self.client_id,
            [{"description": "Ligne", "quantity": 1, "unit_price": 1000}],
            discount="5000",
            follow=False,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("ne peut pas dépasser le sous-total", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 0)

        # Échéance antérieure à la date de facture
        resp = self.create_invoice(
            self.client_id,
            [{"description": "Ligne", "quantity": 1, "unit_price": 1000}],
            issue_date=self.today_iso,
            due_date=(self.today - timedelta(days=1)).isoformat(),
            follow=False,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("postérieure ou égale", resp.get_data(as_text=True))

    def test_draft_edit_and_delete(self):
        self.create_invoice(
            self.client_id,
            [{"product_id": self.product_id, "description": "Produit A", "quantity": 1, "unit_price": 1000}],
            tax_rate="0",
        )
        invoice = self.last_invoice()
        resp = self.post(
            f"/factures/{invoice['id']}/modifier",
            {
                "client_id": str(self.client_id),
                "issue_date": self.today_iso,
                "due_date": self.due_iso,
                "notes": "Modifiée",
                "discount": "0",
                "tax_rate": "0",
                "product_id": [str(self.product_id)],
                "description": ["Produit A"],
                "quantity": ["4"],
                "unit_price": ["1000"],
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("4 000 FCFA", resp.get_data(as_text=True))
        row = self.query_one("SELECT total, status FROM invoices WHERE id = ?", (invoice["id"],))
        self.assertEqual(row["total"], 4000)
        self.assertEqual(row["status"], "draft")

        resp = self.post(f"/factures/{invoice['id']}/supprimer")
        self.assertIn("supprimé", resp.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM invoices WHERE id = ?", (invoice["id"],)))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoice_items WHERE invoice_id = ?", (invoice["id"],))["n"], 0)

    def test_validated_invoice_cannot_be_edited_or_deleted(self):
        self.create_invoice(
            self.client_id,
            [{"product_id": self.product_id, "description": "Produit A", "quantity": 1, "unit_price": 1000}],
            tax_rate="0",
        )
        invoice = self.last_invoice()
        self.post(f"/factures/{invoice['id']}/valider")
        resp = self.get(f"/factures/{invoice['id']}/modifier", follow_redirects=True)
        self.assertIn("Seules les factures en brouillon", resp.get_data(as_text=True))
        resp = self.post(f"/factures/{invoice['id']}/supprimer")
        self.assertIn("Seuls les brouillons", resp.get_data(as_text=True))
        self.assertIsNotNone(self.query_one("SELECT id FROM invoices WHERE id = ?", (invoice["id"],)))

    def test_invoice_xss_escaping(self):
        self.create_invoice(
            self.client_id,
            [{"description": "<script>alert(1)</script>", "quantity": 1, "unit_price": 1000}],
            notes="<img src=x onerror=alert(2)>",
            tax_rate="0",
        )
        invoice = self.last_invoice()
        html = self.get(f"/factures/{invoice['id']}").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<img src=x onerror", html)
        print_html = self.get(f"/factures/{invoice['id']}/impression").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)</script>", print_html)
        self.assertNotIn("<img src=x onerror", print_html)

    def test_invoice_list_filters_and_dashboard(self):
        self.create_invoice(
            self.client_id,
            [{"product_id": self.product_id, "description": "Produit A", "quantity": 2, "unit_price": 1000}],
            tax_rate="0",
        )
        invoice = self.last_invoice()
        self.post(f"/factures/{invoice['id']}/valider")
        resp = self.get("/factures?status=sent&q=Awa")
        self.assertIn(invoice["number"], resp.get_data(as_text=True))
        resp = self.get("/factures?status=paid")
        self.assertIn("Aucune facture trouvée", resp.get_data(as_text=True))

        dashboard = self.get("/dashboard")
        html = dashboard.get_data(as_text=True)
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("Tableau de bord", html)
        self.assertIn("2 000 FCFA", html)
        self.assertIn("Awa Ndiaye", html)
        self.assertIn(invoice["number"], html)
        self.assertNotIn("Aucune facture pour le moment", html)

        # Détail client avec facture
        detail = self.get(f"/clients/{self.client_id}")
        self.assertIn(invoice["number"], detail.get_data(as_text=True))

    def test_reports_and_csv_exports(self):
        self.create_invoice(
            self.client_id,
            [{"product_id": self.product_id, "description": "Produit A", "quantity": 2, "unit_price": 1000}],
            tax_rate="0",
        )
        invoice = self.last_invoice()
        self.post(f"/factures/{invoice['id']}/valider")
        self.post(
            f"/factures/{invoice['id']}/paiements",
            {"amount": "1000", "method": "Wave", "idempotency_key": secrets.token_urlsafe(24)},
        )

        resp = self.get("/rapports")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Chiffre d'affaires mensuel", html)
        self.assertIn("Top clients", html)
        self.assertIn("Awa Ndiaye", html)
        self.assertIn("Wave", html)
        self.assertIn("2 000 FCFA", html)

        resp = self.get("/rapports/export/factures.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["Content-Type"])
        self.assertIn("attachment", resp.headers["Content-Disposition"])
        body = resp.get_data(as_text=True)
        self.assertTrue(body.startswith("\ufeff"))
        rows = list(csv.reader(io.StringIO(body.lstrip("\ufeff")), delimiter=";"))
        self.assertEqual(rows[0][0], "Numéro")
        self.assertEqual(rows[1][0], invoice["number"])
        self.assertIn("Awa Ndiaye", rows[1])

        resp = self.get("/rapports/export/paiements.csv")
        self.assertEqual(resp.status_code, 200)
        rows = list(csv.reader(io.StringIO(resp.get_data(as_text=True).lstrip("\ufeff")), delimiter=";"))
        self.assertEqual(rows[0][0], "Date")
        self.assertEqual(rows[1][2], "Awa Ndiaye")
        self.assertEqual(rows[1][4], "Wave")

    def test_csv_export_neutralizes_formulas(self):
        evil_id = self.create_client("=cmd|' /C calc'!A0", company="+SUM(A1)")
        self.create_invoice(evil_id, [{"description": "Ligne", "quantity": 1, "unit_price": 100}], tax_rate="0")
        resp = self.get("/rapports/export/factures.csv")
        rows = list(csv.reader(io.StringIO(resp.get_data(as_text=True).lstrip("\ufeff")), delimiter=";"))
        self.assertEqual(rows[1][3], "'=cmd|' /C calc'!A0")
        self.assertEqual(rows[1][4], "'+SUM(A1)")


class AdminTests(FaktuProTestCase):
    def setUp(self):
        super().setUp()
        self.setup_admin()
        self.admin_id = self.user_id()

    def create_agent(self, name="Agent Un", email="agent@faktupro.test", password="AgentPass123"):
        resp = self.add_member(email, password, name)
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT id, role FROM users WHERE email = ?", (email,))
        self.assertIsNotNone(row)
        self.assertEqual(row["role"], "agent")
        return row["id"]

    def test_admin_pages_render(self):
        for path, needle in [
            ("/admin/utilisateurs", "Utilisateurs"),
            ("/admin/utilisateurs/nouveau", "Inviter un membre"),
            ("/admin/journal", "Journal d'activité"),
            ("/admin/parametres", "Paramètres"),
        ]:
            resp = self.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertIn(needle, resp.get_data(as_text=True))

    def test_agent_cannot_access_admin_and_admin_can_manage_users(self):
        agent_id = self.create_agent()
        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")

        for path in ("/admin/utilisateurs", "/admin/utilisateurs/nouveau", "/admin/journal", "/admin/parametres"):
            resp = self.get(path)
            self.assertEqual(resp.status_code, 403, path)
        resp = self.post("/admin/utilisateurs/nouveau", {"name": "X", "email": "x@example.com"})
        # CSRF valide mais rôle insuffisant
        self.assertEqual(resp.status_code, 403)
        # Un agent peut utiliser le reste de l'application
        self.assertEqual(self.get("/dashboard").status_code, 200)
        self.assertEqual(self.get("/clients").status_code, 200)
        self.assertEqual(self.get("/rapports").status_code, 200)

        # Retour admin : modifier l'agent (nom, désactivation)
        self.logout()
        self.login()
        resp = self.get(f"/admin/utilisateurs/{agent_id}/modifier")
        self.assertEqual(resp.status_code, 200)
        resp = self.post(
            f"/admin/utilisateurs/{agent_id}/modifier",
            {"name": "Agent Modifié", "email": "agent@faktupro.test", "role": "agent"},
        )
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT name, is_active FROM users WHERE id = ?", (agent_id,))
        self.assertNotEqual(row["name"], "Agent Modifié")
        self.assertEqual(row["is_active"], 1)
        member = self.query_one("SELECT is_active FROM memberships WHERE user_id = ?", (agent_id,))
        self.assertEqual(member["is_active"], 0)

        # L'agent retiré n'accède plus aux données de l'entreprise
        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        self.assertEqual(self.client.get("/clients").status_code, 302)

    def test_admin_cannot_demote_or_disable_self(self):
        resp = self.post(
            f"/admin/utilisateurs/{self.admin_id}/modifier",
            {"name": "Awa Ndiaye", "email": "admin@faktupro.test", "role": "agent", "is_active": "1"},
        )
        self.assertIn("ne pouvez pas", resp.get_data(as_text=True))
        row = self.query_one("SELECT role, is_active FROM users WHERE id = ?", (self.admin_id,))
        self.assertEqual(row["role"], "admin")
        self.assertEqual(row["is_active"], 1)

        resp = self.post(
            f"/admin/utilisateurs/{self.admin_id}/modifier",
            {"name": "Awa Ndiaye", "email": "admin@faktupro.test", "role": "admin"},
        )
        self.assertIn("ne pouvez pas", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT is_active FROM users WHERE id = ?", (self.admin_id,))["is_active"], 1)

    def test_admin_user_validation(self):
        resp = self.post(
            "/admin/utilisateurs/nouveau",
            {
                "name": "",
                "email": "admin@faktupro.test",
                "role": "superadmin",
                "password": "court",
                "confirm_password": "différent",
            },
        )
        html = resp.get_data(as_text=True)
        self.assertIn("Rôle invalide", html)
        self.assertIn("déjà membre", html)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM users")["n"], 1)

    def test_settings_update_and_invoice_defaults(self):
        resp = self.post(
            "/admin/parametres",
            {
                "company_name": "Ma Super Entreprise",
                "company_legal_form": "SARL",
                "company_address": "10 rue de Dakar",
                "company_phone": "+221 33 000 00 00",
                "company_email": "contact@super.test",
                "company_ninea": "SN-123",
                "company_rccm": "SN-RCCM-1",
                "company_bank": "Compte : SN00 0000",
                "invoice_prefix": "dev",
                "default_tax_rate": "18",
                "payment_terms_days": "15",
                "invoice_footer": "Merci pour votre confiance.",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Paramètres enregistrés", resp.get_data(as_text=True))
        row = self.query_one("SELECT value FROM settings WHERE key = 'invoice_prefix'")
        self.assertEqual(row["value"], "DEV")

        # Formulaire de nouvelle facture : TVA 18 par défaut, échéance à J+15
        html = self.get("/factures/nouvelle").get_data(as_text=True)
        self.assertIn(f'value="{self.today_iso}"', html)
        self.assertIn(f'value="{(self.today + timedelta(days=15)).isoformat()}"', html)
        self.assertIn('value="18"', html)

        # Numérotation et paramètres sur la facture
        client_id = self.create_client()
        self.create_invoice(client_id, [{"description": "Ligne", "quantity": 1, "unit_price": 1000}])
        invoice = self.last_invoice()
        self.assertTrue(invoice["number"].startswith("DEV-"))
        print_html = self.get(f"/factures/{invoice['id']}/impression").get_data(as_text=True)
        self.assertIn("Ma Super Entreprise", print_html)
        self.assertIn("SN-123", print_html)
        self.assertIn("Compte : SN00 0000", print_html)

        # Validation des paramètres
        resp = self.post("/admin/parametres", {"company_name": "", "company_email": "bad", "invoice_prefix": "!!", "default_tax_rate": "200", "payment_terms_days": "-5"})
        html = resp.get_data(as_text=True)
        self.assertIn("obligatoire", html)
        self.assertIn("Adresse e-mail invalide", html)
        self.assertIn("Préfixe invalide", html)
        self.assertIn("Taux de TVA invalide", html)
        self.assertIn("Délai de paiement invalide", html)

    def test_settings_complete_profile_logo_and_defaults(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Y9Z4a0AAAAASUVORK5CYII="
        )
        payload = {
            "company_name": "Entreprise Complète",
            "company_legal_form": "SARL",
            "company_capital": "5 000 000 FCFA",
            "company_slogan": "La qualité avant tout",
            "company_address": "10 rue de Dakar",
            "company_city": "Dakar",
            "company_country": "Sénégal",
            "company_phone": "+221 33 000 00 00",
            "company_whatsapp": "+221 77 000 00 00",
            "company_email": "contact@complete.test",
            "company_website": "www.complete.test",
            "company_ninea": "SN-123",
            "company_rccm": "SN-RCCM-1",
            "company_bank": "Compte : SN00 0000",
            "invoice_prefix": "FAC",
            "default_tax_rate": "18",
            "payment_terms_days": "20",
            "default_payment_method": "Wave",
            "invoice_notes": "Merci de rappeler le numéro de facture.",
            "invoice_terms": "Paiement à réception. Pénalités de retard applicables.",
            "invoice_footer": "Merci pour votre confiance.",
            "default_stock_alert": "7",
            "company_logo": (io.BytesIO(png), "logo.png"),
        }
        resp = self.post("/admin/parametres", payload, content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Paramètres enregistrés", resp.get_data(as_text=True))

        expected = {
            "company_slogan": "La qualité avant tout",
            "company_city": "Dakar",
            "company_country": "Sénégal",
            "company_website": "https://www.complete.test",
            "default_payment_method": "Wave",
            "invoice_notes": "Merci de rappeler le numéro de facture.",
            "invoice_terms": "Paiement à réception. Pénalités de retard applicables.",
            "default_stock_alert": "7",
        }
        for key, value in expected.items():
            row = self.query_one("SELECT value FROM settings WHERE key = ?", (key,))
            self.assertIsNotNone(row, f"Paramètre {key} absent")
            self.assertEqual(row["value"], value)
        logo_row = self.query_one("SELECT value FROM settings WHERE key = 'company_logo'")
        self.assertTrue(logo_row["value"].startswith("logo_"))
        logo_resp = self.get("/branding/logo")
        self.assertEqual(logo_resp.status_code, 200)
        self.assertTrue(logo_resp.data.startswith(b"\x89PNG\r\n\x1a\n"))
        logo_resp.close()

        # Formulaire de facture : notes et délai par défaut
        html = self.get("/factures/nouvelle").get_data(as_text=True)
        self.assertIn("Merci de rappeler le numéro de facture.", html)
        self.assertIn(f'value="{(self.today + timedelta(days=20)).isoformat()}"', html)

        # Produit : seuil d'alerte par défaut
        html = self.get("/produits/nouveau").get_data(as_text=True)
        self.assertIn('name="stock_alert"', html)
        self.assertIn('value="7"', html)

        # Facture imprimée : toutes les informations de l'entreprise
        client_id = self.create_client()
        self.create_invoice(client_id, [{"description": "Prestation", "quantity": 1, "unit_price": 1000}], tax_rate="0")
        invoice = self.last_invoice()
        self.post(f"/factures/{invoice['id']}/valider")
        detail_html = self.get(f"/factures/{invoice['id']}").get_data(as_text=True)
        self.assertIn('<option value="Wave" selected>', detail_html)
        print_html = self.get(f"/factures/{invoice['id']}/impression").get_data(as_text=True)
        for text in (
            "Entreprise Complète",
            "La qualité avant tout",
            "Capital 5 000 000 FCFA",
            "Dakar",
            "Sénégal",
            "WhatsApp +221 77 000 00 00",
            "https://www.complete.test",
            "Paiement à réception. Pénalités de retard applicables.",
            "branding/logo",
        ):
            self.assertIn(text, print_html)

        # Suppression du logo
        payload.pop("company_logo")
        payload["remove_logo"] = "1"
        resp = self.post("/admin/parametres", payload)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Paramètres enregistrés", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT value FROM settings WHERE key = 'company_logo'")["value"], "")
        self.assertEqual(self.get("/branding/logo").status_code, 404)

    def test_journal_records_activity(self):
        self.create_client("Client Journal")
        resp = self.get("/admin/journal")
        html = resp.get_data(as_text=True)
        self.assertIn("Client Journal", html)
        self.assertIn("creation", html)
        self.assertIn("connexion", html)


class UtilityTests(unittest.TestCase):
    def test_amount_to_words_fr(self):
        self.assertEqual(amount_to_words_fr(0), "zéro")
        self.assertEqual(amount_to_words_fr(1), "un")
        self.assertEqual(amount_to_words_fr(21), "vingt et un")
        self.assertEqual(amount_to_words_fr(80), "quatre-vingts")
        self.assertEqual(amount_to_words_fr(81), "quatre-vingt-un")
        self.assertEqual(amount_to_words_fr(100), "cent")
        self.assertEqual(amount_to_words_fr(200), "deux cents")
        self.assertEqual(amount_to_words_fr(201), "deux cent un")
        self.assertEqual(amount_to_words_fr(1000), "mille")
        self.assertEqual(amount_to_words_fr(2000), "deux mille")
        self.assertEqual(amount_to_words_fr(7590), "sept mille cinq cent quatre-vingt-dix")
        self.assertEqual(amount_to_words_fr(1000000), "un million")
        self.assertEqual(amount_to_words_fr(2000000), "deux millions")


if __name__ == "__main__":
    unittest.main(verbosity=2)
