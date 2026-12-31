from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from synelia_contract import modeles as m

from synelia.deps import Contexte, Page, exige
from synelia.deps.pagination import filtrer_trier_paginer
from synelia.modules.modeles import service

router = APIRouter(prefix="/modeles", tags=["Modèles applicatifs"])


@router.get("", response_model=m.ModelesGetResponse, response_model_exclude_none=True)
async def lister_modeles(
    page: Page,
    categorie: str | None = None,
    certifie: bool | None = None,
    populaire: bool | None = None,
    ctx: Contexte = Depends(exige(None)),
) -> Any:
    fiches = [
        f
        for f in await service.lister(ctx)
        if (not categorie or f.categorie == categorie)
        and (certifie is None or f.certifie == certifie)
        and (populaire is None or f.populaire == populaire)
    ]
    return filtrer_trier_paginer(
        fiches, page, champs_recherche=service.depot.champs_recherche, tri_defaut="nom"
    )


@router.get("/{slug}", response_model=m.ModeleApplicatif, response_model_exclude_none=True)
async def obtenir_modele(slug: str, ctx: Contexte = Depends(exige(None))) -> Any:
    return await service.obtenir(ctx, slug)


@router.post(
    "/{slug}/estimation", response_model=m.EstimationCout, response_model_exclude_none=True
)
async def estimer_modele(
    slug: str, corps: m.ModelesSlugEstimationPostRequest, ctx: Contexte = Depends(exige(None))
) -> Any:
    modele = await service.obtenir(ctx, slug)
    return service.estimer(modele, corps.ressources, corps.sieges)
