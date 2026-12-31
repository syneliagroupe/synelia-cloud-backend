from __future__ import annotations

import asyncio
import shlex
from typing import Any

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_fournisseurs import Gabarit, PiloteHote, StatutVm
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import jeton_opaque, nouvel_id, slug_court
from synelia_openstack import fournisseur
from synelia_openstack.compute import ComputeOpenStack, ComputeSimule
from synelia_openstack.identite import IdentiteOpenStack, IdentiteSimule
from synelia_openstack.network import NetworkOpenStack, NetworkSimule
from synelia_openstack.ssh import SshReel, SshSimule

from synelia.audit import journaliser
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.web_hebergement import vps_pve
from synelia.travaux import Executeur, demarrer_travail, executeur

depot = Depot(
    "web_hebergement",
    m.Hebergement,
    libelle="Hébergement",
    champ_statut="statut",
    champ_nom="domaineProvisoire",
)
depot_sites = Depot(
    "web_site", m.SiteWeb, libelle="Site Web", champ_statut="statut", champ_nom="hote"
)
depot_bases = Depot("web_serveur_bases", m.ServeurBases, libelle="Serveur de bases")
depot_comptes = Depot(
    "web_compte_fichiers", m.CompteFichiers, libelle="Compte fichiers", champ_statut="statut"
)
depot_taches = Depot(
    "web_tache", m.TachePlanifieeWeb, libelle="Tâche planifiée", champ_statut="statut"
)
depot_domaines = Depot("web_domaine", m.Domaine, libelle="Domaine", champ_nom="nom")

VERSIONS_PHP = ["8.1", "8.2", "8.3", "8.4"]

METRIQUES = [
    ("cpu", "%", "Utilisation CPU"),
    ("ram", "%", "Utilisation RAM"),
    ("stockage", "%", "Stockage"),
    ("requetes", "req/min", "Requêtes HTTP"),
    ("trafique", "Mo/s", "Trafic réseau"),
    ("bases", "nb", "Bases de données"),
]


# Métriques dérivées de Nova `.../diagnostics` (même mapping que `GET /vms/{vmId}/metriques`).
_DIAGNOSTICS_VERS_SERIE = {
    "cpu": "cpu",
    "ram": "ram",
    "trafique": "reseau_entrant",
}


async def _secrets(ctx: Contexte, hebergement_id: str) -> dict[str, str]:
    """Secrets de l'hébergement, vides pour une ligne qui n'en a pas (démo)."""
    try:
        return await depot.secrets(ctx, hebergement_id)
    except erreurs.AppError:
        return {}


async def _mesures_serveur(ctx: Contexte, h: m.Hebergement) -> dict[str, float] | None:
    """CPU et RAM instantanés de la VM, en %, relevés chez l'hyperviseur qui la porte."""
    if h.statut != "en_ligne":
        return None
    secrets = await _secrets(ctx, h.id)
    sid = secrets.get("serveur_id")
    if sid and vps_pve.ici(secrets):
        try:
            return await (await vps_pve.pilote_hote(ctx)).mesurer(sid)
        except erreurs.AppError:
            return None  # hyperviseur injoignable : pas de mesure, la fiche reste lisible
    if not sid or not isinstance(amont(), ComputeOpenStack):
        return None
    if (await asyncio.to_thread(amont().statut_serveur, str(sid))).upper() != "ACTIVE":
        return None
    from synelia.modules.vms.service import diagnostics_instantanes_pour_serveur

    return await diagnostics_instantanes_pour_serveur(str(sid), h.serveur.vcpu)


async def metriques_hebergement(ctx: Contexte, h: m.Hebergement, fenetre: str) -> dict[str, Any]:
    """Séries instantanées réelles (hyperviseur Nova/libvirt), pas un historique fabriqué.
    Stockage, requêtes HTTP et bases ne sont pas exposés par l'API diagnostics : séries
    présentes mais points vides plutôt que des zéros mensongers."""
    from synelia_kernel.dates import iso

    valeurs = await _mesures_serveur(ctx, h)

    ts = maintenant()
    series: list[m.Serie] = []
    tuiles: list[m.Tuile] = []
    for metrique, unite, libelle in METRIQUES:
        cle_diag = _DIAGNOSTICS_VERS_SERIE.get(metrique)
        points: list[m.PointSerie] = []
        if valeurs and cle_diag and cle_diag in valeurs:
            points = [m.PointSerie(ts=ts, valeur=valeurs[cle_diag])]
            tuiles.append(
                m.Tuile(cle=metrique, libelle=libelle, valeur=valeurs[cle_diag], unite=unite)
            )
        series.append(
            m.Serie(
                metrique=metrique,
                unite=unite,
                fenetre=fenetre,  # type: ignore[arg-type]
                points=points,
            )
        )
    return {
        "tuiles": tuiles or None,
        "series": series,
        "liens": m.LiensSortie(
            centreon=f"https://monitoring.synelia.cloud/{iso(maintenant())}",
        ),
    }


def traduire_cron(expression: str) -> str:
    parts = expression.split()
    if len(parts) == 5:
        minutes, heures, _jours_mois, _mois, _jours_semaine = parts
        if minutes == "0" and heures.isdigit():
            return f"Tous les jours à {int(heures):02d}:00."
        if minutes == "*/5":
            return "Toutes les 5 minutes."
    return f"Planification : {expression}."


def amont() -> ComputeSimule:
    return fournisseur(ComputeSimule, ComputeOpenStack)


def amont_network() -> NetworkSimule:
    """Neutron/Octavia — gestion du load balancer partagé de la zone VPS (pools, membres,
    règles L7 par hébergement)."""
    return fournisseur(NetworkSimule, NetworkOpenStack)


def amont_ssh() -> SshSimule:
    """SSH vers une VM d'hébergement déjà en service — installation d'une application
    supplémentaire après coup (`router_sites`), pas à la création de la VM elle-même."""
    return fournisseur(SshSimule, SshReel)


def amont_identite() -> IdentiteSimule:
    """Keystone/Neutron admin — IP flottante **dédiée à l'accès SSH backend** d'une VM
    d'hébergement. Le réseau privé de la zone VPS (`vps-zone-net`, 10.90.0.0/16) n'est
    routable que depuis l'intérieur du lab OpenStack : le backend (hors du lab) ne peut
    joindre une VM que par une IP flottante. Le trafic HTTP public, lui, ne passe jamais par
    cette IP : uniquement par le load balancer partagé (`amont_network()`), c'est pour ça que
    `web_hebergement` n'avait jusqu'ici jamais eu besoin d'IP flottante par VM."""
    return fournisseur(IdentiteSimule, IdentiteOpenStack)


NOM_KEYPAIR_ZONE = "synelia-hebergement"


async def assurer_cle_ssh_zone(ctx: Contexte) -> dict[str, str]:
    """Clé SSH unique de la zone VPS, générée une fois puis réutilisée par toutes les VM
    d'hébergement : la clé privée est stockée dans les secrets de l'Espace Cloud de la zone
    (comme `lb_id`, `reseau_id`…), la clé publique est enregistrée comme keypair Nova
    (`assurer_keypair`, idempotent) et injectée dans le cloud-init de chaque nouvelle VM
    (`construire_cloud_init`). Les VM déjà créées avant ce câblage ne l'ont pas : le
    cloud-init ne s'exécute qu'au premier démarrage, on ne peut pas les retrofit."""
    from synelia_kernel.config import reglages

    from synelia.modules.espaces.service import depot_plateforme as depot_espaces

    zone = await zone_vps_secrets(ctx)
    if zone.get("ssh_prive") and zone.get("ssh_publique"):
        # Clé déjà générée : on réenregistre quand même le keypair Nova (idempotent, un
        # `find_keypair` avant tout `create_keypair`) plutôt que de faire confiance à sa
        # seule présence dans les secrets — un keypair Nova peut disparaître (recréation du
        # projet, erreur d'appel initiale) sans que les secrets ne bougent.
        nom = zone.get("ssh_cle_nom") or NOM_KEYPAIR_ZONE
        # `amont().assurer_keypair`/`amont_ssh().generer_cle` (openstacksdk/SSH, synchrones)
        # sont déchargés via `asyncio.to_thread` : même garde que `vms.service`, sans quoi un
        # appel amont lent gèlerait la boucle asyncio — donc l'API entière, tous tenants
        # confondus.
        await asyncio.to_thread(
            amont().assurer_keypair, nom, zone["ssh_publique"], identifiants=zone
        )
        return {
            "ssh_prive": zone["ssh_prive"],
            "ssh_publique": zone["ssh_publique"],
            "ssh_cle_nom": nom,
        }
    r = reglages()
    if not r.vps_zone_espace_id:
        return {}
    cle = await asyncio.to_thread(amont_ssh().generer_cle)
    await asyncio.to_thread(
        amont().assurer_keypair, NOM_KEYPAIR_ZONE, cle["publique"], identifiants=zone
    )
    secrets = {
        "ssh_cle_nom": NOM_KEYPAIR_ZONE,
        "ssh_prive": cle["prive"],
        "ssh_publique": cle["publique"],
    }
    await depot_espaces.definir_secrets(ctx, r.vps_zone_espace_id, secrets)
    return secrets


async def zone_vps_secrets(ctx: Contexte) -> dict[str, Any]:
    """Secrets de la zone VPS partagée : un unique Espace Cloud **plateforme** (`org_id`
    NULL — cf. `espaces.service.depot_plateforme` et `semer_zone_vps`, qui garantit sa
    présence à chaque démarrage sans bootstrap manuel), réseau privé + load balancer Octavia
    public, référencé par `SYNELIA_VPS_ZONE_ESPACE_ID`. Toutes les VM d'hébergement sont
    créées sur ce même réseau et projet OpenStack (jamais celui de l'organisation cliente) —
    seul le load balancer partagé les expose, chacune isolée par son `Host()` Traefik et sa
    policy L7 dédiée. Étant « plateforme » (jamais listable/visible depuis `/espaces` côté
    client, cf. `Depot._org`), cette lecture n'a plus besoin d'un org_id explicite : le dépôt
    « plateforme » lit par id fixe, indépendamment du contexte appelant."""
    from synelia_kernel.config import reglages

    from synelia.modules.espaces.service import depot_plateforme as depot_espaces

    r = reglages()
    if not r.vps_zone_espace_id:
        return {}
    return await depot_espaces.secrets(ctx, r.vps_zone_espace_id)


# Le lab ne possède aujourd'hui que deux gabarits Nova réels — taillés pour Kubernetes,
# pas de petit gabarit dédié à l'hébergement web. On rattache les paliers les plus légers
# à `k8s.worker` et les autres à `k8s.master` ; c'est une limitation connue de capacité,
# pas un choix définitif (`enterprise` obtient donc les mêmes ressources que `business`).
_GABARIT_NOM_PAR_PALIER = {
    "starter": "k8s.worker",
    "pro": "k8s.worker",
    "business": "k8s.master",
    "enterprise": "k8s.master",
}
# Repli en mode simulé (catalogue de démo sans `k8s.*`) : le plus proche du palier.
_GABARIT_SIMULE_PAR_PALIER = {
    "starter": "s1.small",
    "pro": "g1.medium",
    "business": "g1.large",
    "enterprise": "g1.xlarge",
}

# Specs commerciales du serveur d'hébergement (contrat + facturation). Le disque Nova réel
# peut être inférieur tant que le lab n'expose pas de flavors plus grands — voir
# `gabarit_nova_pour_palier`.
SPECS_PALIER_HEBERGEMENT: dict[str, tuple[int, int, int]] = {
    "starter": (1, 2, 40),
    "pro": (2, 4, 80),
    "business": (4, 8, 160),
    "enterprise": (8, 16, 320),
}


def specs_serveur_pour_palier(palier: str) -> tuple[int, int, int]:
    return SPECS_PALIER_HEBERGEMENT.get((palier or "").lower(), (2, 4, 80))


def gabarit_nova_pour_palier(palier: str) -> str:
    """Flavor Nova le plus proche du palier : vCPU/RAM minimum, disque racine maximal."""
    vcpu, ram_go, _disk_commercial = specs_serveur_pour_palier(palier)
    candidats = [g for g in amont().gabarits() if g["vcpu"] >= vcpu and g["ramGo"] >= ram_go]
    if candidats:
        meilleur = max(candidats, key=lambda g: (g["diskGo"], g["vcpu"], g["ramGo"]))
        return str(meilleur["id"])
    return gabarit_pour_palier(palier)


def gabarit_pour_palier(palier: str) -> str:
    nom = _GABARIT_NOM_PAR_PALIER.get(palier, "k8s.worker")
    g = next((f for f in amont().gabarits() if f["nom"] == nom), None)
    if g:
        return str(g["id"])
    return _GABARIT_SIMULE_PAR_PALIER.get(palier, "g1.medium")


def image_ubuntu() -> str:
    """Image système du serveur d'hébergement : Ubuntu 24.04, ou la plus proche disponible."""
    images = amont().images()
    img = next((i for i in images if i["id"] == "ubuntu-24.04"), None)
    if img is None:
        img = next((i for i in images if "ubuntu" in i["nom"].lower()), None)
    if img is None:
        img = images[0] if images else None
    return str(img["id"]) if img else "ubuntu-24.04"


_RACINE_DOCKER = "/srv/synelia"

# `containerd` (paquet `docker.io` d'Ubuntu 24.04) régénère parfois son config.toml en
# `version = 4` — via une mise à jour de sécurité automatique après le premier démarrage —
# alors que le binaire installé ne sait lire qu'une config jusqu'à la version 3 : constaté en
# direct sur deux VM d'hébergement réelles, `containerd.service` boucle en échec au boot
# suivant (`expected containerd config version equal to or less than 3, got 4`), et avec lui
# `docker.service` (dépend de son socket). Un `ExecStartPre` corrige la valeur avant chaque
# démarrage de containerd, pas seulement à la création — c'est justement un redémarrage
# ultérieur (reboot du lab), pas la création elle-même, qui déclenche le bug.
_FICHIER_CONTAINERD = {
    "/etc/systemd/system/containerd.service.d/synelia-fix-version.conf": (
        "[Service]\n"
        "ExecStartPre=/bin/sh -c \"sed -i 's/^version = 4/version = 3/' "
        '/etc/containerd/config.toml || true"\n'
    )
}


def _write_files(fichiers: dict[str, str]) -> str:
    """Entrées `write_files` d'un cloud-init."""
    return "".join(
        f"  - path: {chemin}\n    content: |\n{indenter(contenu, 6)}\n"
        for chemin, contenu in fichiers.items()
    )


def indenter(bloc: str, colonnes: int) -> str:
    """Réutilisé par `web_drive.service` (même recette cloud-init) plutôt que dupliqué."""
    prefixe = " " * colonnes
    return "\n".join(f"{prefixe}{ligne}" for ligne in bloc.splitlines())


DROP_IN_CONTAINERD = _write_files(_FICHIER_CONTAINERD)


