"""Espaces de travail multi-entreprises et acceptation des invitations."""
from __future__ import annotations

import secrets

from flask import Blueprint, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import generate_password_hash

from .billing import quota_problem
from .currency import CURRENCIES, DEFAULT_CURRENCY
from .db import get_db
from .decorators import user_required, verified_email_required
from .security import start_user_session
from .tenancy import active_company_for_user, create_company_for_user, user_companies
from .tokens import find_invitation
from .utils import clean_line, log_activity, password_problem

bp = Blueprint("companies", __name__, url_prefix="/entreprises")
invite_bp = Blueprint("invitations", __name__)


@bp.get("")
@user_required
def index():
    db = get_db()
    rows = user_companies(db, g.user["id"])
    return render_template("companies/index.html", companies=rows)


@bp.route("/nouvelle", methods=["GET", "POST"])
@verified_email_required
def onboarding():
    db = get_db()
    existing = db.execute("SELECT COUNT(*) FROM memberships WHERE user_id = ? AND is_active = 1", (g.user["id"],)).fetchone()[0]
    if existing >= 5:
        flash("Vous avez atteint la limite de 5 entreprises par compte utilisateur.", "error")
        return redirect(url_for("companies.index"))
    data = {"name": "", "legal_form": "", "country": "", "base_currency": DEFAULT_CURRENCY}
    errors = {}
    if request.method == "POST":
        data = {
            "name": clean_line(request.form.get("name"), 120),
            "legal_form": clean_line(request.form.get("legal_form"), 60),
            "country": clean_line(request.form.get("country"), 80),
            "base_currency": (request.form.get("base_currency") or DEFAULT_CURRENCY).upper(),
        }
        if not data["name"]:
            errors["name"] = "Le nom de l'entreprise est obligatoire."
        if data["base_currency"] not in CURRENCIES:
            errors["base_currency"] = "Devise invalide."
        if not errors:
            company_id = create_company_for_user(
                db, g.user["id"], data["name"], data["base_currency"], data["country"], data["legal_form"]
            )
            company = active_company_for_user(db, g.user["id"], company_id)
            g.company = company
            session["company_id"] = company_id
            log_activity(db, "creation", "entreprise", company_id, f"Entreprise {data['name']} créée")
            db.commit()
            flash(f"L'entreprise « {data['name']} » est prête. Votre essai gratuit de 14 jours a démarré.", "success")
            return redirect(url_for("main.dashboard"))
    return render_template("companies/form.html", data=data, errors=errors, currencies=CURRENCIES)


@bp.post("/<int:company_id>/selectionner")
@user_required
def select(company_id: int):
    db = get_db()
    company = active_company_for_user(db, g.user["id"], company_id)
    if not company or int(company["id"]) != int(company_id):
        flash("Vous n'avez pas accès à cette entreprise.", "error")
        return redirect(url_for("companies.index"))
    session["company_id"] = company["id"]
    db.execute("UPDATE users SET last_company_id = ? WHERE id = ?", (company["id"], g.user["id"]))
    db.commit()
    flash(f"Entreprise active : {company['name']}.", "success")
    return redirect(url_for("main.dashboard"))


def _accept_invitation(db, invitation, user_id: int, role: str | None = None) -> None:
    membership = db.execute(
        "SELECT id FROM memberships WHERE company_id = ? AND user_id = ?",
        (invitation["company_id"], user_id),
    ).fetchone()
    if membership:
        db.execute(
            "UPDATE memberships SET role = ?, is_active = 1 WHERE id = ?",
            (role or invitation["role"], membership["id"]),
        )
    else:
        db.execute(
            "INSERT INTO memberships (company_id, user_id, role, is_active) VALUES (?, ?, ?, 1)",
            (invitation["company_id"], user_id, role or invitation["role"]),
        )
    db.execute("UPDATE invitations SET accepted_at = datetime('now') WHERE id = ?", (invitation["id"],))
    db.execute("UPDATE users SET last_company_id = ? WHERE id = ?", (invitation["company_id"], user_id))


@invite_bp.route("/invitation/<token>", methods=["GET", "POST"])
def accept(token: str):
    db = get_db()
    invitation = find_invitation(db, token)
    if not invitation:
        flash("Invitation invalide ou expirée.", "error")
        return redirect(url_for("auth.login"))

    errors = {}
    if request.method == "POST":
        if g.get("user"):
            if not g.user.get("email_verified_at"):
                flash("Vérifiez votre adresse e-mail pour accepter cette invitation.", "warning")
                return redirect(url_for("auth.security"))
            if g.user["email"].lower() != invitation["email"].lower():
                flash("Cette invitation a été émise pour une autre adresse e-mail.", "error")
                return redirect(url_for("invitations.accept", token=token))
            problem = quota_problem(db, invitation["company_id"], "users", 1)
            already = db.execute(
                "SELECT 1 FROM memberships WHERE company_id = ? AND user_id = ?",
                (invitation["company_id"], g.user["id"]),
            ).fetchone()
            if problem and not already:
                flash(problem, "error")
                return redirect(url_for("invitations.accept", token=token))
            _accept_invitation(db, invitation, g.user["id"])
            company = active_company_for_user(db, g.user["id"], invitation["company_id"])
            g.company = company
            session["company_id"] = invitation["company_id"]
            log_activity(db, "invitation", "utilisateur", g.user["id"], f"A rejoint {invitation['company_name']}")
            db.commit()
            flash(f"Vous avez rejoint l'entreprise « {invitation['company_name']} ».", "success")
            return redirect(url_for("main.dashboard"))

        name = clean_line(request.form.get("name"), 120)
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""
        if not name:
            errors["name"] = "Le nom complet est obligatoire."
        problem = password_problem(password)
        if problem:
            errors["password"] = problem
        elif password != confirm:
            errors["confirm_password"] = "Les deux mots de passe ne correspondent pas."
        existing = db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (invitation["email"],)).fetchone()
        if existing:
            errors["email"] = "Un compte existe déjà pour cette adresse. Connectez-vous puis rouvrez le lien d'invitation."
        quota = quota_problem(db, invitation["company_id"], "users", 1)
        if quota and not existing:
            errors["quota"] = quota
        if not errors:
            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, email_verified_at) "
                "VALUES (?, ?, ?, ?, 1, datetime('now'))",
                (name, invitation["email"], generate_password_hash(password), invitation["role"]),
            )
            user_id = cur.lastrowid
            _accept_invitation(db, invitation, user_id)
            user = {"id": user_id, "name": name, "email": invitation["email"], "role": invitation["role"]}
            g.user = dict(user, is_superadmin=0)
            g.company = active_company_for_user(db, user_id, invitation["company_id"])
            log_activity(db, "invitation", "utilisateur", user_id, f"A rejoint {invitation['company_name']}")
            db.commit()
            start_user_session(
                db, user, 0, invitation["company_id"],
                request.remote_addr or "", request.headers.get("User-Agent", ""),
            )
            db.commit()
            flash(f"Bienvenue ! Vous avez rejoint « {invitation['company_name']} ».", "success")
            return redirect(url_for("main.dashboard"))

    return render_template("companies/invitation.html", invitation=invitation, token=token, errors=errors)
