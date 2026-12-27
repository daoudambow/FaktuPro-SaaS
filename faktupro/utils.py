"""Fonctions utilitaires : validation, formatage, sécurité et paramètres."""
from __future__ import annotations

import re
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import quote

from flask import current_app, g, request

from .currency import (
    DEFAULT_CURRENCY,
    amount_input_value,
    currency_decimals,
    currency_name,
    currency_symbol,
    format_money,
    parse_amount as _parse_amount_minor,
)

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

PAYMENT_METHODS = ("Espèces", "Virement", "Wave", "Orange Money", "Chèque", "Autre")

STATUS_LABELS = {
    "draft": "Brouillon",
    "sent": "Envoyée",
    "partial": "Partiellement payée",
    "paid": "Payée",
    "cancelled": "Annulée",
}

QUOTE_STATUS_LABELS = {
    "draft": "Brouillon",
    "accepted": "Accepté",
    "refused": "Refusé",
    "converted": "Converti",
}
STATUS_LABELS.update(QUOTE_STATUS_LABELS)

ROLE_LABELS = {
    "admin": "Administrateur",
    "agent": "Agent",
    "manager": "Gestionnaire",
    "cashier": "Comptable / Caissier",
}

DEFAULT_SETTINGS = {
    "reminders_enabled": "0",
    "reminders_custom_message": "",
    # Identité et coordonnées de l'entreprise
    "company_name": "Mon Entreprise",
    "company_legal_form": "SARL",
    "company_capital": "",
    "company_slogan": "",
    "company_address": "",
    "company_city": "",
    "company_country": "",
    "company_phone": "",
    "company_whatsapp": "",
    "company_email": "",
    "company_website": "",
    "company_ninea": "",
    "company_rccm": "",
    "company_bank": "",
    "company_logo": "",
    # Facturation
    "invoice_prefix": "FAC",
    "default_tax_rate": "18",
    "payment_terms_days": "30",
    "default_payment_method": "Espèces",
    "invoice_notes": "",
    "invoice_terms": "",
    "invoice_footer": "Merci de votre confiance. Paiement à réception de la facture.",
    # Stock
    "default_stock_alert": "5",
}


# ---------------------------------------------------------------------------
# Nettoyage / validation
# ---------------------------------------------------------------------------
def clean_line(value, max_len: int = 200) -> str:
    text = str(value if value is not None else "")
    text = re.sub(r"[\r\n\t]+", " ", text)
    return text.strip()[:max_len]


def clean_text(value, max_len: int = 2000) -> str:
    text = str(value if value is not None else "")
    return text.strip()[:max_len]


def normalize_whatsapp_phone(phone) -> str | None:
    """Retourne un numéro international sans `+` ni `00` pour wa.me, ou None si incertain."""
    if phone is None:
        return None
    text = unicodedata.normalize("NFKD", str(phone)).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[\s.\-()/]+", "", text.strip())
    if not text:
        return None
    if text.startswith("+"):
        digits = text[1:]
        return digits if re.fullmatch(r"[1-9]\d{7,14}", digits) else None
    if text.startswith("00"):
        digits = text[2:]
        return digits if re.fullmatch(r"[1-9]\d{7,14}", digits) else None
    if not re.fullmatch(r"\d+", text):
        return None
    if len(text) == 9 and text[0] in ("3", "7"):
        return "221" + text
    if len(text) == 12 and text.startswith("221"):
        return text
    return None


def build_whatsapp_url(phone, text: str) -> str:
    """Construit un lien wa.me avec le texte encodé (destinataire générique si numéro inconnu)."""
    digits = normalize_whatsapp_phone(phone)
    encoded = quote(str(text or ""), safe="")
    if digits:
        return f"https://wa.me/{digits}?text={encoded}"
    return f"https://wa.me/?text={encoded}"


