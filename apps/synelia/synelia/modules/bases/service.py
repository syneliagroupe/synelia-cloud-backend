from __future__ import annotations

import asyncio
import json
import time
import zlib
from contextlib import suppress
from datetime import datetime
from typing import Any

from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_fournisseurs import Gabarit, PiloteHote
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import jeton_opaque, nouvel_id
from synelia_openstack import fournisseur
from synelia_openstack.compute import ComputeOpenStack, ComputeSimule

from synelia.cibles import sur_socle, sur_son_socle
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.bases import installation as inst
from synelia.travaux import Executeur, demarrer_travail, executeur

depot = Depot("base_managee", m.BaseManagee)

PORTS = {"postgresql": 5432, "mysql": 3306, "mariadb": 3306, "mongodb": 27017, "redis": 6379}


def amont() -> ComputeSimule:
    return fournisseur(ComputeSimule, ComputeOpenStack)


# (vCPU, RAM Go) des paliers, les mêmes sur les deux socles : ce qui est annoncé, livré, facturé.
PALIERS = {
    "s1": (1, 2),
    "s2": (2, 4),
    "m1": (2, 8),
    "m2": (4, 16),
    "l1": (8, 32),
    "xl1": (16, 64),
}


async def gabarit_pour_palier(palier: str, taille_go: int) -> str:
    """Le gabarit Nova exactement à la taille du palier, au plus petit disque qui contient la
    base ; `422` s'il n'existe pas : jamais une autre machine que celle demandée."""
    if not amont().est_reel:
        return palier
    # `gabarits()` (openstacksdk, synchrone) bloquerait la boucle asyncio, donc toute l'API.
    gabarits = await asyncio.to_thread(amont().gabarits)
    par_palier = {
        p: [g for g in gabarits if (g["vcpu"], g["ramGo"]) == taille]
        for p, taille in PALIERS.items()
    }
    if not par_palier[palier]:
        offerts = [p for p, g in par_palier.items() if g]
        vcpu, ram = PALIERS[palier]
        raise erreurs.non_porte(
            f"Ce socle n'a pas de machine de {vcpu} vCPU et {ram} Go de RAM pour le palier "
            f"{palier}. Paliers disponibles : {', '.join(offerts) or 'aucun'}."
        )
    assez = [g for g in par_palier[palier] if g["diskGo"] >= taille_go]
    if not assez:
        maxi = max(g["diskGo"] for g in par_palier[palier])
        raise erreurs.non_porte(
            f"Sur ce socle, le palier {palier} est limité à {maxi} Go de disque "
            f"({taille_go} Go demandés)."
        )
    return str(min(assez, key=lambda g: g["diskGo"])["id"])


def exiger_palier(palier: str) -> None:
    if palier not in PALIERS:
        raise erreurs.validation("Palier inconnu.", {"palier": ", ".join(PALIERS)})


async def image_ubuntu() -> str:
    """Image système de l'instance : Ubuntu 24.04, ou la plus proche disponible."""
    images = await asyncio.to_thread(amont().images)
    img = next((i for i in images if i["id"] == "ubuntu-24.04"), None)
    if img is None:
        img = next((i for i in images if "ubuntu" in i["nom"].lower()), None)
    if img is None:
        img = images[0] if images else None
    return str(img["id"]) if img else "ubuntu-24.04"


def utilisateur_pour_moteur(moteur: str) -> str:
    return "default" if moteur == "redis" else f"synelia_{moteur}"


def generer_identifiants(moteur: str) -> dict[str, str]:
    return {"utilisateur": utilisateur_pour_moteur(moteur), "mot_de_passe": jeton_opaque(16)}


def nouveau_mot_de_passe() -> str:
    return jeton_opaque(16)


async def hote(ctx: Contexte, espace_id: str):
    """Le pilote d'hôte du socle de l'Espace (Proxmox), sinon `None` : chemin Nova."""
    from synelia.cibles import pilote_espace_si

    return await pilote_espace_si(ctx, espace_id, PiloteHote)


@sur_son_socle
async def reel(ctx: Contexte, base: m.BaseManagee) -> bool:
    """Faux quand rien ne tourne derrière la base (mode simulé, démonstration)."""
    return await hote(ctx, base.espaceId) is not None or amont().est_reel


