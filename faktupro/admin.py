"""Administration : utilisateurs, journal d'activité et paramètres."""
from __future__ import annotations

import math
import re
import secrets
from pathlib import Path

from flask import Blueprint, abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import generate_password_hash

from .db import get_db
from .decorators import admin_required
from .utils import (
    PAYMENT_METHODS,
    ROLE_LABELS,
    branding_dir,
    clean_line,
    clean_text,
    get_settings,
    is_valid_email,
    log_activity,
    parse_int,
    parse_tax_rate,
    password_problem,
    save_settings,
)

bp = Blueprint("admin", __name__, url_prefix="/admin")

SETTING_FIELDS = (
    "company_name", "company_legal_form", "company_capital", "company_slogan",
    "company_address", "company_city", "company_country", "company_phone",
    "company_whatsapp", "company_email", "company_website",
    "company_ninea", "company_rccm", "company_bank", "company_logo",
    "invoice_prefix", "default_tax_rate", "payment_terms_days",
    "default_payment_method", "invoice_notes", "invoice_terms", "invoice_footer",
    "default_stock_alert",
)

ALLOWED_LOGO_EXTENSIONS = {"png": "png", "jpg": "jpg", "jpeg": "jpg", "webp": "webp"}
MAX_LOGO_BYTES = 1024 * 1024


def _valid_logo_bytes(blob: bytes, ext: str) -> bool:
    if ext == "png":
        return blob.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == "jpg":
        return blob.startswith(b"\xff\xd8\xff")
    if ext == "webp":
        return len(blob) >= 12 and blob[:4] == b"RIFF" and blob[8:12] == b"WEBP"
    return False


def _delete_logo(filename: str) -> None:
    if not filename:
        return
    try:
        (branding_dir() / Path(filename).name).unlink()
    except OSError:
        pass


@bp.get("/utilisateurs")
@admin_required
def users():
    db = get_db()
    rows = db.execute(
        "SELECT id, name, email, role, is_active, created_at, last_login FROM users "
        "ORDER BY (role = 'admin') DESC, name COLLATE NOCASE"
    ).fetchall()
    return render_template("admin/users.html", users=rows, roles=ROLE_LABELS)


@bp.route("/utilisateurs/nouveau", methods=["GET", "POST"])
@admin_required
def user_create():
    data = {"name": "", "email": "", "role": "agent", "is_active": 1}
    errors: dict = {}
    if request.method == "POST":
        data = {
            "name": clean_line(request.form.get("name"), 120),
            "email": clean_line(request.form.get("email"), 160).lower(),
            "role": request.form.get("role", "agent"),
            "is_active": 1 if request.form.get("is_active") else 0,
        }
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""
        if data["role"] not in ROLE_LABELS:
            errors["role"] = "Rôle invalide."
        if not data["name"]:
            errors["name"] = "Le nom complet est obligatoire."
        if not is_valid_email(data["email"]):
            errors["email"] = "Adresse e-mail invalide."
        problem = password_problem(password)
        if problem:
            errors["password"] = problem
        elif password != confirm:
            errors["confirm_password"] = "Les deux mots de passe ne correspondent pas."

        db = get_db()
        if "email" not in errors:
            dup = db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (data["email"],)).fetchone()
            if dup:
                errors["email"] = "Cette adresse e-mail est déjà utilisée."
        if not errors:
            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active) VALUES (?, ?, ?, ?, ?)",
                (data["name"], data["email"], generate_password_hash(password), data["role"], data["is_active"]),
            )
            log_activity(db, "creation", "utilisateur", cur.lastrowid, f"{data['name']} ({data['role']})")
            db.commit()
            flash(f"Utilisateur « {data['name']} » créé.", "success")
            return redirect(url_for("admin.users"))
    return render_template("admin/user_form.html", data=data, errors=errors, user=None, roles=ROLE_LABELS)


