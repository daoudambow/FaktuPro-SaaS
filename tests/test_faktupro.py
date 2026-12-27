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
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from invite_helper import add_member  # noqa: E402
from faktupro import create_app, quotes  # noqa: E402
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


class QuotesTests(FaktuProTestCase):
    """Devis et conversion en facture brouillon."""

    def setUp(self):
        super().setUp()
        self.setup_admin()
        self.client_id = self.create_client("Client Devis")
        self.product_id = self.create_product("Produit Devis", price="1000", stock="10")

    def _quote_payload(
        self,
        *,
        client_id=None,
        lines,
        issue_date=None,
        valid_until="",
        notes="",
        discount="0",
        tax_rate="0",
        currency_code="XOF",
    ):
        return {
            "client_id": str(self.client_id if client_id is None else client_id),
            "issue_date": self.today_iso if issue_date is None else issue_date,
            "valid_until": valid_until,
            "notes": notes,
            "discount": discount,
            "tax_rate": tax_rate,
            "currency_code": currency_code,
            "product_id": [str(line.get("product_id") or "") for line in lines],
            "description": [line.get("description", "") for line in lines],
            "quantity": [str(line.get("quantity", "1")) for line in lines],
            "unit_price": [str(line.get("unit_price", "0")) for line in lines],
        }

    def create_quote(self, lines, *, client_id=None, follow=True, **kwargs):
        return self.post(
            "/devis/nouveau",
            self._quote_payload(client_id=client_id, lines=lines, **kwargs),
            follow_redirects=follow,
        )

    def edit_quote(self, quote_id, lines, *, client_id=None, follow=True, **kwargs):
        return self.post(
            f"/devis/{quote_id}/modifier",
            self._quote_payload(client_id=client_id, lines=lines, **kwargs),
            follow_redirects=follow,
        )

    def last_quote(self):
        row = self.query_one("SELECT * FROM quotes ORDER BY id DESC LIMIT 1")
        self.assertIsNotNone(row)
        return row

    def accept_quote(self, quote_id):
        return self.post(f"/devis/{quote_id}/accepter")

    def convert_quote(self, quote_id, follow=True):
        return self.post(f"/devis/{quote_id}/convertir", follow_redirects=follow)

    def quote_count(self):
        return self.query_one("SELECT COUNT(*) AS n FROM quotes")["n"]

    def new_logged_in_client(self):
        client = self.app.test_client()
        client.get("/login")
        with client.session_transaction() as sess:
            sess["_csrf"] = "jeton"
        client.post(
            "/login",
            data={"email": "admin@faktupro.test", "password": "AdminPass123", "csrf_token": "jeton"},
        )
        with client.session_transaction() as sess:
            sess["_csrf"] = "jeton"
        return client

    def test_creation_totaux_numerotation_et_lignes_figees(self):
        emails_before = self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"]
        valid_until = (self.today + timedelta(days=15)).isoformat()
        resp = self.create_quote(
            [
                {"product_id": self.product_id, "description": "", "quantity": "2", "unit_price": "1000"},
                {"description": "Libre", "quantity": "3", "unit_price": "500"},
            ],
            valid_until=valid_until,
            discount="500",
            tax_rate="10",
            notes="Note visible",
        )
        self.assertEqual(resp.status_code, 200)
        q = self.last_quote()
        self.assertEqual(q["number"], f"DEV-{date.today().year}-0001")
        self.assertEqual(q["status"], "draft")
        self.assertIsNone(q["invoice_id"])
        self.assertEqual(q["issue_date"], self.today_iso)
        self.assertEqual(q["valid_until"], valid_until)
        self.assertEqual(q["notes"], "Note visible")
        self.assertEqual((q["subtotal"], q["discount"], q["tax_amount"], q["total"]), (3500, 500, 300, 3300))
        self.assertEqual(float(q["tax_rate"]), 10.0)
        self.assertEqual(q["currency_code"], "XOF")
        self.assertEqual(q["created_by"], self.user_id())
        self.assertEqual(
            q["company_id"],
            self.query_one("SELECT id FROM companies WHERE owner_user_id = ?", (self.user_id(),))["id"],
        )
        items = self.query_all("SELECT * FROM quote_items WHERE quote_id = ? ORDER BY position, id", (q["id"],))
        self.assertEqual(len(items), 2)
        self.assertEqual(
            [(i["description"], i["quantity"], i["unit_price"], i["line_total"]) for i in items],
            [("Produit Devis", 2, 1000, 2000), ("Libre", 3, 500, 1500)],
        )
        # Le libellé de ligne est figé même si le produit est renommé ensuite.
        conn = self.db()
        conn.execute("UPDATE products SET name = 'Produit Renommé' WHERE id = ?", (self.product_id,))
        conn.commit()
        conn.close()
        self.assertIn("Produit Devis", self.get(f"/devis/{q['id']}").get_data(as_text=True))
        self.assertNotIn("Produit Renommé", self.get(f"/devis/{q['id']}").get_data(as_text=True))

        # Un second devis prend la séquence suivante ; aucun effet sur factures, stock ou paiements.
        resp = self.create_quote([{"description": "Deuxième", "quantity": "1", "unit_price": "200"}])
        self.assertEqual(resp.status_code, 200)
        q2 = self.last_quote()
        self.assertEqual(q2["number"], f"DEV-{date.today().year}-0002")
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 10)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 0)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], 0)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"], emails_before)

    def test_creation_refuse_quantites_dates_remise_et_lignes_invalides(self):
        before = self.quote_count()
        cases = [
            ({"lines": [{"description": "X", "quantity": "1.5", "unit_price": "1000"}]}, "quantité invalide"),
            ({"lines": [{"description": "X", "quantity": "0", "unit_price": "1000"}]}, "quantité invalide"),
            ({"lines": [{"description": "X", "quantity": "-2", "unit_price": "1000"}]}, "quantité invalide"),
            ({"lines": [{"description": "X", "quantity": "1", "unit_price": "1000"}], "issue_date": "2026-02-30"}, "Date du devis invalide"),
            (
                {
                    "lines": [{"description": "X", "quantity": "1", "unit_price": "1000"}],
                    "valid_until": (self.today - timedelta(days=1)).isoformat(),
                },
                "date de validité doit être postérieure",
            ),
            (
                {"lines": [{"description": "X", "quantity": "1", "unit_price": "1000"}], "discount": "2000"},
                "remise ne peut pas dépasser",
            ),
            ({"lines": []}, "Ajoutez au moins une ligne valide"),
            (
                {"lines": [{"product_id": 999999, "description": "", "quantity": "1", "unit_price": "1000"}]},
                "produit introuvable",
            ),
        ]
        for kwargs, expected in cases:
            resp = self.create_quote(**kwargs)
            self.assertEqual(resp.status_code, 200, expected)
            self.assertIn(expected, resp.get_data(as_text=True), expected)
            self.assertEqual(self.quote_count(), before, expected)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM quote_items")["n"], 0)

    def test_modification_et_suppression_dun_brouillon(self):
        self.create_quote([{"description": "Originale", "quantity": "1", "unit_price": "1000"}])
        q = self.last_quote()
        detail = self.get(f"/devis/{q['id']}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn("Originale", detail.get_data(as_text=True))
        self.assertEqual(self.get(f"/devis/{q['id']}/modifier").status_code, 200)

        resp = self.edit_quote(
            q["id"],
            [{"description": "Prestation modifiée", "quantity": "4", "unit_price": "1000"}],
            notes="Mise à jour",
            tax_rate="10",
        )
        self.assertEqual(resp.status_code, 200)
        updated = self.last_quote()
        self.assertEqual(updated["id"], q["id"])
        self.assertEqual(updated["number"], q["number"])
        self.assertEqual(updated["status"], "draft")
        self.assertEqual(updated["notes"], "Mise à jour")
        self.assertEqual(
            (updated["subtotal"], updated["discount"], updated["tax_amount"], updated["total"]),
            (4000, 0, 400, 4400),
        )
        items = self.query_all("SELECT * FROM quote_items WHERE quote_id = ?", (q["id"],))
        self.assertEqual(len(items), 1)
        self.assertEqual(
            (items[0]["description"], items[0]["quantity"], items[0]["unit_price"], items[0]["line_total"]),
            ("Prestation modifiée", 4, 1000, 4000),
        )
        self.assertNotIn("Originale", self.get(f"/devis/{q['id']}").get_data(as_text=True))

        resp = self.post(f"/devis/{q['id']}/supprimer")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.query_one("SELECT id FROM quotes WHERE id = ?", (q["id"],)))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM quote_items WHERE quote_id = ?", (q["id"],))["n"], 0)
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 10)

    def test_statuts_accepte_refuse_et_restrictions(self):
        self.create_quote([{"description": "A", "quantity": "1", "unit_price": "1000"}])
        q1 = self.last_quote()
        self.accept_quote(q1["id"])
        accepted = self.query_one("SELECT * FROM quotes WHERE id = ?", (q1["id"],))
        self.assertEqual(accepted["status"], "accepted")
        self.assertIsNotNone(accepted["accepted_at"])
        self.assertIsNone(accepted["invoice_id"])

        # Un devis accepté n'est plus modifiable ni supprimable.
        edit_resp = self.get(f"/devis/{q1['id']}/modifier")
        self.assertEqual(edit_resp.status_code, 302)
        self.edit_quote(q1["id"], [{"description": "Tentative", "quantity": "9", "unit_price": "999"}])
        self.assertEqual(
            self.query_one("SELECT description FROM quote_items WHERE quote_id = ?", (q1["id"],))["description"],
            "A",
        )
        self.post(f"/devis/{q1['id']}/supprimer")
        self.assertIsNotNone(self.query_one("SELECT id FROM quotes WHERE id = ?", (q1["id"],)))

        # Un devis accepté peut encore être refusé avant conversion.
        self.post(f"/devis/{q1['id']}/refuser")
        refused = self.query_one("SELECT * FROM quotes WHERE id = ?", (q1["id"],))
        self.assertEqual(refused["status"], "refused")
        self.assertIsNotNone(refused["refused_at"])
        self.assertIsNone(refused["invoice_id"])
        self.assertIn("refusé", self.get(f"/devis/{q1['id']}").get_data(as_text=True).lower())
        self.accept_quote(q1["id"])
        self.assertEqual(self.query_one("SELECT status FROM quotes WHERE id = ?", (q1["id"],))["status"], "refused")
        self.assertNotIn("FAC-", self.get(f"/devis/{q1['id']}").get_data(as_text=True))

        # Un brouillon refusé ne peut plus être modifié ni supprimé.
        self.assertEqual(self.get(f"/devis/{q1['id']}/modifier").status_code, 302)
        self.post(f"/devis/{q1['id']}/supprimer")
        self.assertIsNotNone(self.query_one("SELECT id FROM quotes WHERE id = ?", (q1["id"],)))

    def test_conversion_cree_une_facture_brouillon_sans_effet(self):
        emails_before = self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"]
        valid_until = (self.today + timedelta(days=30)).isoformat()
        self.create_quote(
            [
                {"product_id": self.product_id, "description": "Produit Devis", "quantity": "3", "unit_price": "1000"},
                {"description": "Installation", "quantity": "1", "unit_price": "500"},
            ],
            valid_until=valid_until,
            discount="100",
            tax_rate="10",
            notes="Note conversion",
        )
        q = self.last_quote()
        self.assertEqual((q["subtotal"], q["discount"], q["tax_amount"], q["total"]), (3500, 100, 340, 3740))
        self.accept_quote(q["id"])

        resp = self.convert_quote(q["id"], follow=False)
        self.assertEqual(resp.status_code, 302)
        inv = self.last_invoice()
        self.assertTrue(resp.headers["Location"].endswith(f"/factures/{inv['id']}"))

        converted = self.query_one("SELECT * FROM quotes WHERE id = ?", (q["id"],))
        self.assertEqual(converted["status"], "converted")
        self.assertEqual(converted["invoice_id"], inv["id"])
        self.assertIsNotNone(converted["converted_at"])
        self.assertEqual(inv["company_id"], q["company_id"])
        self.assertEqual(inv["number"], f"FAC-{date.today().year}-0001")
        self.assertEqual(inv["status"], "draft")
        self.assertEqual(inv["client_id"], self.client_id)
        self.assertEqual(inv["issue_date"], self.today_iso)
        self.assertGreater(inv["due_date"], inv["issue_date"])
        self.assertEqual(inv["notes"], "Note conversion")
        self.assertEqual(
            (inv["subtotal"], inv["discount"], inv["tax_amount"], inv["total"], inv["amount_paid"]),
            (q["subtotal"], q["discount"], q["tax_amount"], q["total"], 0),
        )
        self.assertEqual(float(inv["tax_rate"]), float(q["tax_rate"]))
        self.assertEqual(inv["currency_code"], q["currency_code"])
        self.assertEqual(float(inv["exchange_rate"]), float(q["exchange_rate"]))
        self.assertEqual(inv["created_by"], self.user_id())
        self.assertIsNone(inv["sent_at"])
        self.assertIsNone(inv["snapshot"])
        quote_items = self.query_all("SELECT * FROM quote_items WHERE quote_id = ? ORDER BY position, id", (q["id"],))
        invoice_items = self.query_all("SELECT * FROM invoice_items WHERE invoice_id = ? ORDER BY position, id", (inv["id"],))
        self.assertEqual(len(invoice_items), len(quote_items))
        for qi, ii in zip(quote_items, invoice_items):
            self.assertEqual(
                (ii["description"], ii["quantity"], ii["unit_price"], ii["line_total"], ii["product_id"], ii["position"]),
                (qi["description"], qi["quantity"], qi["unit_price"], qi["line_total"], qi["product_id"], qi["position"]),
            )

        # Avant validation de la facture : aucun effet stock, paiement, encaissement ou e-mail.
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 10)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], 0)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM invoices WHERE status IN ('sent', 'partial', 'paid')")["n"], 0
        )
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"], emails_before)
        self.assertEqual(self.get(f"/factures/{inv['id']}").status_code, 200)
        self.assertIn(inv["number"], self.get(f"/devis/{q['id']}").get_data(as_text=True))

        # Après conversion, le devis est figé : ni modification, ni refus, ni suppression, ni reconversion.
        self.edit_quote(q["id"], [{"description": "Interdit", "quantity": "1", "unit_price": "1"}])
        self.assertEqual(
            self.query_one("SELECT total, status, invoice_id FROM quotes WHERE id = ?", (q["id"],))["total"],
            3740,
        )
        self.assertIn("déjà été converti", self.convert_quote(q["id"]).get_data(as_text=True))
        self.post(f"/devis/{q['id']}/refuser")
        self.post(f"/devis/{q['id']}/supprimer")
        after = self.query_one("SELECT status, invoice_id FROM quotes WHERE id = ?", (q["id"],))
        self.assertEqual((after["status"], after["invoice_id"]), ("converted", inv["id"]))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 1)

    def test_validation_ulterieure_decompte_le_stock_une_seule_fois(self):
        self.create_quote(
            [{"product_id": self.product_id, "description": "Produit Devis", "quantity": "3", "unit_price": "1000"}]
        )
        q = self.last_quote()
        self.accept_quote(q["id"])
        self.convert_quote(q["id"])
        inv = self.last_invoice()
        self.assertEqual(inv["status"], "draft")
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 10)

        resp = self.post(f"/factures/{inv['id']}/valider")
        self.assertEqual(resp.status_code, 200)
        validated = self.query_one("SELECT * FROM invoices WHERE id = ?", (inv["id"],))
        self.assertEqual(validated["status"], "sent")
        self.assertIsNotNone(validated["sent_at"])
        self.assertIsNotNone(validated["snapshot"])
        self.assertEqual(validated["amount_paid"], 0)
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 7)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], 0)

        # Reconversion ou revalidation : ni nouvelle facture, ni second décompte du stock.
        self.convert_quote(q["id"])
        self.post(f"/factures/{inv['id']}/valider")
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 1)
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 7)
        quote_state = self.query_one("SELECT status, invoice_id FROM quotes WHERE id = ?", (q["id"],))
        self.assertEqual((quote_state["status"], quote_state["invoice_id"]), ("converted", inv["id"]))

    def test_conversion_refusee_si_devis_non_accepte_ou_sans_ligne_valide(self):
        self.create_quote([{"description": "Brouillon", "quantity": "1", "unit_price": "1000"}])
        q1 = self.last_quote()
        resp = self.convert_quote(q1["id"])
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Seul un devis accepté", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT status FROM quotes WHERE id = ?", (q1["id"],))["status"], "draft")
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 0)

        self.create_quote([{"description": "Refusé", "quantity": "1", "unit_price": "1000"}])
        q2 = self.last_quote()
        self.accept_quote(q2["id"])
        self.post(f"/devis/{q2['id']}/refuser")
        resp = self.convert_quote(q2["id"])
        self.assertIn("Seul un devis accepté", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 0)

        self.create_quote([{"description": "Sans ligne", "quantity": "1", "unit_price": "1000"}])
        q3 = self.last_quote()
        conn = self.db()
        conn.execute("DELETE FROM quote_items WHERE quote_id = ?", (q3["id"],))
        conn.commit()
        conn.close()
        self.accept_quote(q3["id"])
        resp = self.convert_quote(q3["id"])
        self.assertIn("aucune ligne valide", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 0)
        state = self.query_one("SELECT status, invoice_id FROM quotes WHERE id = ?", (q3["id"],))
        self.assertEqual((state["status"], state["invoice_id"]), ("accepted", None))

    def test_double_conversion_sequentielle_une_seule_facture(self):
        self.create_quote([{"description": "Prestation", "quantity": "1", "unit_price": "1500"}])
        q = self.last_quote()
        self.accept_quote(q["id"])
        self.convert_quote(q["id"])
        inv = self.last_invoice()
        self.assertEqual(inv["status"], "draft")

        resp = self.convert_quote(q["id"])
        self.assertEqual(resp.status_code, 200)
        self.assertIn("déjà été converti", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 1)
        state = self.query_one("SELECT status, invoice_id FROM quotes WHERE id = ?", (q["id"],))
        self.assertEqual((state["status"], state["invoice_id"]), ("converted", inv["id"]))

    def test_double_conversion_simultanee_une_seule_facture(self):
        self.create_quote(
            [{"product_id": self.product_id, "description": "Produit Devis", "quantity": "2", "unit_price": "1000"}]
        )
        q = self.last_quote()
        self.accept_quote(q["id"])

        barrier = threading.Barrier(2, timeout=10)
        original = quotes.create_draft_invoice

        def synchronized_create(*args, **kwargs):
            barrier.wait()
            return original(*args, **kwargs)

        clients = [self.new_logged_in_client(), self.new_logged_in_client()]
        responses = []
        errors = []

        def run(client):
            try:
                responses.append(
                    client.post(f"/devis/{q['id']}/convertir", data={"csrf_token": "jeton"})
                )
            except Exception as exc:  # pragma: no cover - diagnostic en cas d'échec
                errors.append(exc)

        with mock.patch.object(quotes, "create_draft_invoice", synchronized_create):
            threads = [threading.Thread(target=run, args=(client,)) for client in clients]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertTrue(all(resp.status_code == 302 for resp in responses), [r.status_code for r in responses])
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM invoices")["n"], 1)
        inv = self.last_invoice()
        state = self.query_one("SELECT status, invoice_id FROM quotes WHERE id = ?", (q["id"],))
        self.assertEqual(state["status"], "converted")
        self.assertEqual(state["invoice_id"], inv["id"])
        self.assertEqual(inv["company_id"], q["company_id"])
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM invoice_items WHERE invoice_id = ?", (inv["id"],))["n"], 1
        )
        # La facture issue de la conversion reste un brouillon sans décompte de stock.
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 10)

    def test_liste_recherche_et_filtrage_par_statut(self):
        client_b = self.create_client("Client Beta")
        self.create_quote([{"description": "Alpha", "quantity": "1", "unit_price": "1000"}])
        q_a = self.last_quote()
        self.create_quote(
            [{"description": "Beta", "quantity": "1", "unit_price": "2000"}], client_id=client_b
        )
        q_b = self.last_quote()
        self.accept_quote(q_b["id"])

        all_html = self.get("/devis").get_data(as_text=True)
        self.assertIn(q_a["number"], all_html)
        self.assertIn(q_b["number"], all_html)
        self.assertIn("Client Devis", all_html)
        self.assertIn("Client Beta", all_html)

        draft_html = self.get("/devis?status=draft").get_data(as_text=True)
        self.assertIn(q_a["number"], draft_html)
        self.assertNotIn(q_b["number"], draft_html)
        accepted_html = self.get("/devis?status=accepted").get_data(as_text=True)
        self.assertIn(q_b["number"], accepted_html)
        self.assertNotIn(q_a["number"], accepted_html)
        refused_html = self.get("/devis?status=refused").get_data(as_text=True)
        self.assertIn("Aucun devis", refused_html)

        search_html = self.get("/devis", query_string={"q": "Beta"}).get_data(as_text=True)
        self.assertIn(q_b["number"], search_html)
        self.assertNotIn(q_a["number"], search_html)
        number_html = self.get("/devis", query_string={"q": q_a["number"]}).get_data(as_text=True)
        self.assertIn(q_a["number"], number_html)
        self.assertNotIn(q_b["number"], number_html)
        none_html = self.get("/devis", query_string={"q": "introuvable-xyz"}).get_data(as_text=True)
        self.assertIn("Aucun devis", none_html)

    def test_isolation_multi_entreprises_des_devis(self):
        self.create_quote(
            [{"product_id": self.product_id, "description": "Produit Devis", "quantity": "2", "unit_price": "1000"}]
        )
        q_a = self.last_quote()
        company_a = q_a["company_id"]

        resp = self.post(
            "/entreprises/nouvelle",
            {"name": "Beta Devis", "legal_form": "SARL", "country": "Sénégal", "base_currency": "XOF"},
        )
        self.assertEqual(resp.status_code, 200)
        company_b = self.query_one("SELECT id FROM companies WHERE name = 'Beta Devis' ORDER BY id DESC")["id"]
        self.assertNotEqual(company_a, company_b)

        list_html = self.get("/devis").get_data(as_text=True)
        self.assertNotIn(f"/devis/{q_a['id']}", list_html)
        self.assertNotIn("Client Devis", list_html)
        for path in (f"/devis/{q_a['id']}", f"/devis/{q_a['id']}/modifier", f"/devis/{q_a['id']}/impression"):
            self.assertEqual(self.get(path).status_code, 404, path)
        for path in (
            f"/devis/{q_a['id']}/accepter",
            f"/devis/{q_a['id']}/refuser",
            f"/devis/{q_a['id']}/supprimer",
            f"/devis/{q_a['id']}/convertir",
        ):
            self.assertEqual(self.post(path).status_code, 404, path)

        # Dans l'entreprise B, le client ou le produit de A est refusé.
        self.create_client("Client Beta")
        resp = self.create_quote(
            [{"description": "Tentative croisée", "quantity": "1", "unit_price": "1000"}],
            client_id=self.client_id,
        )
        self.assertIn("Client introuvable", resp.get_data(as_text=True))
        self.assertEqual(self.quote_count(), 1)
        resp = self.create_quote(
            [{"product_id": self.product_id, "description": "Tentative produit", "quantity": "1", "unit_price": "1000"}]
        )
        self.assertIn("produit introuvable", resp.get_data(as_text=True))
        self.assertEqual(self.quote_count(), 1)

        # Numérotation distincte par entreprise et devis B valide.
        client_b = self.query_one("SELECT id FROM clients WHERE company_id = ? AND name = 'Client Beta'", (company_b,))["id"]
        resp = self.create_quote(
            [{"description": "Devis Beta", "quantity": "1", "unit_price": "3000"}], client_id=client_b
        )
        self.assertEqual(resp.status_code, 200)
        q_b = self.last_quote()
        self.assertEqual(q_b["company_id"], company_b)
        self.assertEqual(q_b["number"], f"DEV-{date.today().year}-0001")
        self.assertNotEqual(q_b["id"], q_a["id"])

        # Retour dans A : le devis A est intact, le devis B inaccessible.
        self.post(f"/entreprises/{company_a}/selectionner")
        self.assertEqual(self.get(f"/devis/{q_a['id']}").status_code, 200)
        self.assertEqual(self.get(f"/devis/{q_b['id']}").status_code, 404)
        self.assertIn(f"/devis/{q_a['id']}", self.get("/devis").get_data(as_text=True))
        self.assertNotIn(f"/devis/{q_b['id']}", self.get("/devis").get_data(as_text=True))
        self.assertNotIn("Client Beta", self.get("/devis").get_data(as_text=True))

    def test_acces_anonyme_bloque_et_agent_dans_son_perimetre(self):
        self.create_quote([{"description": "Devis A", "quantity": "1", "unit_price": "1000"}])
        q_a = self.last_quote()

        resp = self.post(
            "/entreprises/nouvelle",
            {"name": "Gamma Devis", "legal_form": "SARL", "country": "Sénégal", "base_currency": "XOF"},
        )
        self.assertEqual(resp.status_code, 200)
        company_b = self.query_one("SELECT id FROM companies WHERE name = 'Gamma Devis' ORDER BY id DESC")["id"]
        client_b = self.create_client("Client Gamma")
        self.create_quote([{"description": "Devis B", "quantity": "1", "unit_price": "2000"}], client_id=client_b)
        q_b = self.last_quote()
        self.post(f"/entreprises/{q_a['company_id']}/selectionner")

        # Anonyme bloqué sur toutes les routes de devis.
        guest = self.app.test_client()
        for path in ("/devis", f"/devis/{q_a['id']}", f"/devis/{q_a['id']}/impression", "/devis/nouveau"):
            resp = guest.get(path)
            self.assertEqual(resp.status_code, 302, path)
            self.assertIn("/login", resp.headers["Location"])
        guest.get("/login")
        with guest.session_transaction() as sess:
            sess["_csrf"] = "jeton"
        resp = guest.post(f"/devis/{q_a['id']}/accepter", data={"csrf_token": "jeton"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])
        resp = guest.post("/devis/nouveau", data={"csrf_token": "jeton", "client_id": "1", "description": "X", "quantity": "1", "unit_price": "1"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])
        self.assertIsNone(self.query_one("SELECT accepted_at FROM quotes WHERE id = ?", (q_a["id"],))["accepted_at"])
        self.assertEqual(self.quote_count(), 2)

        # Agent membre de l'entreprise A : gère les devis de A mais pas ceux de Gamma.
        self.add_member("agent-devis@faktupro.test", "AgentPass123", "Agent Devis")
        agent_id = self.query_one("SELECT id FROM users WHERE email = ?", ("agent-devis@faktupro.test",))["id"]
        self.logout()
        self.login("agent-devis@faktupro.test", "AgentPass123")
        list_html = self.get("/devis").get_data(as_text=True)
        self.assertIn(f"/devis/{q_a['id']}", list_html)
        self.assertNotIn(f"/devis/{q_b['id']}", list_html)
        self.assertNotIn("Client Gamma", list_html)
        self.assertNotIn("Devis B", list_html)
        self.assertEqual(self.get(f"/devis/{q_a['id']}").status_code, 200)
        self.assertEqual(self.get(f"/devis/{q_b['id']}").status_code, 404)
        self.assertEqual(self.get(f"/devis/{q_b['id']}/impression").status_code, 404)
        self.assertEqual(self.convert_quote(q_b["id"], follow=False).status_code, 404)

        resp = self.edit_quote(
            q_a["id"],
            [{"description": "Devis A modifié", "quantity": "2", "unit_price": "1000"}],
            tax_rate="0",
        )
        self.assertEqual(resp.status_code, 200)

        # L'agent crée son propre devis, l'accepte et le convertit en facture.
        self.create_quote([{"description": "Devis Agent", "quantity": "1", "unit_price": "1500"}])
        q_agent = self.last_quote()
        self.assertEqual(q_agent["created_by"], agent_id)
        self.assertEqual(q_agent["company_id"], q_a["company_id"])
        self.accept_quote(q_agent["id"])
        resp = self.convert_quote(q_agent["id"], follow=False)
        self.assertEqual(resp.status_code, 302)
        inv = self.last_invoice()
        self.assertEqual(self.query_one("SELECT created_by FROM quotes WHERE id = ?", (q_agent["id"],))["created_by"], agent_id)
        self.assertEqual(self.query_one("SELECT created_by FROM invoices WHERE id = ?", (inv["id"],))["created_by"], agent_id)
        self.assertEqual(self.get(f"/factures/{inv['id']}").status_code, 200)
        state = self.query_one("SELECT status, invoice_id FROM quotes WHERE id = ?", (q_agent["id"],))
        self.assertEqual((state["status"], state["invoice_id"]), ("converted", inv["id"]))

    def test_plafond_de_credit_agent_controle_a_la_validation(self):
        self.post(f"/clients/{self.client_id}/credit", {"credit_limit": "5000"})
        self.create_invoice(
            self.client_id, [{"description": "Acompte", "quantity": "1", "unit_price": "2000"}], tax_rate="0"
        )
        first = self.last_invoice()
        self.post(f"/factures/{first['id']}/valider")
        self.assertEqual(self.query_one("SELECT status FROM invoices WHERE id = ?", (first["id"],))["status"], "sent")

        self.create_quote(
            [{"product_id": self.product_id, "description": "Produit Devis", "quantity": "4", "unit_price": "1000"}]
        )
        q = self.last_quote()
        self.accept_quote(q["id"])
        self.convert_quote(q["id"])
        inv = self.last_invoice()
        self.assertNotEqual(inv["id"], first["id"])
        self.assertEqual((inv["status"], inv["total"]), ("draft", 4000))

        self.add_member("agent-plafond@faktupro.test", "AgentPass123", "Agent Plafond")
        self.logout()
        self.login("agent-plafond@faktupro.test", "AgentPass123")
        resp = self.post(f"/factures/{inv['id']}/valider")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Plafond de crédit dépassé", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT status FROM invoices WHERE id = ?", (inv["id"],))["status"], "draft")
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 10)

        self.logout()
        self.login()
        resp = self.post(f"/factures/{inv['id']}/valider")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.query_one("SELECT status FROM invoices WHERE id = ?", (inv["id"],))["status"], "sent")
        self.assertEqual(self.query_one("SELECT stock FROM products WHERE id = ?", (self.product_id,))["stock"], 6)
        state = self.query_one("SELECT status, invoice_id FROM quotes WHERE id = ?", (q["id"],))
        self.assertEqual((state["status"], state["invoice_id"]), ("converted", inv["id"]))

    def test_impression_devis_sans_paiement_ni_email(self):
        emails_before = self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"]
        self.create_quote(
            [{"description": "Prestation Devis", "quantity": "2", "unit_price": "1000"}],
            notes="Conditions spéciales",
            valid_until=(self.today + timedelta(days=10)).isoformat(),
        )
        q = self.last_quote()
        self.accept_quote(q["id"])
        print_html = self.get(f"/devis/{q['id']}/impression").get_data(as_text=True)
        self.assertIn("<title>Devis", print_html)
        self.assertIn("DEVIS", print_html)
        self.assertNotIn("FACTURE", print_html.upper())
        for forbidden in ("Reste à payer", "Déjà payé", "Paiements reçus"):
            self.assertNotIn(forbidden, print_html)
        self.assertNotIn("paiement", print_html.lower())
        for expected in (q["number"], "Client Devis", "Prestation Devis", "2 000 FCFA", "Conditions spéciales", "Arrêté le présent devis"):
            self.assertIn(expected, print_html)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"], emails_before)
        self.convert_quote(q["id"])
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM email_outbox")["n"], emails_before)

    def test_migrations_devis_idempotentes_et_sans_perte_de_donnees(self):
        from faktupro import db as db_module

        self.create_quote(
            [{"description": "Conservée", "quantity": "2", "unit_price": "1000"}], notes="Avant migration"
        )
        q = self.last_quote()
        self.assertEqual(self.get(f"/devis/{q['id']}/modifier").status_code, 200)

        db_module.init_db(self.db_path)
        db_module.init_db(self.db_path)
        second_app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.db_path,
                "SECRET_KEY": "second-app-not-for-production",
                "APP_ENV": "testing",
                "IS_PRODUCTION": False,
                "WTF_CSRF_ENABLED": True,
            }
        )
        self.assertIsNotNone(second_app)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            self.assertTrue({"quotes", "quote_items"} <= tables)
            indexes = {
                r["name"]: r["sql"]
                for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index'").fetchall()
            }
            for name in ("uq_invoices_id_company", "uq_quotes_company_invoice", "idx_quotes_company", "idx_quote_items_quote"):
                self.assertIn(name, indexes)
            self.assertIn("WHERE invoice_id IS NOT NULL", indexes["uq_quotes_company_invoice"])
            rows = conn.execute("SELECT * FROM quotes").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["id"], rows[0]["number"], rows[0]["notes"]), (q["id"], q["number"], "Avant migration"))
            items = conn.execute("SELECT * FROM quote_items WHERE quote_id = ?", (q["id"],)).fetchall()
            self.assertEqual([(i["description"], i["quantity"], i["unit_price"]) for i in items], [("Conservée", 2, 1000)])
        finally:
            conn.close()

    def test_contraintes_bdd_unicite_lien_et_protections_suppression(self):
        self.create_quote(
            [{"product_id": self.product_id, "description": "Produit Devis", "quantity": "1", "unit_price": "1000"}]
        )
        q = self.last_quote()
        self.accept_quote(q["id"])
        self.convert_quote(q["id"])
        inv = self.last_invoice()

        # Un client ne portant qu'un devis brouillon ne peut pas être supprimé.
        client_quote_only = self.create_client("Client Devis Seul")
        self.create_quote(
            [{"description": "Brouillon lié", "quantity": "1", "unit_price": "500"}], client_id=client_quote_only
        )
        draft_quote = self.last_quote()
        resp = self.post(f"/clients/{client_quote_only}/supprimer")
        self.assertIn("Impossible de supprimer", resp.get_data(as_text=True))
        self.assertIsNotNone(self.query_one("SELECT id FROM clients WHERE id = ?", (client_quote_only,)))

        # La facture liée à un devis converti ne peut pas être supprimée.
        resp = self.post(f"/factures/{inv['id']}/supprimer")
        self.assertIn("Impossible de supprimer", resp.get_data(as_text=True))
        self.assertIsNotNone(self.query_one("SELECT id FROM invoices WHERE id = ?", (inv["id"],)))
        resp = self.post(f"/clients/{self.client_id}/supprimer")
        self.assertIn("Impossible de supprimer", resp.get_data(as_text=True))
        self.assertIsNotNone(self.query_one("SELECT id FROM clients WHERE id = ?", (self.client_id,)))

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM invoices WHERE id = ?", (inv["id"],))
            conn.rollback()

            # Statut converti exige un lien, et un lien est interdit hors statut converti.
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE quotes SET invoice_id = NULL WHERE id = ?", (q["id"],))
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE quotes SET invoice_id = ? WHERE id = ?",
                    (inv["id"], draft_quote["id"]),
                )
            conn.rollback()

            # Unicité : deux devis d'une même entreprise ne peuvent pas pointer vers la même facture.
            self.create_quote([{"description": "Second devis", "quantity": "1", "unit_price": "1000"}])
            q2 = self.last_quote()
            self.accept_quote(q2["id"])
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE quotes SET status = 'converted', invoice_id = ?, converted_at = datetime('now') WHERE id = ?",
                    (inv["id"], q2["id"]),
                )
            conn.rollback()
            q2_state = conn.execute("SELECT status, invoice_id FROM quotes WHERE id = ?", (q2["id"],)).fetchone()
            self.assertEqual((q2_state["status"], q2_state["invoice_id"]), ("accepted", None))

            # Lien croisé interdit par la clé étrangère composite (invoice_id, company_id).
            cur = conn.execute(
                "INSERT INTO companies (name, slug, base_currency) VALUES ('DB Cross', 'db-cross', 'XOF')"
            )
            company_b = cur.lastrowid
            cur = conn.execute(
                "INSERT INTO clients (company_id, name) VALUES (?, 'Client DB B')", (company_b,)
            )
            client_b = cur.lastrowid
            cur = conn.execute(
                """
                INSERT INTO invoices (company_id, number, client_id, status, issue_date, due_date,
                                      subtotal, discount, tax_rate, tax_amount, total, amount_paid,
                                      currency_code, exchange_rate)
                VALUES (?, 'FAC-DB-B', ?, 'draft', ?, ?, 0, 0, 0, 0, 0, 0, 'XOF', 1)
                """,
                (company_b, client_b, self.today_iso, self.due_iso),
            )
            invoice_b = cur.lastrowid
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO quotes (company_id, number, client_id, status, issue_date,
                                        subtotal, discount, tax_rate, tax_amount, total,
                                        currency_code, exchange_rate, invoice_id)
                    VALUES (?, 'DEV-CROSS', ?, 'converted', ?, 0, 0, 0, 0, 0, 'XOF', 1, ?)
                    """,
                    (q["company_id"], self.client_id, self.today_iso, invoice_b),
                )
            conn.rollback()
        finally:
            conn.close()

    def test_devise_multidevise_et_conversion_coherente(self):
        resp = self.post("/admin/devises", {"currency_code": "EUR", "rate_to_base": "655.957"})
        self.assertEqual(resp.status_code, 200)
        resp = self.create_quote(
            [{"description": "Conseil", "quantity": "1", "unit_price": "10.00"}], currency_code="USD"
        )
        self.assertIn("pas activée pour votre entreprise", resp.get_data(as_text=True))
        self.assertEqual(self.quote_count(), 0)

        resp = self.create_quote(
            [{"description": "Conseil", "quantity": "1", "unit_price": "10.00"}],
            currency_code="EUR",
            tax_rate="0",
            discount="0",
        )
        self.assertEqual(resp.status_code, 200)
        q = self.last_quote()
        self.assertEqual(q["currency_code"], "EUR")
        self.assertEqual((q["subtotal"], q["total"]), (1000, 1000))
        self.assertAlmostEqual(float(q["exchange_rate"]), 655.957, places=3)
        self.assertIn("10,00 €", self.get(f"/devis/{q['id']}").get_data(as_text=True))
        self.accept_quote(q["id"])
        self.convert_quote(q["id"])
        inv = self.last_invoice()
        self.assertEqual(inv["currency_code"], "EUR")
        self.assertEqual((inv["status"], inv["total"], inv["amount_paid"]), ("draft", 1000, 0))
        self.assertAlmostEqual(float(inv["exchange_rate"]), 655.957, places=3)
        item = self.query_one("SELECT unit_price, line_total FROM invoice_items WHERE invoice_id = ?", (inv["id"],))
        self.assertEqual((item["unit_price"], item["line_total"]), (1000, 1000))

        self.post(f"/factures/{inv['id']}/valider")
        self.assertEqual(self.query_one("SELECT status FROM invoices WHERE id = ?", (inv["id"],))["status"], "sent")
        self.assertIn("6 560 FCFA", self.get("/dashboard").get_data(as_text=True))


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
