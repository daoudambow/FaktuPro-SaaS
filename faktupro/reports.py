"""Rapports, statistiques et exports CSV (isolés par entreprise, convertis en devise de base)."""
from __future__ import annotations

import csv
import io
from datetime import date

from flask import Blueprint, Response, abort, flash, g, redirect, render_template, url_for

from .billing import quota_problem
from .currency import VALID_CREDIT_NOTES_SQL, base_amount_sql
from .db import get_db
from .decorators import commercial_write_required
from .main import _MONTHS_FR, _last_six_months
from .utils import active_currency_code, log_activity

bp = Blueprint("reports", __name__, url_prefix="/rapports")

PAID_STATUSES = ("sent", "partial", "paid")


def _csv_safe(value) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


@bp.get("")
@commercial_write_required
def index():
    db = get_db()
    cid = g.company["id"]
    base = active_currency_code()
    total_expr = base_amount_sql("i.total", "i.exchange_rate", "i.currency_code", base)
    line_expr = base_amount_sql("ii.line_total", "i.exchange_rate", "i.currency_code", base)
    pay_expr = base_amount_sql("p.amount", "i.exchange_rate", "i.currency_code", base)
    due_expr = base_amount_sql(
        f"i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL}",
        "i.exchange_rate",
        "i.currency_code",
        base,
    )

    months = _last_six_months()
    start_iso = f"{months[0][0]:04d}-{months[0][1]:02d}-01"
    rows = db.execute(
        f"SELECT substr(i.issue_date, 1, 7) AS ym, COALESCE(SUM({total_expr}), 0) AS total FROM invoices i "
        "WHERE i.company_id = ? AND i.status IN ('sent', 'partial', 'paid') AND i.issue_date >= ? GROUP BY ym",
        (cid, start_iso),
    ).fetchall()
    totals_by_month = {row["ym"]: row["total"] for row in rows}
    monthly = []
    for year, month in months:
        key = f"{year:04d}-{month:02d}"
        monthly.append({"label": _MONTHS_FR[month - 1], "key": key, "total": totals_by_month.get(key, 0)})
    max_total = max((m["total"] for m in monthly), default=0)
    for item in monthly:
        item["pct"] = int(round(item["total"] * 100 / max_total)) if max_total else 0

    top_clients = db.execute(
        f"""
        SELECT c.id, c.name, c.company, COUNT(i.id) AS nb, COALESCE(SUM({total_expr}), 0) AS total
        FROM invoices i JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        WHERE i.company_id = ? AND i.status IN ('sent', 'partial', 'paid')
        GROUP BY c.id ORDER BY total DESC LIMIT 5
        """,
        (cid,),
    ).fetchall()

    top_products = db.execute(
        f"""
        SELECT COALESCE(p.name, ii.description) AS label,
               COALESCE(SUM(ii.quantity), 0) AS qty,
               COALESCE(SUM({line_expr}), 0) AS total
        FROM invoice_items ii
        JOIN invoices i ON i.id = ii.invoice_id AND i.company_id = ii.company_id
        LEFT JOIN products p ON p.id = ii.product_id AND p.company_id = ii.company_id
        WHERE ii.company_id = ? AND i.status IN ('sent', 'partial', 'paid')
        GROUP BY COALESCE(p.name, ii.description)
        ORDER BY total DESC LIMIT 5
        """,
        (cid,),
    ).fetchall()

    by_status_rows = db.execute(
        f"SELECT i.status, COUNT(*) AS nb, COALESCE(SUM({total_expr}), 0) AS total "
        "FROM invoices i WHERE i.company_id = ? GROUP BY i.status",
        (cid,),
    ).fetchall()
    by_status = {row["status"]: row for row in by_status_rows}

    payments_by_method = db.execute(
        f"""
        SELECT p.method, COUNT(p.id) AS nb, COALESCE(SUM({pay_expr}), 0) AS total
        FROM payments p JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id
        WHERE p.company_id = ? AND i.status != 'cancelled'
        GROUP BY p.method ORDER BY total DESC
        """,
        (cid,),
    ).fetchall()

    totals = db.execute(
        f"""
        SELECT
            (SELECT COUNT(*) FROM invoices WHERE company_id = ?) AS invoices_count,
            (SELECT COALESCE(SUM({total_expr}), 0) FROM invoices i
              WHERE i.company_id = ? AND i.status IN ('sent', 'partial', 'paid')) AS invoiced,
            (SELECT COALESCE(SUM({pay_expr}), 0) FROM payments p
              JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id
              WHERE p.company_id = ? AND i.status != 'cancelled') AS collected,
            (SELECT COALESCE(SUM({due_expr}), 0) FROM invoices i
              WHERE i.company_id = ? AND i.status IN ('sent', 'partial')) AS outstanding,
            (SELECT COUNT(*) FROM clients WHERE company_id = ?) AS clients_count,
            (SELECT COUNT(*) FROM products WHERE company_id = ? AND is_active = 1) AS products_count
        """,
        (cid, cid, cid, cid, cid, cid),
    ).fetchone()

    state = g.get("subscription_state") or {}
    plan = state.get("plan") or {}
    advanced = bool(plan.get("advanced_reports", 1))
    can_export = bool(plan.get("exports", 1))

    return render_template(
        "reports/index.html",
        monthly=monthly,
        top_clients=top_clients,
        top_products=top_products,
        by_status=by_status,
        payments_by_method=payments_by_method,
        totals=totals,
        advanced=advanced,
        can_export=can_export,
        today=date.today().strftime("%d/%m/%Y"),
    )


