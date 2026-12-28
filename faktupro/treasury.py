"""Trésorerie enregistrée et prévision des règlements (admin, lecture seule)."""
from __future__ import annotations

import csv
import io
from datetime import date, timedelta

from flask import Blueprint, Response, g, render_template, request

from .currency import VALID_CREDIT_NOTES_SQL, base_amount_sql
from .db import get_db
from .decorators import admin_required, login_required
from .expenses import EXPENSE_CATEGORIES
from .utils import PAYMENT_METHODS, active_currency_code

bp = Blueprint("treasury", __name__, url_prefix="/tresorerie")

BUCKETS = (
    ("overdue", "En retard"),
    ("next_7", "Sous 7 jours"),
    ("next_8_30", "De 8 à 30 jours"),
    ("beyond_30", "Au-delà de 30 jours"),
)
MAX_RANGE_DAYS = 365  # 366 jours inclus
UPCOMING_LIMIT = 10


def _csv_safe(value) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _parse_iso_date(value) -> date | None:
    text = str(value or "").strip()
    if len(text) != 10:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _month_range(today: date) -> tuple[date, date]:
    return today.replace(day=1), today


def _previous_month_range(today: date) -> tuple[date, date]:
    first_this_month = today.replace(day=1)
    last_previous = first_this_month - timedelta(days=1)
    return last_previous.replace(day=1), last_previous


def _last_30_days_range(today: date) -> tuple[date, date]:
    return today - timedelta(days=29), today


def _resolve_period(args, today: date) -> tuple[date, date, bool]:
    default_start, default_end = _month_range(today)
    raw_start = args.get("start_date")
    raw_end = args.get("end_date")
    if raw_start is None and raw_end is None:
        return default_start, default_end, False

    start = _parse_iso_date(raw_start)
    end = _parse_iso_date(raw_end)
    if start is None:
        start = default_start
    if end is None:
        end = default_end
    if start > end:
        start, end = end, start
    clamped = False
    if (end - start).days > MAX_RANGE_DAYS:
        start = end - timedelta(days=MAX_RANGE_DAYS)
        clamped = True
    return start, end, clamped


def _method_sort_key(method: str):
    try:
        position = PAYMENT_METHODS.index(method)
    except ValueError:
        position = len(PAYMENT_METHODS)
    return position, (method or "").lower()


