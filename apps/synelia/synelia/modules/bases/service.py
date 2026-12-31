from __future__ import annotations

import asyncio
import json

from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_fournisseurs import Gabarit, PiloteHote
from synelia_kernel.ids import jeton_opaque
from synelia_openstack import fournisseur
from synelia_openstack.compute import ComputeOpenStack, ComputeSimule

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.travaux import Executeur, executeur

depot = Depot("base_managee", m.BaseManagee)

PORTS = {"postgresql": 5432, "mysql": 3306, "mariadb": 3306, "mongodb": 27017, "redis": 6379}


def amont() -> ComputeSimule:
    return fournisseur(ComputeSimule, ComputeOpenStack)


# Le lab ne possède aujourd'hui que deux gabarits Nova réels — taillés pour Kubernetes,
# pas de gabarit dédié aux bases managées. On rattache les paliers les plus légers à
# `k8s.worker` et les autres à `k8s.master`, même convention que web_hebergement.
_GABARIT_NOM_PAR_PALIER = {
    "s1": "k8s.worker",
    "s2": "k8s.worker",
    "m1": "k8s.master",
    "m2": "k8s.master",
    "l1": "k8s.master",
    "xl1": "k8s.master",
}
# Repli en mode simulé (catalogue de démo sans `k8s.*`) : le plus proche du palier.
_GABARIT_SIMULE_PAR_PALIER = {
    "s1": "s1.small",
    "s2": "g1.medium",
    "m1": "g1.medium",
    "m2": "g1.large",
    "l1": "g1.large",
    "xl1": "g1.xlarge",
}


async def gabarit_pour_palier(palier: str) -> str:
    nom = _GABARIT_NOM_PAR_PALIER.get(palier, "k8s.worker")
    # `amont().gabarits()` (openstacksdk, synchrone) est déchargé via `asyncio.to_thread` :
    # même garde que `vms.service`, sans quoi un appel amont lent gèlerait la boucle asyncio
    # — donc l'API entière, tous tenants confondus.
    gabarits = await asyncio.to_thread(amont().gabarits)
    g = next((f for f in gabarits if f["nom"] == nom), None)
    if g:
        return str(g["id"])
    return _GABARIT_SIMULE_PAR_PALIER.get(palier, "g1.medium")


async def image_ubuntu() -> str:
    """Image système de l'instance : Ubuntu 24.04, ou la plus proche disponible."""
    images = await asyncio.to_thread(amont().images)
    img = next((i for i in images if i["id"] == "ubuntu-24.04"), None)
    if img is None:
        img = next((i for i in images if "ubuntu" in i["nom"].lower()), None)
    if img is None:
        img = images[0] if images else None
    return str(img["id"]) if img else "ubuntu-24.04"


# Image Docker + variables d'environnement de chaque moteur. `env_root_pass` fixe le mot de
# passe superutilisateur exigé par l'image officielle ; `env_user`/`env_pass` créent en plus
# un compte applicatif dédié (repris par `.../identifiants`) ; `env_db` pré-crée la base.
_MOTEUR_DOCKER: dict[str, dict[str, str]] = {
    "postgresql": {
        "image": "postgres",
        "env_root_pass": "POSTGRES_PASSWORD",
        "env_user": "POSTGRES_USER",
        "env_db": "POSTGRES_DB",
    },
    "mysql": {
        "image": "mysql",
        "env_root_pass": "MYSQL_ROOT_PASSWORD",
        "env_user": "MYSQL_USER",
        "env_pass": "MYSQL_PASSWORD",
        "env_db": "MYSQL_DATABASE",
    },
    "mariadb": {
        "image": "mariadb",
        "env_root_pass": "MARIADB_ROOT_PASSWORD",
        "env_user": "MARIADB_USER",
        "env_pass": "MARIADB_PASSWORD",
        "env_db": "MARIADB_DATABASE",
    },
    "mongodb": {
        "image": "mongo",
        "env_root_pass": "MONGO_INITDB_ROOT_PASSWORD",
        "env_user": "MONGO_INITDB_ROOT_USERNAME",
        "env_db": "MONGO_INITDB_DATABASE",
    },
    "redis": {"image": "redis"},
}


