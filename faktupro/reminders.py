"""Relances d'impayés par e-mail : 3 jours avant l'échéance, puis 3 et 10 jours après."""
from __future__ import annotations

import hmac
import os
from datetime import date

from flask import Blueprint, abort, current_app, request

from .billing import subscription_state
from .currency import format_money
from .db import get_db
from .emails import send_email

bp = Blueprint("reminders", __name__)


def _step(late: int):
    if late >= 10:
        return 10
    if late >= 3:
        return 3
    return -3 if -3 <= late < 0 else None


def run(db, today: date | None = None) -> int:
    today, sent, allowed = today or date.today(), 0, {}
    rows = db.execute(
        "SELECT i.id, i.company_id, i.number, i.due_date, i.total, i.amount_paid, i.currency_code, "
        "c.name AS client_name, c.email, co.name AS company_name FROM invoices i "
        "JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id "
        "JOIN companies co ON co.id = i.company_id "
        "JOIN settings s ON s.company_id = i.company_id AND s.key = 'reminders_enabled' AND s.value = '1' "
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
        # La ligne est réservée avant l'envoi : deux exécutions ne relancent pas deux fois.
        claimed = db.execute(
            "INSERT INTO reminders (invoice_id, step) VALUES (?, ?) ON CONFLICT(invoice_id, step) DO NOTHING",
            (row["id"], step),
        ).rowcount
        db.commit()
        if claimed != 1:
            continue
        remaining = format_money(row["total"] - row["amount_paid"], row["currency_code"])
        due = due_date.strftime("%d/%m/%Y")
        try:
            ok = send_email(
                row["email"],
                f"Rappel : facture {row['number']} de {row['company_name']}",
                f"Bonjour {row['client_name']},\n\nIl reste {remaining} à régler sur la facture "
                f"{row['number']} (échéance : {due}).\nSi le paiement est déjà parti, merci d'ignorer ce message.\n\n"
                f"{row['company_name']}",
            )
        except Exception:
            current_app.logger.exception("Échec de la relance de la facture %s", row["number"])
            ok = False
        if ok:
            sent += 1
        else:
            db.execute("DELETE FROM reminders WHERE invoice_id = ? AND step = ?", (row["id"], step))
            db.commit()
    return sent


@bp.post("/taches/relances")
def trigger():
    secret = os.environ.get("CRON_SECRET", "").strip()
    given = request.headers.get("X-Cron-Secret", "")
    if not secret or not hmac.compare_digest(given.encode(), secret.encode()):
        abort(403)
    return {"envoyes": run(get_db())}
