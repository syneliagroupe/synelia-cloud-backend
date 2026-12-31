"""Projets applicatifs : projets, services, domaines, routage et zone applicative."""

from __future__ import annotations

import asyncio
import json
import math
import re
import shlex
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db.modeles import Ressource, Travail
from synelia_db.rls import sans_org
from synelia_fournisseurs import PiloteHote
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id, slug_court
from synelia_openstack import fournisseur
from synelia_openstack.compute import ComputeOpenStack, ComputeSimule
from synelia_openstack.identite import IdentiteOpenStack, IdentiteSimule
from synelia_openstack.k8s_workload import ETIQUETTE_ORG, ETIQUETTE_RESSOURCE
from synelia_openstack.k8s_workload import obtenir as k8s
from synelia_openstack.network import NetworkOpenStack, NetworkSimule
from synelia_openstack.ssh import SshReel, SshSimule

from synelia import cron
from synelia.cibles import purger_essai_precedent
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.projets import entree_dev01, hote_pve
from synelia.modules.projets.installation import PORTS as MOTEUR_PORT
from synelia.modules.projets.installation import VERSIONS, Recette
from synelia.modules.web_hebergement import service as web_heb
from synelia.travaux import Executeur, executeur

depot_projet = Depot(
    "projet",
    m.Projet,
    libelle="Projet applicatif",
    champ_nom="nom",
    champs_recherche=("nom", "description"),
)
depot_service = Depot(
    "projet_service",
    m.ServiceProjet,
    libelle="Service de projet",
    champ_nom="nom",
    champs_recherche=("nom",),
)
depot_domaine = Depot(
    "domaine_applicatif",
    m.DomaineApplicatif,
    libelle="Domaine applicatif",
    champ_nom="hote",
    champs_recherche=("hote", "chemin"),
)

# L'environnement de déploiement d'un service (protection, historique), créé à son premier
# déploiement : un service en a un et un seul, `parent_id` = le service.
depot_env = Depot("environnement", m.Environnement)

ZONE = "apps.synelia.cloud"
INGRESS = [
    m.Ingres(site="ABJ", ip="196.201.103.10", ipv6="2c0f:f4c0:1000::10"),
    m.Ingres(site="GBM", ip="197.243.40.10", ipv6="2c0f:f4c1:1000::10"),
]


# ─── Cible « VM + Docker, un seul nœud » ───────────────────────────────────────
#
# Alternative à la cible `k8s` (par défaut) : un projet en cible `vm` obtient sa propre VM
# Nova dédiée (une seule, jamais partagée avec un autre projet), sur laquelle chacun de ses
# services devient un service Docker Compose de plus — le motif déjà prouvé réel pour les
# « Applications » de `web_hebergement` (plusieurs sites Docker Compose sur une même VM
# d'hébergement, ajoutés après coup par SSH, routés par un Traefik en provider fichier et une
# règle L7 de plus sur le load balancer Octavia partagé). On réutilise cette infrastructure
# telle quelle plutôt que d'en construire une deuxième en parallèle :
#
# - même zone VPS partagée (`web_heb.zone_vps_secrets` : réseau + LB Octavia de
#   `SYNELIA_VPS_ZONE_ESPACE_ID`/`SYNELIA_VPS_ZONE_ORG_ID`) — le trafic HTTP d'un service de
#   projet en cible `vm` est, comme celui d'un hébergement Web Cloud, du L7 routé par Host()
#   sur le même LB public partagé ; rien ne les distingue au niveau réseau, pas de raison de
#   les isoler sur un second LB ;
# - même clé SSH de zone (`web_heb.assurer_cle_ssh_zone`) pour l'accès de gestion backend ;
# - même gabarit Nova que l'hébergement (`web_heb.gabarit_pour_palier` : ce lab ne possède que
#   deux gabarits réels, `k8s.worker`/`k8s.master`, aucun dédié à cet usage) ;
# - même convention de domaine que `Hebergement.domaineProvisoire`
#   (`*.cloud.dev01.ovh.smile.ci`) : c'est la seule zone réellement résolue et proxyfiée dans
#   ce lab, en inventer une autre la rendrait injoignable pour de vrai.
#
# Docker Swarm (multi-nœuds) est une option future explicitement hors de ce périmètre : rien
# ici ne suppose qu'une VM de projet est seule dans son réseau `synelia` (`external: true` sur
# chaque stack de service, jamais recréé) ni qu'un projet ne peut avoir qu'une seule VM — un
# futur mode `vm_swarm` pourrait réutiliser `_assurer_vm_projet`/`_installer_service_vm` en les
# rendant multi-VM, sans réécrire cette partie.

RACINE_DOCKER_VM_PROJET = "/srv/synelia"
CIBLES_DOCKER = ("vm", "vm_partagee")  # dédiée ou hôte partagé : mêmes services Compose
GABARIT_PALIER_VM_PROJET = "starter"  # 1 vCPU / 2 Go — tient sur le lab quand le parc est saturé


def amont_compute() -> ComputeSimule:
    return fournisseur(ComputeSimule, ComputeOpenStack)


def amont_network() -> NetworkSimule:
    return fournisseur(NetworkSimule, NetworkOpenStack)


def amont_identite() -> IdentiteSimule:
    return fournisseur(IdentiteSimule, IdentiteOpenStack)


def amont_ssh() -> SshSimule:
    return fournisseur(SshSimule, SshReel)


RAM_MINI_GO = 2  # VM dédiée d'un projet, et toutes celles d'avant `hote_ram_go`


async def besoin_projet(ctx: Contexte, projet: m.Projet) -> tuple[int, int, int]:
    """(vCPU, Go de mémoire, Go de disque) de la VM dédiée : ce que ses services demandent, plus
    la part du système et des images."""
    r = [x.ressources for x in await depot_service.tous(ctx, parent_id=projet.id)]
    return (
        max(1, math.ceil(sum(x.cpu for x in r))),
        max(RAM_MINI_GO, math.ceil(sum(x.ramMo for x in r) / 1024 + 0.5)),
        max(20, 15 + sum(x.diskGo for x in r)),
    )


async def machine_projet(ctx: Contexte, projet: m.Projet) -> tuple[int, int, int] | None:
    """Taille facturée de la VM dédiée : celle de sa création ; `None` tant qu'elle n'existe pas."""
    if projet.cible != "vm":
        return None
    sec = await depot_projet.secrets(ctx, projet.id)
    if not (sec.get("vm_serveur_id") or sec.get("pve_hote_id")):
        return None
    # Les VM d'avant ces deux tailles : ce que leurs services demandent.
    vcpu, _, disque = await besoin_projet(ctx, projet)
    return (
        int(sec.get("hote_vcpu") or vcpu),
        int(sec.get("hote_ram_go") or RAM_MINI_GO),
        int(sec.get("hote_disque_go") or disque),
    )


def taille_hote(vcpu: int, ram_go: int, disque_go: int) -> dict[str, str]:
    return {
        "hote_vcpu": str(vcpu),
        "hote_ram_go": str(ram_go),
        "hote_disque_go": str(disque_go),
    }


async def exiger_place(ctx: Contexte, projet: m.Projet, ajout: m.Ressources) -> None:
    """Une VM dédiée naît à la taille de ses premiers services et ne grandit pas ensuite."""
    if projet.cible != "vm":
        return
    sec = await depot_projet.secrets(ctx, projet.id)
    if not (sec.get("vm_serveur_id") or sec.get("pve_hote_id")):
        return
    ram = int(sec.get("hote_ram_go") or RAM_MINI_GO)
    pris = sum(x.ressources.ramMo for x in await depot_service.tous(ctx, parent_id=projet.id))
    if pris + ajout.ramMo + 512 > ram * 1024:
        raise erreurs.conflit(
            f"La VM de ce projet a {ram} Go de mémoire, dont {pris / 1024:.1f} Go déjà réservés : "
            "installez ce modèle dans un nouveau projet, sa VM sera créée à la bonne taille.",
            code="vm_trop_petite",
        )


def gabarit_vm_projet(cpu: int, ram_go: int) -> str:
    """Le plus petit gabarit Nova qui convient ; à la taille minimale, celui de toujours."""
    if (cpu, ram_go) <= (1, RAM_MINI_GO):
        return web_heb.gabarit_pour_palier(GABARIT_PALIER_VM_PROJET)
    possibles = [g for g in amont_compute().gabarits() if g["vcpu"] >= cpu and g["ramGo"] >= ram_go]
    if not possibles:
        raise erreurs.conflit(
            f"Aucun gabarit de cette plateforme n'offre {cpu} vCPU et {ram_go} Go de mémoire.",
            code="gabarit_absent",
        )
    return str(min(possibles, key=lambda g: (g["ramGo"], g["vcpu"], -g["diskGo"]))["id"])


def nom_vm_projet(projet: m.Projet) -> str:
    return f"vm-projet-{slug_court(projet.id)}"


def nom_conteneur_service_vm(service_id: str) -> str:
    """Nom du conteneur applicatif d'un service sur sa VM de projet — jamais en collision
    avec un autre service de la même VM (`slug_court`, même garantie que
    `web_hebergement._slug_site`)."""
    return f"svc-{slug_court(service_id)}"


def depot_images(service_id: str) -> str:
    """Les images construites pour ce service, locales à l'hôte. Préfixe `localhost/` : une
    image absente échoue au lieu d'être cherchée sur Docker Hub."""
    return f"localhost/synelia/{nom_conteneur_service_vm(service_id)}"


def commande_retirer_images(service_id: str, garder: int = 0) -> str:
    """Par étiquette, jamais par identifiant : deux clients qui construisent le même dépôt
    partagent l'image, pas l'étiquette. La plus récente d'abord ; celle en service résiste."""
    return (
        f"docker images --format '{{{{.Repository}}}}:{{{{.Tag}}}}' {depot_images(service_id)}"
        f" | tail -n +{garder + 1} | xargs -r docker rmi >/dev/null 2>&1 || true"
    )


