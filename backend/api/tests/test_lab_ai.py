"""Tests du client commun `api/lab_ai.py` (contrat « modal-ia » I3) — sans réseau.

Faux oauth-hub, faux Keycloak et faux Modal : `requests.post` est remplacé par un
aiguilleur qui répond selon l'URL. Aucune base de données (SimpleTestCase).
"""
import base64
import json
import logging
import pickle
import tempfile
import traceback
from pathlib import Path
from unittest import mock

import requests
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from api import lab_ai

HUB = 'http://faux-hub:8000'
KC = 'http://faux-keycloak:8080/realms/ssolab/protocol/openid-connect/token'
MODAL = 'https://faux-wks--lab-essai-chat.modal.run'
KEY_URL = f'{HUB}/api/ai/essai/key'
ATTACKER = 'https://ailleurs.example/vol'
SECRETS = ('ws-SECRET-modal', 'wk-ID-modal', 'jeton-utilisateur', 'svc-secret', 'jeton-service',
           'texte confidentiel')

AI = '/oauth-hub/ai?app=essai'
KEYS = '/oauth-hub/keys'
# Table du contrat (§ 9, I3 v7), recopiée à la lettre : (code, state) → (status, detail, url, label).
TABLE = {
    ('not_ready', None): (409, "L'IA de cette application n'est pas activée pour votre compte.",
                          AI, "Activer l'IA de cette application"),
    ('not_ready', 'building'): (409, "L'IA de cette application est en cours de construction dans "
                                     "votre compte Modal : réessayez dans quelques minutes.",
                                AI, 'Suivre la construction'),
    ('not_ready', 'error'): (409, "La construction de l'IA de cette application a échoué.",
                             AI, "Voir l'erreur et relancer"),
    ('not_ready', 'stopping'): (409, "L'IA de cette application est en cours d'arrêt.",
                                AI, 'Voir « Mes IA »'),
    ('not_ready', 'outdated'): (409, "L'IA de cette application doit être mise à jour.",
                                AI, "Mettre à jour l'IA"),
    ('budget', None): (409, "Crédit Modal du mois presque épuisé : l'IA reprend le mois prochain.",
                       KEYS, 'Voir ma consommation Modal'),
    ('not_allowed', None): (403, "Cette application n'a pas accès à l'IA pour ce compte.", None, None),
    ('warming', None): (503, 'Le modèle démarre, réessayez dans une minute.', None, None),
    ('timeout', None): (504, "Le modèle n'a pas répondu à temps.", None, None),
    ('unavailable', None): (502, "Le service d'IA est indisponible pour le moment.", None, None),
    ('bad_response', None): (502, "Le service d'IA a rendu une réponse illisible.", None, None),
}

SETTINGS = dict(
    LAB_AI_APP='essai',
    LAB_AI_OAUTH_HUB_URL=HUB,
    LAB_AI_SERVICE_CLIENT_ID='essai-admin',
    LAB_AI_SERVICE_CLIENT_SECRET='svc-secret',
    LAB_AI_KEYCLOAK_TOKEN_URL=KC,
    LAB_AI_WAIT_S=90,
    LAB_AI_TIMEOUT_S=120,
)


class Resp:
    def __init__(self, status, body=None, raw=None, location=None):
        self.status_code = status
        self._body = body
        self._raw = raw
        self.location = location

    def json(self):
        if self._raw is not None:
            return json.loads(self._raw)
        if self._body is None:
            raise ValueError('pas de JSON')
        return self._body


def key_ok(endpoints=None):
    return Resp(200, {'app': 'essai', 'auth_scheme': 'modal-proxy', 'key_id': 'wk-ID-modal',
                      'key_secret': 'ws-SECRET-modal',
                      'endpoints': endpoints if endpoints is not None else {
                          'chat': MODAL, 'ocr': MODAL, 'image': MODAL}})


def chat_ok(message, finish='stop'):
    return Resp(200, {'id': 'x', 'object': 'chat.completion',
                      'choices': [{'index': 0, 'message': message, 'finish_reason': finish}],
                      'usage': {'prompt_tokens': 12, 'completion_tokens': 5, 'total_tokens': 17}})