def max_connexions(palier: str) -> int:
    return {"s1": 25, "s2": 50, "m1": 100, "m2": 200, "l1": 500, "xl1": 1000}.get(palier, 100)


# ── dans la VM : lancer une opération, attendre son sort ─────────────────
_PAUSE_S = 10.0
_DELAI_S = 2 * 3600.0  # copie d'une grosse base comprise


def _op(travail: Travail) -> str:
    """Propre à chaque essai : une relance ne doit pas lire le sort de l'essai précédent.
    La fin de l'identifiant, son début étant l'heure (UUID v7)."""
    return f"{travail.id[-12:]}-{travail.essai}"


async def _reglages(ctx: Contexte, base: m.BaseManagee, op: str, **surcharges: Any):
    sec = await depot.secrets(ctx, base.id)
    valeurs: dict[str, Any] = {
        "moteur": base.moteur,
        "version": base.version,
        "port": PORTS.get(base.moteur, 5432),
        "utilisateur": sec.get("utilisateur") or utilisateur_pour_moteur(base.moteur),
        "mot_de_passe": sec.get("mot_de_passe", ""),
        "base": nom_sql(base, sec),
        "op": op,
        "pitr": base.pitr,
        "serveur_id": int(sec.get("serveur_sql_id") or 1),
        "console": await hote(ctx, base.espaceId) is None,
    }
    return inst.Reglages(**{**valeurs, **surcharges})


def nom_sql(base: m.BaseManagee, secrets: dict[str, str]) -> str:
    """Une base restaurée porte un autre nom au portail, mais contient la base d'origine."""
    return secrets.get("nom_sql") or base.nom


@sur_son_socle
async def etat_instance(ctx: Contexte, espace_id: str, sid: str) -> inst.Etat | None:
    """Ce que dit la VM : par l'agent invité, ou par son battement sur la console série."""
    p = await hote(ctx, espace_id)
    if p is not None:
        return inst.lire_etat(await p.executer(sid, inst.ETAT))
    lignes = await asyncio.to_thread(amont().journaux, sid, 200)
    return inst.lire_etat("\n".join(lignes))


@sur_son_socle
async def attendre_instance(
    ctx: Contexte, base: m.BaseManagee, sid: str, op: str | None, depuis: int = 0
) -> None:
    """Rend la main quand le moteur répond et que l'opération `op` a abouti ; lève sinon.
    Sans `op` (redémarrage) : quand il répond, à une date postérieure à `depuis`."""
    if not await reel(ctx, base):
        return
    fin, dernier = time.monotonic() + _DELAI_S, "la VM n'a rien dit"
    while True:
        try:
            e = await etat_instance(ctx, base.espaceId, sid)
        except erreurs.AppError as exc:
            if exc.statut == 404:
                raise
            e, dernier = None, exc.message  # VM qui redémarre, amont qui tousse : on insiste
        if e is not None and op is None and e.ts >= depuis and e.service and e.etat != "attente":
            return
        if e is not None and e.op == op:
            if e.etat == "ok":
                return
            if e.etat == "echec":
                raise erreurs.amont_indisponible("base managée", e.raison)
            dernier = e.etat
        if time.monotonic() > fin:
            raise erreurs.amont_indisponible(
                "base managée", f"Le moteur ne répond pas ({dernier})."
            )
        await asyncio.sleep(_PAUSE_S)


