"""Achats à l'année (domaines, certificats) : facturés une fois, au prix affiché à la commande.

Noté quand le produit est livré, jamais avant : une commande refusée ou échouée ne laisse rien.
La facture du mois de livraison le reprend."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel
from synelia_db.modeles import Travail
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.facturation import metrologie


class Achat(BaseModel):
    id: str
    produit: str
    ref: str
    libelle: str
    prixAnnuel: int
    annees: int
    jour: date
    couvertJusquAu: date


depot_achat = Depot("achat", Achat, champ_nom="ref", libelle="Achat")


def exiger_duree(annees: int | None) -> None:
    if annees is not None and not 1 <= annees <= 10:
        raise erreurs.validation(
            "La durée va de 1 à 10 ans.", {"dureeAnnees": "Entre 1 et 10 ans."}
        )


async def noter(
    ctx: Contexte, travail: Travail, produit: str, ref: str, libelle: str, prix: int, annees: int
) -> None:
    """Un achat par travail, même relancé. Une période déjà payée ne se rachète pas : un
    certificat réémis en cours d'année est compris dans son abonnement."""
    id_ = str(uuid5(NAMESPACE_URL, f"synelia:achat:{travail.id}"))
    if not prix or await depot_achat.ligne(ctx, id_, inclure_supprimes=True):
        return
    jour = debut = maintenant().date()
    if produit == "certificat":
        fins = [a.couvertJusquAu for a in await depot_achat.tous(ctx) if a.ref == ref]
        if fins and max(fins) > jour + timedelta(days=30):
            return
        debut = max([jour, *fins])
    await depot_achat.creer(
        ctx,
        Achat(
            id=id_,
            produit=produit,
            ref=ref,
            libelle=libelle,
            prixAnnuel=prix,
            annees=annees,
            jour=jour,
            couvertJusquAu=debut + timedelta(days=365 * annees),
        ),
    )


async def lignes(ctx: Contexte, periode: str) -> list[dict[str, Any]]:
    """Les lignes de facture des achats livrés dans le mois `periode`."""
    return [
        {
            "libelle": f"{a.libelle} ({a.annees} an{'s' if a.annees > 1 else ''})",
            "ref": a.ref,
            "quantite": a.annees,
            "pu": a.prixAnnuel,
            "total": a.prixAnnuel * a.annees,
        }
        for a in await depot_achat.tous(ctx)
        if f"{a.jour:%Y-%m}" == periode and metrologie.PRODUITS_FACTURES[a.produit]
    ]
