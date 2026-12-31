"""Tâches planifiées : une horloge dans `synelia worker`, quel que soit le moteur des travaux.

Une échéance (planification + instant) est une ligne `travaux` à l'identifiant déterministe :
la clé primaire départage les workers, un seul ouvre le travail. La toute première passe ne
fait que poser un point de départ — installer l'horloge n'exécute rien pour le passé.

Heures en UTC, qui est aussi l'heure d'Abidjan."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from synelia_db.modeles import Travail
from synelia_db.session import fabrique
from synelia_kernel.config import reglages
from synelia_kernel.dates import depuis_iso, iso, maintenant
from synelia_kernel.journal import journal

from synelia.travaux import moteur

log = journal("planification")

CIBLE = "planification"
ESSAIS_MAX = 5
DELAI_REPRISE = timedelta(minutes=15)
DELAI_FIGE = timedelta(hours=3)
RETENTION = timedelta(days=30)


@dataclass(frozen=True)
class Planification:
    ident: str
    type_travail: str
    libelle: str
    minute: int = 0
    heure: int | None = None  # None : toutes les heures
    jour: int | None = None  # None : tous les jours
    rattrapage: int = 1  # échéances manquées rejouées au plus, la plus récente comprise
    pas_min: int | None = None  # toutes les N minutes ; remplace minute, heure et jour
    retention: timedelta = RETENTION
    facturation: bool = False  # écrit aux clients : exige SYNELIA_FACTURATION_AUTO

    def precedente(self, quand: datetime) -> datetime:
        """Dernière échéance ≤ `quand`."""
        if self.pas_min:
            d = quand.replace(second=0, microsecond=0)
            return d - timedelta(minutes=(d.hour * 60 + d.minute) % self.pas_min)
        d = quand.replace(minute=self.minute, second=0, microsecond=0)
        if self.heure is None:
            return d if d <= quand else d - timedelta(hours=1)
        d = d.replace(hour=self.heure)
        if self.jour is None:
            return d if d <= quand else d - timedelta(days=1)
        d = d.replace(day=self.jour)
        return d if d <= quand else (d.replace(day=1) - timedelta(days=1)).replace(day=self.jour)

    def suivante(self, quand: datetime) -> datetime:
        if self.pas_min:
            return self.precedente(quand) + timedelta(minutes=self.pas_min)
        pas = {"hours": 1} if self.heure is None else {"days": 1 if self.jour is None else 31}
        return self.precedente(self.precedente(quand) + timedelta(**pas))

    def dues(self, derniere: datetime, quand: datetime) -> list[datetime]:
        """Échéances de l'intervalle ]derniere, quand], de la plus ancienne à la plus récente."""
        res: list[datetime] = []
        e = self.precedente(quand)
        while e > derniere and len(res) < self.rattrapage:
            res.append(e)
            e = self.precedente(e - timedelta(minutes=1))
        return res[::-1]


PLANIFICATIONS = [
    # Deux mois rejoués au plus : au-delà, c'est un arrêt voulu ou un incident à arbitrer, le
    # cycle se lance à la main (`POST /admin/facturation/cycle`).
    Planification(
        "facturation-cycle-mensuel",
        "facturation.cycle",
        "Cycle de facturation mensuel",
        heure=2,
        jour=1,
        rattrapage=2,
        facturation=True,
    ),
    Planification(
        "facturation-relances-quotidiennes",
        "facturation.relances",
        "Relances des factures échues",
        heure=6,
        facturation=True,
    ),
    Planification("metrologie-releve-horaire", "metrologie.releve", "Relevé d'usage horaire"),
    Planification(
        "ssl-renouvellement",
        "web.ssl.renouvellement_auto",
        "Renouvellement automatique des certificats",
        heure=3,
    ),
    Planification(
        "supervision-alertes",
        "supervision.alertes",
        "Relevé des mesures et règles d'alerte",
        pas_min=5,
        retention=timedelta(days=1),
    ),
    Planification(
        "supervision-socles",
        "supervision.socles",
        "Relevé des serveurs et des copies entre serveurs",
        pas_min=5,
        retention=timedelta(days=1),
    ),
    Planification(
        "sauvegardes-planifiees",
        "backup.planifier",
        "Lancement des sauvegardes échues",
        pas_min=5,
        retention=timedelta(days=1),
    ),
    Planification(
        "sauvegardes-expirees",
        "backup.expiration",
        "Suppression des copies expirées",
        heure=5,
    ),
    Planification(
        "domaines-suivi",
        "domaine.suivi",
        "Suivi des commandes et transferts de domaines",
        pas_min=10,
        retention=timedelta(days=1),
    ),
]


def _id(p: Planification, echeance: datetime) -> str:
    return str(uuid5(NAMESPACE_URL, f"synelia:planification:{p.ident}:{iso(echeance)}"))


def _lignes(p: Planification) -> Any:
    return select(Travail).where(Travail.cible_type == CIBLE, Travail.cible_id == p.ident)


async def derniere_echeance(session: Any, p: Planification) -> datetime | None:
    q = _lignes(p).order_by(Travail.started_at.desc()).limit(1)
    t = (await session.execute(q)).scalar_one_or_none()
    return depuis_iso(t.contexte["echeance"]) if t else None


