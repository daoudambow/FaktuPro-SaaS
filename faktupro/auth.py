"""Authentification SaaS, inscription, vérification e-mail, 2FA et profil."""
from __future__ import annotations

import secrets
import time
from datetime import date

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .currency import CURRENCIES, DEFAULT_CURRENCY
from .db import get_db
from .decorators import user_required
from .emails import absolute_url, send_email
from .security import (
    consume_backup_code,
    generate_backup_codes,
    generate_totp_secret,
    list_sessions,
    otpauth_uri,
    qr_data_uri,
    remaining_backup_codes,
    revoke_all_sessions,
    revoke_session,
    seal_secret,
    start_user_session,
    store_backup_codes,
    unseal_secret,
    verify_totp_step,
)
from .security_alerts import (
    LOGIN_LOCKOUT_SUBJECT,
    build_login_lockout_alert_body,
    send_security_alert_email,
)
from .tenancy import active_company_for_user, create_company_for_user
from .tokens import consume_auth_token, create_auth_token, find_auth_token, invalidate_auth_tokens
from .utils import (
    clean_line,
    client_ip,
    is_valid_email,
    log_activity,
    password_problem,
    safe_next_url,
)

bp = Blueprint("auth", __name__)

_DUMMY_HASH = generate_password_hash("faktupro-dummy-password-2026")
_PENDING_2FA_MAX_AGE = 300
_REGISTER_LIMIT_PER_HOUR = 5


def _user_agent() -> str:
    return request.headers.get("User-Agent", "")


def _start_session(db, user, epoch: int, company_id: int | None = None) -> None:
    start_user_session(db, user, epoch, company_id, client_ip(), _user_agent())
    db.commit()


def _login_attempt_count(db, key: str, minutes: int = 10) -> int:
    row = db.execute(
        "SELECT COUNT(*) FROM login_attempts WHERE scope_key = ? AND attempted_at > datetime('now', ?)",
        (key, f"-{minutes} minutes"),
    ).fetchone()
    return int(row[0] if row else 0)


def _record_login_attempt(db, key: str) -> None:
    db.execute("INSERT INTO login_attempts (scope_key) VALUES (?)", (key,))
    try:
        db.execute("DELETE FROM login_attempts WHERE attempted_at < datetime('now', '-1 day')")
    except Exception:
        pass


def _clear_pending_2fa() -> None:
    for key in ("pending_2fa_user_id", "pending_2fa_epoch", "pending_2fa_at", "pending_2fa_next"):
        session.pop(key, None)


def _default_landing_url(user=None) -> str:
    """Page d'accueil selon le compte : entreprise, console plateforme ou onboarding."""
    if g.get("company"):
        return url_for("main.dashboard")
    current = user or g.get("user") or {}
    try:
        is_superadmin = int(current["is_superadmin"] or 0)
    except (KeyError, IndexError, TypeError):
        is_superadmin = 0
    if is_superadmin:
        return url_for("platform.index")
    return url_for("companies.onboarding")


