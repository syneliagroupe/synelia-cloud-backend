"""Où vit la ressource d'un Espace : Espace → placement → backend → `Cible` du pilote.

Le super admin déclare les backends (`/admin/backends`, connexion dans les secrets chiffrés de
la ligne) et place chaque Espace sur **un** backend (`/admin/placements`, une ligne à 100 %).
Un Espace sans placement suit le backend du processus (`SYNELIA_FOURNISSEUR`) : c'est le cas de
tout l'existant, qui tourne sur le lab OpenStack.

Un site porte OpenStack, Proxmox ou les deux, chacun avec sa connexion sur la ligne Backend :
clés `url`, `jeton_id`, `jeton_secret`, `verifier_tls` pour les deux, `region` pour OpenStack ;
`noeud` et facultativement `stockage`, `pont`, `pool`, `pont_public`, `modele_linux` (VMID du
gabarit des appliances : nœuds k3s, passerelle VPN) pour Proxmox. Un OpenStack sans connexion
déposée est celui du processus (`SYNELIA_OS_*`).

Le code qui parle à Nova, Neutron, Cinder ou Octavia sans passer par un pilote s'exécute dans
`sur_socle(ctx, espace_id)` (ou sous `@sur_son_socle`) : sinon il viserait l'OpenStack du
processus, où les ressources de l'Espace n'existent pas.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import ipaddress
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import select, update
from synelia_contract import modeles as m
from synelia_db import rls
from synelia_db.modeles import Ressource, Travail
from synelia_fournisseurs import Cible, cible_par_defaut, pilote
from synelia_fournisseurs.proxmox import ConfigProxmox
from synelia_fournisseurs.registre import capacites_du_type
from synelia_fournisseurs.vm import Gabarit, PiloteVm
from synelia_kernel import erreurs
from synelia_kernel.ids import nouvel_id
from synelia_kernel.marque import marque_courante
from synelia_openstack import fabrique
from synelia_openstack.compute import GABARITS

from synelia.depot import Depot
from synelia.deps.contexte import Contexte

depot_backend = Depot("backend", m.Backend, plateforme=True, libelle="Backend", champ_nom="code")
depot_placement = Depot("placement", m.Placement, plateforme=True, libelle="Placement")
depot_plage_ip = Depot(
    "plage_ip", m.PlageIp, plateforme=True, libelle="Plage d'IP", champ_nom="cidr"
)

# Adresse publique qu'un essai de socle occupe : retirée des plages, sans être celle d'un client.
depot_ip_essai = Depot("ip_essai", m.IpPublique, plateforme=True, champ_nom="adresse")

BACKEND_PAR_DEFAUT = "backend-abj"  # le lab OpenStack : socle de tout Espace sans placement
ISOLATION = {"openstack": "dure", "proxmox": "applicative"}
# Clés de la connexion rangées chiffrées sur la ligne Backend (contrat → secret).
_CONNEXION = {
    "url": "url",
    "jetonId": "jeton_id",
    "region": "region",
    "noeud": "noeud",
    "stockage": "stockage",
    "pont": "pont",
    "pool": "pool",
    "stockageSauvegarde": "stockage_sauvegarde",
    "pontPublic": "pont_public",
}

# Le catalogue de gabarits est celui du produit, quel que soit le cloud : Proxmox n'a pas de
# flavors et dimensionne la VM à ces valeurs.
_CATALOGUE = tuple(Gabarit(g["id"], g["nom"], g["vcpu"], g["ramGo"], g["diskGo"]) for g in GABARITS)


async def exiger_espace(ctx: Contexte, espace_id: str) -> m.EspaceCloud:
    """L'Espace où créer une ressource, à demander avant tout appel au socle : `cible_espace`
    tolère un Espace introuvable (ressource orpheline à nettoyer) et suit son placement."""
    from synelia.modules.espaces.service import depot as depot_espaces
    from synelia.travaux.moteur import travail_en_cours

    e = await depot_espaces.obtenir(ctx, espace_id)
    en_cours = await travail_en_cours(ctx, espace_id)
    if e.statut != "active" or (en_cours and en_cours.type.startswith("espace.")):
        raise erreurs.conflit(
            f"L'Espace « {e.code} » n'est pas en service : on ne peut rien y créer pour l'instant.",
            "espace_indisponible",
        )
    return e


async def backend_de_l_espace(ctx: Contexte, espace_id: str) -> m.Backend | None:
    placements = await depot_placement.tous(ctx, filtre=lambda p: p.espaceId == espace_id)
    if not placements:
        return None
    # Un seul placement à 100 % par Espace (décision du 2026-12-03) ; `max` tolère les
    # lignes réparties écrites avant cette décision.
    principal = max(placements, key=lambda p: p.percent)
    return await depot_backend.trouver(ctx, principal.backendId)


def config_proxmox(secrets: dict[str, str], pool: str | None = None) -> ConfigProxmox:
    manque = [k for k in ("url", "jeton_id", "jeton_secret", "noeud") if not secrets.get(k)]
    if manque:
        raise erreurs.amont_indisponible(
            "proxmox", f"Backend Proxmox incomplet : {', '.join(manque)} manquant(s)."
        )
    return ConfigProxmox(
        url=secrets["url"],
        jeton_id=secrets["jeton_id"],
        jeton_secret=secrets["jeton_secret"],
        noeud=secrets["noeud"],
        verifier_tls=_verifier_tls(secrets),
        stockage=secrets.get("stockage") or "local-lvm",
        pont=secrets.get("pont") or "vmbr0",
        pool=pool or secrets.get("pool") or None,
        stockage_sauvegarde=secrets.get("stockage_sauvegarde") or None,
        pont_public=secrets.get("pont_public") or None,
        modele_linux=secrets.get("modele_linux") or None,
        gabarits=_CATALOGUE,
    )


def _verifier_tls(secrets: dict[str, str]) -> bool:
    return secrets.get("verifier_tls", "1") not in ("0", "false", "non")


def config_openstack(secrets: dict[str, str]) -> fabrique.ConfigOpenStack | None:
    """`None` quand aucune connexion n'est déposée : le socle est l'OpenStack du processus."""
    if not secrets.get("url"):
        return None
    return fabrique.ConfigOpenStack(
        auth_url=secrets["url"],
        application_credential_id=secrets.get("jeton_id") or "",
        application_credential_secret=secrets.get("jeton_secret") or "",
        region=secrets.get("region") or "RegionOne",
        verifier_tls=_verifier_tls(secrets),
    )


async def openstack_du_socle(ctx: Contexte, b: m.Backend | None) -> fabrique.ConfigOpenStack | None:
    """La connexion propre de ce socle OpenStack ; `None` : celle du processus."""
    if b is None or b.type != "openstack" or ctx.reglages.simuler_socles:
        return None
    return config_openstack(await _secrets_backend(ctx, b))


@asynccontextmanager
async def sur_socle(ctx: Contexte, espace_id: str | None) -> AsyncIterator[Callable[[Any], Any]]:
    """Les appels OpenStack directs faits dans ce bloc visent le socle de cet Espace. Rend de quoi
    épingler un pilote à ce socle, pour l'appeler encore après le bloc."""
    b = await backend_de_l_espace(ctx, espace_id) if espace_id else None
    async with sur_backend(ctx, b or await depot_backend.trouver(ctx, BACKEND_PAR_DEFAUT)) as e:
        yield e


