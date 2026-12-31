"""Module admin (pilotage plateforme) : dépôts plateforme, agrégations inter-organisations, exécuteurs."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import and_, func, or_, select, update
from synelia_contract import modeles as m
from synelia_db import rls
from synelia_db.modeles import (
    Audit,
    CleApi,
    Membership,
    Organisation,
    Ressource,
    SessionAuth,
    Travail,
    Utilisateur,
)
from synelia_kernel import courriel, erreurs
from synelia_kernel.dates import dans, depuis_iso, maintenant
from synelia_kernel.ids import jeton_opaque
from synelia_kernel.journal import journal

from synelia import cibles, push
from synelia.cibles import depot_backend, depot_placement, socle_repond
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.securite import hacher_jeton
from synelia.travaux import Executeur, executeur

log = journal("admin")

BACKEND_REEL_ID = "backend-abj"  # seul backend réellement adossé au lab OpenStack.
# `backend-gbm` (18 hosts, 768 vCPU, 6 TiB, statut « maintenance ») a été retiré de
# l'amorçage le 2026-09-09 : ce second socle n'a jamais existé dans le lab OpenStack réel et
# les chiffres étaient inventés — un datacenter fantôme avec des nombres précis est plus
# trompeur qu'un site absent. Le site physique GBM (Grand-Bassam) reste un choix valide
# ailleurs dans le produit (sélection d'Espace, DRP) : seul ce backend fictif est retiré.


depot_fenetre = Depot(
    "fenetre_patching",
    m.FenetrePatching,
    plateforme=True,
    libelle="Fenêtre de patching",
    champ_nom="libelle",
)
depot_lead = Depot("lead", m.Lead, plateforme=True, libelle="Lead", champ_nom="nom")
depot_campagne_maj = Depot(
    "campagne_maj",
    m.CampagneMaj,
    plateforme=True,
    libelle="Campagne de mise à jour",
    champ_nom="nom",
)
depot_campagne_migration = Depot(
    "campagne_migration",
    m.CampagneMigration,
    plateforme=True,
    libelle="Campagne de migration",
    champ_nom="nom",
)
depot_incident = Depot(
    "incident", m.Incident, plateforme=True, libelle="Incident", champ_nom="titre"
)
depot_alerte_socle = Depot(
    "alerte_socle",
    m.EvenementSupervision,
    plateforme=True,
    champ_nom="ressource",
    champ_statut="gravite",
)
depot_statut_service = Depot(
    "statut_service", m.StatutService, plateforme=True, libelle="Service", champ_nom="nom"
)


def utc(d: datetime | None) -> datetime | None:
    if d is None:
        return None
    return d.astimezone(UTC) if d.tzinfo else d.replace(tzinfo=UTC)


async def lignes_type(ctx: Contexte, type_: str, org_id: str | None = None) -> list[Ressource]:
    # `Ressource.supprime_le` (soft delete) doit être exclu ici comme il l'est déjà dans
    # `Depot._requete` — sinon un espace ou un ticket supprimé reste compté pour toujours
    # dans les agrégations plateforme (`espacesTotal` gonflé de vieilles suppressions).
    q = select(Ressource).where(Ressource.type == type_, Ressource.supprime_le.is_(None))
    if org_id is not None:
        q = q.where(Ressource.org_id == org_id)
    q = q.order_by(Ressource.cree_le.desc())
    return list((await ctx.session.execute(q)).scalars().all())


async def semer_socle_par_defaut(ctx: Contexte) -> None:
    """Inscrit l'OpenStack du processus sur une base neuve, dès le démarrage : sans cette ligne,
    un Espace créé avant qu'un exploitant ouvre /admin n'aurait ni socle ni fonctions connues.
    En production sans OpenStack il n'y a rien à inscrire : les socles se déclarent."""
    reel = cibles.openstack_vise()
    if (ctx.reglages.env == "production" and not reel) or await depot_backend.tous(ctx):
        return
    # Un vrai OpenStack annonce zéro jusqu'au premier relevé, jamais une capacité inventée.
    hotes, vcpu, ram, stockage = (0, 0, 0, 0) if reel else (24, 1024, 8192, 1024)
    await depot_backend.creer(
        ctx,
        m.Backend(
            id=BACKEND_REEL_ID,
            code="openstack-abj",
            type="openstack",
            site="ABJ",
            hosts=hotes,
            statut="en_ligne",
            usage=m.Usage(vcpuPct=0, ramPct=0, stockagePct=0),
            capacite=m.Quota(vcpu=vcpu, ramGo=ram, stockageTo=stockage),
            souverain=True,
        ),
    )


