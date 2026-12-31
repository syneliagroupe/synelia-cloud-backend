"""Avance du premier mois, exigée par le backend avant de créer un Espace Cloud."""

from __future__ import annotations

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db.modeles import Organisation, Ressource
from synelia_kernel import argent, erreurs
from synelia_kernel.ids import nouvel_id

from synelia.deps.contexte import Contexte
from synelia.modules.facturation import paystack, service

# Écriture qui réserve une part du prépayé : `solde_credit` ne compte que les `credit`.
RETENUE = "avance_espace"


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
    # Verrou : deux créations simultanées ne se servent pas de la même avance.
    await ctx.session.execute(
        select(Organisation.id).where(Organisation.id == ctx.org_id).with_for_update()
    )
    vivants = select(Ressource.id).where(
        Ressource.type == "espace", Ressource.org_id == ctx.org_id, Ressource.supprime_le.is_(None)
    )
    q = select(Ressource.donnees).where(
        Ressource.type == "ecriture",
        Ressource.org_id == ctx.org_id,
        Ressource.parent_id.in_(vivants),
    )
    retenues = (await ctx.session.execute(q)).scalars().all()
    disponible = await service.solde_credit(ctx) - sum(
        d["montant"] for d in retenues if d["type"] == RETENUE
    )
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
