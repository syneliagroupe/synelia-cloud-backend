"""Sauvegarde : plans, exécutions, points de restauration, restaurations, conformité 3-2-1."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import zlib
from datetime import datetime, timedelta
from typing import Any

from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_fournisseurs import vm as v_port
from synelia_kernel import erreurs
from synelia_kernel.chiffrement import dechiffrer
from synelia_kernel.dates import iso, maintenant
from synelia_kernel.ids import nouvel_id
from synelia_kernel.journal import journal
from synelia_kernel.marque import marquer

from synelia import push
from synelia.cibles import supprimer_serveurs_marques
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.projets import copies_base
from synelia.modules.projets.service import depot_service
from synelia.modules.stockage.service import (
    bloc,
    depot_volume,
    identifiants_espace,
    volume_id_reel,
)
from synelia.modules.vms.service import depot as depot_vms
from synelia.modules.vms.service import pilote_vm
from synelia.modules.vms.service import serveur_id as serveur_id_vm
from synelia.travaux import Executeur, executeur

log = journal("sauvegarde")

depot = Depot(
    "plan_sauvegarde", m.PlanSauvegarde, libelle="Plan de sauvegarde", champs_recherche=("nom",)
)
points = Depot(
    "point_restauration",
    m.PointRestauration,
    libelle="Point de restauration",
    champs_recherche=("resourceNom", "planNom"),
)
restaurations = Depot(
    "restauration", m.Restauration, libelle="Restauration", champs_recherche=("ressourceNom",)
)


# « continu » n'est plus accepté (une journalisation continue n'existe pas sur une machine) ; un
# plan enregistré avant ce refus tourne à la plus petite période que la plateforme tienne.
PERIODES = {
    "horaire": timedelta(hours=1),
    "continu": timedelta(hours=1),
    "quotidien": timedelta(days=1),
    "hebdo": timedelta(days=7),
}
RETENTION_MAX_JOURS = 3650

ETAPES_EXECUTION = [
    {"nom": "Valider l'état du plan", "dureeS": 5},
    {"nom": "Créer les copies", "dureeS": 130},
    {"nom": "Contrôler la présence des copies", "dureeS": 12},
]
ETAPES_VERIFICATION = [{"nom": "Retrouver la copie sur le socle", "dureeS": 10}]
ETAPES_RESTAURATION = [
    {"nom": "Vérifier le point de restauration", "dureeS": 10},
    {"nom": "Restaurer les données", "dureeS": 486},
]


def exiger_retention(jours: int | None) -> None:
    """Zéro ou négatif : la copie serait supprimée aussitôt écrite."""
    if jours is not None and not 1 <= jours <= RETENTION_MAX_JOURS:
        raise erreurs.validation(
            f"La rétention va de 1 à {RETENTION_MAX_JOURS} jours.",
            champs={"retentionJours": "hors limites"},
        )


def heure_minute(texte: str) -> tuple[int, int]:
    trouve = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", texte.strip())
    if not trouve:
        raise ValueError(texte)
    return int(trouve[1]), int(trouve[2])


def premiere_execution(corps: m.PlanSauvegardeCreation, plan_id: str, quand: datetime) -> datetime:
    """Le prochain début de `fenetre`, sinon la nuit prochaine entre 0 h et 4 h, à une minute
    propre au plan : tous les plans à la même heure se disputeraient l'hyperviseur."""
    if corps.frequence == "horaire":
        return quand + PERIODES["horaire"]
    if corps.fenetre:
        try:
            debut, _, fin = corps.fenetre.partition("-")
            h, mn = heure_minute(debut)
            heure_minute(fin)
        except ValueError:
            raise erreurs.validation(
                "Fenêtre attendue sous la forme `22:00-04:00`.", champs={"fenetre": "illisible"}
            ) from None
    else:
        h, mn = divmod(zlib.crc32(plan_id.encode()) % 240, 60)
    d = quand.replace(hour=h, minute=mn, second=0, microsecond=0)
    return d if d > quand else d + timedelta(days=1)


