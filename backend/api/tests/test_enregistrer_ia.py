"""Tests de `manage.py enregistrer_ia` (contrat « modal-ia » I1.4) — sans réseau.

La commande ne doit jamais faire échouer le démarrage : aucune exception, une ligne fixe.
"""
import io
import json
import tempfile
from pathlib import Path
from unittest import mock

import requests
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from api import lab_ai

HUB = 'http://faux-hub:8000'
KC = 'http://faux-keycloak:8080/realms/ssolab/protocol/openid-connect/token'
DEFINITION = {'version': 1, 'provider': 'modal',
              'services': [{'name': 'chat', 'kind': 'chat', 'model': 'modele-essai'}]}


class Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError('pas de JSON')
        return self._body


KC_OK = Resp(200, {'access_token': 'jeton-service', 'expires_in': 300})


class EnregistrerIaTests(SimpleTestCase):
    def setUp(self):
        lab_ai._forget_service_token()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        settings = override_settings(
            BASE_DIR=self.dir.name, LAB_AI_APP='essai', LAB_AI_OAUTH_HUB_URL=HUB,
            LAB_AI_SERVICE_CLIENT_ID='essai-admin', LAB_AI_SERVICE_CLIENT_SECRET='svc-secret',
            LAB_AI_KEYCLOAK_TOKEN_URL=KC)
        settings.enable()
        self.addCleanup(settings.disable)

    def write(self, content):
        Path(self.dir.name, 'lab-ai.json').write_text(
            content if isinstance(content, str) else json.dumps(content), encoding='utf-8')

    def run_cmd(self, put=None, kc=KC_OK):
        out = io.StringIO()
        with mock.patch('api.lab_ai.requests.post', side_effect=[kc] if not isinstance(kc, list) else kc) as post, \
             mock.patch('api.management.commands.enregistrer_ia.requests.put',
                        side_effect=[put]) as put_mock:
            call_command('enregistrer_ia', stdout=out)   # ne lève jamais
        text = out.getvalue()
        self.assertEqual(len(text.strip().splitlines()), 1, text)
        for secret in ('jeton-service', 'svc-secret', HUB, KC, 'faux-'):
            self.assertNotIn(secret, text)
        return text.strip(), post, put_mock

    def test_absent(self):
        line, post, put = self.run_cmd()
        self.assertEqual(line, 'IA : pas de lab-ai.json, rien à enregistrer.')
        post.assert_not_called()
        put.assert_not_called()

    def test_illisible(self):
        self.write('{pas du json')
        line, post, put = self.run_cmd()
        self.assertEqual(line, 'IA : lab-ai.json illisible, rien enregistré.')
        put.assert_not_called()

    def test_enregistre(self):
        self.write(DEFINITION)
        line, post, put = self.run_cmd(put=Resp(200, {'app': 'essai', 'sha256': 'ab', 'changed': True}))
        self.assertEqual(line, 'IA : définition enregistrée (modifiée).')
        self.assertEqual(post.call_args.args[0], KC)
        self.assertEqual(post.call_args.kwargs['data']['grant_type'], 'client_credentials')
        self.assertEqual(put.call_args.args[0], f'{HUB}/api/ai/apps/essai/')
        self.assertEqual(put.call_args.kwargs['json'], DEFINITION)
        self.assertEqual(put.call_args.kwargs['headers'], {'Authorization': 'Bearer jeton-service'})

    def test_inchangee(self):
        self.write(DEFINITION)
        line, _, _ = self.run_cmd(put=Resp(200, {'app': 'essai', 'sha256': 'ab', 'changed': False}))
        self.assertEqual(line, 'IA : définition enregistrée (inchangée).')

    def test_refusee(self):
        self.write(DEFINITION)
        line, _, _ = self.run_cmd(put=Resp(400, {'code': 'invalid', 'field': 'services[0].model',
                                                 'detail': 'modèle hors catalogue'}))
        self.assertEqual(line, 'IA : définition refusée par oauth-hub (champ services[0].model).')
        line, _, _ = self.run_cmd(put=Resp(400, {'code': 'invalid', 'field': '<script>' + HUB}))
        self.assertEqual(line, 'IA : définition refusée par oauth-hub.')

    def test_redirection_non_suivie(self):
        self.write(DEFINITION)
        line, post, put = self.run_cmd(put=Resp(302))
        self.assertEqual(line, 'IA : oauth-hub a répondu HTTP 302, définition non enregistrée.')
        self.assertEqual(put.call_count, 1)
        self.assertIs(put.call_args.kwargs['allow_redirects'], False)
        self.assertIs(post.call_args.kwargs['allow_redirects'], False)

    def test_redirection_keycloak_non_suivie(self):
        self.write(DEFINITION)
        with self.assertLogs('api.lab_ai', level='WARNING'):
            line, post, put = self.run_cmd(kc=Resp(302))
        self.assertEqual(line, 'IA : compte de service indisponible, définition non enregistrée.')
        self.assertEqual(post.call_count, 1)
        self.assertIs(post.call_args.kwargs['allow_redirects'], False)
        put.assert_not_called()

    def test_403(self):
        self.write(DEFINITION)
        line, _, _ = self.run_cmd(put=Resp(403, {'code': 'forbidden'}))
        self.assertEqual(line, 'IA : oauth-hub a répondu HTTP 403, définition non enregistrée.')

    def test_oauth_hub_injoignable(self):
        self.write(DEFINITION)
        line, _, _ = self.run_cmd(put=requests.ConnectionError(f'Max retries exceeded {HUB}'))
        self.assertEqual(line, 'IA : oauth-hub injoignable (ConnectionError), définition non enregistrée.')

    def test_keycloak_refuse(self):
        self.write(DEFINITION)
        with self.assertLogs('api.lab_ai', level='WARNING'):
            line, _, put = self.run_cmd(kc=Resp(401, {'error': 'unauthorized_client'}))
        self.assertEqual(line, 'IA : compte de service indisponible, définition non enregistrée.')
        put.assert_not_called()

    def test_exception_inattendue(self):
        self.write(DEFINITION)
        with mock.patch('api.lab_ai._service_token', side_effect=RuntimeError(f'boum {HUB}')):
            line, _, _ = self.run_cmd()
        self.assertEqual(line, 'IA : enregistrement impossible (RuntimeError).')

    def test_gabarit_valide(self):
        """Le `lab-ai.json` du gabarit est du JSON à la forme d'I1.4 (modèle à remplacer)."""
        # Paquet api/tests/ : lab-ai.json est trois niveaux au-dessus (à côté de manage.py).
        path = Path(__file__).resolve().parent.parent.parent / 'lab-ai.json'
        if not path.is_file():
            self.fail('lab-ai.json absent à côté de manage.py')
        data = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(data['version'], 1)
        self.assertEqual(data['provider'], 'modal')
        self.assertTrue(1 <= len(data['services']) <= 3)
        for service in data['services']:
            self.assertEqual(set(service), {'name', 'kind', 'model'})
            self.assertIn(service['kind'], ('chat', 'ocr', 'image'))