def dossier_service_vm(service_id: str) -> str:
    return f"{RACINE_DOCKER_VM_PROJET}/services/{service_id}"


def domaine_service_vm(service_id: str) -> str:
    """Même convention réellement résolue/proxyfiée dans ce lab que
    `Hebergement.domaineProvisoire` (`web_hebergement.construire_hebergement`)."""
    return f"svc-{slug_court(service_id)}.cloud.dev01.ovh.smile.ci"


def expose_http_vm(service: m.ServiceProjet) -> bool:
    """Un service `base` reste interne au réseau Docker `synelia` de sa VM — comme un
    service `base` en cible k8s ne reçoit jamais d'Ingress, seulement un `ClusterIP` : pas de
    route Traefik ni de règle L7 publique pour lui, seulement pour les autres types."""
    return service.type != "base"


COMPOSE_TRAEFIK_VM = f"""services:
  traefik:
    image: traefik:v3.5
    restart: unless-stopped
    command:
      - --providers.file.directory=/etc/traefik/dynamic
      - --providers.file.watch=true
      - --entrypoints.web.address=:80
    ports:
      - "80:80"
    volumes:
      - {RACINE_DOCKER_VM_PROJET}/traefik-dynamic:/etc/traefik/dynamic:ro
    networks:
      - synelia

networks:
  synelia:
    name: synelia
"""


def construire_cloud_init_vm_projet(cle_publique: str | None) -> str:
    """`#cloud-config` d'une VM de projet en cible `vm` : Docker + Traefik (provider fichier —
    même bug de compatibilité API Docker déjà rencontré et évité pour `web_hebergement`, cf.
    son `construire_cloud_init`), sans aucun service par défaut. Chaque service du projet est
    ajouté après coup par SSH (`_installer_service_vm`), exactement comme
    `web_hebergement.ExecuteurSiteInstaller` installe une application supplémentaire sur une VM
    d'hébergement déjà en service."""
    acces_ssh = (
        f"disable_root: false\nssh_authorized_keys:\n  - {cle_publique}\n" if cle_publique else ""
    )
    return (
        "#cloud-config\n"
        "package_update: true\n"
        f"{acces_ssh}"
        "packages:\n"
        "  - docker.io\n"
        "  - docker-compose-v2\n"
        "write_files:\n"
        f"  - path: {RACINE_DOCKER_VM_PROJET}/docker-compose.yml\n"
        "    content: |\n" + web_heb.indenter(COMPOSE_TRAEFIK_VM, 6) + "\n"
        f"{web_heb.DROP_IN_CONTAINERD}"
        "runcmd:\n"
        "  - systemctl daemon-reload\n"
        "  - systemctl enable --now docker\n"
        f"  - [sh, -c, 'cd {RACINE_DOCKER_VM_PROJET} && docker compose up -d']\n"
    )


def _yaml(valeur: str) -> str:
    """Un scalaire Compose sûr. L'image et les variables viennent du client : non citées, un
    saut de ligne y ajouterait des clés (`privileged`, `volumes`) ou fermerait le heredoc du
    script lancé en root, y compris sur l'hôte Docker partagé entre organisations. `$` est
    doublé, sinon Compose l'interpole avec l'environnement de l'hôte."""
    return json.dumps(valeur, ensure_ascii=False).replace("$", "$$")


def construire_service_stack_vm(
    service: m.ServiceProjet,
    image: str,
    env: dict[str, str],
    port: int,
    hote: str | None,
    reseau: str = "synelia",
    recette: Recette | None = None,
) -> tuple[str, str | None]:
    """`docker-compose.yml` (+ route Traefik si `hote`) pour un service de plus sur une VM de
    projet déjà en service — même patron que `web_hebergement.construire_site_stack`. Les
    volumes viennent de la `recette` d'un modèle ou d'une base ; un autre conteneur n'en a pas.
    Une tâche planifiée ne redémarre pas d'elle-même : `commande_pose` lui donne son horaire.

    La mémoire est plafonnée ; le CPU est une part relative : un plafond supérieur aux cœurs de
    l'hôte ferait refuser le conteneur par Docker."""
    nom = nom_conteneur_service_vm(service.id)
    recette = recette or Recette()
    lignes_env = "\n".join(f"      - {_yaml(f'{k}={v}')}" for k, v in env.items())
    entree = f"    entrypoint: [{', '.join(map(_yaml, recette.lancement))}]\n"
    montages = "".join(f"      - v{i}:{c}\n" for i, c in enumerate(recette.volumes))
    volumes = "".join(f"  v{i}:\n    name: {nom}-v{i}\n" for i in range(len(recette.volumes)))
    compose = f"""services:
  {nom}:
    container_name: {nom}
    image: {_yaml(image)}
    restart: {'"no"' if service.type == "cron" else "unless-stopped"}
    mem_limit: {service.ressources.ramMo}m
    cpu_shares: {min(max(2, int(service.ressources.cpu * 1024)), 262144)}
{entree if recette.lancement else ""}{"    volumes:\n" + montages if montages else ""}\
{"    environment:\n" + lignes_env if env else ""}
    networks:
      - {reseau}

networks:
  {reseau}:
    external: true
    name: {reseau}
{"volumes:\n" + volumes if volumes else ""}"""
    if not hote:
        return compose, None
    # Le TLS se termine à l'entrée publique : sans l'en-tête, une application se croit en HTTP et
    # donne des liens que le navigateur bloque.
    routage = f"""http:
  routers:
    {nom}:
      rule: "Host(`{hote}`)"
      entryPoints:
        - web
      middlewares:
        - {nom}-https
      service: {nom}
  middlewares:
    {nom}-https:
      headers:
        customRequestHeaders:
          X-Forwarded-Proto: https
  services:
    {nom}:
      loadBalancer:
        servers:
          - url: "http://{nom}:{port}"
"""
    return compose, routage


def horaire(service: m.ServiceProjet) -> str | None:
    if service.type != "cron" or not service.cron or not service.cron.expression:
        return None
    return cron.normaliser(service.cron.expression)


def fichier_cron(service_id: str) -> str:
    return f"/etc/cron.d/synelia-{service_id}"


def commande_pose(service: m.ServiceProjet) -> str:
    (
        """Met la pile en service, depuis son dossier. Une tâche planifiée est créée sans démarrer,
    puis relancée par le `cron` de l'hôte : `docker start` ne fait rien si l'exécution d'avant
    dure encore, et garde les journaux de toutes."""
        ""
    )
    fichier = fichier_cron(service.id)
    quand = horaire(service)
    if not quand:
        return f"rm -f {fichier}; docker compose up -d"
    ligne = f"{quand} root docker start"
    return (
        "docker compose up --no-start && "
        "{ command -v cron >/dev/null || "
        "{ apt-get update -qq && apt-get install -y -qq cron; } >/dev/null; } && "
        f"printf 'PATH=/usr/local/bin:/usr/bin:/bin\\n%s %s >/dev/null\\n' '{ligne}' "
        f"{nom_conteneur_service_vm(service.id)} >{fichier}"
    )


async def _defaire_vm_projet_partielle(
    ctx: Contexte, projet: m.Projet, secrets: dict[str, Any], zone: dict[str, Any]
) -> None:
    """Retire une VM de projet invalide (ERROR/absente) et efface les secrets pour reprovisionner."""
    fip_id = secrets.get("vm_ssh_fip_id")
    if fip_id:
        await asyncio.to_thread(amont_identite().supprimer_ip_flottante, fip_id)
    sid = secrets.get("vm_serveur_id")
    if sid and (await asyncio.to_thread(amont_compute().statut_serveur, sid, zone)) != "absente":
        await asyncio.to_thread(amont_compute().supprimer_serveur, sid)
    n = amont_network()
    pool_id = secrets.get("vm_lb_pool_id")
    membre_id = secrets.get("vm_lb_membre_id")
    if pool_id and membre_id:
        await asyncio.to_thread(
            n.supprimer_membre, pool_id, membre_id, loadbalancer_id=zone.get("lb_id")
        )
    if pool_id:
        await asyncio.to_thread(n.supprimer_pool, pool_id, loadbalancer_id=zone.get("lb_id"))
    await depot_projet.definir_secrets(
        ctx,
        projet.id,
        {
            "vm_serveur_id": "",
            "vm_ip_privee": "",
            "vm_ssh_fip_id": "",
            "vm_ssh_ip": "",
            "vm_lb_pool_id": "",
            "vm_lb_membre_id": "",
        },
    )


async def _completer_secrets_ssh_vm_projet(
    ctx: Contexte,
    projet: m.Projet,
    secrets: dict[str, Any],
    zone: dict[str, Any],
) -> dict[str, Any]:
    """Rattrape les projets créés avant le câblage FIP SSH / pool LB (secrets partiels)."""
    cle = await web_heb.assurer_cle_ssh_zone(ctx)
    serveur_id = secrets["vm_serveur_id"]
    ip_privee = secrets.get("vm_ip_privee") or await asyncio.to_thread(
        amont_compute().ip_privee_serveur, serveur_id, zone
    )
    if not ip_privee:
        raise erreurs.amont_indisponible(
            "projet (VM)",
            "La VM du projet existe côté Nova mais sans adresse IPv4 privée — impossible de "
            "la raccorder au load balancer partagé.",
        )
    maj: dict[str, Any] = {"vm_ip_privee": ip_privee}
    if not secrets.get("vm_ssh_ip"):
        fip = await asyncio.to_thread(amont_identite().creer_ip_flottante, zone.get("projet_id"))
        ip_gestion = await asyncio.to_thread(
            amont_identite().associer_ip_flottante, fip.get("id"), serveur_id
        )
        await asyncio.to_thread(amont_network().assurer_regle_ssh, serveur_id)
        maj["vm_ssh_fip_id"] = fip.get("id") or ""
        maj["vm_ssh_ip"] = ip_gestion or fip.get("adresse") or ""
    n = amont_network()
    if not secrets.get("vm_lb_pool_id"):
        pool = await asyncio.to_thread(
            n.creer_pool,
            loadbalancer_id=zone.get("lb_id"),
            nom=f"pool-projet-{slug_court(projet.id)}",
        )
        membre = await asyncio.to_thread(
            n.ajouter_membre,
            pool_id=pool["id"],
            adresse=ip_privee,
            port=80,
            subnet_id=zone.get("sous_reseau_id"),
            loadbalancer_id=zone.get("lb_id"),
        )
        maj["vm_lb_pool_id"] = pool["id"]
        maj["vm_lb_membre_id"] = membre["id"]
    await depot_projet.definir_secrets(ctx, projet.id, maj)
    secrets_maj = {**secrets, **maj}
    if maj.get("vm_ssh_ip") and cle.get("ssh_prive"):
        await asyncio.to_thread(
            _attendre_ssh_pret, amont_ssh(), secrets_maj["vm_ssh_ip"], cle.get("ssh_prive") or ""
        )
    return secrets_maj


