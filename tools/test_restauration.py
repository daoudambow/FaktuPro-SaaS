"""Vérifie qu'une sauvegarde se restaure, sans toucher à la base de production.

SQLite     : python tools/test_restauration.py FICHIER.fpbackup
PostgreSQL : python tools/test_restauration.py FICHIER.fpbackup --base-test postgresql://...  (base VIDE)
La clé est lue dans BACKUP_ENCRYPTION_KEY.
"""
import argparse
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from faktupro import backups, db as db_module  # noqa: E402

TABLES = ("users", "companies", "clients", "products", "invoices", "payments")


def drill(backup_file: str, test_dsn: str = "", key: str | None = None) -> dict:
    key = key or (os.environ.get("BACKUP_ENCRYPTION_KEY") or "").strip()
    if not key:
        raise RuntimeError("Définissez BACKUP_ENCRYPTION_KEY ou passez la clé en paramètre.")
    blob = backups.decrypt_bytes(Path(backup_file).read_bytes(), key)
    if blob.startswith(b"SQLite format 3"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "restauration.sqlite"
            path.write_bytes(blob)
            conn = sqlite3.connect(path)
            try:
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("Base restaurée corrompue.")
                return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
            finally:
                conn.close()

    import psycopg

    if not test_dsn:
        raise RuntimeError("Indiquez --base-test : une base PostgreSQL vide, réservée à cet essai.")
    if test_dsn == (os.environ.get("DATABASE_URL") or "").strip():
        raise RuntimeError("Refus : la base d'essai est la base de l'application.")
    with psycopg.connect(test_dsn, prepare_threshold=None) as conn:
        exists = conn.execute("SELECT to_regclass('public.users')").fetchone()[0]
        if exists and conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            raise RuntimeError("Refus : la base d'essai contient déjà des utilisateurs.")
    payload = backups._validate_pg_payload(blob)
    db_module.init_db("", dsn=test_dsn)
    backups._pg_restore_payload(test_dsn, payload)
    result = {}
    with psycopg.connect(test_dsn, prepare_threshold=None) as conn:
        for table in TABLES:
            result[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            if result[table] != len(payload["tables"][table]["rows"]):
                raise RuntimeError(f"Écart de restauration sur la table {table}.")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("fichier")
    parser.add_argument("--base-test", default="")
    args = parser.parse_args()
    print("Restauration réussie :", drill(args.fichier, args.base_test))
