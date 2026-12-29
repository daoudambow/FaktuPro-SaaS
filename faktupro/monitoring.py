"""Supervision applicative : alertes webhook et métriques de santé."""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request

from flask import has_app_context

from .emails import send_email

_MONITOR_ALERT_COOLDOWN_SECONDS = 3600
_MONITOR_ALERT_CACHE_TTL_SECONDS = 24 * 3600

_recent_monitor_alerts: dict[tuple[str, str], float] = {}
_recent_monitor_alerts_lock = threading.Lock()


def _reset_monitor_alert_cache_for_tests() -> None:
    """Vide le cache anti-spam des alertes techniques (usage réservé aux tests)."""
    with _recent_monitor_alerts_lock:
        _recent_monitor_alerts.clear()


def _webhook_url(app=None) -> str:
    if app is not None:
        configured = app.config.get("ALERT_WEBHOOK_URL")
        if configured:
            return str(configured).strip()
    return (os.environ.get("ALERT_WEBHOOK_URL") or "").strip()


def _notify_alert_email(app, title: str, details: str = "") -> None:
    """Envoie l'alerte technique par e-mail si ALERT_EMAIL_TO est configurée."""
    to_email = (os.environ.get("ALERT_EMAIL_TO") or "").strip()
    if not to_email or "@" not in to_email or len(to_email) > 254:
        return
    if "\r" in to_email or "\n" in to_email:
        return

    cache_key = ("monitor_alert", str(title or ""))
    now = time.time()
    with _recent_monitor_alerts_lock:
        stale_keys = [
            cache
            for cache, timestamp in _recent_monitor_alerts.items()
            if now - timestamp > _MONITOR_ALERT_CACHE_TTL_SECONDS
        ]
        for cache in stale_keys:
            _recent_monitor_alerts.pop(cache, None)
        last = _recent_monitor_alerts.get(cache_key)
        if last is not None and (now - last) < _MONITOR_ALERT_COOLDOWN_SECONDS:
            return
        _recent_monitor_alerts[cache_key] = now

    clean_title = str(title or "").replace("\r", " ").replace("\n", " ").strip()
    subject = f"[Reglano Alerte] {clean_title}"
    body = str(details or "")
    try:
        if has_app_context() or app is None:
            send_email(to_email, subject, body)
        else:
            with app.app_context():
                send_email(to_email, subject, body)
    except Exception:
        try:
            if app is not None and hasattr(app, "logger"):
                app.logger.warning("Alerte e-mail technique non envoyée")
        except Exception:
            pass


def notify_alert(app, title: str, details: str = "") -> None:
    """Envoie une alerte (webhook Slack/Teams/générique) sans bloquer la requête."""
    try:
        _notify_alert_email(app, title, details)
    except Exception:
        pass
    url = _webhook_url(app)
    message = f"[Reglano] {title}" + (f"\n{details}" if details else "")
    if not url:
        try:
            app.logger.warning("ALERTE : %s", message)
        except Exception:
            pass
        return

    def _send():
        payload = json.dumps({"text": message}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5):
                pass
        except Exception:
            try:
                app.logger.exception("Envoi de l'alerte webhook impossible")
            except Exception:
                pass

    threading.Thread(target=_send, name="faktupro-alert", daemon=True).start()