async def _assurer_vm_projet(ctx: Contexte, projet: m.Projet) -> dict[str, Any]:
    """Provisionne, au premier service réellement exécutable d'un projet en cible `vm`, la VM
    Nova dédiée à ce projet — idempotent (relit toujours les secrets du projet avant de
    recréer quoi que ce soit) : le démarrage/redémarrage d'un service existant, ou l'ajout
    d'un second service, ne recréent jamais une deuxième VM.

    Provisionnement paresseux plutôt qu'à la création du projet : contrairement à un namespace
    Kubernetes (objet API sans coût réel propre), une VM Nova a un coût réel dès sa création —
    la payer avant qu'un premier service ait quoi que ce soit à exécuter serait facturer une
    VM vide.
    """
    secrets = await depot_projet.secrets(ctx, projet.id)
    zone = await web_heb.zone_vps_secrets(ctx)
    if secrets.get("vm_serveur_id") and zone.get("projet_id"):
        statut = await asyncio.to_thread(
            amont_compute().statut_serveur, secrets["vm_serveur_id"], zone
        )
        if statut in ("ERROR", "absente"):
            await _defaire_vm_projet_partielle(ctx, projet, secrets, zone)
            secrets = {}
        elif not secrets.get("vm_ssh_ip") or not secrets.get("vm_lb_pool_id"):
            return await _completer_secrets_ssh_vm_projet(ctx, projet, secrets, zone)
        else:
            return secrets
    elif secrets.get("vm_serveur_id"):
        return secrets
    await purger_essai_precedent(ctx, ctx.reglages.vps_zone_espace_id)
    cle = await web_heb.assurer_cle_ssh_zone(ctx)
    # `creer_serveur` (comme les autres appels `amont_*()` de cette fonction) est un appel
    # openstacksdk/SSH synchrone/bloquant : exécuté tel quel dans la coroutine, il bloquerait
    # toute la boucle asyncio — donc toute l'API, pour tous les tenants — jusqu'à sa fin, même
    # bug que celui vécu en direct et corrigé dans `vms.service` (`asyncio.to_thread`
    # systématique sur les appels amont). Mêmes gardes ici.
    # Résolus hors de la boucle eux aussi : ce sont deux appels Nova (`images`, `gabarits`).
    image_id = await asyncio.to_thread(web_heb.image_ubuntu)
    cpu, ram_go, disque_go = await besoin_projet(ctx, projet)
    gabarit_id = await asyncio.to_thread(gabarit_vm_projet, cpu, ram_go)
    srv = await asyncio.to_thread(
        amont_compute().creer_serveur,
        nom=nom_vm_projet(projet),
        image_id=image_id,
        gabarit_id=gabarit_id,
        reseau_id=zone.get("reseau_id"),
        identifiants=zone,
        org_id=ctx.org_id_ou_none,
        espace_id=None,
        cle_ssh=cle.get("ssh_cle_nom"),
        cloud_init=construire_cloud_init_vm_projet(cle.get("ssh_publique")),
    )
    # Enregistré tout de suite, avant la FIP/règle SSH/pool LB qui suivent : si l'une d'elles
    # lève (le pool du load balancer partagé, notamment, peut être indisponible), la VM créée
    # ci-dessus doit rester repérable par `_supprimer_vm_projet` plutôt que de fuiter comme
    # orpheline Nova invisible du projet (constaté en direct : Octavia immutable a fait
    # échouer `creer_pool` après une VM déjà créée, secrets jamais posés, VM jamais nettoyée).
    await depot_projet.definir_secrets(
        ctx, projet.id, {"vm_serveur_id": srv["id"], **taille_hote(cpu, ram_go, disque_go)}
    )
    await ctx.session.commit()  # au-delà d'un échec : un arrêt du processus aussi
    ip_privee = (
        srv.get("ip_privee") or f"10.{hash(projet.id) % 250}.0.{hash('vm-projet') % 250 + 2}"
    )
    # IP flottante de gestion SSH backend — même raison que `web_hebergement` : le réseau privé
    # de la zone VPS n'est routable que depuis l'intérieur du lab OpenStack, le trafic HTTP
    # public lui ne passe jamais par elle (uniquement par le load balancer partagé).
    fip = await asyncio.to_thread(amont_identite().creer_ip_flottante, zone.get("projet_id"))
    ip_gestion = await asyncio.to_thread(
        amont_identite().associer_ip_flottante, fip.get("id"), srv["id"]
    )
    await asyncio.to_thread(amont_network().assurer_regle_ssh, srv["id"])
    n = amont_network()
    pool = await asyncio.to_thread(
        n.creer_pool, loadbalancer_id=zone.get("lb_id"), nom=f"pool-projet-{slug_court(projet.id)}"
    )
    membre = await asyncio.to_thread(
        n.ajouter_membre,
        pool_id=pool["id"],
        adresse=ip_privee,
        port=80,
        subnet_id=zone.get("sous_reseau_id"),
        loadbalancer_id=zone.get("lb_id"),
    )
    secrets_maj = {
        "vm_serveur_id": srv["id"],
        "vm_ip_privee": ip_privee,
        "vm_ssh_fip_id": fip.get("id") or "",
        "vm_ssh_ip": ip_gestion or fip.get("adresse") or "",
        "vm_lb_pool_id": pool["id"],
        "vm_lb_membre_id": membre["id"],
    }
    await depot_projet.definir_secrets(ctx, projet.id, secrets_maj)
    # Attend que sshd réponde réellement avant de rendre la main : passer `ACTIVE` côté Nova
    # ne veut dire que « la VM a démarré », pas que cloud-init (paquets Docker inclus) ait fini
    # — contrairement à `web_hebergement.ExecuteurSiteInstaller`, qui installe toujours une
    # application sur une VM d'hébergement déjà en service depuis un moment (jamais au tout
    # premier démarrage), ici la toute première installation d'un service suit IMMÉDIATEMENT
    # la création de la VM : sans cette attente, elle échoue quasiment à coup sûr
    # (« Unable to connect to port 22 »), vécu en le vérifiant en direct sur ce lab.
    await asyncio.to_thread(
        _attendre_ssh_pret, amont_ssh(), secrets_maj["vm_ssh_ip"], cle.get("ssh_prive") or ""
    )
    return {**secrets, **secrets_maj}


def _attendre_docker_pret(
    ssh: SshSimule, ip: str, cle_privee: str, tentatives: int = 40, intervalle_s: float = 6.0
) -> None:
    """Cloud-init installe Docker au premier boot ; sshd peut répondre avant la fin de
    `runcmd`. Sans cette attente, `docker compose up` échoue avec « command not found »."""
    if not isinstance(ssh, SshReel) or not ip or not cle_privee:
        return
    derniere: Exception | None = None
    for _ in range(tentatives):
        try:
            ssh.executer(
                ip,
                cle_privee,
                "cloud-init status --wait 2>/dev/null || true; "
                "command -v docker >/dev/null && systemctl is-active --quiet docker",
            )
            return
        except Exception as exc:  # noqa: BLE001
            derniere = exc
            time.sleep(intervalle_s)
    raise erreurs.amont_indisponible(
        "projet (Docker)",
        f"Docker indisponible sur la VM après {tentatives * intervalle_s:.0f}s : {derniere}",
    )


def _attendre_ssh_pret(
    ssh: SshSimule, ip: str, cle_privee: str, tentatives: int = 30, intervalle_s: float = 6.0
) -> None:
    """No-op en simulation (`SshSimule` n'ouvre aucune connexion réelle). En réel, ré-essaie
    jusqu'à ce que sshd réponde sur la VM fraîchement créée."""
    if not isinstance(ssh, SshReel) or not ip or not cle_privee:
        return
    derniere: Exception | None = None
    for _ in range(tentatives):
        try:
            ssh.executer(ip, cle_privee, "true")
            return
        except Exception as exc:  # noqa: BLE001 — on ne fait que ré-essayer
            derniere = exc
            time.sleep(intervalle_s)
    raise erreurs.amont_indisponible(
        "projet (SSH)",
        f"La VM du projet ne répond pas en SSH après {tentatives * intervalle_s:.0f}s : {derniere}",
    )


def _acces_ssh(secrets_projet: dict[str, Any], zone: dict[str, Any]) -> tuple[SshSimule, str, str]:
    """(ssh, ip, clé privée) de la VM du projet : `424` franc en réel si l'accès manque, valeurs
    factices en simulation (`SshSimule` n'ouvre aucune connexion)."""
    ssh = amont_ssh()
    cle_privee, ip = zone.get("ssh_prive"), secrets_projet.get("vm_ssh_ip")
    if (not cle_privee or not ip) and isinstance(ssh, SshReel):
        raise erreurs.amont_indisponible(
            "projet (SSH)",
            "Aucune IP de gestion SSH backend disponible pour la VM de ce projet : la zone "
            "VPS n'est pas initialisée ou les secrets du projet sont incomplets.",
        )
    return ssh, ip or "127.0.0.1", cle_privee or "cle-simulee"


