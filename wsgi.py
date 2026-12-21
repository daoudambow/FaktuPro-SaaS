"""Point d'entrée WSGI pour un serveur de production (gunicorn, waitress…)."""
from __future__ import annotations

from app import app

__all__ = ["app"]