def parse_int(value, minimum: int | None = None, maximum: int | None = None):
    raw = str(value if value is not None else "").strip().replace(" ", "").replace("\u00a0", "").replace("\u202f", "")
    if not re.fullmatch(r"[+-]?\d{1,15}", raw):
        return None
    number = int(raw)
    if minimum is not None and number < minimum:
        return None
    if maximum is not None and number > maximum:
        return None
    return number


def parse_amount(value, decimals: int = 0) -> int | None:
    """Montant positif ou nul, retourné en unités mineures de la devise."""
    return _parse_amount_minor(value, decimals)


def parse_tax_rate(value) -> float | None:
    raw = str(value if value is not None else "").strip().replace(",", ".")
    if not raw or len(raw) > 6:
        return None
    try:
        rate = Decimal(raw)
    except InvalidOperation:
        return None
    if rate < 0 or rate > 100:
        return None
    rate = rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(rate)


def parse_date(value) -> str | None:
    text = str(value if value is not None else "").strip()
    if not DATE_RE.match(text):
        return None
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None
    return parsed.isoformat()


def today_iso() -> str:
    return date.today().isoformat()


def add_days(iso_date: str, days: int) -> str:
    base = datetime.strptime(iso_date, "%Y-%m-%d").date()
    return (base + timedelta(days=days)).isoformat()


def is_valid_email(value: str) -> bool:
    return bool(EMAIL_RE.match(value or "")) and len(value or "") <= 180


PASSWORD_MIN_LENGTH = 12

_COMMON_PASSWORDS = {
    "password1234", "password12345", "password123456", "motdepasse123", "motdepasse1234",
    "123456789012", "1234567890123", "azertyuiop12", "qwerty123456", "admin1234567",
    "faktupro1234", "welcome12345", "iloveyou1234", "soleil123456", "senegal12345",
    "abidjan12345", "dakar1234567", "entreprise12", "administrateur", "administrateur1",
}
_COMMON_FRAGMENTS = ("password", "motdepasse", "123456789", "azerty", "qwerty", "faktupro")


def password_problem(password: str) -> str | None:
    """Retourne un message d'erreur si le mot de passe ne respecte pas la politique."""
    if not isinstance(password, str) or len(password) < PASSWORD_MIN_LENGTH:
        return f"Le mot de passe doit contenir au moins {PASSWORD_MIN_LENGTH} caractères."
    if len(password) > 128:
        return "Le mot de passe est trop long (128 caractères maximum)."
    if not re.search(r"[A-Za-zÀ-ÿ]", password) or not re.search(r"\d", password):
        return "Le mot de passe doit contenir au moins une lettre et un chiffre."
    lowered = password.lower()
    if lowered in _COMMON_PASSWORDS or any(fragment in lowered for fragment in _COMMON_FRAGMENTS):
        return "Ce mot de passe est trop courant. Choisissez une combinaison plus unique."
    if len(set(password)) < 5:
        return "Ce mot de passe est trop répétitif. Choisissez une combinaison plus unique."
    return None


def is_email_verified(user) -> bool:
    if not user:
        return False
    try:
        value = user["email_verified_at"]
    except (KeyError, TypeError, IndexError):
        value = getattr(user, "email_verified_at", None)
    return bool(value)


def safe_next_url(target: str | None, fallback: str) -> str:
    if not target or not isinstance(target, str):
        return fallback
    target = target.strip()
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        return fallback
    if "\r" in target or "\n" in target:
        return fallback
    return target


# ---------------------------------------------------------------------------
# Formatage
# ---------------------------------------------------------------------------
def format_number(value) -> str:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return "0"
    return f"{number:,}".replace(",", " ")


def active_currency_decimals() -> int:
    return currency_decimals(active_currency_code())


def active_currency_code() -> str:
    company = getattr(g, "company", None)
    if company is not None:
        try:
            code = company["base_currency"] if not isinstance(company, dict) else company.get("base_currency")
            if code:
                return str(code).upper()
        except (KeyError, TypeError, IndexError):
            pass
    return DEFAULT_CURRENCY


