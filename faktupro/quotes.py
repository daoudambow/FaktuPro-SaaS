"""Devis et conversion en facture brouillon (isolés par entreprise, multidevises)."""
from __future__ import annotations

import math
import re

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for

from .billing import quota_problem
from .currency import (
    CURRENCIES,
    amount_input_value,
    amount_to_words_currency,
    convert_from_base_minor,
    currency_decimals,
    currency_info,
    format_money,
)
from .db import get_db
from .decorators import commercial_write_required, login_required
from .documents_email import (
    QUOTE_EMAIL_STATUSES,
    build_quote_email,
    clean_recipient,
)
from .emails import send_email
from .invoices import (
    company_currencies,
    compute_totals,
    create_draft_invoice,
    currency_rate,
)
from .utils import (
    QUOTE_STATUS_LABELS,
    active_currency_code,
    add_days,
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

bp = Blueprint("quotes", __name__, url_prefix="/devis")

PER_PAGE = 12
MAX_LINES = 60


class _QuoteAlreadyConverted(Exception):
    """Un autre traitement a déjà converti ce devis."""


def _next_quote_number(db, cid: int, year: str) -> str:
    """Numérotation distincte des factures : DEV-ANNEE-0001."""
    prefix = "DEV"
    like = f"{prefix}-{year}-%"
    rows = db.execute(
        "SELECT number FROM quotes WHERE company_id = ? AND number LIKE ?", (cid, like)
    ).fetchall()
    highest = 0
    for row in rows:
        match = re.search(r"-(\d+)$", row["number"])
        if match:
            highest = max(highest, int(match.group(1)))
    seq = highest + 1
    while True:
        candidate = f"{prefix}-{year}-{seq:04d}"
        exists = db.execute(
            "SELECT 1 FROM quotes WHERE company_id = ? AND number = ?", (cid, candidate)
        ).fetchone()
        if not exists:
            return candidate
        seq += 1


def _quote_form_defaults(settings, client_id: str = "") -> tuple[dict, list[dict]]:
    base_code = active_currency_code()
    data = {
        "client_id": client_id,
        "issue_date": today_iso(),
        "valid_until": "",
        "notes": "",
        "discount": "0",
        "tax_rate": settings.get("default_tax_rate", "18"),
        "currency_code": base_code,
        "_subtotal": 0,
        "_discount_minor": 0,
        "_tax_amount": 0,
        "_total": 0,
        "_exchange_rate": 1.0,
    }
    items = [
        {
            "product_id": "", "description": "", "quantity": "1",
            "unit_price": "", "unit_price_minor": 0, "line_total": 0,
        }
    ]
    return data, items


def _parse_quote_form(form, db, settings) -> tuple[dict, list[dict], dict]:
    cid = g.company["id"]
    base_code = active_currency_code()
    data = {
        "client_id": clean_line(form.get("client_id"), 20),
        "issue_date": clean_line(form.get("issue_date"), 10),
        "valid_until": clean_line(form.get("valid_until"), 10),
        "notes": clean_text(form.get("notes"), 1000),
        "discount": clean_line(form.get("discount"), 30) or "0",
        "tax_rate": clean_line(form.get("tax_rate"), 10),
        "currency_code": (clean_line(form.get("currency_code"), 10) or base_code).upper(),
    }
    errors: dict = {}

    currency_code = data["currency_code"]
    if currency_code not in CURRENCIES:
        errors["currency_code"] = "Devise invalide."
        currency_code = base_code
        data["currency_code"] = base_code
    decimals = currency_decimals(currency_code)
    exchange_rate = 1.0
    if currency_code != base_code:
        rate = currency_rate(db, cid, currency_code, base_code)
        if rate is None:
            errors["currency_code"] = "Cette devise n'est pas activée pour votre entreprise."
            exchange_rate = 1.0
        else:
            exchange_rate = rate
        problem = quota_problem(db, cid, "multi_currency")
        if problem and "currency_code" not in errors:
            errors["currency_code"] = problem
    data["exchange_rate"] = exchange_rate

    client_id = parse_int(data["client_id"], 1)
    if not client_id:
        errors["client_id"] = "Sélectionnez un client."
    else:
        client = db.execute(
            "SELECT id FROM clients WHERE id = ? AND company_id = ?", (client_id, cid)
        ).fetchone()
        if not client:
            errors["client_id"] = "Client introuvable."

    issue_date = parse_date(data["issue_date"])
    if not issue_date:
        errors["issue_date"] = "Date du devis invalide (format AAAA-MM-JJ)."
    valid_until = None
    if data["valid_until"]:
        valid_until = parse_date(data["valid_until"])
        if not valid_until:
            errors["valid_until"] = "Date de validité invalide (format AAAA-MM-JJ)."
        elif issue_date and valid_until < issue_date:
            errors["valid_until"] = "La date de validité doit être postérieure ou égale à la date du devis."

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

    discount = parse_amount(data["discount"], decimals)
    if discount is None:
        errors["discount"] = "Remise invalide (montant positif dans la devise du devis)."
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
                    "SELECT id, name, price FROM products WHERE id = ? AND company_id = ?",
                    (parsed_pid, cid),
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

        unit_price = parse_amount(raw_price, decimals)
        if unit_price is None:
            line_errors.append(f"Ligne {index + 1} : prix unitaire invalide.")
            continue

        items.append(
            {
                "product_id": product_id,
                "description": desc_clean,
                "quantity": quantity,
                "unit_price": clean_line(raw_price, 30),
                "unit_price_minor": unit_price,
                "line_total": quantity * unit_price,
            }
        )

    if not items:
        line_errors.append("Ajoutez au moins une ligne valide au devis.")
    if line_errors:
        errors["items"] = " ".join(line_errors[:4])

    totals = compute_totals(items, discount, tax_rate)
    if not errors.get("discount") and totals["subtotal"] and discount > totals["subtotal"]:
        errors["discount"] = "La remise ne peut pas dépasser le sous-total du devis."

    data.update(
        {
            "_client_id": client_id,
            "_issue_date": issue_date,
            "_valid_until": valid_until,
            "_discount": discount,
            "_discount_minor": totals["discount"],
            "_tax_rate": tax_rate,
            "_decimals": decimals,
            "_subtotal": totals["subtotal"],
            "_tax_amount": totals["tax_amount"],
            "_total": totals["total"],
            **totals,
        }
    )
    return data, items, errors


def _insert_quote_items(db, cid: int, quote_id: int, items: list[dict]) -> None:
    for position, item in enumerate(items):
        db.execute(
            """
            INSERT INTO quote_items (company_id, quote_id, product_id, description, quantity,
                                     unit_price, line_total, position)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid, quote_id, item["product_id"], item["description"], item["quantity"],
                item["unit_price_minor"], item["line_total"], position,
            ),
        )


def create_draft_quote(
    db,
    cid: int,
    *,
    client_id: int,
    issue_date: str,
    notes: str,
    items: list[dict],
    tax_rate: float,
    currency_code: str,
    exchange_rate: float,
    created_by: int,
    valid_until: str | None = None,
    discount: int = 0,
) -> tuple[int, str, dict]:
    """Insère un devis brouillon et ses lignes sans valider la transaction."""
    totals = compute_totals(items, discount, tax_rate)
    number = _next_quote_number(db, cid, issue_date[:4])
    cur = db.execute(
        """
        INSERT INTO quotes (company_id, number, client_id, status, issue_date, valid_until,
                            notes, subtotal, discount, tax_rate, tax_amount, total,
                            currency_code, exchange_rate, created_by)
        VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cid, number, client_id, issue_date, valid_until, notes,
            totals["subtotal"], totals["discount"], tax_rate, totals["tax_amount"],
            totals["total"], currency_code, exchange_rate, created_by,
        ),
    )
    quote_id = cur.lastrowid
    _insert_quote_items(db, cid, quote_id, items)
    return quote_id, number, totals


