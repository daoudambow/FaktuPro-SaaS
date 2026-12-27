"""Tests de l'envoi manuel par e-mail des récapitulatifs de facture et de devis."""
from __future__ import annotations

import html
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["DATABASE_URL"] = ""
os.environ["FAKTUPRO_TEST_DATABASE_URL"] = ""
os.environ["SMTP_HOST"] = ""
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
from faktupro.documents_email import build_invoice_email, build_quote_email  # noqa: E402
from faktupro.tenancy import create_company_for_user  # noqa: E402


def _insert_client(conn, company_id, name, email, company=""):
    cur = conn.execute(
        "INSERT INTO clients (company_id, name, company, email) VALUES (?, ?, ?, ?)",
        (company_id, name, company, email),
    )
    return cur.lastrowid


def _insert_invoice(
    conn,
    company_id,
    client_id,
    number,
    status,
    *,
    subtotal=100000,
    discount=0,
    tax_rate=0,
    tax_amount=0,
    total=100000,
    amount_paid=0,
    currency_code="XOF",
    issue_date="2026-12-20",
    due_date="2027-01-05",
    items=(),
):
    cur = conn.execute(
        """
        INSERT INTO invoices (company_id, number, client_id, status, issue_date, due_date,
                              subtotal, discount, tax_rate, tax_amount, total, amount_paid,
                              currency_code)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            company_id, number, client_id, status, issue_date, due_date,
            subtotal, discount, tax_rate, tax_amount, total, amount_paid, currency_code,
        ),
    )
    invoice_id = cur.lastrowid
    for position, (description, quantity, unit_price, line_total) in enumerate(items):
        conn.execute(
            "INSERT INTO invoice_items (company_id, invoice_id, description, quantity, "
            "unit_price, line_total, position) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (company_id, invoice_id, description, quantity, unit_price, line_total, position),
        )
    return invoice_id


def _insert_quote(
    conn,
    company_id,
    client_id,
    number,
    status,
    *,
    subtotal=50000,
    discount=0,
    tax_rate=0,
    tax_amount=0,
    total=50000,
    currency_code="XOF",
    issue_date="2026-12-20",
    valid_until="2027-01-20",
    invoice_id=None,
    items=(),
):
    cur = conn.execute(
        """
        INSERT INTO quotes (company_id, number, client_id, status, issue_date, valid_until,
                            subtotal, discount, tax_rate, tax_amount, total, currency_code,
                            invoice_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            company_id, number, client_id, status, issue_date, valid_until,
            subtotal, discount, tax_rate, tax_amount, total, currency_code, invoice_id,
        ),
    )
    quote_id = cur.lastrowid
    for position, (description, quantity, unit_price, line_total) in enumerate(items):
        conn.execute(
            "INSERT INTO quote_items (company_id, quote_id, description, quantity, "
            "unit_price, line_total, position) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (company_id, quote_id, description, quantity, unit_price, line_total, position),
        )
    return quote_id


class DocumentsEmailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls._tmp.name, "test_documents_email.sqlite")
        cls.app = create_app(
            {
                "TESTING": True,
                "DATABASE": cls.db_path,
                "DATABASE_URL": "",
                "SECRET_KEY": "test-secret-key-not-for-production",
                "APP_ENV": "testing",
                "IS_PRODUCTION": False,
                "WTF_CSRF_ENABLED": True,
            }
        )
        with cls.app.app_context():
            db = get_db()
            password_hash = generate_password_hash("AdminPass123")
            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, email_verified_at) "
                "VALUES (?, ?, ?, 'admin', 1, datetime('now'))",
                ("Awa Ndiaye", "admin@reglano.test", password_hash),
            )
            cls.admin_id = cur.lastrowid
            cls.company_id = create_company_for_user(
                db, cls.admin_id, "Reglano SARL", "XOF", "Sénégal", "SARL"
            )
            db.execute(
                "INSERT INTO settings (company_id, key, value) VALUES (?, 'company_bank', ?) "
                "ON CONFLICT(company_id, key) DO UPDATE SET value = excluded.value",
                (cls.company_id, "IBAN SN00 1234 5678 9012"),
            )
            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, email_verified_at) "
                "VALUES (?, ?, ?, 'agent', 1, datetime('now'))",
                ("Agent Terrain", "agent@reglano.test", password_hash),
            )
            agent_id = cur.lastrowid
            db.execute(
                "INSERT INTO memberships (company_id, user_id, role, is_active) VALUES (?, ?, 'agent', 1)",
                (cls.company_id, agent_id),
            )
            db.execute("UPDATE users SET last_company_id = ? WHERE id = ?", (cls.company_id, agent_id))

            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, email_verified_at) "
                "VALUES (?, ?, ?, 'admin', 1, datetime('now'))",
                ("Admin B", "adminb@reglano.test", password_hash),
            )
            cls.company_b_id = create_company_for_user(
                db, cur.lastrowid, "Entreprise B", "XOF", "Sénégal", "SARL"
            )
            db.commit()

        conn = sqlite3.connect(cls.db_path)
        conn.row_factory = sqlite3.Row
        try:
            cls.client_id = _insert_client(
                conn, cls.company_id, "Awa Ndiaye", "client@example.com", "Boulangerie du Plateau"
            )
            cls.invoice_sent = _insert_invoice(
                conn, cls.company_id, cls.client_id, "FAC-2026-0001", "sent",
                subtotal=100000, tax_rate=10, tax_amount=10000, total=110000,
                items=[("Prestation conseil", 2, 50000, 100000)],
            )
            cls.invoice_partial = _insert_invoice(
                conn, cls.company_id, cls.client_id, "FAC-2026-0002", "partial",
                subtotal=100000, tax_rate=0, tax_amount=0, total=100000, amount_paid=40000,
                items=[("Travaux", 1, 100000, 100000)],
            )
            cls.invoice_draft = _insert_invoice(
                conn, cls.company_id, cls.client_id, "FAC-2026-0003", "draft"
            )
            cls.invoice_paid = _insert_invoice(
                conn, cls.company_id, cls.client_id, "FAC-2026-0004", "paid",
                total=100000, amount_paid=100000,
            )
            cls.invoice_cancelled = _insert_invoice(
                conn, cls.company_id, cls.client_id, "FAC-2026-0005", "cancelled"
            )
            cls.quote_draft = _insert_quote(
                conn, cls.company_id, cls.client_id, "DEV-2026-0001", "draft",
                subtotal=50000, discount=5000, tax_rate=10, tax_amount=4500, total=49500,
                items=[("Audit des processus", 2, 25000, 50000)],
            )
            cls.quote_accepted = _insert_quote(
                conn, cls.company_id, cls.client_id, "DEV-2026-0002", "accepted",
                subtotal=80000, tax_rate=0, tax_amount=0, total=80000, valid_until=None,
                items=[("Formation", 1, 80000, 80000)],
            )
            conn.execute(
                "UPDATE quotes SET accepted_at = '2026-12-21 10:00:00' WHERE id = ?",
                (cls.quote_accepted,),
            )
            cls.quote_converted = _insert_quote(
                conn, cls.company_id, cls.client_id, "DEV-2026-0003", "converted",
                total=100000, invoice_id=cls.invoice_paid,
            )
            cls.quote_refused = _insert_quote(
                conn, cls.company_id, cls.client_id, "DEV-2026-0004", "refused"
            )
            conn.execute(
                "UPDATE quotes SET refused_at = '2026-12-22 10:00:00' WHERE id = ?",
                (cls.quote_refused,),
            )
            conn.commit()
        finally:
            conn.close()

        cls.admin = cls._login("admin@reglano.test")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _session_token(client, create=True):
        with client.session_transaction() as sess:
            token = sess.get("_csrf")
            if not token and create:
                token = secrets.token_urlsafe(32)
                sess["_csrf"] = token
            return token

    @classmethod
    def _login(cls, email):
        client = cls.app.test_client()
        token = cls._session_token(client)
        resp = client.post(
            "/login",
            data={"email": email, "password": "AdminPass123", "csrf_token": token},
            follow_redirects=False,
        )
        if resp.status_code not in (302, 303):
            raise AssertionError(f"Échec de connexion de {email} : {resp.status_code}")
        return client

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _query_one(self, sql, params=()):
        conn = self._conn()
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.close()

    def _query_all(self, sql, params=()):
        conn = self._conn()
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _post(self, client, path, data, follow_redirects=False):
        payload = dict(data)
        payload.setdefault("csrf_token", self._session_token(client))
        return client.post(path, data=payload, follow_redirects=follow_redirects)

    def _activity_count(self, entity, entity_id):
        row = self._query_one(
            "SELECT COUNT(*) FROM activity_log WHERE action = 'envoi_email' "
            "AND entity = ? AND entity_id = ?",
            (entity, entity_id),
        )
        return row[0]

    # ------------------------------------------------------------------
    # 1. Factures sent et partial : envoi, montants exacts, aucun effet DB
    # ------------------------------------------------------------------
    def test_invoice_sent_and_partial_email_exact_amounts_and_no_status_change(self):
        before_partial = tuple(
            self._query_one(
                "SELECT status, amount_paid, total FROM invoices WHERE id = ?",
                (self.invoice_partial,),
            )
        )
        with mock.patch("faktupro.invoices.send_email", return_value=True) as send:
            resp = self._post(
                self.admin, f"/factures/{self.invoice_sent}/envoyer-email",
                {"to_email": "client@example.com"},
            )
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(send.call_count, 1)
            to_email, subject, body = send.call_args.args
            self.assertEqual(to_email, "client@example.com")
            self.assertIn("Facture n° FAC-2026-0001 de Reglano SARL — à régler", subject)
            self.assertIn("Bonjour Awa Ndiaye (Boulangerie du Plateau),", body)
            self.assertIn("récapitulatif de votre facture n° FAC-2026-0001", body)
            self.assertIn("Date d'émission : 20/12/2026", body)
            self.assertIn("Date d'échéance : 05/01/2027", body)
            self.assertIn("2 × Prestation conseil × 50 000 FCFA = 100 000 FCFA", body)
            self.assertIn("Total TTC : 110 000 FCFA", body)
            self.assertIn("Déjà réglé : 0 FCFA", body)
            self.assertIn("Reste à régler : 110 000 FCFA", body)
            self.assertIn("IBAN SN00 1234 5678 9012", body)
            self.assertTrue(body.endswith("Cordialement,\nReglano SARL"))
            row = self._query_one(
                "SELECT status, amount_paid FROM invoices WHERE id = ?", (self.invoice_sent,)
            )
            self.assertEqual((row["status"], row["amount_paid"]), ("sent", 0))
            log = self._query_one(
                "SELECT details FROM activity_log WHERE action = 'envoi_email' "
                "AND entity = 'facture' AND entity_id = ? ORDER BY id DESC LIMIT 1",
                (self.invoice_sent,),
            )
            self.assertIsNotNone(log)
            self.assertIn("FAC-2026-0001", log["details"])
            self.assertIn("client@example.com", log["details"])

            send.reset_mock()
            resp = self._post(
                self.admin, f"/factures/{self.invoice_partial}/envoyer-email",
                {"to_email": "client@example.com"},
            )
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(send.call_count, 1)
            _, subject2, body2 = send.call_args.args
            self.assertIn("Facture n° FAC-2026-0002 de Reglano SARL", subject2)
            self.assertIn("Total TTC : 100 000 FCFA", body2)
            self.assertIn("Déjà réglé : 40 000 FCFA", body2)
            self.assertIn("Reste à régler : 60 000 FCFA", body2)
            self.assertNotIn("Reste à régler : 100 000 FCFA", body2)
            after_partial = tuple(
                self._query_one(
                    "SELECT status, amount_paid, total FROM invoices WHERE id = ?",
                    (self.invoice_partial,),
                )
            )
            self.assertEqual(before_partial, after_partial)

    # ------------------------------------------------------------------
    # 2. Devis draft et accepted : envoi, lignes figées, statut inchangé
    # ------------------------------------------------------------------
    def test_quote_draft_and_accepted_email_lines_totals_and_no_status_change(self):
        with mock.patch("faktupro.quotes.send_email", return_value=True) as send:
            resp = self._post(
                self.admin, f"/devis/{self.quote_draft}/envoyer-email",
                {"to_email": "client@example.com"},
            )
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(send.call_count, 1)
            to_email, subject, body = send.call_args.args
            self.assertEqual(to_email, "client@example.com")
            self.assertEqual(subject, "Devis n° DEV-2026-0001 de Reglano SARL")
            self.assertIn("Bonjour Awa Ndiaye (Boulangerie du Plateau),", body)
            self.assertIn("Suite à votre demande, voici notre devis n° DEV-2026-0001.", body)
            self.assertIn("Date du devis : 20/12/2026", body)
            self.assertIn("Date de validité : 20/01/2027", body)
            self.assertIn("2 × Audit des processus × 25 000 FCFA = 50 000 FCFA", body)
            self.assertIn("Sous-total : 50 000 FCFA", body)
            self.assertIn("Remise : - 5 000 FCFA", body)
            self.assertIn("TVA (10 %) : 4 500 FCFA", body)
            self.assertIn("Total TTC : 49 500 FCFA", body)
            self.assertIn(
                "Devis non contractuel tant qu'il n'a pas été accepté. "
                "Merci de nous confirmer votre accord.",
                body,
            )
            self.assertTrue(body.endswith("Cordialement,\nReglano SARL"))
            self.assertEqual(
                self._query_one("SELECT status FROM quotes WHERE id = ?", (self.quote_draft,))["status"],
                "draft",
            )

            send.reset_mock()
            resp = self._post(
                self.admin, f"/devis/{self.quote_accepted}/envoyer-email",
                {"to_email": "client@example.com"},
            )
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(send.call_count, 1)
            _, subject2, body2 = send.call_args.args
            self.assertEqual(subject2, "Devis n° DEV-2026-0002 de Reglano SARL")
            self.assertIn("Voici le récapitulatif de notre devis n° DEV-2026-0002.", body2)
            self.assertIn("1 × Formation × 80 000 FCFA = 80 000 FCFA", body2)
            self.assertIn("Total TTC : 80 000 FCFA", body2)
            self.assertEqual(
                self._query_one("SELECT status FROM quotes WHERE id = ?", (self.quote_accepted,))["status"],
                "accepted",
            )

    # ------------------------------------------------------------------
    # 3. Statuts non autorisés : refus sans appel à send_email
    # ------------------------------------------------------------------
    def test_disallowed_statuses_never_call_send_email(self):
        with mock.patch("faktupro.invoices.send_email") as send_inv, mock.patch(
            "faktupro.quotes.send_email"
        ) as send_quote:
            for invoice_id in (self.invoice_draft, self.invoice_paid, self.invoice_cancelled):
                resp = self._post(
                    self.admin, f"/factures/{invoice_id}/envoyer-email",
                    {"to_email": "client@example.com"}, follow_redirects=True,
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn(
                    "Ce document n'est pas dans un statut permettant cet envoi.",
                    html.unescape(resp.get_data(as_text=True)),
                )
            self.assertEqual(send_inv.call_count, 0)

            for quote_id in (self.quote_converted, self.quote_refused):
                resp = self._post(
                    self.admin, f"/devis/{quote_id}/envoyer-email",
                    {"to_email": "client@example.com"}, follow_redirects=True,
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn(
                    "Ce document n'est pas dans un statut permettant cet envoi.",
                    html.unescape(resp.get_data(as_text=True)),
                )
            self.assertEqual(send_quote.call_count, 0)

    # ------------------------------------------------------------------
    # 4. Adresses invalides et CSRF manquant : aucun envoi
    # ------------------------------------------------------------------
    def test_invalid_recipients_and_missing_csrf_are_blocked(self):
        with mock.patch("faktupro.invoices.send_email") as send_inv, mock.patch(
            "faktupro.quotes.send_email"
        ) as send_quote:
            for bad_email in ("", "   ", "pas-un-email", "client@example.com\nBcc: x@y.com"):
                resp = self._post(
                    self.admin, f"/factures/{self.invoice_sent}/envoyer-email",
                    {"to_email": bad_email}, follow_redirects=True,
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn(
                    "Adresse e-mail invalide. Vérifiez le destinataire.",
                    html.unescape(resp.get_data(as_text=True)),
                )
            resp = self._post(
                self.admin, f"/devis/{self.quote_draft}/envoyer-email",
                {"to_email": "pas-un-email"}, follow_redirects=True,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(send_inv.call_count, 0)
            self.assertEqual(send_quote.call_count, 0)

            resp = self.admin.post(
                f"/factures/{self.invoice_sent}/envoyer-email",
                data={"to_email": "client@example.com"},
            )
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(send_inv.call_count, 0)

    # ------------------------------------------------------------------
    # 5. Isolation entreprise B, anonyme et droits agent
    # ------------------------------------------------------------------
    def test_company_isolation_anonymous_and_agent_permissions(self):
        with mock.patch("faktupro.invoices.send_email") as send_inv, mock.patch(
            "faktupro.quotes.send_email"
        ) as send_quote:
            anonymous = self.app.test_client()
            anonymous.get("/login")
            anonymous.post(
                f"/factures/{self.invoice_sent}/envoyer-email",
                data={
                    "to_email": "client@example.com",
                    "csrf_token": self._session_token(anonymous),
                },
            )
            resp = self._post(
                anonymous, f"/factures/{self.invoice_sent}/envoyer-email",
                {"to_email": "client@example.com"},
            )
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login", resp.headers["Location"])
            self.assertEqual(send_inv.call_count, 0)

            company_b = self._login("adminb@reglano.test")
            for path in (
                f"/factures/{self.invoice_sent}/envoyer-email",
                f"/devis/{self.quote_draft}/envoyer-email",
            ):
                resp = self._post(
                    company_b, path, {"to_email": "pirate@example.com"}
                )
                self.assertEqual(resp.status_code, 404)
            self.assertEqual(send_inv.call_count, 0)
            self.assertEqual(send_quote.call_count, 0)

            agent = self._login("agent@reglano.test")
            detail = agent.get(f"/factures/{self.invoice_sent}")
            self.assertEqual(detail.status_code, 200)
            resp = self._post(
                agent, f"/factures/{self.invoice_sent}/envoyer-email",
                {"to_email": "client@example.com"},
            )
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(send_inv.call_count, 1)
            self.assertEqual(send_inv.call_args.args[0], "client@example.com")

    # ------------------------------------------------------------------
    # 6. Échec SMTP (retour False ou exception) : flash, pas de 500, pas de trace
    # ------------------------------------------------------------------
    def test_smtp_failure_and_exception_flash_error_without_activity_log(self):
        before_status = tuple(
            self._query_one(
                "SELECT status, amount_paid FROM invoices WHERE id = ?", (self.invoice_sent,)
            )
        )
        before_logs = self._activity_count("facture", self.invoice_sent)

        with mock.patch(
            "faktupro.invoices.send_email", side_effect=RuntimeError("SMTP indisponible")
        ) as send:
            resp = self._post(
                self.admin, f"/factures/{self.invoice_sent}/envoyer-email",
                {"to_email": "client@example.com"}, follow_redirects=True,
            )
            self.assertEqual(resp.status_code, 200)
            page = html.unescape(resp.get_data(as_text=True))
            self.assertIn(
                "L'envoi de l'e-mail n'a pas abouti. Vérifiez la configuration SMTP ou réessayez.",
                page,
            )
            self.assertNotIn("SMTP indisponible", page)
            self.assertEqual(send.call_count, 1)

        with mock.patch("faktupro.invoices.send_email", return_value=False) as send:
            resp = self._post(
                self.admin, f"/factures/{self.invoice_sent}/envoyer-email",
                {"to_email": "client@example.com"}, follow_redirects=True,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn(
                "L'envoi de l'e-mail n'a pas abouti. Vérifiez la configuration SMTP ou réessayez.",
                html.unescape(resp.get_data(as_text=True)),
            )
            self.assertEqual(send.call_count, 1)

        after_status = tuple(
            self._query_one(
                "SELECT status, amount_paid FROM invoices WHERE id = ?", (self.invoice_sent,)
            )
        )
        self.assertEqual(before_status, after_status)
        self.assertEqual(before_logs, self._activity_count("facture", self.invoice_sent))

    # ------------------------------------------------------------------
    # 7. Affichage formulaire sur détails et absence sur impressions
    # ------------------------------------------------------------------
    @mock.patch("faktupro.emails.send_email", return_value=False)
    def test_email_form_visibility_on_details_and_absence_on_print(self, _send):
        sent_page = html.unescape(
            self.admin.get(f"/factures/{self.invoice_sent}").get_data(as_text=True)
        )
        for expected in (
            "Envoyer par e-mail au client",
            'name="to_email"',
            'value="client@example.com"',
            f'action="/factures/{self.invoice_sent}/envoyer-email"',
            "Envoyer l'e-mail maintenant",
            "Vérifiez l'adresse e-mail avant d'envoyer.",
        ):
            self.assertIn(expected, sent_page)
        block = re.search(r'<section[^>]*id="envoi-email".*?</section>', sent_page, re.S)
        self.assertIsNotNone(block)
        self.assertNotIn("<script", block.group(0).lower())
        self.assertNotIn("onclick", block.group(0).lower())

        for forbidden_id in (self.invoice_draft, self.invoice_paid):
            page = html.unescape(
                self.admin.get(f"/factures/{forbidden_id}").get_data(as_text=True)
            )
            self.assertNotIn("Envoyer par e-mail au client", page)
            self.assertNotIn('name="to_email"', page)

        quote_page = html.unescape(
            self.admin.get(f"/devis/{self.quote_draft}").get_data(as_text=True)
        )
        self.assertIn("Envoyer par e-mail au client", quote_page)
        self.assertIn(
            f'action="/devis/{self.quote_draft}/envoyer-email"', quote_page
        )
        self.assertIn('value="client@example.com"', quote_page)
        quote_block = re.search(
            r'<section[^>]*id="envoi-email".*?</section>', quote_page, re.S
        )
        self.assertIsNotNone(quote_block)
        self.assertNotIn("<script", quote_block.group(0).lower())
        self.assertNotIn("onclick", quote_block.group(0).lower())

        for print_url in (
            f"/factures/{self.invoice_sent}/impression",
            f"/devis/{self.quote_draft}/impression",
        ):
            resp = self.admin.get(print_url)
            self.assertEqual(resp.status_code, 200)
            printed = html.unescape(resp.get_data(as_text=True))
            self.assertNotIn("Envoyer par e-mail au client", printed)
            self.assertNotIn('name="to_email"', printed)
            self.assertNotIn("envoi-email", printed)

    # ------------------------------------------------------------------
    # 8. Devise étrangère : helpers texte sans FCFA codé en dur
    # ------------------------------------------------------------------
    @mock.patch("faktupro.emails.send_email", return_value=False)
    def test_email_builders_respect_foreign_currency(self, _send):
        invoice = {
            "number": "FAC-EUR-0001", "client_name": "Client Europe",
            "client_company": "", "issue_date": "2026-12-20", "due_date": "2027-01-05",
            "subtotal": 1000, "discount": 0, "tax_rate": 0, "tax_amount": 0,
            "total": 1000, "amount_paid": 0, "currency_code": "EUR",
        }
        _, invoice_body = build_invoice_email(
            invoice,
            [{"description": "Conseil", "quantity": 1, "unit_price": 1000, "line_total": 1000}],
            1000,
            {"company_name": "Reglano SARL", "company_bank": ""},
        )
        self.assertIn("Total TTC : 10,00 €", invoice_body)
        self.assertIn("Reste à régler : 10,00 €", invoice_body)
        self.assertNotIn("FCFA", invoice_body)

        quote = {
            "number": "DEV-EUR-0001", "client_name": "Client Europe",
            "client_company": "", "status": "draft", "issue_date": "2026-12-20",
            "valid_until": None, "subtotal": 2000, "discount": 0, "tax_rate": 0,
            "tax_amount": 0, "total": 2000, "currency_code": "EUR",
        }
        _, quote_body = build_quote_email(
            quote,
            [{"description": "Étude", "quantity": 1, "unit_price": 2000, "line_total": 2000}],
            {"company_name": "Reglano SARL"},
        )
        self.assertIn("Total TTC : 20,00 €", quote_body)
        self.assertNotIn("FCFA", quote_body)


if __name__ == "__main__":
    unittest.main()
