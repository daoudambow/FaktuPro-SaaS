"""Tests du lot « Assistant de gestion déterministe + IA externe optionnelle »."""
from __future__ import annotations

import html
import json
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

os.environ["DATABASE_URL"] = ""
os.environ["FAKTUPRO_TEST_DATABASE_URL"] = ""
os.environ["SMTP_HOST"] = "127.0.0.1"
os.environ["SMTP_PORT"] = "1"
os.environ.pop("AI_API_KEY", None)
os.environ.pop("AI_BASE_URL", None)
os.environ.pop("AI_MODEL", None)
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
from faktupro import db as db_module  # noqa: E402
from faktupro import assistant as assistant_module  # noqa: E402
from faktupro import assistant_llm  # noqa: E402
from faktupro.currency import format_money  # noqa: E402
from faktupro.db import get_db  # noqa: E402
from faktupro.main import _last_six_months  # noqa: E402
from faktupro.tenancy import create_company_for_user  # noqa: E402


def body(resp) -> str:
    return html.unescape(resp.get_data(as_text=True))


PASSWORD_HASH = generate_password_hash("AdminPass123", method="pbkdf2:sha256:1000")


class AssistantTests(unittest.TestCase):
    PASSWORD = "AdminPass123"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_assistant.sqlite")
        self.backup_dir = os.path.join(self._tmp.name, "backups")
        with mock.patch.dict(
            os.environ,
            {
                "DATABASE_URL": "",
                "FAKTUPRO_TEST_DATABASE_URL": "",
                "SMTP_HOST": "127.0.0.1",
                "SMTP_PORT": "1",
                "AI_API_KEY": "",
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
        self.ym = self.today.strftime("%Y-%m")
        self._original_connect = db_module.connect

        def _fast_connect(path):
            conn = self._original_connect(path)
            conn.execute("PRAGMA synchronous = OFF")
            return conn

        db_module.connect = _fast_connect
        self._conn = sqlite3.connect(self.db_path, timeout=20)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA synchronous = OFF")
        self._clients = {}
        self._seed()

    def tearDown(self):
        db_module.connect = self._original_connect
        try:
            self._conn.close()
        except Exception:
            pass
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _offset_month(self, delta: int) -> str:
        total = self.today.year * 12 + (self.today.month - 1) + delta
        return f"{total // 12:04d}-{total % 12 + 1:02d}"

    def _d(self, days: int) -> str:
        return (self.today + timedelta(days=days)).isoformat()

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

    def _seed(self):
        with self.app.app_context():
            db = get_db()
            self.admin_id, self.company_a = self._add_user(
                db, "Admin A", "admin-a@faktupro.test", "admin", "Entreprise Alpha"
            )
            self.manager_id, _ = self._add_user(db, "Manager A", "manager-a@faktupro.test", "manager")
            self.agent_id, _ = self._add_user(db, "Agent A", "agent-a@faktupro.test", "agent")
            self.cashier_id, _ = self._add_user(db, "Cashier A", "cashier-a@faktupro.test", "cashier")
            for user_id, role in (
                (self.manager_id, "manager"),
                (self.agent_id, "agent"),
                (self.cashier_id, "cashier"),
            ):
                db.execute(
                    "INSERT INTO memberships (company_id, user_id, role, is_active) VALUES (?, ?, ?, 1)",
                    (self.company_a, user_id, role),
                )
                db.execute(
                    "UPDATE users SET last_company_id = ? WHERE id = ?", (self.company_a, user_id)
                )
            self.admin_b_id, self.company_b = self._add_user(
                db, "Admin B", "admin-b@faktupro.test", "admin", "Entreprise Beta"
            )
            db.commit()

        # Clients A
        self.c1 = self._insert_client(self.company_a, "Client Alpha Débiteur")
        self.c2 = self._insert_client(self.company_a, "Client Beta Deux")
        self.c_over = self._insert_client(self.company_a, "Client Crédit Dépassé", credit_limit=10000)
        self.c_near = self._insert_client(self.company_a, "Client Crédit Proche", credit_limit=10000)
        self.c_ok = self._insert_client(self.company_a, "Client Crédit OK", credit_limit=10000)
        self.c_zero = self._insert_client(self.company_a, "Client Sans Plafond", credit_limit=0)
        self.c_b = self._insert_client(self.company_b, "Client Beta Secret", credit_limit=50000)

        prev1 = self._offset_month(-1)
        prev2 = self._offset_month(-2)
        self.prev1 = prev1
        self.prev2 = prev2

        # Factures clients A (montants en FCFA, devise de base XOF)
        inv_c1 = self._insert_invoice(
            self.company_a, "FAC-C1-1", self.c1, total=100000, amount_paid=30000, due_date=self._d(5)
        )
        inv_c2 = self._insert_invoice(
            self.company_a, "FAC-C2-1", self.c2, status="partial", total=50000, amount_paid=10000,
            due_date=self._d(-10),
        )
        self.inv_over = self._insert_invoice(
            self.company_a, "FAC-CREDIT-OVER", self.c_over, total=20000, due_date=self._d(-2)
        )
        self.inv_near = self._insert_invoice(
            self.company_a, "FAC-CREDIT-NEAR", self.c_near, total=8500, due_date=self._d(3)
        )
        self.inv_ok = self._insert_invoice(
            self.company_a, "FAC-CREDIT-OK", self.c_ok, total=5000, due_date=self._d(10)
        )
        self.inv_zero = self._insert_invoice(
            self.company_a, "FAC-CREDIT-ZERO", self.c_zero, total=100000, due_date=self._d(20)
        )
        inv_paid_cur = self._insert_invoice(
            self.company_a, "FAC-PAID-CUR", self.c1, status="paid", total=30000, amount_paid=30000,
            due_date=self._d(-5),
        )
        self._insert_invoice(
            self.company_a, "FAC-DRAFT", self.c1, status="draft", total=99999, due_date=self._d(0)
        )
        self._insert_invoice(
            self.company_a, "FAC-CANCEL", self.c1, status="cancelled", total=77777,
            due_date=self._d(-20),
        )
        self.inv_today = self._insert_invoice(
            self.company_a, "FAC-TODAY", self.c1, total=15000, due_date=self._d(0)
        )
        self.inv_j7 = self._insert_invoice(
            self.company_a, "FAC-J7", self.c1, total=7000, due_date=self._d(7)
        )
        self.inv_j8 = self._insert_invoice(
            self.company_a, "FAC-J8", self.c1, total=8000, due_date=self._d(8)
        )
        self.inv_j30 = self._insert_invoice(
            self.company_a, "FAC-J30", self.c1, total=30000, due_date=self._d(30)
        )
        self.inv_j31 = self._insert_invoice(
            self.company_a, "FAC-J31", self.c1, total=31000, due_date=self._d(31)
        )
        inv_prev1 = self._insert_invoice(
            self.company_a, "FAC-PREV1", self.c1, status="paid", total=50000, amount_paid=50000,
            issue_date=f"{prev1}-10", due_date=f"{prev1}-20",
        )
        inv_prev2 = self._insert_invoice(
            self.company_a, "FAC-PREV2", self.c1, status="paid", total=40000, amount_paid=40000,
            issue_date=f"{prev2}-10", due_date=f"{prev2}-20",
        )
        self.overdue_ids = {}
        for i in range(1, 13):
            number = f"FAC-OVD-{i:02d}"
            self.overdue_ids[i] = self._insert_invoice(
                self.company_a, number, self.c1, total=1000, due_date=self._d(-i)
            )

        # Paiements A (mois en cours : 70 000 ; cumul : 160 000)
        self._insert_payment(self.company_a, inv_c1, 30000, paid_at=self.today_iso)
        self._insert_payment(self.company_a, inv_c2, 10000, paid_at=self.today_iso)
        self._insert_payment(self.company_a, inv_paid_cur, 30000, paid_at=self.today_iso)
        self._insert_payment(self.company_a, inv_prev1, 50000, paid_at=f"{prev1}-15")
        self._insert_payment(self.company_a, inv_prev2, 40000, paid_at=f"{prev2}-15")

        # Produits A
        self.p_low = self._insert_product(self.company_a, "A1", "Produit Alerte Un", stock=2, stock_alert=5)
        self.p_zero = self._insert_product(self.company_a, "A2", "Produit Rupture Deux", stock=0, stock_alert=3)
        self.p_ok = self._insert_product(self.company_a, "A3", "Produit Stock OK", stock=10, stock_alert=5)
        self.p_service = self._insert_product(
            self.company_a, "A4", "Service Alerte", stock=0, stock_alert=5, is_service=1
        )
        self.p_inactive = self._insert_product(
            self.company_a, "A5", "Produit Inactif", stock=0, stock_alert=5, is_active=0
        )

        # Dépenses A (mois en cours : 20 000) + dépense mois précédent
        self._insert_expense(self.company_a, "loyer", "Loyer Alpha", 12000, self.today_iso)
        self._insert_expense(self.company_a, "fournitures", "Fournitures Alpha", 3000, self.today_iso)
        self._insert_expense(self.company_a, "transport", "Transport Alpha", 5000, self.today_iso)
        self._insert_expense(self.company_a, "autre", "Ancienne dépense", 99999, f"{prev1}-10")

        # Entreprise B : données secrètes isolées
        self._insert_invoice(
            self.company_b, "FAC-BETA-SECRET", self.c_b, total=777777, due_date=self._d(-5)
        )
        self._insert_expense(self.company_b, "loyer", "Dépense Beta Secrète", 88888, self.today_iso)
        self._insert_product(self.company_b, "B1", "Produit Beta Secret", stock=0, stock_alert=9)

        self._conn.commit()
        # Valeurs attendues (toutes les factures A ci-dessus sont en XOF, taux 1)
        self.expected = self._compute_expected()

    def _insert_client(self, company_id, name, credit_limit=0):
        cur = self._conn.execute(
            "INSERT INTO clients (company_id, name, credit_limit) VALUES (?, ?, ?)",
            (company_id, name, credit_limit),
        )
        return cur.lastrowid

    def _insert_invoice(
        self,
        company_id,
        number,
        client_id,
        *,
        status="sent",
        total=1000,
        amount_paid=0,
        issue_date=None,
        due_date=None,
    ):
        cur = self._conn.execute(
            "INSERT INTO invoices (company_id, number, client_id, status, issue_date, due_date, "
            "subtotal, tax_rate, tax_amount, total, amount_paid, currency_code, exchange_rate, "
            "created_by) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, 'XOF', 1, ?)",
            (
                company_id,
                number,
                client_id,
                status,
                issue_date or self.today_iso,
                due_date or self.today_iso,
                total,
                total,
                amount_paid,
                self.admin_id,
            ),
        )
        return cur.lastrowid

    def _insert_payment(self, company_id, invoice_id, amount, *, paid_at):
        self._conn.execute(
            "INSERT INTO payments (company_id, invoice_id, amount, currency_code, method, "
            "reference, paid_at, created_by) VALUES (?, ?, ?, 'XOF', 'Espèces', '', ?, ?)",
            (company_id, invoice_id, amount, paid_at, self.admin_id),
        )

    def _insert_product(
        self, company_id, sku, name, *, stock, stock_alert, is_service=0, is_active=1
    ):
        cur = self._conn.execute(
            "INSERT INTO products (company_id, sku, name, unit, stock, stock_alert, "
            "is_service, is_active) VALUES (?, ?, ?, 'pièce', ?, ?, ?, ?)",
            (company_id, sku, name, stock, stock_alert, is_service, is_active),
        )
        return cur.lastrowid

    def _insert_expense(self, company_id, category, label, amount, expense_date):
        cur = self._conn.execute(
            "INSERT INTO expenses (company_id, expense_date, category, label, amount, "
            "payment_method, created_by) VALUES (?, ?, ?, ?, ?, 'Espèces', ?)",
            (company_id, expense_date, category, label, amount, self.admin_id),
        )
        return cur.lastrowid

    def _compute_expected(self):
        rows = self._conn.execute(
            "SELECT id, number, client_id, status, issue_date, due_date, total, amount_paid "
            "FROM invoices WHERE company_id = ?",
            (self.company_a,),
        ).fetchall()
        today = self.today
        open_rows = [
            r for r in rows if r["status"] in ("sent", "partial") and r["total"] > r["amount_paid"]
        ]
        outstanding = sum(r["total"] - r["amount_paid"] for r in open_rows)
        overdue = [r for r in open_rows if r["due_date"] < self.today_iso]
        windows = {"overdue": 0, "today": 0, "next7": 0, "next30": 0}
        for r in open_rows:
            due = date.fromisoformat(r["due_date"])
            rem = r["total"] - r["amount_paid"]
            if due < today:
                windows["overdue"] += rem
            elif due == today:
                windows["today"] += rem
            elif 1 <= (due - today).days <= 7:
                windows["next7"] += rem
            elif 8 <= (due - today).days <= 30:
                windows["next30"] += rem
        ca_month = sum(
            r["total"] for r in rows
            if r["status"] in ("sent", "partial", "paid") and r["issue_date"][:7] == self.ym
        )
        collected_month = self._conn.execute(
            "SELECT COALESCE(SUM(p.amount), 0) FROM payments p "
            "JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id "
            "WHERE p.company_id = ? AND i.status != 'cancelled' AND substr(p.paid_at, 1, 7) = ?",
            (self.company_a, self.ym),
        ).fetchone()[0]
        ca_total = sum(r["total"] for r in rows if r["status"] in ("sent", "partial", "paid"))
        collected_total = self._conn.execute(
            "SELECT COALESCE(SUM(p.amount), 0) FROM payments p "
            "JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id "
            "WHERE p.company_id = ? AND i.status != 'cancelled'",
            (self.company_a,),
        ).fetchone()[0]
        month_start = self.today.replace(day=1).isoformat()
        expenses_total = self._conn.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM expenses "
            "WHERE company_id = ? AND expense_date >= ? AND expense_date <= ?",
            (self.company_a, month_start, self.today_iso),
        ).fetchone()[0]
        months = {}
        for y, m in _last_six_months()[-3:]:
            key = f"{y:04d}-{m:02d}"
            months[key] = sum(
                r["total"] for r in rows
                if r["status"] in ("sent", "partial", "paid") and r["issue_date"][:7] == key
            )
        return {
            "outstanding": outstanding,
            "overdue_count": len(overdue),
            "overdue_amount": sum(r["total"] - r["amount_paid"] for r in overdue),
            "windows": windows,
            "ca_month": ca_month,
            "collected_month": collected_month,
            "rate_month": min(int(round(collected_month * 100 / ca_month)), 100) if ca_month else 0,
            "ca_total": ca_total,
            "collected_total": collected_total,
            "rate_total": min(int(round(collected_total * 100 / ca_total)), 100) if ca_total else 0,
            "expenses_total": expenses_total,
            "months": months,
        }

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
            "manager": "manager-a@faktupro.test",
            "agent": "agent-a@faktupro.test",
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

    def ask_get(self, question, role="admin"):
        return self.client_for(role).get(f"/assistant?q={question}")

    def ask_post(self, question, role="admin", client=None):
        client = client or self.client_for(role)
        data = {"question": question, "csrf_token": self.token(client)}
        return client.post("/assistant", data=data, follow_redirects=False)

    def _db_snapshot(self) -> str:
        return "\n".join(self._conn.iterdump())

    # ------------------------------------------------------------------
    # 1. Réponses déterministes admin et cohérence tableau de bord
    # ------------------------------------------------------------------
    def test_deterministic_admin_figures_and_dashboard_consistency(self):
        exp = self.expected
        dash = body(self.client_for("admin").get("/dashboard"))
        self.assertIn(format_money(exp["outstanding"], "XOF"), dash)
        self.assertIn(format_money(exp["overdue_amount"], "XOF"), dash)
        self.assertIn(f"{exp['overdue_count']} facture(s) en retard", dash)
        self.assertIn(format_money(exp["ca_month"], "XOF"), dash)
        self.assertIn(format_money(exp["collected_total"], "XOF"), dash)
        self.assertIn(f"{exp['rate_total']}%", dash)
        self.assertIn(format_money(exp["expenses_total"], "XOF"), dash)

        # Créances : même total que le tableau de bord + top 5 débiteurs + liens.
        receivables_page = body(self.ask_get("Quelles sont mes créances clients ?"))
        self.assertIn(format_money(exp["outstanding"], "XOF"), receivables_page)
        self.assertIn("Client Alpha Débiteur", receivables_page)
        self.assertIn("Client Beta Deux", receivables_page)
        self.assertIn("Client Crédit Proche", receivables_page)
        self.assertNotIn("Client Crédit OK", receivables_page)
        self.assertIn(f"/clients/{self.c1}", receivables_page)
        post_receivables = body(self.ask_post("Quelles sont mes créances clients ?"))
        self.assertIn(format_money(exp["outstanding"], "XOF"), post_receivables)

        # Retards : même règle que le tableau de bord, 10 factures max avec jours et liens.
        overdue_page = body(self.ask_get("Quelles factures sont en retard ?"))
        self.assertIn(format_money(exp["overdue_amount"], "XOF"), overdue_page)
        self.assertIn(f"{exp['overdue_count']} facture(s)", overdue_page)
        self.assertIn("FAC-OVD-12", overdue_page)
        self.assertIn("FAC-OVD-04", overdue_page)
        self.assertNotIn("FAC-OVD-01", overdue_page)
        self.assertIn("12 jour(s) de retard", overdue_page)
        self.assertIn(f"/factures/{self.overdue_ids[12]}", overdue_page)
        self.assertIn("Jours de retard", overdue_page)

        # Attendus : fenêtres disjointes + 5 prochains règlements.
        expected_page = body(
            self.ask_get("Quels règlements sont attendus dans les 30 prochains jours ?")
        )
        windows = exp["windows"]
        for key in ("overdue", "today", "next7", "next30"):
            self.assertIn(format_money(windows[key], "XOF"), expected_page, key)
        for label in ("Échu (avant aujourd'hui)", "Échéance aujourd'hui", "J+1 à J+7", "J+8 à J+30"):
            self.assertIn(label, expected_page)
        self.assertEqual(
            sum(windows.values()) + 31000, exp["outstanding"], "fenêtres disjointes + >30j"
        )
        upcoming_block = expected_page.split("5 prochains règlements", 1)[1]
        for number in ("FAC-TODAY", "FAC-CREDIT-NEAR", "FAC-C1-1", "FAC-J7", "FAC-J8"):
            self.assertIn(number, upcoming_block, number)
        self.assertNotIn("FAC-J30", upcoming_block)
        self.assertNotIn("FAC-J31", upcoming_block)

        # Stock : critère dashboard, hors services/inactifs, avec liens.
        stock_page = body(self.ask_post("Quels produits sont en alerte de stock ?"))
        self.assertIn("Produit Alerte Un", stock_page)
        self.assertIn("Produit Rupture Deux", stock_page)
        self.assertNotIn("Produit Stock OK", stock_page)
        self.assertNotIn("Service Alerte", stock_page)
        self.assertNotIn("Produit Inactif", stock_page)
        self.assertIn(f"/produits/{self.p_low}/modifier", stock_page)
        self.assertIn(f"/produits/{self.p_zero}/modifier", stock_page)

        # Ventes : mois en cours, encaissé, taux, 3 derniers mois, top clients.
        sales_page = body(self.ask_get("Quel est mon chiffre d'affaires du mois ?"))
        self.assertIn(format_money(exp["ca_month"], "XOF"), sales_page)
        self.assertIn(format_money(exp["collected_month"], "XOF"), sales_page)
        self.assertIn(f"{exp['rate_month']}%", sales_page)
        self.assertIn(format_money(exp["ca_total"], "XOF"), sales_page)
        self.assertIn(format_money(exp["collected_total"], "XOF"), sales_page)
        self.assertIn(f"{exp['rate_total']}%", sales_page)
        for key, total in exp["months"].items():
            self.assertIn(key, sales_page)
            self.assertIn(format_money(total, "XOF"), sales_page)
        self.assertIn("Client Alpha Débiteur", sales_page)
        self.assertIn(f"/clients/{self.c1}", sales_page)
        self.assertIn("Trois derniers mois", sales_page)
        self.assertNotIn("Client Crédit OK", sales_page)
        # Mention obligatoire sous la réponse.
        for page in (receivables_page, overdue_page, expected_page, stock_page, sales_page):
            self.assertIn(
                "Les chiffres affichés proviennent directement de votre base de données Reglano.",
                page,
            )

    # ------------------------------------------------------------------
    # 2. Dépenses et crédit : admin vs refus manager
    # ------------------------------------------------------------------
    def test_expenses_and_credit_admin_vs_manager_refusal(self):
        exp = self.expected
        expenses_page = body(self.ask_get("Quel est le total de mes dépenses ce mois-ci ?"))
        self.assertIn(format_money(exp["expenses_total"], "XOF"), expenses_page)
        self.assertIn("Loyer et local", expenses_page)
        self.assertIn("Fournitures et consommables", expenses_page)
        self.assertIn("Transport et déplacements", expenses_page)
        self.assertIn("/depenses", expenses_page)
        self.assertNotIn(format_money(99999, "XOF"), expenses_page)
        self.assertNotIn("Ancienne dépense", expenses_page)
        self.assertNotIn(format_money(88888, "XOF"), expenses_page)
        self.assertNotIn("Beta Secrète", expenses_page)

        refusal = assistant_module.ADMIN_ONLY_REFUSAL
        for question in (
            "Quel est le total de mes dépenses ce mois-ci ?",
            "Quels clients approchent ou dépassent leur plafond de crédit ?",
        ):
            manager_page = body(self.ask_get(question, role="manager"))
            self.assertIn(refusal, manager_page)
            self.assertIn("réservées aux administrateurs", manager_page)
            self.assertNotIn("Loyer et local", manager_page)
            self.assertNotIn("Client Crédit Dépassé", manager_page)
            self.assertNotIn("Client Crédit Proche", manager_page)
            self.assertNotIn(format_money(exp["expenses_total"], "XOF"), manager_page)
            self.assertNotIn(format_money(20000, "XOF"), manager_page)
            self.assertNotIn(format_money(8500, "XOF"), manager_page)
            self.assertNotIn("Dépassements de plafond", manager_page)

        credit_page = body(
            self.ask_get("Quels clients approchent ou dépassent leur plafond de crédit ?")
        )
        self.assertIn("Client Crédit Dépassé", credit_page)
        self.assertIn("Client Crédit Proche", credit_page)
        self.assertNotIn("Client Crédit OK", credit_page)
        self.assertNotIn("Client Sans Plafond", credit_page)
        self.assertIn(format_money(20000, "XOF"), credit_page)
        self.assertIn(format_money(8500, "XOF"), credit_page)
        self.assertIn(format_money(1500, "XOF"), credit_page)
        self.assertIn("200%", credit_page)
        self.assertIn("85%", credit_page)
        self.assertIn(f"/clients/{self.c_over}", credit_page)
        self.assertIn(f"/clients/{self.c_near}", credit_page)
        over_block = credit_page.split("Dépassements de plafond", 1)[1].split(
            "Clients à 80 % ou plus du plafond", 1
        )[0]
        near_block = credit_page.split("Clients à 80 % ou plus du plafond", 1)[1]
        self.assertIn("Client Crédit Dépassé", over_block)
        self.assertNotIn("Client Crédit Proche", over_block)
        self.assertIn("Client Crédit Proche", near_block)
        self.assertNotIn("Client Crédit Dépassé", near_block)

    # ------------------------------------------------------------------
    # 3. Permissions, menu, anonyme, CSRF et lecture seule
    # ------------------------------------------------------------------
    def test_permissions_menu_anonymous_csrf_and_read_only(self):
        self.assertEqual(self.client_for("admin").get("/assistant").status_code, 200)
        self.assertEqual(self.client_for("manager").get("/assistant").status_code, 200)
        for role in ("agent", "cashier"):
            self.assertEqual(self.client_for(role).get("/assistant").status_code, 403, role)
            self.assertEqual(self.ask_get("Quelles sont mes créances clients ?", role=role).status_code, 403)

        anon = self.app.test_client()
        resp = anon.get("/assistant")
        self.assertIn(resp.status_code, (302, 303))
        self.assertIn("/login", resp.headers["Location"])
        with anon.session_transaction() as sess:
            sess["_csrf"] = "jeton-anon"
        resp = anon.post(
            "/assistant", data={"question": "Quelles sont mes créances clients ?", "csrf_token": "jeton-anon"}
        )
        self.assertIn(resp.status_code, (302, 303))
        self.assertIn("/login", resp.headers["Location"])

        # CSRF obligatoire pour un POST connecté.
        admin = self.client_for("admin")
        resp = admin.post("/assistant", data={"question": "Quelles sont mes créances clients ?"})
        self.assertEqual(resp.status_code, 400)

        # Lien de menu uniquement pour admin et manager.
        for role in ("admin", "manager"):
            dash = body(self.client_for(role).get("/dashboard"))
            self.assertIn('href="/assistant"', dash, role)
            self.assertIn("Assistant", dash, role)
        for role in ("agent", "cashier"):
            dash = body(self.client_for(role).get("/dashboard"))
            self.assertNotIn("/assistant", dash, role)
            self.assertNotIn(">Assistant<", dash, role)

        # Aucune écriture en base (tous les clients connectés avant l'instantané).
        for role in ("admin", "manager", "agent", "cashier", "admin_b"):
            self.client_for(role)
        before = self._db_snapshot()
        admin = self.client_for("admin")
        for question in (
            "Quelles sont mes créances clients ?",
            "Quelles factures sont en retard ?",
            "Quels règlements sont attendus dans les 30 prochains jours ?",
            "Quels produits sont en alerte de stock ?",
            "Quel est mon chiffre d'affaires du mois ?",
            "Quel est le total de mes dépenses ce mois-ci ?",
            "Quels clients approchent ou dépassent leur plafond de crédit ?",
        ):
            self.assertEqual(self.ask_post(question, client=admin).status_code, 200)
        self.ask_get("Quel est le total de mes dépenses ce mois-ci ?", role="manager")
        self.ask_get("Quels clients approchent ou dépassent leur plafond de crédit ?", role="manager")
        admin.get("/assistant")
        self.assertEqual(self._db_snapshot(), before)

    # ------------------------------------------------------------------
    # 4. Isolation entre entreprises
    # ------------------------------------------------------------------
    def test_company_isolation(self):
        secret_b = (
            "Client Beta Secret",
            "FAC-BETA-SECRET",
            "Dépense Beta Secrète",
            "Produit Beta Secret",
            format_money(777777, "XOF"),
            format_money(88888, "XOF"),
        )
        questions = (
            "Quelles sont mes créances clients ?",
            "Quelles factures sont en retard ?",
            "Quels règlements sont attendus dans les 30 prochains jours ?",
            "Quels produits sont en alerte de stock ?",
            "Quel est mon chiffre d'affaires du mois ?",
            "Quel est le total de mes dépenses ce mois-ci ?",
            "Quels clients approchent ou dépassent leur plafond de crédit ?",
        )
        for question in questions:
            page = body(self.ask_get(question, role="admin"))
            for needle in secret_b:
                self.assertNotIn(needle, page, (question, needle))
            self.assertNotIn("777777", page)
            self.assertNotIn("88888", page)

        # L'entreprise B ne voit que ses propres données.
        page_b = body(self.ask_get("Quelles sont mes créances clients ?", role="admin_b"))
        self.assertIn("Client Beta Secret", page_b)
        self.assertIn(format_money(777777, "XOF"), page_b)
        self.assertNotIn("Client Alpha Débiteur", page_b)
        self.assertNotIn("FAC-C1-1", page_b)
        self.assertNotIn(format_money(self.expected["outstanding"], "XOF"), page_b)
        overdue_b = body(self.ask_get("Quelles factures sont en retard ?", role="admin_b"))
        self.assertIn("FAC-BETA-SECRET", overdue_b)
        self.assertIn("Client Beta Secret", overdue_b)
        self.assertNotIn("FAC-C1-1", overdue_b)
        self.assertNotIn("Client Alpha Débiteur", overdue_b)
        stock_b = body(self.ask_get("Quels produits sont en alerte de stock ?", role="admin_b"))
        self.assertIn("Produit Beta Secret", stock_b)
        self.assertNotIn("Produit Alerte Un", stock_b)
        expenses_b = body(self.ask_get("Quel est le total de mes dépenses ce mois-ci ?", role="admin_b"))
        self.assertIn(format_money(88888, "XOF"), expenses_b)
        self.assertNotIn(format_money(self.expected["expenses_total"], "XOF"), expenses_b)
        credit_b = body(
            self.ask_get("Quels clients approchent ou dépassent leur plafond de crédit ?", role="admin_b")
        )
        self.assertIn("Client Beta Secret", credit_b)
        self.assertIn(format_money(777777, "XOF"), credit_b)
        self.assertNotIn("Client Crédit Dépassé", credit_b)

    # ------------------------------------------------------------------
    # 5. Synthèse IA facultative (sans clé, avec mock, erreur réseau)
    # ------------------------------------------------------------------
    def test_llm_optional_disabled_success_error_and_no_b_data(self):
        class FakeResponse:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return json.dumps(self.payload).encode("utf-8")

        # 1) Sans clé : aucun appel réseau, faits locaux affichés.
        env_without_key = {k: v for k, v in os.environ.items() if not k.startswith("AI_")}
        with mock.patch.dict(os.environ, env_without_key, clear=True), mock.patch(
            "urllib.request.urlopen", side_effect=AssertionError("réseau interdit")
        ) as urlopen_mock:
            page = body(self.ask_get("Quelles sont mes créances clients ?"))
            self.assertEqual(urlopen_mock.call_count, 0)
            self.assertIn(format_money(self.expected["outstanding"], "XOF"), page)
            self.assertNotIn("Synthèse en langage naturel (IA)", page)
            self.assertIn(
                "Les chiffres affichés proviennent directement de votre base de données Reglano.",
                page,
            )
            self.assertIsNone(assistant_llm.summarize_with_llm("q", "resume", "{}"))

        # 2) Clé + réponse simulée : synthèse affichée au-dessus des faits, corps sans données B.
        env_with_key = {
            k: v for k, v in os.environ.items() if k not in ("AI_API_KEY", "AI_BASE_URL", "AI_MODEL")
        }
        env_with_key["AI_API_KEY"] = "cle-test-locale"
        fake = mock.Mock()
        fake.return_value = FakeResponse({"choices": [{"message": {"content": "Synthèse IA de test."}}]})
        with mock.patch.dict(os.environ, env_with_key, clear=True), mock.patch(
            "faktupro.assistant_llm.urllib.request.urlopen", fake
        ):
            page = body(self.ask_get("Quelles sont mes créances clients ?"))
            self.assertEqual(fake.call_count, 1)
            self.assertIn("Synthèse en langage naturel (IA)", page)
            self.assertIn("Synthèse IA de test.", page)
            self.assertIn(format_money(self.expected["outstanding"], "XOF"), page)
            self.assertIn(
                "Les chiffres affichés proviennent directement de votre base de données Reglano.",
                page,
            )
            self.assertLess(
                page.index("Synthèse en langage naturel (IA)"),
                page.index("Créances clients"),
            )
            args, kwargs = fake.call_args
            request = args[0]
            self.assertEqual(request.full_url, "https://api.openai.com/v1/chat/completions")
            self.assertEqual(kwargs.get("timeout"), 8)
            payload = json.loads(request.data.decode("utf-8"))
            self.assertEqual(payload["model"], "gpt-4o-mini")
            self.assertEqual(payload["temperature"], 0.1)
            self.assertEqual(payload["max_tokens"], 300)
            self.assertEqual(payload["messages"][0]["role"], "system")
            self.assertEqual(payload["messages"][0]["content"], assistant_llm.SYSTEM_PROMPT)
            user_content = payload["messages"][1]["content"]
            self.assertIn("Quelles sont mes créances clients ?", user_content)
            self.assertIn(format_money(self.expected["outstanding"], "XOF"), user_content)
            self.assertIn('"intent": "receivables"', user_content)
            self.assertIn("Client Alpha Débiteur", user_content)
            for secret in (
                "Client Beta Secret",
                "FAC-BETA-SECRET",
                "Dépense Beta Secrète",
                "Produit Beta Secret",
                "777777",
                "88888",
            ):
                self.assertNotIn(secret, user_content)

        # 3) Erreur réseau simulée : page 200 avec faits locaux, sans synthèse IA.
        with mock.patch.dict(os.environ, env_with_key, clear=True), mock.patch(
            "faktupro.assistant_llm.urllib.request.urlopen",
            side_effect=urllib.error.URLError("panne réseau"),
        ) as failing:
            page = body(self.ask_get("Quels produits sont en alerte de stock ?"))
            self.assertEqual(failing.call_count, 1)
            self.assertIn("Produit Alerte Un", page)
            self.assertNotIn("Synthèse en langage naturel (IA)", page)
            self.assertIn(
                "Les chiffres affichés proviennent directement de votre base de données Reglano.",
                page,
            )

        # 4) Contrôles directs du module LLM : réponses vides/trop longues, troncature, base URL.
        with mock.patch.dict(os.environ, env_with_key, clear=True), mock.patch(
            "faktupro.assistant_llm.urllib.request.urlopen"
        ) as direct:
            direct.return_value = FakeResponse({"choices": [{"message": {"content": "  "}}]})
            self.assertIsNone(assistant_llm.summarize_with_llm("q", "s", "{}"))
            direct.return_value = FakeResponse({"choices": [{"message": {"content": "x" * 2000}}]})
            self.assertIsNone(assistant_llm.summarize_with_llm("q", "s", "{}"))
            direct.return_value = FakeResponse({"choices": [{"message": {"content": "OK"}}]})
            self.assertEqual(assistant_llm.summarize_with_llm("q", "s", "{}"), "OK")
            body_text = direct.call_args[0][0].data.decode("utf-8")
            self.assertIn(assistant_llm.SYSTEM_PROMPT, body_text)
            self.assertIn('"temperature": 0.1', body_text)
            self.assertIn('"max_tokens": 300', body_text)

        env_custom = dict(env_with_key)
        env_custom["AI_BASE_URL"] = "https://ia.example.test/v1/chat/completions"
        env_custom["AI_MODEL"] = "modele-test"
        with mock.patch.dict(os.environ, env_custom, clear=True), mock.patch(
            "faktupro.assistant_llm.urllib.request.urlopen"
        ) as custom:
            custom.return_value = FakeResponse({"choices": [{"message": {"content": "OK"}}]})
            big_facts = "A" * 5000
            self.assertEqual(assistant_llm.summarize_with_llm("q", "s", big_facts), "OK")
            req = custom.call_args[0][0]
            self.assertEqual(req.full_url, "https://ia.example.test/v1/chat/completions")
            sent = json.loads(req.data.decode("utf-8"))
            self.assertEqual(sent["model"], "modele-test")
            user_msg = sent["messages"][1]["content"]
            self.assertIn("A" * 4000, user_msg)
            self.assertNotIn("A" * 4001, user_msg)

    # ------------------------------------------------------------------
    # 6. Validation, fallback et échappement XSS
    # ------------------------------------------------------------------
    def test_validation_fallback_xss_and_no_inline_script(self):
        admin = self.client_for("admin")
        page_empty = body(self.ask_post("", client=admin))
        self.assertIn(assistant_module.EMPTY_QUESTION_MESSAGE, page_empty)
        self.assertIn("Veuillez saisir une question.", page_empty)

        page_long = body(self.ask_post("x" * 301, client=admin))
        self.assertIn(assistant_module.TOO_LONG_MESSAGE, page_long)
        self.assertIn("Votre question ne doit pas dépasser 300 caractères.", page_long)
        self.assertNotIn("x" * 301, page_long)

        page_unknown = body(self.ask_get("Bonjour, peux-tu me raconter une blague ?"))
        self.assertIn(assistant_module.FALLBACK_MESSAGE, page_unknown)
        self.assertIn("je préfère ne rien inventer", page_unknown)
        self.assertEqual(len(assistant_module.EXAMPLES), 7)
        for example in assistant_module.EXAMPLES:
            self.assertIn(example, page_unknown)
        self.assertGreaterEqual(page_unknown.count('href="/assistant?q='), 7)

        payload = "<script>alert(1)</script>"
        raw_xss = self.ask_get(payload).get_data(as_text=True)
        self.assertNotIn(payload, raw_xss)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", raw_xss)
        script_tags = re.findall(r"<script\b[^>]*>", raw_xss, flags=re.IGNORECASE)
        self.assertTrue(script_tags)
        for tag in script_tags:
            self.assertIn("src=", tag.lower())
        self.assertNotIn("onclick=", raw_xss.lower())

    # ------------------------------------------------------------------
    # 7. Plafond anti-abus : 20 requêtes puis 21e message sans sleep
    # ------------------------------------------------------------------
    def test_rate_limit_20_requests_then_21st_flash(self):
        admin = self.client_for("admin")
        token = self.token(admin)
        question = "Quelles sont mes créances clients ?"
        for i in range(20):
            resp = admin.post(
                "/assistant",
                data={"question": question, "csrf_token": token},
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 200, i)
            page = body(resp)
            self.assertNotIn(assistant_module.RATE_LIMIT_MESSAGE, page)
            self.assertIn("Créances clients", page)
        # 21e requête, sans attendre : message de plafond, pas de réponse calculée.
        resp = admin.get(f"/assistant?q={question}")
        self.assertEqual(resp.status_code, 200)
        page = body(resp)
        self.assertIn(assistant_module.RATE_LIMIT_MESSAGE, page)
        self.assertIn(
            "Vous avez posé beaucoup de questions en une minute. "
            "Patientez quelques instants avant de recommencer.",
            page,
        )
        self.assertNotIn("Total des créances clients", page)


if __name__ == "__main__":
    unittest.main()
