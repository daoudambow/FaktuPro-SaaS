"""Acquisition : page publique, annuaire, demandes de devis et boîte privée."""
from __future__ import annotations

import io
import json
import re
from datetime import datetime, timedelta, timezone

import segno
from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from .currency import amount_input_value, currency_decimals, format_money
from .db import get_db
from .decorators import admin_required, commercial_write_required, login_required
from .emails import app_base_url, send_email
from .quotes import create_draft_quote
from .utils import (
    active_currency_code,
    build_whatsapp_url,
    clean_line,
    clean_text,
    client_ip,
    get_settings,
    is_valid_email,
    log_activity,
    normalize_whatsapp_phone,
    parse_amount,
    parse_int,
    parse_tax_rate,
    today_iso,
)

bp = Blueprint("acquisition", __name__)

SECTORS = {
    "commerce": "Commerce et distribution",
    "services": "Services aux entreprises",
    "btp": "BTP et immobilier",
    "agro": "Agroalimentaire",
    "tech": "Numérique et technologies",
    "sante": "Santé et bien-être",
    "education": "Éducation et formation",
    "transport": "Transport et logistique",
}

SOURCE_LABELS = {
    "web": "Formulaire web",
    "qr": "QR code",
    "annuaire": "Annuaire",
    "whatsapp": "WhatsApp",
    "manual": "Saisie manuelle",
    "other": "Autre",
}
SOURCE_ALIASES = {
    "form": "web",
    "site": "web",
    "website": "web",
    "directory": "annuaire",
    "manuel": "manual",
    "autre": "other",
}

REQUEST_STATUS_LABELS = {
    "new": "Nouvelle",
    "contacted": "Contactée",
    "quote_preparing": "Devis en préparation",
    "quote_sent": "Devis envoyé",
    "won": "Gagnée",
    "lost": "Perdue",
    "spam": "Spam",
    "archived": "Archivée",
}

RESERVED_SLUGS = {
    "abonnement", "admin", "annuaire", "api", "app", "auth", "billing", "cgv",
    "clients", "conditions-utilisation", "confidentialite", "connexion", "contact",
    "dashboard", "demandes-devis", "depenses", "devis", "dpa", "entreprise",
    "entreprises", "factures", "faktupro", "fournisseurs", "inscription",
    "invitations", "legal", "login", "logout", "ma-page-publique", "mail",
    "paiements", "parametres", "produits", "profil", "rapports", "register",
    "reglano", "sante", "securite", "static", "stock", "support", "tarifs",
    "www",
}

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,78}[a-z0-9]$")

PER_PAGE_DIRECTORY = 12
PER_PAGE_INBOX = 15
PUBLIC_REQUESTS_PER_HOUR = 5

MAX_PUBLIC_PRODUCTS = 20
MAX_REQUEST_QUANTITY = 10_000
MAX_PREPARED_QUOTE_LINES = 20
REQUEST_QUANTITY_ERROR = (
    "Merci d'indiquer une quantité entière valide pour chaque produit choisi."
)
DUPLICATE_SCAN_LIMIT = 500
DUPLICATE_DETAIL_LIMIT = 5
MAX_PROFILE_HEADLINE = 160
MAX_PROFILE_DESCRIPTION = 2000
MAX_PROFILE_EXTRA_ITEMS = 2500
MAX_PROFILE_EXTRA_ITEM_LINES = 40
MAX_PUBLIC_MESSAGE = 2500
MAX_PROFILE_CITY = 80
MAX_PROFILE_ADDRESS = 240
MAX_PROFILE_PHONE = 40
MAX_PROFILE_EMAIL = 160
MAX_PROFILE_WEBSITE = 200

HONEYPOT_FIELDS = ("website", "honeypot", "hp", "nickname", "company_website")


class _AlreadyPrepared(Exception):
    """Un autre traitement a déjà préparé un devis pour cette demande."""


# ---------------------------------------------------------------------------
# Helpers communs
# ---------------------------------------------------------------------------
def _utc_now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _clean_source(raw) -> str:
    value = clean_line(raw, 30).lower()
    value = SOURCE_ALIASES.get(value, value)
    return value if value in SOURCE_LABELS else "web"


def _too_long(raw, max_len: int) -> bool:
    return len(str(raw if raw is not None else "").strip()) > max_len


def _normalize_website(raw) -> tuple[str, bool]:
    from urllib.parse import urlsplit

    website = clean_line(raw, MAX_PROFILE_WEBSITE + 1)
    if not website:
        return "", True
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", website) and not re.match(
        r"^https?://", website, re.I
    ):
        return website[:MAX_PROFILE_WEBSITE], False
    if "://" not in website:
        website = "https://" + website
    if len(website) > MAX_PROFILE_WEBSITE or re.search(r"\s", website):
        return website[:MAX_PROFILE_WEBSITE], False
    try:
        parts = urlsplit(website)
    except ValueError:
        return website[:MAX_PROFILE_WEBSITE], False
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in ("http", "https") or not host:
        return website[:MAX_PROFILE_WEBSITE], False
    if host != "localhost" and "." not in host and ":" not in host:
        return website[:MAX_PROFILE_WEBSITE], False
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        return website[:MAX_PROFILE_WEBSITE], False
    return website, True