def fichiers_vps(
    domaine: str, version_php: str, mdp_bases: dict[str, str] | None = None
) -> dict[str, str]:
    """Les fichiers (chemin → contenu) d'un serveur d'hébergement neuf, posés par cloud-init sur
    OpenStack et par l'agent invité sur Proxmox : Docker + Traefik (reverse-proxy HTTP sur :80) et un conteneur PHP pour
    `domaine`, routé par son `Host()`. Nextcloud (« Drive ») est ajouté plus tard au même
    `docker-compose.yml`, sur cette même VM, quand `web_drive` est activé pour l'organisation
    (voir `web_drive.service`) — un Traefik par VM d'hébergement, tout le reste en conteneurs
    Docker derrière lui.

    Moteurs de bases partagés (`mdp_bases` : `{"mariadb": ..., "postgresql": ..., "redis":
    ...}`, mots de passe racine) : conteneurs `mariadb:11`, `postgres:16` et `redis:7`
    **sans ports publiés** — joignables uniquement depuis le réseau Docker `synelia` de la
    VM (sites et applis hébergés), jamais depuis l'extérieur : c'est la propriété
    « boucle locale » du contrat (`ServeurBases.hoteInterne == "localhost"`), appliquée au
    niveau du périmètre réseau plutôt que du bind de socket (un bind `127.0.0.1` intra-
    conteneur rendrait le moteur injoignable même aux sites de la VM, qui s'y connectent
    par nom de service). Données persistées sous `{_RACINE_DOCKER}/bases/<moteur>` (redis :
    cache éphémère, sans volume — `save ""` + `appendonly no`).

    Traefik route via son *provider fichier* (config statique dans `traefik-dynamic/`), pas le
    provider Docker : le Docker Engine récent (>= API 1.44, cf. `docker.io` sur Ubuntu 24.04)
    rejette le client Docker vendorisé par Traefik (bloqué sur l'API 1.24, y compris en v3.5) —
    `Error response from daemon: client version 1.24 is too old`. Bug de compatibilité amont
    réel, constaté en direct (VM de debug jetable + SSH), pas un problème de labels. Le provider
    fichier n'a pas besoin du socket Docker : chaque service se route par son nom de conteneur
    sur le réseau `synelia` (résolution DNS interne de Compose)."""
    compose = f"""services:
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
      - {_RACINE_DOCKER}/traefik-dynamic:/etc/traefik/dynamic:ro
    networks:
      - synelia

  site:
    image: php:{version_php}-apache
    restart: unless-stopped
    volumes:
      - {_RACINE_DOCKER}/www:/var/www/html:ro
    networks:
      - synelia
{_compose_bases(mdp_bases)}
networks:
  synelia:
    name: synelia
"""
    routage = """http:
  routers:
    # Le site d'accueil répond à tout nom que l'entrée envoie ici sans application dédiée : le
    # nom provisoire, mais aussi le domaine du client, qui sinon rendait 404.
    site:
      rule: "PathPrefix(`/`)"
      priority: 1
      entryPoints:
        - web
      service: site
  services:
    site:
      loadBalancer:
        servers:
          - url: "http://site:80"
"""
    index_php = (
        "<?php\n"
        f'echo "<h1>{domaine}</h1><p>Synelia Web Hebergement -- PHP " . phpversion() . "</p>";\n'
    )
    return {
        f"{_RACINE_DOCKER}/docker-compose.yml": compose,
        f"{_RACINE_DOCKER}/traefik-dynamic/site.yml": routage,
        f"{_RACINE_DOCKER}/www/index.php": index_php,
        **_contenus_bases(mdp_bases),
        **_FICHIER_CONTAINERD,
    }


def construire_cloud_init(
    domaine: str,
    version_php: str,
    cle_publique: str | None = None,
    mdp_bases: dict[str, str] | None = None,
) -> str:
    """`#cloud-config` d'une VM OpenStack : Docker, puis `fichiers_vps`."""
    # Clé SSH backend (`assurer_cle_ssh_zone`) : injectée pour root — c'est elle qui permet
    # à `router_sites` d'installer une application supplémentaire après coup, sur une VM
    # déjà en service (cloud-init ne s'exécute qu'au premier démarrage, on ne peut pas
    # revenir en arrière sur une VM déjà créée sans cette clé).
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
        f"{_write_files(fichiers_vps(domaine, version_php, mdp_bases))}"
        "runcmd:\n"
        "  - systemctl daemon-reload\n"
        "  - systemctl enable --now docker\n"
        f"  - [sh, -c, 'cd {_RACINE_DOCKER} && docker compose up -d']\n"
    )


def _compose_bases(mdp_bases: dict[str, str] | None) -> str:
    """Services des moteurs de bases partagés (voir `construire_cloud_init`) : texte vide
    sans mots de passe (VM antérieures, chemins unitaires) — jamais de ports publiés."""
    if not mdp_bases:
        return ""
    mdp_mariadb = mdp_bases.get("mariadb", "")
    mdp_postgres = mdp_bases.get("postgresql", "")
    # Pas de variable pour redis : le mot de passe vit dans `redis.conf` (fichier
    # mono-usage, cf. `_fichiers_bases`), jamais en variable d'environnement.
    return f"""  bases-mariadb:
    image: mariadb:11
    restart: unless-stopped
    command: --bind-address=0.0.0.0
    environment:
      MARIADB_ROOT_PASSWORD: {mdp_mariadb}
    volumes:
      - {_RACINE_DOCKER}/bases/mariadb:/var/lib/mysql
      - {_RACINE_DOCKER}/bases/mariadb-init:/docker-entrypoint-initdb.d:ro
    networks:
      - synelia

  bases-postgres:
    image: postgres:16
    restart: unless-stopped
    environment:
      POSTGRES_PASSWORD: {mdp_postgres}
    volumes:
      - {_RACINE_DOCKER}/bases/postgres:/var/lib/postgresql/data
    networks:
      - synelia

  bases-mysql:
    image: mysql:8
    restart: unless-stopped
    command: --bind-address=0.0.0.0
    environment:
      MYSQL_ROOT_PASSWORD: {mdp_bases.get("mysql", "")}
      MYSQL_ROOT_HOST: "%"
    volumes:
      - {_RACINE_DOCKER}/bases/mysql:/var/lib/mysql
    networks:
      - synelia

  bases-mongodb:
    image: mongo:7
    restart: unless-stopped
    environment:
      MONGO_INITDB_ROOT_USERNAME: root
      MONGO_INITDB_ROOT_PASSWORD: {mdp_bases.get("mongodb", "")}
    volumes:
      - {_RACINE_DOCKER}/bases/mongodb:/data/db
    networks:
      - synelia

  bases-redis:
    image: redis:7
    restart: unless-stopped
    command: redis-server /etc/redis/redis.conf
    volumes:
      - {_RACINE_DOCKER}/bases/redis.conf:/etc/redis/redis.conf:ro
    networks:
      - synelia

"""


def _fichiers_bases(mdp_bases: dict[str, str] | None) -> str:
    return _write_files(_contenus_bases(mdp_bases))


def _contenus_bases(mdp_bases: dict[str, str] | None) -> dict[str, str]:
    """Fichiers boot des moteurs (premier démarrage uniquement) :
    - `bases/mariadb-init/01-root.sql` : garantit `root`@`localhost` ET `root`@`%` avec le
      mot de passe initial — sans lui, la rotation ne peut pas présumer l'existence des
      deux comptes selon les versions d'image ;
    - `bases/redis.conf` : fichier de conf mono-usage (`requirepass`)
      — `CONFIG REWRITE` y persiste la rotation, et sa réécriture reste déterministe.
    Rien sans mots de passe (VM antérieures)."""
    if not mdp_bases:
        return {}
    init_sql = (
        f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{mdp_bases.get('mariadb', '')}';\n"
        f"CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '{mdp_bases.get('mariadb', '')}';\n"
        "ALTER USER 'root'@'%' IDENTIFIED BY "
        f"'{mdp_bases.get('mariadb', '')}';\n"
        "GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION;\n"
        "FLUSH PRIVILEGES;\n"
    )
    redis_conf = (
        # Pas de `bind 127.0.0.1` : dans un conteneur, il ferme redis aux sites eux-mêmes. Le port
        # n'est pas publié, seul le réseau Docker de la VM le joint.
        f"port 6379\nrequirepass {mdp_bases.get('redis', '')}\nsave ''\nappendonly no\n"
    )
    return {
        f"{_RACINE_DOCKER}/bases/mariadb-init/01-root.sql": init_sql,
        f"{_RACINE_DOCKER}/bases/redis.conf": redis_conf,
    }


# ── Moteurs de bases : SQL réel ─────────────────────────────────────────
# Les endpoints `/web/bases` écrivaient seulement des lignes DB (aucun `CREATE DATABASE`
# sur le VPS). Les constructeurs ci-dessous produisent les ordres réels exécutés via SSH
# sur les conteneurs partagés (`bases-mariadb`/`bases-postgres`, cf. `_compose_bases`) —
# fonctions pures, testées partout sans infra. Redis n'a pas de bases nommées : la
# création y est refusée franchement (422, voir `router_bases`), sa gestion passe par la
# rotation du mot de passe.

_MOTIF_IDENTIFIANT_SQL = r"[A-Za-z0-9_$-]+"


def _valider_identifiant_sql(nom: str, quoi: str = "nom") -> str:
    """Garde anti-injection : les identifiants SQL (base, utilisateur) sont bornés au
    charset sûr — le reste est rejeté en validation, jamais échappé à la main."""
    import re

    if not nom or not re.fullmatch(_MOTIF_IDENTIFIANT_SQL, nom):
        raise erreurs.validation(
            f"{quoi} invalide (lettres, chiffres, `_`, `$`, `-` uniquement).",
            champs={quoi: nom},
        )
    return nom


def _sql_chaine(valeur: str) -> str:
    """Littéral chaîne SQL : `'` doublés (seule syntaxe portable mariadb/postgres)."""
    return "'" + valeur.replace("'", "''") + "'"


def sql_creer_base(moteur: str, nom: str, jeu_caracteres: str | None = None) -> list[str]:
    """Ordres de création d'une base — `moteur` parmi `mariadb`/`postgresql`."""
    _valider_identifiant_sql(nom, "nom de base")
    if moteur in ("mariadb", "mysql"):
        charset = jeu_caracteres or "utf8mb4"
        return [f"CREATE DATABASE `{nom}` CHARACTER SET = {_sql_chaine(charset)};"]
    if moteur == "postgresql":
        return [f'CREATE DATABASE "{nom}";']
    raise erreurs.non_porte(f"Le moteur {moteur} ne porte pas de bases nommées.")


def sql_creer_utilisateur(
    moteur: str, utilisateur: str, mot_de_passe: str, base: str, droits: str | None = None
) -> list[str]:
    """Ordres de création d'un utilisateur restreint à `base` (+ `SET PASSWORD` séparé
    pour la rotation, cf. `sql_mot_de_passe_utilisateur`)."""
    _valider_identifiant_sql(utilisateur, "nom d'utilisateur")
    _valider_identifiant_sql(base, "nom de base")
    mdp = _sql_chaine(mot_de_passe)
    # Deux vocabulaires de droits coexistent au contrat (`Utilisateur1.droits` :
    # `tous/lecture/lecture_ecriture` ; `Utilisateur2.droits` : `complet/lecture/ecriture`)
    # — les deux formes pleines donnent `ALL`, le reste `SELECT`.
    pleins = {"complet", "tous"}
    if moteur in ("mariadb", "mysql"):
        priv = "ALL PRIVILEGES" if (droits or "complet") in pleins else "SELECT"
        return [
            f"CREATE USER {_sql_chaine(utilisateur)}@'%' IDENTIFIED BY {mdp};",
            f"GRANT {priv} ON `{base}`.* TO {_sql_chaine(utilisateur)}@'%';",
            "FLUSH PRIVILEGES;",
        ]
    if moteur == "postgresql":
        lecture_seule = (droits or "complet") not in {"complet", "tous"}
        return [
            f'CREATE USER "{utilisateur}" WITH PASSWORD {mdp};',
            f'GRANT CONNECT ON DATABASE "{base}" TO "{utilisateur}";',
            (
                f'GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{utilisateur}";'
                if lecture_seule
                else f'GRANT ALL ON DATABASE "{base}" TO "{utilisateur}";'
            ),
        ]
    raise erreurs.non_porte(f"Le moteur {moteur} ne porte pas d'utilisateurs de base.")


def sql_mot_de_passe_utilisateur(moteur: str, utilisateur: str, mot_de_passe: str) -> list[str]:
    """Rotation du mot de passe d'un utilisateur existant."""
    _valider_identifiant_sql(utilisateur, "nom d'utilisateur")
    mdp = _sql_chaine(mot_de_passe)
    if moteur in ("mariadb", "mysql"):
        return [f"ALTER USER {_sql_chaine(utilisateur)}@'%' IDENTIFIED BY {mdp};"]
    if moteur == "postgresql":
        return [f'ALTER USER "{utilisateur}" WITH PASSWORD {mdp};']
    raise erreurs.non_porte(f"Le moteur {moteur} ne porte pas d'utilisateurs de base.")


def sql_supprimer_base(moteur: str, nom: str) -> list[str]:
    _valider_identifiant_sql(nom, "nom de base")
    if moteur in ("mariadb", "mysql"):
        return [f"DROP DATABASE IF EXISTS `{nom}`;"]
    if moteur == "postgresql":
        return [f'DROP DATABASE IF EXISTS "{nom}";']
    raise erreurs.non_porte(f"Le moteur {moteur} ne porte pas de bases nommées.")


def sql_supprimer_utilisateur(moteur: str, utilisateur: str) -> list[str]:
    _valider_identifiant_sql(utilisateur, "nom d'utilisateur")
    if moteur in ("mariadb", "mysql"):
        return [f"DROP USER IF EXISTS {_sql_chaine(utilisateur)}@'%';"]
    if moteur == "postgresql":
        return [f'DROP USER IF EXISTS "{utilisateur}";']
    raise erreurs.non_porte(f"Le moteur {moteur} ne porte pas d'utilisateurs de base.")


def sql_rotation_root(moteur: str, nouveau: str) -> list[str]:
    """Rotation du mot de passe root du moteur — `root`@`localhost`+`%` garantis par le
    script d'init du premier boot (`_fichiers_bases`), `postgres` natif à l'image."""
    mdp = _sql_chaine(nouveau)
    if moteur in ("mariadb", "mysql"):
        return [
            f"ALTER USER 'root'@'localhost' IDENTIFIED BY {mdp};",
            f"ALTER USER 'root'@'%' IDENTIFIED BY {mdp};",
            "FLUSH PRIVILEGES;",
        ]
    if moteur == "postgresql":
        return [f"ALTER USER postgres WITH PASSWORD {mdp};"]
    raise erreurs.non_porte(f"Le moteur {moteur} ne porte pas de rotation SQL root.")


def commande_redis_rotation(ancien: str, nouveau: str) -> str:
    """Rotation `requirepass` Redis : runtime (`CONFIG SET` + `REWRITE` vers le fichier
    mono-usage) + réécriture déterministe du fichier (source au prochain boot)."""
    conf = f"port 6379\\nrequirepass {nouveau}\\nsave ''\\nappendonly no\\n"
    return (
        f"cd {_RACINE_DOCKER} && "
        f"docker compose exec -T bases-redis redis-cli -a {_coquille(ancien)} "
        f"CONFIG SET requirepass {_coquille(nouveau)} && "
        f"docker compose exec -T bases-redis redis-cli -a {_coquille(nouveau)} "
        "CONFIG REWRITE && "
        f"printf {conf} > {_RACINE_DOCKER}/bases/redis.conf"
    )


def _js_chaine(valeur: str) -> str:
    """Littéral chaîne JavaScript (mongosh) : `"` et `\\` échappés."""
    return '"' + valeur.replace("\\", "\\\\").replace('"', '\\"') + '"'


def mongo_creer_base(moteur: str, nom: str, jeu_caracteres: str | None = None) -> list[str]:
    """MongoDB n'a pas de `CREATE DATABASE` : la base naît avec sa première collection.
    On en crée une d'ancrage (`_synelia`) pour matérialiser la base demandée."""
    _valider_identifiant_sql(nom, "nom de base")
    return [f"db.getSiblingDB({_js_chaine(nom)}).createCollection('_synelia');"]


def mongo_creer_utilisateur(
    moteur: str, utilisateur: str, mot_de_passe: str, base: str, droits: str | None = None
) -> list[str]:
    """Utilisateur restreint à `base` (`read` ou `readWrite` selon les droits)."""
    _valider_identifiant_sql(utilisateur, "nom d'utilisateur")
    _valider_identifiant_sql(base, "nom de base")
    role = "readWrite" if (droits or "complet") in {"complet", "tous"} else "read"
    return [
        f"db.getSiblingDB({_js_chaine(base)}).createUser({{"
        f"user: {_js_chaine(utilisateur)}, pwd: {_js_chaine(mot_de_passe)}, "
        f"roles: [{{role: {_js_chaine(role)}, db: {_js_chaine(base)}}}]}});"
    ]


def mongo_mot_de_passe_utilisateur(moteur: str, utilisateur: str, mot_de_passe: str) -> list[str]:
    _valider_identifiant_sql(utilisateur, "nom d'utilisateur")
    return [
        f"db.getSiblingDB('admin').updateUser({_js_chaine(utilisateur)}, "
        f"{{pwd: {_js_chaine(mot_de_passe)}}});"
    ]


def mongo_supprimer_base(moteur: str, nom: str) -> list[str]:
    _valider_identifiant_sql(nom, "nom de base")
    return [f"db.getSiblingDB({_js_chaine(nom)}).dropDatabase();"]


def mongo_supprimer_utilisateur(moteur: str, utilisateur: str) -> list[str]:
    _valider_identifiant_sql(utilisateur, "nom d'utilisateur")
    return [f"db.getSiblingDB('admin').dropUser({_js_chaine(utilisateur)});"]


def mongo_rotation_root(moteur: str, nouveau: str) -> list[str]:
    return [f"db.getSiblingDB('admin').updateUser('root', {{pwd: {_js_chaine(nouveau)}}});"]


# ── Dispatch générique (SQL ou JS selon le moteur) ──────────────────────────
# Les routeurs appellent ces fonctions : mariadb/mysql/postgresql renvoient des
# ordres SQL, mongodb des ordres mongosh. Redis n'a pas de bases nommées (422 franc).