def utilisateur_pour_moteur(moteur: str) -> str:
    return "default" if moteur == "redis" else f"synelia_{moteur}"


def generer_identifiants(moteur: str) -> dict[str, str]:
    return {"utilisateur": utilisateur_pour_moteur(moteur), "mot_de_passe": jeton_opaque(16)}


def nouveau_mot_de_passe() -> str:
    return jeton_opaque(16)


def commande_docker(moteur: str, version: str, port: int, mot_de_passe: str, nom_base: str) -> str:
    """Le `docker run` du moteur demandé, exposé sur toutes les interfaces de la VM. La VM ne
    reçoit volontairement aucune IP publique : le port n'est atteignable que depuis le réseau
    privé de l'Espace Cloud (OpenStack : groupe de sécurité ; Proxmox : `sourcesAutorisees`)."""
    spec = _MOTEUR_DOCKER.get(moteur, _MOTEUR_DOCKER["postgresql"])
    image = f"{spec['image']}:{version}" if version else spec["image"]
    utilisateur = utilisateur_pour_moteur(moteur)
    variables = []
    if spec.get("env_root_pass"):
        variables.append(f"-e {spec['env_root_pass']}={mot_de_passe}")
    if spec.get("env_user"):
        variables.append(f"-e {spec['env_user']}={utilisateur}")
    if spec.get("env_pass"):
        variables.append(f"-e {spec['env_pass']}={mot_de_passe}")
    if spec.get("env_db"):
        variables.append(f"-e {spec['env_db']}={nom_base}")
    commande = f"redis-server --requirepass {mot_de_passe}" if moteur == "redis" else ""
    return " ".join(
        part
        for part in (
            "docker run -d --restart unless-stopped --name base-managee",
            f"-p {port}:{port}",
            *variables,
            image,
            commande,
        )
        if part
    )


def construire_cloud_init(
    moteur: str, version: str, port: int, mot_de_passe: str, nom_base: str
) -> str:
    """`#cloud-config` minimal (OpenStack) : Docker, puis le moteur."""
    return (
        "#cloud-config\n"
        "package_update: true\n"
        "packages:\n"
        "  - docker.io\n"
        "runcmd:\n"
        "  - systemctl enable --now docker\n"
        f"  - {commande_docker(moteur, version, port, mot_de_passe, nom_base)}\n"
    )


def script_moteur(docker_run: str) -> str:
    """Même installation que le cloud-init, jouée par l'agent invité (Proxmox)."""
    return f"""set -eu
if ! command -v docker >/dev/null; then
  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker.io
fi
systemctl enable --now docker
{docker_run}
"""


# (vCPU, RAM Go) des paliers sur une VM clonée ; OpenStack les tient de ses gabarits Nova.
_PALIERS_PVE = {
    "s1": (1, 2),
    "s2": (2, 4),
    "m1": (2, 8),
    "m2": (4, 16),
    "l1": (8, 32),
    "xl1": (16, 64),
}


async def hote(ctx: Contexte, espace_id: str):
    """Le pilote d'hôte du socle de l'Espace (Proxmox), sinon `None` : chemin Nova."""
    from synelia.cibles import pilote_espace_si

    return await pilote_espace_si(ctx, espace_id, PiloteHote)


