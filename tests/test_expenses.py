"""Tests du lot « Dépenses simples » (accès admin, validations, audit, backups)."""
from __future__ import annotations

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
from faktupro import backups, create_app, db as db_module, expenses  # noqa: E402
from faktupro.db import init_db  # noqa: E402
from faktupro.utils import PAYMENT_METHODS, format_money  # noqa: E402


class ExpensesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_expenses.sqlite")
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
        self.month_start = self.today.replace(day=1)
        self.prev_month_last = self.month_start - timedelta(days=1)
        self.prev_month_first = self.prev_month_last.replace(day=1)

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

    def post(self, path, data=None, follow_redirects=True, client=None, **kwargs):
        client = client or self.client
        payload = dict(data or {})
        payload.setdefault("csrf_token", self.token(client))
        return client.post(path, data=payload, follow_redirects=follow_redirects, **kwargs)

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
        return self.query_one("SELECT id FROM companies WHERE name = 'Mon Entreprise'")["id"]

    def login(self, email="admin@faktupro.test", password="AdminPass123"):
        self.client.get("/login")
        return self.post("/login", {"email": email, "password": password})

    def logout(self):
        return self.post("/logout")

    add_member = add_member

    def current_company_id(self):
        with self.client.session_transaction() as sess:
            return sess.get("company_id")

    def create_expense(
        self,
        label="Loyer bureau",
        amount="1000",
        category="loyer",
        expense_date=None,
        payment_method="Espèces",
        reference="REF-001",
        **extra,
    ):
        payload = {
            "label": label,
            "category": category,
            "expense_date": expense_date or self.today_iso,
            "amount": amount,
            "payment_method": payment_method,
            "reference": reference,
        }
        payload.update(extra)
        return self.post("/depenses/nouvelle", payload)

    def insert_expense(
        self,
        company_id,
        label,
        amount,
        *,
        expense_date,
        category="autre",
        payment_method="Espèces",
        reference="",
        created_by=1,
    ):
        self.execute(
            "INSERT INTO expenses (company_id, expense_date, category, label, amount, "
            "payment_method, reference, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (company_id, expense_date, category, label, amount, payment_method, reference, created_by),
        )
        return self.query_one("SELECT id FROM expenses WHERE label = ? ORDER BY id DESC LIMIT 1", (label,))["id"]

    # ------------------------------------------------------------------
    # Accès, rôles, CSRF, aide
    # ------------------------------------------------------------------
    def test_admin_access_anonymous_redirect_agent_403_and_csrf(self):
        cid = self.setup_admin()
        admin_id = self.query_one("SELECT id FROM users WHERE email = 'admin@faktupro.test'")["id"]

        # Catégories fixes et aide visible.
        self.assertEqual(
            expenses.EXPENSE_CATEGORIES,
            {
                "loyer": "Loyer et local",
                "telecom_internet": "Télécom et internet",
                "energie": "Électricité et eau",
                "transport": "Transport et déplacements",
                "fournitures": "Fournitures et consommables",
                "salaires_charges": "Salaires et charges du personnel",
                "services_externes": "Services externes et prestataires",
                "autre": "Autres dépenses",
            },
        )
        html = self.get("/depenses").get_data(as_text=True)
        self.assertIn("Nouvelle dépense", html)
        self.assertIn('href="/depenses"', html)
        form_html = self.get("/depenses/nouvelle").get_data(as_text=True)
        escaped_hint = expenses.FORM_HINT.replace("'", "&#39;")
        self.assertIn(escaped_hint, form_html)
        for label in expenses.EXPENSE_CATEGORIES.values():
            self.assertIn(label, form_html)
        for method in PAYMENT_METHODS:
            self.assertIn(method, form_html)

        # Création admin valide, malgré un company_id forgé dans le formulaire.
        resp = self.create_expense(
            label="Loyer bureau Plateau",
            amount="1250",
            category="loyer",
            payment_method="Virement",
            reference="LOY-2026-12",
            company_id="999999",
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Loyer bureau Plateau", html)
        self.assertIn("Total des dépenses affichées : " + format_money(1250, "XOF"), html)
        self.assertIn('data-confirm-variant="danger"', html)
        self.assertIn('data-confirm-ok="Supprimer"', html)
        row = self.query_one("SELECT * FROM expenses WHERE label = 'Loyer bureau Plateau'")
        self.assertIsNotNone(row)
        self.assertEqual(int(row["company_id"]), int(cid))
        self.assertEqual(int(row["amount"]), 1250)
        self.assertEqual(row["category"], "loyer")
        self.assertEqual(row["payment_method"], "Virement")
        self.assertEqual(row["reference"], "LOY-2026-12")
        self.assertEqual(row["expense_date"], self.today_iso)
        self.assertEqual(int(row["created_by"]), int(admin_id))
        expense_id = row["id"]

        edit_html = self.get(f"/depenses/{expense_id}/modifier").get_data(as_text=True)
        self.assertIn("Modifier la dépense", edit_html)
        self.assertIn("Loyer bureau Plateau", edit_html)
        self.assertIn(escaped_hint, edit_html)

        # CSRF obligatoire sur création, modification et suppression.
        edit_payload = {
            "label": "Loyer bureau Plateau",
            "category": "loyer",
            "expense_date": self.today_iso,
            "amount": "1250",
            "payment_method": "Virement",
            "reference": "LOY-2026-12",
        }
        for path, payload in (
            ("/depenses/nouvelle", edit_payload),
            (f"/depenses/{expense_id}/modifier", edit_payload),
            (f"/depenses/{expense_id}/supprimer", {}),
        ):
            resp = self.client.post(path, data=payload)
            self.assertEqual(resp.status_code, 400, path)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM expenses")["n"], 1)
        self.assertEqual(self.query_one("SELECT label FROM expenses WHERE id = ?", (expense_id,))["label"],
                         "Loyer bureau Plateau")

        # Identifiants inconnus.
        self.assertEqual(self.get("/depenses/999999/modifier").status_code, 404)
        self.assertEqual(self.post("/depenses/999999/supprimer").status_code, 404)

        # Agent : 403 sur toutes les routes dépenses et aucune trace sur le tableau de bord.
        self.add_member("agent-depenses@faktupro.test", "AgentPass123", "Agent Dépenses")
        self.logout()
        self.login("agent-depenses@faktupro.test", "AgentPass123")
        self.assertEqual(self.get("/depenses").status_code, 403)
        self.assertEqual(self.get("/depenses/nouvelle").status_code, 403)
        self.assertEqual(self.post("/depenses/nouvelle", edit_payload).status_code, 403)
        self.assertEqual(self.get(f"/depenses/{expense_id}/modifier").status_code, 403)
        self.assertEqual(self.post(f"/depenses/{expense_id}/modifier", edit_payload).status_code, 403)
        self.assertEqual(self.post(f"/depenses/{expense_id}/supprimer").status_code, 403)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM expenses")["n"], 1)
        self.assertEqual(self.query_one("SELECT amount FROM expenses WHERE id = ?", (expense_id,))["amount"], 1250)
        dash = self.get("/dashboard").get_data(as_text=True)
        self.assertNotIn("Dépenses du mois en cours", dash)
        self.assertNotIn("Voir les dépenses", dash)
        self.assertNotIn('href="/depenses"', dash)
        self.assertNotIn("Loyer bureau Plateau", dash)

        # Anonyme : redirection vers /login sur toutes les routes (GET et POST avec CSRF valide).
        anon = self.app.test_client()
        for path in ("/depenses", "/depenses/nouvelle", f"/depenses/{expense_id}/modifier"):
            resp = anon.get(path)
            self.assertEqual(resp.status_code, 302, path)
            self.assertIn("/login", resp.headers["Location"])
        self.token(anon)
        for path, payload in (
            ("/depenses/nouvelle", edit_payload),
            (f"/depenses/{expense_id}/modifier", edit_payload),
            (f"/depenses/{expense_id}/supprimer", {}),
        ):
            resp = self.post(path, payload, follow_redirects=False, client=anon)
            self.assertEqual(resp.status_code, 302, path)
            self.assertIn("/login", resp.headers["Location"])

    # ------------------------------------------------------------------
    # Validations serveur et formulaire forgé
    # ------------------------------------------------------------------
    def test_validation_create_edit_and_forged_fields(self):
        cid = self.setup_admin()
        admin_id = self.query_one("SELECT id FROM users WHERE email = 'admin@faktupro.test'")["id"]
        base = {
            "label": "Fournitures bureau",
            "category": "fournitures",
            "expense_date": self.today_iso,
            "amount": "2500",
            "payment_method": "Espèces",
            "reference": "FAC-42",
        }
        invalid_cases = [
            ({"label": ""}, "Le libellé de la dépense est obligatoire."),
            ({"label": "   "}, "Le libellé de la dépense est obligatoire."),
            ({"label": "x" * 201}, "Le libellé ne doit pas dépasser 200 caractères."),
            ({"category": "salaire"}, "Choisissez une catégorie valide."),
            ({"category": ""}, "Choisissez une catégorie valide."),
            ({"expense_date": "2026-02-31"}, "Date de dépense invalide (format AAAA-MM-JJ)."),
            ({"expense_date": "27/12/2026"}, "Date de dépense invalide (format AAAA-MM-JJ)."),
            ({"amount": ""}, "Montant invalide"),
            ({"amount": "0"}, "Montant invalide"),
            ({"amount": "-100"}, "Montant invalide"),
            ({"amount": "abc"}, "Montant invalide"),
            ({"amount": "10.5"}, "Montant invalide"),
            ({"payment_method": "Bitcoin"}, "Choisissez un moyen de paiement valide."),
            ({"reference": "r" * 101}, "La référence ne doit pas dépasser 100 caractères."),
        ]
        for overrides, expected in invalid_cases:
            payload = dict(base)
            payload.update(overrides)
            payload["company_id"] = "999999"
            resp = self.post("/depenses/nouvelle", payload)
            self.assertEqual(resp.status_code, 200, overrides)
            self.assertIn(expected, resp.get_data(as_text=True), overrides)
            self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM expenses")["n"], 0, overrides)

        # Création valide (company_id forgé ignoré).
        resp = self.post("/depenses/nouvelle", {**base, "company_id": "999999"})
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT * FROM expenses WHERE label = 'Fournitures bureau'")
        self.assertIsNotNone(row)
        self.assertEqual(int(row["company_id"]), int(cid))
        self.assertEqual(row["category"], "fournitures")
        self.assertEqual(row["expense_date"], self.today_iso)
        self.assertEqual(int(row["amount"]), 2500)
        self.assertEqual(row["payment_method"], "Espèces")
        self.assertEqual(row["reference"], "FAC-42")
        self.assertEqual(int(row["created_by"]), int(admin_id))
        self.assertTrue(row["created_at"])
        self.assertTrue(row["updated_at"])
        expense_id = row["id"]

        # Modification valide, company_id forgé ignoré.
        edited = {
            "label": "Fournitures bureau corrigées",
            "category": "services_externes",
            "expense_date": self.prev_month_first.isoformat(),
            "amount": "3100",
            "payment_method": "Wave",
            "reference": "FAC-43",
            "company_id": "999999",
        }
        resp = self.post(f"/depenses/{expense_id}/modifier", edited)
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT * FROM expenses WHERE id = ?", (expense_id,))
        self.assertEqual(row["label"], "Fournitures bureau corrigées")
        self.assertEqual(row["category"], "services_externes")
        self.assertEqual(row["expense_date"], self.prev_month_first.isoformat())
        self.assertEqual(int(row["amount"]), 3100)
        self.assertEqual(row["payment_method"], "Wave")
        self.assertEqual(row["reference"], "FAC-43")
        self.assertEqual(int(row["company_id"]), int(cid))

        # Modification invalide : aucune corruption de la ligne existante.
        before = dict(row)
        bad_edit = dict(edited)
        bad_edit["label"] = ""
        bad_edit["amount"] = "0"
        resp = self.post(f"/depenses/{expense_id}/modifier", bad_edit)
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Le libellé de la dépense est obligatoire.", html)
        self.assertIn("Montant invalide", html)
        after = dict(self.query_one("SELECT * FROM expenses WHERE id = ?", (expense_id,)))
        for key in ("label", "category", "expense_date", "amount", "payment_method", "reference", "company_id"):
            self.assertEqual(after[key], before[key], key)

        # Contrainte SQL CHECK amount > 0.
        with self.assertRaises(sqlite3.IntegrityError):
            self.execute(
                "INSERT INTO expenses (company_id, expense_date, category, label, amount, payment_method) "
                "VALUES (?, ?, 'autre', 'Test contrainte', 0, 'Espèces')",
                (cid, self.today_iso),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.execute(
                "INSERT INTO expenses (company_id, expense_date, category, label, amount, payment_method) "
                "VALUES (?, ?, 'autre', 'Test contrainte', -5, 'Espèces')",
                (cid, self.today_iso),
            )

    # ------------------------------------------------------------------
    # Isolation multi-entreprises
    # ------------------------------------------------------------------
    def test_company_isolation_and_forged_company_id(self):
        cid_a = self.setup_admin()
        resp = self.create_expense(label="Dépense Alpha", amount="2000", category="loyer")
        self.assertEqual(resp.status_code, 200)
        row_a = self.query_one("SELECT * FROM expenses WHERE label = 'Dépense Alpha'")
        self.assertEqual(int(row_a["company_id"]), int(cid_a))
        expense_a = row_a["id"]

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
        cid_b = self.query_one("SELECT id FROM companies WHERE name = 'Beta SARL'")["id"]
        self.assertNotEqual(int(cid_b), int(cid_a))
        self.assertEqual(int(self.current_company_id()), int(cid_b))

        html = self.get("/depenses").get_data(as_text=True)
        self.assertNotIn("Dépense Alpha", html)
        self.assertIn("Total des dépenses affichées : " + format_money(0, "XOF"), html)
        self.assertEqual(self.get(f"/depenses/{expense_a}/modifier").status_code, 404)

        forged_edit = {
            "label": "Intrusion",
            "category": "loyer",
            "expense_date": self.today_iso,
            "amount": "9999",
            "payment_method": "Espèces",
            "reference": "",
            "company_id": str(cid_a),
        }
        self.assertEqual(self.post(f"/depenses/{expense_a}/modifier", forged_edit).status_code, 404)
        self.assertEqual(self.post(f"/depenses/{expense_a}/supprimer").status_code, 404)
        row_a_after = self.query_one("SELECT * FROM expenses WHERE id = ?", (expense_a,))
        self.assertEqual(row_a_after["label"], "Dépense Alpha")
        self.assertEqual(int(row_a_after["amount"]), 2000)

        resp = self.create_expense(label="Dépense Beta", amount="4000", category="energie")
        self.assertEqual(resp.status_code, 200)
        row_b = self.query_one("SELECT * FROM expenses WHERE label = 'Dépense Beta'")
        self.assertEqual(int(row_b["company_id"]), int(cid_b))
        expense_b = row_b["id"]
        html = self.get("/depenses").get_data(as_text=True)
        self.assertIn("Dépense Beta", html)
        self.assertNotIn("Dépense Alpha", html)
        self.assertIn("Total des dépenses affichées : " + format_money(4000, "XOF"), html)
        dash_b = self.get("/dashboard").get_data(as_text=True)
        self.assertIn("Dépenses du mois en cours", dash_b)
        self.assertIn(format_money(4000, "XOF"), dash_b)
        self.assertNotIn(format_money(2000, "XOF"), dash_b)

        # Retour sur A : A ne voit que sa dépense, et ne peut pas toucher celle de B.
        resp = self.post(f"/entreprises/{cid_a}/selectionner")
        self.assertEqual(resp.status_code, 200)
        html = self.get("/depenses").get_data(as_text=True)
        self.assertIn("Dépense Alpha", html)
        self.assertNotIn("Dépense Beta", html)
        self.assertIn("Total des dépenses affichées : " + format_money(2000, "XOF"), html)
        self.assertEqual(self.get(f"/depenses/{expense_b}/modifier").status_code, 404)
        self.assertEqual(self.post(f"/depenses/{expense_b}/modifier", forged_edit).status_code, 404)
        self.assertEqual(self.post(f"/depenses/{expense_b}/supprimer").status_code, 404)
        self.assertEqual(
            self.query_one("SELECT label FROM expenses WHERE id = ?", (expense_b,))["label"],
            "Dépense Beta",
        )

    # ------------------------------------------------------------------
    # Tableau de bord, filtres et audit
    # ------------------------------------------------------------------
    def test_dashboard_month_total_list_default_filters_and_audit(self):
        cid = self.setup_admin()
        admin_id = self.query_one("SELECT id FROM users WHERE email = 'admin@faktupro.test'")["id"]

        # Dépenses du mois courant (2) et du mois précédent (2).
        current_second_date = self.month_start.isoformat()
        self.insert_expense(
            cid, "Loyer bureau courant", 5000,
            expense_date=self.today_iso, category="loyer", payment_method="Virement",
            reference="REC-ALPHA", created_by=admin_id,
        )
        self.insert_expense(
            cid, "Électricité courant", 3000,
            expense_date=current_second_date, category="energie", payment_method="Espèces",
            reference="REC-BETA", created_by=admin_id,
        )
        self.insert_expense(
            cid, "Transport mois précédent début", 7000,
            expense_date=self.prev_month_first.isoformat(), category="transport",
            payment_method="Wave", reference="OLD-777", created_by=admin_id,
        )
        self.insert_expense(
            cid, "Divers mois précédent fin", 9000,
            expense_date=self.prev_month_last.isoformat(), category="autre",
            payment_method="Autre", reference="OLD-999", created_by=admin_id,
        )

        # Tableau de bord admin : carte et total du mois en cours uniquement.
        dash = self.get("/dashboard")
        self.assertEqual(dash.status_code, 200)
        html = dash.get_data(as_text=True)
        self.assertIn("Dépenses du mois en cours", html)
        self.assertIn("Voir les dépenses", html)
        self.assertIn('href="/depenses"', html)
        self.assertIn("Dépenses payées enregistrées manuellement (ne représente pas le solde bancaire)", html)
        self.assertIn(format_money(8000, "XOF"), html)
        self.assertNotIn(format_money(16000, "XOF"), html)
        self.assertNotIn(format_money(7000, "XOF"), html)
        self.assertNotIn(format_money(9000, "XOF"), html)

        # Liste par défaut : mois en cours uniquement.
        html = self.get("/depenses").get_data(as_text=True)
        self.assertIn("Loyer bureau courant", html)
        self.assertIn("Électricité courant", html)
        self.assertNotIn("Transport mois précédent début", html)
        self.assertNotIn("Divers mois précédent fin", html)
        self.assertIn("2 dépenses", html)
        self.assertIn("Total des dépenses affichées : " + format_money(8000, "XOF"), html)
        self.assertIn('href="/depenses?all=1"', html)

        # Tout voir : les 4 dépenses et le total complet.
        html = self.get("/depenses?all=1").get_data(as_text=True)
        for label in (
            "Loyer bureau courant", "Électricité courant",
            "Transport mois précédent début", "Divers mois précédent fin",
        ):
            self.assertIn(label, html)
        self.assertIn("4 dépenses", html)
        self.assertIn("Total des dépenses affichées : " + format_money(24000, "XOF"), html)

        # Filtres de dates exacts, y compris bornes du mois précédent.
        html = self.get(
            "/depenses",
            query_string={
                "start_date": self.prev_month_first.isoformat(),
                "end_date": self.prev_month_first.isoformat(),
            },
        ).get_data(as_text=True)
        self.assertIn("Transport mois précédent début", html)
        self.assertNotIn("Divers mois précédent fin", html)
        self.assertNotIn("Loyer bureau courant", html)
        self.assertIn("Total des dépenses affichées : " + format_money(7000, "XOF"), html)
        self.assertIn("1 dépense", html)

        html = self.get(
            "/depenses",
            query_string={
                "start_date": self.prev_month_last.isoformat(),
                "end_date": self.prev_month_last.isoformat(),
            },
        ).get_data(as_text=True)
        self.assertIn("Divers mois précédent fin", html)
        self.assertNotIn("Transport mois précédent début", html)
        self.assertIn("Total des dépenses affichées : " + format_money(9000, "XOF"), html)

        html = self.get(
            "/depenses",
            query_string={
                "start_date": self.prev_month_first.isoformat(),
                "end_date": self.prev_month_last.isoformat(),
            },
        ).get_data(as_text=True)
        self.assertIn("Transport mois précédent début", html)
        self.assertIn("Divers mois précédent fin", html)
        self.assertNotIn("Loyer bureau courant", html)
        self.assertIn("2 dépenses", html)
        self.assertIn("Total des dépenses affichées : " + format_money(16000, "XOF"), html)

        html = self.get(
            "/depenses",
            query_string={
                "start_date": self.month_start.isoformat(),
                "end_date": self.today_iso,
            },
        ).get_data(as_text=True)
        self.assertIn("Loyer bureau courant", html)
        self.assertIn("Électricité courant", html)
        self.assertNotIn("Transport mois précédent début", html)
        self.assertIn("Total des dépenses affichées : " + format_money(8000, "XOF"), html)

        # Filtres catégorie et recherche libellé/référence.
        html = self.get("/depenses?all=1&category=energie").get_data(as_text=True)
        self.assertIn("Électricité courant", html)
        self.assertNotIn("Loyer bureau courant", html)
        self.assertIn("Total des dépenses affichées : " + format_money(3000, "XOF"), html)

        html = self.get("/depenses?all=1&category=invalide").get_data(as_text=True)
        self.assertIn("Total des dépenses affichées : " + format_money(24000, "XOF"), html)

        html = self.get("/depenses?all=1&q=OLD-").get_data(as_text=True)
        self.assertIn("Transport mois précédent début", html)
        self.assertIn("Divers mois précédent fin", html)
        self.assertNotIn("Loyer bureau courant", html)
        self.assertIn("Total des dépenses affichées : " + format_money(16000, "XOF"), html)

        html = self.get("/depenses?all=1&q=alpha").get_data(as_text=True)
        self.assertIn("Loyer bureau courant", html)
        self.assertNotIn("Électricité courant", html)
        self.assertIn("Total des dépenses affichées : " + format_money(5000, "XOF"), html)

        # Audit : création, modification, suppression avec libellé et montant lisible.
        resp = self.create_expense(
            label="Carburant mission", amount="4500", category="transport",
            payment_method="Espèces", reference="BON-1",
        )
        self.assertEqual(resp.status_code, 200)
        created = self.query_one("SELECT * FROM expenses WHERE label = 'Carburant mission'")
        self.assertIsNotNone(created)
        expense_id = created["id"]
        log = self.query_one(
            "SELECT * FROM activity_log WHERE action = 'creation' AND entity = 'depense' "
            "AND entity_id = ? ORDER BY id DESC LIMIT 1",
            (expense_id,),
        )
        self.assertIsNotNone(log)
        self.assertEqual(int(log["company_id"]), int(cid))
        self.assertEqual(int(log["user_id"]), int(admin_id))
        self.assertIn("Carburant mission", log["details"])
        self.assertIn(format_money(4500, "XOF"), log["details"])

        resp = self.post(
            f"/depenses/{expense_id}/modifier",
            {
                "label": "Carburant mission corrigé",
                "category": "transport",
                "expense_date": self.today_iso,
                "amount": "6000",
                "payment_method": "Wave",
                "reference": "BON-2",
            },
        )
        self.assertEqual(resp.status_code, 200)
        log = self.query_one(
            "SELECT * FROM activity_log WHERE action = 'modification' AND entity = 'depense' "
            "AND entity_id = ? ORDER BY id DESC LIMIT 1",
            (expense_id,),
        )
        self.assertIsNotNone(log)
        self.assertIn("Carburant mission corrigé", log["details"])
        self.assertIn(format_money(6000, "XOF"), log["details"])

        resp = self.post(f"/depenses/{expense_id}/supprimer")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.query_one("SELECT id FROM expenses WHERE id = ?", (expense_id,)))
        log = self.query_one(
            "SELECT * FROM activity_log WHERE action = 'suppression' AND entity = 'depense' "
            "AND entity_id = ? ORDER BY id DESC LIMIT 1",
            (expense_id,),
        )
        self.assertIsNotNone(log)
        self.assertIn("Carburant mission corrigé", log["details"])
        self.assertIn(format_money(6000, "XOF"), log["details"])
        count = self.query_one(
            "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'depense' AND entity_id = ?",
            (expense_id,),
        )
        self.assertEqual(count["n"], 3)

    # ------------------------------------------------------------------
    # Pagination de la liste
    # ------------------------------------------------------------------
    def test_expenses_pagination_keeps_filters(self):
        cid = self.setup_admin()
        for index in range(23):
            self.insert_expense(
                cid,
                f"Dépense paginée {index:02d}",
                100,
                expense_date=self.today_iso,
                category="autre",
                reference="PAGE-REF",
            )
        html = self.get("/depenses").get_data(as_text=True)
        self.assertIn("Page 1 sur 2", html)
        self.assertIn("Suivant", html)
        self.assertIn("23 dépenses", html)
        self.assertIn("Total des dépenses affichées : " + format_money(2300, "XOF"), html)
        html = self.get("/depenses?page=2").get_data(as_text=True)
        self.assertIn("Page 2 sur 2", html)
        self.assertIn("Précédent", html)
        self.assertIn("Total des dépenses affichées : " + format_money(2300, "XOF"), html)
        html = self.get("/depenses?q=PAGE-REF&page=2").get_data(as_text=True)
        self.assertIn("Page 2 sur 2", html)
        self.assertIn("q=PAGE-REF", html)

    # ------------------------------------------------------------------
    # Absence d'effet sur facturation, paiements, stock et crédit
    # ------------------------------------------------------------------
    def test_expenses_have_no_effect_on_invoices_payments_stock_or_credit(self):
        self.setup_admin()
        client_id = self.post("/clients/nouveau", {"name": "Client Témoin", "email": "client@test.local"}).status_code
        self.assertEqual(client_id, 200)
        client = self.query_one("SELECT id FROM clients WHERE name = 'Client Témoin'")
        self.assertIsNotNone(client)
        client_id = client["id"]

        resp = self.post(
            "/produits/nouveau",
            {
                "name": "Produit Témoin", "sku": "SKU-T", "category": "Divers", "unit": "pièce",
                "description": "Produit de test", "price": "1000", "cost": "500",
                "stock": "10", "stock_alert": "2", "is_active": "1",
            },
        )
        self.assertEqual(resp.status_code, 200)
        product = self.query_one("SELECT id FROM products WHERE name = 'Produit Témoin'")
        self.assertIsNotNone(product)
        product_id = product["id"]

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
                "description": ["Produit Témoin"],
                "quantity": ["2"],
                "unit_price": ["1000"],
            },
        )
        self.assertEqual(resp.status_code, 200)
        invoice = self.query_one("SELECT * FROM invoices ORDER BY id DESC LIMIT 1")
        self.assertIsNotNone(invoice)
        invoice_id = invoice["id"]
        self.assertEqual(int(invoice["total"]), 2000)

        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertEqual(resp.status_code, 200)
        invoice = self.query_one("SELECT * FROM invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(invoice["status"], "sent")
        self.assertEqual(int(self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"]), 8)

        resp = self.post(
            f"/factures/{invoice_id}/paiements",
            {
                "amount": "700", "method": "Wave", "reference": "WAVE-T",
                "paid_at": self.today_iso, "idempotency_key": secrets.token_urlsafe(24),
            },
        )
        self.assertEqual(resp.status_code, 200)
        invoice = self.query_one("SELECT * FROM invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(invoice["status"], "partial")
        self.assertEqual(int(invoice["amount_paid"]), 700)

        resp = self.post(f"/clients/{client_id}/credit", {"credit_limit": "5000"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(int(self.query_one("SELECT credit_limit FROM clients WHERE id = ?", (client_id,))["credit_limit"]), 5000)

        def snapshot():
            return {
                "invoices": [dict(r) for r in self.query_all("SELECT * FROM invoices ORDER BY id")],
                "invoice_items": [dict(r) for r in self.query_all("SELECT * FROM invoice_items ORDER BY id")],
                "payments": [dict(r) for r in self.query_all("SELECT * FROM payments ORDER BY id")],
                "products": [dict(r) for r in self.query_all("SELECT * FROM products ORDER BY id")],
                "clients": [dict(r) for r in self.query_all("SELECT * FROM clients ORDER BY id")],
            }

        before = snapshot()
        resp = self.create_expense(label="Dépense sans effet", amount="2500", category="salaires_charges")
        self.assertEqual(resp.status_code, 200)
        expense_id = self.query_one("SELECT id FROM expenses WHERE label = 'Dépense sans effet'")["id"]
        after_create = snapshot()
        self.assertEqual(after_create, before)

        resp = self.post(
            f"/depenses/{expense_id}/modifier",
            {
                "label": "Dépense sans effet modifiée",
                "category": "salaires_charges",
                "expense_date": self.today_iso,
                "amount": "3500",
                "payment_method": "Virement",
                "reference": "SANS-EFFET",
            },
        )
        self.assertEqual(resp.status_code, 200)
        after_edit = snapshot()
        self.assertEqual(after_edit, before)

        resp = self.post(f"/depenses/{expense_id}/supprimer")
        self.assertEqual(resp.status_code, 200)
        after_delete = snapshot()
        self.assertEqual(after_delete, before)

        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM expenses")["n"], 0)
        invoice = self.query_one("SELECT status, amount_paid, total FROM invoices WHERE id = ?", (invoice_id,))
        self.assertEqual((invoice["status"], int(invoice["amount_paid"]), int(invoice["total"])), ("partial", 700, 2000))
        self.assertEqual(int(self.query_one("SELECT COUNT(*) AS n FROM payments")["n"]), 1)
        self.assertEqual(int(self.query_one("SELECT stock FROM products WHERE id = ?", (product_id,))["stock"]), 8)
        self.assertEqual(int(self.query_one("SELECT credit_limit FROM clients WHERE id = ?", (client_id,))["credit_limit"]), 5000)
        self.assertEqual(
            self.query_one(
                "SELECT COUNT(*) AS n FROM activity_log WHERE entity = 'depense' AND entity_id = ?",
                (expense_id,),
            )["n"],
            3,
        )

    # ------------------------------------------------------------------
    # Devises et décimales
    # ------------------------------------------------------------------
    def test_expense_amounts_follow_company_base_currency(self):
        self.setup_admin()
        resp = self.create_expense(label="Dépense XOF", amount="1250", category="loyer")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(int(self.query_one("SELECT amount FROM expenses WHERE label = 'Dépense XOF'")["amount"]), 1250)

        resp = self.create_expense(label="Dépense XOF invalide", amount="10.5", category="loyer")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Montant invalide", resp.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM expenses WHERE label = 'Dépense XOF invalide'"))

        resp = self.post(
            "/entreprises/nouvelle",
            {
                "name": "Euro Conseil",
                "legal_form": "SARL",
                "country": "France",
                "base_currency": "EUR",
            },
        )
        self.assertEqual(resp.status_code, 200)
        resp = self.create_expense(label="Dépense EUR", amount="10.50", category="fournitures", payment_method="Virement")
        self.assertEqual(resp.status_code, 200)
        row = self.query_one("SELECT amount FROM expenses WHERE label = 'Dépense EUR'")
        self.assertIsNotNone(row)
        self.assertEqual(int(row["amount"]), 1050)
        html = self.get("/depenses").get_data(as_text=True)
        self.assertIn("Dépense EUR", html)
        self.assertIn("Total des dépenses affichées : " + format_money(1050, "EUR"), html)

        resp = self.create_expense(label="Dépense EUR invalide", amount="10.505", category="fournitures")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Montant invalide", resp.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM expenses WHERE label = 'Dépense EUR invalide'"))

    # ------------------------------------------------------------------
    # Migration idempotente
    # ------------------------------------------------------------------
    def test_migration_is_idempotent_and_preserves_existing_expenses(self):
        path = os.path.join(self._tmp.name, "migration_expenses.sqlite")
        init_db(path)
        init_db(path)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(expenses)").fetchall()]
            self.assertEqual(
                columns,
                [
                    "id", "company_id", "expense_date", "category", "label", "amount",
                    "payment_method", "reference", "created_by", "created_at", "updated_at",
                ],
            )
            amount_col = next(row for row in conn.execute("PRAGMA table_info(expenses)").fetchall() if row["name"] == "amount")
            self.assertEqual(int(amount_col["notnull"]), 1)
            fks = conn.execute("PRAGMA foreign_key_list(expenses)").fetchall()
            self.assertTrue(any(fk["table"] == "companies" and fk["from"] == "company_id" for fk in fks))
            indexes = [
                row for row in conn.execute("PRAGMA index_list(expenses)").fetchall()
                if row["name"] == "idx_expenses_company_date"
            ]
            self.assertEqual(len(indexes), 1)
            index_cols = [row["name"] for row in conn.execute("PRAGMA index_info(idx_expenses_company_date)").fetchall()]
            self.assertEqual(index_cols, ["company_id", "expense_date"])
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'expenses'"
            ).fetchone()["sql"]
            self.assertIn("CHECK (amount > 0)", ddl)

            conn.execute("INSERT INTO companies (name, slug, base_currency) VALUES ('Ancienne SARL', 'ancienne', 'XOF')")
            company_id = conn.execute("SELECT id FROM companies WHERE slug = 'ancienne'").fetchone()["id"]
            conn.execute(
                "INSERT INTO expenses (company_id, expense_date, category, label, amount, payment_method, reference) "
                "VALUES (?, '2026-01-15', 'loyer', 'Loyer conservé', 4200, 'Espèces', 'KEEP-1')",
                (company_id,),
            )
            conn.commit()
        finally:
            conn.close()

        init_db(path)
        init_db(path)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT label, amount FROM expenses").fetchall()
            self.assertEqual([(row["label"], int(row["amount"])) for row in rows], [("Loyer conservé", 4200)])
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM companies WHERE slug = 'ancienne'").fetchone()[0], 1
            )
        finally:
            conn.close()

        # Ancienne base sans table expenses : init_db la crée vide sans toucher aux données.
        legacy_path = os.path.join(self._tmp.name, "legacy_expenses.sqlite")
        init_db(legacy_path)
        conn = sqlite3.connect(legacy_path)
        try:
            conn.execute("INSERT INTO companies (name, slug, base_currency) VALUES ('Legacy SARL', 'legacy', 'XOF')")
            conn.execute("DROP TABLE expenses")
            conn.commit()
            self.assertIsNone(
                conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'expenses'").fetchone()
            )
        finally:
            conn.close()

        init_db(legacy_path)
        init_db(legacy_path)
        conn = sqlite3.connect(legacy_path)
        conn.row_factory = sqlite3.Row
        try:
            self.assertIsNotNone(
                conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'expenses'").fetchone()
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM companies WHERE slug = 'legacy'").fetchone()[0], 1)
            self.assertIsNotNone(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_expenses_company_date'"
                ).fetchone()
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Sauvegardes PostgreSQL (mock psycopg, aucune connexion réelle)
    # ------------------------------------------------------------------
    def test_pg_tables_lists_include_expenses_after_companies(self):
        self.assertIn("expenses", backups.PG_TABLES)
        self.assertLess(backups.PG_TABLES.index("companies"), backups.PG_TABLES.index("expenses"))
        self.assertEqual(len(backups.PG_TABLES), len(set(backups.PG_TABLES)))
        self.assertIn("expenses", backups.PG_TABLES_WITH_ID)
        self.assertIn("expenses", db_module.PG_TABLES_WITH_ID)
        self.assertNotIn("expenses", backups.PG_REQUIRED_TABLES)
        self.assertEqual(backups.PG_TABLES.count("expenses"), 1)

    def test_pg_backup_payloads_and_old_restore_without_expenses(self):
        expense_columns = [
            "id", "company_id", "expense_date", "category", "label", "amount",
            "payment_method", "reference", "created_by", "created_at", "updated_at",
        ]
        expense_row = [1, 1, self.today_iso, "loyer", "Loyer sauvegardé", 5000,
                       "Virement", "BK-1", 2, "2026-12-27 10:00:00", "2026-12-27 10:00:00"]

        # --- Faux module psycopg pour _pg_dump_payload ---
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

        existing = ["users", "companies", "invoices", "schema_migrations", "expenses"]
        dump_data = {
            "users": {"columns": ["id", "name"], "rows": [[1, "Admin"]]},
            "companies": {"columns": ["id", "name"], "rows": [[1, "Mon Entreprise"]]},
            "invoices": {"columns": ["id"], "rows": []},
            "schema_migrations": {"columns": ["version"], "rows": [[2]]},
            "expenses": {"columns": expense_columns, "rows": [expense_row]},
        }
        dump_conn = FakeDumpConn(existing, dump_data)
        fake_dump_psycopg = mock.Mock()
        fake_dump_psycopg.IsolationLevel.REPEATABLE_READ = "repeatable-read"
        fake_dump_psycopg.connect.return_value = dump_conn
        with mock.patch.dict(sys.modules, {"psycopg": fake_dump_psycopg}):
            raw = backups._pg_dump_payload("postgresql://test/neon")
        payload = backups._validate_pg_payload(raw)
        self.assertIn("expenses", payload["tables"])
        self.assertEqual(payload["tables"]["expenses"]["columns"], expense_columns)
        self.assertEqual(payload["tables"]["expenses"]["rows"], [expense_row])

        # --- Restauration d'un ancien payload sans clé expenses ---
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
        self.assertNotIn("expenses", backups._validate_pg_payload(old_raw)["tables"])

        key = "ab" * 32
        old_file = Path(self._tmp.name) / "old-pg.fpbackup"
        old_file.write_bytes(backups.encrypt_bytes(old_raw, key))
        self.assertTrue(backups.verify_backup(str(old_file), key=key)["size"] > 0)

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
            conn = FakeRestoreConn(statements)
            fake_restore_psycopg = mock.Mock()
            fake_restore_psycopg.connect.return_value = conn
            with mock.patch.dict(sys.modules, {"psycopg": fake_restore_psycopg}):
                backups._pg_restore_payload("postgresql://test/neon", payload_obj)
            return statements

        statements = run_restore(backups._validate_pg_payload(old_raw))
        truncates = [s for kind, s, _ in statements if kind == "execute" and s.startswith("TRUNCATE ")]
        self.assertEqual(len(truncates), 1)
        self.assertIn('"expenses"', truncates[0])
        insert_tables = [
            s.split('"')[1] for kind, s, _ in statements
            if kind == "executemany" and s.startswith('INSERT INTO "')
        ]
        self.assertNotIn("expenses", insert_tables)
        self.assertEqual(insert_tables, ["users", "companies", "schema_migrations"])
        self.assertFalse(
            any("pg_get_serial_sequence('expenses'" in s for kind, s, _ in statements if kind == "execute")
        )
        self.assertTrue(any(kind == "commit" for kind, _, _ in statements))

        # --- Restauration d'un payload contenant expenses ---
        new_payload = dict(payload)
        restored = run_restore(new_payload)
        truncate_sql = next(s for kind, s, _ in restored if kind == "execute" and s.startswith("TRUNCATE "))
        self.assertIn('"expenses"', truncate_sql)
        expense_inserts = [
            (s, rows) for kind, s, rows in restored
            if kind == "executemany" and s.startswith('INSERT INTO "expenses"')
        ]
        self.assertEqual(len(expense_inserts), 1)
        insert_sql, rows = expense_inserts[0]
        self.assertIn('("id", "company_id", "expense_date", "category", "label", "amount", '
                      '"payment_method", "reference", "created_by", "created_at", "updated_at")', insert_sql)
        self.assertEqual(len(rows), 1)
        self.assertEqual(list(rows[0]), expense_row)
        self.assertTrue(
            any(
                kind == "execute" and "pg_get_serial_sequence('expenses'" in s
                for kind, s, _ in restored
            )
        )
        # Ordre de restauration : companies avant expenses.
        all_tables = []
        for kind, s, _ in restored:
            if kind == "executemany" and s.startswith('INSERT INTO "'):
                all_tables.append(s.split('"')[1])
        self.assertLess(all_tables.index("companies"), all_tables.index("expenses"))


if __name__ == "__main__":
    unittest.main()
