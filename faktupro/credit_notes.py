"""Avoirs de correction des factures émises (accès administrateur)."""
from __future__ import annotations

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from . import snapshot
from .currency import (
    amount_to_words_currency,
    currency_decimals,
    format_money,
    valid_credit_notes_sql,
)
from .db import get_db
from .decorators import admin_required
from .utils import (
    active_currency_code,
    clean_line,
    get_settings,
    log_activity,
    parse_amount,
    parse_int,
    today_iso,
)

bp = Blueprint("credit_notes", __name__, url_prefix="/avoirs")

STATUS_LABELS = {
    "valid": "En vigueur",
    "cancelled": "Annulé",
}
ELIGIBLE_INVOICE_STATUSES = ("sent", "partial")
REASON_MIN = 3
REASON_MAX = 300


class _CreditNoteRefusal(Exception):
    """Refus métier d'une opération sur avoir (annule la transaction)."""


class _AlreadyCancelled(Exception):
    """Avoir déjà annulé entre la lecture et l'écriture."""


def valid_credit_notes_total(db, cid: int, invoice_id: int) -> int:
    """Cumul des avoirs en vigueur d'une facture."""
    row = db.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM credit_notes "
        "WHERE company_id = ? AND invoice_id = ? AND status = 'valid'",
        (cid, invoice_id),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def net_remaining(total, amount_paid, credit_notes_total) -> int:
    """Reste net d'une facture après paiements et avoirs valides."""
    return max(0, int(total or 0) - int(amount_paid or 0) - int(credit_notes_total or 0))


def status_for_net(total, amount_paid, credit_notes_total) -> str:
    """Statut facture correspondant au reste net."""
    net = int(total or 0) - int(amount_paid or 0) - int(credit_notes_total or 0)
    if net <= 0:
        return "paid"
    if int(amount_paid or 0) > 0:
        return "partial"
    return "sent"


def _eligibility_message(status: str, remaining: int) -> str | None:
    if status == "draft":
        return "Impossible d'émettre un avoir sur un brouillon non validé."
    if status == "cancelled":
        return "Impossible d'émettre un avoir sur une facture annulée."
    if status == "paid" or remaining <= 0:
        return "Impossible d'émettre un avoir : cette facture est soldée."
    if status not in ELIGIBLE_INVOICE_STATUSES:
        return "Seules les factures envoyées ou partiellement payées peuvent faire l'objet d'un avoir."
    return None


def _next_number(db, cid: int, year: str) -> str:
    prefix = f"AV-{year}-"
    rows = db.execute(
        "SELECT number FROM credit_notes WHERE company_id = ? AND number LIKE ?",
        (cid, prefix + "%"),
    ).fetchall()
    highest = 0
    for row in rows:
        suffix = str(row["number"])[len(prefix):]
        if suffix.isdigit():
            highest = max(highest, int(suffix))
    return f"{prefix}{highest + 1:04d}"


def _invoice_for_company(db, cid: int, invoice_id: int):
    return db.execute(
        "SELECT i.*, c.name AS client_name FROM invoices i "
        "JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id "
        "WHERE i.id = ? AND i.company_id = ?",
        (invoice_id, cid),
    ).fetchone()


def _invoice_summary(row, credit_notes_total: int) -> dict:
    item = dict(row)
    item["credit_notes_total"] = credit_notes_total
    item["remaining"] = net_remaining(row["total"], row["amount_paid"], credit_notes_total)
    return item


def _eligible_invoices(db, cid: int) -> list[dict]:
    rows = db.execute(
        f"""
        SELECT i.id, i.number, i.status, i.issue_date, i.due_date, i.total, i.amount_paid,
               i.currency_code, c.name AS client_name,
               {valid_credit_notes_sql()} AS credit_notes_total
        FROM invoices i
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        WHERE i.company_id = ? AND i.status IN ('sent', 'partial')
          AND i.total - i.amount_paid - {valid_credit_notes_sql()} > 0
        ORDER BY i.id DESC
        """,
        (cid,),
    ).fetchall()
    eligible = []
    for row in rows:
        item = dict(row)
        item["credit_notes_total"] = int(item["credit_notes_total"] or 0)
        item["remaining"] = net_remaining(row["total"], row["amount_paid"], item["credit_notes_total"])
        eligible.append(item)
    return eligible