@bp.route("/utilisateurs/<int:user_id>/modifier", methods=["GET", "POST"])
@admin_required
def user_edit(user_id: int):
    db = get_db()
    user = db.execute(
        "SELECT id, name, email, role, is_active, session_epoch FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    if not user:
        abort(404)

    data = {
        "name": user["name"],
        "email": user["email"],
        "role": user["role"],
        "is_active": user["is_active"],
    }
    errors: dict = {}
    if request.method == "POST":
        data = {
            "name": clean_line(request.form.get("name"), 120),
            "email": clean_line(request.form.get("email"), 160).lower(),
            "role": request.form.get("role", "agent"),
            "is_active": 1 if request.form.get("is_active") else 0,
        }
        new_password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""

        if data["role"] not in ROLE_LABELS:
            errors["role"] = "Rôle invalide."
        if not data["name"]:
            errors["name"] = "Le nom complet est obligatoire."
        if not is_valid_email(data["email"]):
            errors["email"] = "Adresse e-mail invalide."
        if "email" not in errors:
            dup = db.execute(
                "SELECT id FROM users WHERE LOWER(email) = ? AND id != ?", (data["email"], user_id)
            ).fetchone()
            if dup:
                errors["email"] = "Cette adresse e-mail est déjà utilisée."

        is_self = user_id == g.user["id"]
        if is_self and (data["role"] != "admin" or not data["is_active"]):
            errors["role"] = "Vous ne pouvez pas désactiver ni retirer le rôle administrateur de votre propre compte."

        was_active_admin = user["role"] == "admin" and user["is_active"] == 1
        will_be_active_admin = data["role"] == "admin" and data["is_active"] == 1
        if was_active_admin and not will_be_active_admin:
            other_admins = db.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1 AND id != ?", (user_id,)
            ).fetchone()[0]
            if other_admins == 0:
                errors["role"] = "Impossible : il doit rester au moins un administrateur actif."

        if new_password:
            problem = password_problem(new_password)
            if problem:
                errors["password"] = problem
            elif new_password != confirm:
                errors["confirm_password"] = "Les deux mots de passe ne correspondent pas."

        if not errors:
            epoch = int(user["session_epoch"])
            params: list = [data["name"], data["email"], data["role"], data["is_active"]]
            if new_password:
                epoch += 1
                params.extend([generate_password_hash(new_password), epoch])
                sql = (
                    "UPDATE users SET name = ?, email = ?, role = ?, is_active = ?, "
                    "password_hash = ?, session_epoch = ? WHERE id = ?"
                )
            else:
                invalidate = (not data["is_active"]) and user["is_active"] == 1
                if invalidate:
                    epoch += 1
                    params.append(epoch)
                    sql = (
                        "UPDATE users SET name = ?, email = ?, role = ?, is_active = ?, "
                        "session_epoch = ? WHERE id = ?"
                    )
                else:
                    sql = "UPDATE users SET name = ?, email = ?, role = ?, is_active = ? WHERE id = ?"
            params.append(user_id)
            db.execute(sql, params)
            if is_self and new_password:
                session["session_epoch"] = epoch
            log_activity(
                db, "modification", "utilisateur", user_id,
                f"{data['name']} — rôle {data['role']} — {'actif' if data['is_active'] else 'désactivé'}",
            )
            db.commit()
            flash(f"Utilisateur « {data['name']} » mis à jour.", "success")
            return redirect(url_for("admin.users"))
    return render_template(
        "admin/user_form.html", data=data, errors=errors, user=user, roles=ROLE_LABELS
    )


@bp.get("/journal")
@admin_required
def journal():
    db = get_db()
    per_page = 30
    page = parse_int(request.args.get("page"), 1, 100000) or 1
    total = db.execute("SELECT COUNT(*) FROM activity_log").fetchone()[0]
    pages = max(1, math.ceil(total / per_page))
    page = min(page, pages)
    rows = db.execute(
        "SELECT * FROM activity_log ORDER BY id DESC LIMIT ? OFFSET ?",
        (per_page, (page - 1) * per_page),
    ).fetchall()
    return render_template("admin/journal.html", logs=rows, page=page, pages=pages, total=total)


