"""Organisations : visibilité (admin plateforme vs. sa propre organisation), projection contrat, synthèse."""

from __future__ import annotations

import dataclasses
from datetime import date
from typing import Any

from sqlalchemy import func, select
from synelia_contract import modeles as m
from synelia_db import rls
from synelia_db.modeles import Membership, Organisation, Ressource
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant

from synelia.depot import Depot
from synelia.deps.contexte import Contexte

TICKETS_OUVERTS = ("ouvert", "en_cours", "attente_client")

TYPES_COMPTES = {
    "espaces": "espace",
    "vms": "vm",
    "clusters": "k8s_cluster",
    "servicesManages": "service_manage",
    "applications": "application",
}


def visible(ctx: Contexte, org_id: str) -> bool:
    p = ctx.principal
    return bool(p) and (p.est_admin_plateforme or org_id == ctx.org_id_ou_none)


async def exiger_membre(ctx: Contexte, utilisateur_id: str) -> None:
    """Un siège ne s'attribue qu'à un membre de l'organisation."""
    q = select(Membership.id).where(
        Membership.org_id == ctx.org_id, Membership.utilisateur_id == utilisateur_id
    )
    if (await ctx.session.execute(q.limit(1))).first() is None:
        raise erreurs.validation(
            "Cette personne n'est pas membre de votre organisation.", {"userId": "inconnu"}
        )


async def obtenir(ctx: Contexte, org_id: str) -> Organisation:
    """404 pour toute organisation qui n'est pas la sienne (sauf équipe Synelia)."""
    o = await ctx.session.get(Organisation, org_id) if visible(ctx, org_id) else None
    if o is None:
        raise erreurs.introuvable("Organisation", org_id)
    if org_id != ctx.org_id_ou_none:
        # L'équipe ouvre une autre organisation que celle de sa session : la RLS Postgres,
        # scellée sur cette dernière, en cacherait les membres, les ressources et l'audit.
        rls.org_id_transaction.set(None)
        await rls.poser(ctx.session, None)
    return o


async def nb_utilisateurs(ctx: Contexte, org_id: str) -> int:
    q = (
        select(func.count())
        .select_from(Membership)
        .where(Membership.org_id == org_id, Membership.scope_type == "org")
    )
    return int((await ctx.session.execute(q)).scalar_one())


async def vers_contrat(ctx: Contexte, o: Organisation) -> dict[str, Any]:
    """Traverse les organisations : la liste en rend plusieurs, une seule est active."""
    async with rls.sans_org(ctx.session):
        return await _vers_contrat(ctx, o)


async def _vers_contrat(ctx: Contexte, o: Organisation) -> dict[str, Any]:
    from synelia.modules.facturation.service import revenu_mensuel

    ca, vcpu = await revenu_mensuel(ctx, o.id)
    return {
        "caMensuel": ca,
        "consommationVcpu": vcpu,
        "id": o.id,
        "nom": o.nom,
        "pays": o.pays or "CI",
        "secteur": o.secteur,
        "tva": o.tva,
        "statut": o.statut or "active",
        "logoUrl": o.logo_url,
        "createdAt": o.cree_le or maintenant(),
        "espaces": await Depot("espace", m.EspaceCloud).compter(ctx, org_id=o.id),
        "utilisateurs": await nb_utilisateurs(ctx, o.id),
        "tenantPlan": o.tenant_plan,
        "domaine": o.domaine,
    }


def contexte_pour(ctx: Contexte, org_id: str) -> Contexte:
    """Contexte vu depuis une autre organisation (équipe Synelia) pour les calculs scellés par `ctx.org_id`."""
    if ctx.org_id_ou_none == org_id or ctx.principal is None:
        return ctx
    return dataclasses.replace(ctx, principal=dataclasses.replace(ctx.principal, org_id=org_id))


async def impayes(ctx: Contexte, org_id: str | None = None) -> list[m.Impaye]:
    """Factures émises/impayées en retard d'échéance, de toute la plateforme ou d'une seule
    organisation (les factures se lisent à portée plateforme : le filtre porte sur `orgId`)."""
    from synelia.modules.facturation.service import net_a_payer

    aujourdhui = date.today()
    q = (
        select(Ressource.parent_id, func.count())
        .where(Ressource.type == "relance_facture", Ressource.supprime_le.is_(None))
        .group_by(Ressource.parent_id)
    )
    relances = {parent: n for parent, n in (await ctx.session.execute(q)).all()}
    noms = dict((await ctx.session.execute(select(Organisation.id, Organisation.nom))).all())
    out = []
    for f in await Depot("facture", m.Facture, plateforme=True).tous(ctx):
        if org_id and f.orgId != org_id:
            continue
        if f.statut not in ("emise", "impayee") or not f.echeance:
            continue
        retard = (aujourdhui - f.echeance).days
        if retard < 0:
            continue
        out.append(
            m.Impaye(
                id=f.numero,
                org=noms.get(f.orgId, f.orgId),
                orgId=f.orgId,
                facture=f.numero,
                montant=net_a_payer(f),
                echeance=f.echeance,
                relances=relances.get(f.id, 0),
                retardJours=retard,
                prochaineAction="mise_en_demeure" if retard >= 15 else "rappel",
            )
        )
    return out


async def tickets_organisation(ctx: Contexte, org_id: str) -> list[m.Ticket]:
    q = select(Ressource).where(Ressource.type == "ticket", Ressource.org_id == org_id)
    return [
        m.Ticket.model_validate(r.donnees) for r in (await ctx.session.execute(q)).scalars().all()
    ]


async def synthese(ctx: Contexte, org_id: str) -> dict[str, Any]:
    compteurs = {
        cle: await Depot(t, m.EspaceCloud).compter(ctx, org_id=org_id)
        for cle, t in TYPES_COMPTES.items()
    }
    espaces = await Depot("espace", m.EspaceCloud).tous(ctx, org_id=org_id)
    quota = {"vcpu": 0, "ramGo": 0, "stockageTo": 0.0}
    usage = {"vcpu": 0, "ramGo": 0, "stockageTo": 0.0}
    for e in espaces:
        for k in quota:
            quota[k] += getattr(e.quota, k, 0) or 0
            usage[k] += (getattr(e.usage, k, 0) or 0) if e.usage else 0
    from synelia.modules.facturation import metrologie  # module optionnel

    conso = await metrologie.consommation(
        contexte_pour(ctx, org_id), maintenant().strftime("%Y-%m")
    )
    return {
        **compteurs,
        "siegesUtilises": await nb_utilisateurs(ctx, org_id),
        "quota": quota,
        "usage": {**usage, "stockageTo": round(usage["stockageTo"], 2)},
        "depenseMois": int(conso.get("total", 0)),
        "previsionMois": int(conso.get("prevision", 0)),
        "depenseMoisPrecedent": int(conso.get("totalMoisPrecedent", 0)),
        "facturesEnAttente": len(await impayes(ctx, org_id)),
        "ticketsOuverts": sum(
            1 for t in await tickets_organisation(ctx, org_id) if t.statut in TICKETS_OUVERTS
        ),
    }