def _profile_value(profile, key: str, default=""):
    try:
        value = profile[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def _split_extra_items(raw) -> list[str]:
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    items = [line.strip() for line in text.split("\n") if line.strip()]
    return items[:MAX_PROFILE_EXTRA_ITEM_LINES]


def _company_initials(name) -> str:
    words = [
        word
        for word in re.findall(r"[^\W_]+", str(name or ""))
        if any(char.isalpha() for char in word)
    ]
    if not words:
        return "EN"
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    return words[0][:2].upper()


def _phone_tel_href(phone) -> str:
    raw = str(phone or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(r"[^0-9+]", "", raw)
    if cleaned.startswith("+"):
        digits = re.sub(r"[^0-9]", "", cleaned[1:])
        return f"+{digits}" if digits else ""
    return re.sub(r"[^0-9]", "", cleaned)


def _public_meta_description(profile) -> str:
    headline = clean_line(_profile_value(profile, "headline"), MAX_PROFILE_HEADLINE)
    if headline:
        return headline
    description = re.sub(r"\s+", " ", str(_profile_value(profile, "description"))).strip()
    if len(description) > 160:
        description = description[:160].rstrip() + "…"
    if description:
        return description
    return clean_line(_profile_value(profile, "company_name"), 160)


def _public_intro_text(profile) -> str:
    text = re.sub(r"\s+", " ", str(_profile_value(profile, "description"))).strip()
    if len(text) > 220:
        text = text[:220].rstrip() + "…"
    if text:
        return text
    return (
        "Découvrez les offres, les services et les coordonnées de l'entreprise, "
        "puis demandez votre devis personnalisé en quelques clics."
    )


def _public_profile_exists(db, cid: int):
    return db.execute(
        "SELECT * FROM public_profiles WHERE company_id = ?", (cid,)
    ).fetchone()


def _profile_form_defaults(db, cid: int) -> dict:
    company = db.execute(
        "SELECT id, name, slug FROM companies WHERE id = ?", (cid,)
    ).fetchone()
    settings = get_settings(db)
    profile = _public_profile_exists(db, cid)
    if profile:
        data = dict(profile)
        data["is_published"] = int(data.get("is_published") or 0)
        data["show_prices"] = int(data.get("show_prices") or 0)
        data["accept_requests"] = int(data.get("accept_requests") or 0)
        data["public_extra_items"] = data.get("public_extra_items") or ""
        return data
    return {
        "id": None,
        "company_id": cid,
        "slug": (company["slug"] if company else "") or "",
        "is_published": 0,
        "sector": "",
        "headline": clean_line(settings.get("company_slogan", ""), MAX_PROFILE_HEADLINE),
        "description": "",
        "public_extra_items": "",
        "city": clean_line(settings.get("company_city", ""), MAX_PROFILE_CITY),
        "address": clean_line(settings.get("company_address", ""), MAX_PROFILE_ADDRESS),
        "phone": clean_line(settings.get("company_phone", ""), MAX_PROFILE_PHONE),
        "whatsapp": clean_line(settings.get("company_whatsapp", ""), MAX_PROFILE_PHONE),
        "email": clean_line(settings.get("company_email", ""), MAX_PROFILE_EMAIL).lower(),
        "website": clean_line(settings.get("company_website", ""), MAX_PROFILE_WEBSITE),
        "show_prices": 1,
        "accept_requests": 1,
    }


def _parse_profile_form(form, db, cid: int) -> tuple[dict, dict, list[int]]:
    raw_slug = clean_line(form.get("slug"), 120)
    raw_headline = form.get("headline", "")
    raw_description = form.get("description", "")
    raw_city = form.get("city", "")
    raw_address = form.get("address", "")
    raw_phone = form.get("phone", "")
    raw_whatsapp = form.get("whatsapp", "")
    raw_email = form.get("email", "")
    raw_website = form.get("website", "")
    raw_sector = clean_line(form.get("sector"), 40)
    raw_extra_items = str(form.get("public_extra_items", "") or "")
    extra_lines = [
        line.strip()
        for line in raw_extra_items.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if line.strip()
    ]
    extra_items_text = "\n".join(extra_lines)

    flags_sent = bool(form.get("profile_flags_present"))
    data = {
        "slug": raw_slug,
        "is_published": 1 if (form.get("is_published") or form.get("published")) else 0,
        "sector": raw_sector,
        "headline": clean_line(raw_headline, MAX_PROFILE_HEADLINE),
        "description": clean_text(raw_description, MAX_PROFILE_DESCRIPTION),
        "public_extra_items": extra_items_text,
        "city": clean_line(raw_city, MAX_PROFILE_CITY),
        "address": clean_line(raw_address, MAX_PROFILE_ADDRESS),
        "phone": clean_line(raw_phone, MAX_PROFILE_PHONE),
        "whatsapp": clean_line(raw_whatsapp, MAX_PROFILE_PHONE),
        "email": clean_line(raw_email, MAX_PROFILE_EMAIL).lower(),
        "website": "",
        "show_prices": 1 if (form.get("show_prices") or not flags_sent) else 0,
        "accept_requests": 1 if (form.get("accept_requests") or not flags_sent) else 0,
    }
    errors: dict = {}

    if not data["slug"]:
        errors["slug"] = "L'adresse de la page publique est obligatoire."
    elif len(data["slug"]) > 80 or not SLUG_RE.match(data["slug"]):
        errors["slug"] = (
            "Adresse invalide : 3 à 80 caractères, minuscules, chiffres et tirets, "
            "sans tiret au début ni à la fin."
        )
    elif data["slug"] in RESERVED_SLUGS:
        errors["slug"] = "Cette adresse est réservée. Choisissez une autre adresse."
    else:
        duplicate = db.execute(
            "SELECT id FROM public_profiles WHERE LOWER(slug) = LOWER(?) AND company_id != ?",
            (data["slug"], cid),
        ).fetchone()
        if duplicate:
            errors["slug"] = "Cette adresse est déjà utilisée par une autre entreprise."

    if data["sector"] and data["sector"] not in SECTORS:
        errors["sector"] = "Secteur d'activité invalide."

    if _too_long(raw_headline, MAX_PROFILE_HEADLINE):
        errors["headline"] = f"L'accroche ne doit pas dépasser {MAX_PROFILE_HEADLINE} caractères."
    if _too_long(raw_description, MAX_PROFILE_DESCRIPTION):
        errors["description"] = f"La présentation ne doit pas dépasser {MAX_PROFILE_DESCRIPTION} caractères."
    if len(extra_lines) > MAX_PROFILE_EXTRA_ITEM_LINES:
        errors["public_extra_items"] = (
            f"Le texte libre ne doit pas dépasser {MAX_PROFILE_EXTRA_ITEM_LINES} lignes non vides."
        )
    elif len(extra_items_text) > MAX_PROFILE_EXTRA_ITEMS:
        errors["public_extra_items"] = (
            "Le texte libre ne doit pas dépasser 2 500 caractères."
        )
    if _too_long(raw_city, MAX_PROFILE_CITY):
        errors["city"] = f"La ville ne doit pas dépasser {MAX_PROFILE_CITY} caractères."
    if _too_long(raw_address, MAX_PROFILE_ADDRESS):
        errors["address"] = f"L'adresse ne doit pas dépasser {MAX_PROFILE_ADDRESS} caractères."
    if _too_long(raw_phone, MAX_PROFILE_PHONE):
        errors["phone"] = f"Le téléphone ne doit pas dépasser {MAX_PROFILE_PHONE} caractères."
    if _too_long(raw_whatsapp, MAX_PROFILE_PHONE):
        errors["whatsapp"] = f"Le numéro WhatsApp ne doit pas dépasser {MAX_PROFILE_PHONE} caractères."
    if _too_long(raw_email, MAX_PROFILE_EMAIL):
        errors["email"] = f"L'e-mail ne doit pas dépasser {MAX_PROFILE_EMAIL} caractères."
    elif data["email"] and not is_valid_email(data["email"]):
        errors["email"] = "Adresse e-mail invalide."
    if _too_long(raw_website, MAX_PROFILE_WEBSITE):
        errors["website"] = f"Le site web ne doit pas dépasser {MAX_PROFILE_WEBSITE} caractères."
    else:
        website, valid_website = _normalize_website(raw_website)
        data["website"] = website
        if not valid_website:
            errors["website"] = "Adresse web invalide (ex. https://www.entreprise.com)."

    own_ids = {
        int(row["id"])
        for row in db.execute(
            "SELECT id FROM products WHERE company_id = ?", (cid,)
        ).fetchall()
    }
    selected: list[int] = []
    raw_product_ids = list(form.getlist("public_product_ids"))
    raw_product_ids.extend(form.getlist("product_ids"))
    for raw_id in raw_product_ids:
        parsed = parse_int(raw_id, 1)
        if parsed and parsed in own_ids and parsed not in selected:
            selected.append(parsed)
    if len(selected) > MAX_PUBLIC_PRODUCTS:
        selected = selected[:MAX_PUBLIC_PRODUCTS]

    return data, errors, selected


def _load_public_profile(db, slug: str, *, require_accept: bool = False):
    row = db.execute(
        """
        SELECT pp.*, c.name AS company_name, c.slug AS company_slug,
               c.base_currency AS company_currency
        FROM public_profiles pp
        JOIN companies c ON c.id = pp.company_id
        WHERE LOWER(pp.slug) = LOWER(?) AND pp.is_published = 1 AND c.is_active = 1
        """,
        (slug,),
    ).fetchone()
    if not row:
        abort(404)
    if require_accept and not int(row["accept_requests"] or 0):
        abort(404)
    return row


def _public_products(db, cid: int):
    return db.execute(
        """
        SELECT id, name, description, category, unit, price, is_service
        FROM products
        WHERE company_id = ? AND is_active = 1 AND is_public = 1
        ORDER BY name COLLATE NOCASE, id
        """,
        (cid,),
    ).fetchall()


def _build_public_offer_cards(profile, products):
    """Prépare les cartes d'offres et leurs liens WhatsApp pré-remplis (GET public)."""
    whatsapp_raw = _profile_value(profile, "whatsapp")
    whatsapp_digits = normalize_whatsapp_phone(whatsapp_raw)
    show_prices = bool(int(_profile_value(profile, "show_prices", 0) or 0))
    currency_code = _profile_value(profile, "company_currency") or active_currency_code()

    extra_offer_cards: list[dict] = []
    for line in _split_extra_items(_profile_value(profile, "public_extra_items")):
        whatsapp_url = ""
        if whatsapp_digits:
            whatsapp_url = build_whatsapp_url(
                whatsapp_raw,
                (
                    "Bonjour, je suis intéressé(e) par votre offre : "
                    f"{line}. Pouvez-vous me communiquer vos conditions et tarifs ?"
                ),
            )
        extra_offer_cards.append({"text": line, "whatsapp_url": whatsapp_url})

    catalog_offer_cards: list[dict] = []
    for raw_product in products:
        product = dict(raw_product)
        name = clean_line(product.get("name"), 240)
        price_value = product.get("price")
        price_display = format_money(price_value, currency_code)
        whatsapp_url = ""
        if whatsapp_digits:
            if show_prices:
                message = (
                    f"Bonjour, je souhaite recevoir un devis pour : {name} "
                    f"({price_display}). Merci !"
                )
            else:
                message = (
                    f"Bonjour, je souhaite recevoir un devis pour : {name}. Merci !"
                )
            whatsapp_url = build_whatsapp_url(whatsapp_raw, message)
        catalog_offer_cards.append(
            {
                "id": product.get("id"),
                "name": name,
                "description": product.get("description") or "",
                "category": product.get("category") or "",
                "unit": product.get("unit") or "",
                "price": price_value,
                "price_display": price_display,
                "is_service": bool(int(product.get("is_service") or 0)),
                "whatsapp_url": whatsapp_url,
            }
        )
    return extra_offer_cards, catalog_offer_cards


def _parse_requested_items(raw) -> list[dict]:
    try:
        parsed = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    items: list[dict] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        try:
            price = int(entry.get("price") or 0)
        except (TypeError, ValueError):
            price = 0
        items.append(
            {
                "product_id": entry.get("product_id"),
                "name": str(entry.get("name") or ""),
                "unit": str(entry.get("unit") or ""),
                "price": max(0, price),
            }
        )
    return items


def get_request_items_list(record) -> list[dict]:
    """Liste fiable des produits demandés avec quantité (nouveau format JSON)."""
    if record is None:
        return []
    try:
        raw = record["requested_items_json"]
    except (KeyError, IndexError, TypeError):
        raw = None
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    items: list[dict] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        quantity = entry.get("quantity")
        if not isinstance(name, str):
            continue
        name = clean_line(name, 240)
        if not name:
            continue
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            continue
        product_id = entry.get("product_id")
        if isinstance(product_id, bool) or not isinstance(product_id, int) or product_id <= 0:
            product_id = None
        items.append(
            {
                "product_id": product_id,
                "name": name,
                "quantity": quantity,
            }
        )
    return items


def _format_requested_items_text(items: list[dict]) -> str:
    return " ; ".join(f"{item['quantity']} × {item['name']}" for item in items)


def _request_contact_keys(email, phone) -> tuple[str, str]:
    email_key = str(email or "").strip().lower()
    digits = re.sub(r"[^0-9]", "", str(phone or ""))
    phone_key = digits if len(digits) >= 8 else ""
    return email_key, phone_key


def _request_contacts_match(first: tuple[str, str], second: tuple[str, str]) -> bool:
    return bool(
        (first[0] and first[0] == second[0])
        or (first[1] and first[1] == second[1])
    )


def _client_form_defaults() -> dict:
    return {
        "name": "",
        "company": "",
        "email": "",
        "phone": "",
        "city": "",
        "message": "",
    }


def _parse_public_request(form, profile) -> tuple[dict, list[dict], dict]:
    db = get_db()
    cid = profile["company_id"]
    data = {
        "name": clean_line(form.get("name"), 120),
        "company": clean_line(form.get("company"), 160),
        "email": clean_line(form.get("email"), 160).lower(),
        "phone": clean_line(form.get("phone"), 40),
        "city": clean_line(form.get("city"), 80),
        "message": clean_text(form.get("message"), MAX_PUBLIC_MESSAGE),
    }
    errors: dict = {}
    if not data["name"]:
        errors["name"] = "Votre nom est obligatoire."
    elif _too_long(form.get("name"), 120):
        errors["name"] = "Le nom ne doit pas dépasser 120 caractères."
    if _too_long(form.get("company"), 160):
        errors["company"] = "Le nom de l'entreprise ne doit pas dépasser 160 caractères."
    if _too_long(form.get("email"), 160):
        errors["email"] = "L'adresse e-mail ne doit pas dépasser 160 caractères."
    elif data["email"] and not is_valid_email(data["email"]):
        errors["email"] = "Adresse e-mail invalide."
    if _too_long(form.get("phone"), 40):
        errors["phone"] = "Le téléphone ne doit pas dépasser 40 caractères."
    if _too_long(form.get("city"), 80):
        errors["city"] = "La ville ne doit pas dépasser 80 caractères."
    if not data["email"] and not data["phone"]:
        errors["contact"] = "Indiquez au moins un e-mail ou un numéro de téléphone."
    if _too_long(form.get("message"), MAX_PUBLIC_MESSAGE):
        errors["message"] = "Le message ne doit pas dépasser 2 500 caractères."

    raw_ids: list[str] = []
    raw_ids.extend(form.getlist("product_ids"))
    raw_ids.extend(form.getlist("product_id"))
    if form.get("requested_items"):
        raw_ids.extend(str(form.get("requested_items")).split(","))

    selected_ids: list[int] = []
    for raw_id in raw_ids:
        raw_text = clean_line(raw_id, 30)
        if not raw_text:
            continue
        parsed = parse_int(raw_text, 1)
        if not parsed:
            errors["products"] = "Produit demandé invalide."
            continue
        if parsed not in selected_ids:
            selected_ids.append(parsed)
    if len(selected_ids) > 10:
        errors["products"] = "Trop de produits sélectionnés (10 maximum)."

    snapshots: list[dict] = []
    if selected_ids and "products" not in errors:
        placeholders = ", ".join("?" for _ in selected_ids)
        rows = db.execute(
            f"""
            SELECT id, name, unit, price FROM products
            WHERE company_id = ? AND is_active = 1 AND is_public = 1
              AND id IN ({placeholders})
            """,
            [cid, *selected_ids],
        ).fetchall()
        by_id = {int(row["id"]): row for row in rows}
        for product_id in selected_ids:
            row = by_id.get(product_id)
            if row is None:
                errors["products"] = "Un produit sélectionné n'est plus disponible."
                break
            raw_quantity = str(form.get(f"qty_{product_id}") or "").strip()
            if raw_quantity:
                quantity = parse_int(raw_quantity, 1, MAX_REQUEST_QUANTITY)
                if quantity is None:
                    errors["quantities"] = REQUEST_QUANTITY_ERROR
                    break
            else:
                quantity = 1
            snapshots.append(
                {
                    "product_id": int(row["id"]),
                    "name": row["name"],
                    "unit": row["unit"],
                    "price": int(row["price"]),
                    "quantity": quantity,
                }
            )

    if not errors and not data["message"] and not snapshots:
        errors["message"] = "Décrivez votre besoin ou sélectionnez un produit."

    data["requested_items"] = snapshots
    return data, snapshots, errors


# ---------------------------------------------------------------------------
# Admin : configuration de la page publique
# ---------------------------------------------------------------------------
@bp.route("/ma-page-publique", methods=["GET", "POST"])
@admin_required
def ma_page_publique():
    db = get_db()
    cid = g.company["id"]
    profile = _public_profile_exists(db, cid)
    data = _profile_form_defaults(db, cid)
    errors: dict = {}
    products = db.execute(
        "SELECT id, name, sku, price, is_active, is_public FROM products "
        "WHERE company_id = ? ORDER BY is_active DESC, name COLLATE NOCASE",
        (cid,),
    ).fetchall()
    selected_ids = {
        int(row["id"]) for row in products if int(row["is_public"] or 0)
    }

    if request.method == "POST":
        data, errors, parsed_selected = _parse_profile_form(request.form, db, cid)
        selected_ids = set(parsed_selected)
        if not errors:
            now = _utc_now_text()
            with db:
                if profile:
                    db.execute(
                        """
                        UPDATE public_profiles SET slug = ?, is_published = ?, sector = ?,
                            headline = ?, description = ?, public_extra_items = ?,
                            city = ?, address = ?, phone = ?,
                            whatsapp = ?, email = ?, website = ?, show_prices = ?,
                            accept_requests = ?, updated_at = ?
                        WHERE company_id = ?
                        """,
                        (
                            data["slug"], data["is_published"], data["sector"],
                            data["headline"], data["description"],
                            data["public_extra_items"], data["city"],
                            data["address"], data["phone"], data["whatsapp"],
                            data["email"], data["website"], data["show_prices"],
                            data["accept_requests"], now, cid,
                        ),
                    )
                    profile_id = profile["id"]
                    action = "modification"
                else:
                    cur = db.execute(
                        """
                        INSERT INTO public_profiles (
                            company_id, slug, is_published, sector, headline, description,
                            public_extra_items, city, address, phone, whatsapp, email,
                            website, show_prices, accept_requests, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            cid, data["slug"], data["is_published"], data["sector"],
                            data["headline"], data["description"],
                            data["public_extra_items"], data["city"],
                            data["address"], data["phone"], data["whatsapp"],
                            data["email"], data["website"], data["show_prices"],
                            data["accept_requests"], now, now,
                        ),
                    )
                    profile_id = cur.lastrowid
                    action = "creation"

                db.execute(
                    "UPDATE products SET is_public = 0 WHERE company_id = ?", (cid,)
                )
                if selected_ids:
                    placeholders = ", ".join("?" for _ in selected_ids)
                    db.execute(
                        f"UPDATE products SET is_public = 1 "
                        f"WHERE company_id = ? AND id IN ({placeholders})",
                        [cid, *sorted(selected_ids)],
                    )
                log_activity(
                    db,
                    action,
                    "page_publique",
                    profile_id,
                    f"Page publique {'publiée' if data['is_published'] else 'enregistrée'} (/entreprise/{data['slug']})",
                )
            flash("Page publique enregistrée.", "success")
            return redirect(url_for("acquisition.ma_page_publique"))
        if errors.get("public_extra_items"):
            flash(errors["public_extra_items"], "error")
        else:
            flash("Corrigez les erreurs du formulaire.", "error")

    profile = _public_profile_exists(db, cid)
    public_url = ""
    if profile:
        public_url = app_base_url() + url_for(
            "acquisition.public_profile", slug=profile["slug"]
        )
    return render_template(
        "acquisition/ma_page_publique.html",
        data=data,
        errors=errors,
        products=products,
        selected_ids=selected_ids,
        sectors=SECTORS,
        profile=profile,
        public_url=public_url,
    )


@bp.get("/ma-page-publique/qr.svg")
@admin_required
def qr_svg():
    db = get_db()
    profile = _public_profile_exists(db, g.company["id"])
    if not profile:
        abort(404)
    target = app_base_url() + url_for(
        "acquisition.public_profile", slug=profile["slug"], src="qr"
    )
    qr = segno.make(target, error="m")
    buffer = io.BytesIO()
    qr.save(buffer, kind="svg", scale=5, border=2)
    payload = buffer.getvalue()
    filename = f'qr-code-{profile["slug"]}.svg'
    return Response(
        payload,
        mimetype="image/svg+xml",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@bp.get("/ma-page-publique/qr")
@admin_required
def qr_svg_alias():
    return qr_svg()


# ---------------------------------------------------------------------------
# Site public : annuaire, page entreprise, demande et remerciement
# ---------------------------------------------------------------------------
@bp.get("/annuaire")
def annuaire():
    db = get_db()
    q = clean_line(request.args.get("q"), 100)
    sector = clean_line(
        request.args.get("secteur") or request.args.get("sector") or "", 40
    )
    if sector not in SECTORS:
        sector = ""
    page = parse_int(request.args.get("page"), 1, 100000) or 1

    clauses = ["pp.is_published = 1", "c.is_active = 1"]
    params: list = []
    if sector:
        clauses.append("pp.sector = ?")
        params.append(sector)
    if q:
        like = f"%{q}%"
        clauses.append(
            "(c.name LIKE ? OR pp.headline LIKE ? OR pp.description LIKE ? "
            "OR pp.city LIKE ? OR pp.sector LIKE ?)"
        )
        params.extend([like, like, like, like, like])
    where = "WHERE " + " AND ".join(clauses)

    total = int(
        db.execute(
            f"SELECT COUNT(*) FROM public_profiles pp "
            f"JOIN companies c ON c.id = pp.company_id {where}",
            params,
        ).fetchone()[0]
        or 0
    )
    pages = max(1, (total + PER_PAGE_DIRECTORY - 1) // PER_PAGE_DIRECTORY)
    page = min(page, pages)
    profiles = db.execute(
        f"""
        SELECT pp.*, c.name AS company_name
        FROM public_profiles pp
        JOIN companies c ON c.id = pp.company_id
        {where}
        ORDER BY c.name COLLATE NOCASE, pp.id
        LIMIT ? OFFSET ?
        """,
        [*params, PER_PAGE_DIRECTORY, (page - 1) * PER_PAGE_DIRECTORY],
    ).fetchall()
    return render_template(
        "public_site/annuaire.html",
        profiles=profiles,
        q=q,
        sector=sector,
        sectors=SECTORS,
        page=page,
        pages=pages,
        total=total,
    )


def _render_public_profile(profile, products, *, data=None, errors=None, source="web", status=200):
    sector_label = SECTORS.get(profile["sector"], "")
    whatsapp_raw = _profile_value(profile, "whatsapp")
    whatsapp_digits = normalize_whatsapp_phone(whatsapp_raw)
    company_initials = _company_initials(profile["company_name"])
    extra_items = _split_extra_items(_profile_value(profile, "public_extra_items"))
    extra_offer_cards, catalog_offer_cards = _build_public_offer_cards(profile, products)
    phone_tel = _phone_tel_href(_profile_value(profile, "phone"))
    meta_description = _public_meta_description(profile)
    intro_text = _public_intro_text(profile)
    website = str(_profile_value(profile, "website") or "")
    website_url = website if re.match(r"^https?://", website, re.I) else ""
    if whatsapp_digits:
        whatsapp_url = f"https://wa.me/{whatsapp_digits}"
        custom_whatsapp_url = build_whatsapp_url(
            whatsapp_raw,
            "Bonjour, je cherche un produit qui ne figure pas sur votre liste publique : ",
        )
    else:
        whatsapp_url = ""
        custom_whatsapp_url = ""
    response = render_template(
        "public_site/company.html",
        profile=profile,
        products=products,
        sector_label=sector_label,
        whatsapp_digits=whatsapp_digits,
        company_initials=company_initials,
        extra_items=extra_items,
        extra_offer_cards=extra_offer_cards,
        catalog_offer_cards=catalog_offer_cards,
        whatsapp_url=whatsapp_url,
        custom_whatsapp_url=custom_whatsapp_url,
        phone_tel=phone_tel,
        website_url=website_url,
        intro_text=intro_text,
        meta_description=meta_description,
        data=data or _client_form_defaults(),
        errors=errors or {},
        source=source,
    )
    if status == 200:
        return response
    return response, status


@bp.get("/entreprise/<slug>")
def public_profile(slug: str):
    db = get_db()
    profile = _load_public_profile(db, slug)
    products = _public_products(db, profile["company_id"])
    source = _clean_source(request.args.get("src") or request.args.get("source"))
    return _render_public_profile(profile, products, source=source)


def _notification_recipient(db, profile) -> str:
    """Destinataire unique : contact public valide, sinon e-mail principal de l'entreprise."""
    candidates = [
        profile["email"] or "",
        get_settings(db, company_id=profile["company_id"]).get("company_email", ""),
    ]
    for raw in candidates:
        recipient = clean_line(raw, MAX_PROFILE_EMAIL).strip().lower()
        if recipient and is_valid_email(recipient):
            return recipient
    return ""


def _build_request_notification(profile, request_id: int, data: dict, snapshots: list[dict]) -> tuple[str, str]:
    company_name = clean_line(profile["company_name"], 120) or "votre entreprise"
    subject = clean_line(
        f"Nouvelle demande de devis sur votre page publique — {company_name}", 180
    )
    lines = [
        "Bonjour,",
        "",
        "Une nouvelle demande de devis a été enregistrée sur votre page publique.",
        "",
        f"Prospect : {clean_line(data.get('name'), 120)}",
    ]
    company = clean_line(data.get("company"), 160)
    if company:
        lines.append(f"Entreprise : {company}")
    phone = clean_line(data.get("phone"), 40)
    if phone:
        lines.append(f"Téléphone : {phone}")
    email = clean_line(data.get("email"), 160)
    if email:
        lines.append(f"E-mail : {email}")
    city = clean_line(data.get("city"), 80)
    if city:
        lines.append(f"Ville : {city}")
    if snapshots:
        lines.append("")
        lines.append("Produits ou services demandés :")
        for item in snapshots:
            name = clean_line(item.get("name"), 240)
            unit = clean_line(item.get("unit"), 60)
            quantity = item.get("quantity")
            prefix = (
                f"{int(quantity)} × "
                if isinstance(quantity, int) and not isinstance(quantity, bool) and quantity > 0
                else ""
            )
            lines.append(f"- {prefix}{name}" + (f" ({unit})" if unit else ""))
    message = str(data.get("message") or "").strip()
    if message:
        lines.append("")
        lines.append("Message :")
        lines.append(message)
    lines.append("")
    link = app_base_url() + url_for(
        "acquisition.request_detail", request_id=request_id
    )
    lines.append(f"Consulter la demande dans Reglano : {link}")
    lines.append("")
    lines.append("Vous devrez vous connecter à votre compte Reglano pour la consulter.")
    return subject, "\n".join(lines)


def _notify_new_public_request(db, profile, request_id: int, data: dict, snapshots: list[dict]) -> None:
    try:
        recipient = _notification_recipient(db, profile)
        if not recipient:
            return
        subject, body = _build_request_notification(profile, request_id, data, snapshots)
        ok = send_email(recipient, subject, body)
        if not ok:
            current_app.logger.info(
                "Notification e-mail non envoyée pour la demande publique #%s.",
                request_id,
            )
    except Exception as exc:
        current_app.logger.warning(
            "Notification e-mail de la demande publique #%s non envoyée (%s).",
            request_id,
            type(exc).__name__,
        )


def _handle_public_request(slug: str):
    db = get_db()
    profile = _load_public_profile(db, slug, require_accept=True)
    products = _public_products(db, profile["company_id"])
    source = _clean_source(
        request.form.get("source")
        or request.form.get("src")
        or request.args.get("src")
    )

    # Pot de miel : un robot remplit ce champ caché, on ignore sa demande.
    if any(
        str(request.form.get(field) or "").strip() for field in HONEYPOT_FIELDS
    ):
        return redirect(
            url_for("acquisition.public_merci", slug=profile["slug"]), code=302
        )

    data, snapshots, errors = _parse_public_request(request.form, profile)
    if errors:
        if errors.get("quantities"):
            flash(errors["quantities"], "error")
        return _render_public_profile(
            profile, products, data=data, errors=errors, source=source
        )

    ip = client_ip()
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    recent = int(
        db.execute(
            "SELECT COUNT(*) FROM quote_requests WHERE ip = ? AND created_at >= ?",
            (ip, since),
        ).fetchone()[0]
        or 0
    )
    if recent >= PUBLIC_REQUESTS_PER_HOUR:
        errors["form"] = (
            "Trop de demandes envoyées récemment. Réessayez dans une heure."
        )
        return _render_public_profile(
            profile, products, data=data, errors=errors, source=source, status=429
        )

    now = _utc_now_text()
    first_product_id = snapshots[0]["product_id"] if snapshots else None
    request_items_json = [
        {
            "product_id": item["product_id"],
            "name": item["name"],
            "quantity": item["quantity"],
        }
        for item in snapshots
    ]
    requested_items_text = _format_requested_items_text(request_items_json)
    with db:
        cur = db.execute(
            """
            INSERT INTO quote_requests (
                company_id, product_id, name, company, email, phone, city, message,
                requested_items, requested_items_json, source, status, internal_note,
                ip, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', '', ?, ?, ?)
            """,
            (
                profile["company_id"], first_product_id, data["name"], data["company"],
                data["email"], data["phone"], data["city"], data["message"],
                requested_items_text,
                json.dumps(request_items_json, ensure_ascii=False),
                source, ip, now, now,
            ),
        )
        request_id = cur.lastrowid
        db.execute(
            """
            INSERT INTO activity_log (
                company_id, user_id, user_name, action, entity, entity_id, details, ip
            ) VALUES (?, NULL, 'Visiteur', 'creation', 'demande_devis', ?, ?, ?)
            """,
            (
                profile["company_id"], request_id,
                f"Nouvelle demande de devis #{request_id} depuis {SOURCE_LABELS.get(source, 'Formulaire web')}",
                ip,
            ),
        )
    _notify_new_public_request(db, profile, request_id, data, snapshots)
    return redirect(url_for("acquisition.public_merci", slug=profile["slug"]))


@bp.post("/entreprise/<slug>/demande")
def public_request(slug: str):
    return _handle_public_request(slug)


@bp.post("/entreprise/<slug>/demande-devis")
def public_request_alias(slug: str):
    return _handle_public_request(slug)


@bp.post("/entreprise/<slug>")
def public_request_root(slug: str):
    return _handle_public_request(slug)


@bp.get("/entreprise/<slug>/merci")
def public_merci(slug: str):
    db = get_db()
    profile = _load_public_profile(db, slug, require_accept=True)
    return render_template("public_site/merci.html", profile=profile)


# ---------------------------------------------------------------------------
# Boîte privée des demandes de devis
# ---------------------------------------------------------------------------
def _recent_request_contacts(db, cid: int):
    return db.execute(
        "SELECT id, email, phone FROM quote_requests "
        "WHERE company_id = ? ORDER BY id DESC LIMIT ?",
        (cid, DUPLICATE_SCAN_LIMIT),
    ).fetchall()


def _duplicate_ids_for_requests(recent_contacts, demandes) -> set[int]:
    email_counts: dict[str, int] = {}
    phone_counts: dict[str, int] = {}
    for row in recent_contacts:
        email_key, phone_key = _request_contact_keys(row["email"], row["phone"])
        if email_key:
            email_counts[email_key] = email_counts.get(email_key, 0) + 1
        if phone_key:
            phone_counts[phone_key] = phone_counts.get(phone_key, 0) + 1
    duplicate_ids: set[int] = set()
    for row in demandes:
        email_key, phone_key = _request_contact_keys(row["email"], row["phone"])
        if (email_key and email_counts.get(email_key, 0) > 1) or (
            phone_key and phone_counts.get(phone_key, 0) > 1
        ):
            duplicate_ids.add(int(row["id"]))
    return duplicate_ids


def _find_probable_duplicates(db, demande):
    cid = int(demande["company_id"])
    current_id = int(demande["id"])
    current_keys = _request_contact_keys(demande["email"], demande["phone"])
    if not current_keys[0] and not current_keys[1]:
        return [], 0
    rows = db.execute(
        "SELECT id, name, company, email, phone, created_at, status "
        "FROM quote_requests WHERE company_id = ? AND id != ? "
        "ORDER BY id DESC LIMIT ?",
        (cid, current_id, DUPLICATE_SCAN_LIMIT),
    ).fetchall()
    matches = [
        row
        for row in rows
        if _request_contacts_match(
            current_keys, _request_contact_keys(row["email"], row["phone"])
        )
    ]
    return matches[:DUPLICATE_DETAIL_LIMIT], len(matches)


@bp.get("/demandes-devis")
@login_required
def requests_list():
    db = get_db()
    cid = g.company["id"]
    q = clean_line(request.args.get("q"), 100)
    status = clean_line(request.args.get("status"), 30)
    if status not in REQUEST_STATUS_LABELS:
        status = ""
    page = parse_int(request.args.get("page"), 1, 100000) or 1

    clauses = ["company_id = ?"]
    params: list = [cid]
    if status:
        clauses.append("status = ?")
        params.append(status)
    if q:
        like = f"%{q}%"
        clauses.append(
            "(name LIKE ? OR company LIKE ? OR email LIKE ? OR phone LIKE ? "
            "OR message LIKE ? OR city LIKE ?)"
        )
        params.extend([like, like, like, like, like, like])
    where = "WHERE " + " AND ".join(clauses)

    total = int(
        db.execute(
            f"SELECT COUNT(*) FROM quote_requests {where}", params
        ).fetchone()[0]
        or 0
    )
    pages = max(1, (total + PER_PAGE_INBOX - 1) // PER_PAGE_INBOX)
    page = min(page, pages)

    detail_clauses = [clause.replace("company_id", "qr.company_id", 1) for clause in clauses]
    detail_clauses = [
        clause.replace("status", "qr.status")
        .replace("name LIKE", "qr.name LIKE")
        .replace("company LIKE", "qr.company LIKE")
        .replace("email LIKE", "qr.email LIKE")
        .replace("phone LIKE", "qr.phone LIKE")
        .replace("message LIKE", "qr.message LIKE")
        .replace("city LIKE", "qr.city LIKE")
        for clause in detail_clauses
    ]
    detail_where = "WHERE " + " AND ".join(detail_clauses)
    demandes = db.execute(
        f"""
        SELECT qr.*, q.number AS quote_number
        FROM quote_requests qr
        LEFT JOIN quotes q ON q.id = qr.quote_id AND q.company_id = qr.company_id
        {detail_where}
        ORDER BY qr.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, PER_PAGE_INBOX, (page - 1) * PER_PAGE_INBOX],
    ).fetchall()
    recent_contacts = _recent_request_contacts(db, cid)
    duplicate_ids = _duplicate_ids_for_requests(recent_contacts, demandes)
    return render_template(
        "acquisition/demandes.html",
        demandes=demandes,
        duplicate_ids=duplicate_ids,
        q=q,
        status=status,
        status_labels=REQUEST_STATUS_LABELS,
        source_labels=SOURCE_LABELS,
        page=page,
        pages=pages,
        total=total,
    )


def _load_request_scoped(db, request_id: int):
    cid = g.company["id"]
    row = db.execute(
        """
        SELECT qr.*, q.number AS quote_number, c.name AS client_name
        FROM quote_requests qr
        LEFT JOIN quotes q ON q.id = qr.quote_id AND q.company_id = qr.company_id
        LEFT JOIN clients c ON c.id = qr.client_id AND c.company_id = qr.company_id
        WHERE qr.id = ? AND qr.company_id = ?
        """,
        (request_id, cid),
    ).fetchone()
    if not row:
        abort(404)
    return row


@bp.get("/demandes-devis/<int:request_id>")
@login_required
def request_detail(request_id: int):
    db = get_db()
    demande = _load_request_scoped(db, request_id)
    items = _parse_requested_items(demande["requested_items"])
    request_items = get_request_items_list(demande)
    duplicate_requests, duplicate_count = _find_probable_duplicates(db, demande)
    return render_template(
        "acquisition/demande.html",
        demande=demande,
        items=items,
        request_items=request_items,
        duplicate_requests=duplicate_requests,
        duplicate_count=duplicate_count,
        status_labels=REQUEST_STATUS_LABELS,
        source_labels=SOURCE_LABELS,
        can_write=(g.user.get("role") in ("admin", "agent", "manager")),
    )


def _change_request_status(request_id: int):
    db = get_db()
    cid = g.company["id"]
    demande = _load_request_scoped(db, request_id)
    raw = request.form.get("status")
    if raw is None:
        raw = request.form.get("statut")
    new_status = clean_line(raw, 30)
    if new_status not in REQUEST_STATUS_LABELS:
        flash("Statut de demande invalide.", "error")
        return redirect(url_for("acquisition.request_detail", request_id=request_id))
    with db:
        db.execute(
            "UPDATE quote_requests SET status = ?, updated_at = ? "
            "WHERE id = ? AND company_id = ?",
            (new_status, _utc_now_text(), demande["id"], cid),
        )
        log_activity(
            db,
            "changement_statut",
            "demande_devis",
            demande["id"],
            f"Demande #{demande['id']} : statut {REQUEST_STATUS_LABELS[new_status]}",
        )
    flash("Statut de la demande mis à jour.", "success")
    return redirect(url_for("acquisition.request_detail", request_id=request_id))


@bp.post("/demandes-devis/<int:request_id>/statut")
@commercial_write_required
def request_status(request_id: int):
    return _change_request_status(request_id)


@bp.post("/demandes-devis/<int:request_id>/status")
@commercial_write_required
def request_status_alias(request_id: int):
    return _change_request_status(request_id)


def _update_request_note(request_id: int):
    db = get_db()
    cid = g.company["id"]
    demande = _load_request_scoped(db, request_id)
    raw = request.form.get("internal_note")
    if raw is None:
        raw = request.form.get("note")
    raw = str(raw if raw is not None else "")
    if len(raw.strip()) > 2000:
        flash("La note interne ne doit pas dépasser 2 000 caractères.", "error")
        return redirect(url_for("acquisition.request_detail", request_id=request_id))
    note = clean_text(raw, 2000)
    with db:
        db.execute(
            "UPDATE quote_requests SET internal_note = ?, updated_at = ? "
            "WHERE id = ? AND company_id = ?",
            (note, _utc_now_text(), demande["id"], cid),
        )
        log_activity(
            db,
            "modification",
            "demande_devis",
            demande["id"],
            f"Note interne mise à jour pour la demande #{demande['id']}",
        )
    flash("Note interne enregistrée.", "success")
    return redirect(url_for("acquisition.request_detail", request_id=request_id))


@bp.post("/demandes-devis/<int:request_id>/note")
@commercial_write_required
def request_note(request_id: int):
    return _update_request_note(request_id)


@bp.post("/demandes-devis/<int:request_id>/notes")
@commercial_write_required
def request_note_alias(request_id: int):
    return _update_request_note(request_id)


def _prepare_quote_default_lines(db, demande, request_items: list[dict], base_code: str) -> list[dict]:
    cid = int(demande["company_id"])
    lines: list[dict] = []
    for item in request_items[:MAX_PREPARED_QUOTE_LINES]:
        product = None
        product_id = item.get("product_id")
        if product_id:
            product = db.execute(
                "SELECT id, name, price FROM products WHERE id = ? AND company_id = ?",
                (product_id, cid),
            ).fetchone()
        if product:
            lines.append(
                {
                    "product_id": str(product["id"]),
                    "description": clean_line(product["name"], 240),
                    "quantity": str(item["quantity"]),
                    "unit_price": amount_input_value(product["price"], base_code),
                }
            )
        else:
            lines.append(
                {
                    "product_id": "",
                    "description": clean_line(item["name"], 240),
                    "quantity": str(item["quantity"]),
                    "unit_price": "",
                }
            )
    return lines


def _parse_prepared_quote_lines(form, db, cid: int, decimals: int, default_lines=None):
    descriptions = form.getlist("description") or form.getlist("line_description")
    quantities = form.getlist("quantity") or form.getlist("line_quantity")
    unit_prices = form.getlist("unit_price") or form.getlist("line_unit_price")
    product_ids = form.getlist("product_id") or form.getlist("line_product_id")
    product_field_sent = bool(product_ids)
    row_count = max(len(descriptions), len(quantities), len(unit_prices), len(product_ids))
    display_lines: list[dict] = []
    items: list[dict] = []
    line_errors: list[str] = []
    if row_count > MAX_PREPARED_QUOTE_LINES:
        line_errors.append(f"Trop de lignes (maximum {MAX_PREPARED_QUOTE_LINES}).")
    for index in range(min(row_count, MAX_PREPARED_QUOTE_LINES)):
        raw_desc = descriptions[index] if index < len(descriptions) else ""
        raw_qty = quantities[index] if index < len(quantities) else ""
        raw_price = unit_prices[index] if index < len(unit_prices) else ""
        if product_field_sent:
            raw_product = product_ids[index] if index < len(product_ids) else ""
        elif default_lines and index < len(default_lines):
            raw_product = default_lines[index].get("product_id", "")
        else:
            raw_product = ""
        desc_clean = clean_line(raw_desc, 240)
        qty_clean = clean_line(raw_qty, 20)
        price_clean = clean_line(raw_price, 30)
        product_id = None
        product_id_text = ""
        if str(raw_product).strip():
            parsed_pid = parse_int(raw_product, 1)
            if parsed_pid:
                product_row = db.execute(
                    "SELECT id FROM products WHERE id = ? AND company_id = ?",
                    (parsed_pid, cid),
                ).fetchone()
                if product_row:
                    product_id = int(product_row["id"])
                    product_id_text = str(product_id)
        display_lines.append(
            {
                "product_id": product_id_text,
                "description": desc_clean,
                "quantity": qty_clean,
                "unit_price": price_clean,
            }
        )
        if not desc_clean and not qty_clean and not price_clean and not product_id:
            continue
        line_valid = True
        if not desc_clean:
            line_errors.append(
                f"Ligne {index + 1} : La désignation de la ligne est obligatoire."
            )
            line_valid = False
        quantity = parse_int(raw_qty, 1, 1_000_000)
        if quantity is None:
            line_errors.append(f"Ligne {index + 1} : Quantité invalide (entier positif).")
            line_valid = False
        unit_price = parse_amount(raw_price, decimals)
        if unit_price is None:
            line_errors.append(f"Ligne {index + 1} : Prix unitaire invalide.")
            line_valid = False
        if line_valid:
            items.append(
                {
                    "product_id": product_id,
                    "description": desc_clean,
                    "quantity": quantity,
                    "unit_price_minor": unit_price,
                    "line_total": quantity * unit_price,
                }
            )
    if not items and not line_errors:
        line_errors.append("Ajoutez au moins une ligne valide au devis.")
    return display_lines, items, line_errors


def _prepare_quote_defaults(db, demande, *, request_items=None, base_code=None) -> dict:
    cid = g.company["id"]
    if base_code is None:
        base_code = active_currency_code()
    settings = get_settings(db)
    if request_items is None:
        request_items = get_request_items_list(demande)
    items = _parse_requested_items(demande["requested_items"])
    first = items[0] if items else None
    description = ""
    unit_price = ""
    if first:
        # Le devis reprend l'instantané vu par le prospect à la demande.
        description = clean_line(first.get("name") or "", 240)
        unit_price = amount_input_value(first.get("price") or 0, base_code)
    elif demande["product_id"]:
        product = db.execute(
            "SELECT id, name, price FROM products WHERE id = ? AND company_id = ?",
            (demande["product_id"], cid),
        ).fetchone()
        if product:
            description = clean_line(product["name"], 240)
            unit_price = amount_input_value(product["price"], base_code)
    if not description:
        description = clean_line(
            (demande["message"] or "").splitlines()[0] if demande["message"] else "",
            240,
        )
    default_rate = settings.get("default_tax_rate", "18")
    defaults = {
        "client_id": "",
        "new_client_name": demande["name"] or "",
        "new_client_company": demande["company"] or "",
        "new_client_email": demande["email"] or "",
        "new_client_phone": demande["phone"] or "",
        "new_client_city": demande["city"] or "",
        "description": description,
        "quantity": "1",
        "unit_price": unit_price,
        "tax_rate": default_rate,
        "notes": demande["message"] or "",
    }
    if request_items:
        defaults["lines"] = _prepare_quote_default_lines(
            db, demande, request_items, base_code
        )
    return defaults


@bp.route("/demandes-devis/<int:request_id>/preparer", methods=["GET", "POST"])
@commercial_write_required
def request_prepare_quote(request_id: int):
    db = get_db()
    cid = g.company["id"]
    demande = _load_request_scoped(db, request_id)
    if demande["quote_id"]:
        flash("Un devis a déjà été préparé pour cette demande.", "warning")
        return redirect(url_for("acquisition.request_detail", request_id=request_id))

    base_code = active_currency_code()
    decimals = currency_decimals(base_code)
    settings = get_settings(db)
    default_rate = parse_tax_rate(settings.get("default_tax_rate", "18"))
    if default_rate is None:
        default_rate = 18.0
    clients = db.execute(
        "SELECT id, name, company FROM clients WHERE company_id = ? "
        "ORDER BY name COLLATE NOCASE",
        (cid,),
    ).fetchall()

    request_items = get_request_items_list(demande)
    multi_line = bool(request_items[:MAX_PREPARED_QUOTE_LINES])
    data = _prepare_quote_defaults(
        db, demande, request_items=request_items, base_code=base_code
    )
    errors: dict = {}

    if request.method == "POST":
        defaults = data

        def posted(field, max_len, *, multiline=False, lower=False):
            if field not in request.form:
                return defaults.get(field, "")
            value = request.form.get(field)
            cleaned = (
                clean_text(value, max_len)
                if multiline
                else clean_line(value, max_len)
            )
            return cleaned.lower() if lower else cleaned

        data = {
            "client_id": clean_line(request.form.get("client_id"), 20),
            "new_client_name": posted("new_client_name", 120),
            "new_client_company": posted("new_client_company", 160),
            "new_client_email": posted("new_client_email", 160, lower=True),
            "new_client_phone": posted("new_client_phone", 40),
            "new_client_city": posted("new_client_city", 80),
            "tax_rate": clean_line(request.form.get("tax_rate"), 10)
            if "tax_rate" in request.form
            else "",
            "notes": posted("notes", 1000, multiline=True),
        }
        if multi_line:
            default_lines = defaults.get("lines", [])
            display_lines, items_to_create, line_errors = _parse_prepared_quote_lines(
                request.form, db, cid, decimals, default_lines=default_lines
            )
            data["lines"] = display_lines or default_lines
            data["description"] = ""
            data["quantity"] = ""
            data["unit_price"] = ""
            if line_errors:
                errors["items"] = " ".join(line_errors[:8])
        else:
            data["description"] = posted("description", 240)
            data["quantity"] = clean_line(request.form.get("quantity"), 20) if "quantity" in request.form else "1"
            data["unit_price"] = posted("unit_price", 30)
            items_to_create = []

        existing_client_id = None
        if data["client_id"]:
            parsed_client = parse_int(data["client_id"], 1)
            if not parsed_client:
                errors["client_id"] = "Client invalide."
            else:
                client_row = db.execute(
                    "SELECT id FROM clients WHERE id = ? AND company_id = ?",
                    (parsed_client, cid),
                ).fetchone()
                if not client_row:
                    errors["client_id"] = "Client introuvable."
                else:
                    existing_client_id = int(client_row["id"])
        else:
            if not data["new_client_name"]:
                errors["new_client_name"] = "Le nom du client est obligatoire."
            if data["new_client_email"] and not is_valid_email(data["new_client_email"]):
                errors["new_client_email"] = "Adresse e-mail invalide."

        if not multi_line:
            if not data["description"]:
                errors["description"] = "La désignation de la ligne est obligatoire."
            quantity = parse_int(data["quantity"], 1, 1_000_000)
            if quantity is None:
                errors["quantity"] = "Quantité invalide (entier positif)."
            unit_price = parse_amount(data["unit_price"], decimals)
            if unit_price is None:
                errors["unit_price"] = "Prix unitaire invalide."
        if data["tax_rate"] == "":
            tax_rate = default_rate
        else:
            parsed_rate = parse_tax_rate(data["tax_rate"])
            if parsed_rate is None:
                errors["tax_rate"] = "Taux de TVA invalide (entre 0 et 100)."
                tax_rate = default_rate
            else:
                tax_rate = parsed_rate

        if not errors:
            if not multi_line:
                items_snapshot = _parse_requested_items(demande["requested_items"])
                first_snapshot = items_snapshot[0] if items_snapshot else None
                linked_product_id = None
                if first_snapshot and first_snapshot.get("product_id"):
                    product_row = db.execute(
                        "SELECT id FROM products WHERE id = ? AND company_id = ?",
                        (first_snapshot["product_id"], cid),
                    ).fetchone()
                    if product_row:
                        linked_product_id = int(product_row["id"])
                line_total = int(quantity) * int(unit_price)
                items_to_create = [
                    {
                        "product_id": linked_product_id,
                        "description": data["description"],
                        "quantity": int(quantity),
                        "unit_price_minor": int(unit_price),
                        "line_total": line_total,
                    }
                ]
            try:
                with db:
                    claimed = db.execute(
                        "UPDATE quote_requests SET status = 'quote_preparing', updated_at = ? "
                        "WHERE id = ? AND company_id = ? AND quote_id IS NULL",
                        (_utc_now_text(), request_id, cid),
                    )
                    if claimed.rowcount != 1:
                        raise _AlreadyPrepared()

                    if existing_client_id is not None:
                        final_client_id = existing_client_id
                    else:
                        cur = db.execute(
                            "INSERT INTO clients (company_id, name, company, email, phone, city, notes) "
                            "VALUES (?, ?, ?, ?, ?, ?, '')",
                            (
                                cid, data["new_client_name"], data["new_client_company"],
                                data["new_client_email"], data["new_client_phone"],
                                data["new_client_city"],
                            ),
                        )
                        final_client_id = cur.lastrowid
                        log_activity(
                            db,
                            "creation",
                            "client",
                            final_client_id,
                            f"Client {data['new_client_name']} créé depuis la demande #{request_id}",
                        )

                    quote_id, number, _totals = create_draft_quote(
                        db,
                        cid,
                        client_id=final_client_id,
                        issue_date=today_iso(),
                        notes=data["notes"],
                        items=items_to_create,
                        tax_rate=tax_rate,
                        currency_code=base_code,
                        exchange_rate=1.0,
                        created_by=g.user["id"],
                    )
                    linked = db.execute(
                        "UPDATE quote_requests SET quote_id = ?, client_id = ?, status = 'quote_preparing', "
                        "updated_at = ? WHERE id = ? AND company_id = ? AND quote_id IS NULL",
                        (quote_id, final_client_id, _utc_now_text(), request_id, cid),
                    )
                    if linked.rowcount != 1:
                        raise _AlreadyPrepared()
                    log_activity(
                        db,
                        "creation",
                        "devis",
                        quote_id,
                        f"Devis {number} créé depuis la demande #{request_id} (brouillon)",
                    )
                    log_activity(
                        db,
                        "preparation",
                        "demande_devis",
                        request_id,
                        f"Devis {number} préparé pour la demande #{request_id}",
                    )
            except _AlreadyPrepared:
                flash("Un devis a déjà été préparé pour cette demande.", "error")
                return redirect(url_for("acquisition.request_detail", request_id=request_id))
            except Exception:
                current_app.logger.exception(
                    "Préparation du devis pour la demande %s échouée", request_id
                )
                flash("La préparation du devis a échoué. Aucune donnée n'a été modifiée.", "error")
                return redirect(url_for("acquisition.request_detail", request_id=request_id))

            flash(f"Devis {number} créé en brouillon.", "success")
            return redirect(url_for("quotes.detail", quote_id=quote_id))

        flash("Corrigez les erreurs du formulaire.", "error")

    return render_template(
        "acquisition/preparer_devis.html",
        demande=demande,
        data=data,
        errors=errors,
        clients=clients,
        base_code=base_code,
        base_decimals=decimals,
        multi_line=multi_line,
        status_labels=REQUEST_STATUS_LABELS,
        source_labels=SOURCE_LABELS,
    )


@bp.route("/demandes-devis/<int:request_id>/preparer-devis", methods=["GET", "POST"])
@commercial_write_required
def request_prepare_quote_alias(request_id: int):
    return request_prepare_quote(request_id)