async def amacer_backends(ctx: Contexte, *, tolerer_panne: bool = False) -> list[m.Backend]:
    """Les socles avec leur occupation mesurée, et leur capacité relevée par Nova (simulé : la
    capacité enregistrée reste). `tolerer_panne` garde la dernière capacité connue quand
    OpenStack ne répond pas, pour les écrans qui doivent justement s'afficher pendant une panne."""
    await semer_socle_par_defaut(ctx)
    existants = await depot_backend.tous(ctx)

    # Nettoyage d'une base déjà amorcée avant le 2026-09-09 : `backend-gbm` a pu y être créé
    # par un amorçage antérieur, avant le retrait ci-dessus — on le supprime pour de bon plutôt
    # que de laisser un fantôme visible tant que la table n'est pas vidée manuellement.
    fantome = next((b for b in existants if b.id == "backend-gbm"), None)
    if fantome is not None:
        await depot_backend.supprimer(ctx, "backend-gbm")
        existants = [b for b in existants if b.id != "backend-gbm"]

    async def relever(b: m.Backend) -> dict[str, object]:
        # Un socle injoignable garde sa dernière capacité connue : l'écran doit s'afficher pour
        # qu'on répare sa connexion.
        try:
            return await asyncio.wait_for(cibles.capacite_openstack(ctx, b), timeout=10)
        except Exception:
            if not tolerer_panne and await cibles.openstack_du_socle(ctx, b) is None:
                raise
            return {}

    for b in [b for b in existants if b.type == "openstack"]:
        releve = await relever(b)
        capacite = b.capacite.model_dump(mode="json")
        if releve and releve != {"hosts": b.hosts, "capacite": capacite}:
            await depot_backend.modifier(ctx, b.id, releve)
            existants = await depot_backend.tous(ctx)
    return await avec_occupation(ctx, existants)


async def sante_integrations(ctx: Contexte) -> list[dict[str, Any]]:
    """Statuts d'intégration réels (au lieu de « ok » figé) : chaque ligne est vérifiée par un
    appel bon marché, ou honnêtement marquée `non_configure` quand aucune intégration réelle
    n'existe côté code (Centreon : aucun client n'a jamais été écrit, `lien_centreon()` renvoie
    toujours `None`)."""
    import os

    import httpx
    from synelia_kernel.config import reglages
    from synelia_openstack.victoria import ENV_GRAFANA_URL, ENV_LOGS_URL

    # Le contrat borne le statut à {"ok", "degrade", "panne"} : une intégration jamais
    # câblée (pas d'URL, pas d'adresse) est « degrade » — non vérifiable, pas forcément en
    # panne — une intégration jointe mais qui répond mal ou pas du tout est « panne ».
    horodatage = maintenant()

    def ligne(nom: str, statut: str) -> dict[str, Any]:
        return {"nom": nom, "statut": statut, "dernierControle": horodatage}

    # Un cloud sans socle réel à joindre (simulé, non déclaré) est « degrade », comme toute
    # intégration non configurée ; « panne » veut dire qu'un socle déclaré ne répond pas.
    sondes = await sonder_socles(ctx)

    def statut_cloud(type_: str) -> str:
        r = [ok for b, ok in sondes if b.type == type_ and ok is not None]
        return "degrade" if not r else "ok" if all(r) else "panne"

    # VictoriaLogs : ping HTTP court si l'URL est configurée, sinon non-vérifiable (pas « ok »).
    url_logs = os.environ.get(ENV_LOGS_URL)
    if not url_logs:
        statut_logs = "degrade"
    else:
        try:
            r = await asyncio.to_thread(httpx.get, f"{url_logs}/health", timeout=3)
            statut_logs = "ok" if r.status_code < 500 else "panne"
        except httpx.HTTPError:
            statut_logs = "panne"

    # Grafana : idem, une simple présence de l'URL ne suffit pas à dire « ok ».
    url_grafana = os.environ.get(ENV_GRAFANA_URL)
    if not url_grafana:
        statut_grafana = "degrade"
    else:
        try:
            r = await asyncio.to_thread(httpx.get, f"{url_grafana}/api/health", timeout=3)
            statut_grafana = "ok" if r.status_code < 500 else "panne"
        except httpx.HTTPError:
            statut_grafana = "panne"

    # Temporal : n'est même utilisé que si `temporal_adresse` est renseigné (sinon l'exécuteur
    # local — `travaux/local.py` — fait le travail réellement, sans Temporal à sonder ici).
    adresse_temporal = reglages().temporal_adresse
    if not adresse_temporal:
        statut_temporal = "degrade"
    else:
        try:
            from temporalio.client import Client

            await asyncio.wait_for(
                Client.connect(adresse_temporal, namespace=reglages().temporal_espace), timeout=3
            )
            statut_temporal = "ok"
        except Exception:  # noqa: BLE001 — n'importe quel échec de connexion = panne
            statut_temporal = "panne"

    return [
        # Centreon : aucun client n'a jamais été écrit (`lien_centreon()` renvoie toujours
        # `None` côté `synelia_openstack.victoria`) — « degrade » assumé, jamais « ok » fabriqué.
        ligne("Centreon", "degrade"),
        ligne("Grafana", statut_grafana),
        ligne("VictoriaLogs", statut_logs),
        ligne("OpenStack", statut_cloud("openstack")),
        *(
            [ligne("Proxmox", statut_cloud("proxmox"))]
            if any(b.type == "proxmox" for b, _ in sondes)
            else []
        ),
        ligne("Temporal", statut_temporal),
    ]


