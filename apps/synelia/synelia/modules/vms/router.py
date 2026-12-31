from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, Response, status
from synelia_contract import modeles as m
from synelia_fournisseurs import ImageOs, PiloteReseau, traduire
from synelia_fournisseurs.reseau import IP_DEDIEE
from synelia_fournisseurs.vm import CONSOLE, JOURNAUX, TAILLE_LIBRE
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id

from synelia.audit import journaliser
from synelia.cibles import pilote_espace
from synelia.deps import Contexte, Page, exige, exiger_confirmation
from synelia.modules.espaces.service import exiger_site, verifier_quota
from synelia.modules.observabilite.mesures import series_ressource
from synelia.modules.reseau.service import exiger_groupes, exiger_reseau
from synelia.modules.vms import service
from synelia.modules.vms.service import depot, instantane_depot, pilote_vm, reconcilier_statut
from synelia.travaux import demarrer_travail

router = APIRouter(prefix="/vms", tags=["Machines virtuelles"])


def _gabarit_pour_specs(
    vcpu: int, ram_go: int, disk_go: int, flore: dict[str, Any], libre: bool = False
) -> str | None:
    # Nova ne sait créer un serveur que vers un gabarit existant (pas de vcpu/ram/disque
    # arbitraires) : sans cette résolution, l'amont réel recevait un `flavorRef` vide et
    # rejetait la requête en pleine exécution du job (`flavorRef: None is not of type
    # 'string'`), au lieu d'un rejet propre à la validation — constaté en direct.
    correspondant = next(
        (g for g in flore.values() if (g.vcpu, g.ram_go, g.disque_go) == (vcpu, ram_go, disk_go)),
        None,
    )
    if correspondant is None:
        if libre:  # `taille_libre` (Proxmox) : la VM est dimensionnée aux valeurs demandées
            return None
        raise erreurs.validation(
            "Aucun gabarit du catalogue ne correspond à ce vcpu/ramGo/diskGo.",
            champs={"gabarit": "Indiquez un gabarit existant du catalogue."},
        )
    return correspondant.id


async def _specs(ctx: Contexte, corps: m.VmCreation) -> tuple[str | None, int, int, int]:
    p = await pilote_vm(ctx, corps.espaceId)
    flore = {g.id: g for g in await p.gabarits()}
    if corps.gabarit:
        g = flore.get(corps.gabarit)
        if not g:
            raise erreurs.validation(
                "Gabarit inconnu.", champs={"gabarit": "Identifiant inexistant."}
            )
        return corps.gabarit, g.vcpu, g.ram_go, g.disque_go
    if corps.vcpu is not None and corps.ramGo is not None and corps.diskGo is not None:
        flavor = _gabarit_pour_specs(
            corps.vcpu, corps.ramGo, corps.diskGo, flore, TAILLE_LIBRE in p.capacites
        )
        return flavor, corps.vcpu, corps.ramGo, corps.diskGo
    raise erreurs.validation(
        "Indiquez un gabarit ou vcpu/ramGo/diskGo.",
        champs={"gabarit": "ou vcpu/ramGo/diskGo requis."},
    )


async def _image_par_id(ctx: Contexte, espace_id: str, image_id: str) -> ImageOs:
    images = {i.id: i for i in await (await pilote_vm(ctx, espace_id)).images()}
    img = images.get(image_id)
    if not img:
        raise erreurs.validation(
            "Image système inconnue.", champs={"imageId": "Identifiant inexistant."}
        )
    return img


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


async def _os_lisible(vms: list[m.Vm]) -> list[m.Vm]:
    """Les VM créées avant le correctif portent l'UUID Glance dans `os` : on le traduit en nom."""
    if not any(_UUID.match(v.os or "") for v in vms):
        return vms
    try:
        noms = {i.id: i.nom for i in await (await pilote_vm(None)).images()}
    except Exception:  # noqa: BLE001 — cosmétique : on garde l'UUID plutôt que de casser la lecture
        return vms
    return [v.model_copy(update={"os": noms[v.os]}) if v.os in noms else v for v in vms]


