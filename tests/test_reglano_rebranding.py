"""Tests ciblés du rebranding Reglano : expéditeur, hôtes/CSRF, SEO et pages légales."""
from __future__ import annotations

import os
import re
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

from faktupro import create_app  # noqa: E402
from faktupro.emails import OFFICIAL_MAIL_FROM, get_mail_from, send_email  # noqa: E402

OLD_HOST = "faktupro." + "watextelecom." + "com"


class ReglanoRebrandingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_reglano.sqlite")
        self.backup_dir = os.path.join(self._tmp.name, "backups")
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "DATABASE_URL": "",
                "FAKTUPRO_TEST_DATABASE_URL": "",
                "DATABASE_PATH": self.db_path,
                "APP_URL": "https://reglano.com",
                "SMTP_HOST": "",
                "SMTP_STARTTLS": "0",
                "SMTP_SSL": "0",
                "MAIL_FROM_REGALNO": "contact@reglano.com",
                "MAIL_FROM": "contact@watextelecom.com",
                "ALLOWED_HOSTS": "reglano.com,www.reglano.com",
            },
            clear=False,
        )
        self._env_patch.start()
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
                "AUTO_BACKUP_ENABLED": False,
                "ALLOWED_HOSTS": ("reglano.com", "www.reglano.com"),
                "ENFORCE_HOST_CHECKS": False,
            }
        )
        self.client = self.app.test_client()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _set_mail_env(self, reglano=None, fallback=None):
        if reglano is None:
            os.environ.pop("MAIL_FROM_REGALNO", None)
        else:
            os.environ["MAIL_FROM_REGALNO"] = reglano
        if fallback is None:
            os.environ.pop("MAIL_FROM", None)
        else:
            os.environ["MAIL_FROM"] = fallback

    def _setup_admin(self):
        self.client.get("/setup")
        with self.client.session_transaction() as sess:
            token = sess.get("_csrf")
            if not token:
                token = "csrf-setup-reglano"
                sess["_csrf"] = token
        resp = self.client.post(
            "/setup",
            data={
                "name": "Awa Ndiaye",
                "email": "admin@reglano.test",
                "company_name": "Mon Entreprise",
                "country": "Sénégal",
                "base_currency": "XOF",
                "password": "AdminPass123",
                "confirm_password": "AdminPass123",
                "csrf_token": token,
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

    def _login_token(self, client, base_url="https://reglano.com"):
        page = client.get("/login", base_url=base_url)
        self.assertEqual(page.status_code, 200)
        match = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True))
        self.assertIsNotNone(match)
        return match.group(1)

    # ------------------------------------------------------------------
    # Expéditeur des e-mails
    # ------------------------------------------------------------------
    def test_get_mail_from_priority(self):
        self._set_mail_env("contact@reglano.com", "contact@watextelecom.com")
        self.assertEqual(get_mail_from(), "contact@reglano.com")

        self._set_mail_env("expediteur@reglano.com", "contact@watextelecom.com")
        self.assertEqual(get_mail_from(), "expediteur@reglano.com")

        self._set_mail_env(None, "contact@watextelecom.com")
        self.assertEqual(get_mail_from(), "contact@watextelecom.com")

        self._set_mail_env("", "contact@watextelecom.com")
        self.assertEqual(get_mail_from(), "contact@watextelecom.com")

        self._set_mail_env("   ", "contact@watextelecom.com")
        self.assertEqual(get_mail_from(), "contact@watextelecom.com")

        self._set_mail_env(None, None)
        self.assertEqual(get_mail_from(), OFFICIAL_MAIL_FROM)
        self.assertEqual(OFFICIAL_MAIL_FROM, "contact@reglano.com")

    def test_get_mail_from_reads_app_config_without_env(self):
        self._set_mail_env(None, None)
        self.app.config["MAIL_FROM_REGALNO"] = "config@reglano.com"
        try:
            with self.app.app_context():
                self.assertEqual(get_mail_from(), "config@reglano.com")
                self.assertEqual(get_mail_from(self.app), "config@reglano.com")
        finally:
            self.app.config.pop("MAIL_FROM_REGALNO", None)

    def test_send_email_uses_mail_from_reglano_then_fallback_then_default(self):
        os.environ.update(
            {
                "SMTP_HOST": "smtp.example.test",
                "SMTP_PORT": "2525",
                "SMTP_USER": "",
                "SMTP_PASSWORD": "",
                "SMTP_STARTTLS": "0",
                "SMTP_SSL": "0",
            }
        )

        def send_and_get_from(reglano, fallback):
            self._set_mail_env(reglano, fallback)
            smtp_instance = mock.MagicMock()
            smtp_cls = mock.MagicMock()
            smtp_cls.return_value.__enter__.return_value = smtp_instance
            with self.app.app_context(), mock.patch("faktupro.emails.smtplib.SMTP", smtp_cls):
                ok = send_email("destinataire@example.test", "Sujet Reglano", "Corps du message")
            self.assertTrue(ok)
            message = smtp_instance.send_message.call_args[0][0]
            return message["From"]

        self.assertEqual(
            send_and_get_from("contact@reglano.com", "contact@watextelecom.com"),
            "contact@reglano.com",
        )
        self.assertEqual(
            send_and_get_from(None, "contact@watextelecom.com"),
            "contact@watextelecom.com",
        )
        self.assertEqual(
            send_and_get_from("", "contact@watextelecom.com"),
            "contact@watextelecom.com",
        )
        self.assertEqual(send_and_get_from(None, None), "contact@reglano.com")

    # ------------------------------------------------------------------
    # Hôtes, Origin, Referer et CSRF
    # ------------------------------------------------------------------
    def test_host_checks_allow_reglano_and_keep_health_accessible(self):
        self._setup_admin()
        self.assertEqual(self.app.config["ALLOWED_HOSTS"], ("reglano.com", "www.reglano.com"))
        self.app.config["ENFORCE_HOST_CHECKS"] = True

        for host in ("reglano.com", "www.reglano.com"):
            resp = self.client.get("/conditions-utilisation", headers={"Host": host})
            self.assertEqual(resp.status_code, 200, host)
            self.assertIn("contact@reglano.com", resp.get_data(as_text=True))
            self.assertNotIn("contact@watextelecom.com", resp.get_data(as_text=True))

        for host in ("pirate.invalid", OLD_HOST):
            resp = self.client.get("/conditions-utilisation", headers={"Host": host})
            self.assertEqual(resp.status_code, 400, host)

        health = self.client.get("/sante", headers={"Host": "pirate.invalid"})
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.get_json(), {"status": "ok", "database": "ok"})
        self.client.application.config["ENFORCE_HOST_CHECKS"] = False

    def test_origin_referer_and_csrf_on_reglano(self):
        self._setup_admin()
        self.app.config["ENFORCE_HOST_CHECKS"] = True
        client = self.app.test_client()
        token = self._login_token(client)
        base = "https://reglano.com"
        payload = {
            "email": "admin@reglano.test",
            "password": "MauvaisMotDePasse123",
            "csrf_token": token,
        }

        for kwargs in (
            {"headers": {"Origin": "https://evil.example"}},
            {"headers": {"Referer": "https://evil.example/page"}},
            {"headers": {"Origin": "https://reglano.com.evil.example"}},
            {"headers": {"Origin": "https://reglano.com@evil.example"}},
        ):
            resp = client.post("/login", data=payload, base_url=base, **kwargs)
            self.assertEqual(resp.status_code, 400, kwargs)

        for origin in ("https://reglano.com", "https://www.reglano.com"):
            resp = client.post("/login", data=payload, base_url=base, headers={"Origin": origin})
            self.assertNotEqual(resp.status_code, 400, origin)

        referer = client.post(
            "/login",
            data=payload,
            base_url=base,
            headers={"Referer": "https://reglano.com/login"},
        )
        self.assertNotEqual(referer.status_code, 400)

        bad_token = dict(payload, csrf_token="jeton-invalide")
        resp = client.post(
            "/login",
            data=bad_token,
            base_url=base,
            headers={"Origin": "https://reglano.com"},
        )
        self.assertEqual(resp.status_code, 400)

        resp = client.post(
            "/login",
            data=payload,
            base_url=base,
            headers={"Host": OLD_HOST, "Origin": "https://reglano.com"},
        )
        self.assertEqual(resp.status_code, 400)
        self.app.config["ENFORCE_HOST_CHECKS"] = False

    # ------------------------------------------------------------------
    # Pages légales, canonical et SEO
    # ------------------------------------------------------------------
    def test_legal_pages_email_canonical_and_seo_routes(self):
        self._setup_admin()
        expected_canonical = {
            "/conditions-utilisation": "https://reglano.com/conditions-utilisation",
            "/confidentialite": "https://reglano.com/confidentialite",
            "/dpa": "https://reglano.com/dpa",
        }
        for path, canonical in expected_canonical.items():
            resp = self.client.get(path, headers={"Host": "pirate.invalid"})
            self.assertEqual(resp.status_code, 200, path)
            html = resp.get_data(as_text=True)
            self.assertIn('rel="canonical"', html)
            self.assertIn(f'href="{canonical}"', html)
            self.assertNotIn("pirate.invalid", html)
            self.assertIn("contact@reglano.com", html)
            self.assertNotIn("contact@watextelecom.com", html)

        robots = self.client.get("/robots.txt", headers={"Host": "pirate.invalid"})
        self.assertEqual(robots.status_code, 200)
        self.assertIn("text/plain", robots.headers["Content-Type"])
        robots_text = robots.get_data(as_text=True)
        self.assertIn("Sitemap: https://reglano.com/sitemap.xml", robots_text)
        self.assertIn("contact@reglano.com", robots_text)
        self.assertNotIn("pirate.invalid", robots_text)
        self.assertNotIn(OLD_HOST, robots_text)

        sitemap = self.client.get("/sitemap.xml", headers={"Host": "pirate.invalid"})
        self.assertEqual(sitemap.status_code, 200)
        self.assertIn("xml", sitemap.headers["Content-Type"])
        sitemap_text = sitemap.get_data(as_text=True)
        self.assertIn("<loc>https://reglano.com/</loc>", sitemap_text)
        self.assertIn("contact@reglano.com", sitemap_text)
        self.assertNotIn("pirate.invalid", sitemap_text)
        self.assertNotIn(OLD_HOST, sitemap_text)


if __name__ == "__main__":
    unittest.main()
