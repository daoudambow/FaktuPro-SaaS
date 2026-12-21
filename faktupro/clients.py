"""Gestion des clients."""
from __future__ import annotations

import math

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from .db import get_db
from .decorators import login_required
from .utils import clean_line, clean_text, is_valid_email, log_activity, parse_int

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
    q = clean_line(request.args.get("q"), 80)
    page = parse_int(request.args.get("page"), 1, 100000) or 1
    where = ""
    params: list = []
    if q:
        like = f"%{q}%"
        where = (
            "WHERE c.name LIKE ? OR c.company LIKE ? OR c.email LIKE ? "
            "OR c.phone LIKE ? OR c.city LIKE ? OR c.ninea LIKE ?"
        )
        params = [like] * 6
    total = db.execute(f"SELECT COUNT(*) FROM clients c {where}", params).fetchone()[0]
    pages = max(1, math.ceil(total / PER_PAGE))
    page = min(page, pages)
    rows = db.execute(
        f"""
        SELECT c.*,
               (SELECT COUNT(*) FROM invoices i WHERE i.client_id = c.id AND i.status != 'cancelled') AS invoice_count,
               (SELECT COALESCE(SUM(i.total - i.amount_paid), 0) FROM invoices i
                 WHERE i.client_id = c.id AND i.status IN ('sent', 'partial')) AS balance_due
        FROM clients c
        {where}
        ORDER BY c.name COLLATE NOCASE
        LIMIT ? OFFSET ?
        """,
        [*params, PER_PAGE, (page - 1) * PER_PAGE],
    ).fetchall()
    return render_template("clients/index.html", clients=rows, q=q, page=page, pages=pages, total=total)


@bp.route("/nouveau", methods=["GET", "POST"])
@login_required
def create():
    data = {k: "" for k in ("name", "company", "email", "phone", "address", "city", "ninea", "notes")}
    errors = {}
    if request.method == "POST":
        data, errors = _client_form_data(request.form)
        if not errors:
            db = get_db()
            cur = db.execute(
                "INSERT INTO clients (name, company, email, phone, address, city, ninea, notes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (data["name"], data["company"], data["email"], data["phone"],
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
    client = db.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
    if not client:
        from flask import abort

        abort(404)
    invoices = db.execute(
        "SELECT id, number, status, issue_date, due_date, total, amount_paid FROM invoices "
        "WHERE client_id = ? ORDER BY id DESC LIMIT 30",
        (client_id,),
    ).fetchall()
    stats = db.execute(
        "SELECT COALESCE(SUM(CASE WHEN status IN ('sent', 'partial', 'paid') THEN total ELSE 0 END), 0) AS invoiced, "
        "COALESCE(SUM(CASE WHEN status IN ('sent', 'partial') THEN total - amount_paid ELSE 0 END), 0) AS due "
        "FROM invoices WHERE client_id = ?",
        (client_id,),
    ).fetchone()
    return render_template("clients/detail.html", client=client, invoices=invoices, stats=stats)


@bp.route("/<int:client_id>/modifier", methods=["GET", "POST"])
@login_required
def edit(client_id: int):
    db = get_db()
    client = db.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
    if not client:
        from flask import abort

        abort(404)
    data = dict(client)
    errors = {}
    if request.method == "POST":
        data, errors = _client_form_data(request.form)
        data["id"] = client_id
        if not errors:
            db.execute(
                "UPDATE clients SET name = ?, company = ?, email = ?, phone = ?, address = ?, "
                "city = ?, ninea = ?, notes = ?, updated_at = datetime('now') WHERE id = ?",
                (data["name"], data["company"], data["email"], data["phone"],
                 data["address"], data["city"], data["ninea"], data["notes"], client_id),
            )
            log_activity(db, "modification", "client", client_id, f"Client {data['name']}")
            db.commit()
            flash("Fiche client mise à jour.", "success")
            return redirect(url_for("clients.detail", client_id=client_id))
    return render_template("clients/form.html", data=data, errors=errors, client=client)


@bp.post("/<int:client_id>/supprimer")
@login_required
def delete(client_id: int):
    db = get_db()
    client = db.execute("SELECT id, name FROM clients WHERE id = ?", (client_id,)).fetchone()
    if not client:
        from flask import abort

        abort(404)
    count = db.execute("SELECT COUNT(*) FROM invoices WHERE client_id = ?", (client_id,)).fetchone()[0]
    if count:
        flash("Impossible de supprimer ce client : des factures lui sont associées.", "error")
        return redirect(url_for("clients.detail", client_id=client_id))
    db.execute("DELETE FROM clients WHERE id = ?", (client_id,))
    log_activity(db, "suppression", "client", client_id, f"Client {client['name']}")
    db.commit()
    flash(f"Client « {client['name']} » supprimé.", "success")
    return redirect(url_for("clients.index"))