def ordres_creer_base(moteur: str, nom: str, jeu_caracteres: str | None = None) -> list[str]:
    if moteur == "mongodb":
        return mongo_creer_base(moteur, nom, jeu_caracteres)
    return sql_creer_base(moteur, nom, jeu_caracteres)


def ordres_creer_utilisateur(
    moteur: str, utilisateur: str, mot_de_passe: str, base: str, droits: str | None = None
) -> list[str]:
    if moteur == "mongodb":
        return mongo_creer_utilisateur(moteur, utilisateur, mot_de_passe, base, droits)
    return sql_creer_utilisateur(moteur, utilisateur, mot_de_passe, base, droits)


def ordres_mot_de_passe_utilisateur(moteur: str, utilisateur: str, mot_de_passe: str) -> list[str]:
    if moteur == "mongodb":
        return mongo_mot_de_passe_utilisateur(moteur, utilisateur, mot_de_passe)
    return sql_mot_de_passe_utilisateur(moteur, utilisateur, mot_de_passe)


def ordres_supprimer_base(moteur: str, nom: str) -> list[str]:
    if moteur == "mongodb":
        return mongo_supprimer_base(moteur, nom)
    return sql_supprimer_base(moteur, nom)


def ordres_supprimer_utilisateur(moteur: str, utilisateur: str) -> list[str]:
    if moteur == "mongodb":
        return mongo_supprimer_utilisateur(moteur, utilisateur)
    return sql_supprimer_utilisateur(moteur, utilisateur)


def ordres_rotation_root(moteur: str, nouveau: str) -> list[str]:
    if moteur == "mongodb":
        return mongo_rotation_root(moteur, nouveau)
    return sql_rotation_root(moteur, nouveau)


def _client_moteur(moteur: str) -> tuple[str, str]:
    """(service compose, préfixe client) pour exécuter du SQL dans le conteneur moteur.
    `$MDB_MDP` est propagé dans le conteneur par `-e MDB_MDP` (cf. `commande_sql_bases`) —
    chaque préfixe doit donc réellement s'authentifier avec, jamais compter sur un root
    sans mot de passe (mariadb/mysql : `-p`, sans espace, valeur non loguée dans `ps`
    puisque lue depuis l'environnement ; postgresql : `psql` n'a pas de flag mot de passe,
    `PGPASSWORD` est la voie standard)."""
    if moteur == "mariadb":
        return ("bases-mariadb", 'mariadb -uroot -p"$MDB_MDP"')
    if moteur == "mysql":
        return ("bases-mysql", 'mysql -uroot -p"$MDB_MDP"')
    if moteur == "postgresql":
        return ("bases-postgres", 'PGPASSWORD="$MDB_MDP" psql -U postgres -v ON_ERROR_STOP=1')
    raise erreurs.non_porte(f"Le moteur {moteur} ne porte pas de bases nommées.")


def commande_sql_bases(moteur: str, mdp_root: str, ordres: list[str]) -> str:
    """Commande shell (exécutée via SSH sur le VPS) lançant `ordres` dans le conteneur
    moteur — mot de passe root en variable d'environnement (jamais en clair dans
    `ps`), SQL passé par stdin (pas de contrainte de quoting du shell distant).
    `-e MDB_MDP` propage la variable du shell hôte (SSH) au conteneur : sans lui, la
    variable posée avant `docker compose exec` reste invisible dedans et `_client_moteur`
    s'authentifie contre un mot de passe vide (constaté en direct : 1045 Access denied)."""
    service, client = _client_moteur(moteur)
    return (
        f"cd {_RACINE_DOCKER} && "
        f"MDB_MDP={_coquille(mdp_root)} "
        f"docker compose exec -T -e MDB_MDP {service} sh -c {_coquille(client + ' < /dev/stdin')} <<'SYNELIA_SQL'\n"
        + "\n".join(ordres)
        + "\nSYNELIA_SQL"
    )


def commande_mongo_bases(moteur: str, mdp_root: str, ordres: list[str]) -> str:
    """Commandes mongosh (JS) — mot de passe root en variable d'environnement, script
    passé par stdin (`mongosh --file /dev/stdin`), jamais en argument visible."""
    script = "\n".join(ordres)
    return (
        f"cd {_RACINE_DOCKER} && "
        f"MDB_MDP={_coquille(mdp_root)} "
        "docker compose exec -T -e MDB_MDP bases-mongodb "
        'sh -c \'mongosh --quiet -u root -p "$MDB_MDP" --authenticationDatabase admin '
        "--file /dev/stdin' <<'SYNELIA_JS'\n" + script + "\nSYNELIA_JS"
    )


def commande_bases(moteur: str, mdp_root: str, ordres: list[str]) -> str:
    """Commande d'application des ordres, selon le moteur (SQL ou JS)."""
    if moteur == "mongodb":
        return commande_mongo_bases(moteur, mdp_root, ordres)
    return commande_sql_bases(moteur, mdp_root, ordres)


def _coquille(valeur: str) -> str:
    """Échappement shell POSIX (guillemet simple) pour les interpolations de
    `commande_sql_bases` — les mots de passe clients sont arbitraires."""
    return "'" + valeur.replace("'", "'\\''") + "'"


async def executer_sql_bases(
    ctx: Contexte, hebergement_id: str, moteur: str, ordres: list[str]
) -> None:
    """Exécute `ordres` (SQL ou mongosh) sur le moteur partagé du VPS. `SshSimule` :
    no-op documenté (tests, aucune infra) — l'appelant persiste alors sa ligne comme
    avant. `SshReel` sans IP/clé/mot de passe root : échec franc, jamais de ligne
    fantôme. Toute erreur SSH remonte en `amont_indisponible` (424), jamais en 500."""
    if not (await acces_vps(ctx, hebergement_id)).reel:
        return
    mdp_root = (await _secrets(ctx, hebergement_id)).get(f"mdp_bases_{moteur}")
    if not mdp_root:
        raise erreurs.amont_indisponible(
            "bases (SSH)",
            "Mot de passe root indisponible pour ce VPS : exécution impossible.",
        )
    await executer_commande_vps(ctx, hebergement_id, commande_bases(moteur, mdp_root, ordres))


class VpsSsh:
    """Un VPS joint par SSH (`amont_ssh()` : no-op documenté en simulation). Appels bloquants
    déchargés via `asyncio.to_thread`, sans quoi un `docker compose up` lent gèlerait l'API."""

    def __init__(self, ip: str, cle_privee: str) -> None:
        self.ip, self.cle = ip, cle_privee
        self.reel = isinstance(amont_ssh(), SshReel)

    async def executer(self, commande: str) -> str:
        return await asyncio.to_thread(amont_ssh().executer, self.ip, self.cle, commande)

    lire_sortie = executer

    async def ecrire(self, fichiers: dict[str, str]) -> None:
        for chemin, contenu in fichiers.items():
            await asyncio.to_thread(amont_ssh().ecrire_fichier, self.ip, self.cle, chemin, contenu)


async def acces_vps(ctx: Contexte, hebergement_id: str) -> VpsSsh | vps_pve.VpsPve:
    """De quoi piloter le serveur d'un hébergement, là où il vit : agent invité sur Proxmox,
    SSH sur OpenStack. Échec franc (424) si l'accès manque en réel ; en simulation, `reel` est
    faux et aucun appel ne part."""
    secrets = await _secrets(ctx, hebergement_id)
    if vps_pve.ici(secrets):
        return vps_pve.VpsPve(await vps_pve.pilote_hote(ctx), secrets["serveur_id"])
    h = await depot.obtenir(ctx, hebergement_id)
    cle_privee = (await zone_vps_secrets(ctx)).get("ssh_prive")
    ip = await ip_gestion_hebergement(ctx, h)
    vps = VpsSsh(ip or "", cle_privee or "")
    if vps.reel and (not cle_privee or not ip):
        raise erreurs.amont_indisponible(
            "hébergement (SSH)",
            "Aucune IP de gestion SSH backend disponible pour cette VM : soit la zone VPS n'est "
            "pas encore initialisée, soit cette VM a été créée avant le câblage SSH/IP "
            "flottante (non rattrapable a posteriori).",
        )
    return vps


async def installer_stack(
    ctx: Contexte,
    hebergement: m.Hebergement,
    prefixe: str,
    id_: str,
    compose: str,
    routage: str,
    fichiers: dict[str, str],
) -> VpsSsh | vps_pve.VpsPve:
    """Installe une application Docker (`site` ou `drive`) sur un VPS déjà en service : son
    compose, ses fichiers, sa route Traefik locale, puis ses conteneurs."""
    vps = await acces_vps(ctx, hebergement.id)
    if isinstance(vps, VpsSsh) and vps.reel:
        sid = await serveur_id(ctx, hebergement.id)
        if await asyncio.to_thread(amont().statut_serveur, sid) == "absente":
            raise erreurs.amont_indisponible(
                "hébergement (VM)",
                "La VM de cet hébergement n'existe plus côté OpenStack (supprimée hors "
                "bande) : l'enregistrement est orphelin, à nettoyer avant de réessayer.",
            )
    racine = f"{_RACINE_SITES}/{id_}"
    await vps.ecrire(
        {
            f"{racine}/docker-compose.yml": compose,
            **fichiers,
            f"{_RACINE_DOCKER}/traefik-dynamic/{prefixe}-{id_}.yml": routage,
        }
    )
    await vps.executer(f"cd {racine} && docker compose up -d")
    return vps


async def retirer_stack(ctx: Contexte, hebergement_id: str | None, prefixe: str, id_: str) -> None:
    """Pendant d'`installer_stack`. Sans hébergement ou sans accès : rien à retirer."""
    if not hebergement_id or await depot.trouver(ctx, hebergement_id) is None:
        return
    try:
        vps = await acces_vps(ctx, hebergement_id)
    except erreurs.AppError:
        return
    racine = f"{_RACINE_SITES}/{id_}"
    await vps.executer(
        f"cd {racine} && docker compose down -v; rm -rf {racine} "
        f"{_RACINE_DOCKER}/traefik-dynamic/{prefixe}-{id_}.yml"
    )


async def router_hote(ctx: Contexte, hebergement_id: str, cle: str, hote: str) -> str:
    """Route `hote` vers le VPS depuis l'entrée publique partagée ; rend la policy L7 à garder
    pour `derouter_hote` (vide sur Proxmox : l'entrée relit ses routes, rangées par `cle`)."""
    secrets = await _secrets(ctx, hebergement_id)
    if vps_pve.ici(secrets):
        await vps_pve.hote_pve.publier_route(
            ctx, f"{hebergement_id}_{cle}", hote, secrets.get("ip_privee") or ""
        )
        return ""
    zone = await zone_vps_secrets(ctx)
    regle = await asyncio.to_thread(
        amont_network().ajouter_regle_hote,
        listener_id=zone.get("lb_listener_id"),
        loadbalancer_id=zone.get("lb_id"),
        pool_id=secrets.get("lb_pool_id"),
        hote=hote,
    )
    return regle["policy_id"]


async def derouter_hote(
    ctx: Contexte, hebergement_id: str | None, cle: str, policy_id: str | None
) -> None:
    if policy_id:
        lb_id = (await zone_vps_secrets(ctx)).get("lb_id")
        await asyncio.to_thread(
            amont_network().supprimer_regle_hote, policy_id, loadbalancer_id=lb_id
        )
    elif hebergement_id and vps_pve.ici(await _secrets(ctx, hebergement_id)):
        await vps_pve.hote_pve.retirer_route(ctx, f"{hebergement_id}_{cle}")


async def publier_hote(ctx: Contexte, hebergement_id: str, hote: str) -> None:
    """Ouvre `hote` sur l'entrée publique, au-delà du load balancer partagé."""
    from synelia.modules.projets import entree_dev01

    ip = None
    if vps_pve.ici(await _secrets(ctx, hebergement_id)):
        ip = (await zone_vps_secrets(ctx)).get("paas_vip")
    await asyncio.to_thread(entree_dev01.publier_site_web, hote, ip)


async def attendre_reponse(ctx: Contexte, hebergement_id: str, hote: str) -> None:
    """Attend que l'application réponde vraiment sur son VPS, à travers sa route Traefik. Dix
    minutes : PrestaShop et Nextcloud s'installent au premier démarrage. Une page 4xx/5xx est
    un échec : `docker compose up` réussit aussi quand l'application, elle, ne marche pas."""
    vps = await acces_vps(ctx, hebergement_id)
    commande = f"curl -fsS -o /dev/null -m 20 -H {shlex.quote(f'Host: {hote}')} http://127.0.0.1/"
    for _ in range(60):
        try:
            await vps.executer(commande)
            return
        except Exception as exc:  # noqa: BLE001 — SSH, agent invité ou curl : on réessaie
            dernier = str(exc)
        await asyncio.sleep(10)
    raise erreurs.amont_indisponible(
        "hébergement", f"« {hote} » ne répond pas après son installation : {dernier[:200]}"
    )


def _ssh_encore_indisponible(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        x in msg
        for x in (
            "connection refused",
            "timed out",
            "timeout",
            "not connected",
            "no route to host",
            "authentication failed",
            "error reading ssh protocol banner",
            "connection reset",
            "eof",
            "no such file",
            "cannot connect to the docker daemon",
            "is the docker daemon running",
            "unable to connect to port",
        )
    )


async def executer_commande_vps(ctx: Contexte, hebergement_id: str, commande: str) -> None:
    """Exécute une commande shell brute sur le VPS (rotation redis, maintenance…) —
    même discipline que `executer_sql_bases` : no-op simulé, 424 franc en réel."""
    vps = await acces_vps(ctx, hebergement_id)
    if not vps.reel:
        return
    dernier: Exception | None = None
    for tentative in range(24):
        try:
            await vps.executer(commande)
            return
        except Exception as exc:  # noqa: BLE001 — paramiko et co : 424 franc, pas 500
            from synelia_kernel import erreurs as _e

            if isinstance(exc, _e.AppError):
                raise
            dernier = exc
            if tentative < 23 and _ssh_encore_indisponible(exc):
                await asyncio.sleep(10)
                continue
            break
    assert dernier is not None
    raise erreurs.amont_indisponible("VPS (SSH)", str(dernier)[:200]) from None


# ── Export / import réels des bases ─────────────────────────────────────────
# Le dump est produit dans le conteneur moteur (`mariadb-dump`/`mysqldump`/`pg_dump`/
# `mongodump`), encodé en base64 sur le VPS (canal SSH texte), décodé ici puis déposé
# dans le stockage objet (MinIO, bucket dédié). L'import fait l'inverse : l'archive est
# lue depuis MinIO, écrite en base64 sur le VPS, puis restaurée. Redis n'a pas de bases
# nommées (422 franc). En simulation, aucun VPS : un contenu factice est déposé/relu
# (le flux export→import reste testable de bout en bout sans infra).

BUCKET_SAUVEGARDES_BASES = "synelia-sauvegardes-bases"

_EXTENSIONS = {"sql": "sql", "sql_gz": "sql.gz", "csv": "csv"}


def commande_export_base(moteur: str, base: str, mdp_root: str) -> str:
    """Dump de `base`, encodé base64 sur stdout (canal SSH texte)."""
    _valider_identifiant_sql(base, "nom de base")
    if moteur == "mongodb":
        return (
            f"cd {_RACINE_DOCKER} && "
            f"MDB_MDP={_coquille(mdp_root)} "
            "docker compose exec -T -e MDB_MDP bases-mongodb "
            "sh -c 'mongodump --archive --gzip --db "
            f'{_coquille(base)} -u root -p "$MDB_MDP" --authenticationDatabase admin\' | base64 -w0'
        )
    service, _ = _client_moteur(moteur)
    if moteur == "postgresql":
        # `--clean` : l'import remplace une base déjà peuplée, comme les `DROP TABLE` de mysqldump.
        dump = f"pg_dump -U postgres --clean --if-exists {_coquille(base)}"
        env = 'PGPASSWORD="$MDB_MDP"'
    else:
        binaire = "mariadb-dump" if moteur == "mariadb" else "mysqldump"
        dump = f"{binaire} -uroot {_coquille(base)}"
        env = 'MYSQL_PWD="$MDB_MDP"'
    return (
        f"cd {_RACINE_DOCKER} && export MDB_MDP={_coquille(mdp_root)} && "
        f"docker compose exec -T -e {env} {service} sh -c {_coquille(dump)} | base64 -w0"
    )


