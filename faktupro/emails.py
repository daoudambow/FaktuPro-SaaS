"""Envoi d'e-mails transactionnels (SMTP) avec journal local de secours."""
from __future__ import annotations

import os
import re
import smtplib
from email.message import EmailMessage

from flask import current_app, has_app_context, url_for

from .db import get_db

OFFICIAL_MAIL_FROM = "contact@reglano.com"


def _mail_setting(value) -> str:
    return str(value or "").strip()


def get_mail_from(app=None) -> str:
    """Expéditeur des e-mails : MAIL_FROM_REGALNO, sinon MAIL_FROM, sinon contact@reglano.com."""
    config = None
    if app is not None:
        config = getattr(app, "config", None)
    elif has_app_context():
        config = current_app.config
    for key in ("MAIL_FROM_REGALNO", "MAIL_FROM"):
        candidate = _mail_setting(os.environ.get(key))
        if candidate:
            return candidate
        if config is not None:
            candidate = _mail_setting(config.get(key))
            if candidate:
                return candidate
    return OFFICIAL_MAIL_FROM


def app_base_url() -> str:
    """Adresse publique fixée par la configuration, jamais par l'en-tête Host de la requête."""
    configured = (os.environ.get("APP_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    if current_app.config.get("IS_PRODUCTION"):
        raise RuntimeError("APP_URL est obligatoire en production.")
    server_name = str(current_app.config.get("SERVER_NAME") or "").strip().rstrip("/")
    if server_name:
        scheme = str(current_app.config.get("PREFERRED_URL_SCHEME") or "http").strip() or "http"
        return f"{scheme}://{server_name}"
    return "http://localhost:5000"


def send_email(to_email: str, subject: str, body: str) -> bool:
    to_email = str(to_email or "").strip()
    if not to_email:
        return False
    db = get_db()
    host = (os.environ.get("SMTP_HOST") or "").strip()
    stored_body = body
    if current_app.config.get("IS_PRODUCTION"):
        # Ne jamais conserver les liens de vérification/réinitialisation en clair dans la base.
        stored_body = re.sub(r"https?://\S+", "[lien masqué]", body)
    try:
        db.execute(
            "INSERT INTO email_outbox (to_email, subject, body) VALUES (?, ?, ?)",
            (to_email, subject[:200], stored_body),
        )
        db.commit()
    except Exception:
        db.rollback()
    if not host:
        current_app.logger.info("E-mail non envoyé (SMTP non configuré) à %s : %s", to_email, subject)
        return False
    try:
        port = int(os.environ.get("SMTP_PORT") or "587")
    except ValueError:
        port = 587
    username = (os.environ.get("SMTP_USER") or "").strip()
    password = os.environ.get("SMTP_PASSWORD") or ""
    sender = get_mail_from()
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(body)
    try:
        if os.environ.get("SMTP_SSL") == "1":
            with smtplib.SMTP_SSL(host, port, timeout=15) as server:
                if username:
                    server.login(username, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as server:
                if os.environ.get("SMTP_STARTTLS", "1") != "0":
                    server.starttls()
                if username:
                    server.login(username, password)
                server.send_message(msg)
        return True
    except Exception:
        current_app.logger.exception("Échec d'envoi d'e-mail à %s", to_email)
        return False


def absolute_url(endpoint: str, **values) -> str:
    return app_base_url() + url_for(endpoint, **values)
