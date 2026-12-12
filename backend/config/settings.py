"""
Settings pour Bilan Thermique.
Les variables sensibles sont lues depuis le fichier .env via python-decouple.
"""
from decouple import config

# ── Sécurité ──────────────────────────────────────────────────────────────────
SECRET_KEY = config('SECRET_KEY', default='django-insecure-bilan_thermique-change-in-production')
DEBUG = config('DEBUG', default=False, cast=bool)
ALLOWED_HOSTS = config('ALLOWED_HOSTS', default='*').split(',')

# ── Reverse proxy (Caddy) ──────────────────────────────────────────────────────
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True
FORCE_SCRIPT_NAME = config('SCRIPT_NAME', default='')

import os
# ── Applications ──────────────────────────────────────────────────────────────
# ── Répertoires de templates ──────────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALLED_APPS = [
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'rest_framework',
    'corsheaders',
    'drf_spectacular_sidecar',
    'drf_spectacular',
    'api',
]

# ── Middleware ─────────────────────────────────────────────────────────────────
MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
]

ROOT_URLCONF = 'config.urls'
WSGI_APPLICATION = 'config.wsgi.application'

# ── Base de données ────────────────────────────────────────────────────────────
_DB_SCHEMA = config('DB_SCHEMA', default='bilan_thermique')

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'HOST':     config('DB_HOST',     default='postgres'),
        'PORT':     config('DB_PORT',     default=5432, cast=int),
        'NAME':     config('DB_NAME',     default='devdb'),
        'USER':     config('DB_USER',     default='devuser'),
        'PASSWORD': config('DB_PASSWORD', default='devpassword'),
        'OPTIONS': {
            # Isole les tables dans le schéma dédié à cette application.
            'options': f'-c search_path={_DB_SCHEMA},public',
        },
    }
}

DB_SCHEMA = _DB_SCHEMA
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
USE_TZ = True

# ── Django REST Framework ──────────────────────────────────────────────────────
REST_FRAMEWORK = {
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'api.authentication.KeycloakJWTAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
}

# Corps de requête JSON : un maillage importé (OBJ/STL, jusqu'à 20 000 sommets et
# triangles — geometry.MAX_*) dépasse les 2,5 Mo par défaut de Django, qui le
# refusait alors d'un 400 sans rapport apparent avec la taille (Lot AH).
DATA_UPLOAD_MAX_MEMORY_SIZE = 30 * 1024 * 1024

# ── Celery / file de tâches asynchrones ────────────────────────────────────────
CELERY_BROKER_URL = config('CELERY_BROKER_URL', default='redis://redis:6379/0')
CELERY_RESULT_BACKEND = config('CELERY_RESULT_BACKEND', default='redis://redis:6379/1')
CELERY_TASK_TRACK_STARTED = True
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
# Refonte (Lot 11, décision D13) : un seul worker (concurrence 1) écoute `celery` (interactif) puis
# `parc` (traitement de parc, un bâtiment par tâche). Avec la stratégie « priority » du transport
# Redis, la file `celery` est toujours consultée d'abord ; une tâche à la fois (prefetch 1).
CELERY_TASK_ROUTES = {'api.tasks.process_parc_next': {'queue': 'parc'},
                      'api.ameliorations.taches.potentiels_parc_suivant': {'queue': 'parc'}}
CELERY_BROKER_TRANSPORT_OPTIONS = {'queue_order_strategy': 'priority'}
CELERY_WORKER_PREFETCH_MULTIPLIER = 1

# ── Keycloak ───────────────────────────────────────────────────────────────────
KEYCLOAK_ISSUER_URI = config(
    'KEYCLOAK_ISSUER_URI',
    default='http://keycloak:8080/realms/ssolab',
)
KEYCLOAK_CLIENT_ID = config('KEYCLOAK_CLIENT_ID', default='swagger-ui')
# Groupes autorisés à utiliser l'API, séparés par des virgules. Vide ⇒ toute
# personne authentifiée sur ce client passe. Renseigné par create-app-client.sh
# à partir de --require-group.
KEYCLOAK_REQUIRED_GROUPS = config('KEYCLOAK_REQUIRED_GROUPS', default='')
# Prefer building the public issuer from KEYCLOAK_PUBLIC_URL + KEYCLOAK_REALM
# (so we don't introduce a separate KEYCLOAK_PUBLIC_ISSUER_URI variable).
KEYCLOAK_PUBLIC_URL = config('KEYCLOAK_PUBLIC_URL', default=None)
KEYCLOAK_REALM = config('KEYCLOAK_REALM', default=None)

