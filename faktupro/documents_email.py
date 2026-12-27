"""Récapitulatifs texte de facture et de devis à envoyer par e-mail (envoi manuel)."""
from __future__ import annotations

from .currency import format_money
from .utils import clean_line, clean_text, format_datefr, is_valid_email

INVOICE_EMAIL_STATUSES = ("sent", "partial")
QUOTE_EMAIL_STATUSES = ("draft", "accepted")


def _field(row, key, default=""):
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def clean_recipient(value) -> str | None:
    """Valide l'adresse saisie (pas de retour à la ligne, format du projet)."""
    raw = "" if value is None else str(value)
    if "\n" in raw or "\r" in raw:
        return None
    email = raw.strip()
    if not email or len(email) > 254 or not is_valid_email(email):
        return None
    return email


def _rate_label(value) -> str:
    text = str(value if value is not None else "0").strip()
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _greeting(document) -> str:
    name = clean_line(_field(document, "client_name"), 160)
    company = clean_line(_field(document, "client_company"), 160)
    if company and company != name:
        return f"{name} ({company})" if name else company
    return name or company or "Madame, Monsieur"


def _lines_block(items, currency_code: str) -> str:
    lines = []
    for item in items or []:
        quantity = _field(item, "quantity", 0)
        description = clean_line(_field(item, "description"), 240)
        unit_price = format_money(_field(item, "unit_price", 0), currency_code)
        line_total = format_money(_field(item, "line_total", 0), currency_code)
        lines.append(f"- {quantity} × {description} × {unit_price} = {line_total}")
    return "\n".join(lines) if lines else "- (aucune ligne)"


def build_invoice_email(invoice, items, remaining: int, settings) -> tuple[str, str]:
    company_name = clean_line(_field(settings, "company_name"), 160) or "—"
    number = clean_line(_field(invoice, "number"), 80)
    currency = _field(invoice, "currency_code") or "XOF"
    subject = f"Facture n° {number} de {company_name} — à régler"

    discount = int(_field(invoice, "discount", 0) or 0)
    summary = [f"Sous-total : {format_money(_field(invoice, 'subtotal', 0), currency)}"]
    if discount:
        summary.append(f"Remise : - {format_money(discount, currency)}")
    summary.append(
        f"TVA ({_rate_label(_field(invoice, 'tax_rate', 0))} %) : "
        f"{format_money(_field(invoice, 'tax_amount', 0), currency)}"
    )
    summary.append(f"Total TTC : {format_money(_field(invoice, 'total', 0), currency)}")
    summary.append(f"Déjà réglé : {format_money(_field(invoice, 'amount_paid', 0), currency)}")
    summary.append(
        f"Reste à régler : {format_money(max(0, int(remaining or 0)), currency)}"
    )

    parts = [
        f"Bonjour {_greeting(invoice)},",
        "",
        f"Vous trouverez ci-dessous le récapitulatif de votre facture n° {number}.",
        "",
        f"Date d'émission : {format_datefr(_field(invoice, 'issue_date'))}",
        f"Date d'échéance : {format_datefr(_field(invoice, 'due_date'))}",
        "",
        _lines_block(items, currency),
        "",
        *summary,
    ]
    bank = clean_text(_field(settings, "company_bank"), 500).strip()
    if bank:
        parts.extend(["", "Coordonnées bancaires :", bank])
    parts.extend(["", "Merci de votre confiance.", "Cordialement,", company_name])
    return subject, "\n".join(parts)


def build_quote_email(quote, items, settings) -> tuple[str, str]:
    company_name = clean_line(_field(settings, "company_name"), 160) or "—"
    number = clean_line(_field(quote, "number"), 80)
    currency = _field(quote, "currency_code") or "XOF"
    subject = f"Devis n° {number} de {company_name}"

    status = _field(quote, "status")
    if status == "accepted":
        opening = f"Voici le récapitulatif de notre devis n° {number}."
    else:
        opening = f"Suite à votre demande, voici notre devis n° {number}."

    dates = [f"Date du devis : {format_datefr(_field(quote, 'issue_date'))}"]
    valid_until = _field(quote, "valid_until")
    if valid_until:
        dates.append(f"Date de validité : {format_datefr(valid_until)}")

    discount = int(_field(quote, "discount", 0) or 0)
    summary = [f"Sous-total : {format_money(_field(quote, 'subtotal', 0), currency)}"]
    if discount:
        summary.append(f"Remise : - {format_money(discount, currency)}")
    summary.append(
        f"TVA ({_rate_label(_field(quote, 'tax_rate', 0))} %) : "
        f"{format_money(_field(quote, 'tax_amount', 0), currency)}"
    )
    summary.append(f"Total TTC : {format_money(_field(quote, 'total', 0), currency)}")

    parts = [
        f"Bonjour {_greeting(quote)},",
        "",
        opening,
        "",
        *dates,
        "",
        _lines_block(items, currency),
        "",
        *summary,
        "",
        "Devis non contractuel tant qu'il n'a pas été accepté. "
        "Merci de nous confirmer votre accord.",
        "",
        "Merci de votre confiance.",
        "Cordialement,",
        company_name,
    ]
    return subject, "\n".join(parts)