async def creer_instance(
    ctx: Contexte, base: m.BaseManagee, nom: str, entree: dict, mot_de_passe: str
) -> dict[str, str]:
    """La VM de la base et son moteur : `{id, ip_privee}`."""
    from synelia.modules.espaces.service import depot as depot_espaces
    from synelia.modules.reseau.service import reseau_amont

    secrets_espace = await depot_espaces.secrets(ctx, base.espaceId)
    reseau_id = await reseau_amont(ctx, base.espaceId, entree.get("reseauId"))
    port = PORTS.get(base.moteur, 5432)
    p = await hote(ctx, base.espaceId)
    if p is not None:
        vcpu, ram = _PALIERS_PVE.get(base.palier, (2, 8))
        g = Gabarit(base.palier, base.palier, vcpu, ram, base.tailleGo or 20)
        h = await p.creer(nom, g, reseau_id, {"org": ctx.org_id_ou_none or "", "base": base.id})
        try:
            docker_run = commande_docker(base.moteur, base.version, port, mot_de_passe, base.nom)
            await p.executer(h["hote_id"], script_moteur(docker_run))
            sources = entree.get("sourcesAutorisees") or [
                (await depot_espaces.obtenir(ctx, base.espaceId)).cidr
            ]
            for source in sources:
                await p.ouvrir(h["hote_id"], source, port)
        except Exception:
            await p.supprimer(h["hote_id"])
            raise
        return {"id": h["hote_id"], "ip_privee": h["ip_privee"]}
    srv = await asyncio.to_thread(
        amont().creer_serveur,
        nom=nom,
        image_id=await image_ubuntu(),
        gabarit_id=entree.get("gabarit") or await gabarit_pour_palier(base.palier),
        reseau_id=reseau_id,
        identifiants=secrets_espace,
        org_id=ctx.org_id_ou_none,
        espace_id=base.espaceId,
        cloud_init=construire_cloud_init(base.moteur, base.version, port, mot_de_passe, base.nom),
    )
    return {"id": srv["id"], "ip_privee": srv.get("ip_privee") or ""}


async def supprimer_instance(ctx: Contexte, espace_id: str, sid: str) -> None:
    p = await hote(ctx, espace_id)
    if p is not None:
        await p.supprimer(sid)
    else:
        await asyncio.to_thread(amont().supprimer_serveur, sid)


def ip_privee(base_id: str) -> str:
    return f"10.{hash(base_id) % 250}.0.{hash('db') % 250 + 2}"


async def serveur_id(ctx: Contexte, base_id: str, travail: Travail | None = None) -> str:
    """Identifiant Nova du serveur : dans les secrets de la base (posé à la création), sinon le travail."""
    if travail and travail.contexte.get("serveur_id"):
        return str(travail.contexte["serveur_id"])
    try:
        sec = await depot.secrets(ctx, base_id)
    except Exception:  # noqa: BLE001
        sec = {}
    return str(sec.get("serveur_id") or base_id)


async def replica_serveur_ids(ctx: Contexte, base_id: str) -> list[str]:
    """Identifiants Nova des réplicas réels de la base, posés dans les secrets à chaque ajout
    (`ExecuteurBaseReplica.terminer`) — sérialisés en JSON, même convention que `sauvegarde.
    service` pour une liste dans un secret (`chiffrer` ne prend qu'une chaîne)."""
    try:
        sec = await depot.secrets(ctx, base_id)
    except Exception:  # noqa: BLE001
        sec = {}
    return list(json.loads(sec.get("replica_serveur_ids") or "[]"))


@executeur("base.create")
class ExecuteurBaseCreate(Executeur):
    compensable = True
    cree_serveurs = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 0:
            base = await depot.obtenir(ctx, travail.cible_id or "")
            secrets_base = await depot.secrets(ctx, base.id)
            srv = await creer_instance(
                ctx,
                base,
                f"db-{base.id[:8]}",
                travail.entree or {},
                secrets_base.get("mot_de_passe", ""),
            )
            c = dict(travail.contexte)
            c["serveur_id"] = srv["id"]
            await depot.definir_secrets(ctx, base.id, {"serveur_id": srv["id"]})
            c["ip_privee"] = srv.get("ip_privee") or ip_privee(base.id)
            travail.contexte = c
            return f"Serveur amont {srv['id']} créé"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        ip = travail.contexte.get("ip_privee") or ip_privee(travail.cible_id or "")
        await depot.modifier(ctx, travail.cible_id or "", {"host": ip, "statut": "running"})

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        sid = await serveur_id(ctx, travail.cible_id or "", travail)
        if sid and sid != (travail.cible_id or ""):
            base = await depot.obtenir(ctx, travail.cible_id or "")
            await supprimer_instance(ctx, base.espaceId, sid)
        await depot.definir_statut(ctx, travail.cible_id or "", "degraded")