# ── la VM ────────────────────────────────────────────────────────────────
@sur_son_socle
async def creer_instance(
    ctx: Contexte,
    base: m.BaseManagee,
    nom: str,
    reglages: inst.Reglages,
    operation: str = "installer",
    *arguments: str,
    image: str | None = None,
    primaire: str | None = None,
) -> dict[str, str]:
    """La VM de la base, où `operation` démarre : `{id, ip_privee}`. `image` : ce qu'elle copie
    au lieu d'une VM neuve (VM Proxmox, image Glance). `primaire` : la VM à recopier."""
    from synelia.modules.espaces.service import depot as depot_espaces
    from synelia.modules.reseau.service import reseau_amont

    sec = await depot.secrets(ctx, base.id)
    secrets_espace = await depot_espaces.secrets(ctx, base.espaceId)
    reseau_id = await reseau_amont(ctx, base.espaceId, sec.get("reseau_id"))
    script = inst.amorce(reglages, operation, *arguments)
    p = await hote(ctx, base.espaceId)
    if p is not None:
        h = await p.creer(
            nom,
            _gabarit_pve(base.palier, base.tailleGo),
            reseau_id,
            {"org": ctx.org_id_ou_none or "", "base": base.id},
            **({"source": image} if image else {}),
        )
        sid, ip = h["hote_id"], h["ip_privee"]
        try:
            sources = json.loads(sec.get("sources") or "[]") or [
                (await depot_espaces.obtenir(ctx, base.espaceId)).cidr
            ]
            for source in sources:
                await p.ouvrir(sid, source, reglages.port)
            if primaire:
                await p.ouvrir(primaire, f"{ip}/32", reglages.port)
                await p.ouvrir(sid, f"{base.host}/32", reglages.port)
            await p.executer(sid, script)
        except Exception:
            await p.supprimer(sid)
            raise
        return {"id": sid, "ip_privee": ip}
    srv = await asyncio.to_thread(
        amont().creer_serveur,
        nom=nom,
        image_id=image or await image_ubuntu(),
        gabarit_id=await gabarit_pour_palier(base.palier, base.tailleGo),
        reseau_id=reseau_id,
        identifiants=secrets_espace,
        org_id=ctx.org_id_ou_none,
        espace_id=base.espaceId,
        cloud_init=inst.cloud_init(script),
    )
    ip = srv.get("ip_privee")
    if not ip:
        if amont().est_reel:
            await supprimer_instance(ctx, base.espaceId, srv["id"])
            raise erreurs.amont_indisponible("nova", "L'instance n'a reçu aucune adresse privée.")
        ip = ip_privee(base.id)
    return {"id": srv["id"], "ip_privee": ip}


def _gabarit_pve(palier: str, taille_go: int) -> Gabarit:
    vcpu, ram = PALIERS[palier]
    return Gabarit(palier, palier, vcpu, ram, taille_go or 20)


@sur_son_socle
async def supprimer_instance(ctx: Contexte, espace_id: str, sid: str) -> None:
    p = await hote(ctx, espace_id)
    if p is not None:
        await p.supprimer(sid)
    else:
        await asyncio.to_thread(amont().supprimer_serveur, sid)


def ip_privee(base_id: str) -> str:
    """Mode simulé seulement."""
    return f"10.{hash(base_id) % 250}.0.{hash('db') % 250 + 2}"


async def serveur_id(ctx: Contexte, base_id: str, travail: Travail | None = None) -> str:
    """Identifiant amont du serveur : secrets de la base (posé à la création), sinon le travail."""
    if travail and travail.contexte.get("serveur_id"):
        return str(travail.contexte["serveur_id"])
    try:
        sec = await depot.secrets(ctx, base_id)
    except Exception:  # noqa: BLE001
        sec = {}
    return str(sec.get("serveur_id") or base_id)


async def replica_serveur_ids(ctx: Contexte, base_id: str) -> list[str]:
    """Identifiants amont des réplicas de la base, sérialisés en JSON dans ses secrets
    (`chiffrer` ne prend qu'une chaîne)."""
    try:
        sec = await depot.secrets(ctx, base_id)
    except Exception:  # noqa: BLE001
        sec = {}
    return list(json.loads(sec.get("replica_serveur_ids") or "[]"))


async def _creer_replica(ctx: Contexte, base: m.BaseManagee, op: str) -> dict[str, str]:
    reglages = await _reglages(
        ctx, base, op, role="replica", pitr=False, serveur_id=_serveur_sql_id(op)
    )
    return await creer_instance(
        ctx,
        base,
        f"db-{base.id[:8]}-rl-{op[:12]}",
        reglages,
        "repliquer",
        base.host,
        primaire=await serveur_id(ctx, base.id),
    )


async def _enregistrer_replica(ctx: Contexte, base_id: str, sid: str) -> None:
    ids = [*await replica_serveur_ids(ctx, base_id), sid]
    await depot.definir_secrets(ctx, base_id, {"replica_serveur_ids": json.dumps(ids)})
    base = await depot.obtenir(ctx, base_id)
    await depot.modifier(ctx, base_id, {"replicas": base.replicas + 1})