async def _vm(ctx: Contexte, vm_id: str) -> m.Vm:
    return await depot.obtenir(ctx, vm_id)


@router.get("", response_model=m.VmsGetResponse, response_model_exclude_none=True)
async def lister_vms(  # noqa: PLR0917
    page: Page,
    espaceId: str | None = None,
    site: str | None = None,
    statut: str | None = None,
    tag: str | None = None,
    applicationId: str | None = None,
    ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True)),
) -> Any:
    resultat = await depot.lister(
        ctx,
        page,
        filtre=lambda v: (
            (not espaceId or v.espaceId == espaceId)
            and (not site or v.site == site)
            and (not statut or v.statut == statut)
            and (not tag or tag in (v.tags or []))
            and (not applicationId or v.applicationId == applicationId)
        ),
        tri_defaut="nom",
    )
    # Reconcile-on-read : sans ça une VM resterait affichée `running` dans la liste même après
    # la disparition de son serveur Nova (supprimé hors bande, ex. nettoyage du lab — cf.
    # `reconcilier_statut`).
    resultat["donnees"] = await _os_lisible(
        [await reconcilier_statut(ctx, v) for v in resultat["donnees"]]
    )
    return resultat


@router.post(
    "",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def creer_vm(corps: m.VmCreation, ctx: Contexte = Depends(exige("vm.create_delete"))) -> Any:
    if corps.hardware:
        service.verifier_materiel(corps.hardware)
    if corps.ipPubliqueDemandee:
        # Même droit que `POST /ips` : créer une VM ne doit pas le contourner.
        await exige("network.manage")(ctx)
        (await pilote_espace(ctx, corps.espaceId, PiloteReseau)).exiger(
            IP_DEDIEE, "IP publique dédiée"
        )
    flavor, vcpu, ram_go, disk_go = await _specs(ctx, corps)
    espace = await verifier_quota(ctx, corps.espaceId, vcpu, ram_go, disk_go)
    exiger_site(espace, corps.site)
    if corps.reseauId:
        await exiger_reseau(ctx, corps.espaceId, corps.reseauId)
    await exiger_groupes(ctx, corps.espaceId, corps.groupesSecurite)
    image = await _image_par_id(ctx, corps.espaceId, corps.imageId)
    await depot.exiger_nom_libre(ctx, corps.nom, parent_id=corps.espaceId)
    await service.exiger_plan(ctx, corps.backupPlanId)
    vm = m.Vm(
        id=nouvel_id(),
        espaceId=corps.espaceId,
        nom=corps.nom,
        os=image.nom,
        vcpu=vcpu,
        ramGo=ram_go,
        diskGo=disk_go,
        ips=[],
        statut="creating",
        hardware=service.MATERIEL_DEFAUT,  # celui demandé est écrit une fois posé par le travail
        site=espace.site,
        tags=corps.tags,
        flavor=flavor,
        backupPlanId=corps.backupPlanId or None,
    )
    await depot.creer(ctx, vm, parent_id=corps.espaceId)
    await journaliser(ctx, action="vm.creation", cible_type="vm", cible_id=vm.id, cible=vm.nom)
    return await demarrer_travail(
        ctx,
        "vm.create",
        vm.nom,
        cible_type="vm",
        cible_id=vm.id,
        entree={
            **corps.model_dump(mode="json"),
            "clesSshPubliques": await service.cles_ssh_compte(ctx, corps.injecterClesCompte),
        },
    )


@router.get("/{vmId}", response_model=m.Vm, response_model_exclude_none=True)
async def obtenir_vm(
    vmId: str, ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True))
) -> Any:  # noqa: N803
    vm = await reconcilier_statut(ctx, await _vm(ctx, vmId))
    return (await _os_lisible([vm]))[0]


