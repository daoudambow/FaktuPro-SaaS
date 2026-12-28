"""Factures, lignes de facture et paiements (isolés par entreprise, multidevises)."""
from __future__ import annotations

import math
import re
import secrets
from decimal import Decimal, ROUND_HALF_UP

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for

from . import snapshot
from .billing import quota_problem
from .documents_email import (
    INVOICE_EMAIL_STATUSES,
    build_invoice_email,
    clean_recipient,
)
from .emails import send_email
from .credit_approvals import (
    STATUS_LABELS as CREDIT_APPROVAL_LABELS,
    client_exposure_base,
    invoice_base_total,
    invoice_fingerprint,
)
from .credit_notes import (
    STATUS_LABELS as CREDIT_NOTE_LABELS,
    net_remaining,
    status_for_net,
    valid_credit_notes_total,
)
from .currency import (
    CURRENCIES,
    VALID_CREDIT_NOTES_SQL,
    amount_input_value,
    amount_to_words_currency,
    base_amount_sql,
    convert_from_base_minor,
    currency_decimals,
    currency_info,
    format_money,
    valid_credit_notes_sql,
)
from .db import get_db
from .decorators import admin_required, commercial_write_required, login_required, payment_entry_required
from .stock import record_stock_movement
from .utils import (
    PAYMENT_METHODS,
    STATUS_LABELS,
    active_currency_code,
    active_currency_decimals,
    add_days,
    build_whatsapp_url,
    clean_line,
    clean_text,
    format_datefr,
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
receipts_bp = Blueprint("receipts", __name__, url_prefix="/recus")

PAYMENT_METHOD_FR = {
    "Espèces": "Espèces",
    "Virement": "Virement",
    "Wave": "Wave",
    "Orange Money": "Orange Money",
    "Chèque": "Chèque",
    "Autre": "Autre",
    "Cash": "Espèces",
    "Bank transfer": "Virement",
    "Check": "Chèque",
    "Other": "Autre",
}
RECEIPT_NOTE_MAX = 200


def _is_unique_violation(exc: Exception) -> bool:
    text = str(exc).lower()
    return "unique" in text or "duplicate" in text


def _next_receipt_number(db, cid: int, year: str) -> str:
    prefix = f"REC-{year}-"
    rows = db.execute(
        "SELECT number FROM payment_receipts WHERE company_id = ? AND number LIKE ?",
        (cid, prefix + "%"),
    ).fetchall()
    max_seq = 0
    for row in rows:
        suffix = str(row["number"])[len(prefix):]
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))
    return f"{prefix}{max_seq + 1:04d}"

PER_PAGE = 12
PAYMENTS_PER_PAGE = 15
MAX_LINES = 60
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


class _DuplicatePayment(Exception):
    """Jeton de paiement déjà enregistré pour cette entreprise."""


class _CreditLimitExceeded(PermissionError):
    """Plafond de crédit dépassé sans approbation valide et à jour."""

    def __init__(self, limit_label: str, stale_approval: bool = False):
        super().__init__(limit_label)
        self.limit_label = limit_label
        self.stale_approval = stale_approval


def _safe_prefix(raw: str) -> str:
    prefix = re.sub(r"[^A-Z0-9]", "", str(raw or "FAC").upper())[:10]
    return prefix or "FAC"


def _build_whatsapp_reminder(invoice: dict, remaining: int, company_name: str) -> tuple[str, str]:
    """Prépare le texte et le lien wa.me d'une relance manuelle (aucune écriture en base)."""
    client_name = clean_line(invoice.get("client_name"), 160)
    client_company = clean_line(invoice.get("client_company"), 160)
    if client_company and client_company != client_name:
        greeting = f"{client_name} ({client_company})" if client_name else client_company
    else:
        greeting = client_name or client_company or "Madame, Monsieur"
    currency_code = invoice.get("currency_code") or active_currency_code()
    total_text = format_money(invoice.get("total", 0), currency_code)
    paid_text = format_money(invoice.get("amount_paid", 0), currency_code)
    remaining_text = format_money(max(0, int(remaining or 0)), currency_code)
    due_date_text = format_datefr(invoice.get("due_date"))
    number = clean_line(invoice.get("number"), 80)
    issuer = clean_line(company_name, 160) or "—"
    text = (
        f"Bonjour {greeting},\n\n"
        f"Sauf erreur de notre part, notre facture n° {number} "
        f"(date d'échéance : {due_date_text}) est en attente de règlement.\n"
        f"- Montant total : {total_text}\n"
        f"- Déjà réglé : {paid_text}\n"
        f"- Reste à régler : {remaining_text}\n\n"
        "Merci de nous faire parvenir votre règlement ou de nous confirmer votre date de paiement. "
        "N'hésitez pas à nous contacter pour toute question.\n\n"
        "Cordialement,\n"
        f"{issuer}"
    )
    return build_whatsapp_url(invoice.get("client_phone"), text), text


def _compute_totals(items: list[dict], discount: int, tax_rate: float) -> dict:
    subtotal = sum(int(item["quantity"]) * int(item["unit_price_minor"]) for item in items)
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


def _next_invoice_number(db, cid: int, prefix: str, year: str) -> str:
    prefix = _safe_prefix(prefix)
    like = f"{prefix}-{year}-%"
    rows = db.execute(
        "SELECT number FROM invoices WHERE company_id = ? AND number LIKE ?", (cid, like)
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
            "SELECT 1 FROM invoices WHERE company_id = ? AND number = ?", (cid, candidate)
        ).fetchone()
        if not exists:
            return candidate
        seq += 1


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
    result = [dict(row) for row in rows]
    if not any(item["code"] == base_code for item in result):
        info = currency_info(base_code)
        result.insert(0, {
            "code": base_code, "rate_to_base": 1.0, "name": info["name"],
            "symbol": info["symbol"], "decimals": info["decimals"],
        })
    return result