def _serveur_sql_id(graine: str) -> int:
    """`server-id` MySQL/MariaDB : deux serveurs qui se suivent ne doivent pas le partager."""
    return zlib.crc32(graine.encode()) % 4_000_000_000 + 1


# ── ce que les routes demandent ──────────────────────────────────────────
async def exiger_disponible(ctx: Contexte, base: m.BaseManagee) -> None:
    """Une opération à la fois, et seulement sur une base dont la VM porte `base.sh`."""
    if base.statut == "maintenance":
        raise erreurs.conflit("Une opération est déjà en cours sur cette base.", "base_occupee")
    if await reel(ctx, base) and not (await depot.secrets(ctx, base.id)).get("gestion"):
        raise erreurs.conflit(
            "Cette base date d'avant les réplicas, la restauration et la montée de version : "
            "créez-en une nouvelle et importez-y vos données.",
            "base_ancienne",
        )


@sur_son_socle
async def creer(ctx: Contexte, corps: m.BaseManageeCreation) -> tuple[m.BaseManagee, dict]:
    if corps.version and not inst.version_valide(corps.version):
        message = "Attendu : un numéro de version, par exemple « 16 » ou « 8.4 »."
        raise erreurs.validation(message, {"version": message})
    exiger_palier(corps.palier)
    await _verifier_quota(
        ctx, corps.espaceId, corps.palier, corps.tailleGo or 20, 1 + (corps.replicas or 0)
    )
    if await hote(ctx, corps.espaceId) is None:
        await gabarit_pour_palier(corps.palier, corps.tailleGo or 20)
    identifiants = generer_identifiants(corps.moteur)
    base = m.BaseManagee(
        id=nouvel_id(),
        espaceId=corps.espaceId,
        nom=corps.nom,
        moteur=corps.moteur,
        version=corps.version,
        palier=corps.palier,
        ha=bool(corps.ha),
        tailleGo=corps.tailleGo or 20,
        connexions=m.Connexions(actives=0, max=max_connexions(corps.palier)),
        replicas=0,  # chaque réplica se compte une fois en service
        statut="maintenance",
        # Le formulaire la demande par défaut : la fiche dit ce que le moteur porte vraiment.
        pitr=bool(corps.pitr) and corps.moteur in inst.MOTEURS_PITR,
        host="",
    )
    await depot.creer(
        ctx,
        base,
        secrets={
            **identifiants,
            "gestion": "1",
            "serveur_sql_id": str(_serveur_sql_id(base.id)),
            "reseau_id": corps.reseauId or "",
            "sources": json.dumps(corps.sourcesAutorisees or []),
        },
    )
    etapes = [
        {"nom": f"Provisionner l'instance {corps.moteur}", "dureeS": 45},
        {"nom": "Installer le moteur et vérifier qu'il répond", "dureeS": 120},
        *(
            {"nom": f"Ajouter le réplica de lecture {i + 1}", "dureeS": 120}
            for i in range(corps.replicas or 0)
        ),
    ]
    travail = await demarrer_travail(
        ctx,
        "base.create",
        base.nom,
        cible_type="base_managee",
        cible_id=base.id,
        entree=corps.model_dump(mode="json"),
        etapes=etapes,
    )
    return base, travail


