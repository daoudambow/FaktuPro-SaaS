"""Authentification SaaS, inscription, vérification e-mail et profil."""
from __future__ import annotations

import secrets
from datetime import date

from flask import Blueprint, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .currency import CURRENCIES, DEFAULT_CURRENCY
from .db import get_db
from .decorators import login_required
from .emails import absolute_url, send_email
from .tenancy import active_company_for_user, create_company_for_user
from .tokens import consume_auth_token, create_auth_token, find_auth_token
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


def _start_session(user, epoch: int, company_id: int | None = None) -> None:
    session.clear()
    session.permanent = True
    session["_csrf"] = secrets.token_urlsafe(32)
    session["user_id"] = user["id"]
    session["session_epoch"] = int(epoch)
    if company_id:
        session["company_id"] = int(company_id)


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


def _send_verification_email(db, user) -> None:
    token = create_auth_token(db, user["id"], "verify_email", hours=48)
    link = absolute_url("auth.verify_email", token=token)
    send_email(
        user["email"],
        "Vérifiez votre adresse e-mail — FaktuPro",
        f"Bonjour {user['name']},\n\nConfirmez votre adresse e-mail en ouvrant ce lien :\n{link}\n\n"
        "Ce lien expire dans 48 heures. Si vous n'êtes pas à l'origine de cette inscription, ignorez ce message.",
    )


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    db = get_db()
    user_count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count > 0:
        if g.get("user"):
            return redirect(url_for("main.dashboard"))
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
            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, is_superadmin, email_verified_at) "
                "VALUES (?, ?, ?, 'admin', 1, 1, datetime('now'))",
                (data["name"], data["email"], generate_password_hash(password)),
            )
            user_id = cur.lastrowid
            company_id = create_company_for_user(
                db, user_id, data["company_name"], data["base_currency"], data["country"], "", "professional", 14
            )
            user = {"id": user_id, "name": data["name"], "email": data["email"], "role": "admin"}
            g.user = dict(user, is_superadmin=1)
            g.company = active_company_for_user(db, user_id, company_id)
            log_activity(db, "setup", "user", user_id, "Création du compte administrateur initial")
            db.commit()
            _start_session(user, 0, company_id)
            flash("Bienvenue ! Votre espace est prêt. Pensez à renseigner les paramètres de votre entreprise.", "success")
            return redirect(url_for("main.dashboard"))

    return render_template("auth/setup.html", data=data, errors=errors, currencies=CURRENCIES)


@bp.route("/inscription", methods=["GET", "POST"])
def register():
    if g.get("user"):
        return redirect(url_for("main.dashboard"))
    data = {
        "name": "", "email": "", "company_name": "", "country": "", "legal_form": "",
        "base_currency": DEFAULT_CURRENCY,
    }
    errors = {}
    if request.method == "POST":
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
        db = get_db()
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
            g.user = dict(user, is_superadmin=0)
            g.company = active_company_for_user(db, user_id, company_id)
            _send_verification_email(db, user)
            log_activity(db, "inscription", "entreprise", company_id, f"Création de l'espace {data['company_name']}")
            db.commit()
            _start_session(user, 0, company_id)
            flash("Bienvenue ! Votre essai gratuit de 14 jours a démarré. Vérifiez votre adresse e-mail.", "success")
            return redirect(url_for("main.dashboard"))

    return render_template("auth/register.html", data=data, errors=errors, currencies=CURRENCIES)


@bp.get("/verifier-email/<token>")
def verify_email(token: str):
    db = get_db()
    row = consume_auth_token(db, token, "verify_email")
    if not row:
        flash("Lien de vérification invalide ou expiré.", "error")
        return redirect(url_for("main.dashboard") if g.get("user") else url_for("auth.login"))
    db.execute("UPDATE users SET email_verified_at = datetime('now') WHERE id = ?", (row["user_id"],))
    log_activity(db, "verification_email", "user", row["user_id"], "Adresse e-mail vérifiée")
    db.commit()
    flash("Votre adresse e-mail est vérifiée.", "success")
    return redirect(url_for("main.dashboard") if g.get("user") else url_for("auth.login"))


