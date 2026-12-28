"""Tests du lot « Trésorerie enregistrée et prévision des règlements » (admin, lecture seule)."""
from __future__ import annotations

import csv
import html
import io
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

from faktupro import create_app  # noqa: E402
from faktupro.currency import format_money  # noqa: E402
from faktupro.db import get_db  # noqa: E402
from faktupro.tenancy import create_company_for_user  # noqa: E402
from faktupro.treasury import _csv_safe  # noqa: E402

CSV_TYPES = (
    "Prévision — à recevoir clients",
    "Prévision — à payer fournisseurs",
    "Solde net attendu",
)
BUCKET_LABELS = (
    "En retard",
    "Sous 7 jours",
    "De 8 à 30 jours",
    "Au-delà de 30 jours",
    "Total",
)
WRITE_PROBE_TABLES = (
    "invoices",
    "payments",
    "expenses",
    "supplier_invoices",
    "supplier_payments",
    "credit_notes",
    "activity_log",
)


def body(resp) -> str:
    return html.unescape(resp.get_data(as_text=True))


class TreasuryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_treasury.sqlite")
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
        self.company_a, self.admin_id = self._add_company(
            "Entreprise Alpha", "admin-a@treasury.test"
        )
        self.agent_id = self._add_member(
            "Agent A", "agent-a@treasury.test", "agent", self.company_a
        )
        self.manager_id = self._add_member(
            "Manager A", "manager-a@treasury.test", "manager", self.company_a
        )
        self.cashier_id = self._add_member(
            "Cashier A", "cashier-a@treasury.test", "cashier", self.company_a
        )

    def tearDown(self):
        try:
            self._conn.close()
        except Exception:
            pass
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _date(self, days: int) -> str:
        return (self.today + timedelta(days=days)).isoformat()

    def _fr_date(self, days: int) -> str:
        return (self.today + timedelta(days=days)).strftime("%d/%m/%Y")

    def _add_company(self, name, email, base_currency="XOF"):
        self._conn.commit()
        with self.app.app_context():
            db = get_db()
            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, "
                "email_verified_at) VALUES (?, ?, 'hash', 'admin', 1, datetime('now'))",
                (f"Admin {name}", email),
            )
            user_id = cur.lastrowid
            company_id = create_company_for_user(
                db, user_id, name, base_currency, "Sénégal", "SARL"
            )
            db.commit()
        return company_id, user_id

    def _add_member(self, name, email, role, company_id):
        cur = self._conn.execute(
            "INSERT INTO users (name, email, password_hash, role, is_active, "
            "session_epoch, email_verified_at, last_company_id) "
            "VALUES (?, ?, 'hash', ?, 1, 0, datetime('now'), ?)",
            (name, email, role, company_id),
        )
        user_id = cur.lastrowid
        self._conn.execute(
            "INSERT INTO memberships (company_id, user_id, role, is_active) "
            "VALUES (?, ?, ?, 1)",
            (company_id, user_id, role),
        )
        return user_id

    def _session_client(self, user_id, company_id):
        sid = f"sid-{company_id}-{user_id}-{secrets.token_hex(4)}"
        self._conn.execute(
            "INSERT INTO user_sessions (session_id, user_id) VALUES (?, ?)",
            (sid, user_id),
        )
        self._conn.commit()
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["_csrf"] = f"csrf-{sid}"
            sess["user_id"] = int(user_id)
            sess["session_epoch"] = 0
            sess["session_id"] = sid
            sess["company_id"] = int(company_id)
        return client

    def _client_for_user(self, user_id, company_id):
        key = (user_id, company_id)
        client = self._clients.get(key)
        if client is None:
            client = self._session_client(user_id, company_id)
            self._clients[key] = client
        return client

    def _role_client(self, role):
        mapping = {
            "admin": (self.admin_id, self.company_a),
            "agent": (self.agent_id, self.company_a),
            "manager": (self.manager_id, self.company_a),
            "cashier": (self.cashier_id, self.company_a),
        }
        return self._client_for_user(*mapping[role])

    def _admin_client(self):
        return self._role_client("admin")

    def _insert_client(self, name, company_id=None):
        company_id = company_id or self.company_a
        cur = self._conn.execute(
            "INSERT INTO clients (company_id, name) VALUES (?, ?)",
            (company_id, name),
        )
        return cur.lastrowid

    def _insert_supplier(self, name, company_id=None):
        company_id = company_id or self.company_a
        cur = self._conn.execute(
            "INSERT INTO suppliers (company_id, name) VALUES (?, ?)",
            (company_id, name),
        )
        return cur.lastrowid

    def _insert_invoice(
        self,
        number,
        client_id,
        *,
        company_id=None,
        status="sent",
        total=10000,
        amount_paid=0,
        currency="XOF",
        rate=1,
        due_date=None,
        issue_date=None,
    ):
        company_id = company_id or self.company_a
        cur = self._conn.execute(
            "INSERT INTO invoices (company_id, number, client_id, status, issue_date, "
            "due_date, subtotal, tax_rate, tax_amount, total, amount_paid, "
            "currency_code, exchange_rate) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?)",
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
                currency,
                rate,
            ),
        )
        return cur.lastrowid

    def _insert_payment(
        self,
        invoice_id,
        amount,
        *,
        company_id=None,
        method="Espèces",
        paid_at=None,
        currency="XOF",
    ):
        company_id = company_id or self.company_a
        cur = self._conn.execute(
            "INSERT INTO payments (company_id, invoice_id, amount, currency_code, "
            "method, reference, paid_at) VALUES (?, ?, ?, ?, ?, '', ?)",
            (
                company_id,
                invoice_id,
                amount,
                currency,
                method,
                paid_at or self.today_iso,
            ),
        )
        return cur.lastrowid

    def _insert_credit_note(
        self,
        invoice_id,
        number,
        amount,
        *,
        company_id=None,
        currency="XOF",
        rate=1,
        status="valid",
    ):
        company_id = company_id or self.company_a
        cur = self._conn.execute(
            "INSERT INTO credit_notes (company_id, invoice_id, number, amount, "
            "currency_code, exchange_rate, reason, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'Correction', ?)",
            (company_id, invoice_id, number, amount, currency, rate, status),
        )
        return cur.lastrowid

    def _insert_expense(
        self,
        amount,
        *,
        company_id=None,
        expense_date=None,
        category="autre",
        label="Dépense test",
        method="Espèces",
    ):
        company_id = company_id or self.company_a
        cur = self._conn.execute(
            "INSERT INTO expenses (company_id, expense_date, category, label, amount, "
            "payment_method, reference) VALUES (?, ?, ?, ?, ?, ?, '')",
            (
                company_id,
                expense_date or self.today_iso,
                category,
                label,
                amount,
                method,
            ),
        )
        return cur.lastrowid

    def _insert_supplier_invoice(
        self,
        number,
        supplier_id,
        *,
        company_id=None,
        status="open",
        amount=10000,
        amount_paid=0,
        due_date=None,
        issue_date=None,
    ):
        company_id = company_id or self.company_a
        cur = self._conn.execute(
            "INSERT INTO supplier_invoices (company_id, supplier_id, "
            "supplier_invoice_number, issue_date, due_date, amount, amount_paid, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                company_id,
                supplier_id,
                number,
                issue_date or self.today_iso,
                due_date or self.today_iso,
                amount,
                amount_paid,
                status,
            ),
        )
        return cur.lastrowid

    def _insert_supplier_payment(
        self,
        supplier_invoice_id,
        supplier_id,
        amount,
        *,
        company_id=None,
        method="Virement",
        payment_date=None,
    ):
        company_id = company_id or self.company_a
        cur = self._conn.execute(
            "INSERT INTO supplier_payments (company_id, supplier_invoice_id, supplier_id, "
            "amount, payment_method, payment_date, reference) "
            "VALUES (?, ?, ?, ?, ?, ?, '')",
            (
                company_id,
                supplier_invoice_id,
                supplier_id,
                amount,
                method,
                payment_date or self.today_iso,
            ),
        )
        return cur.lastrowid

    def _csv_rows(self, client=None, path="/tresorerie/export.csv"):
        client = client or self._admin_client()
        resp = client.get(path)
        self.assertEqual(resp.status_code, 200)
        raw = resp.get_data()
        text = raw.decode("utf-8")
        self.assertTrue(text.startswith("\ufeff"), "BOM UTF-8 manquant")
        self.assertNotIn("\x00", text)
        rows = list(csv.reader(io.StringIO(text[1:]), delimiter=";"))
        self.assertEqual(rows[0], ["Type", "Tranche", "Montant", "Devise"])
        return resp, rows

    def _forecast_map(self, rows):
        self.assertEqual(len(rows), 16)
        mapping = {type_label: {} for type_label in CSV_TYPES}
        for row in rows[1:]:
            self.assertEqual(len(row), 4, row)
            type_label, bucket, amount, currency = row
            self.assertIn(type_label, mapping)
            self.assertNotIn(bucket, mapping[type_label])
            self.assertIn(currency, ("XOF", "EUR"))
            mapping[type_label][bucket] = int(amount)
        for type_label in CSV_TYPES:
            self.assertEqual(list(mapping[type_label]), list(BUCKET_LABELS))
        return mapping

    def _snapshot_tables(self):
        snapshot = {}
        for table in WRITE_PROBE_TABLES:
            rows = self._conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            snapshot[table] = [tuple(row) for row in rows]
        return snapshot

    # ------------------------------------------------------------------
    # 1. Section 1 : période, sources, solde négatif et ventilations
    # ------------------------------------------------------------------
    def test_section1_recorded_movements_period_sources_negative_net_and_breakdowns(self):
        start = self.today - timedelta(days=10)
        end = self.today
        start_iso = start.isoformat()
        end_iso = end.isoformat()
        outside_before = (start - timedelta(days=1)).isoformat()
        outside_after = (end + timedelta(days=1)).isoformat()
        mid_iso = (self.today - timedelta(days=5)).isoformat()

        client = self._insert_client("Client Trésorerie Alpha")
        supplier = self._insert_supplier("Fournisseur Trésorerie Alpha")

        inv1 = self._insert_invoice(
            "FAC-TRES-1",
            client,
            status="partial",
            total=200000,
            amount_paid=40000,
            due_date=self._date(15),
        )
        self._insert_payment(inv1, 31000, method="Wave", paid_at=start_iso)
        self._insert_payment(inv1, 9000, method="Espèces", paid_at=end_iso)

        inv_cancel = self._insert_invoice(
            "FAC-TRES-CANCEL",
            client,
            status="cancelled",
            total=50000,
            amount_paid=12345,
            due_date=self._date(20),
        )
        self._insert_payment(inv_cancel, 12345, method="Wave", paid_at=mid_iso)

        inv_out = self._insert_invoice(
            "FAC-TRES-AVANT",
            client,
            status="sent",
            total=300000,
            amount_paid=88888,
            due_date=self._date(10),
        )
        self._insert_payment(inv_out, 88888, method="Virement", paid_at=outside_before)

        inv_after = self._insert_invoice(
            "FAC-TRES-APRES",
            client,
            status="sent",
            total=300000,
            amount_paid=55555,
            due_date=self._date(25),
        )
        self._insert_payment(inv_after, 55555, method="Virement", paid_at=outside_after)

        self._insert_expense(
            26000,
            expense_date=start_iso,
            category="loyer",
            label="Loyer bureau",
            method="Virement",
        )
        self._insert_expense(
            7000,
            expense_date=end_iso,
            category="transport",
            label="Transport terrain",
            method="Espèces",
        )
        self._insert_expense(
            5000,
            expense_date=mid_iso,
            category="fournitures",
            label="Fournitures bureau",
            method="Wave",
        )
        self._insert_expense(
            77777,
            expense_date=outside_before,
            category="loyer",
            label="Loyer hors période",
            method="Virement",
        )

        sinv1 = self._insert_supplier_invoice(
            "SF-TRES-1",
            supplier,
            status="partial",
            amount=150000,
            amount_paid=27000,
            due_date=self._date(10),
        )
        self._insert_supplier_payment(
            sinv1, supplier, 17000, method="Virement", payment_date=start_iso
        )
        self._insert_supplier_payment(
            sinv1, supplier, 10000, method="Chèque", payment_date=end_iso
        )

        sinv_cancel = self._insert_supplier_invoice(
            "SF-TRES-CANCEL",
            supplier,
            status="cancelled",
            amount=50000,
            amount_paid=11111,
            due_date=self._date(12),
        )
        self._insert_supplier_payment(
            sinv_cancel, supplier, 11111, method="Chèque", payment_date=mid_iso
        )

        sinv_out = self._insert_supplier_invoice(
            "SF-TRES-AVANT",
            supplier,
            status="open",
            amount=200000,
            amount_paid=9999,
            due_date=self._date(8),
        )
        self._insert_supplier_payment(
            sinv_out, supplier, 9999, method="Virement", payment_date=outside_before
        )

        resp = self._admin_client().get(
            f"/tresorerie?start_date={start_iso}&end_date={end_iso}"
        )
        self.assertEqual(resp.status_code, 200)
        page = body(resp)

        for heading in (
            "Mouvements enregistrés sur une période",
            "Encaissements clients",
            "Dépenses simples payées",
            "Paiements fournisseurs",
            "Décaissements totaux",
            "Solde net enregistré sur la période",
        ):
            self.assertIn(heading, page)
        self.assertIn("mouvements réellement enregistrés", page)
        self.assertIn("Conseil", page)
        self.assertIn("peut être négatif", page)

        expected_totals = {
            40000: "encaissements",
            38000: "dépenses simples",
            27000: "paiements fournisseurs",
            65000: "décaissements totaux",
            -25000: "solde net négatif",
        }
        for amount, label in expected_totals.items():
            self.assertIn(format_money(amount, "XOF"), page, label)
        self.assertIn("-25 000 FCFA", page)
        self.assertIn("treasury-negative", page)

        for excluded in (77777, 88888, 55555, 12345, 11111, 9999):
            self.assertNotIn(
                format_money(excluded, "XOF"), page, f"montant exclu {excluded}"
            )
        self.assertNotIn(format_money(43345, "XOF"), page)
        self.assertNotIn(format_money(21111, "XOF"), page)

        # Ventilation par moyen de paiement : totaux cohérents.
        for method_name, method_amounts in {
            "Wave": (31000, 5000, 26000),
            "Espèces": (9000, 7000, 2000),
            "Virement": (26000, 17000, -43000),
            "Chèque": (0, 10000, -10000),
        }.items():
            self.assertIn(method_name, page)
            for amount in method_amounts:
                if amount:
                    self.assertIn(format_money(amount, "XOF"), page, (method_name, amount))
        self.assertIn(format_money(43000, "XOF"), page)
        self.assertIn(format_money(10000, "XOF"), page)

        # Ventilation par catégorie française : uniquement les lignes > 0.
        for category_label, amount in (
            ("Loyer et local", 26000),
            ("Transport et déplacements", 7000),
            ("Fournitures et consommables", 5000),
        ):
            self.assertIn(category_label, page)
            self.assertIn(format_money(amount, "XOF"), page)
        self.assertNotIn("Autres dépenses", page)
        self.assertNotIn("Télécom et internet", page)

    # ------------------------------------------------------------------
    # 2. Dates : défaut, raccourcis, invalides, inversées, plafond 366 j
    # ------------------------------------------------------------------
    def test_dates_default_shortcuts_invalid_inverted_and_max_range(self):
        month_start = self.today.replace(day=1)
        previous_end = month_start - timedelta(days=1)
        previous_start = previous_end.replace(day=1)
        last30_start = self.today - timedelta(days=29)

        self._insert_expense(
            4321,
            expense_date=month_start.isoformat(),
            category="autre",
            label="Dépense mois courant",
        )
        self._insert_expense(
            8765,
            expense_date=previous_end.isoformat(),
            category="autre",
            label="Dépense mois précédent",
        )

        client = self._admin_client()
        resp = client.get("/tresorerie")
        self.assertEqual(resp.status_code, 200)
        page = body(resp)
        self.assertIn(f'name="start_date" value="{month_start.isoformat()}"', page)
        self.assertIn(f'name="end_date" value="{self.today_iso}"', page)
        self.assertIn(format_money(4321, "XOF"), page)
        self.assertNotIn(format_money(8765, "XOF"), page)

        for label in (
            "Ce mois (jusqu'à aujourd'hui)",
            "Le mois dernier (mois civil complet)",
            "Les 30 derniers jours (aujourd'hui inclus)",
        ):
            self.assertIn(label, page)
        for query in (
            f"start_date={month_start.isoformat()}",
            f"end_date={self.today_iso}",
            f"start_date={previous_start.isoformat()}",
            f"end_date={previous_end.isoformat()}",
            f"start_date={last30_start.isoformat()}",
        ):
            self.assertIn(query, page)

        prev_page = body(
            client.get(
                f"/tresorerie?start_date={previous_start.isoformat()}"
                f"&end_date={previous_end.isoformat()}"
            )
        )
        self.assertIn(format_money(8765, "XOF"), prev_page)
        self.assertNotIn(format_money(4321, "XOF"), prev_page)

        # Dates invalides : repli propre sans erreur 500.
        invalid_both = client.get(
            "/tresorerie?start_date=2026-02-30&end_date=pas-une-date"
        )
        self.assertEqual(invalid_both.status_code, 200)
        invalid_page = body(invalid_both)
        self.assertIn(f'name="start_date" value="{month_start.isoformat()}"', invalid_page)
        self.assertIn(f'name="end_date" value="{self.today_iso}"', invalid_page)

        invalid_start = client.get(
            f"/tresorerie?start_date=invalide&end_date={self.today_iso}"
        )
        self.assertEqual(invalid_start.status_code, 200)
        invalid_start_page = body(invalid_start)
        self.assertIn(
            f'name="start_date" value="{month_start.isoformat()}"', invalid_start_page
        )
        self.assertIn(
            f'name="end_date" value="{self.today_iso}"', invalid_start_page
        )

        valid_start = (self.today - timedelta(days=3)).isoformat()
        invalid_end = client.get(
            f"/tresorerie?start_date={valid_start}&end_date=2026-13-40"
        )
        self.assertEqual(invalid_end.status_code, 200)
        invalid_end_page = body(invalid_end)
        self.assertIn(f'name="start_date" value="{valid_start}"', invalid_end_page)
        self.assertIn(
            f'name="end_date" value="{self.today_iso}"', invalid_end_page
        )

        # Plage inversée : normalisée (début <= fin).
        earlier = (self.today - timedelta(days=5)).isoformat()
        inverted = client.get(
            f"/tresorerie?start_date={self.today_iso}&end_date={earlier}"
        )
        self.assertEqual(inverted.status_code, 200)
        inverted_page = body(inverted)
        self.assertIn(f'name="start_date" value="{earlier}"', inverted_page)
        self.assertIn(f'name="end_date" value="{self.today_iso}"', inverted_page)

        # Plage trop large : plafonnée à 366 jours inclus (365 jours d'écart).
        far_start = (self.today - timedelta(days=500)).isoformat()
        capped_start = (self.today - timedelta(days=365)).isoformat()
        capped = client.get(
            f"/tresorerie?start_date={far_start}&end_date={self.today_iso}"
        )
        self.assertEqual(capped.status_code, 200)
        capped_page = body(capped)
        self.assertIn(f'name="start_date" value="{capped_start}"', capped_page)
        self.assertIn(f'name="end_date" value="{self.today_iso}"', capped_page)
        self.assertIn("366 jours", capped_page)

    # ------------------------------------------------------------------
    # 3. Section 2 : tranches disjointes, exclusions, avoirs, B et C
    # ------------------------------------------------------------------
    def test_forecast_buckets_disjoint_exclusions_credit_notes_and_negative_net(self):
        client = self._insert_client("Client Prévision Alpha")
        supplier = self._insert_supplier("Fournisseur Prévision Alpha")

        self._insert_invoice(
            "C-OVER1", client, status="sent", total=10000, due_date=self._date(-1)
        )
        inv_over2 = self._insert_invoice(
            "C-OVER2",
            client,
            status="partial",
            total=50000,
            amount_paid=10000,
            due_date=self._date(-2),
        )
        self._insert_credit_note(inv_over2, "AV-C-OVER-1", 5000, status="valid")
        self._insert_credit_note(inv_over2, "AV-C-OVER-2", 3000, status="cancelled")

        self._insert_invoice(
            "C-J0", client, status="sent", total=11000, due_date=self._date(0)
        )
        self._insert_invoice(
            "C-J7", client, status="sent", total=12000, due_date=self._date(7)
        )
        self._insert_invoice(
            "C-J8", client, status="sent", total=13000, due_date=self._date(8)
        )
        self._insert_invoice(
            "C-J30", client, status="sent", total=14000, due_date=self._date(30)
        )
        self._insert_invoice(
            "C-J31", client, status="sent", total=15000, due_date=self._date(31)
        )

        self._insert_invoice(
            "C-DRAFT", client, status="draft", total=99991, due_date=self._date(1)
        )
        self._insert_invoice(
            "C-PAID",
            client,
            status="paid",
            total=99992,
            amount_paid=0,
            due_date=self._date(2),
        )
        self._insert_invoice(
            "C-CANCEL", client, status="cancelled", total=99993, due_date=self._date(3)
        )
        self._insert_invoice(
            "C-SOLDE",
            client,
            status="partial",
            total=4000,
            amount_paid=4000,
            due_date=self._date(4),
        )
        inv_full_cn = self._insert_invoice(
            "C-FULL-CN", client, status="sent", total=3000, due_date=self._date(5)
        )
        self._insert_credit_note(inv_full_cn, "AV-C-FULL", 3000, status="valid")

        self._insert_supplier_invoice(
            "S-OVER",
            supplier,
            status="open",
            amount=20000,
            amount_paid=5000,
            due_date=self._date(-3),
        )
        self._insert_supplier_invoice(
            "S-J2",
            supplier,
            status="partial",
            amount=10000,
            amount_paid=4000,
            due_date=self._date(2),
        )
        self._insert_supplier_invoice(
            "S-J3", supplier, status="open", amount=40000, due_date=self._date(3)
        )
        self._insert_supplier_invoice(
            "S-J30", supplier, status="open", amount=7000, due_date=self._date(30)
        )
        self._insert_supplier_invoice(
            "S-J40", supplier, status="open", amount=90000, due_date=self._date(40)
        )
        self._insert_supplier_invoice(
            "S-DRAFT", supplier, status="draft", amount=99994, due_date=self._date(1)
        )
        self._insert_supplier_invoice(
            "S-PAID",
            supplier,
            status="paid",
            amount=99995,
            amount_paid=0,
            due_date=self._date(2),
        )
        self._insert_supplier_invoice(
            "S-CANCEL",
            supplier,
            status="cancelled",
            amount=99996,
            due_date=self._date(3),
        )
        self._insert_supplier_invoice(
            "S-SOLDE",
            supplier,
            status="open",
            amount=5000,
            amount_paid=5000,
            due_date=self._date(4),
        )

        expected = {
            "Prévision — à recevoir clients": {
                "En retard": 45000,
                "Sous 7 jours": 23000,
                "De 8 à 30 jours": 27000,
                "Au-delà de 30 jours": 15000,
                "Total": 110000,
            },
            "Prévision — à payer fournisseurs": {
                "En retard": 15000,
                "Sous 7 jours": 46000,
                "De 8 à 30 jours": 7000,
                "Au-delà de 30 jours": 90000,
                "Total": 158000,
            },
            "Solde net attendu": {
                "En retard": 30000,
                "Sous 7 jours": -23000,
                "De 8 à 30 jours": 20000,
                "Au-delà de 30 jours": -75000,
                "Total": -48000,
            },
        }
        for type_label, values in expected.items():
            self.assertEqual(
                sum(values[label] for label in BUCKET_LABELS[:-1]), values["Total"]
            )

        resp = self._admin_client().get("/tresorerie")
        self.assertEqual(resp.status_code, 200)
        page = body(resp)
        self.assertIn("Prévision des règlements à venir (à la date d'aujourd'hui)", page)
        for label in ("En retard", "Sous 7 jours", "De 8 à 30 jours", "Au-delà de 30 jours"):
            self.assertIn(label, page)
        self.assertIn("Prévision indicative", page)
        self.assertIn("ne déclenche aucun paiement automatique", page)
        self.assertIn("ne remplace pas le contrôle de vos échéances", page)

        for bucket_value in (-23000, -75000, -48000):
            self.assertIn(format_money(bucket_value, "XOF"), page)
        self.assertIn("treasury-negative", page)

        for excluded_number in (
            "C-DRAFT",
            "C-PAID",
            "C-CANCEL",
            "C-SOLDE",
            "C-FULL-CN",
            "S-DRAFT",
            "S-PAID",
            "S-CANCEL",
            "S-SOLDE",
        ):
            self.assertNotIn(excluded_number, page)

        _, rows = self._csv_rows()
        mapping = self._forecast_map(rows)
        self.assertEqual(mapping, expected)

        # La prévision est indépendante du filtre de période de la section 1.
        filtered = body(
            self._admin_client().get(
                "/tresorerie?start_date=2000-01-01&end_date=2000-01-02"
            )
        )
        for bucket_value in (-23000, -75000, -48000):
            self.assertIn(format_money(bucket_value, "XOF"), filtered)
        self.assertIn(format_money(110000, "XOF"), filtered)
        self.assertIn(format_money(158000, "XOF"), filtered)

    # ------------------------------------------------------------------
    # 4. Bonus : 10 prochains règlements J..J+30, mixtes, triés, liens
    # ------------------------------------------------------------------
    def test_upcoming_items_window_mixed_sorted_limit_and_links(self):
        client = self._insert_client("Client Upcoming")
        supplier = self._insert_supplier("Fournisseur Upcoming")
        items = {}
        spec = [
            ("UP-CLI-00", "client", 0, 10000),
            ("UP-SUP-01", "supplier", 1, 10100),
            ("UP-CLI-02", "client", 2, 10200),
            ("UP-SUP-03", "supplier", 3, 10300),
            ("UP-CLI-04", "client", 4, 10400),
            ("UP-SUP-05", "supplier", 5, 10500),
            ("UP-CLI-06", "client", 6, 10600),
            ("UP-SUP-07", "supplier", 7, 10700),
            ("UP-CLI-08", "client", 8, 10800),
            ("UP-CLI-30", "client", 30, 10900),
            ("UP-SUP-30", "supplier", 30, 11000),
            ("UP-CLI-31", "client", 31, 11100),
            ("UP-SUP-OVER", "supplier", -1, 11200),
        ]
        for number, kind, days, amount in spec:
            due = self._date(days)
            if kind == "client":
                item_id = self._insert_invoice(
                    number,
                    client,
                    status="sent",
                    total=amount,
                    due_date=due,
                )
            else:
                item_id = self._insert_supplier_invoice(
                    number,
                    supplier,
                    status="open",
                    amount=amount,
                    due_date=due,
                )
            items[number] = {"id": item_id, "kind": kind, "days": days, "amount": amount}

        page = body(self._admin_client().get("/tresorerie"))
        self.assertIn("Prochains règlements à venir (J à J+30)", page)
        upcoming = page.split("Prochains règlements à venir (J à J+30)", 1)[1]

        expected_numbers = [
            "UP-CLI-00",
            "UP-SUP-01",
            "UP-CLI-02",
            "UP-SUP-03",
            "UP-CLI-04",
            "UP-SUP-05",
            "UP-CLI-06",
            "UP-SUP-07",
            "UP-CLI-08",
            "UP-CLI-30",
        ]
        for number in expected_numbers:
            self.assertIn(number, upcoming)
            item = items[number]
            if item["kind"] == "client":
                self.assertIn(f'href="/factures/{item["id"]}"', upcoming)
            else:
                self.assertIn(
                    f'href="/factures-fournisseurs/{item["id"]}"', upcoming
                )
            self.assertIn(format_money(item["amount"], "XOF"), upcoming)

        positions = [upcoming.index(number) for number in expected_numbers]
        self.assertEqual(positions, sorted(positions))
        for excluded in ("UP-SUP-30", "UP-CLI-31", "UP-SUP-OVER"):
            self.assertNotIn(excluded, upcoming)
        self.assertIn("Client", upcoming)
        # Types et sens lisibles.
        self.assertIn("À recevoir", upcoming)
        self.assertIn("Fournisseur", upcoming)
        self.assertIn("À payer", upcoming)
        self.assertIn("Client Upcoming", upcoming)
        self.assertIn("Fournisseur Upcoming", upcoming)
        self.assertIn(self._fr_date(0), upcoming)
        self.assertIn(self._fr_date(30), upcoming)

    # ------------------------------------------------------------------
    # 5. Rôles, navigation, hygiène HTML/encodage, aucun POST
    # ------------------------------------------------------------------
    def test_roles_access_navigation_and_template_hygiene(self):
        admin = self._admin_client()
        self.assertEqual(admin.get("/tresorerie").status_code, 200)
        self.assertEqual(admin.get("/tresorerie/export.csv").status_code, 200)
        for role in ("agent", "manager", "cashier"):
            client = self._role_client(role)
            self.assertEqual(client.get("/tresorerie").status_code, 403, role)
            self.assertEqual(client.get("/tresorerie/export.csv").status_code, 403, role)

        anon = self.app.test_client()
        for path in ("/tresorerie", "/tresorerie/export.csv"):
            resp = anon.get(path)
            self.assertIn(resp.status_code, (302, 303), path)
            self.assertIn("/login", resp.headers.get("Location", ""), path)

        admin_dash = body(admin.get("/dashboard"))
        self.assertIn('href="/tresorerie"', admin_dash)
        self.assertIn("Trésorerie", admin_dash)
        admin_reports = body(admin.get("/rapports"))
        self.assertIn('href="/tresorerie"', admin_reports)
        self.assertIn("Trésorerie et prévisions", admin_reports)

        for role in ("agent", "manager"):
            client = self._role_client(role)
            dash = body(client.get("/dashboard"))
            self.assertNotIn("/tresorerie", dash, role)
            reports = client.get("/rapports")
            self.assertEqual(reports.status_code, 200, role)
            reports_html = body(reports)
            self.assertNotIn("/tresorerie", reports_html, role)
            self.assertNotIn("Trésorerie", reports_html, role)
        cashier = self._role_client("cashier")
        self.assertNotIn("/tresorerie", body(cashier.get("/dashboard")))
        self.assertEqual(cashier.get("/rapports").status_code, 403)

        resp = admin.get("/tresorerie")
        raw_html = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertNotRegex(raw_html, r"<script(?![^>]*\bsrc=)")
        self.assertNotRegex(raw_html, r"<[^>]*\son[a-z]+\s*=")
        self.assertNotRegex(raw_html, r"<[^>]*\sstyle\s*=")
        self.assertNotIn("javascript:", raw_html.lower())
        self.assertNotIn("window.print", raw_html)
        self.assertIn('data-print', raw_html)
        self.assertIn('href="/tresorerie/export.csv"', body(resp))
        self.assertIn("Imprimer", raw_html)
        main_html = raw_html.split('<main class="page">', 1)[1].split("</main>", 1)[0]
        self.assertNotIn('method="post"', main_html.lower())
        self.assertIn('method="get"', main_html.lower())

        template_path = ROOT / "faktupro/templates/treasury/index.html"
        template_text = template_path.read_text(encoding="utf-8")
        self.assertNotIn("<script", template_text.lower())
        self.assertNotRegex(template_text, r"<[^>]*\son[a-z]+\s*=")
        self.assertNotRegex(template_text, r"<[^>]*\sstyle\s*=")
        self.assertNotIn("javascript:", template_text.lower())
        self.assertNotIn('method="post"', template_text.lower())
        self.assertEqual(template_text.lower().count('method="get"'), 1)
        self.assertEqual(template_text.lower().count("<form"), 1)
        self.assertIn("url_for('treasury.export_csv')", template_text)
        self.assertIn("url_for('treasury.index')", template_text)
        self.assertIn("data-print", template_text)

        for path in (
            ROOT / "faktupro/treasury.py",
            ROOT / "faktupro/templates/treasury/index.html",
            ROOT / "tests/test_treasury.py",
            ROOT / "faktupro/__init__.py",
            ROOT / "faktupro/static/css/app.css",
            ROOT / "faktupro/templates/base.html",
            ROOT / "faktupro/templates/reports/index.html",
        ):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM {path}")
            self.assertNotIn(b"\x00", raw, f"NUL {path}")
            raw.decode("utf-8")

    # ------------------------------------------------------------------
    # 6. Export CSV : en-têtes, format, devise active et protection
    # ------------------------------------------------------------------
    def test_csv_export_structure_values_currency_and_formula_protection(self):
        client = self._insert_client("Client CSV")
        supplier = self._insert_supplier("Fournisseur CSV")
        self._insert_invoice(
            "CSV-CLI", client, status="sent", total=30000, due_date=self._date(2)
        )
        self._insert_supplier_invoice(
            "CSV-SUP",
            supplier,
            status="open",
            amount=50000,
            due_date=self._date(-1),
        )

        resp, rows = self._csv_rows()
        content_type = resp.headers.get("Content-Type", "").lower()
        self.assertIn("text/csv", content_type)
        self.assertIn("charset=utf-8", content_type)
        disposition = resp.headers.get("Content-Disposition", "")
        self.assertIn("attachment", disposition)
        self.assertIn(".csv", disposition)
        self.assertIn(self.today_iso, disposition)

        mapping = self._forecast_map(rows)
        self.assertEqual(
            mapping,
            {
                "Prévision — à recevoir clients": {
                    "En retard": 0,
                    "Sous 7 jours": 30000,
                    "De 8 à 30 jours": 0,
                    "Au-delà de 30 jours": 0,
                    "Total": 30000,
                },
                "Prévision — à payer fournisseurs": {
                    "En retard": 50000,
                    "Sous 7 jours": 0,
                    "De 8 à 30 jours": 0,
                    "Au-delà de 30 jours": 0,
                    "Total": 50000,
                },
                "Solde net attendu": {
                    "En retard": -50000,
                    "Sous 7 jours": 30000,
                    "De 8 à 30 jours": 0,
                    "Au-delà de 30 jours": 0,
                    "Total": -20000,
                },
            },
        )
        for row in rows[1:]:
            self.assertEqual(row[3], "XOF")
        raw_text = resp.get_data(as_text=True)
        self.assertNotIn("'-50000", raw_text)
        self.assertIn(";-50000;XOF", raw_text)

        # La colonne Devise reflète la devise de base active de l'entreprise.
        company_eur, admin_eur = self._add_company(
            "Entreprise Euro", "admin-eur@treasury.test", base_currency="EUR"
        )
        eur_client = self._client_for_user(admin_eur, company_eur)
        _, eur_rows = self._csv_rows(eur_client)
        eur_map = self._forecast_map(eur_rows)
        for type_label in CSV_TYPES:
            self.assertEqual(eur_map[type_label]["Total"], 0)
        for row in eur_rows[1:]:
            self.assertEqual(row[3], "EUR")

        self.assertEqual(_csv_safe("=1+1"), "'=1+1")
        self.assertEqual(_csv_safe("+commande"), "'+commande")
        self.assertEqual(_csv_safe("-commande"), "'-commande")
        self.assertEqual(_csv_safe("@formule"), "'@formule")
        self.assertEqual(_csv_safe("\ttexte"), "'\ttexte")
        self.assertEqual(_csv_safe("\rtexte"), "'\rtexte")
        self.assertEqual(_csv_safe("Texte normal"), "Texte normal")
        self.assertEqual(_csv_safe(None), "")

    # ------------------------------------------------------------------
    # 7. Isolation multi-entreprises avec montants/noms distinctifs
    # ------------------------------------------------------------------
    def test_multi_company_isolation_with_distinctive_amounts_and_names(self):
        client_a = self._insert_client("Client Alpha Trésorerie")
        supplier_a = self._insert_supplier("Fournisseur Alpha Trésorerie")
        inv_a = self._insert_invoice(
            "A-FAC-1", client_a, status="sent", total=123456, due_date=self._date(2)
        )
        self._insert_expense(
            23456, category="loyer", label="Loyer Alpha", method="Virement"
        )
        self._insert_supplier_invoice(
            "A-SF-1",
            supplier_a,
            status="open",
            amount=34567,
            due_date=self._date(3),
        )

        company_b, admin_b = self._add_company(
            "Entreprise Beta", "admin-b@treasury.test", base_currency="XOF"
        )
        client_b = self._insert_client("Client Beta Secret", company_id=company_b)
        supplier_b = self._insert_supplier(
            "Fournisseur Beta Secret", company_id=company_b
        )
        inv_b = self._insert_invoice(
            "B-FAC-1",
            client_b,
            company_id=company_b,
            status="sent",
            total=777777,
            due_date=self._date(2),
        )
        self._insert_expense(
            444444,
            company_id=company_b,
            category="loyer",
            label="Loyer Beta",
            method="Virement",
        )
        self._insert_supplier_invoice(
            "B-SF-1",
            supplier_b,
            company_id=company_b,
            status="open",
            amount=888888,
            due_date=self._date(3),
        )

        page_a = body(self._admin_client().get("/tresorerie"))
        self.assertIn("Client Alpha Trésorerie", page_a)
        self.assertIn("Fournisseur Alpha Trésorerie", page_a)
        self.assertIn("A-FAC-1", page_a)
        self.assertIn("A-SF-1", page_a)
        for amount in (123456, 23456, 34567):
            self.assertIn(format_money(amount, "XOF"), page_a)
        for forbidden in (
            "Client Beta Secret",
            "Fournisseur Beta Secret",
            "B-FAC-1",
            "B-SF-1",
        ):
            self.assertNotIn(forbidden, page_a)
        for amount in (777777, 444444, 888888):
            self.assertNotIn(format_money(amount, "XOF"), page_a)

        admin_b_client = self._client_for_user(admin_b, company_b)
        page_b = body(admin_b_client.get("/tresorerie"))
        self.assertIn("Client Beta Secret", page_b)
        self.assertIn("Fournisseur Beta Secret", page_b)
        self.assertIn("B-FAC-1", page_b)
        self.assertIn("B-SF-1", page_b)
        for amount in (777777, 444444, 888888):
            self.assertIn(format_money(amount, "XOF"), page_b)
        for forbidden in (
            "Client Alpha Trésorerie",
            "Fournisseur Alpha Trésorerie",
            "A-FAC-1",
            "A-SF-1",
        ):
            self.assertNotIn(forbidden, page_b)
        for amount in (123456, 23456, 34567):
            self.assertNotIn(format_money(amount, "XOF"), page_b)

        _, rows_a = self._csv_rows()
        map_a = self._forecast_map(rows_a)
        self.assertEqual(map_a["Prévision — à recevoir clients"]["Sous 7 jours"], 123456)
        self.assertEqual(map_a["Prévision — à recevoir clients"]["Total"], 123456)
        self.assertEqual(map_a["Prévision — à payer fournisseurs"]["Sous 7 jours"], 34567)
        self.assertEqual(map_a["Prévision — à payer fournisseurs"]["Total"], 34567)
        self.assertEqual(map_a["Solde net attendu"]["Total"], 123456 - 34567)

        _, rows_b = self._csv_rows(admin_b_client)
        map_b = self._forecast_map(rows_b)
        self.assertEqual(map_b["Prévision — à recevoir clients"]["Sous 7 jours"], 777777)
        self.assertEqual(map_b["Prévision — à recevoir clients"]["Total"], 777777)
        self.assertEqual(map_b["Prévision — à payer fournisseurs"]["Sous 7 jours"], 888888)
        self.assertEqual(map_b["Prévision — à payer fournisseurs"]["Total"], 888888)
        self.assertEqual(map_b["Solde net attendu"]["Total"], 777777 - 888888)

    # ------------------------------------------------------------------
    # 8. Lecture seule : zéro écriture dans les tables métier et l'audit
    # ------------------------------------------------------------------
    def test_zero_database_writes_on_page_and_csv_requests(self):
        client = self._insert_client("Client Lecture Seule")
        supplier = self._insert_supplier("Fournisseur Lecture Seule")
        inv = self._insert_invoice(
            "RO-FAC-1",
            client,
            status="partial",
            total=120000,
            amount_paid=20000,
            due_date=self._date(5),
        )
        self._insert_payment(inv, 20000, method="Wave", paid_at=self.today_iso)
        self._insert_credit_note(inv, "RO-AV-1", 5000, status="valid")
        self._insert_expense(
            7000, category="transport", label="Transport lecture seule", method="Espèces"
        )
        sinv = self._insert_supplier_invoice(
            "RO-SF-1",
            supplier,
            status="partial",
            amount=60000,
            amount_paid=15000,
            due_date=self._date(-2),
        )
        self._insert_supplier_payment(
            sinv, supplier, 15000, method="Virement", payment_date=self.today_iso
        )
        self._conn.execute(
            "INSERT INTO activity_log (company_id, user_id, user_name, action, entity, "
            "details) VALUES (?, ?, 'Admin A', 'seed', 'test', 'avant lecture')",
            (self.company_a, self.admin_id),
        )
        self._conn.commit()

        before = self._snapshot_tables()
        admin = self._admin_client()
        for path in (
            "/tresorerie",
            f"/tresorerie?start_date={self._date(-3)}&end_date={self.today_iso}",
            "/tresorerie?start_date=bad&end_date=bad",
            "/tresorerie/export.csv",
        ):
            resp = admin.get(path)
            self.assertEqual(resp.status_code, 200, path)
        after = self._snapshot_tables()
        self.assertEqual(after, before)
        self.assertEqual(len(after["activity_log"]), 1)

    # ------------------------------------------------------------------
    # 9. Cohérence EUR avec le reste à recouvrer du tableau de bord/rapports
    # ------------------------------------------------------------------
    def test_eur_invoice_consistency_with_dashboard_receivable(self):
        client = self._insert_client("Client EUR")
        rate = 655.957
        inv_eur_cn = self._insert_invoice(
            "EUR-FAC-CN",
            client,
            status="sent",
            total=100,
            amount_paid=0,
            currency="EUR",
            rate=rate,
            due_date=self._date(5),
        )
        self._insert_credit_note(
            inv_eur_cn,
            "EUR-AV-1",
            30,
            currency="EUR",
            rate=rate,
            status="valid",
        )
        inv_eur_part = self._insert_invoice(
            "EUR-FAC-PART",
            client,
            status="partial",
            total=200,
            amount_paid=50,
            currency="EUR",
            rate=rate,
            due_date=self._date(-2),
        )
        self._insert_payment(
            inv_eur_part,
            50,
            method="Virement",
            paid_at=self.today_iso,
            currency="EUR",
        )

        # 70 centimes EUR -> 459 FCFA ; 150 centimes EUR -> 984 FCFA.
        expected_total = 459 + 984
        expected_collected = 328

        treasury_resp = self._admin_client().get("/tresorerie")
        self.assertEqual(treasury_resp.status_code, 200)
        treasury_page = body(treasury_resp)
        self.assertIn(format_money(expected_total, "XOF"), treasury_page)
        self.assertIn(format_money(expected_collected, "XOF"), treasury_page)
        self.assertIn("EUR-FAC-CN", treasury_page)
        self.assertIn(
            format_money(459, "XOF"),
            treasury_page.split("Prochains règlements à venir (J à J+30)", 1)[1],
        )

        _, rows = self._csv_rows()
        mapping = self._forecast_map(rows)
        self.assertEqual(
            mapping["Prévision — à recevoir clients"],
            {
                "En retard": 984,
                "Sous 7 jours": 459,
                "De 8 à 30 jours": 0,
                "Au-delà de 30 jours": 0,
                "Total": expected_total,
            },
        )

        dashboard = body(self._admin_client().get("/dashboard"))
        self.assertIn("Reste à recouvrer", dashboard)
        self.assertIn("Encaissé", dashboard)
        self.assertIn(format_money(expected_total, "XOF"), dashboard)
        self.assertIn(format_money(expected_collected, "XOF"), dashboard)

        reports = body(self._admin_client().get("/rapports"))
        self.assertIn("Reste à recouvrer", reports)
        self.assertIn(format_money(expected_total, "XOF"), reports)


if __name__ == "__main__":
    unittest.main()
