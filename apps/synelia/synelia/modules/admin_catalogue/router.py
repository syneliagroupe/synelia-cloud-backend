"""Admin catalogue : offres, familles, fiches de service, modèles applicatifs + facturation plateforme."""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import func, select
from synelia_contract import modeles as m
from synelia_db.modeles import Organisation, Ressource
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id

from synelia import push
from synelia.audit import journaliser
from synelia.depot import Depot
from synelia.deps import Page, exige_admin
from synelia.deps.contexte import Contexte
from synelia.deps.pagination import filtrer_trier_paginer
from synelia.modules.facturation.service import CycleFacturation, net_a_payer
from synelia.modules.modeles import service as modeles
from synelia.travaux import demarrer_travail

router = APIRouter(prefix="/admin", tags=["Super admin — produit"])

depot_fiche = Depot(
    "fiche_catalogue",
    m.FicheCatalogue,
    plateforme=True,
    champ_nom="slug",
    libelle="Fiche de catalogue",
)
depot_version = Depot(
    "version_service", m.VersionService, plateforme=True, libelle="Version de service"
)
depot_offre = Depot("offre", m.Offre, plateforme=True, champ_nom="code", libelle="Offre")
depot_cycle = Depot(
    "cycle_facturation",
    CycleFacturation,
    plateforme=True,
    champ_nom="periode",
    libelle="Cycle de facturation",
)

# Objet du courriel et ce qu'il ajoute, par niveau. Aucun niveau ne suspend quoi que ce soit.
RELANCES: dict[str, tuple[str, list[str]]] = {
    "rappel": ("Rappel", []),
    "mise_en_demeure": ("Mise en demeure", ["Merci de la régler sans délai."]),
    "suspension": (
        "Avis avant suspension",
        ["Sans règlement, vos services peuvent être suspendus."],
    ),
}


async def _souscriptions(ctx: Contexte) -> dict[str, int]:
    """Organisations actives par code d'offre (`Organisation.tenant_plan`), casse ignorée."""
    q = (
        select(func.lower(Organisation.tenant_plan), func.count())
        .where(Organisation.statut == "active", Organisation.tenant_plan.is_not(None))
        .group_by(func.lower(Organisation.tenant_plan))
    )
    return {code: n for code, n in (await ctx.session.execute(q)).all()}


@router.get(
    "/catalogue/familles",
    response_model=m.AdminCatalogueFamillesGetResponse,
    response_model_exclude_none=True,
)
async def lister_familles_catalogue(ctx: Contexte = Depends(exige_admin("catalog.edit"))) -> Any:
    offres = await depot_offre.tous(ctx)
    souscrits = await _souscriptions(ctx)
    familles: dict[str, dict[str, Any]] = {}
    libelles = {
        "espace_cloud": "Espace Cloud",
        "image_vm": "Image & VM",
        "k8s": "Kubernetes",
        "stack": "Stack applicative",
        "web": "Web & hébergement",
    }
    for o in offres:
        f = familles.setdefault(
            o.categorie, {"offres": 0, "publiees": 0, "souscriptionsActives": 0}
        )
        f["offres"] += 1
        if o.statut == "publiee":
            f["publiees"] += 1
        f["souscriptionsActives"] += souscrits.get(o.code.lower(), 0)
    return [
        m.AdminCatalogueFamillesGetResponseItem(
            code=c,
            libelle=libelles.get(c, c),
            offres=f["offres"],
            publiees=f["publiees"],
            souscriptionsActives=f["souscriptionsActives"],
        )
        for c, f in familles.items()
    ]


@router.get(
    "/catalogue/offres",
    response_model=m.AdminCatalogueOffresGetResponse,
    response_model_exclude_none=True,
)
async def lister_offres(
    page: Page,
    categorie: str | None = None,
    statut: str | None = None,
    ctx: Contexte = Depends(exige_admin("catalog.edit")),
) -> Any:
    res = await depot_offre.lister(
        ctx,
        page,
        filtre=lambda o: (
            (not categorie or o.categorie == categorie) and (not statut or o.statut == statut)
        ),
        tri_defaut="prix",
    )
    souscrits = await _souscriptions(ctx)
    for o in res["donnees"]:
        o.souscriptionsActives = souscrits.get(o.code.lower(), 0)
    return res