def _render_quote_form(db, data, items, errors, quote=None):
    cid = g.company["id"]
    base_code = active_currency_code()
    base_dec = currency_decimals(base_code)
    selected = str(data.get("currency_code") or base_code).upper()
    if selected not in CURRENCIES:
        selected = base_code
    rate = float(data.get("_exchange_rate") or data.get("exchange_rate") or 1.0)
    if selected == base_code:
        rate = 1.0
    else:
        stored_rate = currency_rate(db, cid, selected, base_code)
        if stored_rate is not None and not data.get("_exchange_rate"):
            rate = stored_rate

    clients = db.execute(
        "SELECT id, name, company FROM clients WHERE company_id = ? ORDER BY name COLLATE NOCASE", (cid,)
    ).fetchall()
    product_rows = db.execute(
        "SELECT id, name, sku, unit, price, description FROM products "
        "WHERE company_id = ? AND is_active = 1 ORDER BY name COLLATE NOCASE",
        (cid,),
    ).fetchall()
    products = []
    for row in product_rows:
        converted = convert_from_base_minor(row["price"], base_code, selected, rate)
        products.append({
            "id": row["id"], "name": row["name"], "sku": row["sku"], "unit": row["unit"],
            "description": row["description"], "price_base": row["price"],
            "price": converted, "price_display": format_money(converted, selected),
        })

    currencies = company_currencies(db, cid, base_code)
    if not any(item["code"] == selected for item in currencies):
        info = currency_info(selected)
        currencies.append({
            "code": selected, "rate_to_base": rate, "name": info["name"],
            "symbol": info["symbol"], "decimals": info["decimals"],
        })
    plan = (g.get("subscription_state") or {}).get("plan") or {}
    multi_currency_allowed = bool(plan.get("multi_currency")) if plan else True
    settings = get_settings(db)
    cur_info = currency_info(selected)
    return render_template(
        "quotes/form.html",
        data=data,
        items=items,
        errors=errors,
        quote=quote,
        clients=clients,
        products=products,
        settings=settings,
        currencies=currencies,
        cur_info=cur_info,
        base_code=base_code,
        base_decimals=base_dec,
        multi_currency_allowed=multi_currency_allowed,
    )


