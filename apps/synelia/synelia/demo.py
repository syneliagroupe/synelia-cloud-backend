"""Jeu de données de démonstration minimal (extensible par module via `PEUPLEURS`).

Chaque module peut enregistrer une coroutine `(session, org, admin)` qui crée ses ressources de démo."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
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


@peupleur
async def clients_de_demo(session: AsyncSession, _org: Organisation, _admin: Utilisateur) -> None:
    from synelia_db.modeles import Membership
    from synelia_kernel.config import reglages

    if not reglages().graine_demo:
        return  # mot de passe public : jamais sur une installation qui n'est pas la démo
    from synelia.securite import hacher_mot_de_passe

    for nom, secteur, email, personne in CLIENTS_DEMO:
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
    await session.flush()
