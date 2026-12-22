"""Console superadmin de la plateforme : entreprises, abonnements et plans."""
from __future__ import annotations

from datetime import date

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .billing import (
    CYCLE_LABELS,
    PLANS,
    STATUS_LABELS,
    extend_trial,
    get_plan,
    get_subscription,
    list_plans,
    mark_transaction_paid,
    resume_subscription,
    set_subscription_period,
    subscription_state,
    suspend_subscription,
    usage_counts,
)
from .db import get_db
from .decorators import platform_admin_required
from .tenancy import company_users
from .utils import clean_line, parse_int

bp = Blueprint("platform", __name__, url_prefix="/plateforme")


def _company_or_404(db, company_id: int):
    row = db.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
    if not row:
        abort(404)
    return row


def _log_platform(db, company_id: int, details: str) -> None:
    user = g.get("user") or {}
    try:
        db.execute(
            "INSERT INTO activity_log (company_id, user_id, user_name, action, entity, entity_id, details, ip) "
            "VALUES (?, ?, ?, 'plateforme', 'entreprise', ?, ?, '')",
            (
                company_id,
                user.get("id"),
                f"{user.get('name', 'Superadmin')} (plateforme)",
                company_id,
                clean_line(details, 300),
            ),
        )
    except Exception:
        pass


@bp.get("")
@platform_admin_required
def index():
    db = get_db()
    rows = db.execute(
        """
        SELECT c.*, u.name AS owner_name, u.email AS owner_email,
               s.plan_code, s.status AS subscription_status, s.billing_cycle,
               s.trial_ends_at, s.current_period_start, s.current_period_end,
               s.cancel_at_period_end,
               p.name AS plan_name, p.price_monthly, p.price_yearly,
               (SELECT COUNT(*) FROM memberships m WHERE m.company_id = c.id AND m.is_active = 1) AS users_count,
               (SELECT COUNT(*) FROM clients cl WHERE cl.company_id = c.id) AS clients_count,
               (SELECT COUNT(*) FROM products pr WHERE pr.company_id = c.id) AS products_count,
               (SELECT COUNT(*) FROM invoices i WHERE i.company_id = c.id) AS invoices_count
        FROM companies c
        LEFT JOIN users u ON u.id = c.owner_user_id
        LEFT JOIN subscriptions s ON s.company_id = c.id
        LEFT JOIN plans p ON p.code = s.plan_code
        ORDER BY c.id DESC
        """
    ).fetchall()

    companies = []
    mrr = 0
    active_count = 0
    trial_count = 0
    for row in rows:
        item = dict(row)
        state = subscription_state(db, item["id"])
        item["access_allowed"] = state.get("access_allowed")
        item["expired"] = state.get("expired")
        item["days_left"] = state.get("days_left")
        item["status_label"] = STATUS_LABELS.get(item.get("subscription_status"), item.get("subscription_status") or "—")
        if item.get("subscription_status") == "active" and item.get("plan_code"):
            active_count += 1
            price = int(item.get("price_yearly") or 0) if item.get("billing_cycle") == "yearly" else int(item.get("price_monthly") or 0)
            mrr += int(round(price / 12)) if item.get("billing_cycle") == "yearly" else price
        elif item.get("subscription_status") == "trialing":
            trial_count += 1
        companies.append(item)

    stats = {
        "companies": len(companies),
        "active": active_count,
        "trialing": trial_count,
        "mrr": mrr,
        "users": db.execute("SELECT COUNT(*) FROM users WHERE is_active = 1").fetchone()[0],
        "invoices": db.execute("SELECT COUNT(*) FROM invoices").fetchone()[0],
    }
    plans = list_plans(db)
    transactions = db.execute(
        """
        SELECT t.*, c.name AS company_name, p.name AS plan_name
        FROM billing_transactions t
        JOIN companies c ON c.id = t.company_id
        LEFT JOIN plans p ON p.code = t.plan_code
        ORDER BY t.id DESC LIMIT 25
        """
    ).fetchall()
    return render_template(
        "platform/index.html",
        companies=companies,
        stats=stats,
        plans=plans,
        transactions=transactions,
        status_labels=STATUS_LABELS,
        cycle_labels=CYCLE_LABELS,
    )


