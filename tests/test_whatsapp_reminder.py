"""Tests du lot « Relance WhatsApp préparée (envoi manuel par l'utilisateur) »."""
from __future__ import annotations

import html
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

os.environ["DATABASE_URL"] = ""
os.environ["FAKTUPRO_TEST_DATABASE_URL"] = ""
try:
    import dotenv

    dotenv.load_dotenv = lambda *args, **kwargs: False
except Exception:  # pragma: no cover - dotenv absent
    pass

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from faktupro import create_app  # noqa: E402
from faktupro.utils import (  # noqa: E402
    build_whatsapp_url,
    format_money,
    normalize_whatsapp_phone,
)


class WhatsAppReminderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls._tmp.name, "test_whatsapp.sqlite")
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
        cls.client = cls.app.test_client()
        cls.today = date.today()
        cls.today_iso = cls.today.isoformat()
        cls.due_iso = (cls.today + timedelta(days=10)).isoformat()
        cls.client.get("/setup")
        with cls.client.session_transaction() as sess:
            token = sess.get("_csrf") or secrets.token_urlsafe(32)
            sess["_csrf"] = token
        resp = cls.client.post(
            "/setup",
            data={
                "name": "Awa Ndiaye",
                "email": "admin@faktupro.test",
                "company_name": "Mon Entreprise",
                "country": "Sénégal",
                "base_currency": "XOF",
                "password": "AdminPass123",
                "confirm_password": "AdminPass123",
                "csrf_token": token,
            },
            follow_redirects=False,
        )
        if resp.status_code not in (302, 303):
            raise AssertionError(f"Échec du setup de test : {resp.status_code}")
        conn = sqlite3.connect(cls.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT id FROM companies WHERE name = 'Mon Entreprise' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                raise AssertionError("Entreprise de test non créée")
            cls.primary_company_id = row["id"]
        finally:
            conn.close()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def token(self) -> str:
        with self.client.session_transaction() as sess:
            token = sess.get("_csrf")
            if not token:
                token = secrets.token_urlsafe(32)
                sess["_csrf"] = token
            return token

    def get(self, path, **kwargs):
        return self.client.get(path, **kwargs)

    def post(self, path, data=None, follow_redirects=False):
        payload = dict(data or {})
        payload.setdefault("csrf_token", self.token())
        return self.client.post(path, data=payload, follow_redirects=follow_redirects)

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

    def create_client(self, name="Client WA", phone="77 123 45 67", company=""):
        resp = self.post(
            "/clients/nouveau",
            {
                "name": name,
                "company": company,
                "email": "",
                "phone": phone,
                "address": "",
                "city": "",
                "ninea": "",
                "notes": "",
            },
        )
        self.assertEqual(resp.status_code, 302)
        row = self.query_one(
            "SELECT id FROM clients WHERE name = ? ORDER BY id DESC LIMIT 1", (name,)
        )
        self.assertIsNotNone(row)
        return row["id"]

    def create_invoice(
        self,
        client_id,
        *,
        unit_price="100000",
        currency_code="XOF",
        due_date=None,
        description="Prestation",
    ):
        resp = self.post(
            "/factures/nouvelle",
            {
                "client_id": str(client_id),
                "issue_date": self.today_iso,
                "due_date": due_date or self.due_iso,
                "notes": "",
                "discount": "0",
                "tax_rate": "0",
                "currency_code": currency_code,
                "product_id": [""],
                "description": [description],
                "quantity": ["1"],
                "unit_price": [str(unit_price)],
            },
        )
        self.assertEqual(resp.status_code, 302)
        invoice = self.query_one("SELECT * FROM invoices ORDER BY id DESC LIMIT 1")
        self.assertIsNotNone(invoice)
        return invoice

    def validate_invoice(self, invoice_id):
        resp = self.post(f"/factures/{invoice_id}/valider")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (invoice_id,))["status"],
            "sent",
        )

    def pay_invoice(self, invoice_id, amount, reference="PAIEMENT-WA"):
        resp = self.post(
            f"/factures/{invoice_id}/paiements",
            {
                "amount": str(amount),
                "method": "Espèces",
                "reference": reference,
                "paid_at": self.today_iso,
                "idempotency_key": secrets.token_urlsafe(24),
            },
        )
        self.assertEqual(resp.status_code, 302)
        return resp

    def detail_page(self, invoice_id) -> str:
        resp = self.get(f"/factures/{invoice_id}")
        self.assertEqual(resp.status_code, 200)
        return html.unescape(resp.get_data(as_text=True))

    def extract_whatsapp_link(self, page: str) -> str:
        match = re.search(r'href="(https://wa\.me/[^"]+)"', page)
        self.assertIsNotNone(match, "Lien WhatsApp absent de la page détail")
        return html.unescape(match.group(1))

    def extract_textarea_text(self, page: str) -> str:
        match = re.search(
            r'<textarea[^>]*id="wa_reminder_text"[^>]*>(.*?)</textarea>', page, re.S
        )
        self.assertIsNotNone(match, "Zone de texte de relance absente")
        return html.unescape(match.group(1))

    # ------------------------------------------------------------------
    # 1. Facture envoyée + téléphone local : lien et message
    # ------------------------------------------------------------------
    def test_sent_invoice_with_local_phone_builds_wa_link_and_message(self):
        client_id = self.create_client("Client WA", phone="77 123 45 67")
        invoice = self.create_invoice(client_id, unit_price="100000")
        self.validate_invoice(invoice["id"])
        invoice = self.query_one("SELECT * FROM invoices WHERE id = ?", (invoice["id"],))
        page = self.detail_page(invoice["id"])

        self.assertIn("Relance WhatsApp (envoi manuel)", page)
        self.assertIn(
            "WhatsApp s'ouvre avec le message prêt : vérifiez-le puis cliquez sur Envoyer dans WhatsApp.",
            page,
        )
        self.assertIn("Texte à copier manuellement si vous préférez", page)
        link = self.extract_whatsapp_link(page)
        self.assertTrue(link.startswith("https://wa.me/221771234567?text="), link)
        query = parse_qs(urlparse(link).query)
        self.assertIn("text", query)
        text = unquote(query["text"][0])
        self.assertEqual(text, self.extract_textarea_text(page))

        total = format_money(100000, "XOF")
        zero = format_money(0, "XOF")
        self.assertIn("Bonjour Client WA", text)
        self.assertIn(f"notre facture n° {invoice['number']}", text)
        self.assertIn(f"- Montant total : {total}", text)
        self.assertIn(f"- Déjà réglé : {zero}", text)
        self.assertIn(f"- Reste à régler : {total}", text)
        self.assertIn("Cordialement,", text)
        self.assertIn("Mon Entreprise", text)

    # ------------------------------------------------------------------
    # 2. Facture partiellement payée : montants exacts
    # ------------------------------------------------------------------
    def test_partial_invoice_message_shows_paid_and_remaining_amounts(self):
        client_id = self.create_client("Client Partiel", phone="77 123 45 67")
        invoice = self.create_invoice(client_id, unit_price="100000")
        self.validate_invoice(invoice["id"])
        self.pay_invoice(invoice["id"], "40000")
        row = self.query_one(
            "SELECT status, amount_paid FROM invoices WHERE id = ?", (invoice["id"],)
        )
        self.assertEqual((row["status"], row["amount_paid"]), ("partial", 40000))

        page = self.detail_page(invoice["id"])
        link = self.extract_whatsapp_link(page)
        self.assertTrue(link.startswith("https://wa.me/221771234567?text="), link)
        text = unquote(parse_qs(urlparse(link).query)["text"][0])
        self.assertEqual(text, self.extract_textarea_text(page))
        self.assertIn("- Montant total : 100 000 FCFA", text)
        self.assertIn("- Déjà réglé : 40 000 FCFA", text)
        self.assertIn("- Reste à régler : 60 000 FCFA", text)
        self.assertNotIn("- Reste à régler : 100 000 FCFA", text)

    # ------------------------------------------------------------------
    # 3. Factures paid / draft / cancelled : aucun bloc WhatsApp
    # ------------------------------------------------------------------
    def test_paid_draft_and_cancelled_invoices_hide_whatsapp_block(self):
        client_id = self.create_client("Client Statuts", phone="77 123 45 67")

        draft = self.create_invoice(client_id)
        draft_page = self.detail_page(draft["id"])
        for forbidden in (
            "Relancer par WhatsApp",
            "Texte à copier manuellement",
            "wa_reminder",
            "wa.me/",
        ):
            self.assertNotIn(forbidden, draft_page)

        paid = self.create_invoice(client_id)
        self.validate_invoice(paid["id"])
        self.pay_invoice(paid["id"], "100000", reference="SOLDE-WA")
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (paid["id"],))["status"],
            "paid",
        )
        paid_page = self.detail_page(paid["id"])
        for forbidden in (
            "Relancer par WhatsApp",
            "Texte à copier manuellement",
            "wa_reminder",
            "wa.me/",
        ):
            self.assertNotIn(forbidden, paid_page)

        cancelled = self.create_invoice(client_id)
        self.validate_invoice(cancelled["id"])
        cancel_resp = self.post(f"/factures/{cancelled['id']}/annuler")
        self.assertEqual(cancel_resp.status_code, 302)
        self.assertEqual(
            self.query_one("SELECT status FROM invoices WHERE id = ?", (cancelled["id"],))["status"],
            "cancelled",
        )
        cancelled_page = self.detail_page(cancelled["id"])
        for forbidden in (
            "Relancer par WhatsApp",
            "Texte à copier manuellement",
            "wa_reminder",
            "wa.me/",
        ):
            self.assertNotIn(forbidden, cancelled_page)

    # ------------------------------------------------------------------
    # 4. Normalisation téléphone (unitaire)
    # ------------------------------------------------------------------
    def test_phone_normalization_rules(self):
        cases = {
            "+221 77 123 45 67": "221771234567",
            "77-123-45-67": "221771234567",
            "77 123 45 67": "221771234567",
            "00221 33 800 00 00": "221338000000",
            "33 800 00 00": "221338000000",
            "+33 6 12 34 56 78": "33612345678",
            "(+221) 77.123.45.67": "221771234567",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_whatsapp_phone(raw), expected)

        for invalid in ("", "   ", None, "12", "appeler le patron", "77 12 34", "abc+22177"):
            with self.subTest(raw=invalid):
                self.assertIsNone(normalize_whatsapp_phone(invalid))

        for invalid_phone in ("", None, "appeler le patron"):
            generic = build_whatsapp_url(invalid_phone, "Bonjour ? & test")
            self.assertTrue(generic.startswith("https://wa.me/?text="), generic)
            self.assertEqual(
                unquote(parse_qs(urlparse(generic).query)["text"][0]),
                "Bonjour ? & test",
            )
        targeted = build_whatsapp_url("+221 77 123 45 67", "Bonjour ? & test")
        self.assertEqual(
            unquote(targeted.split("?text=", 1)[1]),
            "Bonjour ? & test",
        )

    # ------------------------------------------------------------------
    # 4bis. Repli générique si numéro vide ou invalide (HTTP)
    # ------------------------------------------------------------------
    def test_missing_or_invalid_phone_falls_back_to_generic_wa_link(self):
        client_id = self.create_client("Client Téléphone Bizarre", phone="appeler le patron")
        invoice = self.create_invoice(client_id)
        self.validate_invoice(invoice["id"])
        page = self.detail_page(invoice["id"])
        link = self.extract_whatsapp_link(page)
        self.assertTrue(link.startswith("https://wa.me/?text="), link)
        self.assertNotRegex(link, r"https://wa\.me/\d")
        self.assertIn(
            "Numéro du client non détecté : vous choisirez le destinataire dans WhatsApp.",
            page,
        )
        text = unquote(parse_qs(urlparse(link).query)["text"][0])
        self.assertIn(f"notre facture n° {invoice['number']}", text)

    # ------------------------------------------------------------------
    # 5. Devise étrangère : montants dans la devise de la facture
    # ------------------------------------------------------------------
    def test_foreign_currency_invoice_uses_its_own_currency(self):
        resp = self.post("/admin/devises", {"currency_code": "EUR", "rate_to_base": "655.957"})
        self.assertEqual(resp.status_code, 302)
        client_id = self.create_client("Client Europe", phone="+33 6 12 34 56 78")
        invoice = self.create_invoice(client_id, unit_price="10.00", currency_code="EUR")
        self.assertEqual(invoice["currency_code"], "EUR")
        self.validate_invoice(invoice["id"])

        page = self.detail_page(invoice["id"])
        link = self.extract_whatsapp_link(page)
        self.assertTrue(link.startswith("https://wa.me/33612345678?text="), link)
        text = unquote(parse_qs(urlparse(link).query)["text"][0])
        self.assertEqual(text, self.extract_textarea_text(page))
        self.assertIn("- Montant total : 10,00 €", text)
        self.assertIn("- Déjà réglé : 0,00 €", text)
        self.assertIn("- Reste à régler : 10,00 €", text)
        self.assertNotIn("FCFA", text)

    # ------------------------------------------------------------------
    # 6. Sécurité, absence d'effet et absence de script inline
    # ------------------------------------------------------------------
    def test_get_page_has_no_db_side_effect_and_no_inline_script_or_onclick(self):
        client_id = self.create_client("Client Sécurité", phone="77 123 45 67")
        invoice = self.create_invoice(client_id)
        self.validate_invoice(invoice["id"])

        def snapshot():
            return {
                "invoices": [
                    tuple(row) for row in self.query_all("SELECT * FROM invoices ORDER BY id")
                ],
                "payments": [
                    tuple(row) for row in self.query_all("SELECT * FROM payments ORDER BY id")
                ],
                "reminders": [
                    tuple(row)
                    for row in self.query_all(
                        "SELECT * FROM reminders ORDER BY invoice_id, step"
                    )
                ],
            }

        before = snapshot()
        page = self.detail_page(invoice["id"])
        after = snapshot()
        self.assertEqual(before, after)
        self.assertEqual(after["reminders"], [])
        self.assertNotIn("onclick=", page)
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page))

        block_match = re.search(
            r'<section[^>]*id="relance-whatsapp".*?</section>', page, re.S
        )
        self.assertIsNotNone(block_match)
        block = block_match.group(0)
        self.assertNotIn("onclick", block)
        self.assertNotIn("<script", block)
        self.assertNotIn("<form", block)
        self.assertIn("<textarea", block)
        self.assertIn("readonly", block)
        self.assertIn('target="_blank"', block)
        self.assertIn('rel="noopener noreferrer"', block)
        self.assertIn('<a class="btn btn-primary" href="https://wa.me/221771234567?text=', block)

        # La page d'impression / PDF ne contient ni bouton ni texte de relance.
        print_resp = self.get(f"/factures/{invoice['id']}/impression")
        self.assertEqual(print_resp.status_code, 200)
        printed = html.unescape(print_resp.get_data(as_text=True))
        self.assertNotIn("Relancer par WhatsApp", printed)
        self.assertNotIn("Texte à copier manuellement", printed)
        self.assertNotIn("wa.me", printed)
        self.assertNotIn("wa_reminder", printed)
        self.assertEqual(before, snapshot())

    # ------------------------------------------------------------------
    # 6bis. Isolation multi-entreprises
    # ------------------------------------------------------------------
    def test_other_company_cannot_open_invoice_with_reminder(self):
        client_id = self.create_client("Client Isolation", phone="77 123 45 67")
        invoice = self.create_invoice(client_id)
        self.validate_invoice(invoice["id"])

        resp = self.post(
            "/entreprises/nouvelle",
            {
                "name": "Autre SARL",
                "legal_form": "SARL",
                "country": "Côte d'Ivoire",
                "base_currency": "XOF",
            },
        )
        self.assertEqual(resp.status_code, 302)
        with self.client.session_transaction() as sess:
            self.assertNotEqual(sess.get("company_id"), invoice["company_id"])

        resp = self.get(f"/factures/{invoice['id']}")
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn("Relancer par WhatsApp", resp.get_data(as_text=True))

        # Restaure l'entreprise active pour les tests suivants (client partagé).
        resp = self.post(f"/entreprises/{self.primary_company_id}/selectionner")
        self.assertEqual(resp.status_code, 302)


if __name__ == "__main__":
    unittest.main()