def _recorded_movements(
    db, company_id: int, base: str, start_iso: str, end_iso: str
) -> dict:
    pay_expr = base_amount_sql("p.amount", "i.exchange_rate", "i.currency_code", base)
    receipt_rows = db.execute(
        f"""
        SELECT p.method AS method, COUNT(*) AS nb,
               COALESCE(SUM({pay_expr}), 0) AS total
        FROM payments p
        JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id
        WHERE p.company_id = ? AND i.status != 'cancelled'
          AND p.paid_at >= ? AND p.paid_at <= ?
        GROUP BY p.method
        """,
        (company_id, start_iso, end_iso),
    ).fetchall()
    expense_rows = db.execute(
        """
        SELECT category, payment_method, COUNT(*) AS nb,
               COALESCE(SUM(amount), 0) AS total
        FROM expenses
        WHERE company_id = ? AND expense_date >= ? AND expense_date <= ?
        GROUP BY category, payment_method
        """,
        (company_id, start_iso, end_iso),
    ).fetchall()
    supplier_rows = db.execute(
        """
        SELECT sp.payment_method AS method, COUNT(sp.id) AS nb,
               COALESCE(SUM(sp.amount), 0) AS total
        FROM supplier_payments sp
        JOIN supplier_invoices si
          ON si.id = sp.supplier_invoice_id AND si.company_id = sp.company_id
        WHERE sp.company_id = ? AND si.status != 'cancelled'
          AND sp.payment_date >= ? AND sp.payment_date <= ?
        GROUP BY sp.payment_method
        """,
        (company_id, start_iso, end_iso),
    ).fetchall()

    methods: dict[str, dict] = {}

    def method_entry(name) -> dict:
        key = str(name or "")
        entry = methods.get(key)
        if entry is None:
            entry = {
                "method": key,
                "label": key or "Non précisé",
                "receipts": 0,
                "expenses": 0,
                "supplier_payments": 0,
                "receipts_nb": 0,
                "expenses_nb": 0,
                "supplier_nb": 0,
            }
            methods[key] = entry
        return entry

    total_receipts = 0
    for row in receipt_rows:
        amount = int(row["total"] or 0)
        if amount <= 0:
            continue
        entry = method_entry(row["method"])
        entry["receipts"] += amount
        entry["receipts_nb"] += int(row["nb"] or 0)
        total_receipts += amount

    categories: dict[str, dict] = {}
    total_expenses = 0
    for row in expense_rows:
        amount = int(row["total"] or 0)
        if amount <= 0:
            continue
        entry = method_entry(row["payment_method"])
        entry["expenses"] += amount
        entry["expenses_nb"] += int(row["nb"] or 0)
        category_key = str(row["category"] or "")
        category = categories.get(category_key)
        if category is None:
            category = {
                "key": category_key,
                "label": EXPENSE_CATEGORIES.get(category_key, category_key or "Autre"),
                "amount": 0,
                "count": 0,
            }
            categories[category_key] = category
        category["amount"] += amount
        category["count"] += int(row["nb"] or 0)
        total_expenses += amount

    total_supplier_payments = 0
    for row in supplier_rows:
        amount = int(row["total"] or 0)
        if amount <= 0:
            continue
        entry = method_entry(row["method"])
        entry["supplier_payments"] += amount
        entry["supplier_nb"] += int(row["nb"] or 0)
        total_supplier_payments += amount

    method_rows = []
    for entry in sorted(methods.values(), key=lambda item: _method_sort_key(item["method"])):
        outflows = entry["expenses"] + entry["supplier_payments"]
        if entry["receipts"] <= 0 and outflows <= 0:
            continue
        entry["outflows"] = outflows
        entry["net"] = entry["receipts"] - outflows
        method_rows.append(entry)

    category_order = {key: index for index, key in enumerate(EXPENSE_CATEGORIES)}
    category_rows = sorted(
        (category for category in categories.values() if category["amount"] > 0),
        key=lambda item: (
            category_order.get(item["key"], len(category_order)),
            (item["label"] or "").lower(),
        ),
    )

    total_outflows = total_expenses + total_supplier_payments
    return {
        "receipts": total_receipts,
        "expenses": total_expenses,
        "supplier_payments": total_supplier_payments,
        "outflows": total_outflows,
        "net": total_receipts - total_outflows,
        "methods": method_rows,
        "categories": category_rows,
        "categories_count": sum(item["count"] for item in category_rows),
    }


def _bucket_key(due_date: date, today: date) -> str:
    days = (due_date - today).days
    if days < 0:
        return "overdue"
    if days <= 7:
        return "next_7"
    if days <= 30:
        return "next_8_30"
    return "beyond_30"


