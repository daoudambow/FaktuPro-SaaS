"""Relances d'impayés par e-mail : 3 jours avant l'échéance, puis 3 et 10 jours après."""
from __future__ import annotations

import hmac
import os
from datetime import date

from flask import Blueprint, abort, current_app, g, render_template, request

from .billing import subscription_state
from .currency import VALID_CREDIT_NOTES_SQL, format_money
from .db import get_db
from .decorators import login_required
from .emails import send_email
from .utils import clean_line

bp = Blueprint("reminders", __name__)

STEP_LABELS = {
    -3: "Rappel avant échéance (J-3)",
    3: "Première relance (J+3)",
    10: "Deuxième relance (J+10)",
}


def step_label(step) -> str:
    try:
        key = int(step)
    except (TypeError, ValueError):
        key = step
    return STEP_LABELS.get(key, f"Relance (palier {step})")


def _step(late: int):
    if late >= 10:
        return 10
    if late >= 3:
        return 3
    return -3 if -3 <= late < 0 else None


def run(db, today: date | None = None) -> int:
    today, sent, allowed = today or date.today(), 0, {}
    rows = db.execute(
        f"SELECT i.id, i.company_id, i.number, i.due_date, i.total, i.amount_paid, i.currency_code, "
        f"{VALID_CREDIT_NOTES_SQL} AS credit_notes_total, "
        "c.name AS client_name, c.email, co.name AS company_name, sm.value AS custom_message "
        "FROM invoices i "
        "JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id "
        "JOIN companies co ON co.id = i.company_id "
        "JOIN settings s ON s.company_id = i.company_id AND s.key = 'reminders_enabled' AND s.value = '1' "
        "LEFT JOIN settings sm ON sm.company_id = i.company_id AND sm.key = 'reminders_custom_message' "
        "WHERE i.status IN ('sent', 'partial') AND co.is_active = 1 AND c.reminders_off = 0 AND c.email != ''"
    ).fetchall()
    for row in rows:
        cid = row["company_id"]
        if cid not in allowed:
            allowed[cid] = subscription_state(db, cid)["access_allowed"]
        try:
            due_date = date.fromisoformat(row["due_date"][:10])
        except (TypeError, ValueError):
            continue
        step = _step((today - due_date).days)
        if step is None or not allowed[cid]:
            continue
        remaining_minor = (
            int(row["total"] or 0)
            - int(row["amount_paid"] or 0)
            - int(row["credit_notes_total"] or 0)
        )
        if remaining_minor <= 0:
            continue
        # La ligne est réservée avant l'envoi : deux exécutions ne relancent pas deux fois.
        # Elle n'est marquée envoyée (sent_at) qu'après un envoi SMTP réussi.
        claimed = db.execute(
            "INSERT INTO reminders (invoice_id, step, sent_at, recipient_email) VALUES (?, ?, NULL, NULL) "
            "ON CONFLICT(invoice_id, step) DO NOTHING",
            (row["id"], step),
        ).rowcount
        db.commit()
        if claimed != 1:
            continue
        remaining = format_money(remaining_minor, row["currency_code"])
        due = due_date.strftime("%d/%m/%Y")
        body = (
            f"Bonjour {row['client_name']},\n\n"
            f"Il reste {remaining} à régler sur la facture {row['number']} (échéance : {due}).\n"
            "Si le paiement est déjà parti, merci d'ignorer ce message.\n\n"
        )
        custom_message = str(row["custom_message"] or "").strip()
        if custom_message:
            body += f"{custom_message}\n\n"
        body += str(row["company_name"])
        try:
            ok = send_email(
                row["email"],
                f"Rappel : facture {row['number']} de {row['company_name']}",
                body,
            )
        except Exception:
            current_app.logger.exception("Échec de la relance de la facture %s", row["number"])
            ok = False
        if ok:
            db.execute(
                "UPDATE reminders SET sent_at = datetime('now'), recipient_email = ? "
                "WHERE invoice_id = ? AND step = ?",
                (row["email"], row["id"], step),
            )
            db.commit()
            sent += 1
        else:
            db.execute("DELETE FROM reminders WHERE invoice_id = ? AND step = ?", (row["id"], step))
            db.commit()
    return sent


@bp.get("/relances")
@login_required
def history():
    db = get_db()
    cid = g.company["id"]
    q = clean_line(request.args.get("q"), 80)
    clauses = ["i.company_id = ?", "r.sent_at IS NOT NULL"]
    params: list = [cid]
    if q:
        like = f"%{q}%"
        clauses.append("(i.number LIKE ? OR c.name LIKE ?)")
        params.extend([like, like])
    where = "WHERE " + " AND ".join(clauses)
    reminders = db.execute(
        f"""
        SELECT r.invoice_id, r.step, r.sent_at, r.recipient_email,
               i.number, i.total, i.currency_code, i.status AS invoice_status,
               c.name AS client_name
        FROM reminders r
        JOIN invoices i ON i.id = r.invoice_id
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        {where}
        ORDER BY r.sent_at DESC, r.invoice_id DESC, r.step DESC
        """,
        params,
    ).fetchall()
    return render_template("relances/index.html", reminders=reminders, q=q, total=len(reminders))


@bp.post("/taches/relances")
def trigger():
    secret = os.environ.get("CRON_SECRET", "").strip()
    given = request.headers.get("X-Cron-Secret", "")
    if not secret or not hmac.compare_digest(given.encode(), secret.encode()):
        abort(403)
    return {"envoyes": run(get_db())}
