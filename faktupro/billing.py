"""Abonnements SaaS, formules, quotas et passerelles de paiement."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import urllib.error
import urllib.request
from datetime import date, timedelta

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, url_for

bp = Blueprint("billing", __name__, url_prefix="/abonnement")

DEFAULT_TRIAL_PLAN = "professional"
TRIAL_DAYS = 14

PLANS = {
    "starter": {
        "name": "Essentiel",
        "description": "Pour les indépendants et petites structures qui démarrent.",
        "price_monthly": 4500,
        "price_yearly": 45000,
        "max_users": 3,
        "max_clients": 100,
        "max_products": 100,
        "max_invoices_month": 100,
        "multi_currency": 0,
        "advanced_reports": 0,
        "exports": 0,
        "support_level": "email",
        "sort_order": 1,
    },
    "professional": {
        "name": "Pro / Commerce",
        "description": "Pour les PME en croissance avec une équipe et plusieurs devises.",
        "price_monthly": 9500,
        "price_yearly": 95000,
        "max_users": 10,
        "max_clients": 1000,
        "max_products": 1000,
        "max_invoices_month": None,
        "multi_currency": 1,
        "advanced_reports": 1,
        "exports": 1,
        "support_level": "priority",
        "sort_order": 2,
    },
    "business": {
        "name": "Entreprise",
        "description": "Pour les entreprises établies : volumes illimités et support dédié.",
        "price_monthly": 19000,
        "price_yearly": 190000,
        "max_users": None,
        "max_clients": None,
        "max_products": None,
        "max_invoices_month": None,
        "multi_currency": 1,
        "advanced_reports": 1,
        "exports": 1,
        "support_level": "dedicated",
        "sort_order": 3,
    },
}

STATUS_LABELS = {
    "trialing": "Essai gratuit",
    "active": "Active",
    "past_due": "Paiement en retard",
    "suspended": "Suspendue",
    "cancelled": "Annulée",
}

CYCLE_LABELS = {"monthly": "Mensuel", "yearly": "Annuel"}

SUPPORT_LABELS = {"email": "E-mail", "priority": "Prioritaire", "dedicated": "Dédié"}


def seed_plans(conn) -> None:
    for code, plan in PLANS.items():
        conn.execute(
            """
            INSERT INTO plans (code, name, description, price_monthly, price_yearly,
                               max_users, max_clients, max_products, max_invoices_month,
                               multi_currency, advanced_reports, exports, support_level, sort_order)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = excluded.name,
                description = excluded.description,
                price_monthly = excluded.price_monthly,
                price_yearly = excluded.price_yearly,
                max_users = excluded.max_users,
                max_clients = excluded.max_clients,
                max_products = excluded.max_products,
                max_invoices_month = excluded.max_invoices_month,
                multi_currency = excluded.multi_currency,
                advanced_reports = excluded.advanced_reports,
                exports = excluded.exports,
                support_level = excluded.support_level,
                sort_order = excluded.sort_order
            """,
            (
                code, plan["name"], plan["description"], plan["price_monthly"], plan["price_yearly"],
                plan["max_users"], plan["max_clients"], plan["max_products"], plan["max_invoices_month"],
                plan["multi_currency"], plan["advanced_reports"], plan["exports"],
                plan["support_level"], plan["sort_order"],
            ),
        )


def list_plans(db) -> list[dict]:
    rows = db.execute("SELECT * FROM plans WHERE is_active = 1 ORDER BY sort_order, price_monthly").fetchall()
    return [dict(row) for row in rows]


def get_plan(db, code: str) -> dict | None:
    row = db.execute("SELECT * FROM plans WHERE code = ?", (str(code or ""),)).fetchone()
    if row:
        return dict(row)
    return None


def ensure_subscription(db, company_id: int, plan_code: str = DEFAULT_TRIAL_PLAN, trial_days: int = TRIAL_DAYS) -> None:
    existing = db.execute("SELECT id FROM subscriptions WHERE company_id = ?", (company_id,)).fetchone()
    if existing:
        return
    today = date.today()
    trial_end = (today + timedelta(days=trial_days)).isoformat()
    db.execute(
        """
        INSERT INTO subscriptions (company_id, plan_code, status, billing_cycle,
                                   trial_ends_at, current_period_start, current_period_end)
        VALUES (?, ?, 'trialing', 'monthly', ?, ?, ?)
        """,
        (company_id, plan_code, trial_end, today.isoformat(), trial_end),
    )


def get_subscription(db, company_id: int) -> dict | None:
    row = db.execute(
        """
        SELECT s.*, p.name AS plan_name, p.description AS plan_description,
               p.price_monthly, p.price_yearly, p.max_users, p.max_clients, p.max_products,
               p.max_invoices_month, p.multi_currency, p.advanced_reports, p.exports,
               p.support_level, p.sort_order
        FROM subscriptions s JOIN plans p ON p.code = s.plan_code
        WHERE s.company_id = ?
        """,
        (company_id,),
    ).fetchone()
    if not row:
        return None
    return dict(row)


def subscription_state(db, company_id: int) -> dict:
    sub = get_subscription(db, company_id)
    if not sub:
        return {
            "subscription": None,
            "plan": None,
            "status": "none",
            "status_label": "Aucun abonnement",
            "access_allowed": False,
            "expired": True,
            "days_left": 0,
            "warning": "Aucun abonnement actif.",
        }
    today = date.today()
    status = sub["status"]
    days_left = None
    expired = False
    if status == "trialing" and sub.get("trial_ends_at"):
        try:
            end = date.fromisoformat(str(sub["trial_ends_at"])[:10])
            days_left = (end - today).days
            expired = days_left < 0
        except ValueError:
            expired = True
    elif status == "active" and sub.get("current_period_end"):
        try:
            end = date.fromisoformat(str(sub["current_period_end"])[:10])
            days_left = (end - today).days
            if days_left < 0:
                expired = True
        except ValueError:
            pass
    access_allowed = status in ("trialing", "active", "past_due") and not expired
    warning = ""
    if expired:
        warning = "Votre période d'essai ou votre abonnement est arrivé à échéance."
    elif status == "trialing" and days_left is not None and days_left <= 3:
        warning = f"Votre essai gratuit se termine dans {days_left} jour(s)."
    elif status == "past_due":
        warning = "Un paiement est en retard : régularisez votre abonnement pour éviter la suspension."
    elif status in ("suspended", "cancelled"):
        warning = "Cet abonnement est inactif."
    return {
        "subscription": sub,
        "plan": sub,
        "status": status,
        "status_label": STATUS_LABELS.get(status, status),
        "access_allowed": access_allowed,
        "expired": expired,
        "days_left": days_left,
        "warning": warning,
    }


def usage_counts(db, company_id: int) -> dict:
    month = date.today().isoformat()[:7]
    return {
        "users": db.execute(
            "SELECT COUNT(*) FROM memberships WHERE company_id = ? AND is_active = 1", (company_id,)
        ).fetchone()[0],
        "clients": db.execute("SELECT COUNT(*) FROM clients WHERE company_id = ?", (company_id,)).fetchone()[0],
        "products": db.execute("SELECT COUNT(*) FROM products WHERE company_id = ?", (company_id,)).fetchone()[0],
        "invoices_month": db.execute(
            "SELECT COUNT(*) FROM invoices WHERE company_id = ? AND substr(created_at, 1, 7) = ?",
            (company_id, month),
        ).fetchone()[0],
    }


def quota_problem(db, company_id: int, resource: str, adding: int = 1) -> str | None:
    state = subscription_state(db, company_id)
    plan = state.get("plan")
    if not plan:
        return "Aucun abonnement actif pour cette entreprise."
    if not state.get("access_allowed"):
        return "Votre abonnement est inactif ou expiré. Choisissez une formule pour continuer."
    usage = usage_counts(db, company_id)
    plan_name = plan["plan_name"]
    pro_name = PLANS["professional"]["name"]
    business_name = PLANS["business"]["name"]
    if resource == "multi_currency" and not plan["multi_currency"]:
        return f"La formule {plan_name} ne permet pas les factures multidevises. Passez à {pro_name} ou {business_name}."
    if resource == "exports" and not plan["exports"]:
        return f"Les exports CSV sont réservés aux formules {pro_name} et {business_name} (formule actuelle : {plan_name})."
    if resource == "advanced_reports" and not plan["advanced_reports"]:
        return f"Les rapports avancés sont réservés aux formules {pro_name} et {business_name} (formule actuelle : {plan_name})."
    limits = {
        "users": (plan.get("max_users"), usage["users"], "utilisateur"),
        "clients": (plan.get("max_clients"), usage["clients"], "client"),
        "products": (plan.get("max_products"), usage["products"], "produit"),
        "invoices_month": (plan.get("max_invoices_month"), usage["invoices_month"], "facture ce mois-ci"),
    }
    if resource in limits:
        limit, current, label = limits[resource]
        if limit is not None and current + adding > int(limit):
            return (
                f"Limite de la formule {plan_name} atteinte : {current}/{limit} {label}. "
                "Passez à une formule supérieure pour continuer."
            )
    return None


def set_subscription_period(db, company_id: int, plan_code: str, billing_cycle: str = "monthly", days: int | None = None) -> None:
    today = date.today()
    if billing_cycle not in ("monthly", "yearly"):
        billing_cycle = "monthly"
    period_days = days if days is not None else (365 if billing_cycle == "yearly" else 30)
    period_end = (today + timedelta(days=period_days)).isoformat()
    ensure_subscription(db, company_id, plan_code)
    db.execute(
        """
        UPDATE subscriptions
        SET plan_code = ?, status = 'active', billing_cycle = ?, trial_ends_at = NULL,
            current_period_start = ?, current_period_end = ?, cancel_at_period_end = 0,
            updated_at = datetime('now')
        WHERE company_id = ?
        """,
        (plan_code, billing_cycle, today.isoformat(), period_end, company_id),
    )


def extend_trial(db, company_id: int, days: int = TRIAL_DAYS, plan_code: str | None = None) -> None:
    today = date.today()
    end = (today + timedelta(days=max(1, int(days)))).isoformat()
    sub = get_subscription(db, company_id)
    if not sub:
        ensure_subscription(db, company_id, plan_code or DEFAULT_TRIAL_PLAN, days)
        return
    db.execute(
        """
        UPDATE subscriptions
        SET status = 'trialing', plan_code = COALESCE(?, plan_code), trial_ends_at = ?,
            current_period_start = ?, current_period_end = ?, cancel_at_period_end = 0,
            updated_at = datetime('now')
        WHERE company_id = ?
        """,
        (plan_code, end, today.isoformat(), end, company_id),
    )


def suspend_subscription(db, company_id: int) -> None:
    db.execute(
        "UPDATE subscriptions SET status = 'suspended', updated_at = datetime('now') WHERE company_id = ?",
        (company_id,),
    )


def resume_subscription(db, company_id: int) -> None:
    sub = get_subscription(db, company_id)
    if not sub:
        return
    if sub["status"] in ("suspended", "cancelled"):
        set_subscription_period(db, company_id, sub["plan_code"], sub.get("billing_cycle") or "monthly")


def cancel_subscription(db, company_id: int) -> None:
    db.execute(
        "UPDATE subscriptions SET cancel_at_period_end = 1, updated_at = datetime('now') WHERE company_id = ?",
        (company_id,),
    )


def resume_cancellation(db, company_id: int) -> None:
    db.execute(
        "UPDATE subscriptions SET cancel_at_period_end = 0, updated_at = datetime('now') WHERE company_id = ?",
        (company_id,),
    )


def plan_price(plan: dict, billing_cycle: str) -> int:
    return int(plan["price_yearly"] if billing_cycle == "yearly" else plan["price_monthly"])


def _reference() -> str:
    return f"FP-{date.today().strftime('%Y%m%d')}-{secrets.token_hex(4).upper()}"


def create_transaction(db, company_id: int, plan: dict, billing_cycle: str, provider: str = "manual") -> dict:
    ref = _reference()
    amount = plan_price(plan, billing_cycle)
    sub = get_subscription(db, company_id)
    cur = db.execute(
        """
        INSERT INTO billing_transactions (company_id, subscription_id, reference, provider,
                                          plan_code, billing_cycle, amount, currency_code, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'XOF', 'pending')
        """,
        (
            company_id, sub["id"] if sub else None, ref, provider,
            plan["code"], billing_cycle, amount,
        ),
    )
    return {"id": cur.lastrowid, "reference": ref, "amount": amount, "plan_code": plan["code"], "billing_cycle": billing_cycle}


def mark_transaction_paid(db, transaction_id: int, provider_ref: str = "") -> dict | None:
    tx = db.execute("SELECT * FROM billing_transactions WHERE id = ?", (transaction_id,)).fetchone()
    if not tx:
        return None
    if tx["status"] != "paid":
        db.execute(
            "UPDATE billing_transactions SET status = 'paid', paid_at = datetime('now'), "
            "provider_ref = COALESCE(NULLIF(?, ''), provider_ref), updated_at = datetime('now') WHERE id = ?",
            (provider_ref, transaction_id),
        )
        set_subscription_period(db, tx["company_id"], tx["plan_code"], tx["billing_cycle"])
    return dict(tx)


def create_checkout_url(tx: dict, company: dict, plan: dict, billing_cycle: str, base_url: str) -> str | None:
    """Crée une URL de paiement si un fournisseur est configuré via variables d'environnement."""
    provider = (os.environ.get("PAYMENT_PROVIDER") or "manual").strip().lower()
    if provider == "manual":
        return None
    email = (company.get("billing_email") or company.get("email") or "contact@reglano.com").strip()
    callback = f"{base_url.rstrip('/')}/abonnement/retour?reference={tx['reference']}"
    webhook = f"{base_url.rstrip('/')}/abonnement/webhook/{provider}"
    try:
        if provider == "flutterwave":
            secret = os.environ.get("FLUTTERWAVE_SECRET_KEY", "").strip()
            if not secret:
                return None
            payload = {
                "tx_ref": tx["reference"],
                "amount": tx["amount"],
                "currency": tx.get("currency_code") or "XOF",
                "redirect_url": callback,
                "customer": {"email": email, "name": company.get("name") or "Reglano"},
                "customizations": {"title": f"Reglano — {plan['name']}"},
            }
            req = urllib.request.Request(
                "https://api.flutterwave.com/v3/payments",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return (data.get("data") or {}).get("link")
        if provider == "paystack":
            secret = os.environ.get("PAYSTACK_SECRET_KEY", "").strip()
            if not secret:
                return None
            currency = os.environ.get("PAYSTACK_CURRENCY", "XOF").strip().upper()
            payload = {
                "email": email,
                "amount": int(tx["amount"]) * 100 if currency in ("NGN", "GHS", "ZAR", "KES", "USD") else int(tx["amount"]),
                "currency": currency,
                "reference": tx["reference"],
                "callback_url": callback,
                "metadata": {"company_id": company.get("id"), "plan_code": plan["code"], "cycle": billing_cycle},
            }
            req = urllib.request.Request(
                "https://api.paystack.co/transaction/initialize",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return (data.get("data") or {}).get("authorization_url")
        if provider == "cinetpay":
            api_key = os.environ.get("CINETPAY_API_KEY", "").strip()
            site_id = os.environ.get("CINETPAY_SITE_ID", "").strip()
            if not api_key or not site_id:
                return None
            payload = {
                "apikey": api_key,
                "site_id": site_id,
                "transaction_id": tx["reference"],
                "amount": tx["amount"],
                "currency": tx.get("currency_code") or "XOF",
                "description": f"Abonnement Reglano {plan['name']}",
                "return_url": callback,
                "notify_url": webhook,
                "customer_email": email,
                "customer_name": company.get("name") or "Reglano",
            }
            req = urllib.request.Request(
                "https://api-checkout.cinetpay.com/v2/payment",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return (data.get("data") or {}).get("payment_url")
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None
    return None


def verify_webhook_signature(provider: str, headers, raw_body: bytes) -> bool:
    provider = (provider or "").lower()
    if provider == "flutterwave":
        expected = os.environ.get("FLUTTERWAVE_WEBHOOK_HASH", "").strip()
        if not expected:
            return False
        return hmac.compare_digest(str(headers.get("verif-hash") or ""), expected)
    if provider == "paystack":
        secret = os.environ.get("PAYSTACK_SECRET_KEY", "").strip()
        if not secret:
            return False
        digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
        return hmac.compare_digest(str(headers.get("x-paystack-signature") or ""), digest)
    if provider == "cinetpay":
        secret = os.environ.get("CINETPAY_SECRET_KEY", "").strip()
        if not secret:
            return False
        token = str(headers.get("x-token") or headers.get("x-cinetpay-token") or "")
        digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(token, digest) or hmac.compare_digest(token, secret)
    return False

# ---------------------------------------------------------------------------
# Routes de l'espace abonnement
# ---------------------------------------------------------------------------
@bp.get("")
def index():
    from .db import get_db
    from .decorators import login_required
    from .utils import get_settings

    if not g.get("user"):
        return redirect(url_for("auth.login"))
    if not g.get("company"):
        return redirect(url_for("companies.onboarding"))
    # Le décorateur est appliqué dynamiquement pour conserver les imports légers.
    return _billing_index(get_db())


def _billing_index(db):
    company_id = g.company["id"]
    state = subscription_state(db, company_id)
    plans = list_plans(db)
    usage = usage_counts(db, company_id)
    transactions = db.execute(
        "SELECT * FROM billing_transactions WHERE company_id = ? ORDER BY id DESC LIMIT 20",
        (company_id,),
    ).fetchall()
    return render_template(
        "billing/index.html",
        state=state,
        plans=plans,
        usage=usage,
        transactions=transactions,
        cycle_labels=CYCLE_LABELS,
        support_labels=SUPPORT_LABELS,
        payment_provider=(os.environ.get("PAYMENT_PROVIDER") or "manual").strip().lower(),
    )


@bp.post("/choisir")
def choose_plan():
    from .db import get_db
    from .utils import log_activity

    if not g.get("user"):
        return redirect(url_for("auth.login"))
    if not g.get("company"):
        return redirect(url_for("companies.onboarding"))
    if g.user.get("role") not in ("admin", "owner"):
        return ("Accès refusé", 403)
    if not g.user.get("email_verified_at"):
        flash("Vérifiez votre adresse e-mail pour changer de formule.", "warning")
        return redirect(url_for("auth.security"))
    db = get_db()
    plan_code = (request.form.get("plan_code") or "").strip()
    billing_cycle = (request.form.get("billing_cycle") or "monthly").strip().lower()
    plan = get_plan(db, plan_code)
    if not plan or billing_cycle not in ("monthly", "yearly"):
        flash("Formule ou cycle de facturation invalide.", "error")
        return redirect(url_for("billing.index"))
    provider = (os.environ.get("PAYMENT_PROVIDER") or "manual").strip().lower()
    if provider not in ("manual", "flutterwave", "paystack", "cinetpay"):
        provider = "manual"
    tx = create_transaction(db, g.company["id"], plan, billing_cycle, provider)
    checkout_url = ""
    if provider != "manual":
        from .emails import app_base_url

        company_row = dict(db.execute("SELECT * FROM companies WHERE id = ?", (g.company["id"],)).fetchone())
        company_row["email"] = g.user.get("email", "")
        checkout_url = create_checkout_url(tx, company_row, plan, billing_cycle, app_base_url()) or ""
        if checkout_url:
            db.execute("UPDATE billing_transactions SET checkout_url = ? WHERE id = ?", (checkout_url, tx["id"]))
    log_activity(
        db, "abonnement", "facture_plateforme", tx["id"],
        f"Demande {plan['name']} ({CYCLE_LABELS[billing_cycle]}) — réf. {tx['reference']}",
    )
    db.commit()
    if checkout_url:
        return redirect(checkout_url)
    flash(
        f"Demande enregistrée pour la formule {plan['name']} ({CYCLE_LABELS[billing_cycle]}), "
        f"référence {tx['reference']}. Le paiement sera activé après confirmation.",
        "success",
    )
    return redirect(url_for("billing.index"))


@bp.get("/retour")
def return_page():
    if not g.get("user"):
        return redirect(url_for("auth.login"))
    reference = (request.args.get("reference") or "").strip()
    db = None
    from .db import get_db

    db = get_db()
    tx = db.execute(
        "SELECT * FROM billing_transactions WHERE reference = ? AND company_id = ?",
        (reference, g.company["id"] if g.get("company") else -1),
    ).fetchone()
    if tx and tx["status"] == "paid":
        flash("Paiement confirmé : votre abonnement est actif.", "success")
    else:
        flash("Paiement en cours de vérification. Votre abonnement sera activé dès confirmation.", "info")
    return redirect(url_for("billing.index"))


@bp.post("/annuler")
def cancel():
    from .db import get_db
    from .decorators import admin_required
    from .utils import log_activity

    if not g.get("user"):
        return redirect(url_for("auth.login"))
    if g.user.get("role") not in ("admin", "owner") or not g.get("company"):
        return ("Accès refusé", 403)
    db = get_db()
    cancel_subscription(db, g.company["id"])
    log_activity(db, "abonnement", "entreprise", g.company["id"], "Annulation demandée en fin de période")
    db.commit()
    flash("Votre abonnement ne sera pas renouvelé à la fin de la période en cours.", "success")
    return redirect(url_for("billing.index"))


@bp.post("/reprendre")
def resume():
    from .db import get_db
    from .utils import log_activity

    if not g.get("user"):
        return redirect(url_for("auth.login"))
    if g.user.get("role") not in ("admin", "owner") or not g.get("company"):
        return ("Accès refusé", 403)
    db = get_db()
    resume_cancellation(db, g.company["id"])
    log_activity(db, "abonnement", "entreprise", g.company["id"], "Renouvellement réactivé")
    db.commit()
    flash("Le renouvellement de votre abonnement est réactivé.", "success")
    return redirect(url_for("billing.index"))


@bp.post("/webhook/<provider>")
def webhook(provider: str):
    from .db import get_db

    raw = request.get_data() or b""
    if not verify_webhook_signature(provider, request.headers, raw):
        return jsonify({"status": "invalid_signature"}), 401
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return jsonify({"status": "invalid_payload"}), 400
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    reference = (
        data.get("tx_ref") or data.get("reference") or data.get("transaction_id")
        or payload.get("reference") or payload.get("cpm_trans_id") or ""
    )
    status = str(data.get("status") or payload.get("status") or "").lower()
    success_statuses = {"successful", "success", "paid", "completed", "accepted"}
    if not reference:
        return jsonify({"status": "ignored"}), 200
    db = get_db()
    tx = db.execute(
        "SELECT * FROM billing_transactions WHERE reference = ? AND provider = ?",
        (reference, provider.lower()),
    ).fetchone()
    if not tx:
        return jsonify({"status": "not_found"}), 404
    if status in success_statuses:
        provider_ref = str(data.get("id") or data.get("transaction_id") or payload.get("cpm_trans_id") or "")
        mark_transaction_paid(db, tx["id"], provider_ref)
        db.commit()
        return jsonify({"status": "paid"}), 200
    if status in ("failed", "cancelled", "canceled", "refused", "rejected"):
        db.execute(
            "UPDATE billing_transactions SET status = 'failed', updated_at = datetime('now') WHERE id = ?",
            (tx["id"],),
        )
        db.commit()
        return jsonify({"status": "failed"}), 200
    return jsonify({"status": "pending"}), 200
