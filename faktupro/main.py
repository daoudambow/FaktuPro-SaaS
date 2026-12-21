"""Tableau de bord et page d'accueil."""
from __future__ import annotations

from datetime import date

from flask import Blueprint, abort, g, redirect, render_template, send_from_directory, url_for

from .db import get_db
from .decorators import login_required
from .utils import branding_dir, get_settings, today_iso

bp = Blueprint("main", __name__)

_MONTHS_FR = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]


def _last_six_months() -> list[tuple[int, int]]:
    today = date.today()
    months = []
    year, month = today.year, today.month
    for _ in range(6):
        months.append((year, month))
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    months.reverse()
    return months


@bp.get("/")
def index():
    if g.get("user"):
        return redirect(url_for("main.dashboard"))
    return redirect(url_for("auth.login"))


@bp.get("/branding/logo")
@login_required
def branding_logo():
    settings = get_settings(get_db())
    filename = settings.get("company_logo", "")
    if not filename:
        abort(404)
    return send_from_directory(branding_dir(), filename, max_age=0)


@bp.get("/dashboard")
@login_required
def dashboard():
    db = get_db()
    today = today_iso()

    ca_invoiced = db.execute(
        "SELECT COALESCE(SUM(total), 0) FROM invoices WHERE status IN ('sent', 'partial', 'paid')"
    ).fetchone()[0]
    collected = db.execute(
        "SELECT COALESCE(SUM(p.amount), 0) FROM payments p "
        "JOIN invoices i ON i.id = p.invoice_id WHERE i.status != 'cancelled'"
    ).fetchone()[0]
    outstanding = db.execute(
        "SELECT COALESCE(SUM(total - amount_paid), 0) FROM invoices WHERE status IN ('sent', 'partial')"
    ).fetchone()[0]
    overdue = db.execute(
        "SELECT COUNT(*) AS nb, COALESCE(SUM(total - amount_paid), 0) AS amount FROM invoices "
        "WHERE status IN ('sent', 'partial') AND due_date < ? AND total > amount_paid",
        (today,),
    ).fetchone()
    drafts = db.execute("SELECT COUNT(*) FROM invoices WHERE status = 'draft'").fetchone()[0]
    clients_count = db.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
    active_products = db.execute("SELECT COUNT(*) FROM products WHERE is_active = 1").fetchone()[0]
    collection_rate = int(round(collected * 100 / ca_invoiced)) if ca_invoiced else 0

    low_stock = db.execute(
        "SELECT id, sku, name, stock, stock_alert, unit FROM products "
        "WHERE is_service = 0 AND is_active = 1 AND stock <= stock_alert "
        "ORDER BY stock ASC, name COLLATE NOCASE LIMIT 5"
    ).fetchall()

    recent_invoices = db.execute(
        "SELECT i.id, i.number, i.status, i.issue_date, i.due_date, i.total, i.amount_paid, c.name AS client_name "
        "FROM invoices i JOIN clients c ON c.id = i.client_id ORDER BY i.id DESC LIMIT 6"
    ).fetchall()

    recent_logs = db.execute(
        "SELECT user_name, action, entity, entity_id, details, created_at FROM activity_log ORDER BY id DESC LIMIT 6"
    ).fetchall()

    months = _last_six_months()
    first_year, first_month = months[0]
    start_iso = f"{first_year:04d}-{first_month:02d}-01"
    rows = db.execute(
        "SELECT substr(issue_date, 1, 7) AS ym, COALESCE(SUM(total), 0) AS total FROM invoices "
        "WHERE status IN ('sent', 'partial', 'paid') AND issue_date >= ? GROUP BY ym",
        (start_iso,),
    ).fetchall()
    totals_by_month = {row["ym"]: row["total"] for row in rows}
    monthly = []
    for year, month in months:
        key = f"{year:04d}-{month:02d}"
        monthly.append({"label": _MONTHS_FR[month - 1], "key": key, "total": totals_by_month.get(key, 0)})
    max_total = max((m["total"] for m in monthly), default=0)
    for item in monthly:
        item["pct"] = int(round(item["total"] * 100 / max_total)) if max_total else 0

    stats = {
        "ca_invoiced": ca_invoiced,
        "collected": collected,
        "outstanding": outstanding,
        "overdue_nb": overdue["nb"],
        "overdue_amount": overdue["amount"],
        "drafts": drafts,
        "clients_count": clients_count,
        "active_products": active_products,
        "collection_rate": min(collection_rate, 100) if ca_invoiced else 0,
    }
    return render_template(
        "dashboard.html",
        stats=stats,
        low_stock=low_stock,
        recent_invoices=recent_invoices,
        recent_logs=recent_logs,
        monthly=monthly,
    )
