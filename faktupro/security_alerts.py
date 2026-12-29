"""Alertes de sécurité par e-mail pour les tentatives de connexion bloquées."""
from __future__ import annotations

import threading
import time
from datetime import datetime

from .emails import app_base_url, send_email
from .utils import clean_line, is_valid_email

ALERT_KINDS = ("login_lockout", "login_suspicious")
ALERT_SUBJECT = "Alerte de sécurité Reglano : tentative de connexion bloquée sur votre compte"

_COOLDOWN_SECONDS = 3600
_CACHE_TTL_SECONDS = 24 * 3600

_last_alert_times: dict[tuple[str, str], float] = {}
_alert_lock = threading.Lock()


def _reset_alert_cache_for_tests() -> None:
    """Vide le cache anti-spam en mémoire (usage réservé aux tests)."""
    with _alert_lock:
        _last_alert_times.clear()


def _build_alert_body(email: str, context_info: dict | None) -> str:
    now = time.time()
    event_time = datetime.fromtimestamp(now).strftime("%d/%m/%Y à %H:%M")
    ip = ""
    if isinstance(context_info, dict):
        raw_ip = context_info.get("ip") or context_info.get("ip_address") or ""
        if raw_ip:
            ip = clean_line(raw_ip, 64)
    login_url = app_base_url().rstrip("/") + "/login"
    lines = [
        "Bonjour,",
        "",
        "Notre système a détecté et bloqué plusieurs tentatives de connexion infructueuses sur le compte associé à cette adresse e-mail :",
        email,
        "",
        f"Date et heure approximatives de l'événement : {event_time}",
    ]
    if ip:
        lines.append(f"Adresse IP d'origine : {ip}")
    lines.extend(
        [
            "",
            f"Accéder à Reglano en toute sécurité : {login_url}",
            "",
            "Si vous étiez à l'origine de ces essais, ignorez simplement ce message. Sinon, nous vous recommandons de changer votre mot de passe et de vérifier votre code de sécurité à deux facteurs (2FA).",
            "",
            "L'équipe Reglano",
        ]
    )
    return "\n".join(lines)


def _notify_login_security_alert(
    kind: str,
    email_key: str | None,
    context_info: dict | None = None,
) -> bool:
    if kind not in ALERT_KINDS:
        return False

    email = clean_line(email_key or "", 180).strip()
    if not email or not is_valid_email(email):
        return False

    key = (kind, email.lower())
    now = time.time()
    with _alert_lock:
        stale_keys = [
            cache_key
            for cache_key, timestamp in _last_alert_times.items()
            if now - timestamp > _CACHE_TTL_SECONDS
        ]
        for stale_key in stale_keys:
            _last_alert_times.pop(stale_key, None)
        last = _last_alert_times.get(key)
        if last is not None and now - last <= _COOLDOWN_SECONDS:
            return False
        # Réservé au compte ciblé : aucun envoi en boucle aux autres membres.
        _last_alert_times[key] = now

    body = _build_alert_body(email, context_info)
    try:
        send_email(email, ALERT_SUBJECT, body)
        return True
    except Exception:
        return False


def notify_login_security_alert(
    kind: str,
    email_key: str | None,
    context_info: dict | None = None,
) -> bool:
    """Envoie au plus une alerte par heure et par compte ciblé.

    Une erreur d'envoi ou de construction ne doit jamais perturber la connexion.
    """
    try:
        return _notify_login_security_alert(kind, email_key, context_info)
    except Exception:
        return False