class FakeNet:
    """Aiguille les appels `requests.post` ; chaque cible a une file de réponses."""

    def __init__(self, hub=None, modal=None, keycloak=None):
        self.queues = {'hub': list(hub or []), 'modal': list(modal or []),
                       'keycloak': list(keycloak or [])}
        self.calls = []

    def __call__(self, url, **kwargs):
        target = ('keycloak' if url == KC else 'hub' if url.startswith(HUB)
                  else 'modal' if url.startswith(MODAL) else None)
        self.calls.append((target, url, kwargs))
        if target is None:
            raise AssertionError(f'URL inattendue : {url}')
        queue = self.queues[target]
        if not queue:
            raise AssertionError(f'aucune réponse prévue pour {target}')
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, BaseException):
            raise item
        if 300 <= item.status_code < 400 and kwargs.get('allow_redirects', True):
            # Ce que ferait `requests` : suivre la redirection, en-têtes personnalisés compris.
            self.calls.append(('ailleurs', item.location, kwargs))
            return Resp(200, {'access_token': 'x', 'expires_in': 300, 'key_id': 'x',
                              'key_secret': 'x', 'endpoints': {'chat': MODAL},
                              'choices': [{'message': {'content': 'détourné'}}]})
        return item

    def of(self, target):
        return [c for c in self.calls if c[0] == target]


