"""Rapports financiers en lecture seule : balance âgée clients et échéancier fournisseurs."""
from __future__ import annotations

from datetime import date, timedelta

from flask import Blueprint, g, render_template

from .currency import VALID_CREDIT_NOTES_SQL, base_amount_sql
from .db import get_db
from .decorators import admin_required, login_required
from .utils import active_currency_code, today_iso

bp = Blueprint("financial_reports", __name__, url_prefix="/rapports")

AGING_BUCKETS = (
    ("not_due", "Non échues / échéance aujourd'hui"),
    ("d1_30", "1 à 30 jours"),
    ("d31_60", "31 à 60 jours"),
    ("d61_90", "61 à 90 jours"),
    ("d90_plus", "Plus de 90 jours"),
)


def _days_overdue(due_date: str | None, today: date) -> int:
    try:
        parsed = date.fromisoformat(str(due_date or "")[:10])
    except ValueError:
        return 0
    return (today - parsed).days


def _bucket_key(days_overdue: int) -> str:
    if days_overdue <= 0:
        return "not_due"
    if days_overdue <= 30:
        return "d1_30"
    if days_overdue <= 60:
        return "d31_60"
    if days_overdue <= 90:
        return "d61_90"
    return "d90_plus"


@bp.get("/balance-agee")
@login_required
@admin_required
def aging_balance():
    db = get_db()
    cid = g.company["id"]
    base = active_currency_code()
    today = date.today()
    remaining_expr = base_amount_sql(
        f"i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL}",
        "i.exchange_rate",
        "i.currency_code",
        base,
    )
    rows = db.execute(
        f"""
        SELECT i.id, i.number, i.due_date, i.total, i.amount_paid,
               {remaining_expr} AS remaining_base,
               c.id AS client_id, c.name AS client_name, c.company AS client_company
        FROM invoices i
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        WHERE i.company_id = ? AND i.status IN ('sent', 'partial')
          AND i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL} > 0
        ORDER BY i.due_date ASC, i.id ASC
        """,
        (cid,),
    ).fetchall()

    bucket_totals = {key: 0 for key, _label in AGING_BUCKETS}
    clients: dict[int, dict] = {}
    total_general = 0
    for row in rows:
        amount = int(row["remaining_base"] or 0)
        key = _bucket_key(_days_overdue(row["due_date"], today))
        bucket_totals[key] += amount
        total_general += amount
        client = clients.get(row["client_id"])
        if client is None:
            client = {
                "id": row["client_id"],
                "name": row["client_name"],
                "company": row["client_company"] or "",
                "buckets": {bkey: 0 for bkey, _label in AGING_BUCKETS},
                "total": 0,
                "invoices": 0,
            }
            clients[row["client_id"]] = client
        client["buckets"][key] += amount
        client["total"] += amount
        client["invoices"] += 1

    client_rows = sorted(
        clients.values(),
        key=lambda item: (-item["total"], (item["name"] or "").lower(), item["id"]),
    )
    return render_template(
        "financial_reports/aging.html",
        buckets=AGING_BUCKETS,
        bucket_totals=bucket_totals,
        total_general=total_general,
        clients=client_rows,
        currency_code=base,
        today=today_iso(),
    )


@bp.get("/echeancier-fournisseurs")
@login_required
@admin_required
def supplier_schedule():
    db = get_db()
    cid = g.company["id"]
    base = active_currency_code()
    today = date.today()
    today_value = today_iso()
    horizon = (today + timedelta(days=30)).isoformat()
    rows = db.execute(
        """
        SELECT si.id, si.supplier_invoice_number, si.issue_date, si.due_date,
               si.amount, si.amount_paid, si.status,
               s.id AS supplier_id, s.name AS supplier_name
        FROM supplier_invoices si
        JOIN suppliers s ON s.id = si.supplier_id AND s.company_id = si.company_id
        WHERE si.company_id = ? AND si.status IN ('open', 'partial')
          AND si.amount > si.amount_paid
        ORDER BY si.due_date ASC, si.id ASC
        """,
        (cid,),
    ).fetchall()

    bucket_totals = {key: 0 for key, _label in AGING_BUCKETS}
    suppliers: dict[int, dict] = {}
    total_general = 0
    upcoming = []
    for row in rows:
        remaining = int(row["amount"] or 0) - int(row["amount_paid"] or 0)
        if remaining <= 0:
            continue
        due = str(row["due_date"] or "")[:10]
        key = _bucket_key(_days_overdue(due, today))
        bucket_totals[key] += remaining
        total_general += remaining
        supplier = suppliers.get(row["supplier_id"])
        if supplier is None:
            supplier = {
                "id": row["supplier_id"],
                "name": row["supplier_name"],
                "buckets": {bkey: 0 for bkey, _label in AGING_BUCKETS},
                "total": 0,
                "invoices": 0,
            }
            suppliers[row["supplier_id"]] = supplier
        supplier["buckets"][key] += remaining
        supplier["total"] += remaining
        supplier["invoices"] += 1
        if today_value <= due <= horizon:
            upcoming.append(
                {
                    "id": row["id"],
                    "number": row["supplier_invoice_number"],
                    "due_date": due,
                    "remaining": remaining,
                    "supplier_id": row["supplier_id"],
                    "supplier_name": row["supplier_name"],
                }
            )

    supplier_rows = sorted(
        suppliers.values(),
        key=lambda item: (-item["total"], (item["name"] or "").lower(), item["id"]),
    )
    upcoming.sort(key=lambda item: (item["due_date"], item["id"]))
    return render_template(
        "financial_reports/supplier_schedule.html",
        buckets=AGING_BUCKETS,
        bucket_totals=bucket_totals,
        total_general=total_general,
        suppliers=supplier_rows,
        upcoming=upcoming,
        currency_code=base,
        today=today_value,
        horizon=horizon,
    )