def _send_verification_email(db, user) -> None:
    token = create_auth_token(db, user["id"], "verify_email", hours=48)
    link = absolute_url("auth.verify_email", token=token)
    send_email(
        user["email"],
        "Vérifiez votre adresse e-mail — Reglano",
        f"Bonjour {user['name']},\n\nConfirmez votre adresse e-mail en ouvrant ce lien :\n{link}\n\n"
        "Ce lien expire dans 48 heures. Si vous n'êtes pas à l'origine de cette inscription, ignorez ce message.",
    )


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    db = get_db()
    user_count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count > 0:
        if g.get("user"):
            return redirect(_default_landing_url())
        return redirect(url_for("auth.login"))

    data = {"name": "", "email": "", "company_name": "Mon Entreprise", "country": "", "base_currency": "XOF"}
    errors = {}
    if request.method == "POST":
        data["name"] = clean_line(request.form.get("name"), 120)
        data["email"] = clean_line(request.form.get("email"), 160).lower()
        data["company_name"] = clean_line(request.form.get("company_name"), 120) or "Mon Entreprise"
        data["country"] = clean_line(request.form.get("country"), 80)
        data["base_currency"] = (request.form.get("base_currency") or DEFAULT_CURRENCY).upper()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""

        if not data["name"]:
            errors["name"] = "Le nom complet est obligatoire."
        if not is_valid_email(data["email"]):
            errors["email"] = "Adresse e-mail invalide."
        if data["base_currency"] not in CURRENCIES:
            errors["base_currency"] = "Devise invalide."
        problem = password_problem(password)
        if problem:
            errors["password"] = problem
        elif password != confirm:
            errors["confirm_password"] = "Les deux mots de passe ne correspondent pas."

        if not errors:
            # Le premier compte est administrateur de SON entreprise uniquement.
            # Le rôle plateforme (superadmin) est réservé à un compte dédié créé
            # explicitement en CLI, jamais attribué automatiquement.
            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, is_superadmin, email_verified_at) "
                "VALUES (?, ?, ?, 'admin', 1, 0, datetime('now'))",
                (data["name"], data["email"], generate_password_hash(password)),
            )
            user_id = cur.lastrowid
            company_id = create_company_for_user(
                db, user_id, data["company_name"], data["base_currency"], data["country"], "", "professional", 14
            )
            user = {"id": user_id, "name": data["name"], "email": data["email"], "role": "admin"}
            g.user = dict(user, is_superadmin=0)
            g.company = active_company_for_user(db, user_id, company_id)
            log_activity(db, "setup", "user", user_id, "Création du compte administrateur initial")
            db.commit()
            _start_session(db, user, 0, company_id)
            flash("Bienvenue ! Votre espace est prêt. Pensez à renseigner les paramètres de votre entreprise.", "success")
            return redirect(url_for("main.dashboard"))

    return render_template("auth/setup.html", data=data, errors=errors, currencies=CURRENCIES)


@bp.route("/inscription", methods=["GET", "POST"])
def register():
    if g.get("user"):
        return redirect(_default_landing_url())
    data = {
        "name": "", "email": "", "company_name": "", "country": "", "legal_form": "",
        "base_currency": DEFAULT_CURRENCY,
    }
    errors = {}
    if request.method == "POST":
        # Honeypot : un champ caché ne doit jamais être rempli par un humain.
        if (request.form.get("website") or "").strip():
            flash("Inscription impossible pour le moment.", "error")
            return render_template("auth/register.html", data=data, errors=errors, currencies=CURRENCIES)

        db = get_db()
        ip_key = f"register-ip:{client_ip()}"
        if _login_attempt_count(db, ip_key, minutes=60) >= _REGISTER_LIMIT_PER_HOUR:
            flash("Trop de tentatives d'inscription depuis cette connexion. Réessayez plus tard.", "error")
            return render_template("auth/register.html", data=data, errors=errors, currencies=CURRENCIES), 429
        _record_login_attempt(db, ip_key)
        db.commit()

        data = {
            "name": clean_line(request.form.get("name"), 120),
            "email": clean_line(request.form.get("email"), 160).lower(),
            "company_name": clean_line(request.form.get("company_name"), 120),
            "country": clean_line(request.form.get("country"), 80),
            "legal_form": clean_line(request.form.get("legal_form"), 60),
            "base_currency": (request.form.get("base_currency") or DEFAULT_CURRENCY).upper(),
        }
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""
        if not data["name"]:
            errors["name"] = "Le nom complet est obligatoire."
        if not is_valid_email(data["email"]):
            errors["email"] = "Adresse e-mail invalide."
        if not data["company_name"]:
            errors["company_name"] = "Le nom de l'entreprise est obligatoire."
        if data["base_currency"] not in CURRENCIES:
            errors["base_currency"] = "Devise invalide."
        problem = password_problem(password)
        if problem:
            errors["password"] = problem
        elif password != confirm:
            errors["confirm_password"] = "Les deux mots de passe ne correspondent pas."
        if "email" not in errors:
            dup = db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (data["email"],)).fetchone()
            if dup:
                errors["email"] = "Cette adresse e-mail est déjà utilisée. Connectez-vous ou réinitialisez votre mot de passe."
        if not errors:
            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, is_superadmin) "
                "VALUES (?, ?, ?, 'admin', 1, 0)",
                (data["name"], data["email"], generate_password_hash(password)),
            )
            user_id = cur.lastrowid
            company_id = create_company_for_user(
                db, user_id, data["company_name"], data["base_currency"], data["country"],
                data["legal_form"], "professional", 14,
            )
            user = {"id": user_id, "name": data["name"], "email": data["email"], "role": "admin"}
            g.user = dict(user, is_superadmin=0, email_verified_at=None)
            g.company = active_company_for_user(db, user_id, company_id)
            _send_verification_email(db, user)
            log_activity(db, "inscription", "entreprise", company_id, f"Création de l'espace {data['company_name']}")
            db.commit()
            _start_session(db, user, 0, company_id)
            flash("Bienvenue ! Votre essai gratuit de 14 jours a démarré. Vérifiez votre adresse e-mail.", "success")
            return redirect(url_for("main.dashboard"))

    return render_template("auth/register.html", data=data, errors=errors, currencies=CURRENCIES)


