"""Sauvegardes planifiées et expiration des copies, toutes organisations confondues.

Deux travaux ouverts par `synelia.planification` : `backup.planifier` met en file les plans et
les sauvegardes web échus, `backup.expiration` supprime les copies dont la rétention est passée."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from synelia_contract import modeles as m
from synelia_contract import workflows
from synelia_db import rls
from synelia_db.modeles import Organisation, Ressource, Travail
from synelia_kernel.config import reglages
from synelia_kernel.dates import depuis_iso, iso, maintenant
from synelia_kernel.journal import journal

from synelia.audit import journaliser
from synelia.deps.contexte import Contexte
from synelia.modules.organisations.service import contexte_pour
from synelia.modules.sauvegarde import service
from synelia.travaux import Executeur, executeur, moteur

log = journal("sauvegarde.planifie")

TYPES = ("backup.run", "web.backup.run")
# Le worker mène 8 travaux de front : les sauvegardes, longues, n'en occupent jamais plus de la
# moitié. Les autres échéances attendent la passe suivante, la plus ancienne d'abord.
EN_VOL_MAX = 4
# Au-delà, le travail est tenu pour mort : il ne bloque plus ni son plan ni les autres.
DELAI_FIGE = timedelta(hours=6)


async def _en_vol(ctx: Contexte, types: tuple[str, ...]) -> list[str]:
    """La cible de chaque travail de ces types en file ou en cours."""
    q = select(Travail.cible_id).where(
        Travail.type.in_(types),
        Travail.statut.in_(("queued", "running")),
        Travail.modifie_le > maintenant() - DELAI_FIGE,
    )
    return [i or "" for i in (await ctx.session.execute(q)).scalars()]


async def _lignes(ctx: Contexte, type_: str, *, actives: bool) -> list[Ressource]:
    # ponytail: relit toutes les lignes du type à chaque passe ; une colonne d'échéance indexée
    # le jour où les plans se comptent en dizaines de milliers.
    q = select(Ressource).where(Ressource.type == type_, Ressource.supprime_le.is_(None))
    if actives:
        q = q.join(Organisation, Organisation.id == Ressource.org_id).where(
            Organisation.statut == "active"
        )
    return list((await ctx.session.execute(q)).scalars().all())


async def _hebergements_en_ligne(ctx: Contexte) -> set[str]:
    q = select(Ressource.id).where(
        Ressource.type == "web_hebergement",
        Ressource.supprime_le.is_(None),
        Ressource.statut == "en_ligne",
    )
    return set((await ctx.session.execute(q)).scalars())


async def _echues(ctx: Contexte, quand: datetime) -> list[tuple[datetime, Ressource]]:
    from synelia.modules.web_backup import service as web

    res: list[tuple[datetime, Ressource]] = []
    for r in await _lignes(ctx, service.depot.type, actives=True):
        echeance = depuis_iso(r.donnees["prochaineExecution"])
        if echeance <= quand:
            res.append((echeance, r))
    en_ligne = await _hebergements_en_ligne(ctx)
    for r in await _lignes(ctx, web.depot.type, actives=True):
        s = m.SauvegardeWeb.model_validate(r.donnees)
        if not s.actif or s.hebergementId not in en_ligne:
            continue
        echeance = web.derniere_echeance(s, quand)
        if echeance > r.cree_le and await ctx.session.get(Travail, _id(r, echeance)) is None:
            res.append((echeance, r))
    return sorted(res, key=lambda x: x[0])


def _id(r: Ressource, echeance: datetime) -> str:
    return str(uuid5(NAMESPACE_URL, f"synelia:sauvegarde:{r.id}:{iso(echeance)}"))


async def _ouvrir(ctx: Contexte, r: Ressource, echeance: datetime, quand: datetime) -> bool:
    """Met la sauvegarde en file et avance son plan, d'un seul tenant. Faux si déjà ouverte."""
    from synelia.modules.web_backup import service as web

    est_plan = r.type == service.depot.type
    type_travail = "backup.run" if est_plan else "web.backup.run"
    travail = Travail(
        id=_id(r, echeance),
        org_id=r.org_id,
        type=type_travail,
        label=workflows.libelle(type_travail, r.nom or "")
        if est_plan
        else f"Sauvegarde planifiée · {r.nom}",
        statut="queued",
        taches=moteur._taches(service.ETAPES_EXECUTION if est_plan else web.ETAPES_EXECUTION),  # noqa: SLF001
        started_at=maintenant(),
        cible_type=r.type,
        cible_id=r.id,
        contexte={"echeance": iso(echeance)},
    )
    if est_plan:
        plan = m.PlanSauvegarde.model_validate(r.donnees)
        suivante = service.execution_suivante(plan, quand)
        await service.depot.modifier(
            ctx, r.id, {"prochaineExecution": iso(suivante)}, org_id=r.org_id
        )
    neuf = True
    try:
        async with ctx.session.begin_nested():
            ctx.session.add(travail)
    except IntegrityError:
        neuf = False
    await ctx.session.commit()
    if neuf and reglages().temporal_adresse:
        from synelia.travaux import temporal

        await temporal.lancer(travail)
    return neuf


