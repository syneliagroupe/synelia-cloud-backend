"""Cycle mensuel et relances : tout ce qui écrit aux clients sans qu'un humain clique.

Rejouable sans risque. L'identifiant d'une facture se déduit de l'organisation et du mois, celui
d'une relance de la facture et du palier : la clé primaire refuse le doublon, même entre deux
workers. Un message ne part qu'après le commit de sa ligne : au pire il se perd, il ne part
jamais deux fois."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import func, select, text
from synelia_db import rls
from synelia_db.modeles import Organisation, Ressource, Travail
from synelia_db.session import CLE_VERROU_FACTURATION
from synelia_kernel import argent, courriel
from synelia_kernel.dates import depuis_iso, maintenant
from synelia_kernel.journal import journal

from synelia import push
from synelia.audit import journaliser
from synelia.deps.contexte import Contexte
from synelia.modules.facturation import achats, metrologie
from synelia.modules.facturation.service import (
    CycleFacturation,
    depot_cycle,
    mois_precedent,
    net_a_payer,
    offre_souscrite,
    solde_credit,
)
from synelia.travaux import Executeur, executeur

log = journal("facturation")

DELAI_PAIEMENT = timedelta(days=10)
PALIERS_RELANCE = (1, 7, 15)  # jours de retard
# Un palier manqué se rattrape pendant trois jours, pas au-delà : une vieille facture ne reçoit
# pas de relance automatique le jour où l'horloge démarre.
FENETRE_RELANCE = 3


def _uuid(cle: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"synelia:{cle}"))


async def _verrouiller(ctx: Contexte) -> None:
    """Un seul émetteur à la fois jusqu'au prochain commit : ni doublon, ni numéro en double."""
    if ctx.reglages.est_postgres:
        await ctx.session.execute(
            text("SELECT pg_advisory_xact_lock(:k)"), {"k": CLE_VERROU_FACTURATION}
        )


async def prochain_numero(ctx: Contexte, annee: int) -> str:
    """`SYN-{année}-{n:06d}`, séquentiel par année. Suppose le verrou de facturation tenu."""
    prefixe = f"SYN-{annee}-"
    q = select(func.max(Ressource.nom)).where(
        Ressource.type == "facture", Ressource.nom.like(f"{prefixe}%")
    )
    dernier = (await ctx.session.execute(q)).scalar_one()
    return f"{prefixe}{int(dernier.removeprefix(prefixe)) + 1 if dernier else 1:06d}"


async def construire_facture(ctx: Contexte, org: Organisation, periode: str) -> dict[str, Any]:
    """La facture du mois `periode`, sans numéro ni écriture en base."""
    from synelia.modules.organisations.service import contexte_pour  # évite un cycle d'imports

    # Vu depuis une autre organisation : la consommation et le prépayé doivent être ceux de `org`.
    ctx_org = contexte_pour(ctx, org.id)
    cons = await metrologie.consommation(ctx_org, periode, depuis=org.cree_le.date())
    offre = await offre_souscrite(ctx, org.id)
    lignes = []
    if offre is not None:
        lignes.append(
            {
                "libelle": f"Abonnement {offre.nom} ({periode})",
                "ref": offre.code,
                "quantite": 1,
                "pu": offre.prix,
                "total": offre.prix,
            }
        )
    # Même découpage par famille que la ventilation du portail.
    parts = {f: sum(p[f] for p in cons["postes"]) for f in metrologie.FAMILLES}
    base = sum(parts.values())
    montants = {f: round(cons["total"] * v / base) if base else 0 for f, v in parts.items()}
    montants["Calcul"] += cons["total"] - sum(montants.values())
    lignes += [
        {
            "libelle": f"{famille} — consommation {periode}",
            "ref": periode,
            "quantite": 1,
            "pu": montant,
            "total": montant,
        }
        for famille, montant in montants.items()
        if montant
    ]
    lignes += await achats.lignes(ctx_org, periode)
    sous_total = sum(ligne["total"] for ligne in lignes)
    total = argent.ttc(sous_total)
    # Déduite du TTC et non du HT : la TVA reste due sur tout ce qui est facturé.
    deduite = max(0, min(total, await solde_credit(ctx_org)))
    facture_id = _uuid(f"facture:{org.id}:{periode}")
    return {
        "id": facture_id,
        "orgId": org.id,
        "periode": periode,
        "lignes": lignes,
        "sousTotal": sous_total,
        "tvaPct": float(argent.TVA_CI_PCT),
        "total": total,
        **({"avanceDeduite": deduite} if deduite else {}),
        "devise": "XOF",
        # Couverte par l'avance : rien à payer, donc ni échéance manquée ni relance.
        **({"statut": "payee", "moyen": "prepaye"} if deduite == total else {"statut": "emise"}),
        "pdfUrl": f"/v1/facturation/factures/{facture_id}/pdf",
        "echeance": (maintenant().date() + DELAI_PAIEMENT).isoformat(),
    }


