"""Facturation : grand-livre (écritures), SLA, export, démo. Cycle et relances : `cycle.py`."""

from __future__ import annotations

import textwrap
from datetime import date, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from synelia_contract import modeles as m
from synelia_db.modeles import Organisation, Ressource, Travail, Utilisateur
from synelia_kernel import erreurs, pdf
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id

from synelia.demo import peupleur
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.audit.service import utc
from synelia.modules.facturation import metrologie
from synelia.travaux import Executeur, executeur


class Ecriture(BaseModel):
    """Une écriture du grand-livre. Montant toujours positif : le type donne le sens."""

    id: str
    orgId: str
    libelle: str
    type: str
    montant: int


class CycleFacturation(BaseModel):
    id: str
    periode: str
    lanceLe: datetime
    statut: str
    organisations: int
    facturesEmises: int | None = None
    montantTotal: int | None = None
    echecs: list[dict[str, str]] | None = None


# Part du prépayé qu'une facture a consommée.
DEDUCTION = "avance_deduite"

depot_ecriture = Depot("ecriture", Ecriture, champ_nom="libelle", libelle="Écriture")

depot_cycle = Depot(
    "cycle_facturation",
    CycleFacturation,
    plateforme=True,
    champ_nom="periode",
    libelle="Cycle de facturation",
)

# Offre plateforme (catalogue admin) : même dépôt que `admin_catalogue.router.depot_offre`
# (import différé impossible côté admin_catalogue → facturation, on redéclare la vue).
depot_offre = Depot("offre", m.Offre, plateforme=True, champ_nom="code", libelle="Offre")


def mois_precedent(periode: str) -> str:
    annee, mois = (int(x) for x in periode.split("-")[:2])
    return (date(annee, mois, 1) - timedelta(days=1)).strftime("%Y-%m")


async def solde_credit(ctx: Contexte) -> int:
    """Prépayé restant : les crédits moins ce que les factures en ont déduit."""
    # Un règlement de facture n'est pas une avance : les plus anciens portent pourtant le type
    # `credit`, seul leur libellé les distingue.
    reglement = ("Paiement facture ", "Paiement Paystack facture ")
    ecritures = await depot_ecriture.tous(ctx)
    credits = sum(
        e.montant for e in ecritures if e.type == "credit" and not e.libelle.startswith(reglement)
    )
    return credits - sum(e.montant for e in ecritures if e.type == DEDUCTION)


def net_a_payer(facture: m.Facture | dict[str, Any]) -> int:
    """Ce que le client doit encore : le total TTC moins l'avance déduite à l'émission."""
    if isinstance(facture, m.Facture):
        return facture.total - (facture.avanceDeduite or 0)
    return facture["total"] - (facture.get("avanceDeduite") or 0)


async def crediter(ctx: Contexte, org_id: str, libelle: str, montant: int) -> None:
    e = Ecriture(id=nouvel_id(), orgId=org_id, libelle=libelle, type="credit", montant=montant)
    r = Ressource(
        id=e.id, org_id=org_id, type="ecriture", nom=libelle, donnees=e.model_dump(mode="json")
    )
    ctx.session.add(r)
    await ctx.session.flush()


# Composant -> types de travaux (`Travail.cible_type`) qui le concernent. Sert à calculer
# un taux de réussite réel des opérations de l'organisation sur 30 jours, faute d'une source
# de mesure de disponibilité par composant : pas de nombre inventé, un vrai ratio succès/échec
# (ou l'engagement contractuel lui-même quand aucune opération n'a encore eu lieu).
_CIBLES_SLA: dict[str, tuple[str, ...]] = {
    "compute": ("vm", "espace", "k8s_cluster", "service_manage", "application"),
    "stockage": ("volume",),
    "reseau": ("load_balancer", "ip_flottante", "groupe_securite", "reseau", "dns_zone"),
}

_DISPO_CIBLE: dict[str, float] = {"compute": 99.9, "stockage": 99.9, "reseau": 99.9}


depot_credit_sla = Depot("credit_sla", m.CreditSla, libelle="Crédit SLA", champ_nom="composant")
CREDIT_SLA_FCFA = 5000


async def credits_sla(ctx: Contexte, depuis: datetime | None = None) -> list[m.CreditSla]:
    """Les crédits appliqués, le plus récent d'abord."""
    lignes = sorted(await depot_credit_sla.lignes(ctx), key=lambda r: r.cree_le, reverse=True)
    return [
        m.CreditSla.model_validate(r.donnees)
        for r in lignes
        if depuis is None or (utc(r.cree_le) or depuis) >= depuis
    ]