@sur_son_socle
async def _valider_modification(
    ctx: Contexte, base: m.BaseManagee, corps: m.BaseManageeCreation
) -> dict[str, Any]:
    """Ce qui change, ou une erreur qui dit pourquoi ce n'est pas possible."""
    sec = await depot.secrets(ctx, base.id)
    fixes = {
        "espaceId": base.espaceId,
        "nom": base.nom,
        "moteur": base.moteur,
        "ha": base.ha,
        "replicas": base.replicas,
        "reseauId": sec.get("reseau_id") or None,
        "sourcesAutorisees": json.loads(sec.get("sources") or "[]") or None,
    }
    for champ, actuel in fixes.items():
        if (demande := getattr(corps, champ)) is not None and demande != actuel:
            message = (
                "Ajoutez un réplica par l'action dédiée."
                if champ == "replicas"
                else "Ne se change pas après la création."
            )
            raise erreurs.validation(f"« {champ} » : {message}", {champ: message})
    demandes = {k: getattr(corps, k) for k in ("version", "palier", "tailleGo", "pitr")}
    c = {k: v for k, v in demandes.items() if v is not None and v != getattr(base, k)}
    if not c:
        return c
    if "version" in c:
        if not inst.version_valide(c["version"]):
            raise erreurs.validation("Version inconnue.", {"version": "Attendu : 16 ou 16.4."})
        if inst.recule(base.version, c["version"]):
            raise erreurs.validation(
                "Un moteur ne revient pas à une version antérieure.",
                {"version": f"Au moins {base.version}."},
            )
        if base.moteur == "mongodb" and inst.est_majeure("mongodb", base.version, c["version"]):
            raise erreurs.non_porte("MongoDB : le changement de version majeure n'est pas proposé.")
    if "palier" in c:
        exiger_palier(c["palier"])
    if c.get("tailleGo", base.tailleGo) < base.tailleGo:
        raise erreurs.validation(
            "Un disque ne se réduit pas.", {"tailleGo": f"Au moins {base.tailleGo} Go."}
        )
    if c.get("pitr") and base.moteur not in inst.MOTEURS_PITR:
        raise erreurs.non_porte(f"Restauration à un instant non proposée pour {base.moteur}.")
    if await hote(ctx, base.espaceId) is None and amont().est_reel:
        # Pas d'agent invité sur OpenStack : seul ce que Nova fait de l'extérieur est possible,
        # un gabarit plus grand, dont l'image agrandit elle-même le disque au redémarrage.
        if hors := [k for k in ("version", "pitr") if k in c]:
            raise erreurs.non_porte(
                "Sur ce socle, une base en service change de palier ou de disque seulement "
                f"({', '.join(hors)} demandé). Créez une nouvelle base et importez-y vos données."
            )
        await gabarit_pour_palier(c.get("palier", base.palier), c.get("tailleGo", base.tailleGo))
    return c


async def modifier(ctx: Contexte, base: m.BaseManagee, corps: m.BaseManageeCreation) -> dict:
    """Lance le changement et rend ce qui change. La fiche ne montre une nouvelle valeur
    qu'une fois en service ; d'ici là, `maintenance`."""
    c = await _valider_modification(ctx, base, corps)
    if not c:
        return c
    await exiger_disponible(ctx, base)
    if "palier" in c or "tailleGo" in c:
        from synelia.modules.espaces.service import verifier_quota

        (vcpu, ram), (vcpu0, ram0) = PALIERS[c.get("palier", base.palier)], PALIERS[base.palier]
        n = 1 + base.replicas
        await verifier_quota(
            ctx,
            base.espaceId,
            max(0, n * (vcpu - vcpu0)),
            max(0, n * (ram - ram0)),
            n * (c.get("tailleGo", base.tailleGo) - base.tailleGo),
        )
    operations = []
    if "palier" in c or "tailleGo" in c:
        operations.append(("taille", "Redimensionner et redémarrer l'instance", 90))
    if "version" in c or "pitr" in c:
        operations.append(("moteur", "Appliquer au moteur, avec retour arrière", 180))
    if "version" in c and base.replicas:
        operations.append(("replicas", "Recopier les réplicas à la nouvelle version", 180))
    await depot.definir_statut(ctx, base.id, "maintenance")
    await demarrer_travail(
        ctx,
        "base.update",
        base.nom,
        cible_type="base_managee",
        cible_id=base.id,
        entree=c,
        contexte={"operations": [o[0] for o in operations]},
        etapes=[{"nom": o[1], "dureeS": o[2]} for o in operations],
    )
    return c


async def _verifier_quota(
    ctx: Contexte, espace_id: str, palier: str, taille_go: int, instances: int = 1
) -> None:
    from synelia.modules.espaces.service import verifier_quota

    vcpu, ram = PALIERS[palier]
    await verifier_quota(ctx, espace_id, instances * vcpu, instances * ram, instances * taille_go)


async def ajouter_replica(ctx: Contexte, base: m.BaseManagee, site: str | None) -> dict[str, Any]:
    from synelia.modules.espaces.service import depot as depot_espaces

    if site and site != (await depot_espaces.obtenir(ctx, base.espaceId)).site:
        raise erreurs.non_porte("Un réplica vit dans l'Espace de sa base : même site.")
    await exiger_disponible(ctx, base)
    await _verifier_quota(ctx, base.espaceId, base.palier, base.tailleGo)
    return await demarrer_travail(
        ctx,
        "base.replica",
        base.nom,
        cible_type="base_managee",
        cible_id=base.id,
        etapes=[
            {"nom": "Provisionner le réplica de lecture", "dureeS": 60},
            {"nom": "Copier les données et suivre la primaire", "dureeS": 120},
        ],
    )


