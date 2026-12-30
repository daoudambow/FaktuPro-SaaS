"""Tableau de bord, page d'accueil publique et logo d'entreprise."""
from __future__ import annotations

from datetime import date

from flask import Blueprint, Response, abort, g, redirect, render_template, url_for

from .billing import list_plans
from .currency import VALID_CREDIT_NOTES_SQL, base_amount_sql
from .db import get_db
from .decorators import admin_required, login_required
from .emails import OFFICIAL_MAIL_FROM, app_base_url
from .utils import active_currency_code, branding_dir, get_settings, today_iso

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


def dashboard_financial_stats(db, cid: int, base: str, today: str) -> dict:
    """Indicateurs financiers partagés par le tableau de bord et l'assistant."""
    total_expr = base_amount_sql("i.total", "i.exchange_rate", "i.currency_code", base)
    net_expr = base_amount_sql(
        f"i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL}",
        "i.exchange_rate",
        "i.currency_code",
        base,
    )
    pay_expr = base_amount_sql("p.amount", "i.exchange_rate", "i.currency_code", base)

    ca_invoiced = int(db.execute(
        f"SELECT COALESCE(SUM({total_expr}), 0) FROM invoices i "
        "WHERE i.company_id = ? AND i.status IN ('sent', 'partial', 'paid')",
        (cid,),
    ).fetchone()[0] or 0)
    collected = int(db.execute(
        f"SELECT COALESCE(SUM({pay_expr}), 0) FROM payments p "
        "JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id "
        "WHERE p.company_id = ? AND i.status != 'cancelled'",
        (cid,),
    ).fetchone()[0] or 0)
    outstanding = int(db.execute(
        f"SELECT COALESCE(SUM({net_expr}), 0) FROM invoices i "
        "WHERE i.company_id = ? AND i.status IN ('sent', 'partial')",
        (cid,),
    ).fetchone()[0] or 0)
    overdue = db.execute(
        f"SELECT COUNT(*) AS nb, COALESCE(SUM({net_expr}), 0) AS amount FROM invoices i "
        "WHERE i.company_id = ? AND i.status IN ('sent', 'partial') AND i.due_date < ? "
        f"AND i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL} > 0",
        (cid, today),
    ).fetchone()
    drafts = db.execute("SELECT COUNT(*) FROM invoices WHERE company_id = ? AND status = 'draft'", (cid,)).fetchone()[0]
    clients_count = db.execute("SELECT COUNT(*) FROM clients WHERE company_id = ?", (cid,)).fetchone()[0]
    active_products = db.execute(
        "SELECT COUNT(*) FROM products WHERE company_id = ? AND is_active = 1", (cid,)
    ).fetchone()[0]
    collection_rate = int(round(collected * 100 / ca_invoiced)) if ca_invoiced else 0
    return {
        "ca_invoiced": ca_invoiced,
        "collected": collected,
        "outstanding": outstanding,
        "overdue_nb": overdue["nb"],
        "overdue_amount": int(overdue["amount"] or 0),
        "drafts": drafts,
        "clients_count": clients_count,
        "active_products": active_products,
        "collection_rate": min(collection_rate, 100) if ca_invoiced else 0,
    }


def dashboard_monthly_sales(db, cid: int, base: str, months: list[tuple[int, int]]) -> list[dict]:
    """Chiffre d'affaires facturé mensuel (même requête que le tableau de bord)."""
    total_expr = base_amount_sql("i.total", "i.exchange_rate", "i.currency_code", base)
    start_iso = f"{months[0][0]:04d}-{months[0][1]:02d}-01"
    rows = db.execute(
        f"SELECT substr(i.issue_date, 1, 7) AS ym, COALESCE(SUM({total_expr}), 0) AS total FROM invoices i "
        "WHERE i.company_id = ? AND i.status IN ('sent', 'partial', 'paid') AND i.issue_date >= ? GROUP BY ym",
        (cid, start_iso),
    ).fetchall()
    totals_by_month = {row["ym"]: int(row["total"] or 0) for row in rows}
    monthly = []
    for year, month in months:
        key = f"{year:04d}-{month:02d}"
        monthly.append({"label": _MONTHS_FR[month - 1], "key": key, "total": totals_by_month.get(key, 0)})
    max_total = max((m["total"] for m in monthly), default=0)
    for item in monthly:
        item["pct"] = int(round(item["total"] * 100 / max_total)) if max_total else 0
    return monthly


def dashboard_low_stock(db, cid: int, limit: int | None = 5):
    """Produits actifs (hors services) au seuil d'alerte, comme sur le tableau de bord."""
    sql = (
        "SELECT id, sku, name, stock, stock_alert, unit FROM products "
        "WHERE company_id = ? AND is_service = 0 AND is_active = 1 AND stock <= stock_alert "
        "ORDER BY stock ASC, name COLLATE NOCASE"
    )
    params: list = [cid]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return db.execute(sql, params).fetchall()


def dashboard_month_expenses(db, cid: int, today: str | None = None) -> int:
    today = today or today_iso()
    month_start = date.today().replace(day=1).isoformat()
    return int(db.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM expenses "
        "WHERE company_id = ? AND expense_date >= ? AND expense_date <= ?",
        (cid, month_start, today),
    ).fetchone()[0] or 0)


