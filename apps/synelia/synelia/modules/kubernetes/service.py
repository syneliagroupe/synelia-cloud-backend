from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db.modeles import Ressource, Travail
from synelia_fournisseurs import PiloteKubernetes, PoolSpec, SpecCluster
from synelia_fournisseurs.kubernetes import CHARTS, K8S, MODULES_INTEGRES
from synelia_kernel import erreurs
from synelia_kernel.ids import nouvel_id
from synelia_openstack import fournisseur
from synelia_openstack.compute import GABARITS, ComputeOpenStack, ComputeSimule
from synelia_openstack.magnum import MagnumOpenStack, MagnumSimule

from synelia.cibles import pilote_espace, sur_son_socle
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.travaux import Executeur, PauseHumaine, executeur

logger = logging.getLogger(__name__)

depot_cluster = Depot("k8s_cluster", m.ClusterK8s)
depot_pool = Depot("k8s_pool", m.PoolWorkers)


def slug_module(module: str) -> str:
    """« cert-manager 1.16.1 » → « cert-manager » : l'interface joint une version au nom."""
    return module.split(maxsplit=1)[0].lower() if module.split() else ""


def exiger_modules_connus(modules: list[str]) -> None:
    connus = {*CHARTS, *MODULES_INTEGRES}
    inconnus = [x for x in modules if slug_module(x) not in connus]
    if inconnus:
        raise erreurs.validation(
            f"Module(s) non installable(s) : {', '.join(inconnus)}.",
            {"modules": f"Disponibles : {', '.join(sorted(connus))}."},
        )


def taille_pool(flavor: str) -> tuple[int, int, int | None] | None:
    """(vCPU, RAM Go, disque Go) d'un gabarit du catalogue, ou lus dans « 8 vCPU · 16 Go »."""
    for g in GABARITS:
        if flavor in (g["id"], g["nom"]):
            return g["vcpu"], g["ramGo"], g["diskGo"]
    if lu := re.search(r"(\d+)\s*vCPU\D+(\d+)\s*Go", flavor, re.IGNORECASE):
        return int(lu[1]), int(lu[2]), None
    return None


def taille_pools(pools: list[m.PoolWorkers]) -> tuple[int, int, int]:
    """(vCPU, RAM Go, disque Go) de tous les nœuds de ces pools."""
    specs = [_pool_spec(p) for p in pools]
    return (
        sum(s.noeuds * s.vcpu for s in specs),
        sum(s.noeuds * s.ram_go for s in specs),
        sum(s.noeuds * s.disque_go for s in specs),
    )


def _pool_spec(pool: m.PoolWorkers) -> PoolSpec:
    vcpu, ram, disque = taille_pool(pool.flavor) or (2, 4, None)
    return PoolSpec(
        nom=pool.nom,
        noeuds=pool.nodes,
        vcpu=vcpu,
        ram_go=ram,
        disque_go=pool.diskGo or disque or 40,
        gabarit_id=pool.flavor,
        etiquettes=tuple(pool.labels or ()),
        marques=tuple(pool.taints or ()),
    )


async def _spec(ctx: Contexte, cluster: m.ClusterK8s, pools: list[m.PoolWorkers]) -> SpecCluster:
    from synelia.modules.espaces.service import depot as depot_espaces
    from synelia.modules.web_hebergement.service import assurer_cle_ssh_zone

    secrets_espace = await depot_espaces.secrets(ctx, cluster.espaceId)
    # Même clé de zone que `vms`/`web_hebergement`/`projets` : sans `keypair` Magnum déploie les
    # nœuds sans aucun accès SSH, ni pour l'utilisateur ni pour nous — un cluster dégradé ne
    # pouvait alors être diagnostiqué que via l'API Kubernetes elle-même, inutilisable si c'est
    # justement elle qui est en cause.
    cle_admin = await assurer_cle_ssh_zone(ctx)
    espace = await depot_espaces.obtenir(ctx, cluster.espaceId)
    return SpecCluster(
        nom=cluster.nom,
        version=cluster.version,
        maitres=cluster.controlPlane.nodes,
        pools=tuple(_pool_spec(x) for x in pools),
        reseau_id=secrets_espace.get("reseau_id"),
        cidr=espace.cidr,
        cle_ssh=cle_admin.get("ssh_cle_nom"),
        cles_ssh_publiques=tuple(c for c in [cle_admin.get("ssh_publique")] if c),
        etiquettes={"org": ctx.org_id_ou_none or "", "espace": cluster.espaceId},
    )