async def restaurer(
    ctx: Contexte, base: m.BaseManagee, instant: datetime, nom: str
) -> dict[str, Any]:
    if not base.pitr:
        raise erreurs.conflit(
            "Le PITR n'est pas activé sur cette base : aucune restauration possible.",
            code="pitr_desactive",
        )
    if instant > maintenant():
        raise erreurs.validation("Cet instant est à venir.", {"instant": "Dans le passé."})
    await depot.exiger_nom_libre(ctx, nom)
    await exiger_disponible(ctx, base)
    await _verifier_quota(ctx, base.espaceId, base.palier, base.tailleGo)
    sec = await depot.secrets(ctx, base.id)
    nouvelle = base.model_copy(
        update={
            "id": nouvel_id(),
            "nom": nom,
            "replicas": 0,
            "statut": "maintenance",
            "host": "",
        }
    )
    await depot.creer(
        ctx,
        nouvelle,
        secrets={
            **{k: v for k, v in sec.items() if k not in ("serveur_id", "replica_serveur_ids")},
            "nom_sql": nom_sql(base, sec),
            "serveur_sql_id": str(_serveur_sql_id(nouvelle.id)),
        },
    )
    return await demarrer_travail(
        ctx,
        "base.restore",
        nom,
        cible_type="base_managee",
        cible_id=nouvelle.id,
        entree={"source": base.id, "instant": int(instant.timestamp())},
        etapes=[
            {"nom": "Vérifier que l'instant est restaurable", "dureeS": 5},
            {"nom": "Copier l'instance d'origine", "dureeS": 120},
            {"nom": "Rejouer les journaux jusqu'à l'instant demandé", "dureeS": 120},
        ],
    )


# ── exécuteurs ───────────────────────────────────────────────────────────
def _noter(travail: Travail, **valeurs: Any) -> None:
    travail.contexte = {**travail.contexte, **valeurs}  # colonne JSON : jamais en place


class _CreationDeBase(Executeur):
    """Commun à la création et à la restauration : une instance neuve, à défaire si échec."""

    compensable = True
    cree_serveurs = True

    async def _lancer(self, ctx: Contexte, travail: Travail, base: m.BaseManagee, *a, **kw) -> str:
        op = _op(travail)
        srv = await creer_instance(
            ctx, base, f"db-{base.id[:8]}", await _reglages(ctx, base, op), *a, **kw
        )
        await depot.definir_secrets(ctx, base.id, {"serveur_id": srv["id"]})
        await depot.modifier(ctx, base.id, {"host": srv["ip_privee"], "statut": "maintenance"})
        _noter(travail, serveur_id=srv["id"], op=op)
        return f"Serveur amont {srv['id']} créé"

    async def _attendre(self, ctx: Contexte, travail: Travail) -> str:
        base = await depot.obtenir(ctx, travail.cible_id or "")
        await attendre_instance(ctx, base, travail.contexte["serveur_id"], travail.contexte["op"])
        return f"{base.moteur} répond sur {base.host}:{PORTS.get(base.moteur, 5432)}"

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot.definir_statut(ctx, travail.cible_id or "", "running")

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        base = await depot.obtenir(ctx, travail.cible_id or "")
        for sid in [
            travail.contexte.get("replica_en_cours"),
            *await replica_serveur_ids(ctx, base.id),
            travail.contexte.get("serveur_id"),
        ]:
            if sid:
                await supprimer_instance(ctx, base.espaceId, sid)
        _noter(travail, serveur_id=None, replica_en_cours=None)
        await depot.definir_secrets(ctx, base.id, {"serveur_id": "", "replica_serveur_ids": "[]"})
        await depot.modifier(ctx, base.id, {"statut": "degraded", "replicas": 0})


