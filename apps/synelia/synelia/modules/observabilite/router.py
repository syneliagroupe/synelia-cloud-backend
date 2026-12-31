from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, Response, status
from synelia_contract import modeles as m
from synelia_kernel import erreurs

from synelia.audit import journaliser
from synelia.deps import Contexte, Page, exige, exiger_confirmation
from synelia.modules.observabilite import alertes, service
from synelia.modules.observabilite.alertes import depot
from synelia.modules.observabilite.mesures import victoria as _victoria

router = APIRouter(prefix="/observabilite", tags=["Observabilité"])


@router.get(
    "/alertes", response_model=m.ObservabiliteAlertesGetResponse, response_model_exclude_none=True
)
async def lister_regles_alerte(
    page: Page,
    actif: bool | None = None,
    cible: str | None = None,
    ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True)),
) -> Any:
    return await depot.lister(
        ctx,
        page,
        filtre=lambda r: (actif is None or r.actif == actif) and (not cible or r.cible == cible),
        tri_defaut="metrique",
    )


@router.post(
    "/alertes",
    response_model=m.RegleAlerte,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def creer_regle_alerte(
    corps: m.RegleAlerteCreation, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:
    regle = service.regle_vers_modele(corps, ctx)
    secrets = await alertes.secrets_de(ctx, corps.destinataires, corps.urlWebhook)
    if regle.actif:
        await alertes.valider(ctx, regle, secrets.get("url_webhook"))
    await depot.creer(ctx, regle, secrets=secrets)
    await journaliser(
        ctx,
        action="observabilite.alerte.creation",
        cible_type="regle_alerte",
        cible_id=regle.id,
        cible=regle.cible,
    )
    return regle


@router.get("/alertes/{alerteId}", response_model=m.RegleAlerte, response_model_exclude_none=True)
async def obtenir_regle_alerte(
    alerteId: str, ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True))
) -> Any:  # noqa: N803
    return await depot.obtenir(ctx, alerteId)


@router.patch("/alertes/{alerteId}", response_model=m.RegleAlerte, response_model_exclude_none=True)
async def modifier_regle_alerte(
    alerteId: str, corps: m.RegleAlerteCreation, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:  # noqa: N803
    regle = await depot.obtenir(ctx, alerteId)
    updated = regle.model_copy(
        update=corps.model_dump(exclude_none=True, exclude={"destinataires", "urlWebhook"})
    )
    secrets = await alertes.secrets_de(ctx, corps.destinataires, corps.urlWebhook)
    if updated.actif:
        connus = {**await depot.secrets(ctx, alerteId), **secrets}
        await alertes.valider(ctx, updated, connus.get("url_webhook"))
    await depot.remplacer(ctx, alerteId, updated)
    await depot.definir_secrets(ctx, alerteId, secrets)
    # Autre seuil ou autre cible : le dépassement en cours n'est plus celui de cette règle.
    await alertes.depot_etat.supprimer_enfants(ctx, alerteId)
    service.supprimer_regle_k8s(alerteId)
    await journaliser(
        ctx,
        action="observabilite.alerte.modification",
        cible_type="regle_alerte",
        cible_id=alerteId,
        cible=regle.cible,
    )
    return updated


@router.delete("/alertes/{alerteId}", status_code=status.HTTP_204_NO_CONTENT)  # noqa: N803
async def supprimer_regle_alerte(
    alerteId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("network.manage"))
) -> Response:  # noqa: N803
    regle = await depot.obtenir(ctx, alerteId)
    exiger_confirmation(regle.cible, confirmation)
    service.supprimer_regle_k8s(alerteId)
    await alertes.depot_etat.supprimer_enfants(ctx, alerteId)
    await depot.supprimer(ctx, alerteId, logique=True)
    await journaliser(
        ctx,
        action="observabilite.alerte.suppression",
        cible_type="regle_alerte",
        cible_id=alerteId,
        cible=regle.cible,
    )
    return Response(status_code=204)


@router.post(
    "/alertes/{alerteId}/test",
    response_model=m.ObservabiliteAlertesAlerteIdTestPostResponse,
    response_model_exclude_none=True,
)
async def tester_regle_alerte(
    alerteId: str, ctx: Contexte = Depends(exige("network.manage"))
) -> Any:  # noqa: N803
    regle = await depot.obtenir(ctx, alerteId)
    return {"envoye": True, "canaux": await alertes.tester(ctx, regle)}


@router.get(
    "/evenements",
    response_model=m.ObservabiliteEvenementsGetResponse,
    response_model_exclude_none=True,
)
async def lister_evenements_supervision(  # noqa: PLR0913
    page: Page,
    gravite: str | None = None,
    ressourceId: str | None = None,  # noqa: N803
    site: str | None = None,
    depuis: datetime | None = None,
    ctx: Contexte = Depends(exige(None)),
) -> Any:
    from synelia.deps.pagination import filtrer_trier_paginer

    events = await service.evenements(ctx, ressourceId, depuis)
    if gravite:
        events = [e for e in events if e["gravite"] == gravite]
    return filtrer_trier_paginer(
        events,
        page,
        champs_recherche=("ressource", "message"),
        tri_defaut="ts",
        ordre_defaut="desc",
    )


@router.get("/journaux", response_model=m.ExtraitLogs, response_model_exclude_none=True)
async def obtenir_journaux(
    ressourceId: str | None = None,
    niveau: Literal["INFO", "WARN", "ERROR", "DEBUG"] | None = None,
    depuis: datetime | None = None,
    recherche: str | None = None,
    ctx: Contexte = Depends(exige(None)),
) -> Any:  # noqa: N803
    if ressourceId:
        await service.exiger_ressource(ctx, ressourceId)
    # `extrait_logs` (httpx synchrone) est déchargé via `asyncio.to_thread` : même garde que
    # `bases.service.gabarit_pour_palier`, sans quoi un VictoriaLogs injoignable gèlerait la
    # boucle asyncio le temps du délai d'expiration — donc l'API entière, tous tenants confondus.
    try:
        lignes = await asyncio.to_thread(
            _victoria().extrait_logs,
            ctx.org_id,
            ressourceId,
            niveau,
            depuis.isoformat() if depuis else None,
            recherche,
        )
    except (httpx.HTTPError, ValueError) as exc:
        raise erreurs.amont_indisponible("journaux") from exc
    # La console VictoriaLogs montre toute la plateforme : le lien reste à l'équipe.
    equipe = ctx.principal is not None and ctx.principal.est_admin_plateforme
    return {
        "lignes": [m.LigneLog(**ligne) for ligne in lignes][:20],
        "tronque": len(lignes) > 20,
        "lienVictoriaLogs": _victoria().lien_logs(recherche or ressourceId) if equipe else None,
    }


@router.get(
    "/metriques",
    response_model=m.ObservabiliteMetriquesGetResponse,
    response_model_exclude_none=True,
)
async def obtenir_metriques(
    ressourceId: str | None = None,
    metriques: str | None = None,
    fenetre: str = "24h",
    ctx: Contexte = Depends(exige(None)),
) -> Any:  # noqa: N803
    return await service.metriques(
        ctx, ressourceId, fenetre, metriques.split(",") if metriques else None
    )
