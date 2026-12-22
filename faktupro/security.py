"""Sécurité des comptes : 2FA TOTP, codes de secours, sessions et chiffrement."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

from flask import current_app, session

TOTP_STEP = 30
TOTP_DIGITS = 6
BACKUP_CODE_COUNT = 8
SESSION_TOUCH_SECONDS = 60


# ---------------------------------------------------------------------------
# TOTP (RFC 6238, SHA1, 6 chiffres, pas de 30 s)
# ---------------------------------------------------------------------------
def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _decode_secret(secret: str) -> bytes:
    raw = str(secret or "").strip().upper().replace(" ", "")
    padding = "=" * ((8 - len(raw) % 8) % 8)
    return base64.b32decode(raw + padding)


def _totp_for_step(secret: str, step: int) -> str:
    key = _decode_secret(secret)
    digest = hmac.new(key, struct.pack(">Q", int(step)), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10 ** TOTP_DIGITS)).zfill(TOTP_DIGITS)


def totp_code(secret: str, for_time: float | None = None) -> str:
    moment = time.time() if for_time is None else float(for_time)
    return _totp_for_step(secret, int(moment // TOTP_STEP))


def verify_totp_step(secret: str, code: str, for_time: float | None = None, window: int = 1) -> int | None:
    """Retourne le pas TOTP validé, ou None si le code est incorrect."""
    candidate = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(candidate) != TOTP_DIGITS:
        return None
    moment = time.time() if for_time is None else float(for_time)
    current = int(moment // TOTP_STEP)
    try:
        for offset in range(-window, window + 1):
            step = current + offset
            if hmac.compare_digest(_totp_for_step(secret, step), candidate):
                return step
    except Exception:
        return None
    return None


def verify_totp(secret: str, code: str, for_time: float | None = None, window: int = 1) -> bool:
    return verify_totp_step(secret, code, for_time=for_time, window=window) is not None


def otpauth_uri(secret: str, account: str, issuer: str = "FaktuPro") -> str:
    label = quote(f"{issuer}:{account}", safe="")
    return (
        f"otpauth://totp/{label}?secret={quote(secret, safe='')}"
        f"&issuer={quote(issuer, safe='')}&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP}"
    )


def qr_data_uri(text: str) -> str:
    try:
        import segno

        return segno.make(text, error="m").svg_data_uri(scale=4)
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Chiffrement des secrets TOTP au repos (clé dérivée de SECRET_KEY)
# ---------------------------------------------------------------------------
def _fernet():
    from cryptography.fernet import Fernet

    material = (
        str(current_app.config.get("ENCRYPTION_KEY") or current_app.config.get("SECRET_KEY") or "")
        + "|faktupro-totp"
    ).encode("utf-8")
    key = base64.urlsafe_b64encode(hashlib.sha256(material).digest())
    return Fernet(key)


def seal_secret(raw: str) -> str:
    token = _fernet().encrypt(str(raw).encode("utf-8")).decode("ascii")
    return "enc:" + token


def unseal_secret(value: str) -> str:
    text = str(value or "")
    if not text:
        return ""
    if not text.startswith("enc:"):
        return text
    try:
        from cryptography.fernet import InvalidToken

        return _fernet().decrypt(text[4:].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError):
        return ""


# ---------------------------------------------------------------------------
# Codes de secours à usage unique
# ---------------------------------------------------------------------------
def _normalize_backup_code(code: str) -> str:
    return "".join(ch for ch in str(code or "").upper() if ch.isalnum())


def hash_backup_code(code: str) -> str:
    return hashlib.sha256(_normalize_backup_code(code).encode("utf-8")).hexdigest()


def generate_backup_codes(count: int = BACKUP_CODE_COUNT) -> list[str]:
    codes = []
    for _ in range(count):
        raw = secrets.token_hex(5).upper()
        codes.append(f"{raw[:5]}-{raw[5:]}")
    return codes


def store_backup_codes(db, user_id: int, codes: list[str]) -> None:
    db.execute("DELETE FROM user_backup_codes WHERE user_id = ?", (user_id,))
    for code in codes:
        db.execute(
            "INSERT INTO user_backup_codes (user_id, code_hash) VALUES (?, ?)",
            (user_id, hash_backup_code(code)),
        )


def consume_backup_code(db, user_id: int, code: str) -> bool:
    normalized = _normalize_backup_code(code)
    if len(normalized) < 8:
        return False
    cur = db.execute(
        "UPDATE user_backup_codes SET used_at = datetime('now') "
        "WHERE user_id = ? AND code_hash = ? AND used_at IS NULL",
        (user_id, hash_backup_code(normalized)),
    )
    return cur.rowcount > 0


def remaining_backup_codes(db, user_id: int) -> int:
    row = db.execute(
        "SELECT COUNT(*) FROM user_backup_codes WHERE user_id = ? AND used_at IS NULL",
        (user_id,),
    ).fetchone()
    return int(row[0] if row else 0)


# ---------------------------------------------------------------------------
# Sessions serveur (liste, révocation, expiration d'inactivité)
# ---------------------------------------------------------------------------
def new_session_id() -> str:
    return secrets.token_urlsafe(24)


def start_user_session(db, user, epoch: int, company_id: int | None = None, ip: str = "", user_agent: str = "") -> str:
    """Ouvre une session serveur et remplit le cookie de session signé."""
    session_id = new_session_id()
    session.clear()
    session.permanent = True
    session["_csrf"] = secrets.token_urlsafe(32)
    session["user_id"] = int(user["id"])
    session["session_epoch"] = int(epoch)
    session["session_id"] = session_id
    if company_id:
        session["company_id"] = int(company_id)
    start_session_record(db, user["id"], session_id, ip, user_agent)
    return session_id


def start_session_record(db, user_id: int, session_id: str, ip: str = "", user_agent: str = "") -> None:
    db.execute(
        "INSERT INTO user_sessions (session_id, user_id, ip, user_agent) VALUES (?, ?, ?, ?)",
        (session_id, user_id, str(ip or "")[:80], str(user_agent or "")[:300]),
    )


def touch_session(db, user_id: int, session_id: str, idle_minutes: int) -> bool:
    """Vérifie qu'une session est active et non expirée ; met à jour last_seen_at."""
    if not session_id:
        return False
    row = db.execute(
        "SELECT id, revoked_at, last_seen_at, "
        "(julianday('now') - julianday(last_seen_at)) * 1440.0 AS idle_minutes "
        "FROM user_sessions WHERE session_id = ? AND user_id = ?",
        (session_id, user_id),
    ).fetchone()
    if not row or row["revoked_at"]:
        return False
    try:
        idle = float(row["idle_minutes"] or 0)
    except (TypeError, ValueError):
        idle = 0.0
    if idle_minutes and idle > float(idle_minutes):
        db.execute("UPDATE user_sessions SET revoked_at = datetime('now') WHERE id = ?", (row["id"],))
        return False
    db.execute(
        "UPDATE user_sessions SET last_seen_at = datetime('now') "
        "WHERE id = ? AND last_seen_at < datetime('now', ?)",
        (row["id"], f"-{SESSION_TOUCH_SECONDS} seconds"),
    )
    return True


