"""Règles SSL (Web Cloud) : offre, dépôt, exécuteurs, amont ACME.

Commande et renouvellement suivent les mêmes quatre étapes : ouvrir la commande et publier la
preuve, faire vérifier, émettre, poser sur l'entrée web. Les secrets de la fiche portent la
commande en cours (`commande`, `poses`) puis le certificat en service (`chaine`, `cle`) : un
renouvellement qui échoue laisse donc l'ancien certificat servir."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db import rls
from synelia_db.modeles import Ressource, Travail
from synelia_fournisseurs import PiloteLb
from synelia_kernel import erreurs
from synelia_kernel.dates import depuis_iso
from synelia_kernel.journal import journal
from synelia_openstack import acme

from synelia.audit import journaliser
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.facturation import achats
from synelia.modules.projets import entree_dev01, hote_pve
from synelia.modules.web_dns import service as web_dns
from synelia.modules.web_domaines import service as web_domaines
from synelia.modules.web_hebergement.service import depot as depot_hebergements
from synelia.modules.web_hebergement.service import depot_sites
from synelia.travaux import Executeur, demarrer_travail, executeur, moteur, worker_ctx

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
        "caracteristiques": [
            "Validation DNS ou HTTP",
            "Abonnement 1 an, certificat renouvelé automatiquement",
            "Un hôte",
        ],
    },
    {
        "type": "wildcard",
        "nom": "Wildcard — *.<domaine>",
        "emetteur": DEFAULT_EMETTEUR,
        "prixAnnuel": 75000,
        "delaiEmission": "~ 2 h",
        "garantie": "500 000 FCFA",
        "caracteristiques": [
            "Sous-domaines illimités",
            "Validation DNS",
            "Abonnement 1 an, certificat renouvelé automatiquement",
        ],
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


ALGORITHME = acme.ALGORITHME
reponse_defi = acme.reponse_http


def offre(type_: str) -> dict:
    return next((o for o in OFFRES if o["type"] == type_), OFFRES[0])


def duree_jours(type_: str, duree_annees: int | None) -> int:
    if type_ == "letsencrypt":
        return 90
    return 365 * (duree_annees or 1)


def nova_expiration(type_: str, duree_annees: int | None) -> date:
    return date.today() + timedelta(days=duree_jours(type_, duree_annees))


# ── Autorité et noms ─────────────────────────────────────────────────────────
def noms(c: m.Certificat) -> list[str]:
    """Les noms du certificat, l'hôte d'abord. Un joker couvre aussi son domaine nu."""
    hote = c.hote.lower()
    base = hote.removeprefix("*.")
    tous = [f"*.{base}", base] if c.type == "wildcard" else [hote]
    return list(dict.fromkeys([*tous, *(h.lower() for h in c.hotesSupplementaires or [])]))


def couvre(noms_: list[str], hote: str) -> bool:
    return hote in noms_ or f"*.{hote.partition('.')[2]}" in noms_


async def _zone_proxmox(ctx: Contexte) -> bool:
    p = await hote_pve.pilote_zone(ctx, PiloteLb)
    return p is not None and p.type == "proxmox"


async def autorite(ctx: Contexte, type_: str) -> acme.AcmeSimule:
    """L'autorité qui émet ce type d'offre. La simulation est réservée à une plateforme
    simulée : ailleurs elle afficherait « actif » un certificat qu'aucun navigateur n'accepte."""
    a = acme.choisir_acme(commercial=type_ != "letsencrypt")
    if a.reel:
        if type_ in ("ov", "ev"):
            raise erreurs.non_porte(
                "Les certificats OV et EV demandent un contrôle humain de l'organisation : ils ne "
                "se commandent pas encore en ligne."
            )
        return a
    if ctx.reglages.fournisseur != "simule" or await _zone_proxmox(ctx):
        variable = acme.ENV_URL if type_ == "letsencrypt" else acme.ENV_URL_COMMERCIAL
        raise erreurs.amont_indisponible(
            "acme", f"Aucune autorité de certification configurée pour cette offre ({variable})."
        )
    return a


async def hotes_servis(ctx: Contexte) -> dict[str, str]:
    """Hôte → hébergement, pour les noms que l'organisation sert sur la plateforme."""
    servis = {s.hote.lower(): s.hebergementId for s in await depot_sites.tous(ctx)}
    for h in await depot_hebergements.tous(ctx):
        servis |= {n.lower(): h.id for n in (h.domaine, h.domaineProvisoire) if n}
    return servis