async def preparer_hote_docker(ctx: Contexte, projet: m.Projet) -> None:
    """L'hôte Docker du projet (VM dédiée ou hôte partagé), créé au besoin et prêt à servir."""
    if await hote_pve.pilote_zone(ctx, PiloteHote):
        await hote_pve.assurer_hote(ctx, projet, COMPOSE_TRAEFIK_VM)
        return
    secrets = await _assurer_vm_projet(ctx, projet)
    ssh, ip, cle = _acces_ssh(secrets, await web_heb.zone_vps_secrets(ctx))
    await asyncio.to_thread(_attendre_docker_pret, ssh, ip, cle)


async def executer_sur_hote(ctx: Contexte, projet: m.Projet, script: str) -> str:
    """Un script `sh` en root sur l'hôte Docker du projet ; rend sa sortie standard. Par SSH il
    passe par un fichier : l'erreur de `SshReel` cite la commande, qui porterait les variables
    de construction du client."""
    if await hote_pve.pilote_zone(ctx, PiloteHote):
        return await hote_pve.executer(ctx, projet, script, delai_s=1800) or ""
    ssh, ip, cle = _acces_ssh(
        await depot_projet.secrets(ctx, projet.id), await web_heb.zone_vps_secrets(ctx)
    )
    chemin = f"{RACINE_DOCKER_VM_PROJET}/script-{nouvel_id()}.sh"
    await asyncio.to_thread(ssh.ecrire_fichier, ip, cle, chemin, script)
    return await asyncio.to_thread(
        ssh.executer, ip, cle, f"sh {chemin}; rc=$?; rm -f {chemin}; exit $rc"
    )


async def _installer_service_vm(
    ctx: Contexte, service: m.ServiceProjet, projet: m.Projet, image: str
) -> None:
    """Installe (ou réinstalle, idempotent) `service` comme service Docker Compose de plus sur
    la VM partagée du projet, par SSH — même patron que
    `web_hebergement.ExecuteurSiteInstaller`."""
    if await hote_pve.pilote_zone(ctx, PiloteHote):
        await _installer_service_pve(ctx, service, projet, image)
        return
    secrets_projet = await _assurer_vm_projet(ctx, projet)
    zone = await web_heb.zone_vps_secrets(ctx)
    ssh, ip, cle_privee = _acces_ssh(secrets_projet, zone)
    env = await env_service(ctx, projet, service)
    port = service.portConteneur or PORT_DEFAUT_SERVICE
    expose = expose_http_vm(service)
    hote = domaine_service_vm(service.id) if expose else None
    recette = await recette_service(ctx, service)
    compose, routage = construire_service_stack_vm(service, image, env, port, hote, recette=recette)
    racine = dossier_service_vm(service.id)
    await asyncio.to_thread(
        ssh.ecrire_fichier, ip, cle_privee, f"{racine}/docker-compose.yml", compose
    )
    if routage:
        await asyncio.to_thread(
            ssh.ecrire_fichier,
            ip,
            cle_privee,
            f"{RACINE_DOCKER_VM_PROJET}/traefik-dynamic/service-{service.id}.yml",
            routage,
        )
    await asyncio.to_thread(_attendre_docker_pret, ssh, ip, cle_privee)
    await asyncio.to_thread(
        ssh.executer, ip, cle_privee, f"cd {racine} && {commande_pose(service)}"
    )
    if expose:
        # Idempotent : `projet_service.create` sert aussi démarrage/redémarrage (cf. router),
        # qui repasse ici à chaque fois — une règle L7 déjà posée ne doit pas en reposer une
        # deuxième pour le même hôte.
        secrets_service = await depot_service.secrets(ctx, service.id)
        if not secrets_service.get("lb_policy_id"):
            regle = await asyncio.to_thread(
                amont_network().ajouter_regle_hote,
                listener_id=zone.get("lb_listener_id"),
                loadbalancer_id=zone.get("lb_id"),
                pool_id=secrets_projet.get("vm_lb_pool_id"),
                hote=hote,
            )
            await depot_service.definir_secrets(
                ctx, service.id, {"lb_policy_id": regle["policy_id"]}
            )


async def _installer_service_pve(
    ctx: Contexte, service: m.ServiceProjet, projet: m.Projet, image: str
) -> None:
    """Zone sur Proxmox : même pile Compose, posée par l'agent invité (`hote_pve`)."""
    env = await env_service(ctx, projet, service)
    hote = domaine_service_vm(service.id) if expose_http_vm(service) else None
    compose, routage = construire_service_stack_vm(
        service,
        image,
        env,
        service.portConteneur or PORT_DEFAUT_SERVICE,
        hote,
        hote_pve.reseau_projet(projet),
        await recette_service(ctx, service),
    )
    route = f"{RACINE_DOCKER_VM_PROJET}/traefik-dynamic/service-{service.id}.yml"
    await hote_pve.installer_service(
        ctx,
        projet,
        COMPOSE_TRAEFIK_VM,
        dossier_service_vm(service.id),
        compose,
        (route, routage) if routage else None,
        service.id,
        hote,
        commande_pose(service),
    )


async def _arreter_service_vm(ctx: Contexte, service: m.ServiceProjet, projet: m.Projet) -> None:
    if await hote_pve.pilote_zone(ctx, PiloteHote):
        racine = dossier_service_vm(service.id)
        await hote_pve.executer(
            ctx, projet, f"rm -f {fichier_cron(service.id)}; cd {racine} && docker compose stop"
        )
        return
    secrets_projet = await depot_projet.secrets(ctx, projet.id)
    ip = secrets_projet.get("vm_ssh_ip")
    if not secrets_projet.get("vm_serveur_id") or not ip:
        return  # rien n'a jamais tourné réellement pour ce projet : rien à arrêter
    zone = await web_heb.zone_vps_secrets(ctx)
    cle_privee = zone.get("ssh_prive")
    if not cle_privee:
        return
    racine = dossier_service_vm(service.id)
    await asyncio.to_thread(
        amont_ssh().executer,
        ip,
        cle_privee,
        f"rm -f {fichier_cron(service.id)}; cd {racine} && docker compose stop",
    )


_NIVEAU = re.compile(r"\b(ERROR|ERR|FATAL|CRITICAL|WARN(?:ING)?|DEBUG|TRACE)\b", re.IGNORECASE)
LIGNES_JOURNAL = 20


def lire_ligne_journal(ligne: str, source: str) -> m.LigneLog | None:
    """`docker logs --timestamps` et l'API Kubernetes préfixent chaque ligne de sa date. Le
    niveau se lit dans le texte : aucun des deux ne le connaît."""
    date, _, message = ligne.partition(" ")
    try:
        # Neuf décimales possibles, `datetime` en lit six.
        ts = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", date))
    except ValueError:
        return None
    mot = _NIVEAU.search(message)
    n = mot[1].upper() if mot else ""
    niveau: Any = (
        "WARN"
        if n.startswith("WARN")
        else "DEBUG"
        if n in {"DEBUG", "TRACE"}
        else "ERROR"
        if n
        else "INFO"
    )
    return m.LigneLog(ts=ts, niveau=niveau, source=source, message=message)


async def journaux_service(
    ctx: Contexte, service: m.ServiceProjet, projet: m.Projet, lignes: int
) -> list[m.LigneLog]:
    """Les dernières lignes du conteneur de ce service, et de lui seul ; vide s'il n'a jamais
    tourné. Un hôte ou un cluster injoignable remonte en `424`, jamais en journal vide."""
    if not await image_courante(ctx, service):
        return []
    if projet.cible in CIBLES_DOCKER:
        conteneur = nom_conteneur_service_vm(service.id)
        script = (
            f"docker inspect {conteneur} >/dev/null 2>&1 || exit 0\n"
            f"docker logs --timestamps --tail {lignes} {conteneur} 2>&1"
        )
        sortie = await executer_sur_hote(ctx, projet, script)
    else:
        sortie = await asyncio.to_thread(
            k8s().journaux, namespace_projet(projet), nom_k8s_service(service), lignes
        )
    lues = (lire_ligne_journal(x, service.nom) for x in sortie.splitlines())
    return [x for x in lues if x]


# ─────────────── Tâches planifiées ───────────────

ATTENTE_EXECUTION_S = 1500  # sous la limite d'un script sur l'hôte ; au-delà la tâche continue


def _date_docker(texte: str) -> datetime | None:
    d = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", texte))
    return d if d.year > 1 else None  # l'an 1 : jamais démarré, ou jamais fini


async def etat_cron(ctx: Contexte, service: m.ServiceProjet, projet: m.Projet) -> m.Cron | None:
    """Ce que l'hôte ou le cluster sait de la tâche : l'horaire réellement posé (celui de la
    fiche n'y arrive qu'à la mise en service) et la dernière exécution."""
    fiche = service.cron or m.Cron()
    if fiche.expression:
        fiche = fiche.model_copy(update={"lisible": web_heb.traduire_cron(fiche.expression)})
    if not await image_courante(ctx, service):
        return fiche
    pose: str | None = None
    debut = fin = code = None
    if projet.cible in CIBLES_DOCKER:
        conteneur = nom_conteneur_service_vm(service.id)
        sortie = await executer_sur_hote(
            ctx,
            projet,
            f'echo "h $(tail -n1 {fichier_cron(service.id)} 2>/dev/null)"\n'
            "docker inspect -f 'e {{.State.StartedAt}} {{.State.FinishedAt}} {{.State.ExitCode}}' "
            f"{conteneur} 2>/dev/null || true",
        )
        for ligne in sortie.splitlines():
            genre, *mots = ligne.split()
            if genre == "h" and len(mots) > 5:
                pose = " ".join(mots[:5])
            elif genre == "e" and len(mots) == 3:
                debut, fin, code = _date_docker(mots[0]), _date_docker(mots[1]), int(mots[2])
    else:
        etat = await asyncio.to_thread(
            k8s().etat_cron, namespace_projet(projet), nom_k8s_service(service)
        )
        pose, debut, fin, code = etat["horaire"], etat["debut"], etat["fin"], etat["code"]
    finie = debut is not None and fin is not None and fin >= debut
    return fiche.model_copy(
        update={
            "derniereExecution": debut,
            "dureeS": round((fin - debut).total_seconds()) if finie and fin and debut else None,
            "statut": ("ok" if code == 0 else "echec") if finie else None,
            "prochaine": cron.prochaine(pose, maintenant()) if pose else None,
        }
    )


