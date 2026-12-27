"""Tests du lot « Approbation formelle des dépassements de plafond de crédit »."""
from __future__ import annotations

import html
import json
import os
import secrets
import sqlite3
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
from faktupro import backups, create_app, credit_approvals, db as db_module  # noqa: E402
from faktupro.db import init_db  # noqa: E402
from faktupro.utils import PAYMENT_METHODS, format_money  # noqa: E402
from tools import migrate_sqlite_to_postgres as migrate_tool  # noqa: E402


def body(resp) -> str:
    return html.unescape(resp.get_data(as_text=True))


class CreditApprovals(unittest.TestCase):
    add_member = add_member

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_credit_approvals.sqlite")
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

    def login_client(self, email="admin@faktupro.test", password="AdminPass123"):
        client = self.app.test_client()
        client.get("/login")
        with client.session_transaction() as sess:
            sess["_csrf"] = "jeton-connexion"
        client.post(
            "/login",
            data={"email": email, "password": password, "csrf_token": "jeton-connexion"},
        )
        return client

    def admin_id(self):
        return self.query_one("SELECT id FROM users WHERE email = 'admin@faktupro.test'")["id"]

    def create_client(self, name="Client Test", credit_limit=0):
        resp = self.post(
            "/clients/nouveau",
            {
                "name": name,
                "company": "",
                "email": "",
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
        if credit_limit:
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

    def switch_to_agent(self, email="agent@faktupro.test", name="Agent Test"):
        self.add_member(email, "AgentPass123", name)
        self.logout()
        resp = self.login(email, "AgentPass123")
        self.assertEqual(resp.status_code, 200)

    def approval_for(self, invoice_id):
        row = self.query_one(
            "SELECT * FROM credit_approvals WHERE invoice_id = ? ORDER BY id DESC LIMIT 1",
            (invoice_id,),
        )
        self.assertIsNotNone(row)
        return row

    def request_approval(self, invoice_id, client=None):
        return self.post(f"/credits/demandes/{invoice_id}", client=client)

    def decide(self, approval_id, decision, note="", client=None):
        return self.post(
            f"/credits/approbations/{approval_id}/decision",
            {"decision": decision, "decision_note": note},
            client=client,
        )

    def _line(self, product_id, quantity="1", unit_price="1000", description="Produit Test"):
        return {
            "product_id": product_id,
            "description": description,
            "quantity": quantity,
            "unit_price": unit_price,
        }

    # ------------------------------------------------------------------
    # 1. Blocage agent et règle existante inchangée
    # ------------------------------------------------------------------
    def test_agent_blocked_until_admin_validation_rule_unchanged(self):
        self.setup_admin()
        client_id = self.create_client("Client Plafond", credit_limit=5000)
        product_id = self.create_product(stock="10")
        invoice_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="6", unit_price="1000")]
        )
        self.assertEqual(
            self.query_one("SELECT total FROM invoices WHERE id = ?", (invoice_id,))["total"], 6000
        )

        self.switch_to_agent()
        detail = body(self.get(f"/factures/{invoice_id}"))
        self.assertIn("Demander l'approbation du patron", detail)
        self.assertIn(format_money(5000, "XOF"), detail)
        self.assertIn(format_money(6000, "XOF"), detail)

        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertIn("Plafond de crédit dépassé", body(resp))
        invoice = self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(invoice["status"], "draft")
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 10
        )
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM credit_approvals")["n"], 0)

        # L'administrateur reste toujours autorisé.
        self.logout()
        self.login()
        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "sent",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 4
        )

    # ------------------------------------------------------------------
    # 2. Demande unique par brouillon (serveur + index unique partiel)
    # ------------------------------------------------------------------
    def test_single_pending_request_per_draft_server_and_index(self):
        self.setup_admin()
        client_id = self.create_client("Client Unique", credit_limit=5000)
        product_id = self.create_product(stock="10")
        over_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="6", unit_price="1000")]
        )
        under_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="1", unit_price="1000")]
        )
        self.switch_to_agent()

        # Aucune demande nécessaire sous le plafond.
        resp = self.request_approval(under_id)
        self.assertIn("aucune approbation n'est nécessaire", body(resp))
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM credit_approvals WHERE invoice_id = ?", (under_id,)
            )["n"],
            0,
        )

        resp = self.request_approval(over_id)
        self.assertIn("Demande d'approbation envoyée", body(resp))
        first = self.approval_for(over_id)
        self.assertEqual(first["status"], "pending")
        self.assertEqual(first["requested_by"], self.query_one(
            "SELECT id FROM users WHERE email = 'agent@faktupro.test'"
        )["id"])

        # Second clic : pas de nouvelle ligne.
        resp = self.request_approval(over_id)
        self.assertIn("déjà en attente", body(resp))
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM credit_approvals WHERE invoice_id = ?", (over_id,)
            )["n"],
            1,
        )

        # Index unique partiel côté base.
        with self.assertRaises(sqlite3.IntegrityError):
            self.execute(
                "INSERT INTO credit_approvals (company_id, invoice_id, requested_by, status, "
                "invoice_total, client_exposure, fingerprint) VALUES (?, ?, ?, 'pending', 6000, 0, ?)",
                (first["company_id"], over_id, first["requested_by"], first["fingerprint"]),
            )

        # Liste fermée des statuts : pas de statut « cancelled ».
        with self.assertRaises(sqlite3.IntegrityError):
            self.execute(
                "UPDATE credit_approvals SET status = 'cancelled' WHERE id = ?", (first["id"],)
            )
        self.assertEqual(
            self.query_one("SELECT status FROM credit_approvals WHERE id = ?", (first["id"],))[
                "status"
            ],
            "pending",
        )

    # ------------------------------------------------------------------
    # 3. Visibilité admin, montants et historique web uniquement
    # ------------------------------------------------------------------
    def test_admin_visibility_amounts_and_history_web_only(self):
        self.setup_admin()
        client_id = self.create_client("Client Alpha", credit_limit=5000)
        product_id = self.create_product("Produit Alpha", stock="20")
        existing_id = self.issue_invoice(
            client_id, [self._line(product_id, quantity="4", unit_price="1000", description="Existant")]
        )
        draft_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="3", unit_price="1000", description="Brouillon")]
        )
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (existing_id,))["status"],
            "sent",
        )
        draft_number = self.query_one(
            "SELECT number FROM invoices WHERE id = ?", (draft_id,)
        )["number"]

        self.switch_to_agent()
        self.assertEqual(self.request_approval(draft_id).status_code, 200)

        detail = body(self.get(f"/factures/{draft_id}"))
        self.assertIn("Approbation de crédit", detail)
        self.assertIn("Demande d'approbation en attente de l'administrateur", detail)
        self.assertIn("Agent Test", detail)
        self.assertIn(format_money(3000, "XOF"), detail)
        self.assertNotIn("Demander l'approbation du patron", detail)

        printed = body(self.get(f"/factures/{draft_id}/impression"))
        self.assertNotIn("Approbation de crédit", printed)
        self.assertNotIn("Demander l'approbation du patron", printed)
        self.assertNotIn("Agent Test", printed)

        self.logout()
        self.login()
        page = body(self.get("/credits/approbations"))
        self.assertIn("Demandes en attente de votre décision", page)
        self.assertIn("Décisions récentes", page)
        self.assertIn(draft_number, page)
        self.assertIn("Client Alpha", page)
        self.assertIn("Agent Test", page)
        self.assertIn(format_money(3000, "XOF"), page)  # montant du brouillon
        self.assertIn(format_money(4000, "XOF"), page)  # encours actuel avant cette facture
        self.assertIn(format_money(5000, "XOF"), page)  # plafond
        self.assertIn(format_money(7000, "XOF"), page)  # total engagé si validée
        self.assertIn('name="decision" value="approve"', page)
        self.assertIn('name="decision" value="reject"', page)
        self.assertIn('name="decision_note"', page)
        self.assertIn('maxlength="500"', page)
        self.assertIn('href="/credits/approbations"', page)

    # ------------------------------------------------------------------
    # 4. L'approbation ne touche ni stock, ni CA, ni paiements/encours
    # ------------------------------------------------------------------
    def test_approval_has_no_stock_revenue_or_payment_effect(self):
        self.setup_admin()
        client_id = self.create_client("Client Sans Effet", credit_limit=5000)
        product_id = self.create_product("Produit Effet", stock="20")
        self.issue_invoice(
            client_id, [self._line(product_id, quantity="1", unit_price="1000", description="Déjà émise")]
        )
        draft_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="6", unit_price="1000", description="Brouillon")]
        )
        self.switch_to_agent()
        self.request_approval(draft_id)
        approval = self.approval_for(draft_id)

        def snapshot():
            return {
                "invoice": dict(
                    self.query_one(
                        "SELECT status, amount_paid, snapshot, total FROM invoices WHERE id = ?",
                        (draft_id,),
                    )
                ),
                "stock": self.query_one(
                    "SELECT stock FROM products WHERE id = ?", (product_id,)
                )["stock"],
                "revenue": self.query_one(
                    "SELECT COALESCE(SUM(total), 0) FROM invoices "
                    "WHERE company_id = (SELECT company_id FROM invoices WHERE id = ?) "
                    "AND status IN ('sent', 'partial', 'paid')",
                    (draft_id,),
                )[0],
                "payments": self.query_one("SELECT COUNT(*) AS n FROM payments")["n"],
            }

        before = snapshot()
        self.assertEqual(before["invoice"]["status"], "draft")
        self.assertIsNone(before["invoice"]["snapshot"])
        self.assertEqual(before["stock"], 19)
        self.assertEqual(before["revenue"], 1000)

        self.logout()
        self.login()
        resp = self.decide(approval["id"], "approve", "Client solvable")
        self.assertEqual(resp.status_code, 200)
        after = snapshot()
        self.assertEqual(after, before)

        row = self.query_one("SELECT * FROM credit_approvals WHERE id = ?", (approval["id"],))
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["decided_by"], self.admin_id())
        self.assertTrue(row["decided_at"])
        self.assertEqual(row["decision_note"], "Client solvable")
        self.assertIsNone(row["consumed_at"])
        self.assertIsNone(row["consumed_by"])
        page = body(self.get("/credits/approbations"))
        self.assertIn("Décisions récentes", page)
        self.assertIn("Client solvable", page)
        self.assertNotIn("Agent Test", page.split("Décisions récentes", 1)[0].split(
            "Demandes en attente de votre décision", 1
        )[1])

        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        detail = body(self.get(f"/factures/{draft_id}"))
        self.assertIn("Crédit exceptionnel approuvé par l'administrateur", detail)
        self.assertIn("Client solvable", detail)
        self.assertIn("Approuvée", detail)

    # ------------------------------------------------------------------
    # 5. La validation réelle consomme l'approbation une seule fois
    # ------------------------------------------------------------------
    def test_validation_consumes_approval_once_and_decision_is_immutable(self):
        self.setup_admin()
        client_id = self.create_client("Client Consommation", credit_limit=5000)
        product_id = self.create_product("Produit Consommation", stock="10")
        invoice_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="6", unit_price="1000")]
        )
        self.switch_to_agent()
        self.request_approval(invoice_id)
        approval = self.approval_for(invoice_id)
        self.logout()
        self.login()
        self.decide(approval["id"], "approve", "Accord patron")

        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Facture", body(resp))
        invoice = self.query_one("SELECT * FROM invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(invoice["status"], "sent")
        self.assertTrue(invoice["sent_at"])
        self.assertIsNotNone(invoice["snapshot"])
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 4
        )
        agent_id = self.query_one(
            "SELECT id FROM users WHERE email = 'agent@faktupro.test'"
        )["id"]
        consumed = self.query_one("SELECT * FROM credit_approvals WHERE id = ?", (approval["id"],))
        self.assertEqual(consumed["status"], "approved")
        self.assertTrue(consumed["consumed_at"])
        self.assertEqual(consumed["consumed_by"], agent_id)
        consumed_at = consumed["consumed_at"]

        # Second envoi : aucun double décompte, aucune double consommation.
        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertIn("plus en brouillon", body(resp))
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 4
        )
        again = self.query_one("SELECT * FROM credit_approvals WHERE id = ?", (approval["id"],))
        self.assertEqual(again["consumed_at"], consumed_at)

        # Une décision ne peut jamais écraser une décision déjà prise.
        self.logout()
        self.login()
        resp = self.decide(approval["id"], "reject", "Tentative de refus")
        self.assertIn("déjà été traitée", body(resp))
        final = self.query_one("SELECT * FROM credit_approvals WHERE id = ?", (approval["id"],))
        self.assertEqual(final["status"], "approved")
        self.assertEqual(final["decision_note"], "Accord patron")
        self.assertEqual(final["decided_by"], self.admin_id())
        self.assertEqual(final["consumed_at"], consumed_at)

    # ------------------------------------------------------------------
    # 6. Modification après approbation bloquée et empreinte invalide
    # ------------------------------------------------------------------
    def test_edit_blocked_and_stale_approval_rejected_by_fingerprint(self):
        self.setup_admin()
        client_id = self.create_client("Client Verrou", credit_limit=5000)
        product_id = self.create_product("Produit Verrou", stock="10")
        invoice_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="6", unit_price="1000")]
        )
        self.switch_to_agent()
        self.request_approval(invoice_id)
        approval = self.approval_for(invoice_id)

        edit_payload = {
            "client_id": str(client_id),
            "issue_date": self.today_iso,
            "due_date": self.due_iso,
            "notes": "",
            "discount": "0",
            "tax_rate": "0",
            "currency_code": "XOF",
            "product_id": [str(product_id)],
            "description": ["Tentative"],
            "quantity": ["1"],
            "unit_price": ["1000"],
        }
        # Pendant l'attente : édition interdite (GET et POST).
        resp = self.get(f"/factures/{invoice_id}/modifier", follow_redirects=True)
        self.assertIn("ne peut pas être modifié", body(resp))
        resp = self.post(f"/factures/{invoice_id}/modifier", edit_payload)
        self.assertIn("ne peut pas être modifié", body(resp))
        self.assertEqual(
            self.query_one("SELECT total FROM invoices WHERE id = ?", (invoice_id,))["total"], 6000
        )

        # Après approbation non consommée : édition toujours interdite.
        self.logout()
        self.login()
        self.decide(approval["id"], "approve", "OK")
        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        resp = self.get(f"/factures/{invoice_id}/modifier", follow_redirects=True)
        self.assertIn("verrouillé par une approbation de crédit", body(resp))
        resp = self.post(f"/factures/{invoice_id}/modifier", edit_payload)
        self.assertIn("verrouillé par une approbation de crédit", body(resp))
        unchanged = self.query_one("SELECT total FROM invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(unchanged["total"], 6000)
        self.assertEqual(
            self.query_one(
                "SELECT quantity, unit_price FROM invoice_items WHERE invoice_id = ?",
                (invoice_id,),
            )["quantity"],
            6,
        )
        detail = body(self.get(f"/factures/{invoice_id}"))
        self.assertNotIn(f'href="/factures/{invoice_id}/modifier"', detail)

        # Contournement direct de l'édition : l'empreinte refuse la validation.
        self.execute(
            "UPDATE invoice_items SET unit_price = 1100, line_total = 6600 WHERE invoice_id = ?",
            (invoice_id,),
        )
        self.execute(
            "UPDATE invoices SET subtotal = 6600, total = 6600 WHERE id = ?", (invoice_id,)
        )
        resp = self.post(f"/factures/{invoice_id}/valider")
        text = body(resp)
        self.assertIn("Plafond de crédit dépassé", text)
        self.assertIn("ne correspond plus au brouillon actuel", text)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "draft",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 10
        )
        stale = self.query_one("SELECT * FROM credit_approvals WHERE id = ?", (approval["id"],))
        self.assertEqual(stale["status"], "approved")
        self.assertIsNone(stale["consumed_at"])

        # Demande en attente modifiée par contournement : l'admin ne peut pas l'approuver.
        self.logout()
        self.login()
        other_invoice = self.create_invoice(
            client_id, [self._line(product_id, quantity="6", unit_price="1000")]
        )
        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        self.request_approval(other_invoice)
        other_approval = self.approval_for(other_invoice)
        self.execute(
            "UPDATE invoice_items SET unit_price = 1200, line_total = 7200 WHERE invoice_id = ?",
            (other_invoice,),
        )
        self.execute(
            "UPDATE invoices SET subtotal = 7200, total = 7200 WHERE id = ?", (other_invoice,)
        )
        self.logout()
        self.login()
        resp = self.decide(other_approval["id"], "approve", "Trop tard")
        self.assertIn("brouillon a été modifié depuis la demande", body(resp))
        unchanged_pending = self.query_one(
            "SELECT * FROM credit_approvals WHERE id = ?", (other_approval["id"],)
        )
        self.assertEqual(unchanged_pending["status"], "pending")
        self.assertIsNone(unchanged_pending["decided_at"])
        self.assertIsNone(unchanged_pending["decided_by"])

    # ------------------------------------------------------------------
    # 7. Refus motivé, historique conservé et nouvelle demande autorisée
    # ------------------------------------------------------------------
    def test_rejection_note_history_and_new_request_after_rejection(self):
        self.setup_admin()
        client_id = self.create_client("Client Refus", credit_limit=5000)
        product_id = self.create_product("Produit Refus", stock="10")
        invoice_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="6", unit_price="1000")]
        )
        self.switch_to_agent()
        self.request_approval(invoice_id)
        first = self.approval_for(invoice_id)

        self.logout()
        self.login()
        # Commentaire trop long refusé sans toucher à la demande.
        resp = self.decide(first["id"], "reject", "x" * 501)
        self.assertIn("500 caractères", body(resp))
        still_pending = self.query_one("SELECT * FROM credit_approvals WHERE id = ?", (first["id"],))
        self.assertEqual(still_pending["status"], "pending")
        self.assertEqual(still_pending["decision_note"], "")

        resp = self.decide(first["id"], "reject", "Trop risqué pour le moment")
        self.assertEqual(resp.status_code, 200)
        rejected = self.query_one("SELECT * FROM credit_approvals WHERE id = ?", (first["id"],))
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["decided_by"], self.admin_id())
        self.assertTrue(rejected["decided_at"])
        self.assertEqual(rejected["decision_note"], "Trop risqué pour le moment")
        self.assertIsNone(rejected["consumed_at"])
        self.assertIn("Trop risqué pour le moment", body(self.get("/credits/approbations")))

        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        detail = body(self.get(f"/factures/{invoice_id}"))
        self.assertIn("Dernière demande refusée", detail)
        self.assertIn("Motif : Trop risqué pour le moment", detail)
        self.assertIn("Demander l'approbation du patron", detail)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "draft",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 10
        )
        # Un refus ne verrouille pas l'édition.
        self.assertEqual(self.get(f"/factures/{invoice_id}/modifier").status_code, 200)

        # Nouvelle demande autorisée sans écraser l'historique.
        resp = self.request_approval(invoice_id)
        self.assertIn("Demande d'approbation envoyée", body(resp))
        rows = self.query_all(
            "SELECT * FROM credit_approvals WHERE invoice_id = ? ORDER BY id", (invoice_id,)
        )
        self.assertEqual([row["status"] for row in rows], ["rejected", "pending"])
        self.assertEqual(rows[0]["decision_note"], "Trop risqué pour le moment")
        self.assertEqual(rows[0]["decided_by"], self.admin_id())
        self.assertEqual(rows[0]["requested_by"], rows[1]["requested_by"])
        self.assertEqual(rows[1]["decision_note"], "")

    # ------------------------------------------------------------------
    # 8. Décisions concurrentes : update conditionnel, une seule gagne
    # ------------------------------------------------------------------
    def test_concurrent_decisions_are_atomic_and_first_wins(self):
        self.setup_admin()
        client_id = self.create_client("Client Concurrence", credit_limit=5000)
        product_id = self.create_product("Produit Concurrence", stock="10")
        invoice_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="6", unit_price="1000")]
        )
        self.switch_to_agent()
        self.request_approval(invoice_id)
        approval = self.approval_for(invoice_id)

        self.logout()
        self.login()
        other_admin = self.login_client()
        first = self.decide(approval["id"], "approve", "Première décision")
        self.assertEqual(first.status_code, 200)
        second = self.decide(approval["id"], "reject", "Deuxième décision", client=other_admin)
        self.assertEqual(second.status_code, 200)
        self.assertIn("déjà été traitée", body(second))

        row = self.query_one("SELECT * FROM credit_approvals WHERE id = ?", (approval["id"],))
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["decision_note"], "Première décision")
        self.assertEqual(row["decided_by"], self.admin_id())
        self.assertIsNone(row["consumed_at"])
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM credit_approvals WHERE invoice_id = ?", (invoice_id,))["n"],
            1,
        )

        # Une décision invalide ne traite jamais la demande.
        self.logout()
        self.login()
        invoice_id_2 = self.create_invoice(
            client_id, [self._line(product_id, quantity="6", unit_price="1000")]
        )
        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        self.request_approval(invoice_id_2)
        pending = self.approval_for(invoice_id_2)
        self.logout()
        self.login()
        resp = self.decide(pending["id"], "cancelled", "Statut interdit")
        self.assertIn("Décision invalide", body(resp))
        self.assertEqual(
            self.query_one("SELECT status FROM credit_approvals WHERE id = ?", (pending["id"],))[
                "status"
            ],
            "pending",
        )

    # ------------------------------------------------------------------
    # 9. Sécurité : rôles, CSRF, anonyme, isolation inter-entreprises
    # ------------------------------------------------------------------
    def test_company_isolation_roles_nav_csrf_and_admin_only(self):
        cid_a = self.setup_admin()
        client_id = self.create_client("Client Alpha Iso", credit_limit=5000)
        product_id = self.create_product("Produit Iso", stock="10")
        invoice_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="6", unit_price="1000")]
        )
        invoice_number = self.query_one(
            "SELECT number FROM invoices WHERE id = ?", (invoice_id,)
        )["number"]

        # Lien admin visible uniquement pour l'admin.
        admin_dash = body(self.get("/dashboard"))
        self.assertIn('href="/credits/approbations"', admin_dash)
        self.assertIn("Approbations", admin_dash)

        self.switch_to_agent()
        agent_dash = body(self.get("/dashboard"))
        self.assertNotIn('href="/credits/approbations"', agent_dash)
        self.assertEqual(self.get("/credits/approbations").status_code, 403)

        # Anonyme : redirection /login sur GET et POST.
        anon = self.app.test_client()
        for path in ("/credits/approbations", f"/factures/{invoice_id}"):
            resp = anon.get(path)
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login", resp.headers["Location"])
        resp = self.post(
            f"/credits/demandes/{invoice_id}", {}, follow_redirects=False, client=anon
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])

        # CSRF obligatoire sur la demande.
        resp = self.client.post(f"/credits/demandes/{invoice_id}", data={})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM credit_approvals")["n"], 0)
        resp = self.request_approval(invoice_id)
        self.assertIn("Demande d'approbation envoyée", body(resp))
        approval = self.approval_for(invoice_id)

        # Un agent ne peut pas décider, même avec un CSRF valide ; sans CSRF => 400.
        resp = self.client.post(
            f"/credits/approbations/{approval['id']}/decision",
            data={"decision": "approve"},
        )
        self.assertEqual(resp.status_code, 400)
        resp = self.decide(approval["id"], "approve", "Tentative agent")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            self.query_one("SELECT status FROM credit_approvals WHERE id = ?", (approval["id"],))[
                "status"
            ],
            "pending",
        )

        # Admin : décision sans CSRF refusée.
        self.logout()
        self.login()
        resp = self.client.post(
            f"/credits/approbations/{approval['id']}/decision",
            data={"decision": "approve"},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            self.query_one("SELECT status FROM credit_approvals WHERE id = ?", (approval["id"],))[
                "status"
            ],
            "pending",
        )
        page_a = body(self.get("/credits/approbations"))
        self.assertIn("Client Alpha Iso", page_a)
        self.assertIn(invoice_number, page_a)

        # Création d'une seconde entreprise : les demandes de A sont invisibles dans B.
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
        page_b = body(self.get("/credits/approbations"))
        self.assertNotIn("Client Alpha Iso", page_b)
        self.assertNotIn(invoice_number, page_b)
        self.assertIn("Aucune demande en attente", page_b)
        self.assertEqual(
            self.decide(approval["id"], "approve", "Intrusion").status_code, 404
        )
        self.assertEqual(self.request_approval(invoice_id).status_code, 404)
        self.assertEqual(self.get(f"/factures/{invoice_id}").status_code, 404)
        self.assertEqual(
            self.query_one("SELECT status FROM credit_approvals WHERE id = ?", (approval["id"],))[
                "status"
            ],
            "pending",
        )

        # Retour entreprise A : la demande est toujours là.
        resp = self.post(f"/entreprises/{cid_a}/selectionner")
        self.assertEqual(resp.status_code, 200)
        page_a_again = body(self.get("/credits/approbations"))
        self.assertIn("Client Alpha Iso", page_a_again)
        self.assertIn(invoice_number, page_a_again)

    # ------------------------------------------------------------------
    # 10. Stock insuffisant : tous les autres contrôles restent actifs
    # ------------------------------------------------------------------
    def test_stock_insufficient_keeps_draft_and_approval_unconsumed(self):
        self.setup_admin()
        client_id = self.create_client("Client Stock", credit_limit=5000)
        product_id = self.create_product("Produit Stock", stock="10")
        invoice_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="6", unit_price="1000")]
        )
        self.switch_to_agent()
        self.request_approval(invoice_id)
        approval = self.approval_for(invoice_id)
        self.logout()
        self.login()
        self.decide(approval["id"], "approve", "OK")

        self.execute("UPDATE products SET stock = 2 WHERE id = ?", (product_id,))
        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertIn("Stock insuffisant", body(resp))
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "draft",
        )
        self.assertIsNone(
            self.query_one("SELECT snapshot FROM invoices WHERE id = ?", (invoice_id,))["snapshot"]
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 2
        )
        unconsumed = self.query_one(
            "SELECT * FROM credit_approvals WHERE id = ?", (approval["id"],)
        )
        self.assertEqual(unconsumed["status"], "approved")
        self.assertIsNone(unconsumed["consumed_at"])

        # Stock rétabli : la même approbation permet la validation.
        self.execute("UPDATE products SET stock = 10 WHERE id = ?", (product_id,))
        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "sent",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 4
        )
        consumed = self.query_one("SELECT * FROM credit_approvals WHERE id = ?", (approval["id"],))
        self.assertTrue(consumed["consumed_at"])

    # ------------------------------------------------------------------
    # 11. Paiement partiel entre la demande et la validation
    # ------------------------------------------------------------------
    def test_partial_payment_between_request_and_validation_reduces_exposure(self):
        self.setup_admin()
        client_id = self.create_client("Client Paiement", credit_limit=5000)
        product_id = self.create_product("Produit Paiement", stock="30")
        existing_id = self.issue_invoice(
            client_id, [self._line(product_id, quantity="4", unit_price="1000", description="Ancienne")]
        )
        draft_id = self.create_invoice(
            client_id, [self._line(product_id, quantity="3", unit_price="1000", description="Nouvelle")]
        )
        self.switch_to_agent()
        self.request_approval(draft_id)
        approval = self.approval_for(draft_id)
        self.assertEqual(approval["client_exposure"], 4000)
        self.logout()
        self.login()
        self.decide(approval["id"], "approve", "OK")

        # Paiement partiel de 2500 sur l'ancienne facture : reste dû 1500.
        resp = self.post(
            f"/factures/{existing_id}/paiements",
            {
                "amount": "2500",
                "method": PAYMENT_METHODS[0],
                "reference": "PARTIEL-1",
                "paid_at": self.today_iso,
                "idempotency_key": secrets.token_urlsafe(24),
            },
        )
        self.assertEqual(resp.status_code, 200)
        existing = self.query_one(
            "SELECT status, amount_paid FROM invoices WHERE id = ?", (existing_id,)
        )
        self.assertEqual((existing["status"], existing["amount_paid"]), ("partial", 2500))

        # L'encours affiché tient compte du reste à payer : 1500 + 3000 = 4500.
        detail = body(self.get(f"/factures/{draft_id}"))
        self.assertIn(format_money(1500, "XOF"), detail)
        self.assertIn(format_money(4500, "XOF"), detail)

        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        resp = self.post(f"/factures/{draft_id}/valider")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (draft_id,))["status"],
            "sent",
        )
        self.assertEqual(
            self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"], 23
        )
        consumed = self.query_one("SELECT * FROM credit_approvals WHERE id = ?", (approval["id"],))
        self.assertTrue(consumed["consumed_at"])
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM payments")["n"], 1
        )
        existing_after = self.query_one(
            "SELECT status, amount_paid FROM invoices WHERE id = ?", (existing_id,)
        )
        self.assertEqual((existing_after["status"], existing_after["amount_paid"]), ("partial", 2500))
        self.assertEqual(
            self.query_one("SELECT amount_paid FROM invoices WHERE id = ?", (draft_id,))["amount_paid"],
            0,
        )

    # ------------------------------------------------------------------
    # 11 bis. Un brouillon avec historique d'approbations ne se supprime pas
    # ------------------------------------------------------------------
    def test_draft_with_approval_history_cannot_be_deleted_in_any_status(self):
        self.setup_admin()
        client_id = self.create_client("Client Suppression", credit_limit=5000)
        product_id = self.create_product("Produit Suppression", stock="30")
        invoice_ids = [
            self.create_invoice(
                client_id, [self._line(product_id, quantity="6", unit_price="1000")]
            )
            for _ in range(3)
        ]
        pending_id, approved_id, rejected_id = invoice_ids
        self.switch_to_agent()
        for invoice_id in invoice_ids:
            self.assertEqual(self.request_approval(invoice_id).status_code, 200)
        approvals = {invoice_id: self.approval_for(invoice_id) for invoice_id in invoice_ids}

        self.logout()
        self.login()
        self.assertEqual(self.decide(approvals[approved_id]["id"], "approve", "OK").status_code, 200)
        self.assertEqual(
            self.decide(approvals[rejected_id]["id"], "reject", "Refus historique").status_code, 200
        )

        markers = {
            pending_id: ("pending", "Demande d'approbation en attente de l'administrateur"),
            approved_id: ("approved", "Crédit exceptionnel approuvé par l'administrateur"),
            rejected_id: ("rejected", "Dernière demande refusée"),
        }
        for invoice_id, (status, marker) in markers.items():
            detail = body(self.get(f"/factures/{invoice_id}"))
            self.assertIn(marker, detail)
            self.assertIn("Suppression désactivée", detail)
            self.assertNotIn(f'action="/factures/{invoice_id}/supprimer"', detail)

            resp = self.post(f"/factures/{invoice_id}/supprimer")
            self.assertEqual(resp.status_code, 200)
            self.assertIn(
                "Impossible de supprimer ce brouillon car il possède un historique de demandes "
                "d'approbation de crédit.",
                body(resp),
            )
            self.assertEqual(
                self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
                "draft",
            )
            rows = self.query_all(
                "SELECT status FROM credit_approvals WHERE invoice_id = ?", (invoice_id,)
            )
            self.assertEqual([row["status"] for row in rows], [status])

    # ------------------------------------------------------------------
    # 12. Migration idempotente 2x et ancien payload de sauvegarde
    # ------------------------------------------------------------------
    def test_migration_idempotent_twice_and_old_backup_payload_restores(self):
        # --- Migration SQLite 2x + colonnes/contraintes/index ---
        path = os.path.join(self._tmp.name, "migration_credit_approvals.sqlite")
        init_db(path)
        init_db(path)
        expected_columns = [
            "id",
            "company_id",
            "invoice_id",
            "requested_by",
            "requested_at",
            "status",
            "decided_by",
            "decided_at",
            "decision_note",
            "invoice_total",
            "client_exposure",
            "fingerprint",
            "consumed_at",
            "consumed_by",
        ]
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(credit_approvals)").fetchall()]
            self.assertEqual(columns, expected_columns)
            fks = conn.execute("PRAGMA foreign_key_list(credit_approvals)").fetchall()
            self.assertTrue(
                any(fk["table"] == "companies" and fk["from"] == "company_id" for fk in fks)
            )
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'credit_approvals'"
            ).fetchone()["sql"]
            self.assertIn("CHECK (status IN ('pending', 'approved', 'rejected'))", ddl)
            self.assertNotIn("cancelled", ddl)
            indexes = {
                row["name"]: row
                for row in conn.execute("PRAGMA index_list(credit_approvals)").fetchall()
            }
            self.assertIn("uq_credit_approvals_pending_invoice", indexes)
            self.assertIn("uq_credit_approvals_approved_invoice", indexes)
            self.assertIn("idx_credit_approvals_company_status", indexes)
            self.assertIn("idx_credit_approvals_invoice", indexes)
            self.assertTrue(all(int(indexes[name]["unique"]) == 1 for name in (
                "uq_credit_approvals_pending_invoice",
                "uq_credit_approvals_approved_invoice",
            )))
            self.assertEqual(
                [row["name"] for row in conn.execute(
                    "PRAGMA index_info(idx_credit_approvals_company_status)"
                ).fetchall()],
                ["company_id", "status"],
            )
            conn.execute(
                "INSERT INTO companies (name, slug, base_currency) VALUES ('Ancienne SARL', 'ancienne', 'XOF')"
            )
            company_id = conn.execute(
                "SELECT id FROM companies WHERE slug = 'ancienne'"
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO credit_approvals (company_id, invoice_id, requested_by, status, "
                "invoice_total, client_exposure, fingerprint) VALUES (?, 1, 1, 'pending', 6000, 0, 'fp')",
                (company_id,),
            )
            conn.commit()
        finally:
            conn.close()
        init_db(path)
        init_db(path)
        conn = sqlite3.connect(path)
        try:
            self.assertEqual(
                [row[0] for row in conn.execute(
                    "SELECT fingerprint FROM credit_approvals"
                ).fetchall()],
                ["fp"],
            )
        finally:
            conn.close()

        # Ancienne base sans table : _ensure_columns (2x) puis init_db (2x) la recréent.
        legacy_path = os.path.join(self._tmp.name, "legacy_credit_approvals.sqlite")
        init_db(legacy_path)
        conn = sqlite3.connect(legacy_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                "INSERT INTO companies (name, slug, base_currency) VALUES ('Legacy SARL', 'legacy', 'XOF')"
            )
            conn.execute("DROP TABLE credit_approvals")
            conn.commit()
            db_module._ensure_columns(conn)
            db_module._ensure_columns(conn)
            conn.commit()
            self.assertIsNotNone(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'credit_approvals'"
                ).fetchone()
            )
            self.assertIsNotNone(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' "
                    "AND name = 'uq_credit_approvals_pending_invoice'"
                ).fetchone()
            )
        finally:
            conn.close()
        init_db(legacy_path)
        init_db(legacy_path)
        conn = sqlite3.connect(legacy_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_approvals").fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM companies WHERE slug = 'legacy'").fetchone()[0], 1
            )
        finally:
            conn.close()

        # --- Listes PostgreSQL / migration / schéma ---
        self.assertIn("credit_approvals", db_module.PG_TABLES_WITH_ID)
        self.assertEqual(backups.PG_TABLES.count("credit_approvals"), 1)
        self.assertIn("credit_approvals", backups.PG_TABLES_WITH_ID)
        self.assertNotIn("credit_approvals", backups.PG_REQUIRED_TABLES)
        self.assertLess(
            backups.PG_TABLES.index("invoices"), backups.PG_TABLES.index("credit_approvals")
        )
        self.assertLess(
            backups.PG_TABLES.index("credit_approvals"), backups.PG_TABLES.index("invoice_items")
        )
        self.assertIn("credit_approvals", migrate_tool.TABLES)
        self.assertIn("credit_approvals", migrate_tool.TABLES_WITH_ID)
        self.assertLess(
            migrate_tool.TABLES.index("invoices"), migrate_tool.TABLES.index("credit_approvals")
        )
        pg_schema = (ROOT / "faktupro" / "schema_postgres.sql").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS credit_approvals", pg_schema)
        self.assertIn("CHECK (status IN ('pending', 'approved', 'rejected'))", pg_schema)
        self.assertIn("uq_credit_approvals_pending_invoice", pg_schema)
        self.assertIn("uq_credit_approvals_approved_invoice", pg_schema)

        # --- Sauvegarde PostgreSQL : dump avec credit_approvals ---
        class FakeDescription:
            def __init__(self, name):
                self.name = name

        class FakeDumpCursor:
            def __init__(self, existing, data):
                self.existing = existing
                self.data = data
                self._rows = []
                self._description = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=None):
                if "information_schema.tables" in sql:
                    self._rows = [(t,) for t in self.existing]
                    self._description = None
                elif sql.startswith('SELECT * FROM "'):
                    table = sql.split('"')[1]
                    info = self.data[table]
                    self._description = [FakeDescription(c) for c in info["columns"]]
                    self._rows = list(info["rows"])
                else:
                    self._rows = []

            @property
            def description(self):
                return self._description

            def fetchall(self):
                return list(self._rows)

        class FakeDumpConn:
            def __init__(self, existing, data):
                self.existing = existing
                self.data = data
                self.isolation_level = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def cursor(self):
                return FakeDumpCursor(self.existing, self.data)

        approval_columns = [
            "id", "company_id", "invoice_id", "requested_by", "requested_at", "status",
            "decided_by", "decided_at", "decision_note", "invoice_total", "client_exposure",
            "fingerprint", "consumed_at", "consumed_by",
        ]
        approval_row = [
            1, 1, 2, 3, "2026-12-27 10:00:00", "approved", 1, "2026-12-27 10:05:00",
            "Accord", 6000, 4000, "abc", None, None,
        ]
        existing = [
            "users", "companies", "invoices", "credit_approvals", "invoice_items",
            "schema_migrations",
        ]
        dump_data = {
            "users": {"columns": ["id", "name"], "rows": [[1, "Admin"]]},
            "companies": {"columns": ["id", "name"], "rows": [[1, "Mon Entreprise"]]},
            "invoices": {"columns": ["id"], "rows": []},
            "credit_approvals": {"columns": approval_columns, "rows": [approval_row]},
            "invoice_items": {"columns": ["id"], "rows": []},
            "schema_migrations": {"columns": ["version"], "rows": [[2]]},
        }
        dump_conn = FakeDumpConn(existing, dump_data)
        fake_dump_psycopg = mock.Mock()
        fake_dump_psycopg.IsolationLevel.REPEATABLE_READ = "repeatable-read"
        fake_dump_psycopg.connect.return_value = dump_conn
        with mock.patch.dict(sys.modules, {"psycopg": fake_dump_psycopg}):
            raw = backups._pg_dump_payload("postgresql://test/neon")
        payload = backups._validate_pg_payload(raw)
        self.assertIn("credit_approvals", payload["tables"])
        self.assertEqual(payload["tables"]["credit_approvals"]["columns"], approval_columns)
        self.assertEqual(payload["tables"]["credit_approvals"]["rows"], [approval_row])

        # --- Restauration d'un ancien payload sans credit_approvals ---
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
        self.assertNotIn("credit_approvals", backups._validate_pg_payload(old_raw)["tables"])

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
            fake_restore_psycopg = mock.Mock()
            fake_restore_psycopg.connect.return_value = FakeRestoreConn(statements)
            with mock.patch.dict(sys.modules, {"psycopg": fake_restore_psycopg}):
                backups._pg_restore_payload("postgresql://test/neon", payload_obj)
            return statements

        old_statements = run_restore(backups._validate_pg_payload(old_raw))
        truncate_sql = next(
            s for kind, s, _ in old_statements if kind == "execute" and s.startswith("TRUNCATE ")
        )
        self.assertIn('"credit_approvals"', truncate_sql)
        old_insert_tables = [
            s.split('"')[1]
            for kind, s, _ in old_statements
            if kind == "executemany" and s.startswith('INSERT INTO "')
        ]
        # `invoices` est vide dans l'ancien payload : aucun executemany n'est émis pour elle.
        self.assertEqual(old_insert_tables, ["users", "companies", "schema_migrations"])
        self.assertFalse(
            any(
                "pg_get_serial_sequence('credit_approvals'" in s
                for kind, s, _ in old_statements
                if kind == "execute"
            )
        )
        self.assertTrue(any(kind == "commit" for kind, _, _ in old_statements))

        # --- Restauration d'un payload contenant credit_approvals ---
        new_statements = run_restore(payload)
        new_truncate = next(
            s for kind, s, _ in new_statements if kind == "execute" and s.startswith("TRUNCATE ")
        )
        self.assertIn('"credit_approvals"', new_truncate)
        approval_inserts = [
            (s, rows) for kind, s, rows in new_statements
            if kind == "executemany" and s.startswith('INSERT INTO "credit_approvals"')
        ]
        self.assertEqual(len(approval_inserts), 1)
        insert_sql, rows = approval_inserts[0]
        self.assertIn('"fingerprint"', insert_sql)
        self.assertEqual([list(row) for row in rows], [approval_row])
        self.assertTrue(
            any(
                kind == "execute" and "pg_get_serial_sequence('credit_approvals'" in s
                for kind, s, _ in new_statements
            )
        )


if __name__ == "__main__":
    unittest.main()