@bp.route("/parametres", methods=["GET", "POST"])
@admin_required
def settings():
    db = get_db()
    current = get_settings(db)
    data = dict(current)
    errors: dict = {}
    if request.method == "POST":
        data = {
            "company_name": clean_line(request.form.get("company_name"), 120),
            "company_legal_form": clean_line(request.form.get("company_legal_form"), 60),
            "company_capital": clean_line(request.form.get("company_capital"), 60),
            "company_slogan": clean_line(request.form.get("company_slogan"), 160),
            "company_address": clean_line(request.form.get("company_address"), 240),
            "company_city": clean_line(request.form.get("company_city"), 80),
            "company_country": clean_line(request.form.get("company_country"), 80),
            "company_phone": clean_line(request.form.get("company_phone"), 40),
            "company_whatsapp": clean_line(request.form.get("company_whatsapp"), 40),
            "company_email": clean_line(request.form.get("company_email"), 160).lower(),
            "company_website": clean_line(request.form.get("company_website"), 200),
            "company_ninea": clean_line(request.form.get("company_ninea"), 60),
            "company_rccm": clean_line(request.form.get("company_rccm"), 60),
            "company_bank": clean_line(request.form.get("company_bank"), 200),
            "company_logo": current.get("company_logo", ""),
            "invoice_prefix": clean_line(request.form.get("invoice_prefix"), 20).upper(),
            "default_tax_rate": clean_line(request.form.get("default_tax_rate"), 10),
            "payment_terms_days": clean_line(request.form.get("payment_terms_days"), 10),
            "default_payment_method": clean_line(request.form.get("default_payment_method"), 40),
            "invoice_notes": clean_text(request.form.get("invoice_notes"), 1000),
            "invoice_terms": clean_text(request.form.get("invoice_terms"), 1000),
            "invoice_footer": clean_text(request.form.get("invoice_footer"), 400),
            "default_stock_alert": clean_line(request.form.get("default_stock_alert"), 10),
        }
        if not data["company_name"]:
            errors["company_name"] = "Le nom de l'entreprise est obligatoire."
        if data["company_email"] and not is_valid_email(data["company_email"]):
            errors["company_email"] = "Adresse e-mail invalide."
        website = data["company_website"]
        if website and "://" not in website:
            website = "https://" + website
            data["company_website"] = website
        if website and not re.match(r"^https?://[^\s]+$", website, re.I):
            errors["company_website"] = "Adresse web invalide (ex. https://www.entreprise.com)."
        prefix = data["invoice_prefix"]
        if not prefix or not prefix.replace("-", "").isalnum() or len(prefix) > 10:
            errors["invoice_prefix"] = "Préfixe invalide (lettres/chiffres, 10 caractères max)."
        rate = parse_tax_rate(data["default_tax_rate"])
        if rate is None:
            errors["default_tax_rate"] = "Taux de TVA invalide (0 à 100)."
        else:
            data["default_tax_rate"] = f"{rate:g}"
        terms = parse_int(data["payment_terms_days"], 0, 365)
        if terms is None:
            errors["payment_terms_days"] = "Délai de paiement invalide (0 à 365 jours)."
        else:
            data["payment_terms_days"] = str(terms)

        method = data["default_payment_method"] or current.get("default_payment_method", "Espèces")
        if method not in PAYMENT_METHODS:
            errors["default_payment_method"] = "Mode de paiement invalide."
        data["default_payment_method"] = method

        if data["default_stock_alert"] == "":
            fallback_alert = parse_int(current.get("default_stock_alert", "5"), 0, 1_000_000)
            data["default_stock_alert"] = str(fallback_alert if fallback_alert is not None else 5)
        else:
            alert = parse_int(data["default_stock_alert"], 0, 1_000_000)
            if alert is None:
                errors["default_stock_alert"] = "Seuil d'alerte invalide (entier entre 0 et 1 000 000)."
            else:
                data["default_stock_alert"] = str(alert)

        logo_bytes = None
        logo_ext = ""
        logo_file = request.files.get("company_logo")
        if logo_file and logo_file.filename:
            raw_ext = logo_file.filename.rsplit(".", 1)[-1].lower() if "." in logo_file.filename else ""
            ext = ALLOWED_LOGO_EXTENSIONS.get(raw_ext, "")
            if not ext:
                errors["company_logo"] = "Format de logo invalide (PNG, JPG ou WebP)."
            else:
                blob = logo_file.read(MAX_LOGO_BYTES + 1)
                if len(blob) > MAX_LOGO_BYTES:
                    errors["company_logo"] = "Le logo ne doit pas dépasser 1 Mo."
                elif len(blob) < 16 or not _valid_logo_bytes(blob, ext):
                    errors["company_logo"] = "Le fichier envoyé n'est pas une image valide."
                else:
                    logo_bytes, logo_ext = blob, ext

        if not errors:
            try:
                old_logo = current.get("company_logo", "")
                new_logo = old_logo
                if logo_bytes:
                    folder = branding_dir()
                    folder.mkdir(parents=True, exist_ok=True)
                    new_logo = f"logo_{secrets.token_hex(8)}.{logo_ext}"
                    (folder / new_logo).write_bytes(logo_bytes)
                elif request.form.get("remove_logo"):
                    new_logo = ""
                data["company_logo"] = new_logo
                if old_logo and old_logo != new_logo:
                    _delete_logo(old_logo)
                save_settings(db, {field: data.get(field, "") for field in SETTING_FIELDS})
                log_activity(db, "modification", "parametres", None, "Paramètres de l'entreprise mis à jour")
                db.commit()
                flash("Paramètres enregistrés.", "success")
                return redirect(url_for("admin.settings"))
            except OSError:
                db.rollback()
                errors["company_logo"] = "Impossible d'enregistrer le logo. Vérifiez les droits d'écriture du dossier."

    return render_template("admin/settings.html", data=data, errors=errors, payment_methods=PAYMENT_METHODS)
