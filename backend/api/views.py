from django.shortcuts import get_object_or_404
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework import generics, status
from rest_framework.response import Response
from .models import Department, UserRecord, ParoiModel, Building, Environment, Job
from .serializers import (
    DepartmentSerializer, UserRecordSerializer, CalculRequestSerializer, ParoiModelSerializer,
    BuildingSerializer, EnvironmentSerializer, EnvironmentSummarySerializer,
    EnvironmentObjectsStatusSerializer, StudyObjectSerializer, ReplaceObjectSerializer,
    JobSerializer, BuildingCalculRequestSerializer,
    RefineMeshRequestSerializer, GenerateEnvironmentRequestSerializer, FacadeApplySerializer,
    WeatherFetchRequestSerializer,
    SearchNearbyBuildingsRequestSerializer, GroundAltitudeRequestSerializer,
)
from . import solver
from . import tasks
from . import building_solver
from . import geometry
from . import geodata
from . import elevation
from . import environment_service
from . import joblock
from . import calc_runs
from . import access
from rest_framework.exceptions import PermissionDenied


def _building(request, pk, manage=False):
    """Bâtiment visible par l'appelant (404 sinon) ; `manage` : action de gestion (403 sinon).
    Refonte (Lot 11) : sans effet sur les bâtiments sans parc (tous visibles et gérables, D4)."""
    b = get_object_or_404(access.visible_buildings(request), pk=pk)
    if manage and not access.can_manage(request, b):
        raise PermissionDenied("Action réservée aux gestionnaires de ce bâtiment.")
    return b


def _sub(request):
    """Identifiant Keycloak (`sub`) de l'appelant — l'identité stable (jamais l'email)."""
    return getattr(request.user, 'sub', '') or ''


class MeView(APIView):
    """
    permission_classes = [IsAuthenticated]
    GET /api/me/
    Retourne l'identité de l'utilisateur authentifié (depuis le JWT + DB).
    Crée un UserRecord à la première visite.
    """

    def get(self, request):
        email    = request.user.email
        username = request.user.username
        groups   = request.user.claims.get('groups', [])

        record, created = UserRecord.objects.get_or_create(
            email=email,
            defaults={'display_name': username},
        )

        return Response({
            'email':        email,
            'username':     username,
            'groups':       groups,
            'display_name': record.display_name,
            'department':   DepartmentSerializer(record.department).data
                            if record.department else None,
            'registered_at': record.registered_at,
            'is_new':        created,
        })


class ParoiModelListCreateView(generics.ListCreateAPIView):
    """GET/POST /api/paroi-modeles/ — bibliothèque de modèles de paroi réutilisables."""

    queryset         = ParoiModel.objects.all()
    serializer_class = ParoiModelSerializer


class ParoiModelDetailView(generics.RetrieveUpdateDestroyAPIView):
    """GET/PUT/PATCH/DELETE /api/paroi-modeles/<id>/"""

    queryset         = ParoiModel.objects.all()
    serializer_class = ParoiModelSerializer


class BuildingListCreateView(generics.ListCreateAPIView):
    """GET/POST /api/batiments/ — bâtiments (enveloppe maillée + assignation de parois).
    Refonte (Lot 11) : la liste ne montre que les bâtiments visibles (communs + parcs de l'appelant)."""

    serializer_class = BuildingSerializer

    def get_queryset(self):
        return access.visible_buildings(self.request)

    def perform_create(self, serializer):
        building = serializer.save()
        _sync_expert(self.request, building)   # Lot 26 : enveloppe déjà assignée → faits déduits


def _sync_expert(request, building):
    """Lot 26 (refonte) : l'enveloppe experte (parois assignées) alimente la fiche."""
    from . import expert_facts
    expert_facts.sync_envelope(building, _sub(request), access.name_of(request))