def amont() -> MagnumSimule:
    """Magnum du processus : ne sert plus qu'aux métriques par nœud (diagnostics Nova)."""
    return fournisseur(MagnumSimule, MagnumOpenStack)


async def pilote_k8s(ctx: Contexte, espace_id: str):
    """Magnum ou k3s sur Proxmox, selon le socle de l'Espace du cluster."""
    return await pilote_espace(ctx, espace_id, PiloteKubernetes)


async def cible_k8s(ctx: Contexte, cluster: m.ClusterK8s) -> tuple[Any, str]:
    """Le pilote du cluster et son identifiant amont ; `409` si rien n'existe derrière la fiche."""
    p = await pilote_k8s(ctx, cluster.espaceId)
    mid = (await depot_cluster.secrets(ctx, cluster.id)).get("magnum_cluster_id")
    if p.est_reel and not mid:
        raise erreurs.conflit(
            "Ce cluster n'existe pas sur le socle : sa création n'a pas abouti.",
            code="cluster_absent",
        )
    return p, mid or ""


async def _travail_actif(ctx: Contexte, cluster_id: str) -> Travail | None:
    q = select(Travail).where(
        Travail.cible_id == cluster_id,
        Travail.type.like("k8s.%"),
        Travail.statut.in_(("queued", "running")),
    )
    return (await ctx.session.execute(q)).scalars().first()


async def exiger_libre(ctx: Contexte, cluster_id: str) -> None:
    """Une opération à la fois par cluster : deux en même temps se marcheraient dessus. La ligne
    reste verrouillée jusqu'à l'ouverture du travail."""
    await ctx.session.execute(
        select(Ressource.id).where(Ressource.id == cluster_id).with_for_update()
    )
    if actif := await _travail_actif(ctx, cluster_id):
        raise erreurs.conflit(
            f"Une opération est déjà en cours sur ce cluster : {actif.label}.",
            code="operation_en_cours",
        )


async def ouvrir_operation(ctx: Contexte, cluster_id: str) -> None:
    """Réserve le cluster, existant et sans opération en cours, et l'affiche en modification."""
    await exiger_libre(ctx, cluster_id)
    await cible_k8s(ctx, await depot_cluster.obtenir(ctx, cluster_id))
    await depot_cluster.definir_statut(ctx, cluster_id, "updating")


def _compute_amont() -> ComputeSimule:
    """Même bascule globale que `amont()` (un seul mode `openstack`/simulé pour toute la
    plateforme, cf. `synelia_openstack.fabrique.fournisseur`) : les VM Nova d'un cluster
    Magnum réel sont toujours lues par le même connecteur Compute que le module `vms`."""
    return fournisseur(ComputeSimule, ComputeOpenStack)


# Même écart que `vms.service._DELTA_DIAGNOSTICS_S` : deux relevés `diagnostics` espacés de
# cette durée sont nécessaires pour dériver un %CPU/débit réseau depuis des compteurs cumulés
# (cf. `vms.service._diagnostics_vers_valeurs`, réutilisée ici nœud par nœud).
_DELTA_DIAGNOSTICS_S = 0.6


