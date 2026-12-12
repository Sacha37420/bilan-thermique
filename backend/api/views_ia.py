"""Intelligence artificielle du lab sur le compte de l'utilisateur (Lot 21, refonte — § B8 ; chantier modal-ia).

GET /api/ai-settings/        l'IA de l'app : celle du lab (Modal, par oauth-hub) (aucun appel réseau)
GET /api/ai-status/          état réel pour l'appelant (`lab_ai.status_view`, contrat modal-ia I3 v7) : bandeau du frontend
GET/POST /api/batiments/<id>/documents/        dépôt (multipart `file`), lecture locale ; XML DPE → propositions sans IA
DELETE /api/documents/<id>/
POST /api/documents/<id>/estimation/           {pages?} → pages et jetons estimés, avant envoi ; IA pas prête ⇒ ai_<code>
POST /api/documents/<id>/extraire/             {pages?, confirm: true} → job (compte Modal de l'appelant)
GET  /api/batiments/<id>/propositions/
POST /api/propositions/<id>/decision/          {decision: acceptee|rejetee}

Chantier modal-ia (I4) : Claude, Mistral et Albert sont retirés, ainsi que le coffre des clés (`AiKeyVault`) et sa
route de saisie `/api/ai-keys/` (seule route retirée : son modèle disparaît). `PUT /api/ai-settings/` (choix du
fournisseur et du modèle) disparaît avec lui : un seul modèle sert l'app (`lab-ai.json`). Une erreur de l'IA rend
`LabAIError.as_dict()` — `{"code": "ai_<code>", "detail", "manage_url"?, "manage_label"?, "state"?}` — avec le
statut de `LabAIError`, jamais 500 (v7 : phrase, lien et libellé viennent tous de `api/lab_ai.py`).
Le champ `provider` éventuellement envoyé par un ancien client est ignoré.
"""

from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from . import access, documents, facts, lab_ai, storage_client, tasks
from .models import AIExtractionRun, BuildingDocument, FactProposal, Job
from .serializers import JobSerializer

PROVIDER = 'lab'
PROVIDER_LABEL = 'IA du lab (Modal, sur votre compte)'


class AiSettingsView(APIView):
    """Ce que l'interface affiche de l'IA de l'app. Ne demande rien à oauth-hub : l'état réel, avec la phrase et
    le lien à suivre, est rendu par `GET /api/ai-status/` (v7) et revérifié à l'estimation et à l'envoi."""

    def get(self, request):
        return Response({'provider': PROVIDER, 'label': PROVIDER_LABEL})


def ia_prete(request):
    """Lancement anticipé : l'IA de l'app est-elle prête pour l'appelant ? Lève `LabAIError` sinon
    (`not_ready`/`budget` compris)."""
    if not request.auth or not isinstance(request.auth, str):
        raise lab_ai.LabAIError('not_ready')
    etat = lab_ai.status(user_token=request.auth)
    if not etat.get('ready'):
        # v7 : l'état (construction, échec, arrêt, mise à jour) choisit la phrase et le lien.
        raise lab_ai.LabAIError(etat.get('code') or 'not_ready', etat.get('state'))


def _doc(d):
    return {'id': d.pk, 'kind': d.kind, 'filename': d.filename, 'size_bytes': d.size_bytes, 'n_pages': len(d.pages),
            'pages_with_text': [i + 1 for i, t in enumerate(d.pages) if t.strip()], 'stored': bool(d.storage_path),
            'created_at': d.created_at}


def _prop(p):
    spec = facts.BY_KEY.get(p.key)
    return {'id': p.pk, 'key': p.key, 'label': spec.label if spec else p.key, 'value': p.value, 'unit': p.unit, 'page': p.page,
            'extract': p.extract, 'check': p.control, 'check_message': p.control_message, 'decision': p.decision,
            'document': p.run.document.filename, 'provider': p.run.provider, 'run_id': p.run_id}


def _my_doc(request, pk):
    d = get_object_or_404(BuildingDocument.objects.filter(building__in=access.visible_buildings(request)), pk=pk)
    if not access.can_see_personal(request, d.building, d.owner_sub):
        from django.http import Http404
        raise Http404
    return d


class DocumentsView(APIView):
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request, pk):
        b = get_object_or_404(access.visible_buildings(request), pk=pk)
        docs = [d for d in b.documents.all() if access.can_see_personal(request, b, d.owner_sub)]
        return Response({'results': [_doc(d) for d in docs], 'storage': storage_client.enabled()})

    def post(self, request, pk):
        b = get_object_or_404(access.visible_buildings(request), pk=pk)
        if not access.can_declare(request, b):
            return Response({'detail': 'Lecture seule sur ce bâtiment.'}, status=status.HTTP_403_FORBIDDEN)
        f = request.FILES.get('file')
        if f is None:
            return Response({'detail': 'Fichier attendu (champ « file »).'}, status=status.HTTP_400_BAD_REQUEST)
        if f.size > documents.MAX_BYTES:
            return Response({'detail': 'Fichier trop volumineux (15 Mo au plus).'}, status=status.HTTP_400_BAD_REQUEST)
        data = f.read()
        try:
            kind, pages, local = documents.read_upload(f.name, data)
        except documents.DocumentError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        path, note = '', None
        if storage_client.enabled():
            try:
                path = storage_client.upload_personal(request.auth, request.user.username, b.pk, f.name, data,
                                                      getattr(f, 'content_type', '') or 'application/octet-stream')
            except storage_client.StorageError as exc:
                note = f'Original non conservé ({exc}).'
        else:
            note = 'Original non conservé : storage non relié (seul le texte lu est gardé).'
        d = BuildingDocument.objects.create(building=b, owner_sub=access.sub_of(request), kind=kind, filename=f.name[:200],
                                            size_bytes=len(data), storage_path=path, pages=pages)
        out = {**_doc(d), 'note': note, 'proposals': []}
        if local:
            run = AIExtractionRun.objects.create(document=d, owner_sub=d.owner_sub, provider='local', status='DONE',
                                                 message='XML DPE lu sans IA')
            rows = [(k, v, 1, ex) for k, v, ex in local]
            out['proposals'] = [_prop(p) for p in documents.make_proposals(run, b, rows, [d.pages[0] + '\n' + '\n'.join(ex for *_, ex in local)])]
        return Response(out, status=status.HTTP_201_CREATED)