# Construct the issuer URL for the Swagger UI. If both public URL and realm are
# provided, use them to form the WAN-facing issuer (e.g. https://host:port/realms/realm).
# Otherwise fall back to the internal KEYCLOAK_ISSUER_URI value.
if KEYCLOAK_PUBLIC_URL and KEYCLOAK_REALM:
    _KEYCLOAK_ISSUER_FOR_UI = f"{KEYCLOAK_PUBLIC_URL.rstrip('/')}/realms/{KEYCLOAK_REALM}"
else:
    _KEYCLOAK_ISSUER_FOR_UI = KEYCLOAK_ISSUER_URI

SPECTACULAR_SETTINGS = {
    'TITLE': 'Bilan Thermique API',
    'DESCRIPTION': 'Documentation interactive OpenAPI/Swagger',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
    'SECURITY': [{'BearerAuth': []}],
    'COMPONENTS': {
        'securitySchemes': {
            'BearerAuth': {
                'type': 'oauth2',
                'flows': {
                    'authorizationCode': {
                        'authorizationUrl': f'{_KEYCLOAK_ISSUER_FOR_UI}/protocol/openid-connect/auth',
                        'tokenUrl': f'{_KEYCLOAK_ISSUER_FOR_UI}/protocol/openid-connect/token',
                        'scopes': {
                            'openid': 'OpenID Connect scope',
                            'profile': 'Profile scope',
                            'email': 'Email scope',
                        },
                    }
                }
            }
        }
    },
    # Swagger UI servi localement (paquet drf-spectacular-sidecar, route
    # api/docs/sidecar/ de config/urls.py) — jamais un CDN en `@latest`.
    'SWAGGER_UI_DIST': f'{FORCE_SCRIPT_NAME}/api/docs/sidecar',
    'SWAGGER_UI_FAVICON_HREF': f'{FORCE_SCRIPT_NAME}/api/docs/sidecar/favicon-32x32.png',
    'SWAGGER_UI_OAUTH2_CONFIG': {
        'clientId': KEYCLOAK_CLIENT_ID,
        'usePkceWithAuthorizationCodeGrant': True,
        'scope': 'openid profile email',
        'authorizationUrl': f'{_KEYCLOAK_ISSUER_FOR_UI}/protocol/openid-connect/auth',
        'tokenUrl': f'{_KEYCLOAK_ISSUER_FOR_UI}/protocol/openid-connect/token',
        'oauth2RedirectUrl': f'{FORCE_SCRIPT_NAME}/api/docs/oauth2-redirect.html',
    },
    'POSTPROCESSING_HOOKS': [
        'config.spectacular_hooks.add_bearer_security',
    ],
}

# ── CORS ───────────────────────────────────────────────────────────────────────
# En développement (DEBUG=True), toutes les origines sont autorisées.
# En production, les origines sont dérivées automatiquement depuis SERVER_URL_WAN/LAN + PORT_FRONTEND,
# ou surchargées via CORS_ALLOWED_ORIGINS (comma-separated).
CORS_ALLOW_ALL_ORIGINS = DEBUG

if not DEBUG:
    _cors_explicit = config('CORS_ALLOWED_ORIGINS', default='')
    _cors_list = [s for s in _cors_explicit.split(',') if s]
    if not _cors_list:
        _fport = config('PORT_FRONTEND', default='')
        _wan = config('SERVER_URL_WAN', default='')
        _lan = config('SERVER_URL_LAN', default='')
        _local = config('FRONTEND_URL', default='')
        for _o in [_local,
                   f"{_wan}:{_fport}" if _wan and _fport else '',
                   f"{_lan}:{_fport}" if _lan and _fport else '']:
            if _o and _o not in _cors_list:
                _cors_list.append(_o)
    CORS_ALLOWED_ORIGINS = _cors_list
