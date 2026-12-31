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
from synelia_contract import modeles as m
from synelia_db import rls
from synelia_db.modeles import Membership, Organisation, Ressource, Travail, Utilisateur
from synelia_db.session import CLE_VERROU_FACTURATION
from synelia_kernel import argent, courriel
from synelia_kernel.dates import depuis_iso, maintenant
from synelia_kernel.journal import journal

from synelia import push
from synelia.audit import journaliser
from synelia.deps.contexte import Contexte
from synelia.modules.facturation import metrologie
from synelia.modules.facturation.service import (
    CycleFacturation,
    depot_cycle,
    mois_precedent,
    offre_souscrite,
)
from synelia.travaux import Executeur, executeur

log = journal("facturation")

DELAI_PAIEMENT = timedelta(days=10)
# Par jours de retard. Aucun niveau ne suspend quoi que ce soit, et l'avis avant suspension ne part
# que de la main d'un humain.
NIVEAUX_RELANCE = {1: "rappel", 7: "rappel", 15: "mise_en_demeure"}
PALIERS_RELANCE = tuple(NIVEAUX_RELANCE)
# Objet du courriel et ce qu'il ajoute, par niveau.
RELANCES: dict[str, tuple[str, list[str]]] = {
    "rappel": ("Rappel", []),
    "mise_en_demeure": ("Mise en demeure", ["Merci de la régler sans délai."]),
    "suspension": (
        "Avis avant suspension",
        ["Sans règlement, vos services peuvent être suspendus."],
    ),
}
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

    # Vu depuis une autre organisation : la consommation doit être celle de `org`.
    cons = await metrologie.consommation(
        contexte_pour(ctx, org.id), periode, depuis=org.cree_le.date()
    )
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
    sous_total = sum(ligne["total"] for ligne in lignes)
    facture_id = _uuid(f"facture:{org.id}:{periode}")
    return {
        "id": facture_id,
        "orgId": org.id,
        "periode": periode,
        "lignes": lignes,
        "sousTotal": sous_total,
        "tvaPct": float(argent.TVA_CI_PCT),
        "total": argent.ttc(sous_total),
        "devise": "XOF",
        "statut": "emise",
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
    """Ce que le cycle `periode` laisse de côté, relevé sans prix : trafic, paliers de bases."""
    from synelia.modules.organisations.service import contexte_pour

    res = []
    for org in await _organisations(ctx, periode):
        cons = await metrologie.consommation(contexte_pour(ctx, org.id), mois_precedent(periode))
        if any(cons["nonFacture"].values()):
            res.append((org, cons["nonFacture"]))
    return res


async def _emettre(ctx: Contexte, org: Organisation, mois: str) -> dict[str, Any] | None:
    """Émet la facture du mois, ou `None` si elle existe déjà ou s'il n'y a rien à facturer."""
    await _verrouiller(ctx)
    if org.id in await _factures_du_mois(ctx, mois):
        return None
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
            statut="emise",
            donnees=facture,
        )
    )
    return facture


