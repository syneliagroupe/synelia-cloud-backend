"""Observabilité : alertes, événements de supervision, journaux, métriques."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db.modeles import Ressource, Travail
from synelia_fournisseurs.metriques import FENETRES
from synelia_kernel import erreurs
from synelia_kernel.ids import nouvel_id

from synelia.deps.contexte import Contexte
from synelia.modules.observabilite import alertes, mesures


def supprimer_regle_k8s(regle_id: str) -> None:
    """Les règles d'avant l'évaluation par ressource posaient une `VMRule` sur le cluster : on la
    retire quand la règle change. À supprimer quand il n'en restera plus."""
    from synelia_openstack import k8s_workload

    k8s_workload.obtenir().supprimer_regle_alerte(regle_id)


def regle_vers_modele(corps: m.RegleAlerteCreation, ctx: Contexte) -> m.RegleAlerte:
    return m.RegleAlerte(
        id=nouvel_id(),
        cible=corps.cible,
        metrique=corps.metrique,
        seuil=corps.seuil,
        canaux=corps.canaux,
        plage=corps.plage or "24/7",
        escalade=corps.escalade,
        actif=bool(corps.actif if corps.actif is not None else True),
    )


_ISSUES = {
    "done": ("info", "Opération terminée avec succès."),
    "failed": ("majeure", "Opération en échec."),
    "rolled_back": ("majeure", "Opération annulée après un échec."),
}
_EVENEMENTS_MAX = 200


async def evenements(
    ctx: Contexte, ressource_id: str | None = None, depuis: datetime | None = None
) -> list[dict[str, Any]]:
    """Alertes déclenchées et opérations de l'organisation, les plus récentes."""
    alertes_ = select(Ressource).where(
        Ressource.type == alertes.depot_evenement.type,
        Ressource.org_id == ctx.org_id,
        Ressource.supprime_le.is_(None),
    )
    travaux = select(Travail).where(Travail.org_id == ctx.org_id)
    if ressource_id:
        alertes_ = alertes_.where(Ressource.parent_id == ressource_id)
        travaux = travaux.where(Travail.cible_id == ressource_id)
    if depuis:
        alertes_ = alertes_.where(Ressource.cree_le >= depuis)
        travaux = travaux.where(Travail.started_at >= depuis)
    q = alertes_.order_by(Ressource.cree_le.desc()).limit(_EVENEMENTS_MAX)
    out = [r.donnees for r in (await ctx.session.execute(q)).scalars()]
    q = travaux.order_by(Travail.started_at.desc()).limit(_EVENEMENTS_MAX)
    for t in (await ctx.session.execute(q)).scalars():
        gravite, message = _ISSUES.get(t.statut, ("info", "Opération en cours."))
        evenement = m.EvenementSupervision(
            id=t.id,
            ts=t.started_at,
            gravite=gravite,  # type: ignore[arg-type]
            ressource=t.label or t.type,
            message=(t.erreur or {}).get("message") or message,
            site=None,
        )
        out.append(evenement.model_dump(mode="json"))
    return out


_VMS_MAX = 20  # au-delà, la vue d'ensemble interrogerait le socle trop longtemps
_UNITES = {"cpu": "%", "ram": "%", "disque": "%", "reseau_entrant": "Mo/s"}
_TUILES = {
    "cpu": ("cpu.moyen", "CPU moyen"),
    "ram": ("ram.utilisation", "RAM utilisée"),
    "disque": ("disque.occupation", "Disque occupé"),
}


async def exiger_ressource(ctx: Contexte, ressource_id: str) -> None:
    if not await mesures.lignes(ctx, Ressource.id == ressource_id):
        raise erreurs.introuvable("Ressource", ressource_id)


async def metriques(
    ctx: Contexte, ressource_id: str | None, fenetre: str, voulues: list[str] | None
) -> dict[str, Any]:
    """Une ressource de l'organisation, ou l'ensemble de ses VM. Jamais la plateforme."""
    fen: Any = fenetre if fenetre in FENETRES else "24h"
    if ressource_id:
        series = await mesures.series_ressource(ctx, ressource_id, fen)
    else:
        ensemble = await _ensemble(ctx, fen)
        series = [
            m.Serie(metrique=k, unite=u, fenetre=fen, points=ensemble.get(k, []))
            for k, u in _UNITES.items()
        ]
    # Une métrique sans mesure n'a pas de tuile : un zéro se lirait comme une vraie valeur.
    tuiles = [
        m.Tuile(cle=cle, libelle=libelle, valeur=s.points[-1].valeur, unite=s.unite)
        for s in series
        if s.points and s.metrique in _TUILES
        for cle, libelle in [_TUILES[s.metrique]]
    ]
    grafana = mesures.victoria().lien_grafana()
    return {
        "tuiles": tuiles,
        "series": [s for s in series if not voulues or s.metrique in voulues],
        "liens": m.LiensSortie(grafana=grafana) if grafana else None,
    }


async def _ensemble(ctx: Contexte, fenetre: str) -> dict[str, list[m.PointSerie]]:
    """Moyenne des taux et somme des débits des VM, par pas de temps."""
    pas = FENETRES[fenetre][1]
    vms = [r for r in await mesures.lignes(ctx) if r.type == "vm"]
    vms = [r for r in vms if r.donnees["statut"] == "running"][:_VMS_MAX]
    cibles = await mesures.mesurables(ctx, vms)
    lots: dict[str, dict[int, list[float]]] = {}
    for h in await asyncio.gather(
        *(mesures.historique(c, fenetre) for c in cibles), return_exceptions=True
    ):
        if isinstance(h, BaseException):  # un socle muet n'efface pas les VM des autres
            continue
        for k, points in h.items():
            for t, x in points:
                lots.setdefault(k, {}).setdefault(int(t // pas) * pas, []).append(x)
    return {
        k: [
            m.PointSerie(
                ts=datetime.fromtimestamp(t, tz=UTC),
                valeur=round(sum(xs) if k == "reseau_entrant" else sum(xs) / len(xs), 2),
            )
            for t, xs in sorted(lot.items())
        ]
        for k, lot in lots.items()
    }
