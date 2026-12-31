from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from synelia_contract import modeles as m
from synelia_db.modeles import Ressource, Travail
from synelia_fournisseurs import PiloteEspace, SpecEspace
from synelia_fournisseurs.espace import VPN
from synelia_kernel import erreurs
from synelia_kernel.config import reglages
from synelia_kernel.ids import nouvel_id
from synelia_kernel.journal import journal
from synelia_openstack import fournisseur
from synelia_openstack.fabrique import connexion, connexion_avec
from synelia_openstack.identite import IdentiteOpenStack, IdentiteSimule

from synelia.cibles import depot_placement, exiger_espace, pilote_espace, sur_son_socle
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.travaux import Executeur, demarrer_travail, executeur

log = journal("espaces")


def _epurer_vm_projet_zone_vps(projet_id: str | None) -> None:
    """Retire les VM `vm-projet-*` laissées par les tests projets/K8s sur le tenant zone VPS.

    Sans ce nettoyage, Nova renvoie souvent `No valid host was found` pour un nouvel
    hébergement alors que le lab a encore de la marge — constaté sur dev01."""
    if not projet_id or reglages().fournisseur != "openstack":
        return
    c = connexion()
    for s in c.compute.servers(all_projects=True, project_id=projet_id):
        if (s.name or "").startswith("vm-projet-"):
            log.info("zone_vps.epure_vm_projet", nom=s.name, serveur_id=s.id)
            c.compute.delete_server(s.id, ignore_missing=True)


depot = Depot(
    "espace",
    m.EspaceCloud,
    libelle="Espace Cloud",
    champ_nom="code",
    champs_recherche=("code", "offreNom", "site"),
)

# Même type/table que `depot` ci-dessus, mais sans filtre d'organisation (`org_id IS NULL`,
# la convention "plateforme", cf. docstring de `Ressource`) : réservé à un accès par id fixe
# connu du serveur — **jamais** un id fourni par un client, ce serait un contournement de
# l'isolation par organisation. N'existe que pour la zone VPS partagée, cf. `semer_zone_vps`
# et `web_hebergement.service.zone_vps_secrets`.
depot_plateforme = Depot(
    "espace",
    m.EspaceCloud,
    plateforme=True,
    libelle="Espace Cloud",
    champ_nom="code",
    champs_recherche=("code", "offreNom", "site"),
)

# Id fixe et stable de l'unique Espace Cloud partagé (réseau privé + load balancer Octavia
# public) que consomment `web_hebergement.zone_vps_secrets()` et les services `projets` en
# cible `vm` — c'est l'id réel déjà provisionné sur le lab (voir `docs/runbooks/lab-openstack.md`
# et la mémoire de session « infra-universe-real-vs-simulated »). Utilisé par `semer_zone_vps`
# en repli quand `SYNELIA_VPS_ZONE_ESPACE_ID` n'est pas positionné, pour retomber
# systématiquement sur le même Espace plutôt que d'en provisionner un second pour de vrai.
ESPACE_ZONE_VPS_ID = "01a072e1-e303-76c2-bb8a-c3142f1e8f01"


def amont() -> IdentiteSimule:
    return fournisseur(IdentiteSimule, IdentiteOpenStack)


def _ac_encore_valide(application_credential_id: str | None, secret: str | None) -> bool:
    if not application_credential_id or not secret:
        return False
    try:
        connexion_avec(application_credential_id, secret).session.get_token()
        return True
    except Exception:
        return False


def _projet_keystone_existe(projet_id: str | None) -> bool:
    if not projet_id:
        return False
    try:
        amont()._conn().identity.get_project(projet_id)
        return True
    except Exception:
        return False


async def _rebrancher_infra_openstack_espace(
    ctx: Contexte,
    depot_espace: Depot[Any],
    espace_id: str,
    espace: m.EspaceCloud,
) -> dict[str, str]:
    """Recrée projet / réseau / AC OpenStack quand le lab a été reconstruit (secrets DB obsolètes)."""
    a = amont()
    if espace.code == "vps-zone":
        domaine_nom = "synelia-vps-zone"
    elif espace_id == ESPACE_DEMO_ABJ_ID:
        domaine_nom = "synelia-demo"
    else:
        domaine_nom = f"org-{espace.orgId}"
    domaine_id = await asyncio.to_thread(a.creer_domaine, domaine_nom)
    projet_id = await asyncio.to_thread(
        a.creer_projet,
        domaine_id,
        f"espace-{espace.code}",
    )
    await asyncio.to_thread(
        a.poser_quotas, projet_id, espace.quota.vcpu, espace.quota.ramGo, espace.quota.stockageTo
    )
    reseau = await asyncio.to_thread(a.creer_reseau, projet_id, f"{espace.code}-net", espace.cidr)
    ac = await asyncio.to_thread(a.creer_application_credential, projet_id, domaine_id)
    clairs = {
        "projet_id": projet_id,
        "domaine_id": domaine_id,
        "reseau_id": reseau["reseau_id"],
        "routeur_id": reseau.get("routeur_id") or "",
        "application_credential_id": ac["id"],
        "application_credential_secret": ac["secret"],
    }
    await depot_espace.definir_secrets(ctx, espace_id, clairs)
    log.info("espace.infra_openstack_rebranchee", espace_id=espace_id, projet_id=projet_id)
    return clairs


