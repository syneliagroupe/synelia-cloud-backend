"""Projets PaaS en cible `vm` ou `vm_partagee` quand la zone VPS est placée sur Proxmox.

Décision du 2026-12-04 (jvk) : le client choisit, projet par projet, entre l'hôte Docker
partagé de la plateforme (`vm_partagee`, un réseau Docker par projet) et une VM Docker dédiée
(`vm`). Les deux sont des VM clonées du gabarit Linux du socle, que le portail configure par
l'agent invité, sans SSH ni cloud-init. La porte publique est un répartiteur Traefik de la
zone (même pilote que les load balancers clients), qui relit sur le portail une route
`Host()` par service exposé et l'envoie au Traefik de l'hôte, qui la sert au conteneur.

L'entrée sert aussi l'hébergement web (`web_hebergement.vps_pve`) : routes `Host()` en HTTP et
HTTPS (Let's Encrypt), et un port TCP par hébergement pour le SFTP.

Le joker DNS des noms provisoires (`*.cloud.dev01…`) doit pointer sur l'IP publique de ce
répartiteur (`paas_vip` dans les secrets de la zone).

ponytail: deux premiers services lancés au même instant peuvent créer deux hôtes partagés
(ou deux répartiteurs) ; un verrou sur la ligne de la zone quand ce sera observé.
"""

from __future__ import annotations

import hmac
import json
import re
from secrets import token_urlsafe
from typing import Any

from synelia_contract import modeles as m
from synelia_fournisseurs import Gabarit, PiloteHote, PiloteLb, PiloteVm, SpecLb
from synelia_kernel import erreurs
from synelia_kernel.config import reglages
from synelia_kernel.ids import nouvel_id, slug_court
from synelia_kernel.marque import marquer

from synelia.depot import Depot
from synelia.deps.contexte import Contexte

RACINE = "/srv/synelia"
DOMAINE_PROVISOIRE = ".cloud.dev01.ovh.smile.ci"
PORT_SFTP_VM = 2222  # conteneur `atmoz/sftp` des serveurs d'hébergement
GABARIT_PARTAGE = Gabarit("paas-partage", "paas-partage", 4, 8, 80)
PORT_SFTP_MIN, PORT_SFTP_MAX = 49000, 51999  # même plage que `web_hebergement.sftp_dev01`
# Les points d'entrée de Traefik sont statiques : en ajouter un redémarre l'entrée de tous les
# clients. On les ouvre donc par lots.
_LOT_SFTP = 20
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


# Compose v2 s'appelle `docker-compose-v2` chez Ubuntu, `docker-compose` chez Debian 13 (où le
# client est un paquet à part). Le gabarit peut être l'un ou l'autre. Au premier démarrage,
# cloud-init et les mises à jour automatiques tiennent le verrou d'apt : on attend.
INSTALLER_DOCKER = """if ! docker compose version >/dev/null 2>&1; then
  cloud-init status --wait >/dev/null 2>&1 || true
  export DEBIAN_FRONTEND=noninteractive
  for _ in $(seq 60); do apt-get update -q && break; sleep 5; done
  compose="docker-cli docker-compose"
  if apt-cache show docker-compose-v2 >/dev/null 2>&1; then compose=docker-compose-v2; fi
  # Debian laisse les conteneurs ouvrir un milliard de descripteurs : sshd ou MySQL les parcourent
  # un à un et ne répondent plus. Et sans borne, les journaux d'un conteneur remplissent le disque.
  mkdir -p /etc/docker
  [ -e /etc/docker/daemon.json ] || cat >/etc/docker/daemon.json <<'JSON'
{"default-ulimits": {"nofile": {"Name": "nofile", "Soft": 65536, "Hard": 65536}},
 "log-driver": "json-file", "log-opts": {"max-size": "10m", "max-file": "3"}}
JSON
  apt-get -o DPkg::Lock::Timeout=300 install -y -q docker.io $compose
fi
systemctl enable --now docker
"""