_NOM_DNS = re.compile(r"(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")


async def verifier_commande(ctx: Contexte, corps: m.CertificatCommande) -> None:
    """Refuse d'emblée ce qui ne pourrait pas aboutir. Un certificat révoqué libère son nom."""
    if await depot.tous(ctx, filtre=lambda c: c.hote == corps.hote and c.etat != "revoque"):
        raise erreurs.nom_deja_pris(corps.hote)
    if corps.csr:
        raise erreurs.validation(
            "La plateforme génère la clé et installe le certificat elle-même : une demande de "
            "signature externe n'est pas prise en charge.",
            {"csr": "Laissez ce champ vide."},
        )
    achats.exiger_duree(corps.dureeAnnees)
    demandes = [corps.hote, *(corps.hotesSupplementaires or [])]
    for n in demandes:
        if len(n) > 253 or not _NOM_DNS.fullmatch(n.lower()):
            raise erreurs.validation(f"Nom d'hôte invalide : « {n} ».", {"hote": "Nom invalide."})
    joker = corps.type == "wildcard" or any(n.startswith("*.") for n in demandes)
    if joker and corps.validationDomaine != "dns":
        raise erreurs.validation(
            "Un certificat joker ne se valide que par DNS.", {"validationDomaine": "dns"}
        )
    if corps.hebergementId:
        await depot_hebergements.obtenir(ctx, corps.hebergementId)
    if not (await autorite(ctx, corps.type)).reel:
        return
    if not await _zone_proxmox(ctx):
        _exiger_entree(ctx)
    if corps.validationDomaine == "email":
        raise erreurs.non_porte(
            "La validation par e-mail n'est plus proposée : prenez DNS ou HTTP."
        )
    if corps.validationDomaine == "http":
        servis = await hotes_servis(ctx)
        if absents := [n for n in demandes if n.lower() not in servis]:
            raise erreurs.validation(
                f"Aucun de vos hébergements ne sert {', '.join(absents)} : la validation HTTP y "
                "échouerait. Installez-y d'abord le site, ou validez par DNS.",
                {"validationDomaine": "dns"},
            )


# ── Preuve de contrôle du domaine ────────────────────────────────────────────
async def _publier(ctx: Contexte, commande: dict[str, Any]) -> list[dict[str, str]]:
    """Publie la preuve là où nous tenons la main ; rend de quoi la retirer. Vide : au client de
    poser l'enregistrement, ou rien à publier (l'entrée Proxmox relaie le défi HTTP au portail)."""
    if commande["methode"] == "http":
        if not entree_dev01.actif():
            return []
        for d in commande["defis"]:
            await asyncio.to_thread(entree_dev01.poser_defi, d["jeton"], d["valeur"])
        return [{"ou": "edge", "id": d["jeton"]} for d in commande["defis"]]
    # Un joker et son domaine nu se prouvent sous le même nom : un jeu, deux valeurs.
    par_nom: dict[str, list[str]] = {}
    for d in commande["defis"]:
        par_nom.setdefault(d["nom"], []).append(d["valeur"])
    zones = {z.domaine.lower().rstrip("."): z for z in await web_dns.depot.tous(ctx)}
    domaines = {d.nom.lower() for d in await web_domaines.depot.tous(ctx)}
    poses = []
    for nom, valeurs in par_nom.items():
        etiquettes = nom.split(".")
        parents = [".".join(etiquettes[i:]) for i in range(1, len(etiquettes) - 1)]
        # Le nom acheté chez nous a sa zone chez le bureau d'enregistrement, qui prime.
        achete = next((p for p in parents if p in domaines), None)
        registrar = web_domaines.amont()
        if achete and await asyncio.to_thread(registrar.domaine_du_compte, achete):
            sous = nom.removesuffix(f".{achete}")
            for v in valeurs:
                id_ = await asyncio.to_thread(registrar.poser_txt, achete, sous, v)
                poses.append({"ou": "registrar", "zone": achete, "id": id_})
        elif zone := next((zones[p] for p in parents if p in zones), None):
            zid = await web_dns.zone_id_amont(ctx, zone)
            r = await asyncio.to_thread(
                web_dns.amont().creer_enregistrement,
                zid,
                f"{nom}.",
                "TXT",
                [f'"{v}"' for v in valeurs],
                60,
            )
            poses.append({"ou": "designate", "zone": zid, "id": str(r["id"])})
    return poses