class BuildingDetailView(generics.RetrieveUpdateDestroyAPIView):
    """GET/PUT/PATCH/DELETE /api/batiments/<id>/"""

    serializer_class = BuildingSerializer

    def get_queryset(self):
        return access.visible_buildings(self.request)

    def perform_update(self, serializer):
        if not access.can_manage(self.request, serializer.instance):
            raise PermissionDenied("Action réservée aux gestionnaires de ce bâtiment.")
        before = serializer.instance.environment_id
        building = serializer.save()
        if 'triangles' in self.request.data or 'vertices' in self.request.data:   # l'enveloppe a été réécrite
            _sync_expert(self.request, building)
        if 'environment_id' in self.request.data and building.environment_id != before:
            # Lot 30 : géométrie croisée avec l'environnement relié, ou BD TOPO rétablie s'il est détaché.
            from . import croisement
            if building.environment_id:
                croisement.apply(building)
            else:
                croisement.restore(building)

    def perform_destroy(self, instance):
        if not access.can_manage(self.request, instance):
            raise PermissionDenied("Action réservée aux gestionnaires de ce bâtiment.")
        # Lot 3 (refonte) : le dossier de travail SfM du bâtiment (volume facade-cache) part avec lui.
        import os
        from . import facade_sfm
        pk = instance.pk
        instance.delete()
        facade_sfm.cleanup_workdir(os.path.join(facade_sfm.SFM_DIR, str(pk)))


class SearchNearbyBuildingsView(APIView):
    """
    POST /api/batiments/rechercher/  {lat, lon, radius_m?}
    Lot T (mode simplifié) — cherche les bâtiments réels les plus proches
    (IGN BD TOPO / OpenStreetMap, api.geodata.search_nearby_buildings), chacun
    déjà extrudé en enveloppe groupée (mur_1..mur_N/toiture/sol) prête à être
    envoyée telle quelle à POST /api/batiments/ une fois choisie — synchrone
    (rayon volontairement petit, quelques bâtiments au plus, contrairement à
    la génération d'environnement qui passe par Celery).
    """

    def post(self, request):
        serializer = SearchNearbyBuildingsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            candidates, n_skipped_too_complex = geodata.search_nearby_buildings(
                serializer.validated_data['lat'], serializer.validated_data['lon'],
                serializer.validated_data['radius_m'],
                max_walls=serializer.validated_data.get('max_walls'),
            )
        except geodata.GeodataError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'candidates': candidates, 'n_skipped_too_complex': n_skipped_too_complex})


class GroundAltitudeView(APIView):
    """
    POST /api/altitude/  {lat, lon}
    Lot AA — altitude du terrain en ce point (IGN RGE ALTI en France, repli
    mondial Open-Meteo Elevation). Synchrone : un point, un appel. Sert à
    préremplir Building.georef_ground_z, dont l'absence place silencieusement
    tous les obstacles IGN à leur altitude NGF absolue au-dessus d'un bâtiment
    posé à z = 0.
    """

    def post(self, request):
        serializer = GroundAltitudeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            altitude_m, source = elevation.ground_altitude(
                serializer.validated_data['lat'], serializer.validated_data['lon'],
            )
        except elevation.ElevationError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'altitude_m': round(altitude_m, 2), 'source': source})


class EnvironmentListCreateView(generics.ListCreateAPIView):
    """GET/POST /api/environnements/ — maillages d'environnement (obstacles).
    La liste est un résumé sans maillage (Lot AH : un environnement observé pèse
    plusieurs Mo) ; le détail complet est sur /api/environnements/<id>/."""

    def get_queryset(self):
        # Lot 3 (refonte, L6) : un environnement remplacé par une régénération sort de la liste,
        # sauf s'il est encore celui d'un bâtiment ; `?tous=1` les rend tous.
        from django.db.models import Q
        qs = Environment.objects.all()
        if self.request.query_params.get('tous') != '1':
            qs = qs.filter(Q(replaced_by__isnull=True) | Q(buildings__isnull=False)).distinct()
        return qs

    def get_serializer_class(self):
        return EnvironmentSummarySerializer if self.request.method == 'GET' else EnvironmentSerializer


class EnvironmentDetailView(generics.RetrieveUpdateDestroyAPIView):
    """GET/PUT/PATCH/DELETE /api/environnements/<id>/"""

    queryset         = Environment.objects.all()
    serializer_class = EnvironmentSerializer


