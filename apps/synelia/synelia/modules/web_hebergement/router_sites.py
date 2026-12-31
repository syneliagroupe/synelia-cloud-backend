from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, status
from synelia_contract import modeles as m
from synelia_kernel import erreurs

from synelia.audit import journaliser
from synelia.deps import Contexte, Page, exige, exiger_confirmation
from synelia.modules.web_hebergement.service import (
    compte_admin_site,
    construire_site,
    depot,
    depot_sites,
)
from synelia.travaux import demarrer_travail

_SANS_PREPRODUCTION = "La plateforme ne sait pas encore cloner une application en préproduction."

router = APIRouter(prefix="/web/sites", tags=["Web Cloud — applications web"])


@router.get("", response_model=m.WebSitesGetResponse, response_model_exclude_none=True)
async def lister_sites_web(
    page: Page,
    hebergementId: str | None = None,
    type: str | None = None,
    majEnAttente: bool | None = None,
    ctx: Contexte = Depends(exige(None)),
) -> Any:  # noqa: N803, PLR0917
    return await depot_sites.lister(
        ctx,
        page,
        filtre=lambda s: (
            (not hebergementId or s.hebergementId == hebergementId)
            and (not type or s.type == type)
            and (majEnAttente is None or (s.majEnAttente or 0) > 0 == majEnAttente)
        ),
        tri_defaut="hote",
    )


