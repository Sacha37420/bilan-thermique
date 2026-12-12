FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE 8000
# gunicorn et non runserver (serveur de développement). Réglages et raisons :
# gunicorn.conf.py.
# `enregistrer_ia` envoie lab-ai.json à oauth-hub (contrat modal-ia I1.4) ; il ne
# fait jamais échouer le démarrage ; un échec de migrate, si (gunicorn ne démarre pas).
CMD ["sh", "-c", "python manage.py migrate --no-input && { python manage.py enregistrer_ia || true; } && exec gunicorn -c gunicorn.conf.py config.wsgi:application"]
