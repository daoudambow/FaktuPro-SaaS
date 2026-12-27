"""Décorateurs d'accès : authentification, entreprise et administration."""
from __future__ import annotations

from functools import wraps

from flask import abort, flash, g, redirect, request, url_for

COMPANY_ROLES = ("admin", "agent", "manager", "cashier")
COMMERCIAL_WRITE_ROLES = ("admin", "agent", "manager")
PAYMENT_ENTRY_ROLES = COMPANY_ROLES
STOCK_ADJUST_ROLES = ("admin", "manager")


def current_company_role():
    """Rôle effectif de l'utilisateur dans l'entreprise active uniquement."""
    if not g.get("user") or not g.get("company"):
        return None
    role = str(g.user.get("role") or "").strip().lower()
    return role if role in COMPANY_ROLES else None


def _company_roles_required(allowed_roles):
    allowed = tuple(allowed_roles)

    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not g.get("user"):
                flash("Veuillez vous connecter pour continuer.", "warning")
                return redirect(url_for("auth.login"))
            if not g.get("company"):
                flash("Créez ou rejoignez une entreprise pour continuer.", "info")
                return redirect(url_for("companies.onboarding"))
            if current_company_role() not in allowed:
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


commercial_write_required = _company_roles_required(COMMERCIAL_WRITE_ROLES)
payment_entry_required = _company_roles_required(PAYMENT_ENTRY_ROLES)
stock_adjust_required = _company_roles_required(STOCK_ADJUST_ROLES)


def user_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.get("user"):
            flash("Veuillez vous connecter pour continuer.", "warning")
            if request.method == "GET":
                target = request.full_path.rstrip("?")
                return redirect(url_for("auth.login", next=target))
            return redirect(url_for("auth.login"))
        return view(*args, **kwargs)

    return wrapped


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.get("user"):
            flash("Veuillez vous connecter pour continuer.", "warning")
            if request.method == "GET":
                target = request.full_path.rstrip("?")
                return redirect(url_for("auth.login", next=target))
            return redirect(url_for("auth.login"))
        if not g.get("company"):
            flash("Créez ou rejoignez une entreprise pour continuer.", "info")
            return redirect(url_for("companies.onboarding"))
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.get("user"):
            flash("Veuillez vous connecter pour continuer.", "warning")
            return redirect(url_for("auth.login"))
        if not g.get("company"):
            return redirect(url_for("companies.onboarding"))
        if current_company_role() != "admin":
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def verified_email_required(view):
    """Exige une adresse e-mail vérifiée pour les actions sensibles."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.get("user"):
            flash("Veuillez vous connecter pour continuer.", "warning")
            return redirect(url_for("auth.login"))
        if not g.user.get("email_verified_at"):
            flash("Vérifiez votre adresse e-mail pour continuer.", "warning")
            return redirect(url_for("auth.security"))
        return view(*args, **kwargs)

    return wrapped


def platform_admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.get("user"):
            flash("Veuillez vous connecter pour continuer.", "warning")
            return redirect(url_for("auth.login"))
        if not g.user.get("is_superadmin"):
            abort(403)
        return view(*args, **kwargs)

    return wrapped
