"""Résolution de l'entreprise active, adhésions et création d'espaces SaaS."""
from __future__ import annotations

import re
import unicodedata

from .billing import DEFAULT_TRIAL_PLAN, TRIAL_DAYS, ensure_subscription, subscription_state
from .currency import CURRENCIES, DEFAULT_CURRENCY
from .utils import DEFAULT_SETTINGS


def slugify(value: str) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:50] or "entreprise"


def unique_company_slug(db, name: str) -> str:
    base = slugify(name)
    candidate = base
    suffix = 2
    while db.execute("SELECT 1 FROM companies WHERE slug = ?", (candidate,)).fetchone():
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def create_company_for_user(
    db,
    user_id: int,
    name: str,
    base_currency: str = DEFAULT_CURRENCY,
    country: str = "",
    legal_form: str = "",
    plan_code: str = DEFAULT_TRIAL_PLAN,
    trial_days: int = TRIAL_DAYS,
) -> int:
    currency = str(base_currency or DEFAULT_CURRENCY).upper()
    if currency not in CURRENCIES:
        currency = DEFAULT_CURRENCY
    slug = unique_company_slug(db, name)
    cur = db.execute(
        "INSERT INTO companies (name, slug, legal_form, base_currency, country, owner_user_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (name, slug, legal_form, currency, country, user_id),
    )
    company_id = cur.lastrowid
    db.execute(
        "INSERT INTO memberships (company_id, user_id, role, is_active) VALUES (?, ?, 'admin', 1)",
        (company_id, user_id),
    )
    defaults = {
        "company_name": name,
        "company_legal_form": legal_form,
        "company_country": country,
    }
    for key, value in defaults.items():
        db.execute(
            "INSERT INTO settings (company_id, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT(company_id, key) DO UPDATE SET value = excluded.value",
            (company_id, key, str(value or DEFAULT_SETTINGS.get(key, ""))),
        )
    db.execute(
        "INSERT INTO company_currencies (company_id, currency_code, rate_to_base) VALUES (?, ?, 1) "
        "ON CONFLICT(company_id, currency_code) DO NOTHING",
        (company_id, currency),
    )
    ensure_subscription(db, company_id, plan_code, trial_days)
    db.execute("UPDATE users SET last_company_id = ? WHERE id = ?", (company_id, user_id))
    return company_id


def active_company_for_user(db, user_id: int, preferred_company_id=None) -> dict | None:
    sql = """
        SELECT c.*, m.id AS membership_id, m.role AS membership_role
        FROM memberships m
        JOIN companies c ON c.id = m.company_id
        WHERE m.user_id = ? AND m.is_active = 1 AND c.is_active = 1
    """
    row = None
    if preferred_company_id:
        try:
            row = db.execute(sql + " AND c.id = ?", (user_id, int(preferred_company_id))).fetchone()
        except (TypeError, ValueError):
            row = None
    if not row:
        last = db.execute("SELECT last_company_id FROM users WHERE id = ?", (user_id,)).fetchone()
        if last and last["last_company_id"]:
            row = db.execute(sql + " AND c.id = ?", (user_id, last["last_company_id"])).fetchone()
    if not row:
        row = db.execute(sql + " ORDER BY m.id LIMIT 1", (user_id,)).fetchone()
    if not row:
        return None
    company = dict(row)
    company["role"] = company.get("membership_role") or "agent"
    return company


def user_companies(db, user_id: int) -> list[dict]:
    rows = db.execute(
        """
        SELECT c.*, m.role AS membership_role,
               s.status AS subscription_status, s.plan_code, p.name AS plan_name,
               s.trial_ends_at, s.current_period_end
        FROM memberships m
        JOIN companies c ON c.id = m.company_id
        LEFT JOIN subscriptions s ON s.company_id = c.id
        LEFT JOIN plans p ON p.code = s.plan_code
        WHERE m.user_id = ? AND m.is_active = 1
        ORDER BY c.name COLLATE NOCASE
        """,
        (user_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def membership_for(db, company_id: int, user_id: int):
    return db.execute(
        "SELECT * FROM memberships WHERE company_id = ? AND user_id = ? AND is_active = 1",
        (company_id, user_id),
    ).fetchone()


def company_users(db, company_id: int) -> list:
    return db.execute(
        """
        SELECT u.id, u.name, u.email, m.role AS role,
               CASE WHEN m.is_active = 1 AND u.is_active = 1 THEN 1 ELSE 0 END AS is_active,
               u.created_at, u.last_login
        FROM memberships m JOIN users u ON u.id = m.user_id
        WHERE m.company_id = ?
        ORDER BY (m.is_active = 1 AND u.is_active = 1) DESC, (m.role = 'admin') DESC, u.name COLLATE NOCASE
        """,
        (company_id,),
    ).fetchall()


def company_state(db, company_id: int) -> dict:
    return subscription_state(db, company_id)