@executeur("projet_service.execution")
class ExecuteurServiceExecution(Executeur):
    """Lance maintenant une tâche planifiée déjà en service et attend sa fin."""

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        service = await depot_service.obtenir(ctx, travail.cible_id or "")
        projet = await depot_projet.obtenir(ctx, service.projetId)
        if projet.cible in CIBLES_DOCKER:
            conteneur = nom_conteneur_service_vm(service.id)
            await executer_sur_hote(
                ctx,
                projet,
                f"docker start {conteneur} >/dev/null || exit 1\n"
                f"code=$(timeout {ATTENTE_EXECUTION_S} docker wait {conteneur}) || exit 0\n"
                f'[ "$code" = 0 ] && exit 0\n'
                'echo "La commande a rendu le code $code." >&2\n'
                f"docker logs --tail 5 {conteneur} 2>&1 | cut -c1-200 >&2; exit 1",
            )
        else:
            await asyncio.to_thread(
                k8s().executer_cron,
                namespace_projet(projet),
                nom_k8s_service(service),
                ATTENTE_EXECUTION_S,
            )


async def _supprimer_service_vm(ctx: Contexte, service: m.ServiceProjet, projet: m.Projet) -> None:
    if await hote_pve.pilote_zone(ctx, PiloteHote):
        await hote_pve.retirer_route(ctx, service.id)
        racine = dossier_service_vm(service.id)
        try:
            await hote_pve.executer(
                ctx,
                projet,
                f"rm -f {fichier_cron(service.id)}; "
                f"cd {racine} 2>/dev/null && docker compose down -v; "
                f"{commande_retirer_images(service.id)}; rm -rf {racine} "
                f"{RACINE_DOCKER_VM_PROJET}/traefik-dynamic/service-{service.id}.yml",
            )
        except Exception:  # noqa: BLE001, S110 — hôte injoignable : on purge quand même la fiche
            pass
        return
    try:
        secrets_service = await depot_service.secrets(ctx, service.id)
    except Exception:  # noqa: BLE001
        secrets_service = {}
    secrets_projet = await depot_projet.secrets(ctx, projet.id)
    zone = await web_heb.zone_vps_secrets(ctx)
    policy_id = secrets_service.get("lb_policy_id")
    if policy_id:
        await asyncio.to_thread(
            amont_network().supprimer_regle_hote, policy_id, loadbalancer_id=zone.get("lb_id")
        )
    cle_privee = zone.get("ssh_prive")
    ip = secrets_projet.get("vm_ssh_ip")
    if cle_privee and ip and secrets_projet.get("vm_serveur_id"):
        racine = dossier_service_vm(service.id)
        try:
            await asyncio.to_thread(
                amont_ssh().executer,
                ip,
                cle_privee,
                f"rm -f {fichier_cron(service.id)}; cd {racine} && docker compose down -v; "
                f"{commande_retirer_images(service.id)}; rm -rf {racine} "
                f"{RACINE_DOCKER_VM_PROJET}/traefik-dynamic/service-{service.id}.yml",
            )
        except Exception:  # noqa: BLE001, S110 — VM injoignable : on purge quand même la fiche service
            pass


async def _supprimer_vm_projet(ctx: Contexte, projet: m.Projet) -> None:
    """Décommissionne la VM d'un projet en cible `vm`, appelée uniquement quand le projet ne
    contient plus aucun service (le router l'exige avant suppression) : plus aucune règle L7
    de service ne reste donc à défaire ici, seulement la VM elle-même et le pool/membre du
    load balancer partagé."""
    if await hote_pve.pilote_zone(ctx, PiloteHote):
        await hote_pve.supprimer_hote_projet(ctx, projet)
        return
    try:
        secrets = await depot_projet.secrets(ctx, projet.id)
    except Exception:  # noqa: BLE001
        secrets = {}
    if not secrets.get("vm_serveur_id"):
        return  # jamais provisionnée réellement (aucun service n'a jamais tourné) : rien à défaire
    fip_id = secrets.get("vm_ssh_fip_id")
    if fip_id:
        await asyncio.to_thread(amont_identite().supprimer_ip_flottante, fip_id)
    await asyncio.to_thread(amont_compute().supprimer_serveur, secrets["vm_serveur_id"])
    zone = await web_heb.zone_vps_secrets(ctx)
    n = amont_network()
    pool_id = secrets.get("vm_lb_pool_id")
    membre_id = secrets.get("vm_lb_membre_id")
    if pool_id and membre_id:
        await asyncio.to_thread(
            n.supprimer_membre, pool_id, membre_id, loadbalancer_id=zone.get("lb_id")
        )
    if pool_id:
        await asyncio.to_thread(n.supprimer_pool, pool_id, loadbalancer_id=zone.get("lb_id"))


def hote_interne(service: m.ServiceProjet, projet: m.Projet) -> str:
    if projet.cible in CIBLES_DOCKER:
        # Résoluble seulement entre conteneurs de la MÊME VM de projet (réseau Docker
        # `synelia`, DNS interne de Compose par nom de conteneur) — jamais depuis
        # l'extérieur, exactement la même portée qu'un `ClusterIP` Kubernetes en cible k8s.
        return nom_conteneur_service_vm(service.id)
    return f"{nom_k8s_service(service)}.{namespace_projet(projet)}.svc.cluster.local"


def namespace_projet(projet: m.Projet) -> str:
    """Un projet applicatif = un namespace Kubernetes, 1:1, sur le cluster PaaS."""
    return f"projet-{projet.id}"


def nom_k8s_service(service: m.ServiceProjet) -> str:
    """Nom du Deployment/Service Kubernetes pour ce service.

    `service.id` (UUIDv7) commence souvent par un chiffre : valide pour un nom de
    Deployment (DNS-1123) mais pas pour un `Service`, qui exige DNS-1035 (débute par
    une lettre) — vérifié en direct : `01a0771...` fait échouer la création du
    `Service` avec 422. Le préfixe `svc-` couvre les deux.
    """
    return f"svc-{service.id}"


PORT_DEFAUT_SERVICE = 8080
TYPES_HTTP = ("application", "statique")
TYPES_QUI_ECOUTENT = (*TYPES_HTTP, "base")  # en service quand leur port répond

_REF_IMAGE = re.compile(
    r"[a-z0-9][a-zA-Z0-9._-]*(:\d+)?(/[a-zA-Z0-9._-]+)*(:[\w.-]+)?(@sha256:[0-9a-f]{64})?"
)
_URL_GIT = re.compile(r"https://[A-Za-z0-9.-]+(:\d+)?(/[A-Za-z0-9._~-]+)+/?")
_REF_GIT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/+-]*")


def valider_source(
    projet: m.Projet, type_: str, ref: str, branche: str | None = None, champ: str = "source"
) -> None:
    """Refuse ce qui ne pourra jamais se déployer, et ce qui sortirait du rôle d'une référence :
    ces valeurs atteignent un script root, y compris sur l'hôte partagé entre organisations.
    `localhost/…` y nomme les images construites pour les autres clients."""
    if type_ == "image":
        if (
            not _REF_IMAGE.fullmatch(ref)
            or ref.split("/", maxsplit=1)[0].split(":", maxsplit=1)[0] == "localhost"
        ):
            raise erreurs.validation("Référence d'image invalide.", {champ: ref[:200]})
        return
    if projet.cible not in CIBLES_DOCKER:
        raise erreurs.non_porte(
            "La construction depuis un dépôt Git demande un projet hébergé sur Docker (VM dédiée "
            "ou hôte partagé). Sur Kubernetes, fournissez une image déjà construite."
        )
    if not _URL_GIT.fullmatch(ref):
        raise erreurs.validation(
            "Adresse de dépôt invalide : une URL `https://` publique, sans identifiants.",
            {champ: ref[:200]},
        )
    if branche and (not _REF_GIT.fullmatch(branche) or ".." in branche):
        raise erreurs.validation("Branche ou commit invalide.", {champ: branche[:200]})


def script_verification(conteneur: str, port: int | None, attente_s: int = 60) -> str:
    """`docker compose up` rend la main dès le démarrage : on regarde dix secondes que le
    conteneur ne redémarre pas en boucle, puis qu'il écoute sur `port` avant `attente_s`."""
    ecoute = (
        f"""ip=$(docker inspect -f '{{{{range .NetworkSettings.Networks}}}}{{{{.IPAddress}}}} {{{{end}}}}' {conteneur} | cut -d' ' -f1)
i=0
until timeout 3 bash -c "</dev/tcp/$ip/{port}" 2>/dev/null; do
  i=$((i+1)); [ $i -lt {attente_s // 2} ] || echec "Rien n'écoute sur le port {port}."
  vivant; sleep 2
done
"""
        if port
        else ""
    )
    return f"""etat() {{ docker inspect -f '{{{{.State.Status}}}} {{{{.RestartCount}}}}' {conteneur} 2>/dev/null; }}
echec() {{ echo "$1" >&2; docker logs --tail 5 {conteneur} 2>&1 | cut -c1-200 >&2; exit 1; }}
vivant() {{ [ "$(etat)" = "$depart" ] || echec "Le conteneur ne reste pas démarré."; }}
depart="running $(etat | cut -d' ' -f2)"
i=0
while [ $i -lt 5 ]; do vivant; sleep 2; i=$((i+1)); done
{ecoute}"""