async def crediter_sla(ctx: Contexte, periode: str, engagement: dict[str, Any]) -> str:
    """Un crédit par composant et par fenêtre de mesure de 30 jours. L'identifiant dérive du
    mois : deux réclamations simultanées ne passent pas toutes les deux."""
    composant, jour = engagement["composant"], maintenant()
    deja = erreurs.conflit(
        "Un crédit a déjà été appliqué pour ce composant sur les 30 derniers jours.",
        code="sla_deja_credite",
    )
    if any(c.composant == composant for c in await credits_sla(ctx, jour - timedelta(days=30))):
        raise deja
    ref = str(uuid5(NAMESPACE_URL, f"synelia:sla:{ctx.org_id}:{composant}:{jour:%Y-%m}"))
    credit = m.CreditSla(
        periode=periode,
        composant=composant,
        dispoConstatee=engagement["constate"],
        engagement=engagement["dispo"],
        credit=CREDIT_SLA_FCFA,
        statut="applique",
    )
    try:
        await depot_credit_sla.creer(ctx, credit, id_=ref)
    except IntegrityError:
        await ctx.session.rollback()
        raise deja from None
    await crediter(ctx, ctx.org_id, f"Crédit SLA {composant} {periode}", CREDIT_SLA_FCFA)
    return ref


async def sla_engagements(ctx: Contexte) -> dict[str, Any]:
    depuis = maintenant() - timedelta(days=30)
    engagements: list[dict[str, Any]] = []
    for composant, cibles in _CIBLES_SLA.items():
        q = select(Travail.statut).where(
            Travail.org_id == ctx.org_id,
            Travail.cible_type.in_(cibles),
            Travail.started_at >= depuis,
            Travail.statut.in_(["done", "failed"]),
        )
        statuts = list((await ctx.session.execute(q)).scalars())
        dispo = _DISPO_CIBLE[composant]
        if statuts:
            constate = round(100 * (statuts.count("done") / len(statuts)), 2)
        else:
            # Aucune opération mesurée sur la période : pas d'incident constaté, donc
            # conformité à l'engagement plutôt qu'un chiffre fabriqué.
            constate = dispo
        engagements.append(
            {
                "composant": composant,
                "dispo": dispo,
                "constate": constate,
                "reponseCritique": 15,
                "resolutionCritique": 60,
            }
        )
    return {"engagements": engagements, "credits": await credits_sla(ctx)}


async def offre_souscrite(ctx: Contexte, org_id: str) -> m.Offre | None:
    """L'offre du catalogue à laquelle l'organisation est abonnée (`Organisation.tenant_plan`
    porte le `code` de l'offre), sinon `None` — pas d'abonnement, facture 100% à l'usage."""
    org = (
        await ctx.session.execute(select(Organisation).where(Organisation.id == org_id))
    ).scalar_one_or_none()
    if org is None or not org.tenant_plan:
        return None
    plan = org.tenant_plan.lower()
    return next((o for o in await depot_offre.tous(ctx) if o.code.lower() == plan), None)


async def revenu_mensuel(ctx: Contexte, org_id: str) -> tuple[int, int]:
    """(CA mensuel récurrent HT en FCFA, vCPU alloués) d'une organisation : abonnement + run-rate des ressources."""
    from synelia.modules.organisations.service import contexte_pour

    lignes = await metrologie.postes(contexte_pour(ctx, org_id))
    offre = await offre_souscrite(ctx, org_id)
    ca = sum(p["Calcul"] + p["Stockage"] + p["Réseau"] for p in lignes) + (
        offre.prix if offre else 0
    )
    return ca, int(sum(p["vcpu"] for p in lignes))


_STATUTS_PDF = {
    "brouillon": "Brouillon, sans valeur de facture",
    "emise": "À régler",
    "impayee": "Impayée",
    "payee": "Réglée",
    "annulee": "Annulée",
}


def _montant(n: int, devise: str) -> str:
    return f"{n:,} {'FCFA' if devise == 'XOF' else devise}".replace(",", " ")


