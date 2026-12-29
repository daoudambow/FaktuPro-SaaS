"""Tests rapides des alertes de sécurité et de la page Sécurité de l'entreprise."""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

os.environ["DATABASE_URL"] = ""
os.environ["FAKTUPRO_TEST_DATABASE_URL"] = ""
os.environ["DATABASE_PATH"] = ""
os.environ["SMTP_HOST"] = ""
os.environ["SMTP_PORT"] = "1"


def _noop_load_dotenv(*args, **kwargs):
    return False


try:
    import dotenv

    dotenv.load_dotenv = _noop_load_dotenv
except Exception:  # pragma: no cover - dotenv absent
    pass

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from werkzeug.security import generate_password_hash  # noqa: E402

import faktupro  # noqa: E402
from faktupro import create_app, security_alerts  # noqa: E402
from faktupro.tenancy import create_company_for_user  # noqa: E402

APP_URL = "https://reglano.test"
ALERT_SUBJECT = "Alerte de sécurité Reglano : tentative de connexion bloquée sur votre compte"
ADMIN_A_EMAIL = "admin-a@example.test"
ADMIN_A_PASSWORD = "AdminAPass123"
MEMBER_PASSWORD = "MembrePass123"


class SecurityAlertsTests(unittest.TestCase):
    def setUp(self):
        security_alerts._reset_alert_cache_for_tests()
        self.addCleanup(security_alerts._reset_alert_cache_for_tests)

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "test_security_alerts.sqlite")
        self.backup_dir = os.path.join(self._tmp.name, "backups")

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "DATABASE_URL": "",
                "FAKTUPRO_TEST_DATABASE_URL": "",
                "DATABASE_PATH": self.db_path,
                "SMTP_HOST": "",
                "SMTP_PORT": "1",
                "SMTP_USER": "",
                "SMTP_PASSWORD": "",
                "SMTP_SSL": "0",
                "APP_URL": APP_URL,
                "APP_ENV": "testing",
                "IS_PRODUCTION": "0",
                "REQUIRE_ADMIN_2FA": "0",
                "REQUIRE_SUPERADMIN_2FA": "0",
                "AUTO_BACKUP_ENABLED": "0",
                "ALERT_WEBHOOK_URL": "",
                "SENTRY_DSN": "",
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        self._smtp_patch = mock.patch(
            "smtplib.SMTP",
            side_effect=AssertionError("Aucun appel SMTP direct autorisé"),
        )
        self._smtp_patch.start()
        self.addCleanup(self._smtp_patch.stop)
        self._smtps_patch = mock.patch(
            "smtplib.SMTP_SSL",
            side_effect=AssertionError("Aucun appel SMTP direct autorisé"),
        )
        self._smtps_patch.start()
        self.addCleanup(self._smtps_patch.stop)

        self._mail_patch = mock.patch.object(security_alerts, "send_email", return_value=True)
        self.mail_mock = self._mail_patch.start()
        self.addCleanup(self._mail_patch.stop)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _make_app(self):
        if not hasattr(self, "app"):
            self.app = create_app(
                {
                    "TESTING": True,
                    "DATABASE": self.db_path,
                    "DATABASE_URL": "",
                    "SECRET_KEY": "test-secret-key-not-for-production",
                    "APP_ENV": "testing",
                    "IS_PRODUCTION": False,
                    "WTF_CSRF_ENABLED": True,
                    "BACKUP_DIR": self.backup_dir,
                    "BACKUP_ENCRYPTION_KEY": "cle-de-sauvegarde-de-test-unique",
                    "BACKUP_KEEP": 14,
                    "AUTO_BACKUP_ENABLED": False,
                }
            )
            self.client = self.app.test_client()
        return self.app

    def _db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _query_one(self, sql, params=()):
        with closing(self._db()) as conn:
            return conn.execute(sql, params).fetchone()

    def _token(self, client=None) -> str:
        target = client or self.client
        with target.session_transaction() as sess:
            token = sess.get("_csrf")
            if not token:
                token = secrets.token_urlsafe(32)
                sess["_csrf"] = token
            return token

    def _post(self, path, data=None, client=None, follow_redirects=True, headers=None):
        target = client or self.client
        payload = dict(data or {})
        payload.setdefault("csrf_token", self._token(target))
        return target.post(
            path,
            data=payload,
            follow_redirects=follow_redirects,
            headers=headers or {},
        )

    def _setup_admin(
        self,
        email=ADMIN_A_EMAIL,
        password=ADMIN_A_PASSWORD,
        company_name="Alpha SARL",
        name="Admin Alpha",
        client=None,
    ):
        target = client or self.client
        target.get("/setup")
        resp = self._post(
            "/setup",
            {
                "name": name,
                "email": email,
                "company_name": company_name,
                "country": "Sénégal",
                "base_currency": "XOF",
                "password": password,
                "confirm_password": password,
            },
            client=target,
        )
        self.assertEqual(resp.status_code, 200)
        return resp

    # ------------------------------------------------------------------
    # Alertes de sécurité
    # ------------------------------------------------------------------
    def test_alert_anti_spam_throttles_same_email_and_allows_other_email(self):
        for _ in range(10):
            security_alerts.notify_login_security_alert(
                "login_lockout",
                "victime@example.test",
                {"ip": "203.0.113.10"},
            )
        self.assertEqual(self.mail_mock.call_count, 1)
        recipient, subject, body = self.mail_mock.call_args.args
        self.assertEqual(recipient, "victime@example.test")
        self.assertEqual(subject, ALERT_SUBJECT)
        self.assertIn("203.0.113.10", body)

        security_alerts.notify_login_security_alert(
            "login_lockout",
            "autre@example.test",
            {"ip": "203.0.113.11"},
        )
        self.assertEqual(self.mail_mock.call_count, 2)
        self.assertEqual(self.mail_mock.call_args.args[0], "autre@example.test")

        self.mail_mock.reset_mock()
        security_alerts._reset_alert_cache_for_tests()
        security_alerts.notify_login_security_alert("inconnu", "test@example.test")
        security_alerts.notify_login_security_alert("login_lockout", "pas-un-email")
        security_alerts.notify_login_security_alert("login_lockout", None)
        self.assertEqual(self.mail_mock.call_count, 0)

    def test_alert_swallows_smtp_exception_and_prunes_stale_cache(self):
        stale_key = ("login_lockout", "ancien@example.test")
        security_alerts._last_alert_times[stale_key] = time.time() - (25 * 3600)
        self.mail_mock.side_effect = Exception("SMTP panne")

        result = security_alerts.notify_login_security_alert(
            "login_lockout",
            "  victime@example.test  ",
            {"ip": "203.0.113.8"},
        )
        self.assertFalse(result)
        self.assertEqual(self.mail_mock.call_count, 1)
        self.assertNotIn(stale_key, security_alerts._last_alert_times)
        self.assertIn(("login_lockout", "victime@example.test"), security_alerts._last_alert_times)

        # Un échec SMTP ne doit pas non plus provoquer de boucle de tentatives.
        security_alerts.notify_login_security_alert("login_lockout", "victime@example.test")
        self.assertEqual(self.mail_mock.call_count, 1)

    def test_alert_content_uses_app_url_and_never_leaks_credentials(self):
        self._make_app()
        self._setup_admin()
        with closing(self._db()) as conn:
            conn.executemany(
                "INSERT INTO login_attempts (scope_key) VALUES (?)",
                [("login-mail:" + ADMIN_A_EMAIL,)] * 6,
            )
            conn.commit()

        evil_client = self.app.test_client()
        evil_client.get("/login")
        fake_password = "MotDePasseFactice!42"
        payload = {
            "email": ADMIN_A_EMAIL,
            "password": fake_password,
            "csrf_token": self._token(evil_client),
        }
        cookie = evil_client.get_cookie("faktupro_session")
        self.assertIsNotNone(cookie)
        evil_client.set_cookie("faktupro_session", cookie.value, domain="evil.example")
        resp = evil_client.post(
            "/login",
            data=payload,
            headers={"Host": "evil.example"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 429)
        self.assertIn("Trop de tentatives de connexion", resp.get_data(as_text=True))

        self.mail_mock.assert_called_once()
        recipient, subject, body = self.mail_mock.call_args.args
        self.assertEqual(recipient, ADMIN_A_EMAIL)
        self.assertEqual(subject, ALERT_SUBJECT)
        self.assertIn(f"Accéder à Reglano en toute sécurité : {APP_URL}/login", body)
        self.assertNotIn("evil.example", body)
        self.assertNotIn(fake_password, body)
        self.assertNotIn("MotDePasseFactice", body)
        self.assertIn("changer votre mot de passe", body)
        self.assertIn("2FA", body)
        self.assertIn("Adresse IP d'origine", body)

    def test_login_and_2fa_lockouts_keep_site_working_when_alert_fails(self):
        self._make_app()
        self._setup_admin()
        before = dict(
            self._query_one(
                "SELECT id, email, password_hash, is_active, session_epoch FROM users WHERE email = ?",
                (ADMIN_A_EMAIL,),
            )
        )
        self.mail_mock.side_effect = Exception("SMTP panne")

        client = self.app.test_client()
        client.get("/login")
        statuses = []
        last = None
        for _ in range(7):
            last = self._post(
                "/login",
                {"email": ADMIN_A_EMAIL, "password": "MauvaisMotDePasse!42"},
                client=client,
                follow_redirects=False,
            )
            statuses.append(last.status_code)
            self.assertNotEqual(last.status_code, 500)
            if last.status_code == 429:
                break
        self.assertEqual(len(statuses), 7)
        self.assertEqual(statuses[-1], 429)
        self.assertIn("Trop de tentatives de connexion", last.get_data(as_text=True))
        self.assertEqual(self.mail_mock.call_count, 1)

        after = dict(
            self._query_one(
                "SELECT id, email, password_hash, is_active, session_epoch FROM users WHERE email = ?",
                (ADMIN_A_EMAIL,),
            )
        )
        self.assertEqual(after, before)

        # Même garantie sur le verrouillage de la vérification 2FA.
        security_alerts._reset_alert_cache_for_tests()
        self.mail_mock.reset_mock()
        with closing(self._db()) as conn:
            conn.execute("DELETE FROM login_attempts")
            conn.execute(
                "UPDATE users SET totp_enabled = 1 WHERE LOWER(email) = ?",
                (ADMIN_A_EMAIL,),
            )
            conn.commit()
        user = self._query_one("SELECT id FROM users WHERE LOWER(email) = ?", (ADMIN_A_EMAIL,))
        self.assertIsNotNone(user)

        client_2fa = self.app.test_client()
        client_2fa.get("/login")
        resp = self._post(
            "/login",
            {"email": ADMIN_A_EMAIL, "password": ADMIN_A_PASSWORD},
            client=client_2fa,
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/2fa", resp.headers.get("Location", ""))

        with closing(self._db()) as conn:
            conn.executemany(
                "INSERT INTO login_attempts (scope_key) VALUES (?)",
                [(f"2fa-user:{user['id']}",)] * 6,
            )
            conn.commit()

        submitted_code = "654321"
        resp = self._post(
            "/login/2fa",
            {"code": submitted_code},
            client=client_2fa,
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 429)
        self.assertIn("Trop de tentatives de vérification", resp.get_data(as_text=True))
        self.mail_mock.assert_called_once()
        recipient, subject, body = self.mail_mock.call_args.args
        self.assertEqual(recipient, ADMIN_A_EMAIL)
        self.assertEqual(subject, ALERT_SUBJECT)
        self.assertNotIn(submitted_code, body)
        self.assertIn(f"{APP_URL}/login", body)

    # ------------------------------------------------------------------
    # Page privée Sécurité de l'entreprise
    # ------------------------------------------------------------------
    def test_company_security_page_permissions_and_isolation(self):
        self._make_app()
        self._setup_admin()
        cid_a = self._query_one("SELECT id FROM companies WHERE name = 'Alpha SARL'")["id"]
        member_hash = generate_password_hash(MEMBER_PASSWORD)

        with closing(self._db()) as conn:
            conn.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, is_superadmin, email_verified_at) "
                "VALUES (?, ?, ?, 'agent', 1, 0, datetime('now'))",
                ("Agent Alpha", "agent-a@example.test", member_hash),
            )
            agent_a_id = conn.execute("SELECT id FROM users WHERE email = 'agent-a@example.test'").fetchone()["id"]
            conn.execute(
                "INSERT INTO memberships (company_id, user_id, role, is_active) VALUES (?, ?, 'agent', 1)",
                (cid_a, agent_a_id),
            )
            conn.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, is_superadmin, email_verified_at) "
                "VALUES (?, ?, ?, 'agent', 1, 0, datetime('now'))",
                ("Inactif Alpha", "inactif-a@example.test", member_hash),
            )
            inactive_id = conn.execute(
                "SELECT id FROM users WHERE email = 'inactif-a@example.test'"
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO memberships (company_id, user_id, role, is_active) VALUES (?, ?, 'agent', 0)",
                (cid_a, inactive_id),
            )

            conn.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, is_superadmin, email_verified_at) "
                "VALUES (?, ?, ?, 'admin', 1, 0, datetime('now'))",
                ("Admin Beta", "admin-b@example.test", member_hash),
            )
            admin_b_id = conn.execute("SELECT id FROM users WHERE email = 'admin-b@example.test'").fetchone()["id"]
            cid_b = create_company_for_user(conn, admin_b_id, "Beta SARL", "XOF", "", "", "professional", 14)
            conn.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, is_superadmin, email_verified_at) "
                "VALUES (?, ?, ?, 'agent', 1, 0, datetime('now'))",
                ("Agent Beta", "agent-b@example.test", member_hash),
            )
            agent_b_id = conn.execute("SELECT id FROM users WHERE email = 'agent-b@example.test'").fetchone()["id"]
            conn.execute(
                "INSERT INTO memberships (company_id, user_id, role, is_active) VALUES (?, ?, 'agent', 1)",
                (cid_b, agent_b_id),
            )
            conn.executemany(
                "INSERT INTO login_attempts (scope_key, attempted_at) VALUES (?, ?)",
                [
                    ("login-mail:" + ADMIN_A_EMAIL, "2026-12-29 09:00:00"),
                    ("login-mail:agent-a@example.test", "2026-12-29 09:05:00"),
                    ("login-mail:inactif-a@example.test", "2026-12-29 09:10:00"),
                    ("login-mail:admin-b@example.test", "2026-12-29 09:15:00"),
                    ("login-mail:agent-b@example.test", "2026-12-29 09:20:00"),
                    ("login-ip:203.0.113.55", "2026-12-29 09:25:00"),
                    ("login-mail:inconnu@autre.test", "2026-12-29 09:30:00"),
                ],
            )
            conn.commit()

        # Administrateur de l'entreprise A.
        resp = self.client.get("/securite-entreprise")
        self.assertEqual(resp.status_code, 200)
        html_a = resp.get_data(as_text=True)
        self.assertIn("Protection de votre espace", html_a)
        self.assertIn("Mots de passe protégés", html_a)
        self.assertIn("2FA", html_a)
        self.assertIn("strictement séparées", html_a)
        self.assertIn(ADMIN_A_EMAIL, html_a)
        self.assertIn("agent-a@example.test", html_a)
        self.assertIn("Tentative échouée", html_a)
        self.assertIn("Erreur de mot de passe", html_a)
        self.assertIn('href="/securite-entreprise"', html_a)
        for forbidden in (
            "inactif-a@example.test",
            "admin-b@example.test",
            "agent-b@example.test",
            "inconnu@autre.test",
            "203.0.113.55",
            "Beta SARL",
        ):
            self.assertNotIn(forbidden, html_a)
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html_a, re.IGNORECASE))
        self.assertNotIn(" style=", html_a.lower())
        self.assertNotIn(" onclick=", html_a.lower())

        # Un agent non-admin reçoit 403 et ne voit pas le lien de menu.
        agent_client = self.app.test_client()
        agent_client.get("/login")
        resp = self._post(
            "/login",
            {"email": "agent-a@example.test", "password": MEMBER_PASSWORD},
            client=agent_client,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(agent_client.get("/securite-entreprise").status_code, 403)
        dashboard_html = agent_client.get("/dashboard").get_data(as_text=True)
        self.assertNotIn('href="/securite-entreprise"', dashboard_html)

        # Un anonyme est redirigé vers /login.
        anon_client = self.app.test_client()
        resp = anon_client.get("/securite-entreprise")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers.get("Location", ""))

        # L'admin de l'entreprise B ne voit rien des membres de A.
        admin_b_client = self.app.test_client()
        admin_b_client.get("/login")
        resp = self._post(
            "/login",
            {"email": "admin-b@example.test", "password": MEMBER_PASSWORD},
            client=admin_b_client,
        )
        self.assertEqual(resp.status_code, 200)
        # La connexion réussie efface les échecs du compte ; on en ajoute un après coup.
        with closing(self._db()) as conn:
            conn.execute(
                "INSERT INTO login_attempts (scope_key, attempted_at) VALUES (?, ?)",
                ("login-mail:admin-b@example.test", "2026-12-29 09:40:00"),
            )
            conn.commit()
        resp = admin_b_client.get("/securite-entreprise")
        self.assertEqual(resp.status_code, 200)
        html_b = resp.get_data(as_text=True)
        self.assertIn("admin-b@example.test", html_b)
        self.assertIn("agent-b@example.test", html_b)
        for forbidden in (
            ADMIN_A_EMAIL,
            "agent-a@example.test",
            "inactif-a@example.test",
            "inconnu@autre.test",
            "203.0.113.55",
            "Alpha SARL",
        ):
            self.assertNotIn(forbidden, html_b)

        template_source = (ROOT / "faktupro" / "templates" / "admin" / "security.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("<script", template_source.lower())
        self.assertNotIn("style=", template_source.lower())
        self.assertNotIn("onclick", template_source.lower())

    # ------------------------------------------------------------------
    # Isolation de l'environnement de test
    # ------------------------------------------------------------------
    def test_test_database_stays_in_tempdir_and_dotenv_is_never_loaded(self):
        self._make_app()
        self.assertEqual(os.environ.get("DATABASE_URL"), "")
        self.assertEqual(os.environ.get("FAKTUPRO_TEST_DATABASE_URL"), "")
        self.assertEqual(self.app.config.get("DATABASE_URL"), "")
        self.assertEqual(os.path.abspath(self.app.config["DATABASE"]), os.path.abspath(self.db_path))
        self.assertEqual(
            os.path.commonpath([os.path.abspath(self.db_path), os.path.abspath(self._tmp.name)]),
            os.path.abspath(self._tmp.name),
        )
        self.assertIs(faktupro.load_dotenv, _noop_load_dotenv)
        self._setup_admin()
        self.assertTrue(os.path.isfile(self.db_path))
        self.assertEqual(
            self._query_one("SELECT COUNT(*) AS n FROM users WHERE email = ?", (ADMIN_A_EMAIL,))["n"],
            1,
        )


if __name__ == "__main__":
    unittest.main()
