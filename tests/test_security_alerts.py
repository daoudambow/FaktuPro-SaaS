"""Tests rapides des alertes de sécurité et de la page Sécurité de mon entreprise."""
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
from faktupro import create_app, monitoring, security_alerts  # noqa: E402
from faktupro import db as faktupro_db  # noqa: E402
from faktupro.tenancy import create_company_for_user  # noqa: E402

APP_URL = "https://reglano.test"
LOGIN_LOCKOUT_SUBJECT = "Sécurité Reglano : plusieurs tentatives de connexion ont été bloquées"
PASSWORD = "TestPass123!"
PASSWORD_HASH = generate_password_hash(PASSWORD, method="pbkdf2:sha256:1000")
FAKE_PASSWORD = "MotDePassePirate!42"

ADMIN_A_EMAIL = "admin-a@example.test"
AGENT_A_EMAIL = "agent-a@example.test"
INACTIVE_A_EMAIL = "inactif-a@example.test"
ADMIN_B_EMAIL = "admin-b@example.test"
AGENT_B_EMAIL = "agent-b@example.test"
UNKNOWN_EMAIL = "inconnu-bot@domaine-aleatoire.xyz"


class SecurityAlertsTests(unittest.TestCase):
    def setUp(self):
        security_alerts._reset_alert_cache_for_tests()
        self.addCleanup(security_alerts._reset_alert_cache_for_tests)
        monitoring._reset_monitor_alert_cache_for_tests()
        self.addCleanup(monitoring._reset_monitor_alert_cache_for_tests)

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
        os.environ.pop("ALERT_EMAIL_TO", None)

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
        self._urlopen_patch = mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("Aucun appel réseau sortant autorisé"),
        )
        self._urlopen_patch.start()
        self.addCleanup(self._urlopen_patch.stop)

        self._security_mail_patch = mock.patch.object(
            security_alerts, "send_email", return_value=True
        )
        self.security_mail = self._security_mail_patch.start()
        self.addCleanup(self._security_mail_patch.stop)

        self._monitor_mail_patch = mock.patch.object(
            monitoring, "send_email", return_value=True
        )
        self.monitor_mail = self._monitor_mail_patch.start()
        self.addCleanup(self._monitor_mail_patch.stop)

        # Base SQLite éphémère dans tempfile : la synchronisation disque n'est pas utile ici.
        original_connect = faktupro_db.connect

        def _fast_temp_connect(path):
            conn = original_connect(path)
            try:
                conn.execute("PRAGMA synchronous = OFF")
            except Exception:
                pass
            return conn

        self._db_connect_patch = mock.patch.object(
            faktupro_db, "connect", side_effect=_fast_temp_connect
        )
        self._db_connect_patch.start()
        self.addCleanup(self._db_connect_patch.stop)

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
                    "ALERT_WEBHOOK_URL": "",
                }
            )
            self.client = self.app.test_client()
        return self.app

    def _db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA synchronous = OFF")
        except Exception:
            pass
        return conn

    def _query_one(self, sql, params=()):
        with closing(self._db()) as conn:
            return conn.execute(sql, params).fetchone()

    def _insert_user(self, conn, email, name, role="agent", is_active=1):
        cur = conn.execute(
            "INSERT INTO users (name, email, password_hash, role, is_active, is_superadmin, email_verified_at) "
            "VALUES (?, ?, ?, ?, ?, 0, datetime('now'))",
            (name, email, PASSWORD_HASH, role, is_active),
        )
        return cur.lastrowid

    def _create_company_admin(self, email, company_name):
        with closing(self._db()) as conn:
            user_id = self._insert_user(conn, email, "Admin " + company_name, role="admin")
            company_id = create_company_for_user(conn, user_id, company_name, "XOF")
            conn.commit()
        return user_id, company_id

    def _add_member(self, company_id, email, role="agent", membership_active=1, user_active=1):
        with closing(self._db()) as conn:
            user_id = self._insert_user(
                conn, email, "Membre " + email, role=role, is_active=user_active
            )
            conn.execute(
                "INSERT INTO memberships (company_id, user_id, role, is_active) VALUES (?, ?, ?, ?)",
                (company_id, user_id, role, membership_active),
            )
            conn.commit()
        return user_id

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

    def _login(self, client, email, password=PASSWORD):
        client.get("/login")
        return self._post(
            "/login",
            {"email": email, "password": password},
            client=client,
            follow_redirects=True,
        )

    # ------------------------------------------------------------------
    # Alertes de sécurité
    # ------------------------------------------------------------------
    def test_alert_anti_spam_throttles_same_key_and_allows_other_key(self):
        self.assertFalse(
            security_alerts.send_security_alert_email(None, "", "Sujet", "Corps", "cle-1")
        )
        self.assertFalse(
            security_alerts.send_security_alert_email(
                None, "sans-arobase", "Sujet", "Corps", "cle-2"
            )
        )
        self.assertFalse(
            security_alerts.send_security_alert_email(
                None, "a" * 250 + "@example.test", "Sujet", "Corps", "cle-3"
            )
        )
        self.assertEqual(self.security_mail.call_count, 0)

        for _ in range(10):
            security_alerts.send_security_alert_email(
                None,
                "victime@example.test",
                "Sujet test",
                "Corps test",
                "auth_lockout:victime@example.test",
            )
        self.assertEqual(self.security_mail.call_count, 1)
        self.assertEqual(self.security_mail.call_args.args[0], "victime@example.test")

        with security_alerts._recent_alerts_lock:
            security_alerts._recent_alerts["entree-ancienne"] = time.time() - (25 * 3600)
        security_alerts.send_security_alert_email(
            None,
            "autre@example.test",
            "Sujet 2",
            "Corps 2",
            "auth_lockout:autre@example.test",
        )
        self.assertEqual(self.security_mail.call_count, 2)
        self.assertEqual(self.security_mail.call_args.args[0], "autre@example.test")
        self.assertNotIn("entree-ancienne", security_alerts._recent_alerts)

    def test_alert_swallows_send_email_exception(self):
        self.security_mail.side_effect = Exception("SMTP down")
        fake_app = mock.Mock()
        result = security_alerts.send_security_alert_email(
            fake_app,
            "victime@example.test",
            "Sujet",
            "Corps MotDePasseSecret!42",
            "auth_lockout:victime@example.test",
        )
        self.assertFalse(result)
        self.assertEqual(self.security_mail.call_count, 1)
        fake_app.logger.warning.assert_called_once_with("Alerte e-mail sécurité non envoyée")
        logged = " ".join(str(arg) for arg in fake_app.logger.warning.call_args.args)
        self.assertNotIn("MotDePasseSecret", logged)

        again = security_alerts.send_security_alert_email(
            fake_app,
            "victime@example.test",
            "Sujet",
            "Corps",
            "auth_lockout:victime@example.test",
        )
        self.assertFalse(again)
        self.assertEqual(self.security_mail.call_count, 1)

    def test_login_lockout_sends_alert_with_app_url_and_without_host_or_password(self):
        self._make_app()
        self._create_company_admin(ADMIN_A_EMAIL, "Alpha SARL")
        client = self.app.test_client()
        client.get("/login")
        for _ in range(6):
            resp = self._post(
                "/login",
                {"email": ADMIN_A_EMAIL, "password": FAKE_PASSWORD},
                client=client,
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.security_mail.call_count, 0)

        evil_client = self.app.test_client()
        evil_client.get("/login")
        payload = {
            "email": ADMIN_A_EMAIL,
            "password": FAKE_PASSWORD,
            "csrf_token": self._token(evil_client),
        }
        cookie = evil_client.get_cookie("faktupro_session")
        self.assertIsNotNone(cookie)
        evil_client.set_cookie("faktupro_session", cookie.value, domain="pirate.invalid")
        resp = evil_client.post(
            "/login",
            data=payload,
            headers={"Host": "pirate.invalid"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 429)
        self.assertIn("Trop de tentatives de connexion", resp.get_data(as_text=True))

        self.security_mail.assert_called_once()
        recipient, subject, body = self.security_mail.call_args.args
        self.assertEqual(recipient, ADMIN_A_EMAIL)
        self.assertEqual(subject, LOGIN_LOCKOUT_SUBJECT)
        self.assertIn(f"Accéder à Reglano en toute sécurité : {APP_URL}/login", body)
        self.assertNotIn("pirate.invalid", body)
        self.assertNotIn(FAKE_PASSWORD, body)
        self.assertNotIn("MotDePassePirate", body)
        self.assertIn("Date et heure approximatives", body)
        self.assertIn("protection temporaire", body)
        self.assertIn("Adresse IP d'origine", body)
        self.assertIn("2FA", body)

    def test_login_and_2fa_lockouts_survive_alert_email_failure(self):
        self._make_app()
        user_id, _company_id = self._create_company_admin(ADMIN_A_EMAIL, "Alpha SARL")
        snapshot_sql = (
            "SELECT id, email, password_hash, is_active, session_epoch, totp_enabled "
            "FROM users WHERE id = ?"
        )
        before = dict(self._query_one(snapshot_sql, (user_id,)))
        self.security_mail.side_effect = Exception("SMTP panne")

        client = self.app.test_client()
        client.get("/login")
        statuses = []
        for _ in range(7):
            resp = self._post(
                "/login",
                {"email": ADMIN_A_EMAIL, "password": FAKE_PASSWORD},
                client=client,
                follow_redirects=False,
            )
            statuses.append(resp.status_code)
            self.assertNotEqual(resp.status_code, 500)
        self.assertEqual(statuses[:6], [200] * 6)
        self.assertEqual(statuses[6], 429)
        self.assertEqual(self.security_mail.call_count, 1)
        recipient, subject, body = self.security_mail.call_args.args
        self.assertEqual(recipient, ADMIN_A_EMAIL)
        self.assertEqual(subject, LOGIN_LOCKOUT_SUBJECT)
        self.assertNotIn(FAKE_PASSWORD, body)

        after_login = dict(self._query_one(snapshot_sql, (user_id,)))
        self.assertEqual(after_login, before)

        security_alerts._reset_alert_cache_for_tests()
        self.security_mail.reset_mock()
        with closing(self._db()) as conn:
            conn.execute("DELETE FROM login_attempts")
            conn.execute("UPDATE users SET totp_enabled = 1 WHERE id = ?", (user_id,))
            conn.commit()

        client_2fa = self.app.test_client()
        client_2fa.get("/login")
        resp = self._post(
            "/login",
            {"email": ADMIN_A_EMAIL, "password": PASSWORD},
            client=client_2fa,
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/2fa", resp.headers.get("Location", ""))

        submitted_code = "654321"
        code_statuses = []
        for _ in range(7):
            resp = self._post(
                "/login/2fa",
                {"code": submitted_code},
                client=client_2fa,
                follow_redirects=False,
            )
            code_statuses.append(resp.status_code)
            self.assertNotEqual(resp.status_code, 500)
        self.assertEqual(code_statuses[:6], [200] * 6)
        self.assertEqual(code_statuses[6], 429)
        self.assertEqual(self.security_mail.call_count, 1)
        recipient, subject, body = self.security_mail.call_args.args
        self.assertEqual(recipient, ADMIN_A_EMAIL)
        self.assertEqual(subject, LOGIN_LOCKOUT_SUBJECT)
        self.assertNotIn(submitted_code, body)
        self.assertNotIn(FAKE_PASSWORD, body)
        self.assertIn(f"Accéder à Reglano en toute sécurité : {APP_URL}/login", body)

        after = dict(self._query_one(snapshot_sql, (user_id,)))
        self.assertEqual(after["email"], before["email"])
        self.assertEqual(after["password_hash"], before["password_hash"])
        self.assertEqual(after["is_active"], before["is_active"])
        self.assertEqual(after["session_epoch"], before["session_epoch"])

    def test_unknown_email_lockout_never_sends_alert_or_creates_account(self):
        self._make_app()
        # Un compte réel existe déjà : l'application n'est plus en premier démarrage.
        self._create_company_admin(ADMIN_A_EMAIL, "Alpha SARL")
        self.assertEqual(os.environ.get("DATABASE_URL"), "")
        self.assertEqual(os.environ.get("FAKTUPRO_TEST_DATABASE_URL"), "")
        self.assertEqual(self.app.config.get("DATABASE_URL"), "")
        self.assertEqual(
            os.path.abspath(self.app.config["DATABASE"]), os.path.abspath(self.db_path)
        )
        self.assertEqual(
            os.path.commonpath(
                [os.path.abspath(self.db_path), os.path.abspath(self._tmp.name)]
            ),
            os.path.abspath(self._tmp.name),
        )
        self.assertIs(faktupro.load_dotenv, _noop_load_dotenv)

        before_count = self._query_one("SELECT COUNT(*) AS n FROM users")["n"]
        client = self.app.test_client()
        client.get("/login")
        statuses = []
        with mock.patch("faktupro.auth._DUMMY_HASH", PASSWORD_HASH):
            for _ in range(7):
                resp = self._post(
                    "/login",
                    {"email": UNKNOWN_EMAIL, "password": FAKE_PASSWORD},
                    client=client,
                    follow_redirects=False,
                )
                statuses.append(resp.status_code)
                self.assertNotEqual(resp.status_code, 500)
        self.assertEqual(statuses[:6], [200] * 6)
        self.assertEqual(statuses[6], 429)
        self.security_mail.assert_not_called()

        after_count = self._query_one("SELECT COUNT(*) AS n FROM users")["n"]
        self.assertEqual(after_count, before_count)
        self.assertIsNone(
            self._query_one(
                "SELECT id FROM users WHERE LOWER(email) = ?", (UNKNOWN_EMAIL,)
            )
        )
        attempts = self._query_one(
            "SELECT COUNT(*) AS n FROM login_attempts WHERE scope_key = ?",
            ("login-mail:" + UNKNOWN_EMAIL,),
        )["n"]
        self.assertEqual(attempts, 6)
        self.assertTrue(os.path.isfile(self.db_path))

    # ------------------------------------------------------------------
    # Alertes techniques de monitoring
    # ------------------------------------------------------------------
    def test_monitoring_notify_alert_email_is_configured_throttled_and_safe(self):
        app = self._make_app()
        self.assertEqual(app.config.get("ALERT_WEBHOOK_URL"), "")
        monitoring._reset_monitor_alert_cache_for_tests()

        with mock.patch.dict(os.environ, {"ALERT_EMAIL_TO": "patron@watextelecom.com"}):
            with mock.patch("faktupro.monitoring.threading.Thread") as thread_cls:
                for _ in range(3):
                    monitoring.notify_alert(app, "Sauvegarde test", "details de test")
                thread_cls.assert_not_called()
        self.monitor_mail.assert_called_once()
        recipient, subject, body = self.monitor_mail.call_args.args
        self.assertEqual(recipient, "patron@watextelecom.com")
        self.assertEqual(subject, "[Reglano Alerte] Sauvegarde test")
        self.assertEqual(body, "details de test")

        # Sans ALERT_EMAIL_TO dans l'environnement : aucun e-mail de monitoring.
        self.assertNotIn("ALERT_EMAIL_TO", os.environ)
        monitoring._reset_monitor_alert_cache_for_tests()
        monitoring.notify_alert(app, "Autre erreur", "details")
        self.assertEqual(self.monitor_mail.call_count, 1)

        # Le titre est nettoyé des retours à la ligne (injection d'en-têtes).
        monitoring._reset_monitor_alert_cache_for_tests()
        with mock.patch.dict(os.environ, {"ALERT_EMAIL_TO": "patron@watextelecom.com"}):
            monitoring.notify_alert(app, "Titre\r\nBcc: pirate@example.test", "details")
        self.assertEqual(self.monitor_mail.call_count, 2)
        subject = self.monitor_mail.call_args.args[1]
        self.assertNotIn("\r", subject)
        self.assertNotIn("\n", subject)
        self.assertTrue(subject.startswith("[Reglano Alerte] Titre"))

    # ------------------------------------------------------------------
    # Page privée Sécurité de mon entreprise
    # ------------------------------------------------------------------
    def test_company_security_page_permissions_isolation_and_csp(self):
        self._make_app()
        _admin_a_id, company_a_id = self._create_company_admin(ADMIN_A_EMAIL, "Alpha SARL")
        self._add_member(company_a_id, AGENT_A_EMAIL, role="agent")
        self._add_member(
            company_a_id, INACTIVE_A_EMAIL, role="agent", membership_active=0
        )
        _admin_b_id, company_b_id = self._create_company_admin(ADMIN_B_EMAIL, "Beta SARL")
        self._add_member(company_b_id, AGENT_B_EMAIL, role="agent")

        admin_a_client = self.app.test_client()
        self.assertEqual(self._login(admin_a_client, ADMIN_A_EMAIL).status_code, 200)
        agent_a_client = self.app.test_client()
        self.assertEqual(self._login(agent_a_client, AGENT_A_EMAIL).status_code, 200)
        admin_b_client = self.app.test_client()
        self.assertEqual(self._login(admin_b_client, ADMIN_B_EMAIL).status_code, 200)

        empty_resp = admin_b_client.get("/securite-entreprise")
        self.assertEqual(empty_resp.status_code, 200)
        self.assertIn(
            "Aucune tentative de connexion enregistrée pour le moment sur votre entreprise.",
            empty_resp.get_data(as_text=True),
        )

        with closing(self._db()) as conn:
            conn.executemany(
                "INSERT INTO login_attempts (scope_key, attempted_at) VALUES (?, ?)",
                [
                    ("login-mail:" + ADMIN_A_EMAIL, "2026-12-29 09:00:00"),
                    ("login-mail:" + AGENT_A_EMAIL, "2026-12-29 09:05:00"),
                    ("login-mail:" + INACTIVE_A_EMAIL, "2026-12-29 09:10:00"),
                    ("login-mail:" + ADMIN_B_EMAIL, "2026-12-29 09:15:00"),
                    ("login-mail:" + AGENT_B_EMAIL, "2026-12-29 09:20:00"),
                    ("login-ip:203.0.113.55", "2026-12-29 09:25:00"),
                    ("login-mail:inconnu@autre.test", "2026-12-29 09:30:00"),
                ],
            )
            conn.commit()

        resp = admin_a_client.get("/securite-entreprise")
        self.assertEqual(resp.status_code, 200)
        html_a = resp.get_data(as_text=True)
        for expected in (
            "Sécurité de mon entreprise",
            "Votre espace est protégé",
            "hachés",
            "2FA",
            "isolées",
            'href="/profil/securite"',
            'href="/securite-entreprise"',
            "Date/Heure",
            "Compte e-mail concerné",
            "Résultat",
            "Échec",
            "Erreur de mot de passe",
            ADMIN_A_EMAIL,
            AGENT_A_EMAIL,
        ):
            self.assertIn(expected, html_a)
        for forbidden in (
            INACTIVE_A_EMAIL,
            ADMIN_B_EMAIL,
            AGENT_B_EMAIL,
            "inconnu@autre.test",
            "203.0.113.55",
            "Beta SARL",
        ):
            self.assertNotIn(forbidden, html_a)
        self.assertIsNone(
            re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html_a, re.IGNORECASE)
        )
        self.assertNotIn(" style=", html_a.lower())
        self.assertNotIn(" onclick=", html_a.lower())

        self.assertEqual(agent_a_client.get("/securite-entreprise").status_code, 403)
        dashboard_html = agent_a_client.get("/dashboard").get_data(as_text=True)
        self.assertNotIn('href="/securite-entreprise"', dashboard_html)

        anon_client = self.app.test_client()
        resp = anon_client.get("/securite-entreprise")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers.get("Location", ""))

        resp = admin_b_client.get("/securite-entreprise")
        self.assertEqual(resp.status_code, 200)
        html_b = resp.get_data(as_text=True)
        self.assertIn(ADMIN_B_EMAIL, html_b)
        self.assertIn(AGENT_B_EMAIL, html_b)
        for forbidden in (
            ADMIN_A_EMAIL,
            AGENT_A_EMAIL,
            INACTIVE_A_EMAIL,
            "inconnu@autre.test",
            "203.0.113.55",
            "Alpha SARL",
        ):
            self.assertNotIn(forbidden, html_b)
        self.assertIsNone(
            re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html_b, re.IGNORECASE)
        )
        self.assertNotIn(" style=", html_b.lower())
        self.assertNotIn(" onclick=", html_b.lower())

        template_source = (
            ROOT / "faktupro" / "templates" / "admin" / "security.html"
        ).read_text(encoding="utf-8")
        self.assertNotIn("<script", template_source.lower())
        self.assertNotIn("style=", template_source.lower())
        self.assertNotIn("onclick", template_source.lower())


if __name__ == "__main__":
    unittest.main()