class EnvironmentObjectsView(APIView):
    """
    PATCH /api/environnements/<id>/objets/  {ids: [..], status: 'active'|'removed'}
    Lot AH — retire ou restaure des objets (bâtiments, arbres, terrain). Rien
    n'est jamais supprimé : un objet retiré reste restaurable. L'enveloppe
    d'occlusion est recomposée et l'ombrage des bâtiments liés périmé.
    """

    def patch(self, request, pk):
        env = get_object_or_404(Environment, pk=pk)
        if not env.scene_objects:
            return Response({'detail': "Cet environnement n'est pas décomposé en objets "
                                       "(maillage importé d'un seul tenant)."},
                            status=status.HTTP_400_BAD_REQUEST)
        serializer = EnvironmentObjectsStatusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            environment_service.set_status(env, serializer.validated_data['ids'],
                                           serializer.validated_data['status'])
        except environment_service.EnvironmentServiceError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(EnvironmentSerializer(env).data)


class EnvironmentStudyObjectView(APIView):
    """
    POST /api/environnements/<id>/etudier/  {ids: [..], name?, assign_materials?}
    Lot AH/AI — fait d'un bâtiment de l'environnement (ou de PLUSIEURS emprises
    qui n'en forment qu'un : enveloppe reconstruite sur leur union, murs
    intérieurs supprimés) LE bâtiment étudié : Building dans le même repère
    (aligné par construction), lié à cet environnement, parois pré-assignées
    d'après la BD TOPO ; les objets sont retirés des obstacles.
    """

    def post(self, request, pk):
        env = get_object_or_404(Environment, pk=pk)
        serializer = StudyObjectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            building, env, materials = environment_service.study_objects(
                env, data['ids'], data['name'], assign_materials=data['assign_materials'],
            )
        except environment_service.EnvironmentServiceError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'building': BuildingSerializer(building).data,
                         'environment': EnvironmentSerializer(env).data, 'materials': materials},
                        status=status.HTTP_201_CREATED)


class EnvironmentOrthophotoView(APIView):
    """
    GET /api/environnements/<id>/orthophoto/
    Lot AI — orthophoto IGN de l'emprise de l'environnement (JPEG), pour la
    texture de la vue 3D. Récupérée à la demande (1 requête IGN), puis gardée
    en cache disque local au conteneur.
    """

    def get(self, request, pk):
        from django.http import HttpResponse
        env = get_object_or_404(Environment, pk=pk)
        try:
            data = environment_service.orthophoto_bytes(env)
        except environment_service.EnvironmentServiceError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_404_NOT_FOUND)
        response = HttpResponse(data, content_type='image/jpeg')
        response['Cache-Control'] = 'private, max-age=86400'
        return response


class EnvironmentReplaceObjectView(APIView):
    """
    POST /api/environnements/<id>/objets/<obj_id>/remplacer/
         {vertices, triangles, name?, up_axis?, scale?}
    Lot AH — remplace un bâtiment de l'environnement par un modèle 3D importé
    (OBJ/STL), placé automatiquement sur son emprise : rotation, position,
    axe vertical (Y-up / Z-up) et unité (m / cm / mm) ajustés au mieux.
    """

    def post(self, request, pk, obj_id):
        env = get_object_or_404(Environment, pk=pk)
        serializer = ReplaceObjectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            building, env, report = environment_service.replace_object(
                env, obj_id, data['vertices'], [dict(t) for t in data['triangles']],
                name=data['name'], up_axis=data['up_axis'], scale=data['scale'],
            )
        except environment_service.EnvironmentServiceError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'building': BuildingSerializer(building).data,
                         'environment': EnvironmentSerializer(env).data, 'fit': report},
                        status=status.HTTP_201_CREATED)


class GenerateEnvironmentView(APIView):
    """
    POST /api/environnements/generer/
         {lat, lon, radius_m, include_vegetation?, include_terrain?, building_id?, name?}
    Lot AH — génère en tâche de fond un environnement « observé » (LiDAR HD IGN
    croisé avec la BD TOPO, repli BD TOPO / OpenStreetMap hors couverture) et
    l'ENREGISTRE : job.result.environment_id désigne l'environnement créé.
    """

    def post(self, request):
        serializer = GenerateEnvironmentRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        params = dict(serializer.validated_data)
        # PrimaryKeyRelatedField rend une instance : Job.params (JSONField) et
        # la sérialisation Celery n'acceptent qu'un identifiant.
        building = params.pop('building_id', None)
        if building is not None:
            building = _building(request, building.pk, manage=True)
        params['building_id'] = building.pk if building is not None else None

        job = Job.objects.create(kind='generate_environment', params=params, owner_sub=_sub(request))
        tasks.generate_environment.delay(job.id, params)
        return Response(JobSerializer(job).data, status=status.HTTP_202_ACCEPTED)


