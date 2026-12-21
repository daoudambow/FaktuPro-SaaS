"""Factures, lignes de facture et paiements."""
from __future__ import annotations

import math
import re
from decimal import Decimal, ROUND_HALF_UP

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .db import get_db
from .decorators import admin_required, login_required
from .utils import (
    PAYMENT_METHODS,
    STATUS_LABELS,
    add_days,
    amount_to_words_fr,
    clean_line,
    clean_text,
    get_settings,
    log_activity,
    parse_amount,
    parse_date,
    parse_int,
    parse_tax_rate,
    today_iso,
)

bp = Blueprint("invoices", __name__, url_prefix="/factures")
payments_bp = Blueprint("payments", __name__, url_prefix="/paiements")

PER_PAGE = 12
PAYMENTS_PER_PAGE = 15
MAX_LINES = 60


def _safe_prefix(raw: str) -> str:
    prefix = re.sub(r"[^A-Z0-9]", "", str(raw or "FAC").upper())[:10]
    return prefix or "FAC"


def _compute_totals(items: list[dict], discount: int, tax_rate: float) -> dict:
    subtotal = sum(int(item["quantity"]) * int(item["unit_price"]) for item in items)
    discount = max(0, min(int(discount), subtotal))
    taxable = subtotal - discount
    tax_amount = int(
        (Decimal(taxable) * Decimal(str(tax_rate)) / Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )
    total = taxable + tax_amount
    return {
        "subtotal": subtotal,
        "discount": discount,
        "tax_amount": tax_amount,
        "total": total,
    }


def _next_invoice_number(db, prefix: str, year: str) -> str:
    prefix = _safe_prefix(prefix)
    like = f"{prefix}-{year}-%"
    rows = db.execute(
        "SELECT number FROM invoices WHERE number LIKE ?", (like,)
    ).fetchall()
    highest = 0
    for row in rows:
        match = re.search(r"-(\d+)$", row["number"])
        if match:
            highest = max(highest, int(match.group(1)))
    seq = highest + 1
    while True:
        candidate = f"{prefix}-{year}-{seq:04d}"
        exists = db.execute("SELECT 1 FROM invoices WHERE number = ?", (candidate,)).fetchone()
        if not exists:
            return candidate
        seq += 1


def _invoice_form_defaults(db, settings, client_id: str = "") -> tuple[dict, list[dict]]:
    today = today_iso()
    try:
        terms = int(settings.get("payment_terms_days") or 30)
    except ValueError:
        terms = 30
    terms = max(0, min(terms, 365))
    data = {
        "client_id": client_id,
        "issue_date": today,
        "due_date": add_days(today, terms),
        "notes": settings.get("invoice_notes", ""),
        "discount": "0",
        "tax_rate": settings.get("default_tax_rate", "18"),
    }
    items = [{"product_id": "", "description": "", "quantity": "1", "unit_price": ""}]
    return data, items


def _parse_invoice_form(form, db, settings) -> tuple[dict, list[dict], dict]:
    data = {
        "client_id": clean_line(form.get("client_id"), 20),
        "issue_date": clean_line(form.get("issue_date"), 10),
        "due_date": clean_line(form.get("due_date"), 10),
        "notes": clean_text(form.get("notes"), 1000),
        "discount": clean_line(form.get("discount"), 30) or "0",
        "tax_rate": clean_line(form.get("tax_rate"), 10),
    }
    errors: dict = {}

    client_id = parse_int(data["client_id"], 1)
    client = None
    if not client_id:
        errors["client_id"] = "Sélectionnez un client."
    else:
        client = db.execute("SELECT id FROM clients WHERE id = ?", (client_id,)).fetchone()
        if not client:
            errors["client_id"] = "Client introuvable."

    issue_date = parse_date(data["issue_date"])
    if not issue_date:
        errors["issue_date"] = "Date de facture invalide (format AAAA-MM-JJ)."
    due_date_raw = parse_date(data["due_date"]) if data["due_date"] else None
    if data["due_date"] and not due_date_raw:
        errors["due_date"] = "Date d'échéance invalide."
    if not errors.get("issue_date") and not errors.get("due_date"):
        if not data["due_date"]:
            try:
                terms = int(settings.get("payment_terms_days") or 30)
            except ValueError:
                terms = 30
            due_date_raw = add_days(issue_date, max(0, min(terms, 365)))
        if due_date_raw < issue_date:
            errors["due_date"] = "L'échéance doit être postérieure ou égale à la date de facture."

    default_rate = parse_tax_rate(settings.get("default_tax_rate", "18"))
    if default_rate is None:
        default_rate = 18.0
    if data["tax_rate"] == "":
        tax_rate = default_rate
    else:
        parsed_rate = parse_tax_rate(data["tax_rate"])
        if parsed_rate is None:
            errors["tax_rate"] = "Taux de TVA invalide (entre 0 et 100)."
            tax_rate = default_rate
        else:
            tax_rate = parsed_rate

    discount = parse_amount(data["discount"])
    if discount is None:
        errors["discount"] = "Remise invalide (montant entier positif en FCFA)."
        discount = 0

    descriptions = form.getlist("description")
    quantities = form.getlist("quantity")
    unit_prices = form.getlist("unit_price")
    product_ids = form.getlist("product_id")
    row_count = max(len(descriptions), len(quantities), len(unit_prices), len(product_ids))

    items: list[dict] = []
    line_errors: list[str] = []
    if row_count > MAX_LINES:
        line_errors.append(f"Trop de lignes (maximum {MAX_LINES}).")

    for index in range(min(row_count, MAX_LINES)):
        raw_desc = descriptions[index] if index < len(descriptions) else ""
        raw_qty = quantities[index] if index < len(quantities) else ""
        raw_price = unit_prices[index] if index < len(unit_prices) else ""
        raw_product = product_ids[index] if index < len(product_ids) else ""

        desc_clean = clean_line(raw_desc, 240)
        product_id = None
        product_row = None
        if str(raw_product).strip():
            parsed_pid = parse_int(raw_product, 1)
            if parsed_pid:
                product_row = db.execute(
                    "SELECT id, name, price FROM products WHERE id = ?", (parsed_pid,)
                ).fetchone()
                if product_row:
                    product_id = product_row["id"]
                else:
                    line_errors.append(f"Ligne {index + 1} : produit introuvable.")
                    continue
            else:
                line_errors.append(f"Ligne {index + 1} : produit invalide.")
                continue

        if not desc_clean and not str(raw_qty).strip() and not str(raw_price).strip() and not product_id:
            continue  # ligne vide ignorée
        if not desc_clean and product_row:
            desc_clean = product_row["name"]
        if not desc_clean:
            line_errors.append(f"Ligne {index + 1} : description obligatoire.")
            continue

        quantity = parse_int(raw_qty, 1, 1_000_000)
        if quantity is None:
            line_errors.append(f"Ligne {index + 1} : quantité invalide (entier positif).")
            continue

        unit_price = parse_amount(raw_price)
        if unit_price is None:
            line_errors.append(f"Ligne {index + 1} : prix unitaire invalide.")
            continue

        items.append(
            {
                "product_id": product_id,
                "description": desc_clean,
                "quantity": quantity,
                "unit_price": unit_price,
                "line_total": quantity * unit_price,
            }
        )

    if not items:
        line_errors.append("Ajoutez au moins une ligne valide à la facture.")
    if line_errors:
        errors["items"] = " ".join(line_errors[:4])

    totals = _compute_totals(items, discount, tax_rate)
    if not errors.get("discount") and totals["subtotal"] and discount > totals["subtotal"]:
        errors["discount"] = "La remise ne peut pas dépasser le sous-total de la facture."

    data.update(
        {
            "_client_id": client_id,
            "_issue_date": issue_date,
            "_due_date": due_date_raw,
            "_discount": discount,
            "_tax_rate": tax_rate,
            **totals,
        }
    )
    return data, items, errors


def _render_invoice_form(db, data, items, errors, invoice=None):
    clients = db.execute("SELECT id, name, company FROM clients ORDER BY name COLLATE NOCASE").fetchall()
    products = db.execute(
        "SELECT id, name, sku, unit, price, description FROM products "
        "WHERE is_active = 1 ORDER BY name COLLATE NOCASE"
    ).fetchall()
    settings = get_settings(db)
    return render_template(
        "invoices/form.html",
        data=data,
        items=items,
        errors=errors,
        invoice=invoice,
        clients=clients,
        products=products,
        settings=settings,
    )


@bp.get("")
@login_required
def index():
    db = get_db()
    q = clean_line(request.args.get("q"), 80)
    status = request.args.get("status", "")
    if status not in STATUS_LABELS:
        status = ""
    page = parse_int(request.args.get("page"), 1, 100000) or 1

    clauses = []
    params: list = []
    if status:
        clauses.append("i.status = ?")
        params.append(status)
    if q:
        like = f"%{q}%"
        clauses.append("(i.number LIKE ? OR c.name LIKE ? OR c.company LIKE ?)")
        params.extend([like, like, like])
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    total = db.execute(
        f"SELECT COUNT(*) FROM invoices i JOIN clients c ON c.id = i.client_id {where}", params
    ).fetchone()[0]
    pages = max(1, math.ceil(total / PER_PAGE))
    page = min(page, pages)
    invoices = db.execute(
        f"""
        SELECT i.*, c.name AS client_name, c.company AS client_company
        FROM invoices i JOIN clients c ON c.id = i.client_id
        {where}
        ORDER BY i.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, PER_PAGE, (page - 1) * PER_PAGE],
    ).fetchall()
    return render_template(
        "invoices/index.html", invoices=invoices, q=q, status=status, page=page, pages=pages, total=total
    )


@bp.route("/nouvelle", methods=["GET", "POST"])
@login_required
def create():
    db = get_db()
    settings = get_settings(db)
    preset_client = request.args.get("client_id", "")
    if preset_client and not parse_int(preset_client, 1):
        preset_client = ""
    data, items = _invoice_form_defaults(db, settings, preset_client)
    errors: dict = {}

    if request.method == "POST":
        data, items, errors = _parse_invoice_form(request.form, db, settings)
        if not errors:
            issue_year = data["_issue_date"][:4]
            with db:
                number = _next_invoice_number(db, settings.get("invoice_prefix", "FAC"), issue_year)
                cur = db.execute(
                    """
                    INSERT INTO invoices (number, client_id, status, issue_date, due_date, notes,
                                          subtotal, discount, tax_rate, tax_amount, total,
                                          amount_paid, created_by)
                    VALUES (?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        number, data["_client_id"], data["_issue_date"], data["_due_date"], data["notes"],
                        data["subtotal"], data["discount"], data["_tax_rate"], data["tax_amount"],
                        data["total"], g.user["id"],
                    ),
                )
                invoice_id = cur.lastrowid
                for position, item in enumerate(items):
                    db.execute(
                        """
                        INSERT INTO invoice_items (invoice_id, product_id, description, quantity,
                                                   unit_price, line_total, position)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            invoice_id, item["product_id"], item["description"], item["quantity"],
                            item["unit_price"], item["line_total"], position,
                        ),
                    )
                log_activity(db, "creation", "facture", invoice_id, f"Facture {number} créée (brouillon)")
            flash(f"Facture {number} créée en brouillon.", "success")
            return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    return _render_invoice_form(db, data, items, errors)


@bp.get("/<int:invoice_id>")
@login_required
def detail(invoice_id: int):
    db = get_db()
    invoice = db.execute(
        """
        SELECT i.*, c.name AS client_name, c.company AS client_company, c.email AS client_email,
               c.phone AS client_phone, c.address AS client_address, c.city AS client_city,
               c.ninea AS client_ninea, u.name AS creator_name
        FROM invoices i
        JOIN clients c ON c.id = i.client_id
        LEFT JOIN users u ON u.id = i.created_by
        WHERE i.id = ?
        """,
        (invoice_id,),
    ).fetchone()
    if not invoice:
        abort(404)
    items = db.execute(
        "SELECT * FROM invoice_items WHERE invoice_id = ? ORDER BY position, id", (invoice_id,)
    ).fetchall()
    payments = db.execute(
        """
        SELECT p.*, u.name AS creator_name
        FROM payments p LEFT JOIN users u ON u.id = p.created_by
        WHERE p.invoice_id = ? ORDER BY p.paid_at DESC, p.id DESC
        """,
        (invoice_id,),
    ).fetchall()
    remaining = max(0, invoice["total"] - invoice["amount_paid"])
    return render_template(
        "invoices/detail.html",
        invoice=invoice,
        items=items,
        payments=payments,
        remaining=remaining,
        payment_methods=PAYMENT_METHODS,
        today=today_iso(),
    )


@bp.route("/<int:invoice_id>/modifier", methods=["GET", "POST"])
@login_required
def edit(invoice_id: int):
    db = get_db()
    invoice = db.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] != "draft":
        flash("Seules les factures en brouillon peuvent être modifiées.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    settings = get_settings(db)
    rows = db.execute(
        "SELECT * FROM invoice_items WHERE invoice_id = ? ORDER BY position, id", (invoice_id,)
    ).fetchall()
    if request.method == "POST":
        data, items, errors = _parse_invoice_form(request.form, db, settings)
        if not errors:
            with db:
                db.execute(
                    """
                    UPDATE invoices SET client_id = ?, issue_date = ?, due_date = ?, notes = ?,
                        subtotal = ?, discount = ?, tax_rate = ?, tax_amount = ?, total = ?,
                        updated_at = datetime('now')
                    WHERE id = ? AND status = 'draft'
                    """,
                    (
                        data["_client_id"], data["_issue_date"], data["_due_date"], data["notes"],
                        data["subtotal"], data["discount"], data["_tax_rate"], data["tax_amount"],
                        data["total"], invoice_id,
                    ),
                )
                db.execute("DELETE FROM invoice_items WHERE invoice_id = ?", (invoice_id,))
                for position, item in enumerate(items):
                    db.execute(
                        """
                        INSERT INTO invoice_items (invoice_id, product_id, description, quantity,
                                                   unit_price, line_total, position)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            invoice_id, item["product_id"], item["description"], item["quantity"],
                            item["unit_price"], item["line_total"], position,
                        ),
                    )
                log_activity(db, "modification", "facture", invoice_id, f"Facture {invoice['number']} modifiée")
            flash("Facture mise à jour.", "success")
            return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    else:
        data = {
            "client_id": str(invoice["client_id"]),
            "issue_date": invoice["issue_date"],
            "due_date": invoice["due_date"],
            "notes": invoice["notes"],
            "discount": str(invoice["discount"]),
            "tax_rate": str(invoice["tax_rate"]).rstrip("0").rstrip(".") if "." in str(invoice["tax_rate"]) else str(invoice["tax_rate"]),
        }
        if data["tax_rate"] == "":
            data["tax_rate"] = "0"
        items = [
            {
                "product_id": str(row["product_id"]) if row["product_id"] else "",
                "description": row["description"],
                "quantity": str(row["quantity"]),
                "unit_price": str(row["unit_price"]),
            }
            for row in rows
        ] or [{"product_id": "", "description": "", "quantity": "1", "unit_price": ""}]
        errors = {}

    return _render_invoice_form(db, data, items, errors, invoice=invoice)