def format_fcfa(value) -> str:
    """Formate un montant dans la devise de base de l'entreprise active."""
    return format_money(value, active_currency_code())


def format_datefr(value) -> str:
    text = str(value or "").strip()
    if len(text) >= 10 and DATE_RE.match(text[:10]):
        try:
            parsed = datetime.strptime(text[:10], "%Y-%m-%d")
            return parsed.strftime("%d/%m/%Y")
        except ValueError:
            return text
    return text or "—"


def format_datetimefr(value) -> str:
    text = str(value or "").strip()
    if not text:
        return "—"
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text[:19], fmt).strftime("%d/%m/%Y %H:%M")
        except ValueError:
            continue
    return format_datefr(text)


def initials(name: str) -> str:
    parts = [p for p in re.split(r"\s+", str(name or "").strip()) if p]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


# ---------------------------------------------------------------------------
# Montant en lettres (français)
# ---------------------------------------------------------------------------
_UNITS = [
    "zéro", "un", "deux", "trois", "quatre", "cinq", "six", "sept", "huit",
    "neuf", "dix", "onze", "douze", "treize", "quatorze", "quinze", "seize",
]
_TENS = {
    20: "vingt", 30: "trente", 40: "quarante", 50: "cinquante",
    60: "soixante", 70: "soixante", 80: "quatre-vingt", 90: "quatre-vingt",
}


def _under_100(number: int, terminal: bool) -> str:
    if number < 17:
        return _UNITS[number]
    if number < 20:
        return f"dix-{_UNITS[number - 10]}"
    if number < 70:
        ten, unit = divmod(number, 10)
        base = _TENS[ten * 10]
        if unit == 0:
            return base
        if unit == 1:
            return f"{base} et un"
        return f"{base}-{_UNITS[unit]}"
    if number < 80:
        rest = number - 60
        if rest == 11:
            return "soixante et onze"
        return f"soixante-{_under_100(rest, terminal)}"
    if number == 80:
        return "quatre-vingts" if terminal else "quatre-vingt"
    rest = number - 80
    return f"quatre-vingt-{_under_100(rest, terminal)}"


def _under_1000(number: int, terminal: bool) -> str:
    if number < 100:
        return _under_100(number, terminal)
    hundreds, rest = divmod(number, 100)
    if hundreds == 1:
        prefix = "cent"
    else:
        prefix = f"{_UNITS[hundreds]} cent"
        if rest == 0 and terminal:
            prefix += "s"
    if rest == 0:
        return prefix
    return f"{prefix} {_under_100(rest, terminal)}"