def commande_import_base(moteur: str, base: str, mdp_root: str) -> str:
    """Restaure `base` depuis `/srv/synelia/bases/import.b64` (écrit par SFTP)."""
    _valider_identifiant_sql(base, "nom de base")
    fichier = f"{_RACINE_DOCKER}/bases/import.b64"
    if moteur == "mongodb":
        return (
            f"cd {_RACINE_DOCKER} && base64 -d < {fichier} | "
            f"MDB_MDP={_coquille(mdp_root)} "
            "docker compose exec -T -e MDB_MDP bases-mongodb "
            'sh -c \'mongorestore --archive --gzip --drop -u root -p "$MDB_MDP" '
            "--authenticationDatabase admin'"
        )
    service, _ = _client_moteur(moteur)
    if moteur == "postgresql":
        env = 'PGPASSWORD="$MDB_MDP"'
        # La base cible doit exister : `pg_dump` ne la crée pas au restore.
        creer = (
            # `base` est borné par `_valider_identifiant_sql` (charset sûr) — pas d'injection.
            f"docker compose exec -T -e {env} {service} psql -U postgres -tc "  # noqa: S608
            f"\"SELECT 1 FROM pg_database WHERE datname='{base}'\" | grep -q 1 || "
            f"docker compose exec -T -e {env} {service} createdb -U postgres {_coquille(base)} && "
        )
        restore = f"psql -U postgres -v ON_ERROR_STOP=1 -d {_coquille(base)}"
    else:
        env = 'MYSQL_PWD="$MDB_MDP"'
        binaire = "mariadb" if moteur == "mariadb" else "mysql"  # l'image mariadb n'a plus `mysql`
        creer = (
            f"docker compose exec -T -e {env} {service} {binaire} -uroot "
            f"-e 'CREATE DATABASE IF NOT EXISTS `{base}`' && "
        )
        restore = f"{binaire} -uroot {_coquille(base)}"
    return (
        f"cd {_RACINE_DOCKER} && export MDB_MDP={_coquille(mdp_root)} && "
        f"{creer}base64 -d < {fichier} | "
        f"docker compose exec -T -e {env} {service} sh -c {_coquille(restore)}"
    )


async def _mdp_root(ctx: Contexte, hebergement_id: str, moteur: str) -> str:
    try:
        secrets_h = await depot.secrets(ctx, hebergement_id)
    except Exception:  # noqa: BLE001
        secrets_h = {}
    mdp = secrets_h.get(f"mdp_bases_{moteur}")
    if not mdp:
        raise erreurs.amont_indisponible(
            "bases (SSH)", "Mot de passe root indisponible pour ce VPS."
        )
    return mdp


def _cle_archive(hebergement_id: str, base: str, format_: str, moteur: str) -> str:
    ext = "archive.gz" if moteur == "mongodb" else _EXTENSIONS.get(format_, "sql")
    horodatage = maintenant().strftime("%Y%m%dT%H%M%SZ")
    return f"bases/{hebergement_id}/{base}-{horodatage}.{ext}"


async def exporter_base(
    ctx: Contexte, hebergement_id: str, moteur: str, base: str, format_: str = "sql"
) -> str:
    """Exporte `base` et dépose l'archive dans MinIO ; renvoie la clé d'archive
    (l'interface la présente comme `archiveId`). Redis : 422 franc."""
    if moteur == "redis":
        raise erreurs.non_porte("Redis n'a pas de bases nommées : export sans objet.")
    from synelia.modules.stockage.service import amont_objet

    cle = _cle_archive(hebergement_id, base, format_, moteur)
    vps = await acces_vps(ctx, hebergement_id)
    if not vps.reel:
        contenu = f"-- export simulé de {base} ({moteur})\n".encode()
    else:
        import base64

        mdp = await _mdp_root(ctx, hebergement_id, moteur)
        try:
            sortie = await vps.lire_sortie(commande_export_base(moteur, base, mdp))
        except Exception as exc:  # noqa: BLE001
            from synelia_kernel import erreurs as _e

            if isinstance(exc, _e.AppError):
                raise
            raise erreurs.amont_indisponible("bases (SSH)", str(exc)[:200]) from None
        contenu = base64.b64decode((sortie or "").strip() or b"")
        if not contenu:  # le tube `dump | base64` rend 0 même quand le dump échoue
            raise erreurs.amont_indisponible(
                "bases", f"L'export de « {base} » est vide : le moteur a refusé la lecture."
            )
    await asyncio.to_thread(
        amont_objet().deposer_objet,
        BUCKET_SAUVEGARDES_BASES,
        cle,
        contenu,
        "application/octet-stream",
    )
    return cle


async def importer_base(
    ctx: Contexte, hebergement_id: str, moteur: str, base: str, archive_id: str
) -> None:
    """Restaure `base` depuis l'archive MinIO `archive_id`. Archive absente : 404 ;
    Redis : 422 franc ; VPS injoignable en réel : 424."""
    if moteur == "redis":
        raise erreurs.non_porte("Redis n'a pas de bases nommées : import sans objet.")
    from synelia.modules.stockage.service import amont_objet

    contenu = await asyncio.to_thread(
        amont_objet().recuperer_objet, BUCKET_SAUVEGARDES_BASES, archive_id
    )
    if contenu is None:
        raise erreurs.introuvable("Archive", archive_id)
    vps = await acces_vps(ctx, hebergement_id)
    if not vps.reel:
        return
    import base64

    mdp = await _mdp_root(ctx, hebergement_id, moteur)
    archive = f"{_RACINE_DOCKER}/bases/import.b64"
    await vps.ecrire({archive: base64.b64encode(contenu).decode()})
    try:
        await vps.executer(commande_import_base(moteur, base, mdp))
    except Exception as exc:  # noqa: BLE001
        from synelia_kernel import erreurs as _e

        if isinstance(exc, _e.AppError):
            raise
        raise erreurs.amont_indisponible("bases (SSH)", str(exc)[:200]) from None


def ip_privee(hebergement_id: str) -> str:
    return f"10.{hash(hebergement_id) % 250}.0.{hash('web') % 250 + 2}"


# ── Comptes FTP/SFTP (conteneurs Docker sur le VPS) ─────────────────────────
# Le VPS héberge les serveurs de fichiers dans des conteneurs dédiés (projet
# `/srv/synelia/fichiers`), comme les moteurs de bases et les sites : deux services
# `sftp` (atmoz/sftp) et `ftp` (alpine-ftp-server), dont les comptes sont **déclaratifs**
# — on régénère `users.conf`/`USERS` depuis la base puis `docker compose up -d`
# (idempotent, recrée ce qui change). Chaque compte SFTP est chrooté dans SON dossier
# (montage host → `/home/<utilisateur>`) : jamais l'arborescence entière du VPS.
# Aucun mot de passe n'apparaît en ligne de commande (fichiers écrits par SSH, puis
# compose les monte) ; les builders ci-dessous sont purs et testés hors infra.

_PROTO_FICHIERS = ("ftp", "sftp", "ftps")
_PROTO_FICHIERS_ACTIFS = ("sftp",)  # FTP/FTPS désactivés produit — SFTP seulement
_PORT_SFTP_VM = 2222


def valider_protocoles_compte(protocoles: list[str]) -> list[str]:
    """N'accepte que SFTP ; rejette FTP/FTPS tant que le produit ne les rouvre pas."""
    if not protocoles:
        raise erreurs.validation(
            "Au moins un protocole est requis.",
            champs={"protocoles": "Obligatoire."},
        )
    interdits = [p for p in protocoles if p not in _PROTO_FICHIERS_ACTIFS]
    if interdits:
        raise erreurs.validation(
            "Seul SFTP est disponible pour le transfert de fichiers.",
            champs={"protocoles": f"Non pris en charge : {', '.join(interdits)}."},
        )
    return list(protocoles)


def normaliser_acces_transfert(acces: m.Acces) -> m.Acces:
    """FTP/FTPS toujours fermés côté produit (champs conservés pour compatibilité contrat)."""
    return acces.model_copy(update={"ftp": False, "ftps": False})


_RACINE_SITES = f"{_RACINE_DOCKER}/sites"


def _racine_compte(racine: str | None) -> str:
    """Chemin hôte exposé au compte : la racine demandée si elle vit déjà sous
    `_RACINE_DOCKER`, sinon la racine web par défaut du VPS (le client ne connaît pas
    l'arborescence interne du serveur)."""
    if racine and racine.startswith(_RACINE_DOCKER):
        return racine.rstrip("/")
    if racine and not racine.startswith("/"):
        return f"{_RACINE_DOCKER}/{racine.strip('/')}"
    return _RACINE_SITES


def _volumes_sftp_compte(compte: dict[str, Any]) -> str:
    """Montages SFTP : racine `sites` → accès à tous les sites installés + dossier `www` initial."""
    u = _utilisateur_sur(compte["utilisateur"])
    racine = _racine_compte(compte.get("racine"))
    if racine in (_RACINE_SITES, f"{_RACINE_SITES}/"):
        return (
            f"      - {_RACINE_SITES}:/home/{u}/sites\n      - {_RACINE_DOCKER}/www:/home/{u}/www"
        )
    return f"      - {racine}:/home/{u}"


def _utilisateur_sur(utilisateur: str) -> str:
    """Nom d'utilisateur système sûr (charset borné) — jamais d'injection shell."""
    import re

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", utilisateur or ""):
        raise erreurs.validation(
            "Nom d'utilisateur invalide (lettres, chiffres, `_`, `-` ; 32 max).",
            champs={"utilisateur": utilisateur},
        )
    return utilisateur


def construire_users_sftp(comptes: list[dict[str, Any]]) -> str:
    """`users.conf` d'atmoz/sftp : `user:mot_de_passe:uid:gid` (uid/gid fixes pour que
    les fichiers restent lisibles par les conteneurs applicatifs du VPS). Un compte sans
    mot de passe (clés SSH seules) reçoit `e` (mot de passe vide, auth par clé)."""
    lignes = []
    for c in comptes:
        if "sftp" not in (c.get("protocoles") or []):
            continue
        u = _utilisateur_sur(c["utilisateur"])
        mdp = c.get("mot_de_passe") or "e"
        lignes.append(f"{u}:{mdp}:1000:1000")
    return "\n".join(lignes) + ("\n" if lignes else "")


def construire_users_ftp(comptes: list[dict[str, Any]]) -> str:
    """`USERS` d'alpine-ftp-server : `utilisateur|mot_de_passe|chemin`, séparés par `;`.
    Un compte sans mot de passe n'est pas exposé en FTP (le protocole l'exige) — il reste
    accessible en SFTP par clé."""
    entrees = []
    for c in comptes:
        protos = c.get("protocoles") or []
        if not ({"ftp", "ftps"} & set(protos)):
            continue
        if not c.get("mot_de_passe"):
            continue
        u = _utilisateur_sur(c["utilisateur"])
        entrees.append(f"{u}|{c['mot_de_passe']}|{_racine_compte(c.get('racine'))}")
    return ";".join(entrees)


def _compose_fichiers(comptes: list[dict[str, Any]]) -> str:
    """`docker-compose.yml` du projet `fichiers` : un conteneur SFTP chrooté par compte
    (montage host → `/home/<utilisateur>`) et un conteneur FTP. Les comptes inactifs ne
    figurent pas (retirer un compte = régénérer sans lui puis `up -d`)."""
    sftp = [c for c in comptes if "sftp" in (c.get("protocoles") or [])]
    ftp = [c for c in comptes if {"ftp", "ftps"} & set(c.get("protocoles") or [])]
    volumes_sftp = "\n".join(_volumes_sftp_compte(c) for c in sftp)
    services = ""
    if sftp:
        services += f"""  sftp:
    image: atmoz/sftp:latest
    restart: unless-stopped
    ulimits:
      nofile: 65536  # au-delà, ce sshd passe des minutes à fermer des descripteurs
    ports:
      - "2222:22"
    volumes:
      - {_RACINE_DOCKER}/fichiers/users.conf:/etc/sftp/users.conf:ro
{volumes_sftp}

"""
    if ftp:
        services += f"""  ftp:
    image: delfer/alpine-ftp-server:latest
    restart: unless-stopped
    ports:
      - "21:21"
      - "21000-21010:21000-21010"
    environment:
      USERS: "{construire_users_ftp(comptes)}"
    volumes:
      - {_RACINE_DOCKER}:{_RACINE_DOCKER}

"""
    return "services:\n" + (services or "  # aucun compte de fichiers actif\n")


def fichiers_comptes(comptes: list[dict[str, Any]]) -> dict[str, str]:
    """Fichiers à écrire sur le VPS (chemin → contenu) pour le projet `fichiers` :
    `users.conf` (SFTP) et `docker-compose.yml`. Écrits par SFTP (`ecrire_fichier`),
    jamais interpolés dans une commande shell — un mot de passe ne doit pas apparaître
    dans une ligne de commande distante (`ps`, journal d'exécution)."""
    racine = f"{_RACINE_DOCKER}/fichiers"
    return {
        f"{racine}/users.conf": construire_users_sftp(comptes),
        f"{racine}/docker-compose.yml": _compose_fichiers(comptes),
    }


def commande_demarrer_fichiers() -> str:
    """Démarrage idempotent du projet `fichiers` (recrée ce qui a changé)."""
    return (
        f"mkdir -p {_RACINE_DOCKER}/fichiers && "
        f"cd {_RACINE_DOCKER}/fichiers && docker compose up -d"
    )


def _filtrer_comptes_selon_acces(
    comptes: list[dict[str, Any]], acces: m.Acces
) -> list[dict[str, Any]]:
    """Ne provisionne que les protocoles réellement ouverts sur l'hébergement."""
    out: list[dict[str, Any]] = []
    for c in comptes:
        protos = [p for p in (c.get("protocoles") or []) if p in _PROTO_FICHIERS]
        protos = [p for p in protos if p == "sftp" and acces.sftp]
        if protos:
            out.append({**c, "protocoles": protos})
    return out


async def appliquer_comptes_fichiers(ctx: Contexte, hebergement_id: str) -> None:
    """Régénère et applique les comptes FTP/SFTP du VPS depuis la base (appelé après
    toute création/modification/suppression de compte). `SshSimule` : no-op documenté ;
    `SshReel` sans accès : échec franc (424) — jamais un compte annoncé sans serveur."""
    h = await depot.obtenir(ctx, hebergement_id)
    comptes = []
    for c in await depot_comptes.tous(ctx, parent_id=hebergement_id):
        try:
            secrets_c = await depot_comptes.secrets(ctx, c.id)
        except Exception:  # noqa: BLE001
            secrets_c = {}
        comptes.append(
            {
                "utilisateur": c.utilisateur,
                "mot_de_passe": secrets_c.get("mot_de_passe"),
                "racine": c.racine,
                "protocoles": c.protocoles,
            }
        )
    comptes = _filtrer_comptes_selon_acces(comptes, h.acces)
    vps = await acces_vps(ctx, hebergement_id)
    if not vps.reel:
        return
    await vps.ecrire(fichiers_comptes(comptes))
    try:
        await vps.executer(commande_demarrer_fichiers())
        await vps.executer(
            # Un Drive Nextcloud tourne en www-data (33) : lui rendre son `www` casse l'écriture de config.
            f"find {_RACINE_SITES} -path '*/www' -type d -exec sh -c "
            f'\'grep -q nextcloud "$(dirname "$1")/docker-compose.yml" 2>/dev/null '
            f'|| chown -R 1000:1000 "$1"\' _ {{}} \\; '
            f"2>/dev/null; chown -R 1000:1000 {_RACINE_DOCKER}/www 2>/dev/null || true",
        )
    except Exception as exc:  # noqa: BLE001 — paramiko et co : 424 franc, pas 500
        from synelia_kernel import erreurs as _e

        if isinstance(exc, _e.AppError):
            raise
        raise erreurs.amont_indisponible("comptes de fichiers (SSH)", str(exc)[:200]) from None


async def serveur_id(ctx: Contexte, hebergement_id: str, travail: Travail | None = None) -> str:
    """Identifiant Nova du serveur : dans les secrets (posé à la création), sinon le travail."""
    if travail and travail.contexte.get("serveur_id"):
        return str(travail.contexte["serveur_id"])
    try:
        sec = await depot.secrets(ctx, hebergement_id)
    except Exception:  # noqa: BLE001
        sec = {}
    return str(sec.get("serveur_id") or hebergement_id)


