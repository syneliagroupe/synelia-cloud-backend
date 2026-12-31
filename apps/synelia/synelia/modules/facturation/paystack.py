"""Paiement Paystack : carte et mobile money (Orange Money, MTN MoMo, Wave).

Deux chemins mènent au même paiement, et c'est volontaire : le webhook Paystack peut ne
jamais atteindre dev01 (URL de labo, pas de domaine public stable garanti), donc le callback
du popup Inline.js appelle aussi `/verifier/{reference}` côté serveur (qui revérifie auprès de
Paystack avec la clé secrète, jamais en faisant confiance au client) — la démo marche même si
le webhook n'arrive jamais. Idempotent des deux côtés : une facture déjà `payee` ne l'est pas
deux fois.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from synelia_contract import modeles as m
from synelia_db import rls
from synelia_db.modeles import Audit, Organisation, Ressource
from synelia_db.session import fabrique
from synelia_kernel import erreurs
from synelia_kernel.config import reglages
from synelia_kernel.journal import journal

from synelia.audit import journaliser
from synelia.depot import Depot
from synelia.deps.contexte import Principal
from synelia.modules.facturation.cycle import _prevenir
from synelia.modules.facturation.service import net_a_payer

log = journal("paystack")

_SEPARATEUR = "--"
_PREFIXE = "SYN"
_MARQUEUR_PREPAIEMENT = "PREPAIE"
STATUTS_PAYABLES = ("emise", "impayee")
_NAMESPACE_PREPAIEMENT = uuid.UUID("f0d1f7f4-3f6a-4b9a-9c9a-4a3f6a4b9a9c")


def cle_secrete() -> str | None:
    return os.environ.get("PAYSTACK_SECRET_KEY")


def simule() -> bool:
    """Démo et e2e sans infrastructure (`tools/e2e/api.sh`) : un prépaiement est accepté sans
    passer par Paystack. Exige le réglage explicite `SYNELIA_SIMULER_SOCLES` — pas seulement
    l'amont simulé, où retombe un déploiement à qui il manque ses identifiants OpenStack — et
    jamais avec une clé configurée."""
    from synelia_kernel.config import reglages

    r = reglages()
    return not cle_secrete() and r.simuler_socles and r.fournisseur == "simule"


def verifier_signature(corps_brut: bytes, signature: str | None) -> bool:
    secret = cle_secrete()
    if not secret or not signature:
        return False
    attendu = hmac.new(secret.encode(), corps_brut, hashlib.sha512).hexdigest()
    return hmac.compare_digest(attendu, signature)


def generer_reference(org_id: str, facture_id: str) -> str:
    # Séparateur double tiret : les identifiants (org-…, fa-…) n'en contiennent
    # jamais, ce qui permet de les retrouver sans ambiguïté au retour.
    # token_hex, pas token_urlsafe : ce dernier peut produire un `-`, ce qui casserait le
    # découpage sur `--` au retour.
    return _SEPARATEUR.join([_PREFIXE, org_id, facture_id, secrets.token_hex(6)])


def generer_reference_prepaiement(org_id: str, montant: int) -> str:
    """Paiement exigé avant qu'aucune ressource — Espace Cloud, domaine — n'existe : pas de
    facture à référencer, le montant attendu voyage donc dans la référence elle-même (`.`,
    jamais produit par `token_hex` ni par un identifiant, ne collisionne pas avec `--`).
    Paystack rejette une référence contenant un caractère hors `[a-zA-Z0-9.=-]` (« Invalid
    character in transaction reference ») : `:` en faisait partie, `.` est accepté."""
    marqueur = f"{_MARQUEUR_PREPAIEMENT}.{montant}"
    return _SEPARATEUR.join([_PREFIXE, org_id, marqueur, secrets.token_hex(6)])


def _decoder_reference(reference: str) -> tuple[str, str] | None:
    morceaux = reference.split(_SEPARATEUR)
    if len(morceaux) != 4 or morceaux[0] != _PREFIXE:
        return None
    return morceaux[1], morceaux[2]


@dataclass
class _ContexteService:
    """Contexte minimal pour un traitement hors requête HTTP (webhook, tâche planifiée) :
    seuls `session`, `reglages` et `principal.org_id` sont lus par `Depot`/`journaliser`."""

    session: Any
    reglages: Any
    org_id_force: str

    request: Any = None
    correlation_id: str = "paystack"
    langue: str = "fr"

    def __post_init__(self) -> None:
        self.principal = Principal(
            utilisateur_id=None,
            email="paystack@synelia.cloud",
            nom="Paystack",
            org_id=self.org_id_force,
            role="systeme",
            equipe=True,
            role_equipe="operateur",
        )

    @property
    def org_id(self) -> str:
        return self.org_id_force

    @property
    def ip(self) -> str | None:
        # `journaliser()` (synelia.audit) lit `ctx.ip` sans garde — un webhook n'a pas de
        # requête HTTP entrante à qui l'attribuer. Constaté en direct : un paiement réel
        # confirmé plantait quand même, cette fois sur `AttributeError` plutôt que sur la
        # troncature de l'id (voir le commentaire sur `id_ecriture` plus haut).
        return None


async def _reference_deja_au_journal(session: Any, org_id: str, facture_id: str, ref: str) -> bool:
    """Paiements d'avant l'identifiant déterministe : seule leur ligne d'audit porte la
    référence. Sans ce contrôle, revérifier une vieille référence la ferait compter deux fois."""
    q = select(Audit.details).where(
        Audit.org_id == org_id,
        Audit.action == "facture.paiement",
        Audit.cible_id == facture_id,
    )
    return any((d or {}).get("reference") == ref for d in (await session.execute(q)).scalars())


async def enregistrer_paiement(
    org_id: str, facture_id: str | None, montant: int | None, *, moyen: str, reference: str
) -> bool:
    """Range un paiement déjà vérifié : solde la facture, ou recharge le prépayé sans facture.
    `montant` à `None` : démo simulée, le montant de la facture fait foi. Renvoie True si le
    paiement est enregistré, maintenant ou lors d'un appel précédent.

    Idempotent : l'écriture porte un `id` déduit de la référence, donc une seconde confirmation
    (webhook et callback client, appelés tous deux à dessein) heurte la clé primaire. UUID5 et
    non la référence elle-même, trop longue pour `ressources.id` (36 caractères)."""
    jeton = rls.org_id_transaction.set(org_id)
    try:
        async with fabrique()() as session:
            ctx = _ContexteService(session=session, reglages=reglages(), org_id_force=org_id)
            ecriture_id = str(uuid.uuid5(_NAMESPACE_PREPAIEMENT, reference))
            if await session.get(Ressource, ecriture_id) is not None:
                return True
            depot: Depot[m.Facture] = Depot("facture", m.Facture)
            facture = None
            if facture_id is None:
                if await session.get(Organisation, org_id) is None:
                    return False
            else:
                # Verrou de ligne : deux références de la même facture ne la soldent pas deux fois.
                await session.execute(
                    select(Ressource.id).where(Ressource.id == facture_id).with_for_update()
                )
                facture = await depot.trouver(ctx, facture_id)
                if facture is None:
                    log.warning("paystack.facture_inconnue", reference=reference)
                    return False
                if await _reference_deja_au_journal(session, org_id, facture_id, reference):
                    return True
                if montant is not None and montant != net_a_payer(facture):
                    log.warning(
                        "paystack.montant_incoherent",
                        facture_id=facture_id,
                        attendu=net_a_payer(facture),
                        recu=montant,
                    )
                    return False
            solde = facture is not None and facture.statut in STATUTS_PAYABLES
            montant = montant if montant is not None else (net_a_payer(facture) if facture else 0)
            if solde:
                assert facture is not None
                libelle = f"Paiement Paystack facture {facture.numero}"
                await depot.definir_statut(ctx, facture.id, "payee", moyen=moyen)
            elif facture is not None:
                # Facture réglée ou annulée entre-temps : l'argent est reçu, il va au prépayé.
                libelle = f"Trop-perçu facture {facture.numero}"
            else:
                libelle = "Prépaiement Paystack"
            session.add(
                Ressource(
                    id=ecriture_id,
                    org_id=org_id,
                    type="ecriture",
                    nom=libelle,
                    donnees={
                        "id": ecriture_id,
                        "orgId": org_id,
                        "libelle": libelle,
                        # Seul un `credit` compte dans le solde prépayé.
                        "type": "paiement" if solde else "credit",
                        "montant": montant,
                    },
                )
            )
            try:
                await session.flush()
            except IntegrityError:
                await session.rollback()
                log.info("paystack.deja_enregistre", reference=reference)
                return True
            await journaliser(
                ctx,
                action="facture.paiement" if solde else "prepaiement.paystack",
                cible_type="facture" if solde else "ecriture",
                cible_id=facture_id if solde else ecriture_id,
                details={
                    "fournisseur": "paystack",
                    "reference": reference,
                    "moyen": moyen,
                    "montant": montant,
                },
            )
            await session.commit()
            log.info("paystack.paiement_enregistre", facture_id=facture_id, reference=reference)
            if solde and facture is not None:
                await _prevenir(
                    ctx,
                    org_id,
                    facture.model_dump(mode="json"),
                    f"Paiement reçu : facture {facture.numero}",
                    f"Nous avons bien reçu le paiement de la facture {facture.numero}, d'un "
                    f"montant de {net_a_payer(facture)} {facture.devise}.",
                )
            return True
    finally:
        rls.org_id_transaction.reset(jeton)


_MOYEN_PAR_CANAL = {
    "card": "carte",
    "mobile_money": "orange_money",  # canal générique Paystack ; l'opérateur exact
    "bank_transfer": "virement",  # (Orange/MTN/Wave) n'est pas distingué par l'API.
}


async def traiter_evenement_charge_reussie(donnees: dict[str, Any]) -> bool:
    """Enregistre une transaction lue chez Paystack. True si elle est comptée."""
    reference = donnees.get("reference", "")
    decode = _decoder_reference(reference)
    if decode is None:
        log.warning("paystack.reference_inconnue", reference=reference)
        return False
    org_id, cible = decode
    if donnees.get("status") != "success":
        return False
    moyen = _MOYEN_PAR_CANAL.get(donnees.get("channel", "card"), "carte")
    simulee = bool(donnees.get("simule")) and simule()
    # Le navigateur choisit la devise du popup : 5 000 d'une autre monnaie ne sont pas 5 000 FCFA.
    if not simulee and donnees.get("currency") != "XOF":
        log.warning("paystack.devise_refusee", reference=reference, devise=donnees.get("currency"))
        return False
    montant = int(donnees.get("amount") or 0) // 100
    if cible.startswith(f"{_MARQUEUR_PREPAIEMENT}."):
        attendu = cible.split(".", 1)[1]
        if montant <= 0 or str(montant) != attendu:
            log.warning("paystack.montant_incoherent_prepaiement", attendu=attendu, recu=montant)
            return False
        return await enregistrer_paiement(org_id, None, montant, moyen=moyen, reference=reference)
    return await enregistrer_paiement(
        org_id, cible, None if simulee else montant, moyen=moyen, reference=reference
    )


async def regler_en_simulation(reference: str) -> None:
    """Routes de paiement direct (`/paiement`, `/prepaye/rechargement`) : elles n'encaissent
    rien, donc ne soldent rien hors de la démo simulée. Le vrai chemin passe par la fenêtre
    Paystack, dont la transaction est revérifiée."""
    if not simule():
        raise erreurs.validation(
            "Aucun moyen de paiement enregistré ne peut être débité directement : ouvrez le "
            "paiement en ligne.",
            code="paiement_en_ligne_requis",
        )
    donnees = await verifier_aupres_de_paystack(reference)
    if donnees is None or not await traiter_evenement_charge_reussie(donnees):
        raise erreurs.conflit("Le paiement n'a pas pu être enregistré.", code="paiement_refuse")


async def verifier_aupres_de_paystack(reference: str) -> dict[str, Any] | None:
    """Rappelle Paystack avec la clé secrète plutôt que de faire confiance au popup côté
    client — c'est ce qui rend `/verifier/{reference}` sûr à exposer sans signature."""
    secret = cle_secrete()
    if simule():
        decode = _decoder_reference(reference)
        if decode is None:
            return None
        if not decode[1].startswith(f"{_MARQUEUR_PREPAIEMENT}."):  # une facture
            return {"reference": reference, "status": "success", "simule": True}
        montant = int(decode[1].split(".", 1)[1])
        return {
            "reference": reference,
            "status": "success",
            "amount": montant * 100,
            "simule": True,
        }
    if not secret:
        return None
    async with httpx.AsyncClient(timeout=10) as client:
        rep = await client.get(
            f"https://api.paystack.co/transaction/verify/{reference}",
            headers={"Authorization": f"Bearer {secret}"},
        )
    if rep.status_code != 200:
        return None
    corps = rep.json()
    if not corps.get("status"):
        return None
    return corps.get("data")


def horodatage_utc() -> str:
    return datetime.now(UTC).isoformat()