@bp.get("/entreprises/<int:company_id>")
@platform_admin_required
def company_detail(company_id: int):
    db = get_db()
    company = _company_or_404(db, company_id)
    state = subscription_state(db, company_id)
    users = company_users(db, company_id)
    usage = usage_counts(db, company_id)
    transactions = db.execute(
        "SELECT t.*, p.name AS plan_name FROM billing_transactions t "
        "LEFT JOIN plans p ON p.code = t.plan_code WHERE t.company_id = ? ORDER BY t.id DESC LIMIT 30",
        (company_id,),
    ).fetchall()
    logs = db.execute(
        "SELECT * FROM activity_log WHERE company_id = ? ORDER BY id DESC LIMIT 20", (company_id,)
    ).fetchall()
    return render_template(
        "platform/company.html",
        company=company,
        state=state,
        users=users,
        usage=usage,
        transactions=transactions,
        logs=logs,
        plans=list_plans(db),
        status_labels=STATUS_LABELS,
        cycle_labels=CYCLE_LABELS,
    )


@bp.post("/entreprises/<int:company_id>/action")
@platform_admin_required
def company_action(company_id: int):
    db = get_db()
    company = _company_or_404(db, company_id)
    action = (request.form.get("action") or "").strip().lower()
    plan_code = (request.form.get("plan_code") or "").strip().lower()
    billing_cycle = (request.form.get("billing_cycle") or "monthly").strip().lower()
    if billing_cycle not in ("monthly", "yearly"):
        billing_cycle = "monthly"

    if action in ("activate", "change_plan"):
        plan = get_plan(db, plan_code)
        if not plan:
            flash("Formule invalide.", "error")
            return redirect(url_for("platform.company_detail", company_id=company_id))
        days = parse_int(request.form.get("days"), 1, 3650)
        set_subscription_period(db, company_id, plan_code, billing_cycle, days=days)
        _log_platform(db, company_id, f"Abonnement {plan['name']} ({CYCLE_LABELS[billing_cycle]}) activé par la plateforme")
        flash(f"Abonnement {plan['name']} activé pour {company['name']}.", "success")
    elif action == "trial":
        plan = get_plan(db, plan_code) if plan_code else None
        days = parse_int(request.form.get("days"), 1, 365) or 14
        extend_trial(db, company_id, days, plan["code"] if plan else None)
        _log_platform(db, company_id, f"Essai gratuit prolongé de {days} jour(s)")
        flash(f"Essai gratuit prolongé de {days} jour(s) pour {company['name']}.", "success")
    elif action == "suspend":
        suspend_subscription(db, company_id)
        _log_platform(db, company_id, "Abonnement suspendu par la plateforme")
        flash(f"Entreprise {company['name']} suspendue.", "success")
    elif action == "resume":
        resume_subscription(db, company_id)
        _log_platform(db, company_id, "Abonnement réactivé par la plateforme")
        flash(f"Abonnement de {company['name']} réactivé.", "success")
    elif action == "toggle_company":
        new_state = 0 if company["is_active"] else 1
        db.execute("UPDATE companies SET is_active = ?, updated_at = datetime('now') WHERE id = ?", (new_state, company_id))
        _log_platform(db, company_id, "Entreprise activée" if new_state else "Entreprise désactivée")
        flash(f"Entreprise {company['name']} {'activée' if new_state else 'désactivée'}.", "success")
    elif action == "validate_transaction":
        tx_id = parse_int(request.form.get("transaction_id"), 1)
        tx = db.execute(
            "SELECT * FROM billing_transactions WHERE id = ? AND company_id = ?", (tx_id, company_id)
        ).fetchone() if tx_id else None
        if not tx:
            flash("Transaction introuvable.", "error")
            return redirect(url_for("platform.company_detail", company_id=company_id))
        mark_transaction_paid(db, tx["id"], "manuel-superadmin")
        _log_platform(db, company_id, f"Paiement {tx['reference']} validé manuellement")
        flash(f"Paiement {tx['reference']} validé : abonnement activé.", "success")
    else:
        flash("Action inconnue.", "error")
        return redirect(url_for("platform.company_detail", company_id=company_id))

    db.commit()
    return redirect(url_for("platform.company_detail", company_id=company_id))


@bp.get("/formules")
@platform_admin_required
def plans():
    db = get_db()
    return render_template(
        "platform/plans.html",
        plans=list_plans(db),
        default_plans=PLANS,
        status_labels=STATUS_LABELS,
        today=date.today().isoformat(),
    )