def script_hote(compose_traefik: str) -> str:
    return f"""set -eu
{INSTALLER_DOCKER}
mkdir -p {RACINE}/traefik-dynamic {RACINE}/services
cat >{RACINE}/docker-compose.yml <<'{_FIN}'
{compose_traefik}
{_FIN}
cd {RACINE} && docker compose up -d
"""


def _spec_entree(ctx: Contexte, zone: dict[str, str], ports_sftp: int) -> SpecLb:
    r = ctx.reglages
    sftp = range(PORT_SFTP_MIN, PORT_SFTP_MIN + ports_sftp)
    return SpecLb(
        nom="paas",
        ecouteurs=(("http", 80), ("https", 443), *(("tcp", p) for p in sftp)),
        url_config=f"{r.url_publique}{r.prefixe_api}/interne/paas/traefik",
        jeton=zone["paas_jeton"],
        reseau_id=zone.get("reseau_id") or None,
        adresse=zone["paas_vip"],
        etiquettes={"zone": "paas"},
    )


async def assurer_entree(ctx: Contexte) -> dict[str, str]:
    """Le répartiteur Traefik de la zone, créé au premier besoin, sur une adresse publique
    des plages du socle (inscrite comme IP publique plateforme pour ne pas être reprise)."""
    from synelia.cibles import adresse_libre, supprimer_serveurs_marques

    zone = await _zone(ctx)
    if zone.get("paas_lb_vm_id"):
        return zone
    p = await pilote_zone(ctx, PiloteLb)
    if p is None:
        raise erreurs.non_porte("Ce socle ne porte pas de répartiteur pour la zone PaaS.", "lb")
    if ancienne := zone.get("paas_ip_id"):  # une création précédente a échoué ou été coupée
        await supprimer_serveurs_marques(ctx, _zone_id(ctx), ancienne)
    adresse = await adresse_libre(ctx, _zone_id(ctx) or "")
    if adresse is None:
        raise erreurs.conflit(
            "Plus aucune adresse libre dans les plages du socle pour l'entrée PaaS.",
            "plages_epuisees",
        )
    depot_ip = Depot("ip_publique", m.IpPublique, plateforme=True)
    if ancienne:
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
    zone = {**zone, "paas_jeton": jeton}
    await _ecrire_zone(ctx, {"paas_jeton": jeton, "paas_ip_id": ip.id})
    await ctx.session.commit()  # rend le verrou de `adresse_libre` avant la création, longue
    # Marquée par son IP, pas par le travail : l'entrée sert tous les clients, l'échec de celui
    # qui l'a fait naître ne doit pas la supprimer.
    with marquer(ip.id):
        res = await p.creer(_spec_entree(ctx, {**zone, "paas_vip": adresse}, _LOT_SFTP))
    maj = {
        "paas_sftp_ouverts": str(_LOT_SFTP),
        "paas_lb_vm_id": res["lb_vm_id"],
        "paas_lb_ip_privee": res["lb_ip_privee"],
        "paas_vip": res["vip"],
    }
    await _ecrire_zone(ctx, maj)
    await ctx.session.commit()  # connue tout de suite, pas à la fin de l'étape de l'appelant
    return {**zone, **maj}


async def ip_hote(ctx: Contexte, projet: m.Projet) -> str:
    return (await _lire_hote(ctx, projet))["pve_ip_privee"]


