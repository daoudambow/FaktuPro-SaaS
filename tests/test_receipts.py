"""Tests du lot « Reçus de paiement numérotés et imprimables »."""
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

from faktupro import backups, create_app, db as db_module  # noqa: E402
from faktupro.currency import amount_to_words_currency, format_money  # noqa: E402
from faktupro.db import get_db, init_db  # noqa: E402
from faktupro.tenancy import create_company_for_user  # noqa: E402
from tools import migrate_sqlite_to_postgres as migrate_tool  # noqa: E402


def body(resp) -> str:
    return html.unescape(resp.get_data(as_text=True))


PASSWORD_HASH = generate_password_hash("AdminPass123", method="pbkdf2:sha256:1000")


class ReceiptTests(unittest.TestCase):
    PASSWORD = "AdminPass123"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_receipts.sqlite")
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
        self.year = self.today_iso[:4]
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
            for key, value in (
                ("company_name", "Entreprise Alpha SA"),
                ("company_ninea", "123456789"),
                ("company_rccm", "SN-DKR-2020-A-1"),
                ("company_address", "Dakar, Sénégal"),
            ):
                db.execute(
                    "INSERT INTO settings (company_id, key, value) VALUES (?, ?, ?) "
                    "ON CONFLICT(company_id, key) DO UPDATE SET value = excluded.value",
                    (self.company_a, key, value),
                )
            db.commit()

        self.client_a = self._insert_client(
            self.company_a, "Client Alpha SARL", ninea="NINEA-CLIENT-A"
        )
        self.client_b = self._insert_client(self.company_b, "Client Beta SARL")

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

    def _insert_client(self, company_id, name, ninea=""):
        cur = self._conn.execute(
            "INSERT INTO clients (company_id, name, email, ninea) VALUES (?, ?, ?, ?)",
            (company_id, name, f"{company_id}@client.test", ninea),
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

    def post(self, path, data=None, role="admin", follow_redirects=False):
        client = self.client_for(role)
        payload = dict(data or {})
        payload.setdefault("csrf_token", self.token(client))
        return client.post(path, data=payload, follow_redirects=follow_redirects)

    def get(self, path, role="admin", follow_redirects=True):
        return self.client_for(role).get(path, follow_redirects=follow_redirects)

    def query_one(self, sql, params=()):
        return self._conn.execute(sql, params).fetchone()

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
        issue_date=None,
    ):
        company_id = company_id or self.company_a
        client_id = client_id or self.client_a
        cur = self._conn.execute(
            "INSERT INTO invoices (company_id, number, client_id, status, issue_date, "
            "due_date, subtotal, tax_rate, tax_amount, total, amount_paid, currency_code, "
            "exchange_rate, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)",
            (
                company_id,
                number,
                client_id,
                status,
                issue_date or self.today_iso,
                self.due_iso,
                total,
                total,
                amount_paid,
                currency,
                rate,
                self.admin_id,
            ),
        )
        invoice_id = cur.lastrowid
        self._conn.commit()
        return invoice_id

    def insert_payment(
        self,
        invoice_id,
        amount,
        *,
        company_id=None,
        currency="XOF",
        method="Espèces",
        reference="",
        paid_at=None,
    ):
        company_id = company_id or self.company_a
        cur = self._conn.execute(
            "INSERT INTO payments (company_id, invoice_id, amount, currency_code, method, "
            "reference, paid_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                company_id,
                invoice_id,
                amount,
                currency,
                method,
                reference,
                paid_at or self.today_iso,
                self.admin_id,
            ),
        )
        payment_id = cur.lastrowid
        self._conn.execute(
            "UPDATE invoices SET amount_paid = amount_paid + ?, "
            "status = CASE WHEN amount_paid + ? >= total THEN 'paid' ELSE 'partial' END "
            "WHERE id = ?",
            (amount, amount, invoice_id),
        )
        self._conn.commit()
        return payment_id

    def issue(self, payment_id, role="admin", note=None, follow_redirects=False):
        data = {"note": note} if note is not None else {}
        return self.post(
            f"/paiements/{payment_id}/recu", data, role=role, follow_redirects=follow_redirects
        )

    def receipt_for_payment(self, payment_id):
        return self.query_one(
            "SELECT * FROM payment_receipts WHERE payment_id = ?", (payment_id,)
        )

    # ------------------------------------------------------------------
    # 1. Émission idempotente et numérotation séquentielle
    # ------------------------------------------------------------------
    def test_issue_receipt_idempotent_and_sequential_numbers(self):
        invoice_id = self.insert_invoice("FAC-REC-1", total=10000)
        p1 = self.insert_payment(invoice_id, 4000, method="Espèces")
        p2 = self.insert_payment(invoice_id, 3000, method="Virement")

        resp = self.issue(p1, role="cashier", note="Acompte n°1")
        self.assertEqual(resp.status_code, 302)
        r1 = self.receipt_for_payment(p1)
        self.assertIsNotNone(r1)
        self.assertEqual(r1["number"], f"REC-{self.year}-0001")
        self.assertEqual(r1["company_id"], self.company_a)
        self.assertEqual(r1["issued_by"], self.cashier_id)
        self.assertEqual(r1["note"], "Acompte n°1")
        self.assertIn(f"/recus/{r1['id']}", resp.headers["Location"])

        # Deuxième émission sur le même paiement : idempotente, un seul reçu.
        resp2 = self.issue(p1, role="manager", note="Autre note")
        self.assertEqual(resp2.status_code, 302)
        self.assertIn(f"/recus/{r1['id']}", resp2.headers["Location"])
        rows = self._conn.execute(
            "SELECT * FROM payment_receipts WHERE company_id = ? AND payment_id = ?",
            (self.company_a, p1),
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["number"], f"REC-{self.year}-0001")

        # Numéro suivant pour un autre paiement de la même entreprise.
        resp3 = self.issue(p2, role="agent")
        self.assertEqual(resp3.status_code, 302)
        r2 = self.receipt_for_payment(p2)
        self.assertEqual(r2["number"], f"REC-{self.year}-0002")

        # Séquences indépendantes par entreprise.
        invoice_b = self.insert_invoice(
            "FAC-B-1",
            company_id=self.company_b,
            client_id=self.client_b,
            total=5000,
            status="sent",
        )
        pb = self.insert_payment(invoice_b, 2000, company_id=self.company_b)
        resp_b = self.issue(pb, role="admin_b")
        self.assertEqual(resp_b.status_code, 302)
        rb = self.receipt_for_payment(pb)
        self.assertEqual(rb["number"], f"REC-{self.year}-0001")

        # Note > 200 caractères refusée, aucun reçu créé.
        invoice_id2 = self.insert_invoice("FAC-REC-NOTE", total=5000)
        p3 = self.insert_payment(invoice_id2, 1000)
        resp4 = self.issue(p3, note="x" * 201)
        self.assertEqual(resp4.status_code, 302)
        self.assertIsNone(self.receipt_for_payment(p3))
        self.assertNotIn("/recus/", resp4.headers["Location"])

    # ------------------------------------------------------------------
    # 2. Contenu de l'impression du reçu et absence dans la facture
    # ------------------------------------------------------------------
    def test_receipt_print_content_partial_full_and_invoice_print_clean(self):
        # Facture partielle en EUR : le versement diffère du total.
        invoice_id = self.insert_invoice(
            "FAC-EUR-PART", total=2500, currency="EUR", rate=655.957
        )
        payment_id = self.insert_payment(
            invoice_id, 1000, currency="EUR", method="Virement", reference="VIR-42"
        )
        self.assertEqual(self.issue(payment_id).status_code, 302)
        receipt_id = self.receipt_for_payment(payment_id)["id"]

        expected_amount = format_money(1000, "EUR")
        expected_total = format_money(2500, "EUR")
        expected_remaining = format_money(1500, "EUR")
        expected_words = amount_to_words_currency(1000, "EUR")
        self.assertNotEqual(expected_amount, expected_total)

        for role in ("admin", "agent", "manager", "cashier"):
            resp = self.get(f"/recus/{receipt_id}", role=role)
            self.assertEqual(resp.status_code, 200, role)
            page = body(resp)
            for needle in (
                "REÇU DE PAIEMENT",
                f"REC-{self.year}-0001",
                "FAC-EUR-PART",
                "Client Alpha SARL",
                "NINEA-CLIENT-A",
                "Entreprise Alpha SA",
                "123456789",
                "SN-DKR-2020-A-1",
                expected_amount,
                expected_total,
                expected_remaining,
                expected_words,
                "Virement",
                "VIR-42",
                "Document attestant de l'enregistrement d'un règlement dans Reglano. Ce reçu ne constitue pas une facture.",
            ):
                self.assertIn(needle, page, f"{role}: {needle}")
            self.assertNotIn("Facture soldée à ce jour", page)

        # Absence des reçus dans l'impression de la facture.
        print_invoice = body(self.get(f"/factures/{invoice_id}/impression"))
        self.assertIn("FAC-EUR-PART", print_invoice)
        self.assertNotIn("REÇU DE PAIEMENT", print_invoice)
        self.assertNotIn(f"REC-{self.year}-0001", print_invoice)
        self.assertNotIn("/recus/", print_invoice)

        # Facture soldée : mention explicite.
        paid_invoice = self.insert_invoice("FAC-SOLDEE", total=3000)
        paid_payment = self.insert_payment(paid_invoice, 3000)
        self.assertEqual(self.issue(paid_payment).status_code, 302)
        paid_receipt = self.receipt_for_payment(paid_payment)["id"]
        page = body(self.get(f"/recus/{paid_receipt}"))
        self.assertIn("Facture soldée à ce jour", page)
        self.assertIn(format_money(3000, "XOF"), page)

    # ------------------------------------------------------------------
    # 3. Liens et boutons sur le détail facture pour les 4 rôles
    # ------------------------------------------------------------------
    def test_detail_links_and_buttons_for_all_roles(self):
        invoice_id = self.insert_invoice("FAC-DETAIL", total=6000)
        pay_with = self.insert_payment(invoice_id, 2000, reference="AVEC")
        pay_without = self.insert_payment(invoice_id, 1000, reference="SANS")
        self.assertEqual(self.issue(pay_with).status_code, 302)
        receipt = self.receipt_for_payment(pay_with)

        for role in ("admin", "agent", "manager", "cashier"):
            page = body(self.get(f"/factures/{invoice_id}", role=role))
            self.assertIn(f"/recus/{receipt['id']}", page, role)
            self.assertIn(f"Voir / Imprimer le reçu {receipt['number']}", page, role)
            self.assertIn(f"/paiements/{pay_without}/recu", page, role)
            self.assertIn("Émettre le reçu", page, role)
            # Le paiement déjà doté d'un reçu n'affiche plus de formulaire d'émission.
            self.assertNotIn(f"/paiements/{pay_with}/recu", page, role)

    # ------------------------------------------------------------------
    # 4. Suppression d'un paiement bloquée si reçu
    # ------------------------------------------------------------------
    def test_delete_payment_blocked_with_receipt_allowed_without(self):
        invoice_id = self.insert_invoice("FAC-DEL", total=8000)
        pay_receipted = self.insert_payment(invoice_id, 3000)
        pay_free = self.insert_payment(invoice_id, 2000)
        self.assertEqual(self.issue(pay_receipted).status_code, 302)
        receipt = self.receipt_for_payment(pay_receipted)

        before_invoice = dict(
            self.query_one("SELECT amount_paid, status, total FROM invoices WHERE id = ?", (invoice_id,))
        )
        resp = self.post(
            f"/paiements/{pay_receipted}/supprimer", role="admin", follow_redirects=True
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn(
            f"Ce paiement possède un reçu émis ({receipt['number']}) : il ne peut pas être supprimé.",
            body(resp),
        )
        self.assertIsNotNone(self.query_one("SELECT 1 FROM payments WHERE id = ?", (pay_receipted,)))
        self.assertIsNotNone(
            self.query_one("SELECT 1 FROM payment_receipts WHERE id = ?", (receipt["id"],))
        )
        after_invoice = dict(
            self.query_one("SELECT amount_paid, status, total FROM invoices WHERE id = ?", (invoice_id,))
        )
        self.assertEqual(after_invoice, before_invoice)

        # Non-admin ne peut pas supprimer, avec ou sans reçu.
        for role in ("agent", "manager", "cashier"):
            resp = self.post(f"/paiements/{pay_free}/supprimer", role=role)
            self.assertEqual(resp.status_code, 403, role)
            self.assertIsNotNone(self.query_one("SELECT 1 FROM payments WHERE id = ?", (pay_free,)))

        # Sans reçu, la suppression admin reste possible et recalcule la facture.
        resp = self.post(f"/paiements/{pay_free}/supprimer", role="admin", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.query_one("SELECT 1 FROM payments WHERE id = ?", (pay_free,)))
        row = self.query_one("SELECT amount_paid, status FROM invoices WHERE id = ?", (invoice_id,))
        self.assertEqual(row["amount_paid"], 3000)
        self.assertEqual(row["status"], "partial")

    # ------------------------------------------------------------------
    # 5. Isolation, anonyme, CSRF, erreurs
    # ------------------------------------------------------------------
    def test_isolation_anonymous_csrf_and_errors(self):
        invoice_a = self.insert_invoice("FAC-ISO-A", total=5000)
        payment_a = self.insert_payment(invoice_a, 2000)
        self.assertEqual(self.issue(payment_a).status_code, 302)
        receipt_a = self.receipt_for_payment(payment_a)

        # Entreprise B ne voit ni ne modifie les reçus/paiements de A.
        self.assertEqual(self.get(f"/recus/{receipt_a['id']}", role="admin_b").status_code, 404)
        spot_b = self.insert_invoice(
            "FAC-ISO-B", company_id=self.company_b, client_id=self.client_b, total=5000
        )
        payment_b = self.insert_payment(spot_b, 1000, company_id=self.company_b)
        resp = self.post(
            f"/paiements/{payment_a}/recu", role="admin_b"
        )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(
            self._conn.execute(
                "SELECT COUNT(*) FROM payment_receipts WHERE payment_id = ?", (payment_a,)
            ).fetchone()[0],
            1,
        )

        # Anonyme redirigé vers /login.
        anon = self.app.test_client()
        resp = anon.get(f"/recus/{receipt_a['id']}")
        self.assertIn(resp.status_code, (302, 303))
        self.assertIn("/login", resp.headers["Location"])
        with anon.session_transaction() as sess:
            sess["_csrf"] = "jeton-anon"
        resp = anon.post(
            f"/paiements/{payment_b}/recu", data={"csrf_token": "jeton-anon"}
        )
        self.assertIn(resp.status_code, (302, 303))
        self.assertIn("/login", resp.headers["Location"])
        self.assertIsNone(self.receipt_for_payment(payment_b))

        # CSRF obligatoire pour un utilisateur connecté.
        client = self.client_for("cashier")
        resp = client.post(f"/paiements/{payment_b}/recu", data={})
        self.assertEqual(resp.status_code, 400)
        self.assertIsNone(self.receipt_for_payment(payment_a if payment_a == payment_b else payment_b))

        # Paiement inconnu.
        self.assertEqual(self.issue(999999).status_code, 404)
        self.assertEqual(self.get("/recus/999999").status_code, 404)

    # ------------------------------------------------------------------
    # 6. Migration ancien schéma + idempotence + sauvegardes/listes
    # ------------------------------------------------------------------
    def test_migration_old_schema_and_backup_payloads(self):
        old_schema = subprocess.run(
            ["git", "-C", str(ROOT), "show", "HEAD:faktupro/schema.sql"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout
        # Si HEAD contient déjà le lot, on retire le bloc pour simuler l'ancienne base.
        old_schema = re.sub(
            r"\nCREATE TABLE IF NOT EXISTS payment_receipts \([\s\S]*?"
            r"CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_receipts_company_payment\s+"
            r"ON payment_receipts\(company_id, payment_id\);",
            "",
            old_schema,
        )
        self.assertNotIn("CREATE TABLE IF NOT EXISTS payment_receipts", old_schema)

        legacy_path = os.path.join(self._tmp.name, "legacy_receipts.sqlite")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.executescript("BEGIN;\n" + old_schema + "\nCOMMIT;")
            conn.execute(
                "INSERT INTO companies (id, name, slug, base_currency) "
                "VALUES (1, 'Ancienne SARL', 'ancienne', 'XOF')"
            )
            conn.execute(
                "INSERT INTO users (id, name, email, password_hash, role) "
                "VALUES (1, 'Admin', 'old@test.local', 'hash', 'admin')"
            )
            conn.execute(
                "INSERT INTO clients (id, company_id, name) VALUES (1, 1, 'Client Old')"
            )
            conn.execute(
                "INSERT INTO invoices (id, company_id, number, client_id, status, issue_date, "
                "due_date, total, amount_paid) VALUES (1, 1, 'FAC-OLD', 1, 'sent', '2026-01-01', "
                "'2026-01-31', 5000, 2000)"
            )
            conn.execute(
                "INSERT INTO payments (id, company_id, invoice_id, amount, method, paid_at) "
                "VALUES (1, 1, 1, 2000, 'Espèces', '2026-01-10')"
            )
            conn.commit()
            self.assertEqual(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'payment_receipts'"
                ).fetchone(),
                None,
            )
        finally:
            conn.close()

        init_db(legacy_path)
        init_db(legacy_path)  # idempotent

        conn = sqlite3.connect(legacy_path)
        conn.row_factory = sqlite3.Row
        try:
            self.assertEqual(
                [row["name"] for row in conn.execute("PRAGMA table_info(payment_receipts)")],
                ["id", "company_id", "payment_id", "number", "issued_at", "issued_by", "note"],
            )
            indexes = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'payment_receipts'"
                )
            }
            self.assertIn("uq_payment_receipts_company_number", indexes)
            self.assertIn("uq_payment_receipts_company_payment", indexes)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM payments WHERE id = 1").fetchone()[0], 1
            )
            conn.execute(
                "INSERT INTO payment_receipts (company_id, payment_id, number, issued_by, note) "
                "VALUES (1, 1, 'REC-2026-0001', 1, 'Migration')"
            )
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO payment_receipts (company_id, payment_id, number) "
                    "VALUES (1, 1, 'REC-2026-0002')"
                )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO payment_receipts (company_id, payment_id, number) "
                    "VALUES (1, 2, 'REC-2026-0001')"
                )
        finally:
            conn.close()

        # _ensure_columns recrée la table absente (2x), sans perte.
        conn = sqlite3.connect(legacy_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("DROP TABLE payment_receipts")
            conn.commit()
            db_module._ensure_columns(conn)
            db_module._ensure_columns(conn)
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM payments WHERE id = 1").fetchone()[0], 1
            )
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'payment_receipts'"
                ).fetchone()
            )
        finally:
            conn.close()

        # Listes de sauvegarde et migration.
        self.assertEqual(backups.PG_TABLES.count("payment_receipts"), 1)
        self.assertIn("payment_receipts", backups.PG_TABLES_WITH_ID)
        self.assertNotIn("payment_receipts", backups.PG_REQUIRED_TABLES)
        self.assertLess(
            backups.PG_TABLES.index("payments"), backups.PG_TABLES.index("payment_receipts")
        )
        self.assertEqual(migrate_tool.TABLES.count("payment_receipts"), 1)
        self.assertIn("payment_receipts", migrate_tool.TABLES_WITH_ID)
        self.assertLess(
            migrate_tool.TABLES.index("payments"),
            migrate_tool.TABLES.index("payment_receipts"),
        )

        # Ancien payload de sauvegarde PG sans payment_receipts : restauration sans erreur.
        class FakeDescription:
            def __init__(self, name):
                self.name = name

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

        old_payload = {
            "format": "faktupro-pg-v1",
            "created_at": "2026-12-01T10:00:00+00:00",
            "tables": {
                "users": {"columns": ["id", "name"], "rows": [[1, "Admin"]]},
                "companies": {"columns": ["id", "name"], "rows": [[1, "Mon Entreprise"]]},
                "invoices": {"columns": ["id"], "rows": []},
                "payments": {"columns": ["id"], "rows": []},
                "schema_migrations": {"columns": ["version"], "rows": [[2]]},
            },
        }
        old_raw = json.dumps(old_payload).encode("utf-8")
        self.assertEqual(backups._validate_pg_payload(old_raw)["format"], "faktupro-pg-v1")
        old_statements = run_restore(backups._validate_pg_payload(old_raw))
        truncate_sql = next(
            sql
            for kind, sql, _ in old_statements
            if kind == "execute" and sql.startswith("TRUNCATE ")
        )
        self.assertIn('"payment_receipts"', truncate_sql)
        old_insert_tables = [
            sql.split('"')[1]
            for kind, sql, _ in old_statements
            if kind == "executemany" and sql.startswith('INSERT INTO "')
        ]
        self.assertEqual(
            old_insert_tables, ["users", "companies", "schema_migrations"]
        )
        self.assertFalse(
            any(
                "pg_get_serial_sequence('payment_receipts'" in sql
                for kind, sql, _ in old_statements
                if kind == "execute"
            )
        )

        # Nouveau payload avec payment_receipts restauré et séquence réalignée.
        receipt_columns = [
            "id", "company_id", "payment_id", "number", "issued_at", "issued_by", "note"
        ]
        receipt_row = [1, 1, 1, "REC-2026-0001", "2026-12-27 10:00:00", 1, "Note"]
        new_payload = {
            "format": "faktupro-pg-v1",
            "created_at": "2026-12-27T10:00:00+00:00",
            "tables": {
                "users": {"columns": ["id", "name"], "rows": [[1, "Admin"]]},
                "companies": {"columns": ["id", "name"], "rows": [[1, "Mon Entreprise"]]},
                "invoices": {"columns": ["id"], "rows": []},
                "payments": {"columns": ["id"], "rows": []},
                "payment_receipts": {
                    "columns": receipt_columns,
                    "rows": [receipt_row],
                },
                "schema_migrations": {"columns": ["version"], "rows": [[2]]},
            },
        }
        new_raw = json.dumps(new_payload).encode("utf-8")
        new_statements = run_restore(backups._validate_pg_payload(new_raw))
        inserts = [
            (sql, rows)
            for kind, sql, rows in new_statements
            if kind == "executemany" and sql.startswith('INSERT INTO "payment_receipts"')
        ]
        self.assertEqual(len(inserts), 1)
        self.assertEqual([list(row) for row in inserts[0][1]], [receipt_row])
        for column in receipt_columns:
            self.assertIn(f'"{column}"', inserts[0][0])
        self.assertTrue(
            any(
                kind == "execute"
                and "pg_get_serial_sequence('payment_receipts'" in sql
                for kind, sql, _ in new_statements
            )
        )
        # Aucune sauvegarde réelle écrite dans instance/backups par ce test.
        self.assertFalse(os.path.exists(self.backup_dir))


if __name__ == "__main__":
    unittest.main()