def _currency_rate(db, cid: int, code: str, base_code: str) -> float | None:
    if code == base_code:
        return 1.0
    row = db.execute(
        "SELECT rate_to_base FROM company_currencies WHERE company_id = ? AND currency_code = ?",
        (cid, code),
    ).fetchone()
    return float(row["rate_to_base"]) if row else None


def compute_totals(items: list[dict], discount: int, tax_rate: float) -> dict:
    return _compute_totals(items, discount, tax_rate)


def company_currencies(db, cid: int, base_code: str) -> list[dict]:
    return _company_currencies(db, cid, base_code)


def currency_rate(db, cid: int, code: str, base_code: str) -> float | None:
    return _currency_rate(db, cid, code, base_code)


def next_invoice_number(db, cid: int, prefix: str, year: str) -> str:
    return _next_invoice_number(db, cid, prefix, year)


def insert_invoice_items(db, cid: int, invoice_id: int, items: list[dict]) -> None:
    """Insère les lignes d'une facture (sans valider la transaction)."""
    for position, item in enumerate(items):
        db.execute(
            """
            INSERT INTO invoice_items (company_id, invoice_id, product_id, description, quantity,
                                       unit_price, line_total, position)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid, invoice_id, item["product_id"], item["description"], item["quantity"],
                item["unit_price_minor"], item["line_total"], position,
            ),
        )


def create_draft_invoice(
    db,
    cid: int,
    *,
    client_id: int,
    issue_date: str,
    due_date: str,
    notes: str,
    items: list[dict],
    subtotal: int,
    discount: int,
    tax_rate: float,
    tax_amount: int,
    total: int,
    currency_code: str,
    exchange_rate: float,
    created_by: int | None,
    settings: dict | None = None,
    number: str | None = None,
) -> tuple[int, str]:
    """Crée une facture brouillon et ses lignes (transaction gérée par l'appelant)."""
    if number is None:
        prefix = (settings or {}).get("invoice_prefix", "FAC")
        number = _next_invoice_number(db, cid, prefix, issue_date[:4])
    cur = db.execute(
        """
        INSERT INTO invoices (company_id, number, client_id, status, issue_date, due_date, notes,
                              subtotal, discount, tax_rate, tax_amount, total,
                              amount_paid, currency_code, exchange_rate, created_by)
        VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
        """,
        (
            cid, number, client_id, issue_date, due_date, notes,
            subtotal, discount, tax_rate, tax_amount, total,
            currency_code, exchange_rate, created_by,
        ),
    )
    invoice_id = cur.lastrowid
    insert_invoice_items(db, cid, invoice_id, items)
    return invoice_id, number


def _invoice_form_defaults(db, settings, client_id: str = "") -> tuple[dict, list[dict]]:
    today = today_iso()
    try:
        terms = int(settings.get("payment_terms_days") or 30)
    except ValueError:
        terms = 30
    terms = max(0, min(terms, 365))
    base_code = active_currency_code()
    data = {
        "client_id": client_id,
        "issue_date": today,
        "due_date": add_days(today, terms),
        "notes": settings.get("invoice_notes", ""),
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


def _parse_invoice_form(form, db, settings) -> tuple[dict, list[dict], dict]:
    cid = g.company["id"]
    base_code = active_currency_code()
    base_dec = currency_decimals(base_code)
    data = {
        "client_id": clean_line(form.get("client_id"), 20),
        "issue_date": clean_line(form.get("issue_date"), 10),
        "due_date": clean_line(form.get("due_date"), 10),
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
        rate = _currency_rate(db, cid, currency_code, base_code)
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
    client = None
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

    discount = parse_amount(data["discount"], decimals)
    if discount is None:
        errors["discount"] = "Remise invalide (montant positif dans la devise de la facture)."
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


def _render_invoice_form(db, data, items, errors, invoice=None):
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
        stored_rate = _currency_rate(db, cid, selected, base_code)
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

    currencies = _company_currencies(db, cid, base_code)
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
        "invoices/form.html",
        data=data,
        items=items,
        errors=errors,
        invoice=invoice,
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
    if status not in STATUS_LABELS:
        status = ""
    page = parse_int(request.args.get("page"), 1, 100000) or 1

    clauses = ["i.company_id = ?"]
    params: list = [cid]
    if status:
        clauses.append("i.status = ?")
        params.append(status)
    if q:
        like = f"%{q}%"
        clauses.append("(i.number LIKE ? OR c.name LIKE ? OR c.company LIKE ?)")
        params.extend([like, like, like])
    where = "WHERE " + " AND ".join(clauses)

    total = db.execute(
        f"SELECT COUNT(*) FROM invoices i "
        f"JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id {where}",
        params,
    ).fetchone()[0]
    pages = max(1, math.ceil(total / PER_PAGE))
    page = min(page, pages)
    invoices = db.execute(
        f"""
        SELECT i.*, c.name AS client_name, c.company AS client_company,
               {VALID_CREDIT_NOTES_SQL} AS credit_notes_total
        FROM invoices i JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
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
@commercial_write_required
def create():
    db = get_db()
    cid = g.company["id"]
    settings = get_settings(db)
    preset_client = request.args.get("client_id", "")
    if preset_client and not parse_int(preset_client, 1):
        preset_client = ""
    data, items = _invoice_form_defaults(db, settings, preset_client)
    errors: dict = {}

    if request.method == "POST":
        data, items, errors = _parse_invoice_form(request.form, db, settings)
        if not errors:
            problem = quota_problem(db, cid, "invoices_month", 1)
            if problem:
                errors["quota"] = problem
        if not errors:
            with db:
                invoice_id, number = create_draft_invoice(
                    db,
                    cid,
                    client_id=data["_client_id"],
                    issue_date=data["_issue_date"],
                    due_date=data["_due_date"],
                    notes=data["notes"],
                    items=items,
                    subtotal=data["subtotal"],
                    discount=data["discount"],
                    tax_rate=data["_tax_rate"],
                    tax_amount=data["tax_amount"],
                    total=data["total"],
                    currency_code=data["currency_code"],
                    exchange_rate=data["exchange_rate"],
                    created_by=g.user["id"],
                    settings=settings,
                )
                log_activity(db, "creation", "facture", invoice_id, f"Facture {number} créée (brouillon)")
            flash(f"Facture {number} créée en brouillon.", "success")
            return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    return _render_invoice_form(db, data, items, errors)


@bp.get("/<int:invoice_id>")
@login_required
def detail(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        """
        SELECT i.*, c.name AS client_name, c.company AS client_company, c.email AS client_email,
               c.phone AS client_phone, c.address AS client_address, c.city AS client_city,
               c.ninea AS client_ninea, u.name AS creator_name
        FROM invoices i
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        LEFT JOIN users u ON u.id = i.created_by
        WHERE i.id = ? AND i.company_id = ?
        """,
        (invoice_id, cid),
    ).fetchone()
    if not invoice:
        abort(404)
    items = db.execute(
        "SELECT * FROM invoice_items WHERE invoice_id = ? AND company_id = ? ORDER BY position, id",
        (invoice_id, cid),
    ).fetchall()
    payments = db.execute(
        """
        SELECT p.*, u.name AS creator_name
        FROM payments p LEFT JOIN users u ON u.id = p.created_by
        WHERE p.invoice_id = ? AND p.company_id = ? ORDER BY p.paid_at DESC, p.id DESC
        """,
        (invoice_id, cid),
    ).fetchall()
    receipt_rows = db.execute(
        """
        SELECT r.id, r.payment_id, r.number
        FROM payment_receipts r
        JOIN payments p ON p.id = r.payment_id AND p.company_id = r.company_id
        WHERE r.company_id = ? AND p.invoice_id = ? AND p.company_id = ?
        """,
        (cid, invoice_id, cid),
    ).fetchall()
    receipts_by_payment = {row["payment_id"]: row for row in receipt_rows}
    reminders = db.execute(
        """
        SELECT r.step, r.sent_at, r.recipient_email
        FROM reminders r
        JOIN invoices i ON i.id = r.invoice_id AND i.company_id = ?
        WHERE r.invoice_id = ? AND r.sent_at IS NOT NULL
        ORDER BY r.sent_at DESC, r.step DESC
        """,
        (cid, invoice_id),
    ).fetchall()
    approvals = db.execute(
        """
        SELECT a.*, ru.name AS requester_name, du.name AS decider_name
        FROM credit_approvals a
        LEFT JOIN users ru ON ru.id = a.requested_by
        LEFT JOIN users du ON du.id = a.decided_by
        WHERE a.company_id = ? AND a.invoice_id = ?
        ORDER BY a.id DESC
        """,
        (cid, invoice_id),
    ).fetchall()
    credit_notes = db.execute(
        """
        SELECT cn.*, cu.name AS creator_name, au.name AS canceller_name
        FROM credit_notes cn
        LEFT JOIN users cu ON cu.id = cn.created_by
        LEFT JOIN users au ON au.id = cn.cancelled_by
        WHERE cn.company_id = ? AND cn.invoice_id = ?
        ORDER BY cn.id DESC
        """,
        (cid, invoice_id),
    ).fetchall()
    credit_notes_total = sum(
        int(note["amount"] or 0) for note in credit_notes if note["status"] == "valid"
    )
    client_row = db.execute(
        "SELECT credit_limit FROM clients WHERE id = ? AND company_id = ?",
        (invoice["client_id"], cid),
    ).fetchone()
    credit_limit = int(client_row["credit_limit"] or 0) if client_row else 0
    current_exposure = client_exposure_base(db, cid, invoice["client_id"])
    current_invoice_base = invoice_base_total(db, cid, invoice_id)
    new_exposure_if_validated = current_exposure + current_invoice_base
    current_fingerprint = invoice_fingerprint(db, cid, invoice_id)
    pending_approval = None
    valid_approval = None
    for row in approvals:
        if row["status"] == "pending" and pending_approval is None:
            pending_approval = row
        elif (
            row["status"] == "approved"
            and not row["consumed_at"]
            and valid_approval is None
            and row["fingerprint"] == current_fingerprint
        ):
            valid_approval = row
    latest_approval = approvals[0] if approvals else None
    edit_locked = any(
        row["status"] == "pending"
        or (row["status"] == "approved" and not row["consumed_at"])
        for row in approvals
    )
    needs_approval_request = bool(
        invoice["status"] == "draft"
        and g.user["role"] != "admin"
        and credit_limit > 0
        and new_exposure_if_validated > credit_limit
        and pending_approval is None
        and valid_approval is None
    )

    invoice, invoice_settings = snapshot.apply(invoice, get_settings(db))
    remaining = net_remaining(invoice["total"], invoice["amount_paid"], credit_notes_total)
    can_create_credit_note = (
        invoice["status"] in ("sent", "partial") and remaining > 0
    )
    wa_reminder_url = ""
    wa_reminder_text = ""
    if invoice["status"] in ("sent", "partial"):
        company_name = invoice_settings.get("company_name") or (g.company["name"] if g.company else "")
        wa_reminder_url, wa_reminder_text = _build_whatsapp_reminder(
            invoice, remaining, company_name
        )
    return render_template(
        "invoices/detail.html",
        invoice=invoice,
        items=items,
        payments=payments,
        receipts_by_payment=receipts_by_payment,
        reminders=reminders,
        approvals=approvals,
        pending_approval=pending_approval,
        valid_approval=valid_approval,
        latest_approval=latest_approval,
        edit_locked=edit_locked,
        credit_limit=credit_limit,
        current_exposure=current_exposure,
        new_exposure_if_validated=new_exposure_if_validated,
        needs_approval_request=needs_approval_request,
        approval_status_labels=CREDIT_APPROVAL_LABELS,
        credit_notes=credit_notes,
        credit_notes_total=credit_notes_total,
        credit_note_status_labels=CREDIT_NOTE_LABELS,
        can_create_credit_note=can_create_credit_note,
        remaining=remaining,
        payment_methods=PAYMENT_METHODS,
        today=today_iso(),
        currency_decimals=currency_decimals(invoice["currency_code"]),
        payment_token=secrets.token_urlsafe(32),
        wa_reminder_url=wa_reminder_url,
        wa_reminder_text=wa_reminder_text,
    )


@bp.post("/<int:invoice_id>/envoyer-email")
@commercial_write_required
def envoyer_email(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        """
        SELECT i.*, c.name AS client_name, c.company AS client_company, c.email AS client_email
        FROM invoices i
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        WHERE i.id = ? AND i.company_id = ?
        """,
        (invoice_id, cid),
    ).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] not in INVOICE_EMAIL_STATUSES:
        flash("Ce document n'est pas dans un statut permettant cet envoi.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    to_email = clean_recipient(request.form.get("to_email"))
    if not to_email:
        flash("Adresse e-mail invalide. Vérifiez le destinataire.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    items = db.execute(
        "SELECT * FROM invoice_items WHERE invoice_id = ? AND company_id = ? ORDER BY position, id",
        (invoice_id, cid),
    ).fetchall()
    invoice_view, invoice_settings = snapshot.apply(invoice, get_settings(db))
    credit_notes_total = valid_credit_notes_total(db, cid, invoice_id)
    remaining = net_remaining(
        invoice_view["total"], invoice_view["amount_paid"], credit_notes_total
    )
    subject, body = build_invoice_email(invoice_view, items, remaining, invoice_settings)
    try:
        ok = bool(send_email(to_email, subject, body))
    except Exception:
        current_app.logger.exception(
            "Échec de l'envoi e-mail de la facture %s", invoice["number"]
        )
        ok = False
    if ok:
        with db:
            log_activity(
                db,
                "envoi_email",
                "facture",
                invoice_id,
                f"Envoi de la facture {invoice['number']} par e-mail à {to_email}",
            )
        flash(f"E-mail envoyé à {to_email}.", "success")
    else:
        flash(
            "L'envoi de l'e-mail n'a pas abouti. Vérifiez la configuration SMTP ou réessayez.",
            "error",
        )
    return redirect(url_for("invoices.detail", invoice_id=invoice_id))


@bp.route("/<int:invoice_id>/modifier", methods=["GET", "POST"])
@commercial_write_required
def edit(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND company_id = ?", (invoice_id, cid)
    ).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] != "draft":
        flash("Seules les factures en brouillon peuvent être modifiées.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    locked_approval = db.execute(
        "SELECT status FROM credit_approvals "
        "WHERE company_id = ? AND invoice_id = ? "
        "AND (status = 'pending' OR (status = 'approved' AND consumed_at IS NULL)) "
        "ORDER BY id DESC LIMIT 1",
        (cid, invoice_id),
    ).fetchone()
    if locked_approval:
        if locked_approval["status"] == "pending":
            message = (
                "Ce brouillon est lié à une demande d'approbation de crédit en attente : "
                "il ne peut pas être modifié tant que l'administrateur n'a pas décidé."
            )
        else:
            message = (
                "Ce brouillon est verrouillé par une approbation de crédit non utilisée : "
                "validez-le ou contactez un administrateur."
            )
        flash(message, "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    settings = get_settings(db)
    rows = db.execute(
        "SELECT * FROM invoice_items WHERE invoice_id = ? AND company_id = ? ORDER BY position, id",
        (invoice_id, cid),
    ).fetchall()
    if request.method == "POST":
        data, items, errors = _parse_invoice_form(request.form, db, settings)
        if not errors:
            with db:
                changed = db.execute(
                    """
                    UPDATE invoices SET client_id = ?, issue_date = ?, due_date = ?, notes = ?,
                        subtotal = ?, discount = ?, tax_rate = ?, tax_amount = ?, total = ?,
                        currency_code = ?, exchange_rate = ?, updated_at = datetime('now')
                    WHERE id = ? AND company_id = ? AND status = 'draft'
                    """,
                    (
                        data["_client_id"], data["_issue_date"], data["_due_date"], data["notes"],
                        data["subtotal"], data["discount"], data["_tax_rate"], data["tax_amount"],
                        data["total"], data["currency_code"], data["exchange_rate"],
                        invoice_id, cid,
                    ),
                )
                if changed.rowcount != 1:
                    flash("Cette facture n'est plus en brouillon.", "error")
                    return redirect(url_for("invoices.detail", invoice_id=invoice_id))
                db.execute(
                    "DELETE FROM invoice_items WHERE invoice_id = ? AND company_id = ?",
                    (invoice_id, cid),
                )
                for position, item in enumerate(items):
                    db.execute(
                        """
                        INSERT INTO invoice_items (company_id, invoice_id, product_id, description, quantity,
                                                   unit_price, line_total, position)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            cid, invoice_id, item["product_id"], item["description"], item["quantity"],
                            item["unit_price_minor"], item["line_total"], position,
                        ),
                    )
                log_activity(db, "modification", "facture", invoice_id, f"Facture {invoice['number']} modifiée")
            flash("Facture mise à jour.", "success")
            return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    else:
        code = invoice["currency_code"] or active_currency_code()
        tax_rate = invoice["tax_rate"]
        tax_text = str(tax_rate).rstrip("0").rstrip(".") if "." in str(tax_rate) else str(tax_rate)
        if tax_text == "":
            tax_text = "0"
        data = {
            "client_id": str(invoice["client_id"]),
            "issue_date": invoice["issue_date"],
            "due_date": invoice["due_date"],
            "notes": invoice["notes"],
            "discount": amount_input_value(invoice["discount"], code),
            "tax_rate": tax_text,
            "currency_code": code,
            "exchange_rate": float(invoice["exchange_rate"] or 1),
            "_exchange_rate": float(invoice["exchange_rate"] or 1),
            "_subtotal": invoice["subtotal"],
            "_discount_minor": invoice["discount"],
            "_tax_amount": invoice["tax_amount"],
            "_total": invoice["total"],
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

    return _render_invoice_form(db, data, items, errors, invoice=invoice)


@bp.post("/<int:invoice_id>/valider")
@commercial_write_required
def validate(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND company_id = ?", (invoice_id, cid)
    ).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] != "draft":
        flash("Cette facture n'est plus en brouillon.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    rows = db.execute(
        """
        SELECT ii.product_id, SUM(ii.quantity) AS qty
        FROM invoice_items ii
        WHERE ii.invoice_id = ? AND ii.company_id = ? AND ii.product_id IS NOT NULL
        GROUP BY ii.product_id
        """,
        (invoice_id, cid),
    ).fetchall()
    needed = []
    problems = []
    for row in rows:
        product = db.execute(
            "SELECT id, name, is_service, stock FROM products WHERE id = ? AND company_id = ?",
            (row["product_id"], cid),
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
                    "WHERE id = ? AND company_id = ? AND stock >= ?",
                    (qty, product["id"], cid, qty),
                )
                if updated.rowcount != 1:
                    raise ValueError("stock insuffisant")
                stock_row = db.execute(
                    "SELECT stock FROM products WHERE id = ? AND company_id = ?",
                    (product["id"], cid),
                ).fetchone()
                if not stock_row:
                    raise ValueError("stock insuffisant")
                record_stock_movement(
                    db, cid, product["id"], product["name"], "invoice_sale",
                    -int(qty), int(stock_row["stock"]),
                    invoice_id=invoice_id,
                    note=f"Validation facture {invoice['number']}",
                    created_by=g.user["id"],
                )
            updated_invoice = db.execute(
                "UPDATE invoices SET status = 'sent', sent_at = datetime('now'), updated_at = datetime('now') "
                "WHERE id = ? AND company_id = ? AND status = 'draft'",
                (invoice_id, cid),
            )
            if updated_invoice.rowcount != 1:
                raise ValueError("facture déjà validée")
            snapshot.freeze(db, invoice_id, cid)
            client = db.execute(
                "SELECT id, credit_limit FROM clients WHERE id = ? AND company_id = ?",
                (invoice["client_id"], cid),
            ).fetchone()
            approved_for_limit = False
            base = active_currency_code()
            if client["credit_limit"] and g.user["role"] != "admin":
                # Verrouille le client : deux validations simultanées ne dépassent pas le plafond.
                db.execute("UPDATE clients SET credit_limit = credit_limit WHERE id = ?", (client["id"],))
                expr = base_amount_sql(
                    f"i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL}",
                    "i.exchange_rate",
                    "i.currency_code",
                    base,
                )
                owed = db.execute(
                    f"SELECT COALESCE(SUM({expr}), 0) FROM invoices i "
                    "WHERE i.company_id = ? AND i.client_id = ? AND i.status IN ('sent', 'partial')",
                    (cid, client["id"]),
                ).fetchone()[0]
                if owed > client["credit_limit"]:
                    approval = db.execute(
                        "SELECT * FROM credit_approvals "
                        "WHERE company_id = ? AND invoice_id = ? AND status = 'approved' "
                        "AND consumed_at IS NULL ORDER BY id DESC LIMIT 1",
                        (cid, invoice_id),
                    ).fetchone()
                    current_fingerprint = invoice_fingerprint(db, cid, invoice_id)
                    if approval and current_fingerprint and approval["fingerprint"] == current_fingerprint:
                        approved_for_limit = True
                    else:
                        raise _CreditLimitExceeded(
                            format_money(client["credit_limit"], base),
                            stale_approval=bool(approval),
                        )
            # Une facture validée consomme définitivement toute approbation approuvée non utilisée.
            consumed = db.execute(
                "UPDATE credit_approvals SET consumed_at = datetime('now'), consumed_by = ? "
                "WHERE company_id = ? AND invoice_id = ? AND status = 'approved' AND consumed_at IS NULL",
                (g.user["id"], cid, invoice_id),
            )
            if approved_for_limit and consumed.rowcount < 1:
                raise _CreditLimitExceeded(format_money(client["credit_limit"], base), stale_approval=True)
            log_activity(db, "validation", "facture", invoice_id, f"Facture {invoice['number']} validée et envoyée")
    except _CreditLimitExceeded as limit:
        if limit.stale_approval:
            flash(
                f"Plafond de crédit dépassé ({limit.limit_label}). L'approbation de crédit existante "
                "ne correspond plus au brouillon actuel : demandez une nouvelle approbation.",
                "error",
            )
        else:
            flash(
                f"Plafond de crédit dépassé ({limit.limit_label}). Demandez l'approbation du patron "
                "ou faites valider cette facture par un administrateur.",
                "error",
            )
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    except ValueError:
        flash("La validation a échoué (stock ou statut modifié entre-temps). Réessayez.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    flash(f"Facture {invoice['number']} validée : stock mis à jour, statut « Envoyée ».", "success")
    return redirect(url_for("invoices.detail", invoice_id=invoice_id))


@bp.post("/<int:invoice_id>/annuler")
@commercial_write_required
def cancel(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND company_id = ?", (invoice_id, cid)
    ).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] not in ("draft", "sent", "partial"):
        flash("Cette facture ne peut pas être annulée.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    if invoice["amount_paid"] > 0:
        flash("Cette facture a déjà reçu des paiements : supprimez-les d'abord avant de l'annuler.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    linked_credit_note = db.execute(
        "SELECT number FROM credit_notes WHERE company_id = ? AND invoice_id = ? ORDER BY id LIMIT 1",
        (cid, invoice_id),
    ).fetchone()
    if linked_credit_note:
        flash(
            "Cette facture possède des avoirs : annulez d'abord les avoirs avant d'annuler la facture.",
            "error",
        )
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    rows = db.execute(
        "SELECT product_id, SUM(quantity) AS qty FROM invoice_items "
        "WHERE invoice_id = ? AND company_id = ? AND product_id IS NOT NULL GROUP BY product_id",
        (invoice_id, cid),
    ).fetchall()
    with db:
        # Le changement de statut passe en premier : une seule requête peut restaurer le stock.
        updated = db.execute(
            "UPDATE invoices SET status = 'cancelled', cancelled_at = datetime('now'), updated_at = datetime('now') "
            "WHERE id = ? AND company_id = ? AND status = ? AND amount_paid = 0 "
            "AND NOT EXISTS (SELECT 1 FROM credit_notes WHERE invoice_id = ? AND company_id = ?)",
            (invoice_id, cid, invoice["status"], invoice_id, cid),
        )
        if updated.rowcount != 1:
            flash("La facture a changé entre-temps : annulation non effectuée.", "error")
            return redirect(url_for("invoices.detail", invoice_id=invoice_id))
        if invoice["status"] in ("sent", "partial"):
            for row in rows:
                product = db.execute(
                    "SELECT name, is_service FROM products WHERE id = ? AND company_id = ?",
                    (row["product_id"], cid),
                ).fetchone()
                if product and not product["is_service"]:
                    restored = db.execute(
                        "UPDATE products SET stock = stock + ?, updated_at = datetime('now') "
                        "WHERE id = ? AND company_id = ?",
                        (row["qty"], row["product_id"], cid),
                    )
                    if restored.rowcount != 1:
                        continue
                    stock_row = db.execute(
                        "SELECT stock FROM products WHERE id = ? AND company_id = ?",
                        (row["product_id"], cid),
                    ).fetchone()
                    if stock_row:
                        record_stock_movement(
                            db, cid, row["product_id"], product["name"], "invoice_cancel",
                            int(row["qty"]), int(stock_row["stock"]),
                            invoice_id=invoice_id,
                            note=f"Annulation facture {invoice['number']} — retour en stock",
                            created_by=g.user["id"],
                        )
        log_activity(db, "annulation", "facture", invoice_id, f"Facture {invoice['number']} annulée")
    flash(f"Facture {invoice['number']} annulée." + (" Le stock a été restauré." if invoice["status"] in ("sent", "partial") else ""), "success")
    return redirect(url_for("invoices.detail", invoice_id=invoice_id))


@bp.post("/<int:invoice_id>/supprimer")
@commercial_write_required
def delete(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND company_id = ?", (invoice_id, cid)
    ).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] != "draft":
        flash("Seuls les brouillons peuvent être supprimés. Annulez la facture pour les autres statuts.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    approval_history = db.execute(
        "SELECT 1 FROM credit_approvals WHERE invoice_id = ? AND company_id = ? LIMIT 1",
        (invoice_id, cid),
    ).fetchone()
    if approval_history:
        flash(
            "Impossible de supprimer ce brouillon car il possède un historique de demandes "
            "d'approbation de crédit. Conservez-le en brouillon ou traitez sa demande.",
            "error",
        )
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    linked_quote = db.execute(
        "SELECT number FROM quotes WHERE company_id = ? AND invoice_id = ?", (cid, invoice_id)
    ).fetchone()
    if linked_quote:
        flash(
            f"Impossible de supprimer cette facture : elle est liée au devis {linked_quote['number']}.",
            "error",
        )
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    linked_credit_note = db.execute(
        "SELECT number FROM credit_notes WHERE company_id = ? AND invoice_id = ? ORDER BY id LIMIT 1",
        (cid, invoice_id),
    ).fetchone()
    if linked_credit_note:
        flash(
            f"Impossible de supprimer cette facture : elle possède des avoirs ({linked_credit_note['number']}).",
            "error",
        )
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    with db:
        removed = db.execute(
            "DELETE FROM invoices WHERE id = ? AND company_id = ? AND status = 'draft' "
            "AND NOT EXISTS (SELECT 1 FROM credit_notes WHERE invoice_id = ? AND company_id = ?)",
            (invoice_id, cid, invoice_id, cid),
        )
        if removed.rowcount != 1:
            flash("Cette facture n'est plus en brouillon.", "error")
            return redirect(url_for("invoices.detail", invoice_id=invoice_id))
        log_activity(db, "suppression", "facture", invoice_id, f"Brouillon {invoice['number']} supprimé")
    flash(f"Brouillon {invoice['number']} supprimé.", "success")
    return redirect(url_for("invoices.index"))


@bp.get("/<int:invoice_id>/impression")
@login_required
def print_view(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        """
        SELECT i.*, c.name AS client_name, c.company AS client_company, c.email AS client_email,
               c.phone AS client_phone, c.address AS client_address, c.city AS client_city,
               c.ninea AS client_ninea
        FROM invoices i JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        WHERE i.id = ? AND i.company_id = ?
        """,
        (invoice_id, cid),
    ).fetchone()
    if not invoice:
        abort(404)
    items = db.execute(
        "SELECT * FROM invoice_items WHERE invoice_id = ? AND company_id = ? ORDER BY position, id",
        (invoice_id, cid),
    ).fetchall()
    payments = db.execute(
        "SELECT * FROM payments WHERE invoice_id = ? AND company_id = ? ORDER BY paid_at, id",
        (invoice_id, cid),
    ).fetchall()
    invoice, settings = snapshot.apply(invoice, get_settings(db))
    return render_template(
        "invoices/print.html",
        invoice=invoice,
        items=items,
        payments=payments,
        settings=settings,
        amount_words=amount_to_words_currency(invoice["total"], invoice["currency_code"]),
        remaining=max(0, invoice["total"] - invoice["amount_paid"]),
    )


@bp.post("/<int:invoice_id>/paiements")
@payment_entry_required
def add_payment(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND company_id = ?", (invoice_id, cid)
    ).fetchone()
    if not invoice:
        abort(404)
    idempotency_key = clean_line(request.form.get("idempotency_key"), 128)
    if _IDEMPOTENCY_KEY_RE.fullmatch(idempotency_key):
        existing = db.execute(
            "SELECT invoice_id FROM payments WHERE company_id = ? AND idempotency_key = ?",
            (cid, idempotency_key),
        ).fetchone()
        if existing:
            if existing["invoice_id"] == invoice_id:
                flash("Ce paiement a déjà été enregistré.", "info")
            else:
                flash("Jeton de paiement déjà utilisé : rechargez la page et réessayez.", "error")
            return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")

    if invoice["status"] not in ("sent", "partial"):
        flash("Les paiements ne sont acceptés que sur une facture envoyée ou partiellement payée.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    code = invoice["currency_code"] or active_currency_code()
    decimals = currency_decimals(code)
    credit_notes_total = valid_credit_notes_total(db, cid, invoice_id)
    remaining = net_remaining(invoice["total"], invoice["amount_paid"], credit_notes_total)
    amount_raw = request.form.get("amount", "")
    amount = parse_amount(amount_raw, decimals)
    method = clean_line(request.form.get("method"), 40)
    reference = clean_line(request.form.get("reference"), 80)
    paid_at = parse_date(request.form.get("paid_at")) or today_iso()

    if amount is None or amount < 1:
        flash("Montant de paiement invalide.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")
    if amount > remaining:
        flash(f"Le montant dépasse le reste à payer ({format_money(remaining, code)}).", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")
    if method not in PAYMENT_METHODS:
        flash("Mode de paiement invalide.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")
    if not _IDEMPOTENCY_KEY_RE.fullmatch(idempotency_key):
        flash("Formulaire de paiement invalide ou expiré : rechargez la page et réessayez.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")

    try:
        with db:
            # Mise à jour conditionnelle et atomique : un envoi concurrent ne peut pas dépasser
            # le total, avoirs valides déduits.
            notes_sql = valid_credit_notes_sql("invoices.id", "invoices.company_id")
            updated = db.execute(
                "UPDATE invoices SET amount_paid = amount_paid + ?, "
                f"status = CASE WHEN amount_paid + ? + {notes_sql} >= total THEN 'paid' ELSE 'partial' END, "
                "updated_at = datetime('now') "
                "WHERE id = ? AND company_id = ? AND status IN ('sent', 'partial') "
                f"AND amount_paid + ? + {notes_sql} <= total",
                (amount, amount, invoice_id, cid, amount),
            )
            if updated.rowcount != 1:
                flash("La facture a changé entre-temps : paiement non enregistré.", "error")
                return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")
            # Insertion idempotente : un double envoi (séquentiel ou concurrent) du même formulaire
            # ne peut pas créer un second paiement ; la levée d'exception annule la mise à jour.
            inserted = db.execute(
                "INSERT INTO payments (company_id, invoice_id, amount, currency_code, method, reference, "
                "paid_at, created_by, idempotency_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(company_id, idempotency_key) DO NOTHING",
                (cid, invoice_id, amount, code, method, reference, paid_at, g.user["id"], idempotency_key),
            )
            if inserted.rowcount != 1:
                raise _DuplicatePayment()
            new_status = db.execute(
                "SELECT status FROM invoices WHERE id = ? AND company_id = ?", (invoice_id, cid)
            ).fetchone()["status"]
            log_activity(
                db, "paiement", "facture", invoice_id,
                f"Paiement de {format_money(amount, code)} ({method}) sur {invoice['number']}",
            )
    except _DuplicatePayment:
        flash("Ce paiement a déjà été enregistré.", "info")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")
    flash("Paiement enregistré : facture " + ("payée." if new_status == "paid" else "partiellement payée."), "success")
    return redirect(url_for("invoices.detail", invoice_id=invoice_id) + "#paiements")


@payments_bp.post("/<int:payment_id>/supprimer")
@admin_required
def delete_payment(payment_id: int):
    db = get_db()
    cid = g.company["id"]
    payment = db.execute(
        "SELECT * FROM payments WHERE id = ? AND company_id = ?", (payment_id, cid)
    ).fetchone()
    if not payment:
        abort(404)
    invoice = db.execute(
        "SELECT * FROM invoices WHERE id = ? AND company_id = ?", (payment["invoice_id"], cid)
    ).fetchone()
    if not invoice:
        abort(404)
    receipt = db.execute(
        "SELECT id, number FROM payment_receipts WHERE company_id = ? AND payment_id = ?",
        (cid, payment_id),
    ).fetchone()
    if receipt:
        flash(
            f"Ce paiement possède un reçu émis ({receipt['number']}) : il ne peut pas être supprimé.",
            "error",
        )
        return redirect(url_for("invoices.detail", invoice_id=invoice["id"]) + "#paiements")
    if invoice["status"] == "cancelled":
        flash("Impossible de modifier un paiement sur une facture annulée.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice["id"]))

    with db:
        # Verrouille la facture avant de recalculer le solde.
        db.execute(
            "UPDATE invoices SET updated_at = datetime('now') WHERE id = ? AND company_id = ?",
            (invoice["id"], cid),
        )
        db.execute("DELETE FROM payments WHERE id = ? AND company_id = ?", (payment_id, cid))
        paid = db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM payments WHERE invoice_id = ? AND company_id = ?",
            (invoice["id"], cid),
        ).fetchone()[0]
        credit_notes_total = valid_credit_notes_total(db, cid, invoice["id"])
        new_status = status_for_net(invoice["total"], paid, credit_notes_total)
        db.execute(
            "UPDATE invoices SET amount_paid = ?, status = ?, updated_at = datetime('now') "
            "WHERE id = ? AND company_id = ?",
            (paid, new_status, invoice["id"], cid),
        )
        log_activity(db, "suppression_paiement", "facture", invoice["id"], f"Paiement #{payment_id} supprimé")
    flash("Paiement supprimé et facture recalculée.", "success")
    return redirect(url_for("invoices.detail", invoice_id=invoice["id"]) + "#paiements")


@payments_bp.get("")
@login_required
def payments_index():
    db = get_db()
    cid = g.company["id"]
    base = active_currency_code()
    q = clean_line(request.args.get("q"), 80)
    page = parse_int(request.args.get("page"), 1, 100000) or 1
    clauses = ["p.company_id = ?"]
    params: list = [cid]
    if q:
        like = f"%{q}%"
        clauses.append(
            "(i.number LIKE ? OR c.name LIKE ? OR c.company LIKE ? OR p.reference LIKE ? OR p.method LIKE ?)"
        )
        params.extend([like] * 5)
    where = "WHERE " + " AND ".join(clauses)
    total = db.execute(
        f"SELECT COUNT(*) FROM payments p "
        f"JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id "
        f"JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id {where}",
        params,
    ).fetchone()[0]
    pages = max(1, math.ceil(total / PAYMENTS_PER_PAGE))
    page = min(page, pages)
    payments = db.execute(
        f"""
        SELECT p.*, i.number AS invoice_number, i.status AS invoice_status, c.name AS client_name
        FROM payments p
        JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        {where}
        ORDER BY p.paid_at DESC, p.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, PAYMENTS_PER_PAGE, (page - 1) * PAYMENTS_PER_PAGE],
    ).fetchall()
    amount_expr = base_amount_sql("p.amount", "i.exchange_rate", "i.currency_code", base)
    total_amount = db.execute(
        f"SELECT COALESCE(SUM({amount_expr}), 0) FROM payments p "
        f"JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id "
        f"JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id " + where,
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


@payments_bp.post("/<int:payment_id>/recu")
@payment_entry_required
def issue_receipt(payment_id: int):
    db = get_db()
    cid = g.company["id"]
    payment = db.execute(
        "SELECT p.*, i.number AS invoice_number FROM payments p "
        "JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id "
        "WHERE p.id = ? AND p.company_id = ?",
        (payment_id, cid),
    ).fetchone()
    if not payment:
        abort(404)
    existing = db.execute(
        "SELECT id, number FROM payment_receipts WHERE company_id = ? AND payment_id = ?",
        (cid, payment_id),
    ).fetchone()
    if existing:
        flash(f"Un reçu a déjà été émis pour ce paiement ({existing['number']}).", "info")
        return redirect(url_for("receipts.print_view", receipt_id=existing["id"]))

    raw_note = request.form.get("note")
    note = clean_text(raw_note, RECEIPT_NOTE_MAX + 1) if raw_note else ""
    if len(note) > RECEIPT_NOTE_MAX:
        flash(
            f"La note du reçu ne doit pas dépasser {RECEIPT_NOTE_MAX} caractères.",
            "error",
        )
        return redirect(url_for("invoices.detail", invoice_id=payment["invoice_id"]) + "#paiements")

    year = today_iso()[:4]
    receipt_id = None
    receipt_number = None
    for _attempt in range(5):
        number = _next_receipt_number(db, cid, year)
        try:
            with db:
                cursor = db.execute(
                    "INSERT INTO payment_receipts (company_id, payment_id, number, issued_by, note) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (cid, payment_id, number, g.user["id"], note),
                )
                receipt_id = cursor.lastrowid
                log_activity(
                    db,
                    "emission_recu",
                    "paiement",
                    payment_id,
                    f"Reçu {number} émis pour la facture {payment['invoice_number']}",
                )
            receipt_number = number
            break
        except Exception as exc:
            if not _is_unique_violation(exc):
                raise
            existing = db.execute(
                "SELECT id, number FROM payment_receipts WHERE company_id = ? AND payment_id = ?",
                (cid, payment_id),
            ).fetchone()
            if existing:
                flash(f"Un reçu a déjà été émis pour ce paiement ({existing['number']}).", "info")
                return redirect(url_for("receipts.print_view", receipt_id=existing["id"]))
            continue

    if receipt_id is None:
        flash("Impossible d'émettre le reçu pour le moment. Veuillez réessayer.", "error")
        return redirect(url_for("invoices.detail", invoice_id=payment["invoice_id"]) + "#paiements")
    flash(f"Reçu {receipt_number} émis.", "success")
    return redirect(url_for("receipts.print_view", receipt_id=receipt_id))


@receipts_bp.get("/<int:receipt_id>")
@login_required
def print_view(receipt_id: int):
    db = get_db()
    cid = g.company["id"]
    receipt = db.execute(
        """
        SELECT r.*, p.amount AS payment_amount, p.currency_code AS payment_currency,
               p.method AS payment_method, p.reference AS payment_reference,
               p.paid_at AS payment_paid_at, p.invoice_id AS invoice_id,
               u.name AS issued_by_name,
               i.number AS invoice_number, i.issue_date AS invoice_issue_date,
               i.due_date AS invoice_due_date, i.total AS invoice_total,
               i.amount_paid AS invoice_amount_paid, i.status AS invoice_status,
               i.currency_code AS invoice_currency,
               c.name AS client_name, c.company AS client_company,
               c.address AS client_address, c.city AS client_city,
               c.email AS client_email, c.phone AS client_phone,
               c.ninea AS client_ninea
        FROM payment_receipts r
        JOIN payments p ON p.id = r.payment_id AND p.company_id = r.company_id
        JOIN invoices i ON i.id = p.invoice_id AND i.company_id = r.company_id
        JOIN clients c ON c.id = i.client_id AND c.company_id = r.company_id
        LEFT JOIN users u ON u.id = r.issued_by
        WHERE r.id = ? AND r.company_id = ?
        """,
        (receipt_id, cid),
    ).fetchone()
    if not receipt:
        abort(404)
    settings = get_settings(db)
    remaining = max(
        0, int(receipt["invoice_total"] or 0) - int(receipt["invoice_amount_paid"] or 0)
    )
    currency = receipt["invoice_currency"] or receipt["payment_currency"] or active_currency_code()
    method_raw = receipt["payment_method"] or ""
    return render_template(
        "receipts/print.html",
        receipt=receipt,
        settings=settings,
        remaining=remaining,
        currency=currency,
        amount_words=amount_to_words_currency(int(receipt["payment_amount"]), currency),
        method_label=PAYMENT_METHOD_FR.get(method_raw, method_raw),
        today=today_iso(),
    )