async def assurer_hote(ctx: Contexte, projet: m.Projet, compose_traefik: str):
    """(pilote, hote_id, ip privée) de l'hôte Docker du projet, créé et configuré au besoin.
    L'hôte est inscrit avant sa configuration : un échec laisse de quoi le supprimer."""
    from synelia.cibles import purger_essai_precedent
    from synelia.modules.projets.service import besoin_projet, taille_hote

    p = await pilote_zone(ctx, PiloteHote)
    if p is None:
        raise erreurs.non_porte("Ce socle ne porte pas d'hôte Docker piloté par le portail.")
    sec = await _lire_hote(ctx, projet)
    if not sec.get("pve_hote_id"):
        await purger_essai_precedent(ctx, _zone_id(ctx))
        partage = projet.cible == "vm_partagee"
        gabarit = (
            GABARIT_PARTAGE
            if partage
            else Gabarit("paas", "paas", *await besoin_projet(ctx, projet))
        )
        h = await p.creer(
            "paas-partage" if partage else f"vm-projet-{slug_court(projet.id)}",
            gabarit,
            (await _zone(ctx)).get("reseau_id") or None,
            {"zone": "paas"} if partage else {"org": ctx.org_id, "projet": projet.id},
        )
        sec = {
            "pve_hote_id": h["hote_id"],
            "pve_ip_privee": h["ip_privee"],
            **taille_hote(gabarit.vcpu, gabarit.ram_go, gabarit.disque_go),
        }
        await _ecrire_hote(ctx, projet, sec)
        await ctx.session.commit()  # la configuration est longue : l'hôte doit lui survivre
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
    commande: str = "docker compose up -d",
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
cd {racine} && {commande}
""",
    )
    if hote_public:
        await publier_route(ctx, service_id, hote_public, ip)


async def executer(ctx: Contexte, projet: m.Projet, script: str, **options: Any) -> str | None:
    """Une commande sur l'hôte du projet ; `None` s'il n'a jamais été créé."""
    sec = await _lire_hote(ctx, projet)
    p = await pilote_zone(ctx, PiloteHote)
    if p is None or not sec.get("pve_hote_id"):
        return None
    return await p.executer(sec["pve_hote_id"], script, **options)


async def publier_route(ctx: Contexte, route_id: str, hote: str, ip: str) -> None:
    """`hote` finit dans une règle Traefik de l'entrée partagée entre organisations : jamais
    autre chose qu'un nom DNS, et jamais celui d'une route déjà servie pour un autre."""
    hote = hote.lower()
    if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?", hote) or ".." in hote:
        raise erreurs.conflit(f"Nom d'hôte invalide : « {hote} ».", code="hote_invalide")
    cle = f"paas_route_{route_id}"
    await _ecrire_zone(ctx, {})  # verrou : un même nom ne se prend pas deux fois
    for k, v in (await _zone(ctx)).items():
        if not v or k == cle or not k.startswith("paas_route_"):
            continue
        # Même serveur : un site installé sur le domaine de son hébergement, servi deux fois.
        if v.split(" ")[0] == hote and v != f"{hote} {ip}":
            raise erreurs.conflit(f"« {hote} » est déjà servi.", code="hote_deja_route")
    await _ecrire_zone(ctx, {cle: f"{hote} {ip}"})


async def retirer_route(ctx: Contexte, service_id: str) -> None:
    await _ecrire_zone(ctx, {f"paas_route_{service_id}": ""})


async def ouvrir_sftp(ctx: Contexte, hebergement_id: str, ip: str) -> tuple[str, int]:
    """(hôte public, port) du SFTP d'un hébergement : un port TCP de l'entrée lui est réservé."""
    zone = await assurer_entree(ctx)
    await _ecrire_zone(ctx, {})  # verrou : deux hébergements ne prennent pas le même port
    zone = {**zone, **await _zone(ctx)}
    cle = f"sftp_route_{hebergement_id}"
    if zone.get(cle):
        port = int(zone[cle].split(" ")[0])
    else:
        pris = {int(v.split(" ")[0]) for k, v in zone.items() if k.startswith("sftp_route_") and v}
        libres = (p for p in range(PORT_SFTP_MIN, PORT_SFTP_MAX + 1) if p not in pris)
        port = next(libres, 0)
        if not port:
            raise erreurs.conflit("Plus aucun port SFTP libre.", code="ports_epuises")
    ouverts = int(zone.get("paas_sftp_ouverts") or 0)
    if port >= PORT_SFTP_MIN + ouverts:
        ouverts = (port - PORT_SFTP_MIN) // _LOT_SFTP * _LOT_SFTP + _LOT_SFTP
        p = await pilote_zone(ctx, PiloteLb)
        await p.ecouteurs({"lb_vm_id": zone["paas_lb_vm_id"]}, _spec_entree(ctx, zone, ouverts))
    await _ecrire_zone(ctx, {cle: f"{port} {ip}", "paas_sftp_ouverts": str(ouverts)})
    return zone["paas_vip"], port