@bp.get("")
@admin_required
def index():
    db = get_db()
    cid = g.company["id"]
    rows = db.execute(
        """
        SELECT cn.*, i.number AS invoice_number, i.issue_date AS invoice_issue_date,
               c.name AS client_name, cu.name AS creator_name, au.name AS canceller_name
        FROM credit_notes cn
        LEFT JOIN invoices i ON i.id = cn.invoice_id AND i.company_id = cn.company_id
        LEFT JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        LEFT JOIN users cu ON cu.id = cn.created_by
        LEFT JOIN users au ON au.id = cn.cancelled_by
        WHERE cn.company_id = ?
        ORDER BY cn.id DESC
        """,
        (cid,),
    ).fetchall()
    return render_template(
        "credit_notes/index.html",
        credit_notes=rows,
        status_labels=STATUS_LABELS,
    )


@bp.route("/nouvelle", methods=["GET", "POST"])
@admin_required
def create():
    db = get_db()
    cid = g.company["id"]
    eligible = _eligible_invoices(db, cid)
    selected_invoice = None
    invoice_error = None
    errors: dict = {}
    form = {"invoice_id": "", "amount": "", "reason": ""}

    if request.method == "POST":
        form = {
            "invoice_id": clean_line(request.form.get("invoice_id"), 20),
            "amount": clean_line(request.form.get("amount"), 40),
            "reason": str(request.form.get("reason") or "").strip(),
        }
        invoice_id = parse_int(form["invoice_id"], 1)
        invoice = None
        if invoice_id is None:
            errors["invoice_id"] = "Sélectionnez une facture éligible."
        else:
            invoice = _invoice_for_company(db, cid, invoice_id)
            if not invoice:
                abort(404)
        if invoice is not None:
            notes_total = valid_credit_notes_total(db, cid, invoice_id)
            selected_invoice = _invoice_summary(invoice, notes_total)
            eligibility = _eligibility_message(invoice["status"], selected_invoice["remaining"])
            if eligibility:
                flash(eligibility, "error")
                return redirect(url_for("invoices.detail", invoice_id=invoice_id))
            code = invoice["currency_code"] or active_currency_code()
            decimals = currency_decimals(code)
            amount = parse_amount(form["amount"], decimals)
            if amount is None or amount < 1:
                errors["amount"] = "Montant de l'avoir invalide : saisissez un montant strictement positif."
            elif amount > selected_invoice["remaining"]:
                errors["amount"] = (
                    "Le montant de l'avoir dépasse le reste net de la facture "
                    f"({format_money(selected_invoice['remaining'], code)})."
                )
            if len(form["reason"]) < REASON_MIN:
                errors["reason"] = "Le motif est obligatoire (3 caractères minimum)."
            elif len(form["reason"]) > REASON_MAX:
                errors["reason"] = "Le motif ne doit pas dépasser 300 caractères."
            if not errors:
                credit_note_id = None
                number = ""
                try:
                    with db:
                        # Verrouille la facture pour sérialiser les avoirs concurrents.
                        locked = db.execute(
                            "UPDATE invoices SET updated_at = updated_at WHERE id = ? AND company_id = ?",
                            (invoice_id, cid),
                        )
                        if locked.rowcount != 1:
                            raise _CreditNoteRefusal("Facture introuvable.")
                        current = db.execute(
                            "SELECT id, number, status, total, amount_paid, currency_code, exchange_rate "
                            "FROM invoices WHERE id = ? AND company_id = ?",
                            (invoice_id, cid),
                        ).fetchone()
                        if not current:
                            raise _CreditNoteRefusal("Facture introuvable.")
                        current_valid = int(db.execute(
                            "SELECT COALESCE(SUM(amount), 0) FROM credit_notes "
                            "WHERE company_id = ? AND invoice_id = ? AND status = 'valid'",
                            (cid, invoice_id),
                        ).fetchone()[0] or 0)
                        allowed = (
                            int(current["total"] or 0)
                            - int(current["amount_paid"] or 0)
                            - current_valid
                        )
                        problem = _eligibility_message(current["status"], allowed)
                        if problem:
                            raise _CreditNoteRefusal(problem)
                        if amount > allowed:
                            raise _CreditNoteRefusal(
                                "Le montant de l'avoir dépasse le reste net de la facture "
                                f"({format_money(max(0, allowed), current['currency_code'] or code)})."
                            )
                        number = _next_number(db, cid, today_iso()[:4])
                        created = db.execute(
                            """
                            INSERT INTO credit_notes
                                (company_id, invoice_id, number, amount, currency_code,
                                 exchange_rate, reason, status, created_by)
                            VALUES (?, ?, ?, ?, ?, ?, ?, 'valid', ?)
                            """,
                            (
                                cid,
                                invoice_id,
                                number,
                                amount,
                                current["currency_code"] or active_currency_code(),
                                current["exchange_rate"],
                                form["reason"],
                                g.user["id"],
                            ),
                        )
                        credit_note_id = created.lastrowid
                        new_status = status_for_net(
                            current["total"], current["amount_paid"], current_valid + amount
                        )
                        # Seul le statut de la facture évolue : total, paiements et snapshot restent intacts.
                        db.execute(
                            "UPDATE invoices SET status = ?, updated_at = datetime('now') "
                            "WHERE id = ? AND company_id = ?",
                            (new_status, invoice_id, cid),
                        )
                        log_activity(
                            db,
                            "creation",
                            "avoir",
                            credit_note_id,
                            f"Avoir {number} émis sur la facture {current['number']} "
                            f"({format_money(amount, current['currency_code'] or active_currency_code())})",
                        )
                except _CreditNoteRefusal as exc:
                    flash(str(exc), "error")
                    return redirect(url_for("credit_notes.create", invoice_id=invoice_id))
                flash(f"Avoir {number} émis sur la facture {invoice['number']}.", "success")
                return redirect(url_for("credit_notes.print_view", credit_note_id=credit_note_id))
    else:
        preset_raw = request.args.get("invoice_id", "")
        if preset_raw:
            preset_id = parse_int(preset_raw, 1)
            if preset_id is None:
                flash("Facture introuvable.", "error")
            else:
                preset = _invoice_for_company(db, cid, preset_id)
                if not preset:
                    abort(404)
                notes_total = valid_credit_notes_total(db, cid, preset_id)
                selected_invoice = _invoice_summary(preset, notes_total)
                invoice_error = _eligibility_message(preset["status"], selected_invoice["remaining"])
                form["invoice_id"] = str(preset_id)

    code = ""
    decimals = 0
    if selected_invoice is not None:
        code = selected_invoice["currency_code"] or active_currency_code()
        decimals = currency_decimals(code)
    return render_template(
        "credit_notes/form.html",
        eligible=eligible,
        selected_invoice=selected_invoice,
        invoice_error=invoice_error,
        errors=errors,
        form=form,
        code=code,
        decimals=decimals,
        reason_max=REASON_MAX,
    )


