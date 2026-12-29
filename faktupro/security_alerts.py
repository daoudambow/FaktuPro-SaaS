"""Alertes de sécurité par e-mail (tentatives de connexion bloquées)."""
from __future__ import annotations

import threading
import time
from datetime import datetime

from .emails import app_base_url, send_email
from .utils import clean_line

LOGIN_LOCKOUT_SUBJECT = "Sécurité Reglano : plusieurs tentatives de connexion ont été bloquées"

_ALERT_COOLDOWN_SECONDS = 3600
_ALERT_CACHE_TTL_SECONDS = 24 * 3600

_recent_alerts: dict[str, float] = {}
_recent_alerts_lock = threading.Lock()


def _reset_alert_cache_for_tests() -> None:
    """Vide le cache anti-spam en mémoire (usage réservé aux tests)."""
    with _recent_alerts_lock:
        _recent_alerts.clear()


def send_security_alert_email(
    app,
    to_email: str,
    subject: str,
    body_text: str,
    alert_key: str,
) -> bool:
    """Envoie une alerte de sécurité au compte ciblé, au plus une fois par heure."""
    try:
        recipient = str(to_email or "").strip()
        if not recipient or "@" not in recipient or len(recipient) > 254:
            return False
        if "\r" in recipient or "\n" in recipient:
            return False

        key = str(alert_key or "").strip()
        if not key:
            return False

        now = time.time()
        with _recent_alerts_lock:
            stale_keys = [
                cache_key
                for cache_key, timestamp in _recent_alerts.items()
                if now - timestamp > _ALERT_CACHE_TTL_SECONDS
            ]
            for cache_key in stale_keys:
                _recent_alerts.pop(cache_key, None)
            last = _recent_alerts.get(key)
            if last is not None and (now - last) < _ALERT_COOLDOWN_SECONDS:
                return False
            _recent_alerts[key] = now

        clean_subject = str(subject or "").replace("\r", " ").replace("\n", " ").strip()
        clean_body = str(body_text or "")
        try:
            return bool(send_email(recipient, clean_subject, clean_body))
        except Exception:
            try:
                if app is not None and hasattr(app, "logger"):
                    app.logger.warning("Alerte e-mail sécurité non envoyée")
            except Exception:
                pass
            return False
    except Exception:
        return False


def build_login_lockout_alert_body(email: str, ip: str = "") -> str:
    """Construit le texte brut d'alerte de verrouillage (sans secret ni Host)."""
    event_time = datetime.now().strftime("%d/%m/%Y à %H:%M")
    try:
        login_url = app_base_url().rstrip("/") + "/login"
    except Exception:
        login_url = "/login"
    clean_ip = clean_line(ip, 64) if ip else ""
    lines = [
        "Bonjour,",
        "",
        "Plusieurs tentatives de connexion infructueuses ont été détectées sur le compte associé à cette adresse e-mail :",
        str(email or ""),
        "",
        "Par précaution, une protection temporaire a été activée pour bloquer ces essais.",
        f"Date et heure approximatives de l'événement : {event_time}",
    ]
    if clean_ip:
        lines.append(f"Adresse IP d'origine : {clean_ip}")
    lines.extend(
        [
            "",
            "Si vous étiez à l’origine de ces essais, ignorez simplement ce message. Sinon, nous vous recommandons de changer votre mot de passe et de vérifier votre code de sécurité à deux facteurs (2FA).",
            "",
            f"Accéder à Reglano en toute sécurité : {login_url}",
            "",
            "L'équipe Reglano",
        ]
    )
    return "\n".join(lines)
