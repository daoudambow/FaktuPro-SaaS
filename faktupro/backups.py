"""Sauvegardes SQLite chiffrées (AES-GCM), rétention et restauration vérifiée."""
from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from flask import current_app

MAGIC = b"FPBK1"
BACKUP_SUFFIX = ".fpbackup"
_LOCK = threading.Lock()
_LAST_CHECK = 0.0


def _resolve_key_material(key: str | None = None) -> bytes:
    if key is None:
        key = current_app.config.get("BACKUP_ENCRYPTION_KEY") or ""
        if not key:
            key = current_app.config.get("ENCRYPTION_KEY") or current_app.config.get("SECRET_KEY") or ""
    if not key:
        raise RuntimeError("Clé de chiffrement des sauvegardes absente.")
    return hashlib.sha256((str(key) + "|faktupro-backup-v1").encode("utf-8")).digest()


def encrypt_bytes(data: bytes, key: str | None = None) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(_resolve_key_material(key)).encrypt(nonce, data, b"faktupro-backup-v1")
    return MAGIC + nonce + ciphertext


def decrypt_bytes(payload: bytes, key: str | None = None) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not payload.startswith(MAGIC) or len(payload) < len(MAGIC) + 12 + 16:
        raise ValueError("Format de sauvegarde invalide.")
    nonce = payload[len(MAGIC):len(MAGIC) + 12]
    ciphertext = payload[len(MAGIC) + 12:]
    try:
        return AESGCM(_resolve_key_material(key)).decrypt(nonce, ciphertext, b"faktupro-backup-v1")
    except InvalidTag as exc:
        raise ValueError("Clé de sauvegarde incorrecte ou fichier corrompu.") from exc


def _database_path(database_path: str | None = None) -> str:
    path = database_path if database_path is not None else current_app.config.get("DATABASE", "")
    if not path or path == ":memory:":
        raise ValueError("Sauvegarde impossible pour une base en mémoire.")
    return str(path)


def backup_directory(database_path: str | None = None, backup_dir: str | None = None) -> Path:
    configured = backup_dir if backup_dir is not None else (current_app.config.get("BACKUP_DIR") or "")
    if configured:
        return Path(configured)
    db_path = Path(_database_path(database_path))
    return db_path.parent / "backups"


