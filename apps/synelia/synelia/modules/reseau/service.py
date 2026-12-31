from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
from secrets import token_urlsafe

from synelia_contract import modeles as m
from synelia_db.modeles import Organisation, Ressource, Travail, Utilisateur
from synelia_fournisseurs import PiloteReseau, RegleFlux
from synelia_fournisseurs.reseau import IP_DEDIEE
from synelia_kernel import erreurs
from synelia_kernel.ids import nouvel_id
from synelia_openstack import fournisseur, octavia
from synelia_openstack.identite import IdentiteOpenStack, IdentiteSimule
from synelia_openstack.network import NetworkOpenStack, NetworkSimule

from synelia.cibles import adresse_libre, pilote_espace, sur_socle, sur_son_socle
from synelia.demo import peupleur
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.reseau import traefik
from synelia.travaux import Executeur, executeur

logger = logging.getLogger(__name__)
depot_reseau = Depot("reseau", m.Reseau, libelle="Réseau")
depot_ip = Depot(
    "ip_publique", m.IpPublique, libelle="IP publique", champs_recherche=("adresse", "ptr")
)
depot_groupe = Depot("groupe_securite", m.GroupeSecurite, libelle="Groupe de sécurité")
depot_lb = Depot("load_balancer", m.LoadBalancer, libelle="Load balancer")
depot_vpn = Depot(
    "vpn_tunnel", m.TunnelVpn, libelle="Tunnel VPN", champs_recherche=("nom", "passerelleDistante")
)


def amont() -> NetworkSimule:
    return fournisseur(NetworkSimule, NetworkOpenStack)


def amont_identite() -> IdentiteSimule:
    """Réseaux secondaires et IP flottantes vivent dans le projet de l'Espace Cloud parent :
    même amont (Keystone/Neutron scopé projet) que `espaces.service.amont()`."""
    return fournisseur(IdentiteSimule, IdentiteOpenStack)