async def appliquer_acces_ssh(ctx: Contexte, hebergement_id: str, ssh_actif: bool) -> None:
    """Ouvre ou retire réellement la règle réseau TCP/22 selon `acces.ssh` — sans cet appel,
    `PUT .../acces` ne faisait que mentir : `assurer_regle_ssh` est posée sans condition à la
    création de la VM (`etape` index 1 de `ExecuteurHebergementCreer`), donc le port restait
    ouvert quoi que dise le drapeau en base, dans un sens comme dans l'autre."""
    if vps_pve.ici(await _secrets(ctx, hebergement_id)):
        if ssh_actif:
            raise erreurs.non_porte(
                "SSH : ce serveur n'a pas d'adresse publique propre sur ce socle. Le SFTP reste "
                "disponible.",
                "ip_dediee",
            )
        return
    sid = await serveur_id(ctx, hebergement_id)
    n = amont_network()
    if ssh_actif:
        await asyncio.to_thread(n.assurer_regle_ssh, sid)
    else:
        await asyncio.to_thread(n.retirer_regle_ssh, sid)


async def appliquer_acces_sftp(ctx: Contexte, hebergement_id: str, sftp_actif: bool) -> m.Acces:
    """SFTP : conteneur `atmoz/sftp` sur la VM (port 2222) + entrée edge dev01 (port TCP
    public aléatoire → FIP:2222), même mécanique que OpenVPN sur dev01."""
    from synelia.modules.web_hebergement import sftp_dev01

    h = await depot.obtenir(ctx, hebergement_id)
    acces = h.acces
    try:
        secrets = await depot.secrets(ctx, hebergement_id)
    except Exception:  # noqa: BLE001
        secrets = {}
    if vps_pve.ici(secrets):
        hote = port = None
        if sftp_actif:
            hote, port = await vps_pve.hote_pve.ouvrir_sftp(
                ctx, hebergement_id, secrets.get("ip_privee") or ""
            )
        else:
            await vps_pve.hote_pve.fermer_hebergement(ctx, hebergement_id, sftp_seul=True)
        return acces.model_copy(update={"portSftp": port, "hoteTransfert": hote})
    dest = secrets.get("ssh_ip") or (h.serveur.ip if h.serveur.ip else None)
    sid = secrets.get("serveur_id")
    n = amont_network()

    if sftp_actif:
        if sid:
            await asyncio.to_thread(n.assurer_regle_port, str(sid), _PORT_SFTP_VM)
        port_existant = acces.portSftp or secrets.get("sftp_edge_port")
        host = acces.hoteTransfert or secrets.get("sftp_edge_host")
        if dest and not port_existant:
            host, port = await asyncio.to_thread(sftp_dev01.exposer_sftp, str(dest))
            await depot.definir_secrets(
                ctx,
                hebergement_id,
                {
                    "sftp_edge_port": str(port),
                    "sftp_edge_host": host,
                    "sftp_edge_dest": str(dest),
                },
            )
            port_existant = port
        elif dest and port_existant and not host:
            host = sftp_dev01.hote_public_transfert()
        acces = acces.model_copy(
            update={
                "portSftp": int(port_existant) if port_existant else None,
                "hoteTransfert": host,
            }
        )
    else:
        port = secrets.get("sftp_edge_port")
        if port and dest:
            await asyncio.to_thread(sftp_dev01.retirer_sftp, int(port), str(dest))
        if sid:
            await asyncio.to_thread(n.retirer_regle_port, str(sid), _PORT_SFTP_VM)
        await depot.definir_secrets(
            ctx,
            hebergement_id,
            {"sftp_edge_port": "", "sftp_edge_host": "", "sftp_edge_dest": ""},
        )
        acces = acces.model_copy(update={"portSftp": None, "hoteTransfert": None})
    return acces


PREFIXE_POLICY_DOMAINE_ATTACHE = "lb_policy_id_domaine_"


async def appliquer_attachement_domaine(ctx: Contexte, hebergement_id: str, domaine: str) -> None:
    """Route réellement `domaine` sur le load balancer partagé, vers le même pool que
    `domaineProvisoire` — sans cet appel, `POST .../attachement-domaine` ne faisait que
    changer le champ `domaine` en base : aucune règle L7 n'existait pour ce nom, donc aucun
    trafic réel n'y était jamais routé. Une policy L7 par nom d'hôte (Octavia ne permet pas
    plusieurs `HOST_NAME` sur une même policy avec sémantique OR) ; l'id est mémorisé sous
    `lb_policy_id_domaine_<domaine>` pour être nettoyé à la suppression de l'hébergement."""
    try:
        secrets = await depot.secrets(ctx, hebergement_id)
    except Exception:  # noqa: BLE001
        secrets = {}
    cle = f"{PREFIXE_POLICY_DOMAINE_ATTACHE}{domaine}"
    if secrets.get(cle):
        return  # déjà routé pour ce nom (rejeu idempotent)
    if vps_pve.ici(secrets):
        await router_hote(ctx, hebergement_id, domaine.replace(".", "_"), domaine)
        return
    if not secrets.get("lb_pool_id"):
        return  # hébergement jamais routé sur le LB partagé (simulé, ou création antérieure)
    policy_id = await router_hote(ctx, hebergement_id, domaine, domaine)
    await depot.definir_secrets(ctx, hebergement_id, {cle: policy_id})


async def appliquer_version_php(ctx: Contexte, hebergement_id: str, version: str) -> None:
    """Change réellement l'image du conteneur `site` (`php:{version}-apache`, cf.
    `construire_cloud_init`) et le recrée — sans cet appel, `PUT .../php` ne faisait que
    changer la version en base, sans jamais toucher le vrai php-fpm de la VM. `version` est
    déjà validée contre `VERSIONS_PHP` par l'appelant avant d'atteindre l'interpolation shell
    ci-dessous : jamais de valeur arbitraire dans la commande."""
    if version not in VERSIONS_PHP:
        raise erreurs.validation(
            "Version PHP non prise en charge.",
            champs={"versionDefaut": "Versions acceptées : 8.1 à 8.4."},
        )
    commande = (
        f"sed -i -E 's#image: php:[0-9]+\\.[0-9]+-apache#image: php:{version}-apache#' "
        f"{_RACINE_DOCKER}/docker-compose.yml && "
        f"cd {_RACINE_DOCKER} && docker compose up -d site"
    )
    await executer_commande_vps(ctx, hebergement_id, commande)


async def reconcilier_statut(ctx: Contexte, h: m.Hebergement) -> m.Hebergement:
    """Relit l'existence réelle de la VM côté Nova et rend le statut sincère si elle a disparu
    depuis le dernier relevé, avant de renvoyer la ressource.

    La ligne en base peut survivre à son infra réelle : une VM d'hébergement supprimée hors bande
    (nettoyage manuel du lab, travail tombé en échec sans compensation) laisse l'hébergement
    s'afficher `en_ligne` dans les listes et les tableaux de bord, et c'est seulement au premier
    usage (installation d'un site, activation Drive — cf. la garde `statut_serveur` de
    `ExecuteurSiteInstaller`/`ExecuteurDriveActivate`) que l'écart se voit — vécu en direct sur
    `verif-final.example.com`, resté `en_ligne` des heures après la disparition de sa VM, ~20 s de
    SSH voué à l'échec à la clé. Même motif « reconcile-on-read » que `kubernetes` (cf.
    `docs/GUIDE-MODULE.md`, invariant « Réconcilier à la lecture ») : sur toute lecture d'un
    hébergement en statut contrôlé, vérifie que Nova connaît encore son serveur et persiste
    l'écart.

    Orphelin confirmé (Nova ignore le serveur référencé — purgé ou soft-delete `DELETED` pas
    encore purgé — alors que la ligne a passé la fenêtre de grâce de la création — statuts
    contrôlés seulement) : décision propriétaire, la ligne est **supprimée** par le même chemin
    métier que DELETE /web/hebergements/{id} (exécuteur `hebergement.supprimer`, cf.
    `_traiter_orphelin`), pas seulement marquée `suspendu`. Le
    marquage historique reste `suspendu` — celui que `ExecuteurHebergementCreer.compenser` pose
    déjà quand l'amont a disparu en cours de création, le seul des trois états du contrat
    (`en_ligne|maintenance|suspendu`) qui ne promette ni un service en ligne, ni une reprise
    imminente. `maintenance` en revanche n'est pas réconcilié : entre la création de la ligne et
    la fin du travail `hebergement.creer`, la VM n'existe pas encore côté Nova (le secret
    `serveur_id` non plus) — une relecture dans cette fenêtre croirait à un orphelin ; et c'est le
    travail qui y mettra le statut final. Le statut du serveur imbriqué passe à `maintenance` :
    `Serveur.statut` n'admet pas `suspendu`, et `maintenance` est le seul état qui ne l'appelle
    plus « en ligne »."""
    if h.statut not in STATUTS_A_CONTROLER:
        return h
    try:
        secrets = await depot.secrets(ctx, h.id)
    except Exception:  # noqa: BLE001
        return h
    sid = secrets.get("serveur_id")
    # Sans `serveur_id` (hébergement de démo, antérieur au câblage Nova), la ligne n'a jamais
    # référencé d'infrastructure réelle identifiable : `serveur_id()` retomberait sur l'id
    # applicatif, que Nova ne connaît pas — un contrôle là-dessus marquerait en erreur des
    # lignes qui ne sont pas orphelines. On n'affirme « absente » qu'à propos d'un serveur
    # qu'on sait avoir existé.
    if not sid:
        return h
    if vps_pve.ici(secrets):
        try:
            absente = await (await vps_pve.pilote_vm(ctx)).statut(sid) == StatutVm.absente
        except erreurs.AppError:
            return h  # hyperviseur injoignable : inconnu n'est pas absent
        # Jamais supprimée ici, contrairement à Nova : Proxmox dit aussi « absente » d'une VM
        # que son administrateur a migrée sur un autre nœud.
        return await _marquer_suspendu(ctx, h) if absente else h
    statut_amont = await asyncio.to_thread(amont().statut_serveur, sid)
    if statut_amont.upper() in ("ABSENTE", "DELETED"):
        # `ABSENTE` : Nova ignore le serveur (purgé) ; `DELETED` : ligne soft-delete encore
        # visible de Nova (purge asynchrone) — dans les deux cas l'objet n'existe plus
        # réellement (pas d'hyperviseur, pas d'IP) : c'est un orphelin confirmé.
        return await _traiter_orphelin(ctx, h)
    return h


async def reconcilier_metriques_serveur(ctx: Contexte, h: m.Hebergement) -> m.Hebergement:
    """Met à jour `serveur.chargeCpuPct` / `ramUtiliseePct` depuis Nova diagnostics (fiche
    détail uniquement — deux relevés espacés par VM, trop coûteux sur la liste)."""
    valeurs = await _mesures_serveur(ctx, h)
    if not valeurs:
        return h
    cpu = round(valeurs["cpu"], 1)
    ram = round(valeurs["ram"], 1)
    if cpu == h.serveur.chargeCpuPct and ram == h.serveur.ramUtiliseePct:
        return h
    serveur = h.serveur.model_copy(update={"chargeCpuPct": cpu, "ramUtiliseePct": ram})
    return await depot.modifier(ctx, h.id, {"serveur": serveur.model_dump(mode="json")})


async def mesurer_espace_utilise(ctx: Contexte, h: m.Hebergement) -> m.Hebergement:
    """Mesure réelle de l'espace disque occupé par les sites de cet hébergement, par SSH (`du
    -sb`, même transport que `ExecuteurSiteInstaller` — `amont_ssh()`/`zone_vps_secrets`),
    posée à la lecture (best-effort, même motif reconcile-on-read que `reconcilier_statut` :
    pas besoin de tourner à chaque requête, seulement de ne plus mentir indéfiniment).
    `espaceUtiliseGo` restait sinon figé à `0.0` depuis `construire_hebergement`, quel que soit
    le contenu réel déployé dessus. No-op en simulé (`SshSimule.executer` renvoie une chaîne
    vide) et si aucune IP de gestion SSH n'est disponible (VM antérieure au câblage SSH/IP,
    hébergement pas encore en ligne)."""
    if h.statut != "en_ligne":
        return h
    try:
        vps = await acces_vps(ctx, h.id)
        if not vps.reel:
            return h
        commande = f"du -sb {_RACINE_DOCKER}/sites 2>/dev/null | awk '{{print $1}}'"
        # Lecture d'une fiche : ne pas attendre un agent invité qui ne répond pas.
        attente = {"delai_s": 10} if isinstance(vps, vps_pve.VpsPve) else {}
        sortie = await vps.executer(commande, **attente)
        octets = int((sortie or "0").split()[0])
    except Exception:  # noqa: BLE001
        return h
    go = round(octets / 1_000_000_000, 2)
    if go == h.espaceUtiliseGo:
        return h
    return await depot.modifier(ctx, h.id, {"espaceUtiliseGo": go})


# Statuts contrôlés à la lecture : `en_ligne` (peut avoir dérivé d'un serveur disparu) et
# `suspendu` (lignes déjà marquées — réconciliation précédente ou compensation d'un travail
# tombé — que la décision propriétaire fait maintenant supprimer une fois l'orphelin reconfirmé).
# `maintenance` en est exclu volontairement : c'est le statut de la fenêtre de grâce de la
# création (la VM n'existe pas encore côté Nova).
STATUTS_A_CONTROLER = {"en_ligne", "suspendu"}

ETAPES_SUPPRESSION = [
    {"nom": "Suspension des sites et bases", "dureeS": 8},
    {"nom": "Suppression du serveur", "dureeS": 25},
    {"nom": "Clore la facturation", "dureeS": 4},
]

# Décision propriétaire (2026-09-07) : ces hébergements sains du lab (serveurs Nova
# `srv-01a073a1`/`srv-01a076fe`, ACTIVE) ne sont jamais la cible d'une suppression automatique —
# une indisponibilité ponctuelle d'amont ne doit jamais pouvoir coûter un service réel. Ces
# lignes restent marquées, jamais détruites.
_HEBERGEMENTS_PROTEGES = ("01a073a1", "01a076fe")


def _suppression_automatique_interdite(h: m.Hebergement) -> bool:
    noms_proteges = {f"srv-{p}" for p in _HEBERGEMENTS_PROTEGES}
    return h.id.startswith(_HEBERGEMENTS_PROTEGES) or h.serveur.nom in noms_proteges


async def _suppression_en_cours(ctx: Contexte, cible_id: str, type_travail: str) -> bool:
    """Un travail de suppression est-il déjà en vol pour cette ressource (DELETE utilisateur,
    réconciliation d'une lecture concurrente) ? Le statut posé avant le lancement couvre les
    lectures séquentielles ; ce contrôle couvre les lectures concurrentes — sans lui, deux GET
    simultanés lanceraient deux `hebergement.supprimer`."""
    q = select(Travail).where(
        Travail.cible_id == cible_id,
        Travail.type == type_travail,
        Travail.statut.in_(("queued", "running")),
    )
    return (await ctx.session.execute(q)).scalars().first() is not None


async def _marquer_suspendu(ctx: Contexte, h: m.Hebergement) -> m.Hebergement:
    """Le marquage sincère historique (`suspendu`, serveur imbriqué `maintenance`), toujours
    utilisé quand la suppression automatique est interdite ou déjà en vol."""
    if h.statut == "suspendu":
        return h
    return await depot.modifier(
        ctx,
        h.id,
        {
            "statut": "suspendu",
            "serveur": h.serveur.model_copy(update={"statut": "maintenance"}).model_dump(
                mode="json"
            ),
        },
    )


async def _traiter_orphelin(ctx: Contexte, h: m.Hebergement) -> m.Hebergement:
    """Orphelin confirmé (Nova ignore le serveur référencé, fenêtre de grâce de la création
    passée) : décision propriétaire, on le **supprime** réellement — même chemin métier que
    DELETE /web/hebergements/{id} (exécuteur `hebergement.supprimer` et sa compensation
    habituelle : IP flottante de gestion, serveur Nova, règle L7/pool/membre du load balancer
    partagé, sites), pas un simple marquage. Garde-fous : hébergement protégé
    (`_HEBERGEMENTS_PROTEGES`), ou suppression déjà en vol → marquage sincère seulement."""
    if _suppression_automatique_interdite(h) or await _suppression_en_cours(
        ctx, h.id, "hebergement.supprimer"
    ):
        return await _marquer_suspendu(ctx, h)
    return await _supprimer_orphelin(ctx, h)