@executeur("base.create")
class ExecuteurBaseCreate(_CreationDeBase):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 0:
            base = await depot.obtenir(ctx, travail.cible_id or "")
            return await self._lancer(ctx, travail, base)
        if index == 1:
            return await self._attendre(ctx, travail)
        base = await depot.obtenir(ctx, travail.cible_id or "")
        op = f"{_op(travail)}-{index}"
        srv = await _creer_replica(ctx, base, op)
        _noter(travail, replica_en_cours=srv["id"])
        await attendre_instance(ctx, base, srv["id"], op)
        await _enregistrer_replica(ctx, base.id, srv["id"])
        _noter(travail, replica_en_cours=None)
        return f"Réplica en lecture sur {srv['ip_privee']}"


@executeur("base.replica")
class ExecuteurBaseReplica(Executeur):
    """Un second serveur qui recopie la primaire puis la suit en continu. L'adresse du réplica
    est dite dans l'étape : le contrat ne la porte pas encore sur la fiche."""

    compensable = True
    cree_serveurs = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        base = await depot.obtenir(ctx, travail.cible_id or "")
        if index == 0:
            op = _op(travail)
            srv = await _creer_replica(ctx, base, op)
            _noter(travail, serveur_id=srv["id"], ip_privee=srv["ip_privee"], op=op)
            return f"Serveur amont {srv['id']} créé"
        c = travail.contexte
        await attendre_instance(ctx, base, c["serveur_id"], c["op"])
        return f"Réplica en lecture sur {c['ip_privee']}:{PORTS.get(base.moteur, 5432)}"

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await _enregistrer_replica(ctx, travail.cible_id or "", travail.contexte["serveur_id"])

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        # La primaire n'est pas touchée par l'échec d'un ajout de réplica.
        if sid := travail.contexte.get("serveur_id"):
            base = await depot.obtenir(ctx, travail.cible_id or "")
            await supprimer_instance(ctx, base.espaceId, str(sid))
            _noter(travail, serveur_id=None)


@executeur("base.restore")
class ExecuteurBaseRestore(_CreationDeBase):
    """Copie la VM d'origine en marche, journaux compris, puis ramène la copie à l'instant
    demandé : l'originale continue de servir."""

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        instant = int((travail.entree or {})["instant"])
        if index == 2:
            return await self._attendre(ctx, travail)
        source = await depot.obtenir(ctx, (travail.entree or {})["source"])
        sid = await serveur_id(ctx, source.id)
        if index == 0:
            if not await reel(ctx, source):
                return None
            e = await etat_instance(ctx, source.espaceId, sid)
            if e is None or e.depuis is None or instant < e.depuis:
                debut = (
                    f"{datetime.fromtimestamp(e.depuis, maintenant().tzinfo):%d/%m/%Y %H:%M:%S} GMT"
                    if e and e.depuis
                    else "aucune sauvegarde"
                )
                raise erreurs.conflit(
                    f"Cet instant n'est pas couvert : première sauvegarde, {debut}.",
                    "hors_fenetre_pitr",
                )
            return None
        nouvelle = await depot.obtenir(ctx, travail.cible_id or "")
        # La copie doit tenir : l'origine a pu grandir depuis la demande.
        nouvelle = nouvelle.model_copy(update={"tailleGo": max(nouvelle.tailleGo, source.tailleGo)})
        if await hote(ctx, source.espaceId) is not None:
            image = sid
        else:
            async with sur_socle(ctx, source.espaceId):
                image = await asyncio.to_thread(
                    amont().instantane,
                    sid,
                    f"restauration-{nouvelle.id[-12:]}",
                    identifiants=await self._identifiants(ctx, source),
                )
            _noter(travail, image_id=image)
        return await self._lancer(ctx, travail, nouvelle, "restaurer", str(instant), image=image)

    async def _identifiants(self, ctx: Contexte, base: m.BaseManagee) -> dict[str, str]:
        from synelia.modules.espaces.service import depot as depot_espaces

        return await depot_espaces.secrets(ctx, base.espaceId)

    async def _retirer_image(self, ctx: Contexte, travail: Travail) -> None:
        if image := travail.contexte.get("image_id"):
            base = await depot.obtenir(ctx, travail.cible_id or "")
            identifiants = await self._identifiants(ctx, base)
            # Glance garde l'image d'un serveur qui en dépend encore (Ceph) : sans gravité.
            with suppress(Exception):
                async with sur_socle(ctx, base.espaceId):
                    await asyncio.to_thread(
                        amont().supprimer_image, image, identifiants=identifiants
                    )
            _noter(travail, image_id=None)

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await self._retirer_image(ctx, travail)
        await super().terminer(ctx, travail)

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        await super().compenser(ctx, travail, index_echoue)
        await self._retirer_image(ctx, travail)


