"""Décorateurs d'accès : authentification, entreprise et administration."""
from __future__ import annotations

from functools import wraps

from flask import abort, flash, g, redirect, request, url_for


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
        if g.user.get("role") not in ("admin", "owner"):
            abort(403)
        if not g.get("company"):
            return redirect(url_for("companies.onboarding"))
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