async def _rafraichir_application_credential_secrets(
    ctx: Contexte,
    depot_espace: Depot[Any],
    espace_id: str,
    secrets: dict[str, str],
) -> bool:
    """Regénère l'AC Keystone quand le lab a été reconstruit mais la ligne DB est restée."""
    projet_id = secrets.get("projet_id")
    if not projet_id or reglages().fournisseur != "openstack":
        return True
    if _ac_encore_valide(
        secrets.get("application_credential_id"), secrets.get("application_credential_secret")
    ):
        return True
    if not _projet_keystone_existe(projet_id):
        log.warning(
            "espace.ac_refresh_projet_introuvable",
            espace_id=espace_id,
            projet_id=projet_id,
        )
        return False
    a = amont()
    domaine_id = secrets.get("domaine_id")
    if not domaine_id:
        try:
            domaine_id = await asyncio.to_thread(
                lambda: a._conn().identity.get_project(projet_id).domain_id
            )
        except Exception as exc:
            log.warning(
                "espace.ac_refresh_echec",
                espace_id=espace_id,
                projet_id=projet_id,
                erreur=str(exc),
            )
            return False
    try:
        ac = await asyncio.to_thread(a.creer_application_credential, projet_id, domaine_id)
        await depot_espace.definir_secrets(
            ctx,
            espace_id,
            {
                "application_credential_id": ac["id"],
                "application_credential_secret": ac["secret"],
                "domaine_id": domaine_id,
            },
        )
    except Exception as exc:
        log.warning(
            "espace.ac_refresh_echec",
            espace_id=espace_id,
            projet_id=projet_id,
            erreur=str(exc),
        )
        return False
    log.info("espace.application_credential_regenere", espace_id=espace_id, projet_id=projet_id)
    return True


@sur_son_socle
async def poser_quotas(ctx: Contexte, espace_id: str, projet_id: str, q: m.Quota) -> None:
    await asyncio.to_thread(amont().poser_quotas, projet_id, q.vcpu, q.ramGo, q.stockageTo)


async def usage(ctx: Contexte, espace_id: str) -> dict[str, float]:
    vms = await Depot("vm", m.Vm).tous(
        ctx, filtre=lambda v: v.espaceId == espace_id and v.statut != "error"
    )
    volumes = await Depot("volume", m.Volume).tous(
        ctx,
        filtre=lambda v: (
            getattr(v, "espaceId", None) == espace_id
            and getattr(v, "statut", "disponible") != "erreur"
        ),
    )
    machines = [(v.vcpu, v.ramGo, v.diskGo) for v in vms]
    machines += [(0, 0, v.tailleGo) for v in volumes]
    machines += await _machines_managees(ctx, espace_id)
    vcpu, ram, disque = (sum(x) for x in zip(*machines, strict=True)) if machines else (0, 0, 0)
    return {"vcpu": vcpu, "ramGo": ram, "stockageTo": round(disque / 1024, 2)}


async def _machines_managees(ctx: Contexte, espace_id: str) -> list[tuple[int, int, int]]:
    """Bases et nœuds Kubernetes : des machines du même projet, que le socle compte aussi.

    ponytail: les nœuds de contrôle et la passerelle VPN ne sont pas comptés, leur taille n'est
    sur aucune fiche."""
    from synelia.modules.bases.service import PALIERS
    from synelia.modules.bases.service import depot as depot_bases
    from synelia.modules.kubernetes.service import depot_cluster, depot_pool, taille_pools

    res = []
    for b in await depot_bases.tous(ctx, filtre=lambda b: b.espaceId == espace_id):
        vcpu, ram = PALIERS.get(b.palier, (0, 0))
        n = 1 + b.replicas
        res.append((n * vcpu, n * ram, n * b.tailleGo))
    for c in await depot_cluster.tous(ctx, filtre=lambda c: c.espaceId == espace_id):
        # Les pools ne sont inscrits qu'une fois créés ; d'ici là, ceux demandés comptent.
        res.append(taille_pools(await depot_pool.tous(ctx, parent_id=c.id) or c.pools))
    return res