@sur_son_socle
async def metriques_instantanees(ctx: Contexte, cluster: m.ClusterK8s) -> dict[str, Any] | None:
    """CPU/RAM/réseau instantanés du cluster, agrégés depuis les diagnostics Nova/libvirt réels
    (mêmes deux relevés espacés que `MetriquesOpenStack.releve`) de chacune des VM
    masters/workers réellement derrière ce cluster (`MagnumOpenStack.cluster_nodes`, retrouvées
    par la stack Heat du cluster Magnum — pas des nœuds Kubernetes fabriqués).

    `None` en simulation, si le cluster n'a pas (encore) de `magnum_cluster_id`, ou si Magnum ne
    connaît encore aucune VM pour ce cluster (juste soumis, stack Heat pas encore posée) :
    l'appelant retombe alors sur un état vide plutôt qu'une valeur inventée — même politique que
    `observabilite.mesures`. Un dict avec `noeuds` toujours rempli et `agrege` à
    `None` si aucun nœud n'est `ACTIVE` (cluster provisionné mais éteint, ou en train de
    basculer d'état) : la liste des nœuds reste utile même sans agrégat CPU/RAM."""
    p = await pilote_k8s(ctx, cluster.espaceId)
    secrets = await depot_cluster.secrets(ctx, cluster.id)
    mid = secrets.get("magnum_cluster_id")
    if not mid:
        return None
    mesures = await p.noeuds(mid)
    if mesures is not None:  # le socle mesure lui-même ses nœuds (Proxmox)
        vus = [n for n in mesures if "cpu" in n]
        return {
            "noeuds": mesures,
            "agrege": {
                "cpu": sum(n["cpu"] for n in vus) / len(vus),
                "ram": sum(n["ram"] for n in vus) / len(vus),
                "reseau_entrant": sum(n["reseau"] for n in vus),
            }
            if vus
            else None,
        }
    if not isinstance(amont(), MagnumOpenStack):
        return None
    noeuds = await asyncio.to_thread(amont().cluster_nodes, mid)
    if not noeuds:
        return None

    from synelia.modules.vms.service import _diagnostics_vers_valeurs

    compute = _compute_amont()
    actifs = [n for n in noeuds if n["statut"].upper() == "ACTIVE"]
    avants: dict[str, dict[str, Any] | None] = {}
    for n in actifs:
        avants[n["id"]] = await asyncio.to_thread(compute.diagnostics, n["id"])
    if actifs:
        await asyncio.sleep(_DELTA_DIAGNOSTICS_S)

    resultat_noeuds: list[dict[str, Any]] = []
    cpu_vals: list[float] = []
    ram_vals: list[float] = []
    reseau_total = 0.0
    for n in noeuds:
        avant = avants.get(n["id"])
        if n["statut"].upper() != "ACTIVE" or avant is None:
            resultat_noeuds.append(dict(n))
            continue
        apres = await asyncio.to_thread(compute.diagnostics, n["id"])
        if apres is None:
            resultat_noeuds.append(dict(n))
            continue
        valeurs = _diagnostics_vers_valeurs(avant, apres, _DELTA_DIAGNOSTICS_S, n["vcpu"] or 1)
        resultat_noeuds.append({**n, "cpu": valeurs["cpu"], "ram": valeurs["ram"]})
        cpu_vals.append(valeurs["cpu"])
        ram_vals.append(valeurs["ram"])
        reseau_total += valeurs["reseau_entrant"]

    agrege = (
        {
            "cpu": sum(cpu_vals) / len(cpu_vals),
            "ram": sum(ram_vals) / len(ram_vals),
            "reseau_entrant": reseau_total,
        }
        if cpu_vals
        else None
    )
    return {"agrege": agrege, "noeuds": resultat_noeuds}


# États non terminaux : un cluster dans l'un de ces statuts peut avoir évolué côté Magnum
# depuis le dernier relevé et vaut la peine d'être vérifié en direct (cf. `reconcilier_statut`).
# `degraded` en fait partie : un nœud rallumé remet le cluster d'aplomb.
STATUTS_NON_TERMINAUX = {"provisioning", "updating", "degraded"}


