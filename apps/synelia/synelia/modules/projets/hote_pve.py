"""Projets PaaS en cible `vm` ou `vm_partagee` quand la zone VPS est placée sur Proxmox.

Décision du 2026-12-04 (jvk) : le client choisit, projet par projet, entre l'hôte Docker
partagé de la plateforme (`vm_partagee`, un réseau Docker par projet) et une VM Docker dédiée
(`vm`). Les deux sont des VM clonées du gabarit Linux du socle, que le portail configure par
l'agent invité, sans SSH ni cloud-init. La porte publique est un répartiteur Traefik de la
zone (même pilote que les load balancers clients), qui relit sur le portail une route
`Host()` par service exposé et l'envoie au Traefik de l'hôte, qui la sert au conteneur.

Le joker DNS des noms provisoires (`*.cloud.dev01…`) doit pointer sur l'IP publique de ce
répartiteur (`paas_vip` dans les secrets de la zone).

ponytail: deux premiers services lancés au même instant peuvent créer deux hôtes partagés
(ou deux répartiteurs) ; un verrou sur la ligne de la zone quand ce sera observé.
"""

from __future__ import annotations

import hmac
from secrets import token_urlsafe
from typing import Any

from synelia_contract import modeles as m
from synelia_fournisseurs import Gabarit, PiloteHote, PiloteLb, PiloteVm, SpecLb
from synelia_kernel import erreurs
from synelia_kernel.ids import nouvel_id, slug_court

from synelia.depot import Depot
from synelia.deps.contexte import Contexte

RACINE = "/srv/synelia"
GABARIT_DEDIE = Gabarit("paas", "paas", 1, 2, 20)
GABARIT_PARTAGE = Gabarit("paas-partage", "paas-partage", 4, 8, 80)
_FIN = "SYNELIA_FIN"  # délimiteur des heredocs : jamais seul sur une ligne de YAML généré


def _zone_id(ctx: Contexte) -> str | None:
    return ctx.reglages.vps_zone_espace_id


async def pilote_zone[P](ctx: Contexte, port: type[P]) -> Any:
    """Le pilote du socle de la zone VPS pour ce port, ou `None` quand la zone n'est pas sur
    un socle qui le porte (OpenStack : chemin Nova + SSH de `service.py`)."""
    from synelia.cibles import pilote_espace_si

    zid = _zone_id(ctx)
    return await pilote_espace_si(ctx, zid, port) if zid else None


async def partage_disponible(ctx: Contexte) -> bool:
    """L'hôte Docker partagé existe quand la zone est sur Proxmox ; en simulation, le chemin
    simulé des VM de projet le joue. Sur le lab OpenStack réel, pas encore."""
    from synelia.cibles import pilote_espace

    if await pilote_zone(ctx, PiloteHote) is not None:
        return True
    return not (await pilote_espace(ctx, _zone_id(ctx), PiloteVm)).est_reel


async def _zone(ctx: Contexte) -> dict[str, str]:
    from synelia.modules.web_hebergement.service import zone_vps_secrets

    return await zone_vps_secrets(ctx)


async def _ecrire_zone(ctx: Contexte, maj: dict[str, str]) -> None:
    from synelia.modules.espaces.service import depot_plateforme

    await depot_plateforme.definir_secrets(ctx, _zone_id(ctx) or "", maj)


def reseau_projet(projet: m.Projet) -> str:
    """Le réseau Docker des services d'un projet : propre au projet sur l'hôte partagé, pour
    qu'aucun conteneur ne joigne celui d'un autre client ; `synelia` sur une VM dédiée."""
    return f"projet-{slug_court(projet.id)}" if projet.cible == "vm_partagee" else "synelia"


# ── le porteur des secrets de l'hôte : le projet (dédié) ou la zone (partagé) ──
async def _lire_hote(ctx: Contexte, projet: m.Projet) -> dict[str, str]:
    from synelia.modules.projets.service import depot_projet

    if projet.cible == "vm_partagee":
        z = await _zone(ctx)
        return {k.removeprefix("partage_"): v for k, v in z.items() if k.startswith("partage_")}
    return await depot_projet.secrets(ctx, projet.id)


