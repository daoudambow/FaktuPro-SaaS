"""Gestion des clients (isolée par entreprise)."""
from __future__ import annotations

import math

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .billing import quota_problem
from .currency import VALID_CREDIT_NOTES_SQL, base_amount_sql
from .db import get_db
from .decorators import admin_required, commercial_write_required, login_required
from .utils import (
    active_currency_code,
    clean_line,
    clean_text,
    currency_decimals,
    is_valid_email,
    log_activity,
    parse_amount,
    parse_int,
)

bp = Blueprint("clients", __name__, url_prefix="/clients")

PER_PAGE = 12


def _client_form_data(form) -> tuple[dict, dict]:
    data = {
        "name": clean_line(form.get("name"), 120),
        "company": clean_line(form.get("company"), 160),
        "email": clean_line(form.get("email"), 160).lower(),
        "phone": clean_line(form.get("phone"), 40),
        "address": clean_line(form.get("address"), 240),
        "city": clean_line(form.get("city"), 80),
        "ninea": clean_line(form.get("ninea"), 60),
        "notes": clean_text(form.get("notes"), 1000),
    }
    errors = {}
    if not data["name"]:
        errors["name"] = "Le nom du client est obligatoire."
    if data["email"] and not is_valid_email(data["email"]):
        errors["email"] = "Adresse e-mail invalide."
    return data, errors


@bp.get("")
@login_required
def index():
    db = get_db()
    cid = g.company["id"]
    base = active_currency_code()
    q = clean_line(request.args.get("q"), 80)
    page = parse_int(request.args.get("page"), 1, 100000) or 1
    clauses = ["c.company_id = ?"]
    params: list = [cid]
    if q:
        like = f"%{q}%"
        clauses.append(
            "(c.name LIKE ? OR c.company LIKE ? OR c.email LIKE ? "
            "OR c.phone LIKE ? OR c.city LIKE ? OR c.ninea LIKE ?)"
        )
        params.extend([like] * 6)
    where = "WHERE " + " AND ".join(clauses)
    total = db.execute(f"SELECT COUNT(*) FROM clients c {where}", params).fetchone()[0]
    pages = max(1, math.ceil(total / PER_PAGE))
    page = min(page, pages)
    due_expr = base_amount_sql(
        f"i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL}",
        "i.exchange_rate",
        "i.currency_code",
        base,
    )
    rows = db.execute(
        f"""
        SELECT c.*,
               (SELECT COUNT(*) FROM invoices i
                 WHERE i.company_id = c.company_id AND i.client_id = c.id AND i.status != 'cancelled') AS invoice_count,
               (SELECT COALESCE(SUM({due_expr}), 0) FROM invoices i
                 WHERE i.company_id = c.company_id AND i.client_id = c.id
                   AND i.status IN ('sent', 'partial')) AS balance_due
        FROM clients c
        {where}
        ORDER BY c.name COLLATE NOCASE
        LIMIT ? OFFSET ?
        """,
        [*params, PER_PAGE, (page - 1) * PER_PAGE],
    ).fetchall()
    return render_template("clients/index.html", clients=rows, q=q, page=page, pages=pages, total=total)


@bp.route("/nouveau", methods=["GET", "POST"])
@commercial_write_required
def create():
    data = {k: "" for k in ("name", "company", "email", "phone", "address", "city", "ninea", "notes")}
    errors = {}
    if request.method == "POST":
        data, errors = _client_form_data(request.form)
        if not errors:
            db = get_db()
            cid = g.company["id"]
            problem = quota_problem(db, cid, "clients", 1)
            if problem:
                flash(problem, "error")
                return redirect(url_for("clients.index"))
            cur = db.execute(
                "INSERT INTO clients (company_id, name, company, email, phone, address, city, ninea, notes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, data["name"], data["company"], data["email"], data["phone"],
                 data["address"], data["city"], data["ninea"], data["notes"]),
            )
            log_activity(db, "creation", "client", cur.lastrowid, f"Client {data['name']}")
            db.commit()
            flash(f"Client « {data['name']} » ajouté.", "success")
            return redirect(url_for("clients.detail", client_id=cur.lastrowid))
    return render_template("clients/form.html", data=data, errors=errors, client=None)


