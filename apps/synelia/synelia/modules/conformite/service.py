"""Conformité : anomalies (tableau de bord), attestations, rapports (audit).

Un document ne dit que ce que la plateforme a enregistré, à la date où il est émis : pas de
certification, pas de verdict de conformité, pas de signature. Ce qui n'est pas prouvable
s'affiche indisponible avec sa raison."""

from __future__ import annotations

import hashlib
from typing import Any

from synelia_contract import modeles as m
from synelia_db.modeles import Organisation, Ressource, Travail
from synelia_kernel import erreurs, pdf
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id

from synelia import fichiers
from synelia.cibles import cible_espace, depot_backend, socle_de_l_espace
from synelia.demo import peupleur
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.admin.service import amacer_backends
from synelia.modules.espaces.service import depot as depot_espaces
from synelia.modules.sauvegarde.service import depot as depot_plans
from synelia.modules.sauvegarde.service import points
from synelia.travaux import Executeur, executeur

anomalies = Depot(
    "anomalie", m.Anomalie, libelle="Anomalie", champs_recherche=("titre", "constat", "consequence")
)
attestations = Depot(
    "attestation",
    m.Attestation,
    libelle="Attestation",
    champ_nom="type",
    champs_recherche=("titre", "type"),
)
rapports = Depot(
    "rapport_conformite",
    m.ConformiteRapportsGetResponseItem,
    libelle="Rapport de conformité",
    champs_recherche=("titre", "referentiel"),
)

ETAPES_AUDIT = [
    {"nom": "Collecter les preuves", "dureeS": 10},
    {"nom": "Rédiger le document", "dureeS": 20},
    {"nom": "Déposer le document", "dureeS": 5},
]

BUCKET = "synelia-conformite"
REFERENTIEL_321 = "3-2-1"
_SITES = {"ABJ": "Abidjan", "GBM": "Grand-Bassam"}

# type → (titre, description)
CATALOGUE: dict[str, tuple[str, str]] = {
    "hebergement": (
        "Attestation d'hébergement",
        "Vos Espaces Cloud actifs et le site du socle qui les porte.",
    ),
    "sauvegarde": (
        "Relevé des points de restauration",
        "Les points de restauration enregistrés et non expirés.",
    ),
    "conformite_321": (
        "Attestation de conformité 3-2-1",
        "Trois copies, deux supports, une hors site.",
    ),
}


def adresse(ctx: Contexte, chemin: str) -> str:
    return f"{ctx.reglages.url_publique}{ctx.reglages.prefixe_api}{chemin}/document"


def _cle(org_id: str, id_: str) -> str:
    return f"{org_id}/{id_}.pdf"


async def lire_document(ctx: Contexte, id_: str) -> bytes:
    contenu = await fichiers.lire(BUCKET, _cle(ctx.org_id, id_))
    if contenu is None:
        raise erreurs.introuvable("Document", id_)
    return contenu


async def _entete(ctx: Contexte) -> list[str]:
    org = await ctx.session.get(Organisation, ctx.org_id)
    lignes = [
        f"Organisation : {org.nom if org else ctx.org_id}",
        f"État constaté le : {maintenant():%d/%m/%Y à %H:%M} UTC",
        "",
    ]
    espaces = await depot_espaces.tous(ctx)
    cibles = [await cible_espace(ctx, e.id) for e in espaces] or [await cible_espace(ctx, None)]
    if any(c.type == "simule" for c in cibles):
        lignes += [
            "ENVIRONNEMENT DE DÉMONSTRATION : l'infrastructure décrite ici est simulée. Ce "
            "document n'a aucune valeur.",
            "",
        ]
    return lignes


_PORTEE = [
    "",
    "Ce document reprend les enregistrements de la plateforme Synelia Cloud à la date indiquée. "
    "Il ne vaut ni certification, ni audit par un tiers, ni engagement pour l'avenir, et ne "
    "porte pas de signature électronique.",
]


async def _espaces_heberges(ctx: Contexte) -> list[str]:
    lignes = []
    if not await depot_backend.compter(ctx):
        await amacer_backends(ctx)  # base neuve : les socles ne sont inscrits qu'à la demande
    for e in await depot_espaces.tous(ctx, filtre=lambda e: e.statut == "active"):
        # Le site du socle, pas celui demandé à la création de l'Espace.
        socle = await depot_backend.trouver(ctx, (await socle_de_l_espace(ctx, e)).backendId or "")
        if socle is not None:
            lignes.append(
                f"- {e.code} : {_SITES[socle.site]}, socle {socle.type}, "
                f"créé le {e.createdAt:%d/%m/%Y}"
            )
    return sorted(lignes)


