from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from synelia_contract import modeles as m
from synelia_db import rls
from synelia_db.modeles import Ressource, Travail
from synelia_kernel import erreurs
from synelia_kernel.dates import depuis_iso, iso, maintenant
from synelia_openstack.registrar import CommandeIncertaine, RegistrarSimule

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.facturation import achats
from synelia.travaux import Executeur, PauseHumaine, executeur, reprendre_apres_pause
from synelia.travaux.worker_ctx import contexte_travail

depot = Depot("web_domaine", m.Domaine, libelle="Domaine", champ_nom="nom")

AGREGATS = {
    "hebergement": ("web_hebergement", m.Hebergement),
    "zone": ("dns_zone", m.ZoneDns),
    "messagerie": ("web_messagerie", m.Messagerie),
    "drive": ("web_drive", m.Drive),
    "certificats": ("web_certificat", m.Certificat),
    "sites": ("web_site", m.SiteWeb),
}

PRIX_TLD = {".com": 9500, ".net": 8500, ".org": 8000, ".ci": 6500, ".africa": 7000, ".tech": 21000}


def amont() -> RegistrarSimule:
    # URL-gaté (comme ACME/Zimbra/relais), pas `fournisseur()` : aucun partenaire
    # registrar n'existe sur le lab — basculer sur `RegistrarOvh` au seul motif
    # `SYNELIA_FOURNISSEUR=openstack` donnerait un faux « réel » (la classe reste le
    # simulé sous un autre nom tant qu'aucune URL partenaire n'est posée).
    from synelia_openstack.registrar import choisir_registrar

    return choisir_registrar()


_NOM_DOMAINE = re.compile(
    r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}", re.IGNORECASE
)


def exiger_nom_valide(nom: str) -> str:
    """Le nom part tel quel dans les adresses appelées chez le registrar. Rendu en minuscules :
    le DNS ignore la casse, l'unicité du nom doit l'ignorer aussi."""
    if not _NOM_DOMAINE.fullmatch(nom):
        raise erreurs.validation(
            "Nom de domaine invalide.",
            {"nom": "Lettres sans accent, chiffres et tirets, avec une extension."},
        )
    return nom.lower()


async def exiger_nom_libre_global(ctx: Contexte, nom: str) -> None:
    """Un nom n'appartient qu'à une organisation : la recherche les traverse toutes."""
    async with rls.sans_org(ctx.session):
        r = await ctx.session.execute(
            select(Ressource.id)
            .where(
                Ressource.type == "web_domaine",
                func.lower(Ressource.nom) == nom.lower(),
                Ressource.supprime_le.is_(None),
            )
            .limit(1)
        )
    if r.first() is not None:
        raise erreurs.nom_deja_pris(nom)


def prix_tld(extension: str) -> int:
    return PRIX_TLD.get(extension, 8000)


def entree_payante(corps: Any, nom: str) -> dict[str, Any]:
    """L'entrée d'un travail payant, avec le prix du jour de la commande. Une extension hors grille
    n'en porte pas : son prix affiché n'est qu'un repli, il ne se facture pas."""
    achats.exiger_duree(corps.dureeAnnees)
    return {**corps.model_dump(mode="json"), "prixAnnuel": PRIX_TLD.get(tld_de(nom))}


async def _facturer(ctx: Contexte, travail: Travail, d: m.Domaine, quoi: str) -> None:
    prix = (travail.entree or {}).get("prixAnnuel") or 0
    libelle = f"{quoi} {d.nom}"
    await achats.noter(ctx, travail, "domaine", d.nom, libelle, prix, _duree_annees(travail))


def expiration_dans(annees: int) -> date:
    return maintenant().date() + timedelta(days=365 * max(1, annees))


def tld_de(nom: str) -> str:
    return f".{nom.rsplit('.', 1)[-1].lower()}" if "." in nom else ""