_SERVICES_PLATEFORME = (
    ("Compute (VMs)", "compute"),
    ("Stockage", "storage"),
    ("Réseau", "network"),
    ("Services managés", "manages"),
)


async def sonder_socles(ctx: Contexte) -> list[tuple[m.Backend, bool | None]]:
    """Chaque socle déclaré et s'il répond (`None` : rien à joindre, cf. `socle_repond`)."""
    socles = await depot_backend.tous(ctx)
    return list(
        zip(socles, await asyncio.gather(*(socle_repond(ctx, b) for b in socles)), strict=True)
    )


async def alertes_socles(ctx: Contexte) -> list[m.EvenementSupervision]:
    """Les alertes en cours : `ExecuteurSocles` les ouvre et les ferme."""
    return sorted(await depot_alerte_socle.tous(ctx), key=lambda a: a.ts, reverse=True)


async def relever_incidents(ctx: Contexte, b: m.Backend) -> None:
    """Ouvre et ferme les alertes d'un socle Proxmox, et prévient l'équipe à chaque changement. Un
    socle injoignable garde ses alertes ouvertes : le silence n'est pas un retour à la normale."""
    from synelia_fournisseurs.proxmox import SocleProxmox

    connues = {r.id: r for r in await depot_alerte_socle.lignes(ctx, parent_id=b.id)}

    def ident(sujet: str) -> str:
        return str(uuid5(NAMESPACE_URL, f"synelia:alerte-socle:{b.id}:{sujet}"))

    try:
        socle = SocleProxmox(cibles.config_proxmox(await depot_backend.secrets(ctx, b.id)))
        vus = await asyncio.wait_for(asyncio.to_thread(socle.incidents), timeout=60)
        fermees = list(connues.keys() - {ident(k) for k in vus})
    except Exception as exc:  # noqa: BLE001 — quelle que soit la cause, plus rien n'est surveillé
        log.warning("admin.socle_non_releve", backend=b.id, erreur=str(exc))
        vus = {
            "injoignable": "Le portail ne joint plus ce socle : ses copies ne sont plus suivies."
        }
        fermees = []
    nouvelles = {k: texte for k, texte in vus.items() if ident(k) not in connues}
    for k, texte in nouvelles.items():
        await depot_alerte_socle.creer(
            ctx,
            m.EvenementSupervision(
                id=ident(k),
                ts=maintenant(),
                gravite="critique",
                ressource=b.code,
                message=texte,
                site=b.site,
            ),
            parent_id=b.id,
        )
    finies = [connues[i].donnees["message"] for i in fermees]
    for i in fermees:
        await depot_alerte_socle.supprimer(ctx, i)
    await ctx.session.commit()
    q = select(Utilisateur).where(Utilisateur.equipe.is_not(None), Utilisateur.statut == "actif")
    for sujet, textes in (
        (f"Alerte sur le socle {b.code}", list(nouvelles.values())),
        (f"Retour à la normale sur le socle {b.code}", finies),
    ):
        if textes:
            log.warning("admin.alerte_socle", backend=b.id, sujet=sujet, details=textes)
            equipe = [
                u
                for u in (await ctx.session.execute(q)).scalars()
                if (u.equipe or {}).get("role") in ("super_admin", "platform_operator")
            ]
            await envoyer_courriels(equipe, sujet, textes)
            await push.notifier(
                ctx.session, sujet, textes[0], utilisateur_ids=[u.id for u in equipe]
            )