@executeur("base.replica")
class ExecuteurBaseReplica(Executeur):
    """Provisionne un vrai second serveur amont pour le réplica (même image/gabarit/moteur que
    l'instance primaire — cf. `ExecuteurBaseCreate`). La « synchronisation des données » reste
    hors périmètre au sens strict (aucune réplication logique en continu n'est pilotée : comme
    la rotation d'identifiants ci-dessus, l'API n'a pas d'accès SSH/exec pour configurer le
    moteur à distance) ; ce qui est réel ici, c'est bien l'instance elle-même — plus un simple
    compteur incrémenté sans aucune ressource derrière."""

    compensable = True
    cree_serveurs = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 0:
            base = await depot.obtenir(ctx, travail.cible_id or "")
            secrets_base = await depot.secrets(ctx, base.id)
            srv = await creer_instance(
                ctx,
                base,
                f"db-{base.id[:8]}-rl-{travail.id[:8]}",
                {},
                secrets_base.get("mot_de_passe", ""),
            )
            c = dict(travail.contexte)
            c["serveur_id"] = srv["id"]
            travail.contexte = c
            return f"Serveur amont {srv['id']} créé"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        base = await depot.obtenir(ctx, travail.cible_id or "")
        nouveau_serveur_id = travail.contexte.get("serveur_id")
        if nouveau_serveur_id:
            existants = await replica_serveur_ids(ctx, base.id)
            existants.append(str(nouveau_serveur_id))
            await depot.definir_secrets(
                ctx, base.id, {"replica_serveur_ids": json.dumps(existants)}
            )
        await depot.remplacer(
            ctx,
            base.id,
            base.model_copy(
                update={"replicas": travail.contexte.get("replicas", base.replicas + 1)}
            ),
        )

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        # Instance primaire non affectée par l'échec d'un ajout de réplica : seul le serveur
        # fraîchement créé (s'il existe) doit être nettoyé, pas le statut de la base.
        sid = travail.contexte.get("serveur_id")
        if sid:
            base = await depot.obtenir(ctx, travail.cible_id or "")
            await supprimer_instance(ctx, base.espaceId, str(sid))


@executeur("base.restore")
class ExecuteurBaseRestore(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 0:
            sid = await serveur_id(ctx, travail.cible_id or "", travail)
            if sid and sid != (travail.cible_id or ""):
                base = await depot.obtenir(ctx, travail.cible_id or "")
                if (p := await hote(ctx, base.espaceId)) is not None:
                    await p.executer(sid, "docker restart base-managee")
                else:
                    await asyncio.to_thread(amont().action, sid, "redemarrage")
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot.definir_statut(ctx, travail.cible_id or "", "running")


@executeur("base.delete")
class ExecuteurBaseDelete(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        base = await depot.obtenir(ctx, travail.cible_id or "")
        sid = await serveur_id(ctx, base.id, travail)
        if sid and sid != base.id:
            await supprimer_instance(ctx, base.espaceId, sid)
        # Sans ce nettoyage, les réplicas réels posés par `ExecuteurBaseReplica` survivraient à
        # la suppression de la base — orphelins pour toujours, jamais facturés ni retrouvables
        # (même angle mort que `supprimer_snapshots_reels` en sauvegarde).
        for rid in await replica_serveur_ids(ctx, travail.cible_id or ""):
            await supprimer_instance(ctx, base.espaceId, rid)
        await depot.supprimer(ctx, travail.cible_id or "", logique=True)