class FetchWeatherView(APIView):
    """
    POST /api/meteo/recuperer/  {lat, lon, start_date, end_date, north_offset_deg?}
    Lot L — récupère en tâche de fond une série météo horaire réelle (Open-Meteo
    Archive) + position solaire calculée (api.weather_source), directement dans la
    convention azimuth interne de l'app. Endpoint autonome (pas de <id> bâtiment) :
    la météo n'est jamais persistée côté serveur, seulement renvoyée via job.result
    pour que le frontend la reprenne (page Calcul 3D).
    """

    def post(self, request):
        serializer = WeatherFetchRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # dates -> ISO string : JSONField (Job.params) et la sérialisation Celery
        # (JSON) ne savent pas encoder un datetime.date brut.
        params = dict(serializer.validated_data)
        params['start_date'] = params['start_date'].isoformat()
        params['end_date'] = params['end_date'].isoformat()

        job = Job.objects.create(kind='fetch_weather', params=params, owner_sub=_sub(request))
        tasks.fetch_weather.delay(job.id, params)
        return Response(JobSerializer(job).data, status=status.HTTP_202_ACCEPTED)


class JobDetailView(generics.RetrieveAPIView):
    """GET /api/jobs/<id>/ — état d'une tâche asynchrone (polling frontend).
    Refonte (Lot 11) : un job lancé par quelqu'un (owner_sub) n'est rendu qu'à lui ; les jobs
    d'avant la refonte (sans auteur) restent lisibles comme avant — sauf ceux d'un bâtiment que
    l'appelant ne voit pas (le recalcul automatique lance des N2 sans auteur sur des bâtiments de parc)."""

    serializer_class = JobSerializer

    def get_queryset(self):
        from django.db.models import Q
        return Job.objects.filter(Q(owner_sub='') | Q(owner_sub=_sub(self.request)))

    def get_object(self):
        job = super().get_object()
        if not job.owner_sub:
            bid = (job.params or {}).get('building_id') if isinstance(job.params, dict) else None
            if bid is not None and not (isinstance(bid, int) and
                                        access.visible_buildings(self.request).filter(pk=bid).exists()):
                from django.http import Http404
                raise Http404
        return job


class PrecomputeShadowsView(APIView):
    """
    POST /api/batiments/<id>/precalcul-ombrage/
    Lance le précalcul de visibilité solaire (Lot C) pour ce bâtiment, en
    tâche de fond. Un seul calcul d'ombrage à la fois pour tout le lab
    (--concurrency=1 sur le worker) ; on renvoie 409 si un calcul est déjà
    en cours plutôt que de le mettre en file silencieusement.
    """

    def post(self, request, pk):
        building = _building(request, pk, manage=True)

        if not building.envelope.get('triangles'):
            return Response({'detail': "Ce bâtiment n'a pas encore de maillage importé."},
                             status=status.HTTP_400_BAD_REQUEST)

        job = joblock.launch_exclusive(
            'shadow_precompute', {'building_id': building.pk},
            lambda j: tasks.precompute_shadows.delay(j.id, building.pk),
            blocking_kinds=['shadow_precompute'], owner_sub=_sub(request))
        if job is None:
            return Response({'detail': "Un précalcul d'ombrage est déjà en cours pour le lab — réessayez plus tard."},
                             status=status.HTTP_409_CONFLICT)
        return Response(JobSerializer(job).data, status=status.HTTP_202_ACCEPTED)