async def _nettoyer(ctx: Contexte, certificat_id: str) -> None:
    """Oublie la commande en cours et retire ses preuves. Un reste n'a aucun effet : au mieux."""
    sec = await depot.secrets(ctx, certificat_id)
    for p in json.loads(sec.get("poses") or "[]"):
        try:
            if p["ou"] == "edge":
                await asyncio.to_thread(entree_dev01.retirer_defi, p["id"])
            elif p["ou"] == "registrar":
                await asyncio.to_thread(web_domaines.amont().retirer_txt, p["zone"], p["id"])
            else:
                await asyncio.to_thread(
                    web_dns.amont().supprimer_enregistrement, p["zone"], p["id"]
                )
        except Exception:  # noqa: BLE001
            log.warning("ssl.preuve_non_retiree", certificat=certificat_id, exc_info=True)
    await depot.definir_secrets(ctx, certificat_id, {"commande": "", "poses": ""})


async def _preparer(ctx: Contexte, c: m.Certificat) -> tuple[acme.AcmeSimule, dict[str, Any]]:
    """La commande en cours si elle peut encore aboutir, sinon une neuve, preuve publiée. La
    reprendre garde la valeur que le client a peut-être déjà posée dans sa zone."""
    a = await autorite(ctx, c.type)
    brut = (await depot.secrets(ctx, c.id)).get("commande")
    if brut:
        commande = json.loads(brut)
        if await asyncio.to_thread(a.ouverte, commande):
            return a, commande
        await _nettoyer(ctx, c.id)
    methode = "http" if c.validationDomaine == "http" else "dns"
    commande = await asyncio.to_thread(a.commander, noms(c), methode, duree_jours(c.type, None))
    commande["methode"] = methode
    # Rangée avant de publier : si la publication échoue, la reprise repart de cette commande.
    await depot.definir_secrets(ctx, c.id, {"commande": json.dumps(commande)})
    return a, commande


def _a_poser(commande: dict[str, Any]) -> str:
    return " ; ".join(f"TXT {d['nom']} = {d['valeur']}" for d in commande["defis"])


async def _tous_visibles(a: acme.AcmeSimule, commande: dict[str, Any]) -> bool:
    for d in commande["defis"]:
        if not await asyncio.to_thread(a.visible, d):
            return False
    return True


# ── Pose sur l'entrée web ────────────────────────────────────────────────────
def _exiger_entree(ctx: Contexte) -> None:
    if ctx.reglages.fournisseur != "simule" and not entree_dev01.actif():
        raise erreurs.amont_indisponible(
            "entrée web", "L'entrée web de la plateforme n'est pas configurée : rien où installer."
        )


async def installer(ctx: Contexte, c: m.Certificat, chaine: str, cle: str) -> str:
    """Pose le certificat là où le TLS se termine : l'entrée Traefik de la zone sur Proxmox,
    Apache sur dev01 sinon. Rend la phrase affichée au client."""
    servis = await hotes_servis(ctx)
    couverts = [h for h in servis if couvre(noms(c), h)]
    if couverts and not c.hebergementId:
        await depot.modifier(ctx, c.id, {"hebergementId": servis[couverts[0]]})
    proxmox = await _zone_proxmox(ctx)
    if proxmox:
        await hote_pve.poser_certificat(ctx, c.id, noms(c), chaine, cle)
    if entree_dev01.actif():
        ip = await hote_pve.adresse_entree(ctx) if proxmox else None
        for h in couverts:
            await asyncio.to_thread(entree_dev01.installer_certificat, h, chaine, cle, ip)
    elif not proxmox:
        _exiger_entree(ctx)
    if not couverts:
        return "Aucun hébergement ne sert encore ce nom ; renouvelez le certificat une fois le site installé."
    return f"Installé pour {', '.join(couverts)}"


async def revoquer(ctx: Contexte, c: m.Certificat) -> None:
    """Retire le certificat de l'entrée, puis le révoque auprès de l'autorité s'il en vient."""
    sec = await depot.secrets(ctx, c.id)
    if sec.get("chaine"):
        a = await autorite(ctx, c.type)
        ip = None
        if await _zone_proxmox(ctx):
            await hote_pve.retirer_certificat(ctx, c.id)
            ip = await hote_pve.adresse_entree(ctx)
        for h in await hotes_servis(ctx):
            if couvre(noms(c), h):
                await asyncio.to_thread(entree_dev01.retirer_certificat, h, ip)
        await asyncio.to_thread(a.revoquer, sec["chaine"])
    await _nettoyer(ctx, c.id)
    await depot.definir_secrets(ctx, c.id, {"chaine": "", "cle": ""})
    await depot.modifier(ctx, c.id, {"etat": "revoque", "renouvellementAuto": False})


