"""Approbations formelles de dépassement du plafond de crédit client."""
from __future__ import annotations

import hashlib
import json

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .currency import VALID_CREDIT_NOTES_SQL, base_amount_sql, format_money
from .db import get_db
from .decorators import admin_required, commercial_write_required, login_required
from .utils import active_currency_code, clean_text, log_activity

bp = Blueprint("credit_approvals", __name__, url_prefix="/credits")

MAX_NOTE_LENGTH = 500
RECENT_LIMIT = 30
STATUS_LABELS = {
    "pending": "En attente",
    "approved": "Approuvée",
    "rejected": "Refusée",
}


def client_exposure_base(db, cid: int, client_id: int) -> int:
    """Encours client (devise de base) : somme des restes nets des factures sent/partial."""
    base = active_currency_code()
    expr = base_amount_sql(
        f"i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL}",
        "i.exchange_rate",
        "i.currency_code",
        base,
    )
    row = db.execute(
        f"SELECT COALESCE(SUM({expr}), 0) FROM invoices i "
        "WHERE i.company_id = ? AND i.client_id = ? AND i.status IN ('sent', 'partial')",
        (cid, client_id),
    ).fetchone()
    return int(row[0] or 0)


def invoice_base_total(db, cid: int, invoice_id: int) -> int:
    """Montant total d'une facture converti en devise de base."""
    base = active_currency_code()
    expr = base_amount_sql("total", "exchange_rate", "currency_code", base)
    row = db.execute(
        f"SELECT COALESCE(SUM({expr}), 0) FROM invoices WHERE company_id = ? AND id = ?",
        (cid, invoice_id),
    ).fetchone()
    return int(row[0] or 0)