@asynccontextmanager
async def sur_backend(ctx: Contexte, b: m.Backend | None) -> AsyncIterator[Callable[[Any], Any]]:
    with fabrique.sur(await openstack_du_socle(ctx, b)):
        yield fabrique.epingler


def openstack_vise() -> bool:
    """Le socle visé est un vrai OpenStack, celui du processus ou un autre."""
    return fabrique.mode() == "openstack"


def connexion_propre() -> bool:
    """Le socle visé a sa propre connexion : les réglages `SYNELIA_OPENVPN_*` et autres
    identifiants d'images posés pour l'OpenStack du processus n'y valent rien."""
    return fabrique.cible_visee() is not None


def sur_son_socle[**P, R](f: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """`f(ctx, objet, …)` s'exécute sur le socle de l'objet : une ressource d'Espace, un Espace
    ou l'identifiant d'un Espace."""

    @functools.wraps(f)
    async def enveloppe(*args: Any, **kw: Any) -> Any:
        ctx, objet = args[:2]
        if isinstance(objet, m.EspaceCloud):
            objet = objet.id
        async with sur_socle(ctx, objet if isinstance(objet, str) else objet.espaceId):
            return await f(*args, **kw)

    return enveloppe  # type: ignore[return-value]


async def cible_espace(ctx: Contexte, espace_id: str | None) -> Cible:
    """La cible des ressources de cet Espace. Sans Espace (catalogue global) : le défaut."""
    secrets_espace: dict[str, str] = {}
    backend = None
    if espace_id:
        from synelia.modules.espaces.service import depot as depot_espaces

        try:
            secrets_espace = await depot_espaces.secrets(ctx, espace_id)
        except erreurs.AppError:
            pass
        backend = await backend_de_l_espace(ctx, espace_id)
    if backend is None and ctx is not None:
        backend = await depot_backend.trouver(ctx, BACKEND_PAR_DEFAUT)
    return await cible_du_socle(ctx, backend, secrets_espace)


async def cible_du_socle(
    ctx: Contexte, backend: m.Backend | None, secrets_espace: dict[str, str]
) -> Cible:
    """La cible d'un Espace de ce socle, dont voici les identifiants."""
    eteintes = frozenset(backend.capacitesDesactivees or ()) if backend else frozenset()
    simuler = ctx is not None and ctx.reglages.simuler_socles
    if backend is not None and (conf := await openstack_du_socle(ctx, backend)):
        absentes = _absentes(backend, await _secrets_backend(ctx, backend))
        return Cible("openstack", conf, secrets_espace, eteintes | absentes)
    if backend is None or backend.type == "openstack" or simuler:
        c = cible_par_defaut(secrets_espace)
        if c.type == "simule":
            # Le simulé sait tout : il n'expose que ce que porte le type qu'il imite (sans
            # backend, le lab OpenStack du processus).
            imite = backend.type if backend else "openstack"
            eteintes |= capacites_du_type("simule") - capacites_du_type(imite)
        if backend is not None:  # imité ou non, un socle sans pont public n'a pas d'IP
            eteintes |= _absentes(backend, await _secrets_backend(ctx, backend))
        return Cible(c.type, c.config, c.identifiants, eteintes)
    if backend.type == "proxmox":
        sec = await depot_backend.secrets(ctx, backend.id)
        conf = config_proxmox(sec, secrets_espace.get("proxmox_pool"))
        return Cible("proxmox", conf, desactivees=eteintes | _absentes(backend, sec))
    return Cible(backend.type)  # `pilote()` répondra 422 non_porte : cloud non piloté


def _absentes(b: m.Backend, sec: dict[str, str]) -> frozenset[str]:
    """Les capacités du type que ce socle-ci n'a pas. OpenStack : les services que son dernier
    test n'a pas trouvés (Octavia, Magnum, réseau externe…). Proxmox : IP publique et
    passerelle VPN passent par le pont public, elles n'existent pas sans lui ; migrer demande un
    second nœud (`hosts`, relevé par le test : 1 tant que le réseau ne traverse pas les nœuds)."""
    if b.type == "openstack":
        return frozenset((sec.get("absentes") or "").split())
    if b.type != "proxmox":
        return frozenset()
    sans_pont = frozenset() if sec.get("pont_public") else frozenset({"ip_dediee", "vpn"})
    return sans_pont | (frozenset({"vm.migrer"}) if b.hosts < 2 else frozenset())


# ── socles : ce que le super admin déclare, ce qu'une organisation peut choisir ──
def autorise(b: m.Backend, org_id: str | None) -> bool:
    a = b.affectation
    return a is None or a.mode == "toutes" or (org_id is not None and org_id in (a.orgIds or []))


def capacites_effectives(b: m.Backend) -> list[str]:
    return sorted(capacites_du_type(b.type) - set(b.capacitesDesactivees or ()))


async def capacites_du_socle(ctx: Contexte, b: m.Backend) -> list[str]:
    """Ce que le socle offre vraiment : son type, moins ce que le super admin a éteint, moins
    ce que sa connexion ne permet pas (pas de pont public), socles imités compris."""
    return sorted(set(capacites_effectives(b)) - _absentes(b, await _secrets_backend(ctx, b)))


async def _secrets_backend(ctx: Contexte, b: m.Backend) -> dict[str, str]:
    try:
        return await depot_backend.secrets(ctx, b.id)
    except erreurs.AppError:
        return {}


async def presenter_backend(ctx: Contexte, b: m.Backend) -> m.Backend:
    """La ligne telle que le contrat la montre : capacités, isolation, connexion sans secret."""
    try:
        sec = await depot_backend.secrets(ctx, b.id)
    except erreurs.AppError:
        sec = {}
    connexion = None
    if sec.get("url"):
        connexion = m.ConnexionBackend(
            **{k: sec.get(cle) or None for k, cle in _CONNEXION.items()},
            definiLe=sec.get("defini_le") or None,
            verifierTls=_verifier_tls(sec),
        )
    return b.model_copy(
        update={
            "capacites": sorted(capacites_du_type(b.type) - _absentes(b, sec)),
            "isolation": ISOLATION.get(b.type),
            "connexion": connexion,
        }
    )


def secrets_connexion(c: m.ConnexionBackendSaisie) -> dict[str, str]:
    from synelia_kernel.dates import iso, maintenant

    sec = {cle: str(getattr(c, k)) for k, cle in _CONNEXION.items() if getattr(c, k)}
    sec["jeton_secret"] = c.jetonSecret
    sec["absentes"] = ""  # relevé du socle précédent : le prochain test le refait
    sec["verifier_tls"] = "0" if c.verifierTls is False else "1"
    sec["defini_le"] = iso(maintenant())
    return sec


async def _factice(ctx: Contexte, b: m.Backend) -> bool:
    """Un OpenStack sans rien derrière (aucune connexion, processus simulé). Utile pour
    développer ; en production il annoncerait des succès et facturerait du vide."""
    r = ctx.reglages
    return (
        b.type == "openstack"
        and r.env == "production"
        and not r.simuler_socles
        and fabrique.mode() == "simule"
        and await openstack_du_socle(ctx, b) is None
    )


def non_teste(b: m.Backend) -> bool:
    """Déclaré depuis que l'essai de mise en service existe, et pas encore ouvert par lui. Un
    socle sans cette mention servait déjà : il reste ouvert."""
    return b.miseEnService is not None and b.miseEnService.statut == "a_tester"


async def socles_autorises(ctx: Contexte, org_id: str | None) -> list[m.Backend]:
    tous = await depot_backend.tous(ctx)
    return [
        b
        for b in tous
        if b.type in ISOLATION
        and b.statut == "en_ligne"
        and not non_teste(b)
        and autorise(b, org_id)
        and not await _factice(ctx, b)
    ]


async def socle_par_defaut(
    ctx: Contexte, org_id: str | None, site: str | None = None
) -> m.Backend | None:
    socles = await socles_autorises(ctx, org_id)
    socles = [b for b in socles if b.site == site] or socles
    return next((b for b in socles if b.id == BACKEND_PAR_DEFAUT), socles[0] if socles else None)


async def placer_espace(
    ctx: Contexte, espace_id: str, org_id: str, backend_id: str | None, site: str
) -> m.Backend | None:
    """Place un nouvel Espace : le socle demandé s'il est ouvert à l'organisation, sinon son
    socle par défaut sur ce site. Un Espace sans socle déclaré reste sur le défaut du processus.
    Le site de l'Espace est celui de son socle : un écart est refusé, jamais enregistré."""
    if backend_id:
        b = await depot_backend.trouver(ctx, backend_id)
        if b is None or b not in await socles_autorises(ctx, org_id):
            raise erreurs.validation(
                "Socle indisponible pour cette organisation.",
                champs={"backendId": "Choisissez un socle de GET /catalogue/socles."},
            )
    else:
        b = await socle_par_defaut(ctx, org_id, site)
    reel = b or await depot_backend.trouver(ctx, BACKEND_PAR_DEFAUT)
    if (
        b is None
        and (reel is None or await _factice(ctx, reel))
        and ctx.reglages.env == "production"
    ):
        raise erreurs.conflit(
            f"Aucune plateforme n'est ouverte à votre organisation sur le site {site}.",
            code="aucun_socle",
        )
    if reel is not None and reel.site != site:
        raise erreurs.validation(
            f"Ce socle est sur le site {reel.site}, pas {site}.",
            champs={"site": f"Attendu : {reel.site}"},
        )
    if b is not None:
        await depot_placement.creer(
            ctx, m.Placement(id=nouvel_id(), espaceId=espace_id, backendId=b.id, percent=100)
        )
    return b


# Jamais proposées : déjà employées dans les machines des Espaces ou par la plateforme.
_PLAGES_RESERVEES = [
    ipaddress.ip_network(r)
    for r in (
        "10.0.0.0/16",  # réseaux d'administration les plus courants
        "10.8.0.0/16",  # clients OpenVPN
        "10.42.0.0/15",  # pods et services k3s
        "10.50.0.0/15",  # réseaux de démonstration
        "10.90.0.0/16",  # zones de la plateforme
        "10.100.0.0/16",  # pods Calico (Magnum)
        "10.254.0.0/16",  # services Kubernetes (Magnum)
    )
]


async def _plages_prises(
    ctx: Contexte,
    b: m.Backend | None,
    org_id: str | None = None,
    sauf: str | None = None,
    espaces: set[str] | None = None,
) -> list[Any]:
    """Réseaux déjà inscrits que rien ne doit recouvrir : ceux de l'organisation `org_id`, et
    sur Proxmox ceux de tous les clients du socle. `sauf` : l'Espace en cours de création.
    `espaces` : ne regarder que ceux-là."""
    voisins = espaces or (
        {p.espaceId for p in await depot_placement.tous(ctx) if p.backendId == b.id}
        if b is not None and b.type == "proxmox"
        else set()
    )
    async with rls.sans_org(ctx.session):
        lignes = (
            await ctx.session.execute(
                select(Ressource.id, Ressource.org_id, Ressource.donnees).where(
                    Ressource.type.in_(("espace", "reseau")), Ressource.supprime_le.is_(None)
                )
            )
        ).all()
    return [
        ipaddress.ip_network(d["cidr"], strict=False)
        for i, org, d in lignes
        if i != sauf
        and d.get("cidr")
        and ((d.get("espaceId") or i) in voisins or (org_id is not None and org == org_id))
    ]


def _premiere_libre(pris: list[Any], prefixe: int, graine: str) -> Any | None:
    """Une plage libre de 10.0.0.0/8, cherchée à partir d'un point propre à `graine`. Partir du
    début dirait à chaque client combien de plages les autres occupent avant la sienne."""
    decalage = prefixe - 8
    depart = int.from_bytes(hashlib.sha256(graine.encode()).digest()[:4]) % (1 << decalage)
    evitees = [*pris, *_PLAGES_RESERVEES]
    for n in range(1 << decalage):
        base = (10 << 24) + (((depart + n) % (1 << decalage)) << (32 - prefixe))
        r = ipaddress.ip_network((base, prefixe))
        if not any(r.overlaps(x) for x in evitees):
            return r
    return None


async def proposer_plage(ctx: Contexte, backend_id: str | None, site: str | None) -> str:
    """Plage pour un nouvel Espace, que `exiger_plage_libre` acceptera. Elle ne dit rien de
    celles des autres clients."""
    if backend_id:
        b = next((x for x in await socles_autorises(ctx, ctx.org_id) if x.id == backend_id), None)
        if b is None:
            raise erreurs.validation(
                "Socle indisponible pour cette organisation.",
                champs={"backendId": "Choisissez un socle de GET /catalogue/socles."},
            )
    else:
        b = await socle_par_defaut(ctx, ctx.org_id, site)
    pris = await _plages_prises(ctx, b, org_id=ctx.org_id)
    if b is not None:
        pris += [
            ipaddress.ip_network(p.cidr, strict=False)
            for p in await depot_plage_ip.tous(ctx, parent_id=b.id)
        ]
    libre = _premiere_libre(pris, 22, str(ctx.org_id))
    if libre is None:
        raise erreurs.conflit("Aucune plage d'adresses libre sur ce socle.", code="plages_epuisees")
    return str(libre)


async def plage_d_essai(ctx: Contexte, b: m.Backend, code: str) -> str:
    pris = await _plages_prises(ctx, b)
    pris += [
        ipaddress.ip_network(p.cidr, strict=False)
        for p in await depot_plage_ip.tous(ctx, parent_id=b.id)
    ]
    libre = _premiere_libre(pris, 24, code)
    if libre is None:
        raise erreurs.conflit("Aucune plage d'adresses libre sur ce socle.", code="plages_epuisees")
    return str(libre)


async def exiger_plage_libre(ctx: Contexte, espace_id: str, cidr: str, neuf: bool) -> None:
    """Sur Proxmox, deux réseaux d'un même socle ne peuvent pas se recouvrir, même entre clients :
    le refuser à la demande, avec une plage libre, plutôt qu'au milieu de la création. Ailleurs,
    seuls comptent les réseaux du même Espace : ils partagent son routeur. `neuf` : `cidr` est
    celui de l'Espace lui-même, déjà inscrit ; sinon, un réseau de plus."""
    b = await backend_de_l_espace(ctx, espace_id)
    if b is None or b.type != "proxmox" or ctx.reglages.simuler_socles:
        if neuf:
            return
        pris = await _plages_prises(ctx, b, espaces={espace_id})
    else:
        pris = await _plages_prises(ctx, b, sauf=espace_id if neuf else None)
    voulu = ipaddress.ip_network(cidr, strict=False)
    if not any(voulu.overlaps(r) for r in pris):
        return
    libre = _premiere_libre(pris, max(16, voulu.prefixlen), espace_id)
    raise erreurs.validation(
        "Cette plage d'adresses n'est pas disponible sur ce socle."
        + (f" Essayez {libre}." if libre else ""),
        {"cidr": f"Libre : {libre}" if libre else "Indisponible."},
    )


async def socle_de_l_espace(ctx: Contexte, e: m.EspaceCloud) -> m.EspaceCloud:
    b = await backend_de_l_espace(ctx, e.id) or await depot_backend.trouver(ctx, BACKEND_PAR_DEFAUT)
    if b is None:
        return e
    capacites = await capacites_du_socle(ctx, b)
    return e.model_copy(
        update={
            "backendId": b.id,
            "backendType": b.type,
            "isolation": ISOLATION.get(b.type),
            "capacites": capacites,
        }
    )


def adresses(cidr: str) -> int:
    return ipaddress.ip_network(cidr).num_addresses


async def pilote_espace[P](ctx: Contexte, espace_id: str | None, port: type[P]):
    return pilote(await cible_espace(ctx, espace_id), port)


async def pilote_espace_si[P](ctx: Contexte, espace_id: str | None, port: type[P]):
    """Le pilote de ce port quand le socle de l'Espace le porte, sinon `None` : le module garde
    alors son chemin historique (OpenStack, ou simulé)."""
    from synelia_fournisseurs.registre import PILOTES

    cible = await cible_espace(ctx, espace_id)
    return pilote(cible, port) if (cible.type, port) in PILOTES else None


async def supprimer_serveurs_marques(ctx: Contexte, espace_id: str | None, marque: str) -> None:
    await (await pilote_espace(ctx, espace_id, PiloteVm)).supprimer_marquees(marque)


async def purger_essai_precedent(ctx: Contexte, espace_id: str | None) -> None:
    """À appeler avant de créer un serveur dont aucun identifiant n'est enregistré : supprime
    celui qu'un essai interrompu du même travail aurait laissé."""
    if marque := marque_courante.get():
        await supprimer_serveurs_marques(ctx, espace_id, marque.partition("/")[0])


async def purger_travail(ctx: Contexte, travail: Travail, marque: str) -> None:
    """Supprime les serveurs marqués sur le socle où ce travail crée les siens : celui de son
    Espace, ou de la zone d'hébergement pour ce qui ne vit dans aucun Espace client."""
    ligne = await ctx.session.get(Ressource, travail.cible_id) if travail.cible_id else None
    if espaces := (travail.contexte or {}).get("espacesEssai"):  # exercice de reprise
        for e in espaces:
            await supprimer_serveurs_marques(ctx, e, marque)
        return
    if travail.type == "socle.essai":  # tout l'Espace de l'essai part, pas seulement ses serveurs
        from synelia.modules.admin.essai_socle import purger

        await purger(ctx, travail)
        return
    espace_id = (travail.entree or {}).get("espaceId")
    if ligne is not None and not espace_id:
        espace_id = ligne.id if ligne.type == "espace" else (ligne.donnees or {}).get("espaceId")
    await supprimer_serveurs_marques(ctx, espace_id or ctx.reglages.vps_zone_espace_id, marque)


async def tester_backend(ctx: Contexte, b: m.Backend) -> dict[str, object]:
    """Un appel réel, en lecture, avec la connexion déposée : `424` si l'amont ne répond pas."""
    from synelia_fournisseurs.proxmox import SocleProxmox

    if b.type == "proxmox":
        if ctx.reglages.simuler_socles:
            return {"ok": True, "message": "simulé : aucun Proxmox derrière ce socle"}
        socle = SocleProxmox(config_proxmox(await depot_backend.secrets(ctx, b.id)))
        v = await asyncio.to_thread(socle._api, "GET", "/version")
        dit = await asyncio.to_thread(socle.diagnostic)
        return {"ok": True, "version": (v or {}).get("version"), "message": dit}
    if b.type == "openstack":
        with fabrique.sur(await openstack_du_socle(ctx, b)):
            if fabrique.mode() == "simule":
                return {"ok": True, "message": f"simulé : {len(GABARITS)} gabarits lus"}
            try:
                r = await asyncio.to_thread(fabrique.releve)
            except Exception as exc:
                raise erreurs.amont_indisponible("openstack", str(exc)[:300]) from exc
        message = f"OpenStack : {r['gabarits']} gabarits publics"
        if r["absentes"]:
            message += f". Fonctions absentes de ce socle : {', '.join(r['absentes'])}"
        return {"ok": True, "message": message, "absentes": r["absentes"]}
    raise erreurs.non_porte(f"Aucun pilote pour le type {b.type}.")


async def relever_socle(ctx: Contexte, b: m.Backend) -> dict[str, object]:
    """Teste la connexion et inscrit ce que le socle dit de lui : services absents, capacité."""
    resultat = await tester_backend(ctx, b)
    if (absentes := resultat.pop("absentes", None)) is not None:
        await depot_backend.definir_secrets(ctx, b.id, {"absentes": " ".join(absentes)})
    if b.type == "openstack" and (releve := await capacite_openstack(ctx, b)):
        await depot_backend.modifier(ctx, b.id, releve)
    if (
        b.type == "proxmox"
        and not ctx.reglages.simuler_socles
        and (releve := await capacite_proxmox(ctx, b))
    ):
        # Une capacité déjà saisie n'est jamais écrasée. Le nombre de nœuds, si : il décide de la
        # migration à chaud, et un socle devient une grappe sans que personne le ressaisisse.
        if b.capacite.vcpu:
            del releve["capacite"]
        await depot_backend.modifier(ctx, b.id, releve)
    return resultat


async def _adresses_prises(ctx: Contexte) -> set[str]:
    """Toutes les IP publiques inscrites, **toutes organisations confondues** : sans lever la
    RLS, une organisation ne verrait que les siennes et reprendrait l'adresse d'une autre."""
    async with rls.sans_org(ctx.session):
        lignes = (
            await ctx.session.execute(
                select(Ressource.donnees).where(
                    Ressource.type.in_(("ip_publique", "ip_essai")),
                    Ressource.supprime_le.is_(None),
                )
            )
        ).scalars()
        return {a for d in lignes if (a := (d or {}).get("adresse"))}


async def socle_repond(ctx: Contexte, b: m.Backend) -> bool | None:
    """Le socle répond-il ? `None` quand il n'y a rien à joindre : socle imité, type sans
    pilote, ou Proxmox déclaré sans connexion. Borné à 5 s : la page de statut est publique."""
    if b.type == "openstack":
        with fabrique.sur(await openstack_du_socle(ctx, b)):
            if fabrique.mode() == "simule":
                return None
    elif (
        b.type != "proxmox"
        or ctx.reglages.simuler_socles
        or not (await _secrets_backend(ctx, b)).get("url")
    ):
        return None
    try:
        await asyncio.wait_for(tester_backend(ctx, b), timeout=5)
    except Exception:  # noqa: BLE001 — quelle que soit la cause, le socle ne sert pas
        return False
    return True


async def nova_du_socle(ctx: Contexte, b: m.Backend | None) -> Any:
    """Le Nova de ce socle ; `None` : celui du processus. Synchrone, à appeler dans un fil."""
    from synelia_openstack.compute import ComputeOpenStack, ComputeSimule

    with fabrique.sur(await openstack_du_socle(ctx, b)):
        return fabrique.epingler(fabrique.fournisseur(ComputeSimule, ComputeOpenStack))


async def capacite_openstack(ctx: Contexte, b: m.Backend) -> dict[str, object]:
    """Hôtes et capacité relevés par Nova sur ce socle ; vide pour un socle simulé."""
    c = await asyncio.to_thread((await nova_du_socle(ctx, b)).capacite_plateforme)
    if c is None:
        return {}
    quota = m.Quota(vcpu=c["vcpu"], ramGo=c["ramGo"], stockageTo=c["stockageTo"])
    return {"hosts": c["hosts"], "capacite": quota.model_dump(mode="json")}


async def capacite_proxmox(ctx: Contexte, b: m.Backend) -> dict[str, object]:
    """Capacité du nœud d'accueil, ou de toute la grappe, et de son stockage. Vide si le jeton n'a
    pas le droit de la lire : la connexion reste bonne, la capacité se saisit alors à la main."""
    from synelia_fournisseurs.proxmox import SocleProxmox

    conf = config_proxmox(await depot_backend.secrets(ctx, b.id))
    try:
        c = await asyncio.to_thread(SocleProxmox(conf).capacite)
    except (erreurs.AppError, KeyError, TypeError):
        return {}
    if not (c["vcpu"] and c["ram_go"] and c["stockage_to"]):
        return {}
    quota = m.Quota(vcpu=int(c["vcpu"]), ramGo=int(c["ram_go"]), stockageTo=c["stockage_to"])
    return {"hosts": int(c["noeuds"]), "capacite": quota.model_dump(mode="json")}


async def plage_avec_usage(ctx: Contexte, p: m.PlageIp) -> m.PlageIp:
    """`attribuees` se compte sur les IP publiques réellement réservées, toutes organisations
    confondues, dont l'adresse tombe dans la plage — quel que soit qui l'a allouée (Neutron)."""
    reseau = ipaddress.ip_network(p.cidr)
    n = 0
    for adresse in await _adresses_prises(ctx):
        try:
            n += ipaddress.ip_address(adresse) in reseau
        except ValueError:
            continue
    return p.model_copy(update={"attribuees": n})


async def adresse_libre(ctx: Contexte, espace_id: str) -> str | None:
    """Première adresse libre des plages du socle de l'Espace, au format attendu par les
    pilotes qui n'allouent pas eux-mêmes : `adresse/préfixe@passerelle`. Par convention, la
    première adresse utilisable d'une plage est sa passerelle et n'est jamais attribuée.

    Verrouille la ligne du backend jusqu'au prochain commit : deux réservations simultanées se
    suivent. L'appelant inscrit donc l'adresse (`ip_publique`) puis **valide aussitôt**, avant
    toute opération longue — `reseau.service.reserver_ip` fait les trois."""
    b = await backend_de_l_espace(ctx, espace_id) or await depot_backend.trouver(
        ctx, BACKEND_PAR_DEFAUT
    )
    return await adresse_libre_du_socle(ctx, b) if b else None


async def adresse_libre_du_socle(ctx: Contexte, b: m.Backend) -> str | None:
    # Une écriture sans effet, plutôt que `FOR UPDATE` : elle verrouille aussi sur SQLite.
    await ctx.session.execute(
        update(Ressource).where(Ressource.id == b.id).values(modifie_le=Ressource.modifie_le)
    )
    prises = await _adresses_prises(ctx)
    for p in sorted(await depot_plage_ip.tous(ctx, parent_id=b.id), key=lambda p: p.cidr):
        reseau = ipaddress.ip_network(p.cidr)
        hotes = reseau.hosts()
        passerelle = next(hotes, None)
        for h in hotes:
            if str(h) not in prises:
                return f"{h}/{reseau.prefixlen}@{passerelle}"
    return None