async def _ecrire_hote(ctx: Contexte, projet: m.Projet, maj: dict[str, str]) -> None:
    from synelia.modules.projets.service import depot_projet

    if projet.cible == "vm_partagee":
        await _ecrire_zone(ctx, {f"partage_{k}": v for k, v in maj.items()})
    else:
        await depot_projet.definir_secrets(ctx, projet.id, maj)


def script_hote(compose_traefik: str) -> str:
    return f"""set -eu
if ! command -v docker >/dev/null; then
  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker.io docker-compose-v2
fi
systemctl enable --now docker
mkdir -p {RACINE}/traefik-dynamic {RACINE}/services
cat >{RACINE}/docker-compose.yml <<'{_FIN}'
{compose_traefik}
{_FIN}
cd {RACINE} && docker compose up -d
"""


async def assurer_entree(ctx: Contexte) -> dict[str, str]:
    """Le répartiteur Traefik de la zone, créé au premier besoin, sur une adresse publique
    des plages du socle (inscrite comme IP publique plateforme pour ne pas être reprise)."""
    from synelia.cibles import adresse_libre

    zone = await _zone(ctx)
    if zone.get("paas_lb_vm_id"):
        return zone
    p = await pilote_zone(ctx, PiloteLb)
    if p is None:
        raise erreurs.non_porte("Ce socle ne porte pas de répartiteur pour la zone PaaS.", "lb")
    adresse = await adresse_libre(ctx, _zone_id(ctx) or "")
    if adresse is None:
        raise erreurs.conflit(
            "Plus aucune adresse libre dans les plages du socle pour l'entrée PaaS.",
            "plages_epuisees",
        )
    depot_ip = Depot("ip_publique", m.IpPublique, plateforme=True)
    if ancienne := zone.get("paas_ip_id"):  # une création précédente a échoué
        if await depot_ip.trouver(ctx, ancienne) is not None:
            await depot_ip.supprimer(ctx, ancienne)
    ip = m.IpPublique(
        id=nouvel_id(),
        espaceId=_zone_id(ctx) or "",
        adresse=adresse.partition("/")[0],
        attachedLabel="Entrée PaaS",
    )
    await depot_ip.creer(ctx, ip, secrets={"ip_flottante_id": adresse})
    jeton = token_urlsafe(32)
    await _ecrire_zone(ctx, {"paas_jeton": jeton, "paas_ip_id": ip.id})
    await ctx.session.commit()  # rend le verrou de `adresse_libre` avant la création, longue
    r = ctx.reglages
    res = await p.creer(
        SpecLb(
            nom="paas",
            ecouteurs=(("http", 80),),
            url_config=f"{r.url_publique}{r.prefixe_api}/interne/paas/traefik",
            jeton=jeton,
            reseau_id=zone.get("reseau_id") or None,
            adresse=adresse,
            etiquettes={"zone": "paas"},
        )
    )
    maj = {
        "paas_lb_vm_id": res["lb_vm_id"],
        "paas_lb_ip_privee": res["lb_ip_privee"],
        "paas_vip": res["vip"],
    }
    await _ecrire_zone(ctx, maj)
    return {**zone, **maj}


async def assurer_hote(ctx: Contexte, projet: m.Projet, compose_traefik: str):
    """(pilote, hote_id, ip privée) de l'hôte Docker du projet, créé et configuré au besoin.
    L'hôte est inscrit avant sa configuration : un échec laisse de quoi le supprimer."""
    p = await pilote_zone(ctx, PiloteHote)
    if p is None:
        raise erreurs.non_porte("Ce socle ne porte pas d'hôte Docker piloté par le portail.")
    sec = await _lire_hote(ctx, projet)
    if not sec.get("pve_hote_id"):
        partage = projet.cible == "vm_partagee"
        h = await p.creer(
            "paas-partage" if partage else f"vm-projet-{slug_court(projet.id)}",
            GABARIT_PARTAGE if partage else GABARIT_DEDIE,
            (await _zone(ctx)).get("reseau_id") or None,
            {"zone": "paas"} if partage else {"org": ctx.org_id, "projet": projet.id},
        )
        sec = {"pve_hote_id": h["hote_id"], "pve_ip_privee": h["ip_privee"]}
        await _ecrire_hote(ctx, projet, sec)
    if not sec.get("pve_pret"):
        await p.executer(sec["pve_hote_id"], script_hote(compose_traefik))
        entree = await assurer_entree(ctx)
        await p.ouvrir(sec["pve_hote_id"], entree["paas_lb_ip_privee"], 80)
        await _ecrire_hote(ctx, projet, {"pve_pret": "1"})
    return p, sec["pve_hote_id"], sec["pve_ip_privee"]


