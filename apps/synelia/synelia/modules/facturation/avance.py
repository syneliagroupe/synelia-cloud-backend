"""Avance du premier mois : exigée avant de créer un Espace Cloud, déduite des factures ensuite."""

from __future__ import annotations

from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db.modeles import Organisation, Ressource
from synelia_kernel import argent, erreurs
from synelia_kernel.ids import nouvel_id

from synelia.deps.contexte import Contexte
from synelia.modules.facturation import paystack, service

# Écriture qui réserve une part du prépayé : `solde_credit` ne compte que les `credit`.
RETENUE = "avance_espace"


async def verrouiller(ctx: Contexte, org_id: str) -> None:
    """Deux créations, ou une création et une facture, ne se servent pas de la même avance."""
    await ctx.session.execute(
        select(Organisation.id).where(Organisation.id == org_id).with_for_update()
    )


async def _retenues(ctx: Contexte, org_id: str) -> list[Ressource]:
    """Réserves des Espaces qui existent encore, la plus ancienne d'abord."""
    vivants = select(Ressource.id).where(
        Ressource.type == "espace", Ressource.org_id == org_id, Ressource.supprime_le.is_(None)
    )
    q = (
        select(Ressource)
        .where(
            Ressource.type == "ecriture",
            Ressource.org_id == org_id,
            Ressource.parent_id.in_(vivants),
        )
        .order_by(Ressource.cree_le)
        .execution_options(populate_existing=True)
    )
    lignes = (await ctx.session.execute(q)).scalars().all()
    return [r for r in lignes if r.donnees["type"] == RETENUE]


async def retenir(ctx: Contexte, offre: m.Offre, espace_id: str) -> None:
    """Réserve le premier mois (TTC) sur le prépayé de l'organisation, ou refuse. La réserve tient
    tant que l'Espace existe : une même avance n'en ouvre pas deux, et supprimer un Espace dont la
    création a échoué la libère.

    Sans clé Paystack personne ne peut payer en ligne : la plateforme ne vend pas, rien n'est
    exigé. L'équipe Synelia crée aussi sans avance (client réglé par virement, essai)."""
    if not paystack.cle_secrete() or (ctx.principal and ctx.principal.equipe):
        return
    if offre.surDevis:
        raise erreurs.validation(
            "Cette offre se souscrit sur devis : contactez Synelia.", {"offerId": "sur devis"}
        )
    du = argent.ttc(offre.prix)
    await verrouiller(ctx, ctx.org_id)
    retenues = await _retenues(ctx, ctx.org_id)
    disponible = await service.solde_credit(ctx) - sum(r.donnees["montant"] for r in retenues)
    if disponible < du:
        raise erreurs.AppError(
            "avance_requise",
            402,
            f"Le premier mois se règle avant la création : {du} FCFA TTC, dont "
            f"{max(0, disponible)} FCFA déjà disponibles sur votre prépayé.",
            details={"montant": du, "disponible": max(0, disponible), "devise": argent.DEVISE},
        )
    e = service.Ecriture(
        id=nouvel_id(),
        orgId=ctx.org_id,
        libelle=f"Avance {offre.nom}",
        type=RETENUE,
        montant=du,
    )
    await service.depot_ecriture.creer(ctx, e, parent_id=espace_id)


async def deduire(ctx: Contexte, facture: dict[str, Any]) -> None:
    """Inscrit au grand-livre l'avance que `facture` déduit, et réduit d'autant les réserves des
    Espaces : l'avance d'un mois ne sert qu'une fois. L'identifiant dérive de la facture, donc la
    clé primaire refuse une seconde déduction."""
    reste = montant = facture["avanceDeduite"]
    e = service.Ecriture(
        id=str(uuid5(NAMESPACE_URL, f"synelia:avance:{facture['id']}")),
        orgId=facture["orgId"],
        libelle=f"Avance déduite de la facture {facture['numero']}",
        type=service.DEDUCTION,
        montant=montant,
    )
    ctx.session.add(
        Ressource(
            id=e.id,
            org_id=e.orgId,
            type="ecriture",
            nom=e.libelle,
            parent_id=facture["id"],
            donnees=e.model_dump(mode="json"),
        )
    )
    for r in await _retenues(ctx, e.orgId):
        pris = min(reste, r.donnees["montant"])
        r.donnees = {**r.donnees, "montant": r.donnees["montant"] - pris}
        reste -= pris
