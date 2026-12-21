"""Rapports, statistiques et exports CSV."""
from __future__ import annotations

import csv
import io
from datetime import date

from flask import Blueprint, Response, render_template

from .db import get_db
from .decorators import login_required
from .main import _MONTHS_FR, _last_six_months
from .utils import log_activity

bp = Blueprint("reports", __name__, url_prefix="/rapports")

PAID_STATUSES = ("sent", "partial", "paid")


def _csv_safe(value) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


@bp.get("")
@login_required
def index():
    db = get_db()

    months = _last_six_months()
    start_iso = f"{months[0][0]:04d}-{months[0][1]:02d}-01"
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

    top_clients = db.execute(
        """
        SELECT c.id, c.name, c.company, COUNT(i.id) AS nb, COALESCE(SUM(i.total), 0) AS total
        FROM invoices i JOIN clients c ON c.id = i.client_id
        WHERE i.status IN ('sent', 'partial', 'paid')
        GROUP BY c.id ORDER BY total DESC LIMIT 5
        """
    ).fetchall()

    top_products = db.execute(
        """
        SELECT COALESCE(p.name, ii.description) AS label,
               COALESCE(SUM(ii.quantity), 0) AS qty,
               COALESCE(SUM(ii.line_total), 0) AS total
        FROM invoice_items ii
        JOIN invoices i ON i.id = ii.invoice_id
        LEFT JOIN products p ON p.id = ii.product_id
        WHERE i.status IN ('sent', 'partial', 'paid')
        GROUP BY COALESCE('p' || ii.product_id, 'd' || ii.description)
        ORDER BY total DESC LIMIT 5
        """
    ).fetchall()

    by_status_rows = db.execute(
        "SELECT status, COUNT(*) AS nb, COALESCE(SUM(total), 0) AS total FROM invoices GROUP BY status"
    ).fetchall()
    by_status = {row["status"]: row for row in by_status_rows}

    payments_by_method = db.execute(
        """
        SELECT p.method, COUNT(p.id) AS nb, COALESCE(SUM(p.amount), 0) AS total
        FROM payments p JOIN invoices i ON i.id = p.invoice_id
        WHERE i.status != 'cancelled'
        GROUP BY p.method ORDER BY total DESC
        """
    ).fetchall()

    totals = db.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM invoices) AS invoices_count,
            (SELECT COALESCE(SUM(total), 0) FROM invoices WHERE status IN ('sent', 'partial', 'paid')) AS invoiced,
            (SELECT COALESCE(SUM(p.amount), 0) FROM payments p JOIN invoices i ON i.id = p.invoice_id
              WHERE i.status != 'cancelled') AS collected,
            (SELECT COALESCE(SUM(total - amount_paid), 0) FROM invoices
              WHERE status IN ('sent', 'partial')) AS outstanding,
            (SELECT COUNT(*) FROM clients) AS clients_count,
            (SELECT COUNT(*) FROM products WHERE is_active = 1) AS products_count
        """
    ).fetchone()

    return render_template(
        "reports/index.html",
        monthly=monthly,
        top_clients=top_clients,
        top_products=top_products,
        by_status=by_status,
        payments_by_method=payments_by_method,
        totals=totals,
        today=date.today().strftime("%d/%m/%Y"),
    )


@bp.get("/export/factures.csv")
@login_required
def export_invoices():
    db = get_db()
    rows = db.execute(
        """
        SELECT i.*, c.name AS client_name, c.company AS client_company, u.name AS creator_name
        FROM invoices i
        JOIN clients c ON c.id = i.client_id
        LEFT JOIN users u ON u.id = i.created_by
        ORDER BY i.id DESC
        """
    ).fetchall()
    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow([
        "Numéro", "Date", "Échéance", "Client", "Société", "Statut", "Sous-total",
        "Remise", "TVA (%)", "Montant TVA", "Total", "Payé", "Reste dû", "Créé par",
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
            max(0, row["total"] - row["amount_paid"]),
            _csv_safe(row["creator_name"] or ""),
        ])
    log_activity(db, "export", "factures", None, f"{len(rows)} facture(s) exportée(s) en CSV")
    db.commit()
    return Response(
        buffer.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="faktupro_factures.csv"'},
    )


@bp.get("/export/paiements.csv")
@login_required
def export_payments():
    db = get_db()
    rows = db.execute(
        """
        SELECT p.*, i.number AS invoice_number, c.name AS client_name, u.name AS creator_name
        FROM payments p
        JOIN invoices i ON i.id = p.invoice_id
        JOIN clients c ON c.id = i.client_id
        LEFT JOIN users u ON u.id = p.created_by
        ORDER BY p.paid_at DESC, p.id DESC
        """
    ).fetchall()
    buffer = io.StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Date", "Facture", "Client", "Montant", "Mode", "Référence", "Enregistré par"])
    for row in rows:
        writer.writerow([
            _csv_safe(row["paid_at"]),
            _csv_safe(row["invoice_number"]),
            _csv_safe(row["client_name"]),
            row["amount"],
            _csv_safe(row["method"]),
            _csv_safe(row["reference"]),
            _csv_safe(row["creator_name"] or ""),
        ])
    log_activity(db, "export", "paiements", None, f"{len(rows)} paiement(s) exporté(s) en CSV")
    db.commit()
    return Response(
        buffer.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="faktupro_paiements.csv"'},
    )