async def installer_service(
    ctx: Contexte,
    projet: m.Projet,
    compose_traefik: str,
    racine: str,
    compose: str,
    routage: tuple[str, str] | None,
    service_id: str,
    hote_public: str | None,
) -> None:
    p, hote_id, ip = await assurer_hote(ctx, projet, compose_traefik)
    reseau = reseau_projet(projet)
    fichier_route = f"cat >{routage[0]} <<'{_FIN}'\n{routage[1]}\n{_FIN}\n" if routage else ""
    await p.executer(
        hote_id,
        f"""set -eu
mkdir -p {racine}
cat >{racine}/docker-compose.yml <<'{_FIN}'
{compose}
{_FIN}
{fichier_route}docker network create {reseau} >/dev/null 2>&1 || true
docker network connect {reseau} "$(cd {RACINE} && docker compose ps -q traefik)" 2>/dev/null || true
cd {racine} && docker compose up -d
""",
    )
    if hote_public:
        await _ecrire_zone(ctx, {f"paas_route_{service_id}": f"{hote_public} {ip}"})


async def executer(ctx: Contexte, projet: m.Projet, script: str) -> str | None:
    """Une commande sur l'hôte du projet ; `None` s'il n'a jamais été créé."""
    sec = await _lire_hote(ctx, projet)
    p = await pilote_zone(ctx, PiloteHote)
    if p is None or not sec.get("pve_hote_id"):
        return None
    return await p.executer(sec["pve_hote_id"], script)


async def retirer_route(ctx: Contexte, service_id: str) -> None:
    await _ecrire_zone(ctx, {f"paas_route_{service_id}": ""})


async def supprimer_hote_projet(ctx: Contexte, projet: m.Projet) -> None:
    """VM dédiée : supprimée. Hôte partagé : seul le réseau Docker du projet part."""
    if projet.cible == "vm_partagee":
        await executer(ctx, projet, f"docker network rm {reseau_projet(projet)} || true")
        return
    sec = await _lire_hote(ctx, projet)
    p = await pilote_zone(ctx, PiloteHote)
    if p is not None and sec.get("pve_hote_id"):
        await p.supprimer(sec["pve_hote_id"])
        await _ecrire_hote(ctx, projet, {"pve_hote_id": "", "pve_ip_privee": "", "pve_pret": ""})


async def configuration_traefik(ctx: Contexte, autorisation: str | None) -> dict[str, Any]:
    """Lue toutes les 5 s par le répartiteur de la zone : une route `Host()` par service
    exposé, vers le Traefik de son hôte. Jeton comparé en temps constant."""
    zone = await _zone(ctx)
    jeton = zone.get("paas_jeton") or ""
    recu = (autorisation or "").removeprefix("Bearer ")
    if not jeton or not hmac.compare_digest(recu.encode(), jeton.encode()):
        raise erreurs.non_authentifie("Jeton de répartiteur invalide.")
    routers: dict[str, Any] = {}
    services: dict[str, Any] = {}
    for cle, valeur in zone.items():
        if not cle.startswith("paas_route_") or " " not in (valeur or ""):
            continue
        nom = cle.removeprefix("paas_route_")
        hote, ip = valeur.split(" ", 1)
        routers[nom] = {"entryPoints": ["tcp-80"], "rule": f"Host(`{hote}`)", "service": nom}
        services[nom] = {"loadBalancer": {"servers": [{"url": f"http://{ip}:80"}]}}
    return {"http": {"routers": routers, "services": services}} if routers else {}
