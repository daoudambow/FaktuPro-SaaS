"""Tests du lot « Balance âgée clients et échéancier fournisseurs » (lecture seule)."""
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
from faktupro.currency import format_money  # noqa: E402
from faktupro.db import get_db  # noqa: E402
from faktupro.tenancy import create_company_for_user  # noqa: E402


def body(resp) -> str:
    return html.unescape(resp.get_data(as_text=True))


PASSWORD_HASH = generate_password_hash("AdminPass123", method="pbkdf2:sha256:1000")


class FinancialReportsTests(unittest.TestCase):
    PASSWORD = "AdminPass123"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_financial_reports.sqlite")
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
            self.admin_id, self.company_a = self._add_user(
                db, "Admin A", "admin-a@faktupro.test", "admin", "Entreprise Alpha"
            )
            self.agent_id, _ = self._add_user(db, "Agent A", "agent-a@faktupro.test", "agent")
            self.manager_id, _ = self._add_user(db, "Manager A", "manager-a@faktupro.test", "manager")
            self.cashier_id, _ = self._add_user(db, "Cashier A", "cashier-a@faktupro.test", "cashier")
            for user_id, role in (
                (self.agent_id, "agent"),
                (self.manager_id, "manager"),
                (self.cashier_id, "cashier"),
            ):
                db.execute(
                    "INSERT INTO memberships (company_id, user_id, role, is_active) "
                    "VALUES (?, ?, ?, 1)",
                    (self.company_a, user_id, role),
                )
                db.execute(
                    "UPDATE users SET last_company_id = ? WHERE id = ?",
                    (self.company_a, user_id),
                )
            self.admin_b_id, self.company_b = self._add_user(
                db, "Admin B", "admin-b@faktupro.test", "admin", "Entreprise Beta"
            )
            db.commit()
        self.client_a1 = self._insert_client(self.company_a, "Client Alpha Un")
        self.client_a2 = self._insert_client(self.company_a, "Client Alpha Deux")
        self.client_b = self._insert_client(self.company_b, "Client Beta Secret")
        self.supplier_a1 = self._insert_supplier(self.company_a, "Fournisseur Alpha Un")
        self.supplier_a2 = self._insert_supplier(self.company_a, "Fournisseur Alpha Deux")
        self.supplier_b = self._insert_supplier(self.company_b, "Fournisseur Beta Secret")

    def _add_user(self, db, name, email, role, company_name=None):
        cur = db.execute(
            "INSERT INTO users (name, email, password_hash, role, is_active, "
            "email_verified_at) VALUES (?, ?, ?, ?, 1, datetime('now'))",
            (name, email, PASSWORD_HASH, role),
        )
        user_id = cur.lastrowid
        company_id = None
        if company_name:
            company_id = create_company_for_user(
                db, user_id, company_name, "XOF", "Sénégal", "SARL"
            )
        return user_id, company_id

    def _insert_client(self, company_id, name):
        cur = self._conn.execute(
            "INSERT INTO clients (company_id, name, email) VALUES (?, ?, ?)",
            (company_id, name, f"{company_id}-{name[:5]}@client.test".replace(" ", "-")),
        )
        self._conn.commit()
        return cur.lastrowid

    def _insert_supplier(self, company_id, name):
        cur = self._conn.execute(
            "INSERT INTO suppliers (company_id, name) VALUES (?, ?)", (company_id, name)
        )
        self._conn.commit()
        return cur.lastrowid

    def login(self, email):
        if email not in self._clients:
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
            self._clients[email] = client
        return self._clients[email]

    def client_for(self, role):
        email = {
            "admin": "admin-a@faktupro.test",
            "agent": "agent-a@faktupro.test",
            "manager": "manager-a@faktupro.test",
            "cashier": "cashier-a@faktupro.test",
            "admin_b": "admin-b@faktupro.test",
        }[role]
        return self.login(email)

    def token(self, client) -> str:
        with client.session_transaction() as sess:
            token = sess.get("_csrf")
            if not token:
                token = secrets.token_urlsafe(32)
                sess["_csrf"] = token
            return token

    def get(self, path, role="admin", follow_redirects=True):
        return self.client_for(role).get(path, follow_redirects=follow_redirects)

    def _date(self, days: int) -> str:
        return (self.today + timedelta(days=days)).isoformat()

    def insert_invoice(
        self,
        number,
        *,
        company_id=None,
        client_id=None,
        status="sent",
        total=10000,
        amount_paid=0,
        currency="XOF",
        rate=1,
        due_date=None,
    ):
        company_id = company_id or self.company_a
        client_id = client_id or self.client_a1
        cur = self._conn.execute(
            "INSERT INTO invoices (company_id, number, client_id, status, issue_date, "
            "due_date, subtotal, tax_rate, tax_amount, total, amount_paid, currency_code, "
            "exchange_rate, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)",
            (
                company_id,
                number,
                client_id,
                status,
                self.today_iso,
                due_date or self.today_iso,
                total,
                total,
                amount_paid,
                currency,
                rate,
                self.admin_id,
            ),
        )
        self._conn.commit()
        return cur.lastrowid

    def insert_supplier_invoice(
        self,
        number,
        *,
        company_id=None,
        supplier_id=None,
        status="open",
        amount=10000,
        amount_paid=0,
        due_date=None,
    ):
        company_id = company_id or self.company_a
        supplier_id = supplier_id or self.supplier_a1
        cur = self._conn.execute(
            "INSERT INTO supplier_invoices (company_id, supplier_id, supplier_invoice_number, "
            "issue_date, due_date, amount, amount_paid, status, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                company_id,
                supplier_id,
                number,
                self.today_iso,
                due_date or self.today_iso,
                amount,
                amount_paid,
                status,
                self.admin_id,
            ),
        )
        self._conn.commit()
        return cur.lastrowid

    def _db_snapshot(self) -> str:
        return "\n".join(self._conn.iterdump())

    # ------------------------------------------------------------------
    # 1. Balance âgée : tranches exactes, exclusions, partiel, devise
    # ------------------------------------------------------------------
    def test_aging_buckets_exclusions_partial_and_currency(self):
        # Un client avec toutes les frontières de tranches.
        buckets_spec = [
            ("FAC-ND", 0, 1000),        # échéance aujourd'hui -> non échues
            ("FAC-FUT", 5, 1000),       # future -> non échues
            ("FAC-D1", -1, 1100),       # 1 jour
            ("FAC-D30", -30, 1200),     # 30 jours
            ("FAC-D31", -31, 1300),     # 31 jours
            ("FAC-D60", -60, 1400),     # 60 jours
            ("FAC-D61", -61, 1500),     # 61 jours
            ("FAC-D90", -90, 1600),     # 90 jours
            ("FAC-D91", -91, 1700),     # > 90 jours
        ]
        for number, days, total in buckets_spec:
            self.insert_invoice(
                number,
                client_id=self.client_a1,
                total=total,
                due_date=self._date(days),
            )
        # Facture partielle : seul le reste dû compte, dans sa tranche.
        self.insert_invoice(
            "FAC-PART",
            client_id=self.client_a1,
            status="partial",
            total=5000,
            amount_paid=2000,
            due_date=self._date(-10),
        )
        # Facture EUR convertie dans la devise de base (XOF) : 100 centimes EUR.
        self.insert_invoice(
            "FAC-EUR",
            client_id=self.client_a2,
            total=100,
            currency="EUR",
            rate=655.957,
            due_date=self._date(-2),
        )
        # Statuts exclus.
        self.insert_invoice("FAC-PAID", status="paid", total=9000, amount_paid=9000)
        self.insert_invoice("FAC-DRAFT", status="draft", total=9000)
        self.insert_invoice("FAC-CANCEL", status="cancelled", total=9000)
        self.insert_invoice("FAC-PART-SOLDE", status="partial", total=4000, amount_paid=4000)

        expected_buckets = {
            "not_due": 1000 + 1000,
            "d1_30": 1100 + 1200 + 3000 + 656,
            "d31_60": 1300 + 1400,
            "d61_90": 1500 + 1600,
            "d90_plus": 1700,
        }
        expected_total = sum(expected_buckets.values())
        self.assertEqual(expected_total, 15456)

        page = body(self.get("/rapports/balance-agee", role="admin"))
        for amount in list(expected_buckets.values()) + [expected_total]:
            self.assertIn(format_money(amount, "XOF"), page)
        for excluded in ("FAC-PAID", "FAC-DRAFT", "FAC-CANCEL", "FAC-PART-SOLDE"):
            self.assertNotIn(excluded, page)
        self.assertIn("Client Alpha Un", page)
        self.assertIn("Client Alpha Deux", page)
        self.assertIn("/clients/", page)
        self.assertNotIn("window.print", page)
        self.assertNotIn("onclick", page)
        # Le total général correspond au « Reste à recouvrer » des rapports.
        reports_page = body(self.get("/rapports", role="admin"))
        self.assertIn("Reste à recouvrer", reports_page)
        self.assertIn(format_money(expected_total, "XOF"), reports_page)
        self.assertIn("Balance âgée clients", reports_page)

    # ------------------------------------------------------------------
    # 2. Échéancier fournisseurs : tranches, 30 jours, tri
    # ------------------------------------------------------------------
    def test_supplier_schedule_buckets_exclusions_and_upcoming_window(self):
        entries = [
            ("SF-ND", 0, 1000),
            ("SF-UP1", 1, 1100),
            ("SF-UP30", 30, 1200),      # inclus dans les 30 prochains jours
            ("SF-UP31", 31, 9999),      # hors fenêtre de 30 jours
            ("SF-D1", -1, 1300),
            ("SF-D30", -30, 1400),
            ("SF-D31", -31, 1500),
            ("SF-D61", -61, 1600),
            ("SF-D91", -91, 1700),
        ]
        for number, days, amount in entries:
            self.insert_supplier_invoice(
                number,
                supplier_id=self.supplier_a1,
                amount=amount,
                due_date=self._date(days),
            )
        # Partiel : seul le reste dû est compté.
        self.insert_supplier_invoice(
            "SF-PART",
            supplier_id=self.supplier_a1,
            status="partial",
            amount=5000,
            amount_paid=2000,
            due_date=self._date(-5),
        )
        self.insert_supplier_invoice(
            "SF-EXCLU2", supplier_id=self.supplier_a2, status="open", amount=300, due_date=self._date(3)
        )
        # Exclus par statut.
        self.insert_supplier_invoice("SF-PAID", status="paid", amount=9000, amount_paid=9000)
        self.insert_supplier_invoice("SF-DRAFT", status="draft", amount=9000)
        self.insert_supplier_invoice("SF-CANCEL", status="cancelled", amount=9000)

        expected_buckets = {
            "not_due": 1000 + 1100 + 1200 + 9999 + 300,
            "d1_30": 1300 + 1400 + 3000,
            "d31_60": 1500,
            "d61_90": 1600,
            "d90_plus": 1700,
        }
        expected_total = sum(expected_buckets.values())

        page = body(self.get("/rapports/echeancier-fournisseurs", role="admin"))
        for amount in list(expected_buckets.values()) + [expected_total]:
            self.assertIn(format_money(amount, "XOF"), page)
        for excluded in ("SF-PAID", "SF-DRAFT", "SF-CANCEL"):
            self.assertNotIn(excluded, page)
        self.assertIn("Fournisseur Alpha Un", page)
        self.assertIn("Fournisseur Alpha Deux", page)
        self.assertIn("/fournisseurs/", page)
        self.assertNotIn("window.print", page)
        self.assertNotIn("onclick", page)

        upcoming_block = page.split("Prochaines échéances", 1)[1]
        for included in ("SF-ND", "SF-UP1", "SF-UP30", "SF-EXCLU2"):
            self.assertIn(included, upcoming_block, included)
        for excluded in ("SF-UP31", "SF-D1", "SF-D30", "SF-PART"):
            self.assertNotIn(excluded, upcoming_block, excluded)
        # Tri par échéance croissante dans la fenêtre.
        positions = [upcoming_block.index(n) for n in ("SF-ND", "SF-UP1", "SF-EXCLU2", "SF-UP30")]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("Factures fournisseurs", body(self.get("/factures-fournisseurs")))
        self.assertIn(
            "/rapports/echeancier-fournisseurs",
            body(self.get("/factures-fournisseurs")),
        )

    # ------------------------------------------------------------------
    # 3. Permissions, anonyme, liens conditionnels
    # ------------------------------------------------------------------
    def test_permissions_anonymous_and_conditional_links(self):
        for path in ("/rapports/balance-agee", "/rapports/echeancier-fournisseurs"):
            self.assertEqual(self.get(path, role="admin").status_code, 200)
            for role in ("agent", "manager", "cashier"):
                self.assertEqual(self.get(path, role=role).status_code, 403, (path, role))
            anon = self.app.test_client()
            resp = anon.get(path)
            self.assertIn(resp.status_code, (302, 303), path)
            self.assertIn("/login", resp.headers["Location"], path)

        admin_reports = body(self.get("/rapports", role="admin"))
        self.assertIn("/rapports/balance-agee", admin_reports)
        for role in ("agent", "manager"):
            page = body(self.get("/rapports", role=role))
            self.assertEqual(page.count("/rapports/balance-agee"), 0, role)
            self.assertNotIn("Balance âgée clients", page, role)
        self.assertEqual(self.get("/rapports", role="cashier").status_code, 403)

    # ------------------------------------------------------------------
    # 4. Isolation entre entreprises
    # ------------------------------------------------------------------
    def test_company_isolation(self):
        self.insert_invoice(
            "FAC-ALPHA-SECRET",
            company_id=self.company_a,
            client_id=self.client_a1,
            total=4321,
            due_date=self._date(-15),
        )
        self.insert_invoice(
            "FAC-BETA-SECRET",
            company_id=self.company_b,
            client_id=self.client_b,
            total=8765,
            due_date=self._date(-15),
        )
        self.insert_supplier_invoice(
            "SF-ALPHA-SECRET",
            company_id=self.company_a,
            supplier_id=self.supplier_a1,
            amount=3210,
            due_date=self._date(-15),
        )
        self.insert_supplier_invoice(
            "SF-BETA-SECRET",
            company_id=self.company_b,
            supplier_id=self.supplier_b,
            amount=7654,
            due_date=self._date(-15),
        )

        page_a = body(self.get("/rapports/balance-agee", role="admin"))
        self.assertIn(format_money(4321, "XOF"), page_a)
        self.assertNotIn("Client Beta Secret", page_a)
        self.assertNotIn(format_money(8765, "XOF"), page_a)

        page_b = body(self.get("/rapports/balance-agee", role="admin_b"))
        self.assertIn("Client Beta Secret", page_b)
        self.assertNotIn("Client Alpha Un", page_b)
        self.assertNotIn(format_money(4321, "XOF"), page_b)

        sched_a = body(self.get("/rapports/echeancier-fournisseurs", role="admin"))
        self.assertIn("Fournisseur Alpha Un", sched_a)
        self.assertNotIn("Fournisseur Beta Secret", sched_a)
        self.assertNotIn("SF-BETA-SECRET", sched_a)
        self.assertNotIn(format_money(7654, "XOF"), sched_a)

        sched_b = body(self.get("/rapports/echeancier-fournisseurs", role="admin_b"))
        self.assertIn("Fournisseur Beta Secret", sched_b)
        self.assertNotIn("Fournisseur Alpha Un", sched_b)
        self.assertNotIn("SF-ALPHA-SECRET", sched_b)

    # ------------------------------------------------------------------
    # 5. Lecture seule stricte
    # ------------------------------------------------------------------
    def test_read_only_no_database_writes(self):
        self.insert_invoice(
            "FAC-RO",
            status="partial",
            total=5000,
            amount_paid=2000,
            due_date=self._date(-40),
        )
        self.insert_supplier_invoice(
            "SF-RO", status="partial", amount=4000, amount_paid=1000, due_date=self._date(10)
        )
        # Tous les clients connectés mis en cache avant l'instantané.
        for role in ("admin", "agent", "manager", "cashier", "admin_b"):
            self.client_for(role)
        before = self._db_snapshot()
        for role in ("admin", "admin_b"):
            for path in (
                "/rapports/balance-agee",
                "/rapports/echeancier-fournisseurs",
                "/rapports",
                "/factures-fournisseurs",
                "/dashboard",
            ):
                resp = self.get(path, role=role)
                self.assertEqual(resp.status_code, 200, (role, path))
        for role in ("agent", "manager", "cashier"):
            for path in ("/rapports/balance-agee", "/rapports/echeancier-fournisseurs"):
                self.assertEqual(self.get(path, role=role).status_code, 403)
        self.assertEqual(self._db_snapshot(), before)


if __name__ == "__main__":
    unittest.main()