@bp.post("/<int:invoice_id>/valider")
@login_required
def validate(invoice_id: int):
    db = get_db()
    invoice = db.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] != "draft":
        flash("Cette facture n'est plus en brouillon.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    rows = db.execute(
        """
        SELECT ii.product_id, SUM(ii.quantity) AS qty
        FROM invoice_items ii
        WHERE ii.invoice_id = ? AND ii.product_id IS NOT NULL
        GROUP BY ii.product_id
        """,
        (invoice_id,),
    ).fetchall()
    needed = []
    problems = []
    for row in rows:
        product = db.execute(
            "SELECT id, name, is_service, stock FROM products WHERE id = ?", (row["product_id"],)
        ).fetchone()
        if not product:
            problems.append("un produit de la facture n'existe plus")
            continue
        if not product["is_service"] and product["stock"] < row["qty"]:
            problems.append(f"{product['name']} (stock {product['stock']}, demandé {row['qty']})")
        needed.append((product, row["qty"]))

    if problems:
        flash("Stock insuffisant : " + " ; ".join(problems[:3]) + ".", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    try:
        with db:
            for product, qty in needed:
                if product["is_service"]:
                    continue
                updated = db.execute(
                    "UPDATE products SET stock = stock - ?, updated_at = datetime('now') "
                    "WHERE id = ? AND stock >= ?",
                    (qty, product["id"], qty),
                )
                if updated.rowcount != 1:
                    raise ValueError("stock insuffisant")
            updated_invoice = db.execute(
                "UPDATE invoices SET status = 'sent', sent_at = datetime('now'), updated_at = datetime('now') "
                "WHERE id = ? AND status = 'draft'",
                (invoice_id,),
            )
            if updated_invoice.rowcount != 1:
                raise ValueError("facture déjà validée")
            log_activity(db, "validation", "facture", invoice_id, f"Facture {invoice['number']} validée et envoyée")
    except ValueError:
        flash("La validation a échoué (stock ou statut modifié entre-temps). Réessayez.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    flash(f"Facture {invoice['number']} validée : stock mis à jour, statut « Envoyée ».", "success")
    return redirect(url_for("invoices.detail", invoice_id=invoice_id))


@bp.post("/<int:invoice_id>/annuler")
@login_required
def cancel(invoice_id: int):
    db = get_db()
    invoice = db.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] not in ("draft", "sent", "partial"):
        flash("Cette facture ne peut pas être annulée.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    if invoice["amount_paid"] > 0:
        flash("Cette facture a déjà reçu des paiements : supprimez-les d'abord avant de l'annuler.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    rows = db.execute(
        "SELECT product_id, SUM(quantity) AS qty FROM invoice_items "
        "WHERE invoice_id = ? AND product_id IS NOT NULL GROUP BY product_id",
        (invoice_id,),
    ).fetchall()
    with db:
        if invoice["status"] in ("sent", "partial"):
            for row in rows:
                product = db.execute(
                    "SELECT is_service FROM products WHERE id = ?", (row["product_id"],)
                ).fetchone()
                if product and not product["is_service"]:
                    db.execute(
                        "UPDATE products SET stock = stock + ?, updated_at = datetime('now') WHERE id = ?",
                        (row["qty"], row["product_id"]),
                    )
        db.execute(
            "UPDATE invoices SET status = 'cancelled', cancelled_at = datetime('now'), updated_at = datetime('now') "
            "WHERE id = ?",
            (invoice_id,),
        )
        log_activity(db, "annulation", "facture", invoice_id, f"Facture {invoice['number']} annulée")
    flash(f"Facture {invoice['number']} annulée." + (" Le stock a été restauré." if invoice["status"] in ("sent", "partial") else ""), "success")
    return redirect(url_for("invoices.detail", invoice_id=invoice_id))


@bp.post("/<int:invoice_id>/supprimer")
@login_required
def delete(invoice_id: int):
    db = get_db()
    invoice = db.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] != "draft":
        flash("Seuls les brouillons peuvent être supprimés. Annulez la facture pour les autres statuts.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    with db:
        db.execute("DELETE FROM invoices WHERE id = ?", (invoice_id,))
        log_activity(db, "suppression", "facture", invoice_id, f"Brouillon {invoice['number']} supprimé")
    flash(f"Brouillon {invoice['number']} supprimé.", "success")
    return redirect(url_for("invoices.index"))


@bp.get("/<int:invoice_id>/impression")
@login_required
def print_view(invoice_id: int):
    db = get_db()
    invoice = db.execute(
        """
        SELECT i.*, c.name AS client_name, c.company AS client_company, c.email AS client_email,
               c.phone AS client_phone, c.address AS client_address, c.city AS client_city,
               c.ninea AS client_ninea
        FROM invoices i JOIN clients c ON c.id = i.client_id WHERE i.id = ?
        """,
        (invoice_id,),
    ).fetchone()
    if not invoice:
        abort(404)
    items = db.execute(
        "SELECT * FROM invoice_items WHERE invoice_id = ? ORDER BY position, id", (invoice_id,)
    ).fetchall()
    payments = db.execute(
        "SELECT * FROM payments WHERE invoice_id = ? ORDER BY paid_at, id", (invoice_id,)
    ).fetchall()
    settings = get_settings(db)
    return render_template(
        "invoices/print.html",
        invoice=invoice,
        items=items,
        payments=payments,
        settings=settings,
        amount_words=amount_to_words_fr(invoice["total"]),
        remaining=max(0, invoice["total"] - invoice["amount_paid"]),
    )


@bp.post("/<int:invoice_id>/paiements")
@login_required
def add_payment(invoice_id: int):
    db = get_db()
    invoice = db.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] not in ("sent", "partial"):
        flash("Les paiements ne sont acceptés que sur une facture envoyée ou partiellement payée.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    remaining = invoice["total"] - invoice["amount_paid"]
    amount_raw = request.form.get("amount", "")
    amount = parse_amount(amount_raw)
    method = clean_line(request.form.get("method"), 40)
    reference = clean_line(request.form.get("reference"), 80)
    paid_at = parse_date(request.form.get("paid_at")) or today_iso()

    if amount is None or amount < 1:
        flash("Montant de paiement invalide.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")
    if amount > remaining:
        flash(f"Le montant dépasse le reste à payer ({remaining} FCFA).", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")
    if method not in PAYMENT_METHODS:
        flash("Mode de paiement invalide.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")

    new_paid = invoice["amount_paid"] + amount
    new_status = "paid" if new_paid >= invoice["total"] else "partial"
    with db:
        db.execute(
            "INSERT INTO payments (invoice_id, amount, method, reference, paid_at, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (invoice_id, amount, method, reference, paid_at, g.user["id"]),
        )
        db.execute(
            "UPDATE invoices SET amount_paid = ?, status = ?, updated_at = datetime('now') WHERE id = ?",
            (new_paid, new_status, invoice_id),
        )
        log_activity(
            db, "paiement", "facture", invoice_id,
            f"Paiement de {amount} FCFA ({method}) sur {invoice['number']}",
        )
    flash("Paiement enregistré : facture " + ("payée." if new_status == "paid" else "partiellement payée."), "success")
    return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")


@payments_bp.post("/<int:payment_id>/supprimer")
@admin_required
def delete_payment(payment_id: int):
    db = get_db()
    payment = db.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if not payment:
        abort(404)
    invoice = db.execute("SELECT * FROM invoices WHERE id = ?", (payment["invoice_id"],)).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] == "cancelled":
        flash("Impossible de modifier un paiement sur une facture annulée.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice["id"]))

    with db:
        db.execute("DELETE FROM payments WHERE id = ?", (payment_id,))
        paid = db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM payments WHERE invoice_id = ?", (invoice["id"],)
        ).fetchone()[0]
        if paid >= invoice["total"]:
            new_status = "paid"
        elif paid > 0:
            new_status = "partial"
        else:
            new_status = "sent"
        db.execute(
            "UPDATE invoices SET amount_paid = ?, status = ?, updated_at = datetime('now') WHERE id = ?",
            (paid, new_status, invoice["id"]),
        )
        log_activity(db, "suppression_paiement", "facture", invoice["id"], f"Paiement #{payment_id} supprimé")
    flash("Paiement supprimé et facture recalculée.", "success")
    return redirect(url_for("invoices.detail", invoice_id=invoice["id"]) + "#paiements")


@payments_bp.get("")
@login_required
def payments_index():
    db = get_db()
    q = clean_line(request.args.get("q"), 80)
    page = parse_int(request.args.get("page"), 1, 100000) or 1
    where = ""
    params: list = []
    if q:
        like = f"%{q}%"
        where = (
            "WHERE i.number LIKE ? OR c.name LIKE ? OR c.company LIKE ? "
            "OR p.reference LIKE ? OR p.method LIKE ?"
        )
        params = [like] * 5
    total = db.execute(
        f"SELECT COUNT(*) FROM payments p JOIN invoices i ON i.id = p.invoice_id "
        f"JOIN clients c ON c.id = i.client_id {where}",
        params,
    ).fetchone()[0]
    pages = max(1, math.ceil(total / PAYMENTS_PER_PAGE))
    page = min(page, pages)
    payments = db.execute(
        f"""
        SELECT p.*, i.number AS invoice_number, i.status AS invoice_status, c.name AS client_name
        FROM payments p
        JOIN invoices i ON i.id = p.invoice_id
        JOIN clients c ON c.id = i.client_id
        {where}
        ORDER BY p.paid_at DESC, p.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, PAYMENTS_PER_PAGE, (page - 1) * PAYMENTS_PER_PAGE],
    ).fetchall()
    total_amount = db.execute(
        "SELECT COALESCE(SUM(p.amount), 0) FROM payments p JOIN invoices i ON i.id = p.invoice_id "
        "JOIN clients c ON c.id = i.client_id " + where,
        params,
    ).fetchone()[0]
    return render_template(
        "payments/index.html",
        payments=payments,
        q=q,
        page=page,
        pages=pages,
        total=total,
        total_amount=total_amount,
    )
