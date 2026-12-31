from __future__ import annotations

import ipaddress
import re
from typing import Any

from fastapi import APIRouter, Depends, Header, Response, status
from synelia_contract import modeles as m
from synelia_fournisseurs import traduire
from synelia_fournisseurs.reseau import IP_DEDIEE, LB, LB_ALGO_AVANCE
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id

from synelia.audit import journaliser
from synelia.cibles import exiger_espace, exiger_plage_libre
from synelia.depot import Depot
from synelia.deps import Contexte, CtxMachine, Page, exige, exiger_confirmation
from synelia.modules.espaces.service import depot as depot_espaces
from synelia.modules.espaces.service import exiger_site
from synelia.modules.observabilite.mesures import releve_ressource, series_ressource
from synelia.modules.reseau import service, traefik, tunnels
from synelia.modules.reseau.service import (
    ajouter_regle_amont,
    appliquer_lb,
    associer_ip_amont,
    attacher_groupe_amont,
    composer_pool,
    configuration_traefik,
    creer_groupe_amont,
    creer_reseau_amont,
    depot_groupe,
    depot_ip,
    depot_lb,
    depot_reseau,
    depot_vpn,
    dissocier_ip_amont,
    liberer_ip_amont,
    metriques_vides,
    pilote_lb,
    pilote_reseau,
    reconcilier_groupe,
    reconcilier_ip,
    reconcilier_lb,
    reconcilier_reseau,
    resoudre_cible_attachement_ip,
    spec_traefik,
    supprimer_groupe_amont,
    supprimer_lb_amont,
    supprimer_regle_amont,
    supprimer_reseau_amont,
)
from synelia.travaux import demarrer_travail

router_reseaux = APIRouter(prefix="/reseaux", tags=["Réseau"])
router_ips = APIRouter(prefix="/ips", tags=["Réseau"])
router_groupes = APIRouter(prefix="/groupes-securite", tags=["Réseau"])
router_lb = APIRouter(prefix="/load-balancers", tags=["Réseau"])
router_vpn = APIRouter(prefix="/vpn", tags=["Réseau"])
# Hors contrat : seuls les répartiteurs Traefik l'appellent, avec leur jeton.
router_interne = APIRouter(prefix="/interne", include_in_schema=False)

_rbac_lecture = "org.dashboard.view"
_NOM_PROFIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


async def _reconcilier_liste(
    ctx: Contexte, depot: Depot, items: list[Any], reconcilier: Any
) -> list[Any]:
    """Reconcile-on-read sur une liste, pas seulement un GET détail (même motif que
    `vms.lister_vms` / `reconcilier_statut`). Sans ça, une ressource supprimée hors bande côté
    Neutron/Octavia (nettoyage manuel du lab, échec de compensation) continue d'apparaître dans
    la liste alors que son GET détail renvoie déjà 404 — constaté en direct sur dev01 (une IP
    publique dont la floating IP Neutron avait disparu restait listée « attachée » à une VM bien
    réelle). `reconcilier_*` lève `introuvable` (404) pour un orphelin confirmé : plutôt que de
    laisser cette unique ligne fantôme faire échouer tout l'affichage de la collection, on purge
    la ligne en base et on l'omet du résultat, comme le ferait un GET détail individuel."""
    sortantes = []
    for item in items:
        try:
            sortantes.append(await reconcilier(ctx, item))
        except erreurs.AppError as exc:
            if exc.code != "introuvable":
                raise
            await depot.supprimer(ctx, item.id)
    return sortantes


# ── Réseaux ────────────────────────────────────────────────────────────────
@router_reseaux.get("", response_model=m.ReseauxGetResponse, response_model_exclude_none=True)
async def lister_reseaux(
    page: Page,
    espaceId: str | None = None,
    ctx: Contexte = Depends(exige(_rbac_lecture, lecture=True)),
) -> Any:  # noqa: N803
    resultat = await depot_reseau.lister(
        ctx, page, filtre=lambda r: not espaceId or r.espaceId == espaceId, tri_defaut="nom"
    )
    resultat["donnees"] = await _reconcilier_liste(
        ctx, depot_reseau, resultat["donnees"], reconcilier_reseau
    )
    return resultat