# Image Docker officielle par moteur de base managée — utilisée quand un service
# `base` n'a pas de `source` explicite (c'est le cas normal : une base se choisit par
# moteur/version, pas par image). `clickhouse` n'a pas d'image `clickhouse` officielle
# sous ce nom, elle vit sous `clickhouse/clickhouse-server`.
MOTEUR_IMAGE: dict[str, str] = {
    "postgresql": "postgres",
    "mysql": "mysql",
    "mariadb": "mariadb",
    "mongodb": "mongo",
    "redis": "redis",
    "clickhouse": "clickhouse/clickhouse-server",
}


def image_service(service: m.ServiceProjet) -> str | None:
    """L'image réelle à déployer pour ce service, ou `None` s'il n'y a rien à exécuter.

    Deux cas donnent une image réelle : une `source` explicite de type `image` (le
    flux « Modèle du catalogue », ou un appel direct de l'API qui la fournit), ou un
    service `base` dont le `moteur` se traduit en image officielle. Une `source` de
    type `git` (pas de pipeline de build ici) ou l'absence totale de source (coquille
    créée par le flux nom+description seul) ne donnent délibérément aucune image : on
    ne invente pas un déploiement là où le produit n'en promet pas.
    """
    if service.source and service.source.type == "image" and service.source.ref:
        return service.source.ref
    if service.type == "base" and service.moteur:
        image = MOTEUR_IMAGE.get(service.moteur)
        if image:
            return f"{image}:{service.version or VERSIONS[service.moteur]}"
    return None


def utilisateur_base(nom_service: str) -> str:
    """Nom d'utilisateur de bootstrap d'un service `base`, dérivé de son nom — jamais préfixé
    `pg_` : PostgreSQL le refuse (`initdb: role names cannot begin with "pg_"`, réservé aux
    rôles système). Bug réel vécu en direct : un service `base`/`postgresql` nommé `pg` — le
    choix le plus naturel — donne `pg_user`, rejeté par `initdb`, conteneur en boucle d'échec
    (`docker ps` : `Restarting`). Les autres moteurs (`mysql`/`mariadb`/`mongodb`) n'ont pas
    cette restriction, mais le même préfixage neutre reste inoffensif pour eux."""
    brut = f"{nom_service}_user"
    return f"u_{brut}" if brut.startswith("pg_") else brut


async def recette_service(ctx: Contexte, service: m.ServiceProjet) -> Recette:
    recette = Recette.lire((await depot_service.secrets(ctx, service.id)).get("recette"))
    if service.type == "cron" and service.cron and service.cron.commande:
        recette = replace(recette, lancement=("/bin/sh", "-c", service.cron.commande))
    return recette


async def variables_service(ctx: Contexte, service_id: str) -> list[m.VariableEnvironnement]:
    """Les variables propres au service, gardées chiffrées avec ses secrets."""
    brut = (await depot_service.secrets(ctx, service_id)).get("variables")
    return [m.VariableEnvironnement.model_validate(v) for v in json.loads(brut or "[]")]


async def definir_variables_service(
    ctx: Contexte, service_id: str, nouvelles: list[m.VariableEnvironnement]
) -> None:
    """Fusion par clé et portée : un secret ne se relit pas, une valeur omise est donc gardée."""
    v = {(x.cle, x.scope): x for x in await variables_service(ctx, service_id)}
    for x in nouvelles:
        ancienne = v.get((x.cle, x.scope))
        if x.valeur is None and ancienne:
            x = x.model_copy(update={"valeur": ancienne.valeur})  # noqa: PLW2901
        v[x.cle, x.scope] = x
    await depot_service.definir_secrets(
        ctx, service_id, {"variables": serialiser_variables(list(v.values()))}
    )


def serialiser_variables(variables: list[m.VariableEnvironnement]) -> str:
    return json.dumps([x.model_dump(mode="json") for x in variables])


async def env_service(
    ctx: Contexte, projet: m.Projet, service: m.ServiceProjet, portee: str = "runtime"
) -> dict[str, str]:
    """Ce que reçoit le conteneur (ou sa construction) : le projet, puis le service, qui
    l'emporte, puis l'amorçage d'une base."""
    env = env_projet(projet, service, portee)
    for v in await variables_service(ctx, service.id):
        if v.scope == portee and v.valeur is not None:
            env[v.cle] = v.valeur
    if portee == "runtime" and service.type == "base" and service.moteur:
        env |= env_base(service, await depot_service.secrets(ctx, service.id))
    if portee == "runtime" and service.type == "worker" and service.file:
        # Seul le code du client sait lire une file à plusieurs : on lui dit ce qui est réglé.
        if service.file.nom:
            env.setdefault("WORKER_QUEUE", service.file.nom)
        if service.file.concurrence:
            env.setdefault("WORKER_CONCURRENCY", str(service.file.concurrence))
    return env


def env_projet(
    projet: m.Projet, service: m.ServiceProjet, portee: str = "runtime"
) -> dict[str, str]:
    """Variables partagées du projet (`PUT /projets/{id}/variables`) applicables à l'exécution
    de `service` : portée `runtime`, et son environnement dans `environnements`.

    Sans ceci, `PUT /projets/{id}/variables` se contentait de persister les variables en base
    et de les rendre à la lecture (`GET`), sans jamais les faire atteindre le conteneur
    applicatif réellement déployé (Docker Compose sur la VM du projet, ou Deployment k8s) —
    l'écriture semblait réussir mais n'avait aucun effet réel sur ce qui tourne."""
    return {
        v.cle: v.valeur
        for v in projet.variables
        if v.portee == portee and service.environnement in v.environnements and v.valeur is not None
    }


def env_base(service: m.ServiceProjet, secrets: dict[str, str]) -> dict[str, str]:
    """Variables d'environnement d'amorçage de l'image officielle de `service.moteur`."""
    mdp = secrets.get("motDePasse", "")
    utilisateur = secrets.get("utilisateur") or utilisateur_base(service.nom)
    base = secrets.get("base") or service.nom
    if service.moteur == "postgresql":
        return {"POSTGRES_USER": utilisateur, "POSTGRES_PASSWORD": mdp, "POSTGRES_DB": base}
    if service.moteur == "mysql":
        return {
            "MYSQL_ROOT_PASSWORD": mdp,
            "MYSQL_DATABASE": base,
            "MYSQL_USER": utilisateur,
            "MYSQL_PASSWORD": mdp,
        }
    if service.moteur == "mariadb":
        return {
            "MARIADB_ROOT_PASSWORD": mdp,
            "MARIADB_DATABASE": base,
            "MARIADB_USER": utilisateur,
            "MARIADB_PASSWORD": mdp,
        }
    if service.moteur == "mongodb":
        return {
            "MONGO_INITDB_ROOT_USERNAME": utilisateur,
            "MONGO_INITDB_ROOT_PASSWORD": mdp,
            "MONGO_INITDB_DATABASE": base,
        }
    if service.moteur == "clickhouse":
        return {"CLICKHOUSE_USER": utilisateur, "CLICKHOUSE_PASSWORD": mdp, "CLICKHOUSE_DB": base}
    return {}


async def creer_namespace(projet: m.Projet) -> None:
    # `k8s_client` est synchrone/bloquant : déchargé dans un thread pour ne pas geler la
    # boucle asyncio (même garde que `synelia.modules.vms.service`).
    await asyncio.to_thread(k8s().creer_namespace, namespace_projet(projet))


async def _appliquer_service_k8s(
    ctx: Contexte, service: m.ServiceProjet, projet: m.Projet, image: str
) -> str:
    """Déploie `image` sur le cluster PaaS et attend que le pod soit prêt ; rend l'image telle
    que le nœud l'a résolue (empreinte)."""
    env = await env_service(ctx, projet, service)
    port = service.portConteneur or (MOTEUR_PORT.get(service.moteur or "")) or PORT_DEFAUT_SERVICE
    ns, nom = namespace_projet(projet), nom_k8s_service(service)
    recette = await recette_service(ctx, service)
    # `k8s_client` (comme les appels `amont_*()` de la cible `vm`, cf. plus haut) est synchrone/
    # bloquant : même garde `asyncio.to_thread` pour ne pas geler la boucle asyncio.
    await creer_namespace(projet)
    await asyncio.to_thread(
        k8s().appliquer_deployment,
        ns,
        nom,
        image,
        replicas=1,
        env=env,
        ports=[port],
        cpu=service.ressources.cpu,
        ram_mo=service.ressources.ramMo,
        # Une base d'avant les volumes n'a pas de sonde : la lui ajouter recréerait son pod, donc
        # effacerait ses données.
        sonde_port=port if service.type in TYPES_HTTP or recette.volumes else None,
        # Une étiquette mobile déjà en cache sur le nœud ne redéploierait rien. Jamais pour une
        # base, pour la même raison.
        toujours_tirer=service.type != "base" and "@" not in image,
        volumes=list(recette.volumes),
        disque_go=service.ressources.diskGo,
        lancement=list(recette.lancement),
        gid=recette.gid,
        planification=horaire(service),
        # Même réserve que la sonde pour une base sans volume.
        etiquettes={ETIQUETTE_ORG: ctx.org_id, ETIQUETTE_RESSOURCE: service.id}
        if service.type != "base" or recette.volumes
        else None,
    )
    if service.type == "cron":  # une commande planifiée se termine, c'est normal
        return image
    attente_s = max(300.0, recette.attente_s)
    return await asyncio.to_thread(k8s().attendre_deployment, ns, nom, attente_s) or image