def list_sessions(db, user_id: int, limit: int = 20):
    return db.execute(
        "SELECT id, session_id, ip, user_agent, created_at, last_seen_at, revoked_at "
        "FROM user_sessions WHERE user_id = ? ORDER BY "
        "CASE WHEN revoked_at IS NULL THEN 0 ELSE 1 END, last_seen_at DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()


def revoke_session(db, user_id: int, session_id: str) -> bool:
    cur = db.execute(
        "UPDATE user_sessions SET revoked_at = datetime('now') "
        "WHERE user_id = ? AND session_id = ? AND revoked_at IS NULL",
        (user_id, session_id),
    )
    return cur.rowcount > 0


def revoke_all_sessions(db, user_id: int, keep_session_id: str | None = None) -> None:
    if keep_session_id:
        db.execute(
            "UPDATE user_sessions SET revoked_at = datetime('now') "
            "WHERE user_id = ? AND session_id != ? AND revoked_at IS NULL",
            (user_id, keep_session_id),
        )
    else:
        db.execute(
            "UPDATE user_sessions SET revoked_at = datetime('now') "
            "WHERE user_id = ? AND revoked_at IS NULL",
            (user_id,),
        )


def purge_old_sessions(db, days: int = 90) -> None:
    try:
        db.execute(
            "DELETE FROM user_sessions WHERE revoked_at IS NOT NULL AND revoked_at < datetime('now', ?)",
            (f"-{int(days)} days",),
        )
    except Exception:
        pass
