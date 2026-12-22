"""Supervision applicative : alertes webhook et métriques de santé."""
from __future__ import annotations

import json
import os
import threading
import urllib.request


def _webhook_url(app=None) -> str:
    if app is not None:
        configured = app.config.get("ALERT_WEBHOOK_URL")
        if configured:
            return str(configured).strip()
    return (os.environ.get("ALERT_WEBHOOK_URL") or "").strip()


def notify_alert(app, title: str, details: str = "") -> None:
    """Envoie une alerte (webhook Slack/Teams/générique) sans bloquer la requête."""
    url = _webhook_url(app)
    message = f"[FaktuPro] {title}" + (f"\n{details}" if details else "")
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
