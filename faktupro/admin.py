"""Administration : utilisateurs, journal d'activité, paramètres et devises."""
from __future__ import annotations

import csv
import io
import math
import re
import secrets
from pathlib import Path

from flask import Blueprint, Response, abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import generate_password_hash

from .billing import quota_problem
from .currency import CURRENCIES, parse_exchange_rate
from .db import get_db
from .decorators import admin_required
from .tenancy import company_users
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
        from .storage import delete_logo

        cid = g.company["id"] if g.get("company") else None
        if cid:
            delete_logo(cid, filename)
        else:
            (branding_dir() / Path(filename).name).unlink()
    except Exception:
        pass


def _company_currencies(db, cid: int, base_code: str) -> list[dict]:
    rows = db.execute(
        """
        SELECT cc.currency_code AS code, cc.rate_to_base, cu.name, cu.symbol, cu.decimals
        FROM company_currencies cc
        JOIN currencies cu ON cu.code = cc.currency_code
        WHERE cc.company_id = ?
        ORDER BY (cc.currency_code = ?) DESC, cu.name COLLATE NOCASE
        """,
        (cid, base_code),
    ).fetchall()
    return [dict(row) for row in rows]


@bp.get("/utilisateurs")
@admin_required
def users():
    db = get_db()
    rows = company_users(db, g.company["id"])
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
        cid = g.company["id"]
        if "email" not in errors:
            dup = db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (data["email"],)).fetchone()
            if dup:
                errors["email"] = "Cette adresse e-mail est déjà utilisée."
        if not errors:
            quota = quota_problem(db, cid, "users", 1)
            if quota:
                errors["quota"] = quota
        if not errors:
            cur = db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active, email_verified_at, last_company_id) "
                "VALUES (?, ?, ?, ?, ?, datetime('now'), ?)",
                (data["name"], data["email"], generate_password_hash(password), data["role"], data["is_active"], cid),
            )
            user_id = cur.lastrowid
            db.execute(
                "INSERT INTO memberships (company_id, user_id, role, is_active) VALUES (?, ?, ?, ?)",
                (cid, user_id, data["role"], data["is_active"]),
            )
            log_activity(db, "creation", "utilisateur", user_id, f"{data['name']} ({data['role']})")
            db.commit()
            flash(f"Utilisateur « {data['name']} » créé.", "success")
            return redirect(url_for("admin.users"))
    return render_template("admin/user_form.html", data=data, errors=errors, user=None, roles=ROLE_LABELS)


