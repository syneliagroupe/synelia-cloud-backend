from __future__ import annotations

import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, status
from synelia_contract import modeles as m
from synelia_fournisseurs import PiloteKubernetes, cible_par_defaut, pilote
from synelia_fournisseurs.kubernetes import CHARTS, K8S, nom_k8s
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id

from synelia.audit import journaliser
from synelia.cibles import exiger_espace
from synelia.deps import Contexte, Page, exige, exiger_confirmation
from synelia.modules.espaces.service import exiger_site, verifier_quota
from synelia.modules.kubernetes.service import (
    cible_k8s,
    depot_cluster,
    depot_pool,
    exiger_libre,
    exiger_modules_connus,
    kubeconfig_reel,
    metriques_instantanees,
    ouvrir_operation,
    pilote_k8s,
    reconcilier_statut,
    taille_pool,
    taille_pools,
)
from synelia.travaux import demarrer_travail

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/kubernetes", tags=["Kubernetes"])

VERSIONS = ["1.31.4", "1.32.2", "1.33.0"]

# Même triplet que `vms.router._SERIES` (module VM) : un instantané réel, pas un historique
# persisté — cf. `metriques_instantanees`.
_SERIES_K8S = [("cpu", "%"), ("ram", "%"), ("reseau_entrant", "Mo/s")]


_MODULES = [
    ("cni", "Réseau de pods", "Posé avec le cluster", "réseau", True),
    ("traefik", "Traefik", "Contrôleur d'entrée HTTP/S", "réseau", True),
    (
        "ingress-nginx",
        "Ingress NGINX",
        "Contrôleur d'entrée HTTP/S ; projet arrêté en mars 2026, sans correctif de sécurité",
        "réseau",
        False,
    ),
    (
        "monitoring",
        "Monitoring",
        "Surveillance et alerting (Prometheus/Grafana)",
        "observabilité",
        True,
    ),
    ("cert-manager", "cert-manager", "Certificats TLS automatiques", "sécurité", True),
    (
        "autoscaler",
        "Mesures pour l'autoscaling",
        "metrics-server : ce que lit l'autoscaling horizontal de pods",
        "échelle",
        False,
    ),
    ("argocd", "Argo CD", "Déploiement continu depuis Git", "livraison", False),
]


def _version_detail(version: str, recommandee: bool = False) -> m.VersionK8s:
    return m.VersionK8s(version=version, statut="recommandee" if recommandee else "supportee")


def _numero(version: str) -> tuple[int, int, int]:
    lu = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version)
    if not lu:
        raise erreurs.validation(
            "Version Kubernetes invalide.", {"version": "Trois nombres, par exemple 1.33.0."}
        )
    return int(lu[1]), int(lu[2]), int(lu[3])


_NOEUDS_MAX = 50
_LABEL = r"([a-z0-9.-]+/)?[A-Za-z0-9]([A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?=[A-Za-z0-9_.-]{0,63}"
# Le kubelet refuse de démarrer avec un label de ces domaines, hors `node.` et `kubelet.`.
_LABEL_RESERVE = r"(?!(node|kubelet)\.kubernetes\.io/)([a-z0-9.-]+\.)?(kubernetes|k8s)\.io/.*"
_TAINT = _LABEL + r":(NoSchedule|PreferNoSchedule|NoExecute)"


def _pool_valide(p: Any, pool: m.PoolWorkers, minimum: int = 1) -> m.PoolWorkers:
    """Le pool tel que le socle le tiendra, ou un refus qui dit quel champ ne passe pas."""
    champs: dict[str, str] = {}
    if not minimum <= pool.nodes <= _NOEUDS_MAX:
        champs["nodes"] = f"De {minimum} à {_NOEUDS_MAX} nœuds."
    if not nom_k8s(pool.nom) or nom_k8s(pool.nom) in ("default-master", "default-worker"):
        champs["nom"] = "Au moins une lettre ou un chiffre, hors noms réservés."
    if pool.diskGo is not None and not 20 <= pool.diskGo <= 2000:
        champs["diskGo"] = "De 20 à 2000 Go."
    if p.type == "proxmox" and taille_pool(pool.flavor) is None:
        champs["flavor"] = "Un gabarit du catalogue, ou « 4 vCPU · 8 Go »."
    if any(not re.fullmatch(_LABEL, x) for x in pool.labels or ()):
        champs["labels"] = "Forme cle=valeur."
    elif any(re.fullmatch(_LABEL_RESERVE, x) for x in pool.labels or ()):
        champs["labels"] = "Les domaines kubernetes.io et k8s.io sont réservés."
    if any(not re.fullmatch(_TAINT, x) for x in pool.taints or ()):
        champs["taints"] = "Forme cle=valeur:NoSchedule."
    if champs:
        raise erreurs.validation(f"Pool « {pool.nom} » invalide.", champs)
    if not p.pools_libres and (pool.labels or pool.taints):
        raise erreurs.non_porte("Ce socle ne pose ni label ni taint sur les nœuds d'un pool.", K8S)
    # Aucun des deux socles n'ajuste seul la taille d'un pool : ne pas l'afficher comme tel.
    return pool.model_copy(update={"autoscale": None}) if p.est_reel else pool