async def _points_reels(ctx: Contexte) -> list[m.PointRestauration]:
    """Les points qui portent une référence chez le socle : sans elle, rien ne dit qu'une copie
    existe."""
    return [
        m.PointRestauration.model_validate(r.donnees)
        for r in await points.lignes(ctx)
        if {"image_id", "snapshot_ids"} & set(r.secrets or {})
    ]


def _ligne_point(p: m.PointRestauration) -> str:
    controle = "présence contrôlée" if p.verifie else "présence non contrôlée"
    return f"- {p.resourceNom} : {p.date:%d/%m/%Y %H:%M} UTC, {controle}"


async def _constat(ctx: Contexte, type_: str) -> tuple[list[str], str | None]:
    """(lignes du document, ce qui manque pour l'émettre)."""
    if type_ == "hebergement":
        lignes = await _espaces_heberges(ctx)
        return (
            ["Espaces Cloud actifs et site du socle qui les porte :", *lignes],
            None if lignes else "Aucun Espace Cloud actif.",
        )
    if type_ == "sauvegarde":
        valides = [p for p in await _points_reels(ctx) if p.expiration > maintenant()]
        return (
            [
                "Points de restauration enregistrés et non expirés :",
                *(_ligne_point(p) for p in valides),
                "",
                "« Présence contrôlée » : la copie a été retrouvée sur le socle lors d'une "
                "vérification. Ce n'est pas un test de restauration.",
            ],
            None if valides else "Aucun point de restauration enregistré et non expiré.",
        )
    return [], (
        "La plateforme n'enregistre pas encore la preuve qu'une copie existe hors site : la "
        "règle 3-2-1 ne peut pas être attestée."
    )


async def _vue_attestation(ctx: Contexte, type_: str) -> m.Attestation:
    titre, description = CATALOGUE[type_]
    _, manque = await _constat(ctx, type_)
    vue = m.Attestation(
        id=type_,
        type=type_,  # type: ignore[arg-type]
        titre=titre,
        description=description,
        disponible=manque is None,
        motifIndisponible=manque,
    )
    emise = await attestations.par_nom(ctx, type_)
    # Sans adresse, la ligne date d'avant : « disponible » sans qu'un document ait existé.
    if emise is not None and emise.url:
        vue.periode, vue.genereLe = emise.periode, emise.genereLe
        vue.url, vue.empreinte = emise.url, emise.empreinte
    return vue


async def lister_attestations(ctx: Contexte) -> list[m.Attestation]:
    return [await _vue_attestation(ctx, t) for t in CATALOGUE]


async def obtenir_attestation(ctx: Contexte, type_: str) -> m.Attestation:
    if type_ not in CATALOGUE:
        raise erreurs.introuvable("Attestation", type_)
    return await _vue_attestation(ctx, type_)


async def lister_rapports(ctx: Contexte, referentiel: str | None) -> list[Any]:
    lignes = await rapports.tous(
        ctx, filtre=lambda r: not referentiel or r.referentiel == referentiel
    )
    for r in lignes:
        # Les rapports d'avant pointent une adresse qui n'a jamais existé.
        if r.url and not r.url.endswith("/document"):
            r.url = None
    return lignes


def _corriger_anomalie(anomalie: m.Anomalie, corps: m.DecisionAnomalie) -> dict[str, Any]:
    if corps.decision == "appliquer":
        return {"statut": "corrigee", "ignoreeJusquau": None}
    if corps.decision == "ignorer":
        return {"statut": "ignoree", "ignoreeJusquau": corps.jusquau}
    return {"statut": "ouverte", "ignoreeJusquau": None}


