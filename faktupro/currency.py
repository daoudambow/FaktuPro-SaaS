"""Registre multidevises : formatage, analyse et conversion en lettres."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CURRENCIES = {
    "XOF": {"name": "Franc CFA (BCEAO)", "symbol": "FCFA", "decimals": 0, "singular": "franc CFA", "plural": "francs CFA", "sub": ""},
    "XAF": {"name": "Franc CFA (BEAC)", "symbol": "FCFA", "decimals": 0, "singular": "franc CFA", "plural": "francs CFA", "sub": ""},
    "NGN": {"name": "Naira nigérian", "symbol": "₦", "decimals": 2, "singular": "naira", "plural": "nairas", "sub": "kobo"},
    "GHS": {"name": "Cedi ghanéen", "symbol": "GH₵", "decimals": 2, "singular": "cedi", "plural": "cedis", "sub": "pesewa"},
    "KES": {"name": "Shilling kényan", "symbol": "KSh", "decimals": 2, "singular": "shilling", "plural": "shillings", "sub": "centime"},
    "MAD": {"name": "Dirham marocain", "symbol": "MAD", "decimals": 2, "singular": "dirham", "plural": "dirhams", "sub": "centime"},
    "ZAR": {"name": "Rand sud-africain", "symbol": "R", "decimals": 2, "singular": "rand", "plural": "rands", "sub": "cent"},
    "EUR": {"name": "Euro", "symbol": "€", "decimals": 2, "singular": "euro", "plural": "euros", "sub": "centime"},
    "USD": {"name": "Dollar américain", "symbol": "$", "decimals": 2, "singular": "dollar américain", "plural": "dollars américains", "sub": "cent"},
    "GBP": {"name": "Livre sterling", "symbol": "£", "decimals": 2, "singular": "livre sterling", "plural": "livres sterling", "sub": "penny"},
    "CDF": {"name": "Franc congolais", "symbol": "FC", "decimals": 2, "singular": "franc congolais", "plural": "francs congolais", "sub": "centime"},
    "GNF": {"name": "Franc guinéen", "symbol": "GNF", "decimals": 0, "singular": "franc guinéen", "plural": "francs guinéens", "sub": ""},
    "DZD": {"name": "Dinar algérien", "symbol": "DA", "decimals": 2, "singular": "dinar algérien", "plural": "dinars algériens", "sub": "centime"},
    "TND": {"name": "Dinar tunisien", "symbol": "DT", "decimals": 3, "singular": "dinar tunisien", "plural": "dinars tunisiens", "sub": "millime"},
    "EGP": {"name": "Livre égyptienne", "symbol": "E£", "decimals": 2, "singular": "livre égyptienne", "plural": "livres égyptiennes", "sub": "piastre"},
    "MRU": {"name": "Ouguiya mauritanien", "symbol": "UM", "decimals": 2, "singular": "ouguiya", "plural": "ouguiyas", "sub": "khoums"},
    "CVE": {"name": "Escudo cap-verdien", "symbol": "CVE", "decimals": 2, "singular": "escudo", "plural": "escudos", "sub": "centavo"},
    "GMD": {"name": "Dalasi gambien", "symbol": "D", "decimals": 2, "singular": "dalasi", "plural": "dalasis", "sub": "butut"},
    "SLE": {"name": "Leone sierra-léonais", "symbol": "Le", "decimals": 2, "singular": "leone", "plural": "leones", "sub": "cent"},
    "LRD": {"name": "Dollar libérien", "symbol": "L$", "decimals": 2, "singular": "dollar libérien", "plural": "dollars libériens", "sub": "cent"},
    "AOA": {"name": "Kwanza angolais", "symbol": "Kz", "decimals": 2, "singular": "kwanza", "plural": "kwanzas", "sub": "centimo"},
    "MZN": {"name": "Metical mozambicain", "symbol": "MT", "decimals": 2, "singular": "metical", "plural": "meticals", "sub": "centavo"},
    "BWP": {"name": "Pula botswanais", "symbol": "P", "decimals": 2, "singular": "pula", "plural": "pulas", "sub": "thebe"},
    "NAD": {"name": "Dollar namibien", "symbol": "N$", "decimals": 2, "singular": "dollar namibien", "plural": "dollars namibiens", "sub": "cent"},
    "MUR": {"name": "Roupie mauricienne", "symbol": "Rs", "decimals": 2, "singular": "roupie", "plural": "roupies", "sub": "cent"},
    "RWF": {"name": "Franc rwandais", "symbol": "FRw", "decimals": 0, "singular": "franc rwandais", "plural": "francs rwandais", "sub": ""},
    "BIF": {"name": "Franc burundais", "symbol": "FBu", "decimals": 0, "singular": "franc burundais", "plural": "francs burundais", "sub": ""},
    "UGX": {"name": "Shilling ougandais", "symbol": "USh", "decimals": 0, "singular": "shilling ougandais", "plural": "shillings ougandais", "sub": ""},
    "TZS": {"name": "Shilling tanzanien", "symbol": "TSh", "decimals": 2, "singular": "shilling tanzanien", "plural": "shillings tanzaniens", "sub": "centime"},
    "ETB": {"name": "Birr éthiopien", "symbol": "Br", "decimals": 2, "singular": "birr", "plural": "birrs", "sub": "centime"},
    "SOS": {"name": "Shilling somalien", "symbol": "Sh", "decimals": 2, "singular": "shilling somalien", "plural": "shillings somaliens", "sub": "centime"},
    "SDG": {"name": "Livre soudanaise", "symbol": "SDG", "decimals": 2, "singular": "livre soudanaise", "plural": "livres soudanaises", "sub": "piastre"},
    "SSP": {"name": "Livre sud-soudanaise", "symbol": "SSP", "decimals": 2, "singular": "livre sud-soudanaise", "plural": "livres sud-soudanaises", "sub": "piastre"},
    "LYD": {"name": "Dinar libyen", "symbol": "LD", "decimals": 3, "singular": "dinar libyen", "plural": "dinars libyens", "sub": "dirham"},
    "ERN": {"name": "Nakfa érythréen", "symbol": "Nfk", "decimals": 2, "singular": "nakfa", "plural": "nakfas", "sub": "cent"},
    "DJF": {"name": "Franc djiboutien", "symbol": "Fdj", "decimals": 0, "singular": "franc djiboutien", "plural": "francs djiboutiens", "sub": ""},
    "KMF": {"name": "Franc comorien", "symbol": "CF", "decimals": 0, "singular": "franc comorien", "plural": "francs comoriens", "sub": ""},
    "MGA": {"name": "Ariary malgache", "symbol": "Ar", "decimals": 2, "singular": "ariary", "plural": "ariarys", "sub": "iraimbilanja"},
    "SCR": {"name": "Roupie seychelloise", "symbol": "SR", "decimals": 2, "singular": "roupie seychelloise", "plural": "roupies seychelloises", "sub": "cent"},
}

DEFAULT_CURRENCY = "XOF"


def currency_info(code: str | None) -> dict:
    key = str(code or DEFAULT_CURRENCY).upper()
    if key in CURRENCIES:
        return {"code": key, **CURRENCIES[key]}
    return {"code": key, "name": key, "symbol": key, "decimals": 2, "singular": key, "plural": key, "sub": "centime"}


def currency_decimals(code: str | None) -> int:
    return int(currency_info(code)["decimals"])


def currency_name(code: str | None) -> str:
    return currency_info(code)["name"]


def currency_symbol(code: str | None) -> str:
    return currency_info(code)["symbol"]


def _format_number_spaces(value: int) -> str:
    return f"{int(value):,}".replace(",", " ")


def format_money(value, code: str | None = None) -> str:
    info = currency_info(code)
    decimals = int(info["decimals"])
    try:
        minor = int(Decimal(str(value if value is not None else 0)))
    except (InvalidOperation, TypeError, ValueError):
        minor = 0
    sign = "-" if minor < 0 else ""
    minor = abs(minor)
    scale = 10 ** decimals
    major, frac = divmod(minor, scale)
    major_str = _format_number_spaces(major)
    if decimals:
        number = f"{major_str},{frac:0{decimals}d}"
    else:
        number = major_str
    return f"{sign}{number} {info['symbol']}"


def amount_input_value(value, code: str | None = None) -> str:
    """Valeur pour un champ de formulaire (point décimal, sans séparateur de milliers)."""
    info = currency_info(code)
    decimals = int(info["decimals"])
    try:
        minor = int(Decimal(str(value if value is not None else 0)))
    except (InvalidOperation, TypeError, ValueError):
        minor = 0
    sign = "-" if minor < 0 else ""
    minor = abs(minor)
    scale = 10 ** decimals
    major, frac = divmod(minor, scale)
    if decimals:
        return f"{sign}{major}.{frac:0{decimals}d}"
    return f"{sign}{major}"


def parse_amount(value, decimals: int = 0) -> int | None:
    """Analyse un montant saisi et retourne des unités mineures entières."""
    raw = str(value if value is not None else "").strip()
    raw = raw.replace(" ", "").replace("\u00a0", "").replace("\u202f", "").replace("_", "")
    if not raw:
        return None
    if "," in raw and "." in raw:
        return None
    raw = raw.replace(",", ".")
    if not re.fullmatch(r"\d{1,12}(\.\d{1,6})?", raw):
        return None
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return None
    scale = Decimal(1).scaleb(-int(decimals))
    quantized = amount.quantize(scale)
    if quantized != amount:
        return None
    minor = int(quantized.scaleb(int(decimals)))
    if minor < 0 or minor > 10**15:
        return None
    return minor


def parse_exchange_rate(value) -> float | None:
    raw = str(value if value is not None else "").strip().replace(",", ".")
    if not raw or len(raw) > 18:
        return None
    try:
        rate = Decimal(raw)
    except InvalidOperation:
        return None
    if rate <= 0 or rate > Decimal("1000000000"):
        return None
    return float(rate.quantize(Decimal("0.000001")))


def amount_to_words_currency(minor_value, code: str | None = None) -> str:
    from .utils import amount_to_words_fr

    info = currency_info(code)
    decimals = int(info["decimals"])
    try:
        minor = abs(int(minor_value))
    except (TypeError, ValueError):
        minor = 0
    scale = 10 ** decimals
    major, frac = divmod(minor, scale)
    unit = info["singular"] if major <= 1 else info["plural"]
    words = f"{amount_to_words_fr(major)} {unit}"
    if decimals and frac:
        sub_unit = info.get("sub") or ""
        if sub_unit:
            words += f" et {amount_to_words_fr(frac)} {sub_unit}"
    return words


def convert_from_base_minor(amount_minor, base_code: str | None, target_code: str | None, target_rate: float = 1.0) -> int:
    """Convertit un montant en unités mineures de la devise de base vers une devise cible.

    `target_rate` est le taux de la devise cible vers la devise de base
    (1 unité cible = target_rate unités de base).
    """
    try:
        minor = int(amount_minor or 0)
    except (TypeError, ValueError):
        minor = 0
    try:
        rate = Decimal(str(target_rate or 1))
    except InvalidOperation:
        rate = Decimal(1)
    if rate <= 0:
        rate = Decimal(1)
    base_dec = currency_decimals(base_code)
    target_dec = currency_decimals(target_code)
    base_major = Decimal(minor) / (Decimal(10) ** base_dec)
    target_major = base_major / rate
    target_minor = (target_major * (Decimal(10) ** target_dec)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(target_minor)


def base_amount_sql(amount_sql: str, rate_sql: str, code_sql: str, base_code: str | None) -> str:
    """Expression SQL convertissant un montant (unités mineures de sa devise) en unités mineures de la devise de base."""
    base_dec = currency_decimals(base_code)
    cases = []
    for code, info in CURRENCIES.items():
        factor = 10 ** (base_dec - int(info["decimals"]))
        cases.append(f"WHEN '{code}' THEN {float(factor)!r}")
    case_sql = " ".join(cases)
    return (
        f"CAST(ROUND(({amount_sql}) * ({rate_sql}) * "
        f"(CASE {code_sql} {case_sql} ELSE 1.0 END)) AS BIGINT)"
    )


def valid_credit_notes_sql(invoice_ref: str = "i.id", company_ref: str = "i.company_id") -> str:
    """Cumul SQL des avoirs en vigueur d'une facture (0 si aucun)."""
    return (
        "COALESCE((SELECT SUM(cn.amount) FROM credit_notes cn "
        f"WHERE cn.invoice_id = {invoice_ref} AND cn.company_id = {company_ref} "
        "AND cn.status = 'valid'), 0)"
    )


VALID_CREDIT_NOTES_SQL = valid_credit_notes_sql()