def _mapper_statut_magnum(statut_amont: str) -> str | None:
    """Traduit un statut Magnum réel (`CREATE_COMPLETE`, `CREATE_FAILED`,
    `UPDATE_IN_PROGRESS`…) vers le `statut` applicatif du contrat (`running`/`degraded`/
    `provisioning`/`updating`, cf. `ClusterK8s.statut`) — `None` si le statut amont ne
    correspond à aucun état stable connu, auquel cas on ne touche pas la ressource.

    `DELETE_COMPLETE` (renvoyé par `MagnumOpenStack.cluster_statut()` quand Magnum ne connaît
    plus du tout le cluster — jamais créé pour de vrai, ou supprimé hors bande) vaut `degraded` :
    trouvé en direct sur une ligne `paas-shared-cluster2` restée `provisioning` 3 jours, dont le
    `magnum_cluster_id` en secret ne correspondait à aucun cluster Magnum réel (create jamais
    abouti, avant le fix CAPI du 2026-09-07) — avant ce correctif, `DELETE_COMPLETE` ne
    correspondait à aucune branche ci-dessus et `reconcilier_statut` ne touchait donc jamais la
    ressource : elle restait `provisioning` indéfiniment malgré un appel Magnum réel à chaque
    lecture. `ClusterK8s.statut` n'a pas de valeur `erreur`/`absente` (seulement
    `running|degraded|provisioning|updating`, cf. l'invariant `docs/GUIDE-MODULE.md`) —
    `degraded` est l'état sincère le plus proche, même choix que `ExecuteurK8sCreate.compenser`."""
    s = statut_amont.upper()
    if s.endswith("FAILED"):
        return "degraded"
    if s in ("CREATE_COMPLETE", "UPDATE_COMPLETE", "ROLLBACK_COMPLETE", "RESUME_COMPLETE"):
        return "running"
    if s == "CREATE_IN_PROGRESS":
        return "provisioning"
    if s.endswith("IN_PROGRESS"):
        return "updating"
    if s == "DELETE_COMPLETE":
        return "degraded"
    return None


# Fenêtre de sondage Magnum de `k8s.create` : un échec structurel (403 Keystone, quota) se voit
# en quelques secondes, un provisioning réussi prend ~6 min sur ce lab. Magnum tranche lui-même
# au bout de 60 min (`create_timeout`) : on attend un peu plus que lui.
_DELAI_CREATION_MAX_S = 3900.0
_DELAI_CREATION_SONDE_S = 10.0
_GRACE_INCONNU_S = 60.0


async def _attendre_issue_creation(p: Any, mid: str) -> str:
    """Sonde le statut Magnum du cluster tout juste soumis jusqu'à un statut terminal connu de
    `_mapper_statut_magnum` (`running`/`degraded`) ou expiration du délai borné ci-dessus.
    Renvoie le dernier statut amont vu dans tous les cas (jamais d'exception : un sondage
    illisible n'est qu'une lecture ratée, pas une preuve d'échec) — c'est l'appelant qui décide
    de la suite (succès, échec réel, ou toujours en cours) à partir de la valeur renvoyée."""
    statut = ""
    delai = 0.0
    while delai < _DELAI_CREATION_MAX_S:
        try:
            statut = await p.statut(mid)
        except Exception as exc:  # noqa: BLE001 — lecture best effort, on ressonde
            logger.debug("sondage Magnum %s impossible : %s", mid, exc)
        else:
            # Magnum peut ignorer un cluster à l'instant où on vient de le créer (constaté :
            # `DELETE_COMPLETE` à la milliseconde, cluster bien présent ensuite) : pas terminal
            # pendant la minute de grâce.
            inconnu_trop_tot = statut == "DELETE_COMPLETE" and delai < _GRACE_INCONNU_S
            if not inconnu_trop_tot and _mapper_statut_magnum(statut) in ("running", "degraded"):
                return statut
        await asyncio.sleep(_DELAI_CREATION_SONDE_S)
        delai += _DELAI_CREATION_SONDE_S
    return statut