@bp.get("/<int:client_id>")
@login_required
def detail(client_id: int):
    db = get_db()
    cid = g.company["id"]
    base = active_currency_code()
    client = db.execute(
        "SELECT * FROM clients WHERE id = ? AND company_id = ?", (client_id, cid)
    ).fetchone()
    if not client:
        abort(404)
    invoices = db.execute(
        "SELECT i.id, i.number, i.status, i.issue_date, i.due_date, i.total, i.amount_paid, "
        f"i.currency_code, {VALID_CREDIT_NOTES_SQL} AS credit_notes_total "
        "FROM invoices i WHERE i.company_id = ? AND i.client_id = ? ORDER BY i.id DESC LIMIT 30",
        (cid, client_id),
    ).fetchall()
    inv_expr = base_amount_sql("i.total", "i.exchange_rate", "i.currency_code", base)
    due_expr = base_amount_sql(
        f"i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL}",
        "i.exchange_rate",
        "i.currency_code",
        base,
    )
    stats = db.execute(
        f"SELECT COALESCE(SUM(CASE WHEN i.status IN ('sent', 'partial', 'paid') THEN {inv_expr} ELSE 0 END), 0) AS invoiced, "
        f"COALESCE(SUM(CASE WHEN i.status IN ('sent', 'partial') THEN {due_expr} ELSE 0 END), 0) AS due "
        "FROM invoices i WHERE i.company_id = ? AND i.client_id = ?",
        (cid, client_id),
    ).fetchone()
    return render_template("clients/detail.html", client=client, invoices=invoices, stats=stats)


@bp.route("/<int:client_id>/modifier", methods=["GET", "POST"])
@commercial_write_required
def edit(client_id: int):
    db = get_db()
    cid = g.company["id"]
    client = db.execute(
        "SELECT * FROM clients WHERE id = ? AND company_id = ?", (client_id, cid)
    ).fetchone()
    if not client:
        abort(404)
    data = dict(client)
    errors = {}
    if request.method == "POST":
        data, errors = _client_form_data(request.form)
        data["id"] = client_id
        if not errors:
            db.execute(
                "UPDATE clients SET name = ?, company = ?, email = ?, phone = ?, address = ?, "
                "city = ?, ninea = ?, notes = ?, updated_at = datetime('now') "
                "WHERE id = ? AND company_id = ?",
                (data["name"], data["company"], data["email"], data["phone"],
                 data["address"], data["city"], data["ninea"], data["notes"], client_id, cid),
            )
            log_activity(db, "modification", "client", client_id, f"Client {data['name']}")
            db.commit()
            flash("Fiche client mise à jour.", "success")
            return redirect(url_for("clients.detail", client_id=client_id))
    return render_template("clients/form.html", data=data, errors=errors, client=client)


@bp.post("/<int:client_id>/supprimer")
@commercial_write_required
def delete(client_id: int):
    db = get_db()
    cid = g.company["id"]
    client = db.execute(
        "SELECT id, name FROM clients WHERE id = ? AND company_id = ?", (client_id, cid)
    ).fetchone()
    if not client:
        abort(404)
    count = db.execute(
        "SELECT COUNT(*) FROM invoices WHERE company_id = ? AND client_id = ?", (cid, client_id)
    ).fetchone()[0]
    quote_count = db.execute(
        "SELECT COUNT(*) FROM quotes WHERE company_id = ? AND client_id = ?", (cid, client_id)
    ).fetchone()[0]
    if count or quote_count:
        flash("Impossible de supprimer ce client : des factures ou des devis lui sont associés.", "error")
        return redirect(url_for("clients.detail", client_id=client_id))
    db.execute("DELETE FROM clients WHERE id = ? AND company_id = ?", (client_id, cid))
    log_activity(db, "suppression", "client", client_id, f"Client {client['name']}")
    db.commit()
    flash(f"Client « {client['name']} » supprimé.", "success")
    return redirect(url_for("clients.index"))


@bp.post("/<int:client_id>/credit")
@admin_required
def credit(client_id: int):
    db, cid = get_db(), g.company["id"]
    raw = (request.form.get("credit_limit") or "").strip() or "0"
    limit = parse_amount(raw, currency_decimals(active_currency_code()))
    if limit is None:
        flash("Plafond invalide.", "error")
    else:
        done = db.execute(
            "UPDATE clients SET credit_limit = ?, reminders_off = ? WHERE id = ? AND company_id = ?",
            (limit, 1 if request.form.get("reminders_off") else 0, client_id, cid),
        )
        if done.rowcount != 1:
            abort(404)
        log_activity(db, "modification", "client", client_id, "Plafond de crédit et relances mis à jour")
        db.commit()
        flash("Réglages enregistrés.", "success")
    return redirect(url_for("clients.detail", client_id=client_id))