@executeur("supervision.socles")
class ExecuteurSocles(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        if ctx.reglages.simuler_socles:
            return
        for b in await depot_backend.tous(ctx):
            if b.type == "proxmox" and (await depot_backend.secrets(ctx, b.id)).get("url"):
                await relever_incidents(ctx, b)


async def etat_par_site(ctx: Contexte) -> dict[str, str]:
    """État de chaque site d'après ses socles, quel que soit leur cloud : `panne` quand aucun ne
    sert, `degrade` quand une partie seulement sert. Dès qu'un socle réel existe, les socles sans
    amont (le `backend-abj` amorcé sur une plateforme toute Proxmox) ne comptent pas ; s'il n'y
    en a aucun, la plateforme est simulée et répond toujours."""
    sondes = await sonder_socles(ctx)
    if any(ok is not None for _, ok in sondes):
        sondes = [(b, ok) for b, ok in sondes if ok is not None]
    par_site: dict[str, set[str]] = {}
    for b, ok in sondes:
        etat = {"maintenance": "maintenance", "degrade": "degrade"}.get(b.statut, "operationnel")
        if ok is False and etat != "maintenance":
            etat = "panne"
        par_site.setdefault(b.site, set()).add(etat)
    if not par_site:
        return {"ABJ": "operationnel"}

    def resume(etats: set[str]) -> str:
        if len(etats) == 1:
            return next(iter(etats))
        return "degrade" if etats & {"operationnel", "degrade"} else "panne"

    return {site: resume(e) for site, e in sorted(par_site.items())}


async def statut_services_effectif(ctx: Contexte) -> list[dict[str, Any]]:
    """États publiés : la liste saisie par l'opérateur si elle existe, sinon dérivée du réel —
    socles de chaque site (tous ces services en dépendent) et incidents ouverts/passés sur 90 j.
    Un site sans socle n'a pas de colonne."""
    saisis = await depot_statut_service.tous(ctx)
    if saisis:
        return [s.model_dump(mode="json") for s in saisis]
    sites = await etat_par_site(ctx)
    fin = utc(maintenant())
    debut_fenetre = fin - timedelta(days=90)
    incidents = await depot_incident.tous(ctx)
    services = []
    for nom, categorie in _SERVICES_PLATEFORME:
        etats = dict(sites)
        arret = timedelta()
        for i in incidents:
            if nom not in i.services or i.gravite == "mineur":
                continue
            d = max(utc(i.debut), debut_fenetre)
            f = utc(i.fin) if i.fin else fin
            arret += max(f - d, timedelta())
            if i.statut == "resolu":
                continue
            for site in i.sites:
                if etats.get(site) == "operationnel":
                    etats[site] = "maintenance" if i.gravite == "maintenance" else "panne"
        services.append(
            {
                "nom": nom,
                "categorie": categorie,
                "etats": etats,
                "uptime90j": round(100 * (1 - min(arret / timedelta(days=90), 1)), 2),
            }
        )
    return services


async def acces_refuses_24h(ctx: Contexte) -> int:
    """Actions RBAC refusées sur les dernières 24 h, journalisées par `journaliser()`
    comme n'importe quelle autre entrée d'audit — utilisé par `/admin/sante` et
    `/admin/tableau-de-bord`, qui renvoyaient `0` en dur jusqu'ici."""
    seuil = utc(maintenant()) - timedelta(hours=24)
    q = (
        select(func.count())
        .select_from(Audit)
        .where(Audit.resultat.in_(("refus", "refuse")), Audit.date >= seuil)
    )
    return int((await ctx.session.execute(q)).scalar_one())


async def organisation_synelia(ctx: Contexte) -> str:
    """L'organisation de l'équipe : la plus ancienne dont un membre de l'équipe fait partie.

    L'amorçage crée Synelia avant tout client, avec l'administrateur pour membre ; son nom peut
    changer depuis, l'ordre non."""
    async with rls.sans_org(ctx.session):
        lignes = await ctx.session.execute(
            select(Organisation.id, Utilisateur.equipe)
            .join(Membership, Membership.org_id == Organisation.id)
            .join(Utilisateur, Utilisateur.id == Membership.utilisateur_id)
            .where(Utilisateur.equipe.is_not(None))
            .order_by(Organisation.cree_le)
        )
        trouve = next((org_id for org_id, equipe in lignes if equipe), None)
    if trouve is None:
        raise erreurs.conflit(
            "Aucune organisation Synelia n'existe : choisissez l'organisation du ticket.",
            code="organisation_absente",
        )
    return trouve


def sla_restant_min(donnees: dict[str, Any]) -> int | None:
    """Minutes restantes avant l'engagement en cours d'un ticket, calculées à la lecture.

    La valeur stockée à la création ne bouge jamais : un ticket ouvert depuis trois jours
    afficherait toujours son délai initial et aucun engagement ne passerait jamais « en
    risque ». Avant la première réponse de Synelia l'engagement est la première réponse,
    ensuite c'est la résolution. Horloge suspendue en attente client, absente une fois
    résolu ou fermé (None). Négatif = engagement dépassé.
    """
    if donnees.get("statut") in ("resolu", "ferme", "attente_client"):
        return None
    cible = donnees.get("slaCible") or {}
    repondu = any(msg.get("role") == "synelia" for msg in donnees.get("messages") or [])
    minutes = cible.get("resolutionMin" if repondu else "premiereReponseMin")
    cree = donnees.get("createdAt")
    if minutes is None or not cree:
        return donnees.get("slaRestantMin")
    ecoule = (maintenant() - depuis_iso(str(cree))).total_seconds() // 60
    return int(minutes - ecoule)


async def tickets_sla_risque(ctx: Contexte) -> int:
    """Tickets plateforme dont le SLA restant tombe sous 30 min — même seuil que le
    filtre `slaRisque` de `GET /admin/tickets`."""
    n = 0
    for r in await lignes_type(ctx, "ticket"):
        sla = sla_restant_min(r.donnees or {})
        if sla is not None and sla <= 30:
            n += 1
    return n


async def usage_plateforme(ctx: Contexte) -> dict[str, float]:
    """Consommation agrégée des machines `vm` à travers toutes les organisations."""
    return _consommation(await lignes_type(ctx, "vm"))


def _consommation(vms: list[Ressource]) -> dict[str, float]:
    vcpu = ram_go = disk_go = 0
    for r in vms:
        vcpu += int(r.donnees.get("vcpu") or 0)
        ram_go += int(r.donnees.get("ramGo") or 0)
        disk_go += int(r.donnees.get("diskGo") or 0)
    return {
        "vcpu": vcpu,
        "ramGo": ram_go,
        "stockageTo": round(disk_go / 1024, 2),
    }


PERIODE_CROISSANCE = timedelta(days=30)


async def consommation_par_socle(
    ctx: Contexte,
) -> dict[str, tuple[dict[str, float], dict[str, float]]]:
    """Par socle, la consommation des VM qu'il héberge : aujourd'hui, et il y a 30 jours.

    ponytail: le passé se relit sur les dates de création et de suppression, avec la taille
    actuelle des VM ; un redimensionnement ne compte pas comme croissance. Un relevé quotidien
    par socle le jour où cela fausse une commande de matériel."""
    jadis = utc(maintenant()) - PERIODE_CROISSANCE
    connus = {b.id for b in await depot_backend.tous(ctx)}
    placement: dict[str, m.Placement] = {}
    for p in await depot_placement.tous(ctx):
        # Même choix que `cibles.backend_de_l_espace` : la plus grosse part désigne le socle.
        if p.espaceId not in placement or p.percent > placement[p.espaceId].percent:
            placement[p.espaceId] = p
    vms = (
        await ctx.session.execute(
            select(Ressource).where(
                Ressource.type == "vm",
                or_(Ressource.supprime_le.is_(None), Ressource.supprime_le > jadis),
            )
        )
    ).scalars()
    par_socle: dict[str, tuple[list[Ressource], list[Ressource]]] = {}
    for r in vms:
        p = placement.get(r.parent_id or "")
        socle = p.backendId if p and p.backendId in connus else BACKEND_REEL_ID
        actuelles, passees = par_socle.setdefault(socle, ([], []))
        if r.supprime_le is None:
            actuelles.append(r)
        if utc(r.cree_le) <= jadis:
            passees.append(r)
    return {s: (_consommation(a), _consommation(p)) for s, (a, p) in par_socle.items()}


async def avec_occupation(ctx: Contexte, backends: list[m.Backend]) -> list[m.Backend]:
    """`usage` et `saturation` de chaque socle. La saturation prolonge la croissance des 30
    derniers jours sur la ressource qui se remplit la première ; absente sans capacité connue."""
    conso = await consommation_par_socle(ctx)
    return [_occupation(b, *conso.get(b.id, ({}, {}))) for b in backends]


def _occupation(b: m.Backend, actuel: dict[str, float], passe: dict[str, float]) -> m.Backend:
    def pct(c: dict[str, float], cle: str) -> float:
        total = getattr(b.capacite, cle)
        return 100 * c.get(cle, 0) / total if total else 0.0

    def borne(v: float) -> float:
        return round(min(100.0, max(0.0, v)), 1)

    cles = ("vcpu", "ramGo", "stockageTo")
    v, r, s = (borne(pct(actuel, c)) for c in cles)

    def projete(mois: int) -> float:
        return borne(max(pct(actuel, c) + mois * (pct(actuel, c) - pct(passe, c)) for c in cles))

    connue = any(getattr(b.capacite, c) for c in cles)
    return b.model_copy(
        update={
            "usage": m.Usage(vcpuPct=v, ramPct=r, stockagePct=s),
            "saturation": m.Saturation(j30=projete(1), j60=projete(2), j90=projete(3))
            if connue
            else None,
        }
    )


async def membres_a_prevenir(
    ctx: Contexte, org_id: str, roles: list[str] | None = None
) -> list[Utilisateur]:
    """Membres actifs de l'organisation, une fois chacun, filtrés par rôle si demandé."""
    q = (
        select(Utilisateur)
        .join(Membership, Membership.utilisateur_id == Utilisateur.id)
        .where(
            Membership.org_id == org_id,
            Membership.scope_type == "org",
            Membership.statut == "actif",
        )
    )
    if roles:
        q = q.where(Membership.role.in_(roles))
    return list((await ctx.session.execute(q)).scalars().unique().all())


async def envoyer_courriels(
    destinataires: list[Utilisateur], sujet: str, paragraphes: list[str], **bouton: str
) -> set[str]:
    """Un courriel par destinataire ; rend les identifiants de ceux dont l'envoi a abouti.
    Rien ne part sans compte SMTP configuré, et personne n'est alors compté."""
    if not courriel.configure():
        return set()

    async def un(u: Utilisateur) -> str | None:
        try:
            await courriel.envoyer(u.email, sujet, f"Bonjour {u.nom},", paragraphes, **bouton)
        except Exception as exc:  # noqa: BLE001 — une boîte en panne n'arrête pas les autres
            log.warning("admin.courriel_echoue", utilisateur=u.id, erreur=str(exc))
            return None
        return u.id

    return {i for i in await asyncio.gather(*(un(u) for u in destinataires)) if i}


async def prevenir_admins(ctx: Contexte, org_id: str, sujet: str, paragraphes: list[str]) -> None:
    """Courriel et notification aux administrateurs du client. Au mieux : une messagerie en
    panne n'annule pas l'action, le journal d'audit du client en garde la trace."""
    admins = await membres_a_prevenir(ctx, org_id, ["org_admin"])
    await envoyer_courriels(admins, sujet, paragraphes)
    await push.notifier(ctx.session, sujet, paragraphes[0], utilisateur_ids=[u.id for u in admins])


async def inviter_membre_equipe(ctx: Contexte, u: Utilisateur) -> None:
    """Même jeton que « mot de passe oublié », valable trois jours : le premier mot de passe."""
    brut = jeton_opaque()
    u.reinit_jeton_hash = hacher_jeton(brut)
    u.reinit_expire_le = dans(3 * 86400)
    await envoyer_courriels(
        [u],
        "Votre accès à l'équipe Synelia Cloud",
        ["Un compte vous a été ouvert. Choisissez votre mot de passe : ce lien vaut trois jours."],
        bouton_texte="Choisir mon mot de passe",
        bouton_url=f"{ctx.reglages.url_frontend}/reinitialiser-mot-de-passe?jeton={brut}",
    )


async def exiger_autre_super_admin(ctx: Contexte, u: Utilisateur) -> None:
    """Refuse de retirer ou de rétrograder le dernier super administrateur."""
    if (u.equipe or {}).get("role") != "super_admin":
        return
    if not any(
        x.id != u.id and (x.equipe or {}).get("role") == "super_admin"
        for x in await membres_equipe(ctx)
    ):
        raise erreurs.conflit(
            "Impossible de retirer le dernier super administrateur.", code="dernier_super_admin"
        )


async def couper_acces(ctx: Contexte, u: Utilisateur) -> None:
    """Départ de l'équipe : sessions fermées et jetons plateforme créés par lui révoqués."""
    for table, filtre in (
        (SessionAuth, SessionAuth.utilisateur_id == u.id),
        (CleApi, and_(CleApi.cree_par == u.id, CleApi.org_id.is_(None))),
    ):
        await ctx.session.execute(
            update(table)
            .where(filtre, table.revoquee_le.is_(None))
            .values(revoquee_le=maintenant())
            .execution_options(synchronize_session="fetch")
        )


def _equipe(u: Utilisateur) -> dict[str, Any] | None:
    return u.equipe if isinstance(u.equipe, dict) and u.equipe.get("role") else None


async def membres_equipe(ctx: Contexte) -> list[Utilisateur]:
    tous = list((await ctx.session.execute(select(Utilisateur))).scalars().all())
    return [u for u in tous if _equipe(u)]


async def membre_equipe(ctx: Contexte, membreId: str) -> Utilisateur:  # noqa: N803
    for u in await membres_equipe(ctx):
        if u.id == membreId:
            return u
    raise erreurs.introuvable("Membre de l'équipe", membreId)


def elevation_contrat(e: dict[str, Any], membre: str | None = None) -> dict[str, Any]:
    role = e.get("role")
    expire = e.get("expire")
    accorde = e.get("accordePar")
    actif = bool(e.get("actif", True))
    if expire:
        actif = actif and depuis_iso(expire) > maintenant()
    duree = e.get("duree") or "4 h"
    out = {
        "id": e["id"],
        "qui": e.get("qui", ""),
        "quand": e.get("quand"),
        "duree": duree,
        "motif": e.get("motif", ""),
        "actif": actif,
        "membreId": membre,
        "role": role,
        "ticketId": e.get("ticketId"),
        "expire": expire,
        "accordePar": accorde,
        "actionsJournalisees": e.get("actionsJournalisees"),
    }
    return {k: v for k, v in out.items() if v is not None}


@executeur("admin.suspension")
class ExecuteurSuspension(Executeur):
    """Campagne déjà marquée `suspendue` en DB avant le job ; l'exécuteur confirme l'état
    (évite le faux succès du `Executeur` générique sans `@executeur` enregistré)."""

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        cid = travail.cible_id or ""
        if travail.cible_type == "campagne_maj":
            campagne = await depot_campagne_maj.obtenir(ctx, cid)
            if campagne.statut != "suspendue":
                await depot_campagne_maj.definir_statut(ctx, cid, "suspendue")
        elif travail.cible_type == "campagne_migration":
            campagne = await depot_campagne_migration.obtenir(ctx, cid)
            if campagne.statut != "suspendue":
                await depot_campagne_migration.definir_statut(ctx, cid, "suspendue")


@executeur("admin.migration.rollback")
class ExecuteurMigrationRollback(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        campagne = await depot_campagne_migration.obtenir(ctx, travail.cible_id or "")
        await depot_campagne_migration.modifier(
            ctx, campagne.id, {"statut": "planifiee", "migrees": 0}
        )


@executeur("admin.tests_restauration")
class ExecuteurTestsRestauration(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        from synelia.audit import journaliser

        await journaliser(
            ctx,
            action="admin.conformite.test_restauration",
            cible_type="conformite",
            cible_id=travail.cible_id or "restauration",
            details={"travailId": travail.id, "resultat": "simulation_lab"},
            org_id=None,
        )