async def reconcilier_statut(ctx: Contexte, cluster: m.ClusterK8s) -> m.ClusterK8s:
    """Relit le statut réel du cluster côté Magnum et met à jour la ressource si l'amont a
    évolué depuis le dernier relevé, avant de la renvoyer.

    `POST /kubernetes` marque son travail `done` en ~2 s sans attendre Magnum (correct : un
    provisioning réel prend plusieurs minutes, on ne bloque pas le travail dessus, cf.
    `ExecuteurK8sCreate.terminer`) — mais rien ne rafraîchissait plus jamais l'état depuis
    l'amont ensuite : `GET /kubernetes/{id}` restait figé sur `provisioning` indéfiniment
    (constaté en direct — statut resté `provisioning` en base bien après que `openstack coe
    cluster show` rapportait `CREATE_COMPLETE`). Choix « reconcile-on-read » plutôt qu'un
    réconciliateur périodique séparé : aucune tâche planifiée n'existe encore ailleurs dans
    cette application (la métrologie horaire évoquée par `docs/PLAN-DIRECTEUR.md` n'est pas
    câblée), et ce module ne doit pas toucher `app.py`/`travaux/moteur.py` pour en introduire
    une — le motif « l'état réel peut dériver de la base, on le rafraîchit à la demande » est
    déjà celui utilisé ailleurs dans l'app (`statut_serveur` avant un SSH, par ex.)."""
    if cluster.statut not in STATUTS_NON_TERMINAUX:
        return cluster
    secrets = await depot_cluster.secrets(ctx, cluster.id)
    mid = secrets.get("magnum_cluster_id")
    # Pendant une opération, c'est elle qui tient le statut : l'amont peut se dire prêt entre
    # deux étapes.
    if not mid or (cluster.statut == "updating" and await _travail_actif(ctx, cluster.id)):
        return cluster
    try:
        statut_amont = await (await pilote_k8s(ctx, cluster.espaceId)).statut(mid)
    except erreurs.AppError as exc:  # un socle muet ne doit pas vider la liste des clusters
        logger.warning("statut du cluster %s illisible : %s", cluster.id, exc)
        return cluster
    nouveau = _mapper_statut_magnum(statut_amont)
    if nouveau and nouveau != cluster.statut:
        return await depot_cluster.definir_statut(ctx, cluster.id, nouveau)
    return cluster


async def kubeconfig_reel(ctx: Contexte, cluster: m.ClusterK8s) -> str | None:
    """Kubeconfig admin réel (Magnum : CA et certificat client signés ; k3s : celui du
    serveur), ou `None` en simulé — l'appelant retombe alors sur un kubeconfig factice."""
    mid = (await depot_cluster.secrets(ctx, cluster.id)).get("magnum_cluster_id")
    if not mid:
        return None
    return await (await pilote_k8s(ctx, cluster.espaceId)).kubeconfig(mid)


