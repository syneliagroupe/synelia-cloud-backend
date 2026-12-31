"""Catalogue IaaS : gabarits (flavors) et images système (Glance), cache 10 min."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends
from synelia_contract import modeles as m
from synelia_openstack.compute import GABARITS

from synelia import cibles
from synelia.deps import Contexte, Ctx, exige
from synelia.modules.facturation.metrologie import prix_gabarit
from synelia.modules.vms.service import pilote_vm

router = APIRouter(prefix="/catalogue", tags=["Machines virtuelles"])
_cache: dict[Any, tuple[float, Any]] = {}


async def _memo(cle: Any, lire: Callable[[], Any]) -> Any:
    # Ne pas utiliser (0.0, None) comme défaut : `time.monotonic()` est l'uptime, souvent
    # < 600 s sur un runner CI frais, ce qui renvoyait None sans jamais appeler la fabrique.
    entre = _cache.get(cle)
    if entre is None or time.monotonic() - entre[0] > 600:
        entre = _cache[cle] = (time.monotonic(), await asyncio.to_thread(lire))
    return entre[1]


async def _socle(ctx: Contexte, espace_id: str | None, site: str | None) -> m.Backend | None:
    """Le socle dont on montre le catalogue : celui de l'Espace, sinon celui qu'aurait un Espace
    créé sur ce site, OpenStack de préférence (ses gabarits et ses images lui sont propres)."""
    if espace_id:
        return await cibles.backend_de_l_espace(ctx, espace_id)
    org = ctx.principal.org_id if ctx.principal else None
    socles = [b for b in await cibles.socles_autorises(ctx, org) if site in (None, b.site)]
    return next((b for b in socles if b.type == "openstack"), socles[0] if socles else None)


async def _catalogue(ctx: Contexte, b: m.Backend | None, quoi: str) -> list[dict[str, Any]]:
    """Gabarits ou images d'un OpenStack, avec le site de ce socle."""
    nova = await cibles.nova_du_socle(ctx, b)
    lus = await _memo((quoi, nova.conf), getattr(nova, quoi))
    if b is None:
        return [{"sitesDisponibles": ["ABJ"], **x} for x in lus]
    return [{**x, "sitesDisponibles": [b.site]} for x in lus]


@router.get("/gabarits", response_model=list[m.Gabarit], response_model_exclude_none=True)
async def lister_gabarits(
    ctx: Ctx,
    site: str | None = None,
    espaceId: str | None = None,
    famille: str | None = None,  # noqa: N803
) -> Any:
    b = await _socle(ctx, espaceId, site)
    if b is not None and b.type == "proxmox":
        # Proxmox n'a pas de gabarits : il dimensionne la machine aux valeurs du produit.
        gabarits = [{**g, "sitesDisponibles": [b.site]} for g in GABARITS]
    else:
        gabarits = await _catalogue(ctx, b, "gabarits")
    return [
        {**g, "prixMensuel": prix_gabarit(g)}
        for g in gabarits
        if (not famille or g["famille"] == famille) and (not site or site in g["sitesDisponibles"])
    ]


@router.get("/images", response_model=list[m.ImageSysteme], response_model_exclude_none=True)
async def lister_images_systeme(
    ctx: Ctx,
    site: str | None = None,
    espaceId: str | None = None,
    famille: str | None = None,  # noqa: N803
) -> Any:
    b = await _socle(ctx, espaceId, site)
    if espaceId and b is not None and b.type == "proxmox":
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
    images = await _catalogue(ctx, None if b and b.type == "proxmox" else b, "images")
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