async def _supprimer_orphelin(ctx: Contexte, h: m.Hebergement) -> m.Hebergement:
    """Suppression réelle d'un hébergement orphelin confirmé, par le chemin métier du DELETE :
    la ligne est d'abord marquée `suspendu` (sincère immédiatement — et une lecture concurrente
    ne redéclenchera pas, le travail de suppression étant déjà en vol), puis le travail
    `hebergement.supprimer` détruit ce qu'il reste de l'infra (Nova répond NotFound à un serveur
    déjà disparu — succès, pas échec) et retire la ligne. Si le travail échoue, la ligne reste
    `suspendu` : sincère, requalifiable à la main."""
    marque = await _marquer_suspendu(ctx, h)
    await journaliser(
        ctx,
        action="hebergement.suppression_orpheline",
        cible_type="web_hebergement",
        cible_id=h.id,
        cible=h.domaineProvisoire,
        details={"origine": "reconciliation_orphelin"},
    )
    await demarrer_travail(
        ctx,
        "hebergement.supprimer",
        h.domaineProvisoire,
        cible_type="web_hebergement",
        cible_id=h.id,
        etapes=ETAPES_SUPPRESSION,
        contexte={"origine": "reconciliation_orphelin"},
    )
    return marque


async def hebergement_pour_domaine(ctx: Contexte, domaine: str) -> m.Hebergement | None:
    """Résout le VPS (hébergement) déjà en service pour un domaine — un domaine n'a qu'un
    seul serveur (`domaine`, le nom de domaine réel du client, jamais `domaineProvisoire`
    qui est propre à Synelia) : c'est sur cette même VM que Drive et les Applications
    s'installent, jamais sur une VM séparée."""
    tous = await depot.tous(ctx)
    return next((h for h in tous if h.domaine == domaine), None)


async def ip_gestion_hebergement(ctx: Contexte, hebergement: m.Hebergement) -> str | None:
    """Adresse à laquelle SSH peut joindre la VM d'hébergement : l'IP flottante de gestion
    (`ssh_fip_id`/`ssh_ip`, posée à la création — voir `amont_identite()`), sinon l'IP privée
    en mode simulé (jamais reproché : aucun appel réseau n'y est réellement fait). Une VM créée
    avant ce câblage n'a ni l'une ni l'autre utilisable en réel : `None`."""
    try:
        secrets = await depot.secrets(ctx, hebergement.id)
    except Exception:  # noqa: BLE001
        secrets = {}
    return secrets.get("ssh_ip") or hebergement.serveur.ip or None


def construire_hebergement(ctx: Contexte, corps: m.HebergementCreation) -> m.Hebergement:
    hid = nouvel_id()
    return m.Hebergement(
        id=hid,
        orgId=ctx.org_id,
        domaine=corps.domaine,
        domaineProvisoire=f"h-{slug_court(hid)}.cloud.dev01.ovh.smile.ci",
        palier=corps.palier,
        serveur=m.Serveur(
            nom=f"srv-{slug_court(hid)}",
            vcpu=specs_serveur_pour_palier(corps.palier)[0],
            ramGo=specs_serveur_pour_palier(corps.palier)[1],
            diskGo=specs_serveur_pour_palier(corps.palier)[2],
            ip="",
            site=corps.site,
            os="Ubuntu 24.04 LTS",
            serveurWeb="Nginx",
            statut="maintenance",
            chargeCpuPct=0.0,
        ),
        php=m.Php(
            versionDefaut=corps.versionPhp or "8.2",
            versionsDisponibles=list(VERSIONS_PHP),
            extensions=[
                m.Extension(nom=e, active=True)
                for e in ["curl", "mbstring", "xml", "mysqli", "gd", "opcache"]
            ],
            limites=m.Limites(memoryLimitMo=256, uploadMaxMo=64, maxExecutionS=30, opcache=True),
        ),
        acces=m.Acces(ftp=False, sftp=True, ftps=False, ssh=False, portSsh=22),
        espaceUtiliseGo=0.0,
        espaceTotalGo=float(specs_serveur_pour_palier(corps.palier)[2]),
        sauvegarde=m.Sauvegarde(
            frequence="quotidienne",
            heure="02:00",
            retentionJours=14,
            destination="Object Storage — région ABJ",
            immuable=True,
            statut="en_cours",
        ),
        statut="maintenance",
        cree=maintenant(),
    )


def construire_serveur_bases(ctx: Contexte, hebergement_id: str) -> m.ServeurBases:
    return construire_serveur_bases_moteur(ctx, hebergement_id, "mariadb")


def construire_serveur_bases_moteur(
    ctx: Contexte, hebergement_id: str, moteur: str
) -> m.ServeurBases:
    """Fiche d'un moteur partagé du VPS (`mariadb`/`mysql`/`postgresql`/`mongodb`/`redis`,
    conteneurs posés par `construire_cloud_init`) : même forme, seuls moteur/version/port
    changent."""
    meta = {
        "mariadb": ("MariaDB 11", 3306),
        "mysql": ("MySQL 8", 3306),
        "postgresql": ("PostgreSQL 16", 5432),
        "mongodb": ("MongoDB 7", 27017),
        "redis": ("Redis 7", 6379),
    }[moteur]
    return m.ServeurBases(
        id=nouvel_id(),
        hebergementId=hebergement_id,
        serveur=f"db-{hebergement_id[:8]}",
        moteur=moteur,  # type: ignore[arg-type]
        version=meta[0],
        actif=True,
        hoteInterne="localhost",
        port=meta[1],
        bases=[],
        utilisateurs=[],
        quotaMo=1024.0,
        utiliseMo=0.0,
        connexions=m.Connexions1(actives=0, max=20),
        sauvegarde=m.Sauvegarde1(frequence="quotidienne", derniere=maintenant(), retentionJours=7),
        prixMensuel=5000,
    )


def construire_site(
    ctx: Contexte, hebergement_id: str, creation: m.SiteWebCreation, preprod: bool = False
) -> m.SiteWeb:
    return m.SiteWeb(
        id=nouvel_id(),
        hebergementId=hebergement_id,
        hote=creation.hote,
        racine=creation.racine or f"/var/www/{creation.hote}",
        type=creation.type,
        version=creation.version or _version_defaut(creation.type),
        phpVersion=creation.phpVersion or "8.2",
        baseId=None,
        ssl=m.Ssl(
            etat="en_emission" if creation.ssl else "actif",
            emetteur="Let's Encrypt" if creation.ssl else None,
        ),
        espaceMo=0.0,
        visitesMois=0,
        preproduction=m.Preproduction(actif=True, hote=f"preprod.{creation.hote}")
        if preprod
        else None,
        majEnAttente=0,
        securite=m.Securite(waf=False, bruteForce=True, scanMalware=True),
        statut="installation",
    )


def _version_defaut(type_: str) -> str | None:
    return {"wordpress": "6.7", "prestashop": "8.2", "laravel": "11", "php": "8.2"}.get(type_)


# `SiteWeb.type` (contrat) ne distingue que 5 valeurs (`wordpress`, `prestashop`, `php`,
# `statique`, `laravel`) : Ghost et Dolibarr sont posés côté catalogue frontend sous
# `type: 'php'`, comme Joomla l'était avant eux. Plutôt qu'étendre le contrat pour un simple
# discriminant, on retrouve l'application réelle depuis le premier label du nom d'hôte — le
# catalogue de `/app/web/applications` nomme déjà ses hôtes `ghost.<domaine>`, `dolibarr.
# <domaine>`… Une installation « PHP générique » depuis le formulaire libre (hôte quelconque)
# retombe sur `php`, ce qui est le bon défaut.
_APPLICATIONS_PHP = {
    "ghost",
    "dolibarr",
    "matomo",
    "bookstack",
    "moodle",
    "opencart",
    "grav",
}
_APPS_HTTPS_ENTREE = frozenset(
    {"wordpress", "prestashop", "matomo", "bookstack", "moodle", "opencart", "grav", "dolibarr"}
)


def application_pour_site(site_type: str, hote: str) -> str:
    if site_type in {"wordpress", "prestashop", "statique"}:
        return site_type
    label = hote.split(".", 1)[0].lower()
    if site_type == "php" and label in _APPLICATIONS_PHP:
        return label
    return "php"


def _slug_site(site_id: str) -> str:
    """Nom court, mais réellement unique, du site sur la VM partagée — voir
    `synelia_kernel.ids.slug_court` pour le bug de collision que ce choix évite (vécu et
    corrigé ici en premier, réutilisé depuis par `projets.service` pour le même besoin sur
    une VM de projet en cible `vm`)."""
    return slug_court(site_id)


def commande_dans_site(site_id: str, commande: str) -> str:
    """Joue `commande` dans le conteneur de l'application (site ou drive)."""
    return f"cd {_RACINE_SITES}/{site_id} && docker compose exec -T app-{_slug_site(site_id)} {commande}"


def dossier_admin_prestashop(site_id: str) -> str:
    """PrestaShop refuse de servir son administration sous `/admin` et renomme alors le dossier
    au hasard : sans nom posé d'avance, personne ne saurait où se connecter."""
    return f"admin-{_slug_site(site_id)}"


def _bookstack_app_key(secret: str) -> str:
    import base64
    import hashlib

    return "base64:" + base64.b64encode(hashlib.sha256(secret.encode()).digest()[:32]).decode()


def _wordpress_config_extra(hote: str) -> str:
    """PHP injecté dans `wp-config.php` (env `WORDPRESS_CONFIG_EXTRA` de l'image officielle).

    Le TLS public se termine sur dev01 ; Traefik et Apache ne voient que du HTTP en amont :
    sans `WP_HOME`/`WP_SITEURL` en https et sans `FORCE_SSL*`, WordPress émet des URLs
    http:// → mixed content bloqué par le navigateur."""
    url = f"https://{hote}"
    return (
        "define('FORCE_SSL_ADMIN', true);"
        "define('FORCE_SSL', true);"
        f"define('WP_HOME', '{url}');"
        f"define('WP_SITEURL', '{url}');"
        "if (isset($_SERVER['HTTP_X_FORWARDED_PROTO']) "
        "&& $_SERVER['HTTP_X_FORWARDED_PROTO'] === 'https') { "
        "$_SERVER['HTTPS']='on'; $_SERVER['SERVER_PORT']=443; }"
    )


def _traefik_routage_site(app_svc: str, hote: str, port: int, *, https_entree: bool = False) -> str:
    """Route Traefik fichier (`traefik-dynamic/site-*.yml`) vers le conteneur applicatif."""
    if https_entree:
        mw = f"mw-{app_svc}-https"
        return f"""http:
  middlewares:
    {mw}:
      headers:
        customRequestHeaders:
          X-Forwarded-Proto: "https"
          X-Forwarded-Port: "443"
  routers:
    {app_svc}:
      rule: "Host(`{hote}`)"
      entryPoints:
        - web
      middlewares:
        - {mw}
      service: {app_svc}
  services:
    {app_svc}:
      loadBalancer:
        servers:
          - url: "http://{app_svc}:{port}"
"""
    return f"""http:
  routers:
    {app_svc}:
      rule: "Host(`{hote}`)"
      entryPoints:
        - web
      service: {app_svc}
  services:
    {app_svc}:
      loadBalancer:
        servers:
          - url: "http://{app_svc}:{port}"
"""