@bp.post("/<int:credit_note_id>/annuler")
@admin_required
def cancel(credit_note_id: int):
    db = get_db()
    cid = g.company["id"]
    note = db.execute(
        "SELECT cn.*, i.number AS invoice_number "
        "FROM credit_notes cn "
        "LEFT JOIN invoices i ON i.id = cn.invoice_id AND i.company_id = cn.company_id "
        "WHERE cn.id = ? AND cn.company_id = ?",
        (credit_note_id, cid),
    ).fetchone()
    if not note:
        abort(404)
    back = url_for("invoices.detail", invoice_id=note["invoice_id"]) + "#avoirs"
    if note["status"] != "valid":
        flash("Cet avoir est déjà annulé.", "info")
        return redirect(back)
    try:
        with db:
            locked = db.execute(
                "UPDATE invoices SET updated_at = updated_at WHERE id = ? AND company_id = ?",
                (note["invoice_id"], cid),
            )
            if locked.rowcount != 1:
                raise _CreditNoteRefusal("Facture introuvable : annulation impossible.")
            changed = db.execute(
                "UPDATE credit_notes SET status = 'cancelled', cancelled_by = ?, "
                "cancelled_at = datetime('now'), updated_at = datetime('now') "
                "WHERE id = ? AND company_id = ? AND status = 'valid'",
                (g.user["id"], credit_note_id, cid),
            )
            if changed.rowcount != 1:
                raise _AlreadyCancelled()
            invoice = db.execute(
                "SELECT id, number, status, total, amount_paid FROM invoices "
                "WHERE id = ? AND company_id = ?",
                (note["invoice_id"], cid),
            ).fetchone()
            if not invoice:
                raise _CreditNoteRefusal("Facture introuvable : annulation impossible.")
            remaining_valid = int(db.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM credit_notes "
                "WHERE company_id = ? AND invoice_id = ? AND status = 'valid'",
                (cid, note["invoice_id"]),
            ).fetchone()[0] or 0)
            new_status = status_for_net(
                invoice["total"], invoice["amount_paid"], remaining_valid
            )
            if invoice["status"] not in ("draft", "cancelled"):
                # Même recalcul du statut que pour les paiements, sans toucher aux montants.
                db.execute(
                    "UPDATE invoices SET status = ?, updated_at = datetime('now') "
                    "WHERE id = ? AND company_id = ?",
                    (new_status, note["invoice_id"], cid),
                )
            log_activity(
                db,
                "annulation",
                "avoir",
                credit_note_id,
                f"Avoir {note['number']} annulé (facture {note['invoice_number'] or note['invoice_id']})",
            )
    except _AlreadyCancelled:
        flash("Cet avoir est déjà annulé.", "info")
        return redirect(back)
    except _CreditNoteRefusal as exc:
        flash(str(exc), "error")
        return redirect(back)
    flash(f"Avoir {note['number']} annulé : le reste de la facture a été recalculé.", "success")
    return redirect(back)


