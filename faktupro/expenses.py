"""Dépenses payées enregistrées manuellement (accès admin d'entreprise)."""
from __future__ import annotations

import math
from datetime import date, timedelta

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .currency import amount_input_value, currency_info
from .db import get_db
from .decorators import admin_required, login_required
from .utils import (
    PAYMENT_METHODS,
    active_currency_code,
    active_currency_decimals,
    clean_line,
    format_money,
    get_settings,
    log_activity,
    parse_amount,
    parse_date,
    parse_int,
    today_iso,
)

bp = Blueprint("expenses", __name__, url_prefix="/depenses")

EXPENSE_CATEGORIES = {
    "loyer": "Loyer et local",
    "telecom_internet": "Télécom et internet",
    "energie": "Électricité et eau",
    "transport": "Transport et déplacements",
    "fournitures": "Fournitures et consommables",
    "salaires_charges": "Salaires et charges du personnel",
    "services_externes": "Services externes et prestataires",
    "autre": "Autres dépenses",
}

PER_PAGE = 20

FORM_HINT = (
    "Sortie d'argent déjà payée, enregistrée en devise de base. "
    "Cette saisie ne déclenche aucun paiement et ne modifie pas vos factures clients."
)


def _month_range() -> tuple[str, str]:
    today = date.today()
    first = today.replace(day=1)
    next_month = (first + timedelta(days=32)).replace(day=1)
    last = next_month - timedelta(days=1)
    return first.isoformat(), last.isoformat()


def _expense_form_data(form, decimals: int) -> tuple[dict, dict]:
    label = clean_line(form.get("label"), 201)
    category = clean_line(form.get("category"), 40)
    expense_date = clean_line(form.get("expense_date"), 20)
    amount_text = clean_line(form.get("amount"), 30)
    payment_method = clean_line(form.get("payment_method"), 40)
    reference = clean_line(form.get("reference"), 101)

    parsed_date = parse_date(expense_date)
    amount = parse_amount(amount_text, decimals)

    data = {
        "label": label,
        "category": category,
        "expense_date": expense_date,
        "amount": amount_text,
        "payment_method": payment_method,
        "reference": reference,
    }
    errors: dict[str, str] = {}

    if not label:
        errors["label"] = "Le libellé de la dépense est obligatoire."
    elif len(label) > 200:
        errors["label"] = "Le libellé ne doit pas dépasser 200 caractères."

    if category not in EXPENSE_CATEGORIES:
        errors["category"] = "Choisissez une catégorie valide."

    if not parsed_date:
        errors["expense_date"] = "Date de dépense invalide (format AAAA-MM-JJ)."

    if amount is None or amount <= 0:
        errors["amount"] = "Montant invalide (montant strictement positif dans la devise de base)."

    if payment_method not in PAYMENT_METHODS:
        errors["payment_method"] = "Choisissez un moyen de paiement valide."

    if len(reference) > 100:
        errors["reference"] = "La référence ne doit pas dépasser 100 caractères."

    data["_expense_date"] = parsed_date
    data["_amount"] = amount if amount is not None and amount > 0 else None
    return data, errors


