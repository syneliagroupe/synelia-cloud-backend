"""Budget IA d'une organisation : un plafond mensuel qui refuse réellement les appels payants.

Compté au plus près de la dépense (`service._completer`, recherche et ingestion documentaires) :
les étapes d'agent d'un flux et les appels sans clé d'accès passent aussi par là, alors que le
budget d'une clé (`cles.py`) ne voit que les appels qui la présentent.

ponytail : le coût d'un appel n'est connu qu'à sa fin, donc les appels déjà partis quand le
plafond est atteint le dépassent d'autant. Réserver un coût maximal estimé avant chaque appel si
ce dépassement devient gênant."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from synelia_contract import modeles as m
from synelia_contract.rbac import roles_requis
from synelia_db.modeles import Ressource
from synelia_kernel import erreurs
from synelia_kernel.config import reglages
from synelia_kernel.dates import maintenant

from synelia import push
from synelia.audit import journaliser
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.admin import service as admin_service


class _Etat(m.BudgetIA):
    # Report de la part inférieure au FCFA : sans lui, des appels à 0,3 F ne compteraient jamais.
    reste: float = 0.0
    # Dernier palier annoncé ce mois-ci : 0 rien, 1 seuil d'alerte, 2 plafond.
    palier: int = 0


# asyncio ne garde qu'une référence faible à une tâche : on tient les envois en cours.
_envois: set[asyncio.Task] = set()

depot_budget = Depot("budget_ia", _Etat, libelle="Budget IA")


def _periode() -> str:
    return maintenant().strftime("%Y-%m")


def _vierge() -> _Etat:
    return _Etat(
        plafondMensuel=0,
        seuilAlertePct=80,
        bloquerAuPlafond=True,
        consomme=0,
        periode=_periode(),
    )


def _du_mois(etat: _Etat) -> _Etat:
    if etat.periode == _periode():
        return etat
    return etat.model_copy(update={"periode": _periode(), "consomme": 0, "reste": 0.0, "palier": 0})


def _palier(etat: _Etat) -> int:
    if etat.plafondMensuel <= 0 or etat.consomme <= 0:
        return 0
    if etat.consomme >= etat.plafondMensuel:
        return 2
    return int(etat.consomme * 100 >= etat.plafondMensuel * etat.seuilAlertePct)


def _id(ctx: Contexte) -> str:
    # Déduit de l'organisation : deux premiers appels simultanés ne créent pas deux budgets.
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"budget_ia:{ctx.org_id}"))


async def lire(ctx: Contexte) -> _Etat:
    etat = await depot_budget.trouver(ctx, _id(ctx))
    return _du_mois(etat) if etat else _vierge()


async def _lire_verrouille(ctx: Contexte) -> _Etat:
    """Relit la ligne sous verrou (Postgres) : deux appels qui se terminent ensemble
    s'additionnent au lieu de s'écraser."""
    q = (
        select(Ressource)
        .where(Ressource.id == _id(ctx), Ressource.org_id == ctx.org_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    ligne = (await ctx.session.execute(q)).scalar_one_or_none()
    if ligne is None:
        try:
            async with ctx.session.begin_nested():
                await depot_budget.creer(ctx, _vierge(), id_=_id(ctx))
        except IntegrityError:
            pass  # créée entre-temps par un autre appel : on la relit
        ligne = (await ctx.session.execute(q)).scalar_one()
    return _du_mois(_Etat.model_validate(ligne.donnees))


async def regler(ctx: Contexte, corps: m.BudgetIAModification) -> _Etat:
    etat = await _lire_verrouille(ctx)
    changements = corps.model_dump(exclude_none=True)
    etat = etat.model_copy(update=changements)
    # Le palier déjà franchi au moment du réglage est sous les yeux de qui règle : pas d'alerte.
    etat = etat.model_copy(update={"palier": _palier(etat)})
    await depot_budget.remplacer(ctx, _id(ctx), etat)
    await journaliser(
        ctx,
        action="ia.budget_modification",
        cible_type="budget_ia",
        cible_id=_id(ctx),
        cible="Budget IA",
        details=changements,
    )
    return etat


async def verifier(ctx: Contexte) -> None:
    """À appeler juste avant toute dépense. Lève 402 si le plafond est atteint et bloquant."""
    etat = await lire(ctx)
    if etat.bloquerAuPlafond and _palier(etat) == 2:
        raise erreurs.quota_depasse(
            f"Le budget IA de l'organisation est épuisé pour ce mois : {etat.consomme} FCFA "
            f"dépensés sur {etat.plafondMensuel}. Un administrateur peut relever le plafond."
        )


async def crediter(ctx: Contexte, cout_fcfa: float) -> None:
    """À appeler juste après toute dépense. Valide la transaction aussitôt : l'argent est
    dépensé même si la suite échoue, et le verrou n'est pas tenu pendant l'appel suivant."""
    etat = await _lire_verrouille(ctx)
    total = etat.reste + max(cout_fcfa, 0.0)
    etat = etat.model_copy(
        update={"consomme": etat.consomme + int(total), "reste": total - int(total)}
    )
    palier = _palier(etat)
    alerter = palier > etat.palier
    await depot_budget.remplacer(
        ctx, _id(ctx), etat.model_copy(update={"palier": max(palier, etat.palier)})
    )
    if alerter:
        await _alerter(ctx, etat, palier)
    await ctx.session.commit()


async def _alerter(ctx: Contexte, etat: _Etat, palier: int) -> None:
    details: dict[str, Any] = {
        "consomme": etat.consomme,
        "plafondMensuel": etat.plafondMensuel,
        "bloquant": etat.bloquerAuPlafond,
    }
    await journaliser(
        ctx,
        action="ia.budget_plafond" if palier == 2 else "ia.budget_seuil",
        cible_type="budget_ia",
        cible_id=_id(ctx),
        cible="Budget IA",
        resultat="alerte",
        details=details,
    )
    suite = (
        "Les appels sont refusés jusqu'au mois prochain ou au relèvement du plafond."
        if palier == 2 and etat.bloquerAuPlafond
        else "Les appels continuent."
    )
    titre = "Budget IA épuisé" if palier == 2 else "Budget IA bientôt atteint"
    phrase = f"{etat.consomme} FCFA dépensés sur {etat.plafondMensuel} ce mois-ci. {suite}"
    await push.notifier(
        ctx.session,
        titre,
        phrase,
        {"lien": "/app/ia/parametres/budget"},
        org_id=ctx.org_id,
        action="ia.budget.update",
    )
    membres = await admin_service.membres_a_prevenir(
        ctx, ctx.org_id, roles_requis("ia.budget.update")
    )
    # En tâche de fond : la ligne du budget est verrouillée, un serveur SMTP lent bloquerait
    # tous les appels IA de l'organisation.
    tache = asyncio.create_task(
        admin_service.envoyer_courriels(
            membres,
            titre,
            [phrase],
            bouton_texte="Régler le budget",
            bouton_url=f"{reglages().url_frontend}/app/ia/parametres/budget",
        )
    )
    _envois.add(tache)
    tache.add_done_callback(_envois.discard)