def execution_suivante(plan: m.PlanSauvegarde, quand: datetime) -> datetime:
    """La première échéance après `quand`, calée sur les précédentes. Les échéances manquées ne
    se rejouent pas : une seule copie de l'état présent les vaut toutes."""
    periode = PERIODES[plan.frequence]
    manquees = max(0, (quand - plan.prochaineExecution) // periode)
    return plan.prochaineExecution + (manquees + 1) * periode


def vms_du_plan(scope: m.Scope1, plan_id: str | None, vms: list[m.Vm]) -> list[m.Vm]:
    """Machines couvertes : celles que désigne la portée, et celles qu'on a rattachées au plan
    une par une (`Vm.backupPlanId`)."""

    def dans_la_portee(vm: m.Vm) -> bool:
        match scope.type:
            case "ressource":
                return vm.id == scope.valeur
            case "espace":
                return vm.espaceId == scope.valeur
            case "tag":
                return scope.valeur in (vm.tags or [])
        return False

    return [
        v
        for v in vms
        if v.statut not in ("creating", "error")
        and ((plan_id and v.backupPlanId == plan_id) or dans_la_portee(v))
    ]


async def cibles(
    ctx: Contexte, scope: m.Scope1, plan_id: str | None = None
) -> list[m.Vm | m.Volume | m.ServiceProjet]:
    """Ce qu'un plan protège aujourd'hui. Vide pour une ressource disparue ou un Espace sans
    machine."""
    if scope.type == "service":
        base = await depot_service.trouver(ctx, scope.valeur)
        bases = [base] if base and not copies_base.pourquoi_pas(base) else []
        return [*vms_du_plan(scope, plan_id, await depot_vms.tous(ctx)), *bases]
    volume = await depot_volume.trouver(ctx, scope.valeur) if scope.type == "ressource" else None
    return [*vms_du_plan(scope, plan_id, await depot_vms.tous(ctx)), *([volume] if volume else [])]


async def avec_couverture(ctx: Contexte, plans: list[m.PlanSauvegarde]) -> list[m.PlanSauvegarde]:
    """`ressourcesProtegees` compté sur le parc actuel : figé dans le plan, il ignorerait les
    machines rattachées, créées ou supprimées depuis. Une base de projet ne choisit pas sa
    destination : on dit où ira sa prochaine copie."""
    lieu = [m.Destination(type="objet" if copies_base.stockage_objet() else "local")]
    return [
        p.model_copy(
            update={
                "ressourcesProtegees": len(await cibles(ctx, p.scope, p.id)),
                **({"destinations": lieu} if p.scope.type == "service" else {}),
            }
        )
        for p in plans
    ]


async def detacher_vms(ctx: Contexte, plan_id: str) -> None:
    for vm in await depot_vms.tous(ctx, filtre=lambda v: v.backupPlanId == plan_id):
        await depot_vms.remplacer(ctx, vm.id, vm.model_copy(update={"backupPlanId": None}))


async def valider_plan(ctx: Contexte, corps: m.PlanSauvegardeCreation) -> None:
    """Refuse ce que la plateforme ne saurait pas exécuter."""
    exiger_retention(corps.retentionJours)
    if corps.frequence == "continu":
        raise erreurs.validation(
            "La journalisation continue n'existe pas pour une machine : la fréquence la plus "
            "courte est « horaire ».",
            champs={"frequence": "non prise en charge"},
        )
    if corps.scope.type != "service" and any(d.type == "objet" for d in corps.destinations):
        raise erreurs.validation(
            "Seules les copies d'une base de projet vont dans le stockage objet.",
            champs={"destinations": "non prise en charge"},
        )
    if corps.scope.type == "service":
        service = await depot_service.trouver(ctx, corps.scope.valeur)
        if service is None:
            raise erreurs.validation(
                f"Aucun service de projet « {corps.scope.valeur} » dans cette organisation.",
                champs={"scope.valeur": "inconnu"},
            )
        if raison := copies_base.pourquoi_pas(service):
            raise erreurs.validation(raison, champs={"scope.valeur": "non pris en charge"})
    if corps.scope.type == "ressource" and not await cibles(ctx, corps.scope):
        raise erreurs.validation(
            f"Aucune machine ni aucun volume « {corps.scope.valeur} » dans cette organisation.",
            champs={"scope.valeur": "inconnue"},
        )
    if corps.scope.type == "espace":
        from synelia.modules.espaces.service import depot as depot_espaces

        if await depot_espaces.trouver(ctx, corps.scope.valeur) is None:
            raise erreurs.validation(
                f"Aucun Espace Cloud « {corps.scope.valeur} » dans cette organisation.",
                champs={"scope.valeur": "inconnu"},
            )


def plan_vers_modele(corps: m.PlanSauvegardeCreation, ctx: Contexte) -> m.PlanSauvegarde:
    ident = nouvel_id()
    return m.PlanSauvegarde(
        id=ident,
        orgId=ctx.org_id,
        nom=corps.nom,
        scope=corps.scope,
        frequence=corps.frequence,
        mode=corps.mode,
        retentionJours=corps.retentionJours,
        immutable=bool(corps.immutable),
        destinations=corps.destinations,
        prochaineExecution=premiere_execution(corps, ident, maintenant()),
        chiffrement=m.Chiffrement(
            mode=(corps.chiffrement.mode if corps.chiffrement else "synelia"),
            kmsRef=corps.chiffrement.kmsRef if corps.chiffrement else None,
        ),
        ressourcesProtegees=0,  # compté à la lecture, cf. `avec_couverture`
        dernierResultat="ok",  # le contrat n'a pas de « jamais exécuté »
    )


# ── copies chez le socle ─────────────────────────────────────────────────────
# Une copie est un dict JSON (contexte du travail, puis secrets du point) : `image_id` (la
# machine), et `snapshot_ids` + `volume_ids` pour ses volumes de données quand le socle les tient
# à part (Cinder). Un point d'avant peut n'avoir que les seconds. Une base de projet n'a que `dump`
# (`projets/copies_base.py`).


async def _instantanes_de_volume(ctx: Contexte, espace_id: str) -> bool:
    """Le socle sait-il copier un volume seul ? Proxmox non : ses disques suivent la machine."""
    from synelia_fournisseurs.registre import capacites_du_type

    from synelia.cibles import cible_espace

    cible = await cible_espace(ctx, espace_id)
    return "volume_detache" in capacites_du_type(cible.type) - cible.desactivees


async def _identifiants(ctx: Contexte, espace_id: str) -> dict[str, str]:
    try:
        return await identifiants_espace(ctx, espace_id)
    except erreurs.AppError as exc:
        if exc.statut != 404:
            raise
        return {}  # Espace supprimé : connexion de la plateforme


async def _machine(ctx: Contexte, vm_id: str) -> tuple[str | None, str]:
    """(Espace, serveur) d'une VM, même supprimée du portail : ses copies lui survivent."""
    r = await depot_vms.ligne(ctx, vm_id, inclure_supprimes=True)
    if r is None:
        return None, vm_id
    return r.donnees.get("espaceId"), dechiffrer(r.secrets["serveur_id"]) if (r.secrets or {}).get(
        "serveur_id"
    ) else vm_id


async def _espace_du_volume(ctx: Contexte, volume_id: str) -> str:
    r = await depot_volume.ligne(ctx, volume_id, inclure_supprimes=True)
    return r.donnees["espaceId"] if r else ""


def type_cible(cible: m.Vm | m.Volume | m.ServiceProjet) -> str:
    return {m.Vm: "vm", m.Volume: "volume", m.ServiceProjet: "base"}[type(cible)]


async def _copier(
    ctx: Contexte, plan: m.PlanSauvegarde, cible: m.Vm | m.Volume | m.ServiceProjet, noter: Any
) -> None:
    """Crée la copie de `cible`. `noter` l'inscrit dans le travail dès qu'une partie existe."""
    copie: dict[str, Any] = {
        "cible_id": cible.id,
        "cible_nom": cible.nom,
        "type": type_cible(cible),
        "nature": "snapshot",
        "taille_go": 0.0,
        "entiere": False,
        "snapshot_ids": [],
        "volume_ids": [],
    }
    if isinstance(cible, m.ServiceProjet):
        copie["dump"] = await copies_base.copier(ctx, cible)
        copie |= {"nature": "complete", "taille_go": copie["dump"]["octets"] / 1024**3}
        await noter(copie)
        if copies_base.stockage_objet():
            try:
                copie["dump"] = await copies_base.envoyer(ctx, cible, copie["dump"])
            except Exception as exc:  # noqa: BLE001 — la copie existe, elle est restée sur l'hôte
                cause = exc.message if isinstance(exc, erreurs.AppError) else str(exc)
                copie["avertissement"] = f"copie gardée sur l'hébergement du projet : {cause}"
            await noter(copie)
        return
    nom = f"backup-{plan.nom}-{nouvel_id()[-8:]}"
    separables = await _instantanes_de_volume(ctx, cible.espaceId)
    if isinstance(cible, m.Volume):
        volumes = [cible]
        if not separables:
            raise erreurs.non_porte(
                "Pas d'instantané d'un volume seul sur ce socle : sauvegardez la machine.",
                "volume_detache",
            )
    else:
        # Sur Proxmox, les volumes sont des disques de la machine : sa copie les contient.
        attaches = await depot_volume.tous(ctx, filtre=lambda v: v.attachedTo == cible.id)
        volumes = attaches if separables else []
        p = await pilote_vm(ctx, cible.espaceId)
        p.exiger(v_port.INSTANTANE, "Sauvegarde par instantané")
        sid = await serveur_id_vm(ctx, cible.id)
        copie["image_id"] = await p.sauvegarder(sid, nom)
        await noter(copie)
        # Sur Proxmox sans stockage de sauvegarde, la copie est un instantané sur le même disque.
        if p.type != "proxmox" or ":" in copie["image_id"]:
            copie["nature"] = "complete"
        copie["taille_go"] = await p.taille_instantane(sid, copie["image_id"]) or 0.0
        await noter(copie)
    for vol in volumes:
        snap = await asyncio.to_thread(
            (await bloc(ctx, vol.espaceId)).creer_snapshot,
            await volume_id_reel(ctx, vol.id),
            nom,
            identifiants=await identifiants_espace(ctx, vol.espaceId),
        )
        copie["snapshot_ids"].append(snap["id"])
        copie["volume_ids"].append(vol.id)
        copie["taille_go"] += float(vol.tailleGo)
        await noter(copie)


async def copie_presente(ctx: Contexte, copie: dict[str, Any]) -> bool:
    if copie.get("dump"):
        return await copies_base.presente(ctx, copie["cible_id"], copie["dump"])
    if copie.get("image_id"):
        espace_id, sid = await _machine(ctx, copie["cible_id"])
        p = await pilote_vm(ctx, espace_id)
        if not await p.instantane_utilisable(sid, copie["image_id"]):
            return False
    elif not copie.get("snapshot_ids"):
        return False
    for snap, vol in zip(copie["snapshot_ids"], copie["volume_ids"], strict=True):
        espace_id = await _espace_du_volume(ctx, vol)
        statut = await asyncio.to_thread(
            (await bloc(ctx, espace_id)).statut_snapshot,
            snap,
            identifiants=await _identifiants(ctx, espace_id),
        )
        if statut != "available":
            return False
    return True


async def _supprimer_copie(ctx: Contexte, copie: dict[str, Any]) -> None:
    """Lève si le socle refuse : oublier une copie qui existe encore la rendrait introuvable et
    son stockage perdu. Une partie déjà absente est un succès, et n'empêche pas les autres."""

    async def supprimer(geste: Any) -> None:
        try:
            await geste
        except erreurs.AppError as exc:
            if exc.statut != 404:
                raise
        except Exception as exc:
            raise erreurs.amont_indisponible("sauvegarde", f"Suppression refusée : {exc}") from exc

    if copie.get("dump"):
        await supprimer(copies_base.supprimer(ctx, copie["cible_id"], copie["dump"]))
    if copie.get("image_id"):
        espace_id, sid = await _machine(ctx, copie["cible_id"])
        p = await pilote_vm(ctx, espace_id)
        await supprimer(p.supprimer_instantane(sid, copie["image_id"]))
    for snap, vol in zip(
        copie.get("snapshot_ids") or [], copie.get("volume_ids") or [], strict=True
    ):
        espace_id = await _espace_du_volume(ctx, vol)
        cinder = await bloc(ctx, espace_id)
        identifiants = await _identifiants(ctx, espace_id)
        await supprimer(
            asyncio.to_thread(cinder.supprimer_snapshot, snap, identifiants=identifiants)
        )


async def copie_du_point(ctx: Contexte, point: m.PointRestauration) -> dict[str, Any]:
    secrets = await points.secrets(ctx, point.id)
    return {
        "cible_id": point.resourceId,
        "dump": json.loads(secrets.get("dump") or "null"),
        "image_id": secrets.get("image_id"),
        "snapshot_ids": json.loads(secrets.get("snapshot_ids") or "[]"),
        "volume_ids": json.loads(secrets.get("volume_ids") or "[]"),
    }


async def supprimer_point(ctx: Contexte, point: m.PointRestauration) -> None:
    """La copie chez le socle d'abord, la ligne ensuite : si le socle refuse, le point reste."""
    await _supprimer_copie(ctx, await copie_du_point(ctx, point))
    await points.supprimer(ctx, point.id, logique=True)


def _point(plan: m.PlanSauvegarde, copie: dict[str, Any]) -> m.PointRestauration:
    date = maintenant()
    expiration = date + timedelta(days=plan.retentionJours)
    return m.PointRestauration(
        id=nouvel_id(),
        planId=plan.id,
        planNom=plan.nom,
        resourceId=copie["cible_id"],
        resourceNom=copie["cible_nom"],
        resourceType=copie["type"],
        date=date,
        # L'export d'une petite base pèse quelques Mo : au dixième de Go, il vaudrait zéro.
        tailleGo=round(copie["taille_go"], 1 if copie["taille_go"] >= 1 else 4),
        type=copie["nature"],
        immuableJusquau=expiration if plan.immutable else None,
        verifie=True,  # l'étape « Contrôler la présence » vient de la retrouver
        # Où est la copie, pas où le plan la souhaite : rien n'est envoyé vers un autre site.
        destination="objet" if (copie.get("dump") or {}).get("objet") else "local",
        expiration=expiration,
    )


async def prevenir_echec(ctx: Contexte, travail: Travail, lien: str) -> None:
    """Personne ne regarde une sauvegarde planifiée échouer : ceux qui gèrent les plans sont
    prévenus. Une exécution demandée à la main l'est déjà par le moteur."""
    if travail.demande_par is None and travail.org_id:
        await push.notifier(
            ctx.session,
            f"Échec : {travail.label}",
            (travail.erreur or {}).get("message") or travail.label,
            {"travailId": travail.id, "type": travail.type, "lien": lien},
            org_id=travail.org_id,
            action="backup.plan.write",
        )


@executeur("backup.run")
class ExecuteurSauvegarde(Executeur):
    compensable = True
    reprise_sure = True  # une copie entamée est jetée, une copie finie gardée

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        plan = await depot.obtenir(ctx, travail.cible_id or "")
        copies = {c["cible_id"]: c for c in travail.contexte.get("copies") or []}
        if index == 0:
            trouvees = await cibles(ctx, plan.scope, plan.id)
            if not trouvees:
                raise erreurs.conflit(
                    f"Impossible de sauvegarder « {plan.scope.valeur} » : aucune VM, aucun "
                    "volume ni aucune base de projet ne correspond à ce plan.",
                    code="sauvegarde_sans_ressource_reelle",
                )
            return f"Plan « {plan.nom} » validé, {len(trouvees)} ressource(s) couverte(s)."
        if index == 1:

            async def noter(copie: dict[str, Any]) -> None:
                copies[copie["cible_id"]] = copie
                travail.contexte = {
                    **travail.contexte,
                    "copies": copy.deepcopy(list(copies.values())),
                }
                await ctx.session.commit()

            echecs: list[str] = []
            for cible in await cibles(ctx, plan.scope, plan.id):
                marque = f"{travail.id}/{index}/{cible.id}"
                if (travail.essai or 0) > 1:  # reprise après un arrêt du worker
                    if (faite := copies.get(cible.id)) and faite.get("entiere", True):
                        continue
                    if faite:
                        await _supprimer_copie(ctx, copies.pop(cible.id))
                    if not isinstance(cible, m.ServiceProjet):
                        await supprimer_serveurs_marques(ctx, cible.espaceId, marque)
                try:
                    with marquer(marque):
                        await _copier(ctx, plan, cible, noter)
                    await noter({**copies[cible.id], "entiere": True})
                    if reserve := copies[cible.id].get("avertissement"):
                        echecs.append(f"{cible.nom} : {reserve}")
                except Exception as exc:  # noqa: BLE001 — une machine en échec ne prive pas les autres
                    cause = exc.message if isinstance(exc, erreurs.AppError) else str(exc)
                    echecs.append(f"{cible.nom} : {cause}")
                    if partielle := copies.pop(cible.id, None):
                        # Une partie des disques ne se restaure pas : ne pas en faire un point.
                        travail.contexte = {
                            **travail.contexte,
                            "rebuts": [*(travail.contexte.get("rebuts") or []), partielle],
                            "copies": copy.deepcopy(list(copies.values())),
                        }
                        await ctx.session.commit()
            if not copies:
                raise erreurs.amont_indisponible("sauvegarde", " ; ".join(echecs))
            travail.contexte = {**travail.contexte, "echecs": echecs}
            message = f"{len(copies)} copie(s) créée(s)."
            return f"{message} En échec : {' ; '.join(echecs)}" if echecs else message
        if index == 2:  # noqa: PLR2004
            for copie in copies.values():
                if not await copie_presente(ctx, copie):
                    raise erreurs.conflit(
                        f"La copie de {copie['cible_nom']} est introuvable sur le socle.",
                        code="copie_introuvable",
                    )
            message = f"{len(copies)} copie(s) retrouvée(s) sur le socle."
            try:
                await self._jeter(ctx, travail, "rebuts")
            except erreurs.AppError as exc:  # pas de quoi défaire les copies réussies
                log.error("sauvegarde.rebut_restant", travail=travail.id, erreur=exc.message)
                message += f" Une copie partielle n'a pas pu être supprimée : {exc.message}"
            return message
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        plan = await depot.obtenir(ctx, travail.cible_id or "")
        for copie in travail.contexte.get("copies") or []:
            point = _point(plan, copie)
            secrets = {
                "snapshot_ids": json.dumps(copie["snapshot_ids"]),
                "volume_ids": json.dumps(copie["volume_ids"]),
            }
            if copie.get("dump"):
                secrets["dump"] = json.dumps(copie["dump"])
            if copie.get("image_id"):
                secrets["image_id"] = copie["image_id"]
            await points.creer(ctx, point, secrets=secrets)
            if await depot_vms.trouver(ctx, point.resourceId):
                await depot_vms.modifier(
                    ctx,
                    point.resourceId,
                    {"derniereSauvegarde": iso(point.date)},
                )
        partiel = bool(travail.contexte.get("echecs"))
        await depot.modifier(
            ctx,
            plan.id,
            {
                "dernierResultat": "partiel" if partiel else "ok",
            },
        )

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        if await depot.trouver(ctx, travail.cible_id or ""):
            await depot.modifier(ctx, travail.cible_id or "", {"dernierResultat": "echec"})
        await prevenir_echec(ctx, travail, "/app/sauvegarde")
        await self._jeter(ctx, travail, "rebuts")
        await self._jeter(ctx, travail, "copies")
        if plan := await depot.trouver(ctx, travail.cible_id or ""):
            espaces = {
                c.espaceId
                for c in await cibles(ctx, plan.scope, plan.id)
                if not isinstance(c, m.ServiceProjet)
            }
            for espace_id in espaces:  # la copie en cours quand le worker est mort
                await supprimer_serveurs_marques(ctx, espace_id, travail.id)

    async def _jeter(self, ctx: Contexte, travail: Travail, cle: str) -> None:
        while restantes := travail.contexte.get(cle):
            await _supprimer_copie(ctx, restantes[0])
            travail.contexte = {**travail.contexte, cle: restantes[1:]}
            await ctx.session.flush()


@executeur("backup.verify")
class ExecuteurVerification(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index != 0:
            return None
        point = await points.obtenir(ctx, travail.cible_id or "")
        presente = await copie_presente(ctx, await copie_du_point(ctx, point))
        await points.modifier(ctx, point.id, {"verifie": presente})
        if not presente:
            raise erreurs.conflit(
                "Aucune copie utilisable sur le socle pour ce point : il ne peut pas être restauré.",
                code="copie_introuvable",
            )
        return "Copie retrouvée et utilisable."


async def _remplacer_volume(
    ctx: Contexte, volume_id: str, snapshot_id: str, sid: str | None
) -> str:
    """Remet `volume_id` dans l'état du snapshot. Cinder ne sait que créer un volume neuf : il
    prend la place de l'ancien, conservé détaché, sous un autre nom, dans la liste du client."""
    vol = await depot_volume.obtenir(ctx, volume_id)
    identifiants = await identifiants_espace(ctx, vol.espaceId)
    ancien = await volume_id_reel(ctx, vol.id)
    cinder = await bloc(ctx, vol.espaceId)
    neuf = (
        await asyncio.to_thread(
            cinder.restaurer_snapshot, snapshot_id, vol.nom, identifiants=identifiants
        )
    )["id"]
    detache = False
    try:
        if sid:
            await asyncio.to_thread(cinder.detacher, ancien, sid, identifiants=identifiants)
            detache = True
            await asyncio.to_thread(cinder.attendre_libre, ancien, identifiants=identifiants)
            await asyncio.to_thread(
                cinder.attacher, neuf, sid, vol.montage, identifiants=identifiants
            )
    except Exception:
        # Rendre à la machine son disque d'origine, puis ne pas laisser le neuf derrière soi.
        try:
            if detache:
                await asyncio.to_thread(
                    cinder.attacher, ancien, sid, vol.montage, identifiants=identifiants
                )
        finally:
            await asyncio.to_thread(cinder.supprimer, neuf, identifiants=identifiants)
        raise
    garde = vol.model_copy(
        update={
            "id": nouvel_id(),
            "nom": f"{vol.nom}-avant-{maintenant():%Y%m%d-%H%M}",
            "attachedTo": None,
            "attachedLabel": None,
            "montage": None,
        }
    )
    await depot_volume.creer(ctx, garde, secrets={"volume_id": ancien})
    await depot_volume.definir_secrets(ctx, vol.id, {"volume_id": neuf})
    return garde.nom


@executeur("backup.restore")
class ExecuteurRestauration(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        restauration = await restaurations.obtenir(ctx, travail.cible_id or "")
        await restaurations.modifier(
            ctx, restauration.id, {"statut": "running", "travailId": travail.id}
        )
        await ctx.session.commit()
        try:
            return await self._etape(ctx, travail, restauration, index)
        except Exception:
            # Sur Postgres, une requête refusée condamne la transaction en cours.
            await ctx.session.rollback()
            await ctx.session.refresh(travail)
            await restaurations.definir_statut(ctx, restauration.id, "failed")
            raise

    async def _etape(
        self, ctx: Contexte, travail: Travail, restauration: m.Restauration, index: int
    ) -> str | None:
        point = await points.obtenir(ctx, restauration.pointId)
        copie = await copie_du_point(ctx, point)
        if index == 0:
            if not await copie_presente(ctx, copie):
                raise erreurs.conflit(
                    "Aucune copie utilisable sur le socle pour ce point : rien à restaurer.",
                    code="copie_introuvable",
                )
            return "Copie retrouvée et utilisable."
        if index != 1:
            return None
        if copie["dump"]:
            await copies_base.restaurer(ctx, point.resourceId, copie["dump"])
            return f"Base {point.resourceNom} restaurée."
        messages = []
        if copie["image_id"] and not travail.contexte.get("machine_restauree"):
            vm = await depot_vms.trouver(ctx, point.resourceId)
            if vm is None:
                raise erreurs.conflit(
                    f"La machine {point.resourceNom} n'existe plus : la restauration se fait sur "
                    "la machine d'origine.",
                    code="ressource_absente",
                )
            await (await pilote_vm(ctx, vm.espaceId)).restaurer(
                await serveur_id_vm(ctx, vm.id), copie["image_id"]
            )
            messages.append(f"Machine {vm.nom} restaurée.")
            # Un volume en échec se reprend sans remonter la machine une seconde fois.
            travail.contexte = {**travail.contexte, "machine_restauree": True}
            await ctx.session.commit()
        if copie["snapshot_ids"]:
            messages.append(await self._restaurer_volumes(ctx, travail, copie))
        return " ".join(messages)

    async def _restaurer_volumes(
        self, ctx: Contexte, travail: Travail, copie: dict[str, Any]
    ) -> str:
        volumes = [await depot_volume.obtenir(ctx, i) for i in copie["volume_ids"]]
        a_relancer: list[tuple[Any, str]] = []
        serveurs: dict[str, str] = {}
        try:
            # Machine arrêtée : retirer un disque monté corromprait ce qui s'y écrit.
            for vm_id in {v.attachedTo for v in volumes if v.attachedTo}:
                vm = await depot_vms.obtenir(ctx, vm_id)
                p, sid = await pilote_vm(ctx, vm.espaceId), await serveur_id_vm(ctx, vm.id)
                serveurs[vm_id] = sid
                if await p.statut(sid) == v_port.StatutVm.en_marche:
                    a_relancer.append((p, sid))
                    await p.action(sid, "arret")
            for vol, snap in zip(volumes, copie["snapshot_ids"], strict=True):
                faits = dict(travail.contexte.get("remplaces") or {})
                if vol.id in faits:
                    continue  # reprise d'une restauration interrompue
                faits[vol.id] = await _remplacer_volume(
                    ctx, vol.id, snap, serveurs.get(vol.attachedTo or "")
                )
                travail.contexte = {**travail.contexte, "remplaces": faits}
                await ctx.session.commit()
        finally:
            for p, sid in a_relancer:
                await p.action(sid, "demarrage")
        gardes = ", ".join(travail.contexte["remplaces"].values())
        return (
            f"{len(volumes)} volume(s) restauré(s). État d'avant conservé, à supprimer : {gardes}."
        )

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        minutes = (maintenant() - travail.started_at).total_seconds() / 60
        await restaurations.definir_statut(
            ctx, travail.cible_id or "", "done", dureeMin=max(1, round(minutes))
        )


async def conformite(ctx: Contexte) -> list[dict[str, Any]]:
    plans = await depot.tous(ctx)
    pts = await points.tous(ctx)
    restaure = await restaurations.tous(ctx)
    lignes: list[dict[str, Any]] = []
    # Une ligne par ressource couverte : compter ensemble les points de trois machines ferait
    # passer trois copies uniques pour trois copies de la même.
    couples = [
        (plan, *cible)
        for plan in plans
        for cible in [(c.id, c.nom, type_cible(c)) for c in await cibles(ctx, plan.scope, plan.id)]
        or [(plan.scope.valeur, plan.scope.valeur, plan.scope.type)]
    ]
    for plan, ressource_id, ressource_nom, type_ressource in couples:
        pts_plan = [p for p in pts if p.planId == plan.id and p.resourceId == ressource_id]
        # Ce qui existe, pas ce que le plan déclare ; l'original est la première des trois copies.
        supports = len({"local", *(p.destination for p in pts_plan)})
        hors_site = any(p.destination == "autre_site" for p in pts_plan)
        copies = len(pts_plan) + 1
        regle = m.Regle321(copies=copies >= 3, supports=supports >= 2, horsSite=hors_site)
        if plan.dernierResultat == "echec":
            protection = "echec"
        elif regle.copies and regle.supports and regle.horsSite:
            protection = "protegee"
        else:
            protection = "non_protegee"
        dernier_succes = next(
            (p.date for p in sorted(pts_plan, key=lambda x: x.date, reverse=True) if p.verifie),
            None,
        )
        test = [r for r in restaure if r.pointId in {p.id for p in pts_plan}]
        dernier_test = None
        if test:
            r = max(test, key=lambda r: r.demandeeLe)
            dernier_test = m.DernierTestRestauration(
                date=r.demandeeLe, succes=r.statut == "done", dureeMin=r.dureeMin or 0
            )
        lignes.append(
            {
                "ressourceId": ressource_id,
                "ressourceNom": ressource_nom,
                "type": type_ressource,
                "protection": protection,
                "dernierSucces": dernier_succes,
                "rpoConstateMin": int((maintenant() - dernier_succes).total_seconds() // 60)
                if dernier_succes
                else None,
                "regle321": regle,
                "dernierTestRestauration": dernier_test,
            }
        )
    return lignes