async def pdf_facture(ctx: Contexte, facture_id: str) -> tuple[str, bytes]:
    """`(numéro, PDF)`. Le client est décrit tel qu'il est enregistré aujourd'hui."""
    r = await Depot("facture", m.Facture).ligne(ctx, facture_id)
    if r is None:
        raise erreurs.introuvable("Facture", facture_id)
    f = m.Facture.model_validate(r.donnees)
    org = await ctx.session.get(Organisation, f.orgId)
    # ponytail: ni adresse, ni RCCM, ni compte contribuable de l'émetteur : ils ne sont nulle part
    # dans la plateforme. Les ajouter ici quand ils y seront.
    lignes = [
        "Émetteur : Synelia Cloud",
        f"Client   : {org.nom} ({org.pays})" if org else "Client   : inconnu",
        *([f"N° de TVA du client : {org.tva}"] if org and org.tva else []),
        "",
        f"Période facturée : {f.periode}",
        f"Date d'émission  : {r.cree_le:%d/%m/%Y}",
        *([f"Échéance         : {f.echeance:%d/%m/%Y}"] if f.echeance else []),
        f"Statut           : {_STATUTS_PDF[f.statut]}",
        *([f"Moyen de paiement : {f.moyen.replace('_', ' ')}"] if f.moyen else []),
        "",
        f"{'Désignation':<46}{'Qté':>6}{'P.U. HT':>20}{'Total HT':>20}",
        "-" * 92,
    ]
    for x in f.lignes:
        debut, *suite = textwrap.wrap(x.libelle, 45) or [""]
        pu, total = _montant(x.pu, f.devise), _montant(x.total, f.devise)
        lignes += [f"{debut:<46}{x.quantite:>6g}{pu:>20}{total:>20}", *suite]
    taxe = f.total - f.sousTotal
    lignes += [
        "-" * 92,
        *(
            f"{libelle:>72}{_montant(v, f.devise):>20}"
            for libelle, v in (
                ("Total HT", f.sousTotal),
                (f"TVA {f.tvaPct:g} %", taxe),
                ("Total TTC", f.total),
                *(
                    (("Avance déduite", -f.avanceDeduite), ("Net à payer", net_a_payer(f)))
                    if f.avanceDeduite
                    else ()
                ),
            )
        ),
    ]
    return f.numero, pdf.document(f"Facture {f.numero}", lignes)


BUCKET_EXPORTS = "synelia-exports-facturation"


@executeur("facturation.export")
class ExecuteurFacturationExport(Executeur):
    """Avant ce correctif : aucun exécuteur n'était enregistré pour `facturation.export` —
    le travail se déclarait `done` sans qu'aucun fichier n'existe jamais, alors que
    `POST /consommation/export` promettait une URL de téléchargement (`GET
    /travaux/{id}/export`, ajouté avec ce correctif)."""

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        entree = travail.entree or {}
        periode = str(entree.get("periode") or "")
        format_ = str(entree.get("format") or "csv")
        conso = await metrologie.consommation(ctx, periode)
        jours = conso.get("jours") or []
        if format_ == "json":
            import json as _json

            contenu = _json.dumps(conso, default=str, ensure_ascii=False, indent=2).encode()
            content_type = "application/json"
            ext = "json"
        else:
            import csv
            import io

            buf = io.StringIO()
            entetes = ["date", "vcpuHeures", "ramGoHeures", "stockageToJour", "egressGo", "montant"]
            w = csv.DictWriter(buf, fieldnames=entetes, extrasaction="ignore")
            w.writeheader()
            for jour in jours:
                w.writerow(jour if isinstance(jour, dict) else jour.model_dump(mode="json"))
            contenu = buf.getvalue().encode()
            content_type = "text/csv"
            ext = "csv"
        import asyncio

        from synelia.modules.stockage.service import amont_objet

        cle = f"{ctx.org_id}/{periode}-{nouvel_id()[:8]}.{ext}"
        await asyncio.to_thread(
            amont_objet().deposer_objet, BUCKET_EXPORTS, cle, contenu, content_type
        )
        travail.contexte = {**travail.contexte, "export_bucket": BUCKET_EXPORTS, "export_cle": cle}


@peupleur
async def demo(session, org: Organisation, admin: Utilisateur) -> None:
    offres = [
        {
            "id": "offre-vm",
            "code": "vm-t2",
            "nom": "Machine virtuelle Standard",
            "categorie": "image_vm",
            "specs": "1 vCPU · 2 Go · 20 Go",
            "caracteristiques": [],
            "prix": 8000,
            "statut": "publiee",
            "souscriptionsActives": 0,
        },
    ]
    for o in offres:
        session.add(
            Ressource(
                id=o["id"], org_id=None, type="offre", nom=o["nom"], statut=o["statut"], donnees=o
            )
        )

    facture = {
        "id": "facture-demo",
        "orgId": org.id,
        "numero": "SYN-2026-000001",
        "periode": "2026-08",
        "lignes": [
            {
                "libelle": "Consommation Espace Pro",
                "ref": "2026-08",
                "quantite": 1,
                "pu": 45000,
                "total": 45000,
            }
        ],
        "sousTotal": 45000,
        "tvaPct": 18,
        "total": 53100,
        "devise": "XOF",
        "statut": "emise",
        "pdfUrl": "/v1/facturation/factures/facture-demo/pdf",
        "echeance": "2026-09-15",
    }
    session.add(
        Ressource(
            id=facture["id"],
            org_id=org.id,
            type="facture",
            nom=facture["numero"],
            statut=facture["statut"],
            donnees=facture,
        )
    )