def _forecast(db, company_id: int, base: str, today: date) -> dict:
    horizon = today + timedelta(days=30)
    remaining_expr = base_amount_sql(
        f"i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL}",
        "i.exchange_rate",
        "i.currency_code",
        base,
    )
    client_rows = db.execute(
        f"""
        SELECT i.id, i.number, i.due_date, {remaining_expr} AS remaining_base,
               c.id AS party_id, c.name AS party_name
        FROM invoices i
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        WHERE i.company_id = ? AND i.status IN ('sent', 'partial')
          AND i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL} > 0
        ORDER BY i.due_date ASC, i.id ASC
        """,
        (company_id,),
    ).fetchall()
    supplier_rows = db.execute(
        """
        SELECT si.id, si.supplier_invoice_number, si.due_date,
               si.amount - si.amount_paid AS remaining_base,
               s.id AS party_id, s.name AS party_name
        FROM supplier_invoices si
        JOIN suppliers s ON s.id = si.supplier_id AND s.company_id = si.company_id
        WHERE si.company_id = ? AND si.status IN ('open', 'partial')
          AND si.amount > si.amount_paid
        ORDER BY si.due_date ASC, si.id ASC
        """,
        (company_id,),
    ).fetchall()

    receivable = {key: 0 for key, _label in BUCKETS}
    payable = {key: 0 for key, _label in BUCKETS}
    upcoming = []

    for row in client_rows:
        amount = int(row["remaining_base"] or 0)
        if amount <= 0:
            continue
        due_date = _parse_iso_date(str(row["due_date"] or "")[:10])
        if due_date is None:
            continue
        key = _bucket_key(due_date, today)
        receivable[key] += amount
        if today <= due_date <= horizon:
            upcoming.append(
                {
                    "kind": "client",
                    "type_label": "Client",
                    "direction_label": "À recevoir",
                    "id": int(row["id"]),
                    "number": row["number"],
                    "party_id": int(row["party_id"]),
                    "name": row["party_name"],
                    "due_date": due_date.isoformat(),
                    "amount": amount,
                }
            )

    for row in supplier_rows:
        amount = int(row["remaining_base"] or 0)
        if amount <= 0:
            continue
        due_date = _parse_iso_date(str(row["due_date"] or "")[:10])
        if due_date is None:
            continue
        key = _bucket_key(due_date, today)
        payable[key] += amount
        if today <= due_date <= horizon:
            upcoming.append(
                {
                    "kind": "supplier",
                    "type_label": "Fournisseur",
                    "direction_label": "À payer",
                    "id": int(row["id"]),
                    "number": row["supplier_invoice_number"],
                    "party_id": int(row["party_id"]),
                    "name": row["party_name"],
                    "due_date": due_date.isoformat(),
                    "amount": amount,
                }
            )

    upcoming.sort(
        key=lambda item: (
            item["due_date"],
            0 if item["kind"] == "client" else 1,
            item["id"],
        )
    )

    net = {key: receivable[key] - payable[key] for key, _label in BUCKETS}
    return {
        "receivable": receivable,
        "payable": payable,
        "net": net,
        "total_receivable": sum(receivable.values()),
        "total_payable": sum(payable.values()),
        "total_net": sum(net.values()),
        "upcoming": upcoming[:UPCOMING_LIMIT],
        "horizon": horizon.isoformat(),
    }


@bp.get("")
@login_required
@admin_required
def index():
    db = get_db()
    company_id = g.company["id"]
    base = active_currency_code()
    today = date.today()

    period_start, period_end, range_clamped = _resolve_period(request.args, today)
    start_iso = period_start.isoformat()
    end_iso = period_end.isoformat()
    movements = _recorded_movements(db, company_id, base, start_iso, end_iso)
    forecast = _forecast(db, company_id, base, today)

    month_start, _month_end = _month_range(today)
    previous_start, previous_end = _previous_month_range(today)
    last30_start, last30_end = _last_30_days_range(today)

    return render_template(
        "treasury/index.html",
        currency_code=base,
        today=today.isoformat(),
        start_date=start_iso,
        end_date=end_iso,
        range_clamped=range_clamped,
        buckets=BUCKETS,
        movements=movements,
        forecast=forecast,
        upcoming=forecast["upcoming"],
        horizon=forecast["horizon"],
        shortcuts={
            "this_month_start": month_start.isoformat(),
            "today": today.isoformat(),
            "previous_month_start": previous_start.isoformat(),
            "previous_month_end": previous_end.isoformat(),
            "last30_start": last30_start.isoformat(),
            "last30_end": last30_end.isoformat(),
        },
    )


@bp.get("/export.csv")
@login_required
@admin_required
def export_csv():
    db = get_db()
    company_id = g.company["id"]
    base = active_currency_code()
    today = date.today()
    forecast = _forecast(db, company_id, base, today)

    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Type", "Tranche", "Montant", "Devise"])
    groups = (
        ("Prévision — à recevoir clients", forecast["receivable"], forecast["total_receivable"]),
        ("Prévision — à payer fournisseurs", forecast["payable"], forecast["total_payable"]),
        ("Solde net attendu", forecast["net"], forecast["total_net"]),
    )
    for type_label, values, total in groups:
        for key, label in BUCKETS:
            writer.writerow(
                [
                    _csv_safe(type_label),
                    _csv_safe(label),
                    int(values[key]),
                    _csv_safe(base),
                ]
            )
        writer.writerow([_csv_safe(type_label), "Total", int(total), _csv_safe(base)])

    filename = f"faktupro_tresorerie_{today.isoformat()}.csv"
    return Response(
        buffer.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