async def prochaine_ip(ctx: Contexte, espace_id: str) -> str:
    ips = await depot_ip.tous(ctx, filtre=lambda ip: ip.espaceId == espace_id)
    n = len(ips)
    octet3 = (n // 250) + 1
    octet4 = (n % 250) + 2
    return f"196.201.{octet3}.{octet4}"


async def _projet_id(ctx: Contexte, espace_id: str) -> str | None:
    from synelia.modules.espaces.service import depot as depot_espaces

    secrets_espace = await depot_espaces.secrets(ctx, espace_id)
    return secrets_espace.get("projet_id")


async def pilote_reseau(ctx: Contexte, espace_id: str | None):
    return await pilote_espace(ctx, espace_id, PiloteReseau)


async def pilote_lb(ctx: Contexte, espace_id: str | None):
    """Le pilote de répartiteur du socle quand il en a un (Proxmox : Traefik), sinon `None` :
    Octavia passe encore par `amont()`, plus bas."""
    from synelia_fournisseurs import PiloteLb, pilote
    from synelia_fournisseurs.registre import PILOTES

    from synelia.cibles import cible_espace

    if not espace_id:
        return None
    cible = await cible_espace(ctx, espace_id)
    return pilote(cible, PiloteLb) if (cible.type, PiloteLb) in PILOTES else None


async def spec_traefik(ctx: Contexte, lb: m.LoadBalancer, secrets_lb: dict[str, str]):
    """Ce que la VM Traefik doit savoir : ses points d'entrée et où relire le reste."""
    from synelia_fournisseurs import SpecLb

    from synelia.modules.espaces.service import depot as depot_espaces

    espace = await depot_espaces.obtenir(ctx, lb.espaceId)
    r = ctx.reglages
    return SpecLb(
        nom=lb.nom,
        ecouteurs=tuple((ln.protocole.lower(), ln.port) for ln in lb.listeners),
        url_config=f"{r.url_publique}{r.prefixe_api}/interne/lb/{ctx.org_id}/{lb.id}/traefik",
        jeton=secrets_lb["traefik_jeton"],
        reseau_id=(await depot_espaces.secrets(ctx, lb.espaceId)).get("reseau_id"),
        cidr=espace.cidr,
        adresse=secrets_lb.get("lb_adresse") or None,
        etiquettes={"org": ctx.org_id, "espace": lb.espaceId},
    )


async def configuration_traefik(
    ctx: Contexte, org_id: str, lb_id: str, autorisation: str | None
) -> dict:
    """Lue par le répartiteur toutes les 5 s : jeton du répartiteur exigé, comparé en temps
    constant. Les cibles sont relues ici, une VM qui change d'adresse suit sans action."""
    lb = await depot_lb.trouver(ctx, lb_id, org_id=org_id)
    jeton = (await depot_lb.secrets(ctx, lb_id, org_id=org_id)).get("traefik_jeton") if lb else None
    recu = (autorisation or "").removeprefix("Bearer ")
    if lb is None or not jeton or not hmac.compare_digest(recu.encode(), jeton.encode()):
        raise erreurs.non_authentifie("Jeton de répartiteur invalide.")
    vms = Depot("vm", m.Vm)
    adresses: dict[str, str] = {}
    for p in lb.pool:
        vm = await vms.trouver(ctx, p.targetId, org_id=org_id)
        if vm and (ip := _ip_privee(vm)):
            adresses[p.targetId] = ip
    return traefik.configuration(lb, adresses)


async def _secrets_espace(ctx: Contexte, espace_id: str) -> dict[str, str]:
    from synelia.modules.espaces.service import depot as depot_espaces

    return await depot_espaces.secrets(ctx, espace_id)


async def exiger_reseau(ctx: Contexte, espace_id: str, reseau_id: str) -> m.Reseau:
    """Le réseau où brancher une machine : l'un de ceux de son Espace, jamais un nom amont."""
    r = await depot_reseau.trouver(ctx, reseau_id)
    if r is None or r.espaceId != espace_id:
        raise erreurs.validation(
            "Ce réseau n'appartient pas à l'Espace Cloud choisi.", {"reseauId": "inconnu"}
        )
    return r


async def reseau_amont(ctx: Contexte, espace_id: str, reseau_id: str | None) -> str | None:
    """L'identifiant du réseau chez le socle ; celui de l'Espace quand aucun n'est choisi."""
    if reseau_id:
        await exiger_reseau(ctx, espace_id, reseau_id)
        if rid := (await depot_reseau.secrets(ctx, reseau_id)).get("reseau_id"):
            return rid
    return (await _secrets_espace(ctx, espace_id)).get("reseau_id")


async def creer_reseau_amont(ctx: Contexte, espace_id: str, nom: str, cidr: str) -> dict[str, str]:
    """Crée le réseau amont (un réseau interne de plus dans la tenance de l'Espace) et renvoie
    les identifiants à poser en secrets sur la ressource."""
    p = await pilote_reseau(ctx, espace_id)
    return await p.creer_reseau(await _secrets_espace(ctx, espace_id), nom, cidr)


async def supprimer_reseau_amont(ctx: Contexte, reseau_id_local: str) -> None:
    secrets = await depot_reseau.secrets(ctx, reseau_id_local)
    rid = secrets.get("reseau_id")
    if rid:
        r = await depot_reseau.obtenir(ctx, reseau_id_local)
        await (await pilote_reseau(ctx, r.espaceId)).supprimer_reseau(rid)


async def reserver_ip_amont(ctx: Contexte, espace_id: str) -> dict[str, str]:
    """Alloue une IP flottante amont ; le simulé ne renvoie pas d'adresse plausible-mais-stable
    (pas d'accès à la base), on retombe alors sur l'allocation séquentielle locale."""
    p = await pilote_reseau(ctx, espace_id)
    p.exiger(IP_DEDIEE, "IP publique dédiée")
    tiree = await adresse_libre(ctx, espace_id) if p.ip_depuis_plages else None
    ip = await p.reserver_ip(await _secrets_espace(ctx, espace_id), tiree)
    return {"id": ip["id"], "adresse": ip.get("adresse") or await prochaine_ip(ctx, espace_id)}


async def reserver_ip(ctx: Contexte, espace_id: str, **champs) -> tuple[m.IpPublique, str]:
    """Réserve une IP publique **et l'inscrit**, puis valide : `(ligne, id amont)`. Dès le
    retour, aucune autre réservation ne peut tirer cette adresse, même si la suite dure des
    minutes. `champs` : le reste de `IpPublique` (`ptr`, `attachedTo`, `attachedLabel`…). Un
    appelant qui échoue ensuite la rend par `rendre_ip`."""
    amont_ip = await reserver_ip_amont(ctx, espace_id)
    ip = m.IpPublique(id=nouvel_id(), espaceId=espace_id, adresse=amont_ip["adresse"], **champs)
    await depot_ip.creer(ctx, ip, secrets={"ip_flottante_id": amont_ip["id"]})
    await ctx.session.commit()
    return ip, amont_ip["id"]


def refuser_options_ip(ptr: str | None = None, anti_ddos: bool | None = None) -> None:
    """Aucun socle ne pose de DNS inverse ni de protection anti-DDoS : ces options étaient
    inscrites sur la fiche sans rien changer sur le réseau."""
    if ptr:
        raise erreurs.non_porte("Le DNS inverse (PTR) d'une IP publique n'est pas disponible.")
    if anti_ddos:
        raise erreurs.non_porte("La protection anti-DDoS n'est pas disponible.")


async def ip_de_plateforme(ctx: Contexte, ip: m.IpPublique) -> bool:
    """L'adresse a été réservée par le portail pour une passerelle VPN ou un répartiteur."""
    if not ip.attachedTo:
        return False
    if await depot_vpn.trouver(ctx, ip.attachedTo) is not None:
        return True
    if await depot_lb.trouver(ctx, ip.attachedTo) is None:
        return False
    return (await depot_lb.secrets(ctx, ip.attachedTo)).get("lb_ip_id") == ip.id


async def rendre_ip(ctx: Contexte, ip_id: str) -> None:
    """Libère l'IP amont et retire sa ligne ; sans effet si elle n'existe plus."""
    if await depot_ip.trouver(ctx, ip_id) is not None:
        await liberer_ip_amont(ctx, ip_id)
        await depot_ip.supprimer(ctx, ip_id)


async def _ip_amont(ctx: Contexte, ip_id_local: str):
    secrets = await depot_ip.secrets(ctx, ip_id_local)
    ip = await depot_ip.obtenir(ctx, ip_id_local)
    return await pilote_reseau(ctx, ip.espaceId), secrets.get("ip_flottante_id"), ip


async def liberer_ip_amont(ctx: Contexte, ip_id_local: str) -> None:
    p, fid, _ = await _ip_amont(ctx, ip_id_local)
    if fid:
        await p.liberer_ip(fid)


async def resoudre_cible_attachement_ip(
    ctx: Contexte, cible_id: str, espace_id: str
) -> tuple[str, str]:
    """Détermine le type réel d'une cible d'attachement d'IP flottante — le contrat
    (`IpsIpIdAttachementPutRequest.cibleId`) documente « VM, load balancer ou passerelle »
    mais ne porte aucun discriminant explicite : on résout donc `cibleId` en essayant
    chaque type de ressource à son tour. Sans cette résolution, toute cible non-VM (un load
    balancer, pourtant documenté comme cible valide) échouait avec un 404 « Vm ... introuvable »
    trompeur, quelle que soit la cible réelle (constaté en direct)."""
    vm = await Depot("vm", m.Vm).trouver(ctx, cible_id)
    lb = None if vm else await depot_lb.trouver(ctx, cible_id)
    if cible := vm or lb:
        if cible.espaceId != espace_id:
            raise erreurs.validation(
                "Cette adresse et cette ressource ne sont pas dans le même Espace Cloud.",
                {"cibleId": "autre Espace"},
            )
        return ("vm" if vm else "load_balancer"), cible.nom
    from synelia.modules.espaces.service import depot as depot_espaces

    espace = await depot_espaces.trouver(ctx, cible_id)
    if espace is not None:
        # La « passerelle » d'un Espace est son routeur Neutron (créé avec sa sortie externe
        # à la création de l'Espace, cf. `IdentiteOpenStack.creer_reseau`) — pas une ressource
        # distincte que le client pourrait référencer autrement que par l'Espace lui-même.
        # Neutron refuse toutefois d'associer une IP flottante au port de sortie externe d'un
        # routeur (constaté en direct sur le lab réel : `openstack floating ip set --port
        # <port-passerelle>` échoue avec « External network ... is not reachable from subnet
        # ... Therefore, cannot associate Port ... with a Floating IP » — la passerelle a déjà
        # sa propre sortie externe et ne peut pas en recevoir une seconde par ce mécanisme).
        raise erreurs.non_porte(
            "La passerelle d'un Espace dispose déjà de sa propre sortie externe : Neutron ne "
            "permet pas d'y associer une IP flottante supplémentaire."
        )
    raise erreurs.introuvable("VM, load balancer ou passerelle", cible_id)


async def associer_ip_amont(
    ctx: Contexte, ip_id_local: str, cible_id: str, cible_type: str
) -> str | None:
    """Associe réellement l'IP flottante amont à sa cible — sans cet appel l'attachement ne
    vivait que côté DB (constaté en direct : `openstack floating ip show` restait sans port
    associé après un `PUT .../attachement` réussi sur une VM ; un load balancer, lui,
    échouait carrément avec un 404 avant même d'atteindre ce point)."""
    p, fid, _ = await _ip_amont(ctx, ip_id_local)
    if not fid:
        return None
    if cible_type == "load_balancer":
        secrets_lb = await depot_lb.secrets(ctx, cible_id)
        lb_id = secrets_lb.get("octavia_lb_id")
        if not lb_id:
            raise erreurs.non_porte(
                "Sur ce socle, l'adresse d'un load balancer se choisit à sa création (exposition)."
            )
        lb = await depot_lb.obtenir(ctx, cible_id)
        async with sur_socle(ctx, lb.espaceId):
            return await asyncio.to_thread(amont().associer_ip_flottante_lb_existante, fid, lb_id)
    from synelia.modules.vms.service import serveur_id

    await p.associer_ip(fid, await serveur_id(ctx, cible_id))
    return None


async def dissocier_ip_amont(ctx: Contexte, ip_id_local: str) -> None:
    from synelia.modules.vms.service import serveur_id

    p, fid, ip = await _ip_amont(ctx, ip_id_local)
    if fid:
        vm = await Depot("vm", m.Vm).trouver(ctx, ip.attachedTo) if ip.attachedTo else None
        await p.dissocier_ip(fid, await serveur_id(ctx, vm.id) if vm else None)


# ── Réconciliation à la lecture ──────────────────────────────────────────
# Même motif que `vms.service.reconcilier_statut` / `kubernetes` / `web_hebergement` :
# les GET détail relisent l'amont réel (Neutron/Octavia, appels synchrones déchargés
# via `asyncio.to_thread`) au lieu de servir la fiche DB figée — une ressource
# supprimée hors bande (nettoyage manuel du lab) répond 404 au lieu de 200 fantôme,
# et les champs dynamiques (VIP du LB, attachement d'une IP) reflètent l'amont.
# En simulation, `details_*` rend `None` (« inconnu », pas « perdu ») : on renvoie
# alors la ligne DB telle quelle, comme avant.


async def reconcilier_reseau(ctx: Contexte, reseau: m.Reseau) -> m.Reseau:
    """404 si Neutron ne connaît plus ce réseau ; sinon la ligne DB (aucun champ
    dynamique exposé au contrat pour un réseau)."""
    secrets = await depot_reseau.secrets(ctx, reseau.id)
    rid = secrets.get("reseau_id")
    if not rid:
        return reseau
    if await (await pilote_reseau(ctx, reseau.espaceId)).reseau_existe(rid) is False:
        raise erreurs.introuvable("Réseau", reseau.nom)
    return reseau


async def reconcilier_groupe(ctx: Contexte, groupe: m.GroupeSecurite) -> m.GroupeSecurite:
    """404 si Neutron ne connaît plus ce groupe. Les règles restent pilotées par
    l'application (chaque mutation les pose déjà côté Neutron de façon synchrone)."""
    secrets = await depot_groupe.secrets(ctx, groupe.id)
    groupe = groupe.model_copy(
        update={
            "defaultPolicy": POLITIQUE,  # fiches d'avant
            "machines": sorted(_attachees(secrets)),
        }
    )
    gid = secrets.get("groupe_id")
    if not gid:
        return groupe
    if await (await pilote_reseau(ctx, groupe.espaceId)).groupe_existe(gid) is False:
        raise erreurs.introuvable("Groupe de sécurité", groupe.nom)
    return groupe


@sur_son_socle
async def reconcilier_ip(ctx: Contexte, ip: m.IpPublique) -> m.IpPublique:
    """404 si Neutron ne connaît plus cette IP ; sinon, un détachement hors bande
    (port libéré côté Neutron alors que la fiche dit `attachedTo`) est reflété et
    persisté — l'API ne prétend plus une attache qui n'existe plus."""
    # Fiches d'avant : options annoncées mais jamais posées (cf. `refuser_options_ip`).
    ip = ip.model_copy(update={"ptr": None, "antiDdos": None})
    if not isinstance(amont_identite(), IdentiteOpenStack):
        return ip
    secrets = await depot_ip.secrets(ctx, ip.id)
    fid = secrets.get("ip_flottante_id")
    if not fid:
        return ip
    details = await asyncio.to_thread(amont_identite().details_ip_flottante, fid)
    if details is None:
        raise erreurs.introuvable("IP publique", ip.adresse)
    if details.get("port_id") is None and ip.attachedTo is not None:
        await depot_ip.modifier(ctx, ip.id, {"attachedTo": None, "attachedLabel": None})
        return ip.model_copy(update={"attachedTo": None, "attachedLabel": None})
    return ip


@sur_son_socle
async def reconcilier_lb(ctx: Contexte, lb: m.LoadBalancer) -> m.LoadBalancer:
    """404 si Octavia ne connaît plus ce LB ; sinon la VIP réelle est reflétée et
    persistée quand elle a changé (même en `ERROR`/`OFFLINE` — état réel courant
    du lab — c'est l'amont qui fait foi, pas la fiche posée à la création)."""
    if not isinstance(amont(), NetworkOpenStack):
        return lb
    secrets = await depot_lb.secrets(ctx, lb.id)
    oid = secrets.get("octavia_lb_id")
    if not oid:
        return lb
    details = await asyncio.to_thread(amont().details_lb, oid)
    if details is None:
        raise erreurs.introuvable("Load balancer", lb.nom)
    if details.get("vip") and details["vip"] != lb.vip:
        await depot_lb.modifier(ctx, lb.id, {"vip": details["vip"]})
        return await depot_lb.obtenir(ctx, lb.id)
    return lb


# Ce que les socles font vraiment : une machine refuse toute entrée qu'aucune règle n'ouvre et
# laisse sortir. Un autre défaut était inscrit sur la fiche sans rien changer sur le réseau.
POLITIQUE = m.DefaultPolicy(ingress="deny", egress="allow")


def exiger_politique(demandee: m.DefaultPolicy1 | None) -> None:
    if demandee and (demandee.ingress == "allow" or demandee.egress == "deny"):
        raise erreurs.non_porte(
            "Un groupe refuse par défaut les entrées et autorise les sorties. Pour tout ouvrir en "
            "entrée, ajoutez une règle vers 0.0.0.0/0."
        )


async def exiger_groupes(ctx: Contexte, espace_id: str, groupes: list[str] | None) -> None:
    """Un groupe choisi pour une machine est posé, ou la création est refusée : l'ignorer
    laisserait croire à un filtrage qui n'existe pas."""
    for gid in groupes or []:
        g = await depot_groupe.trouver(ctx, gid)
        if g is None or g.espaceId != espace_id:
            raise erreurs.validation(
                "Ce groupe de sécurité n'appartient pas à l'Espace Cloud choisi.",
                {"groupesSecurite": "inconnu"},
            )


def _attachees(secrets: dict[str, str]) -> set[str]:
    return {c.removeprefix("attache_") for c, v in secrets.items() if c[:8] == "attache_" and v}


async def noter_attachements(
    ctx: Contexte, groupe_id: str, ajoutees: set[str], retirees: set[str] = frozenset()
) -> None:
    """La fiche suit le socle ; une machine retirée garde sa clé, vidée."""
    vides = dict.fromkeys((f"attache_{x}" for x in retirees), "")
    await depot_groupe.definir_secrets(
        ctx, groupe_id, {**vides, **{f"attache_{x}": "1" for x in ajoutees}}
    )
    reste = _attachees(await depot_groupe.secrets(ctx, groupe_id))
    await depot_groupe.modifier(ctx, groupe_id, {"attaches": len(reste)})


async def oublier_machine(ctx: Contexte, vm: m.Vm) -> None:
    """Une machine supprimée quitte ses groupes et les pools qui la citaient."""
    for g in await depot_groupe.tous(ctx, filtre=lambda g: g.espaceId == vm.espaceId):
        if vm.id in _attachees(await depot_groupe.secrets(ctx, g.id)):
            await noter_attachements(ctx, g.id, set(), {vm.id})
    for lb in await depot_lb.tous(ctx, filtre=lambda lb: any(p.targetId == vm.id for p in lb.pool)):
        voulu = lb.model_copy(update={"pool": [p for p in lb.pool if p.targetId != vm.id]})
        try:
            await appliquer_lb(ctx, voulu)
        except Exception as exc:  # noqa: BLE001 — la machine n'existe déjà plus
            logger.warning("Pool du load balancer %s non appliqué : %s", lb.id, exc)
        await depot_lb.remplacer(ctx, lb.id, voulu)


async def creer_groupe_amont(
    ctx: Contexte, espace_id: str, nom: str, description: str | None
) -> str:
    p = await pilote_reseau(ctx, espace_id)
    return await p.creer_groupe(await _secrets_espace(ctx, espace_id), nom, description)


async def _groupe_amont(ctx: Contexte, groupe_id_local: str):
    """(pilote, id amont, secrets) d'un groupe local ; id `None` s'il n'a jamais été posé."""
    secrets = await depot_groupe.secrets(ctx, groupe_id_local)
    g = await depot_groupe.obtenir(ctx, groupe_id_local)
    return await pilote_reseau(ctx, g.espaceId), secrets.get("groupe_id"), secrets


async def supprimer_groupe_amont(ctx: Contexte, groupe_id_local: str) -> None:
    p, gid, _ = await _groupe_amont(ctx, groupe_id_local)
    if gid:
        await p.supprimer_groupe(gid)


def _exiger_ports(regle: m.RegleSecurite) -> None:
    if not regle.ports or regle.protocole not in ("tcp", "udp"):
        return
    bornes = regle.ports.split("-")
    if all(b.strip().isdecimal() for b in bornes) and len(bornes) <= 2:
        if 1 <= int(bornes[0]) <= int(bornes[-1]) <= 65535:
            return
    raise erreurs.validation(
        "Port invalide.", {"ports": "Un port (443) ou une plage (8000-8100), de 1 à 65535."}
    )


async def ajouter_regle_amont(ctx: Contexte, groupe_id_local: str, regle: m.RegleSecurite) -> None:
    _exiger_ports(regle)
    p, gid, _ = await _groupe_amont(ctx, groupe_id_local)
    if not gid:
        return
    cible = regle.cible
    espace_id = (await depot_groupe.obtenir(ctx, groupe_id_local)).espaceId
    for g in await depot_groupe.tous(ctx, filtre=lambda g: g.espaceId == espace_id):
        if cible in (g.id, g.nom):  # un autre groupe : le socle le connaît sous son propre id
            cible = (await depot_groupe.secrets(ctx, g.id)).get("groupe_id") or cible
            break
    else:
        try:
            ipaddress.ip_network(cible, strict=False)
        except ValueError:
            raise erreurs.validation(
                "Source ou destination invalide.",
                {"cible": "Une plage d'adresses (ex. 0.0.0.0/0) ou un groupe de cet Espace."},
            ) from None
    flux = RegleFlux(regle.id, regle.direction, regle.protocole, regle.ports, cible)
    rid = await p.ajouter_regle(gid, flux)
    await depot_groupe.definir_secrets(ctx, groupe_id_local, {f"regle_{regle.id}": rid})


async def supprimer_regle_amont(ctx: Contexte, groupe_id_local: str, regle_id: str) -> None:
    p, gid, secrets = await _groupe_amont(ctx, groupe_id_local)
    rid = secrets.get(f"regle_{regle_id}")
    if gid and rid:
        await p.supprimer_regle(gid, rid)


async def attacher_groupe_amont(ctx: Contexte, groupe_id_local: str, cibles: list[str]) -> None:
    """Reflète l'ensemble des cibles demandées sur chaque VM concernée : attache le groupe aux
    VM nouvellement listées, le détache de celles retirées."""
    from synelia.modules.vms.service import serveur_id

    p, gid, secrets = await _groupe_amont(ctx, groupe_id_local)
    espace_id = (await depot_groupe.obtenir(ctx, groupe_id_local)).espaceId
    anciens_ids = _attachees(secrets)
    nouveaux_ids = set(cibles)
    vms = Depot("vm", m.Vm)
    for ajoute in nouveaux_ids - anciens_ids:
        if (await vms.obtenir(ctx, ajoute)).espaceId != espace_id:
            raise erreurs.validation(
                "Cette machine n'est pas dans l'Espace Cloud du groupe.", {"cibles": "inconnue"}
            )
    for retire in anciens_ids - nouveaux_ids:
        if gid and await vms.trouver(ctx, retire):
            await p.detacher_groupe(gid, await serveur_id(ctx, retire))
    for ajoute in nouveaux_ids - anciens_ids:
        if gid:
            await p.attacher_groupe(gid, await serveur_id(ctx, ajoute))
    await noter_attachements(ctx, groupe_id_local, nouveaux_ids, anciens_ids - nouveaux_ids)


async def supprimer_lb_amont(ctx: Contexte, lb_id_local: str) -> None:
    await _supprimer_lb_amont(ctx, await depot_lb.obtenir(ctx, lb_id_local))


@sur_son_socle
async def _supprimer_lb_amont(ctx: Contexte, lb: m.LoadBalancer) -> None:
    secrets = await depot_lb.secrets(ctx, lb.id)
    if secrets.get("traefik_jeton"):
        if p := await pilote_lb(ctx, lb.espaceId):
            await p.supprimer(secrets)
        if ip_id := secrets.get("lb_ip_id"):
            await rendre_ip(ctx, ip_id)
        return
    oid = secrets.get("octavia_lb_id")
    if oid:
        # `cascade=True` (côté NetworkOpenStack.supprimer_load_balancer) fait tomber avec lui
        # listeners, pools, membres et moniteur de santé amont : pas besoin de les défaire un
        # par un ici.
        await asyncio.to_thread(amont().supprimer_load_balancer, oid)
    fip_id = secrets.get("octavia_fip_id")
    if fip_id:
        # L'IP flottante d'un LB `exposure=public` n'est pas défaite par la suppression
        # cascade du load balancer (ressource Neutron indépendante) : sans cet appel elle
        # fuit à chaque suppression (constaté en direct : IP flottante encore allouée au
        # projet, `port_id` à `null`, après suppression du LB public qui la portait).
        await asyncio.to_thread(amont().supprimer_ip_flottante_lb, fip_id)


def _ip_privee(vm: m.Vm) -> str | None:
    return next((ip.adresse for ip in vm.ips if ip.type == "privee"), None)


@sur_son_socle
async def appliquer_lb(ctx: Contexte, lb: m.LoadBalancer, *, creation: bool = False) -> None:
    """Amène le répartiteur réel à l'état de `lb`, avant que la base ne le dise. Octavia est
    configuré ici ; Traefik relit le portail, il ne reste qu'à l'admettre sur les cibles."""
    from synelia.modules.vms.service import serveur_id

    secrets = await depot_lb.secrets(ctx, lb.id)
    oid = secrets.get("octavia_lb_id")
    p_lb = await pilote_lb(ctx, lb.espaceId) if secrets.get("lb_ip_privee") else None
    if not oid and p_lb is None:
        return
    if oid and not creation and "ports_ouverts" not in secrets:
        # Un load balancer d'avant : la page `/health` qu'affichait sa fiche par défaut n'a jamais
        # été demandée à Octavia. L'exiger maintenant couperait les applications qui n'en ont pas.
        if lb.healthCheck.chemin == "/health":
            lb.healthCheck = sante(None, lb.layer)
    port = traefik.port_membres(lb)
    ports = [(port, "udp" if any(x.protocole.lower() == "udp" for x in lb.listeners) else "tcp")]
    if oid:  # Octavia ne déchiffre pas HTTPS : la cible l'écoute elle-même
        ports += [(x.port, "tcp") for x in lb.listeners if x.protocole.lower() == "https"]
    ouverts = set((secrets.get("ports_ouverts") or "").split())
    membres = []
    for item in lb.pool:
        vm = await Depot("vm", m.Vm).trouver(ctx, item.targetId)
        if vm is None or not (adresse := _ip_privee(vm)):
            continue
        poids = 0 if item.sante == "drain" else item.poids
        membres.append(octavia.Membre(item.targetId, adresse, poids))
        for no, proto in ports:
            if (cle := f"{item.targetId}:{proto}:{no}") in ouverts:
                continue
            # Le pare-feu de la cible refuse tout en entrée : sans cette règle, le membre
            # est en ligne et la VIP répond 503.
            sid = await serveur_id(ctx, item.targetId)
            if p_lb:
                await p_lb.ouvrir_membre(sid, secrets["lb_ip_privee"], no, proto)
            else:
                ouvrir = "assurer_regle_ingress_udp" if proto == "udp" else "assurer_regle_port"
                await asyncio.to_thread(getattr(amont(), ouvrir), sid, no)
            ouverts.add(cle)
    if oid:
        hc = lb.healthCheck
        etat = octavia.Etat(
            nom=lb.nom,
            ecouteurs=tuple((x.protocole.lower(), x.port) for x in lb.listeners),
            port_membres=port,
            algo=lb.algo,
            affinite=lb.sticky,
            membres=tuple(membres),
            sante=octavia.Sante(
                hc.protocole, hc.chemin, hc.codeAttendu, hc.intervalleS, hc.seuilKo, hc.seuilOk
            ),
            regles=tuple(
                octavia.RegleL7(
                    traefik.cible_regle(lb, r.cible) or r.cible,
                    r.hote,
                    traefik.prefixe(r.chemin),
                    traefik.entete(r.entete),
                )
                for r in lb.reglesL7 or []
            ),
        )
        await asyncio.to_thread(amont().configurer_lb, oid, etat)
    await depot_lb.definir_secrets(ctx, lb.id, {"ports_ouverts": " ".join(sorted(ouverts))})


async def composer_pool(ctx: Contexte, espace_id: str, cibles: list[m.Cible2]) -> list[m.PoolItem]:
    items = []
    for c in cibles:
        vm = await Depot("vm", m.Vm).trouver(ctx, c.targetId)
        if vm is None or vm.espaceId != espace_id:
            # Injoignable depuis le répartiteur : elle serait affichée « ok » sans rien recevoir.
            raise erreurs.validation(
                "Une cible n'est pas une machine de l'Espace Cloud du load balancer.",
                {"cibles": c.targetId},
            )
        items.append(
            m.PoolItem(
                targetId=c.targetId,
                targetLabel=vm.nom,
                poids=c.poids or 1,
                sante="drain" if c.drain else "ok",
            )
        )
    return items


def sante(hc: m.HealthCheck1 | None, layer: str) -> m.HealthCheck:
    """Sans précision, une connexion TCP : exiger une page `/health` mettrait hors service
    toute application qui n'en a pas."""
    demande = hc.model_dump(exclude_none=True) if hc else {}
    protocole = str(demande.get("protocole") or "tcp").lower()
    if protocole not in ("tcp", "http", "https") or (layer == "l4" and protocole == "https"):
        raise erreurs.validation(
            "Contrôle de santé invalide.", {"healthCheck.protocole": "TCP, HTTP ou HTTPS."}
        )
    if protocole == "tcp":
        demande.pop("chemin", None)
        demande.pop("codeAttendu", None)
    else:
        demande.setdefault("chemin", "/")
        demande.setdefault("codeAttendu", 200)
        if not traefik.CHEMIN.fullmatch(demande["chemin"]):
            raise erreurs.validation(
                "Contrôle de santé invalide.", {"healthCheck.chemin": "Un chemin, ex. /sante."}
            )
    defaut = {"intervalleS": 30, "seuilKo": 3, "seuilOk": 2}
    voulu = m.HealthCheck.model_validate({**defaut, **demande, "protocole": protocole})
    if voulu.intervalleS < 2 or not 1 <= voulu.seuilKo <= 10 or not 1 <= voulu.seuilOk <= 10:
        raise erreurs.validation(
            "Contrôle de santé invalide.",
            {"healthCheck": "Intervalle d'au moins 2 s, seuils entre 1 et 10."},
        )
    return voulu


def metriques_vides() -> m.Metriques:
    return m.Metriques(rps=0, p50=0, p95=0, p99=0, taux4xx=0, taux5xx=0, connexions=0)


async def _cibles_initiales(ctx: Contexte, travail: Travail) -> None:
    """Les cibles données à la création rejoignent le pool une fois le répartiteur posé."""
    cibles_entree = (travail.entree or {}).get("cibles")
    if not cibles_entree:
        return
    cibles = [
        m.Cible2(targetId=c.get("targetId"), poids=c.get("poids"), drain=False)
        for c in cibles_entree
    ]
    lb = await depot_lb.obtenir(ctx, travail.cible_id or "")
    pool = await composer_pool(ctx, lb.espaceId, cibles)
    await depot_lb.modifier(ctx, lb.id, {"pool": [p.model_dump() for p in pool]})


@executeur("lb.create")
class ExecuteurLbCreate(Executeur):
    compensable = True
    cree_serveurs = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 1:
            lb = await depot_lb.obtenir(ctx, travail.cible_id or "")
            if p := await pilote_lb(ctx, lb.espaceId):
                return await self._traefik(ctx, travail, lb, p)
            from synelia.modules.espaces.service import depot as depot_espaces

            secrets_espace = await depot_espaces.secrets(ctx, lb.espaceId)
            # Octavia (création d'amphore incluse) : appel openstacksdk synchrone, souvent
            # lent — déchargé via `asyncio.to_thread` pour ne pas geler la boucle asyncio.
            async with sur_socle(ctx, lb.espaceId):
                res = await asyncio.to_thread(
                    amont().creer_load_balancer,
                    projet_id=secrets_espace.get("projet_id"),
                    nom=lb.nom,
                    reseau_id=secrets_espace.get("reseau_id"),
                    layer=lb.layer,
                    exposure=lb.exposure,
                    listeners=[x.model_dump() for x in lb.listeners],
                )
            secrets_lb = {"octavia_lb_id": res["id"]}
            if res.get("listener_id"):
                secrets_lb["octavia_listener_id"] = res["listener_id"]
            if res.get("pool_id"):
                secrets_lb["octavia_pool_id"] = res["pool_id"]
            if res.get("fip_id"):
                secrets_lb["octavia_fip_id"] = res["fip_id"]
            await depot_lb.definir_secrets(ctx, lb.id, secrets_lb)
            await _cibles_initiales(ctx, travail)
            await appliquer_lb(ctx, await depot_lb.obtenir(ctx, lb.id), creation=True)
            c = dict(travail.contexte)
            c["vip"] = res.get("fip_adresse") or res["vip"]
            travail.contexte = c
            return f"Load balancer amont {res['id']} créé ({res['statut']})"
        return None

    async def _traefik(self, ctx: Contexte, travail: Travail, lb: m.LoadBalancer, p) -> str:
        """Proxmox : une VM Traefik qui relit routeurs et membres sur le portail. L'adresse
        publique est inscrite avant la création (longue) pour qu'aucune autre réservation
        ne la tire entre-temps."""
        sec = {"traefik_jeton": token_urlsafe(32), "lb_adresse": "", "lb_ip_id": ""}
        if lb.exposure == "public":
            ip, adresse = await reserver_ip(
                ctx, lb.espaceId, attachedTo=lb.id, attachedLabel="Load balancer"
            )
            sec |= {"lb_adresse": adresse, "lb_ip_id": ip.id}
        await depot_lb.definir_secrets(ctx, lb.id, sec)
        res = await p.creer(await spec_traefik(ctx, lb, sec))
        await depot_lb.definir_secrets(ctx, lb.id, res)
        await _cibles_initiales(ctx, travail)
        await appliquer_lb(ctx, await depot_lb.obtenir(ctx, lb.id), creation=True)
        travail.contexte = {**travail.contexte, "vip": res["vip"]}
        return f"Répartiteur Traefik {res['lb_vm_id']} créé"

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        lb = await depot_lb.obtenir(ctx, travail.cible_id or "")
        vip = travail.contexte.get("vip") or await asyncio.to_thread(amont().allouer_vip)
        await depot_lb.modifier(ctx, lb.id, {"vip": vip})

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        await supprimer_lb_amont(ctx, travail.cible_id or "")


@peupleur
async def demo(session, org: Organisation, admin: Utilisateur) -> None:
    espace_id = "espace-demo-abj"
    ressources = [
        m.Reseau(
            id="reseau-demo-prod",
            espaceId=espace_id,
            nom="prod-net",
            cidr="10.50.0.0/16",
            dnsInterne=True,
            workloads=2,
            vlan=101,
        ),
        m.Reseau(
            id="reseau-demo-app",
            espaceId=espace_id,
            nom="app-net",
            cidr="10.51.0.0/16",
            dnsInterne=True,
            workloads=0,
            vlan=102,
        ),
        m.IpPublique(
            id="ip-demo-1",
            espaceId=espace_id,
            adresse="196.201.1.10",
            attachedTo="vm-demo-web",
            attachedLabel="web-01",
        ),
        m.IpPublique(
            id="ip-demo-2",
            espaceId=espace_id,
            adresse="196.201.1.11",
            attachedTo=None,
            attachedLabel=None,
        ),
    ]
    for res in ressources:
        session.add(
            Ressource(
                id=res.id,
                org_id=org.id,
                type={"Reseau": "reseau", "IpPublique": "ip_publique"}[type(res).__name__],
                nom=getattr(res, "nom", getattr(res, "adresse", None)),
                donnees=res.model_dump(mode="json"),
            )
        )
