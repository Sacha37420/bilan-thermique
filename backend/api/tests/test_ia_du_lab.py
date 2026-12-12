"""IA du lab (Modal, par oauth-hub) dans bilan-thermique — chantier « modal-ia », I3/I4.

Vues qui touchent l'IA : estimation et envoi d'un document (`lab_ai.status` avec le jeton de l'appelant, avant
toute création d'objet) ; tâche `extract_document` (boucle `proposer_faits`, `lab_ai.chat` au nom de
`job.owner_sub`). Le double est au niveau de `requests.post` de `api.lab_ai` : faux Keycloak (compte de
service), faux oauth-hub (clé), faux Modal. Le client commun s'exécute réellement. La tâche est appelée
directement (`.apply`, sans broker). Enfin, la purge du coffre des clés (migrations 0030 et 0031).
"""
import json
import logging
from unittest import mock

import requests
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings

from .. import documents, facts, lab_ai, tasks
from ..models import AIExtractionRun, Building, BuildingDocument, FactProposal, Job
from ..testing import client_for, patch_jwks, token_for
from .test_ia import AUDIT, DPE_XML

APP = 'bilan-thermique'
HUB = 'http://faux-hub:8000'
KC_TOKEN = 'http://faux-keycloak:8080/realms/ssolab/protocol/openid-connect/token'
MODAL = 'https://faux--bilan-thermique-chat.modal.run'
URL_CLE = f'{HUB}/api/ai/{APP}/key'
MANAGE_URL = f'/oauth-hub/ai?app={APP}'
KEYS_URL = '/oauth-hub/keys'
CLE_MODAL = 'ws-SECRET-modal-0123'
SECRET_SERVICE = 'secret-du-compte-de-service'
SECRETS = (CLE_MODAL, 'wk-ID-modal', SECRET_SERVICE, 'jeton-du-service', HUB, MODAL, 'modal.run', 'faux-keycloak')

REGLAGES_IA = dict(
    LAB_AI_APP=APP,
    LAB_AI_OAUTH_HUB_URL=HUB,
    LAB_AI_SERVICE_CLIENT_ID='bilan-thermique-admin',
    LAB_AI_SERVICE_CLIENT_SECRET=SECRET_SERVICE,
    LAB_AI_KEYCLOAK_TOKEN_URL=KC_TOKEN,
    LAB_AI_WAIT_S=0,        # un 503 de Modal devient aussitôt `warming`, sans attente
    LAB_AI_TIMEOUT_S=5,
)

FAITS = [{'cle': 'mur.u', 'valeur': 1.35, 'page': 1, 'extrait': 'coefficient U des murs mesuré à 1,35 W/m².K'},
         {'cle': 'baies.uw', 'valeur': 2.8, 'page': 1, 'extrait': 'Uw = 2,8 W/m².K'},
         {'cle': 'ventilation.type', 'valeur': 'vmc_sf_auto', 'page': 1, 'extrait': 'VMC simple flux autoréglable'},
         {'cle': 'toiture.u', 'valeur': 0.2, 'page': 1, 'extrait': 'isolation des combles de 30 cm'},  # inventé
         {'cle': 'mur.u', 'valeur': 99, 'page': 1, 'extrait': 'coefficient U des murs'}]                 # absurde


class Rep:
    """Réponse `requests` minimale."""

    def __init__(self, status, corps=None, brut=None):
        self.status_code = status
        self._corps = corps
        self._brut = brut

    def json(self):
        if self._brut is not None:
            return json.loads(self._brut)
        if self._corps is None:
            raise ValueError('pas de JSON')
        return self._corps


def cle_ok():
    return Rep(200, {'app': APP, 'auth_scheme': 'modal-proxy', 'key_id': 'wk-ID-modal',
                     'key_secret': CLE_MODAL, 'endpoints': {'chat': MODAL}})


def hub_409(code='not_ready', state=None):
    return Rep(409, {'code': code, 'detail': 'phrase du hub', 'state': state, 'manage_url': '/oauth-hub/ai'})