async def fermer_hebergement(ctx: Contexte, hebergement_id: str, *, sftp_seul: bool = False):
    """Retire de l'entrée le SFTP d'un hébergement et, sauf `sftp_seul`, toutes ses routes."""
    maj = {f"sftp_route_{hebergement_id}": ""}
    if not sftp_seul:
        prefixe = f"paas_route_{hebergement_id}_"
        maj |= {k: "" for k in await _zone(ctx) if k.startswith(prefixe)}
    await _ecrire_zone(ctx, maj)


async def adresse_entree(ctx: Contexte) -> str | None:
    return ((await _zone(ctx)).get("paas_vip") or "").partition("/")[0] or None


async def poser_certificat(
    ctx: Contexte, certificat_id: str, noms: list[str], chaine: str, cle: str
) -> None:
    """Certificat émis par `web_ssl` : l'entrée le lit à sa prochaine relecture (5 s) et le sert
    à la place de celui qu'elle demande elle-même."""
    valeur = json.dumps({"noms": noms, "chaine": chaine, "cle": cle})
    await _ecrire_zone(ctx, {f"paas_cert_{certificat_id}": valeur})


async def retirer_certificat(ctx: Contexte, certificat_id: str) -> None:
    await _ecrire_zone(ctx, {f"paas_cert_{certificat_id}": ""})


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
    tcp: dict[str, Any] = {"routers": {}, "services": {}}
    certificats = [json.loads(v) for k, v in zone.items() if k.startswith("paas_cert_") and v]
    poses = {n for c in certificats for n in c["noms"]}
    for cle, valeur in zone.items():
        if cle.startswith("sftp_route_") and valeur:
            port, ip = valeur.split(" ", 1)
            nom = f"sftp-{port}"
            tcp["routers"][nom] = {
                "entryPoints": [f"tcp-{port}"],
                "rule": "HostSNI(`*`)",
                "service": nom,
            }
            tcp["services"][nom] = {
                "loadBalancer": {"servers": [{"address": f"{ip}:{PORT_SFTP_VM}"}]}
            }
        if not cle.startswith("paas_route_") or " " not in (valeur or ""):
            continue
        nom = cle.removeprefix("paas_route_")
        hote, ip = valeur.split(" ", 1)
        routers[nom] = {"entryPoints": ["tcp-80"], "rule": f"Host(`{hote}`)", "service": nom}
        services[nom] = {"loadBalancer": {"servers": [{"url": f"http://{ip}:80"}]}}
        # Les noms provisoires ont leur TLS au vhost joker de dev01 ; un nom client a le sien
        # ici. Une entrée d'avant le HTTPS n'a pas ce point d'entrée tant qu'on ne l'a pas relue.
        if zone.get("paas_sftp_ouverts") and not hote.endswith(DOMAINE_PROVISOIRE):
            routers[f"{nom}-tls"] = {
                **routers[nom],
                "entryPoints": ["tcp-443"],
                "tls": {}
                if hote in poses or f"*.{hote.partition('.')[2]}" in poses
                else {"certResolver": "le"},
            }
    conf: dict[str, Any] = {}
    if routers:
        # Défis HTTP des certificats que le portail commande : c'est lui qui répond.
        r = reglages()
        routers["acme"] = {
            "entryPoints": ["tcp-80"],
            "rule": "PathPrefix(`/.well-known/acme-challenge/`)",
            "priority": 100_000,
            "middlewares": ["acme"],
            "service": "acme",
        }
        services["acme"] = {
            "loadBalancer": {"servers": [{"url": r.url_publique}], "passHostHeader": False}
        }
        reecriture = {
            "regex": "^/.well-known/acme-challenge/",
            "replacement": f"{r.prefixe_api}/interne/acme/",
        }
        conf["http"] = {
            "routers": routers,
            "services": services,
            "middlewares": {"acme": {"replacePathRegex": reecriture}},
        }
    if certificats:
        conf["tls"] = {
            "certificates": [{"certFile": c["chaine"], "keyFile": c["cle"]} for c in certificats]
        }
    if tcp["routers"]:
        conf["tcp"] = tcp
    return conf