def _exiger_noms_distincts(pools: list[str]) -> None:
    """« Web A » et « web-a » deviennent le même pool sur le socle."""
    noms = [nom_k8s(x) for x in pools]
    if double := next((x for i, x in enumerate(noms) if x in noms[:i]), None):
        raise erreurs.nom_deja_pris(double)


async def _assembler_pools_cluster(ctx: Contexte, cluster: m.ClusterK8s) -> m.ClusterK8s:
    """Assemble les pools d'un cluster depuis depot_pool pour une source de vérité unique.

    Tous les pools (créés avec le cluster ou ajoutés après) vivent maintenant dans depot_pool ;
    cette fonction remplace le champ `pools` vide du ClusterK8s stocké par les pools réels."""
    pools = await depot_pool.tous(ctx, parent_id=cluster.id)
    return cluster.model_copy(update={"pools": pools})


@router.get("", response_model=m.KubernetesGetResponse, response_model_exclude_none=True)
async def lister_clusters(
    page: Page,
    espaceId: str | None = None,  # noqa: N803
    site: str | None = None,
    statut: str | None = None,
    ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True)),
) -> Any:
    resultat = await depot_cluster.lister(
        ctx,
        page,
        filtre=lambda c: (
            (not espaceId or c.espaceId == espaceId)
            and (not site or c.site == site)
            and (not statut or c.statut == statut)
        ),
        tri_defaut="nom",
    )
    # Reconcile-on-read : sans ça un cluster resterait affiché `provisioning` indéfiniment
    # dans la liste, même après achèvement réel côté Magnum (cf. `reconcilier_statut`).
    # Assembler aussi les pools depuis depot_pool pour chaque cluster (source de vérité unique).
    clusters_reconcilies = [await reconcilier_statut(ctx, c) for c in resultat["donnees"]]
    resultat["donnees"] = [await _assembler_pools_cluster(ctx, c) for c in clusters_reconcilies]
    return resultat