async def _factures_du_mois(ctx: Contexte, mois: str) -> dict[str, dict[str, Any]]:
    """Factures existantes du mois par organisation, annulées et supprimées comprises : refacturer
    après une annulation est une décision humaine."""
    q = select(Ressource.org_id, Ressource.donnees).where(Ressource.type == "facture")
    return {o: d for o, d in (await ctx.session.execute(q)).all() if d.get("periode") == mois}


async def _organisations(
    ctx: Contexte, periode: str, org_ids: Sequence[str] | None = None
) -> Sequence[Organisation]:
    """Organisations actives qui existaient avant la fin du mois facturé."""
    annee, mois = (int(x) for x in periode.split("-")[:2])
    q = select(Organisation).where(
        Organisation.statut == "active",
        Organisation.cree_le < datetime(annee, mois, 1, tzinfo=UTC),
    )
    if org_ids:
        q = q.where(Organisation.id.in_(org_ids))
    return (await ctx.session.execute(q.order_by(Organisation.cree_le))).scalars().all()


async def a_emettre(ctx: Contexte, periode: str) -> list[tuple[Organisation, dict[str, Any]]]:
    """Aperçu du cycle `periode` : les factures qu'il émettrait, sans rien écrire."""
    mois = mois_precedent(periode)
    deja = await _factures_du_mois(ctx, mois)
    res = []
    for org in await _organisations(ctx, periode):
        if org.id not in deja:
            facture = await construire_facture(ctx, org, mois)
            if facture["total"] > 0:
                res.append((org, facture))
    return res


async def non_facture(ctx: Contexte, periode: str) -> list[tuple[Organisation, dict[str, Any]]]:
    """Ce que le cycle `periode` laisse de côté, relevé mais sans prix : le trafic."""
    from synelia.modules.organisations.service import contexte_pour

    res = []
    for org in await _organisations(ctx, periode):
        cons = await metrologie.consommation(contexte_pour(ctx, org.id), mois_precedent(periode))
        if any(cons["nonFacture"].values()):
            res.append((org, cons["nonFacture"]))
    return res


async def _emettre(ctx: Contexte, org: Organisation, mois: str) -> dict[str, Any] | None:
    """Émet la facture du mois, ou `None` si elle existe déjà ou s'il n'y a rien à facturer."""
    from synelia.modules.facturation import avance  # évite un cycle d'imports

    await _verrouiller(ctx)
    if org.id in await _factures_du_mois(ctx, mois):
        return None
    await avance.verrouiller(ctx, org.id)
    facture = await construire_facture(ctx, org, mois)
    if facture["total"] <= 0:
        return None
    facture["numero"] = await prochain_numero(ctx, int(mois[:4]))
    ctx.session.add(
        Ressource(
            id=facture["id"],
            org_id=org.id,
            type="facture",
            nom=facture["numero"],
            statut=facture["statut"],
            donnees=facture,
        )
    )
    if facture.get("avanceDeduite"):
        await avance.deduire(ctx, facture)
    return facture


def _annonce(facture: dict[str, Any]) -> str:
    """Le corps du message d'émission : ce qui est dû, avance comprise."""
    debut = (
        f"Votre facture {facture['numero']} pour la période {facture['periode']} est disponible, "
        f"d'un montant de {facture['total']} {facture['devise']}. "
    )
    if deduite := facture.get("avanceDeduite"):
        debut += f"Avance déduite : {deduite} {facture['devise']}. "
    if not net_a_payer(facture):
        return debut + "Vous n'avez rien à payer."
    if deduite:
        debut += f"Net à payer : {net_a_payer(facture)} {facture['devise']}. "
    return debut + f"Échéance : {facture['echeance']}."


async def _prevenir(
    ctx: Contexte, org_id: str, facture: dict[str, Any], sujet: str, corps: str
) -> None:
    """Courriel aux administrateurs et responsables facturation, et push : une panne d'envoi ne
    défait jamais une facture émise."""
    from synelia.modules.admin import service as admin_service

    await push.notifier(
        ctx.session,
        sujet,
        corps,
        {"factureId": facture["id"], "lien": "/app/facturation"},
        org_id=org_id,
        action="invoice.view",
    )
    membres = await admin_service.membres_a_prevenir(ctx, org_id, ["org_admin", "billing_manager"])
    await admin_service.envoyer_courriels(
        membres,
        f"{sujet} — Synelia Cloud",
        [corps],
        bouton_texte="Voir la facture",
        bouton_url=f"{ctx.reglages.url_frontend}/app/facturation/factures/{facture['id']}",
    )