@executeur("k8s.create")
class ExecuteurK8sCreate(Executeur):
    compensable = True
    cree_serveurs = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        cluster = await depot_cluster.obtenir(ctx, travail.cible_id or "")
        pools = list(cluster.pools or [])
        if index == 0:
            await depot_cluster.definir_statut(ctx, cluster.id, "provisioning")
            p = await pilote_k8s(ctx, cluster.espaceId)
            p.exiger(K8S, "Kubernetes")
            cl = await p.creer(await _spec(ctx, cluster, pools[:1]))
            await depot_cluster.definir_secrets(ctx, cluster.id, {"magnum_cluster_id": cl["id"]})
            travail.contexte = {**travail.contexte, "statut_amont": cl["statut"]}
            posee = cl.get("version") or cluster.version
            if posee != cluster.version:
                await depot_cluster.modifier(ctx, cluster.id, {"version": posee})
                return (
                    f"Cluster demandé au socle, en {posee} : {cluster.version} n'y est pas proposé"
                )
            return f"Cluster demandé au socle, en {posee}"
        p, mid = await cible_k8s(ctx, cluster)
        if index == 1:
            # On attend la vraie issue avant de rien poser sur le cluster : `*_FAILED` fait
            # échouer l'étape (`compenser` nettoie l'amont). Toujours en cours à la fin de la
            # fenêtre : ni succès ni échec avéré, donc `PauseHumaine`, et `reconcilier_statut`
            # continue de rafraîchir la fiche.
            statut_amont = await _attendre_issue_creation(p, mid)
            travail.contexte = {**travail.contexte, "statut_amont": statut_amont}
            mappe = _mapper_statut_magnum(statut_amont)
            if mappe == "degraded":
                raise erreurs.amont_indisponible(
                    "kubernetes", f"La création du cluster a échoué (statut `{statut_amont}`)."
                )
            if mappe != "running":
                raise PauseHumaine(
                    f"Cluster toujours `{statut_amont}` après {int(_DELAI_CREATION_MAX_S)} s : "
                    "création probablement en cours, issue pas encore connue."
                )
            return f"Cluster actif (`{statut_amont}`)"
        if index == 2:
            spec = await _spec(ctx, cluster, pools)
            for x in spec.pools[1:]:
                await p.regler_pool(mid, spec, x, ())
            return f"{len(pools)} pool(s) en place"
        if index == 3:
            modules = [slug_module(x) for x in cluster.modules]
            try:
                await p.regler_modules(mid, modules, [])
            except Exception as exc:  # noqa: BLE001 — un chart en échec ne détruit pas le cluster
                logger.warning("modules du cluster %s : %s", cluster.id, exc)
                await depot_cluster.modifier(ctx, cluster.id, {"modules": []})
                return f"Modules non installés, à relancer depuis la fiche du cluster : {exc}"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        # Les pools vivent dans `depot_pool`, créés avec le cluster ou après : une seule source.
        cluster = await depot_cluster.obtenir(ctx, travail.cible_id or "")
        for pool in cluster.pools or []:
            await depot_pool.creer(ctx, pool, parent_id=travail.cible_id, id_=nouvel_id())
        await depot_cluster.remplacer(
            ctx, cluster.id, cluster.model_copy(update={"pools": [], "statut": "running"})
        )

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        cluster = await depot_cluster.obtenir(ctx, travail.cible_id or "")
        # `ClusterK8s.statut` n'a pas de valeur `erreur` dans le contrat : `degraded` est l'état
        # le plus proche d'un cluster dont la création amont a échoué.
        await depot_cluster.definir_statut(ctx, cluster.id, "degraded")
        mid = (await depot_cluster.secrets(ctx, cluster.id)).get("magnum_cluster_id")
        if mid:
            await (await pilote_k8s(ctx, cluster.espaceId)).supprimer(mid)
            await depot_cluster.definir_secrets(ctx, cluster.id, {"magnum_cluster_id": ""})