@bp.get("/export/factures.csv")
@commercial_write_required
def export_invoices():
    db = get_db()
    cid = g.company["id"]
    problem = quota_problem(db, cid, "exports")
    if problem:
        flash(problem, "error")
        return redirect(url_for("reports.index"))
    rows = db.execute(
        f"""
        SELECT i.*, c.name AS client_name, c.company AS client_company, u.name AS creator_name,
               {VALID_CREDIT_NOTES_SQL} AS credit_notes_total
        FROM invoices i
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        LEFT JOIN users u ON u.id = i.created_by
        WHERE i.company_id = ?
        ORDER BY i.id DESC
        """,
        (cid,),
    ).fetchall()
    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow([
        "Numéro", "Date", "Échéance", "Client", "Société", "Statut", "Sous-total",
        "Remise", "TVA (%)", "Montant TVA", "Total", "Payé", "Reste dû", "Créé par", "Devise",
    ])
    for row in rows:
        writer.writerow([
            _csv_safe(row["number"]),
            _csv_safe(row["issue_date"]),
            _csv_safe(row["due_date"]),
            _csv_safe(row["client_name"]),
            _csv_safe(row["client_company"]),
            _csv_safe(row["status"]),
            row["subtotal"],
            row["discount"],
            row["tax_rate"],
            row["tax_amount"],
            row["total"],
            row["amount_paid"],
            max(0, row["total"] - row["amount_paid"] - row["credit_notes_total"]),
            _csv_safe(row["creator_name"] or ""),
            _csv_safe(row["currency_code"] or ""),
        ])
    log_activity(db, "export", "factures", None, f"{len(rows)} facture(s) exportée(s) en CSV")
    db.commit()
    return Response(
        buffer.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="faktupro_factures.csv"'},
    )


@bp.get("/export/paiements.csv")
@commercial_write_required
def export_payments():
    db = get_db()
    cid = g.company["id"]
    problem = quota_problem(db, cid, "exports")
    if problem:
        flash(problem, "error")
        return redirect(url_for("reports.index"))
    rows = db.execute(
        """
        SELECT p.*, i.number AS invoice_number, c.name AS client_name, u.name AS creator_name
        FROM payments p
        JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        LEFT JOIN users u ON u.id = p.created_by
        WHERE p.company_id = ?
        ORDER BY p.paid_at DESC, p.id DESC
        """,
        (cid,),
    ).fetchall()
    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Date", "Facture", "Client", "Montant", "Mode", "Référence", "Enregistré par", "Devise"])
    for row in rows:
        writer.writerow([
            _csv_safe(row["paid_at"]),
            _csv_safe(row["invoice_number"]),
            _csv_safe(row["client_name"]),
            row["amount"],
            _csv_safe(row["method"]),
            _csv_safe(row["reference"]),
            _csv_safe(row["creator_name"] or ""),
            _csv_safe(row["currency_code"] or ""),
        ])
    log_activity(db, "export", "paiements", None, f"{len(rows)} paiement(s) exporté(s) en CSV")
    db.commit()
    return Response(
        buffer.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="faktupro_paiements.csv"'},
    )