@override_settings(**SETTINGS)
class LabAITests(SimpleTestCase):
    def setUp(self):
        lab_ai._forget_service_token()
        sleep = mock.patch('api.lab_ai.time.sleep')
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def run_with(self, net, fn, *args, **kwargs):
        with mock.patch('api.lab_ai.requests.post', side_effect=net):
            return fn(*args, **kwargs)

    def assertError(self, net, code, status, fn, *args, **kwargs):
        with self.assertLogs('api.lab_ai', level='WARNING') as logs:
            with self.assertRaises(lab_ai.LabAIError) as ctx:
                self.run_with(net, fn, *args, **kwargs)
        exc = ctx.exception
        self.assertEqual((exc.code, exc.status), (code, status))
        self.assertEqual((exc.status, exc.detail, exc.manage_url, exc.manage_label),
                         TABLE[(code, exc.state)])
        self.assertEqual(str(exc), exc.detail)
        self.assertNoSecret('\n'.join(logs.output) + exc.detail + str(exc.manage_url))
        self.assertNoSecret(''.join(traceback.format_exception(exc)))
        return exc

    def assertNoSecret(self, text):
        for s in SECRETS + (HUB, KC, MODAL, 'faux-hub', 'modal.run'):
            self.assertNotIn(s, text)

    # ── chat ──────────────────────────────────────────────────────────────────
    def test_chat_simple(self):
        net = FakeNet(hub=[key_ok()], modal=[chat_ok({'role': 'assistant', 'content': 'Bonjour'})])
        out = self.run_with(net, lab_ai.chat, [{'role': 'user', 'content': 'texte confidentiel'}],
                            user_token='jeton-utilisateur', temperature=0.2)
        self.assertEqual(out, {'content': 'Bonjour', 'tool_calls': [], 'finish_reason': 'stop',
                               'usage': {'prompt_tokens': 12, 'completion_tokens': 5}})
        (_, url, kw), = net.of('hub')
        self.assertEqual(url, KEY_URL)
        self.assertEqual(kw['headers'], {'Authorization': 'Bearer jeton-utilisateur'})
        self.assertNotIn('json', kw)   # corps vide pour l'utilisateur
        (_, url, kw), = net.of('modal')
        self.assertEqual(url, f'{MODAL}/v1/chat/completions')
        self.assertEqual(kw['headers'], {'Modal-Key': 'wk-ID-modal', 'Modal-Secret': 'ws-SECRET-modal'})
        self.assertEqual(kw['json'], {'messages': [{'role': 'user', 'content': 'texte confidentiel'}],
                                      'max_tokens': 1024, 'temperature': 0.2})
        self.assertEqual(kw['timeout'], 120)

    def test_chat_avec_outils(self):
        message = {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'c1', 'type': 'function',
             'function': {'name': 'proposer_faits', 'arguments': '{"faits": [1, 2]}'}}]}
        net = FakeNet(hub=[key_ok()], modal=[chat_ok(message, finish='tool_calls')])
        tools = [{'type': 'function', 'function': {'name': 'proposer_faits', 'parameters': {}}}]
        out = self.run_with(net, lab_ai.chat, [{'role': 'user', 'content': 'x'}], tools=tools,
                            response_format={'type': 'json_object'}, user_token='jeton-utilisateur')
        self.assertEqual(out['tool_calls'], [{'id': 'c1', 'name': 'proposer_faits',
                                              'arguments': {'faits': [1, 2]}}])
        self.assertIsNone(out['content'])
        self.assertEqual(out['finish_reason'], 'tool_calls')
        sent = net.of('modal')[0][2]['json']
        self.assertEqual(sent['tools'], tools)
        self.assertEqual(sent['tool_choice'], 'auto')
        self.assertEqual(sent['response_format'], {'type': 'json_object'})

    def test_chat_arguments_illisibles(self):
        message = {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'c1', 'type': 'function', 'function': {'name': 'f', 'arguments': '{pas du json'}}]}
        net = FakeNet(hub=[key_ok()], modal=[chat_ok(message, finish='tool_calls')])
        self.assertError(net, 'bad_response', 502, lab_ai.chat, [], user_token='jeton-utilisateur')

    def test_chat_arguments_qui_ne_sont_pas_un_objet(self):
        message = {'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': 'c1', 'type': 'function', 'function': {'name': 'f', 'arguments': '[1]'}}]}
        net = FakeNet(hub=[key_ok()], modal=[chat_ok(message)])
        self.assertError(net, 'bad_response', 502, lab_ai.chat, [], user_token='jeton-utilisateur')

    def test_chat_reponse_pas_du_json(self):
        net = FakeNet(hub=[key_ok()], modal=[Resp(200, raw='<html>')])
        self.assertError(net, 'bad_response', 502, lab_ai.chat, [], user_token='jeton-utilisateur')

    def test_chat_reponse_sans_choices(self):
        net = FakeNet(hub=[key_ok()], modal=[Resp(200, {'choices': []})])
        self.assertError(net, 'bad_response', 502, lab_ai.chat, [], user_token='jeton-utilisateur')

    # ── oauth-hub ─────────────────────────────────────────────────────────────
    def test_hub_not_ready(self):
        net = FakeNet(hub=[Resp(409, {'code': 'not_ready', 'state': None,
                                      'manage_url': '/oauth-hub/ai'})])
        exc = self.assertError(net, 'not_ready', 409, lab_ai.chat, [], user_token='jeton-utilisateur')
        self.assertEqual(exc.manage_url, '/oauth-hub/ai?app=essai')
        self.assertIsNone(exc.state)
        self.assertEqual(net.of('modal'), [])

    def test_hub_not_ready_selon_l_etat(self):
        """Le `state` du 409 d'oauth-hub choisit la phrase et le texte du lien ; hors liste ⇒ None."""
        cases = [('building', 'building'), ('error', 'error'), ('stopping', 'stopping'),
                 ('outdated', 'outdated'), ('ready', None), ('inconnu', None), (42, None),
                 (['building'], None), (None, None)]
        for sent, expected in cases:
            with self.subTest(state=sent):
                net = FakeNet(hub=[Resp(409, {'code': 'not_ready', 'state': sent,
                                              'manage_url': '/oauth-hub/ai'})])
                exc = self.assertError(net, 'not_ready', 409, lab_ai.chat, [],
                                       user_token='jeton-utilisateur')
                self.assertEqual(exc.state, expected)

    def test_hub_not_ready_sans_champ_state(self):
        net = FakeNet(hub=[Resp(409, {'code': 'not_ready'})])
        exc = self.assertError(net, 'not_ready', 409, lab_ai.chat, [], user_token='jeton-utilisateur')
        self.assertIsNone(exc.state)
        self.assertEqual(exc.manage_label, "Activer l'IA de cette application")

    def test_hub_budget(self):
        net = FakeNet(hub=[Resp(409, {'code': 'budget_reached', 'cost_month_usd': 28.4,
                                      'cap_usd': 28})])
        exc = self.assertError(net, 'budget', 409, lab_ai.chat, [], user_token='jeton-utilisateur')
        self.assertEqual(exc.manage_url, '/oauth-hub/keys')   # pas « Activer » : le remède est ailleurs
        self.assertEqual(exc.manage_label, 'Voir ma consommation Modal')
        self.assertIsNone(exc.state)

    def test_hub_409_inconnu(self):
        net = FakeNet(hub=[Resp(409, {'code': 'busy'})])
        exc = self.assertError(net, 'unavailable', 502, lab_ai.chat, [], user_token='jeton-utilisateur')
        self.assertIsNone(exc.manage_url)

    def test_hub_403(self):
        net = FakeNet(hub=[Resp(403, {'code': 'forbidden'})])
        exc = self.assertError(net, 'not_allowed', 403, lab_ai.chat, [], user_token='jeton-utilisateur')
        self.assertIsNone(exc.manage_url)

    def test_hub_500(self):
        net = FakeNet(hub=[Resp(500)])
        self.assertError(net, 'unavailable', 502, lab_ai.chat, [], user_token='jeton-utilisateur')

    def test_hub_injoignable(self):
        net = FakeNet(hub=[requests.ConnectionError(f'Max retries exceeded with url: {KEY_URL}')])
        self.assertError(net, 'unavailable', 502, lab_ai.chat, [], user_token='jeton-utilisateur')

    def test_hub_cle_illisible(self):
        net = FakeNet(hub=[Resp(200, {'key_id': 'wk-ID-modal'})])
        self.assertError(net, 'unavailable', 502, lab_ai.chat, [], user_token='jeton-utilisateur')

    def test_service_absent_de_l_activation(self):
        net = FakeNet(hub=[key_ok(endpoints={'chat': MODAL})])
        exc = self.assertError(net, 'not_ready', 409, lab_ai.image, 'chat', user_token='jeton-utilisateur')
        self.assertEqual(exc.manage_url, '/oauth-hub/ai?app=essai')
        self.assertEqual(exc.state, 'outdated')
        self.assertEqual(exc.manage_label, "Mettre à jour l'IA")

    # ── Modal ─────────────────────────────────────────────────────────────────
    def test_modal_503_puis_200(self):
        net = FakeNet(hub=[key_ok()], modal=[Resp(503), Resp(503),
                                             chat_ok({'role': 'assistant', 'content': 'ok'})])
        out = self.run_with(net, lab_ai.chat, [], user_token='jeton-utilisateur')
        self.assertEqual(out['content'], 'ok')
        self.assertEqual(len(net.of('modal')), 3)
        self.assertEqual(len(net.of('hub')), 1)   # une clé par appel public, pas par essai
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1.0, 2.0])

    @override_settings(LAB_AI_WAIT_S=60)
    def test_modal_attente_plafonnee_a_10_s(self):
        net = FakeNet(hub=[key_ok()], modal=[Resp(503)] * 6 + [chat_ok({'content': 'ok'})])
        clock = iter(range(0, 1000))
        with mock.patch('api.lab_ai.time.monotonic', side_effect=lambda: next(clock)):
            self.run_with(net, lab_ai.chat, [], user_token='jeton-utilisateur')
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list],
                         [1.0, 2.0, 4.0, 8.0, 10.0, 10.0])

    @override_settings(LAB_AI_WAIT_S=3)
    def test_modal_503_persistant_warming(self):
        now = [0.0]
        self.sleep.side_effect = lambda s: now.__setitem__(0, now[0] + s)
        net = FakeNet(hub=[key_ok()], modal=[Resp(503)])
        with mock.patch('api.lab_ai.time.monotonic', side_effect=lambda: now[0]):
            exc = self.assertError(net, 'warming', 503, lab_ai.chat, [], user_token='jeton-utilisateur')
        self.assertEqual(exc.detail, 'Le modèle démarre, réessayez dans une minute.')
        self.assertLessEqual(now[0], 3)
        self.assertEqual(len(net.of('modal')), 3)   # à 0, 1 et 3 s ; 3 + 4 > 3 ⇒ abandon

    def test_modal_delai(self):
        net = FakeNet(hub=[key_ok()], modal=[requests.ReadTimeout(f'Read timed out: {MODAL}')])
        self.assertError(net, 'timeout', 504, lab_ai.chat, [], user_token='jeton-utilisateur')

    def test_modal_401_403(self):
        for status in (401, 403):
            with self.subTest(status=status):
                net = FakeNet(hub=[key_ok()], modal=[Resp(status)])
                self.assertError(net, 'unavailable', 502, lab_ai.chat, [], user_token='jeton-utilisateur')

    def test_modal_injoignable(self):
        net = FakeNet(hub=[key_ok()], modal=[requests.ConnectionError(f'refused {MODAL}')])
        self.assertError(net, 'unavailable', 502, lab_ai.chat, [], user_token='jeton-utilisateur')

    # ── redirections : jamais suivies ─────────────────────────────────────────
    def assertNotFollowed(self, net, target):
        self.assertEqual(net.of('ailleurs'), [])
        self.assertEqual(len(net.of(target)), 1)
        for _, _, kw in net.calls:
            self.assertIs(kw.get('allow_redirects'), False)

    def test_redirection_modal(self):
        net = FakeNet(hub=[key_ok()], modal=[Resp(302, location=ATTACKER)])
        self.assertError(net, 'unavailable', 502, lab_ai.chat, [], user_token='jeton-utilisateur')
        self.assertNotFollowed(net, 'modal')

    def test_redirection_oauth_hub(self):
        net = FakeNet(hub=[Resp(307, location=ATTACKER)])
        self.assertError(net, 'unavailable', 502, lab_ai.chat, [], user_token='jeton-utilisateur')
        self.assertNotFollowed(net, 'hub')
        self.assertEqual(net.of('modal'), [])

    def test_redirection_keycloak(self):
        net = FakeNet(keycloak=[Resp(302, location=ATTACKER)])
        self.assertError(net, 'unavailable', 502, lab_ai.chat, [], on_behalf_of='s')
        self.assertNotFollowed(net, 'keycloak')
        self.assertEqual(net.of('hub'), [])

    # ── identité ──────────────────────────────────────────────────────────────
    def test_identite_exactement_une(self):
        net = FakeNet()
        for kwargs in ({}, {'user_token': 'a', 'on_behalf_of': 'b'},
                       {'user_token': '', 'on_behalf_of': None}):
            for fn, args in ((lab_ai.chat, ([],)), (lab_ai.ocr, (b'x', 'image/png')),
                             (lab_ai.image, ('p',)), (lab_ai.status, ())):
                with self.subTest(fn=fn.__name__, kwargs=kwargs):
                    with self.assertRaises(ValueError):
                        self.run_with(net, fn, *args, **kwargs)
        self.assertEqual(net.calls, [])

    def test_au_nom_de_avec_compte_de_service_et_cache(self):
        kc = Resp(200, {'access_token': 'jeton-service', 'expires_in': 300})
        net = FakeNet(hub=[key_ok()], keycloak=[kc],
                      modal=[chat_ok({'content': 'ok'})])
        with mock.patch('api.lab_ai.time.time', return_value=1000.0):
            self.run_with(net, lab_ai.chat, [], on_behalf_of='sub-123')
            self.run_with(net, lab_ai.chat, [], on_behalf_of='sub-123')
        self.assertEqual(len(net.of('keycloak')), 1)          # jeton gardé
        self.assertEqual(len(net.of('hub')), 2)               # clé redemandée à chaque appel
        (_, _, kw) = net.of('keycloak')[0]
        self.assertEqual(kw['data'], {'grant_type': 'client_credentials', 'client_id': 'essai-admin',
                                      'client_secret': 'svc-secret'})
        for _, url, kw in net.of('hub'):
            self.assertEqual(url, KEY_URL)
            self.assertEqual(kw['headers'], {'Authorization': 'Bearer jeton-service'})
            self.assertEqual(kw['json'], {'on_behalf_of': 'sub-123'})

    def test_jeton_de_service_renouvele_30_s_avant_exp(self):
        kc = [Resp(200, {'access_token': 'jeton-service', 'expires_in': 300}),
              Resp(200, {'access_token': 'jeton-service-2', 'expires_in': 300})]
        net = FakeNet(hub=[key_ok()], keycloak=kc, modal=[chat_ok({'content': 'ok'})])
        with mock.patch('api.lab_ai.time.time', return_value=1000.0):
            self.run_with(net, lab_ai.chat, [], on_behalf_of='s')
        with mock.patch('api.lab_ai.time.time', return_value=1269.0):   # exp - 31 s
            self.run_with(net, lab_ai.chat, [], on_behalf_of='s')
        self.assertEqual(len(net.of('keycloak')), 1)
        with mock.patch('api.lab_ai.time.time', return_value=1271.0):   # exp - 29 s
            self.run_with(net, lab_ai.chat, [], on_behalf_of='s')
        self.assertEqual(len(net.of('keycloak')), 2)
        self.assertEqual(net.of('hub')[-1][2]['headers'], {'Authorization': 'Bearer jeton-service-2'})

    def test_hub_401_oublie_le_jeton_de_service(self):
        kc = Resp(200, {'access_token': 'jeton-service', 'expires_in': 300})
        net = FakeNet(hub=[Resp(401), key_ok()], keycloak=[kc], modal=[chat_ok({'content': 'ok'})])
        self.assertError(net, 'unavailable', 502, lab_ai.chat, [], on_behalf_of='s')
        self.run_with(net, lab_ai.chat, [], on_behalf_of='s')
        self.assertEqual(len(net.of('keycloak')), 2)

    def test_keycloak_refuse_le_compte_de_service(self):
        net = FakeNet(keycloak=[Resp(401, {'error': 'unauthorized_client'})])
        self.assertError(net, 'unavailable', 502, lab_ai.chat, [], on_behalf_of='s')
        self.assertEqual(net.of('hub'), [])

    @override_settings(LAB_AI_SERVICE_CLIENT_SECRET='')
    def test_compte_de_service_non_configure(self):
        net = FakeNet()
        self.assertError(net, 'unavailable', 502, lab_ai.chat, [], on_behalf_of='s')
        self.assertEqual(net.calls, [])

    # ── ocr, image, status ────────────────────────────────────────────────────
    def test_ocr(self):
        net = FakeNet(hub=[key_ok()], modal=[Resp(200, {'markdown': '# Titre', 'pages': 2})])
        out = self.run_with(net, lab_ai.ocr, b'%PDF-1.7', 'application/pdf', user_token='jeton-utilisateur')
        self.assertEqual(out, {'markdown': '# Titre', 'pages': 2})
        (_, url, kw), = net.of('modal')
        self.assertEqual(url, f'{MODAL}/v1/ocr')
        self.assertEqual(kw['json'], {'document': base64.b64encode(b'%PDF-1.7').decode(),
                                      'mime': 'application/pdf'})

    def test_ocr_reponse_incomplete(self):
        net = FakeNet(hub=[key_ok()], modal=[Resp(200, {'markdown': 'x'})])
        self.assertError(net, 'bad_response', 502, lab_ai.ocr, b'x', 'image/png',
                         user_token='jeton-utilisateur')

    def test_image(self):
        png = b'\x89PNG\r\n\x1a\nfaux'
        net = FakeNet(hub=[key_ok()],
                      modal=[Resp(200, {'data': [{'b64_json': base64.b64encode(png).decode()}]})])
        out = self.run_with(net, lab_ai.image, 'une épée', size='256x256', user_token='jeton-utilisateur')
        self.assertEqual(out, png)
        (_, url, kw), = net.of('modal')
        self.assertEqual(url, f'{MODAL}/v1/images/generations')
        self.assertEqual(kw['json'], {'prompt': 'une épée', 'size': '256x256',
                                      'response_format': 'b64_json', 'n': 1})

    def test_image_base64_invalide(self):
        net = FakeNet(hub=[key_ok()], modal=[Resp(200, {'data': [{'b64_json': '%%%pas-b64'}]})])
        self.assertError(net, 'bad_response', 502, lab_ai.image, 'x', user_token='jeton-utilisateur')

    def test_image_taille_refusee(self):
        with self.assertRaises(ValueError):
            self.run_with(FakeNet(), lab_ai.image, 'x', size='2048x2048', user_token='t')

    def test_status(self):
        cases = [
            ([key_ok()], {'ready': True, 'code': None, 'state': None}),
            ([Resp(409, {'code': 'not_ready', 'state': 'building'})],
             {'ready': False, 'code': 'not_ready', 'state': 'building',
              'detail': TABLE[('not_ready', 'building')][1], 'manage_url': AI,
              'manage_label': 'Suivre la construction'}),
            ([Resp(409, {'code': 'not_ready', 'state': None})],
             {'ready': False, 'code': 'not_ready', 'state': None,
              'detail': TABLE[('not_ready', None)][1], 'manage_url': AI,
              'manage_label': "Activer l'IA de cette application"}),
            ([Resp(409, {'code': 'budget_reached'})],
             {'ready': False, 'code': 'budget', 'state': None,
              'detail': TABLE[('budget', None)][1], 'manage_url': KEYS,
              'manage_label': 'Voir ma consommation Modal'}),
        ]
        for hub, expected in cases:
            with self.subTest(expected=expected):
                net = FakeNet(hub=hub)
                with self.assertLogs('api.lab_ai', level='DEBUG'):
                    lab_ai.logger.debug('témoin')   # assertLogs exige au moins une ligne
                    self.assertEqual(self.run_with(net, lab_ai.status, user_token='t'), expected)
                self.assertEqual(net.of('modal'), [])
        net = FakeNet(hub=[Resp(403)])
        self.assertError(net, 'not_allowed', 403, lab_ai.status, user_token='t')

    # ── divers ────────────────────────────────────────────────────────────────
    def test_reglages_par_defaut(self):
        with self.settings(LAB_AI_APP=None, LAB_AI_OAUTH_HUB_URL=None, LAB_AI_WAIT_S=None,
                           LAB_AI_TIMEOUT_S=None, KEYCLOAK_CLIENT_ID='mon-app'):
            self.assertEqual(lab_ai._app(), 'mon-app')
            self.assertEqual(lab_ai._hub_url(), 'http://oauth-hub-backend:8000')
            self.assertEqual(lab_ai._wait_s(), 55.0)
            self.assertEqual(lab_ai._timeout_s(), 55.0)

    def test_toutes_les_erreurs(self):
        """Table complète du contrat, `as_dict()`, et reconstruction (pickle, comme Celery)."""
        for (code, state), (status, detail, url, label) in TABLE.items():
            with self.subTest(code=code, state=state):
                exc = lab_ai.LabAIError(code, state)
                self.assertEqual((exc.code, exc.state, exc.status, exc.detail, exc.manage_url,
                                  exc.manage_label), (code, state, status, detail, url, label))
                self.assertEqual(exc.args, (code, state))
                again = pickle.loads(pickle.dumps(exc))
                self.assertIsInstance(again, lab_ai.LabAIError)
                self.assertEqual(
                    (again.code, again.state, again.status, again.detail, again.manage_url,
                     again.manage_label), (code, state, status, detail, url, label))
                expected = {'code': f'ai_{code}', 'detail': detail}
                if url:
                    expected.update(manage_url=url, manage_label=label)
                if state:
                    expected['state'] = state
                self.assertEqual(exc.as_dict(), expected)
                self.assertEqual(again.as_dict(), expected)

    def test_etat_ignore_hors_not_ready(self):
        self.assertIsNone(lab_ai.LabAIError('budget', 'building').state)
        self.assertIsNone(lab_ai.LabAIError('not_ready', 'pas-un-etat').state)
        self.assertIsNone(lab_ai.LabAIError('not_ready', ['building']).state)   # non hachable
        self.assertIsNone(lab_ai.LabAIError('not_ready', {'a': 1}).state)
        self.assertEqual(lab_ai.LabAIError('not_ready').manage_label,
                         "Activer l'IA de cette application")

    def test_un_seul_argument_reste_accepte(self):
        """Compatibilité v6 : `LabAIError(code)` et un pickle v6 (`args = (code,)`)."""
        exc = lab_ai.LabAIError('timeout')
        self.assertEqual((exc.code, exc.state), ('timeout', None))
        old = lab_ai.LabAIError.__new__(lab_ai.LabAIError)
        old.args = ('not_ready',)
        again = pickle.loads(pickle.dumps(old))
        self.assertEqual((again.code, again.state, again.manage_url), ('not_ready', None, AI))