def _snapshot_sqlite(db_path: str, destination: Path) -> None:
    source = sqlite3.connect(db_path, timeout=20)
    target = sqlite3.connect(str(destination))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def _prune(backup_dir: Path, keep: int) -> list[Path]:
    if keep <= 0:
        return []
    files = sorted(
        backup_dir.glob(f"faktupro-*{BACKUP_SUFFIX}"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    removed = []
    for old in files[keep:]:
        try:
            old.unlink()
            removed.append(old)
        except OSError:
            pass
    return removed


def create_backup(
    database_path: str | None = None,
    backup_dir: str | None = None,
    key: str | None = None,
    keep: int | None = None,
) -> dict:
    """Crée une sauvegarde cohérente et chiffrée de la base SQLite."""
    db_path = _database_path(database_path)
    if not Path(db_path).exists():
        raise FileNotFoundError(f"Base introuvable : {db_path}")
    target_dir = backup_directory(db_path, backup_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    if keep is None:
        keep = int(current_app.config.get("BACKUP_KEEP", 14) or 0)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    filename = f"faktupro-{stamp}-{secrets.token_hex(3)}{BACKUP_SUFFIX}"
    final_path = target_dir / filename

    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / "snapshot.sqlite"
        _snapshot_sqlite(db_path, snapshot)
        raw = snapshot.read_bytes()
        # Vérifie l'intégrité avant de chiffrer.
        check = sqlite3.connect(str(snapshot))
        try:
            result = check.execute("PRAGMA integrity_check").fetchone()
        finally:
            check.close()
        if not result or str(result[0]).lower() != "ok":
            raise ValueError("La sauvegarde SQLite a échoué au contrôle d'intégrité.")
        encrypted = encrypt_bytes(raw, key)
        tmp_path = target_dir / f".{filename}.tmp"
        tmp_path.write_bytes(encrypted)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, final_path)

    removed = _prune(target_dir, keep)
    return {
        "path": str(final_path),
        "name": filename,
        "size": final_path.stat().st_size,
        "sha256": hashlib.sha256(encrypted).hexdigest(),
        "removed": [str(item) for item in removed],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def list_backups(backup_dir: str | None = None, database_path: str | None = None) -> list[dict]:
    target_dir = backup_directory(database_path, backup_dir)
    if not target_dir.exists():
        return []
    items = []
    for path in sorted(target_dir.glob(f"faktupro-*{BACKUP_SUFFIX}"), key=lambda p: p.stat().st_mtime, reverse=True):
        stat = path.stat()
        items.append({
            "name": path.name,
            "path": str(path),
            "size": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        })
    return items


def _validate_sqlite(blob: bytes) -> None:
    if not blob.startswith(b"SQLite format 3\x00"):
        raise ValueError("Le fichier restauré n'est pas une base SQLite valide.")
    with tempfile.TemporaryDirectory() as tmp:
        candidate = Path(tmp) / "candidate.sqlite"
        candidate.write_bytes(blob)
        conn = sqlite3.connect(str(candidate))
        try:
            result = conn.execute("PRAGMA integrity_check").fetchone()
            if not result or str(result[0]).lower() != "ok":
                raise ValueError("La base restaurée a échoué au contrôle d'intégrité.")
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        finally:
            conn.close()
    missing = {"users", "companies", "invoices", "schema_migrations"} - tables
    if missing:
        raise ValueError("Sauvegarde incomplète : tables manquantes " + ", ".join(sorted(missing)))


def verify_backup(backup_file: str, key: str | None = None) -> dict:
    """Déchiffre et contrôle une sauvegarde sans modifier la base courante."""
    path = Path(backup_file)
    if not path.exists():
        raise FileNotFoundError(f"Sauvegarde introuvable : {backup_file}")
    blob = decrypt_bytes(path.read_bytes(), key)
    _validate_sqlite(blob)
    return {"path": str(path), "size": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}


def restore_backup(
    backup_file: str,
    target_path: str | None = None,
    key: str | None = None,
    safety_copy: bool = True,
) -> dict:
    """Restaure une sauvegarde chiffrée de façon atomique après validation."""
    source = Path(backup_file)
    if not source.exists():
        raise FileNotFoundError(f"Sauvegarde introuvable : {backup_file}")
    blob = decrypt_bytes(source.read_bytes(), key)
    _validate_sqlite(blob)
    target = Path(_database_path(target_path))
    target.parent.mkdir(parents=True, exist_ok=True)

    safety = ""
    if safety_copy and target.exists():
        safety_path = target.with_name(target.name + ".before-restore")
        safety_path.write_bytes(target.read_bytes())
        try:
            os.chmod(safety_path, 0o600)
        except OSError:
            pass
        safety = str(safety_path)

    tmp_path = target.with_name(f".{target.name}.restore.tmp")
    tmp_path.write_bytes(blob)
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    os.replace(tmp_path, target)
    # Les fichiers WAL/SHM de l'ancienne base ne doivent pas être réutilisés.
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(target) + suffix)
        try:
            sidecar.unlink()
        except OSError:
            pass
    return {
        "path": str(target),
        "source": str(source),
        "safety_copy": safety,
        "size": len(blob),
    }


def _latest_backup_mtime(target_dir: Path) -> float:
    if not target_dir.exists():
        return 0.0
    latest = 0.0
    for path in target_dir.glob(f"faktupro-*{BACKUP_SUFFIX}"):
        try:
            latest = max(latest, path.stat().st_mtime)
        except OSError:
            continue
    return latest


def _acquire_auto_lock(target_dir: Path) -> Path | None:
    target_dir.mkdir(parents=True, exist_ok=True)
    lock_path = target_dir / ".auto-backup.lock"
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        return lock_path
    except FileExistsError:
        try:
            if time.time() - lock_path.stat().st_mtime > 3600:
                lock_path.unlink()
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                return lock_path
        except OSError:
            return None
    return None


def run_auto_backup(force: bool = False) -> dict | None:
    """Crée une sauvegarde si l'intervalle configuré est dépassé (ou si force=True)."""
    if not current_app.config.get("AUTO_BACKUP_ENABLED", True) and not force:
        return None
    db_path = current_app.config.get("DATABASE", "")
    if not db_path or db_path == ":memory:":
        return None
    try:
        hours = float(current_app.config.get("AUTO_BACKUP_HOURS", 24) or 0)
    except (TypeError, ValueError):
        hours = 24.0
    if hours <= 0 and not force:
        return None
    target_dir = backup_directory(db_path)
    if not force and (time.time() - _latest_backup_mtime(target_dir)) < hours * 3600:
        return None
    lock_path = _acquire_auto_lock(target_dir)
    if not lock_path:
        return None
    try:
        if not force and (time.time() - _latest_backup_mtime(target_dir)) < hours * 3600:
            return None
        return create_backup(db_path, str(target_dir))
    finally:
        try:
            lock_path.unlink()
        except OSError:
            pass


def maybe_auto_backup(app) -> None:
    """Déclenche une sauvegarde automatique en arrière-plan si nécessaire."""
    global _LAST_CHECK
    if app.config.get("TESTING") and not app.config.get("AUTO_BACKUP_FORCE"):
        return
    if not app.config.get("AUTO_BACKUP_ENABLED", True):
        return
    now = time.time()
    with _LOCK:
        if now - _LAST_CHECK < 300:
            return
        _LAST_CHECK = now

    db_path = app.config.get("DATABASE", "")
    if not db_path or db_path == ":memory:":
        return
    try:
        hours = float(app.config.get("AUTO_BACKUP_HOURS", 24) or 0)
    except (TypeError, ValueError):
        hours = 24.0
    if hours <= 0:
        return
    try:
        target_dir = backup_directory(db_path, app.config.get("BACKUP_DIR") or None)
        if (time.time() - _latest_backup_mtime(target_dir)) < hours * 3600:
            return
    except Exception:
        return

    def _worker():
        try:
            with app.app_context():
                result = run_auto_backup()
                if result:
                    app.logger.info("Sauvegarde automatique créée : %s", result["path"])
        except Exception:
            app.logger.exception("Échec de la sauvegarde automatique")
            try:
                from .monitoring import notify_alert

                notify_alert(app, "Échec de la sauvegarde automatique FaktuPro", "Consultez les journaux du serveur.")
            except Exception:
                pass

    threading.Thread(target=_worker, name="faktupro-auto-backup", daemon=True).start()