# ── Travaux ──────────────────────────────────────────────────────────────────
class _Emission(Executeur):
    """Les quatre étapes communes à la commande et au renouvellement."""

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        c = await depot.obtenir(ctx, travail.cible_id or "")
        if index == 0:
            _, commande = await _preparer(ctx, c)
            return await self._assurer_preuve(ctx, c, commande)
        if index == 1:
            return await self._valider(ctx, c)
        if index == 2:
            return await self._emettre(ctx, c)
        sec = await depot.secrets(ctx, c.id)
        return await installer(ctx, c, sec["chaine"], sec["cle"])

    async def _assurer_preuve(
        self, ctx: Contexte, c: m.Certificat, commande: dict[str, Any]
    ) -> str | None:
        if not (await depot.secrets(ctx, c.id)).get("poses"):
            poses = await _publier(ctx, commande)
            await depot.definir_secrets(ctx, c.id, {"poses": json.dumps(poses)})
            if not poses and commande["methode"] == "dns" and commande["defis"]:
                return f"À poser dans votre zone DNS : {_a_poser(commande)}"
        return None

    async def _valider(self, ctx: Contexte, c: m.Certificat) -> str:
        a, commande = await _preparer(ctx, c)
        await self._assurer_preuve(ctx, c, commande)
        if commande["methode"] == "dns":
            geree = json.loads((await depot.secrets(ctx, c.id)).get("poses") or "[]") != []
            # Zone chez nous : on laisse à l'enregistrement le temps de se propager, puis
            # l'autorité tranche. Zone du client : lui soumettre un défi absent perdrait la
            # commande, donc la valeur qu'il est en train de poser.
            for _ in range(PROPAGATION_ESSAIS):
                if await _tous_visibles(a, commande):
                    break
                if not geree:
                    raise erreurs.conflit(
                        f"Posez dans votre zone DNS : {_a_poser(commande)}. Puis relancez la "
                        "validation.",
                        code="enregistrement_dns_attendu",
                    )
                await asyncio.sleep(PROPAGATION_PAS_S)
        try:
            await asyncio.to_thread(a.valider, commande)
        except erreurs.AppError as exc:
            if exc.code == "validation_refusee":
                await _nettoyer(ctx, c.id)  # commande perdue : la reprise en ouvre une neuve
            raise
        return "Contrôle du domaine vérifié"

    async def _emettre(self, ctx: Contexte, c: m.Certificat) -> None:
        sec = await depot.secrets(ctx, c.id)
        if not sec.get("commande"):
            raise erreurs.conflit("La validation est à refaire.", code="validation_a_refaire")
        commande = json.loads(sec["commande"])
        chaine = await asyncio.to_thread((await autorite(ctx, c.type)).emettre, commande)
        await depot.definir_secrets(ctx, c.id, {"chaine": chaine, "cle": commande["cle"]})
        await _nettoyer(ctx, c.id)

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        c = await depot.obtenir(ctx, travail.cible_id or "")
        a = await autorite(ctx, c.type)
        lu = acme.lire((await depot.secrets(ctx, c.id))["chaine"])
        await depot.modifier(
            ctx,
            c.id,
            {
                "etat": "actif",
                "emisLe": lu["emis_le"],
                "expire": lu["expire"],
                "emetteur": lu["emetteur"] if a.reel else c.emetteur,
                "algorithme": acme.ALGORITHME,
            },
        )
        annees = (travail.entree or {}).get("dureeAnnees") or 1
        libelle = f"Certificat {c.type.upper()} {c.hote}"
        await achats.noter(ctx, travail, "certificat", c.id, libelle, c.prixAnnuel, annees)


PROPAGATION_ESSAIS, PROPAGATION_PAS_S = 20, 6


@executeur("web.ssl.commande")
class ExecuteurCertificatCommande(_Emission):
    pass


@executeur("web.ssl.renew")
class ExecuteurCertificatRenew(_Emission):
    compensable = True

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        """L'ancien certificat sert toujours : la fiche redit son état, et la nuit suivante
        réessaie."""
        c = await depot.obtenir(ctx, travail.cible_id or "")
        etat = "expire" if c.expire < date.today() else "actif"
        await depot.modifier(ctx, c.id, {"etat": etat})