@router.post(
    "/catalogue/offres",
    response_model=m.Offre,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def creer_offre(
    corps: m.OffreCreation, ctx: Contexte = Depends(exige_admin("catalog.edit"))
) -> Any:
    await depot_offre.exiger_nom_libre(ctx, corps.code, org_id=None)
    offre = m.Offre(
        id=nouvel_id(),
        code=corps.code,
        nom=corps.nom,
        categorie=corps.categorie,
        specs=corps.specs,
        caracteristiques=corps.caracteristiques or [],
        prix=corps.prix,
        statut=corps.statut or "brouillon",
        souscriptionsActives=0,
        sla=corps.sla,
        surDevis=corps.surDevis,
        populaire=corps.populaire,
    )
    await depot_offre.creer(ctx, offre, org_id=None)
    await journaliser(
        ctx, action="offre.creation", cible_type="offre", cible_id=offre.id, cible=offre.code
    )
    return offre


@router.get("/catalogue/offres/{offreId}", response_model=m.Offre, response_model_exclude_none=True)
async def obtenir_offre(offreId: str, ctx: Contexte = Depends(exige_admin("catalog.edit"))) -> Any:  # noqa: N803
    return await depot_offre.obtenir(ctx, offreId, org_id=None)


@router.patch(
    "/catalogue/offres/{offreId}", response_model=m.Offre, response_model_exclude_none=True
)
async def modifier_offre(
    offreId: str, corps: m.OffreCreation, ctx: Contexte = Depends(exige_admin("catalog.edit"))
) -> Any:  # noqa: N803
    current = await depot_offre.obtenir(ctx, offreId, org_id=None)
    patch = corps.model_dump(mode="json", exclude_unset=True)
    if patch.get("code") and patch.get("code") != current.code:
        await depot_offre.exiger_nom_libre(ctx, patch["code"], org_id=None)
    await depot_offre.modifier(ctx, offreId, patch, org_id=None)
    await journaliser(ctx, action="offre.modification", cible_type="offre", cible_id=offreId)
    return await depot_offre.obtenir(ctx, offreId, org_id=None)


@router.delete("/catalogue/offres/{offreId}", status_code=status.HTTP_204_NO_CONTENT)
async def supprimer_offre(
    offreId: str, ctx: Contexte = Depends(exige_admin("catalog.edit"))
) -> Response:  # noqa: N803
    offre = await depot_offre.obtenir(ctx, offreId, org_id=None)
    if offre.statut != "brouillon":
        raise erreurs.conflit(
            "Une offre publiée ne se supprime pas, elle se déprécie — elle a été vendue. "
            "Seul un brouillon jamais souscrit se supprime.",
            code="offre_publiee",
        )
    if (await _souscriptions(ctx)).get(offre.code.lower(), 0) > 0:
        raise erreurs.conflit(
            "Cette offre a des souscriptions actives, elle ne peut être supprimée.",
            code="offre_souscrite",
        )
    await depot_offre.supprimer(ctx, offreId, org_id=None, logique=True)
    await journaliser(
        ctx, action="offre.suppression", cible_type="offre", cible_id=offreId, cible=offre.code
    )
    return Response(status_code=204)


@router.post(
    "/catalogue/offres/{offreId}/publication",
    response_model=m.Offre,
    response_model_exclude_none=True,
)
async def publier_offre(
    offreId: str,
    corps: m.AdminCatalogueOffresOffreIdPublicationPostRequest,
    ctx: Contexte = Depends(exige_admin("catalog.edit")),
) -> Any:  # noqa: N803
    offre = await depot_offre.obtenir(ctx, offreId, org_id=None)
    if corps.statut == "depreciee" and (await _souscriptions(ctx)).get(offre.code.lower(), 0) > 0:
        raise erreurs.conflit("Cette offre a des souscriptions actives.", code="offre_souscrite")
    await depot_offre.definir_statut(ctx, offreId, corps.statut, org_id=None)
    await journaliser(
        ctx,
        action="offre.publication",
        cible_type="offre",
        cible_id=offreId,
        details={"statut": corps.statut},
    )
    return await depot_offre.obtenir(ctx, offreId, org_id=None)


@router.put(
    "/catalogue/services/{slug}", response_model=m.FicheCatalogue, response_model_exclude_none=True
)
async def modifier_fiche_catalogue_service(
    slug: str, corps: m.FicheCatalogue, ctx: Contexte = Depends(exige_admin("catalog.edit"))
) -> Any:
    fichier = corps.model_copy(update={"slug": slug})
    if await depot_fiche.trouver(ctx, slug, org_id=None):
        await depot_fiche.remplacer(ctx, slug, fichier, org_id=None)
    else:
        await depot_fiche.creer(ctx, fichier, org_id=None, id_=slug)
    await journaliser(
        ctx, action="fiche_catalogue.maj", cible_type="fiche_catalogue", cible_id=slug
    )
    return fichier


@router.post(
    "/catalogue/services/{slug}/versions",
    response_model=m.VersionService,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def qualifier_version_service(
    slug: str,
    corps: m.AdminCatalogueServicesSlugVersionsPostRequest,
    ctx: Contexte = Depends(exige_admin("catalog.edit")),
) -> Any:
    fiche = await depot_fiche.trouver(ctx, slug, org_id=None)
    if fiche is None:
        raise erreurs.introuvable("Fiche de catalogue", slug)
    version = m.VersionService(
        version=corps.version,
        publieeLe=date.today(),
        statut=corps.statut or "disponible",
        notesUrl=corps.notesUrl,
        notes=corps.notes,
        rupture=corps.rupture,
        dureeIndisponibiliteMin=corps.dureeIndisponibiliteMin,
        rollbackPossible=corps.rollbackPossible,
    )
    await depot_version.creer(ctx, version, org_id=None)
    await journaliser(
        ctx,
        action="service.version",
        cible_type="fiche_catalogue",
        cible_id=slug,
        details={"version": corps.version},
    )
    return version


@router.put("/modeles/{slug}", response_model=m.ModeleApplicatif, response_model_exclude_none=True)
async def modifier_modele_applicatif(
    slug: str, corps: m.ModeleApplicatif, ctx: Contexte = Depends(exige_admin("catalog.edit"))
) -> Any:
    modele = corps.model_copy(update={"slug": slug})
    # Préfixé : le slug seul est déjà l'identifiant d'une fiche de catalogue ou d'un ancien modèle.
    ident = f"modele-{slug}"
    if await modeles.depot.trouver(ctx, ident, org_id=None):
        await modeles.depot.remplacer(ctx, ident, modele, org_id=None)
    else:
        await modeles.depot.creer(ctx, modele, org_id=None, id_=ident)
    await journaliser(
        ctx, action="modele_applicatif.maj", cible_type="modele_applicatif", cible_id=slug
    )
    return modele


@router.post(
    "/facturation/cycle",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def lancer_cycle_facturation(
    corps: m.AdminFacturationCyclePostRequest, ctx: Contexte = Depends(exige_admin("invoice.view"))
) -> Any:
    if await depot_cycle.trouver(ctx, corps.periode, org_id=None):
        raise erreurs.conflit(
            "Un cycle de facturation pour cette période est déjà lancé.", code="cycle_deja_lance"
        )
    cycle = CycleFacturation(
        id=corps.periode,
        periode=corps.periode,
        lanceLe=maintenant(),
        statut="en_cours",
        organisations=0,
    )
    await depot_cycle.creer(ctx, cycle, org_id=None, id_=corps.periode)
    await journaliser(
        ctx,
        action="facturation.cycle.lancement",
        cible_type="cycle_facturation",
        cible_id=corps.periode,
    )
    return await demarrer_travail(
        ctx,
        "facturation.cycle",
        f"Cycle de facturation {corps.periode}",
        entree=corps.model_dump(mode="json"),
        contexte={"periode": corps.periode, "org_ids": corps.orgIds},
    )


@router.get(
    "/facturation/cycles",
    response_model=m.AdminFacturationCyclesGetResponse,
    response_model_exclude_none=True,
)
async def lister_cycles_facturation(
    page: Page,
    periode: str | None = None,
    statut: str | None = None,
    ctx: Contexte = Depends(exige_admin("invoice.view")),
) -> Any:
    return await depot_cycle.lister(
        ctx,
        page,
        filtre=lambda c: (
            (not periode or c.periode == periode) and (not statut or c.statut == statut)
        ),
        tri_defaut="periode",
    )


@router.get(
    "/facturation/factures",
    response_model=m.AdminFacturationFacturesGetResponse,
    response_model_exclude_none=True,
)
async def lister_factures_plateforme(
    page: Page,
    orgId: str | None = None,
    statut: str | None = None,
    periode: str | None = None,
    ctx: Contexte = Depends(exige_admin("invoice.view")),
) -> Any:  # noqa: N803
    depot_f = Depot("facture", m.Facture, plateforme=True)
    return await depot_f.lister(
        ctx,
        page,
        filtre=lambda f: (
            (not orgId or f.orgId == orgId)
            and (not statut or f.statut == statut)
            and (not periode or f.periode == periode)
        ),
        tri_defaut="numero",
    )


@router.get(
    "/facturation/impayes",
    response_model=m.AdminFacturationImpayesGetResponse,
    response_model_exclude_none=True,
)
async def lister_impayes(
    page: Page,
    retardMinJours: int | None = None,
    orgId: str | None = None,
    ctx: Contexte = Depends(exige_admin("invoice.view")),
) -> Any:  # noqa: N803
    from synelia.modules.organisations.service import impayes as impayes_de

    impayes = [i for i in await impayes_de(ctx, orgId) if i.retardJours >= (retardMinJours or 0)]
    return filtrer_trier_paginer(impayes, page, tri_defaut="retardJours")


@router.post(
    "/facturation/impayes/relances",
    response_model=m.AdminFacturationImpayesRelancesPostResponse,
    response_model_exclude_none=True,
)
async def lancer_relances(
    corps: m.AdminFacturationImpayesRelancesPostRequest,
    ctx: Contexte = Depends(exige_admin("invoice.view")),
) -> Any:
    from synelia.modules.admin import service as admin_service

    objet, suite = RELANCES[corps.niveau]
    factures = await Depot("facture", m.Facture, plateforme=True).tous(ctx)
    envoyees = 0
    injoignables = 0
    for ref in dict.fromkeys(corps.factures):
        # La console désigne la facture par son numéro (`Impaye.id`). Un numéro ambigu n'est pas
        # relancé : le rappel partirait au mauvais client.
        trouvees = [f for f in factures if ref in (f.id, f.numero)]
        if len(trouvees) != 1 or trouvees[0].statut not in ("emise", "impayee"):
            continue
        facture = trouvees[0]
        sujet = f"{objet} : facture {facture.numero}"
        texte = (
            f"Votre facture {facture.numero} de {net_a_payer(facture)} {facture.devise}, "
            f"à échéance le {facture.echeance}, reste à régler."
        )
        membres = await admin_service.membres_a_prevenir(
            ctx, facture.orgId, ["org_admin", "billing_manager"]
        )
        joints = await admin_service.envoyer_courriels(
            membres,
            f"{sujet} — Synelia Cloud",
            [texte, *suite],
            bouton_texte="Voir la facture",
            bouton_url=f"{ctx.reglages.url_frontend}/app/facturation/factures/{facture.id}",
        )
        appareils = await push.jetons(ctx.session, org_id=facture.orgId, action="invoice.view")
        push.envoyer(appareils, sujet, texte, {"factureId": facture.id, "lien": "/app/facturation"})
        if not joints and not appareils:
            injoignables += bool(membres)
            continue
        envoyees += 1
        ctx.session.add(
            Ressource(
                id=nouvel_id(),
                org_id=facture.orgId,
                type="relance_facture",
                nom=facture.numero,
                parent_id=facture.id,
                donnees={
                    "factureId": facture.id,
                    "niveau": corps.niveau,
                    "date": maintenant().date().isoformat(),
                },
            )
        )
    if injoignables and not envoyees:
        raise erreurs.amont_indisponible(
            "smtp", "Aucune relance n'est partie : vérifiez le compte SMTP de la plateforme."
        )
    await ctx.session.flush()
    await journaliser(
        ctx,
        action="facturation.relances",
        cible_type="facturation",
        cible_id="impayes",
        details=corps.model_dump(mode="json"),
    )
    return {"envoyees": envoyees, "echecs": len(corps.factures) - envoyees}


@router.get("/facturation/marges", response_model=list[m.MargeBackend])
async def lister_marges_backends(ctx: Contexte = Depends(exige_admin("catalog.edit"))) -> Any:
    from synelia.modules.admin import service as admin_service
    from synelia.modules.facturation.service import revenu_mensuel

    cout_par_vcpu = ctx.reglages.cout_infra_vcpu_mois
    backends = await admin_service.amacer_backends(ctx)
    usage = await admin_service.usage_plateforme(ctx)
    vcpu_total = max(sum(b.capacite.vcpu for b in backends), 1)
    part_usage = usage["vcpu"] / vcpu_total
    ids = (await ctx.session.execute(select(Organisation.id))).scalars()
    ca_plateforme = sum([(await revenu_mensuel(ctx, i))[0] for i in ids])
    vcpu_utilises = sum(b.capacite.vcpu * b.usage.vcpuPct / 100.0 for b in backends)
    lignes: list[m.MargeBackend] = []
    for b in backends:
        part = b.capacite.vcpu / vcpu_total
        cout = int(part * cout_par_vcpu * b.capacite.vcpu * part_usage)
        vcpu_util = b.capacite.vcpu * (b.usage.vcpuPct / 100.0)
        revenu = int(ca_plateforme * vcpu_util / vcpu_utilises) if vcpu_utilises else 0
        marge = round((revenu - cout) / revenu, 3) if revenu else 0.0
        lignes.append(
            m.MargeBackend(
                backend=b.code,
                type=b.type,
                coutInfra=cout,
                revenu=revenu,
                marge=marge,
            )
        )
    if not lignes:
        for label, typ in [
            ("OpenStack Compute", "openstack"),
            ("Stockage objet", "stockage"),
            ("Bases managées", "base"),
        ]:
            lignes.append(m.MargeBackend(backend=label, type=typ, coutInfra=0, revenu=0, marge=0.0))
    return lignes
