"""Tests sécurité : 2FA, vérification e-mail, sessions, sauvegardes, audit CSV."""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from invite_helper import add_member  # noqa: E402
from faktupro import create_app  # noqa: E402
from faktupro.backups import (  # noqa: E402
    BACKUP_SUFFIX,
    MAGIC,
    create_backup,
    decrypt_bytes,
    list_backups,
    restore_backup,
    verify_backup,
)
from faktupro.security import totp_code, unseal_secret  # noqa: E402
from faktupro.tokens import create_auth_token, create_invitation  # noqa: E402
from faktupro.utils import password_problem  # noqa: E402


class SecurityTestCase(unittest.TestCase):
    add_member = add_member

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_security.sqlite")
        self.backup_dir = os.path.join(self._tmp.name, "backups")
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.db_path,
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

    def tearDown(self):
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def token(self, client=None) -> str:
        target = client or self.client
        with target.session_transaction() as sess:
            token = sess.get("_csrf")
            if not token:
                token = secrets.token_urlsafe(32)
                sess["_csrf"] = token
            return token

    def get(self, path, **kwargs):
        return self.client.get(path, **kwargs)

    def post(self, path, data=None, follow_redirects=True, client=None, **kwargs):
        target = client or self.client
        payload = dict(data or {})
        payload.setdefault("csrf_token", self.token(target))
        return target.post(path, data=payload, follow_redirects=follow_redirects, **kwargs)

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

    def execute(self, sql, params=()):
        conn = self.db()
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def setup_admin(self, name="Awa Ndiaye", email="admin@faktupro.test", password="AdminPass123"):
        self.client.get("/setup")
        resp = self.post(
            "/setup",
            {
                "name": name,
                "email": email,
                "company_name": "Mon Entreprise",
                "country": "Sénégal",
                "base_currency": "XOF",
                "password": password,
                "confirm_password": password,
            },
        )
        self.assertEqual(resp.status_code, 200)
        return resp

    def login(self, email="admin@faktupro.test", password="AdminPass123", client=None):
        target = client or self.client
        target.get("/login")
        return self.post("/login", {"email": email, "password": password}, client=target)

    def logout(self, client=None):
        return self.post("/logout", client=client)

    def create_platform_admin(self, email="plateforme@faktupro.test", password="PlateformePass123"):
        runner = self.app.test_cli_runner()
        result = runner.invoke(
            args=[
                "create-platform-admin",
                "--name", "Equipe Plateforme",
                "--email", email,
                "--password", password,
            ]
        )
        self.assertEqual(result.exit_code, 0, result.output)
        return email, password

    def enable_2fa(self, password="AdminPass123", email="admin@faktupro.test"):
        resp = self.post("/profil/securite/2fa/activer")
        self.assertEqual(resp.status_code, 200)
        pending = self.query_one(
            "SELECT secret FROM totp_pending WHERE user_id = (SELECT id FROM users WHERE email = ?)",
            (email,),
        )
        self.assertIsNotNone(pending)
        with self.app.app_context():
            secret = unseal_secret(pending["secret"])
        self.assertTrue(secret)
        resp = self.post("/profil/securite/2fa/confirmer", {"code": totp_code(secret)})
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Vos codes de secours", html)
        codes = re.findall(r"[0-9A-F]{5}-[0-9A-F]{5}", html)
        self.assertEqual(len(codes), 8)
        return secret, codes

    # ------------------------------------------------------------------
    # Politique de mot de passe
    # ------------------------------------------------------------------
    def test_password_policy(self):
        self.assertIn("12", password_problem("Court1a"))
        self.assertIn("courant", password_problem("password123456"))
        self.assertIn("courant", password_problem("Azerty123456"))
        self.assertIn("répétitif", password_problem("aaaaaaaaaaa1"))
        self.assertIn("lettre et un chiffre", password_problem("abcdefghijkl"))
        self.assertIsNone(password_problem("FactureSolide2026!"))

        self.setup_admin()
        self.logout()
        resp = self.post(
            "/inscription",
            {
                "name": "Moussa Diop",
                "email": "moussa@example.test",
                "company_name": "Sahel Conseil",
                "country": "Sénégal",
                "base_currency": "XOF",
                "password": "Password123",
                "confirm_password": "Password123",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("au moins 12 caractères", resp.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM users WHERE email = 'moussa@example.test'"))

    # ------------------------------------------------------------------
    # Inscription : honeypot et limitation anti-abus
    # ------------------------------------------------------------------
    def test_registration_honeypot_blocks_bots(self):
        self.setup_admin()
        self.logout()
        resp = self.post(
            "/inscription",
            {
                "name": "Robot",
                "email": "robot@example.test",
                "company_name": "Spam SARL",
                "base_currency": "XOF",
                "password": "RobotPass1234",
                "confirm_password": "RobotPass1234",
                "website": "http://spam.example",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Inscription impossible", resp.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM users WHERE email = 'robot@example.test'"))

    def test_registration_rate_limited_per_ip(self):
        self.setup_admin()
        self.logout()
        for _ in range(5):
            resp = self.post(
                "/inscription",
                {
                    "name": "",
                    "email": "invalide",
                    "company_name": "",
                    "base_currency": "XOF",
                    "password": "x",
                    "confirm_password": "x",
                },
            )
            self.assertEqual(resp.status_code, 200)
        blocked = self.post(
            "/inscription",
            {
                "name": "Trop",
                "email": "trop@example.test",
                "company_name": "Trop SARL",
                "base_currency": "XOF",
                "password": "TropPass12345",
                "confirm_password": "TropPass12345",
            },
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Trop de tentatives", blocked.get_data(as_text=True))
        self.assertIsNone(self.query_one("SELECT id FROM users WHERE email = 'trop@example.test'"))

    # ------------------------------------------------------------------
    # Vérification e-mail : portes d'accès
    # ------------------------------------------------------------------
    def test_unverified_email_blocks_sensitive_actions(self):
        self.setup_admin()
        admin = self.query_one("SELECT id FROM users WHERE email = 'admin@faktupro.test'")
        company = self.query_one("SELECT id FROM companies WHERE name = 'Mon Entreprise'")
        self.logout()

        resp = self.post(
            "/inscription",
            {
                "name": "Moussa Diop",
                "email": "moussa@example.test",
                "company_name": "Sahel Conseil",
                "country": "Sénégal",
                "base_currency": "XOF",
                "password": "MoussaPass123",
                "confirm_password": "MoussaPass123",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("pas encore vérifiée", resp.get_data(as_text=True))
        user = self.query_one("SELECT id, email_verified_at FROM users WHERE email = 'moussa@example.test'")
        self.assertIsNotNone(user)
        self.assertIsNone(user["email_verified_at"])
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM companies")["n"], 2)

        # Création d'entreprise bloquée.
        resp = self.post(
            "/entreprises/nouvelle",
            {"name": "Bloquée SARL", "legal_form": "SARL", "country": "Sénégal", "base_currency": "XOF"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Vérifiez votre adresse e-mail pour continuer", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT COUNT(*) AS n FROM companies")["n"], 2)

        # Changement de formule bloqué.
        resp = self.post("/abonnement/choisir", {"plan_code": "business", "billing_cycle": "monthly"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Vérifiez votre adresse e-mail pour changer de formule", resp.get_data(as_text=True))
        self.assertIsNone(
            self.query_one("SELECT id FROM billing_transactions WHERE company_id = ?", (company["id"],))
        )

        # Acceptation d'invitation par un utilisateur connecté non vérifié bloquée.
        conn = self.db()
        try:
            raw_invite = create_invitation(conn, company["id"], "moussa@example.test", "agent", admin["id"])
            conn.commit()
        finally:
            conn.close()
        resp = self.post(f"/invitation/{raw_invite}", {})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Vérifiez votre adresse e-mail pour accepter cette invitation", resp.get_data(as_text=True))
        self.assertIsNone(
            self.query_one(
                "SELECT id FROM memberships WHERE user_id = ? AND company_id = ?", (user["id"], company["id"])
            )
        )

        # Vérification via le lien reçu par e-mail.
        outbox = self.query_one(
            "SELECT body FROM email_outbox WHERE to_email = 'moussa@example.test' ORDER BY id DESC"
        )
        match = re.search(r"/verifier-email/([A-Za-z0-9_\-]+)", outbox["body"])
        self.assertIsNotNone(match)
        verify = self.get(f"/verifier-email/{match.group(1)}", follow_redirects=True)
        self.assertEqual(verify.status_code, 200)
        verified = self.query_one("SELECT email_verified_at FROM users WHERE id = ?", (user["id"],))
        self.assertIsNotNone(verified["email_verified_at"])

        # Les actions sont débloquées après vérification.
        resp = self.post(f"/invitation/{raw_invite}", {})
        self.assertEqual(resp.status_code, 200)
        membership = self.query_one(
            "SELECT role FROM memberships WHERE user_id = ? AND company_id = ?", (user["id"], company["id"])
        )
        self.assertIsNotNone(membership)
        self.assertEqual(membership["role"], "agent")

        resp = self.post(
            "/entreprises/nouvelle",
            {"name": "Nouvelle SARL", "legal_form": "SARL", "country": "Sénégal", "base_currency": "XOF"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(self.query_one("SELECT id FROM companies WHERE name = 'Nouvelle SARL'"))

    # ------------------------------------------------------------------
    # 2FA TOTP, codes de secours, anti-rejeu
    # ------------------------------------------------------------------
    def test_totp_2fa_activation_login_replay_and_backup_codes(self):
        self.setup_admin()
        secret, codes = self.enable_2fa()

        user = self.query_one("SELECT totp_enabled, totp_secret, totp_last_step FROM users WHERE email = 'admin@faktupro.test'")
        self.assertEqual(user["totp_enabled"], 1)
        self.assertTrue(user["totp_secret"].startswith("enc:"))
        self.assertNotIn(secret, user["totp_secret"])
        stored = self.query_one("SELECT code_hash FROM user_backup_codes ORDER BY id LIMIT 1")
        self.assertNotEqual(stored["code_hash"], codes[0])

        self.logout()
        resp = self.post("/login", {"email": "admin@faktupro.test", "password": "AdminPass123"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Code de sécurité", resp.get_data(as_text=True))

        # Code invalide refusé.
        resp = self.post("/login/2fa", {"code": "abc"})
        self.assertIn("Code de vérification incorrect", resp.get_data(as_text=True))

        # Code TOTP du pas suivant accepté.
        next_code = totp_code(secret, time.time() + 30)
        resp = self.post("/login/2fa", {"code": next_code})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Tableau de bord", resp.get_data(as_text=True))

        # Anti-rejeu : le même code ne peut pas resservir.
        self.logout()
        self.post("/login", {"email": "admin@faktupro.test", "password": "AdminPass123"})
        resp = self.post("/login/2fa", {"code": next_code})
        self.assertIn("Code de vérification incorrect", resp.get_data(as_text=True))

        # Un code de secours fonctionne une seule fois.
        resp = self.post("/login/2fa", {"code": codes[0]})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Tableau de bord", resp.get_data(as_text=True))
        remaining = self.query_one(
            "SELECT COUNT(*) AS n FROM user_backup_codes WHERE used_at IS NULL AND user_id = (SELECT id FROM users WHERE email = 'admin@faktupro.test')"
        )["n"]
        self.assertEqual(remaining, 7)

        self.logout()
        self.post("/login", {"email": "admin@faktupro.test", "password": "AdminPass123"})
        resp = self.post("/login/2fa", {"code": codes[0]})
        self.assertIn("Code de vérification incorrect", resp.get_data(as_text=True))

        # Connexion avec un autre code de secours puis désactivation complète.
        resp = self.post("/login/2fa", {"code": codes[1]})
        self.assertIn("Tableau de bord", resp.get_data(as_text=True))

        resp = self.post(
            "/profil/securite/2fa/desactiver",
            {"password": "MauvaisPass123", "code": codes[2]},
        )
        self.assertIn("Mot de passe incorrect", resp.get_data(as_text=True))
        self.assertEqual(self.query_one("SELECT totp_enabled FROM users WHERE email = 'admin@faktupro.test'")["totp_enabled"], 1)

        resp = self.post(
            "/profil/securite/2fa/desactiver",
            {"password": "AdminPass123", "code": codes[2]},
        )
        self.assertIn("Double authentification désactivée", resp.get_data(as_text=True))
        row = self.query_one("SELECT totp_enabled, totp_secret FROM users WHERE email = 'admin@faktupro.test'")
        self.assertEqual(row["totp_enabled"], 0)
        self.assertEqual(row["totp_secret"], "")
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM user_backup_codes")["n"], 0
        )

    def test_superadmin_2fa_required_redirects_until_enabled(self):
        self.app.config["REQUIRE_SUPERADMIN_2FA"] = True
        self.setup_admin()
        self.logout()
        email, password = self.create_platform_admin()
        self.login(email, password)
        resp = self.get("/plateforme", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/profil/securite", resp.headers["Location"])

        security = self.get("/profil/securite")
        self.assertEqual(security.status_code, 200)
        self.assertIn("obligatoire", security.get_data(as_text=True))

        secret, codes = self.enable_2fa(password, email)
        self.assertEqual(len(codes), 8)
        resp = self.get("/plateforme")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Console superadmin", resp.get_data(as_text=True))
        self.assertEqual(self.get("/profil").status_code, 200)

        # La désactivation est refusée pour un superadmin.
        resp = self.post(
            "/profil/securite/2fa/desactiver",
            {"password": password, "code": codes[0]},
        )
        self.assertIn("obligatoire pour le compte superadmin", resp.get_data(as_text=True))
        self.assertEqual(
            self.query_one("SELECT totp_enabled FROM users WHERE email = ?", (email,))["totp_enabled"], 1
        )

    # ------------------------------------------------------------------
    # Sessions : timeout d'inactivité et révocation
    # ------------------------------------------------------------------
    def test_idle_session_timeout(self):
        self.setup_admin()
        with self.client.session_transaction() as sess:
            sid = sess["session_id"]
        self.execute(
            "UPDATE user_sessions SET last_seen_at = datetime('now', '-10 minutes') WHERE session_id = ?",
            (sid,),
        )
        self.app.config["SESSION_IDLE_MINUTES"] = 1
        resp = self.get("/dashboard", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])
        row = self.query_one("SELECT revoked_at FROM user_sessions WHERE session_id = ?", (sid,))
        self.assertIsNotNone(row["revoked_at"])
        # La session nettoyée redirige vers la connexion.
        resp = self.get("/dashboard", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Connexion", resp.get_data(as_text=True))

    def test_revoke_other_sessions_and_password_change(self):
        self.setup_admin()
        other = self.app.test_client()
        self.login(client=other)
        with other.session_transaction() as sess:
            other_sid = sess["session_id"]

        page = self.get("/profil/securite")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("Sessions actives", html)
        self.assertIn("Session actuelle", html)
        self.assertEqual(
            self.query_one("SELECT COUNT(*) AS n FROM user_sessions WHERE revoked_at IS NULL")["n"], 2
        )

        resp = self.post("/profil/securite/sessions/revoquer-tout")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(
            self.query_one("SELECT revoked_at FROM user_sessions WHERE session_id = ?", (other_sid,))["revoked_at"]
        )
        blocked = other.get("/dashboard", follow_redirects=False)
        self.assertEqual(blocked.status_code, 302)
        self.assertIn("/login", blocked.headers["Location"])
        self.assertEqual(self.get("/dashboard").status_code, 200)

        # Changement de mot de passe : la session courante reste, les autres sautent.
        self.login(client=other)
        conn = self.db()
        try:
            user_id = conn.execute("SELECT id FROM users WHERE email = 'admin@faktupro.test'").fetchone()["id"]
            create_auth_token(conn, user_id, "reset_password")
            conn.commit()
        finally:
            conn.close()
        resp = self.post(
            "/profil/mot-de-passe",
            {
                "current_password": "AdminPass123",
                "new_password": "NouveauAdmin2026",
                "confirm_password": "NouveauAdmin2026",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Mot de passe modifié", resp.get_data(as_text=True))
        self.assertEqual(other.get("/dashboard", follow_redirects=False).status_code, 302)
        self.assertEqual(self.get("/dashboard").status_code, 200)
        remaining = self.query_one(
            "SELECT COUNT(*) AS n FROM auth_tokens WHERE purpose = 'reset_password' AND used_at IS NULL"
        )["n"]
        self.assertEqual(remaining, 0)
        self.logout()
        self.login(password="NouveauAdmin2026")
        self.assertEqual(self.get("/dashboard").status_code, 200)

    def test_email_outbox_masks_links_in_production(self):
        from unittest import mock

        self.setup_admin()
        self.logout()
        self.app.config["IS_PRODUCTION"] = True
        try:
            with mock.patch.dict(os.environ, {"SMTP_HOST": "", "APP_URL": "https://app.faktupro.test"}):
                resp = self.post("/mot-de-passe-oublie", {"email": "admin@faktupro.test"})
            self.assertEqual(resp.status_code, 200)
            outbox = self.query_one(
                "SELECT body FROM email_outbox WHERE to_email = 'admin@faktupro.test' ORDER BY id DESC"
            )
            self.assertIsNotNone(outbox)
            self.assertIn("[lien masqué]", outbox["body"])
            self.assertNotIn("/reinitialiser/", outbox["body"])
        finally:
            self.app.config["IS_PRODUCTION"] = False

    # ------------------------------------------------------------------
    # Journal d'audit : export CSV
    # ------------------------------------------------------------------
    def test_audit_journal_csv_export_permissions_and_injection(self):
        self.setup_admin()
        cid = self.query_one("SELECT id FROM companies WHERE name = 'Mon Entreprise'")["id"]
        self.execute(
            "INSERT INTO activity_log (company_id, user_name, action, entity, details, ip) "
            "VALUES (?, '=HYPERLINK(\"http://x\")', 'test', 'client', '=1+1', '127.0.0.1')",
            (cid,),
        )
        self.execute("INSERT INTO companies (name, slug, base_currency) VALUES ('Autre', 'autre-test', 'XOF')")
        other_cid = self.query_one("SELECT id FROM companies WHERE slug = 'autre-test'")["id"]
        self.execute(
            "INSERT INTO activity_log (company_id, user_name, action, entity, details, ip) "
            "VALUES (?, 'Intrus', 'test', 'client', 'FOREIGN_SECRET', '127.0.0.1')",
            (other_cid,),
        )

        resp = self.get("/admin/journal/export.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["Content-Type"])
        self.assertIn("faktupro_journal_audit.csv", resp.headers["Content-Disposition"])
        raw = resp.data
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        text = raw.decode("utf-8-sig")
        self.assertIn("Date;Utilisateur;Action", text)
        self.assertIn("'=1+1", text)
        self.assertIn("'=HYPERLINK", text)
        self.assertNotIn("FOREIGN_SECRET", text)

        # Un agent n'a pas accès à l'export.
        self.add_member("agent@faktupro.test")
        self.logout()
        self.login("agent@faktupro.test", "AgentPass123")
        self.assertEqual(self.get("/admin/journal/export.csv").status_code, 403)

    # ------------------------------------------------------------------
    # Sauvegardes chiffrées et restauration vérifiée
    # ------------------------------------------------------------------
    def test_encrypted_backup_rotation_and_restore(self):
        self.setup_admin()
        with self.app.app_context():
            result = create_backup()
        backup_path = result["path"]
        self.assertTrue(backup_path.endswith(BACKUP_SUFFIX))
        self.assertTrue(Path(backup_path).exists())
        raw_backup = Path(backup_path).read_bytes()
        self.assertTrue(raw_backup.startswith(MAGIC))
        self.assertNotIn(b"SQLite format 3", raw_backup)

        with self.app.app_context():
            verified = verify_backup(backup_path)
            self.assertGreater(verified["size"], 0)
            with self.assertRaises(ValueError):
                decrypt_bytes(raw_backup, "mauvaise-cle-de-sauvegarde")

            # Altération de la base courante puis restauration vers un fichier séparé.
            self.execute("UPDATE users SET name = 'Altéré' WHERE email = 'admin@faktupro.test'")
            restored_path = os.path.join(self._tmp.name, "restored.sqlite")
            Path(restored_path).write_bytes(Path(self.db_path).read_bytes())
            restored = restore_backup(backup_path, target_path=restored_path)
            self.assertTrue(Path(restored["safety_copy"]).exists())
            conn = sqlite3.connect(restored_path)
            try:
                name = conn.execute("SELECT name FROM users WHERE email = 'admin@faktupro.test'").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(name, "Awa Ndiaye")
            self.assertEqual(
                self.query_one("SELECT name FROM users WHERE email = 'admin@faktupro.test'")["name"], "Altéré"
            )

            # Rotation : seules les N dernières sauvegardes sont conservées.
            self.app.config["BACKUP_KEEP"] = 2
            for _ in range(3):
                create_backup()
            self.assertEqual(len(list_backups()), 2)

            # Un fichier corrompu est refusé.
            corrupted = os.path.join(self.backup_dir, "corrompu" + BACKUP_SUFFIX)
            Path(corrupted).write_bytes(raw_backup[:-8] + b"00000000")
            with self.assertRaises(ValueError):
                verify_backup(corrupted)

    # ------------------------------------------------------------------
    # Stockage, pages légales et supervision
    # ------------------------------------------------------------------
    def test_local_logo_storage_roundtrip(self):
        from faktupro.storage import delete_logo, read_logo, save_logo

        with self.app.app_context():
            save_logo(1, "logo_test.png", b"contenu-image-test")
            data, content_type = read_logo(1, "logo_test.png")
            self.assertEqual(data, b"contenu-image-test")
            self.assertEqual(content_type, "image/png")
            delete_logo(1, "logo_test.png")
            self.assertIsNone(read_logo(1, "logo_test.png"))

    def test_legal_pages_health_and_headers(self):
        self.setup_admin()
        for path, needle in [
            ("/conditions-utilisation", "Conditions générales d'utilisation"),
            ("/confidentialite", "Politique de confidentialité"),
            ("/dpa", "Accord de traitement des données"),
        ]:
            resp = self.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertIn(needle, resp.get_data(as_text=True))

        health = self.get("/sante")
        self.assertEqual(health.status_code, 200)
        payload = health.get_json()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["database"], "ok")

        page = self.get("/dashboard")
        self.assertEqual(page.status_code, 200)
        self.assertIn("default-src 'self'", page.headers["Content-Security-Policy"])
        self.assertNotIn("unsafe-inline", page.headers["Content-Security-Policy"])
        self.assertEqual(page.headers["X-Frame-Options"], "DENY")
        self.assertEqual(page.headers["Cross-Origin-Opener-Policy"], "same-origin")


if __name__ == "__main__":
    unittest.main()
