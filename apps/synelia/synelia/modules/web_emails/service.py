"""Règles messagerie (Web Cloud) : dépôt, exécuteur d'activation, amont Zimbra."""

from __future__ import annotations

import asyncio
from typing import Any

from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_openstack import zimbra

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.travaux import Executeur, executeur

depot = Depot(
    "web_messagerie",
    m.Messagerie,
    libelle="Messagerie",
    champ_nom="domaine",
    champ_statut="actif",
    champs_recherche=("domaine",),
)

PALIERS = {
    "starter": {"boites": 5, "prixSiege": 1000},
    "pro": {"boites": 25, "prixSiege": 800},
    "business": {"boites": 100, "prixSiege": 700},
}

ETAPES_SUPPRESSION = [
    {"nom": "Suppression des boîtes aux lettres", "dureeS": 10},
    {"nom": "Suppression du domaine (Zimbra)", "dureeS": 8},
    {"nom": "Clore la facturation", "dureeS": 4},
]


def amont() -> zimbra.ZimbraSimule:
    return zimbra.choisir_zimbra()


STATUT_ZIMBRA = {"active": "active", "suspendue": "locked", "archivee": "closed"}


def attributs_boite(changement: dict[str, Any]) -> dict[str, str]:
    """Champs du contrat traduits en attributs de compte Zimbra ; `mfa` n'a pas d'équivalent
    sur l'édition libre et reste une consigne enregistrée."""
    attributs: dict[str, str] = {}
    if "statut" in changement:
        attributs["zimbraAccountStatus"] = STATUT_ZIMBRA[changement["statut"]]
    if "quotaGo" in changement:
        attributs["zimbraMailQuota"] = str(int(changement["quotaGo"] * 1024**3))
    if "nom" in changement:
        attributs["displayName"] = changement["nom"]
    return attributs


def palier(cle: str) -> dict:
    return PALIERS.get(cle, PALIERS["starter"])


@executeur("web.email.activate")
class ExecuteurMessagerieActivate(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        mess = await depot.obtenir(ctx, travail.cible_id or "")
        # `ZimbraReel` (SOAP admin, `httpx.post` synchrone) est déchargé via `asyncio.to_thread` :
        # même garde que `vms.service`, sans quoi un appel amont lent gèlerait la boucle asyncio
        # — donc l'API entière, tous tenants confondus.
        await asyncio.to_thread(amont().creer_domaine, mess.domaine)
        # Ne jamais affirmer SPF/DKIM/DMARC « valide » en dur : `ZimbraReel` ne les
        # configure pas automatiquement à la création du domaine (nécessite une
        # publication DNS manuelle, cf. `verifier_authentification`), seul `ZimbraSimule`
        # peut répondre « valide » sans rien avoir à faire. Interroger l'amont lui-même
        # pour que la fiche stockée corresponde toujours à l'état réel, simulé ou non.
        resultat = await asyncio.to_thread(amont().verifier_authentification, mess.domaine)
        await depot.modifier(
            ctx,
            mess.id,
            {
                "actif": True,
                "authentification": {
                    "spf": resultat.get("spf", "absent"),
                    "dkim": resultat.get("dkim", "absent"),
                    "dmarc": resultat.get("dmarc", ""),
                },
            },
        )


@executeur("web.email.deactivate")
class ExecuteurMessagerieDeactivate(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        mess = await depot.obtenir(ctx, travail.cible_id or "")
        # Zimbra OSE refuse `DeleteDomainRequest` tant qu'un compte/alias existe encore
        # dans le domaine (`account.domain.not.empty`) : on retire d'abord chaque boîte
        # connue, comme `zmprov deleteDomain` le ferait implicitement avec son option
        # de suppression en cascade — sans quoi le domaine reste orphelin en base Zimbra.
        for boite in mess.boites:
            await asyncio.to_thread(amont().supprimer_boite, mess.domaine, boite.adresse)
        await asyncio.to_thread(amont().supprimer_domaine, mess.domaine)
        await depot.supprimer(ctx, mess.id, logique=True)
