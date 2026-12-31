"""Catalogue IaaS : gabarits (flavors) et images système (Glance), cache 10 min."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends
from synelia_contract import modeles as m
from synelia_openstack import fournisseur
from synelia_openstack.compute import ComputeOpenStack, ComputeSimule

from synelia import cibles
from synelia.cibles import backend_de_l_espace
from synelia.deps import Contexte, Ctx, exige
from synelia.modules.facturation.metrologie import prix_gabarit
from synelia.modules.vms.service import pilote_vm

router = APIRouter(prefix="/catalogue", tags=["Machines virtuelles"])
_cache: dict[str, tuple[float, Any]] = {}


def _memo(cle: str, fabrique):  # type: ignore[no-untyped-def]
    # Ne pas utiliser (0.0, None) comme défaut : `time.monotonic()` est l'uptime, souvent
    # < 600 s sur un runner CI frais, ce qui renvoyait None sans jamais appeler la fabrique.
    entre = _cache.get(cle)
    if entre is None or time.monotonic() - entre[0] > 600:
        v = fabrique()
        _cache[cle] = (time.monotonic(), v)
        return v
    return entre[1]


@router.get("/gabarits", response_model=list[m.Gabarit], response_model_exclude_none=True)
async def lister_gabarits(
    ctx: Ctx,
    site: str | None = None,
    espaceId: str | None = None,
    famille: str | None = None,  # noqa: N803
) -> Any:
    # `espaceId` accepté sans effet : le catalogue de gabarits est celui du produit sur tout
    # socle (Proxmox dimensionne la VM à ces valeurs, cf. `synelia.cibles._CATALOGUE`).
    gabarits = _memo("gabarits", fournisseur(ComputeSimule, ComputeOpenStack).gabarits)
    return [
        {**g, "prixMensuel": prix_gabarit(g)}
        for g in gabarits
        if (not famille or g["famille"] == famille)
        and (not site or site in (g.get("sitesDisponibles") or [site]))
    ]


@router.get("/images", response_model=list[m.ImageSysteme], response_model_exclude_none=True)
async def lister_images_systeme(
    ctx: Ctx,
    site: str | None = None,
    espaceId: str | None = None,
    famille: str | None = None,  # noqa: N803
) -> Any:
    if espaceId:
        b = await backend_de_l_espace(ctx, espaceId)
        if b is not None and b.type == "proxmox":
            # Sur Proxmox, une image est une VM-gabarit : sa liste vient du socle, pas de Glance.
            p = await pilote_vm(ctx, espaceId)
            return [
                m.ImageSysteme(
                    id=i.id,
                    nom=i.nom,
                    famille="windows" if "win" in i.nom.lower() else "linux",
                    version="gabarit",
                    architecture="x86_64",
                    sitesDisponibles=[b.site],
                )
                for i in await p.images()
                if not famille or famille == ("windows" if "win" in i.nom.lower() else "linux")
            ]
    images = _memo("images", fournisseur(ComputeSimule, ComputeOpenStack).images)
    return [
        i
        for i in images
        if (not famille or i["famille"] == famille) and (not site or site in i["sitesDisponibles"])
    ]


@router.get(
    "/socles",
    response_model=list[m.SocleDisponible],
    response_model_exclude_none=True,
    tags=["Espaces Cloud"],
)
async def lister_socles_disponibles(
    site: str | None = None, ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True))
) -> Any:
    """Les socles ouverts à l'organisation, avec ce qu'ils savent faire."""
    org = ctx.principal.org_id if ctx.principal else None
    defaut = await cibles.socle_par_defaut(ctx, org)
    socles = []
    for b in await cibles.socles_autorises(ctx, org):
        if site and b.site != site:
            continue
        plages = await cibles.depot_plage_ip.tous(ctx, parent_id=b.id)
        libres = 0
        for p in plages:
            libres += p.total - (await cibles.plage_avec_usage(ctx, p)).attribuees
        socles.append(
            m.SocleDisponible(
                id=b.id,
                code=b.code,
                type=b.type,
                site=b.site,
                isolation=cibles.ISOLATION[b.type],
                capacites=await cibles.capacites_du_socle(ctx, b),
                ipPubliquesLibres=libres,
                parDefaut=defaut is not None and b.id == defaut.id,
            )
        )
    return socles
