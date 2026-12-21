"""FaktuPro — application Flask de facturation, clients et stock."""
from __future__ import annotations

import hmac
import os
import secrets
from datetime import date, timedelta
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, abort, g, redirect, render_template, request, session, url_for
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _error_page(code: int, title: str, message: str):
    return render_template("errors/error.html", code=code, title=title, message=message), code


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)

    env = (os.environ.get("APP_ENV") or os.environ.get("FLASK_ENV") or "development").strip().lower()
    is_production = env == "production"
    configured_secret = ""
    if test_config and test_config.get("SECRET_KEY"):
        configured_secret = str(test_config["SECRET_KEY"])
    secret_key = configured_secret or (os.environ.get("SECRET_KEY") or "").strip()
    if not secret_key:
        if is_production:
            raise RuntimeError("SECRET_KEY est obligatoire lorsque APP_ENV=production.")
        secret_key = secrets.token_hex(32)
        app.logger.warning("SECRET_KEY absente : clé temporaire générée (développement uniquement).")

    app.config.from_mapping(
        SECRET_KEY=secret_key,
        DATABASE=(os.environ.get("DATABASE_PATH") or "").strip()
        or str(BASE_DIR / "instance" / "faktupro.sqlite"),
        APP_ENV=env,
        IS_PRODUCTION=is_production,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=is_production,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )
    if test_config:
        app.config.update(test_config)

    try:
        proxy_count = int(os.environ.get("PROXY_COUNT") or ("1" if is_production else "0"))
    except ValueError:
        proxy_count = 0
    if proxy_count > 0:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxy_count, x_proto=proxy_count, x_host=proxy_count)

    from . import db as db_module
    from .utils import (
        STATUS_LABELS,
        datefr_filter,
        datetimefr_filter,
        fcfa_filter,
        get_settings,
        initials_filter,
        num_filter,
        status_label_filter,
    )

    db_module.init_db(app.config["DATABASE"])
    app.teardown_appcontext(db_module.close_db)

    # Blueprints
    from .admin import bp as admin_bp
    from .auth import bp as auth_bp
    from .clients import bp as clients_bp
    from .invoices import bp as invoices_bp, payments_bp
    from .main import bp as main_bp
    from .products import bp as products_bp
    from .reports import bp as reports_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(clients_bp)
    app.register_blueprint(products_bp)
    app.register_blueprint(invoices_bp)
    app.register_blueprint(payments_bp)
    app.register_blueprint(reports_bp)
    app.register_blueprint(admin_bp)

    # Filtres Jinja
    app.jinja_env.filters["fcfa"] = fcfa_filter
    app.jinja_env.filters["num"] = num_filter
    app.jinja_env.filters["datefr"] = datefr_filter
    app.jinja_env.filters["datetimefr"] = datetimefr_filter
    app.jinja_env.filters["initials"] = initials_filter
    app.jinja_env.filters["status_label"] = status_label_filter

    def csrf_token() -> str:
        token = session.get("_csrf")
        if not token:
            token = secrets.token_urlsafe(32)
            session["_csrf"] = token
        return token

    # ------------------------------------------------------------------
    # Sécurité : CSRF, chargement utilisateur, premier démarrage
    # ------------------------------------------------------------------
    @app.before_request
    def _before_request():
        g.user = None
        if request.endpoint == "static":
            return None

        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            sent_token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
            stored_token = session.get("_csrf") or ""
            if not stored_token or not sent_token or not hmac.compare_digest(str(sent_token), str(stored_token)):
                abort(400)

        db = db_module.get_db()
        user_id = session.get("user_id")
        if user_id:
            row = db.execute(
                "SELECT id, name, email, role, is_active, session_epoch FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            epoch = session.get("session_epoch", -1)
            if (
                row
                and row["is_active"]
                and isinstance(epoch, int)
                and epoch == int(row["session_epoch"])
            ):
                g.user = dict(row)
            else:
                session.pop("user_id", None)
                session.pop("session_epoch", None)

        try:
            user_count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        except Exception:
            user_count = 0
        if user_count == 0 and request.endpoint != "auth.setup":
            return redirect(url_for("auth.setup"))
        return None

    # ------------------------------------------------------------------
    # En-têtes de sécurité
    # ------------------------------------------------------------------
    @app.after_request
    def _security_headers(response):
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; "
            "form-action 'self'; frame-ancestors 'none'",
        )
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if app.config.get("IS_PRODUCTION"):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    # ------------------------------------------------------------------
    # Contexte global des templates
    # ------------------------------------------------------------------
    @app.context_processor
    def _inject_globals():
        app_settings = {}
        low_stock_count = 0
        try:
            db = db_module.get_db()
            app_settings = get_settings(db)
            if g.get("user"):
                low_stock_count = db.execute(
                    "SELECT COUNT(*) FROM products "
                    "WHERE is_service = 0 AND is_active = 1 AND stock <= stock_alert"
                ).fetchone()[0]
        except Exception:
            pass
        return {
            "csrf_token": csrf_token,
            "app_settings": app_settings,
            "status_labels": STATUS_LABELS,
            "today": date.today().strftime("%d/%m/%Y"),
            "today_iso": date.today().isoformat(),
            "low_stock_count": low_stock_count,
        }

    # ------------------------------------------------------------------
    # Pages d'erreur
    # ------------------------------------------------------------------
    @app.errorhandler(400)
    def _bad_request(_e):
        return _error_page(
            400,
            "Requête invalide",
            "La requête envoyée est incomplète ou invalide. Rechargez la page et réessayez.",
        )

    @app.errorhandler(403)
    def _forbidden(_e):
        return _error_page(403, "Accès refusé", "Vous n'avez pas les droits nécessaires pour accéder à cette page.")

    @app.errorhandler(404)
    def _not_found(_e):
        return _error_page(404, "Page introuvable", "La page demandée n'existe pas ou a été déplacée.")

    @app.errorhandler(405)
    def _method_not_allowed(_e):
        return _error_page(405, "Méthode non autorisée", "Cette action n'est pas autorisée sur cette adresse.")

    @app.errorhandler(413)
    def _too_large(_e):
        return _error_page(413, "Données trop volumineuses", "La taille des données envoyées dépasse la limite autorisée.")

    @app.errorhandler(500)
    def _server_error(_e):
        try:
            db = db_module.get_db()
            db.rollback()
        except Exception:
            pass
        return _error_page(500, "Erreur interne", "Une erreur inattendue est survenue. Veuillez réessayer.")

    @app.errorhandler(Exception)
    def _unhandled_exception(exc):
        if isinstance(exc, HTTPException):
            return exc
        app.logger.exception("Erreur non gérée")
        return _server_error(exc)

    # ------------------------------------------------------------------
    # Commandes CLI
    # ------------------------------------------------------------------
    import click

    @app.cli.command("init-db")
    def cli_init_db():
        """Crée les tables manquantes dans la base."""
        db_module.init_db(app.config["DATABASE"])
        click.echo(f"Base initialisée : {app.config['DATABASE']}")

    @app.cli.command("seed-demo")
    def cli_seed_demo():
        """Insère des données de démonstration (clients, produits, factures)."""
        if app.config.get("IS_PRODUCTION") and os.environ.get("ALLOW_DEMO_SEED") != "1":
            raise click.ClickException("Seed refusé en production (définir ALLOW_DEMO_SEED=1 pour forcer).")
        from .seed import seed_demo

        db = db_module.get_db()
        with db:
            created = seed_demo(db)
        click.echo(
            f"Démo : {created['clients']} clients, {created['products']} produits, "
            f"{created['invoices']} factures créés."
        )

    @app.cli.command("create-admin")
    @click.option("--name", prompt="Nom complet")
    @click.option("--email", prompt="Email")
    @click.option("--password", prompt="Mot de passe", hide_input=True, confirmation_prompt=True)
    def cli_create_admin(name, email, password):
        """Crée (ou réactive) un compte administrateur."""
        from werkzeug.security import generate_password_hash

        from .utils import clean_line, is_valid_email, password_problem

        name = clean_line(name, 120)
        email = clean_line(email, 160).lower()
        if not name or not is_valid_email(email):
            raise click.ClickException("Nom ou email invalide.")
        problem = password_problem(password)
        if problem:
            raise click.ClickException(problem)
        db = db_module.get_db()
        existing = db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email,)).fetchone()
        if existing:
            db.execute(
                "UPDATE users SET name = ?, password_hash = ?, role = 'admin', is_active = 1, "
                "session_epoch = session_epoch + 1 WHERE id = ?",
                (name, generate_password_hash(password), existing["id"]),
            )
            message = f"Administrateur mis à jour : {email}"
        else:
            db.execute(
                "INSERT INTO users (name, email, password_hash, role, is_active) VALUES (?, ?, ?, 'admin', 1)",
                (name, email, generate_password_hash(password)),
            )
            message = f"Administrateur créé : {email}"
        db.commit()
        click.echo(message)

    return app
