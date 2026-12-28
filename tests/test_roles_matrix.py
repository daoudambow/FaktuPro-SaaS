"""Tests de la matrice des rôles détaillés (admin, agent, manager, cashier)."""
from __future__ import annotations

import html
import os
import secrets
import sqlite3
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

from faktupro import create_app  # noqa: E402
from faktupro.db import get_db  # noqa: E402
from faktupro.tenancy import create_company_for_user  # noqa: E402


def body(resp) -> str:
    return html.unescape(resp.get_data(as_text=True))


PASSWORD_HASH = generate_password_hash("AdminPass123")


class RolesMatrixTests(unittest.TestCase):
    PASSWORD = "AdminPass123"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_roles.sqlite")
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
        self.due_iso = (self.today + timedelta(days=10)).isoformat()
        self._conn = sqlite3.connect(self.db_path, timeout=20)
        self._conn.row_factory = sqlite3.Row
        self._clients = {}
        self._seed()

    def tearDown(self):
        try:
            self._conn.close()
        except Exception:
            pass
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _seed(self):
        with self.app.app_context():
            db = get_db()
            password_hash = PASSWORD_HASH

            def add_user(name, email, role, company_name=None):
                cur = db.execute(
                    "INSERT INTO users (name, email, password_hash, role, is_active, "
                    "email_verified_at) VALUES (?, ?, ?, ?, 1, datetime('now'))",
                    (name, email, password_hash, role),
                )
                user_id = cur.lastrowid
                company_id = None
                if company_name:
                    company_id = create_company_for_user(
                        db, user_id, company_name, "XOF", "Sénégal", "SARL"
                    )
                return user_id, company_id

            self.admin_id, self.company_id = add_user(
                "Admin A", "admin@faktupro.test", "admin", "Entreprise Alpha"
            )
            self.agent_id, _ = add_user("Agent A", "agent@faktupro.test", "agent")
            self.manager_id, _ = add_user("Manager A", "manager@faktupro.test", "manager")
            self.cashier_id, _ = add_user("Cashier A", "cashier@faktupro.test", "cashier")
            for user_id, role in (
                (self.agent_id, "agent"),
                (self.manager_id, "manager"),
                (self.cashier_id, "cashier"),
            ):
                db.execute(
                    "INSERT INTO memberships (company_id, user_id, role, is_active) "
                    "VALUES (?, ?, ?, 1)",
                    (self.company_id, user_id, role),
                )
                db.execute(
                    "UPDATE users SET last_company_id = ? WHERE id = ?",
                    (self.company_id, user_id),
                )

            # Client + produit stocké pour les scénarios métier.
            cur = db.execute(
                "INSERT INTO clients (company_id, name, email) VALUES (?, ?, ?)",
                (self.company_id, "Client Alpha", "client@alpha.test"),
            )
            self.client_id = cur.lastrowid
            cur = db.execute(
                "INSERT INTO products (company_id, name, price, cost, stock, stock_alert, "
                "is_service, is_active) VALUES (?, ?, 1000, 500, 10, 2, 0, 1)",
                (self.company_id, "Article Alpha"),
            )
            self.product_id = cur.lastrowid
            db.commit()

    def _login(self, email):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_csrf"] = "jeton-connexion"
        resp = client.post(
            "/login",
            data={"email": email, "password": self.PASSWORD, "csrf_token": "jeton-connexion"},
            follow_redirects=False,
        )
        if resp.status_code not in (302, 303):
            raise AssertionError(f"échec de connexion de {email} : {resp.status_code}")
        return client

    def client_for(self, role):
        if role not in self._clients:
            self._clients[role] = self._login(f"{role}@faktupro.test")
        return self._clients[role]

    def token(self, client) -> str:
        with client.session_transaction() as sess:
            token = sess.get("_csrf")
            if not token:
                token = secrets.token_urlsafe(32)
                sess["_csrf"] = token
            return token

    def post(self, path, data=None, role="admin", follow_redirects=False):
        client = self.client_for(role)
        payload = dict(data or {})
        payload.setdefault("csrf_token", self.token(client))
        return client.post(path, data=payload, follow_redirects=follow_redirects)

    def get(self, path, role="admin", follow_redirects=True):
        return self.client_for(role).get(path, follow_redirects=follow_redirects)

    def query_one(self, sql, params=()):
        return self._conn.execute(sql, params).fetchone()

    def query_all(self, sql, params=()):
        return self._conn.execute(sql, params).fetchall()

    def execute(self, sql, params=()):
        self._conn.execute(sql, params)
        self._conn.commit()

    def insert_invoice(self, number, *, status="draft", total=5000, amount_paid=0, client_id=None):
        cur = self._conn.execute(
            "INSERT INTO invoices (company_id, number, client_id, status, issue_date, "
            "due_date, subtotal, tax_rate, tax_amount, total, amount_paid, currency_code, "
            "exchange_rate, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, 'XOF', 1, ?)",
            (
                self.company_id,
                number,
                client_id or self.client_id,
                status,
                self.today_iso,
                self.due_iso,
                total,
                total,
                amount_paid,
                self.admin_id,
            ),
        )
        invoice_id = cur.lastrowid
        self._conn.execute(
            "INSERT INTO invoice_items (company_id, invoice_id, product_id, description, "
            "quantity, unit_price, line_total, position) VALUES (?, ?, ?, ?, 1, ?, ?, 0)",
            (self.company_id, invoice_id, self.product_id, "Article Alpha", total, total),
        )
        self._conn.commit()
        return invoice_id

    def product_stock(self):
        return self.query_one(
            "SELECT stock FROM products WHERE id = ?", (self.product_id,)
        )["stock"]

    # ------------------------------------------------------------------
    # Validation des rôles
    # ------------------------------------------------------------------
    def test_admin_invitation_accepts_only_four_roles(self):
        for invalid in ("owner", "superadmin", "root", "directeur", ""):
            email = f"bad-{invalid or 'vide'}@faktupro.test"
            resp = self.post("/admin/utilisateurs/nouveau", {"email": email, "role": invalid})
            self.assertEqual(resp.status_code, 200)
            self.assertIn("Rôle invalide", body(resp))
            self.assertIsNone(
                self.query_one("SELECT 1 FROM invitations WHERE email = ?", (email,))
            )

        for role in ("manager", "cashier"):
            email = f"invite-{role}@faktupro.test"
            with mock.patch("faktupro.admin.send_email", return_value=True):
                resp = self.post("/admin/utilisateurs/nouveau", {"email": email, "role": role})
            self.assertIn(resp.status_code, (200, 302))
            row = self.query_one("SELECT role FROM invitations WHERE email = ?", (email,))
            self.assertIsNotNone(row)
            self.assertEqual(row["role"], role)

    def test_admin_edit_role_refuses_invalid_roles(self):
        for invalid in ("owner", "superadmin", "root"):
            resp = self.post(
                f"/admin/utilisateurs/{self.agent_id}/modifier",
                {"role": invalid, "is_active": "1"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn("Rôle invalide", body(resp))
            role = self.query_one(
                "SELECT role FROM memberships WHERE company_id = ? AND user_id = ?",
                (self.company_id, self.agent_id),
            )["role"]
            self.assertEqual(role, "agent")

        resp = self.post(
            f"/admin/utilisateurs/{self.agent_id}/modifier",
            {"role": "manager", "is_active": "1"},
        )
        self.assertIn(resp.status_code, (200, 302))
        role = self.query_one(
            "SELECT role FROM memberships WHERE company_id = ? AND user_id = ?",
            (self.company_id, self.agent_id),
        )["role"]
        self.assertEqual(role, "manager")
        # Restaure le rôle agent pour ne pas perturber les autres tests.
        self.execute(
            "UPDATE memberships SET role = 'agent' WHERE company_id = ? AND user_id = ?",
            (self.company_id, self.agent_id),
        )

    def test_user_form_displays_all_role_labels(self):
        page = body(self.get("/admin/utilisateurs/nouveau"))
        self.assertIn("Administrateur", page)
        self.assertIn("Agent", page)
        self.assertIn("Gestionnaire", page)
        self.assertIn("Comptable / Caissier", page)
        self.assertIn("tous les droits, y compris paramètres, finances et équipe", page)

    # ------------------------------------------------------------------
    # Matrice paramétrique des 4 rôles
    # ------------------------------------------------------------------
    def test_matrix_parametric_all_roles(self):
        # 1. GET lectures autorisées aux 4 rôles.
        for role in ("admin", "agent", "manager", "cashier"):
            for path in ("/factures", "/clients", "/stock"):
                resp = self.get(path, role=role)
                self.assertEqual(resp.status_code, 200, f"{role} GET {path}")

        # 2. Rapports : admin/agent/manager en GET, cashier interdit.
        for role in ("admin", "agent", "manager"):
            self.assertEqual(self.get("/rapports", role=role).status_code, 200)
            self.assertEqual(self.get("/rapports/export/factures.csv", role=role).status_code, 200)
        self.assertEqual(self.get("/rapports", role="cashier").status_code, 403)
        self.assertEqual(
            self.get("/rapports/export/factures.csv", role="cashier").status_code, 403
        )

        # 3. POST création client : 3 rôles autorisés, cashier 403.
        for role in ("admin", "agent", "manager"):
            name = f"Client {role}"
            resp = self.post("/clients/nouveau", {"name": name, "email": ""}, role=role)
            self.assertIn(resp.status_code, (200, 302), role)
            self.assertIsNotNone(
                self.query_one(
                    "SELECT 1 FROM clients WHERE company_id = ? AND name = ?",
                    (self.company_id, name),
                ),
                role,
            )
        before_clients = self.query_one("SELECT COUNT(*) AS n FROM clients")["n"]
        resp = self.post("/clients/nouveau", {"name": "Client interdit", "email": ""}, role="cashier")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM clients")["n"], before_clients)

        # 4. POST ajustement stock : admin + manager seulement.
        for role in ("admin", "manager"):
            stock_before = self.product_stock()
            resp = self.post(
                "/stock/ajuster",
                {"product_id": str(self.product_id), "direction": "in", "quantity": "3", "note": "Réception"},
                role=role,
            )
            self.assertIn(resp.status_code, (200, 302), role)
            self.assertEqual(self.product_stock(), stock_before + 3, role)
        for role in ("agent", "cashier"):
            stock_before = self.product_stock()
            resp = self.post(
                "/stock/ajuster",
                {"product_id": str(self.product_id), "direction": "in", "quantity": "5", "note": "Interdit"},
                role=role,
            )
            self.assertEqual(resp.status_code, 403, role)
            self.assertEqual(self.product_stock(), stock_before, role)

        # 5. Validation d'un brouillon : cashier 403, brouillon et stock inchangés.
        draft_id = self.insert_invoice("FAC-DRAFT-CASHIER", status="draft", total=2000)
        stock_before = self.product_stock()
        resp = self.post(f"/factures/{draft_id}/valider", role="cashier")
        self.assertEqual(resp.status_code, 403)
        row = self.query_one("SELECT status FROM invoices WHERE id = ?", (draft_id,))
        self.assertEqual(row["status"], "draft")
        self.assertEqual(self.product_stock(), stock_before)
        self.assertIsNone(
            self.query_one(
                "SELECT 1 FROM stock_movements WHERE invoice_id = ? AND movement_type = 'invoice_sale'",
                (draft_id,),
            )
        )

        # 6. Paiement client : les 4 rôles peuvent enregistrer un paiement, une seule ligne créée.
        for role in ("admin", "agent", "manager", "cashier"):
            inv_id = self.insert_invoice(f"FAC-PAY-{role.upper()}", status="sent", total=3000)
            idem = f"idem-{role}-" + secrets.token_urlsafe(12)
            resp = self.post(
                f"/factures/{inv_id}/paiements",
                {
                    "amount": "1000",
                    "method": "Espèces",
                    "paid_at": self.today_iso,
                    "reference": "",
                    "idempotency_key": idem,
                },
                role=role,
            )
            self.assertIn(resp.status_code, (200, 302), role)
            payments = self.query_all("SELECT * FROM payments WHERE invoice_id = ?", (inv_id,))
            self.assertEqual(len(payments), 1, role)
            row = self.query_one("SELECT amount_paid, status FROM invoices WHERE id = ?", (inv_id,))
            self.assertEqual(row["amount_paid"], 1000, role)
            self.assertEqual(row["status"], "partial", role)

        # 7. Suppression d'un paiement : admin seul.
        pay_inv = self.insert_invoice("FAC-DEL-PAY", status="sent", total=2000)
        pay_id = self._conn.execute(
            "INSERT INTO payments (company_id, invoice_id, amount, currency_code, method, "
            "reference, paid_at, created_by) VALUES (?, ?, 1000, 'XOF', 'Espèces', '', ?, ?)",
            (self.company_id, pay_inv, self.today_iso, self.admin_id),
        ).lastrowid
        self._conn.execute(
            "UPDATE invoices SET amount_paid = 1000, status = 'partial' WHERE id = ?", (pay_inv,)
        )
        self._conn.commit()
        for role in ("agent", "manager", "cashier"):
            resp = self.post(f"/paiements/{pay_id}/supprimer", role=role)
            self.assertEqual(resp.status_code, 403, role)
            self.assertIsNotNone(self.query_one("SELECT 1 FROM payments WHERE id = ?", (pay_id,)))
        resp = self.post(f"/paiements/{pay_id}/supprimer", role="admin")
        self.assertIn(resp.status_code, (200, 302))
        self.assertIsNone(self.query_one("SELECT 1 FROM payments WHERE id = ?", (pay_id,)))
        row = self.query_one("SELECT amount_paid, status FROM invoices WHERE id = ?", (pay_inv,))
        self.assertEqual(row["amount_paid"], 0)
        self.assertEqual(row["status"], "sent")

    # ------------------------------------------------------------------
    # Plafond de crédit : manager bloqué, demande, validation après approbation admin
    # ------------------------------------------------------------------
    def test_manager_credit_limit_blocked_then_approved_by_admin(self):
        self.execute(
            "UPDATE clients SET credit_limit = 1000 WHERE id = ?", (self.client_id,)
        )
        invoice_id = self.insert_invoice("FAC-LIMIT-MGR", status="draft", total=5000)

        resp = self.post(f"/factures/{invoice_id}/valider", role="manager", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Plafond de crédit dépassé", body(resp))
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "draft",
        )
        self.assertEqual(self.product_stock(), 10)

        resp = self.post(f"/credits/demandes/{invoice_id}", role="manager")
        self.assertIn(resp.status_code, (200, 302))
        approval = self.query_one(
            "SELECT * FROM credit_approvals WHERE invoice_id = ? AND status = 'pending'",
            (invoice_id,),
        )
        self.assertIsNotNone(approval)

        # L'agent ne peut pas décider l'approbation.
        resp = self.post(
            f"/credits/approbations/{approval['id']}/decision",
            {"decision": "approve"},
            role="agent",
        )
        self.assertEqual(resp.status_code, 403)

        resp = self.post(
            f"/credits/approbations/{approval['id']}/decision",
            {"decision": "approve"},
            role="admin",
        )
        self.assertIn(resp.status_code, (200, 302))
        self.assertEqual(
            self.query_one(
                "SELECT status FROM credit_approvals WHERE id = ?", (approval["id"],)
            )["status"],
            "approved",
        )

        resp = self.post(f"/factures/{invoice_id}/valider", role="manager", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "sent",
        )
        self.assertEqual(self.product_stock(), 9)

    # ------------------------------------------------------------------
    # Routes admin uniquement
    # ------------------------------------------------------------------
    def test_admin_only_routes_forbidden_for_non_admins(self):
        get_routes = (
            "/depenses",
            "/depenses/nouvelle",
            "/fournisseurs",
            "/fournisseurs/nouveau",
            "/factures-fournisseurs",
            "/factures-fournisseurs/nouvelle",
            "/credits/approbations",
            "/admin/parametres",
            "/admin/utilisateurs",
            "/admin/utilisateurs/nouveau",
            "/admin/journal",
        )
        for role in ("manager", "agent", "cashier"):
            for path in get_routes:
                resp = self.get(path, role=role)
                self.assertEqual(resp.status_code, 403, f"{role} GET {path}")
        for path in get_routes:
            resp = self.get(path, role="admin")
            self.assertEqual(resp.status_code, 200, f"admin GET {path}")

        # Plafond de crédit : POST admin seulement.
        for role in ("manager", "agent", "cashier"):
            resp = self.post(
                f"/clients/{self.client_id}/credit",
                {"credit_limit": "9000"},
                role=role,
            )
            self.assertEqual(resp.status_code, 403, role)
            limit = self.query_one(
                "SELECT credit_limit FROM clients WHERE id = ?", (self.client_id,)
            )["credit_limit"]
            self.assertNotEqual(limit, 9000, role)
        resp = self.post(
            f"/clients/{self.client_id}/credit",
            {"credit_limit": "9000"},
            role="admin",
        )
        self.assertIn(resp.status_code, (200, 302))
        self.assertEqual(
            self.query_one(
                "SELECT credit_limit FROM clients WHERE id = ?", (self.client_id,)
            )["credit_limit"],
            9000,
        )
        self.execute("UPDATE clients SET credit_limit = 0 WHERE id = ?", (self.client_id,))

    # ------------------------------------------------------------------
    # Dashboard : pas de montants ni liens dépenses/fournisseurs pour non-admin
    # ------------------------------------------------------------------
    def test_dashboard_hides_admin_finance_for_non_admins(self):
        for role in ("agent", "manager", "cashier"):
            page = body(self.get("/dashboard", role=role))
            self.assertEqual(self.get("/dashboard", role=role).status_code, 200)
            self.assertNotIn("/depenses", page)
            self.assertNotIn("/fournisseurs", page)
            self.assertNotIn("Dépenses du mois", page)
            self.assertNotIn("À payer à vos fournisseurs", page)
        admin_page = body(self.get("/dashboard", role="admin"))
        self.assertIn("/depenses", admin_page)
        self.assertIn("/fournisseurs", admin_page)
        self.assertIn("Dépenses du mois", admin_page)
        self.assertIn("À payer à vos fournisseurs", admin_page)

    # ------------------------------------------------------------------
    # Aide et masquage d'actions côté templates
    # ------------------------------------------------------------------
    def test_templates_hide_restricted_actions(self):
        draft_id = self.insert_invoice("FAC-TPL", status="draft", total=1000)
        sent_id = self.insert_invoice("FAC-TPL-SENT", status="sent", total=1000)
        for path in (
            "/factures/nouvelle",
            "/clients/nouveau",
            "/produits",
            "/devis",
            f"/factures/{sent_id}",
        ):
            page = body(self.get(path, role="cashier"))
            if path == "/produits":
                self.assertNotIn("/produits/nouveau", page)
            if path == f"/factures/{sent_id}":
                self.assertIn(f"/factures/{sent_id}/paiements", page)
        # Cashier ne voit pas le formulaire de validation du brouillon ni le bouton modifier.
        page = body(self.get(f"/factures/{draft_id}", role="cashier"))
        self.assertNotIn(f"/factures/{draft_id}/valider", page)
        self.assertNotIn("/factures/nouvelle", page)
        self.assertNotIn("/clients/nouveau", page)
        page = body(self.get("/stock", role="cashier"))
        self.assertNotIn("/stock/ajuster", page)
        page = body(self.get("/stock", role="manager"))
        self.assertIn("/stock/ajuster", page)

    # ------------------------------------------------------------------
    # Migration douce des contraintes CHECK de rôle (ancien schéma git)
    # ------------------------------------------------------------------
    def test_role_check_migration_from_old_schema_preserves_data(self):
        import subprocess

        from faktupro.db import init_db

        old_schema = subprocess.run(
            ["git", "show", "f92b7f1a9708b4918fdf8391495764f90e428440:faktupro/schema.sql"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout
        legacy_path = os.path.join(self._tmp.name, "legacy_roles.sqlite")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.executescript(old_schema)
            conn.execute(
                "INSERT INTO users (id, name, email, password_hash, role) "
                "VALUES (1, 'Admin Old', 'old-admin@test.local', 'hash', 'admin')"
            )
            conn.execute(
                "INSERT INTO companies (id, name, slug, owner_user_id) "
                "VALUES (1, 'Old Co', 'old-co', 1)"
            )
            conn.execute(
                "INSERT INTO memberships (company_id, user_id, role) VALUES (1, 1, 'admin')"
            )
            conn.execute(
                "INSERT INTO invitations (company_id, email, role, token_hash, expires_at) "
                "VALUES (1, 'old-invite@test.local', 'agent', 'hash-token', '2099-01-01')"
            )
            conn.execute(
                "INSERT INTO clients (id, company_id, name) VALUES (1, 1, 'Old Client')"
            )
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO users (name, email, password_hash, role) "
                    "VALUES ('Bad', 'bad@test.local', 'hash', 'manager')"
                )
        finally:
            conn.close()

        init_db(legacy_path)
        init_db(legacy_path)  # idempotent

        conn = sqlite3.connect(legacy_path)
        conn.row_factory = sqlite3.Row
        try:
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            user = conn.execute("SELECT * FROM users WHERE id = 1").fetchone()
            self.assertEqual(user["email"], "old-admin@test.local")
            membership = conn.execute("SELECT * FROM memberships WHERE user_id = 1").fetchone()
            self.assertEqual(membership["company_id"], 1)
            self.assertEqual(membership["role"], "admin")
            invitation = conn.execute("SELECT * FROM invitations").fetchone()
            self.assertEqual(invitation["email"], "old-invite@test.local")
            self.assertEqual(conn.execute("SELECT name FROM clients WHERE id = 1").fetchone()[0], "Old Client")
            # Les 4 rôles sont désormais acceptés par la contrainte.
            for role in ("manager", "cashier"):
                conn.execute(
                    "INSERT INTO users (name, email, password_hash, role) VALUES (?, ?, 'hash', ?)",
                    (role, f"{role}@test.local", role),
                )
            conn.commit()
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Anonyme et CSRF
    # ------------------------------------------------------------------
    def test_anonymous_redirected_and_csrf_required(self):
        anon = self.app.test_client()
        for path in ("/factures", "/clients", "/stock", "/rapports", "/depenses", "/admin/utilisateurs"):
            resp = anon.get(path)
            self.assertIn(resp.status_code, (302, 303), path)
            self.assertIn("/login", resp.headers.get("Location", ""), path)
        with anon.session_transaction() as sess:
            sess["_csrf"] = "jeton-anonyme"
        resp = anon.post(
            "/stock/ajuster",
            data={"product_id": str(self.product_id), "csrf_token": "jeton-anonyme"},
        )
        self.assertIn(resp.status_code, (302, 303))
        self.assertIn("/login", resp.headers.get("Location", ""))
        self.assertEqual(self.product_stock(), 10)

        # CSRF obligatoire pour un utilisateur connecté.
        client = self.client_for("manager")
        resp = client.post(
            "/stock/ajuster",
            data={"product_id": str(self.product_id), "direction": "in", "quantity": "1", "note": "x"},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.product_stock(), 10)


if __name__ == "__main__":
    unittest.main()