@bp.get("/")
def index():
    if g.get("user"):
        if g.get("company"):
            return redirect(url_for("main.dashboard"))
        if g.user.get("is_superadmin"):
            return redirect(url_for("platform.index"))
        return redirect(url_for("companies.onboarding"))
    db = get_db()
    try:
        plans = list_plans(db)
    except Exception:
        plans = []
    return render_template("public/landing.html", plans=plans)


@bp.get("/conditions-utilisation")
def legal_cgu():
    return render_template("legal/cgu.html")


@bp.get("/confidentialite")
def legal_privacy():
    return render_template("legal/confidentialite.html")


@bp.get("/dpa")
def legal_dpa():
    return render_template("legal/dpa.html")


@bp.get("/robots.txt")
def robots_txt():
    body = render_template(
        "robots.txt", base_url=app_base_url(), contact_email=OFFICIAL_MAIL_FROM
    )
    return Response(body, content_type="text/plain; charset=utf-8")


@bp.get("/sitemap.xml")
def sitemap_xml():
    db = get_db()
    try:
        rows = db.execute(
            "SELECT pp.slug FROM public_profiles pp "
            "JOIN companies c ON c.id = pp.company_id "
            "WHERE pp.is_published = 1 AND c.is_active = 1 "
            "ORDER BY pp.slug COLLATE NOCASE"
        ).fetchall()
        slugs = [row["slug"] for row in rows if row["slug"]]
    except Exception:
        slugs = []
    body = render_template(
        "sitemap.xml",
        base_url=app_base_url(),
        slugs=slugs,
        contact_email=OFFICIAL_MAIL_FROM,
    )
    return Response(body, content_type="application/xml; charset=utf-8")


@bp.get("/securite-entreprise")
@login_required
@admin_required
def securite_entreprise():
    """Journal simplifié des tentatives de connexion des membres actifs de l'entreprise."""
    db = get_db()
    cid = g.company["id"]
    attempts = db.execute(
        """
        SELECT la.id, la.attempted_at, u.email AS email
        FROM login_attempts la
        JOIN users u
          ON LOWER(la.scope_key) = 'login-mail:' || LOWER(u.email)
        JOIN memberships m
          ON m.user_id = u.id
         AND m.company_id = ?
         AND m.is_active = 1
        WHERE u.is_active = 1
        ORDER BY la.attempted_at DESC, la.id DESC
        LIMIT 50
        """,
        (cid,),
    ).fetchall()
    return render_template("admin/security.html", attempts=attempts)


@bp.get("/branding/logo")
@login_required
def branding_logo():
    settings = get_settings(get_db())
    filename = settings.get("company_logo", "")
    if not filename or not g.get("company"):
        abort(404)
    from .storage import read_logo

    result = read_logo(g.company["id"], filename)
    if not result:
        abort(404)
    data, content_type = result
    response = Response(data, mimetype=content_type)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Disposition"] = "inline"
    return response


@bp.get("/dashboard")
@login_required
def dashboard():
    db = get_db()
    cid = g.company["id"]
    base = active_currency_code()
    today = today_iso()

    stats = dashboard_financial_stats(db, cid, base, today)
    low_stock = dashboard_low_stock(db, cid, 5)

    recent_invoices = db.execute(
        "SELECT i.id, i.number, i.status, i.issue_date, i.due_date, i.total, i.amount_paid, "
        "i.currency_code, i.exchange_rate, c.name AS client_name "
        "FROM invoices i JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id "
        "WHERE i.company_id = ? ORDER BY i.id DESC LIMIT 6",
        (cid,),
    ).fetchall()

    recent_logs_query = (
        "SELECT user_name, action, entity, entity_id, details, created_at FROM activity_log "
        "WHERE company_id = ?"
    )
    recent_logs_params: list = [cid]
    if g.user.get("role") != "admin":
        # Les dépenses, fournisseurs et factures fournisseurs sont réservés aux admins.
        recent_logs_query += (
            " AND entity NOT IN ('depense', 'fournisseur', 'facture_fournisseur')"
        )
    recent_logs_query += " ORDER BY id DESC LIMIT 6"
    recent_logs = db.execute(recent_logs_query, recent_logs_params).fetchall()

    monthly = dashboard_monthly_sales(db, cid, base, _last_six_months())

    expenses_month = 0
    supplier_due = 0
    if g.user.get("role") == "admin":
        expenses_month = dashboard_month_expenses(db, cid, today)
        supplier_due = int(db.execute(
            "SELECT COALESCE(SUM(amount - amount_paid), 0) FROM supplier_invoices "
            "WHERE company_id = ? AND status IN ('open', 'partial')",
            (cid,),
        ).fetchone()[0] or 0)

    return render_template(
        "dashboard.html",
        stats=stats,
        low_stock=low_stock,
        recent_invoices=recent_invoices,
        recent_logs=recent_logs,
        monthly=monthly,
        expenses_month=expenses_month,
        supplier_due=supplier_due,
    )