@router.patch("/{vmId}", response_model=m.Vm, response_model_exclude_none=True)
async def modifier_vm(
    vmId: str, corps: m.VmModification, ctx: Contexte = Depends(exige("vm.create_delete"))
) -> Any:  # noqa: N803
    vm = await _vm(ctx, vmId)
    if corps.nom and corps.nom != vm.nom:
        await depot.exiger_nom_libre(ctx, corps.nom, parent_id=vm.espaceId)
    await service.exiger_plan(ctx, corps.backupPlanId)
    modifiee = await depot.modifier(ctx, vmId, corps)
    if "backupPlanId" in corps.model_fields_set and not corps.backupPlanId:
        # Chaîne vide ou `null` : la machine quitte son plan (`Depot.modifier` ignore les nuls).
        await depot.remplacer(ctx, vmId, modifiee.model_copy(update={"backupPlanId": None}))
    await journaliser(
        ctx,
        action="vm.modification",
        cible_type="vm",
        cible_id=vmId,
        details=corps.model_dump(mode="json", exclude_none=True),
    )
    return await _vm(ctx, vmId)


@router.delete(
    "/{vmId}",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def supprimer_vm(
    vmId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("vm.create_delete"))
) -> Any:  # noqa: N803
    vm = await _vm(ctx, vmId)
    exiger_confirmation(vm.nom, confirmation)
    await service.exiger_sans_volume(ctx, vm)
    await journaliser(ctx, action="vm.suppression", cible_type="vm", cible_id=vmId, cible=vm.nom)
    return await demarrer_travail(
        ctx, "vm.delete", vm.nom, cible_type="vm", cible_id=vmId, etapes=service.ETAPES_SUPPRESSION
    )


async def _controle_etat(ctx: Contexte, vm_id: str, sens: str) -> m.Vm:
    vm = await _vm(ctx, vm_id)
    deja = {("arret", "stopped"), ("demarrage", "running")}
    if sens == "redemarrage" and vm.statut != "running":
        raise erreurs.conflit(
            "On ne redémarre qu'une machine en cours d'exécution.", code="etat_incompatible"
        )
    if (sens, vm.statut) in deja:
        cible = {"arret": "arrêtée", "demarrage": "démarrée", "redemarrage": "redémarrée"}[sens]
        raise erreurs.conflit(f"La machine est déjà {cible}.", code="etat_deja_atteint")
    return vm