@bp.get("")
@login_required
@admin_required
def index():
    db = get_db()
    cid = g.company["id"]
    currency_code = active_currency_code()

    q = clean_line(request.args.get("q"), 80)
    category = clean_line(request.args.get("category"), 40)
    if category not in EXPENSE_CATEGORIES:
        category = ""

    explicit_all = request.args.get("all") == "1"
    has_date_params = "start_date" in request.args or "end_date" in request.args
    if explicit_all:
        start_date = ""
        end_date = ""
    elif has_date_params:
        start_date = parse_date(request.args.get("start_date")) or ""
        end_date = parse_date(request.args.get("end_date")) or ""
    else:
        start_date, end_date = _month_range()

    all_mode = explicit_all or not (start_date or end_date)

    page = parse_int(request.args.get("page"), 1, 100000) or 1

    clauses = ["company_id = ?"]
    params: list = [cid]
    if q:
        clauses.append("(label LIKE ? OR reference LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like])
    if category:
        clauses.append("category = ?")
        params.append(category)
    if start_date:
        clauses.append("expense_date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("expense_date <= ?")
        params.append(end_date)
    where = "WHERE " + " AND ".join(clauses)

    summary = db.execute(
        f"SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total FROM expenses {where}",
        params,
    ).fetchone()
    total = int(summary["n"] or 0)
    total_amount = int(summary["total"] or 0)

    pages = max(1, math.ceil(total / PER_PAGE))
    page = min(page, pages)
    expenses = db.execute(
        f"SELECT * FROM expenses {where} ORDER BY expense_date DESC, id DESC LIMIT ? OFFSET ?",
        [*params, PER_PAGE, (page - 1) * PER_PAGE],
    ).fetchall()

    filter_args: dict[str, str] = {}
    if q:
        filter_args["q"] = q
    if category:
        filter_args["category"] = category
    if all_mode:
        filter_args["all"] = "1"
    else:
        if start_date:
            filter_args["start_date"] = start_date
        if end_date:
            filter_args["end_date"] = end_date
    prev_url = (
        url_for("expenses.index", page=page - 1, **filter_args) if page > 1 else ""
    )
    next_url = (
        url_for("expenses.index", page=page + 1, **filter_args) if page < pages else ""
    )

    return render_template(
        "expenses/index.html",
        expenses=expenses,
        categories=EXPENSE_CATEGORIES,
        q=q,
        category=category,
        start_date=start_date,
        end_date=end_date,
        all_mode=all_mode,
        page=page,
        pages=pages,
        total=total,
        total_amount=total_amount,
        currency_code=currency_code,
        prev_url=prev_url,
        next_url=next_url,
    )


@bp.route("/nouvelle", methods=["GET", "POST"])
@login_required
@admin_required
def create():
    db = get_db()
    cid = g.company["id"]
    currency_code = active_currency_code()
    decimals = active_currency_decimals()
    settings = get_settings(db)
    default_method = settings.get("default_payment_method") or ""
    if default_method not in PAYMENT_METHODS:
        default_method = PAYMENT_METHODS[0]

    data = {
        "label": "",
        "category": "",
        "expense_date": today_iso(),
        "amount": "",
        "payment_method": default_method,
        "reference": "",
    }
    errors: dict[str, str] = {}

    if request.method == "POST":
        data, errors = _expense_form_data(request.form, decimals)
        if not errors:
            cursor = db.execute(
                """
                INSERT INTO expenses (company_id, expense_date, category, label, amount,
                                      payment_method, reference, created_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    data["_expense_date"],
                    data["category"],
                    data["label"],
                    data["_amount"],
                    data["payment_method"],
                    data["reference"],
                    g.user["id"],
                ),
            )
            expense_id = cursor.lastrowid
            log_activity(
                db,
                "creation",
                "depense",
                expense_id,
                f"Dépense « {data['label']} » — {format_money(data['_amount'], currency_code)}",
            )
            db.commit()
            flash(f"Dépense « {data['label']} » enregistrée.", "success")
            return redirect(url_for("expenses.index"))

    return render_template(
        "expenses/form.html",
        data=data,
        errors=errors,
        expense=None,
        categories=EXPENSE_CATEGORIES,
        payment_methods=PAYMENT_METHODS,
        currency_code=currency_code,
        currency=currency_info(currency_code),
        form_hint=FORM_HINT,
    )


@bp.route("/<int:expense_id>/modifier", methods=["GET", "POST"])
@login_required
@admin_required
def edit(expense_id: int):
    db = get_db()
    cid = g.company["id"]
    currency_code = active_currency_code()
    decimals = active_currency_decimals()

    expense = db.execute(
        "SELECT * FROM expenses WHERE id = ? AND company_id = ?", (expense_id, cid)
    ).fetchone()
    if not expense:
        abort(404)

    data = {
        "label": expense["label"],
        "category": expense["category"],
        "expense_date": expense["expense_date"],
        "amount": amount_input_value(expense["amount"], currency_code),
        "payment_method": expense["payment_method"],
        "reference": expense["reference"] or "",
    }
    errors: dict[str, str] = {}

    if request.method == "POST":
        data, errors = _expense_form_data(request.form, decimals)
        if not errors:
            db.execute(
                """
                UPDATE expenses
                SET expense_date = ?, category = ?, label = ?, amount = ?,
                    payment_method = ?, reference = ?, updated_at = datetime('now')
                WHERE id = ? AND company_id = ?
                """,
                (
                    data["_expense_date"],
                    data["category"],
                    data["label"],
                    data["_amount"],
                    data["payment_method"],
                    data["reference"],
                    expense_id,
                    cid,
                ),
            )
            log_activity(
                db,
                "modification",
                "depense",
                expense_id,
                f"Dépense « {data['label']} » modifiée — {format_money(data['_amount'], currency_code)}",
            )
            db.commit()
            flash("Dépense mise à jour.", "success")
            return redirect(url_for("expenses.index"))

    return render_template(
        "expenses/form.html",
        data=data,
        errors=errors,
        expense=expense,
        categories=EXPENSE_CATEGORIES,
        payment_methods=PAYMENT_METHODS,
        currency_code=currency_code,
        currency=currency_info(currency_code),
        form_hint=FORM_HINT,
    )


@bp.post("/<int:expense_id>/supprimer")
@login_required
@admin_required
def delete(expense_id: int):
    db = get_db()
    cid = g.company["id"]
    currency_code = active_currency_code()
    expense = db.execute(
        "SELECT id, label, amount FROM expenses WHERE id = ? AND company_id = ?",
        (expense_id, cid),
    ).fetchone()
    if not expense:
        abort(404)

    db.execute("DELETE FROM expenses WHERE id = ? AND company_id = ?", (expense_id, cid))
    log_activity(
        db,
        "suppression",
        "depense",
        expense_id,
        f"Dépense « {expense['label']} » supprimée — {format_money(expense['amount'], currency_code)}",
    )
    db.commit()
    flash(f"Dépense « {expense['label']} » supprimée.", "success")
    return redirect(url_for("expenses.index"))
