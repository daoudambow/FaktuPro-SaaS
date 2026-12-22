"""Lance les tests d'intégration PostgreSQL sur la base définie par FAKTUPRO_TEST_DATABASE_URL.

ATTENTION : le schéma public de la base ciblée est réinitialisé avant chaque test.
Utilisez une branche ou une base Neon dédiée aux tests (jamais la production).
Exemple : créer une branche « test » dans Neon et coller son DSN dans
FAKTUPRO_TEST_DATABASE_URL (dans .env ou dans l'environnement du terminal).
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    load_dotenv(ROOT / ".env")
    if (os.environ.get("APP_ENV") or "").strip().lower() == "production":
        raise SystemExit("Refus : APP_ENV=production dans .env, tests PostgreSQL annulés.")
    dsn = (os.environ.get("FAKTUPRO_TEST_DATABASE_URL") or "").strip()
    if not dsn:
        raise SystemExit(
            "FAKTUPRO_TEST_DATABASE_URL est requis (branche/base Neon dédiée aux tests). "
            "Ne pointez jamais cette variable vers la base de production."
        )
    env = dict(os.environ, FAKTUPRO_TEST_DATABASE_URL=dsn)
    targets = sys.argv[1:] or ["tests.test_postgres"]
    return subprocess.call([sys.executable, "-m", "unittest", *targets, "-v"], cwd=str(ROOT), env=env)


if __name__ == "__main__":
    raise SystemExit(main())