async def agregats(ctx: Contexte, nom: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for cle, (type_, modele) in AGREGATS.items():
        if cle == "certificats":
            items = await Depot(type_, modele).tous(
                ctx,
                filtre=lambda c: (
                    getattr(c, "hote", None) == nom
                    or getattr(c, "validationDomaine", None) == nom
                    or getattr(c, "hebergementId", None) is not None
                ),
            )
            out[cle] = items or None
        elif cle == "sites":
            sites = await Depot("web_site", m.SiteWeb).tous(ctx)
            out[cle] = [s for s in sites if s.hote == nom] or None
        else:
            res = await Depot(type_, modele).tous(
                ctx, filtre=lambda r: getattr(r, "domaine", getattr(r, "nom", None)) == nom
            )
            out[cle] = res[0] if res else None
    return out


def _duree_annees(travail: Travail, defaut: int = 1) -> int:
    return int((travail.entree or {}).get("dureeAnnees") or defaut)


async def appliquer_dns_entree_domaine(ctx: Contexte, nom: str) -> None:
    """Zone OVH : supprime `www`, A `@`, CNAME `*` (config `SYNELIA_DOMAINE_DNS_*`). Idempotent."""
    ip = ctx.reglages.domaine_dns_entree_a
    cname = ctx.reglages.domaine_dns_entree_wildcard_cname
    if not ip or not cname:
        return
    reg = amont()
    if not await asyncio.to_thread(reg.domaine_sous_gestion, nom):
        return
    await asyncio.to_thread(reg.configurer_enregistrements_entree, nom, ip, cname)


TYPES_ENREGISTREMENT = ("domaine.commander", "domaine.transferer")
ETAPES_COMMANDE = [
    {"nom": "Vérifier la demande", "dureeS": 3},
    {"nom": "Passer la commande au registrar", "dureeS": 20},
    {"nom": "Attendre la confirmation du registre", "dureeS": 600},
]
ETAPE_ZONE_DNS = {"nom": "Créer la zone DNS", "dureeS": 10}
ETAPES_TRANSFERT = [*ETAPES_COMMANDE[:2], {**ETAPES_COMMANDE[2], "dureeS": 5 * 86400}]
DELAI_SUIVI = timedelta(minutes=5)


async def exiger_enregistrement_termine(ctx: Contexte, domaine_id: str) -> None:
    r = await ctx.session.execute(
        select(Travail.id).where(
            Travail.cible_id == domaine_id,
            Travail.type.in_(TYPES_ENREGISTREMENT),
            Travail.statut.in_(("queued", "running")),
        )
    )
    if r.first() is not None:
        raise erreurs.conflit(
            "La commande ou le transfert de ce domaine est encore en cours chez le registre.",
            code="enregistrement_en_cours",
        )


async def reprendre_suivis(ctx: Contexte, *, toutes_orgs: bool = False) -> None:
    """Relance le suivi des commandes en attente du registre, au plus une fois par
    `DELAI_SUIVI` : à la lecture des domaines (là où aucune horloge ne tourne) et par la
    tâche planifiée `domaine.suivi`, toutes organisations confondues."""
    q = select(Travail.id).where(
        Travail.type.in_(TYPES_ENREGISTREMENT), Travail.statut == "running"
    )
    if not toutes_orgs:
        q = q.where(Travail.org_id == ctx.org_id)
    for id_ in (await ctx.session.execute(q)).scalars().all():
        # Verrou de ligne : deux lectures simultanées ne reprennent pas deux fois le même suivi.
        travail = await ctx.session.get(
            Travail, id_, with_for_update={"skip_locked": True}, populate_existing=True
        )
        attente = (travail.contexte or {}).get("attente") if travail else None
        if not attente or depuis_iso(attente["verifieLe"]) + DELAI_SUIVI > maintenant():
            continue
        ctx_travail = contexte_travail(ctx.session, travail) if toutes_orgs else ctx
        await reprendre_apres_pause(ctx_travail, travail, attente["etapeIndex"])


@executeur("domaine.suivi")
class ExecuteurDomaineSuivi(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await reprendre_suivis(ctx, toutes_orgs=True)


class ExecuteurEnregistrement(Executeur):
    """Commande et transfert : même parcours, seul l'appel de commande change.

    `travail.contexte["commande"]` rend la relance sûre : absent, rien n'a été commandé ;
    `"envoi"`, l'issue de l'envoi est inconnue ; sinon l'identifiant de la commande, ou
    `"compte"` pour un nom déjà détenu par le compte registrar (rien à acheter)."""

    transfert = False

    async def commander(self, ctx: Contexte, travail: Travail, d: m.Domaine) -> dict[str, Any]:
        return await asyncio.to_thread(amont().commander, d.nom, _duree_annees(travail))

    async def _noter(self, ctx: Contexte, travail: Travail, **champs: Any) -> None:
        """Validé tout de suite : une commande payée doit survivre à un arrêt du processus."""
        contexte = {**travail.contexte, **champs}
        travail.contexte = {k: v for k, v in contexte.items() if v is not None}
        await ctx.session.commit()

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        await super().etape(ctx, travail, index, nom)
        if travail.contexte.get("retire"):
            await self._remettre(ctx, travail)
        d = await depot.obtenir(ctx, travail.cible_id or "")
        if index == 1:
            return await self._passer_commande(ctx, travail, d)
        if index == 2:
            await self._attendre_registre(ctx, travail, d)
            # Dès la confirmation : le nom est acquis même si la zone DNS échoue ensuite.
            await _facturer(ctx, travail, d, "Domaine")
        if index == 3:  # `ETAPE_ZONE_DNS`, présente seulement si la commande la demande
            await self._creer_zone(ctx, d)
        return None

    async def _creer_zone(self, ctx: Contexte, d: m.Domaine) -> None:
        """Une étape à part : le domaine est déjà acheté, un DNS en panne se reprend seul.
        Une zone du même nom est réutilisée ; une neuve porte l'entrée web de la plateforme."""
        from synelia.modules.web_dns import service as web_dns

        zone = await web_dns.depot.par_nom(ctx, d.nom)
        if zone is None:
            zone = await web_dns.creer_zone(ctx, d.nom)
            ip = ctx.reglages.domaine_dns_entree_a
            cname = ctx.reglages.domaine_dns_entree_wildcard_cname
            if ip and cname:
                await web_dns.appliquer_enregistrements(
                    ctx,
                    zone.id,
                    [
                        m.EnregistrementDnsCreation(type="A", nom="@", valeur=ip, ttl=3600),
                        m.EnregistrementDnsCreation(type="CNAME", nom="*", valeur=cname, ttl=3600),
                    ],
                )
        await depot.modifier(ctx, d.id, {"zoneId": zone.id})

    async def _remettre(self, ctx: Contexte, travail: Travail) -> None:
        """Relance d'une commande refusée : le domaine retiré revient, si son nom est libre."""
        ligne = await depot.ligne(ctx, travail.cible_id or "", inclure_supprimes=True)
        if ligne is None:
            raise erreurs.introuvable("Domaine", travail.cible_id)
        await exiger_nom_libre_global(ctx, ligne.nom or "")
        ligne.supprime_le = None
        await self._noter(ctx, travail, retire=None)

    async def _retirer(self, ctx: Contexte, travail: Travail) -> None:
        """Un nom que le registrar n'a pas vendu ne reste pas au portefeuille du client."""
        await depot.supprimer(ctx, travail.cible_id or "", logique=True)
        await self._noter(ctx, travail, commande=None, retire=True)

    async def _passer_commande(self, ctx: Contexte, travail: Travail, d: m.Domaine) -> str | None:
        commande = travail.contexte.get("commande")
        if commande and commande != "envoi":
            return None  # relance : déjà commandé, ne pas payer deux fois
        try:
            if commande == "envoi" and self.transfert:
                raise CommandeIncertaine  # un transfert en cours se voit déjà dans le compte
            if await asyncio.to_thread(amont().domaine_sous_gestion, d.nom):
                await self._noter(ctx, travail, commande="compte")
                return "Domaine déjà détenu : aucune commande passée."
            if commande == "envoi":
                raise CommandeIncertaine
            await self._noter(ctx, travail, commande="envoi")
            resultat = await self.commander(ctx, travail, d)
        except CommandeIncertaine:
            raise
        except Exception:
            if commande != "envoi":
                await self._retirer(ctx, travail)
            raise
        await self._noter(ctx, travail, commande=resultat["id"])
        if resultat.get("code_auth"):
            await depot.definir_secrets(ctx, d.id, {"code_auth": resultat["code_auth"]})
        return f"Commande {resultat['id']}"

    async def _attendre_registre(self, ctx: Contexte, travail: Travail, d: m.Domaine) -> None:
        commande = travail.contexte.get("commande")
        if commande == "compte":
            return
        try:
            suivi = await asyncio.to_thread(
                amont().suivre, d.nom, commande, transfert=self.transfert
            )
        except erreurs.AppError:
            # Un registrar muet ne dit rien de la commande : on redemandera.
            message, etat = "Le registrar ne répond pas, nouvelle vérification à venir.", "en_cours"
        else:
            message, etat = suivi.message, suivi.etat
        if etat == "echec":
            await self._retirer(ctx, travail)
            raise erreurs.conflit(message, code="enregistrement_refuse")
        if etat == "en_cours":
            raise PauseHumaine(message, {"verifieLe": iso(), "sansPush": True})

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        d = await depot.obtenir(ctx, travail.cible_id or "")
        # Un domaine transféré garde ses serveurs de noms : ne pas toucher à son site.
        if not self.transfert or travail.contexte.get("commande") == "compte":
            await appliquer_dns_entree_domaine(ctx, d.nom)
        expiration = await asyncio.to_thread(amont().expiration, d.nom)
        await depot.modifier(
            ctx,
            d.id,
            {
                "expiration": (expiration or expiration_dans(_duree_annees(travail))).isoformat(),
                "provisionnement": "automatique",
            },
        )


@executeur("domaine.commander")
class ExecuteurDomaineCommander(ExecuteurEnregistrement):
    pass


@executeur("domaine.transferer")
class ExecuteurDomaineTransferer(ExecuteurEnregistrement):
    transfert = True

    async def commander(self, ctx: Contexte, travail: Travail, d: m.Domaine) -> dict[str, Any]:
        secrets = await depot.secrets(ctx, d.id)
        # Repli : transferts ouverts avant que le code ne soit chiffré avec la ressource.
        code = secrets.get("code_auth_entrant") or (travail.entree or {}).get("codeAuth", "")
        return await asyncio.to_thread(amont().transferer, d.nom, code)


@executeur("domaine.renouveler")
class ExecuteurDomaineRenouveler(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        d = await depot.obtenir(ctx, travail.cible_id or "")
        annees = _duree_annees(travail)
        await asyncio.to_thread(amont().renouveler, d.nom, annees)
        aujourdhui = maintenant().date()
        base = d.expiration if d.expiration and d.expiration >= aujourdhui else aujourdhui
        nouvelle = base + timedelta(days=365 * max(1, annees))
        await depot.remplacer(ctx, d.id, d.model_copy(update={"expiration": nouvelle}))
        await _facturer(ctx, travail, d, "Renouvellement du domaine")


ETAPES_RESILIATION = [
    {"nom": "Vérifier qu’aucun hébergement n’est attaché", "dureeS": 2},
    {"nom": "Couper le renouvellement automatique", "dureeS": 3},
    {"nom": "Retirer le nom du portefeuille", "dureeS": 2},
]


@executeur("domaine.resilier")
class ExecuteurDomaineResilier(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        did = travail.cible_id or ""
        d = await depot.obtenir(ctx, did)
        if d.hebergementId:
            raise erreurs.conflit(
                "Un hébergement est encore attaché à ce domaine. Détachez-le ou supprimez-le d’abord."
            )
        await depot.supprimer(ctx, did, logique=True)