@executeur("conformite.correctif")
class ExecuteurCorrectif(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        anomalie_id = travail.cible_id or ""
        changements = dict(travail.contexte.get("changements") or {})
        await anomalies.modifier(ctx, anomalie_id, changements)


@executeur("attestation.generate")
class ExecuteurAttestation(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        type_ = travail.cible_id or ""
        titre, description = CATALOGUE[type_]
        lignes, manque = await _constat(ctx, type_)
        if manque:
            raise erreurs.conflit(manque, code="attestation_indisponible")
        emise_le = maintenant()
        periode = f"{emise_le:%Y-%m}"
        entete = await _entete(ctx)
        if travail.entree.get("destinataire"):
            entete.insert(1, f"À l'attention de : {str(travail.entree['destinataire'])[:200]}")
        demandee = travail.entree.get("periode")
        if demandee and demandee != periode:
            lignes += [
                "",
                f"Période demandée : {str(demandee)[:40]}. La plateforme n'atteste que l'état à "
                "la date d'émission.",
            ]
        contenu = pdf.document(titre, [*entete, *lignes, *_PORTEE])
        await fichiers.deposer(BUCKET, _cle(ctx.org_id, type_), contenu, "application/pdf")
        existante = await attestations.par_nom(ctx, type_)
        attestation = m.Attestation(
            id=existante.id if existante else nouvel_id(),
            type=type_,  # type: ignore[arg-type]
            titre=titre,
            description=description,
            periode=periode,
            genereLe=emise_le,
            url=adresse(ctx, f"/attestations/{type_}"),
            empreinte=hashlib.sha256(contenu).hexdigest(),
            disponible=True,
        )
        if existante:
            await attestations.remplacer(ctx, existante.id, attestation)
        else:
            await attestations.creer(ctx, attestation)


async def _lignes_321(ctx: Contexte, periode: str, perimetre: list[str]) -> list[str]:
    plans = await depot_plans.tous(
        ctx, filtre=lambda p: not perimetre or p.scope.valeur in perimetre
    )
    reels = [p for p in await _points_reels(ctx) if f"{p.date:%Y-%m}".startswith(periode)]
    lignes: list[str] = []
    for plan in sorted(plans, key=lambda p: p.nom):
        pts = sorted((p for p in reels if p.planId == plan.id), key=lambda p: p.date)
        lignes += [
            f"Plan « {plan.nom} » ({plan.scope.type} : {plan.scope.valeur})",
            f"  Destinations déclarées : {', '.join(d.type for d in plan.destinations) or '-'}",
            f"  Points de restauration enregistrés : {len(pts)}, "
            f"dont présence contrôlée : {sum(p.verifie for p in pts)}",
            f"  Dernier point : {f'{pts[-1].date:%d/%m/%Y %H:%M} UTC' if pts else 'aucun'}",
            "",
        ]
    lignes += [
        f"Aucun plan ne vise : {v}" for v in perimetre if v not in {p.scope.valeur for p in plans}
    ]
    return lignes or ["Aucun plan de sauvegarde.", ""]


@executeur("conformite.rapport")
class ExecuteurRapport(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        id_ = travail.cible_id or nouvel_id()
        referentiel, periode = travail.entree["referentiel"], travail.entree["periode"]
        titre = f"Rapport {referentiel} — {periode}"
        contenu = pdf.document(
            titre,
            [
                *await _entete(ctx),
                f"Période : {periode}",
                "",
                *await _lignes_321(ctx, periode, travail.entree.get("perimetre") or []),
                "",
                "Deux supports et copie hors site : la plateforme n'en enregistre pas la preuve. "
                "Les destinations ci-dessus sont celles déclarées au plan. Ce rapport ne conclut "
                "donc pas à la conformité 3-2-1.",
                *_PORTEE,
            ],
        )
        await fichiers.deposer(BUCKET, _cle(ctx.org_id, id_), contenu, "application/pdf")
        await rapports.creer(
            ctx,
            m.ConformiteRapportsGetResponseItem(
                id=id_,
                titre=titre,
                referentiel=referentiel,
                periode=periode,
                genereLe=maintenant(),
                url=adresse(ctx, f"/conformite/rapports/{id_}"),
            ),
        )


@peupleur
async def _peupler_anomalies(session, org, admin) -> None:  # type: ignore[no-untyped-def]
    for i, (gravite, constat) in enumerate(
        [
            (
                "critique",
                "Aucune sauvegarde sur ce serveur depuis 14 jours (0 point de restauration).",
            ),
            ("majeure", "Certificat TLS du domaine api.domaine.tld expire sous 12 jours."),
        ]
    ):
        anom_id = nouvel_id()
        session.add(
            Ressource(
                id=anom_id,
                org_id=org.id,
                type="anomalie",
                nom=f"anomalie-{i}",
                statut="ouverte",
                donnees=m.Anomalie(
                    id=anom_id,
                    detecteeLe=maintenant(),
                    gravite=gravite,  # type: ignore[arg-type]
                    portee=m.Portee(
                        type="ressource", id=f"res-{i}", libelle=f"Ressource de démo {i}"
                    ),
                    titre="Sauvegarde manquante" if i == 0 else "Certificat expirant",
                    constat=constat,
                    consequence="Perte de données en cas d'incident."
                    if i == 0
                    else "Service indisponible pour les visiteurs.",
                    correctif=m.Correctif(
                        libelle="Lancer une sauvegarde",
                        action="backup.run",
                        automatisable=True,
                        actionRbac="backup.plan.write",
                    )
                    if i == 0
                    else m.Correctif(
                        libelle="Renouveler le certificat",
                        action="web.ssl.renew",
                        automatisable=True,
                        actionRbac="web.ssl.manage",
                    ),
                    statut="ouverte",
                    ignoreeJusquau=None,
                ).model_dump(mode="json"),
            )
        )