@router_reseaux.post(
    "",
    response_model=m.Reseau,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def creer_reseau(
    corps: m.ReseauCreation, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:
    await depot_reseau.exiger_nom_libre(ctx, corps.nom)
    _valider_cidr(corps.cidr)
    await exiger_espace(ctx, corps.espaceId)
    await exiger_plage_libre(ctx, corps.espaceId, corps.cidr, neuf=False)
    secrets_amont = await creer_reseau_amont(ctx, corps.espaceId, corps.nom, corps.cidr)
    reseau = m.Reseau(
        id=nouvel_id(),
        espaceId=corps.espaceId,
        nom=corps.nom,
        cidr=corps.cidr,
        dnsInterne=corps.dnsInterne or False,
        workloads=0,
        vlan=corps.vlan,
    )
    await depot_reseau.creer(ctx, reseau, secrets=secrets_amont)
    await journaliser(
        ctx, action="reseau.creation", cible_type="reseau", cible_id=reseau.id, cible=reseau.nom
    )
    return reseau


@router_reseaux.get("/{reseauId}", response_model=m.Reseau, response_model_exclude_none=True)
async def obtenir_reseau(
    reseauId: str, ctx: Contexte = Depends(exige(_rbac_lecture, lecture=True))
) -> Any:  # noqa: N803
    return await reconcilier_reseau(ctx, await depot_reseau.obtenir(ctx, reseauId))


@router_reseaux.patch("/{reseauId}", response_model=m.Reseau, response_model_exclude_none=True)
async def modifier_reseau(
    reseauId: str, corps: m.ReseauCreation, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:  # noqa: N803
    r = await depot_reseau.obtenir(ctx, reseauId)
    if corps.nom and corps.nom != r.nom:
        await depot_reseau.exiger_nom_libre(ctx, corps.nom)
    # Ni Neutron ni Proxmox ne déplacent un réseau : la fiche changerait seule.
    for champ, nom in (("cidr", "La plage d'adresses"), ("espaceId", "L'Espace")):
        if getattr(corps, champ) not in (None, getattr(r, champ)):
            raise erreurs.validation(
                f"{nom} d'un réseau ne se change pas : créez un autre réseau.",
                champs={champ: "non modifiable"},
            )
    await depot_reseau.modifier(ctx, reseauId, corps)
    await journaliser(
        ctx,
        action="reseau.modification",
        cible_type="reseau",
        cible_id=reseauId,
        details=corps.model_dump(mode="json", exclude_none=True),
    )
    return await depot_reseau.obtenir(ctx, reseauId)


@router_reseaux.delete("/{reseauId}", status_code=status.HTTP_204_NO_CONTENT)
async def supprimer_reseau(
    reseauId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("network.manage"))
) -> Response:  # noqa: N803
    r = await depot_reseau.obtenir(ctx, reseauId)
    exiger_confirmation(r.nom, confirmation)
    await supprimer_reseau_amont(ctx, reseauId)
    await journaliser(
        ctx, action="reseau.suppression", cible_type="reseau", cible_id=reseauId, cible=r.nom
    )
    await depot_reseau.supprimer(ctx, reseauId)
    return Response(status_code=204)


# ── IP publiques ───────────────────────────────────────────────────────────
@router_ips.get("", response_model=m.IpsGetResponse, response_model_exclude_none=True)
async def lister_ips(
    page: Page,
    espaceId: str | None = None,
    attachee: bool | None = None,
    ctx: Contexte = Depends(exige(_rbac_lecture, lecture=True)),
) -> Any:  # noqa: N803
    resultat = await depot_ip.lister(
        ctx,
        page,
        filtre=lambda ip: (
            (not espaceId or ip.espaceId == espaceId)
            and (attachee is None or bool(ip.attachedTo) == attachee)
        ),
        tri_defaut="adresse",
    )
    resultat["donnees"] = await _reconcilier_liste(
        ctx, depot_ip, resultat["donnees"], reconcilier_ip
    )
    return resultat


@router_ips.post(
    "",
    response_model=m.IpPublique,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def reserver_ip(
    corps: m.IpPubliqueReservation, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:
    service.refuser_options_ip(corps.ptr, corps.antiDdos)
    exiger_site(await depot_espaces.obtenir(ctx, corps.espaceId), corps.site)
    ip, _ = await service.reserver_ip(ctx, corps.espaceId)
    await journaliser(
        ctx, action="ip.reservation", cible_type="ip_publique", cible_id=ip.id, cible=ip.adresse
    )
    return ip


@router_ips.get("/{ipId}", response_model=m.IpPublique, response_model_exclude_none=True)
async def obtenir_ip(ipId: str, ctx: Contexte = Depends(exige(_rbac_lecture, lecture=True))) -> Any:  # noqa: N803
    return await reconcilier_ip(ctx, await depot_ip.obtenir(ctx, ipId))


@router_ips.patch("/{ipId}", response_model=m.IpPublique, response_model_exclude_none=True)
async def modifier_ip(
    ipId: str, corps: m.IpPubliqueReservation, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:  # noqa: N803
    """Rien d'une IP réservée ne se modifie aujourd'hui : tout écart est refusé, pas enregistré."""
    ip = await depot_ip.obtenir(ctx, ipId)
    service.refuser_options_ip(corps.ptr, corps.antiDdos)
    if corps.espaceId != ip.espaceId:
        raise erreurs.non_porte(
            "Une IP publique ne change pas d'Espace : libérez-la, puis réservez-en une autre."
        )
    exiger_site(await depot_espaces.obtenir(ctx, ip.espaceId), corps.site)
    return await reconcilier_ip(ctx, ip)


@router_ips.delete("/{ipId}", status_code=status.HTTP_204_NO_CONTENT)
async def liberer_ip(
    ipId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("network.manage"))
) -> Response:  # noqa: N803
    ip = await depot_ip.obtenir(ctx, ipId)
    exiger_confirmation(ip.adresse, confirmation)
    if await service.ip_de_plateforme(ctx, ip):
        raise erreurs.conflit(
            f"Cette adresse porte « {ip.attachedLabel} » : elle est rendue à sa suppression.",
            code="ip_utilisee",
        )
    if ip.attachedTo:
        # Rendue sans être détachée, l'adresse resterait configurée sur la VM et pourrait être
        # attribuée une seconde fois.
        await detacher_ip(ipId, ctx)
    await liberer_ip_amont(ctx, ipId)
    await journaliser(
        ctx, action="ip.liberation", cible_type="ip_publique", cible_id=ipId, cible=ip.adresse
    )
    await depot_ip.supprimer(ctx, ipId)
    return Response(status_code=204)


@router_ips.put(
    "/{ipId}/attachement", response_model=m.IpPublique, response_model_exclude_none=True
)
async def attacher_ip(
    ipId: str,
    corps: m.IpsIpIdAttachementPutRequest,
    ctx: Contexte = Depends(exige("network.manage")),
) -> Any:  # noqa: N803
    ip = await depot_ip.obtenir(ctx, ipId)
    if ip.attachedTo:
        raise erreurs.conflit(
            "Cette IP est déjà attachée à une ressource.", code="ip_deja_attachee"
        )
    service.refuser_options_ip(corps.ptr)
    cible_type, label = await resoudre_cible_attachement_ip(ctx, corps.cibleId, ip.espaceId)

    try:
        await associer_ip_amont(ctx, ipId, corps.cibleId, cible_type)
    except erreurs.AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise traduire(exc, "IP publique") from None
    await depot_ip.modifier(ctx, ipId, {"attachedTo": corps.cibleId, "attachedLabel": label})
    if cible_type == "vm":
        depot_vm = Depot("vm", m.Vm)
        vm = await depot_vm.obtenir(ctx, corps.cibleId)
        ips_vm = [i for i in vm.ips if not (i.type == "publique" and i.adresse == ip.adresse)]
        ips_vm.append(m.Ip(adresse=ip.adresse, type="publique"))
        await depot_vm.modifier(ctx, vm.id, {"ips": [i.model_dump() for i in ips_vm]})
    await journaliser(
        ctx, action="ip.attachement", cible_type="ip_publique", cible_id=ipId, cible=label
    )
    return await depot_ip.obtenir(ctx, ipId)


@router_ips.delete(
    "/{ipId}/attachement", response_model=m.IpPublique, response_model_exclude_none=True
)
async def detacher_ip(ipId: str, ctx: Contexte = Depends(exige("network.manage"))) -> Any:  # noqa: N803
    ip = await depot_ip.obtenir(ctx, ipId)
    await dissocier_ip_amont(ctx, ipId)
    if ip.attachedTo:
        depot_vm = Depot("vm", m.Vm)
        vm = await depot_vm.trouver(ctx, ip.attachedTo)
        if vm is not None:
            ips_vm = [i for i in vm.ips if not (i.type == "publique" and i.adresse == ip.adresse)]
            await depot_vm.modifier(ctx, vm.id, {"ips": [i.model_dump() for i in ips_vm]})
    await depot_ip.remplacer(
        ctx, ipId, ip.model_copy(update={"attachedTo": None, "attachedLabel": None})
    )
    await journaliser(
        ctx, action="ip.detachement", cible_type="ip_publique", cible_id=ipId, cible=ip.adresse
    )
    return await depot_ip.obtenir(ctx, ipId)


# ── Groupes de sécurité ────────────────────────────────────────────────────
@router_groupes.get(
    "", response_model=m.GroupesSecuriteGetResponse, response_model_exclude_none=True
)
async def lister_groupes_securite(
    page: Page,
    espaceId: str | None = None,
    ctx: Contexte = Depends(exige(_rbac_lecture, lecture=True)),
) -> Any:  # noqa: N803
    resultat = await depot_groupe.lister(
        ctx, page, filtre=lambda g: not espaceId or g.espaceId == espaceId, tri_defaut="nom"
    )
    resultat["donnees"] = await _reconcilier_liste(
        ctx, depot_groupe, resultat["donnees"], reconcilier_groupe
    )
    return resultat


@router_groupes.post(
    "",
    response_model=m.GroupeSecurite,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def creer_groupe_securite(
    corps: m.GroupeSecuriteCreation, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:
    await depot_groupe.exiger_nom_libre(ctx, corps.nom)
    await exiger_espace(ctx, corps.espaceId)
    service.exiger_politique(corps.defaultPolicy)
    groupe = m.GroupeSecurite(
        id=nouvel_id(),
        espaceId=corps.espaceId,
        nom=corps.nom,
        description=corps.description,
        defaultPolicy=service.POLITIQUE,
        rules=list(corps.rules or []),
        attaches=0,
    )

    try:
        gid = await creer_groupe_amont(ctx, corps.espaceId, groupe.nom, groupe.description)
    except erreurs.AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise traduire(exc, "Groupe de sécurité") from None
    await depot_groupe.creer(ctx, groupe, secrets={"groupe_id": gid})
    try:
        for regle in groupe.rules:
            await ajouter_regle_amont(ctx, groupe.id, regle)
    except Exception:  # la fiche est annulée avec la requête : rien ne doit rester sur le socle
        await supprimer_groupe_amont(ctx, groupe.id)
        raise
    await journaliser(
        ctx,
        action="groupe.creation",
        cible_type="groupe_securite",
        cible_id=groupe.id,
        cible=groupe.nom,
    )
    return groupe


@router_groupes.get(
    "/{groupeId}", response_model=m.GroupeSecurite, response_model_exclude_none=True
)
async def obtenir_groupe_securite(
    groupeId: str, ctx: Contexte = Depends(exige(_rbac_lecture, lecture=True))
) -> Any:  # noqa: N803
    return await reconcilier_groupe(ctx, await depot_groupe.obtenir(ctx, groupeId))


@router_groupes.patch(
    "/{groupeId}", response_model=m.GroupeSecurite, response_model_exclude_none=True
)
async def modifier_groupe_securite(
    groupeId: str, corps: m.GroupeSecuriteCreation, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:  # noqa: N803
    g = await depot_groupe.obtenir(ctx, groupeId)
    if corps.nom and corps.nom != g.nom:
        await depot_groupe.exiger_nom_libre(ctx, corps.nom)
    changement: dict[str, Any] = {}
    if corps.nom is not None:
        changement["nom"] = corps.nom
    if corps.description is not None:
        changement["description"] = corps.description
    if corps.defaultPolicy != g.defaultPolicy:  # renvoyer la fiche telle quelle reste permis
        service.exiger_politique(corps.defaultPolicy)
    if corps.rules is not None:
        if len({r.id for r in corps.rules}) < len(corps.rules):
            raise erreurs.validation("Deux règles ont le même identifiant.", {"rules": "doublon"})
        for r in [r for r in g.rules if r not in corps.rules]:
            await supprimer_regle_amont(ctx, groupeId, r.id)
        for r in [r for r in corps.rules if r not in g.rules]:
            await ajouter_regle_amont(ctx, groupeId, r)
        changement["rules"] = [r.model_dump() for r in corps.rules]
    await depot_groupe.modifier(ctx, groupeId, changement)
    await journaliser(
        ctx,
        action="groupe.modification",
        cible_type="groupe_securite",
        cible_id=groupeId,
        details=corps.model_dump(mode="json", exclude_none=True),
    )
    return await depot_groupe.obtenir(ctx, groupeId)


@router_groupes.delete("/{groupeId}", status_code=status.HTTP_204_NO_CONTENT)
async def supprimer_groupe_securite(
    groupeId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("network.manage"))
) -> Response:  # noqa: N803
    g = await depot_groupe.obtenir(ctx, groupeId)
    exiger_confirmation(g.nom, confirmation)
    if g.attaches:
        # Neutron refuse de supprimer un security group encore attaché à un port (constaté en
        # direct : `ConflictException` brute remontée en 500 sans ce garde-fou) — même famille
        # de contrôle que `espace_non_vide`/`volume_attache` ailleurs dans l'API.
        raise erreurs.conflit(
            "Le groupe de sécurité est encore attaché à une ou plusieurs ressources.",
            code="groupe_attache",
        )
    await supprimer_groupe_amont(ctx, groupeId)
    await journaliser(
        ctx,
        action="groupe.suppression",
        cible_type="groupe_securite",
        cible_id=groupeId,
        cible=g.nom,
    )
    await depot_groupe.supprimer(ctx, groupeId)
    return Response(status_code=204)


@router_groupes.put(
    "/{groupeId}/attachements", response_model=m.GroupeSecurite, response_model_exclude_none=True
)
async def attacher_groupe_securite(
    groupeId: str,
    corps: m.GroupesSecuriteGroupeIdAttachementsPutRequest,
    ctx: Contexte = Depends(exige("network.manage")),
) -> Any:  # noqa: N803
    await depot_groupe.obtenir(ctx, groupeId)
    await attacher_groupe_amont(ctx, groupeId, corps.cibles)
    await journaliser(
        ctx, action="groupe.attachement", cible_type="groupe_securite", cible_id=groupeId
    )
    return await depot_groupe.obtenir(ctx, groupeId)


@router_groupes.post(
    "/{groupeId}/regles",
    response_model=m.GroupeSecurite,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def ajouter_regle_securite(
    groupeId: str, corps: m.RegleSecurite, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:  # noqa: N803
    g = await depot_groupe.obtenir(ctx, groupeId)
    if any(r.id == corps.id for r in g.rules):
        # La console numérote ses règles depuis 1 à chaque chargement de page.
        corps = corps.model_copy(update={"id": nouvel_id()})

    try:
        await ajouter_regle_amont(ctx, groupeId, corps)
    except erreurs.AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise traduire(exc, "Groupe de sécurité") from None
    regles = [*list(g.rules), corps]
    await depot_groupe.modifier(ctx, groupeId, {"rules": [r.model_dump() for r in regles]})
    await journaliser(
        ctx,
        action="groupe.regle.ajout",
        cible_type="groupe_securite",
        cible_id=groupeId,
        details={"regleId": corps.id},
    )
    return await depot_groupe.obtenir(ctx, groupeId)


@router_groupes.put(
    "/{groupeId}/regles/{regleId}",
    response_model=m.GroupeSecurite,
    response_model_exclude_none=True,
)
async def modifier_regle_securite(
    groupeId: str,
    regleId: str,
    corps: m.RegleSecurite,
    ctx: Contexte = Depends(exige("network.manage")),
) -> Any:  # noqa: N803
    g = await depot_groupe.obtenir(ctx, groupeId)
    ancienne = next((r for r in g.rules if r.id == regleId), None)
    if ancienne is None:
        raise erreurs.introuvable("Règle de sécurité", regleId)
    corps = corps.model_copy(update={"id": regleId})
    # Une règle Neutron est immuable : « modifier » revient à la remplacer côté amont.
    await supprimer_regle_amont(ctx, groupeId, regleId)
    try:
        await ajouter_regle_amont(ctx, groupeId, corps)
    except Exception:  # la nouvelle est refusée : l'ancienne reste en place
        await ajouter_regle_amont(ctx, groupeId, ancienne)
        raise
    regles = [(corps if r.id == regleId else r) for r in g.rules]
    await depot_groupe.modifier(ctx, groupeId, {"rules": [r.model_dump() for r in regles]})
    await journaliser(
        ctx,
        action="groupe.regle.modification",
        cible_type="groupe_securite",
        cible_id=groupeId,
        details={"regleId": regleId},
    )
    return await depot_groupe.obtenir(ctx, groupeId)


@router_groupes.delete("/{groupeId}/regles/{regleId}", status_code=status.HTTP_204_NO_CONTENT)
async def supprimer_regle_securite(
    groupeId: str, regleId: str, ctx: Contexte = Depends(exige("network.manage"))
) -> Response:  # noqa: N803
    g = await depot_groupe.obtenir(ctx, groupeId)
    reste = [r for r in g.rules if r.id != regleId]
    if len(reste) == len(g.rules):
        raise erreurs.introuvable("Règle de sécurité", regleId)
    await supprimer_regle_amont(ctx, groupeId, regleId)
    await depot_groupe.modifier(ctx, groupeId, {"rules": [r.model_dump() for r in reste]})
    await journaliser(
        ctx,
        action="groupe.regle.suppression",
        cible_type="groupe_securite",
        cible_id=groupeId,
        details={"regleId": regleId},
    )
    return Response(status_code=204)


# ── Load balancers ─────────────────────────────────────────────────────────
@router_lb.get("", response_model=m.LoadBalancersGetResponse, response_model_exclude_none=True)
async def lister_load_balancers(
    page: Page,
    espaceId: str | None = None,
    layer: str | None = None,
    exposure: str | None = None,
    ctx: Contexte = Depends(exige(_rbac_lecture, lecture=True)),
) -> Any:  # noqa: N803
    resultat = await depot_lb.lister(
        ctx,
        page,
        filtre=lambda lb: (
            (not espaceId or lb.espaceId == espaceId)
            and (not layer or lb.layer == layer)
            and (not exposure or lb.exposure == exposure)
        ),
        tri_defaut="nom",
    )
    resultat["donnees"] = await _reconcilier_liste(
        ctx, depot_lb, resultat["donnees"], reconcilier_lb
    )
    return resultat


def _exiger_amont_lb(corps: m.LoadBalancerCreation) -> None:
    if corps.waf is not None or corps.rateLimit is not None:
        raise erreurs.non_porte(
            "Le WAF et le rate limiting ne sont pas portés par cette plateforme."
        )


async def _exiger_socle_lb(ctx: Contexte, corps: m.LoadBalancerCreation, exposure: str | None):
    """Le répartiteur du socle porte-t-il ce qui est demandé ? Renvoie le pilote Traefik
    quand c'en est un (Proxmox), `None` pour Octavia."""
    p = await pilote_lb(ctx, corps.espaceId)
    reseau = await pilote_reseau(ctx, corps.espaceId)
    (p or reseau).exiger(LB, "Load balancer")
    if (corps.algo and corps.algo not in traefik.ALGOS) or corps.sticky == "ip":
        reseau.exiger(LB_ALGO_AVANCE, "Moindres connexions, hachage de source ou affinité par IP")
    if p is not None and exposure == "public":
        reseau.exiger(IP_DEDIEE, "Load balancer public")
    return p


def _ecouteurs(layer: str, demandes: list[m.Listener1] | None) -> list[m.Listener]:
    permis = ("tcp", "udp") if layer == "l4" else ("http", "https")
    ecouteurs = [
        m.Listener(
            protocole=(ln.protocole or permis[0]).lower(),
            port=ln.port or (443 if (ln.protocole or "").lower() == "https" else 80),
            certId=ln.certId,
            tlsMin=ln.tlsMin,
        )
        for ln in demandes or [m.Listener1()]
    ]
    champs: dict[str, str] = {}
    if any(ln.protocole not in permis for ln in ecouteurs):
        champs["listeners"] = f"Couche {layer[1]} : {' ou '.join(permis).upper()}."
    elif any(not 1 <= ln.port <= 65535 for ln in ecouteurs):
        champs["listeners"] = "Port entre 1 et 65535."
    elif len({ln.port for ln in ecouteurs}) < len(ecouteurs):
        champs["listeners"] = "Un port ne sert qu'à un écouteur."
    if champs:
        raise erreurs.validation("Écouteurs invalides.", champs)
    return ecouteurs


@router_lb.post(
    "",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def creer_load_balancer(
    corps: m.LoadBalancerCreation, ctx: Contexte = Depends(exige("lb.create"))
) -> Any:
    await exiger_espace(ctx, corps.espaceId)
    await _exiger_socle_lb(ctx, corps, corps.exposure)
    await depot_lb.exiger_nom_libre(ctx, corps.nom)
    _exiger_amont_lb(corps)
    await composer_pool(
        ctx, corps.espaceId, [m.Cible2(targetId=c.targetId) for c in corps.cibles or []]
    )
    lb = m.LoadBalancer(
        id=nouvel_id(),
        espaceId=corps.espaceId,
        nom=corps.nom,
        layer=corps.layer,
        exposure=corps.exposure,
        vip="",
        algo=corps.algo or "round_robin",
        sticky=corps.sticky,
        listeners=_ecouteurs(corps.layer, corps.listeners),
        pool=[],
        healthCheck=service.sante(corps.healthCheck, corps.layer),
        waf=None,
        rateLimit=None,
        metriques=metriques_vides(),
        reglesL7=None,
    )
    await depot_lb.creer(ctx, lb)
    await journaliser(
        ctx, action="lb.creation", cible_type="load_balancer", cible_id=lb.id, cible=lb.nom
    )
    return await demarrer_travail(
        ctx,
        "lb.create",
        lb.nom,
        cible_type="load_balancer",
        cible_id=lb.id,
        entree=corps.model_dump(mode="json"),
    )


@router_lb.get("/{lbId}", response_model=m.LoadBalancer, response_model_exclude_none=True)
async def obtenir_load_balancer(
    lbId: str, ctx: Contexte = Depends(exige(_rbac_lecture, lecture=True))
) -> Any:  # noqa: N803
    lb = await reconcilier_lb(ctx, await depot_lb.obtenir(ctx, lbId))
    r = await releve_ressource(ctx, lbId)
    lb.metriques = m.Metriques(
        rps=round(r.get("rps", 0), 2),
        p50=round(r.get("latence_p50", 0), 1),
        p95=round(r.get("latence_p95", 0), 1),
        p99=round(r.get("latence_p99", 0), 1),
        taux4xx=round(r.get("taux_4xx", 0), 2),
        taux5xx=round(r.get("taux_5xx", 0), 2),
        connexions=int(r.get("connexions", 0)),
    )
    return lb


@router_lb.patch("/{lbId}", response_model=m.LoadBalancer, response_model_exclude_none=True)
async def modifier_load_balancer(
    lbId: str, corps: m.LoadBalancerCreation, ctx: Contexte = Depends(exige("lb.create"))
) -> Any:  # noqa: N803
    lb = await depot_lb.obtenir(ctx, lbId)
    p_traefik = await _exiger_socle_lb(
        ctx, corps.model_copy(update={"espaceId": lb.espaceId}), None
    )
    if corps.nom != lb.nom:
        await depot_lb.exiger_nom_libre(ctx, corps.nom)
    _exiger_amont_lb(corps)
    if (corps.espaceId, corps.layer, corps.exposure) != (lb.espaceId, lb.layer, lb.exposure):
        raise erreurs.non_porte(
            "Un load balancer ne change ni d'Espace, ni de couche, ni d'exposition : recréez-le."
        )
    maj: dict[str, Any] = {
        "nom": corps.nom,
        "algo": corps.algo or lb.algo,
        # Le corps absent garde la valeur ; envoyé à `null`, il retire l'affinité.
        "sticky": corps.sticky if "sticky" in corps.model_fields_set else lb.sticky,
    }
    if corps.listeners:
        maj["listeners"] = _ecouteurs(lb.layer, corps.listeners)
    if corps.healthCheck:
        ancien = lb.healthCheck.model_dump(exclude_none=True)
        demande = m.HealthCheck1.model_validate(
            {**ancien, **corps.healthCheck.model_dump(exclude_none=True)}
        )
        maj["healthCheck"] = service.sante(demande, lb.layer)
    if corps.cibles is not None:
        maj["pool"] = await composer_pool(
            ctx,
            lb.espaceId,
            [m.Cible2(targetId=c.targetId, poids=c.poids) for c in corps.cibles],
        )
    voulu = lb.model_copy(update=maj)
    await _exiger_regles(ctx, voulu)
    if p_traefik and voulu.listeners != lb.listeners:
        # Les points d'entrée sont statiques chez Traefik : réécrits, puis redémarrage.
        secrets_lb = await depot_lb.secrets(ctx, lbId)
        if secrets_lb.get("lb_vm_id"):
            await p_traefik.ecouteurs(secrets_lb, await spec_traefik(ctx, voulu, secrets_lb))
    await appliquer_lb(ctx, voulu)
    await depot_lb.remplacer(ctx, lbId, voulu)
    await journaliser(
        ctx,
        action="lb.modification",
        cible_type="load_balancer",
        cible_id=lbId,
        details=corps.model_dump(mode="json", exclude_none=True),
    )
    return await depot_lb.obtenir(ctx, lbId)


@router_lb.delete("/{lbId}", status_code=status.HTTP_204_NO_CONTENT)
async def supprimer_load_balancer(
    lbId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("lb.create"))
) -> Response:  # noqa: N803
    lb = await depot_lb.obtenir(ctx, lbId)
    exiger_confirmation(lb.nom, confirmation)
    await supprimer_lb_amont(ctx, lbId)
    await journaliser(
        ctx, action="lb.suppression", cible_type="load_balancer", cible_id=lbId, cible=lb.nom
    )
    await depot_lb.supprimer(ctx, lbId)
    return Response(status_code=204)


@router_lb.get(
    "/{lbId}/metriques",
    response_model=m.LoadBalancersLbIdMetriquesGetResponse,
    response_model_exclude_none=True,
)
async def obtenir_metriques_load_balancer(
    lbId: str, fenetre: str | None = None, ctx: Contexte = Depends(exige(None))
) -> Any:  # noqa: N803
    await depot_lb.obtenir(ctx, lbId)
    return {"series": await series_ressource(ctx, lbId, fenetre, "load_balancer")}


@router_lb.put("/{lbId}/pool", response_model=m.LoadBalancer, response_model_exclude_none=True)
async def modifier_pool_load_balancer(
    lbId: str, corps: m.LoadBalancersLbIdPoolPutRequest, ctx: Contexte = Depends(exige("lb.create"))
) -> Any:  # noqa: N803
    lb = await depot_lb.obtenir(ctx, lbId)
    voulu = lb.model_copy(update={"pool": await composer_pool(ctx, lb.espaceId, corps.cibles)})
    await appliquer_lb(ctx, voulu)
    await depot_lb.remplacer(ctx, lbId, voulu)
    await journaliser(ctx, action="lb.pool", cible_type="load_balancer", cible_id=lbId)
    return await depot_lb.obtenir(ctx, lbId)


async def _exiger_regles(ctx: Contexte, lb: m.LoadBalancer, *, nouvelles: bool = False) -> None:
    """Une règle qui ne pourrait pas s'appliquer est refusée avec sa raison. Une cible sortie du
    pool après coup ne bloque rien : le trafic de sa règle va au pool commun."""
    regles = lb.reglesL7 or []
    if not regles:
        return
    if lb.layer != "l7":
        raise erreurs.non_porte("Les règles de routage demandent un load balancer de couche 7.")
    if await pilote_lb(ctx, lb.espaceId) is None and not any(
        ln.protocole.lower() == "http" for ln in lb.listeners
    ):
        raise erreurs.non_porte(
            "Sur ce socle, le HTTPS est transmis chiffré aux machines : les règles de routage "
            "s'appliquent à un écouteur HTTP, ajoutez-en un."
        )
    if not nouvelles:
        return
    for i, r in enumerate(regles):
        champs: dict[str, str] = {}
        if not (r.hote or r.chemin or r.entete):
            champs[f"regles.{i}"] = "Au moins un hôte, un chemin ou un en-tête."
        if r.hote and not traefik.HOTE.fullmatch(r.hote):
            champs[f"regles.{i}.hote"] = "Un nom d'hôte exact, ex. api.exemple.ci."
        if r.chemin and not traefik.CHEMIN.fullmatch(traefik.prefixe(r.chemin) or ""):
            champs[f"regles.{i}.chemin"] = "Un début de chemin, ex. /v1 ou /v1/*."
        if r.entete and not traefik.entete(r.entete):
            champs[f"regles.{i}.entete"] = "« Nom: valeur », ex. X-Canary: true."
        if traefik.cible_regle(lb, r.cible) is None:
            champs[f"regles.{i}.cible"] = "Une machine du pool (son nom), ou « refus-403 »."
        if champs:
            raise erreurs.validation("Règle de routage invalide.", champs)


@router_lb.put("/{lbId}/regles-l7", response_model=m.LoadBalancer, response_model_exclude_none=True)
async def modifier_regles_l7(
    lbId: str,
    corps: m.LoadBalancersLbIdReglesL7PutRequest,
    ctx: Contexte = Depends(exige("lb.create")),
) -> Any:  # noqa: N803
    lb = await depot_lb.obtenir(ctx, lbId)
    regles = [
        m.ReglesL7Item(hote=r.hote, chemin=r.chemin, entete=r.entete, cible=r.cible)
        for r in corps.regles
    ]
    voulu = lb.model_copy(update={"reglesL7": regles})
    await _exiger_regles(ctx, voulu, nouvelles=True)
    await appliquer_lb(ctx, voulu)
    await depot_lb.remplacer(ctx, lbId, voulu)
    await journaliser(ctx, action="lb.regles_l7", cible_type="load_balancer", cible_id=lbId)
    return await depot_lb.obtenir(ctx, lbId)


@router_interne.get("/lb/{orgId}/{lbId}/traefik")
async def lire_configuration_traefik(
    orgId: str,  # noqa: N803
    lbId: str,  # noqa: N803
    ctx: CtxMachine,
    authorization: str | None = Header(None),
) -> dict[str, Any]:
    return await configuration_traefik(ctx, orgId, lbId, authorization)


# ── VPN ────────────────────────────────────────────────────────────────────
@router_vpn.get("", response_model=m.VpnGetResponse, response_model_exclude_none=True)
async def lister_tunnels(
    page: Page,
    espaceId: str | None = None,
    statut: str | None = None,
    ctx: Contexte = Depends(exige(_rbac_lecture, lecture=True)),
) -> Any:  # noqa: N803
    await tunnels.rafraichir(
        ctx, await depot_vpn.tous(ctx, filtre=lambda t: not espaceId or t.espaceId == espaceId)
    )
    return await depot_vpn.lister(
        ctx,
        page,
        filtre=lambda t: (
            (not espaceId or t.espaceId == espaceId) and (not statut or t.statut == statut)
        ),
        tri_defaut="nom",
    )


@router_vpn.post(
    "",
    response_model=m.TunnelVpn,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def creer_tunnel(
    corps: m.TunnelVpnCreation, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:
    espace = await exiger_espace(ctx, corps.espaceId)
    await depot_vpn.exiger_nom_libre(ctx, corps.nom)
    secrets: dict[str, str] = {}
    if corps.type == "ipsec":
        secrets = await tunnels.valider_ipsec(
            ctx,
            espace,
            corps.passerelleDistante,
            corps.reseauxAnnonces,
            corps.secretPartage,
            corps.propositions,
        )
        await tunnels.exiger_passerelle(ctx, espace.id)
    else:
        await tunnels.exiger_sans_passerelle(ctx, espace.id)
    tunnel = m.TunnelVpn(
        id=nouvel_id(),
        espaceId=corps.espaceId,
        nom=corps.nom,
        type=corps.type,
        passerelleDistante=corps.passerelleDistante if corps.type == "ipsec" else None,
        reseauxAnnonces=corps.reseauxAnnonces if corps.type == "ipsec" else [espace.cidr],
        statut="negociation",
        profils=[],
    )
    await depot_vpn.creer(ctx, tunnel, secrets=secrets)
    await journaliser(
        ctx, action="vpn.creation", cible_type="vpn_tunnel", cible_id=tunnel.id, cible=tunnel.nom
    )
    # Installer la passerelle prend une à plusieurs minutes : suivi dans les tâches, le tunnel
    # reste « en négociation » jusque-là.
    await demarrer_travail(
        ctx,
        "network.vpn.create",
        tunnel.nom,
        cible_type="vpn_tunnel",
        cible_id=tunnel.id,
        etapes=[{"nom": "Configurer la passerelle VPN", "dureeS": 60}],
    )
    return await depot_vpn.obtenir(ctx, tunnel.id)


@router_vpn.get("/{tunnelId}", response_model=m.TunnelVpn, response_model_exclude_none=True)
async def obtenir_tunnel(
    tunnelId: str, ctx: Contexte = Depends(exige(_rbac_lecture, lecture=True))
) -> Any:  # noqa: N803
    t = await depot_vpn.obtenir(ctx, tunnelId)
    return (await tunnels.rafraichir(ctx, [t])).get(tunnelId, t)


@router_vpn.patch("/{tunnelId}", response_model=m.TunnelVpn, response_model_exclude_none=True)
async def modifier_tunnel(
    tunnelId: str, corps: m.TunnelVpnCreation, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:  # noqa: N803
    t = await depot_vpn.obtenir(ctx, tunnelId)
    if corps.nom and corps.nom != t.nom:
        await depot_vpn.exiger_nom_libre(ctx, corps.nom)
    if corps.espaceId != t.espaceId or corps.type != t.type:
        raise erreurs.validation(
            "Un tunnel ne change ni d'Espace ni de type : supprimez-le et recréez-le."
        )
    maj: dict[str, Any] = {"nom": corps.nom}
    if t.type == "ipsec":
        maj |= await tunnels.modifier_ipsec(ctx, t, corps)
    elif corps.reseauxAnnonces and corps.reseauxAnnonces != t.reseauxAnnonces:
        raise erreurs.validation(
            "L'accès nomade annonce le réseau de l'Espace, et lui seul.",
            {"reseauxAnnonces": "Non modifiable."},
        )
    await depot_vpn.modifier(ctx, tunnelId, maj)
    await journaliser(
        ctx,
        action="vpn.modification",
        cible_type="vpn_tunnel",
        cible_id=tunnelId,
        details=corps.model_dump(mode="json", exclude_none=True, exclude={"secretPartage"}),
    )
    return await depot_vpn.obtenir(ctx, tunnelId)


@router_vpn.delete("/{tunnelId}", status_code=status.HTTP_204_NO_CONTENT)
async def supprimer_tunnel(
    tunnelId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("network.manage"))
) -> Response:  # noqa: N803
    t = await depot_vpn.obtenir(ctx, tunnelId)
    exiger_confirmation(t.nom, confirmation)
    # La passerelle d'abord : si elle refuse, le tunnel reste visible et se supprime à nouveau.
    await tunnels.supprimer(ctx, t)
    await journaliser(
        ctx, action="vpn.suppression", cible_type="vpn_tunnel", cible_id=tunnelId, cible=t.nom
    )
    return Response(status_code=204)


@router_vpn.post(
    "/{tunnelId}/profils",
    response_model=m.VpnTunnelIdProfilsPostResponse,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def creer_profil_vpn(
    tunnelId: str,
    corps: m.VpnTunnelIdProfilsPostRequest,
    ctx: Contexte = Depends(exige("network.manage")),
) -> Any:  # noqa: N803
    t = await depot_vpn.obtenir(ctx, tunnelId)
    if t.type != "ssl":
        raise erreurs.validation(
            "Un tunnel site à site n'a pas de profils : ils se créent sur l'accès nomade."
        )
    if not _NOM_PROFIL.fullmatch(corps.nom):
        # Le nom devient celui du certificat et d'un fichier sur la passerelle.
        raise erreurs.validation(
            "Nom de profil invalide.",
            {"nom": "Lettres sans accent, chiffres, point, tiret et souligné, 64 au plus."},
        )
    if any(p.nom == corps.nom for p in (t.profils or [])):
        raise erreurs.conflit("Ce profil existe déjà.", code="profil_existant")
    profil = m.Profil(nom=corps.nom, utilisateur=corps.utilisateur, cree=maintenant(), revoque=None)
    profils = [*list(t.profils or []), profil]
    await depot_vpn.modifier(ctx, tunnelId, {"profils": [p.model_dump() for p in profils]})
    await journaliser(
        ctx,
        action="vpn.profil.creation",
        cible_type="vpn_tunnel",
        cible_id=tunnelId,
        details={"profil": corps.nom},
    )
    from synelia.modules.espaces import openvpn

    configuration = await openvpn.emettre_profil_openvpn(
        ctx, tunnelId, corps.nom, corps.utilisateur
    )
    return m.VpnTunnelIdProfilsPostResponse(nom=corps.nom, configuration=configuration, expire=None)


@router_vpn.get(
    "/{tunnelId}/profils/{profilNom}",
    response_model=m.VpnTunnelIdProfilsPostResponse,
    response_model_exclude_none=True,
)
async def telecharger_profil_vpn(
    tunnelId: str, profilNom: str, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:  # noqa: N803
    t = await depot_vpn.obtenir(ctx, tunnelId)
    profil = next((p for p in (t.profils or []) if p.nom == profilNom), None)
    if profil is None:
        raise erreurs.introuvable("Profil VPN", profilNom)
    if profil.revoque:
        raise erreurs.conflit("Ce profil a été révoqué.", code="profil_revoque")
    from synelia.modules.espaces import openvpn

    configuration = await openvpn.emettre_profil_openvpn(
        ctx, tunnelId, profilNom, profil.utilisateur
    )
    return m.VpnTunnelIdProfilsPostResponse(nom=profilNom, configuration=configuration, expire=None)


@router_vpn.delete("/{tunnelId}/profils/{profilNom}", status_code=status.HTTP_204_NO_CONTENT)
async def revoquer_profil_vpn(
    tunnelId: str, profilNom: str, ctx: Contexte = Depends(exige("network.manage"))
) -> Response:  # noqa: N803
    t = await depot_vpn.obtenir(ctx, tunnelId)
    profils = list(t.profils or [])
    nouveau = [p.model_copy(update={"revoque": True}) if p.nom == profilNom else p for p in profils]
    if not any(p.nom == profilNom for p in profils):
        raise erreurs.introuvable("Profil VPN", profilNom)
    from synelia.modules.espaces import openvpn

    # La passerelle d'abord : si elle ne répond pas, le profil ne s'affiche pas révoqué. Tous
    # les profils révoqués repartent, y compris ceux dont la passerelle n'avait rien su.
    await openvpn.revoquer_profils_openvpn(ctx, tunnelId, [p.nom for p in nouveau if p.revoque])
    await depot_vpn.modifier(ctx, tunnelId, {"profils": [p.model_dump() for p in nouveau]})
    await journaliser(
        ctx,
        action="vpn.profil.revocation",
        cible_type="vpn_tunnel",
        cible_id=tunnelId,
        details={"profil": profilNom},
    )
    return Response(status_code=204)


@router_vpn.post(
    "/{tunnelId}/renegociation", response_model=m.TunnelVpn, response_model_exclude_none=True
)
async def renegocier_tunnel_vpn(
    tunnelId: str, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:  # noqa: N803
    t = await depot_vpn.obtenir(ctx, tunnelId)
    await tunnels.renegocier(ctx, t)
    await journaliser(
        ctx, action="vpn.renegociation", cible_type="vpn_tunnel", cible_id=tunnelId, cible=t.nom
    )
    return await depot_vpn.obtenir(ctx, tunnelId)


def _valider_cidr(cidr: str) -> None:
    try:
        ipaddress.ip_network(cidr, strict=False)
    except ValueError as exc:
        raise erreurs.validation("CIDR invalide.", {"cidr": str(exc)}) from exc