def amount_to_words_fr(value) -> str:
    """Convertit un entier positif en lettres (français), pour les factures."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 0
    if number < 0:
        return "moins " + amount_to_words_fr(-number)
    if number == 0:
        return "zéro"
    if number >= 10**12:
        return format_number(number)

    groups = []
    remaining = number
    for scale_value, scale_name in ((10**9, "milliard"), (10**6, "million"), (10**3, "mille")):
        if remaining >= scale_value:
            count, remaining = divmod(remaining, scale_value)
            if scale_name == "mille":
                if count == 1:
                    groups.append("mille")
                else:
                    groups.append(f"{_under_1000(count, False)} mille")
            else:
                plural = "s" if count > 1 else ""
                if count == 1:
                    groups.append(f"un {scale_name}")
                else:
                    groups.append(f"{_under_1000(count, False)} {scale_name}{plural}")
    if remaining > 0:
        groups.append(_under_1000(remaining, True))
    words = " ".join(groups)
    return words


# ---------------------------------------------------------------------------
# Rate limiting simple en mémoire
# ---------------------------------------------------------------------------
class RateLimiter:
    def __init__(self):
        self._events: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, limit: int, window_seconds: int) -> bool:
        """Enregistre une tentative. Retourne True si la limite est dépassée."""
        now = time.monotonic()
        with self._lock:
            events = [t for t in self._events.get(key, []) if now - t < window_seconds]
            if len(events) >= limit:
                self._events[key] = events
                return True
            events.append(now)
            self._events[key] = events
            if len(self._events) > 5000:
                cutoff = now - 3600
                self._events = {k: v for k, v in self._events.items() if v and v[-1] > cutoff}
            return False

    def reset(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)


rate_limiter = RateLimiter()


def client_ip() -> str:
    try:
        return (request.remote_addr or "inconnu")[:64]
    except RuntimeError:
        return "inconnu"


# ---------------------------------------------------------------------------
# Paramètres de l'application (table settings)
# ---------------------------------------------------------------------------
def _active_company_id(company_id: int | None = None) -> int | None:
    if company_id is not None:
        return int(company_id)
    company = getattr(g, "company", None)
    if company is not None:
        try:
            return int(company["id"] if not isinstance(company, dict) else company.get("id"))
        except (KeyError, TypeError, ValueError):
            pass
    return None


def get_settings(db, company_id: int | None = None) -> dict:
    values = dict(DEFAULT_SETTINGS)
    cid = _active_company_id(company_id)
    if cid is None:
        return values
    try:
        rows = db.execute("SELECT key, value FROM settings WHERE company_id = ?", (cid,)).fetchall()
        for row in rows:
            if row["key"] in values:
                values[row["key"]] = row["value"]
    except Exception:
        pass
    return values


def save_settings(db, data: dict, company_id: int | None = None) -> None:
    cid = _active_company_id(company_id)
    if cid is None:
        return
    for key, value in data.items():
        db.execute(
            """
            INSERT INTO settings (company_id, key, value) VALUES (?, ?, ?)
            ON CONFLICT(company_id, key) DO UPDATE SET value = excluded.value
            """,
            (cid, key, str(value)),
        )


def branding_dir(company_id: int | None = None) -> Path:
    """Dossier où sont stockés les fichiers de marque (logo) de l'entreprise."""
    db_path = str(current_app.config.get("DATABASE") or "")
    if db_path and db_path != ":memory:":
        root = Path(db_path).resolve().parent / "branding"
    else:
        root = Path(current_app.instance_path) / "branding"
    cid = _active_company_id(company_id)
    return root / f"company_{cid}" if cid else root


# ---------------------------------------------------------------------------
# Journal d'activité
# ---------------------------------------------------------------------------
def log_activity(db, action: str, entity: str = "", entity_id: int | None = None, details: str = "") -> None:
    user = getattr(g, "user", None) or {}
    try:
        db.execute(
            """
            INSERT INTO activity_log (company_id, user_id, user_name, action, entity, entity_id, details, ip)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _active_company_id(),
                user.get("id"),
                user.get("name", "Système"),
                action[:60],
                entity[:40],
                entity_id,
                clean_line(details, 300),
                client_ip(),
            ),
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Filtres Jinja
# ---------------------------------------------------------------------------
def fcfa_filter(value):
    return format_fcfa(value)


def money_filter(value, code=None):
    return format_money(value, code or active_currency_code())


def amount_input_filter(value, code=None):
    return amount_input_value(value, code or active_currency_code())


def currency_symbol_filter(code=None):
    return currency_symbol(code or active_currency_code())


def currency_name_filter(code=None):
    return currency_name(code or active_currency_code())


def currency_decimals_filter(code=None):
    return currency_decimals(code or active_currency_code())


def step_filter(code=None):
    decimals = currency_decimals(code or active_currency_code())
    return "1" if decimals == 0 else "0." + ("0" * (decimals - 1)) + "1"


def inputmode_filter(code=None):
    return "numeric" if currency_decimals(code or active_currency_code()) == 0 else "decimal"


def num_filter(value):
    return format_number(value)


def datefr_filter(value):
    return format_datefr(value)


def datetimefr_filter(value):
    return format_datetimefr(value)


def initials_filter(value):
    return initials(value)


def status_label_filter(value):
    return STATUS_LABELS.get(str(value or ""), str(value or ""))