async def appliquer_image(
    ctx: Contexte, service: m.ServiceProjet, projet: m.Projet, image: str
) -> str:
    """Met `image` en service et vérifie qu'elle tourne vraiment (`AppError` sinon, avec les
    dernières lignes du conteneur). Rend l'image résolue."""
    if projet.cible not in CIBLES_DOCKER:
        return await _appliquer_service_k8s(ctx, service, projet, image)
    await _installer_service_vm(ctx, service, projet, image)
    if service.type != "cron":  # une commande planifiée se termine, c'est normal
        port = service.portConteneur or MOTEUR_PORT.get(service.moteur or "") or PORT_DEFAUT_SERVICE
        await executer_sur_hote(
            ctx,
            projet,
            script_verification(
                nom_conteneur_service_vm(service.id),
                port if service.type in TYPES_QUI_ECOUTENT else None,
                (await recette_service(ctx, service)).attente_s,
            ),
        )
    return image


async def image_courante(ctx: Contexte, service: m.ServiceProjet) -> str | None:
    """Ce qui tourne ou doit retourner en service : la version du dernier déploiement (épinglée
    ou construite), à défaut l'image de la fiche."""
    return (await depot_service.secrets(ctx, service.id)).get("image") or image_service(service)


# ─────────────── Domaines applicatifs ───────────────


@dataclass(frozen=True)
class Entree:
    """La porte publique qui sert les domaines d'un projet. Sans adresse : soit la plateforme
    est simulée, soit rien n'est configuré et `manque` dit quoi."""

    adresse: str | None = None  # ce que le DNS du client doit désigner
    proxmox: bool = False
    simulee: bool = False
    manque: str | None = None


async def entree_publique(ctx: Contexte, projet: m.Projet) -> Entree:
    r = ctx.reglages
    if projet.cible in CIBLES_DOCKER and await hote_pve.pilote_zone(ctx, PiloteHote):
        adresse = await hote_pve.adresse_entree(ctx)
        return Entree(
            adresse,
            proxmox=True,
            manque=None if adresse else "Démarrez d'abord le service : il ouvre l'entrée publique.",
        )
    if entree_dev01.actif() and r.domaine_dns_entree_a:
        return Entree(r.domaine_dns_entree_a)
    if r.fournisseur == "simule":
        return Entree(simulee=True)
    return Entree(manque="Aucune entrée publique n'est configurée sur cette plateforme.")