@executeur("facturation.cycle")
class ExecuteurCycleFacturation(Executeur):
    """Le cycle de `periode` facture le mois précédent (cycle 2027-01 : décembre 2026)."""

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        periode = str(travail.contexte.get("periode") or "")
        if not periode:
            return
        # Lancé depuis `/admin`, le travail est scellé sur l'organisation de l'administrateur.
        async with rls.sans_org(ctx.session):
            await self._facturer(ctx, periode, travail.contexte.get("org_ids"))

    async def _facturer(self, ctx: Contexte, periode: str, org_ids: list[str] | None) -> None:
        mois = mois_precedent(periode)
        await _verrouiller(ctx)
        if await depot_cycle.trouver(ctx, periode) is None:
            cycle = CycleFacturation(
                id=periode,
                periode=periode,
                lanceLe=maintenant(),
                statut="en_cours",
                organisations=0,
            )
            await depot_cycle.creer(ctx, cycle, id_=periode)
            await journaliser(
                ctx,
                action="facturation.cycle.lancement",
                cible_type="cycle_facturation",
                cible_id=periode,
            )
        await ctx.session.commit()

        orgs = await _organisations(ctx, periode, org_ids)
        echecs: list[dict[str, str]] = []
        for org in orgs:
            try:
                async with ctx.session.begin_nested():
                    facture = await _emettre(ctx, org, mois)
                await ctx.session.commit()
            except Exception as exc:  # noqa: BLE001 — une organisation en échec ne bloque pas le cycle
                log.error("facturation.organisation_echouee", org=org.id, exc_info=True)
                echecs.append({"orgId": org.id, "erreur": str(exc)})
                await ctx.session.commit()
                continue
            if facture:
                await _prevenir(
                    ctx,
                    org.id,
                    facture,
                    f"Facture {facture['numero']} émise",
                    _annonce(facture),
                )

        # Totaux du mois entier, pas de cette passe : rejouer le cycle ne les remet pas à zéro.
        factures = await _factures_du_mois(ctx, mois)
        await depot_cycle.modifier(
            ctx,
            periode,
            {
                "statut": "partiel" if echecs else "termine",
                "organisations": len(orgs),
                "facturesEmises": len(factures),
                "montantTotal": sum(int(f["total"]) for f in factures.values()),
                "echecs": echecs,
            },
        )
        await ctx.session.commit()
        if echecs:
            # Le travail finit en échec, donc rejouable : seules les factures manquantes partiront.
            raise RuntimeError(f"{len(echecs)} organisation(s) non facturée(s) sur {len(orgs)}")


async def relances_dues(ctx: Contexte, jour: date) -> list[tuple[dict[str, Any], int]]:
    """Factures échues à relancer ce jour-là, avec leur palier, moins celles déjà relancées."""
    q = select(Ressource).where(Ressource.type == "facture", Ressource.supprime_le.is_(None))
    dues = []
    for r in (await ctx.session.execute(q)).scalars().all():
        f = r.donnees
        if f.get("statut") not in ("emise", "impayee") or not f.get("echeance") or f["total"] <= 0:
            continue
        retard = (jour - date.fromisoformat(f["echeance"][:10])).days
        palier = next((p for p in PALIERS_RELANCE if p <= retard < p + FENETRE_RELANCE), None)
        if palier and await ctx.session.get(Ressource, _uuid(f"relance:{r.id}:{palier}")) is None:
            dues.append((f, palier))
    return dues


async def _marquer_impayees(ctx: Contexte, jour: date) -> None:
    """Passe en `impayee` les factures échues. Le verrou relit le statut : une facture réglée
    entre-temps ne redevient pas due."""
    q = (
        select(Ressource)
        .where(
            Ressource.type == "facture",
            Ressource.supprime_le.is_(None),
            Ressource.donnees["statut"].as_string() == "emise",
            Ressource.donnees["echeance"].as_string() < jour.isoformat(),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for r in (await ctx.session.execute(q)).scalars().all():
        if r.donnees["total"] > 0:
            r.statut = "impayee"
            r.donnees = {**r.donnees, "statut": "impayee"}


@executeur("facturation.relances")
class ExecuteurRelances(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        jour = depuis_iso(travail.contexte["echeance"]).date()
        async with rls.sans_org(ctx.session):
            await _marquer_impayees(ctx, jour)
            await ctx.session.commit()
            await _verrouiller(ctx)
            dues = await relances_dues(ctx, jour)
            if dues and not courriel.configure():
                # Avant toute écriture : une relance notée sans être partie ne repartirait jamais.
                raise RuntimeError(f"{len(dues)} relance(s) en attente : aucun compte SMTP.")
            for f, palier in dues:
                ctx.session.add(
                    Ressource(
                        id=_uuid(f"relance:{f['id']}:{palier}"),
                        org_id=f["orgId"],
                        type="relance_facture",
                        nom=f["numero"],
                        parent_id=f["id"],
                        donnees={"factureId": f["id"], "palier": palier, "date": jour.isoformat()},
                    )
                )
            if dues:
                await journaliser(
                    ctx,
                    action="facturation.relances",
                    cible_type="facturation",
                    cible_id="impayes",
                    details={"factures": [f["id"] for f, _ in dues], "origine": "planification"},
                )
            await ctx.session.commit()
            for f, _palier in dues:
                await _prevenir(
                    ctx,
                    f["orgId"],
                    f,
                    f"Rappel : facture {f['numero']}",
                    f"Votre facture {f['numero']} de {net_a_payer(f)} {f['devise']} est arrivée à "
                    f"échéance le {f['echeance'][:10]} et reste à régler.",
                )
