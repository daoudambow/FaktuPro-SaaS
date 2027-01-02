FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_ENV=production \
    PORT=8000

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p /app/instance

EXPOSE 8000

# Sans disque persistant (Render Free), les sauvegardes sont écrites dans un
# dossier éphémère : utilisez plutôt les snapshots/restauration Neon, ou
# téléchargez les fichiers .fpbackup hors du serveur.
CMD ["sh", "-c", "gunicorn --workers 2 --bind 0.0.0.0:${PORT:-8000} --access-logfile - --error-logfile - wsgi:app"]