def construire_site_stack(
    application: str, hote: str, php_version: str, mot_de_passe: str, site_id: str
) -> tuple[str, str, dict[str, str]]:
    """`docker-compose.yml` + route Traefik + fichiers additionnels pour installer
    `application` sur une VM d'hébergement **déjà en service**, à côté d'autres sites : chaque
    service est nommé par le short id du site (jamais par son rôle générique `app`/`db`) pour
    ne jamais entrer en collision avec un autre site installé sur la même VM, tous rattachés
    au même réseau Docker externe `synelia` créé par le compose principal de la VM
    (`construire_cloud_init`)."""
    sid = _slug_site(site_id)
    app_svc = f"app-{sid}"
    db_svc = f"db-{sid}"
    racine = f"{_RACINE_DOCKER}/sites/{site_id}"
    fichiers: dict[str, str] = {}
    port = 80
    if application == "wordpress":
        services = f"""  {db_svc}:
    image: mariadb:11
    restart: unless-stopped
    environment:
      - MARIADB_ROOT_PASSWORD={mot_de_passe}
      - MARIADB_DATABASE=wordpress
      - MARIADB_USER=wordpress
      - MARIADB_PASSWORD={mot_de_passe}
    volumes:
      - {racine}/db:/var/lib/mysql
    networks:
      - synelia

  {app_svc}:
    image: wordpress:php{php_version}-apache
    restart: unless-stopped
    depends_on:
      - {db_svc}
    environment:
      - WORDPRESS_DB_HOST={db_svc}
      - WORDPRESS_DB_NAME=wordpress
      - WORDPRESS_DB_USER=wordpress
      - WORDPRESS_DB_PASSWORD={mot_de_passe}
      - WORDPRESS_CONFIG_EXTRA={_wordpress_config_extra(hote).replace("$", "$$")}
    volumes:
      - {racine}/www:/var/www/html
    networks:
      - synelia
"""
    elif application == "prestashop":
        services = f"""  {db_svc}:
    image: mariadb:11
    restart: unless-stopped
    environment:
      - MARIADB_ROOT_PASSWORD={mot_de_passe}
      - MARIADB_DATABASE=prestashop
      - MARIADB_USER=prestashop
      - MARIADB_PASSWORD={mot_de_passe}
    volumes:
      - {racine}/db:/var/lib/mysql
    networks:
      - synelia

  {app_svc}:
    image: prestashop/prestashop:8-apache
    restart: unless-stopped
    depends_on:
      - {db_svc}
    environment:
      - DB_SERVER={db_svc}
      - DB_NAME=prestashop
      - DB_USER=prestashop
      - DB_PASSWD={mot_de_passe}
      - PS_INSTALL_AUTO=1
      - PS_DOMAIN={hote}
      - PS_ENABLE_SSL=1
      - PS_LANGUAGE=fr
      - PS_COUNTRY=ci
      - PS_FOLDER_ADMIN={dossier_admin_prestashop(site_id)}
      - ADMIN_MAIL=admin@{hote}
      - ADMIN_PASSWD={mot_de_passe}
    volumes:
      - {racine}/www:/var/www/html
    networks:
      - synelia
"""
    elif application == "ghost":
        port = 2368
        services = f"""  {app_svc}:
    image: ghost:5-alpine
    restart: unless-stopped
    environment:
      - url=http://{hote}
      - database__client=sqlite3
      - database__connection__filename=/var/lib/ghost/content/data/ghost.db
      - database__useNullAsDefault=true
    volumes:
      - {racine}/content:/var/lib/ghost/content
    networks:
      - synelia
"""
    elif application == "dolibarr":
        services = f"""  {db_svc}:
    image: mariadb:11
    restart: unless-stopped
    environment:
      - MARIADB_ROOT_PASSWORD={mot_de_passe}
      - MARIADB_DATABASE=dolibarr
      - MARIADB_USER=dolibarr
      - MARIADB_PASSWORD={mot_de_passe}
    volumes:
      - {racine}/db:/var/lib/mysql
    networks:
      - synelia

  {app_svc}:
    image: dolibarr/dolibarr:latest
    restart: unless-stopped
    depends_on:
      - {db_svc}
    environment:
      - DOLI_DB_HOST={db_svc}
      - DOLI_DB_USER=dolibarr
      - DOLI_DB_PASSWORD={mot_de_passe}
      - DOLI_DB_NAME=dolibarr
      - DOLI_URL_ROOT=http://{hote}
      - DOLI_ADMIN_LOGIN=admin
      - DOLI_ADMIN_PASSWORD={mot_de_passe}
      - DOLI_INSTALL_AUTO=1
    volumes:
      # Jamais `/var/www/html` en entier : contrairement à l'image `wordpress`/`prestashop`
      # (dont l'entrypoint re-remplit un volume vide avec le cœur applicatif au premier
      # démarrage), l'image `dolibarr/dolibarr` embarque son code sous `/var/www/html` sans
      # jamais le recopier ailleurs — un bind mount y écrase silencieusement l'installeur
      # (`install/mysql/*.sql` introuvable, vu en direct via `docker logs`). Seuls
      # `documents` (données) et `html/custom` (modules) sont prévus pour être montés,
      # comme documenté par l'image officielle.
      - {racine}/doc:/var/www/documents
      - {racine}/custom:/var/www/html/custom
    networks:
      - synelia
"""
    elif application == "matomo":
        url = f"https://{hote}"
        services = f"""  {db_svc}:
    image: mariadb:11
    restart: unless-stopped
    environment:
      - MARIADB_ROOT_PASSWORD={mot_de_passe}
      - MARIADB_DATABASE=matomo
      - MARIADB_USER=matomo
      - MARIADB_PASSWORD={mot_de_passe}
    volumes:
      - {racine}/db:/var/lib/mysql
    networks:
      - synelia

  {app_svc}:
    image: matomo:5-apache
    restart: unless-stopped
    depends_on:
      - {db_svc}
    environment:
      - MATOMO_DATABASE_ADAPTER=mysql
      - MATOMO_DATABASE_TABLES_PREFIX=matomo_
      - MATOMO_DATABASE_HOST={db_svc}
      - MATOMO_DATABASE_USERNAME=matomo
      - MATOMO_DATABASE_PASSWORD={mot_de_passe}
      - MATOMO_DATABASE_DBNAME=matomo
      - MATOMO_TRUSTED_HOSTS[]={hote}
    volumes:
      - {racine}/www:/var/www/html
    networks:
      - synelia
"""
    elif application == "bookstack":
        port = 8080
        url = f"https://{hote}"
        app_key = _bookstack_app_key(mot_de_passe)
        services = f"""  {db_svc}:
    image: mariadb:11
    restart: unless-stopped
    environment:
      - MARIADB_ROOT_PASSWORD={mot_de_passe}
      - MARIADB_DATABASE=bookstack
      - MARIADB_USER=bookstack
      - MARIADB_PASSWORD={mot_de_passe}
    volumes:
      - {racine}/db:/var/lib/mysql
    networks:
      - synelia

  {app_svc}:
    image: solidnerd/bookstack:latest
    restart: unless-stopped
    depends_on:
      - {db_svc}
    environment:
      - APP_URL={url}
      - APP_KEY={app_key}
      - DB_HOST={db_svc}
      - DB_DATABASE=bookstack
      - DB_USERNAME=bookstack
      - DB_PASSWORD={mot_de_passe}
    volumes:
      - {racine}/uploads:/var/www/bookstack/public/uploads
      - {racine}/storage:/var/www/bookstack/storage/uploads
    networks:
      - synelia
"""
    elif application == "moodle":
        port = 8080
        services = f"""  {db_svc}:
    image: mariadb:11
    restart: unless-stopped
    environment:
      - MARIADB_ROOT_PASSWORD={mot_de_passe}
      - MARIADB_DATABASE=bitnami_moodle
      - MARIADB_USER=bn_moodle
      - MARIADB_PASSWORD={mot_de_passe}
    volumes:
      - {racine}/db:/var/lib/mysql
    networks:
      - synelia

  {app_svc}:
    image: ghcr.io/johanruizb/moodle-alpine:4.5
    restart: unless-stopped
    depends_on:
      - {db_svc}
    environment:
      - MOODLE_DATABASE_HOST={db_svc}
      - MOODLE_DATABASE_PORT_NUMBER=3306
      - MOODLE_DATABASE_USER=bn_moodle
      - MOODLE_DATABASE_NAME=bitnami_moodle
      - MOODLE_DATABASE_PASSWORD={mot_de_passe}
      - MOODLE_USERNAME=admin
      - MOODLE_PASSWORD={mot_de_passe}
      - MOODLE_EMAIL=admin@{hote}
      - MOODLE_SITE_NAME=Moodle
      - MOODLE_HOST={hote}
      - MOODLE_SSLPROXY=yes
    volumes:
      - {racine}/www:/bitnami/moodle
      - {racine}/moodledata:/bitnami/moodledata
    networks:
      - synelia
"""
    elif application == "opencart":
        services = f"""  {db_svc}:
    image: mariadb:11
    restart: unless-stopped
    environment:
      - MARIADB_ROOT_PASSWORD={mot_de_passe}
      - MARIADB_DATABASE=opencart
      - MARIADB_USER=opencart
      - MARIADB_PASSWORD={mot_de_passe}
    volumes:
      - {racine}/db:/var/lib/mysql
    networks:
      - synelia

  {app_svc}:
    image: vimagick/opencart:latest
    restart: unless-stopped
    depends_on:
      - {db_svc}
    networks:
      - synelia
"""
    elif application == "grav":
        services = f"""  {app_svc}:
    image: lscr.io/linuxserver/grav:latest
    restart: unless-stopped
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=UTC
    volumes:
      - {racine}/config:/config
    networks:
      - synelia
"""
    elif application == "nextcloud":
        services = f"""  {db_svc}:
    image: mariadb:11
    restart: unless-stopped
    environment:
      - MARIADB_ROOT_PASSWORD={mot_de_passe}
      - MARIADB_DATABASE=nextcloud
      - MARIADB_USER=nextcloud
      - MARIADB_PASSWORD={mot_de_passe}
    volumes:
      - {racine}/db:/var/lib/mysql
    networks:
      - synelia

  {app_svc}:
    image: nextcloud:apache
    restart: unless-stopped
    depends_on:
      - {db_svc}
    environment:
      - MYSQL_HOST={db_svc}
      - MYSQL_DATABASE=nextcloud
      - MYSQL_USER=nextcloud
      - MYSQL_PASSWORD={mot_de_passe}
      - NEXTCLOUD_ADMIN_USER=admin
      - NEXTCLOUD_ADMIN_PASSWORD={mot_de_passe}
      - NEXTCLOUD_TRUSTED_DOMAINS={hote}
      - OVERWRITEPROTOCOL=https
    volumes:
      - {racine}/www:/var/www/html
    networks:
      - synelia
"""
    elif application == "statique":
        fichiers[f"{racine}/www/index.html"] = (
            f"<!doctype html><html><head><title>{hote}</title></head><body>"
            f"<h1>{hote}</h1><p>Synelia Web Cloud — site statique.</p></body></html>\n"
        )
        services = f"""  {app_svc}:
    image: nginx:alpine
    restart: unless-stopped
    volumes:
      - {racine}/www:/usr/share/nginx/html:ro
    networks:
      - synelia
"""
    else:  # `php` générique et `laravel` : même patron que le site par défaut de la VM
        fichiers[f"{racine}/www/index.php"] = (
            f'<?php\necho "<h1>{hote}</h1><p>Synelia Web Cloud -- PHP " . phpversion() . "</p>";\n'
        )
        services = f"""  {app_svc}:
    image: php:{php_version}-apache
    restart: unless-stopped
    volumes:
      - {racine}/www:/var/www/html:ro
    networks:
      - synelia
"""
    compose = (
        f"services:\n{services}\nnetworks:\n  synelia:\n    external: true\n    name: synelia\n"
    )
    routage = _traefik_routage_site(
        app_svc, hote, port, https_entree=(application in _APPS_HTTPS_ENTREE)
    )
    return compose, routage, fichiers


SERVICES_PARTAGES = [
    m.ServicePartage(
        id=str(i),
        hebergementId="",
        slug=slug,
        nom=nom,
        solution=solution,
        hote=hote,
        usage=m.Usage1(libelle=libelle, utilise=utilise, total=total, unite=unite),
        version=version,
        sante="ok",
        urlOuverture=f"https://{hote}/",
        actif=True,
    )
    for i, (slug, nom, solution, hote, libelle, utilise, total, unite, version) in enumerate(
        [
            (
                "messagerie",
                "Messagerie",
                "Stalwart",
                "mail.synelia.cloud",
                "Boîtes",
                0,
                10,
                "boîtes",
                "2.5",
            ),
            (
                "drive",
                "Drive",
                "Nextcloud",
                "drive.synelia.cloud",
                "Stockage",
                0,
                100,
                "Go",
                "29.0",
            ),
            (
                "statistiques",
                "Statistiques de visite",
                "Matomo",
                "stats.synelia.cloud",
                "Sites suivis",
                0,
                3,
                "sites",
                "5.2",
            ),
        ]
    )
]


async def _detruire_sur_proxmox(ctx: Contexte, hebergement_id: str) -> bool:
    """La VM, ses routes et son port SFTP ; faux si l'hébergement ne vit pas sur Proxmox."""
    secrets = await _secrets(ctx, hebergement_id)
    if not vps_pve.ici(secrets):
        return False
    if secrets.get("serveur_id"):
        await (await vps_pve.pilote_hote(ctx)).supprimer(secrets["serveur_id"])
    await vps_pve.hote_pve.fermer_hebergement(ctx, hebergement_id)
    return True


@executeur("hebergement.creer")
class ExecuteurHebergementCreer(Executeur):
    compensable = True
    cree_serveurs = True

    async def _mdp_bases(self, ctx: Contexte, hid: str) -> dict[str, str]:
        """Mots de passe racine des moteurs partagés (get-or-create : une reprise de travail ne
        doit jamais régénérer des secrets déjà posés, le compose déjà rendu à la VM embarque les
        précédents)."""
        secrets_h = await _secrets(ctx, hid)
        mdp = {
            moteur: secrets_h.get(f"mdp_bases_{moteur}") or jeton_opaque(20)
            for moteur in ("mariadb", "mysql", "postgresql", "mongodb", "redis")
        }
        await depot.definir_secrets(ctx, hid, {f"mdp_bases_{k}": v for k, v in mdp.items()})
        return mdp

    async def _creer_sur_proxmox(self, ctx: Contexte, travail: Travail, h: m.Hebergement) -> str:
        mdp_bases = await self._mdp_bases(ctx, h.id)
        vm = await vps_pve.creer_vm(ctx, h)
        # Inscrite avant d'être configurée : un échec laisse à `compenser` de quoi la supprimer.
        travail.contexte = {**travail.contexte, **vm}
        await depot.definir_secrets(ctx, h.id, {**vm, "socle": "proxmox"})
        await vps_pve.configurer(
            ctx,
            vm["serveur_id"],
            fichiers_vps(h.domaineProvisoire, h.php.versionDefaut, mdp_bases),
        )
        return f"Serveur {vm['serveur_id']} créé"

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 1:
            h = await depot.obtenir(ctx, travail.cible_id or "")
            if await vps_pve.hote_pve.pilote_zone(ctx, PiloteHote) is not None:
                return await self._creer_sur_proxmox(ctx, travail, h)
            zone = await zone_vps_secrets(ctx)
            # Garde-fou franc (constaté en direct sur le lab : sans lui, une zone VPS à
            # moitié provisionnée — `reseau_id` absent des secrets — descend jusqu'à Nova
            # qui répond un 409 cryptique « Multiple possible networks found, use a
            # Network ID », `networks="auto"` étant ambigu dès que le projet voit plus
            # d'un réseau). En simulation, `reseau_id` est inutilisé : aucune exigence.
            if isinstance(amont(), ComputeOpenStack) and not zone.get("reseau_id"):
                raise erreurs.amont_indisponible(
                    "zone VPS",
                    "Réseau de la zone VPS non provisionné (`reseau_id` absent) : "
                    "reprovisionnez la zone avant de créer un hébergement.",
                )
            cle = await assurer_cle_ssh_zone(ctx)
            # `image_ubuntu`/`gabarit_pour_palier` (openstacksdk, synchrones — même fonctions
            # utilisées telles quelles par `projets.service._assurer_vm_projet`, signature
            # inchangée ici pour ne pas les casser) et `amont().creer_serveur` sont déchargés
            # via `asyncio.to_thread` : même garde que `vms.service`, sans quoi un appel amont
            # lent gèlerait la boucle asyncio — donc l'API entière, tous tenants confondus.
            image_id = await asyncio.to_thread(image_ubuntu)
            gabarit_id = await asyncio.to_thread(gabarit_pour_palier, h.palier)
            mdp_bases = await self._mdp_bases(ctx, h.id)
            srv = await asyncio.to_thread(
                amont().creer_serveur,
                nom=h.serveur.nom,
                image_id=image_id,
                gabarit_id=gabarit_id,
                reseau_id=zone.get("reseau_id"),
                identifiants=zone,
                org_id=ctx.org_id_ou_none,
                espace_id=None,
                cle_ssh=cle.get("ssh_cle_nom"),
                cloud_init=construire_cloud_init(
                    h.domaineProvisoire,
                    h.php.versionDefaut,
                    cle.get("ssh_publique"),
                    mdp_bases,
                ),
            )
            c = dict(travail.contexte)
            c["serveur_id"] = srv["id"]
            await depot.definir_secrets(ctx, h.id, {"serveur_id": srv["id"]})
            c["ip_privee"] = srv.get("ip_privee") or ip_privee(h.id)
            travail.contexte = c
            # IP flottante dédiée à l'accès SSH backend (jamais au trafic HTTP public, qui ne
            # passe que par le load balancer partagé) : sans elle, `router_sites` ne peut pas
            # joindre cette VM après coup pour y installer une application supplémentaire —
            # le réseau privé de la zone VPS n'est routable que depuis l'intérieur du lab.
            fip = await asyncio.to_thread(
                amont_identite().creer_ip_flottante, zone.get("projet_id")
            )
            ip_gestion = await asyncio.to_thread(
                amont_identite().associer_ip_flottante, fip.get("id"), srv["id"]
            )
            await asyncio.to_thread(amont_network().assurer_regle_ssh, srv["id"])
            # Sans TCP/80 sur le SG du membre, l'amphore Octavia (ou un curl depuis le tenant)
            # ne joint jamais Traefik — cf. `NetworkOpenStack._assurer_regle_ingress_tcp`.
            await asyncio.to_thread(amont_network().assurer_regle_port, srv["id"], 80)
            # SFTP (conteneur `atmoz/sftp`, port hôte 2222) — ouvert par défaut (`acces.sftp`).
            await asyncio.to_thread(amont_network().assurer_regle_port, srv["id"], _PORT_SFTP_VM)
            c["ssh_fip_id"] = fip.get("id")
            c["ssh_ip"] = ip_gestion or fip.get("adresse")
            travail.contexte = c
            await depot.definir_secrets(
                ctx, h.id, {"ssh_fip_id": fip.get("id") or "", "ssh_ip": c["ssh_ip"] or ""}
            )
            return f"Serveur amont {srv['id']} créé"
        if index == 2:
            # Routage L7 sur le load balancer partagé de la zone VPS (un pool + une policy
            # `Host()` par hébergement) au lieu d'une IP flottante dédiée : toutes les VM
            # d'hébergement partagent le même réseau et le même point d'entrée public.
            hid = travail.cible_id or ""
            h = await depot.obtenir(ctx, hid)
            if vps_pve.ici(await _secrets(ctx, hid)):
                await router_hote(ctx, hid, "provisoire", h.domaineProvisoire)
                # Le domaine du client aussi : sur OpenStack il attend son attachement.
                if h.domaine:
                    await router_hote(ctx, hid, h.domaine.replace(".", "_"), h.domaine)
                return f"Domaine {h.domaineProvisoire} routé sur l'entrée partagée"
            c = dict(travail.contexte)
            zone = await zone_vps_secrets(ctx)
            lb_id = zone.get("lb_id")
            n = amont_network()
            pool = await asyncio.to_thread(
                n.creer_pool, loadbalancer_id=lb_id, nom=f"pool-{hid[:8]}"
            )
            await depot.definir_secrets(ctx, hid, {"lb_pool_id": pool["id"]})
            c["lb_pool_id"] = pool["id"]
            # `travail.contexte` est réassigné après chaque effet de bord (pas seulement à la
            # fin) : si l'étape échoue en cours de route, `compenser` doit voir exactement ce
            # qui a déjà été créé côté amont pour pouvoir le défaire.
            travail.contexte = c
            membre = await asyncio.to_thread(
                n.ajouter_membre,
                pool_id=pool["id"],
                adresse=c["ip_privee"],
                port=80,
                subnet_id=zone.get("sous_reseau_id"),
                loadbalancer_id=lb_id,
            )
            await depot.definir_secrets(ctx, hid, {"lb_membre_id": membre["id"]})
            c["lb_membre_id"] = membre["id"]
            travail.contexte = c
            regle = await asyncio.to_thread(
                n.ajouter_regle_hote,
                listener_id=zone.get("lb_listener_id"),
                loadbalancer_id=lb_id,
                pool_id=pool["id"],
                hote=h.domaineProvisoire,
            )
            await depot.definir_secrets(ctx, hid, {"lb_policy_id": regle["policy_id"]})
            c["lb_policy_id"] = regle["policy_id"]
            travail.contexte = c
            return f"Domaine {h.domaineProvisoire} routé sur le load balancer partagé"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        h = await depot.obtenir(ctx, travail.cible_id or "")
        ip = travail.contexte.get("ip_privee") or ip_privee(h.id)
        serveur = h.serveur.model_copy(update={"ip": ip, "statut": "en_ligne"})
        patch: dict[str, Any] = {"serveur": serveur.model_dump(mode="json")}
        if h.acces.sftp:
            acces = await appliquer_acces_sftp(ctx, h.id, True)
            patch["acces"] = acces.model_dump(mode="json")
        await depot.modifier(ctx, h.id, patch)
        base = await depot_bases.creer(
            ctx, construire_serveur_bases(ctx, travail.cible_id or ""), parent_id=travail.cible_id
        )
        # Un serveur par moteur partagé du VPS (mariadb + mysql + postgresql + mongodb
        # + redis, conteneurs posés par `construire_cloud_init`) : l'interface
        # « Databases » les liste tous.
        for moteur in ("mysql", "postgresql", "mongodb", "redis"):
            await depot_bases.creer(
                ctx,
                construire_serveur_bases_moteur(ctx, travail.cible_id or "", moteur),
                parent_id=travail.cible_id,
            )
        # Plan de sauvegarde de l'hébergement (VPS + domaine protégés par défaut) —
        # sans lui, un client réel n'avait jamais de sauvegarde (seule la démo en
        # recevait une, cf. `web_backup.service.assurer_plan_pour_hebergement`).
        from synelia.modules.web_backup import service as backup_service

        await backup_service.assurer_plan_pour_hebergement(
            ctx,
            travail.cible_id or "",
            h.domaineProvisoire or h.domaine or h.serveur.nom,
            h.serveur.nom,
        )
        travail.contexte = {**travail.contexte, "serveur_bases_id": base.id}
        await depot.definir_statut(ctx, travail.cible_id or "", "en_ligne")

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        if await _detruire_sur_proxmox(ctx, travail.cible_id or ""):
            await depot.definir_statut(ctx, travail.cible_id or "", "suspendu")
            return
        sid = await serveur_id(ctx, travail.cible_id or "", travail)
        if sid and sid != (travail.cible_id or ""):
            await asyncio.to_thread(amont().supprimer_serveur, sid)
        fip_id = travail.contexte.get("ssh_fip_id")
        if fip_id:
            await asyncio.to_thread(amont_identite().supprimer_ip_flottante, fip_id)
        n = amont_network()
        lb_id = (await zone_vps_secrets(ctx)).get("lb_id")
        policy_id = travail.contexte.get("lb_policy_id")
        if policy_id:
            await asyncio.to_thread(n.supprimer_regle_hote, policy_id, loadbalancer_id=lb_id)
        pool_id = travail.contexte.get("lb_pool_id")
        membre_id = travail.contexte.get("lb_membre_id")
        if pool_id and membre_id:
            await asyncio.to_thread(n.supprimer_membre, pool_id, membre_id, loadbalancer_id=lb_id)
        if pool_id:
            await asyncio.to_thread(n.supprimer_pool, pool_id, loadbalancer_id=lb_id)
        await depot.definir_statut(ctx, travail.cible_id or "", "suspendu")


