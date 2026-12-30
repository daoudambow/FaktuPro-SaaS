"""FaktuPro — application Flask SaaS de facturation, clients et stock."""
from __future__ import annotations

import hmac
import os
import secrets
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for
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

    try:
        idle_minutes = int(os.environ.get("SESSION_IDLE_MINUTES") or "120")
    except ValueError:
        idle_minutes = 120
    try:
        require_superadmin_2fa = os.environ.get("REQUIRE_SUPERADMIN_2FA")
        if require_superadmin_2fa is None:
            require_superadmin_2fa = "1" if is_production else "0"
        require_superadmin_2fa = str(require_superadmin_2fa).strip().lower() in ("1", "true", "yes", "on")
    except Exception:
        require_superadmin_2fa = is_production
    require_admin_2fa = str(os.environ.get("REQUIRE_ADMIN_2FA") or "0").strip().lower() in ("1", "true", "yes", "on")
    try:
        backup_keep = max(0, int(os.environ.get("BACKUP_KEEP") or "14"))
    except ValueError:
        backup_keep = 14
    try:
        auto_backup_hours = max(0.0, float(os.environ.get("AUTO_BACKUP_HOURS") or "24"))
    except ValueError:
        auto_backup_hours = 24.0
    auto_backup_enabled = str(os.environ.get("AUTO_BACKUP_ENABLED") or "1").strip().lower() not in (
        "0", "false", "no", "off",
    )
    default_allowed_hosts = ("reglano.com", "www.reglano.com")
    env_allowed_hosts = tuple(
        host.strip().lower().rstrip(".")
        for host in (os.environ.get("ALLOWED_HOSTS") or "").split(",")
        if host.strip()
    )
    allowed_hosts = tuple(dict.fromkeys(default_allowed_hosts + env_allowed_hosts))

    app.config.from_mapping(
        SECRET_KEY=secret_key,
        DATABASE=(os.environ.get("DATABASE_PATH") or "").strip()
        or str(BASE_DIR / "instance" / "faktupro.sqlite"),
        DATABASE_URL=((os.environ.get("DATABASE_URL") or "").strip() if test_config is None else ""),
        APP_ENV=env,
        IS_PRODUCTION=is_production,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=is_production,
        SESSION_COOKIE_NAME="__Host-faktupro" if is_production else "faktupro_session",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
        SESSION_IDLE_MINUTES=max(0, idle_minutes),
        REQUIRE_SUPERADMIN_2FA=require_superadmin_2fa,
        REQUIRE_ADMIN_2FA=require_admin_2fa,
        ENCRYPTION_KEY=(os.environ.get("ENCRYPTION_KEY") or "").strip(),
        BACKUP_DIR=(os.environ.get("BACKUP_DIR") or "").strip(),
        BACKUP_ENCRYPTION_KEY=(os.environ.get("BACKUP_ENCRYPTION_KEY") or "").strip(),
        BACKUP_KEEP=backup_keep,
        AUTO_BACKUP_HOURS=auto_backup_hours,
        AUTO_BACKUP_ENABLED=auto_backup_enabled,
        ALERT_WEBHOOK_URL=(os.environ.get("ALERT_WEBHOOK_URL") or "").strip(),
        PREFERRED_URL_SCHEME="https" if is_production else "http",
        ALLOWED_HOSTS=allowed_hosts,
        ENFORCE_HOST_CHECKS=is_production,
    )
    if test_config:
        app.config.update(test_config)
        if "ENFORCE_HOST_CHECKS" not in test_config:
            app.config["ENFORCE_HOST_CHECKS"] = bool(
                app.config.get("IS_PRODUCTION")
                or str(app.config.get("APP_ENV") or "").strip().lower() == "production"
            )
    app.config["DATABASE_URL"] = (app.config.get("DATABASE_URL") or "").strip()

    try:
        proxy_count = int(os.environ.get("PROXY_COUNT") or ("1" if is_production else "0"))
    except ValueError:
        proxy_count = 0
    if proxy_count > 0:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxy_count, x_proto=proxy_count, x_host=proxy_count)

    from . import db as db_module
    from .billing import subscription_state
    from .tenancy import active_company_for_user, user_companies
    from .utils import (
        ROLE_LABELS,
        STATUS_LABELS,
        amount_input_filter,
        currency_decimals_filter,
        currency_name_filter,
        currency_symbol_filter,
        datefr_filter,
        datetimefr_filter,
        fcfa_filter,
        get_settings,
        initials_filter,
        inputmode_filter,
        money_filter,
        num_filter,
        status_label_filter,
        step_filter,
    )

    db_dsn = app.config.get("DATABASE_URL") or ""
    if is_production and not db_dsn:
        app.logger.warning(
            "DATABASE_URL absent en production : base SQLite locale utilisée "
            "(disque éphémère possible sur certains hébergeurs)."
        )
    db_module.init_db(
        app.config["DATABASE"],
        dsn=db_dsn or None,
        reset=bool(app.config.get("TESTING") and db_dsn),
    )
    app.teardown_appcontext(db_module.close_db)

    # Supervision applicative (optionnelle, activée par SENTRY_DSN).
    sentry_dsn = (os.environ.get("SENTRY_DSN") or "").strip()
    if sentry_dsn and not app.config.get("TESTING"):
        try:
            import sentry_sdk
            from sentry_sdk.integrations.flask import FlaskIntegration

            try:
                traces = float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE") or "0")
            except ValueError:
                traces = 0.0
            sentry_sdk.init(
                dsn=sentry_dsn,
                integrations=[FlaskIntegration()],
                traces_sample_rate=max(0.0, min(1.0, traces)),
                send_default_pii=False,
                environment=env,
            )
        except Exception:
            app.logger.exception("Initialisation Sentry impossible")

    # Blueprints
    from .acquisition import bp as acquisition_bp
    from .admin import bp as admin_bp
    from .assistant import bp as assistant_bp
    from .auth import bp as auth_bp
    from .billing import bp as billing_bp
    from .clients import bp as clients_bp
    from .companies import bp as companies_bp, invite_bp as invitations_bp
    from .credit_approvals import bp as credit_approvals_bp
    from .credit_notes import bp as credit_notes_bp
    from .expenses import bp as expenses_bp
    from .financial_reports import bp as financial_reports_bp
    from .invoices import bp as invoices_bp, payments_bp, receipts_bp
    from .quotes import bp as quotes_bp
    from .main import bp as main_bp
    from .platform import bp as platform_bp
    from .products import bp as products_bp
    from .reports import bp as reports_bp
    from .stock import bp as stock_bp
    from .suppliers import (
        supplier_invoices_bp,
        suppliers_bp,
    )
    from .treasury import bp as treasury_bp

    from .reminders import bp as reminders_bp

    app.register_blueprint(reminders_bp)
    app.register_blueprint(assistant_bp)
    app.register_blueprint(acquisition_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(companies_bp)
    app.register_blueprint(invitations_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(clients_bp)
    app.register_blueprint(products_bp)
    app.register_blueprint(stock_bp)
    app.register_blueprint(invoices_bp)
    app.register_blueprint(credit_approvals_bp)
    app.register_blueprint(credit_notes_bp)
    app.register_blueprint(quotes_bp)
    app.register_blueprint(payments_bp)
    app.register_blueprint(receipts_bp)
    app.register_blueprint(financial_reports_bp)
    app.register_blueprint(expenses_bp)
    app.register_blueprint(suppliers_bp)
    app.register_blueprint(supplier_invoices_bp)
    app.register_blueprint(reports_bp)
    app.register_blueprint(treasury_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(billing_bp)
    app.register_blueprint(platform_bp)

    from .reminders import step_label as reminder_step_label

    # Filtres Jinja
    app.jinja_env.filters["fcfa"] = fcfa_filter
    app.jinja_env.filters["money"] = money_filter
    app.jinja_env.filters["amount_input"] = amount_input_filter
    app.jinja_env.filters["currency_symbol"] = currency_symbol_filter
    app.jinja_env.filters["currency_name"] = currency_name_filter
    app.jinja_env.filters["currency_decimals"] = currency_decimals_filter
    app.jinja_env.filters["step"] = step_filter
    app.jinja_env.filters["inputmode"] = inputmode_filter
    app.jinja_env.filters["num"] = num_filter
    app.jinja_env.filters["datefr"] = datefr_filter
    app.jinja_env.filters["datetimefr"] = datetimefr_filter
    app.jinja_env.filters["initials"] = initials_filter
    app.jinja_env.filters["status_label"] = status_label_filter
    app.jinja_env.filters["reminder_step_label"] = reminder_step_label

    def csrf_token() -> str:
        token = session.get("_csrf")
        if not token:
            token = secrets.token_urlsafe(32)
            session["_csrf"] = token
        return token

    @app.context_processor
    def _inject_canonical_url():
        """URL canonique des pages publiques, basée sur APP_URL, jamais sur Host."""
        from .emails import app_base_url

        canonical_endpoints = {
            "main.index",
            "main.legal_cgu",
            "main.legal_privacy",
            "main.legal_dpa",
            "acquisition.annuaire",
            "acquisition.public_profile",
            "acquisition.public_request",
            "acquisition.public_request_alias",
            "acquisition.public_request_root",
            "acquisition.public_merci",
        }
        if request.endpoint not in canonical_endpoints:
            return {"canonical_url": ""}
        try:
            base = app_base_url()
        except RuntimeError:
            base = ""
        path = request.path or "/"
        if not path.startswith("/"):
            path = "/" + path
        return {"canonical_url": (base + path) if base else ""}

    def _csrf_exempt(endpoint: str | None) -> bool:
        return bool(endpoint and (endpoint.startswith("billing.webhook") or endpoint == "reminders.trigger"))

    def _is_public_acquisition(endpoint: str | None) -> bool:
        return bool(
            endpoint
            and endpoint in (
                "acquisition.annuaire",
                "acquisition.public_profile",
                "acquisition.public_request",
                "acquisition.public_request_alias",
                "acquisition.public_request_root",
                "acquisition.public_merci",
            )
        )

    def _subscription_exempt(endpoint: str | None) -> bool:
        if not endpoint:
            return False
        prefixes = ("static", "auth.", "billing.", "companies.", "platform.", "main.branding_logo")
        return (
            endpoint == "main.index"
            or endpoint.startswith(prefixes)
            or _is_public_acquisition(endpoint)
        )

    # ------------------------------------------------------------------
    # Sécurité : hôtes de confiance, CSRF, chargement utilisateur, entreprise active
    # ------------------------------------------------------------------
    def _allowed_host_set() -> set[str]:
        configured = app.config.get("ALLOWED_HOSTS") or ()
        if isinstance(configured, str):
            configured = configured.split(",")
        return {
            str(host or "").strip().lower().rstrip(".")
            for host in configured
            if str(host or "").strip()
        }

    def _request_host() -> str:
        raw = str(request.host or "").strip()
        if not raw:
            return ""
        try:
            parsed = urlsplit(f"//{raw}")
        except ValueError:
            return ""
        if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            return ""
        return (parsed.hostname or "").strip().lower().rstrip(".")

    def _host_allowed(host: str, extra_hosts: tuple[str, ...] = ()) -> bool:
        if not host:
            return False
        allowed = _allowed_host_set()
        allowed.update(extra_hosts)
        return host in allowed

    def _origin_or_referer_allowed(value: str, extra_hosts: tuple[str, ...] = ()) -> bool:
        raw = str(value or "").strip()
        if not raw:
            return True
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return False
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        if parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        return _host_allowed(host, extra_hosts)

    @app.before_request
    def _before_request():
        g.user = None
        g.company = None
        g.subscription_state = None
        enforce_host_checks = bool(app.config.get("ENFORCE_HOST_CHECKS"))
        is_health = request.endpoint == "health" or request.path == "/sante"
        if not is_health:
            current_host = _request_host()
            if enforce_host_checks and not _host_allowed(current_host):
                abort(400)
            if request.method in ("POST", "PUT", "PATCH", "DELETE") and not _csrf_exempt(request.endpoint):
                # En production, seuls reglano.com et www.reglano.com sont acceptés.
                # Hors production, l'hôte courant reste toléré pour le développement local.
                # Les webhooks et tâches cron signés ne dépendent pas d'une Origin navigateur.
                extra_hosts = () if enforce_host_checks else (current_host,)
                for header_name in ("Origin", "Referer"):
                    header_value = request.headers.get(header_name)
                    if header_value and not _origin_or_referer_allowed(header_value, extra_hosts):
                        abort(400)
        if request.endpoint == "static":
            return None

        try:
            from .backups import maybe_auto_backup

            maybe_auto_backup(app)
        except Exception:
            app.logger.exception("Vérification de sauvegarde automatique impossible")

        if request.method in ("POST", "PUT", "PATCH", "DELETE") and not _csrf_exempt(request.endpoint):
            sent_token = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
            stored_token = session.get("_csrf") or ""
            if not stored_token or not sent_token or not hmac.compare_digest(str(sent_token), str(stored_token)):
                abort(400)

        db = db_module.get_db()
        user_id = session.get("user_id")
        if user_id:
            row = db.execute(
                "SELECT id, name, email, role, is_active, session_epoch, is_superadmin, email_verified_at, "
                "last_company_id, totp_enabled FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            epoch = session.get("session_epoch", -1)
            session_ok = False
            if (
                row
                and row["is_active"]
                and isinstance(epoch, int)
                and epoch == int(row["session_epoch"])
            ):
                from .security import touch_session

                sid = session.get("session_id") or ""
                idle = int(app.config.get("SESSION_IDLE_MINUTES") or 0)
                if sid:
                    session_ok = touch_session(db, row["id"], sid, idle)
                    # Persiste notamment la révocation d'une session inactive.
                    db.commit()
            if session_ok:
                g.user = dict(row)
                preferred = session.get("company_id") or row["last_company_id"]
                company = active_company_for_user(db, row["id"], preferred)
                if company:
                    g.company = company
                    g.user["role"] = company.get("role") or "agent"
                    g.user["company_id"] = company["id"]
                    g.user["is_superadmin"] = int(row["is_superadmin"] or 0)
                    session["company_id"] = company["id"]
                    g.subscription_state = subscription_state(db, company["id"])
                    if int(row["last_company_id"] or 0) != int(company["id"]):
                        try:
                            db.execute("UPDATE users SET last_company_id = ? WHERE id = ?", (company["id"], row["id"]))
                            db.commit()
                        except Exception:
                            db.rollback()
                else:
                    session.pop("company_id", None)

                require_2fa = (
                    (
                        app.config.get("REQUIRE_SUPERADMIN_2FA")
                        and int(row["is_superadmin"] or 0)
                    )
                    or (
                        app.config.get("REQUIRE_ADMIN_2FA")
                        and (g.user.get("role") == "admin" or row["role"] == "admin")
                    )
                ) and not int(row["totp_enabled"] or 0)
                if require_2fa:
                    endpoint = request.endpoint or ""
                    exempt = (
                        endpoint in ("auth.logout", "health", "static")
                        or endpoint.startswith("auth.security")
                    )
                    if not exempt:
                        flash("Activez la double authentification pour sécuriser votre compte administrateur.", "warning")
                        return redirect(url_for("auth.security"))
            else:
                session.pop("user_id", None)
                session.pop("session_epoch", None)
                session.pop("session_id", None)
                session.pop("company_id", None)
                endpoint = request.endpoint or ""
                public = (
                    endpoint in ("main.index", "main.robots_txt", "main.sitemap_xml", "health", "static")
                    or endpoint.startswith("auth.")
                    or endpoint.startswith("invitations.")
                    or endpoint.startswith("billing.webhook")
                    or _is_public_acquisition(endpoint)
                )
                if not public:
                    flash("Votre session a expiré. Veuillez vous reconnecter.", "warning")
                    return redirect(url_for("auth.login"))

        try:
            user_count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        except Exception:
            user_count = 0
        if (
            user_count == 0
            and request.endpoint not in ("auth.setup", "main.robots_txt", "main.sitemap_xml", "health")
            and not _is_public_acquisition(request.endpoint)
        ):
            return redirect(url_for("auth.setup"))

        if (
            g.get("company")
            and g.subscription_state
            and not g.subscription_state.get("access_allowed")
            and not _subscription_exempt(request.endpoint)
        ):
            flash(g.subscription_state.get("warning") or "Abonnement inactif.", "warning")
            return redirect(url_for("billing.index"))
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
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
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
        new_requests_count = 0
        companies = []
        try:
            db = db_module.get_db()
            if g.get("company"):
                app_settings = get_settings(db)
                if g.get("user"):
                    low_stock_count = db.execute(
                        "SELECT COUNT(*) FROM products "
                        "WHERE company_id = ? AND is_service = 0 AND is_active = 1 AND stock <= stock_alert",
                        (g.company["id"],),
                    ).fetchone()[0]
                    try:
                        new_requests_count = int(
                            db.execute(
                                "SELECT COUNT(*) FROM quote_requests "
                                "WHERE company_id = ? AND status = 'new'",
                                (g.company["id"],),
                            ).fetchone()[0]
                            or 0
                        )
                    except Exception:
                        new_requests_count = 0
                    companies = user_companies(db, g.user["id"])
        except Exception:
            pass
        return {
            "csrf_token": csrf_token,
            "app_settings": app_settings,
            "status_labels": STATUS_LABELS,
            "role_labels": ROLE_LABELS,
            "today": date.today().strftime("%d/%m/%Y"),
            "today_iso": date.today().isoformat(),
            "low_stock_count": low_stock_count,
            "new_requests_count": new_requests_count,
            "user_companies": companies,
            "subscription_state": g.get("subscription_state"),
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
        if not app.config.get("TESTING"):
            try:
                from .monitoring import notify_alert

                notify_alert(app, "Erreur serveur 500 sur Reglano", f"Route : {request.path}")
            except Exception:
                pass
        return _server_error(exc)

    # ------------------------------------------------------------------
    # Sonde de santé (supervision)
    # ------------------------------------------------------------------
    @app.get("/sante")
    def health():
        try:
            db_module.get_db().execute("SELECT 1").fetchone()
            return {"status": "ok", "database": "ok"}, 200
        except Exception:
            return {"status": "error", "database": "error"}, 503

    # ------------------------------------------------------------------
    # Commandes CLI
    # ------------------------------------------------------------------
    import click

    @app.cli.command("init-db")
    def cli_init_db():
        """Crée ou migre les tables de la base."""
        dsn = (app.config.get("DATABASE_URL") or "").strip()
        db_module.init_db(app.config["DATABASE"], dsn=dsn or None)
        if dsn:
            click.echo(f"Base PostgreSQL initialisée : {dsn.rsplit('@', 1)[-1]}")
        else:
            click.echo(f"Base initialisée : {app.config['DATABASE']}")

    @app.cli.command("backup-create")
    def cli_backup_create():
        """Crée une sauvegarde chiffrée immédiate de la base."""
        from .backups import create_backup

        try:
            result = create_backup()
        except Exception as exc:
            raise click.ClickException(str(exc))
        click.echo(f"Sauvegarde chiffrée créée : {result['path']} ({result['size']} octets)")

    @app.cli.command("backup-auto")
    def cli_backup_auto():
        """Crée une sauvegarde si l'intervalle automatique est atteint."""
        from .backups import run_auto_backup

        try:
            result = run_auto_backup()
        except Exception as exc:
            raise click.ClickException(str(exc))
        if result:
            click.echo(f"Sauvegarde chiffrée créée : {result['path']} ({result['size']} octets)")
        else:
            click.echo("Aucune sauvegarde nécessaire (intervalle non atteint ou sauvegarde désactivée).")

    @app.cli.command("backup-list")
    def cli_backup_list():
        """Liste les sauvegardes disponibles."""
        from .backups import list_backups

        items = list_backups()
        if not items:
            click.echo("Aucune sauvegarde.")
            return
        for item in items:
            click.echo(f"{item['name']}  {item['size']} octets  {item['modified_at']}")

    @app.cli.command("backup-verify")
    @click.argument("backup_file")
    def cli_backup_verify(backup_file):
        """Vérifie le déchiffrement et l'intégrité d'une sauvegarde."""
        from .backups import verify_backup

        try:
            result = verify_backup(backup_file)
        except Exception as exc:
            raise click.ClickException(str(exc))
        click.echo(f"Sauvegarde valide : {result['path']} ({result['size']} octets)")

    @app.cli.command("backup-restore")
    @click.argument("backup_file")
    @click.option("--yes", is_flag=True, help="Confirme la restauration sans demander de confirmation.")
    def cli_backup_restore(backup_file, yes):
        """Restaure une sauvegarde chiffrée après vérification."""
        from .backups import restore_backup, verify_backup

        try:
            verify_backup(backup_file)
        except Exception as exc:
            raise click.ClickException(str(exc))
        if not yes and not click.confirm("La base courante sera remplacée par la sauvegarde. Continuer ?"):
            raise click.Abort()
        try:
            result = restore_backup(backup_file)
        except Exception as exc:
            raise click.ClickException(str(exc))
        click.echo(
            f"Base restaurée : {result['path']} "
            f"(copie de sécurité : {result['safety_copy'] or 'aucune'})"
        )

    @app.cli.command("seed-demo")
    @click.option("--email", default="", help="E-mail du compte propriétaire (crée l'entreprise de démo si besoin).")
    def cli_seed_demo(email):
        """Insère des données de démonstration dans une entreprise."""
        if app.config.get("IS_PRODUCTION") and os.environ.get("ALLOW_DEMO_SEED") != "1":
            raise click.ClickException("Seed refusé en production (définir ALLOW_DEMO_SEED=1 pour forcer).")
        from .seed import seed_demo

        db = db_module.get_db()
        company = db.execute("SELECT id FROM companies ORDER BY id LIMIT 1").fetchone()
        if not company:
            owner = None
            if email:
                owner = db.execute("SELECT id FROM users WHERE LOWER(email) = ?", (email.strip().lower(),)).fetchone()
            if not owner:
                owner = db.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
            if not owner:
                raise click.ClickException("Créez d'abord un compte avec create-admin ou --email.")
            from .tenancy import create_company_for_user

            with db:
                company_id = create_company_for_user(db, owner["id"], "Entreprise Démo")
            company = {"id": company_id}
        with db:
            created = seed_demo(db, company["id"])
        click.echo(
            f"Démo : {created['clients']} clients, {created['products']} produits, "
            f"{created['invoices']} factures créés."
        )

    @app.cli.command("create-admin")
    @click.option("--name", prompt="Nom complet")
    @click.option("--email", prompt="Email")
    @click.option("--password", prompt="Mot de passe", hide_input=True, confirmation_prompt=True)
    @click.option("--company", default="Mon Entreprise", help="Nom de l'entreprise à créer.")
    def cli_create_admin(name, email, password, company):
        """Crée un compte administrateur d'entreprise et son entreprise (sans droit plateforme)."""
        from werkzeug.security import generate_password_hash

        from .tenancy import create_company_for_user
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
            # Ne jamais réécrire le mot de passe ou l'identité d'un compte existant.
            raise click.ClickException(
                "Un compte existe déjà pour cet e-mail. Utilisez la réinitialisation de mot de passe "
                "ou créez un compte distinct."
            )
        cur = db.execute(
            "INSERT INTO users (name, email, password_hash, role, is_active, is_superadmin) "
            "VALUES (?, ?, ?, 'admin', 1, 0)",
            (name, email, generate_password_hash(password)),
        )
        user_id = cur.lastrowid
        create_company_for_user(db, user_id, clean_line(company, 120) or "Mon Entreprise")
        db.commit()
        click.echo(f"Administrateur d'entreprise créé : {email}")

    @app.cli.command("create-platform-admin")
    @click.option("--name", prompt="Nom complet")
    @click.option("--email", prompt="Email")
    @click.option("--password", prompt="Mot de passe", hide_input=True, confirmation_prompt=True)
    def cli_create_platform_admin(name, email, password):
        """Crée un compte superadmin plateforme dédié, sans entreprise cliente."""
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
            raise click.ClickException(
                "Un compte existe déjà pour cet e-mail. Le superadmin plateforme doit être un compte dédié distinct."
            )
        cur = db.execute(
            "INSERT INTO users (name, email, password_hash, role, is_active, is_superadmin, email_verified_at) "
            "VALUES (?, ?, ?, 'admin', 1, 1, datetime('now'))",
            (name, email, generate_password_hash(password)),
        )
        db.commit()
        click.echo(f"Superadmin plateforme créé (sans entreprise) : {email} (id {cur.lastrowid})")

    @app.cli.command("test-email")
    @click.argument("to")
    def cli_test_email(to):
        """Envoie un e-mail de test via le SMTP configuré."""
        from .emails import send_email

        ok = send_email(
            to,
            "Test SMTP — Reglano",
            "Ceci est un e-mail de test envoyé par Reglano. Si vous le recevez, le SMTP est opérationnel.",
        )
        if not ok:
            raise click.ClickException(
                "Envoi impossible : vérifiez SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, "
                "SMTP_STARTTLS/SMTP_SSL et les journaux de l'application."
            )
        click.echo(f"E-mail de test envoyé à {to}.")

    return app