# Ce qui occupe un Espace et doit partir avant lui. Un bucket, un agent ou une clé d'IA n'y sont
# que rattachés : ils vivent ailleurs.
_OCCUPANTS = {
    "vm": "machines",
    "volume": "volumes",
    "load_balancer": "load balancers",
    "k8s_cluster": "clusters Kubernetes",
    "base_managee": "bases managées",
    "projet": "projets applicatifs",
    "ip_publique": "adresses IP publiques",
    "reseau": "réseaux supplémentaires",
    "groupe_securite": "groupes de sécurité",
    "vpn_tunnel": "tunnels VPN",
}


async def occupants(ctx: Contexte, espace_id: str) -> list[str]:
    q = select(Ressource).where(
        Ressource.type.in_(_OCCUPANTS),
        Ressource.supprime_le.is_(None),
        Ressource.org_id == ctx.org_id,
    )
    secrets = await depot.secrets(ctx, espace_id)
    # La passerelle VPN de l'Espace et son adresse partent avec lui.
    propres = {secrets.get("vpn_ip_id"), secrets.get("vpn_tunnel_id")}
    types = {
        r.type
        for r in (await ctx.session.execute(q)).scalars()
        if (r.donnees or {}).get("espaceId") == espace_id and r.id not in propres
    }
    return [libelle for type_, libelle in _OCCUPANTS.items() if type_ in types]


async def verifier_quota(
    ctx: Contexte, espace_id: str, vcpu: int = 0, ram_go: int = 0, disk_go: int = 0
) -> m.EspaceCloud:
    e = await exiger_espace(ctx, espace_id)
    # Tenue jusqu'au commit, qui suit l'inscription de la ressource : deux créations simultanées
    # se comptent l'une après l'autre.
    await depot.ligne(ctx, espace_id, verrou=True)
    u = await usage(ctx, espace_id)
    if (
        u["vcpu"] + vcpu > e.quota.vcpu
        or u["ramGo"] + ram_go > e.quota.ramGo
        or u["stockageTo"] + disk_go / 1024 > e.quota.stockageTo
    ):
        raise erreurs.quota_depasse(
            "Le quota de l'Espace Cloud est atteint.",
            detail=f"usage={u} quota={e.quota.model_dump()}",
        )
    return e


def exiger_site(espace: m.EspaceCloud, site: str | None) -> None:
    """Une ressource vit là où vit son Espace : un autre site est refusé, jamais enregistré."""
    if site and site != espace.site:
        raise erreurs.validation(
            f"Cet Espace est sur le site {espace.site}, pas {site}.",
            champs={"site": f"Attendu : {espace.site}"},
        )


async def exiger_adresse_passerelle(ctx: Contexte, espace_id: str) -> None:
    """Sur un socle à pont public, chaque Espace reçoit une passerelle VPN et son adresse
    publique : sans adresse libre, refuser ici plutôt que créer l'Espace puis tout défaire."""
    from synelia.cibles import adresse_libre
    from synelia.modules.espaces.openvpn import _pilote_vpn

    if VPN not in (await pilote_espace(ctx, espace_id, PiloteEspace)).capacites:
        return
    if await _pilote_vpn(ctx, espace_id) and await adresse_libre(ctx, espace_id) is None:
        raise erreurs.conflit(
            "Ce socle n'a aucune adresse publique libre pour la passerelle VPN de l'Espace. "
            "Un administrateur de la plateforme doit d'abord y déclarer une plage d'IP publiques.",
            "plages_epuisees",
        )


@executeur("espace.create")
class ExecuteurEspaceCreate(Executeur):
    compensable = True
    cree_serveurs = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        e = await depot.obtenir(ctx, travail.cible_id or "")
        c = dict(travail.contexte)
        if index == 0:
            return f"Quota réservé : {e.quota.vcpu} vCPU, {e.quota.ramGo} Go RAM"
        p = await pilote_espace(ctx, e.id, PiloteEspace)
        if index == 1:
            # Toute la frontière de tenance en un appel : projet Keystone + quotas + réseau +
            # application credential sur OpenStack, pool + ACL + VNet sur Proxmox. Le pilote
            # défait lui-même ce qu'il a commencé s'il échoue en route.
            secrets = await p.creer(
                SpecEspace(
                    code=e.code,
                    id=e.id,
                    org_id=e.orgId,
                    site=e.site,
                    cidr=e.cidr,
                    vcpu=e.quota.vcpu,
                    ram_go=e.quota.ramGo,
                    stockage_to=e.quota.stockageTo,
                )
            )
            await depot.definir_secrets(ctx, e.id, secrets)
            c.update(secrets)
            travail.contexte = c
            return f"Tenance posée sur {p.type}"
        if index == 2:
            return f"Réseau {e.cidr} prêt"
        if index == 3:
            return "Identifiants de l'Espace rangés"
        if index == 4:
            if VPN not in p.capacites:
                return "Passerelle VPN non disponible sur ce backend"
            if e.id == (ctx.reglages.vps_zone_espace_id or ESPACE_ZONE_VPS_ID):
                # Aucun client n'entre dans la zone web : pas de VM ni d'adresse publique pour rien.
                return "Zone de la plateforme : pas de passerelle VPN"
            from synelia.modules.espaces import openvpn

            secrets = await depot.secrets(ctx, e.id)
            vpn = await openvpn.provisionner_passerelle_openvpn(ctx, e, secrets)
            c.update(vpn)
            await depot.definir_secrets(
                ctx,
                e.id,
                {k: str(v) for k, v in vpn.items() if k.startswith("vpn_")},
            )
            travail.contexte = c
            if not vpn:
                return "Passerelle VPN éteinte sur cette plateforme"
            return f"Passerelle OpenVPN : {vpn.get('vpn_endpoint', 'simulée')}"
        return None

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        await _defaire_tenance(ctx, travail.cible_id or "", dict(travail.contexte))
        await depot.definir_statut(ctx, travail.cible_id or "", "suspendue")

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot.definir_statut(ctx, travail.cible_id or "", "active")