@executeur("hebergement.supprimer")
class ExecuteurHebergementSupprimer(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        if await _detruire_sur_proxmox(ctx, travail.cible_id or ""):
            await depot_enfants(ctx, travail.cible_id or "")
            await depot.supprimer(ctx, travail.cible_id or "", logique=True)
            return
        try:
            secrets_avant = await depot.secrets(ctx, travail.cible_id or "")
        except Exception:  # noqa: BLE001
            secrets_avant = {}
        fip_id = secrets_avant.get("ssh_fip_id")
        if fip_id:
            await asyncio.to_thread(amont_identite().supprimer_ip_flottante, fip_id)
        sid = await serveur_id(ctx, travail.cible_id or "", travail)
        if sid and sid != (travail.cible_id or ""):
            await asyncio.to_thread(amont().supprimer_serveur, sid)
        secrets = await depot.secrets(ctx, travail.cible_id or "")
        n = amont_network()
        lb_id = (await zone_vps_secrets(ctx)).get("lb_id")
        policy_id = secrets.get("lb_policy_id")
        if policy_id:
            await asyncio.to_thread(n.supprimer_regle_hote, policy_id, loadbalancer_id=lb_id)
        # Domaines attachés après coup (`attachement-domaine`) : chacun porte sa propre
        # policy L7 sur ce même pool (cf. `appliquer_attachement_domaine`) — même motif que
        # les policies de `site.installer` juste en dessous, Octavia refuse de supprimer le
        # pool tant qu'une seule le référence encore.
        for cle, valeur in secrets.items():
            if cle.startswith(PREFIXE_POLICY_DOMAINE_ATTACHE) and valeur:
                await asyncio.to_thread(n.supprimer_regle_hote, valeur, loadbalancer_id=lb_id)
        # Avant de supprimer le pool : chaque application installée dessus (`site.installer`)
        # porte sa propre règle L7 sur ce même pool — Octavia refuse de le supprimer tant
        # qu'une policy le référence encore (vécu en direct, `Pool ... is in use by L7
        # policy ...`). `depot_enfants` les retire toutes avant qu'on tente `supprimer_pool`.
        await depot_enfants(ctx, travail.cible_id or "")
        pool_id = secrets.get("lb_pool_id")
        membre_id = secrets.get("lb_membre_id")
        if pool_id and membre_id:
            await asyncio.to_thread(n.supprimer_membre, pool_id, membre_id, loadbalancer_id=lb_id)
        if pool_id:
            await asyncio.to_thread(n.supprimer_pool, pool_id, loadbalancer_id=lb_id)
        await depot.supprimer(ctx, travail.cible_id or "", logique=True)


ETAPES_REDIMENSIONNEMENT_PALIER = [
    {"nom": "Appliquer le nouveau gabarit sur l’hyperviseur", "dureeS": 90},
    {"nom": "Étendre le système de fichiers", "dureeS": 20},
    {"nom": "Contrôler les services", "dureeS": 15},
]


@executeur("hebergement.redimensionner")
class ExecuteurHebergementRedimensionner(Executeur):
    """Montée de palier Web Cloud : redimensionne la VM de zone VPS et étend la partition racine."""

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        entree = travail.entree or {}
        gabarit_id = entree.get("gabarit_id")
        secrets = await _secrets(ctx, travail.cible_id or "")
        if vps_pve.ici(secrets):
            if index == 0:
                p, sid = await vps_pve.pilote_vm(ctx), secrets["serveur_id"]
                nom_palier = str(entree["palier"])
                await p.redimensionner(
                    sid,
                    Gabarit(
                        nom_palier, nom_palier, entree["vcpu"], entree["ramGo"], entree["diskGo"]
                    ),
                )
                # vCPU et RAM s'appliquent au redémarrage ; cloud-init y étend aussi la racine.
                await p.action(sid, "redemarrage")
                return f"Serveur porté au palier {nom_palier}"
            return None
        if index == 0:
            if not gabarit_id:
                raise erreurs.validation(
                    "Gabarit cible manquant pour le redimensionnement.",
                    champs={"gabarit_id": "requis"},
                )
            sid = await serveur_id(ctx, travail.cible_id or "", travail)
            await asyncio.to_thread(amont().redimensionner, sid, str(gabarit_id))
            return f"Gabarit Nova {gabarit_id}"
        if index == 1 and isinstance(amont_ssh(), SshReel):
            await (await acces_vps(ctx, travail.cible_id or "")).executer(
                "growpart /dev/vda 3 2>/dev/null || true; resize2fs /dev/vda3 2>/dev/null || true"
            )
            return "Partition racine étendue"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot.definir_statut(ctx, travail.cible_id or "", "en_ligne")


@executeur("hebergement.redemarrer")
class ExecuteurHebergementRedemarrer(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 1:
            sid = await serveur_id(ctx, travail.cible_id or "", travail)
            if vps_pve.ici(await _secrets(ctx, travail.cible_id or "")):
                await (await vps_pve.pilote_vm(ctx)).action(sid, "redemarrage")
            else:
                await asyncio.to_thread(amont().action, sid, "redemarrage")
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot.definir_statut(ctx, travail.cible_id or "", "en_ligne")


@executeur("site.installer")
class ExecuteurSiteInstaller(Executeur):
    """Installe une application Docker supplémentaire sur une VM d'hébergement **déjà en
    service**, par SSH (`amont_ssh()`, clé de la zone VPS posée par `assurer_cle_ssh_zone`
    à la création de la VM) : écrit un `docker-compose.yml` dédié sous
    `_RACINE_DOCKER/sites/<siteId>/`, une route Traefik de plus (le provider fichier la
    reprend seul, sans redémarrage — `--providers.file.watch=true`), démarre les conteneurs,
    puis ajoute une règle L7 de plus sur le pool **déjà existant** de l'hébergement (même VM,
    même membre : inutile d'en recréer un, contrairement à `web_hebergement`/`web_drive` qui
    provisionnent chacun leur propre VM)."""

    compensable = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        site = await depot_sites.obtenir(ctx, travail.cible_id or "")
        if index == 0:
            hebergement = await depot.obtenir(ctx, site.hebergementId)
            application = application_pour_site(site.type, site.hote)
            mdp = jeton_opaque(16)
            compose, routage, fichiers = construire_site_stack(
                application, site.hote, site.phpVersion, mdp, site.id
            )
            # MariaDB (le cas échéant) naît du même `docker compose up -d` que l'application.
            vps = await installer_stack(
                ctx, hebergement, "site", site.id, compose, routage, fichiers
            )
            if fichiers:
                # Seulement ce que nous écrivons (statique, PHP nu). WordPress, PrestaShop et les
                # autres remplissent leur `www` au démarrage, en www-data : le leur reprendre
                # pendant la copie leur ôterait le droit d'écrire.
                await vps.executer(
                    f"chown -R 1000:1000 {_RACINE_SITES}/{site.id}/www 2>/dev/null || true"
                )
            await depot_sites.definir_secrets(
                ctx, site.id, {"application": application, "mot_de_passe": mdp}
            )
            c = dict(travail.contexte)
            c["application"] = application
            travail.contexte = c
            return f"{application} installé sur {hebergement.domaineProvisoire}"
        if index == 2:
            policy_id = await router_hote(ctx, site.hebergementId, site.id, site.hote)
            await depot_sites.definir_secrets(ctx, site.id, {"lb_policy_id": policy_id})
            travail.contexte = {**travail.contexte, "lb_policy_id": policy_id}
            return f"Domaine {site.hote} routé sur le load balancer partagé"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        site = await depot_sites.obtenir(ctx, travail.cible_id or "")
        await publier_hote(ctx, site.hebergementId, site.hote)
        await depot_sites.definir_statut(ctx, site.id, "en_ligne")

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        site = await depot_sites.obtenir(ctx, travail.cible_id or "")
        try:
            secrets = await depot_sites.secrets(ctx, site.id)
        except Exception:  # noqa: BLE001
            secrets = {}
        policy_id = travail.contexte.get("lb_policy_id") or secrets.get("lb_policy_id")
        await derouter_hote(ctx, site.hebergementId, site.id, policy_id)
        await retirer_stack(ctx, site.hebergementId, "site", site.id)
        await depot_sites.definir_statut(ctx, site.id, "suspendu")


@executeur("site.supprimer")
class ExecuteurSiteSupprimer(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        site = await depot_sites.obtenir(ctx, travail.cible_id or "")
        try:
            secrets = await depot_sites.secrets(ctx, site.id)
        except Exception:  # noqa: BLE001
            secrets = {}
        policy_id = secrets.get("lb_policy_id")
        await derouter_hote(ctx, site.hebergementId, site.id, policy_id)
        await retirer_stack(ctx, site.hebergementId, "site", site.id)
        from synelia.modules.projets import entree_dev01

        await asyncio.to_thread(entree_dev01.retirer, site.hote)
        await depot_sites.supprimer(ctx, site.id, logique=True)


@executeur("site.analyse_securite")
class ExecuteurSiteAnalyse(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        s = await depot_sites.obtenir(ctx, travail.cible_id or "")
        await depot_sites.remplacer(
            ctx,
            s.id,
            s.model_copy(
                update={"securite": m.Securite(waf=True, bruteForce=True, scanMalware=True)}
            ),
        )


@executeur("site.preproduction")
class ExecuteurSitePreproduction(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        s = await depot_sites.obtenir(ctx, travail.cible_id or "")
        await depot_sites.remplacer(
            ctx,
            s.id,
            s.model_copy(
                update={
                    "preproduction": m.Preproduction(
                        actif=True, hote=f"preprod.{s.hote}", derniereSync=maintenant()
                    ),
                    "statut": "en_ligne",
                }
            ),
        )


@executeur("site.mise_en_production")
class ExecuteurSiteMiseEnProduction(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        s = await depot_sites.obtenir(ctx, travail.cible_id or "")
        await depot_sites.remplacer(
            ctx, s.id, s.model_copy(update={"preproduction": None, "statut": "en_ligne"})
        )


@executeur("site.mise_a_jour")
class ExecuteurSiteMiseAJour(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        s = await depot_sites.obtenir(ctx, travail.cible_id or "")
        await depot_sites.remplacer(ctx, s.id, s.model_copy(update={"majEnAttente": 0}))


@executeur("base.export")
class ExecuteurBaseExport(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index != 2:
            return None
        serveur = await depot_bases.obtenir(ctx, travail.cible_id or "")
        entree = travail.entree or {}
        base = entree.get("base") or travail.label
        format_ = entree.get("format") or "sql"
        archive = await exporter_base(ctx, serveur.hebergementId, serveur.moteur, base, format_)
        travail.contexte = {**dict(travail.contexte), "archive_id": archive}
        return f"Archive déposée : {archive}"

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        return None


@executeur("base.import")
class ExecuteurBaseImport(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index != 1:
            return None
        serveur = await depot_bases.obtenir(ctx, travail.cible_id or "")
        entree = travail.entree or {}
        base = entree.get("base") or travail.label
        archive = entree.get("archiveId")
        if not archive:
            raise erreurs.validation("Archive d'import manquante.", champs={"archiveId": "requis"})
        await importer_base(ctx, serveur.hebergementId, serveur.moteur, base, archive)
        return f"Base {base} restaurée depuis {archive}"

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        return None


@executeur("tache.execution")
class ExecuteurTacheExecution(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        t = await depot_taches.obtenir(ctx, travail.cible_id or "")
        debut = maintenant()
        statut = "ok"
        try:
            # Avant ce correctif : `t.commande` n'était jamais exécutée, la tâche se
            # marquait `ok` sans que rien ne tourne réellement sur le VPS — faux succès
            # silencieux. `executer_commande_vps` garde la même discipline que partout
            # ailleurs (no-op simulé, 424 franc en réel si le VPS n'est pas joignable).
            await executer_commande_vps(ctx, t.hebergementId, t.commande)
        except Exception:  # noqa: BLE001 — une tâche cron qui échoue n'est pas une panne API
            statut = "echec"
        duree_s = max(1, int((maintenant() - debut).total_seconds()))
        await depot_taches.remplacer(
            ctx,
            t.id,
            t.model_copy(
                update={"derniereExecution": maintenant(), "statut": statut, "dureeS": duree_s}
            ),
        )


async def depot_enfants(ctx: Contexte, hebergement_id: str) -> None:
    await depot_comptes.supprimer_enfants(ctx, hebergement_id)
    await depot_taches.supprimer_enfants(ctx, hebergement_id)
    # Chaque application (`site.installer`) posée sur cet hébergement porte sa propre règle
    # L7 sur le pool partagé de la VM — Octavia refuse de supprimer un pool encore référencé
    # par une policy (`Pool ... is in use by L7 policy ...`, vécu en direct). Les retirer
    # d'abord est ce qui débloque la suppression du pool par `ExecuteurHebergementSupprimer`
    # juste après. La VM elle-même étant sur le point d'être détruite, inutile d'y faire un
    # `docker compose down` en plus : seule la policy compte ici.
    zone = await zone_vps_secrets(ctx)
    for s in await depot_sites.tous(ctx, filtre=lambda x: x.hebergementId == hebergement_id):
        try:
            secrets = await depot_sites.secrets(ctx, s.id)
        except Exception:  # noqa: BLE001
            secrets = {}
        policy_id = secrets.get("lb_policy_id")
        if policy_id:
            await asyncio.to_thread(
                amont_network().supprimer_regle_hote, policy_id, loadbalancer_id=zone.get("lb_id")
            )
        await depot_sites.supprimer(ctx, s.id, logique=True)
    # Drive n'est pas un enfant au sens du dépôt (pas de `hebergementId`, résolu par domaine) :
    # import tardif pour éviter le cycle (web_drive importe déjà web_hebergement). Même raison
    # de le faire ici — sa policy L7 vit sur ce même pool.
    from synelia.modules.web_drive.service import depot as depot_drive

    h = await depot.trouver(ctx, hebergement_id)
    if h and h.domaine:
        for d in await depot_drive.tous(ctx, filtre=lambda x: x.domaine == h.domaine):
            try:
                secrets = await depot_drive.secrets(ctx, d.id)
            except Exception:  # noqa: BLE001
                secrets = {}
            policy_id = secrets.get("lb_policy_id")
            if policy_id:
                await asyncio.to_thread(
                    amont_network().supprimer_regle_hote,
                    policy_id,
                    loadbalancer_id=zone.get("lb_id"),
                )
            await depot_drive.supprimer(ctx, d.id, logique=True)