async def demarrer_renouvellement(ctx: Contexte, c: m.Certificat) -> dict[str, Any]:
    if c.etat not in ("actif", "expire"):
        raise erreurs.conflit(
            "Ce certificat est révoqué ou déjà en cours d'émission.", code="renouvellement_refuse"
        )
    await autorite(ctx, c.type)  # refus franc avant d'ouvrir un travail
    await depot.modifier(ctx, c.id, {"etat": "en_emission"})
    return await demarrer_travail(
        ctx, "web.ssl.renew", c.hote, cible_type="web_certificat", cible_id=c.id
    )


async def relancer_validation(ctx: Contexte, c: m.Certificat) -> dict[str, Any]:
    """Redit au client ce qu'il doit poser et, si c'est visible, reprend l'émission."""
    q = (
        select(Travail)
        .where(
            Travail.cible_id == c.id,
            Travail.org_id == ctx.org_id,
            Travail.type.in_(("web.ssl.commande", "web.ssl.renew")),
        )
        .order_by(Travail.started_at.desc())
        .limit(1)
    )
    travail = (await ctx.session.execute(q)).scalar_one_or_none()
    a, commande = await _preparer(ctx, c)
    defi = next(iter(commande["defis"]), None) if commande["methode"] == "dns" else None
    reponse: dict[str, Any] = {
        "etat": "attente",
        "methode": c.validationDomaine,
        "enregistrement": m.EnregistrementDnsCreation(
            type="TXT", nom=defi["nom"], valeur=defi["valeur"]
        )
        if defi
        else None,
    }
    if defi and not await _tous_visibles(a, commande):
        return {**reponse, "detail": f"Pas encore visible : {_a_poser(commande)}"}
    if travail is not None and travail.statut in ("failed", "rolled_back"):
        await moteur.relancer(ctx, travail)
    if travail is not None and travail.statut in ("failed", "rolled_back"):
        return {**reponse, "etat": "echec", "detail": (travail.erreur or {}).get("message")}
    if (await depot.obtenir(ctx, c.id)).etat == "actif":
        return {**reponse, "etat": "ok", "detail": "Domaine vérifié, certificat émis."}
    return {**reponse, "detail": "Vérification en cours auprès de l'autorité."}


RENOUVELLEMENT_AVANT = timedelta(days=30)


@executeur("web.ssl.renouvellement_auto")
class ExecuteurRenouvellementAuto(Executeur):
    """Chaque nuit : ouvre un renouvellement par certificat à moins de 30 jours de sa fin, dans
    le journal de son organisation. Rejouable : un certificat en cours n'est plus « actif »."""

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        jour = depuis_iso(travail.contexte["echeance"]).date()
        echecs = []
        async with rls.sans_org(ctx.session):
            q = select(Ressource).where(
                Ressource.type == depot.type, Ressource.supprime_le.is_(None)
            )
            for r in (await ctx.session.execute(q)).scalars().all():
                c = m.Certificat.model_validate(r.donnees)
                if c.etat != "actif" or c.expire > jour + RENOUVELLEMENT_AVANT:
                    continue
                faux: Any = SimpleNamespace(
                    correlation_id=ctx.correlation_id,
                    contexte={},
                    demande_par=None,
                    org_id=r.org_id,
                )
                ctx_org = worker_ctx.contexte_travail(ctx.session, faux)
                if not c.renouvellementAuto:
                    if c.expire < jour:
                        await depot.modifier(ctx_org, c.id, {"etat": "expire"})
                    continue
                try:
                    t = await demarrer_renouvellement(ctx_org, c)
                except erreurs.AppError as exc:
                    if exc.integration == "acme":  # aucune autorité : ne rien prétendre
                        log.warning("ssl.renouvellement_auto_ignore", hote=c.hote, raison=str(exc))
                        continue
                    echecs.append(f"{c.hote} ({exc})")
                    continue
                await journaliser(
                    ctx_org,
                    action="web.ssl.renouvellement",
                    cible_type="web_certificat",
                    cible_id=c.id,
                    cible=c.hote,
                    details={"origine": "planification", "travailId": t["id"]},
                    org_id=r.org_id,
                )
                await ctx.session.commit()
        if echecs:
            raise RuntimeError(f"Renouvellement échoué : {', '.join(echecs)}")


ETAPES_COMMANDE = [
    {"nom": "Publier la demande de signature", "dureeS": 5},
    {"nom": "Soumettre à l'autorité de certification", "dureeS": 12},
    {"nom": "Émettre le certificat", "dureeS": 22},
    {"nom": "Installer et recharger le serveur", "dureeS": 8},
]