@executeur("k8s.delete")
class ExecuteurK8sDelete(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        secrets = await depot_cluster.secrets(ctx, travail.cible_id or "")
        mid = secrets.get("magnum_cluster_id")
        if mid:
            cluster = await depot_cluster.obtenir(ctx, travail.cible_id or "")
            await (await pilote_k8s(ctx, cluster.espaceId)).supprimer(mid)
        await depot_pool.supprimer_enfants(ctx, travail.cible_id or "")
        await depot_cluster.supprimer(ctx, travail.cible_id or "", logique=True)


# Les opérations suivantes n'écrivent en base qu'une fois l'amont servi (`terminer`) : un refus
# du socle laisse la fiche telle qu'elle était, et `reconcilier_statut` relit l'état réel.


@executeur("k8s.upgrade")
class ExecuteurK8sUpgrade(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        cluster = await depot_cluster.obtenir(ctx, travail.cible_id or "")
        p, mid = await cible_k8s(ctx, cluster)
        version = travail.entree["version"]
        if index == 0:
            return await p.sauvegarder(mid, version)
        if index == 1:
            return await p.monter_maitres(mid, version)
        if index == 2:
            return await p.monter_noeuds(mid, version)
        statut_amont = await p.statut(mid)
        if _mapper_statut_magnum(statut_amont) != "running":
            raise erreurs.amont_indisponible(
                "kubernetes", f"Cluster en {version}, mais pas d'aplomb (`{statut_amont}`)."
            )
        return "Cluster d'aplomb ; les modules gardent leur version"

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot_cluster.definir_statut(
            ctx, travail.cible_id or "", "running", version=travail.entree["version"]
        )


async def _regler_pool(ctx: Contexte, travail: Travail, pool: m.PoolWorkers) -> str:
    cluster = await depot_cluster.obtenir(ctx, travail.cible_id or "")
    p, mid = await cible_k8s(ctx, cluster)
    connus = [x.nom for x in await depot_pool.tous(ctx, parent_id=cluster.id)]
    spec = await _spec(ctx, cluster, [pool])
    await p.regler_pool(mid, spec, spec.pools[0], connus)
    return f"{pool.nodes} nœud(s) en service"


@executeur("k8s.pool.create")
class ExecuteurK8sPoolCreate(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        return await _regler_pool(ctx, travail, m.PoolWorkers.model_validate(travail.entree))

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        pool = m.PoolWorkers.model_validate(travail.entree)
        await depot_pool.creer(ctx, pool, parent_id=travail.cible_id, id_=nouvel_id())
        await depot_cluster.definir_statut(ctx, travail.cible_id or "", "running")


@executeur("k8s.pool.roll")
class ExecuteurK8sPoolRoll(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        return await _regler_pool(ctx, travail, m.PoolWorkers.model_validate(travail.entree))

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        nom = travail.contexte.get("nom", "")
        nouveau = m.PoolWorkers.model_validate(travail.entree)
        for r in await depot_pool.lignes(ctx, parent_id=travail.cible_id or ""):
            if (r.donnees or {}).get("nom") == nom:
                r.donnees = nouveau.model_dump(mode="json")
                await ctx.session.flush()
                break
        await depot_cluster.definir_statut(ctx, travail.cible_id or "", "running")


@executeur("k8s.pool.delete")
class ExecuteurK8sPoolDelete(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        cluster = await depot_cluster.obtenir(ctx, travail.cible_id or "")
        p, mid = await cible_k8s(ctx, cluster)
        connus = [x.nom for x in await depot_pool.tous(ctx, parent_id=cluster.id)]
        await p.supprimer_pool(mid, travail.contexte["nom"], connus)
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        nom = travail.contexte.get("nom", "")
        for r in await depot_pool.lignes(ctx, parent_id=travail.cible_id or ""):
            if (r.donnees or {}).get("nom") == nom:
                await ctx.session.delete(r)
                await ctx.session.flush()
                break
        await depot_cluster.definir_statut(ctx, travail.cible_id or "", "running")


@executeur("k8s.modules")
class ExecuteurK8sModules(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        cluster = await depot_cluster.obtenir(ctx, travail.cible_id or "")
        p, mid = await cible_k8s(ctx, cluster)
        voulus = [slug_module(x) for x in travail.entree["modules"]]
        retires = [x for x in map(slug_module, cluster.modules) if x not in voulus]
        await p.regler_modules(mid, voulus, retires)
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot_cluster.definir_statut(
            ctx, travail.cible_id or "", "running", modules=travail.entree["modules"]
        )