@router.post(
    "",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def creer_cluster(
    corps: m.ClusterK8sCreation, ctx: Contexte = Depends(exige("vm.create_delete"))
) -> Any:
    await depot_cluster.exiger_nom_libre(ctx, corps.nom)
    exiger_site(await exiger_espace(ctx, corps.espaceId), corps.site)
    p = await pilote_k8s(ctx, corps.espaceId)
    p.exiger(K8S, "Kubernetes")
    _numero(corps.version)
    exiger_modules_connus(corps.modules or [])
    if not corps.pools and not p.pools_libres:
        raise erreurs.validation("Au moins un pool de workers.", {"pools": "Ajoutez un pool."})
    pools = [_pool_valide(p, x) for x in corps.pools]
    _exiger_noms_distincts([x.nom for x in pools])
    await verifier_quota(ctx, corps.espaceId, *taille_pools(pools))
    cluster = m.ClusterK8s(
        id=nouvel_id(),
        espaceId=corps.espaceId,
        nom=corps.nom,
        version=corps.version.removeprefix("v"),
        controlPlane=m.ControlPlane(
            mode=corps.controlPlane.mode, nodes=3 if corps.controlPlane.mode == "ha" else 1
        ),
        pools=pools,
        modules=corps.modules or [],
        statut="provisioning",
        site=corps.site,
    )
    await depot_cluster.creer(ctx, cluster)
    await journaliser(
        ctx, action="k8s.creation", cible_type="k8s_cluster", cible_id=cluster.id, cible=cluster.nom
    )
    return await demarrer_travail(
        ctx,
        "k8s.create",
        cluster.nom,
        cible_type="k8s_cluster",
        cible_id=cluster.id,
        entree=corps.model_dump(mode="json"),
    )


@router.get(
    "/modules", response_model=m.KubernetesModulesGetResponse, response_model_exclude_none=True
)
async def lister_modules_k8s(
    version: str | None = None, ctx: Contexte = Depends(exige(None))
) -> Any:  # noqa: PLE0118
    items = [
        m.KubernetesModulesGetResponseItem(
            slug=slug,
            nom=nom,
            description=description,
            categorie=categorie,
            version=CHARTS[slug].version.removeprefix("v") if slug in CHARTS else "socle",
            recommande=recommande,
            coutMensuel=0,
        )
        for slug, nom, description, categorie, recommande in _MODULES
    ]
    return items  # chaque version vaut pour toutes les versions de Kubernetes proposées


@router.get("/versions", response_model=list[m.VersionK8s], response_model_exclude_none=True)
async def lister_versions_k8s(ctx: Contexte = Depends(exige(None))) -> Any:
    # Sur OpenStack, seules existent les versions des modèles de cluster du socle. Un socle qui
    # ne répond pas laisse la liste du produit.
    p = pilote(cible_par_defaut(), PiloteKubernetes)
    try:
        versions = await p.versions() or VERSIONS
    except Exception as exc:  # noqa: BLE001
        logger.warning("versions Kubernetes du socle illisibles : %s", exc)
        versions = VERSIONS
    return [_version_detail(v, recommandee=i == 0) for i, v in enumerate(versions)]


@router.get("/{clusterId}", response_model=m.ClusterK8s, response_model_exclude_none=True)
async def obtenir_cluster(
    clusterId: str, ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True))
) -> Any:  # noqa: N803
    cluster = await depot_cluster.obtenir(ctx, clusterId)
    cluster_reconcilie = await reconcilier_statut(ctx, cluster)
    # Assembler les pools depuis depot_pool pour une source de vérité unique.
    return await _assembler_pools_cluster(ctx, cluster_reconcilie)


@router.get(
    "/{clusterId}/metriques",
    response_model=m.KubernetesClusterIdMetriquesGetResponse,
    response_model_exclude_none=True,
)
async def obtenir_metriques_k8s(
    clusterId: str, ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True))
) -> Any:  # noqa: N803
    cluster = await depot_cluster.obtenir(ctx, clusterId)
    # Agrégat réel (diagnostics Nova/libvirt des VM masters/workers du cluster) : `None` en
    # simulation ou tant que Magnum n'a créé aucune VM identifiable — cf. `metriques_instantanees`.
    # Pas de valeur inventée pour meubler la page en attendant.
    resultat = await metriques_instantanees(ctx, cluster)
    ts = maintenant()
    agrege = (resultat or {}).get("agrege")
    series = [
        m.Serie(
            metrique=metrique,
            unite=unite,
            fenetre="24h",
            points=[m.PointSerie(ts=ts, valeur=agrege[metrique])]
            if agrege and metrique in agrege
            else [],
        )
        for metrique, unite in _SERIES_K8S
    ]
    noeuds = [m.Noeud.model_validate(n) for n in (resultat or {}).get("noeuds", [])]
    return m.KubernetesClusterIdMetriquesGetResponse(series=series, noeuds=noeuds)


