from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, status
from synelia_contract import modeles as m
from synelia_kernel import erreurs
from synelia_kernel.ids import nouvel_id

from synelia.audit import journaliser
from synelia.deps import Contexte, Page, exige, exiger_confirmation
from synelia.modules.deploiements import service
from synelia.modules.deploiements.service import (
    _CLE_APPROBATION,
    SANTE_NULLE,
    depot_deploy,
)
from synelia.modules.projets import service as projets
from synelia.modules.projets.service import depot_env, depot_service
from synelia.travaux import demarrer_travail

router = APIRouter(tags=["Déploiements"])


async def _ouvrir(ctx: Contexte, d: m.Deploiement, env: m.Environnement) -> m.Deploiement:
    """Lance le déploiement, ou le laisse en attente si l'environnement exige une approbation."""
    if env.protection and env.protection.approbationRequise:
        await service._poser_drapeau(ctx, d.id, _CLE_APPROBATION, True)
    else:
        await service.lancer(ctx, d)
    return await depot_deploy.obtenir(ctx, d.id)


@router.get(
    "/deploiements", response_model=m.DeploiementsGetResponse, response_model_exclude_none=True
)
async def lister_deploiements(
    page: Page,
    appId: str | None = None,
    envId: str | None = None,
    statut: str | None = None,
    branche: str | None = None,
    ctx: Contexte = Depends(exige(None)),
) -> Any:  # noqa: N803, PLR0917
    return await depot_deploy.lister(
        ctx,
        page,
        filtre=lambda d: (
            (not appId or d.appId == appId)
            and (not envId or d.envId == envId)
            and (not statut or d.statut == statut)
            and (not branche or d.branche == branche)
        ),
        tri_defaut="startedAt",
    )


