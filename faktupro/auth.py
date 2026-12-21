"""Authentification, premier démarrage et profil utilisateur."""
from __future__ import annotations

import secrets

from flask import Blueprint, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .db import get_db
from .decorators import login_required
from .utils import (
    clean_line,
    client_ip,
    is_valid_email,
    log_activity,
    password_problem,
    rate_limiter,
    safe_next_url,
)

bp = Blueprint("auth", __name__)

_DUMMY_HASH = generate_password_hash("faktupro-dummy-password-2026")


def _start_session(user, epoch: int) -> None:
    session.clear()
    session.permanent = True
    session["_csrf"] = secrets.token_urlsafe(32)
    session["user_id"] = user["id"]
    session["session_epoch"] = int(epoch)


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    db = get_db()
    user_count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count > 0:
        if g.get("user"):
            return redirect(url_for("main.dashboard"))
        return redirect(url_for("auth.login"))

    data = {"name": "", "email": ""}
    errors = {}
    if request.method == "POST":
        data["name"] = clean_line(request.form.get("name"), 120)
        data["email"] = clean_line(request.form.get("email"), 160).lower()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""

        if not data["name"]:
            errors["name"] = "Le nom complet est obligatoire."
        if not is_valid_email(data["email"]):
            errors["email"] = "Adresse e-mail invalide."
        problem = password_problem(password)
        if problem:
            errors["password"] = problem
        elif password != confirm:
            errors["confirm_password"] = "Les deux mots de passe ne correspondent pas."

        if not errors:
            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active) VALUES (?, ?, ?, 'admin', 1)",
                (data["name"], data["email"], generate_password_hash(password)),
            )
            db.commit()
            user = {"id": cur.lastrowid, "name": data["name"], "email": data["email"]}
            g.user = user
            log_activity(db, "setup", "user", user["id"], "Création du compte administrateur initial")
            db.commit()
            _start_session(user, 0)
            session["session_epoch"] = 0
            flash("Bienvenue ! Votre espace est prêt. Pensez à renseigner les paramètres de votre entreprise.", "success")
            return redirect(url_for("main.dashboard"))

    return render_template("auth/setup.html", data=data, errors=errors)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.get("user"):
        return redirect(url_for("main.dashboard"))

    next_param = safe_next_url(request.values.get("next"), "")
    email = ""
    if request.method == "POST":
        email = clean_line(request.form.get("email"), 160).lower()
        password = request.form.get("password") or ""

        ip_key = f"login-ip:{client_ip()}"
        mail_key = f"login-mail:{email}"
        if rate_limiter.hit(ip_key, 12, 600) or (email and rate_limiter.hit(mail_key, 6, 600)):
            flash("Trop de tentatives de connexion. Réessayez dans quelques minutes.", "error")
            return render_template("auth/login.html", email=email, next_url=next_param), 429

        db = get_db()
        user = db.execute(
            "SELECT id, name, email, password_hash, role, is_active, session_epoch FROM users WHERE LOWER(email) = ?",
            (email,),
        ).fetchone()

        hash_to_check = user["password_hash"] if user else _DUMMY_HASH
        password_ok = check_password_hash(hash_to_check, password)

        if not user or not password_ok or not user["is_active"]:
            flash("Adresse e-mail ou mot de passe incorrect.", "error")
            return render_template("auth/login.html", email=email, next_url=next_param)

        rate_limiter.reset(mail_key)
        db.execute("UPDATE users SET last_login = datetime('now') WHERE id = ?", (user["id"],))
        g.user = {"id": user["id"], "name": user["name"], "email": user["email"], "role": user["role"]}
        log_activity(db, "connexion", "user", user["id"], "Connexion réussie")
        db.commit()
        _start_session(user, user["session_epoch"])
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


@bp.get("/profil")
@login_required
def profile():
    db = get_db()
    row = db.execute(
        "SELECT id, name, email, role, created_at, last_login FROM users WHERE id = ?",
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