@router.post(
    "/{vmId}/arret",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def arreter_vm(
    vmId: str,
    corps: m.VmsVmIdArretPostRequest | None = None,
    ctx: Contexte = Depends(exige("vm.power")),
) -> Any:  # noqa: N803
    vm = await _controle_etat(ctx, vmId, "arret")
    await journaliser(ctx, action="vm.arret", cible_type="vm", cible_id=vmId, cible=vm.nom)
    return await demarrer_travail(
        ctx,
        "vm.power.stop",
        vm.nom,
        cible_type="vm",
        cible_id=vmId,
        entree=(corps or m.VmsVmIdArretPostRequest()).model_dump(mode="json"),
    )


@router.post(
    "/{vmId}/demarrage",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def demarrer_vm(
    vmId: str,
    corps: m.VmsVmIdDemarragePostRequest | None = None,
    ctx: Contexte = Depends(exige("vm.power")),
) -> Any:  # noqa: N803
    vm = await _controle_etat(ctx, vmId, "demarrage")
    await journaliser(ctx, action="vm.demarrage", cible_type="vm", cible_id=vmId, cible=vm.nom)
    return await demarrer_travail(
        ctx,
        "vm.power.start",
        vm.nom,
        cible_type="vm",
        cible_id=vmId,
        entree=(corps or m.VmsVmIdDemarragePostRequest()).model_dump(mode="json"),
    )


@router.post(
    "/{vmId}/redemarrage",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def redemarrer_vm(
    vmId: str,
    corps: m.VmsVmIdRedemarragePostRequest | None = None,
    ctx: Contexte = Depends(exige("vm.power")),
) -> Any:  # noqa: N803
    vm = await _controle_etat(ctx, vmId, "redemarrage")
    await journaliser(ctx, action="vm.redemarrage", cible_type="vm", cible_id=vmId, cible=vm.nom)
    return await demarrer_travail(
        ctx,
        "vm.power.reboot",
        vm.nom,
        cible_type="vm",
        cible_id=vmId,
        entree=(corps or m.VmsVmIdRedemarragePostRequest()).model_dump(mode="json"),
    )


@router.post(
    "/{vmId}/console",
    response_model=m.ConsoleVm,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def ouvrir_console_vm(vmId: str, ctx: Contexte = Depends(exige("vm.power"))) -> Any:  # noqa: N803

    vm = await _vm(ctx, vmId)
    try:
        sid = await service.serveur_id(ctx, vm.id)
        p = await pilote_vm(ctx, vm.espaceId)
        p.exiger(CONSOLE, "Console web")
        url = await p.console(sid)
    except erreurs.AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        exc_str = str(exc)
        if "Guest does not have a console available" in exc_str:
            raise erreurs.non_porte(
                "Console indisponible : la machine virtuelle doit être démarrée avec un accès console pris en charge par l'hyperviseur."
            ) from None
        raise traduire(exc, "Machine virtuelle") from None
    await journaliser(
        ctx, action="vm.console_ouverte", cible_type="vm", cible_id=vmId, cible=vm.nom
    )
    return m.ConsoleVm(url=url, protocole="vnc", expire=maintenant() + timedelta(hours=2))


@router.get("/{vmId}/journaux", response_model=m.ExtraitLogs, response_model_exclude_none=True)
async def obtenir_journaux_vm(
    vmId: str, niveau: str | None = None, ctx: Contexte = Depends(exige(None))
) -> Any:  # noqa: N803
    vm = await _vm(ctx, vmId)

    try:
        sid = await service.serveur_id(ctx, vm.id)
        p = await pilote_vm(ctx, vm.espaceId)
        p.exiger(JOURNAUX, "Journaux de démarrage")
        lignes = await p.journaux(sid)
    except erreurs.AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise traduire(exc, "Machine virtuelle") from None
    extrait = [m.LigneLog(ts=maintenant(), niveau="INFO", source="vm", message=ln) for ln in lignes]
    return m.ExtraitLogs(lignes=extrait, tronque=len(extrait) >= 20)


@router.put(
    "/{vmId}/materiel",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def modifier_materiel_vm(
    vmId: str, corps: m.MateielVirtuel, ctx: Contexte = Depends(exige("vm.hardware.update"))
) -> Any:  # noqa: N803
    vm = await _vm(ctx, vmId)
    service.verifier_materiel(corps)
    await journaliser(
        ctx, action="vm.materiel", cible_type="vm", cible_id=vmId, details=corps.model_dump()
    )
    return await demarrer_travail(
        ctx,
        "vm.hardware",
        vm.nom,
        cible_type="vm",
        cible_id=vmId,
        entree=corps.model_dump(mode="json"),
        etapes=[
            {"nom": "Appliquer la configuration matérielle", "dureeS": 12},
            {"nom": "Redémarrer si nécessaire", "dureeS": 18},
        ],
    )


@router.get(
    "/{vmId}/metriques",
    response_model=m.VmsVmIdMetriquesGetResponse,
    response_model_exclude_none=True,
)
async def obtenir_metriques_vm(
    vmId: str, fenetre: str | None = None, ctx: Contexte = Depends(exige(None))
) -> Any:  # noqa: N803
    vm = await _vm(ctx, vmId)
    return {"series": await series_ressource(ctx, vm.id, fenetre, "vm")}


@router.post(
    "/{vmId}/migration",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def migrer_vm(
    vmId: str,
    corps: m.VmsVmIdMigrationPostRequest,
    ctx: Contexte = Depends(exige("vm.hardware.update")),
) -> Any:  # noqa: N803
    vm = await _vm(ctx, vmId)
    if corps.site and corps.site != vm.site:
        raise erreurs.non_porte("La migration entre sites n'est pas supportée.")
    await journaliser(ctx, action="vm.migration", cible_type="vm", cible_id=vmId, cible=vm.nom)
    return await demarrer_travail(
        ctx,
        "vm.migrate",
        vm.nom,
        cible_type="vm",
        cible_id=vmId,
        entree=corps.model_dump(mode="json"),
    )


@router.post(
    "/{vmId}/redimensionnement",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def redimensionner_vm(
    vmId: str, corps: m.VmRedimensionnement, ctx: Contexte = Depends(exige("vm.hardware.update"))
) -> Any:  # noqa: N803
    vm = await _vm(ctx, vmId)
    nouveau = {
        "vcpu": corps.vcpu if corps.vcpu is not None else vm.vcpu,
        "ramGo": corps.ramGo if corps.ramGo is not None else vm.ramGo,
        "diskGo": corps.diskGo if corps.diskGo is not None else vm.diskGo,
    }
    p = await pilote_vm(ctx, vm.espaceId)
    flore = {g.id: g for g in await p.gabarits()}
    if nouveau["diskGo"] < vm.diskGo:
        raise erreurs.validation(
            "Un disque ne se réduit pas.", champs={"diskGo": "doit être ≥ à la taille actuelle."}
        )
    # Nova ne sait redimensionner que vers un gabarit existant : sans ce rejet propre, le
    # travail partait pour un `etape` qui ne trouvait pas de correspondance, sautait l'appel
    # amont et rendait `done` — la fiche DB mise à jour, la VM Nova inchangée (faux succès,
    # cf. `_specs` pour le même motif à la création).
    _gabarit_pour_specs(
        nouveau["vcpu"], nouveau["ramGo"], nouveau["diskGo"], flore, TAILLE_LIBRE in p.capacites
    )
    delta_vcpu = nouveau["vcpu"] - vm.vcpu
    delta_ram = nouveau["ramGo"] - vm.ramGo
    delta_disk = nouveau["diskGo"] - vm.diskGo
    await verifier_quota(
        ctx, vm.espaceId, max(0, delta_vcpu), max(0, delta_ram), max(0, delta_disk)
    )
    await journaliser(
        ctx, action="vm.redimensionnement", cible_type="vm", cible_id=vmId, details=nouveau
    )
    return await demarrer_travail(
        ctx, "vm.resize", vm.nom, cible_type="vm", cible_id=vmId, entree=nouveau
    )


@router.post(
    "/lot",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def creer_vms_en_lot(
    corps: m.VmLotCreation, ctx: Contexte = Depends(exige("vm.create_delete"))
) -> Any:
    if corps.antiAffinite:
        raise erreurs.non_porte(
            "La répartition sur des hôtes distincts n'est pas proposée : retirez `antiAffinite`."
        )
    if any(mac.logicielsPreinstalles for mac in corps.machines):
        raise erreurs.non_porte(
            "Aucun logiciel n'est préinstallé : passez par un script d'amorçage (`cloudInit`)."
        )
    total_vcpu = sum((mac.vcpu or 0) * (mac.quantite or 1) for mac in corps.machines)
    total_ram = sum((mac.ramGo or 0) * (mac.quantite or 1) for mac in corps.machines)
    total_disk = sum((mac.diskGo or 0) * (mac.quantite or 1) for mac in corps.machines)
    exiger_site(
        await verifier_quota(ctx, corps.espaceId, total_vcpu, total_ram, total_disk), corps.site
    )
    if corps.reseauId:
        await exiger_reseau(ctx, corps.espaceId, corps.reseauId)
    await exiger_groupes(ctx, corps.espaceId, corps.groupesSecurite)
    noms = [n for mac in corps.machines for n in service.noms_lot(mac.nom, mac.quantite)]
    if len(set(noms)) < len(noms):
        raise erreurs.validation("Deux machines du lot portent le même nom.", {"machines": "Nom."})
    for nom in noms:
        await depot.exiger_nom_libre(ctx, nom, parent_id=corps.espaceId)
    p = await pilote_vm(ctx, corps.espaceId)
    images = {i.id for i in await p.images()}
    flore = {g.id: g for g in await p.gabarits()}
    gabarits: dict[str, str | None] = {}
    for mac in corps.machines:
        if mac.imageId not in images:
            raise erreurs.validation(
                "Image système inconnue.", champs={"imageId": "Identifiant inexistant."}
            )
        await service.exiger_plan(ctx, mac.backupPlanId)
        service.verifier_cartes(mac.nics or 1)
        gabarits[mac.nom] = _gabarit_pour_specs(
            mac.vcpu, mac.ramGo, mac.diskGo, flore, TAILLE_LIBRE in p.capacites
        )
    await journaliser(ctx, action="vm.compose", cible_type="espace", cible_id=corps.espaceId)
    entree = corps.model_dump(mode="json")
    entree["gabarits"] = gabarits
    entree["clesSshPubliques"] = await service.cles_ssh_compte(ctx, corps.injecterClesCompte)
    return await demarrer_travail(
        ctx,
        "vm.compose",
        f"{len(corps.machines)} machines",
        cible_type="espace",
        cible_id=corps.espaceId,
        entree=entree,
    )


@router.get(
    "/{vmId}/instantanes", response_model=list[m.InstantaneVm], response_model_exclude_none=True
)
async def lister_instantanes_vm(vmId: str, ctx: Contexte = Depends(exige(None))) -> Any:  # noqa: N803
    await _vm(ctx, vmId)
    return await instantane_depot.tous(ctx, parent_id=vmId)


@router.post(
    "/{vmId}/instantanes",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def creer_instantane_vm(
    vmId: str,
    corps: m.VmsVmIdInstantanesPostRequest,
    ctx: Contexte = Depends(exige("backup.plan.write")),
) -> Any:  # noqa: N803
    vm = await _vm(ctx, vmId)
    if corps.avecMemoire and not (await pilote_vm(ctx, vm.espaceId)).instantane_memoire:
        raise erreurs.non_porte(
            "Ce socle ne fige que les disques : demandez l'instantané sans la mémoire vive."
        )
    await journaliser(ctx, action="vm.instantane", cible_type="vm", cible_id=vmId, cible=vm.nom)
    return await demarrer_travail(
        ctx,
        "vm.snapshot",
        vm.nom,
        cible_type="vm",
        cible_id=vmId,
        entree=corps.model_dump(mode="json"),
    )


@router.delete(
    "/{vmId}/instantanes/{instantaneId}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
)
async def supprimer_instantane_vm(
    vmId: str, instantaneId: str, ctx: Contexte = Depends(exige("backup.plan.write"))
) -> Any:  # noqa: N803
    await instantane_depot.obtenir(ctx, instantaneId)
    # Sans cet appel, la suppression ne retirait que la ligne DB : l'image Glance réelle
    # capturée par `vm.snapshot` (cf. `ExecuteurVmSnapshot`, secret `image_id`) restait active
    # indéfiniment — un snapshot « supprimé » du point de vue de l'interface continuait de
    # consommer de la capacité Glance. Même motif que `serveur_id` sur `ExecuteurVmDelete`.
    try:
        secrets = await instantane_depot.secrets(ctx, instantaneId)
    except Exception:  # noqa: BLE001
        secrets = {}
    image_id = secrets.get("image_id")
    if image_id:
        sid = await service.serveur_id(ctx, vmId)
        await (await service.pilote_de_vm(ctx, vmId)).supprimer_instantane(sid, image_id)
    await instantane_depot.supprimer(ctx, instantaneId, logique=False)
    await journaliser(
        ctx, action="vm.instantane.suppression", cible_type="instantane_vm", cible_id=instantaneId
    )
    return Response(status_code=204)


@router.post(
    "/{vmId}/instantanes/{instantaneId}",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def restaurer_instantane_vm(
    vmId: str,
    instantaneId: str,
    confirmation: str | None = None,
    ctx: Contexte = Depends(exige("backup.restore")),
) -> Any:  # noqa: N803
    vm = await _vm(ctx, vmId)
    inst = await instantane_depot.obtenir(ctx, instantaneId)
    exiger_confirmation(inst.nom, confirmation)
    await journaliser(
        ctx, action="vm.instantane_restauration", cible_type="vm", cible_id=vmId, cible=vm.nom
    )
    return await demarrer_travail(
        ctx,
        "vm.restore",
        vm.nom,
        cible_type="vm",
        cible_id=vmId,
        entree={"instantaneId": instantaneId},
        etapes=[
            {"nom": "Préparer la restauration", "dureeS": 20},
            {"nom": "Restaurer les volumes", "dureeS": 45},
            {"nom": "Redémarrer la machine", "dureeS": 25},
        ],
    )