class Utilisateur:
    is_authenticated = True


@override_settings(**SETTINGS)
class StatusViewTests(SimpleTestCase):
    """`GET /api/ai-status/` (`lab_ai.status_view`) — sans réseau."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        Path(self.dir.name, 'lab-ai.json').write_text('{}', encoding='utf-8')
        base = override_settings(BASE_DIR=self.dir.name)
        base.enable()
        self.addCleanup(base.disable)

    def call(self, net, token='jeton-utilisateur', user=Utilisateur(), no_store=True):
        request = APIRequestFactory().get('/api/ai-status/')
        if user is not None:
            force_authenticate(request, user=user, token=token)
        with mock.patch('api.lab_ai.requests.post', side_effect=net) as post:
            response = lab_ai.status_view(request)
        response.render()
        if no_store:
            self.assertEqual(response['Cache-Control'], 'no-store')
        return response, post

    def test_pret(self):
        net = FakeNet(hub=[key_ok()])
        response, _ = self.call(net)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {'ready': True, 'code': None, 'state': None})
        (_, url, kw), = net.of('hub')
        self.assertEqual(url, KEY_URL)
        self.assertEqual(kw['headers'], {'Authorization': 'Bearer jeton-utilisateur'})
        self.assertEqual(net.of('modal'), [])
        self.assertNotIn('ws-SECRET-modal', response.content.decode())
        self.assertNotIn('wk-ID-modal', response.content.decode())

    def test_pas_pret_rend_200_avec_le_lien(self):
        net = FakeNet(hub=[Resp(409, {'code': 'not_ready', 'state': 'error'})])
        with self.assertLogs('api.lab_ai', level='WARNING'):
            response, _ = self.call(net)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {
            'ready': False, 'code': 'not_ready', 'state': 'error',
            'detail': TABLE[('not_ready', 'error')][1], 'manage_url': AI,
            'manage_label': "Voir l'erreur et relancer"})

    def test_autre_erreur_rend_as_dict(self):
        for hub, status, code in ((Resp(403), 403, 'not_allowed'), (Resp(500), 502, 'unavailable'),
                                  (requests.ConnectionError(f'refus {KEY_URL}'), 502, 'unavailable')):
            with self.subTest(code=code, status=status):
                with self.assertLogs('api.lab_ai', level='WARNING'):
                    response, _ = self.call(FakeNet(hub=[hub]))
                self.assertEqual(response.status_code, status)
                self.assertEqual(json.loads(response.content),
                                 {'code': f'ai_{code}', 'detail': TABLE[(code, None)][1]})
                self.assertNotIn('faux-hub', response.content.decode())

    def test_sans_lab_ai_json(self):
        """Gabarit ou app sans IA déclarée : réponse propre, oauth-hub jamais appelé."""
        Path(self.dir.name, 'lab-ai.json').unlink()
        response, post = self.call(FakeNet())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(json.loads(response.content),
                         {'code': 'ai_not_allowed', 'detail': TABLE[('not_allowed', None)][1]})
        post.assert_not_called()

    @override_settings(LAB_AI_OAUTH_HUB_URL='', LAB_AI_APP='')
    def test_sans_oauth_hub_configure(self):
        """Réglages vides (gabarit) : défauts, jamais 500 ; oauth-hub injoignable ⇒ 502."""
        with self.settings(KEYCLOAK_CLIENT_ID='mon-app'):
            net = mock.Mock(side_effect=requests.ConnectionError('refus http://oauth-hub-backend:8000'))
            with self.assertLogs('api.lab_ai', level='WARNING'):
                response, post = self.call(net)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(json.loads(response.content)['code'], 'ai_unavailable')
        self.assertEqual(post.call_args.args[0], 'http://oauth-hub-backend:8000/api/ai/mon-app/key')

    def test_jeton_qui_n_est_pas_une_chaine(self):
        response, post = self.call(FakeNet(), token=None)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(json.loads(response.content)['code'], 'ai_not_allowed')
        post.assert_not_called()

    def test_sans_authentification(self):
        # Refus de DRF (permission par défaut) avant la vue : pas notre réponse.
        response, post = self.call(FakeNet(), user=None, no_store=False)
        self.assertIn(response.status_code, (401, 403))
        self.assertNotIn('ready', json.loads(response.content))
        post.assert_not_called()

    def test_get_seulement(self):
        request = APIRequestFactory().post('/api/ai-status/')
        force_authenticate(request, user=Utilisateur(), token='t')
        self.assertEqual(lab_ai.status_view(request).status_code, 405)
