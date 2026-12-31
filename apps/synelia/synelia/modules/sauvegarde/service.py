"""Sauvegarde : plans, exécutions, points de restauration, restaurations, conformité 3-2-1."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from datetime import timedelta
from typing import Any

from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_fournisseurs import vm as v_port
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.stockage.service import (
    amont_cinder,
    depot_volume,
    identifiants_espace,
    volume_id_reel,
)
from synelia.modules.vms.service import depot as depot_vms
from synelia.modules.vms.service import pilote_vm
from synelia.modules.vms.service import serveur_id as serveur_id_vm
from synelia.travaux import Executeur, executeur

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


def plan_vers_modele(corps: m.PlanSauvegardeCreation, ctx: Contexte) -> m.PlanSauvegarde:
    return m.PlanSauvegarde(
        id=nouvel_id(),
        orgId=ctx.org_id,
        nom=corps.nom,
        scope=corps.scope,
        frequence=corps.frequence,
        mode=corps.mode,
        retentionJours=corps.retentionJours,
        immutable=bool(corps.immutable),
        destinations=corps.destinations,
        prochaineExecution=maintenant() + timedelta(hours=24),
        chiffrement=m.Chiffrement(
            mode=(corps.chiffrement.mode if corps.chiffrement else "synelia"),
            kmsRef=corps.chiffrement.kmsRef if corps.chiffrement else None,
        ),
        ressourcesProtegees=0,  # calculé à la lecture, cf. `avec_couverture`
        dernierResultat="ok",
    )


def vms_du_plan(plan: m.PlanSauvegarde, vms: list[m.Vm]) -> list[m.Vm]:
    """Machines couvertes : celles que désigne la portée du plan, et celles qu'on lui a
    rattachées une par une (`Vm.backupPlanId`)."""
    cible = plan.scope.valeur

    def dans_la_portee(vm: m.Vm) -> bool:
        match plan.scope.type:
            case "ressource":
                return vm.id == cible
            case "espace":
                return vm.espaceId == cible
            case "tag":
                return cible in (vm.tags or [])
        return False

    return [
        v for v in vms if v.statut != "error" and (v.backupPlanId == plan.id or dans_la_portee(v))
    ]


async def avec_couverture(ctx: Contexte, plans: list[m.PlanSauvegarde]) -> list[m.PlanSauvegarde]:
    """`ressourcesProtegees` compté sur le parc actuel : figé à la création du plan, il
    ignorerait les machines rattachées, créées ou supprimées depuis."""
    vms = await depot_vms.tous(ctx)
    return [
        p.model_copy(
            update={
                # Une portée « ressource » qui n'est pas une VM (volume, base) compte pour une.
                "ressourcesProtegees": len(couvertes)
                + (p.scope.type == "ressource" and p.scope.valeur not in {v.id for v in vms})
            }
        )
        for p in plans
        for couvertes in [vms_du_plan(p, vms)]
    ]


async def detacher_vms(ctx: Contexte, plan_id: str) -> None:
    for vm in await depot_vms.tous(ctx, filtre=lambda v: v.backupPlanId == plan_id):
        await depot_vms.remplacer(ctx, vm.id, vm.model_copy(update={"backupPlanId": None}))


def _nouveau_point(plan: m.PlanSauvegarde, capture: dict[str, Any]) -> m.PointRestauration:
    main = maintenant()
    return m.PointRestauration(
        id=nouvel_id(),
        planId=plan.id,
        planNom=plan.nom,
        resourceId=capture["vm_id"],
        resourceNom=capture["vm_nom"],
        resourceType="vm",
        date=main,
        tailleGo=float(capture["taille_go"]),
        type="complete" if plan.mode == "complete" else "incrementale",
        immuableJusquau=main + timedelta(days=plan.retentionJours) if plan.immutable else None,
        verifie=False,
        destination=plan.destinations[0].type if plan.destinations else "local",
        expiration=main + timedelta(days=plan.retentionJours),
    )


async def _capturer(
    ctx: Contexte, plan: m.PlanSauvegarde, vm: m.Vm, volumes: list[m.Volume]
) -> dict[str, Any]:
    """Sauvegarde réelle d'une machine : snapshots Cinder de ses volumes attachés, sinon
    instantané de la VM entière (Nova/Glance ou Proxmox)."""
    base = {"vm_id": vm.id, "vm_nom": vm.nom}
    if not volumes:
        # Aucun volume supplémentaire attaché (la quasi-totalité du parc) : même mécanisme
        # que `vm.snapshot`. Le service OpenStack « backup » n'existe pas sur ce déploiement.
        p = await pilote_vm(ctx, vm.espaceId)
        p.exiger(v_port.INSTANTANE, "Sauvegarde par instantané")
        image_id = await p.sauvegarder(
            await serveur_id_vm(ctx, vm.id), f"backup-{plan.nom}-{nouvel_id()[:8]}"
        )
        return {**base, "taille_go": vm.diskGo, "image_id": image_id}
    snapshot_ids: list[str] = []
    identifiants = await identifiants_espace(ctx, vm.espaceId)
    try:
        for vol in volumes:
            vid = await volume_id_reel(ctx, vol.id)
            # `amont_cinder()` (Cinder, openstacksdk synchrone) est déchargé via
            # `asyncio.to_thread` : même garde que `vms.service`, sans quoi un appel amont
            # lent gèlerait la boucle asyncio — donc l'API entière, tous tenants confondus.
            snap = await asyncio.to_thread(
                amont_cinder().creer_snapshot,
                vid,
                f"backup-{plan.nom}-{nouvel_id()[:8]}",
                identifiants=identifiants,
            )
            snapshot_ids.append(snap["id"])
    except Exception:
        # Un point auquel il manque un volume n'est pas restaurable : rien ne doit en rester.
        for sid in snapshot_ids:
            with suppress(Exception):
                await asyncio.to_thread(
                    amont_cinder().supprimer_snapshot, sid, identifiants=identifiants
                )
        raise
    return {
        **base,
        "taille_go": sum(vol.tailleGo or 10 for vol in volumes),
        "snapshot_ids": snapshot_ids,
        "volume_ids": [vol.id for vol in volumes],
    }


@executeur("backup.run")
class ExecuteurSauvegarde(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        plan = await depot.obtenir(ctx, travail.cible_id or "")
        vms = vms_du_plan(plan, await depot_vms.tous(ctx))
        if index == 0:
            return f"Plan « {plan.nom} » validé, {len(vms)} machine(s) couverte(s)."
        if index != 1:
            return None
        if not vms:
            await depot.modifier(ctx, plan.id, {"dernierResultat": "echec"})
            # Rien de réel à sauvegarder pour cette portée : échec honnête et actionnable
            # (cf. mémoire `backup-service-hasattr-always-true`).
            raise erreurs.conflit(
                f"Impossible de sauvegarder « {plan.scope.valeur} » : aucune VM dans la portée "
                "de ce plan, et aucune ne lui est rattachée. Rattachez-lui au moins une machine.",
                code="sauvegarde_sans_ressource_reelle",
            )
        volumes = await depot_volume.tous(ctx)
        captures: list[dict[str, Any]] = list(travail.contexte.get("captures") or [])
        echecs: list[str] = []
        faites = {c["vm_id"] for c in captures}
        for vm in vms:
            if vm.id in faites:  # reprise d'un travail interrompu
                continue
            try:
                captures.append(
                    await _capturer(ctx, plan, vm, [v for v in volumes if v.attachedTo == vm.id])
                )
            except Exception as exc:  # noqa: BLE001 — une machine en échec ne prive pas les autres
                message = exc.message if isinstance(exc, erreurs.AppError) else str(exc)
                echecs.append(f"{vm.nom} ({message})")
            # Écrit après chaque machine : une capture déjà prise n'est ni refaite ni perdue.
            travail.contexte = {
                **travail.contexte,
                "captures": list(captures),
                "echecs": list(echecs),
            }
        if not captures:
            await depot.modifier(ctx, plan.id, {"dernierResultat": "echec"})
            raise erreurs.conflit(
                f"Aucune machine sauvegardée : {', '.join(echecs)}.", code="sauvegarde_echouee"
            )
        total = round(sum(float(c["taille_go"]) for c in captures), 1)
        suite = f" En échec : {', '.join(echecs)}." if echecs else ""
        return f"{len(captures)} machine(s) sauvegardée(s), {total} Go.{suite}"

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        plan = await depot.obtenir(ctx, travail.cible_id or "")
        for capture in travail.contexte.get("captures") or []:
            point = _nouveau_point(plan, capture)
            # `definir_secrets` chiffre des chaînes (`chiffrer(clair: str)`) : les identifiants
            # sont une liste, donc sérialisés en JSON avant chiffrement, désérialisés à la lecture
            # (`supprimer_snapshots_reels`, `ExecuteurVerification`, `ExecuteurRestauration`).
            secrets = (
                {"image_id": capture["image_id"]}
                if capture.get("image_id")
                else {k: json.dumps(capture[k]) for k in ("snapshot_ids", "volume_ids")}
            )
            await points.creer(ctx, point, secrets=secrets)
        await depot.modifier(
            ctx,
            plan.id,
            {"dernierResultat": "partiel" if travail.contexte.get("echecs") else "ok"},
        )


async def supprimer_snapshots_reels(ctx: Contexte, point_id: str) -> None:
    """Purge les snapshots Cinder réels d'un point de restauration avant que sa ligne ne
    disparaisse — sans quoi `DELETE /sauvegarde/points/{id}` ne fait qu'un soft-delete côté base
    et laisse les instantanés réels orphelins sur le lab (fuite de stockage silencieuse, jamais
    facturée ni nettoyée). Best-effort : un volume déjà supprimé ou un snapshot déjà absent ne
    doit pas empêcher la suppression du point côté application."""
    secrets = await points.secrets(ctx, point_id)
    snapshot_ids = json.loads(secrets.get("snapshot_ids") or "[]")
    volume_ids = json.loads(secrets.get("volume_ids") or "[]")
    if secrets.get("image_id"):
        # Point pris par instantané de VM : même fuite sinon, côté Glance ou Proxmox.
        point = await points.obtenir(ctx, point_id)
        vm = await depot_vms.trouver(ctx, point.resourceId)
        if vm is not None:
            p = await pilote_vm(ctx, vm.espaceId)
            try:
                await p.supprimer_instantane(await serveur_id_vm(ctx, vm.id), secrets["image_id"])
            except Exception:  # noqa: BLE001, S110 — best effort, comme les snapshots Cinder
                pass
    if not snapshot_ids or not volume_ids:
        return
    try:
        vol = await depot_volume.obtenir(ctx, volume_ids[0])
    except Exception:  # noqa: BLE001
        return
    identifiants = await identifiants_espace(ctx, vol.espaceId)
    for sid in snapshot_ids:
        try:
            await asyncio.to_thread(
                amont_cinder().supprimer_snapshot, sid, identifiants=identifiants
            )
        except Exception:  # noqa: BLE001, S112
            continue


@executeur("backup.verify")
class ExecuteurVerification(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        point_id = travail.cible_id or ""
        secrets = await points.secrets(ctx, point_id)
        snapshot_ids = json.loads(secrets.get("snapshot_ids") or "[]")
        volume_ids = json.loads(secrets.get("volume_ids") or "[]")
        image_id = secrets.get("image_id")
        verifie = True
        if snapshot_ids and volume_ids:
            vol = await depot_volume.obtenir(ctx, volume_ids[0])
            identifiants = await identifiants_espace(ctx, vol.espaceId)
            statuts = [
                await asyncio.to_thread(
                    amont_cinder().statut_snapshot, sid, identifiants=identifiants
                )
                for sid in snapshot_ids
            ]
            verifie = all(s == "available" for s in statuts)
        elif image_id:
            # Même vérification réelle que `web_backup.ExecuteurSauvegardeTestRestauration` :
            # l'image Glance doit toujours exister et être active, pas seulement l'avoir été
            # au moment de la sauvegarde.
            point = await points.obtenir(ctx, point_id)
            vm = await depot_vms.trouver(ctx, point.resourceId)
            verifie = vm is not None and await (
                await pilote_vm(ctx, vm.espaceId)
            ).instantane_utilisable(await serveur_id_vm(ctx, vm.id), image_id)
        await points.modifier(ctx, point_id, {"verifie": verifie})


@executeur("backup.restore")
class ExecuteurRestauration(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        restauration_id = travail.cible_id or ""
        restauration = await restaurations.obtenir(ctx, restauration_id)
        point = await points.obtenir(ctx, restauration.pointId)
        secrets = await points.secrets(ctx, point.id)
        snapshot_ids = json.loads(secrets.get("snapshot_ids") or "[]")
        volume_ids = json.loads(secrets.get("volume_ids") or "[]")
        image_id = secrets.get("image_id")
        if snapshot_ids and volume_ids:
            vol = await depot_volume.obtenir(ctx, volume_ids[0])
            identifiants = await identifiants_espace(ctx, vol.espaceId)
            restaures = [
                await asyncio.to_thread(
                    amont_cinder().restaurer_snapshot,
                    sid,
                    f"restore-{point.id[:8]}",
                    identifiants=identifiants,
                )
                for sid in snapshot_ids
            ]
            await restaurations.definir_secrets(
                ctx,
                restauration_id,
                {"volumes_restaures": json.dumps([r["id"] for r in restaures])},
            )
        elif image_id:
            # Même mécanisme que `vm.restore`/`web.backup.restore` : `rebuild_server` depuis
            # l'image Glance capturée par l'instantané de sauvegarde (`ExecuteurSauvegarde`
            # ci-dessus), sur la VM d'origine si elle existe toujours.
            vm = await depot_vms.trouver(ctx, point.resourceId)
            if vm is not None:
                sid = await serveur_id_vm(ctx, vm.id)
                await (await pilote_vm(ctx, vm.espaceId)).restaurer(sid, image_id)
        await restaurations.definir_statut(ctx, restauration_id, "done")


async def conformite(ctx: Contexte) -> list[dict[str, Any]]:
    plans = await depot.tous(ctx)
    pts = await points.tous(ctx)
    restaure = await restaurations.tous(ctx)
    vms = await depot_vms.tous(ctx)
    lignes: list[dict[str, Any]] = []
    # Une ligne par machine couverte : compter ensemble les points de trois machines ferait
    # passer trois copies uniques pour trois copies de la même.
    couples = [
        (plan, *cible)
        for plan in plans
        for cible in [(v.id, v.nom, "vm") for v in vms_du_plan(plan, vms)]
        or [(plan.scope.valeur, plan.scope.valeur, plan.scope.type)]
    ]
    for plan, ressource_id, ressource_nom, type_ressource in couples:
        pts_plan = [p for p in pts if p.planId == plan.id and p.resourceId == ressource_id]
        destinations = {p.destination for p in pts_plan} | {d.type for d in plan.destinations}
        copies = len(pts_plan)
        supports = len(destinations)
        # Une copie « immuable » vit sur la même plateforme : seul « autre_site » compte
        # comme hors site (et la plateforme n'a qu'un site réel).
        hors_site = "autre_site" in destinations
        if plan.dernierResultat == "echec":
            protection = "echec"
        elif (copies >= 3 or plan.mode == "complete") and supports >= 2 and hors_site:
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
            dernier_test = m.DernierTestRestauration(
                date=max(r.demandeeLe for r in test), succes=False, dureeMin=0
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
                "regle321": m.Regle321(
                    copies=copies >= 3 or plan.mode == "complete",
                    supports=supports >= 2,
                    horsSite=hors_site,
                ),
                "dernierTestRestauration": dernier_test,
            }
        )
    return lignes
