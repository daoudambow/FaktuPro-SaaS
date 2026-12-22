"""Stockage des logos : disque local, base de données ou bucket S3 privé (optionnel)."""
from __future__ import annotations

import mimetypes
import os
from pathlib import Path

from .utils import branding_dir

ALLOWED_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def backend_name() -> str:
    return (os.environ.get("STORAGE_BACKEND") or "local").strip().lower()


def _s3_settings() -> dict:
    bucket = (os.environ.get("S3_BUCKET") or "").strip()
    if not bucket:
        raise RuntimeError("S3_BUCKET est obligatoire lorsque STORAGE_BACKEND=s3.")
    return {
        "bucket": bucket,
        "region": (os.environ.get("S3_REGION") or "auto").strip(),
        "endpoint_url": (os.environ.get("S3_ENDPOINT_URL") or "").strip() or None,
        "access_key": (os.environ.get("S3_ACCESS_KEY_ID") or "").strip() or None,
        "secret_key": (os.environ.get("S3_SECRET_ACCESS_KEY") or "").strip() or None,
        "prefix": (os.environ.get("S3_PREFIX") or "branding").strip().strip("/"),
        "sse": (os.environ.get("S3_SERVER_SIDE_ENCRYPTION") or "AES256").strip(),
    }


def _s3_client():
    try:
        import boto3
    except ImportError as exc:
        raise RuntimeError("Le paquet boto3 est requis pour STORAGE_BACKEND=s3.") from exc
    settings = _s3_settings()
    kwargs = {"region_name": settings["region"]}
    if settings["endpoint_url"]:
        kwargs["endpoint_url"] = settings["endpoint_url"]
    if settings["access_key"] and settings["secret_key"]:
        kwargs["aws_access_key_id"] = settings["access_key"]
        kwargs["aws_secret_access_key"] = settings["secret_key"]
    return boto3.client("s3", **kwargs), settings


def _safe_filename(filename: str) -> str:
    name = Path(str(filename or "")).name
    if not name or name.startswith(".") or "/" in name or "\\" in name:
        raise ValueError("Nom de fichier invalide.")
    return name


def _s3_key(company_id: int, filename: str, prefix: str) -> str:
    return f"{prefix}/company_{int(company_id)}/{_safe_filename(filename)}"


def _content_type(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix in ALLOWED_CONTENT_TYPES:
        return ALLOWED_CONTENT_TYPES[suffix]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def _db_save(company_id: int, name: str, blob: bytes) -> None:
    from .db import get_db

    db = get_db()
    db.execute(
        "INSERT INTO branding_files (company_id, filename, content_type, data) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(company_id, filename) DO UPDATE SET content_type = excluded.content_type, "
        "data = excluded.data, updated_at = datetime('now')",
        (int(company_id), name, _content_type(name), blob),
    )
    db.commit()


def _db_read(company_id: int, name: str) -> tuple[bytes, str] | None:
    from .db import get_db

    row = get_db().execute(
        "SELECT content_type, data FROM branding_files WHERE company_id = ? AND filename = ?",
        (int(company_id), name),
    ).fetchone()
    if not row or row["data"] is None:
        return None
    data = bytes(row["data"])
    if not data:
        return None
    return data, row["content_type"] or _content_type(name)


def _db_delete(company_id: int, name: str) -> None:
    from .db import get_db

    db = get_db()
    db.execute(
        "DELETE FROM branding_files WHERE company_id = ? AND filename = ?",
        (int(company_id), name),
    )
    db.commit()


def save_logo(company_id: int, filename: str, blob: bytes) -> str:
    name = _safe_filename(filename)
    backend = backend_name()
    if backend == "db":
        _db_save(company_id, name, blob)
        return name
    if backend == "s3":
        client, settings = _s3_client()
        extra = {"ContentType": _content_type(name), "CacheControl": "no-store"}
        if settings["sse"]:
            extra["ServerSideEncryption"] = settings["sse"]
        # Aucune ACL publique : le bucket doit rester privé (Block Public Access).
        client.put_object(
            Bucket=settings["bucket"],
            Key=_s3_key(company_id, name, settings["prefix"]),
            Body=blob,
            **extra,
        )
        return name
    folder = branding_dir(company_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(blob)
    return name


def read_logo(company_id: int, filename: str) -> tuple[bytes, str] | None:
    try:
        name = _safe_filename(filename)
    except ValueError:
        return None
    backend = backend_name()
    if backend == "db":
        return _db_read(company_id, name)
    if backend == "s3":
        client, settings = _s3_client()
        try:
            response = client.get_object(
                Bucket=settings["bucket"],
                Key=_s3_key(company_id, name, settings["prefix"]),
            )
        except Exception:
            return None
        body = response.get("Body")
        data = body.read() if body is not None else b""
        content_type = response.get("ContentType") or _content_type(name)
        return (data, content_type) if data else None
    path = branding_dir(company_id) / name
    if not path.is_file():
        return None
    try:
        return path.read_bytes(), _content_type(name)
    except OSError:
        return None


def delete_logo(company_id: int, filename: str) -> None:
    if not filename:
        return
    try:
        name = _safe_filename(filename)
    except ValueError:
        return
    backend = backend_name()
    if backend == "db":
        try:
            _db_delete(company_id, name)
        except Exception:
            pass
        return
    if backend == "s3":
        try:
            client, settings = _s3_client()
            client.delete_object(
                Bucket=settings["bucket"],
                Key=_s3_key(company_id, name, settings["prefix"]),
            )
        except Exception:
            pass
        return
    try:
        (branding_dir(company_id) / name).unlink()
    except OSError:
        pass
