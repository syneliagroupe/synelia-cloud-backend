"""Règles SSL (Web Cloud) : offre, dépôt, exécuteurs, amont ACME."""

from __future__ import annotations

import asyncio
import os
from datetime import date, timedelta

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db import rls
from synelia_db.modeles import Ressource, Travail
from synelia_kernel.dates import depuis_iso
from synelia_kernel.journal import journal
from synelia_openstack import acme

from synelia.audit import journaliser
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.travaux import Executeur, executeur

log = journal("web_ssl")

depot = Depot(
    "web_certificat",
    m.Certificat,
    libelle="Certificat",
    champ_nom="hote",
    champ_statut="etat",
    champs_recherche=("hote", "hebergementId"),
)

DEFAULT_EMETTEUR = "Sectigo"
ALTERNATE_EMETTEUR = "Let's Encrypt"

OFFRES = [
    {
        "type": "letsencrypt",
        "nom": "DV — Let's Encrypt",
        "emetteur": ALTERNATE_EMETTEUR,
        "prixAnnuel": 0,
        "delaiEmission": "~ 3 min",
        "garantie": "Sans garantie commerciale",
        "caracteristiques": [
            "Validation DNS ou HTTP",
            "Durée 90 jours, renouvellement automatique",
            "Un hôte",
        ],
    },
    {
        "type": "dv",
        "nom": "DV — Validation de domaine",
        "emetteur": DEFAULT_EMETTEUR,
        "prixAnnuel": 35000,
        "delaiEmission": "~ 30 min",
        "garantie": "500 000 FCFA",
        "caracteristiques": ["Validation par email, DNS ou HTTP", "Durée 1 an", "Un hôte"],
    },
    {
        "type": "wildcard",
        "nom": "Wildcard — *.<domaine>",
        "emetteur": DEFAULT_EMETTEUR,
        "prixAnnuel": 75000,
        "delaiEmission": "~ 2 h",
        "garantie": "500 000 FCFA",
        "caracteristiques": ["Sous-domaines illimités", "Validation DNS", "Durée 1 an"],
    },
    {
        "type": "ov",
        "nom": "OV — Validation d'organisation",
        "emetteur": DEFAULT_EMETTEUR,
        "prixAnnuel": 150000,
        "delaiEmission": "1 à 3 jours",
        "garantie": "1 250 000 FCFA",
        "caracteristiques": ["Validation de l'organisation", "Durée 1 an", "Jusqu'à 3 hôtes"],
    },
    {
        "type": "ev",
        "nom": "EV — Validation étendue",
        "emetteur": DEFAULT_EMETTEUR,
        "prixAnnuel": 350000,
        "delaiEmission": "2 à 5 jours",
        "garantie": "1 750 000 FCFA",
        "caracteristiques": [
            "Barre d'adresse verte",
            "Validation étendue d'organisation",
            "Durée 1 an",
        ],
    },
]


def amont() -> acme.AcmeSimule:
    return acme.choisir_acme()


def offre(type_: str) -> dict:
    return next((o for o in OFFRES if o["type"] == type_), OFFRES[0])


def duree_jours(type_: str, duree_annees: int | None) -> int:
    if type_ == "letsencrypt":
        return 90
    return 365 * (duree_annees or 1)


def nova_expiration(type_: str, duree_annees: int | None) -> date:
    return date.today() + timedelta(days=duree_jours(type_, duree_annees))


async def renouveler(
    ctx: Contexte, c: m.Certificat, duree: int, *, org_id: str | None = None
) -> None:
    """Renouvelle auprès de l'autorité, puis avance la fiche. `AcmeReel` est synchrone, d'où
    `to_thread` : un appel lent gèlerait la boucle asyncio, donc l'API entière."""
    r = await asyncio.to_thread(amont().renouveler, c.hote, 0 if c.type == "letsencrypt" else 1)
    jours = r.get("expirationJours") or duree
    await depot.modifier(
        ctx,
        c.id,
        {
            "etat": "actif",
            "emisLe": date.today(),
            "expire": date.today() + timedelta(days=jours),
        },
        org_id=org_id,
    )