@router.delete(
    "/{clusterId}",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def supprimer_cluster(
    clusterId: str,
    confirmation: str | None = None,
    ctx: Contexte = Depends(exige("vm.create_delete")),
) -> Any:  # noqa: N803
    cluster = await depot_cluster.obtenir(ctx, clusterId)
    exiger_confirmation(cluster.nom, confirmation)
    await exiger_libre(ctx, clusterId)
    await journaliser(
        ctx,
        action="k8s.suppression",
        cible_type="k8s_cluster",
        cible_id=clusterId,
        cible=cluster.nom,
    )
    return await demarrer_travail(
        ctx,
        "k8s.delete",
        cluster.nom,
        cible_type="k8s_cluster",
        cible_id=clusterId,
        etapes=[
            {"nom": "Décommissionner les pools de workers", "dureeS": 180},
            {"nom": "Supprimer le cluster", "dureeS": 240},
        ],
    )


@router.get(
    "/{clusterId}/kubeconfig", response_model=m.Kubeconfig, response_model_exclude_none=True
)
async def obtenir_kubeconfig(
    clusterId: str, ctx: Contexte = Depends(exige("component.restart"))
) -> Any:  # noqa: N803
    cluster = await depot_cluster.obtenir(ctx, clusterId)
    if reel := await kubeconfig_reel(ctx, cluster):
        return m.Kubeconfig(contenu=reel, expire=None, utilisateur="synelia-paas")
    if (await cible_k8s(ctx, cluster))[0].est_reel:
        raise erreurs.amont_indisponible("kubernetes", "Kubeconfig illisible sur ce cluster.")
    contenu = (
        f"apiVersion: v1\nkind: Config\nclusters:\n- name: {cluster.nom}\n"
        f"  cluster:\n    server: https://{clusterId}.k8s.synelia.cloud:6443\n"
        f"contexts:\n- name: {cluster.nom}\n  context:\n    cluster: {cluster.nom}\n    user: admin\n"
        f"current-context: {cluster.nom}\nusers:\n- name: admin\n  user:\n    token: KUBECONFIG-TOKEN\n"
    )
    return m.Kubeconfig(contenu=contenu, expire=None, utilisateur="admin")


@router.post(
    "/{clusterId}/mise-a-jour",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def mettre_a_jour_cluster_k8s(
    clusterId: str,
    corps: m.KubernetesClusterIdMiseAJourPostRequest,
    ctx: Contexte = Depends(exige("vm.create_delete")),
) -> Any:  # noqa: N803
    cluster = await depot_cluster.obtenir(ctx, clusterId)
    avant, apres = _numero(cluster.version), _numero(corps.version)
    if apres <= avant:
        raise erreurs.validation(
            f"Le cluster est déjà en {cluster.version}.",
            {
                "version": "Kubernetes ne revient pas en arrière : choisissez une version plus récente."
            },
        )
    if apres[0] != avant[0] or apres[1] > avant[1] + 1:
        raise erreurs.validation(
            "Une montée de version passe une version mineure à la fois.",
            {"version": f"Passez d'abord en {avant[0]}.{avant[1] + 1}."},
        )
    if corps.fenetre and corps.fenetre > maintenant():
        raise erreurs.validation(
            "La montée de version part tout de suite : elle ne se programme pas.",
            {"fenetre": "Relancez la demande à l'heure voulue."},
        )
    p, _ = await cible_k8s(ctx, cluster)
    proposees = await p.versions()
    if proposees is not None and corps.version.removeprefix("v") not in proposees:
        raise erreurs.validation(
            f"Kubernetes {corps.version} n'est pas proposé par ce socle.",
            {"version": f"Disponibles : {', '.join(proposees) or 'aucune'}."},
        )
    await ouvrir_operation(ctx, clusterId)
    await journaliser(
        ctx,
        action="k8s.mise_a_jour",
        cible_type="k8s_cluster",
        cible_id=clusterId,
        cible=cluster.nom,
        details=corps.model_dump(mode="json"),
    )
    return await demarrer_travail(
        ctx,
        "k8s.upgrade",
        cluster.nom,
        cible_type="k8s_cluster",
        cible_id=clusterId,
        entree={**corps.model_dump(mode="json"), "version": corps.version.removeprefix("v")},
    )


async def _pool(ctx: Contexte, cluster_id: str, pool_nom: str) -> m.PoolWorkers:
    for p in await depot_pool.tous(ctx, parent_id=cluster_id):
        if p.nom == pool_nom:
            return p
    raise erreurs.introuvable("Pool de workers", pool_nom)


@router.put(
    "/{clusterId}/modules",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def modifier_modules_k8s(
    clusterId: str,
    corps: m.KubernetesClusterIdModulesPutRequest,
    ctx: Contexte = Depends(exige("vm.create_delete")),
) -> Any:  # noqa: N803
    cluster = await depot_cluster.obtenir(ctx, clusterId)
    exiger_modules_connus(corps.modules)
    await ouvrir_operation(ctx, clusterId)
    await journaliser(
        ctx,
        action="k8s.modules",
        cible_type="k8s_cluster",
        cible_id=clusterId,
        cible=cluster.nom,
        details=corps.model_dump(mode="json"),
    )
    return await demarrer_travail(
        ctx,
        "k8s.modules",
        cluster.nom,
        cible_type="k8s_cluster",
        cible_id=clusterId,
        etapes=[{"nom": "Installer et retirer les modules", "dureeS": 240}],
        entree=corps.model_dump(mode="json"),
    )


@router.get(
    "/{clusterId}/pools", response_model=list[m.PoolWorkers], response_model_exclude_none=True
)
async def lister_pools_k8s(clusterId: str, ctx: Contexte = Depends(exige(None))) -> Any:  # noqa: N803
    await depot_cluster.obtenir(ctx, clusterId)
    return await depot_pool.tous(ctx, parent_id=clusterId)


@router.post(
    "/{clusterId}/pools",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def ajouter_pool_k8s(
    clusterId: str, corps: m.PoolWorkers, ctx: Contexte = Depends(exige("vm.create_delete"))
) -> Any:  # noqa: N803
    cluster = await depot_cluster.obtenir(ctx, clusterId)
    p, _ = await cible_k8s(ctx, cluster)
    corps = _pool_valide(p, corps)
    existants = await depot_pool.tous(ctx, parent_id=clusterId)
    _exiger_noms_distincts([*(x.nom for x in existants), corps.nom])
    await verifier_quota(ctx, cluster.espaceId, *taille_pools([corps]))
    await ouvrir_operation(ctx, clusterId)
    await journaliser(
        ctx,
        action="k8s.pool.creation",
        cible_type="k8s_pool",
        cible_id=clusterId,
        cible=corps.nom,
        details=corps.model_dump(mode="json"),
    )
    return await demarrer_travail(
        ctx,
        "k8s.pool.create",
        corps.nom,
        cible_type="k8s_cluster",
        cible_id=clusterId,
        etapes=[{"nom": "Ajouter les nœuds au cluster", "dureeS": 300}],
        entree=corps.model_dump(mode="json"),
    )


@router.patch(
    "/{clusterId}/pools/{poolNom}",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def modifier_pool_k8s(
    clusterId: str,
    poolNom: str,
    corps: m.PoolWorkers,
    ctx: Contexte = Depends(exige("vm.create_delete")),
) -> Any:  # noqa: N803, PLE0118
    cluster = await depot_cluster.obtenir(ctx, clusterId)
    p, _ = await cible_k8s(ctx, cluster)
    actuel = await _pool(ctx, clusterId, poolNom)
    corps = _pool_valide(p, corps, minimum=0)
    if corps.nom != poolNom:
        raise erreurs.validation(
            "Un pool ne se renomme pas.", {"nom": "Créez un pool à ce nom, puis retirez celui-ci."}
        )
    if not p.pools_libres and (corps.flavor, corps.diskGo) != (actuel.flavor, actuel.diskGo):
        raise erreurs.non_porte(
            "Sur ce socle, la taille des nœuds d'un pool ne change pas : créez un pool à la "
            "nouvelle taille, puis retirez celui-ci.",
            K8S,
        )
    plus = [
        max(0, apres - avant)
        for apres, avant in zip(taille_pools([corps]), taille_pools([actuel]), strict=True)
    ]
    await verifier_quota(ctx, cluster.espaceId, *plus)
    await ouvrir_operation(ctx, clusterId)
    await journaliser(
        ctx,
        action="k8s.pool.modification",
        cible_type="k8s_pool",
        cible_id=clusterId,
        cible=poolNom,
        details=corps.model_dump(mode="json"),
    )
    return await demarrer_travail(
        ctx,
        "k8s.pool.roll",
        poolNom,
        cible_type="k8s_cluster",
        cible_id=clusterId,
        entree=corps.model_dump(mode="json"),
        contexte={"nom": poolNom},
        etapes=[{"nom": "Ajouter, vider et retirer les nœuds", "dureeS": 480}],
    )


@router.delete(
    "/{clusterId}/pools/{poolNom}",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def supprimer_pool_k8s(
    clusterId: str,
    poolNom: str,
    confirmation: str | None = None,
    ctx: Contexte = Depends(exige("vm.create_delete")),
) -> Any:  # noqa: N803, PLE0118
    await depot_cluster.obtenir(ctx, clusterId)
    await _pool(ctx, clusterId, poolNom)
    exiger_confirmation(poolNom, confirmation)
    await ouvrir_operation(ctx, clusterId)
    await journaliser(
        ctx, action="k8s.pool.suppression", cible_type="k8s_pool", cible_id=clusterId, cible=poolNom
    )
    return await demarrer_travail(
        ctx,
        "k8s.pool.delete",
        poolNom,
        cible_type="k8s_cluster",
        cible_id=clusterId,
        etapes=[{"nom": "Vider et retirer les nœuds", "dureeS": 240}],
        contexte={"nom": poolNom},
    )
