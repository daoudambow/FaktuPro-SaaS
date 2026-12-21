"""Point d'entrée WSGI / développement pour FaktuPro."""
from __future__ import annotations

import os

from faktupro import create_app

app = create_app()


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("PORT", "5000"))
    except ValueError:
        port = 5000
    debug = (os.environ.get("FLASK_DEBUG") or "").strip().lower() in ("1", "true", "yes", "on")
    app.run(host=host, port=port, debug=debug)