async def _defaire_tenance(ctx: Contexte, espace_id: str, contexte: dict) -> None:
    from synelia.modules.espaces import openvpn

    secrets = {**contexte, **(await depot.secrets(ctx, espace_id))}
    if secrets.get("vpn_serveur_id") or secrets.get("vpn_tunnel_id"):
        await openvpn.supprimer_passerelle_openvpn(ctx, secrets, espace_id)
    await (await pilote_espace(ctx, espace_id, PiloteEspace)).supprimer(secrets)


@executeur("espace.delete")
class ExecuteurEspaceDelete(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        # Le projet/réseau amont est posé en secrets par ExecuteurEspaceCreate, pas dans
        # `travail.contexte` (qui n'existe que pour ce job-ci, vide pour un `espace.delete`).
        eid = travail.cible_id or ""
        await _defaire_tenance(ctx, eid, {})
        for p in await depot_placement.tous(ctx, filtre=lambda p: p.espaceId == eid):
            await depot_placement.supprimer(ctx, p.id)
        await depot.supprimer(ctx, eid, logique=True)


def _ctx_amorcage_plateforme(session: AsyncSession) -> Contexte:
    from types import SimpleNamespace

    from synelia.deps.contexte import Contexte as _Contexte
    from synelia.deps.contexte import Principal

    r = reglages()
    faux_request: Any = SimpleNamespace(
        headers={}, client=None, state=SimpleNamespace(correlation_id="amorcage-zone-vps")
    )
    return _Contexte(
        request=faux_request,
        session=session,
        reglages=r,
        correlation_id="amorcage-zone-vps",
        principal=Principal(
            utilisateur_id=None,
            email="amorcage@synelia.cloud",
            nom="Amorçage plateforme",
            org_id=None,
            role="platform_operator",
            equipe=True,
            role_equipe="platform_operator",
        ),
    )


async def _zone_sur_proxmox(ctx: Contexte, espace_id: str) -> bool:
    """Zone placée sur Proxmox : ni projet Keystone, ni Octavia, ni clé SSH à entretenir."""
    from synelia.cibles import backend_de_l_espace

    b = await backend_de_l_espace(ctx, espace_id)
    return b is not None and b.type == "proxmox"


async def _assurer_lb_secrets_zone_vps(session: AsyncSession, espace_id: str) -> None:
    """Pose `lb_id` / `lb_listener_id` depuis la config quand le LB Octavia est géré à la main."""
    r = reglages()
    if not r.vps_zone_lb_id:
        return
    ctx = _ctx_amorcage_plateforme(session)
    try:
        actuels = await depot_plateforme.secrets(ctx, espace_id)
    except erreurs.AppError as exc:
        if exc.code != "introuvable":
            raise
        return
    patch: dict[str, str] = {}
    if actuels.get("lb_id") != r.vps_zone_lb_id:
        patch["lb_id"] = r.vps_zone_lb_id
    if r.vps_zone_lb_listener_id and actuels.get("lb_listener_id") != r.vps_zone_lb_listener_id:
        patch["lb_listener_id"] = r.vps_zone_lb_listener_id
    if not patch:
        return
    await depot_plateforme.definir_secrets(ctx, espace_id, patch)
    log.info("zone_vps.lb_secrets_poses", espace_id=espace_id, **patch)


def _lb_octavia_existe(lb_id: str) -> bool:
    if not lb_id:
        return False
    try:
        from synelia_openstack.fabrique import connexion

        connexion().load_balancer.get_load_balancer(lb_id)
        return True
    except Exception:  # noqa: BLE001
        return False


def _sous_reseau_pour_reseau(reseau_id: str) -> str | None:
    from synelia_openstack.fabrique import connexion

    subs = list(connexion().network.subnets(network_id=reseau_id))
    return subs[0].id if subs else None


def _listener_http_80(lb_id: str) -> str | None:
    from synelia_openstack.fabrique import connexion

    for ecouteur in connexion().load_balancer.listeners(loadbalancer_id=lb_id):
        if ecouteur.protocol_port == 80 and (ecouteur.protocol or "").upper() == "HTTP":
            return ecouteur.id
    return None


async def provisionner_lb_zone_vps(session: AsyncSession, espace_id: str) -> dict[str, str] | None:
    """Crée ou rattache le load balancer Octavia public partagé (Web Cloud / zone VPS).

    Idempotent : si `lb_id` en secrets ou `.env` pointe vers un LB existant, ne recrée rien —
    complète seulement `lb_listener_id` / `sous_reseau_id` manquants."""
    r = reglages()
    if r.fournisseur != "openstack":
        return None
    ctx = _ctx_amorcage_plateforme(session)
    try:
        zone = await depot_plateforme.secrets(ctx, espace_id)
    except erreurs.AppError as exc:
        if exc.code == "introuvable":
            log.warning("zone_vps.lb_skip_pas_espace", espace_id=espace_id)
            return None
        raise
    projet_id, reseau_id = zone.get("projet_id"), zone.get("reseau_id")
    if not projet_id or not reseau_id:
        log.warning("zone_vps.lb_skip_pas_reseau", espace_id=espace_id)
        return None

    sous_reseau_id = zone.get("sous_reseau_id") or _sous_reseau_pour_reseau(reseau_id) or ""
    lb_id = zone.get("lb_id") or r.vps_zone_lb_id or ""

    if lb_id and await asyncio.to_thread(_lb_octavia_existe, lb_id):
        listener_id = (
            zone.get("lb_listener_id")
            or r.vps_zone_lb_listener_id
            or _listener_http_80(lb_id)
            or ""
        )
        patch: dict[str, str] = {}
        if zone.get("lb_id") != lb_id:
            patch["lb_id"] = lb_id
        if listener_id and zone.get("lb_listener_id") != listener_id:
            patch["lb_listener_id"] = listener_id
        if sous_reseau_id and zone.get("sous_reseau_id") != sous_reseau_id:
            patch["sous_reseau_id"] = sous_reseau_id
        if patch:
            await depot_plateforme.definir_secrets(ctx, espace_id, patch)
        return {
            "lb_id": lb_id,
            "lb_listener_id": listener_id,
            "sous_reseau_id": sous_reseau_id,
        }

    from synelia_openstack.network import NetworkOpenStack

    n = NetworkOpenStack()
    try:
        result = await asyncio.to_thread(
            n.creer_load_balancer,
            projet_id=projet_id,
            nom="vps-zone-lb",
            reseau_id=reseau_id,
            layer="l7",
            exposure="public",
            listeners=[{"protocole": "http", "port": 80}],
        )
    except Exception as exc:  # noqa: BLE001
        log.error("zone_vps.lb_provision_echoue", espace_id=espace_id, erreur=str(exc))
        return None
    listener_id = result.get("listener_id") or ""
    patch = {
        "lb_id": result["id"],
        "lb_listener_id": listener_id,
        "sous_reseau_id": sous_reseau_id,
    }
    await depot_plateforme.definir_secrets(ctx, espace_id, patch)
    log.info("zone_vps.lb_provisionne", espace_id=espace_id, **patch)
    return patch


async def semer_zone_vps_hebergement(session: AsyncSession) -> dict[str, str]:
    """Seed opérateur : espace plateforme `vps-zone`, projet/réseau OpenStack, LB partagé, clé SSH.

    À lancer après un rebuild lab ou sur un environnement neuf (`synelia seed zone-vps`).
    Nécessite `SYNELIA_VPS_ZONE_ORG_ID` (org porteuse le temps du provisioning) et, en OpenStack,
    des credentials plateforme valides."""
    await semer_zone_vps(session)
    r = reglages()
    espace_id = r.vps_zone_espace_id or ESPACE_ZONE_VPS_ID
    ctx = _ctx_amorcage_plateforme(session)
    if await _zone_sur_proxmox(ctx, espace_id):
        return {"espace_id": espace_id}  # l'entrée Traefik naît avec le premier hébergement
    lb = await provisionner_lb_zone_vps(session, espace_id)
    from synelia.modules.web_hebergement.service import assurer_cle_ssh_zone

    await assurer_cle_ssh_zone(ctx)
    info: dict[str, str] = {"espace_id": espace_id}
    if lb:
        info.update({k: v for k, v in lb.items() if v})
    log.info("zone_vps.seed_termine", **info)
    return info


async def semer_zone_vps(session: AsyncSession) -> None:
    """Garantit l'existence réelle de l'Espace Cloud partagé de la zone VPS (réseau + LB
    Octavia public, cf. `web_hebergement.zone_vps_secrets`), sans dépendre d'un bootstrap
    manuel one-shot. Appelé à chaque démarrage depuis `synelia.amorcage.amorcer()`,
    indépendamment de `SYNELIA_SEED_DEMO` — même précédent que
    `admin_catalogue.semer_catalogue_reel` (« Catalogue plateforme réel »).

    Idempotent :
    - la ligne existe déjà et porte encore un `org_id` (bootstrap manuel historique, ou
      environnement fraîchement migré) → on ne fait que basculer la colonne de portée sur
      `NULL` (convention « plateforme », cf. docstring de `Ressource`) pour qu'elle cesse
      d'apparaître dans les listes/API clientes. On ne touche à rien côté OpenStack : c'est
      la même infra réelle (réseau, LB, projet) qui continue de tourner, seule la portée
      applicative change.
    - la ligne existe déjà et est déjà `org_id NULL` → rien à faire.
    - la ligne est absente (nouvel environnement / reprise après sinistre) → provisionnée
      pour de vrai avec le même exécuteur que la création normale d'un Espace Cloud
      (`ExecuteurEspaceCreate`), jamais un second chemin de provisioning."""
    r = reglages()
    espace_id = r.vps_zone_espace_id or ESPACE_ZONE_VPS_ID
    ligne = await session.get(Ressource, espace_id)
    if ligne is not None and ligne.type == "espace" and ligne.supprime_le is None:
        if ligne.org_id is not None:
            ligne.org_id = None
            await session.flush()
            log.info("zone_vps.bascule_plateforme", espace_id=espace_id)
        ctx = _ctx_amorcage_plateforme(session)
        if await _zone_sur_proxmox(ctx, espace_id):
            return
        try:
            zone = await depot_plateforme.secrets(ctx, espace_id)
        except erreurs.AppError as exc:
            if exc.code != "introuvable":
                raise
            zone = {}
        e = m.EspaceCloud.model_validate(ligne.donnees)
        if r.fournisseur == "openstack" and (
            not zone.get("reseau_id")
            or not zone.get("projet_id")
            or not _projet_keystone_existe(str(zone.get("projet_id") or ""))
        ):
            await _rebrancher_infra_openstack_espace(ctx, depot_plateforme, espace_id, e)
        else:
            ok = await _rafraichir_application_credential_secrets(
                ctx, depot_plateforme, espace_id, zone
            )
            if not ok:
                await _rebrancher_infra_openstack_espace(ctx, depot_plateforme, espace_id, e)
        await _assurer_lb_secrets_zone_vps(session, espace_id)
        if zone.get("projet_id"):
            await asyncio.to_thread(_epurer_vm_projet_zone_vps, str(zone["projet_id"]))
        return
    if not r.vps_zone_org_id:
        # Pas d'organisation admin configurée (tests, environnement sans zone VPS) : rien de
        # sûr à provisionner. `zone_vps_secrets()` continue de se comporter comme avant
        # (retourne `{}`) tant que `SYNELIA_VPS_ZONE_ESPACE_ID` n'est pas non plus positionné.
        return
    await _provisionner_zone_vps(session, espace_id, r.vps_zone_org_id)


async def _provisionner_zone_vps(session: AsyncSession, espace_id: str, org_id: str) -> None:
    """Reprise après sinistre / nouvel environnement seulement sur la base **persistante** du
    lab — la ligne y existe déjà, cette branche ne s'y exécute jamais. Elle s'exécute en
    revanche à *chaque* run pytest qui boote l'application (`synelia_testing.configurer_env`
    donne une base SQLite neuve à chaque fois, donc la ligne y est toujours absente) alors que
    `SYNELIA_VPS_ZONE_ORG_ID`/`SYNELIA_FOURNISSEUR` restent ceux du `.env` réel du lab — sans
    quoi cette fonction ne ferait jamais rien en test. C'est pour ça que `IdentiteOpenStack.
    creer_reseau` (cf. `synelia_openstack.identite`) doit être idempotent par nom : c'est le
    seul garde-fou qui évite de recréer un projet/réseau/routeur réel à chaque exécution de la
    suite (voir mémoire de session « orphan vps-zone-net cleanup »).

    Crée l'Espace normalement, scellé par `org_id` comme n'importe quelle création cliente
    (`espaces.router.creer_espace`), pour que les étapes internes de `ExecuteurEspaceCreate`
    (lues via le dépôt client scellé par organisation) le retrouvent ; exécute le job réel
    `espace.create` **en ligne** — jamais détaché, la bascule vers `org_id NULL` juste après ne
    doit jamais arriver avant que la dernière étape n'ait fini de relire la ligne par
    organisation — puis bascule enfin la ligne sur la convention plateforme, comme
    `semer_zone_vps` le fait pour une ligne préexistante."""
    import os
    from types import SimpleNamespace

    from synelia_kernel.dates import maintenant

    from synelia.deps.contexte import Contexte as _Contexte
    from synelia.deps.contexte import Principal

    r = reglages()
    faux_request: Any = SimpleNamespace(
        headers={}, client=None, state=SimpleNamespace(correlation_id="amorcage-zone-vps")
    )
    ctx = _Contexte(
        request=faux_request,
        session=session,
        reglages=r,
        correlation_id="amorcage-zone-vps",
        principal=Principal(
            utilisateur_id=None,
            email="amorcage@synelia.cloud",
            nom="Amorçage plateforme",
            org_id=org_id,
            role="platform_operator",
            equipe=True,
            role_equipe="platform_operator",
        ),
    )
    from synelia.cibles import depot_backend

    placement = None
    if r.vps_zone_backend_id:
        if await depot_backend.trouver(ctx, r.vps_zone_backend_id) is None:
            # Rien plutôt que sur le mauvais cloud : le backend se déclare depuis /admin, et le
            # prochain démarrage (ou `synelia seed zone-vps`) reprend ici.
            log.warning("zone_vps.backend_inconnu", backend_id=r.vps_zone_backend_id)
            return
        placement = m.Placement(
            id=nouvel_id(), espaceId=espace_id, backendId=r.vps_zone_backend_id, percent=100
        )
        await depot_placement.creer(ctx, placement)
    espace = m.EspaceCloud(
        id=espace_id,
        orgId=org_id,
        code="vps-zone",
        offerId="",
        site="ABJ",
        cidr="10.90.0.0/22",
        quota=m.Quota(vcpu=64, ramGo=128, stockageTo=5.0),
        usage=m.Quota(vcpu=0, ramGo=0, stockageTo=0.0),
        projets=0,
        statut="provisioning",
        createdAt=maintenant(),
        dnsInterne=None,
    )
    await depot.creer(ctx, espace, org_id=org_id, id_=espace_id)
    await session.flush()
    # Force l'exécution en ligne (comme en test/Vercel) le temps de ce seul appel : ce
    # bootstrap doit se terminer avant qu'on bascule la ligne sur `org_id NULL`, pas partir en
    # tâche de fond détachée qui pourrait encore lire la ligne par organisation après coup.
    ancienne = os.environ.get("SYNELIA_TRAVAUX_EN_LIGNE")
    os.environ["SYNELIA_TRAVAUX_EN_LIGNE"] = "1"
    try:
        resultat = await demarrer_travail(
            ctx, "espace.create", espace.code, cible_type="espace", cible_id=espace_id, entree={}
        )
    finally:
        if ancienne is None:
            os.environ.pop("SYNELIA_TRAVAUX_EN_LIGNE", None)
        else:
            os.environ["SYNELIA_TRAVAUX_EN_LIGNE"] = ancienne
    if resultat.get("statut") != "done":
        log.error(
            "zone_vps.provisioning_echoue", espace_id=espace_id, statut=resultat.get("statut")
        )
        if placement is not None:
            # La tenance est déjà défaite : sans ligne, le prochain démarrage réessaie, au lieu
            # de tenir pour prête une zone sans réseau.
            await depot.supprimer(ctx, espace_id)
            await depot_placement.supprimer(ctx, placement.id)
        return
    ligne = await session.get(Ressource, espace_id)
    if ligne is not None:
        ligne.org_id = None
        await session.flush()
    log.info("zone_vps.provisionnee", espace_id=espace_id)
    if await _zone_sur_proxmox(ctx, espace_id):
        return
    await _assurer_lb_secrets_zone_vps(session, espace_id)
    try:
        zone = await depot_plateforme.secrets(_ctx_amorcage_plateforme(session), espace_id)
        await asyncio.to_thread(_epurer_vm_projet_zone_vps, zone.get("projet_id"))
    except Exception as exc:  # noqa: BLE001 — épuration best-effort, pas bloquant pour l'Espace
        log.debug("zone_vps.epuration_vm_projet_echouee", espace_id=espace_id, erreur=str(exc))
    if not reglages().vps_zone_lb_id:
        log.warning("zone_vps.lb_id_non_provisionne", espace_id=espace_id)


ESPACE_DEMO_ABJ_ID = "espace-demo-abj"


async def assurer_secrets_openstack_espace(
    session: AsyncSession,
    espace_id: str = ESPACE_DEMO_ABJ_ID,
) -> dict[str, str] | None:
    """Idempotent : si l'Espace seed `espace-demo-abj` existe sans `projet_id`/`reseau_id`
    et que `SYNELIA_FOURNISSEUR=openstack`, provisionne (ou réutilise) le projet Keystone,
    le réseau Neutron et l'application credential — même contrat que `ExecuteurEspaceCreate`.

    Nécessaire parce que le peupleur démo insère la ligne en base sans passer par
    `espace.create` (maquette UI). Sans ce branchement, `POST /reseaux` / `POST /vms` voient
    `tenant_id=None` / `reseau_id` vide sur le lab réel."""
    from synelia_kernel.chiffrement import chiffrer

    r = reglages()
    if r.fournisseur != "openstack":
        return None
    ligne = await session.get(Ressource, espace_id)
    if ligne is None or ligne.type != "espace" or ligne.supprime_le is not None:
        return None
    secrets_bruts = dict(ligne.secrets or {})
    from synelia_kernel.chiffrement import dechiffrer

    # Déjà branché : rafraîchir l'AC ou rebrancher si le lab OpenStack a été reconstruit.
    if secrets_bruts.get("projet_id") and secrets_bruts.get("reseau_id"):
        clairs = {k: dechiffrer(v) for k, v in secrets_bruts.items()}
        if _ac_encore_valide(
            clairs.get("application_credential_id"), clairs.get("application_credential_secret")
        ):
            return None
        from types import SimpleNamespace

        from synelia.deps.contexte import Contexte as _Contexte
        from synelia.deps.contexte import Principal

        faux_request: Any = SimpleNamespace(
            headers={}, client=None, state=SimpleNamespace(correlation_id="amorcage-demo-espace")
        )
        ctx_demo = _Contexte(
            request=faux_request,
            session=session,
            reglages=r,
            correlation_id="amorcage-demo-espace",
            principal=Principal(
                utilisateur_id=None,
                email="amorcage@synelia.cloud",
                nom="Amorçage démo",
                org_id=ligne.org_id,
                role="platform_operator",
                equipe=True,
                role_equipe="platform_operator",
            ),
        )
        e = m.EspaceCloud.model_validate(ligne.donnees)
        if not _projet_keystone_existe(str(clairs.get("projet_id") or "")):
            return await _rebrancher_infra_openstack_espace(ctx_demo, depot, espace_id, e)
        ok = await _rafraichir_application_credential_secrets(ctx_demo, depot, espace_id, clairs)
        if ok:
            return clairs
        return await _rebrancher_infra_openstack_espace(ctx_demo, depot, espace_id, e)

    e = m.EspaceCloud.model_validate(ligne.donnees)
    a = amont()
    # Domaine stable pour l'Espace seed démo : chaque pytest crée une org ULID neuve ; un
    # domaine `org-{ulid}` par test multipliait les projets Keystone `espace-demo-abj` orphelins.
    domaine_nom = "synelia-demo" if espace_id == ESPACE_DEMO_ABJ_ID else f"org-{e.orgId}"
    domaine_id = await asyncio.to_thread(a.creer_domaine, domaine_nom)
    projet_id = await asyncio.to_thread(
        a.creer_projet,
        domaine_id,
        f"espace-{e.code}",
    )
    await asyncio.to_thread(
        a.poser_quotas, projet_id, e.quota.vcpu, e.quota.ramGo, e.quota.stockageTo
    )

    net_name = f"{e.code}-net"
    c = a._conn()
    existing_net = next(
        (n for n in c.network.networks(project_id=projet_id) if n.name == net_name),
        None,
    )
    if existing_net is not None:
        routers = list(c.network.routers(project_id=projet_id))
        reseau = {
            "reseau_id": existing_net.id,
            "routeur_id": routers[0].id if routers else "",
        }
    else:
        reseau = await asyncio.to_thread(a.creer_reseau, projet_id, net_name, e.cidr)

    # AC : `creer_application_credential` remplace désormais l'AC homonyme (secret one-shot).
    ac = await asyncio.to_thread(a.creer_application_credential, projet_id, domaine_id)

    clairs = {
        "projet_id": projet_id,
        "domaine_id": domaine_id,
        "reseau_id": reseau["reseau_id"],
        "routeur_id": reseau.get("routeur_id") or "",
        "application_credential_id": ac["id"],
        "application_credential_secret": ac["secret"],
    }
    ligne.secrets = {**(ligne.secrets or {}), **{k: chiffrer(v) for k, v in clairs.items()}}
    await session.flush()
    log.info(
        "demo_espace.openstack_branche",
        espace_id=espace_id,
        projet_id=projet_id,
        reseau_id=reseau["reseau_id"],
    )
    return clairs
