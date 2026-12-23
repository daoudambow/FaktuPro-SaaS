"""Jetons à usage unique : vérification e-mail, mot de passe et invitations."""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone


def hash_token(raw: str) -> str:
    return hashlib.sha256(str(raw or "").encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def create_auth_token(db, user_id: int, purpose: str, hours: int = 24) -> str:
    raw = secrets.token_urlsafe(32)
    expires = _utc_now() + timedelta(hours=hours)
    db.execute(
        "INSERT INTO auth_tokens (user_id, purpose, token_hash, expires_at) VALUES (?, ?, ?, ?)",
        (user_id, purpose, hash_token(raw), _iso(expires)),
    )
    return raw


def find_auth_token(db, raw: str, purpose: str):
    return db.execute(
        """
        SELECT * FROM auth_tokens
        WHERE token_hash = ? AND purpose = ? AND used_at IS NULL AND expires_at > datetime('now')
        """,
        (hash_token(raw), purpose),
    ).fetchone()


def consume_auth_token(db, raw: str, purpose: str):
    row = db.execute(
        """
        SELECT * FROM auth_tokens
        WHERE token_hash = ? AND purpose = ? AND used_at IS NULL AND expires_at > datetime('now')
        """,
        (hash_token(raw), purpose),
    ).fetchone()
    if not row:
        return None
    db.execute("UPDATE auth_tokens SET used_at = datetime('now') WHERE id = ?", (row["id"],))
    return row


def invalidate_auth_tokens(db, user_id: int, purpose: str) -> None:
    """Invalide tous les jetons encore valides d'un utilisateur pour un usage donné."""
    db.execute(
        "UPDATE auth_tokens SET used_at = datetime('now') WHERE user_id = ? AND purpose = ? AND used_at IS NULL",
        (user_id, purpose),
    )


def create_invitation(db, company_id: int, email: str, role: str, invited_by: int, hours: int = 72) -> str:
    raw = secrets.token_urlsafe(32)
    expires = _utc_now() + timedelta(hours=hours)
    db.execute(
        """
        INSERT INTO invitations (company_id, email, role, token_hash, invited_by, expires_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (company_id, email.lower(), role, hash_token(raw), invited_by, _iso(expires)),
    )
    return raw


def find_invitation(db, raw: str):
    return db.execute(
        """
        SELECT i.*, c.name AS company_name, c.base_currency, u.name AS inviter_name
        FROM invitations i
        JOIN companies c ON c.id = i.company_id
        LEFT JOIN users u ON u.id = i.invited_by
        WHERE i.token_hash = ? AND i.accepted_at IS NULL AND i.expires_at > datetime('now')
        """,
        (hash_token(raw),),
    ).fetchone()