@bp.get("/<int:credit_note_id>/impression")
@admin_required
def print_view(credit_note_id: int):
    db = get_db()
    cid = g.company["id"]
    note = db.execute(
        """
        SELECT cn.*, i.number AS invoice_number, i.issue_date AS invoice_issue_date,
               i.due_date AS invoice_due_date, i.total AS invoice_total,
               i.amount_paid AS invoice_amount_paid, i.currency_code AS invoice_currency,
               i.exchange_rate AS invoice_exchange_rate, i.snapshot AS snapshot,
               c.name AS client_name, c.company AS client_company,
               c.address AS client_address, c.city AS client_city,
               c.phone AS client_phone, c.email AS client_email, c.ninea AS client_ninea,
               cu.name AS creator_name, au.name AS canceller_name
        FROM credit_notes cn
        JOIN invoices i ON i.id = cn.invoice_id AND i.company_id = cn.company_id
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        LEFT JOIN users cu ON cu.id = cn.created_by
        LEFT JOIN users au ON au.id = cn.cancelled_by
        WHERE cn.id = ? AND cn.company_id = ?
        """,
        (credit_note_id, cid),
    ).fetchone()
    if not note:
        abort(404)
    note_view, settings = snapshot.apply(note, get_settings(db))
    return render_template(
        "credit_notes/print.html",
        credit_note=note_view,
        settings=settings,
        amount_words=amount_to_words_currency(note_view["amount"], note_view["currency_code"]),
        status_labels=STATUS_LABELS,
    )