def modal_outil(faits, finish='tool_calls', arguments=None):
    """Réponse `chat/completions` : un appel à proposer_faits."""
    args = arguments if arguments is not None else json.dumps({'faits': faits})
    return Rep(200, {'choices': [{'index': 0, 'finish_reason': finish, 'message': {
        'role': 'assistant', 'content': None,
        'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {'name': 'proposer_faits', 'arguments': args}}]}}],
        'usage': {'prompt_tokens': 1200, 'completion_tokens': 300}})


def modal_fin(texte='Terminé.'):
    return Rep(200, {'choices': [{'index': 0, 'finish_reason': 'stop',
                                  'message': {'role': 'assistant', 'content': texte}}],
                     'usage': {'prompt_tokens': 50, 'completion_tokens': 5}})


class FauxReseau:
    """Remplace `api.lab_ai.requests.post`. Une file de réponses par cible ; la dernière est rejouée."""

    def __init__(self, hub=None, modal=None):
        self.files = {'hub': list(hub or [cle_ok()]), 'modal': list(modal or [AssertionError('Modal non prévu')]),
                      'keycloak': [Rep(200, {'access_token': 'jeton-du-service', 'expires_in': 300})]}
        self.appels = []

    def __call__(self, url, **kw):
        cible = ('keycloak' if url == KC_TOKEN else 'hub' if url.startswith(HUB)
                 else 'modal' if url.startswith(MODAL) else None)
        self.appels.append((cible, url, kw))
        if cible is None:
            raise AssertionError(f'URL inattendue : {url}')
        file = self.files[cible]
        item = file.pop(0) if len(file) > 1 else file[0]
        if isinstance(item, BaseException):
            raise item
        return item

    def vers(self, cible):
        return [a for a in self.appels if a[0] == cible]


# Originaux hors storage : le dépôt ne fait aucun appel réseau (le faux réseau refuse toute autre URL).
@override_settings(STORAGE_DOCUMENTS_ENABLED=False, **REGLAGES_IA)
class CasIA(TestCase):
    """Base : JWKS local, réseau de l'IA fermé par défaut (`self.reseau_ia(...)` pour le remplacer)."""

    def setUp(self):
        super().setUp()
        lab_ai._forget_service_token()
        self.addCleanup(lab_ai._forget_service_token)
        self.reseau = FauxReseau(hub=[AssertionError('oauth-hub non prévu')])
        p = mock.patch('api.lab_ai.requests.post', side_effect=lambda url, **kw: self.reseau(url, **kw))
        p.start()
        self.addCleanup(p.stop)
        jwks = patch_jwks()
        jwks.start()
        self.addCleanup(jwks.stop)
        self.b = Building.objects.create(name='b')
        self.jeton_alice = token_for(sub='alice', preferred_username='alice')
        self.alice = client_for(sub='alice', preferred_username='alice')
        self.alice.credentials(HTTP_AUTHORIZATION=f'Bearer {self.jeton_alice}')

    def reseau_ia(self, **files):
        self.reseau = FauxReseau(**files)
        return self.reseau

    def upload(self, name='audit.txt', data=AUDIT.encode(), client=None):
        r = (client or self.alice).post(f'/api/batiments/{self.b.pk}/documents/', {'file': SimpleUploadedFile(name, data)},
                                        format='multipart')
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def lancer(self, d):
        """Envoi confirmé ; rend (réponse, arguments de la tâche) — la tâche n'est pas jouée."""
        self.reseau_ia()
        with mock.patch('api.tasks.extract_document.delay') as delay:
            r = self.alice.post(f"/api/documents/{d['id']}/extraire/", {'confirm': True}, format='json')
        self.assertEqual(r.status_code, 202, r.content)
        return r, delay.call_args.args

    def assertSansSecret(self, texte):
        for secret in SECRETS:
            self.assertNotIn(secret, texte)


class VuesIATests(CasIA):
    """Estimation et envoi : l'état de l'IA est vérifié avec le jeton de l'appelant, avant toute création."""

    def setUp(self):
        super().setUp()
        self.d = self.upload()
        pk = self.d['id']
        self.vues = {
            'estimation': lambda: self.alice.post(f'/api/documents/{pk}/estimation/', {}, format='json'),
            'extraire': lambda: self.alice.post(f'/api/documents/{pk}/extraire/', {'confirm': True}, format='json'),
        }

    def test_ia_pas_activee_409_avec_lien(self):
        for nom, vue in self.vues.items():
            with self.subTest(nom):
                reseau = self.reseau_ia(hub=[hub_409('not_ready')])
                r = vue()
                self.assertEqual(r.status_code, 409, r.content)
                self.assertEqual(r.json(), {'code': 'ai_not_ready', 'detail': lab_ai._ERRORS['not_ready'][1],
                                            'manage_url': MANAGE_URL,
                                            'manage_label': "Activer l'IA de cette application"})
                self.assertEqual(reseau.vers('modal'), [])
        self.assertFalse(Job.objects.exists())
        self.assertFalse(AIExtractionRun.objects.exclude(provider='local').exists())

    def test_ia_en_construction_409_etat_et_libelle(self):
        """v7 : l'état de l'activation choisit la phrase et le libellé du lien (plus « pas activée »)."""
        for nom, vue in self.vues.items():
            with self.subTest(nom):
                reseau = self.reseau_ia(hub=[hub_409('not_ready', 'building')])
                r = vue()
                self.assertEqual(r.status_code, 409, r.content)
                self.assertEqual(r.json(), {
                    'code': 'ai_not_ready', 'state': 'building', 'manage_url': MANAGE_URL,
                    'manage_label': 'Suivre la construction',
                    'detail': "L'IA de cette application est en cours de construction dans votre compte "
                              'Modal : réessayez dans quelques minutes.'})
                self.assertEqual(reseau.vers('modal'), [])
        self.assertFalse(Job.objects.exists())

    def test_budget_atteint_409_avec_lien(self):
        """v7 : le budget renvoie vers « Mes clés » (consommation), pas vers « Activer »."""
        for nom, vue in self.vues.items():
            with self.subTest(nom):
                self.reseau_ia(hub=[hub_409('budget_reached')])
                r = vue()
                self.assertEqual(r.status_code, 409)
                self.assertEqual(r.json(), {
                    'code': 'ai_budget', 'manage_url': KEYS_URL, 'manage_label': 'Voir ma consommation Modal',
                    'detail': "Crédit Modal du mois presque épuisé : l'IA reprend le mois prochain."})

    def test_app_non_autorisee_403_sans_lien(self):
        for nom, vue in self.vues.items():
            with self.subTest(nom):
                self.reseau_ia(hub=[Rep(403, {'code': 'forbidden'})])
                r = vue()
                self.assertEqual(r.status_code, 403)
                self.assertEqual(r.json()['code'], 'ai_not_allowed')
                self.assertNotIn('manage_url', r.json())
                self.assertNotIn('manage_label', r.json())

    def test_aucune_500_ni_fuite_sur_reponse_imprevue(self):
        pannes = {
            'hub illisible': Rep(200, brut='<html>'),
            'hub clé incomplète': Rep(200, {'key_id': 'wk-ID-modal'}),
            'hub 500': Rep(500),
            'hub 409 inconnu': Rep(409, {'code': 'autre'}),
            'hub injoignable': requests.ConnectionError(f'{URL_CLE} refusé'),
            'hub redirige': Rep(302),
        }
        for nom, vue in self.vues.items():
            for panne, rep in pannes.items():
                with self.subTest(vue=nom, panne=panne):
                    self.reseau_ia(hub=[rep])
                    r = vue()
                    self.assertIn(r.status_code, (502, 504))
                    self.assertTrue(r.json()['code'].startswith('ai_'))
                    self.assertSansSecret(r.content.decode())
        self.assertFalse(Job.objects.exists())

    def test_vue_payee_avec_le_jeton_de_l_appelant(self):
        for nom, vue in self.vues.items():
            with self.subTest(nom), mock.patch('api.tasks.extract_document.delay'):
                reseau = self.reseau_ia()
                self.assertIn(vue().status_code, (200, 202))
                (_, url, kw), = reseau.vers('hub')
                self.assertEqual(url, URL_CLE)
                self.assertEqual(kw['headers'], {'Authorization': f'Bearer {self.jeton_alice}'})
                self.assertNotIn('json', kw)
                self.assertEqual(reseau.vers('keycloak'), [])   # pas de compte de service
                self.assertEqual(reseau.vers('modal'), [])      # l'état seul, jamais le modèle

    def test_estimation(self):
        self.reseau_ia()
        e = self.vues['estimation']().json()
        self.assertEqual((e['provider'], e['key_configured'], e['pages']), ('lab', True, [1]))
        self.assertGreater(e['tokens_estimated'], 100)
        self.assertTrue(e['fits'])

    def test_reglages_sans_appel_reseau(self):
        r = self.alice.get('/api/ai-settings/')
        # v7 : plus de lien ici — l'état réel, la phrase et le lien viennent de /api/ai-status/.
        self.assertEqual(r.json(), {'provider': 'lab', 'label': 'IA du lab (Modal, sur votre compte)'})
        self.assertEqual(self.reseau.appels, [])
        self.assertEqual(self.alice.put('/api/ai-settings/', {'provider': 'claude'}, format='json').status_code, 405)

    def test_etat_ia_pret(self):
        reseau = self.reseau_ia()
        r = self.alice.get('/api/ai-status/')
        self.assertEqual((r.status_code, r.json()), (200, {'ready': True, 'code': None, 'state': None}))
        self.assertEqual(r['Cache-Control'], 'no-store')
        (_, url, kw), = reseau.vers('hub')
        self.assertEqual((url, kw['headers']), (URL_CLE, {'Authorization': f'Bearer {self.jeton_alice}'}))
        self.assertSansSecret(r.content.decode())

    def test_etat_ia_en_construction_et_budget(self):
        cas = {
            'building': (hub_409('not_ready', 'building'), 'not_ready', 'building', MANAGE_URL, 'Suivre la construction'),
            'error': (hub_409('not_ready', 'error'), 'not_ready', 'error', MANAGE_URL, "Voir l'erreur et relancer"),
            'budget': (hub_409('budget_reached'), 'budget', None, KEYS_URL, 'Voir ma consommation Modal'),
        }
        for nom, (rep, code, state, url, label) in cas.items():
            with self.subTest(nom):
                self.reseau_ia(hub=[rep])
                r = self.alice.get('/api/ai-status/')
                self.assertEqual(r.status_code, 200)
                e = r.json()
                self.assertEqual((e['ready'], e['code'], e['state'], e['manage_url'], e['manage_label']),
                                 (False, code, state, url, label))
                self.assertTrue(e['detail'])

    def test_etat_ia_hub_injoignable_502_sans_fuite(self):
        self.reseau_ia(hub=[requests.ConnectionError(f'{URL_CLE} refusé')])
        r = self.alice.get('/api/ai-status/')
        self.assertEqual((r.status_code, r.json()['code']), (502, 'ai_unavailable'))
        self.assertSansSecret(r.content.decode())

    def test_etat_ia_exige_une_connexion(self):
        from rest_framework.test import APIClient
        self.assertIn(APIClient().get('/api/ai-status/').status_code, (401, 403))
        self.assertEqual(self.reseau.appels, [])

    def test_route_de_saisie_de_cle_retiree(self):
        self.assertEqual(self.alice.put('/api/ai-keys/', {'claude_key': 'sk-ant-api03-x'}, format='json').status_code, 404)

    def test_confirmation_avant_tout_appel(self):
        r = self.alice.post(f"/api/documents/{self.d['id']}/extraire/", {}, format='json')
        self.assertEqual((r.status_code, r.json()['code']), (400, 'confirm'))
        self.assertEqual(self.reseau.appels, [])


class TacheExtractionTests(CasIA):
    """La tâche `extract_document`, appelée directement : boucle `proposer_faits`, qui paie, échecs."""

    def jouer(self, args, logs=None):
        handler = logging.Handler()
        handler.emit = lambda rec: (logs if logs is not None else []).append(rec.getMessage())
        logging.getLogger().addHandler(handler)
        try:
            tasks.extract_document.apply(args=args)
        finally:
            logging.getLogger().removeHandler(handler)

    def test_extraction_avec_extraits_cites_au_nom_de_l_auteur(self):
        """Recette du lot : propositions contrôlées, aucune n'entre sans validation ; la tâche paie avec le compte de
        `job.owner_sub` (compte de service + on_behalf_of) ; aucun secret dans réponses, job ou journal."""
        d = self.upload()
        r, args = self.lancer(d)
        reseau = self.reseau_ia(modal=[modal_outil(FAITS), modal_fin()])
        logs = []
        self.jouer(args, logs)
        job = Job.objects.get(pk=r.json()['id'])
        self.assertEqual(job.status, Job.DONE, job.message)
        self.assertEqual(job.owner_sub, 'alice')
        # Qui paie : le `sub` mémorisé, par le compte de service ; la clé est redemandée à chaque appel du modèle.
        self.assertEqual(len(reseau.vers('hub')), 2)
        for _, url, kw in reseau.vers('hub'):
            self.assertEqual(url, URL_CLE)
            self.assertEqual(kw['json'], {'on_behalf_of': 'alice'})
            self.assertEqual(kw['headers'], {'Authorization': 'Bearer jeton-du-service'})
        (_, _, kw), = reseau.vers('keycloak')
        self.assertEqual((kw['data']['grant_type'], kw['data']['client_id']), ('client_credentials', 'bilan-thermique-admin'))
        # Boucle : deux appels, l'outil au format OpenAI, le résultat rendu au modèle au second tour.
        appels = reseau.vers('modal')
        self.assertEqual(len(appels), 2)
        corps1, corps2 = appels[0][2]['json'], appels[1][2]['json']
        self.assertEqual(corps1['tools'][0]['function']['name'], 'proposer_faits')
        self.assertEqual(corps1['tool_choice'], 'auto')
        self.assertNotIn('model', corps1)
        self.assertEqual(corps2['messages'][-2]['tool_calls'][0]['function']['name'], 'proposer_faits')
        self.assertEqual(json.loads(corps2['messages'][-2]['tool_calls'][0]['function']['arguments']), {'faits': FAITS})
        self.assertEqual(corps2['messages'][-1], {'role': 'tool', 'tool_call_id': 'c1', 'content': '5 fait(s) reçu(s).'})
        run = AIExtractionRun.objects.get(pk=job.result['run_id'])
        self.assertEqual((run.provider, run.tokens_input, run.tokens_output), ('lab', 1250, 305))
        props = {(p.key, p.control) for p in FactProposal.objects.all()}
        self.assertIn(('mur.u', 'ok'), props)
        self.assertIn(('toiture.u', 'extrait_introuvable'), props)
        self.assertIn(('mur.u', 'hors_plage'), props)
        self.assertEqual(FactProposal.objects.filter(decision='rejetee').count(), 2)
        self.assertNotIn('mur.u', facts.effective_values(self.b))
        listing = self.alice.get(f'/api/batiments/{self.b.pk}/propositions/')
        self.assertSansSecret(' '.join([listing.content.decode(), job.message, json.dumps(job.result), ' '.join(logs),
                                        str(list(AIExtractionRun.objects.values()))]))
        ok = FactProposal.objects.get(key='mur.u', control='ok')
        self.alice.post(f'/api/propositions/{ok.pk}/decision/', {'decision': 'acceptee'}, format='json')
        f = facts.effective(self.b)['mur.u']
        self.assertEqual((f.method, f.extract['page']), ('document', 1))
        bad = FactProposal.objects.get(key='toiture.u')
        self.assertEqual(self.alice.post(f'/api/propositions/{bad.pk}/decision/', {'decision': 'acceptee'},
                                         format='json').status_code, 400)

    def test_au_plus_trois_appels(self):
        d = self.upload()
        r, args = self.lancer(d)
        reseau = self.reseau_ia(modal=[modal_outil(FAITS[:1])])   # le modèle appelle l'outil indéfiniment
        self.jouer(args)
        self.assertEqual(len(reseau.vers('modal')), documents.MAX_CALLS)
        self.assertEqual(Job.objects.get(pk=r.json()['id']).status, Job.DONE)

    def test_borne_de_temps(self):
        horloge = iter([0.0, 0.0, 88.0, 88.0])
        reseau = self.reseau_ia(modal=[modal_outil(FAITS[:1])])
        rows, _ = documents.run_extraction([AUDIT], [1], on_behalf_of='alice', clock=lambda: next(horloge))
        self.assertEqual(len(reseau.vers('modal')), 1)
        self.assertEqual(len(rows), 1)

    def test_appel_illisible_signale_au_modele(self):
        d = self.upload()
        _, args = self.lancer(d)
        reseau = self.reseau_ia(modal=[modal_outil(None, arguments='{"autre": 1}'), modal_fin()])
        self.jouer(args)
        self.assertIn('illisible', reseau.vers('modal')[1][2]['json']['messages'][-1]['content'])
        self.assertFalse(FactProposal.objects.exists())

    def _echec(self, **files):
        d = self.upload()
        r, args = self.lancer(d)
        self.reseau_ia(**files)
        logs = []
        self.jouer(args, logs)
        job = Job.objects.get(pk=r.json()['id'])
        self.assertEqual(job.status, Job.ERROR)
        self.assertFalse(FactProposal.objects.exists())
        self.assertSansSecret(' '.join([job.message, json.dumps(job.result), ' '.join(logs),
                                        str(list(AIExtractionRun.objects.values()))]))
        run = AIExtractionRun.objects.get(pk=job.result['run_id'])
        self.assertEqual((run.status, run.message), ('ERROR', job.message))
        return job

    def test_ia_desactivee_entre_temps_code_dans_le_job(self):
        job = self._echec(hub=[hub_409('not_ready')])
        self.assertEqual(job.result['code'], 'ai_not_ready')
        self.assertEqual(job.result['manage_url'], MANAGE_URL)
        self.assertEqual(job.result['manage_label'], "Activer l'IA de cette application")
        self.assertEqual(job.message, lab_ai._ERRORS['not_ready'][1])

    def test_job_garde_l_etat_et_le_corps_entier(self):
        """v7 : le job garde `as_dict()` (état, phrase, lien, libellé) : l'interface l'affiche tel quel."""
        job = self._echec(hub=[hub_409('not_ready', 'building')])
        self.assertEqual({k: v for k, v in job.result.items() if k != 'run_id'},
                         lab_ai.LabAIError('not_ready', 'building').as_dict())
        self.assertEqual(job.result['state'], 'building')
        self.assertEqual(job.message, lab_ai.LabAIError('not_ready', 'building').detail)
        job = self._echec(hub=[hub_409('budget_reached')])
        self.assertEqual((job.result['code'], job.result['manage_url'], job.result['manage_label']),
                         ('ai_budget', KEYS_URL, 'Voir ma consommation Modal'))

    def test_modele_qui_demarre_ai_warming(self):
        job = self._echec(modal=[Rep(503)])
        self.assertEqual(job.result['code'], 'ai_warming')
        self.assertNotIn('manage_url', job.result)
        self.assertNotIn('manage_label', job.result)

    def test_pannes_imprevues(self):
        pannes = {
            'modal illisible': (Rep(200, brut='<html>'), 'ai_bad_response'),
            'modal sans choices': (Rep(200, {'choices': []}), 'ai_bad_response'),
            'arguments non JSON': (modal_outil(None, arguments='{pas du json'), 'ai_bad_response'),
            'modal 401': (Rep(401), 'ai_unavailable'),
            'modal délai': (requests.Timeout(f'{MODAL} lent'), 'ai_timeout'),
            'hub injoignable': (None, 'ai_unavailable'),
        }
        for panne, (rep, code) in pannes.items():
            with self.subTest(panne):
                FactProposal.objects.all().delete()
                files = ({'hub': [requests.ConnectionError(f'{URL_CLE} refusé')]} if rep is None else {'modal': [rep]})
                self.assertEqual(self._echec(**files).result['code'], code)

    def test_job_au_nom_d_un_autre_refuse_sans_appel(self):
        d = self.upload()
        run = AIExtractionRun.objects.create(document=BuildingDocument.objects.get(pk=d['id']), owner_sub='alice',
                                             provider='lab', pages_sent=[1])
        job = Job.objects.create(kind='extract_document', owner_sub='bob')
        self.jouer([job.pk, run.pk])
        self.assertEqual(self.reseau.appels, [])
        self.assertEqual(Job.objects.get(pk=job.pk).status, Job.ERROR)

    def test_owner_sub_vide_refuse_sans_appel(self):
        d = self.upload()
        doc = BuildingDocument.objects.get(pk=d['id'])
        BuildingDocument.objects.filter(pk=doc.pk).update(owner_sub='')
        run = AIExtractionRun.objects.create(document=doc, owner_sub='', provider='lab', pages_sent=[1])
        job = Job.objects.create(kind='extract_document', owner_sub='')
        self.jouer([job.pk, run.pk])
        self.assertEqual(self.reseau.appels, [])
        self.assertEqual(Job.objects.get(pk=job.pk).status, Job.ERROR)


class DocumentsTests(CasIA):
    """Ce qui ne touche pas l'IA : XML DPE sans IA, documents personnels, lecteur."""

    def test_xml_dpe_gives_proposals_without_ai_and_needs_validation(self):
        d = self.upload('dpe.xml', DPE_XML)
        self.assertIn('non conservé', d['note'])
        props = {p['key']: p for p in d['proposals']}
        self.assertEqual(props['mur.u']['check'], 'ok')
        self.assertNotIn('mur.u', facts.effective_values(self.b))  # rien n'entre sans clic
        r = self.alice.post(f"/api/propositions/{props['mur.u']['id']}/decision/", {'decision': 'acceptee'}, format='json')
        self.assertEqual(r.status_code, 200)
        f = facts.effective(self.b)['mur.u']
        self.assertEqual((f.value, f.method), (0.8, 'document'))
        self.assertIn('dpe.xml', f.source)
        self.assertEqual(self.reseau.appels, [])

    def test_documents_are_personal(self):
        d = self.upload()
        bob = client_for(sub='bob')
        self.assertEqual(bob.get(f'/api/batiments/{self.b.pk}/documents/').json()['results'], [])
        self.assertEqual(bob.post(f"/api/documents/{d['id']}/extraire/", {'confirm': True}, format='json').status_code, 404)
        self.assertEqual(bob.post(f"/api/documents/{d['id']}/estimation/", {}, format='json').status_code, 404)
        self.assertEqual(self.reseau.appels, [])

    def test_reader_cannot_upload(self):
        from ..models import Portfolio, PortfolioMember
        p = Portfolio.objects.create(name='P', owner_sub='g')
        PortfolioMember.objects.create(portfolio=p, sub='l', role='lecteur')
        b2 = Building.objects.create(name='x', portfolio=p)
        r = client_for(sub='l').post(f'/api/batiments/{b2.pk}/documents/', {'file': SimpleUploadedFile('a.txt', b'x')},
                                     format='multipart')
        self.assertEqual(r.status_code, 403)


class MigrationPurgeTests(TransactionTestCase):
    """0030 vide le coffre, 0031 retire la table : aucune clé ne reste en base."""

    AVANT = [('api', '0029_recalcul')]

    def _migrer(self, cible):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(cible)

    def _dernieres(self):
        return MigrationExecutor(connection).loader.graph.leaf_nodes()

    def test_purge_puis_retrait(self):
        self.addCleanup(lambda: self._migrer(self._dernieres()))
        self._migrer(self.AVANT)
        with connection.cursor() as cur:
            cur.execute(
                "INSERT INTO ai_key_vault (owner_sub, claude_key, mistral_key, albert_key, preferred_provider,"
                " preferred_models, updated_at) VALUES (%s, %s, %s, %s, %s, %s, now()), (%s, %s, %s, %s, %s, %s, now())",
                ['alice', 'gAAAAA-cle-chiffree-alice', '', '', 'claude', '{}',
                 'bob', '', 'cle-en-clair-bob', 'albert-bob', 'mistral', '{}'])

        self._migrer([('api', '0030_purger_cles_ia')])
        with connection.cursor() as cur:
            cur.execute('SELECT count(*) FROM ai_key_vault')
            self.assertEqual(cur.fetchone()[0], 0)

        self._migrer(self._dernieres())
        tables = connection.introspection.table_names()
        self.assertNotIn('ai_key_vault', tables)
        # Aucune table de l'app ne garde une colonne de clé d'IA.
        with connection.cursor() as cur:
            for table in tables:
                noms = [c.name for c in connection.introspection.get_table_description(cur, table)]
                self.assertFalse([n for n in noms if n in ('claude_key', 'mistral_key', 'albert_key', 'preferred_models')],
                                 table)
