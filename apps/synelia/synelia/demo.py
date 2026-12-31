"""Jeu de données de démonstration minimal (extensible par module via `PEUPLEURS`).

Chaque module peut enregistrer une coroutine `(session, org, admin)` qui crée ses ressources de démo."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from synelia_db.modeles import Organisation, Utilisateur
from synelia_kernel.journal import journal

log = journal("demo")

PEUPLEURS: list[Callable[[AsyncSession, Organisation, Utilisateur], Awaitable[Any]]] = []


def peupleur(f: Callable[[AsyncSession, Organisation, Utilisateur], Awaitable[Any]]):
    PEUPLEURS.append(f)
    return f


async def peupler(session: AsyncSession, org: Organisation, admin: Utilisateur) -> None:
    from synelia.app import routeurs_modules  # charge les modules → enregistre les peupleurs

    routeurs_modules()
    for f in PEUPLEURS:
        try:
            await f(session, org, admin)
        except Exception as exc:  # noqa: BLE001
            log.warning("demo.peupleur_echoue", peupleur=f.__module__, erreur=str(exc))


# Deux clients de démonstration, un par socle : la graine (`synelia/graine.py`) ouvre le
# socle OpenStack au premier et le socle Proxmox au second, puis crée l'Espace de chacun.
CLIENTS_DEMO = (
    ("Kanga Distribution", "Commerce", "kanga@demo.synelia.cloud", "Awa Koné"),
    ("Clinique Lagune", "Santé", "lagune@demo.synelia.cloud", "Yao N'Guessan"),
)
MOT_DE_PASSE_CLIENTS_DEMO = "Demo!2026"


DEVIS_A_ACCEPTER = "Supervision étendue"


def papiers(session: AsyncSession, org: Organisation, rang: int) -> None:
    """Deux devis en attente et une facture réglée : aucune route du portail n'en crée, ils
    viennent du commercial et du cycle de facturation."""
    from synelia_contract import modeles as m
    from synelia_db.modeles import Ressource
    from synelia_kernel.dates import maintenant
    from synelia_kernel.ids import nouvel_id

    jour = maintenant()
    annee = jour.year
    lignes: list[tuple[str, Any]] = [
        (
            "devis",
            m.Devis(
                id=nouvel_id(),
                orgId=org.id,
                numero=f"DEV-{annee}-{rang * 10 + i:06d}",
                objet=objet,
                montant=montant,
                validite=(jour + timedelta(days=30)).date(),
                statut="envoye",
                createdAt=jour,
            ),
        )
        for i, (objet, montant) in enumerate(
            ((DEVIS_A_ACCEPTER, 60_000), ("Accompagnement à la migration", 450_000))
        )
    ]
    mois = (jour.replace(day=1) - timedelta(days=1)).date()
    lignes.append(
        (
            "facture",
            m.Facture(
                id=(fid := nouvel_id()),
                orgId=org.id,
                numero=f"SYN-DEMO-{rang:06d}",
                periode=f"{mois:%Y-%m}",
                lignes=[
                    {
                        "libelle": "Consommation Espace Pro",
                        "ref": f"{mois:%Y-%m}",
                        "quantite": 1,
                        "pu": 45_000,
                        "total": 45_000,
                    }
                ],
                sousTotal=45_000,
                tvaPct=18,
                total=53_100,
                devise="XOF",
                statut="payee",
                pdfUrl=f"/v1/facturation/factures/{fid}/pdf",
                echeance=(jour + timedelta(days=15)).date(),
            ),
        )
    )
    for type_, x in lignes:
        session.add(
            Ressource(
                id=x.id,
                org_id=org.id,
                type=type_,
                nom=x.numero,
                statut=x.statut,
                donnees=x.model_dump(mode="json"),
            )
        )


@peupleur
async def clients_de_demo(
    session: AsyncSession, org_synelia: Organisation, _admin: Utilisateur
) -> None:
    from synelia_db.modeles import Membership
    from synelia_kernel.config import reglages

    if not reglages().graine_demo:
        return  # mot de passe public : jamais sur une installation qui n'est pas la démo
    from synelia.securite import hacher_mot_de_passe

    papiers(session, org_synelia, 1)
    for rang, (nom, secteur, email, personne) in enumerate(CLIENTS_DEMO, start=2):
        org = Organisation(nom=nom, pays="CI", secteur=secteur, statut="active", tenant_plan="pro")
        session.add(org)
        await session.flush()
        u = Utilisateur(
            email=email,
            nom=personne,
            mot_de_passe_hash=hacher_mot_de_passe(MOT_DE_PASSE_CLIENTS_DEMO),
            idp_source="local",
            statut="actif",
            fonction="Responsable informatique",
            org_active_id=org.id,
        )
        session.add(u)
        await session.flush()
        session.add(
            Membership(utilisateur_id=u.id, org_id=org.id, role="org_admin", scope_type="org")
        )
        papiers(session, org, rang)
    await session.flush()
