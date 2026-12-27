"""Tests du lot « Mouvements de stock et historique traçable du stock »."""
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

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from invite_helper import add_member  # noqa: E402
from faktupro import backups, create_app, db as db_module  # noqa: E402
from faktupro.db import init_db  # noqa: E402
from faktupro.utils import PAYMENT_METHODS  # noqa: E402
from tools import migrate_sqlite_to_postgres as migrate_tool  # noqa: E402


def body(resp) -> str:
    return html.unescape(resp.get_data(as_text=True))


class StockMovements(unittest.TestCase):
    add_member = add_member

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_stock_movements.sqlite")
        with mock.patch.dict(
            os.environ,
            {"DATABASE_URL": "", "FAKTUPRO_TEST_DATABASE_URL": ""},
            clear=False,
        ):
            self.app = create_app(
                {
                    "TESTING": True,
                    "DATABASE": self.db_path,
                    "DATABASE_URL": "",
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

    def execute_many(self, sql, rows):
        conn = self.db()
        try:
            conn.executemany(sql, rows)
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

    def switch_to_agent(self, email="agent@faktupro.test", name="Agent Test"):
        self.add_member(email, "AgentPass123", name)
        self.logout()
        resp = self.login(email, "AgentPass123")
        self.assertEqual(resp.status_code, 200)

    def create_client(self, name="Client Test"):
        resp = self.post(
            "/clients/nouveau",
            {
                "name": name, "company": "", "email": "", "phone": "",
                "address": "", "city": "", "ninea": "", "notes": "",
            },
        )
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT id FROM clients WHERE name = ? ORDER BY id DESC", (name,))
        self.assertIsNotNone(row)
        return row["id"]

    def create_product(
        self,
        name="Produit Test",
        price="1000",
        stock="10",
        *,
        is_service=False,
        is_active=True,
        sku="",
    ):
        payload = {
            "name": name, "sku": sku, "category": "Divers", "unit": "pièce",
            "description": "Description de test", "price": price, "cost": "500",
            "stock": stock, "stock_alert": "1",
        }
        if is_service:
            payload["is_service"] = "1"
        if is_active:
            payload["is_active"] = "1"
        resp = self.post("/produits/nouveau", payload)
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT id FROM products WHERE name = ? ORDER BY id DESC", (name,))
        self.assertIsNotNone(row)
        return row["id"]

    def edit_product(
        self,
        product_id: int,
        name: str = "Produit Test",
        *,
        price="1000",
        stock="10",
        stock_note=None,
        stock_alert="1",
        is_service=False,
        is_active=True,
        sku="",
    ):
        payload = {
            "name": name, "sku": sku, "category": "Divers", "unit": "pièce",
            "description": "Description de test", "price": price, "cost": "500",
            "stock": stock, "stock_alert": stock_alert,
        }
        if stock_note is not None:
            payload["stock_note"] = stock_note
        if is_service:
            payload["is_service"] = "1"
        if is_active:
            payload["is_active"] = "1"
        resp = self.post(f"/produits/{product_id}/modifier", payload)
        self.assertEqual(resp.status_code, 200)
        return resp

    def create_invoice(self, client_id, lines, *, tax_rate="0", discount="0"):
        data = {
            "client_id": str(client_id),
            "issue_date": self.today_iso,
            "due_date": self.due_iso,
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

    def line(self, product_id, quantity="1", unit_price="1000", description="Produit"):
        return {
            "product_id": product_id,
            "description": description,
            "quantity": quantity,
            "unit_price": unit_price,
        }

    def adjust_stock(self, product_id, direction, quantity, note, client=None):
        return self.post(
            "/stock/ajuster",
            {
                "product_id": str(product_id),
                "direction": direction,
                "quantity": str(quantity),
                "note": note,
            },
            client=client,
        )

    def pay(self, invoice_id, amount, reference="PAIEMENT-1"):
        return self.post(
            f"/factures/{invoice_id}/paiements",
            {
                "amount": str(amount),
                "method": PAYMENT_METHODS[0],
                "reference": reference,
                "paid_at": self.today_iso,
                "idempotency_key": secrets.token_urlsafe(24),
            },
        )

    def movements(self, where="", params=()):
        return self.query_all(
            f"SELECT * FROM stock_movements {where} ORDER BY id", params
        )

    def movement_count(self):
        return self.query_one("SELECT COUNT(*) AS n FROM stock_movements")["n"]

    def activity_count(self):
        return self.query_one("SELECT COUNT(*) AS n FROM activity_log")["n"]

    # ------------------------------------------------------------------
    # 1. Création produit : mouvement initial si stock > 0 et stockable
    # ------------------------------------------------------------------
    def test_creation_records_initial_movement_only_for_stockable_positive_stock(self):
        cid = self.setup_admin()
        admin_id = self.admin_id()
        product_id = self.create_product("Produit Stock 20", stock="20")
        rows = self.movements("WHERE product_id = ?", (product_id,))
        self.assertEqual(len(rows), 1)
        movement = rows[0]
        self.assertEqual(movement["company_id"], cid)
        self.assertEqual(movement["product_id"], product_id)
        self.assertEqual(movement["product_label"], "Produit Stock 20")
        self.assertEqual(movement["movement_type"], "initial")
        self.assertEqual(movement["quantity_delta"], 20)
        self.assertEqual(movement["stock_after"], 20)
        self.assertIsNone(movement["invoice_id"])
        self.assertEqual(movement["note"], "Stock initial à la création du produit")
        self.assertEqual(movement["created_by"], admin_id)
        self.assertTrue(movement["created_at"])

        before = self.movement_count()
        zero_id = self.create_product("Produit Stock 0", stock="0")
        service_id = self.create_product("Service Stock", stock="7", is_service=True)
        self.assertEqual(self.movements("WHERE product_id = ?", (zero_id,)), [])
        self.assertEqual(self.movements("WHERE product_id = ?", (service_id,)), [])
        self.assertEqual(self.movement_count(), before)
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (zero_id,))["stock"], 0
        )

    # ------------------------------------------------------------------
    # 2. Modification fiche produit : ajustement si stock modifié
    # ------------------------------------------------------------------
    def test_edit_records_adjustment_only_when_stock_changes_for_stocked_product(self):
        self.setup_admin()
        product_id = self.create_product("Produit Édition", stock="20")
        self.edit_product(
            product_id, "Produit Édition", stock="35", stock_note="Inventaire physique"
        )
        rows = self.movements("WHERE product_id = ?", (product_id,))
        self.assertEqual(len(rows), 2)
        adjustment = rows[-1]
        self.assertEqual(adjustment["movement_type"], "adjustment")
        self.assertEqual(adjustment["quantity_delta"], 15)
        self.assertEqual(adjustment["stock_after"], 35)
        self.assertEqual(adjustment["note"], "Inventaire physique")
        self.assertIsNone(adjustment["invoice_id"])

        # Même stock : aucun nouveau mouvement, même si d'autres champs changent.
        self.edit_product(
            product_id, "Produit Édition Renommé", price="1500", stock="35",
            stock_note="Motif ignoré",
        )
        self.assertEqual(len(self.movements("WHERE product_id = ?", (product_id,))), 2)

        # Baisse avec motif vide : motif par défaut.
        self.edit_product(product_id, "Produit Édition Renommé", price="1500", stock="30")
        rows = self.movements("WHERE product_id = ?", (product_id,))
        self.assertEqual(len(rows), 3)
        last = rows[-1]
        self.assertEqual(last["movement_type"], "adjustment")
        self.assertEqual(last["quantity_delta"], -5)
        self.assertEqual(last["stock_after"], 30)
        self.assertEqual(last["note"], "Ajustement manuel via la fiche produit")

        # Service : aucun mouvement même si le champ stock change.
        service_id = self.create_product("Service Édition", stock="5", is_service=True)
        self.edit_product(
            service_id, "Service Édition", stock="9", stock_note="Service",
            is_service=True,
        )
        self.assertEqual(self.movements("WHERE product_id = ?", (service_id,)), [])

    # ------------------------------------------------------------------
    # 3. Rôles sur /stock et POST manuel réservé admin
    # ------------------------------------------------------------------
    def test_stock_page_roles_and_agent_adjustment_forbidden(self):
        self.setup_admin()
        product_id = self.create_product("Produit Rôles", stock="10")
        resp = self.get("/stock")
        self.assertEqual(resp.status_code, 200)
        page = body(resp)
        self.assertIn("Le stock affiché sur les produits reste le stock actuel.", page)
        self.assertIn("L'historique détaille les mouvements enregistrés.", page)
        self.assertIn("Enregistrer une entrée ou un ajustement de stock", page)
        self.assertIn("Produit Rôles", page)
        self.assertIn("+10", page)
        self.assertIn("Stock initial", page)
        self.assertIn('href="/stock"', page)

        self.switch_to_agent()
        agent_resp = self.get("/stock")
        self.assertEqual(agent_resp.status_code, 200)
        agent_page = body(agent_resp)
        self.assertIn("Produit Rôles", agent_page)
        self.assertIn('href="/stock"', agent_page)
        self.assertNotIn("Enregistrer une entrée ou un ajustement de stock", agent_page)

        count_before = self.movement_count()
        resp = self.adjust_stock(product_id, "in", 5, "Tentative agent")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.movement_count(), count_before)
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 10
        )

        anon = self.app.test_client()
        resp = anon.get("/stock")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

    # ------------------------------------------------------------------
    # 4. Ajustement manuel : entrée, sortie refusée, validations
    # ------------------------------------------------------------------
    def test_manual_adjustment_entry_and_refused_outflow_without_movement(self):
        self.setup_admin()
        cid = self.setup_admin() if False else None  # noqa: F841 - lisibilité
        admin_id = self.admin_id()
        product_id = self.create_product("Produit Manuel", stock="5")
        activity_before = self.activity_count()
        resp = self.adjust_stock(product_id, "in", 10, "Réception fournisseur")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Ajustement de stock enregistré", body(resp))
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 15
        )
        rows = self.movements("WHERE product_id = ?", (product_id,))
        self.assertEqual(len(rows), 2)
        movement = rows[-1]
        self.assertEqual(movement["movement_type"], "adjustment")
        self.assertEqual(movement["quantity_delta"], 10)
        self.assertEqual(movement["stock_after"], 15)
        self.assertEqual(movement["note"], "Réception fournisseur")
        self.assertEqual(movement["created_by"], admin_id)
        self.assertIsNone(movement["invoice_id"])

        self.assertEqual(self.activity_count(), activity_before + 1)
        log = self.query_one("SELECT * FROM activity_log ORDER BY id DESC LIMIT 1")
        self.assertEqual(log["action"], "ajustement_stock")
        self.assertIn("Produit Manuel", log["details"])
        self.assertIn("+10", log["details"])
        self.assertIn("Réception fournisseur", log["details"])

        # Sortie supérieure au stock : refusée, aucun mouvement, aucun journal.
        count_before = self.movement_count()
        activity_before = self.activity_count()
        resp = self.adjust_stock(product_id, "out", 50, "Sortie trop grande")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(
            "Stock insuffisant pour cet ajustement : il ne peut pas devenir négatif",
            body(resp),
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 15
        )
        self.assertEqual(self.movement_count(), count_before)
        self.assertEqual(self.activity_count(), activity_before)

        # Motif obligatoire (non vide après strip) et 300 caractères maximum.
        for bad_note in ("", "   ", "x" * 301):
            resp = self.adjust_stock(product_id, "in", 2, bad_note)
            self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.movement_count(), count_before)

        # Produits service ou inactifs refusés.
        service_id = self.create_product("Service Manuel", stock="8", is_service=True)
        inactive_id = self.create_product("Produit Inactif", stock="4", is_active=False)
        for bad_product in (service_id, inactive_id):
            resp = self.adjust_stock(bad_product, "in", 2, "Interdit")
            self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (service_id,))["stock"], 8
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (inactive_id,))["stock"], 4
        )
        self.assertEqual(len(self.movements("WHERE product_id = ?", (product_id,))), 2)
        self.assertEqual(self.movements("WHERE product_id = ?", (service_id,)), [])
        self.assertEqual(len(self.movements("WHERE product_id = ?", (inactive_id,))), 1)

        # POST sur /stock (alias) fonctionne aussi.
        resp = self.post(
            "/stock",
            {
                "product_id": str(product_id), "direction": "out",
                "quantity": "3", "note": "Casse constatée",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 12
        )
        last = self.movements("WHERE product_id = ?", (product_id,))[-1]
        self.assertEqual(last["quantity_delta"], -3)
        self.assertEqual(last["stock_after"], 12)
        self.assertEqual(last["note"], "Casse constatée")

    # ------------------------------------------------------------------
    # 5. Validation facture : invoice_sale exacts, agrégation et double validation
    # ------------------------------------------------------------------
    def test_invoice_validation_creates_exact_sale_movements_once(self):
        cid = self.setup_admin()
        admin_id = self.admin_id()
        client_id = self.create_client("Client Vente")
        product_a = self.create_product("Produit Vente A", stock="20")
        product_b = self.create_product("Produit Vente B", stock="10")
        service_id = self.create_product("Service Vente", stock="5", is_service=True)
        invoice_id = self.create_invoice(
            client_id,
            [
                self.line(product_a, "2", "1000", "Produit Vente A"),
                self.line(product_a, "3", "1000", "Produit Vente A bis"),
                self.line(product_b, "4", "500", "Produit Vente B"),
                self.line(service_id, "2", "200", "Service Vente"),
            ],
        )
        number = self.query_one("SELECT number FROM invoices WHERE id = ?", (invoice_id,))["number"]
        self.assertEqual(
            self.movements("WHERE invoice_id = ?", (invoice_id,)), []
        )
        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "sent",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_a,))["stock"], 15
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_b,))["stock"], 6
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (service_id,))["stock"], 5
        )
        rows = self.movements("WHERE invoice_id = ?", (invoice_id,))
        self.assertEqual(len(rows), 2)
        by_product = {row["product_id"]: row for row in rows}
        self.assertNotIn(service_id, by_product)
        for product_id, label, qty, after in (
            (product_a, "Produit Vente A", 5, 15),
            (product_b, "Produit Vente B", 4, 6),
        ):
            movement = by_product[product_id]
            self.assertEqual(movement["movement_type"], "invoice_sale")
            self.assertEqual(movement["product_label"], label)
            self.assertEqual(movement["quantity_delta"], -qty)
            self.assertEqual(movement["stock_after"], after)
            self.assertEqual(movement["invoice_id"], invoice_id)
            self.assertEqual(movement["note"], f"Validation facture {number}")
            self.assertEqual(movement["created_by"], admin_id)
        self.assertEqual(sum(abs(row["quantity_delta"]) for row in rows), 9)
        page = body(self.get("/stock"))
        self.assertIn(f'href="/factures/{invoice_id}"', page)

        # Double validation : aucun second mouvement ni second décompte.
        total_before = self.movement_count()
        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertIn("plus en brouillon", body(resp))
        self.assertEqual(self.movement_count(), total_before)
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_a,))["stock"], 15
        )

        # Stock insuffisant : transaction annulée, aucun mouvement de vente.
        small = self.create_product("Produit Petite Quantité", stock="2")
        invoice_small = self.create_invoice(
            client_id, [self.line(small, "5", "1000", "Produit Petite Quantité")]
        )
        resp = self.post(f"/factures/{invoice_small}/valider")
        self.assertIn("Stock insuffisant", body(resp))
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_small,))["status"],
            "draft",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (small,))["stock"], 2
        )
        self.assertEqual(self.movements("WHERE invoice_id = ?", (invoice_small,)), [])
        self.assertIsNone(cid and None)

    # ------------------------------------------------------------------
    # 6. Annulation facture impayée : invoice_cancel unique
    # ------------------------------------------------------------------
    def test_invoice_cancel_restores_stock_and_records_single_cancel_movement(self):
        self.setup_admin()
        admin_id = self.admin_id()
        client_id = self.create_client("Client Annulation")
        product_id = self.create_product("Produit Annulation", stock="20")
        invoice_id = self.issue_invoice(
            client_id, [self.line(product_id, "4", "1000", "Produit Annulation")]
        )
        number = self.query_one("SELECT number FROM invoices WHERE id = ?", (invoice_id,))["number"]
        self.assertIn(
            -4,
            [row["quantity_delta"] for row in self.movements("WHERE invoice_id = ?", (invoice_id,))],
        )
        resp = self.post(f"/factures/{invoice_id}/annuler")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "cancelled",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 20
        )
        cancels = self.query_all(
            "SELECT * FROM stock_movements WHERE invoice_id = ? AND movement_type = 'invoice_cancel'",
            (invoice_id,),
        )
        self.assertEqual(len(cancels), 1)
        cancel = cancels[0]
        self.assertEqual(cancel["product_id"], product_id)
        self.assertEqual(cancel["product_label"], "Produit Annulation")
        self.assertEqual(cancel["quantity_delta"], 4)
        self.assertEqual(cancel["stock_after"], 20)
        self.assertEqual(cancel["note"], f"Annulation facture {number} — retour en stock")
        self.assertEqual(cancel["created_by"], admin_id)

        count_before = self.movement_count()
        resp = self.post(f"/factures/{invoice_id}/annuler")
        self.assertIn("ne peut pas être annulée", body(resp))
        self.assertEqual(self.movement_count(), count_before)
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 20
        )

    # ------------------------------------------------------------------
    # 7. Facture partiellement ou totalement payée : annulation refusée
    # ------------------------------------------------------------------
    def test_paid_or_partial_invoice_cannot_be_cancelled_without_movement(self):
        self.setup_admin()
        client_id = self.create_client("Client Payé")
        product_id = self.create_product("Produit Payé", stock="10")
        invoice_id = self.issue_invoice(
            client_id, [self.line(product_id, "2", "1000", "Produit Payé")]
        )
        self.assertEqual(self.pay(invoice_id, 500, "ACOMPTE-1").status_code, 200)
        invoice = self.query_one(
            "SELECT status, amount_paid FROM invoices WHERE id = ?", (invoice_id,)
        )
        self.assertEqual((invoice["status"], invoice["amount_paid"]), ("partial", 500))

        count_before = self.movement_count()
        resp = self.post(f"/factures/{invoice_id}/annuler")
        self.assertIn("a déjà reçu des paiements", body(resp))
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "partial",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 8
        )
        self.assertEqual(self.movement_count(), count_before)

        self.assertEqual(self.pay(invoice_id, 1500, "SOLDE-1").status_code, 200)
        invoice = self.query_one(
            "SELECT status, amount_paid FROM invoices WHERE id = ?", (invoice_id,)
        )
        self.assertEqual((invoice["status"], invoice["amount_paid"]), ("paid", 2000))
        resp = self.post(f"/factures/{invoice_id}/annuler")
        self.assertIn("ne peut pas être annulée", body(resp))
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "paid",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 8
        )
        self.assertEqual(self.movement_count(), count_before)

    # ------------------------------------------------------------------
    # 8. Devis -> brouillon : aucun mouvement ; validation : vente décomptée
    # ------------------------------------------------------------------
    def test_quote_conversion_has_no_movement_until_invoice_validation(self):
        self.setup_admin()
        admin_id = self.admin_id()
        client_id = self.create_client("Client Devis Stock")
        product_id = self.create_product("Produit Devis Stock", stock="10")
        self.assertEqual(self.movement_count(), 1)

        quote_payload = {
            "client_id": str(client_id),
            "issue_date": self.today_iso,
            "valid_until": (self.today + timedelta(days=15)).isoformat(),
            "notes": "",
            "discount": "0",
            "tax_rate": "0",
            "currency_code": "XOF",
            "product_id": [str(product_id)],
            "description": ["Produit Devis Stock"],
            "quantity": ["3"],
            "unit_price": ["1000"],
        }
        resp = self.post("/devis/nouveau", quote_payload)
        self.assertEqual(resp.status_code, 200)
        quote_id = self.query_one("SELECT id FROM quotes ORDER BY id DESC LIMIT 1")["id"]
        self.assertEqual(self.post(f"/devis/{quote_id}/accepter").status_code, 200)
        self.assertEqual(self.post(f"/devis/{quote_id}/convertir").status_code, 200)
        invoice = self.query_one("SELECT id, number, status FROM invoices ORDER BY id DESC LIMIT 1")
        self.assertEqual(invoice["status"], "draft")
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 10
        )
        self.assertEqual(self.movement_count(), 1)
        self.assertEqual(self.movements("WHERE invoice_id IS NOT NULL"), [])

        resp = self.post(f"/factures/{invoice['id']}/valider")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice["id"],))["status"],
            "sent",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 7
        )
        rows = self.movements("WHERE invoice_id = ?", (invoice["id"],))
        self.assertEqual(len(rows), 1)
        movement = rows[0]
        self.assertEqual(movement["movement_type"], "invoice_sale")
        self.assertEqual(movement["quantity_delta"], -3)
        self.assertEqual(movement["stock_after"], 7)
        self.assertEqual(movement["note"], f"Validation facture {invoice['number']}")
        self.assertEqual(movement["created_by"], admin_id)

    # ------------------------------------------------------------------
    # 9. Suppression d'un produit non facturé avec historique
    # ------------------------------------------------------------------
    def test_delete_unbilled_product_keeps_history_and_stock_page_has_no_dead_link(self):
        self.setup_admin()
        product_id = self.create_product("Produit Supprimé", stock="10")
        self.assertEqual(
            self.adjust_stock(product_id, "in", 5, "Ajustement avant suppression").status_code,
            200,
        )
        self.assertEqual(
            len(self.movements("WHERE product_id = ?", (product_id,))), 2
        )
        resp = self.post(f"/produits/{product_id}/supprimer")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Produit « Produit Supprimé » supprimé.", body(resp))
        self.assertIsNone(
            self.query_one("SELECT id FROM products WHERE id = ?", (product_id,))
        )
        rows = self.movements("WHERE product_id = ?", (product_id,))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["product_label"] == "Produit Supprimé" for row in rows))

        page = body(self.get("/stock"))
        self.assertIn("Produit Supprimé", page)
        self.assertNotIn(f'href="/produits/{product_id}/modifier"', page)

        # Référence de facture disparue ou hors entreprise : pas de lien mort.
        self.execute(
            "UPDATE stock_movements SET invoice_id = 999999 WHERE id = ?", (rows[0]["id"],)
        )
        page = body(self.get("/stock"))
        self.assertNotIn('/factures/999999', page)

    # ------------------------------------------------------------------
    # 10. Isolation multi-entreprises GET / POST / filtre product_id
    # ------------------------------------------------------------------
    def test_company_isolation_for_listing_adjustment_and_product_filter(self):
        cid_a = self.setup_admin()
        client_a = self.create_client("Client Alpha Iso")
        product_a = self.create_product("Produit Alpha Stock", stock="10")
        self.assertEqual(
            self.adjust_stock(product_a, "in", 2, "Ajustement Alpha").status_code, 200
        )
        draft_invoice_a = self.create_invoice(
            client_a, [self.line(product_a, "1", "1000", "Produit Alpha Stock")]
        )
        self.assertEqual(len(self.movements("WHERE company_id = ?", (cid_a,))), 2)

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

        product_b = self.create_product("Produit Beta Stock", stock="7")
        # Lien vers une facture d'une autre entreprise : jamais cliquable.
        self.execute(
            "INSERT INTO stock_movements (company_id, product_id, product_label, movement_type, "
            "quantity_delta, stock_after, invoice_id, note, created_by) "
            "VALUES (?, ?, 'Produit Beta Stock', 'adjustment', 1, 8, ?, 'Test lien facture', ?)",
            (cid_b, product_b, draft_invoice_a, self.admin_id()),
        )
        page_b = body(self.get("/stock"))
        self.assertIn("Produit Beta Stock", page_b)
        self.assertIn("Test lien facture", page_b)
        self.assertNotIn("Produit Alpha Stock", page_b)
        self.assertNotIn("Ajustement Alpha", page_b)
        self.assertNotIn(f'href="/factures/{draft_invoice_a}"', page_b)

        filtered_b = self.get(f"/stock?product_id={product_a}")
        self.assertEqual(filtered_b.status_code, 200)
        filtered_b_body = body(filtered_b)
        self.assertNotIn("Produit Alpha Stock", filtered_b_body)
        self.assertIn("Aucun mouvement trouvé", filtered_b_body)

        stock_a_before = self.query_one(
            "SELECT stock FROM products WHERE id = ?", (product_a,)
        )["stock"]
        movements_a_before = len(self.movements("WHERE company_id = ?", (cid_a,)))
        resp = self.adjust_stock(product_a, "in", 4, "Intrusion")
        self.assertIn("introuvable dans cette entreprise", body(resp))
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_a,))["stock"],
            stock_a_before,
        )
        self.assertEqual(
            len(self.movements("WHERE company_id = ?", (cid_a,))), movements_a_before
        )
        self.assertEqual(len(self.movements("WHERE company_id = ?", (cid_b,))), 2)

        resp = self.post(f"/entreprises/{cid_a}/selectionner")
        self.assertEqual(resp.status_code, 200)
        product_a2 = self.create_product("Produit Alpha Deux", stock="5")
        filtered_a = body(self.get(f"/stock?product_id={product_a}"))
        self.assertIn(f'href="/produits/{product_a}/modifier"', filtered_a)
        self.assertNotIn(f'href="/produits/{product_a2}/modifier"', filtered_a)
        self.assertIn("Ajustement Alpha", filtered_a)
        typed_a = body(self.get("/stock?movement_type=adjustment"))
        self.assertIn("Ajustement Alpha", typed_a)
        self.assertNotIn("Stock initial à la création du produit", typed_a)

    # ------------------------------------------------------------------
    # 11. Pagination 50/page et conservation des filtres
    # ------------------------------------------------------------------
    def test_pagination_fifty_per_page_keeps_filters(self):
        cid = self.setup_admin()
        admin_id = self.admin_id()
        product_id = self.create_product("Produit Pagination", stock="0")
        self.execute_many(
            "INSERT INTO stock_movements (company_id, product_id, product_label, movement_type, "
            "quantity_delta, stock_after, note, created_by) VALUES (?, ?, ?, 'adjustment', 1, ?, ?, ?)",
            [
                (
                    cid, product_id, f"Produit Pagination {i:02d}", i, f"Note {i:02d}", admin_id
                )
                for i in range(1, 61)
            ],
        )
        page1 = self.get("/stock")
        self.assertEqual(page1.status_code, 200)
        text1 = body(page1)
        self.assertIn("Page 1 sur 2", text1)
        self.assertIn("Produit Pagination 60", text1)
        self.assertIn("Produit Pagination 11", text1)
        self.assertNotIn("Produit Pagination 10", text1)
        self.assertNotIn("Produit Pagination 01", text1)

        page2 = self.get("/stock?page=2")
        text2 = body(page2)
        self.assertIn("Page 2 sur 2", text2)
        self.assertIn("Produit Pagination 10", text2)
        self.assertIn("Produit Pagination 01", text2)
        self.assertNotIn("Produit Pagination 60", text2)
        self.assertNotIn("Produit Pagination 11", text2)

        filtered = body(
            self.get(f"/stock?product_id={product_id}&movement_type=adjustment")
        )
        self.assertIn("Page 1 sur 2", filtered)
        links = re.findall(r'href="([^"]+)"', filtered)
        next_links = [link for link in links if "page=2" in link]
        self.assertTrue(next_links)
        next_link = next_links[0]
        self.assertIn(f"product_id={product_id}", next_link)
        self.assertIn("movement_type=adjustment", next_link)

        page2_filtered = body(
            self.get(
                f"/stock?product_id={product_id}&movement_type=adjustment&page=2"
            )
        )
        self.assertIn("Page 2 sur 2", page2_filtered)
        self.assertIn("Produit Pagination 10", page2_filtered)
        links2 = re.findall(r'href="([^"]+)"', page2_filtered)
        prev_links = [link for link in links2 if "page=1" in link]
        self.assertTrue(prev_links)
        self.assertIn(f"product_id={product_id}", prev_links[0])
        self.assertIn("movement_type=adjustment", prev_links[0])

    # ------------------------------------------------------------------
    # 12. Migration idempotente, vente sur base migrée et ancien backup
    # ------------------------------------------------------------------
    def test_migration_idempotent_sale_on_migrated_db_and_old_backup_restore(self):
        # --- Base créée avec l'ancien schéma HEAD, sans stock_movements ---
        old_schema = subprocess.run(
            ["git", "show", "HEAD:faktupro/schema.sql"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout
        path = os.path.join(self._tmp.name, "migration_stock.sqlite")
        conn = sqlite3.connect(path)
        try:
            conn.executescript(old_schema)
            conn.execute("DROP TABLE IF EXISTS stock_movements")
            conn.execute(
                "INSERT INTO companies (name, slug, base_currency) "
                "VALUES ('Ancienne SARL', 'ancienne-stock', 'XOF')"
            )
            company_id = conn.execute(
                "SELECT id FROM companies WHERE slug = 'ancienne-stock'"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO products (company_id, name, sku, price, cost, stock, "
                "stock_alert, is_service, is_active) "
                "VALUES (?, 'Produit Ancien Stock', 'OLD-1', 1000, 500, 17, 5, 0, 1)",
                (company_id,),
            )
            product_id = conn.execute(
                "SELECT id FROM products WHERE sku = 'OLD-1'"
            ).fetchone()[0]
            conn.commit()
        finally:
            conn.close()

        init_db(path)
        init_db(path)
        expected_columns = [
            "id", "company_id", "product_id", "product_label", "movement_type",
            "quantity_delta", "stock_after", "invoice_id", "note", "created_by",
            "created_at",
        ]
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            self.assertEqual(
                [row["name"] for row in conn.execute("PRAGMA table_info(stock_movements)")],
                expected_columns,
            )
            self.assertEqual(
                conn.execute("SELECT stock FROM products WHERE id = ?", (product_id,)).fetchone()[
                    "stock"
                ],
                17,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM stock_movements").fetchone()[0], 0
            )
            fks = conn.execute("PRAGMA foreign_key_list(stock_movements)").fetchall()
            self.assertTrue(
                any(fk["table"] == "companies" and fk["from"] == "company_id" for fk in fks)
            )
            self.assertTrue(all(fk["table"] == "companies" for fk in fks))
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'stock_movements'"
            ).fetchone()["sql"]
            self.assertIn(
                "CHECK (movement_type IN ('initial', 'adjustment', 'invoice_sale', 'invoice_cancel'))",
                ddl,
            )
            self.assertIn("CHECK (quantity_delta <> 0)", ddl)
            indexes = {
                row["name"]: row
                for row in conn.execute("PRAGMA index_list(stock_movements)").fetchall()
            }
            self.assertIn("idx_stock_movements_company_product", indexes)
            self.assertIn("idx_stock_movements_company_created", indexes)
            self.assertEqual(
                [
                    row["name"]
                    for row in conn.execute(
                        "PRAGMA index_info(idx_stock_movements_company_product)"
                    ).fetchall()
                ],
                ["company_id", "product_id"],
            )
            self.assertEqual(
                [
                    row["name"]
                    for row in conn.execute(
                        "PRAGMA index_info(idx_stock_movements_company_created)"
                    ).fetchall()
                ],
                ["company_id", "created_at"],
            )
            # Contraintes : type fermé et variation non nulle.
            for bad_type, delta in (("inconnu", 1), ("adjustment", 0)):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        "INSERT INTO stock_movements (company_id, product_id, product_label, "
                        "movement_type, quantity_delta, stock_after) "
                        "VALUES (?, ?, 'Test', ?, ?, 1)",
                        (company_id, product_id, bad_type, delta),
                    )
        finally:
            conn.close()

        # --- Vente réelle sur la base migrée : décompte + mouvement ---
        from werkzeug.security import generate_password_hash

        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            user_id = conn.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, email_verified_at) "
                "VALUES ('Ancien Admin', 'ancien@faktupro.test', ?, 'admin', 1, datetime('now'))",
                (generate_password_hash("AdminPass123"),),
            ).lastrowid
            conn.execute(
                "INSERT INTO memberships (company_id, user_id, role, is_active) "
                "VALUES (?, ?, 'admin', 1)",
                (company_id, user_id),
            )
            conn.execute(
                "UPDATE companies SET owner_user_id = ? WHERE id = ?", (user_id, company_id)
            )
            plan_code = conn.execute(
                "SELECT code FROM plans ORDER BY sort_order, price_monthly LIMIT 1"
            ).fetchone()["code"]
            conn.execute(
                "INSERT INTO subscriptions (company_id, plan_code, status, billing_cycle, "
                "trial_ends_at, current_period_start, current_period_end) "
                "VALUES (?, ?, 'trialing', 'monthly', date('now', '+10 days'), "
                "date('now'), date('now', '+10 days'))",
                (company_id, plan_code),
            )
            conn.commit()
        finally:
            conn.close()

        migration_app = create_app(
            {
                "TESTING": True,
                "DATABASE": path,
                "DATABASE_URL": "",
                "SECRET_KEY": "test-secret-key-not-for-production",
                "APP_ENV": "testing",
                "IS_PRODUCTION": False,
                "WTF_CSRF_ENABLED": True,
            }
        )
        migration_client = migration_app.test_client()
        migration_client.get("/login")
        with migration_client.session_transaction() as sess:
            sess["_csrf"] = "jeton-migration"
        resp = migration_client.post(
            "/login",
            data={
                "email": "ancien@faktupro.test",
                "password": "AdminPass123",
                "csrf_token": "jeton-migration",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

        def mig_csrf():
            with migration_client.session_transaction() as sess:
                token = sess.get("_csrf")
                if not token:
                    token = "jeton-migration"
                    sess["_csrf"] = token
                return token

        resp = migration_client.post(
            "/clients/nouveau",
            data={
                "name": "Client Migration", "company": "", "email": "", "phone": "",
                "address": "", "city": "", "ninea": "", "notes": "",
                "csrf_token": mig_csrf(),
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            client_id = conn.execute(
                "SELECT id FROM clients WHERE name = 'Client Migration'"
            ).fetchone()["id"]
            conn.close()
            conn = None
        finally:
            if conn is not None:
                conn.close()
        resp = migration_client.post(
            "/factures/nouvelle",
            data={
                "client_id": str(client_id),
                "issue_date": self.today_iso,
                "due_date": self.due_iso,
                "notes": "",
                "discount": "0",
                "tax_rate": "0",
                "currency_code": "XOF",
                "product_id": [str(product_id)],
                "description": ["Produit Ancien Stock"],
                "quantity": ["5"],
                "unit_price": ["1000"],
                "csrf_token": mig_csrf(),
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            invoice = conn.execute(
                "SELECT id, number FROM invoices ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        resp = migration_client.post(
            f"/factures/{invoice['id']}/valider",
            data={"csrf_token": mig_csrf()},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            self.assertEqual(
                conn.execute("SELECT status FROM invoices WHERE id = ?", (invoice["id"],))
                .fetchone()["status"],
                "sent",
            )
            self.assertEqual(
                conn.execute("SELECT stock FROM products WHERE id = ?", (product_id,)).fetchone()[
                    "stock"
                ],
                12,
            )
            rows = conn.execute("SELECT * FROM stock_movements ORDER BY id").fetchall()
            self.assertEqual(len(rows), 1)
            movement = rows[0]
            self.assertEqual(movement["movement_type"], "invoice_sale")
            self.assertEqual(movement["quantity_delta"], -5)
            self.assertEqual(movement["stock_after"], 12)
            self.assertEqual(movement["invoice_id"], invoice["id"])
            self.assertEqual(movement["note"], f"Validation facture {invoice['number']}")
            self.assertEqual(movement["created_by"], user_id)
        finally:
            conn.close()

        # --- _ensure_columns recrée la table sur une base legacy sans elle ---
        legacy_path = os.path.join(self._tmp.name, "legacy_stock_movements.sqlite")
        init_db(legacy_path)
        conn = sqlite3.connect(legacy_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("DROP TABLE stock_movements")
            conn.commit()
            db_module._ensure_columns(conn)
            db_module._ensure_columns(conn)
            conn.commit()
            self.assertIsNotNone(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'stock_movements'"
                ).fetchone()
            )
            self.assertIsNotNone(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' "
                    "AND name = 'idx_stock_movements_company_product'"
                ).fetchone()
            )
        finally:
            conn.close()
        init_db(legacy_path)
        init_db(legacy_path)
        conn = sqlite3.connect(legacy_path)
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM stock_movements").fetchone()[0], 0
            )
        finally:
            conn.close()

        # --- Migration PostgreSQL au démarrage : table + types ---
        class RecordingPgConn:
            def __init__(self):
                self.statements = []

            def execute(self, sql, params=None):
                self.statements.append(sql)

            def commit(self):
                pass

            def rollback(self):
                pass

        recording = RecordingPgConn()
        db_module._ensure_columns_postgres(recording)
        pg_sql = "\n".join(recording.statements)
        self.assertIn("CREATE TABLE IF NOT EXISTS stock_movements", pg_sql)
        self.assertIn("id BIGSERIAL PRIMARY KEY", pg_sql)
        self.assertIn("created_at TEXT NOT NULL DEFAULT (faktupro_utc_now())", pg_sql)
        self.assertIn("idx_stock_movements_company_product", pg_sql)
        self.assertIn("idx_stock_movements_company_created", pg_sql)

        # --- Listes PostgreSQL / migration / schéma ---
        self.assertIn("stock_movements", db_module.PG_TABLES_WITH_ID)
        self.assertEqual(backups.PG_TABLES.count("stock_movements"), 1)
        self.assertIn("stock_movements", backups.PG_TABLES_WITH_ID)
        self.assertNotIn("stock_movements", backups.PG_REQUIRED_TABLES)
        self.assertLess(
            backups.PG_TABLES.index("products"), backups.PG_TABLES.index("stock_movements")
        )
        self.assertLess(
            backups.PG_TABLES.index("invoices"), backups.PG_TABLES.index("stock_movements")
        )
        self.assertLess(
            backups.PG_TABLES.index("stock_movements"), backups.PG_TABLES.index("invoice_items")
        )
        self.assertIn("stock_movements", migrate_tool.TABLES)
        self.assertIn("stock_movements", migrate_tool.TABLES_WITH_ID)
        self.assertLess(
            migrate_tool.TABLES.index("invoices"), migrate_tool.TABLES.index("stock_movements")
        )
        pg_schema = (ROOT / "faktupro" / "schema_postgres.sql").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS stock_movements", pg_schema)
        block = pg_schema.split("CREATE TABLE IF NOT EXISTS stock_movements", 1)[1]
        block = block.split("CREATE INDEX IF NOT EXISTS idx_stock_movements_company_product", 1)[0]
        self.assertIn("company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE", block)
        self.assertIn("product_id BIGINT NOT NULL", block)
        self.assertIn("invoice_id BIGINT", block)
        self.assertNotIn("REFERENCES products", block)
        self.assertNotIn("REFERENCES invoices", block)
        self.assertIn(
            "CHECK (movement_type IN ('initial', 'adjustment', 'invoice_sale', 'invoice_cancel'))",
            block,
        )
        self.assertIn("CHECK (quantity_delta <> 0)", block)

        # --- Ancien payload de sauvegarde sans stock_movements ---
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
        self.assertNotIn("stock_movements", backups._validate_pg_payload(old_raw)["tables"])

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

        old_statements = run_restore(backups._validate_pg_payload(old_raw))
        truncate_sql = next(
            sql
            for kind, sql, _ in old_statements
            if kind == "execute" and sql.startswith("TRUNCATE ")
        )
        self.assertIn('"stock_movements"', truncate_sql)
        old_insert_tables = [
            sql.split('"')[1]
            for kind, sql, _ in old_statements
            if kind == "executemany" and sql.startswith('INSERT INTO "')
        ]
        self.assertEqual(old_insert_tables, ["users", "companies", "schema_migrations"])
        self.assertFalse(
            any(
                "pg_get_serial_sequence('stock_movements'" in sql
                for kind, sql, _ in old_statements
                if kind == "execute"
            )
        )
        self.assertTrue(any(kind == "commit" for kind, _, _ in old_statements))

        movement_row = [
            1, company_id, product_id, "Produit Ancien Stock", "invoice_sale", -5, 12,
            invoice["id"], f"Validation facture {invoice['number']}", user_id,
            "2026-12-27 10:00:00",
        ]
        new_payload = {
            "format": "faktupro-pg-v1",
            "created_at": "2026-12-27T10:00:00+00:00",
            "tables": {
                **old_payload["tables"],
                "stock_movements": {"columns": expected_columns, "rows": [movement_row]},
            },
        }
        new_statements = run_restore(backups._validate_pg_payload(json.dumps(new_payload).encode()))
        movement_inserts = [
            (sql, rows)
            for kind, sql, rows in new_statements
            if kind == "executemany" and sql.startswith('INSERT INTO "stock_movements"')
        ]
        self.assertEqual(len(movement_inserts), 1)
        insert_sql, rows = movement_inserts[0]
        self.assertIn('"movement_type"', insert_sql)
        self.assertEqual([list(row) for row in rows], [movement_row])
        self.assertTrue(
            any(
                kind == "execute"
                and "pg_get_serial_sequence('stock_movements'" in sql
                for kind, sql, _ in new_statements
            )
        )


if __name__ == "__main__":
    unittest.main()