@bp.route("/utilisateurs/<int:user_id>/modifier", methods=["GET", "POST"])
@admin_required
def user_edit(user_id: int):
    db = get_db()
    cid = g.company["id"]
    user = db.execute(
        """
        SELECT u.id, u.name, u.email, u.session_epoch, u.is_active AS user_active,
               m.role AS role, m.is_active AS is_active
        FROM users u
        JOIN memberships m ON m.user_id = u.id AND m.company_id = ?
        WHERE u.id = ?
        """,
        (cid, user_id),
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
                "SELECT COUNT(*) FROM memberships WHERE company_id = ? AND role = 'admin' AND is_active = 1 AND user_id != ?",
                (cid, user_id),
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
            db.execute(
                "UPDATE memberships SET role = ?, is_active = ? WHERE company_id = ? AND user_id = ?",
                (data["role"], data["is_active"], cid, user_id),
            )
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
    cid = g.company["id"]
    per_page = 30
    page = parse_int(request.args.get("page"), 1, 100000) or 1
    total = db.execute("SELECT COUNT(*) FROM activity_log WHERE company_id = ?", (cid,)).fetchone()[0]
    pages = max(1, math.ceil(total / per_page))
    page = min(page, pages)
    rows = db.execute(
        "SELECT * FROM activity_log WHERE company_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
        (cid, per_page, (page - 1) * per_page),
    ).fetchall()
    return render_template("admin/journal.html", logs=rows, page=page, pages=pages, total=total)


def _csv_safe(value) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


@bp.get("/journal/export.csv")
@admin_required
def journal_export():
    db = get_db()
    cid = g.company["id"]
    rows = db.execute(
        "SELECT created_at, user_name, action, entity, entity_id, details, ip "
        "FROM activity_log WHERE company_id = ? ORDER BY id ASC",
        (cid,),
    ).fetchall()
    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Date", "Utilisateur", "Action", "Entité", "ID entité", "Détails", "Adresse IP"])
    for row in rows:
        writer.writerow([
            _csv_safe(row["created_at"]),
            _csv_safe(row["user_name"]),
            _csv_safe(row["action"]),
            _csv_safe(row["entity"]),
            row["entity_id"] if row["entity_id"] is not None else "",
            _csv_safe(row["details"]),
            _csv_safe(row["ip"]),
        ])
    log_activity(db, "export", "journal", None, f"{len(rows)} événement(s) exporté(s) en CSV")
    db.commit()
    return Response(
        buffer.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="faktupro_journal_audit.csv"'},
    )


@bp.route("/parametres", methods=["GET", "POST"])
@admin_required
def settings():
    db = get_db()
    cid = g.company["id"]
    current = get_settings(db)
    data = dict(current)
    errors: dict = {}
    company_row = db.execute("SELECT * FROM companies WHERE id = ?", (cid,)).fetchone()
    base_currency = (company_row["base_currency"] if company_row else "XOF") or "XOF"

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
        if "base_currency" in request.form:
            base_currency = (request.form.get("base_currency") or "").strip().upper()
        if not data["company_name"]:
            errors["company_name"] = "Le nom de l'entreprise est obligatoire."
        if base_currency not in CURRENCIES:
            errors["base_currency"] = "Devise de base invalide."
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
                    from .storage import save_logo

                    new_logo = f"logo_{secrets.token_hex(8)}.{logo_ext}"
                    save_logo(cid, new_logo, logo_bytes)
                elif request.form.get("remove_logo"):
                    new_logo = ""
                data["company_logo"] = new_logo
                if old_logo and old_logo != new_logo:
                    _delete_logo(old_logo)
                save_settings(db, {field: data.get(field, "") for field in SETTING_FIELDS})
                old_base = (company_row["base_currency"] if company_row else "XOF") or "XOF"
                db.execute(
                    "UPDATE companies SET name = ?, legal_form = ?, country = ?, base_currency = ?, "
                    "updated_at = datetime('now') WHERE id = ?",
                    (
                        data["company_name"], data["company_legal_form"], data["company_country"],
                        base_currency, cid,
                    ),
                )
                if base_currency != old_base:
                    db.execute("DELETE FROM company_currencies WHERE company_id = ?", (cid,))
                db.execute(
                    "INSERT INTO company_currencies (company_id, currency_code, rate_to_base) VALUES (?, ?, 1) "
                    "ON CONFLICT(company_id, currency_code) DO UPDATE SET rate_to_base = 1, updated_at = datetime('now') "
                    "WHERE company_currencies.currency_code = excluded.currency_code AND company_currencies.rate_to_base != 1",
                    (cid, base_currency),
                )
                # S'assure que la devise de base a bien un taux de 1.
                db.execute(
                    "UPDATE company_currencies SET rate_to_base = 1 WHERE company_id = ? AND currency_code = ?",
                    (cid, base_currency),
                )
                log_activity(db, "modification", "parametres", None, "Paramètres de l'entreprise mis à jour")
                db.commit()
                flash("Paramètres enregistrés.", "success")
                return redirect(url_for("admin.settings"))
            except Exception:
                db.rollback()
                errors["company_logo"] = "Impossible d'enregistrer le logo. Vérifiez la configuration de stockage."

    return render_template(
        "admin/settings.html",
        data=data,
        errors=errors,
        payment_methods=PAYMENT_METHODS,
        base_currency=base_currency,
        company_currencies=_company_currencies(db, cid, base_currency),
        currencies=CURRENCIES,
    )


@bp.post("/devises")
@admin_required
def currency_save():
    db = get_db()
    cid = g.company["id"]
    code = (request.form.get("currency_code") or "").strip().upper()
    rate = parse_exchange_rate(request.form.get("rate_to_base"))
    if code not in CURRENCIES:
        flash("Devise invalide.", "error")
        return redirect(url_for("admin.settings") + "#devises")
    if code == g.company.get("base_currency"):
        flash("La devise de base est toujours active avec un taux de 1.", "info")
        return redirect(url_for("admin.settings") + "#devises")
    if rate is None:
        flash("Taux de change invalide (nombre positif, ex. 655.957).", "error")
        return redirect(url_for("admin.settings") + "#devises")
    db.execute(
        """
        INSERT INTO company_currencies (company_id, currency_code, rate_to_base)
        VALUES (?, ?, ?)
        ON CONFLICT(company_id, currency_code) DO UPDATE SET rate_to_base = excluded.rate_to_base,
            updated_at = datetime('now')
        """,
        (cid, code, rate),
    )
    log_activity(db, "devise", "entreprise", cid, f"Devise {code} configurée (1 {code} = {rate:g} {g.company.get('base_currency')})")
    db.commit()
    flash(f"Devise {code} enregistrée.", "success")
    return redirect(url_for("admin.settings") + "#devises")


@bp.post("/devises/<code>/supprimer")
@admin_required
def currency_delete(code: str):
    db = get_db()
    cid = g.company["id"]
    code = (code or "").strip().upper()
    if code == g.company.get("base_currency"):
        flash("Impossible de supprimer la devise de base.", "error")
        return redirect(url_for("admin.settings") + "#devises")
    db.execute("DELETE FROM company_currencies WHERE company_id = ? AND currency_code = ?", (cid, code))
    log_activity(db, "devise", "entreprise", cid, f"Devise {code} retirée")
    db.commit()
    flash(f"Devise {code} retirée des devises autorisées.", "success")
    return redirect(url_for("admin.settings") + "#devises")