@bp.post("/renvoyer-verification")
@login_required
def resend_verification():
    db = get_db()
    user = db.execute("SELECT id, name, email, email_verified_at FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    if user and user["email_verified_at"]:
        flash("Votre adresse e-mail est déjà vérifiée.", "info")
    else:
        _send_verification_email(db, user)
        db.commit()
        flash("Un nouvel e-mail de vérification a été envoyé.", "success")
    return redirect(request.referrer or url_for("main.dashboard"))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.get("user"):
        return redirect(url_for("main.dashboard"))

    next_param = safe_next_url(request.values.get("next"), "")
    email = ""
    if request.method == "POST":
        email = clean_line(request.form.get("email"), 160).lower()
        password = request.form.get("password") or ""

        db = get_db()
        ip_key = f"login-ip:{client_ip()}"
        mail_key = f"login-mail:{email}"
        if _login_attempt_count(db, ip_key) >= 15 or (email and _login_attempt_count(db, mail_key) >= 6):
            flash("Trop de tentatives de connexion. Réessayez dans quelques minutes.", "error")
            return render_template("auth/login.html", email=email, next_url=next_param), 429

        user = db.execute(
            "SELECT id, name, email, password_hash, role, is_active, session_epoch, is_superadmin "
            "FROM users WHERE LOWER(email) = ?",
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

        db.execute("DELETE FROM login_attempts WHERE scope_key = ?", (mail_key,))
        db.execute("UPDATE users SET last_login = datetime('now') WHERE id = ?", (user["id"],))
        company = active_company_for_user(db, user["id"])
        g.user = {
            "id": user["id"], "name": user["name"], "email": user["email"], "role": user["role"],
            "is_superadmin": int(user["is_superadmin"] or 0),
        }
        g.company = company
        if company:
            g.user["role"] = company.get("role") or "agent"
            g.user["company_id"] = company["id"]
            db.execute("UPDATE users SET last_company_id = ? WHERE id = ?", (company["id"], user["id"]))
        log_activity(db, "connexion", "user", user["id"], "Connexion réussie")
        db.commit()
        _start_session(user, user["session_epoch"], company["id"] if company else None)
        flash(f"Bon retour, {user['name'].split()[0]} !", "success")
        return redirect(next_param or url_for("main.dashboard"))

    return render_template("auth/login.html", email=email, next_url=next_param)


@bp.post("/logout")
@login_required
def logout():
    db = get_db()
    log_activity(db, "deconnexion", "user", g.user["id"], "Déconnexion")
    db.commit()
    session.clear()
    session["_csrf"] = secrets.token_urlsafe(32)
    flash("Vous êtes déconnecté.", "success")
    return redirect(url_for("auth.login"))


@bp.route("/mot-de-passe-oublie", methods=["GET", "POST"])
def forgot_password():
    if g.get("user"):
        return redirect(url_for("main.dashboard"))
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
                    "Réinitialisation de votre mot de passe — FaktuPro",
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
            user = db.execute("SELECT session_epoch FROM users WHERE id = ?", (row["user_id"],)).fetchone()
            db.execute(
                "UPDATE users SET password_hash = ?, session_epoch = session_epoch + 1 WHERE id = ?",
                (generate_password_hash(password), row["user_id"]),
            )
            log_activity(db, "reinitialisation", "user", row["user_id"], "Mot de passe réinitialisé")
            db.commit()
            flash("Votre mot de passe a été réinitialisé. Vous pouvez vous connecter.", "success")
            return redirect(url_for("auth.login"))
    return render_template("auth/reset_password.html", errors=errors, token=token)


@bp.get("/profil")
@login_required
def profile():
    db = get_db()
    row = db.execute(
        "SELECT id, name, email, role, created_at, last_login, email_verified_at FROM users WHERE id = ?",
        (g.user["id"],),
    ).fetchone()
    return render_template("auth/profile.html", profile=row)


@bp.post("/profil")
@login_required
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
@login_required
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
    log_activity(db, "mot_de_passe", "profil", g.user["id"], "Changement du mot de passe")
    db.commit()
    session["session_epoch"] = new_epoch
    flash("Mot de passe modifié. Vos autres sessions ont été déconnectées.", "success")
    return redirect(url_for("auth.profile"))