else:
    CORS_ALLOWED_ORIGINS = []

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, 'templates')],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

# ── Façades : photogrammétrie des photos de rue (Lot AM) ──────────────────────
# Désactivée par défaut : mesurée le 2026-10-12 à ~9 min et 3,4 Go de mémoire
# pour 36 photos sur cette machine (2 vCPU / 16 Go partagés par tout le lab).
# L'analyse retombe alors sur le recalage par séquence du Lot AL. Mettre
# FACADE_SFM_ENABLED=True dans le .env pour la réactiver.
FACADE_SFM_ENABLED = config('FACADE_SFM_ENABLED', default=False, cast=bool)

# ── Refonte, Lot 21 : documents ───────────────────────────────────────────────
# Ancien coffre des clés d'IA (retiré, chantier modal-ia) : plus aucun modèle ne la lit. Gardée pour le champ
# chiffré (api/fields.py) que cite la migration historique 0024 ; sans effet si elle est vide.
VAULT_ENCRYPTION_KEY = config('VAULT_ENCRYPTION_KEY', default='')
# Dépôt des originaux dans `storage` (espace personnel de l'utilisateur, avec son jeton) : demande
# DL-2 de DEMANDES_LAB.md. Tant qu'elle n'est pas accordée, le texte seul est gardé.
STORAGE_DOCUMENTS_ENABLED = config('STORAGE_DOCUMENTS_ENABLED', default=False, cast=bool)
STORAGE_API_URL = config('STORAGE_API_URL', default='http://storage-backend:8000')

# Chantier bt-potentiels (lot 38) : service de rendu (Chromium isolé, réseau interne) et exports transitoires.
RENDU_SERVICE_URL = config('RENDU_SERVICE_URL', default='http://bilan-thermique-rendu:3000')
RENDU_SERVICE_KEY = config('RENDU_SERVICE_KEY', default='')
RENDU_EXPORTS_DIR = config('RENDU_EXPORTS_DIR', default='/data/rendu-exports')

# Chantier bt-trois-niveaux : le recalcul automatique ne part pas pendant les tests (sauf un test qui l'active par
# override_settings(RECALCUL_EN_TEST=True)) — les tests existants ne doivent pas se mettre à recalculer.
import sys as _sys
TESTING = len(_sys.argv) > 1 and _sys.argv[1] == 'test'
RECALCUL_EN_TEST = False

# ── IA du lab (Modal, par oauth-hub) — api/lab_ai.py, contrat modal-ia I3 ──────
LAB_AI_APP = config('LAB_AI_APP', default=KEYCLOAK_CLIENT_ID)
LAB_AI_OAUTH_HUB_URL = config('LAB_AI_OAUTH_HUB_URL', default='http://oauth-hub-backend:8000')
# Compte de service <app>-admin : par défaut celui que create-app-client.sh écrit déjà
# (KEYCLOAK_ADMIN_CLIENT_ID/SECRET) — jamais un second exemplaire du secret.
LAB_AI_SERVICE_CLIENT_ID = config('LAB_AI_SERVICE_CLIENT_ID', default=config('KEYCLOAK_ADMIN_CLIENT_ID', default=''))
LAB_AI_SERVICE_CLIENT_SECRET = config('LAB_AI_SERVICE_CLIENT_SECRET', default=config('KEYCLOAK_ADMIN_CLIENT_SECRET', default=''))
LAB_AI_KEYCLOAK_TOKEN_URL = config('LAB_AI_KEYCLOAK_TOKEN_URL', default='http://keycloak:8080/realms/ssolab/protocol/openid-connect/token')
# 55 + 55 : sous le `timeout = 120` de gunicorn (contrat modal-ia v7).
LAB_AI_WAIT_S = config('LAB_AI_WAIT_S', default=55, cast=int)
LAB_AI_TIMEOUT_S = config('LAB_AI_TIMEOUT_S', default=55, cast=int)