@router.post(
    "/deploiements",
    response_model=m.Deploiement,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def lancer_deploiement(
    corps: m.DeploiementDemande, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:
    env = await depot_env.obtenir(ctx, corps.envId)
    service.refuser_strategie(corps.strategie)
    service.refuser_gel(env)
    svc, projet = await service.service_et_projet(ctx, env)
    source = svc.source
    if corps.image:
        type_source, ref = "image", corps.image
    elif source:
        type_source, ref = source.type, source.ref
    else:
        raise erreurs.validation(
            "Ce service n'a pas de source : indiquez l'image à déployer.", {"image": "requise"}
        )
    git = type_source == "git"
    branche = corps.branche or (source.branche if git and source else None)
    for ref_git in (branche, corps.commit) if git else (None,):
        projets.valider_source(projet, type_source, ref, ref_git)
    d = await service.creer(
        ctx,
        env,
        svc,
        projet,
        type_source=type_source,
        ref=ref,
        branche=branche,
        commit=corps.commit,
        message=corps.message,
        bloquer_critiques=not corps.ignorerScan,
    )
    await journaliser(
        ctx,
        action="deploiement.lancement",
        cible_type="deploiement",
        cible_id=d.id,
        cible=d.version,
        details={"ignorerScan": True} if corps.ignorerScan else None,
    )
    return await _ouvrir(ctx, d, env)


@router.get(
    "/deploiements/{deploiementId}", response_model=m.Deploiement, response_model_exclude_none=True
)
async def obtenir_deploiement(deploiementId: str, ctx: Contexte = Depends(exige(None))) -> Any:  # noqa: N803
    return await depot_deploy.obtenir(ctx, deploiementId)


@router.post(
    "/deploiements/{deploiementId}/approbation",
    response_model=m.Deploiement,
    response_model_exclude_none=True,
)
async def approuver_deploiement(
    deploiementId: str,
    corps: m.DeploiementsDeploiementIdApprobationPostRequest,
    ctx: Contexte = Depends(exige("app.deploy")),
) -> Any:  # noqa: N803
    d = await depot_deploy.obtenir(ctx, deploiementId)
    awaiting = await service._drapeau(ctx, d.id, _CLE_APPROBATION)
    if not awaiting:
        raise erreurs.conflit(
            "Ce déploiement n'attend pas d'approbation.", code="pas_d_approbation_en_attente"
        )
    if ctx.principal and ctx.principal.email == d.auteur:
        raise erreurs.interdit(
            "L'approbateur ne peut pas être l'auteur du déploiement.",
            code="auto_approbation_interdite",
        )
    if corps.decision == "refuser":
        await service._poser_drapeau(ctx, d.id, _CLE_APPROBATION, False)
        await depot_deploy.modifier(ctx, d.id, {"statut": "failed"})
        await journaliser(
            ctx,
            action="deploiement.refus",
            cible_type="deploiement",
            cible_id=d.id,
            details={"motif": corps.motif},
        )
        return await depot_deploy.obtenir(ctx, d.id)
    service.refuser_gel(await depot_env.obtenir(ctx, d.envId))
    await service._poser_drapeau(ctx, d.id, _CLE_APPROBATION, False)
    await journaliser(
        ctx,
        action="deploiement.approbation",
        cible_type="deploiement",
        cible_id=d.id,
        details={"motif": corps.motif},
    )
    await service.lancer(ctx, d)
    return await depot_deploy.obtenir(ctx, d.id)


@router.post(
    "/deploiements/{deploiementId}/canari",
    response_model=m.Deploiement,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def regler_canari_deploiement(
    deploiementId: str,
    corps: m.DeploiementsDeploiementIdCanariPostRequest,
    ctx: Contexte = Depends(exige("app.deploy")),
) -> Any:  # noqa: N803
    await depot_deploy.obtenir(ctx, deploiementId)
    service.refuser_strategie("canari")


@router.get(
    "/deploiements/{deploiementId}/journaux",
    response_model=m.ExtraitLogs,
    response_model_exclude_none=True,
)
async def obtenir_journaux_deploiement(
    deploiementId: str, etape: str | None = None, ctx: Contexte = Depends(exige(None))
) -> Any:  # noqa: N803
    d = await depot_deploy.obtenir(ctx, deploiementId)
    brut = json.loads((await depot_deploy.secrets(ctx, d.id)).get("journal") or "[]")
    lignes = [
        m.LigneLog(ts=ts, niveau=niveau, source=source, message=message)
        for ts, niveau, source, message in brut
        if not etape or source == etape
    ]
    return m.ExtraitLogs(lignes=lignes[-20:], tronque=len(lignes) > 20, lienVictoriaLogs=None)


@router.post(
    "/deploiements/{deploiementId}/promotion",
    response_model=m.Deploiement,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def promouvoir_deploiement(
    deploiementId: str,
    corps: m.DeploiementsDeploiementIdPromotionPostRequest,
    ctx: Contexte = Depends(exige("app.deploy")),
) -> Any:  # noqa: N803
    d = await depot_deploy.obtenir(ctx, deploiementId)
    cible = await depot_env.obtenir(ctx, corps.envCibleId)
    service.refuser_gel(cible)
    svc, projet = await service.service_et_projet(ctx, cible)
    origine = await depot_service.obtenir(ctx, d.appId)
    if d.statut != "live":
        raise erreurs.conflit(
            "Seule une version mise en service se promeut.", code="deploiement_non_promouvable"
        )
    if svc.projetId != origine.projetId:
        raise erreurs.validation(
            "La promotion se fait entre services d'un même projet.",
            {"envCibleId": "environnement d'un autre projet"},
        )
    nouveau = await service.creer(
        ctx,
        cible,
        svc,
        projet,
        type_source="image",
        ref=(await depot_deploy.secrets(ctx, d.id))["image"],
        branche=d.branche,
        commit=d.commit,
        message=d.commitMessage,
        version=d.version,
    )
    await journaliser(
        ctx,
        action="deploiement.promotion",
        cible_type="deploiement",
        cible_id=nouveau.id,
        cible=d.version,
    )
    return await _ouvrir(ctx, nouveau, cible)


@router.post(
    "/deploiements/{deploiementId}/rollback",
    response_model=m.Deploiement,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def annuler_deploiement(
    deploiementId: str,
    corps: m.DeploiementsDeploiementIdRollbackPostRequest,
    ctx: Contexte = Depends(exige("app.rollback")),
) -> Any:  # noqa: N803
    d = await depot_deploy.obtenir(ctx, deploiementId)
    svc = await depot_service.obtenir(ctx, d.appId)
    if (await depot_service.secrets(ctx, svc.id)).get("deploiement_id") != d.id:
        raise erreurs.conflit(
            "Ce déploiement n'est pas la version en service.", code="pas_en_service"
        )
    cible = await service.version_precedente(ctx, d, corps.versionCible)
    await journaliser(
        ctx,
        action="deploiement.rollback",
        cible_type="deploiement",
        cible_id=d.id,
        cible=cible.version,
    )
    await demarrer_travail(
        ctx,
        "app.rollback",
        cible.version,
        cible_type="deploiement",
        cible_id=d.id,
        entree={"cibleId": cible.id},
    )
    return await depot_deploy.obtenir(ctx, d.id)


# ── environnements ───────────────────────────────────────────────────────
@router.post(
    "/environnements",
    response_model=m.Environnement,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def creer_environnement(
    corps: m.EnvironnementCreation, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:
    service.refuser_strategie("canari" if corps.canari else corps.strategie)
    domaines = corps.domaines or []
    if corps.appId:
        svc = await depot_service.obtenir(ctx, corps.appId)
        if await depot_env.tous(ctx, parent_id=svc.id):
            raise erreurs.conflit(
                "Ce service a déjà son environnement : modifiez-le, ou créez un second service.",
                code="environnement_existant",
            )
    else:
        await depot_env.exiger_nom_libre(ctx, corps.nom)
    env = m.Environnement(
        id=nouvel_id(),
        appId=corps.appId,
        nom=corps.nom,
        domaines=domaines,
        couleur=corps.couleur or "#6366f1",
        statut="building",
        autoDeploy=m.AutoDeploy(
            branche=corps.autoDeploy.branche, previewParPR=corps.autoDeploy.previewParPR
        )
        if corps.autoDeploy
        else None,
        protection=corps.protection,
        sante=SANTE_NULLE,
        strategie=corps.strategie,
    )
    await depot_env.creer(ctx, env, parent_id=corps.appId)
    await journaliser(
        ctx,
        action="environnement.creation",
        cible_type="environnement",
        cible_id=env.id,
        cible=env.nom,
    )
    return env


@router.get(
    "/environnements/{envId}", response_model=m.Environnement, response_model_exclude_none=True
)
async def obtenir_environnement(envId: str, ctx: Contexte = Depends(exige(None))) -> Any:  # noqa: N803
    return await depot_env.obtenir(ctx, envId)


@router.patch(
    "/environnements/{envId}", response_model=m.Environnement, response_model_exclude_none=True
)
async def modifier_environnement(
    envId: str, corps: m.EnvironnementCreation, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:  # noqa: N803
    env = await depot_env.obtenir(ctx, envId)
    service.refuser_strategie("canari" if corps.canari else corps.strategie)
    if corps.appId and corps.appId != env.appId:
        raise erreurs.conflit(
            "Un environnement ne change pas de service.", code="environnement_rattache"
        )
    if corps.nom and corps.nom != env.nom:
        await depot_env.exiger_nom_libre(ctx, corps.nom, parent_id=env.appId)
    await depot_env.modifier(ctx, envId, corps)
    await journaliser(
        ctx,
        action="environnement.modification",
        cible_type="environnement",
        cible_id=envId,
        details=corps.model_dump(mode="json", exclude_none=True),
    )
    return await depot_env.obtenir(ctx, envId)


@router.delete(
    "/environnements/{envId}",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def supprimer_environnement(
    envId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:  # noqa: N803
    env = await depot_env.obtenir(ctx, envId)
    exiger_confirmation(env.nom, confirmation)
    if env.appId and await depot_service.trouver(ctx, env.appId):
        raise erreurs.conflit(
            "Le service de cet environnement existe encore : supprimez d'abord le service.",
            code="environnement_utilise",
        )
    await journaliser(
        ctx,
        action="environnement.suppression",
        cible_type="environnement",
        cible_id=envId,
        cible=env.nom,
    )
    return await demarrer_travail(
        ctx,
        "environnement.delete",
        env.nom,
        cible_type="environnement",
        cible_id=envId,
        etapes=[{"nom": "Retirer l'environnement", "dureeS": 5}],
    )


# ── dépôts ───────────────────────────────────────────────────────────────
@router.get(
    "/depots/branches", response_model=list[m.BrancheDepot], response_model_exclude_none=True
)
async def lister_branches_depot(
    provider: str | None = None,
    url: str | None = None,
    appId: str | None = None,
    ctx: Contexte = Depends(exige("app.deploy")),
) -> Any:  # noqa: N803
    if not url and appId:
        svc = await depot_service.obtenir(ctx, appId)
        if svc.source and svc.source.type == "git":
            url = svc.source.ref
            provider = provider or ("gitlab" if "gitlab" in url else "github")
    if not url or not provider:
        raise erreurs.amont_indisponible("github", "Aucun dépôt à énumérer.", donnees_partielles=[])
    try:
        branches = service.depots().branches(provider, url)
    except erreurs.AppError as exc:
        if exc.statut == 424:
            raise erreurs.amont_indisponible(
                "github", str(exc.message), donnees_partielles=[]
            ) from None
        raise
    return [m.BrancheDepot(**b) for b in branches]