@router.post(
    "",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def installer_site_web(
    corps: m.WebSitesPostRequest, ctx: Contexte = Depends(exige("service.admin"))
) -> Any:
    hebergement = await depot.obtenir(ctx, corps.hebergementId)
    if corps.site.preproduction:
        raise erreurs.validation(_SANS_PREPRODUCTION, champs={"preproduction": "Non disponible."})
    pris = await depot_sites.tous(
        ctx, filtre=lambda s: s.hote == corps.site.hote and s.statut != "suspendu"
    )
    if pris:
        raise erreurs.conflit(f"« {corps.site.hote} » porte déjà une application.")
    site = construire_site(ctx, corps.hebergementId, corps.site)
    await depot_sites.creer(ctx, site)
    await journaliser(
        ctx,
        action="site.installation",
        cible_type="web_site",
        cible_id=site.id,
        cible=site.hote,
        org_id=ctx.org_id,
    )
    return await demarrer_travail(
        ctx,
        "site.installer",
        site.hote,
        cible_type="web_site",
        cible_id=site.id,
        entree=corps.model_dump(mode="json"),
        contexte={"hebergement": hebergement.domaineProvisoire},
        etapes=[
            {"nom": "Installer l'application", "dureeS": 25},
            {"nom": "Créer la base de données", "dureeS": 10},
            {"nom": "Configurer le domaine et SSL", "dureeS": 12},
            {"nom": "Vérifier le rendu", "dureeS": 5},
        ],
    )


@router.get("/{siteId}", response_model=m.SiteWeb, response_model_exclude_none=True)
async def obtenir_site_web(siteId: str, ctx: Contexte = Depends(exige(None))) -> Any:  # noqa: N803
    return await depot_sites.obtenir(ctx, siteId)


@router.get(
    "/{siteId}/identifiants-admin",
    response_model=m.WebSitesSiteIdIdentifiantsAdminGetResponse,
    response_model_exclude_none=True,
)
async def obtenir_identifiants_admin_site_web(
    siteId: str, ctx: Contexte = Depends(exige("service.admin"))
) -> Any:  # noqa: N803
    site = await depot_sites.obtenir(ctx, siteId)
    if site.statut == "installation":
        raise erreurs.conflit(
            "L'application n'est pas encore installée : son compte administrateur n'existe pas.",
            code="site_non_installe",
        )
    ids = await compte_admin_site(ctx, site)
    if ids is None:
        raise erreurs.introuvable("Identifiants administrateur", siteId)
    await journaliser(
        ctx,
        action="site.identifiants_admin.consultation",
        cible_type="web_site",
        cible_id=site.id,
        cible=site.hote,
        org_id=ctx.org_id,
    )
    return ids


@router.patch("/{siteId}", response_model=m.SiteWeb, response_model_exclude_none=True)
async def modifier_site_web(
    siteId: str,
    corps: m.WebSitesSiteIdPatchRequest,
    ctx: Contexte = Depends(exige("service.admin")),
) -> Any:  # noqa: N803
    """Aucun de ces réglages n'est appliqué au conteneur : la pile est écrite à l'installation
    et rien ne la réécrit ensuite. Une valeur différente est donc refusée, pas enregistrée."""
    site = await depot_sites.obtenir(ctx, siteId)
    actuel = site.model_dump(mode="json")
    demandes = corps.model_dump(mode="json", exclude_none=True)
    demandes |= {f"securite.{k}": v for k, v in demandes.pop("securite", {}).items()}
    actuel |= {f"securite.{k}": v for k, v in actuel.pop("securite").items()}
    refuses = [champ for champ, valeur in demandes.items() if actuel.get(champ) != valeur]
    if refuses:
        raise erreurs.validation(
            "La configuration d’un site se choisit à l’installation : la plateforme ne sait pas "
            "encore la changer ensuite.",
            champs=dict.fromkeys(refuses, "Non modifiable après l’installation."),
        )
    return site


@router.delete(
    "/{siteId}",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def supprimer_site_web(
    siteId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("service.admin"))
) -> Any:  # noqa: N803
    s = await depot_sites.obtenir(ctx, siteId)
    exiger_confirmation(s.hote, confirmation)
    await journaliser(
        ctx, action="site.suppression", cible_type="web_site", cible_id=siteId, cible=s.hote
    )
    return await demarrer_travail(
        ctx,
        "site.supprimer",
        s.hote,
        cible_type="web_site",
        cible_id=siteId,
        etapes=[
            {"nom": "Supprimer les fichiers", "dureeS": 8},
            {"nom": "Supprimer la base associée", "dureeS": 6},
            {"nom": "Annuler le certificat SSL", "dureeS": 5},
        ],
    )


@router.post(
    "/{siteId}/analyse-securite",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def analyser_securite_site_web(
    siteId: str, ctx: Contexte = Depends(exige("service.admin"))
) -> Any:  # noqa: N803
    await depot_sites.obtenir(ctx, siteId)
    raise erreurs.validation(
        "Aucun outil d’analyse de sécurité n’est installé sur les hébergements web."
    )


@router.post(
    "/{siteId}/mise-a-jour",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def mettre_a_jour_site_web(
    siteId: str,
    corps: m.WebSitesSiteIdMiseAJourPostRequest,
    ctx: Contexte = Depends(exige("service.admin")),
) -> Any:  # noqa: N803
    await depot_sites.obtenir(ctx, siteId)
    raise erreurs.validation(
        "La plateforme ne met pas encore à jour les applications installées : faites-le depuis "
        "l’administration de l’application."
    )


@router.post(
    "/{siteId}/preproduction",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def creer_preproduction_site_web(
    siteId: str,
    corps: m.WebSitesSiteIdPreproductionPostRequest,
    ctx: Contexte = Depends(exige("service.admin")),
) -> Any:  # noqa: N803
    await depot_sites.obtenir(ctx, siteId)
    raise erreurs.validation(_SANS_PREPRODUCTION)


@router.post(
    "/{siteId}/mise-en-production",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def publier_preproduction_site_web(
    siteId: str,
    corps: m.WebSitesSiteIdMiseEnProductionPostRequest,
    confirmation: str | None = None,
    ctx: Contexte = Depends(exige("service.admin")),
) -> Any:  # noqa: N803
    await depot_sites.obtenir(ctx, siteId)
    raise erreurs.validation(_SANS_PREPRODUCTION)


@router.get(
    "/{siteId}/mises-a-jour", response_model=list[m.MiseAJourSite], response_model_exclude_none=True
)
async def lister_mises_a_jour_site_web(
    siteId: str, securiteSeulement: bool | None = None, ctx: Contexte = Depends(exige(None))
) -> Any:  # noqa: N803
    await depot_sites.obtenir(ctx, siteId)
    return []
