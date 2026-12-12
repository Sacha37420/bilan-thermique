"""Réponse uniforme d'une vue quand l'IA du lab échoue — chantier « modal-ia » (I3).

Forme : `{"code": "ai_<code>", "detail": <phrase fixe>, "manage_url"?: ...}` avec le
statut HTTP de l'erreur (`ai_not_ready` 409, `ai_budget` 409, `ai_not_allowed` 403,
`ai_warming` 503, `ai_timeout` 504, `ai_unavailable` 502, `ai_bad_response` 502).
`manage_url` (« /oauth-hub/ai?app=bilan-thermique ») n'est présent que pour `not_ready` et
`budget` : le frontend en fait un lien « Activer l'IA de cette application ».

Le `detail` est celui de `LabAIError`, sauf si l'appelant en donne un autre (phrase
de l'app, jamais un texte d'exception tiers).
"""
from rest_framework.response import Response

from .lab_ai import LabAIError


def ai_error_body(exc: LabAIError, detail: str | None = None) -> dict:
    body = {'code': f'ai_{exc.code}', 'detail': detail or exc.detail}
    if exc.manage_url:
        body['manage_url'] = exc.manage_url
    return body


def ai_error_response(exc: LabAIError, detail: str | None = None) -> Response:
    return Response(ai_error_body(exc, detail), status=exc.status)