class DocumentDetailView(APIView):
    def delete(self, request, pk):
        _my_doc(request, pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _params(request, d):
    pages = request.data.get('pages')
    if pages is not None and (not isinstance(pages, list) or not all(isinstance(i, int) for i in pages)):
        raise documents.DocumentError('Pages : liste de numéros.')
    idx = documents.pages_to_send(d.pages, pages)
    if not idx:
        raise documents.DocumentError('Aucune page avec du texte à envoyer (document scanné : lecture par image non prise en charge).')
    return idx


class EstimateView(APIView):
    def post(self, request, pk):
        d = _my_doc(request, pk)
        try:
            idx = _params(request, d)
        except documents.DocumentError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        try:
            ia_prete(request)
        except lab_ai.LabAIError as exc:
            return Response(exc.as_dict(), status=exc.status)
        est = documents.estimate(d.pages, idx)
        return Response({'provider': PROVIDER, 'provider_label': PROVIDER_LABEL, 'model': '',
                         'pages': idx, 'tokens_estimated': est,
                         'fits': est < documents.CONTEXT_TOKENS - documents.MAX_OUTPUT_TOKENS,
                         'key_configured': True,
                         'warning': 'Le texte de ces pages sera envoyé à l’IA du lab, sur votre compte Modal.'})


class ExtractView(APIView):
    def post(self, request, pk):
        d = _my_doc(request, pk)
        sub = access.sub_of(request)
        if d.owner_sub != sub:
            return Response({'detail': 'Seul l’auteur du document peut l’envoyer à son IA.'}, status=status.HTTP_403_FORBIDDEN)
        if request.data.get('confirm') is not True:
            return Response({'detail': 'Confirmation attendue (voir l’estimation avant envoi).', 'code': 'confirm'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            idx = _params(request, d)
        except documents.DocumentError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        try:
            ia_prete(request)
        except lab_ai.LabAIError as exc:
            return Response(exc.as_dict(), status=exc.status)
        run = AIExtractionRun.objects.create(document=d, owner_sub=sub, provider=PROVIDER, model='', pages_sent=idx,
                                             tokens_estimated=documents.estimate(d.pages, idx))
        # La tâche paie avec le compte de `job.owner_sub` (on_behalf_of) : le `sub` de l'appelant, mémorisé ici.
        job = Job.objects.create(kind='extract_document', params={'document_id': d.pk, 'run_id': run.pk}, owner_sub=sub)
        tasks.extract_document.delay(job.id, run.pk)
        return Response({**JobSerializer(job).data, 'run_id': run.pk}, status=status.HTTP_202_ACCEPTED)


class ProposalsView(APIView):
    def get(self, request, pk):
        b = get_object_or_404(access.visible_buildings(request), pk=pk)
        qs = b.proposals.select_related('run__document').order_by('-run__created_at', 'key')
        rows = [_prop(p) for p in qs if access.can_see_personal(request, b, p.run.owner_sub)]
        return Response({'results': rows[:300]})


class DecisionView(APIView):
    def post(self, request, pk):
        p = get_object_or_404(FactProposal.objects.select_related('run__document', 'building')
                              .filter(building__in=access.visible_buildings(request)), pk=pk)
        if not access.can_see_personal(request, p.building, p.run.owner_sub) or not access.can_declare(request, p.building):
            return Response(status=status.HTTP_404_NOT_FOUND)
        decision = request.data.get('decision')
        try:
            decide(p, decision, access.sub_of(request), access.name_of(request))
        except documents.DocumentError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(_prop(p))


def decide(p, decision, sub, name, via=''):
    """Décision sur une proposition (interface ou MCP). Acceptée ⇒ fait `document` avec extrait et page."""
    if decision not in ('acceptee', 'rejetee') or p.decision != 'en_attente':
        raise documents.DocumentError('Décision attendue (acceptee ou rejetee) sur une proposition en attente.')
    if decision == 'acceptee':
        if p.control not in documents.ACCEPTABLE:
            raise documents.DocumentError('Proposition écartée par le contrôle automatique.')
        src = f'document « {p.run.document.filename} »' + (f' p. {p.page}' if p.page else '') + via
        p.fact = facts.record(p.building, p.key, p.value, 'document', source=src, author_sub=sub, author_name=name,
                              extract={'document_id': p.run.document_id, 'page': p.page, 'texte': p.extract[:300]})
    p.decision, p.decided_by, p.decided_at = decision, sub, timezone.now()
    p.save(update_fields=['decision', 'decided_by', 'decided_at', 'fact'])
    return p