@executeur("web.ssl.renew")
class ExecuteurCertificatRenew(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        c = await depot.obtenir(ctx, travail.cible_id or "")
        await renouveler(ctx, c, travail.contexte.get("duree_jours", duree_jours(c.type, None)))


RENOUVELLEMENT_AVANT = timedelta(days=30)


@executeur("web.ssl.renouvellement_auto")
class ExecuteurRenouvellementAuto(Executeur):
    """Chaque nuit : les certificats en renouvellement automatique à moins de 30 jours de leur
    fin. Rejouable : un certificat renouvelé sort de la fenêtre."""

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        # Sans autorité branchée, le simulé avancerait la date d'un certificat réel non renouvelé.
        if ctx.reglages.fournisseur != "simule" and not os.environ.get(acme.ENV_URL):
            log.warning("ssl.renouvellement_auto_ignore", raison=f"{acme.ENV_URL} absent")
            return
        limite = depuis_iso(travail.contexte["echeance"]).date() + RENOUVELLEMENT_AVANT
        echecs = []
        async with rls.sans_org(ctx.session):
            q = select(Ressource).where(
                Ressource.type == depot.type, Ressource.supprime_le.is_(None)
            )
            for r in (await ctx.session.execute(q)).scalars().all():
                c = m.Certificat.model_validate(r.donnees)
                if not c.renouvellementAuto or c.etat != "actif" or c.expire > limite:
                    continue
                try:
                    async with ctx.session.begin_nested():
                        await renouveler(ctx, c, duree_jours(c.type, None), org_id=r.org_id)
                        await journaliser(
                            ctx,
                            action="web.ssl.renouvellement",
                            cible_type="web_certificat",
                            cible_id=c.id,
                            cible=c.hote,
                            details={"origine": "planification"},
                            org_id=r.org_id,
                        )
                except Exception as exc:  # noqa: BLE001 — un hôte en échec ne prive pas les autres
                    echecs.append(f"{c.hote} ({exc})")
                await ctx.session.commit()
        if echecs:
            raise RuntimeError(f"Renouvellement échoué : {', '.join(echecs)}")


@executeur("web.ssl.commande")
class ExecuteurCertificatCommande(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 0:
            c = await depot.obtenir(ctx, travail.cible_id or "")
            entre = travail.entree or {}
            # `commander` publie l'enregistrement de validation (TXT `_acme-challenge…` en
            # DNS ou jeton HTTP selon `validationDomaine`) auprès de l'autorité, `valider` le
            # fait vérifier : sans ces deux appels, le certificat n'était jamais réellement
            # émis, seule la fiche DB passait à `actif` (constaté ici, même piège que
            # `web_dns` avant son câblage Designate — un connecteur `AcmeReel` déjà écrit,
            # mais jamais appelé par l'exécuteur qui rend le travail « réussi »).
            r = await asyncio.to_thread(
                amont().commander, c.hote, c.type, entre.get("validationDomaine") or "dns"
            )
            await asyncio.to_thread(amont().valider, c.hote)
            ctxt = dict(travail.contexte)
            ctxt["expiration_jours_amont"] = r.get("expirationJours")
            travail.contexte = ctxt
            return f"Certificat commandé et validé auprès de {c.emetteur}"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        c = await depot.obtenir(ctx, travail.cible_id or "")
        duree = travail.contexte.get("expiration_jours_amont") or travail.contexte.get(
            "duree_jours", duree_jours(c.type, None)
        )
        await depot.modifier(
            ctx,
            c.id,
            {
                "etat": "actif",
                "emisLe": date.today(),
                "expire": date.today() + timedelta(days=duree),
            },
        )


ETAPES_COMMANDE = [
    {"nom": "Publier la demande de signature", "dureeS": 5},
    {"nom": "Soumettre à l'autorité de certification", "dureeS": 12},
    {"nom": "Émettre le certificat", "dureeS": 22},
    {"nom": "Installer et recharger le serveur", "dureeS": 8},
]