class BuildingRefineView(APIView):
    """
    POST /api/batiments/<id>/affiner-maillage/  {max_edge_length}
    Subdivise les triangles dont un côté dépasse max_edge_length (api.geometry.
    refine_envelope), en conservant l'assignation de paroi de chaque triangle
    parent sur ses enfants. Marque l'ombrage précalculé comme périmé.
    """

    def post(self, request, pk):
        building = _building(request, pk, manage=True)
        serializer = RefineMeshRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        envelope = building.envelope
        if not envelope.get('triangles'):
            return Response({'detail': "Ce bâtiment n'a pas encore de maillage importé."},
                             status=status.HTTP_400_BAD_REQUEST)

        try:
            new_vertices, new_triangles = geometry.refine_envelope(
                envelope['vertices'], envelope['triangles'], serializer.validated_data['max_edge_length'],
            )
            new_triangles = geometry.compute_envelope_geometry(new_vertices, new_triangles)
        except geometry.GeometryError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        building.envelope = {'vertices': new_vertices, 'triangles': new_triangles}
        building.sun_visibility_stale = True
        building.save(update_fields=['envelope', 'sun_visibility_stale', 'updated_at'])
        _sync_expert(request, building)

        return Response(BuildingSerializer(building).data)


class BuildingCalculView(APIView):
    """
    POST /api/batiments/<id>/calcul-3d/
    Lance en tâche de fond la simulation du bâtiment entier (Lot D) : un
    système EF par triangle, tous couplés à un même nœud d'air pondéré par
    aire (api/building_solver.py). Mesuré à ~28 s pour 338 triangles sur une
    année horaire complète — trop long pour une requête HTTP synchrone dès
    qu'un bâtiment réel dépasse quelques centaines de triangles, d'où le
    passage en Celery (même mutex lab-wide qu'au Lot C : un calcul lourd à
    la fois, --concurrency=1 sur le worker).
    """

    def post(self, request, pk):
        building = _building(request, pk, manage=True)
        serializer = BuildingCalculRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        triangles = building.envelope.get('triangles', [])
        if not triangles:
            return Response({'detail': "Ce bâtiment n'a pas encore de maillage importé."},
                             status=status.HTTP_400_BAD_REQUEST)

        unassigned = sum(1 for t in triangles if t.get('paroi_model_id') is None)
        if unassigned:
            return Response(
                {'detail': f"{unassigned} triangle(s) sans modèle de paroi assigné — complétez l'assignation."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        shadow_mode = serializer.validated_data.get('shadow_mode', 'precomputed')
        if shadow_mode == 'precomputed' and building.sun_visibility_stale:
            return Response(
                {'detail': "L'ombrage précalculé est périmé (enveloppe ou environnement modifié depuis) — "
                           "relancez le précalcul, ou choisissez le mode temps réel."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if shadow_mode == 'realtime':
            env_envelope = building.environment.envelope if building.environment_id else None
            try:
                building_solver.check_realtime_cost(building.envelope, env_envelope,
                                                    len(serializer.validated_data['weather']))
            except building_solver.BuildingSimulationError as exc:
                return Response({'detail': str(exc), 'code': 'cost'}, status=status.HTTP_400_BAD_REQUEST)

        payload = serializer.validated_data
        job = joblock.launch_exclusive(
            'building_calcul', {'building_id': building.pk},
            lambda j: tasks.run_building_calcul.delay(j.id, building.pk, payload),
            owner_sub=_sub(request),
            on_created=lambda j: calc_runs.create_n2_run(building, j, payload, _sub(request)))
        if job is None:
            return Response({'detail': "Un calcul est déjà en cours pour le lab — réessayez plus tard."},
                             status=status.HTTP_409_CONFLICT)
        return Response(JobSerializer(job).data, status=status.HTTP_202_ACCEPTED)


class Calcul1DView(APIView):
    """
    POST /api/calcul-1d/
    Simule le régime transitoire 1D d'une paroi multicouche, heure par heure,
    à partir de sa définition, du maillage souhaité, des conditions aux
    limites intérieures et d'une série météo extérieure. Voir api/solver.py.
    """

    def post(self, request):
        serializer = CalculRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = solver.run_simulation(serializer.validated_data)
        except solver.SimulationError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(result)


class FacadeAnalyseView(APIView):
    """
    POST /api/batiments/<id>/facades/analyser/
    Lot AK — lance l'analyse des façades sur les photos de rue Panoramax
    (texture, baies). Même verrou « un calcul lourd à la fois » que le reste.
    """

    def post(self, request, pk):
        building = _building(request, pk, manage=True)
        if building.georef_lat is None or not building.envelope.get('triangles'):
            return Response({'detail': "Bâtiment sans maillage ou non géoréférencé."},
                            status=status.HTTP_400_BAD_REQUEST)
        job = joblock.launch_exclusive(
            'analyse_facades', {'building_id': building.pk},
            lambda j: tasks.analyse_facades.delay(j.id, building.pk), owner_sub=_sub(request))
        if job is None:
            return Response({'detail': "Un calcul est déjà en cours pour le lab — réessayez plus tard."},
                            status=status.HTTP_409_CONFLICT)
        return Response(JobSerializer(job).data, status=status.HTTP_202_ACCEPTED)


class FacadeRecomposeView(APIView):
    """
    POST /api/batiments/<id>/facades/recomposer/
    Lot AL — recompose en tâche de fond les textures multi-vues perdues (cache
    effacé par un redéploiement), à partir des vues et recalages enregistrés.
    """

    def post(self, request, pk):
        building = _building(request, pk, manage=True)
        if not (building.facades or {}).get('facades'):
            return Response({'detail': "Façades non analysées."}, status=status.HTTP_400_BAD_REQUEST)
        job = joblock.launch_exclusive(
            'recompose_facades', {'building_id': building.pk},
            lambda j: tasks.recompose_facades.delay(j.id, building.pk), owner_sub=_sub(request))
        if job is None:
            return Response({'detail': "Un calcul est déjà en cours pour le lab — réessayez plus tard."},
                            status=status.HTTP_409_CONFLICT)
        return Response(JobSerializer(job).data, status=status.HTTP_202_ACCEPTED)


class FacadeTextureView(APIView):
    """GET /api/batiments/<id>/facades/<group>/texture/ — texture redressée (JPEG)."""

    def get(self, request, pk, group):
        from django.http import HttpResponse
        from . import facades
        building = _building(request, pk, manage=False)
        entry = (building.facades or {}).get('facades', {}).get(group)
        if not entry or not entry.get('texture_key'):
            return Response({'detail': "Pas de texture pour cette façade."}, status=status.HTTP_404_NOT_FOUND)
        try:
            data = facades.regenerate_texture(building.pk, entry, building.georef_north_offset_deg or 0.0)
        except facades.TextureMissing as exc:
            return Response({'detail': str(exc), 'code': 'recompose'}, status=status.HTTP_404_NOT_FOUND)
        except facades.FacadeError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_404_NOT_FOUND)
        response = HttpResponse(data, content_type='image/jpeg')
        response['Cache-Control'] = 'private, max-age=86400'
        return response


class FacadeApplyView(APIView):
    """
    POST /api/batiments/<id>/facades/appliquer/
         {glazing_model_id, wall_model_id?, fallback_ratio?, use_detection?: {groupe: bool}}
    Lot AK — intègre les VRAIS vitrages dans le maillage : baies détectées sur
    les façades vues en photo, fenêtres régulières à `fallback_ratio` sinon.
    Toujours à partir de l'enveloppe de base : on peut réappliquer autrement.
    """

    def post(self, request, pk):
        from . import facades
        building = _building(request, pk, manage=True)
        data_f = building.facades or {}
        base = data_f.get('base') or {
            'vertices': building.envelope['vertices'],
            'triangles': [{k: v for k, v in t.items() if k not in ('area', 'normal', 'tilt_deg', 'azimuth_deg')}
                          for t in building.envelope['triangles']],
        }
        serializer = FacadeApplySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        d = serializer.validated_data
        vertices, triangles, report = facades.apply_openings(
            base['vertices'], base['triangles'], data_f.get('facades', {}), d['glazing_model_id'].pk,
            d['fallback_ratio'], d['use_detection'],
            wall_model_id=d['wall_model_id'].pk if d['wall_model_id'] else None,
            reference=data_f.get('reference') if d['use_reference'] else None,
        )
        try:
            computed = geometry.compute_envelope_geometry(vertices, triangles)
        except geometry.GeometryError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        building.envelope = {'vertices': vertices, 'triangles': computed}
        building.facades = {**data_f, 'base': base, 'applied': {
            'report': report, 'glazing_model_id': d['glazing_model_id'].pk, 'fallback_ratio': d['fallback_ratio'],
            'use_reference': d['use_reference'],
        }}
        building.sun_visibility_stale = True
        building.save(update_fields=['envelope', 'facades', 'sun_visibility_stale', 'updated_at'])
        _sync_expert(request, building)
        return Response({'building': BuildingSerializer(building).data, 'report': report})