_HOTE = re.compile(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")


async def exiger_hote_libre(ctx: Contexte, hote: str) -> str:
    """Le nom normalisé. L'entrée est partagée entre organisations : un nom n'y a qu'un
    détenteur, et ceux de la plateforme ne se prennent pas."""
    hote = hote.strip().lower().rstrip(".")
    if len(hote) > 253 or not _HOTE.fullmatch(hote):
        raise erreurs.validation(f"Nom d'hôte invalide : « {hote[:253]} ».", {"hote": hote[:253]})
    plateforme = urlsplit(ctx.reglages.url_publique).hostname or ""
    if f".{hote}".endswith(hote_pve.DOMAINE_PROVISOIRE) or hote == plateforme:
        raise erreurs.validation("Ce nom est réservé à la plateforme.", {"hote": hote})
    parents = [hote.split(".", i)[i] for i in range(1, hote.count("."))]
    async with sans_org(ctx.session):
        q = select(Ressource.org_id, Ressource.type, Ressource.nom).where(
            Ressource.supprime_le.is_(None),
            Ressource.type.in_(("domaine_applicatif", "web_site", "web_domaine")),
            Ressource.nom.in_([hote, *parents]),
        )
        lignes = (await ctx.session.execute(q)).all()
    for org_id, type_, nom in lignes:
        # Un domaine acheté ici n'est utilisable, sous-domaines compris, que par son titulaire.
        if (type_ == "web_domaine" and org_id != ctx.org_id) or (
            type_ != "web_domaine" and nom == hote
        ):
            raise erreurs.nom_deja_pris(hote)
    return hote


def valider_chemin(chemin: str | None) -> None:
    if chemin and not re.fullmatch(r"/[A-Za-z0-9/._~-]{0,200}", chemin):
        raise erreurs.validation("Chemin invalide : il commence par « / ».", {"chemin": chemin})


def redirections(
    projet: m.Projet, hote: str, demandees: list[m.Redirection1] | None
) -> list[m.Redirection] | None:
    """D'un chemin de ce domaine vers un autre chemin ou une adresse complète. Un autre nom
    d'hôte n'arrive ici que s'il est lui-même déclaré comme domaine."""
    if not demandees:
        return demandees if demandees is None else []
    if projet.cible not in CIBLES_DOCKER:
        raise erreurs.non_porte(
            "Les redirections n'existent pas encore pour un projet sur Kubernetes : "
            "faites-les dans l'application.",
            "redirections",
        )
    lues = [m.Redirection(de=r.de or "", vers=r.vers or "", code=r.code or 301) for r in demandees]
    for r in lues:
        externe = re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d+)?(/[^\s\"'`$<>\\]*)?", r.vers)
        if not r.de.startswith("/") or not (r.vers.startswith("/") or externe):
            raise erreurs.validation(
                "Une redirection part d'un chemin de ce domaine (« /ancien ») vers un chemin ou "
                "une adresse complète.",
                {"redirections": f"{r.de} → {r.vers}"},
            )
        valider_chemin(r.de)
        if not externe:
            valider_chemin(r.vers)
        cible = r.vers.split("://", 1)[-1] if externe else hote + r.vers
        if cible.rstrip("/").lower() == (hote + r.de).rstrip("/").lower():
            raise erreurs.validation(
                "Cette redirection tournerait en rond.", {"redirections": r.de}
            )
    if len({r.de.rstrip("/") for r in lues}) < len(lues):
        raise erreurs.validation(
            "Un même chemin est redirigé deux fois.", {"redirections": "doublon"}
        )
    return lues


def _route_domaine(d: m.DomaineApplicatif) -> str:
    return f"{RACINE_DOCKER_VM_PROJET}/traefik-dynamic/domaine-{d.id}.yml"


async def _brancher_domaine_docker(
    ctx: Contexte, d: m.DomaineApplicatif, service: m.ServiceProjet, projet: m.Projet
) -> str:
    """Le Traefik de l'hôte sert le nom ; rend l'adresse à laquelle l'entrée doit l'envoyer.
    ponytail: une VM de projet recréée perd ces fichiers ; relancer la vérification les repose."""
    nom = nom_conteneur_service_vm(service.id)
    regle = f"Host(`{d.hote}`)" + (f" && PathPrefix(`{d.chemin}`)" if d.chemin != "/" else "")
    ident = f"domaine-{d.id}"
    port = d.portConteneur or service.portConteneur or PORT_DEFAUT_SERVICE
    routeur: dict[str, Any] = {"rule": regle, "entryPoints": ["web"], "service": ident}
    route: dict[str, Any] = {
        "routers": {ident: routeur},
        "services": {ident: {"loadBalancer": {"servers": [{"url": f"http://{nom}:{port}"}]}}},
    }
    if d.https:  # le TLS se termine à l'entrée : l'application doit savoir qu'on est en HTTPS
        routeur["middlewares"] = [ident]
        en_tete = {"customRequestHeaders": {"X-Forwarded-Proto": "https"}}
        route["middlewares"] = {ident: {"headers": en_tete}}
    for i, r in enumerate(d.redirections or []):
        if not r.de.startswith("/"):
            continue  # fiche d'avant la vérification
        de = r.de.rstrip("/")
        vers = r.vers if "://" in r.vers else f"http{'s' if d.https else ''}://{d.hote}{r.vers}"
        # Un routeur à part : le chemin quitté peut être hors de celui que sert le domaine.
        route["routers"][f"{ident}-r{i}"] = {
            "rule": f"Host(`{d.hote}`) && (Path(`{de}/`)" + (f" || Path(`{de}`))" if de else ")"),
            "entryPoints": ["web"],
            "service": ident,
            "priority": 10000,
            "middlewares": [f"{ident}-r{i}"],
        }
        route.setdefault("middlewares", {})[f"{ident}-r{i}"] = {
            "redirectRegex": {"regex": ".*", "replacement": vers, "permanent": r.code == 301}
        }
    # Traefik lit le YAML, dont le JSON est un sous-ensemble : rien à citer à la main.
    contenu = shlex.quote(json.dumps({"http": route}))
    await executer_sur_hote(ctx, projet, f"printf %s {contenu} > {_route_domaine(d)}")
    if await hote_pve.pilote_zone(ctx, PiloteHote):
        return await hote_pve.ip_hote(ctx, projet)
    zone = await web_heb.zone_vps_secrets(ctx)
    ip = ctx.reglages.vps_zone_lb_fip
    if not ip:
        raise erreurs.amont_indisponible(
            "entrée web", "Adresse du répartiteur web absente (SYNELIA_VPS_ZONE_LB_FIP)."
        )
    if not (await depot_domaine.secrets(ctx, d.id)).get("lb_policy_id"):
        regle_lb = await asyncio.to_thread(
            amont_network().ajouter_regle_hote,
            listener_id=zone.get("lb_listener_id"),
            loadbalancer_id=zone.get("lb_id"),
            pool_id=(await depot_projet.secrets(ctx, projet.id)).get("vm_lb_pool_id"),
            hote=d.hote,
        )
        await depot_domaine.definir_secrets(ctx, d.id, {"lb_policy_id": regle_lb["policy_id"]})
    return ip


async def domaine_route(ctx: Contexte, d: m.DomaineApplicatif) -> bool:
    """Quelque chose a-t-il été posé pour ce nom ? Les fiches d'avant ce repère ont été
    routées quand leur vérification a abouti."""
    if (await depot_domaine.secrets(ctx, d.id)).get("route"):
        return True
    return bool(d.verification and d.verification.etat == "ok")


async def retirer_domaine(ctx: Contexte, d: m.DomaineApplicatif) -> None:
    """Défait ce que le routage a posé. Un nom jamais routé ne touche à rien."""
    if not await domaine_route(ctx, d):
        return
    service = await depot_service.trouver(ctx, d.serviceId)
    projet = await depot_projet.trouver(ctx, service.projetId) if service else None
    if projet and projet.cible in CIBLES_DOCKER:
        if await hote_pve.pilote_zone(ctx, PiloteHote):
            await hote_pve.retirer_route(ctx, d.id)
        policy_id = (await depot_domaine.secrets(ctx, d.id)).get("lb_policy_id")
        if policy_id:
            zone = await web_heb.zone_vps_secrets(ctx)
            await asyncio.to_thread(
                amont_network().supprimer_regle_hote, policy_id, loadbalancer_id=zone.get("lb_id")
            )
        # Hôte injoignable : plus rien n'y mène, le fichier restant est sans effet.
        with suppress(erreurs.AppError):
            await executer_sur_hote(ctx, projet, f"rm -f {_route_domaine(d)}")
    await asyncio.to_thread(entree_dev01.retirer, d.hote)
    await depot_domaine.definir_secrets(ctx, d.id, {"route": "", "lb_policy_id": ""})


async def _retirer_entrees(ctx: Contexte, filtre: Any) -> None:
    """Retire les domaines visés de l'entrée publique et supprime leur fiche : sinon un service
    supprimé laisserait un domaine « vérifié » qui ne mène nulle part."""
    for d in await depot_domaine.tous(ctx):
        if filtre(d):
            await retirer_domaine(ctx, d)
            await depot_domaine.supprimer(ctx, d.id, logique=True)


async def _exposer(ctx: Contexte, d: m.DomaineApplicatif) -> str:
    """L'adresse interne à laquelle l'entrée envoie ce domaine. Idempotent."""
    service = await depot_service.obtenir(ctx, d.serviceId)
    projet = await depot_projet.obtenir(ctx, service.projetId)
    if not await image_courante(ctx, service):
        raise erreurs.conflit(
            "Le service n'a encore aucune version en ligne : démarrez-le, puis relancez.",
            code="service_non_deploye",
        )
    await depot_domaine.definir_secrets(ctx, d.id, {"route": "1"})
    if projet.cible in CIBLES_DOCKER:
        return await _brancher_domaine_docker(ctx, d, service, projet)
    return await asyncio.to_thread(
        k8s().exposer_service,
        namespace_projet(projet),
        nom_k8s_service(service),
        d.portConteneur or service.portConteneur or PORT_DEFAUT_SERVICE,
    )


async def _certifier(ctx: Contexte, d: m.DomaineApplicatif, entree: Entree) -> None:
    """« Actif » se constate sur ce que l'entrée sert, sauf en simulation, qui n'en a pas."""
    try:
        if entree.simulee:
            emetteur, expire = "Let's Encrypt", maintenant() + timedelta(days=90)
        else:
            if not entree.proxmox:  # le Traefik de la zone Proxmox demande le sien
                ip = await _exposer(ctx, d)
                await asyncio.to_thread(entree_dev01.emettre_certificat, d.hote, ip)
            emetteur, expire = await asyncio.to_thread(entree_dev01.lire_certificat, d.hote)
    except Exception:
        echec = m.Certificat1(etat="echec").model_dump(mode="json")
        await depot_domaine.modifier(ctx, d.id, {"certificat": echec})
        raise
    actif = m.Certificat1(etat="actif", emetteur=emetteur, expire=expire)
    await depot_domaine.modifier(ctx, d.id, {"certificat": actif.model_dump(mode="json")})


@executeur("domaine_routage.appliquer")
class ExecuteurDomaineRoutage(Executeur):
    """Met un domaine en ligne : DNS, route jusqu'au service, entrée publique, certificat. Chaque
    étape se rejoue sans dommage : la reprise du travail repart de celle qui a échoué."""

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        d = await depot_domaine.obtenir(ctx, travail.cible_id or "")
        service = await depot_service.obtenir(ctx, d.serviceId)
        projet = await depot_projet.obtenir(ctx, service.projetId)
        entree = await entree_publique(ctx, projet)
        if index == 0:
            await self._verifier(ctx, d, entree)
        elif index == 1:
            return await _exposer(ctx, d)
        elif index == 2:
            ip = await _exposer(ctx, d)
            if entree.proxmox:
                await hote_pve.publier_route(ctx, d.id, d.hote, ip)
            else:
                await asyncio.to_thread(entree_dev01.publier, d.hote, ip)
        elif index == 3 and d.https:
            await _certifier(ctx, d, entree)
        return None

    async def _verifier(self, ctx: Contexte, d: m.DomaineApplicatif, entree: Entree) -> None:
        etat, detail, echec = "ok", None, None
        try:
            if not entree.adresse:
                raise erreurs.conflit(entree.manque or "Entrée absente.", code="entree_absente")
            await asyncio.to_thread(entree_dev01.verifier_dns, d.hote, entree.adresse)
        except erreurs.AppError as exc:
            etat, detail, echec = "echec", exc.message, exc
        verification = m.Verification(
            etat=etat,
            enregistrement=m.Enregistrement(type="A", nom=d.hote, valeur=entree.adresse or ""),
            verifieLe=maintenant(),
            detail=detail,
        )
        await depot_domaine.modifier(
            ctx, d.id, {"verification": verification.model_dump(mode="json")}
        )
        if echec:
            raise echec

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot_domaine.definir_statut(ctx, travail.cible_id or "", "verifie")


@executeur("projet_service.create")
class ExecuteurServiceCreate(Executeur):
    """Sert aussi « démarrage » et « redémarrage » (même type de travail, cf. router) : ils
    remettent en service la version déjà déployée. Sans elle (création, source changée), c'est
    un déploiement, inscrit à l'historique."""

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        from synelia.modules.deploiements.service import deployer_source

        service = await depot_service.obtenir(ctx, travail.cible_id or "")
        projet = await depot_projet.obtenir(ctx, service.projetId)
        try:
            await self._assurer_base(ctx, service, projet)
            if service.type != "base" and service.source:
                image = (await depot_service.secrets(ctx, service.id)).get("image")
                if not image:
                    await deployer_source(ctx, service, projet)
                    return
            else:
                image = image_service(service)
            if image:
                await appliquer_image(ctx, service, projet, image)
        except Exception:
            # Le moteur de travaux marque déjà le travail `failed` (cf. `travaux/moteur.py`),
            # mais sans ceci le `ServiceProjet` restait affiché `building` indéfiniment — statut
            # qui promet une progression en cours, jamais corrigé après un échec réel du
            # provisionnement (ex. Nova `NoValidHost`, vécu en direct sur ce lab).
            await depot_service.definir_statut(ctx, service.id, "failed")
            raise
        await depot_service.definir_statut(ctx, service.id, "running" if image else "stopped")

    async def _assurer_base(
        self, ctx: Contexte, service: m.ServiceProjet, projet: m.Projet
    ) -> None:
        """La base créée avec un modèle démarre avant lui. Supprimée ou arrêtée exprès, elle le
        reste : l'application dira elle-même ce qui lui manque."""
        ident = (await depot_service.secrets(ctx, service.id)).get("base_compagne")
        base = await depot_service.trouver(ctx, ident) if ident else None
        if base is None or base.statut in {"running", "stopped"}:
            return
        try:
            await appliquer_image(ctx, base, projet, image_service(base) or "")
        except Exception:
            await depot_service.definir_statut(ctx, base.id, "failed")
            raise
        await depot_service.definir_statut(ctx, base.id, "running")
        await ctx.session.commit()


async def arreter_service(ctx: Contexte, service: m.ServiceProjet, projet: m.Projet) -> None:
    image = await image_courante(ctx, service)
    if image and projet.cible in CIBLES_DOCKER:
        await _arreter_service_vm(ctx, service, projet)
    elif image:
        # Ramène les réplicas à 0 plutôt que de supprimer le Deployment : un redémarrage
        # réapplique le même objet à 1 réplica (même motif que `ExecuteurComposantArret`).
        await asyncio.to_thread(
            k8s().appliquer_deployment,
            namespace_projet(projet),
            nom_k8s_service(service),
            image,
            replicas=0,
            planification=horaire(service),
        )
    await depot_service.definir_statut(ctx, service.id, "stopped")


@executeur("projet_service.stopped")
class ExecuteurServiceStopped(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        service = await depot_service.obtenir(ctx, travail.cible_id or "")
        await arreter_service(ctx, service, await depot_projet.obtenir(ctx, service.projetId))


@executeur("projet_service.delete")
class ExecuteurServiceDelete(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        service = await depot_service.obtenir(ctx, travail.cible_id or "")
        projet = await depot_projet.obtenir(ctx, service.projetId)
        await _retirer_entrees(ctx, lambda d: d.serviceId == service.id)
        if projet.cible in CIBLES_DOCKER:
            await _supprimer_service_vm(ctx, service, projet)
        else:
            await asyncio.to_thread(
                k8s().supprimer_deployment, namespace_projet(projet), nom_k8s_service(service)
            )
        await depot_service.supprimer(ctx, travail.cible_id or "", logique=True)
        for env in await depot_env.tous(ctx, parent_id=service.id):
            await depot_env.supprimer(ctx, env.id, logique=True)


@executeur("projet.delete")
class ExecuteurProjetDelete(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        projet = await depot_projet.obtenir(ctx, travail.cible_id or "")
        if projet.cible in CIBLES_DOCKER:
            await _supprimer_vm_projet(ctx, projet)
        else:
            ids = {s.id for s in await depot_service.tous(ctx) if s.projetId == projet.id}
            await _retirer_entrees(ctx, lambda d: d.serviceId in ids)
            await asyncio.to_thread(k8s().supprimer_namespace, namespace_projet(projet))
        await depot_projet.supprimer(ctx, travail.cible_id or "", logique=True)


@executeur("domaine_certificat.emission")
class ExecuteurCertificat(Executeur):
    """Rejoue l'émission d'un domaine déjà routé."""

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        d = await depot_domaine.obtenir(ctx, travail.cible_id or "")
        service = await depot_service.obtenir(ctx, d.serviceId)
        projet = await depot_projet.obtenir(ctx, service.projetId)
        await _certifier(ctx, d, await entree_publique(ctx, projet))
