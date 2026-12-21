"""Décorateurs d'accès."""
from __future__ import annotations

from functools import wraps

from flask import abort, flash, g, redirect, request, url_for


def login_required(view):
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


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.get("user"):
            flash("Veuillez vous connecter pour continuer.", "warning")
            return redirect(url_for("auth.login"))
        if g.user.get("role") != "admin":
            abort(403)
        return view(*args, **kwargs)

    return wrapped