@bp.get("")
@login_required
def index():
    db = get_db()
    cid = g.company["id"]
    q = clean_line(request.args.get("q"), 80)
    status = request.args.get("status", "")
    if status not in QUOTE_STATUS_LABELS:
        status = ""
    page = parse_int(request.args.get("page"), 1, 100000) or 1

    clauses = ["q.company_id = ?"]
    params: list = [cid]
    if status:
        clauses.append("q.status = ?")
        params.append(status)
    if q:
        like = f"%{q}%"
        clauses.append("(q.number LIKE ? OR c.name LIKE ? OR c.company LIKE ?)")
        params.extend([like, like, like])
    where = "WHERE " + " AND ".join(clauses)

    total = db.execute(
        f"SELECT COUNT(*) FROM quotes q "
        f"JOIN clients c ON c.id = q.client_id AND c.company_id = q.company_id {where}",
        params,
    ).fetchone()[0]
    pages = max(1, math.ceil(total / PER_PAGE))
    page = min(page, pages)
    quotes = db.execute(
        f"""
        SELECT q.*, c.name AS client_name, c.company AS client_company
        FROM quotes q JOIN clients c ON c.id = q.client_id AND c.company_id = q.company_id
        {where}
        ORDER BY q.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, PER_PAGE, (page - 1) * PER_PAGE],
    ).fetchall()
    return render_template(
        "quotes/index.html", quotes=quotes, q=q, status=status, page=page, pages=pages, total=total
    )


@bp.route("/nouveau", methods=["GET", "POST"])
@commercial_write_required
def create():
    db = get_db()
    cid = g.company["id"]
    settings = get_settings(db)
    preset_client = request.args.get("client_id", "")
    if preset_client and not parse_int(preset_client, 1):
        preset_client = ""
    data, items = _quote_form_defaults(settings, preset_client)
    errors: dict = {}

    if request.method == "POST":
        data, items, errors = _parse_quote_form(request.form, db, settings)
        if not errors:
            with db:
                quote_id, number, _totals = create_draft_quote(
                    db,
                    cid,
                    client_id=data["_client_id"],
                    issue_date=data["_issue_date"],
                    valid_until=data["_valid_until"],
                    notes=data["notes"],
                    items=items,
                    discount=data["discount"],
                    tax_rate=data["_tax_rate"],
                    currency_code=data["currency_code"],
                    exchange_rate=data["exchange_rate"],
                    created_by=g.user["id"],
                )
                log_activity(db, "creation", "devis", quote_id, f"Devis {number} créé (brouillon)")
            flash(f"Devis {number} créé en brouillon.", "success")
            return redirect(url_for("quotes.detail", quote_id=quote_id))

    return _render_quote_form(db, data, items, errors)


@bp.get("/<int:quote_id>")
@login_required
def detail(quote_id: int):
    db = get_db()
    cid = g.company["id"]
    quote = db.execute(
        """
        SELECT q.*, c.name AS client_name, c.company AS client_company, c.email AS client_email,
               c.phone AS client_phone, c.address AS client_address, c.city AS client_city,
               c.ninea AS client_ninea, u.name AS creator_name
        FROM quotes q
        JOIN clients c ON c.id = q.client_id AND c.company_id = q.company_id
        LEFT JOIN users u ON u.id = q.created_by
        WHERE q.id = ? AND q.company_id = ?
        """,
        (quote_id, cid),
    ).fetchone()
    if not quote:
        abort(404)
    items = db.execute(
        "SELECT * FROM quote_items WHERE quote_id = ? AND company_id = ? ORDER BY position, id",
        (quote_id, cid),
    ).fetchall()
    linked_invoice = None
    if quote["invoice_id"]:
        linked_invoice = db.execute(
            "SELECT id, number, status FROM invoices WHERE id = ? AND company_id = ?",
            (quote["invoice_id"], cid),
        ).fetchone()
    return render_template(
        "quotes/detail.html",
        quote=quote,
        items=items,
        linked_invoice=linked_invoice,
    )


@bp.post("/<int:quote_id>/envoyer-email")
@commercial_write_required
def envoyer_email(quote_id: int):
    db = get_db()
    cid = g.company["id"]
    quote = db.execute(
        """
        SELECT q.*, c.name AS client_name, c.company AS client_company, c.email AS client_email
        FROM quotes q
        JOIN clients c ON c.id = q.client_id AND c.company_id = q.company_id
        WHERE q.id = ? AND q.company_id = ?
        """,
        (quote_id, cid),
    ).fetchone()
    if not quote:
        abort(404)
    if quote["status"] not in QUOTE_EMAIL_STATUSES:
        flash("Ce document n'est pas dans un statut permettant cet envoi.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))
    to_email = clean_recipient(request.form.get("to_email"))
    if not to_email:
        flash("Adresse e-mail invalide. Vérifiez le destinataire.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))
    items = db.execute(
        "SELECT * FROM quote_items WHERE quote_id = ? AND company_id = ? ORDER BY position, id",
        (quote_id, cid),
    ).fetchall()
    subject, body = build_quote_email(quote, items, get_settings(db))
    try:
        ok = bool(send_email(to_email, subject, body))
    except Exception:
        current_app.logger.exception(
            "Échec de l'envoi e-mail du devis %s", quote["number"]
        )
        ok = False
    if ok:
        with db:
            log_activity(
                db,
                "envoi_email",
                "devis",
                quote_id,
                f"Envoi du devis {quote['number']} par e-mail à {to_email}",
            )
        flash(f"E-mail envoyé à {to_email}.", "success")
    else:
        flash(
            "L'envoi de l'e-mail n'a pas abouti. Vérifiez la configuration SMTP ou réessayez.",
            "error",
        )
    return redirect(url_for("quotes.detail", quote_id=quote_id))


@bp.route("/<int:quote_id>/modifier", methods=["GET", "POST"])
@commercial_write_required
def edit(quote_id: int):
    db = get_db()
    cid = g.company["id"]
    quote = db.execute(
        "SELECT * FROM quotes WHERE id = ? AND company_id = ?", (quote_id, cid)
    ).fetchone()
    if not quote:
        abort(404)
    if quote["status"] != "draft":
        flash("Seuls les devis en brouillon peuvent être modifiés.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))

    settings = get_settings(db)
    rows = db.execute(
        "SELECT * FROM quote_items WHERE quote_id = ? AND company_id = ? ORDER BY position, id",
        (quote_id, cid),
    ).fetchall()
    if request.method == "POST":
        data, items, errors = _parse_quote_form(request.form, db, settings)
        if not errors:
            with db:
                changed = db.execute(
                    """
                    UPDATE quotes SET client_id = ?, issue_date = ?, valid_until = ?, notes = ?,
                        subtotal = ?, discount = ?, tax_rate = ?, tax_amount = ?, total = ?,
                        currency_code = ?, exchange_rate = ?, updated_at = datetime('now')
                    WHERE id = ? AND company_id = ? AND status = 'draft'
                    """,
                    (
                        data["_client_id"], data["_issue_date"], data["_valid_until"], data["notes"],
                        data["subtotal"], data["discount"], data["_tax_rate"], data["tax_amount"],
                        data["total"], data["currency_code"], data["exchange_rate"],
                        quote_id, cid,
                    ),
                )
                if changed.rowcount != 1:
                    flash("Ce devis n'est plus en brouillon.", "error")
                    return redirect(url_for("quotes.detail", quote_id=quote_id))
                db.execute(
                    "DELETE FROM quote_items WHERE quote_id = ? AND company_id = ?",
                    (quote_id, cid),
                )
                _insert_quote_items(db, cid, quote_id, items)
                log_activity(db, "modification", "devis", quote_id, f"Devis {quote['number']} modifié")
            flash("Devis mis à jour.", "success")
            return redirect(url_for("quotes.detail", quote_id=quote_id))
    else:
        code = quote["currency_code"] or active_currency_code()
        tax_rate = quote["tax_rate"]
        tax_text = str(tax_rate).rstrip("0").rstrip(".") if "." in str(tax_rate) else str(tax_rate)
        if tax_text == "":
            tax_text = "0"
        data = {
            "client_id": str(quote["client_id"]),
            "issue_date": quote["issue_date"],
            "valid_until": quote["valid_until"] or "",
            "notes": quote["notes"],
            "discount": amount_input_value(quote["discount"], code),
            "tax_rate": tax_text,
            "currency_code": code,
            "exchange_rate": float(quote["exchange_rate"] or 1),
            "_exchange_rate": float(quote["exchange_rate"] or 1),
            "_subtotal": quote["subtotal"],
            "_discount_minor": quote["discount"],
            "_tax_amount": quote["tax_amount"],
            "_total": quote["total"],
        }
        items = [
            {
                "product_id": str(row["product_id"]) if row["product_id"] else "",
                "description": row["description"],
                "quantity": str(row["quantity"]),
                "unit_price": amount_input_value(row["unit_price"], code),
                "unit_price_minor": row["unit_price"],
                "line_total": row["line_total"],
            }
            for row in rows
        ] or [{
            "product_id": "", "description": "", "quantity": "1",
            "unit_price": "", "unit_price_minor": 0, "line_total": 0,
        }]
        errors = {}

    return _render_quote_form(db, data, items, errors, quote=quote)


@bp.post("/<int:quote_id>/supprimer")
@commercial_write_required
def delete(quote_id: int):
    db = get_db()
    cid = g.company["id"]
    quote = db.execute(
        "SELECT * FROM quotes WHERE id = ? AND company_id = ?", (quote_id, cid)
    ).fetchone()
    if not quote:
        abort(404)
    if quote["status"] != "draft":
        flash("Seuls les devis en brouillon peuvent être supprimés.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))
    with db:
        removed = db.execute(
            "DELETE FROM quotes WHERE id = ? AND company_id = ? AND status = 'draft'",
            (quote_id, cid),
        )
        if removed.rowcount != 1:
            flash("Ce devis n'est plus en brouillon.", "error")
            return redirect(url_for("quotes.detail", quote_id=quote_id))
        log_activity(db, "suppression", "devis", quote_id, f"Brouillon {quote['number']} supprimé")
    flash(f"Brouillon {quote['number']} supprimé.", "success")
    return redirect(url_for("quotes.index"))


@bp.post("/<int:quote_id>/accepter")
@commercial_write_required
def accept(quote_id: int):
    db = get_db()
    cid = g.company["id"]
    quote = db.execute(
        "SELECT * FROM quotes WHERE id = ? AND company_id = ?", (quote_id, cid)
    ).fetchone()
    if not quote:
        abort(404)
    if quote["status"] != "draft":
        flash("Seul un devis en brouillon peut être accepté.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))
    with db:
        updated = db.execute(
            "UPDATE quotes SET status = 'accepted', accepted_at = datetime('now'), updated_at = datetime('now') "
            "WHERE id = ? AND company_id = ? AND status = 'draft' AND invoice_id IS NULL",
            (quote_id, cid),
        )
        if updated.rowcount != 1:
            flash("Ce devis a changé entre-temps.", "error")
            return redirect(url_for("quotes.detail", quote_id=quote_id))
        log_activity(db, "acceptation", "devis", quote_id, f"Devis {quote['number']} accepté")
    flash(f"Devis {quote['number']} accepté. Vous pouvez maintenant le convertir en facture.", "success")
    return redirect(url_for("quotes.detail", quote_id=quote_id))


@bp.post("/<int:quote_id>/refuser")
@commercial_write_required
def refuse(quote_id: int):
    db = get_db()
    cid = g.company["id"]
    quote = db.execute(
        "SELECT * FROM quotes WHERE id = ? AND company_id = ?", (quote_id, cid)
    ).fetchone()
    if not quote:
        abort(404)
    if quote["status"] not in ("draft", "accepted") or quote["invoice_id"]:
        flash("Ce devis ne peut plus être refusé.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))
    with db:
        updated = db.execute(
            "UPDATE quotes SET status = 'refused', refused_at = datetime('now'), updated_at = datetime('now') "
            "WHERE id = ? AND company_id = ? AND status IN ('draft', 'accepted') AND invoice_id IS NULL",
            (quote_id, cid),
        )
        if updated.rowcount != 1:
            flash("Ce devis a changé entre-temps.", "error")
            return redirect(url_for("quotes.detail", quote_id=quote_id))
        log_activity(db, "refus", "devis", quote_id, f"Devis {quote['number']} refusé")
    flash(f"Devis {quote['number']} refusé.", "success")
    return redirect(url_for("quotes.detail", quote_id=quote_id))


def _load_quote_items_for_conversion(db, cid: int, quote_id: int) -> tuple[list[dict], str | None]:
    rows = db.execute(
        "SELECT * FROM quote_items WHERE quote_id = ? AND company_id = ? ORDER BY position, id",
        (quote_id, cid),
    ).fetchall()
    items: list[dict] = []
    product_cache: dict[int, bool] = {}
    for index, row in enumerate(rows, start=1):
        description = str(row["description"] or "")
        quantity = row["quantity"]
        unit_price = row["unit_price"]
        line_total = row["line_total"]
        if (
            not description.strip()
            or not isinstance(quantity, int) or quantity <= 0
            or not isinstance(unit_price, int) or unit_price < 0
            or not isinstance(line_total, int) or line_total != quantity * unit_price
        ):
            return [], f"Ligne {index} invalide dans le devis."
        product_id = row["product_id"]
        if product_id is not None:
            if product_id not in product_cache:
                product_cache[product_id] = db.execute(
                    "SELECT 1 FROM products WHERE id = ? AND company_id = ?", (product_id, cid)
                ).fetchone() is not None
            if not product_cache[product_id]:
                return [], f"Ligne {index} : produit introuvable dans cette entreprise."
        items.append(
            {
                "product_id": product_id,
                "description": description,
                "quantity": quantity,
                "unit_price_minor": unit_price,
                "line_total": line_total,
            }
        )
    if not items:
        return [], "Ce devis ne contient aucune ligne valide."
    return items, None


def _create_invoice_from_quote(db, cid: int, quote, items: list[dict], settings) -> tuple[int, str]:
    issue_date = today_iso()
    try:
        terms = int(settings.get("payment_terms_days") or 30)
    except (TypeError, ValueError):
        terms = 30
    terms = max(0, min(terms, 365))
    due_date = add_days(issue_date, terms)
    return create_draft_invoice(
        db,
        cid,
        client_id=quote["client_id"],
        issue_date=issue_date,
        due_date=due_date,
        notes=quote["notes"],
        items=items,
        subtotal=quote["subtotal"],
        discount=quote["discount"],
        tax_rate=float(quote["tax_rate"]),
        tax_amount=quote["tax_amount"],
        total=quote["total"],
        currency_code=quote["currency_code"],
        exchange_rate=float(quote["exchange_rate"] or 1),
        created_by=g.user["id"],
        settings=settings,
    )


def _log_conversion(db, quote, invoice_id: int, number: str) -> None:
    log_activity(
        db, "conversion", "devis", quote["id"], f"Devis {quote['number']} converti en facture {number}"
    )
    log_activity(
        db, "creation", "facture", invoice_id,
        f"Facture {number} créée depuis le devis {quote['number']} (brouillon)",
    )


@bp.post("/<int:quote_id>/convertir")
@commercial_write_required
def convert(quote_id: int):
    db = get_db()
    cid = g.company["id"]

    company = db.execute(
        "SELECT id FROM companies WHERE id = ? AND is_active = 1", (cid,)
    ).fetchone()
    if not company:
        flash("Entreprise active introuvable.", "error")
        return redirect(url_for("quotes.index"))

    quote = db.execute(
        "SELECT * FROM quotes WHERE id = ? AND company_id = ?", (quote_id, cid)
    ).fetchone()
    if not quote:
        abort(404)
    if quote["status"] == "converted" or quote["invoice_id"]:
        flash("Ce devis a déjà été converti en facture.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))
    if quote["status"] != "accepted":
        flash("Seul un devis accepté peut être converti en facture.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))

    client = db.execute(
        "SELECT id FROM clients WHERE id = ? AND company_id = ?", (quote["client_id"], cid)
    ).fetchone()
    if not client:
        flash("Client du devis introuvable dans cette entreprise : conversion impossible.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))

    items, line_problem = _load_quote_items_for_conversion(db, cid, quote_id)
    if line_problem:
        flash(line_problem, "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))

    base_code = active_currency_code()
    if quote["currency_code"] not in CURRENCIES:
        flash("Devise du devis invalide : conversion impossible.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))
    if quote["currency_code"] != base_code:
        if currency_rate(db, cid, quote["currency_code"], base_code) is None:
            flash("La devise du devis n'est pas activée pour cette entreprise.", "error")
            return redirect(url_for("quotes.detail", quote_id=quote_id))
        problem = quota_problem(db, cid, "multi_currency")
        if problem:
            flash(problem, "error")
            return redirect(url_for("quotes.detail", quote_id=quote_id))

    problem = quota_problem(db, cid, "invoices_month", 1)
    if problem:
        flash(problem, "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))

    settings = get_settings(db)
    try:
        with db:
            invoice_id, number = _create_invoice_from_quote(db, cid, quote, items, settings)
            updated = db.execute(
                """
                UPDATE quotes SET status = 'converted', invoice_id = ?, converted_at = datetime('now'),
                                  updated_at = datetime('now')
                WHERE id = ? AND company_id = ? AND status = 'accepted' AND invoice_id IS NULL
                """,
                (invoice_id, quote_id, cid),
            )
            if updated.rowcount != 1:
                raise _QuoteAlreadyConverted()
            _log_conversion(db, quote, invoice_id, number)
    except _QuoteAlreadyConverted:
        flash("Ce devis a déjà été converti en facture.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))
    except Exception as exc:
        current_app.logger.warning("Conversion du devis %s échouée : %s", quote_id, exc)
        flash("La conversion a échoué. Aucune facture n'a été créée.", "error")
        return redirect(url_for("quotes.detail", quote_id=quote_id))

    flash(f"Devis {quote['number']} converti en facture {number} (brouillon).", "success")
    return redirect(url_for("invoices.detail", invoice_id=invoice_id))


@bp.get("/<int:quote_id>/impression")
@login_required
def print_view(quote_id: int):
    db = get_db()
    cid = g.company["id"]
    quote = db.execute(
        """
        SELECT q.*, c.name AS client_name, c.company AS client_company, c.email AS client_email,
               c.phone AS client_phone, c.address AS client_address, c.city AS client_city,
               c.ninea AS client_ninea
        FROM quotes q JOIN clients c ON c.id = q.client_id AND c.company_id = q.company_id
        WHERE q.id = ? AND q.company_id = ?
        """,
        (quote_id, cid),
    ).fetchone()
    if not quote:
        abort(404)
    items = db.execute(
        "SELECT * FROM quote_items WHERE quote_id = ? AND company_id = ? ORDER BY position, id",
        (quote_id, cid),
    ).fetchall()
    settings = get_settings(db)
    return render_template(
        "quotes/print.html",
        quote=quote,
        items=items,
        settings=settings,
        amount_words=amount_to_words_currency(quote["total"], quote["currency_code"]),
    )
