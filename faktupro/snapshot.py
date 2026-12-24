"""Copie figée du client et de l'entreprise au moment de l'émission d'une facture."""
from __future__ import annotations

import json

from .utils import DEFAULT_SETTINGS

CLIENT_FIELDS = ("name", "company", "email", "phone", "address", "city", "ninea")


def freeze(db, invoice_id: int, company_id: int) -> None:
    client = db.execute(
        "SELECT c.name, c.company, c.email, c.phone, c.address, c.city, c.ninea FROM invoices i "
        "JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id "
        "WHERE i.id = ? AND i.company_id = ?",
        (invoice_id, company_id),
    ).fetchone()
    settings = dict(DEFAULT_SETTINGS)
    for row in db.execute("SELECT key, value FROM settings WHERE company_id = ?", (company_id,)).fetchall():
        if row["key"] in settings:
            settings[row["key"]] = row["value"]
    settings.pop("company_logo", None)
    payload = {
        "client": {f"client_{key}": client[key] for key in CLIENT_FIELDS},
        "settings": settings,
    }
    db.execute(
        "UPDATE invoices SET snapshot = ? WHERE id = ? AND company_id = ? AND snapshot IS NULL",
        (json.dumps(payload, ensure_ascii=False), invoice_id, company_id),
    )


def backfill(db) -> None:
    """Fige les factures déjà émises avec les informations actuelles (les anciennes sont perdues)."""
    rows = db.execute(
        "SELECT id, company_id FROM invoices WHERE snapshot IS NULL AND sent_at IS NOT NULL"
    ).fetchall()
    for row in rows:
        freeze(db, row["id"], row["company_id"])


def apply(invoice, settings: dict | None = None) -> tuple[dict, dict]:
    result, merged = dict(invoice), dict(settings or {})
    if result.get("snapshot"):
        payload = json.loads(result["snapshot"])
        result.update(payload["client"])
        merged.update(payload["settings"])
    return result, merged