@bp.get("/verifier-email/<token>")
def verify_email(token: str):
    db = get_db()
    row = consume_auth_token(db, token, "verify_email")
    if not row:
        flash("Lien de vérification invalide ou expiré.", "error")
        return redirect(_default_landing_url() if g.get("user") else url_for("auth.login"))
    db.execute("UPDATE users SET email_verified_at = datetime('now') WHERE id = ?", (row["user_id"],))
    log_activity(db, "verification_email", "user", row["user_id"], "Adresse e-mail vérifiée")
    db.commit()
    flash("Votre adresse e-mail est vérifiée.", "success")
    return redirect(_default_landing_url() if g.get("user") else url_for("auth.login"))


@bp.post("/renvoyer-verification")
@user_required
def resend_verification():
    db = get_db()
    user = db.execute("SELECT id, name, email, email_verified_at FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    if user and user["email_verified_at"]:
        flash("Votre adresse e-mail est déjà vérifiée.", "info")
    else:
        _send_verification_email(db, user)
        db.commit()
        flash("Un nouvel e-mail de vérification a été envoyé.", "success")
    return redirect(request.referrer or url_for("auth.security"))


def _complete_login(db, user, next_param: str = ""):
    db.execute("DELETE FROM login_attempts WHERE scope_key = ?", (f"login-mail:{user['email'].lower()}",))
    db.execute("UPDATE users SET last_login = datetime('now') WHERE id = ?", (user["id"],))
    company = active_company_for_user(db, user["id"])
    g.user = {
        "id": user["id"], "name": user["name"], "email": user["email"], "role": user["role"],
        "is_superadmin": int(user["is_superadmin"] or 0),
        "email_verified_at": user["email_verified_at"] if "email_verified_at" in user.keys() else None,
    }
    g.company = company
    if company:
        g.user["role"] = company.get("role") or "agent"
        g.user["company_id"] = company["id"]
        db.execute("UPDATE users SET last_company_id = ? WHERE id = ?", (company["id"], user["id"]))
    log_activity(db, "connexion", "user", user["id"], "Connexion réussie")
    db.commit()
    _start_session(db, user, user["session_epoch"], company["id"] if company else None)
    flash(f"Bon retour, {user['name'].split()[0]} !", "success")
    if not next_param:
        next_param = _default_landing_url(user)
    return redirect(next_param)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.get("user"):
        return redirect(_default_landing_url())

    next_param = safe_next_url(request.values.get("next"), "")
    email = ""
    if request.method == "POST":
        email = clean_line(request.form.get("email"), 160).lower()
        password = request.form.get("password") or ""

        db = get_db()
        ip_key = f"login-ip:{client_ip()}"
        mail_key = f"login-mail:{email}"
        if _login_attempt_count(db, ip_key) >= 15 or (email and _login_attempt_count(db, mail_key) >= 6):
            if email:
                existing = db.execute(
                    "SELECT email FROM users WHERE LOWER(email) = ?", (email,)
                ).fetchone()
                if existing:
                    target_email = existing["email"]
                    body = build_login_lockout_alert_body(target_email, client_ip())
                    send_security_alert_email(
                        current_app._get_current_object(),
                        target_email,
                        LOGIN_LOCKOUT_SUBJECT,
                        body,
                        "auth_lockout:" + target_email.lower(),
                    )
            flash("Trop de tentatives de connexion. Réessayez dans quelques minutes.", "error")
            return render_template("auth/login.html", email=email, next_url=next_param), 429

        user = db.execute(
            "SELECT id, name, email, password_hash, role, is_active, session_epoch, is_superadmin, "
            "email_verified_at, totp_enabled FROM users WHERE LOWER(email) = ?",
            (email,),
        ).fetchone()

        hash_to_check = user["password_hash"] if user else _DUMMY_HASH
        password_ok = check_password_hash(hash_to_check, password)

        if not user or not password_ok or not user["is_active"]:
            _record_login_attempt(db, ip_key)
            if email:
                _record_login_attempt(db, mail_key)
            db.commit()
            flash("Adresse e-mail ou mot de passe incorrect.", "error")
            return render_template("auth/login.html", email=email, next_url=next_param)

        if user["totp_enabled"]:
            session.clear()
            session.permanent = True
            session["_csrf"] = secrets.token_urlsafe(32)
            session["pending_2fa_user_id"] = int(user["id"])
            session["pending_2fa_epoch"] = int(user["session_epoch"])
            session["pending_2fa_at"] = int(time.time())
            session["pending_2fa_next"] = next_param
            return redirect(url_for("auth.login_2fa"))

        return _complete_login(db, user, next_param)

    return render_template("auth/login.html", email=email, next_url=next_param)


def _pending_2fa_user(db):
    user_id = session.get("pending_2fa_user_id")
    epoch = session.get("pending_2fa_epoch")
    started = session.get("pending_2fa_at") or 0
    if not user_id or not isinstance(started, int) or (time.time() - started) > _PENDING_2FA_MAX_AGE:
        _clear_pending_2fa()
        return None
    try:
        row = db.execute(
            "SELECT id, name, email, role, is_active, session_epoch, is_superadmin, email_verified_at, "
            "totp_enabled, totp_secret, totp_last_step FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    except Exception:
        return None
    if not row or not row["is_active"] or not row["totp_enabled"] or epoch is None or int(row["session_epoch"]) != int(epoch):
        _clear_pending_2fa()
        return None
    return row


@bp.route("/login/2fa", methods=["GET", "POST"])
def login_2fa():
    db = get_db()
    user = _pending_2fa_user(db)
    if not user:
        flash("Session de connexion expirée. Veuillez vous reconnecter.", "warning")
        return redirect(url_for("auth.login"))
    if request.method == "POST":
        ip_key = f"2fa-ip:{client_ip()}"
        user_key = f"2fa-user:{user['id']}"
        if _login_attempt_count(db, ip_key) >= 15 or _login_attempt_count(db, user_key) >= 6:
            target_email = user["email"]
            body = build_login_lockout_alert_body(target_email, client_ip())
            send_security_alert_email(
                current_app._get_current_object(),
                target_email,
                LOGIN_LOCKOUT_SUBJECT,
                body,
                "auth_lockout:" + str(target_email).lower(),
            )
            flash("Trop de tentatives de vérification. Réessayez dans quelques minutes.", "error")
            return render_template("auth/login_2fa.html", email=target_email), 429

        code = (request.form.get("code") or "").strip()
        secret = unseal_secret(user["totp_secret"])
        step = verify_totp_step(secret, code) if secret and code.isdigit() else None
        if step is not None and step <= int(user["totp_last_step"] or 0):
            step = None
        valid = step is not None
        if valid:
            db.execute("UPDATE users SET totp_last_step = ? WHERE id = ?", (step, user["id"]))
        elif code and consume_backup_code(db, user["id"], code):
            valid = True
        if not valid:
            _record_login_attempt(db, ip_key)
            _record_login_attempt(db, user_key)
            db.commit()
            flash("Code de vérification incorrect.", "error")
            return render_template("auth/login_2fa.html", email=user["email"])

        db.execute("DELETE FROM login_attempts WHERE scope_key IN (?, ?)", (ip_key, user_key))
        next_param = safe_next_url(session.get("pending_2fa_next"), "")
        _clear_pending_2fa()
        return _complete_login(db, user, next_param)

    return render_template("auth/login_2fa.html", email=user["email"])


@bp.post("/logout")
@user_required
def logout():
    db = get_db()
    sid = session.get("session_id")
    if sid:
        revoke_session(db, g.user["id"], sid)
    log_activity(db, "deconnexion", "user", g.user["id"], "Déconnexion")
    db.commit()
    session.clear()
    session["_csrf"] = secrets.token_urlsafe(32)
    flash("Vous êtes déconnecté.", "success")
    return redirect(url_for("auth.login"))


@bp.route("/mot-de-passe-oublie", methods=["GET", "POST"])
def forgot_password():
    if g.get("user"):
        return redirect(_default_landing_url())
    if request.method == "POST":
        email = clean_line(request.form.get("email"), 160).lower()
        if is_valid_email(email):
            db = get_db()
            user = db.execute("SELECT id, name, email FROM users WHERE LOWER(email) = ? AND is_active = 1", (email,)).fetchone()
            if user:
                token = create_auth_token(db, user["id"], "reset_password", hours=2)
                link = absolute_url("auth.reset_password", token=token)
                send_email(
                    user["email"],
                    "Réinitialisation de votre mot de passe — Reglano",
                    f"Bonjour {user['name']},\n\nPour définir un nouveau mot de passe, ouvrez ce lien :\n{link}\n\n"
                    "Ce lien expire dans 2 heures. Si vous n'avez pas demandé cette réinitialisation, ignorez ce message.",
                )
                log_activity(db, "demande_reinitialisation", "user", user["id"], "Demande de réinitialisation du mot de passe")
                db.commit()
        flash("Si un compte correspond à cette adresse, un lien de réinitialisation vient d'être envoyé.", "info")
        return redirect(url_for("auth.login"))
    return render_template("auth/forgot_password.html")


@bp.route("/reinitialiser/<token>", methods=["GET", "POST"])
def reset_password(token: str):
    db = get_db()
    row = find_auth_token(db, token, "reset_password")
    if not row:
        flash("Lien de réinitialisation invalide ou expiré.", "error")
        return redirect(url_for("auth.forgot_password"))
    errors = {}
    if request.method == "POST":
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""
        problem = password_problem(password)
        if problem:
            errors["password"] = problem
        elif password != confirm:
            errors["confirm_password"] = "Les deux mots de passe ne correspondent pas."
        if not errors:
            consumed = consume_auth_token(db, token, "reset_password")
            if not consumed:
                flash("Lien de réinitialisation invalide ou expiré.", "error")
                return redirect(url_for("auth.forgot_password"))
            db.execute(
                "UPDATE users SET password_hash = ?, session_epoch = session_epoch + 1 WHERE id = ?",
                (generate_password_hash(password), row["user_id"]),
            )
            invalidate_auth_tokens(db, row["user_id"], "reset_password")
            revoke_all_sessions(db, row["user_id"])
            log_activity(db, "reinitialisation", "user", row["user_id"], "Mot de passe réinitialisé")
            db.commit()
            flash("Votre mot de passe a été réinitialisé. Vous pouvez vous connecter.", "success")
            return redirect(url_for("auth.login"))
    return render_template("auth/reset_password.html", errors=errors, token=token)


@bp.get("/profil")
@user_required
def profile():
    db = get_db()
    row = db.execute(
        "SELECT id, name, email, role, created_at, last_login, email_verified_at FROM users WHERE id = ?",
        (g.user["id"],),
    ).fetchone()
    return render_template("auth/profile.html", profile=row)


@bp.post("/profil")
@user_required
def profile_update():
    name = clean_line(request.form.get("name"), 120)
    if not name:
        flash("Le nom complet est obligatoire.", "error")
        return redirect(url_for("auth.profile"))
    db = get_db()
    db.execute("UPDATE users SET name = ? WHERE id = ?", (name, g.user["id"]))
    log_activity(db, "modification", "profil", g.user["id"], "Mise à jour du nom")
    db.commit()
    flash("Vos informations ont été mises à jour.", "success")
    return redirect(url_for("auth.profile"))


@bp.post("/profil/mot-de-passe")
@user_required
def profile_password():
    current = request.form.get("current_password") or ""
    new = request.form.get("new_password") or ""
    confirm = request.form.get("confirm_password") or ""
    db = get_db()
    row = db.execute(
        "SELECT password_hash, session_epoch FROM users WHERE id = ?", (g.user["id"],)
    ).fetchone()
    if not row or not check_password_hash(row["password_hash"], current):
        flash("Le mot de passe actuel est incorrect.", "error")
        return redirect(url_for("auth.profile"))
    problem = password_problem(new)
    if problem:
        flash(problem, "error")
        return redirect(url_for("auth.profile"))
    if new != confirm:
        flash("Les deux nouveaux mots de passe ne correspondent pas.", "error")
        return redirect(url_for("auth.profile"))
    new_epoch = int(row["session_epoch"]) + 1
    db.execute(
        "UPDATE users SET password_hash = ?, session_epoch = ? WHERE id = ?",
        (generate_password_hash(new), new_epoch, g.user["id"]),
    )
    invalidate_auth_tokens(db, g.user["id"], "reset_password")
    revoke_all_sessions(db, g.user["id"], keep_session_id=session.get("session_id"))
    log_activity(db, "mot_de_passe", "profil", g.user["id"], "Changement du mot de passe")
    db.commit()
    session["session_epoch"] = new_epoch
    flash("Mot de passe modifié. Vos autres sessions ont été déconnectées.", "success")
    return redirect(url_for("auth.profile"))


# ---------------------------------------------------------------------------
# Sécurité du compte : 2FA, codes de secours, sessions
# ---------------------------------------------------------------------------
@bp.get("/profil/securite")
@user_required
def security():
    db = get_db()
    user = db.execute(
        "SELECT id, name, email, is_superadmin, email_verified_at, last_login, totp_enabled, totp_confirmed_at "
        "FROM users WHERE id = ?",
        (g.user["id"],),
    ).fetchone()
    pending = db.execute(
        "SELECT secret FROM totp_pending WHERE user_id = ?", (g.user["id"],)
    ).fetchone()
    pending_secret = ""
    qr_uri = ""
    if pending and not user["totp_enabled"]:
        pending_secret = unseal_secret(pending["secret"])
        if pending_secret:
            qr_uri = qr_data_uri(otpauth_uri(pending_secret, user["email"]))
    sessions = list_sessions(db, g.user["id"])
    new_codes = session.pop("new_backup_codes", None)
    require_2fa = bool(
        (
            current_app.config.get("REQUIRE_SUPERADMIN_2FA") and user["is_superadmin"]
        )
        or (
            current_app.config.get("REQUIRE_ADMIN_2FA")
            and (g.user.get("role") == "admin" or user["is_superadmin"])
        )
    ) and not user["totp_enabled"]
    return render_template(
        "auth/security.html",
        user=user,
        sessions=sessions,
        current_session_id=session.get("session_id"),
        pending_secret=pending_secret,
        qr_uri=qr_uri,
        backup_remaining=remaining_backup_codes(db, g.user["id"]),
        new_codes=new_codes,
        require_2fa=require_2fa,
    )


@bp.post("/profil/securite/2fa/activer")
@user_required
def security_2fa_start():
    db = get_db()
    row = db.execute("SELECT totp_enabled FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    if row and row["totp_enabled"]:
        flash("La double authentification est déjà activée.", "info")
        return redirect(url_for("auth.security"))
    secret = generate_totp_secret()
    db.execute(
        "INSERT INTO totp_pending (user_id, secret, created_at) VALUES (?, ?, datetime('now')) "
        "ON CONFLICT(user_id) DO UPDATE SET secret = excluded.secret, created_at = datetime('now')",
        (g.user["id"], seal_secret(secret)),
    )
    db.commit()
    flash("Scannez le QR code ou saisissez la clé, puis confirmez avec un code à 6 chiffres.", "info")
    return redirect(url_for("auth.security"))


@bp.post("/profil/securite/2fa/confirmer")
@user_required
def security_2fa_confirm():
    db = get_db()
    code = (request.form.get("code") or "").strip()
    pending = db.execute("SELECT secret FROM totp_pending WHERE user_id = ?", (g.user["id"],)).fetchone()
    if not pending:
        flash("Aucune activation 2FA en cours. Recommencez.", "error")
        return redirect(url_for("auth.security"))
    secret = unseal_secret(pending["secret"])
    step = verify_totp_step(secret, code) if secret else None
    if step is None:
        flash("Code incorrect. Vérifiez l'heure de votre téléphone et réessayez.", "error")
        return redirect(url_for("auth.security"))
    sealed = seal_secret(secret)
    db.execute(
        "UPDATE users SET totp_enabled = 1, totp_secret = ?, totp_confirmed_at = datetime('now'), "
        "totp_last_step = ? WHERE id = ?",
        (sealed, step, g.user["id"]),
    )
    db.execute("DELETE FROM totp_pending WHERE user_id = ?", (g.user["id"],))
    codes = generate_backup_codes()
    store_backup_codes(db, g.user["id"], codes)
    log_activity(db, "securite", "user", g.user["id"], "Double authentification activée")
    db.commit()
    session["new_backup_codes"] = codes
    flash("Double authentification activée. Conservez vos codes de secours en lieu sûr.", "success")
    return redirect(url_for("auth.security"))


@bp.post("/profil/securite/2fa/desactiver")
@user_required
def security_2fa_disable():
    db = get_db()
    user = db.execute(
        "SELECT password_hash, totp_enabled, totp_secret, totp_last_step, is_superadmin FROM users WHERE id = ?",
        (g.user["id"],),
    ).fetchone()
    if not user or not user["totp_enabled"]:
        flash("La double authentification n'est pas activée.", "info")
        return redirect(url_for("auth.security"))
    if current_app.config.get("REQUIRE_SUPERADMIN_2FA") and user["is_superadmin"]:
        flash("La double authentification est obligatoire pour le compte superadmin.", "error")
        return redirect(url_for("auth.security"))
    if current_app.config.get("REQUIRE_ADMIN_2FA") and g.user.get("role") == "admin":
        flash("La double authentification est obligatoire pour les comptes administrateur.", "error")
        return redirect(url_for("auth.security"))
    password = request.form.get("password") or ""
    code = (request.form.get("code") or "").strip()
    if not check_password_hash(user["password_hash"], password):
        flash("Mot de passe incorrect.", "error")
        return redirect(url_for("auth.security"))
    secret = unseal_secret(user["totp_secret"])
    step = verify_totp_step(secret, code) if secret and code.isdigit() else None
    valid = step is not None and step > int(user["totp_last_step"] or 0)
    if not valid and code and consume_backup_code(db, g.user["id"], code):
        valid = True
    if not valid:
        flash("Code de vérification incorrect.", "error")
        return redirect(url_for("auth.security"))
    db.execute(
        "UPDATE users SET totp_enabled = 0, totp_secret = '', totp_confirmed_at = NULL, totp_last_step = 0 "
        "WHERE id = ?",
        (g.user["id"],),
    )
    db.execute("DELETE FROM user_backup_codes WHERE user_id = ?", (g.user["id"],))
    db.execute("DELETE FROM totp_pending WHERE user_id = ?", (g.user["id"],))
    log_activity(db, "securite", "user", g.user["id"], "Double authentification désactivée")
    db.commit()
    flash("Double authentification désactivée.", "success")
    return redirect(url_for("auth.security"))


@bp.post("/profil/securite/codes")
@user_required
def security_regenerate_codes():
    db = get_db()
    user = db.execute(
        "SELECT password_hash, totp_enabled FROM users WHERE id = ?", (g.user["id"],)
    ).fetchone()
    if not user or not user["totp_enabled"]:
        flash("Activez d'abord la double authentification.", "error")
        return redirect(url_for("auth.security"))
    if not check_password_hash(user["password_hash"], request.form.get("password") or ""):
        flash("Mot de passe incorrect.", "error")
        return redirect(url_for("auth.security"))
    codes = generate_backup_codes()
    store_backup_codes(db, g.user["id"], codes)
    log_activity(db, "securite", "user", g.user["id"], "Codes de secours 2FA régénérés")
    db.commit()
    session["new_backup_codes"] = codes
    flash("Nouveaux codes de secours générés. Les anciens ne sont plus valides.", "success")
    return redirect(url_for("auth.security"))


@bp.post("/profil/securite/sessions/revoquer")
@user_required
def security_revoke_session():
    db = get_db()
    sid = (request.form.get("session_id") or "").strip()
    if not sid:
        flash("Session introuvable.", "error")
        return redirect(url_for("auth.security"))
    is_current = sid == session.get("session_id")
    revoke_session(db, g.user["id"], sid)
    log_activity(db, "securite", "session", g.user["id"], "Session révoquée")
    db.commit()
    if is_current:
        session.clear()
        flash("Votre session a été fermée.", "success")
        return redirect(url_for("auth.login"))
    flash("Session révoquée.", "success")
    return redirect(url_for("auth.security"))


@bp.post("/profil/securite/sessions/revoquer-tout")
@user_required
def security_revoke_others():
    db = get_db()
    revoke_all_sessions(db, g.user["id"], keep_session_id=session.get("session_id"))
    log_activity(db, "securite", "session", g.user["id"], "Autres sessions révoquées")
    db.commit()
    flash("Toutes les autres sessions ont été déconnectées.", "success")
    return redirect(url_for("auth.security"))