async def _ouvrir(session: Any, p: Planification, echeance: datetime, statut: str) -> bool:
    """Réserve l'échéance ; faux si un autre worker l'a déjà prise."""
    travail = Travail(
        id=_id(p, echeance),
        type=p.type_travail,
        label=f"{p.libelle} — {echeance:%Y-%m-%d %H:%M}",
        statut=statut,
        taches=moteur._taches([{"nom": p.libelle}]) if statut == "queued" else [],  # noqa: SLF001
        started_at=maintenant(),
        cible_type=CIBLE,
        cible_id=p.ident,
        contexte={"echeance": iso(echeance), "periode": f"{echeance:%Y-%m}"},
    )
    session.add(travail)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return False
    if statut == "queued" and reglages().temporal_adresse:
        from synelia.travaux import temporal

        await temporal.lancer(travail)
    return True


async def _reprendre(session: Any, p: Planification, quand: datetime) -> None:
    """Remet en file une échéance en échec : chaque exécuteur planifié est rejouable."""
    q = _lignes(p).where(
        or_(
            and_(Travail.statut == "failed", Travail.termine_le <= quand - DELAI_REPRISE),
            # Base coupée en plein travail : personne n'a pu écrire l'échec.
            and_(Travail.statut == "running", Travail.modifie_le <= quand - DELAI_FIGE),
        ),
        Travail.essai < ESSAIS_MAX,
        Travail.started_at >= quand - timedelta(days=3),
    )
    for t in (await session.execute(q)).scalars().all():
        r = await session.execute(
            update(Travail)
            .where(Travail.id == t.id, Travail.statut == t.statut)
            .values(statut="queued", erreur=None)
            .returning(Travail.id)
        )
        gagne = r.first() is not None
        await session.commit()
        if gagne and reglages().temporal_adresse:
            from synelia.travaux import temporal

            await temporal.relancer(t)


async def passer(quand: datetime | None = None) -> list[str]:
    """Une passe : ouvre les travaux échus. Rend les identifiants des travaux ouverts."""
    quand = quand or maintenant()
    ouverts: list[str] = []
    for p in PLANIFICATIONS:
        if p.facturation and not reglages().facturation_auto:
            continue
        try:
            async with fabrique()() as session:
                derniere = await derniere_echeance(session, p)
                if derniere is None:
                    await _ouvrir(session, p, p.precedente(quand), "done")
                    log.info("planification.point_de_depart", planification=p.ident)
                    continue
                dues = p.dues(derniere, quand)
                for e in dues:
                    if await _ouvrir(session, p, e, "queued"):
                        ouverts.append(_id(p, e))
                await _reprendre(session, p, quand)
                if dues and not p.facturation:
                    await session.execute(
                        delete(Travail).where(
                            Travail.cible_type == CIBLE,
                            Travail.cible_id == p.ident,
                            Travail.statut == "done",
                            Travail.started_at < quand - p.retention,
                            Travail.id != _id(p, dues[-1]),
                        )
                    )
                    await session.commit()
        except Exception:  # noqa: BLE001 — une planification en échec ne bloque pas les autres
            log.error("planification.echec", planification=p.ident, exc_info=True)
    return ouverts


async def horloge(arret: asyncio.Event, intervalle_s: float = 60) -> None:
    while not arret.is_set():
        await passer()
        try:
            await asyncio.wait_for(arret.wait(), timeout=intervalle_s)
        except TimeoutError:
            pass


async def apercu(quand: datetime) -> list[str]:
    """Ce que l'horloge ferait à partir de `quand`, montants compris. N'écrit rien, n'envoie rien."""
    from synelia.modules.facturation import cycle
    from synelia.modules.facturation.service import net_a_payer
    from synelia.travaux.worker_ctx import contexte_travail

    res: list[str] = []
    async with fabrique()() as session:
        prochaines = {}
        for p in PLANIFICATIONS:
            derniere = await derniere_echeance(session, p)
            if p.facturation and not reglages().facturation_auto:
                etat = "désactivée (SYNELIA_FACTURATION_AUTO)"
            elif derniere is None:
                etat = (
                    "jamais passée : la première passe pose le point de départ sans rien exécuter"
                )
            else:
                etat = f"dernière {iso(derniere)}"
            dues = p.dues(derniere, quand) if derniere else []
            prochaines[p.type_travail] = dues[0] if dues else p.suivante(quand)
            res.append(f"{p.ident} : {etat} ; prochaine {iso(p.suivante(quand))}")
            res += [f"  à exécuter maintenant : {iso(e)}" for e in dues]

        ctx = contexte_travail(session, Travail(id="apercu", type="apercu", contexte={}))
        periode = f"{prochaines['facturation.cycle']:%Y-%m}"
        res.append(
            f"Factures du prochain cycle ({cycle.mois_precedent(periode)}), usage à ce jour :"
        )
        for org, facture in await cycle.a_emettre(ctx, periode):
            res.append(
                f"  {org.nom} : {facture['total']} XOF TTC, net à payer {net_a_payer(facture)}, échéance {facture['echeance']}"
            )
        res.append("Trafic sortant des VM, relevé sans être facturé :")
        for org, usage in await cycle.non_facture(ctx, periode):
            res.append(f"  {org.nom} : {usage['traficSortantGo']} Go")
        jour = prochaines["facturation.relances"].date()
        res.append(f"Relances du {jour} :")
        for f, palier in await cycle.relances_dues(ctx, jour):
            res.append(f"  {f['numero']} : {net_a_payer(f)} {f['devise']}, J+{palier}")
        await session.rollback()
    return res