@executeur("base.update")
class ExecuteurBaseUpdate(Executeur):
    """Palier, disque, version, PITR : la primaire et ses réplicas."""

    compensable = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        base = await depot.obtenir(ctx, travail.cible_id or "")
        operation = travail.contexte["operations"][index]
        async with sur_socle(ctx, base.espaceId):
            return await getattr(self, f"_{operation}")(ctx, travail, base, travail.entree or {})

    async def _taille(self, ctx: Contexte, travail: Travail, base: m.BaseManagee, c: dict) -> None:
        palier, taille = c.get("palier", base.palier), c.get("tailleGo", base.tailleGo)
        p = await hote(ctx, base.espaceId)
        for sid in [*await replica_serveur_ids(ctx, base.id), await serveur_id(ctx, base.id)]:
            faits = travail.contexte.get("redimensionnes", [])
            if sid not in faits:
                if p is not None:
                    await p.redimensionner(sid, _gabarit_pve(palier, taille))
                else:
                    gabarit = await gabarit_pour_palier(palier, taille)
                    # Le gabarit en place contient déjà la nouvelle taille : Nova refuserait.
                    if gabarit != await gabarit_pour_palier(base.palier, base.tailleGo):
                        await asyncio.to_thread(amont().redimensionner, sid, gabarit)
                _noter(travail, redimensionnes=[*faits, sid])
            await attendre_instance(ctx, base, sid, None, depuis=int(time.time()))
        await depot.modifier(
            ctx,
            base.id,
            {
                "palier": palier,
                "tailleGo": taille,
                "connexions": {"actives": base.connexions.actives, "max": max_connexions(palier)},
            },
        )

    async def _moteur(self, ctx: Contexte, travail: Travail, base: m.BaseManagee, c: dict) -> None:
        version, pitr = c.get("version", base.version), c.get("pitr", base.pitr)
        if (p := await hote(ctx, base.espaceId)) is not None:
            op, sid = _op(travail), await serveur_id(ctx, base.id)
            reglages = await _reglages(
                ctx,
                base,
                op,
                version=version,
                pitr=pitr,
                majeure=inst.est_majeure(base.moteur, base.version, version),
            )
            await p.executer(sid, inst.amorce(reglages, "appliquer"))
            await attendre_instance(ctx, base, sid, op)
        await depot.modifier(ctx, base.id, {"version": version, "pitr": pitr})

    async def _replicas(
        self, ctx: Contexte, travail: Travail, base: m.BaseManagee, c: dict
    ) -> None:
        if (p := await hote(ctx, base.espaceId)) is None:
            return
        for i, sid in enumerate(await replica_serveur_ids(ctx, base.id)):
            op = f"{_op(travail)}-r{i}"
            reglages = await _reglages(
                ctx, base, op, role="replica", pitr=False, serveur_id=_serveur_sql_id(op)
            )
            await p.executer(sid, inst.amorce(reglages, "repliquer", base.host))
            await attendre_instance(ctx, base, sid, op)

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot.definir_statut(ctx, travail.cible_id or "", "running")

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        # `base.sh` a déjà rétabli l'ancienne version : reste à dire si la base sert.
        base = await depot.obtenir(ctx, travail.cible_id or "")
        statut = "running"
        if await reel(ctx, base):
            try:
                e = await etat_instance(ctx, base.espaceId, await serveur_id(ctx, base.id))
                statut = "running" if e and e.service else "degraded"
            except erreurs.AppError:
                statut = "degraded"
        await depot.definir_statut(ctx, base.id, statut)


@executeur("base.delete")
class ExecuteurBaseDelete(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        base = await depot.obtenir(ctx, travail.cible_id or "")
        sid = await serveur_id(ctx, base.id, travail)
        if sid and sid != base.id:
            await supprimer_instance(ctx, base.espaceId, sid)
        # Sans ce nettoyage, les réplicas survivraient à leur base, introuvables.
        for rid in await replica_serveur_ids(ctx, base.id):
            await supprimer_instance(ctx, base.espaceId, rid)
        await depot.supprimer(ctx, base.id, logique=True)