@executeur("backup.planifier")
class ExecuteurPlanificateur(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        quand = depuis_iso(travail.contexte["echeance"])
        async with rls.sans_org(ctx.session):
            en_vol = await _en_vol(ctx, TYPES)
            places = EN_VOL_MAX - len(en_vol)
            for echeance, r in await _echues(ctx, quand):
                if places <= 0:
                    break
                if r.id not in en_vol:
                    places -= await _ouvrir(ctx, r, echeance, quand)


@executeur("backup.expiration")
class ExecuteurExpiration(Executeur):
    """Rejouable : une copie supprimée n'est plus listée. La dernière copie d'une ressource reste
    tant que sa sauvegarde est active : si les suivantes échouent, l'effacer à l'échéance
    détruirait la seule chose encore restaurable."""

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        quand = depuis_iso(travail.contexte["echeance"])
        self.echecs: list[str] = []
        async with rls.sans_org(ctx.session):
            await self._points(ctx, quand)
            await self._web(ctx, quand)
        if self.echecs:
            raise RuntimeError(f"Copies expirées non supprimées : {', '.join(self.echecs)}")

    async def _supprimer(self, ctx: Contexte, r: Ressource, cible: str, geste: Any) -> None:
        vue = contexte_pour(ctx, r.org_id or "")
        try:
            # Point de sauvegarde, pas `rollback` : il périmerait les lignes déjà lues.
            async with ctx.session.begin_nested():
                await geste(vue)
                await journaliser(
                    vue,
                    action="sauvegarde.copie.expiration",
                    cible_type=r.type,
                    cible_id=r.id,
                    cible=r.nom,
                    details={"origine": "planification", "copie": cible},
                    org_id=r.org_id,
                )
            await ctx.session.commit()
        except Exception as exc:  # noqa: BLE001 — une copie en échec ne prive pas les autres
            log.error("sauvegarde.expiration_echouee", cible=cible, exc_info=True)
            self.echecs.append(f"{r.nom} {cible} ({exc})")

    async def _points(self, ctx: Contexte, quand: datetime) -> None:
        plans = {r.id for r in await _lignes(ctx, service.depot.type, actives=False)}
        en_vol = set(await _en_vol(ctx, ("backup.restore",)))
        restaures = {
            r.donnees["pointId"]
            for r in await _lignes(ctx, service.restaurations.type, actives=False)
            if r.id in en_vol
        }
        groupes: dict[tuple[str, str], list[Ressource]] = defaultdict(list)
        for r in await _lignes(ctx, service.points.type, actives=False):
            groupes[r.donnees["planId"], r.donnees["resourceId"]].append(r)
        a_supprimer = []
        for (plan_id, _), lignes in groupes.items():
            reelles = [r for r in lignes if r.secrets]
            gardee = (
                max(reelles, key=lambda r: depuis_iso(r.donnees["date"])).id
                if reelles and plan_id in plans
                else None
            )
            a_supprimer += [
                (r, m.PointRestauration.model_validate(r.donnees))
                for r in lignes
                if r.id != gardee and r.id not in restaures
            ]
        for r, p in a_supprimer:
            if p.expiration <= quand and (p.immuableJusquau or quand) <= quand:
                await self._supprimer(
                    ctx,
                    r,
                    f"du {p.date:%Y-%m-%d %H:%M}",
                    lambda vue, p=p: service.supprimer_point(vue, p),
                )

    async def _web(self, ctx: Contexte, quand: datetime) -> None:
        from synelia.modules.web_backup import service as web

        en_vol = await _en_vol(ctx, ("web.backup.run", "web.backup.restore"))
        en_ligne = await _hebergements_en_ligne(ctx)
        for r in await _lignes(ctx, web.depot.type, actives=False):
            if r.id in en_vol:
                continue
            s, org_id = m.SauvegardeWeb.model_validate(r.donnees), r.org_id
            copiees = [e for e in s.executions if f"image_{e.id}" in (r.secrets or {})]
            protege = s.actif and s.hebergementId in en_ligne
            gardee = max(copiees, key=lambda e: e.ts).id if copiees and protege else None
            for e in s.executions:
                if (
                    e.id != gardee
                    and e.ts + timedelta(days=s.retentionJours) <= quand
                    and (e.immuableJusqua or quand) <= quand
                ):
                    await self._supprimer(
                        ctx,
                        r,
                        f"du {e.ts:%Y-%m-%d %H:%M}",
                        lambda vue, s=s, e=e, o=org_id: web.supprimer_execution(vue, s, e.id, o),
                    )