def invoice_fingerprint(db, cid: int, invoice_id: int) -> str | None:
    """Empreinte du contenu financier d'un brouillon (client, montants, dates, devise, lignes)."""
    invoice = db.execute(
        "SELECT client_id, issue_date, due_date, subtotal, discount, tax_rate, tax_amount, total, "
        "currency_code, exchange_rate FROM invoices WHERE id = ? AND company_id = ?",
        (invoice_id, cid),
    ).fetchone()
    if not invoice:
        return None
    items = db.execute(
        "SELECT position, product_id, description, quantity, unit_price, line_total "
        "FROM invoice_items WHERE invoice_id = ? AND company_id = ? ORDER BY position, id",
        (invoice_id, cid),
    ).fetchall()
    payload = {
        "client_id": int(invoice["client_id"]),
        "issue_date": str(invoice["issue_date"] or ""),
        "due_date": str(invoice["due_date"] or ""),
        "subtotal": int(invoice["subtotal"] or 0),
        "discount": int(invoice["discount"] or 0),
        "tax_rate": str(invoice["tax_rate"] if invoice["tax_rate"] is not None else 0),
        "tax_amount": int(invoice["tax_amount"] or 0),
        "total": int(invoice["total"] or 0),
        "currency_code": str(invoice["currency_code"] or ""),
        "exchange_rate": str(invoice["exchange_rate"] if invoice["exchange_rate"] is not None else 1),
        "items": [
            {
                "position": int(item["position"] or 0),
                "product_id": int(item["product_id"]) if item["product_id"] is not None else None,
                "description": str(item["description"] or ""),
                "quantity": int(item["quantity"] or 0),
                "unit_price": int(item["unit_price"] or 0),
                "line_total": int(item["line_total"] or 0),
            }
            for item in items
        ],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_unique_violation(exc: Exception) -> bool:
    text = str(exc).lower()
    return "unique" in text or "duplicate" in text


@bp.post("/demandes/<int:invoice_id>")
@commercial_write_required
def request_approval(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        """
        SELECT i.*, c.name AS client_name, c.credit_limit AS client_credit_limit
        FROM invoices i
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        WHERE i.id = ? AND i.company_id = ?
        """,
        (invoice_id, cid),
    ).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] != "draft":
        flash("Seules les factures en brouillon peuvent faire l'objet d'une demande d'approbation.", "error")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    pending = db.execute(
        "SELECT id FROM credit_approvals "
        "WHERE company_id = ? AND invoice_id = ? AND status = 'pending'",
        (cid, invoice_id),
    ).fetchone()
    if pending:
        flash("Une demande d'approbation est déjà en attente pour ce brouillon.", "info")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    approved_active = db.execute(
        "SELECT id FROM credit_approvals "
        "WHERE company_id = ? AND invoice_id = ? AND status = 'approved' AND consumed_at IS NULL",
        (cid, invoice_id),
    ).fetchone()
    if approved_active:
        flash("Ce brouillon dispose déjà d'une approbation de crédit non utilisée.", "info")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    exposure = client_exposure_base(db, cid, invoice["client_id"])
    invoice_base = invoice_base_total(db, cid, invoice_id)
    credit_limit = int(invoice["client_credit_limit"] or 0)
    if not credit_limit or exposure + invoice_base <= credit_limit:
        flash(
            "Ce brouillon ne dépasse pas le plafond de crédit du client : aucune approbation n'est nécessaire.",
            "info",
        )
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))

    fingerprint = invoice_fingerprint(db, cid, invoice_id)
    if not fingerprint:
        abort(404)

    try:
        with db:
            cursor = db.execute(
                """
                INSERT INTO credit_approvals (company_id, invoice_id, requested_by, status,
                                              invoice_total, client_exposure, fingerprint)
                VALUES (?, ?, ?, 'pending', ?, ?, ?)
                """,
                (cid, invoice_id, g.user["id"], int(invoice["total"]), exposure, fingerprint),
            )
            approval_id = cursor.lastrowid
            log_activity(
                db,
                "creation",
                "demande_credit",
                approval_id,
                f"Demande d'approbation de crédit pour la facture {invoice['number']} "
                f"({format_money(invoice['total'], invoice['currency_code'] or active_currency_code())})",
            )
    except Exception as exc:
        if not _is_unique_violation(exc):
            raise
        flash("Une demande d'approbation est déjà en attente pour ce brouillon.", "info")
        return redirect(url_for("invoices.detail", invoice_id=invoice_id))
    flash("Demande d'approbation envoyée à l'administrateur.", "success")
    return redirect(url_for("invoices.detail", invoice_id=invoice_id))


@bp.get("/approbations")
@admin_required
def index():
    db = get_db()
    cid = g.company["id"]
    base = active_currency_code()

    pending_rows = db.execute(
        """
        SELECT a.*, i.number AS invoice_number, i.currency_code AS invoice_currency,
               i.client_id AS client_id, i.total AS current_invoice_total,
               i.status AS invoice_status, c.name AS client_name,
               c.credit_limit AS client_credit_limit, ru.name AS requester_name
        FROM credit_approvals a
        JOIN invoices i ON i.id = a.invoice_id AND i.company_id = a.company_id
        JOIN clients c ON c.id = i.client_id AND c.company_id = a.company_id
        LEFT JOIN users ru ON ru.id = a.requested_by
        WHERE a.company_id = ? AND a.status = 'pending'
        ORDER BY a.id DESC
        """,
        (cid,),
    ).fetchall()
    pending = []
    for row in pending_rows:
        item = dict(row)
        item["current_exposure"] = client_exposure_base(db, cid, row["client_id"])
        item["invoice_base_total"] = invoice_base_total(db, cid, row["invoice_id"])
        item["new_exposure"] = item["current_exposure"] + item["invoice_base_total"]
        item["fingerprint_matches"] = (
            invoice_fingerprint(db, cid, row["invoice_id"]) == row["fingerprint"]
        )
        pending.append(item)

    recent = db.execute(
        """
        SELECT a.*, i.number AS invoice_number, i.currency_code AS invoice_currency,
               c.name AS client_name, ru.name AS requester_name, du.name AS decider_name
        FROM credit_approvals a
        LEFT JOIN invoices i ON i.id = a.invoice_id AND i.company_id = a.company_id
        LEFT JOIN clients c ON c.id = i.client_id AND c.company_id = a.company_id
        LEFT JOIN users ru ON ru.id = a.requested_by
        LEFT JOIN users du ON du.id = a.decided_by
        WHERE a.company_id = ? AND a.status IN ('approved', 'rejected')
        ORDER BY a.decided_at DESC, a.id DESC
        LIMIT ?
        """,
        (cid, RECENT_LIMIT),
    ).fetchall()
    return render_template(
        "credits/approvals.html",
        pending=pending,
        recent=recent,
        status_labels=STATUS_LABELS,
        base_code=base,
        max_note_length=MAX_NOTE_LENGTH,
    )