async def _prevenir(
    ctx: Contexte, org_id: str, facture: dict[str, Any], sujet: str, corps: str
) -> None:
    """Courriel aux org_admin et push : une panne d'envoi ne défait jamais une facture émise."""
    await push.notifier(
        ctx.session,
        sujet,
        corps,
        {"factureId": facture["id"], "lien": "/app/facturation"},
        org_id=org_id,
        action="invoice.view",
    )
    q = (
        select(Utilisateur.email, Utilisateur.nom)
        .join(Membership, Membership.utilisateur_id == Utilisateur.id)
        .where(Membership.org_id == org_id, Membership.role == "org_admin")
        .distinct()
    )
    for email, nom in (await ctx.session.execute(q)).all():
        try:
            await courriel.envoyer(
                email,
                f"{sujet} — Synelia Cloud",
                f"Bonjour {nom},",
                [corps],
                bouton_texte="Voir la facture",
                bouton_url=f"{ctx.reglages.url_frontend}/app/facturation/factures/{facture['id']}",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("facturation.courriel_echoue", facture=facture["id"], erreur=str(exc))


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
                    f"Votre facture {facture['numero']} pour la période {mois} est disponible, "
                    f"d'un montant de {facture['total']} {facture['devise']}. "
                    f"Échéance : {facture['echeance']}.",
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


async def envoyer_relance(ctx: Contexte, f: m.Facture, niveau: str) -> tuple[int, bool]:
    """`(membres à joindre, quelqu'un a été joint)`, par courriel ou sur un appareil."""
    from synelia.modules.admin import service as admin_service

    objet, suite = RELANCES[niveau]
    sujet = f"{objet} : facture {f.numero}"
    texte = (
        f"Votre facture {f.numero} de {f.total} {f.devise}, "
        f"à échéance le {f.echeance}, reste à régler."
    )
    membres = await admin_service.membres_a_prevenir(ctx, f.orgId, ["org_admin", "billing_manager"])
    joints = await admin_service.envoyer_courriels(
        membres,
        f"{sujet} — Synelia Cloud",
        [texte, *suite],
        bouton_texte="Voir la facture",
        bouton_url=f"{ctx.reglages.url_frontend}/app/facturation/factures/{f.id}",
    )
    appareils = await push.jetons(ctx.session, org_id=f.orgId, action="invoice.view")
    push.envoyer(appareils, sujet, texte, {"factureId": f.id, "lien": "/app/facturation"})
    return len(membres), bool(joints or appareils)


def ligne_relance(id_: str, f: m.Facture, donnees: dict[str, Any]) -> Ressource:
    """Ce qui fait compter une relance (`organisations.service.impayes`)."""
    return Ressource(
        id=id_,
        org_id=f.orgId,
        type="relance_facture",
        nom=f.numero,
        parent_id=f.id,
        donnees={"factureId": f.id, **donnees},
    )


async def _echues(ctx: Contexte, jour: date) -> list[tuple[Ressource, int]]:
    """Les factures à régler dont l'échéance est passée, et leur retard en jours."""
    q = select(Ressource).where(Ressource.type == "facture", Ressource.supprime_le.is_(None))
    res = []
    for r in (await ctx.session.execute(q)).scalars().all():
        f = r.donnees
        if f.get("statut") not in ("emise", "impayee") or not f.get("echeance") or f["total"] <= 0:
            continue
        retard = (jour - date.fromisoformat(f["echeance"][:10])).days
        if retard > 0:
            res.append((r, retard))
    return res


async def relances_dues(ctx: Contexte, jour: date) -> list[tuple[dict[str, Any], int]]:
    """Factures échues à relancer ce jour-là, avec leur palier. Pas celles relancées depuis ce
    palier, à la main compris, ni celles dont le recouvrement a fixé la suite à plus tard."""
    q = (
        select(Ressource)
        .where(
            Ressource.type.in_(("relance_facture", "action_recouvrement")),
            Ressource.supprime_le.is_(None),
        )
        .order_by(Ressource.cree_le)
    )
    relancee: dict[str, str] = {}
    reportee: dict[str, str] = {}
    for x in (await ctx.session.execute(q)).scalars().all():
        cle = x.parent_id or ""
        if x.type == "relance_facture":
            relancee[cle] = max(relancee.get(cle, ""), x.donnees["date"])
        else:  # la dernière action l'emporte, même sans date
            reportee[cle] = x.donnees.get("prochaineRelance") or ""
    dues = []
    for r, retard in await _echues(ctx, jour):
        palier = next((p for p in PALIERS_RELANCE if p <= retard < p + FENETRE_RELANCE), None)
        if palier is None or reportee.get(r.id, "") > jour.isoformat():
            continue
        if relancee.get(r.id, "") < (jour - timedelta(days=retard - palier)).isoformat():
            dues.append((r.donnees, palier))
    return dues


@executeur("facturation.relances")
class ExecuteurRelances(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        jour = depuis_iso(travail.contexte["echeance"]).date()
        async with rls.sans_org(ctx.session):
            await _verrouiller(ctx)
            for r, _ in await _echues(ctx, jour):
                if r.donnees["statut"] == "emise":
                    r.statut, r.donnees = "impayee", {**r.donnees, "statut": "impayee"}
            dues = [
                (m.Facture.model_validate(f), palier)
                for f, palier in await relances_dues(ctx, jour)
            ]
            lignes = []
            for f, palier in dues:
                donnees = {
                    "palier": palier,
                    "niveau": NIVEAUX_RELANCE[palier],
                    "date": jour.isoformat(),
                }
                lignes.append(
                    ligne_relance(_uuid(f"relance:{f.id}:{f.echeance}:{palier}"), f, donnees)
                )
            ctx.session.add_all(lignes)
            await ctx.session.commit()
            # Écrite avant l'envoi pour ne jamais partir deux fois, retirée s'il n'a joint
            # personne : elle ne compte pas, et le passage du lendemain la retente.
            parties, injoignables = [], 0
            for (f, palier), ligne in zip(dues, lignes, strict=True):
                membres, joint = await envoyer_relance(ctx, f, NIVEAUX_RELANCE[palier])
                if joint:
                    parties.append(f.id)
                else:
                    injoignables += bool(membres)
                    await ctx.session.delete(ligne)
                    await ctx.session.commit()
            if parties:
                await journaliser(
                    ctx,
                    action="facturation.relances",
                    cible_type="facturation",
                    cible_id="impayes",
                    details={"factures": parties, "origine": "planification"},
                )
                await ctx.session.commit()
        if injoignables:
            raise RuntimeError(f"{injoignables} relance(s) non parties : vérifiez le compte SMTP")