@bp.post("/approbations/<int:approval_id>/decision")
@admin_required
def decide(approval_id: int):
    db = get_db()
    cid = g.company["id"]
    decision = (request.form.get("decision") or "").strip().lower()
    if decision in ("approve", "approved", "approuver"):
        new_status = "approved"
    elif decision in ("reject", "rejected", "refuser"):
        new_status = "rejected"
    else:
        flash("Décision invalide.", "error")
        return redirect(url_for("credit_approvals.index"))

    note = clean_text(request.form.get("decision_note"), MAX_NOTE_LENGTH + 1)
    if len(note) > MAX_NOTE_LENGTH:
        flash("Le commentaire de décision ne doit pas dépasser 500 caractères.", "error")
        return redirect(url_for("credit_approvals.index"))

    approval = db.execute(
        """
        SELECT a.*, i.number AS invoice_number, i.status AS invoice_status
        FROM credit_approvals a
        LEFT JOIN invoices i ON i.id = a.invoice_id AND i.company_id = a.company_id
        WHERE a.id = ? AND a.company_id = ?
        """,
        (approval_id, cid),
    ).fetchone()
    if not approval:
        abort(404)
    if approval["status"] != "pending":
        flash("Cette demande d'approbation a déjà été traitée.", "error")
        return redirect(url_for("credit_approvals.index"))

    if new_status == "approved":
        if approval["invoice_status"] != "draft":
            flash("Impossible d'approuver : ce brouillon n'est plus au statut brouillon.", "error")
            return redirect(url_for("credit_approvals.index"))
        current = invoice_fingerprint(db, cid, approval["invoice_id"])
        if not current or current != approval["fingerprint"]:
            flash(
                "Impossible d'approuver : le brouillon a été modifié depuis la demande. "
                "Une nouvelle demande est nécessaire.",
                "error",
            )
            return redirect(url_for("credit_approvals.index"))

    already_processed = False
    try:
        with db:
            changed = db.execute(
                """
                UPDATE credit_approvals
                SET status = ?, decided_by = ?, decided_at = datetime('now'), decision_note = ?
                WHERE id = ? AND company_id = ? AND status = 'pending'
                """,
                (new_status, g.user["id"], note, approval_id, cid),
            )
            if changed.rowcount != 1:
                already_processed = True
            else:
                label = "approuvée" if new_status == "approved" else "refusée"
                log_activity(
                    db,
                    "approbation" if new_status == "approved" else "refus",
                    "demande_credit",
                    approval_id,
                    f"Demande d'approbation de crédit pour la facture "
                    f"{approval['invoice_number'] or approval['invoice_id']} {label}",
                )
    except Exception as exc:
        if not _is_unique_violation(exc):
            raise
        flash("Impossible d'enregistrer cette décision : une approbation active existe déjà.", "error")
        return redirect(url_for("credit_approvals.index"))

    if already_processed:
        flash("Cette demande d'approbation a déjà été traitée.", "error")
    elif new_status == "approved":
        flash("Demande d'approbation approuvée. La facture reste en brouillon jusqu'à sa validation.", "success")
    else:
        flash("Demande d'approbation refusée.", "success")
    return redirect(url_for("credit_approvals.index"))
