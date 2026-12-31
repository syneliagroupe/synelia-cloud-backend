"""Registrar : disponibilité, commande, transfert, renouvellement, code-auth."""

from __future__ import annotations

import hashlib
import os
import time
from datetime import date
from typing import Any, Literal, NamedTuple

import httpx
from synelia_kernel import erreurs
from synelia_kernel.ids import jeton_opaque, nouvel_id

ENV_URL = "SYNELIA_REGISTRAR_URL"
ENV_APPKEY = "SYNELIA_OVH_APPKEY"
ENV_APPSECRET = "SYNELIA_OVH_APPSECRET"
ENV_CONSUMERKEY = "SYNELIA_OVH_CONSUMERKEY"

OCCUPES = {"google.com", "synelia.ci"}


class Suivi(NamedTuple):
    """Où en est une commande passée : le registre répond en minutes (création) ou en jours
    (transfert), jamais dans la réponse à la commande."""

    etat: Literal["en_cours", "termine", "echec"]
    message: str = ""


class CommandeIncertaine(erreurs.AppError):
    """La validation du panier n'a pas eu de réponse exploitable : la commande existe peut-être.
    Ne jamais recommander sans vérification, elle serait payée deux fois."""

    def __init__(self) -> None:
        super().__init__(
            "commande_incertaine",
            424,
            "Le registrar n'a pas confirmé la commande. Le support doit vérifier si elle existe "
            "avant toute nouvelle tentative.",
            integration="registrar",
        )


class RegistrarSimule:
    def verifier(self, nom: str) -> bool:
        return nom.lower() not in OCCUPES

    def commander(self, nom: str, duree_annees: int) -> dict[str, Any]:
        return {
            "id": f"dom-{nouvel_id()[:8]}",
            "code_auth": jeton_opaque(12),
            "expiration": duree_annees,
        }

    def transferer(self, nom: str, code_auth: str) -> dict[str, Any]:
        return {"id": f"dom-{nouvel_id()[:8]}", "code_auth": jeton_opaque(12)}

    def suivre(self, nom: str, commande_id: str, *, transfert: bool) -> Suivi:
        return Suivi("termine")

    def expiration(self, nom: str) -> date | None:
        """Échéance connue du registre, ou `None` si l'amont ne la donne pas."""
        return None

    def renouveler(self, nom: str, duree_annees: int) -> None:
        return None

    def code_auth(self, nom: str) -> dict[str, Any]:
        return {"code": jeton_opaque(12), "expire_heures": 24}

    def configurer_enregistrements_entree(
        self, domaine: str, ip_apex: str, cname_wildcard: str, *, ttl: int = 3600
    ) -> None:
        """No-op simulé — les tests ne touchent pas OVH DNS."""
        return None

    def domaine_sous_gestion(self, nom: str) -> bool:
        # Simulé : pas d'API OVH, on laisse `configurer_enregistrements_entree` no-op s'exécuter.
        return True

    def domaine_du_compte(self, nom: str) -> bool:
        return False

    def poser_txt(self, zone: str, sous_domaine: str, valeur: str) -> str:
        return ""

    def retirer_txt(self, zone: str, id_: str) -> None:
        return None


class RegistrarOvh(RegistrarSimule):
    """Registrar réel via l'API OVH (signature applicative), branché seulement
    quand `SYNELIA_REGISTRAR_URL` (endpoint régional, ex. https://eu.api.ovh.com/1.0)
    et les trois identifiants OVH sont posés."""

    def __init__(self) -> None:
        self.base = os.environ[ENV_URL].rstrip("/")
        self.appkey = os.environ[ENV_APPKEY]
        self.appsecret = os.environ[ENV_APPSECRET]
        self.consumerkey = os.environ[ENV_CONSUMERKEY]

    def _decalage(self) -> int:
        # OVH exige un timestamp proche de l'horloge serveur ; l'API expose /auth/time.
        try:
            r = httpx.get(f"{self.base}/auth/time", timeout=10)
            return int(r.text) - int(time.time())
        except httpx.HTTPError:
            return 0

    def _requete(
        self,
        methode: str,
        chemin: str,
        corps: dict[str, Any] | None = None,
        *,
        accepter_400: bool = False,
        accepter_404: bool = False,
        commande: bool = False,
    ) -> Any:
        import json as _json

        url = f"{self.base}{chemin}"
        # Séparateurs compacts : doivent matcher octet pour octet ce qu'on envoie sur
        # le fil (httpx sérialise `json=` sans espaces), sinon OVH renvoie "Invalid
        # signature" dès que le corps a plus d'une clé.
        corps_octets = (
            _json.dumps(corps, separators=(",", ":")).encode() if corps is not None else b""
        )
        horodatage = str(int(time.time()) + self._decalage())
        a_signer = "+".join(
            [self.appsecret, self.consumerkey, methode, url, corps_octets.decode(), horodatage]
        )
        signature = "$1$" + hashlib.sha1(a_signer.encode()).hexdigest()  # noqa: S324 — schéma OVH imposé
        entetes = {
            "X-Ovh-Application": self.appkey,
            "X-Ovh-Consumer": self.consumerkey,
            "X-Ovh-Signature": signature,
            "X-Ovh-Timestamp": horodatage,
            "Content-Type": "application/json",
        }
        try:
            r = httpx.request(
                methode,
                url,
                headers=entetes,
                content=corps_octets if corps is not None else None,
                timeout=30,
            )
        except httpx.HTTPError as exc:
            if commande:
                raise CommandeIncertaine from exc
            raise erreurs.amont_indisponible("registrar", str(exc)) from exc
        if r.status_code >= 400:
            if accepter_400 and r.status_code == 400:
                return None
            if accepter_404 and r.status_code == 404:
                return None
            if commande and r.status_code >= 500:
                raise CommandeIncertaine
            raise erreurs.amont_indisponible("registrar", f"HTTP {r.status_code}: {r.text[:300]}")
        return r.json() if r.content else None

    def _ouvrir_panier(self) -> str:
        panier_id = self._requete("POST", "/order/cart", {"ovhSubsidiary": "FR"})["cartId"]
        self._requete("POST", f"/order/cart/{panier_id}/assign")
        return panier_id

    def _offre(self, panier_id: str, nom: str, action: str) -> dict[str, Any] | None:
        """L'offre au tarif courant pour `action` (`create` ou `transfer`), sinon `None`.

        OVH répond `orderable: true` aussi pour un domaine déjà enregistré ailleurs — `action`
        vaut alors "transfer". Sans ce filtre, un domaine pris (ex. google.com) ressortait
        "disponible". Les tarifs premium ou de revente sont écartés : le prix affiché au client
        est celui de l'extension, pas celui du nom."""
        offres = self._requete(
            "GET",
            f"/order/cart/{panier_id}/domain?domain={nom}&exclusiveOption=false",
            # OVH renvoie 400 pour certains TLD/noms (ex. `.ci` via panier FR) : pas d'offre,
            # pas une panne registrar (évite un 424 trompeur sur `/disponibilite`).
            accepter_400=True,
        )
        for offre in offres or []:
            tarif = offre.get("pricingMode") or f"{action}-default"
            if (
                offre.get("orderable")
                and offre.get("action") == action
                and tarif == f"{action}-default"
            ):
                return offre
        return None

    def verifier(self, nom: str) -> bool:
        panier_id = self._ouvrir_panier()
        try:
            return self._offre(panier_id, nom, "create") is not None
        finally:
            self._requete("DELETE", f"/order/cart/{panier_id}")

    def _passer_commande(
        self, nom: str, action: str, duree_annees: int, configuration: dict[str, Any]
    ) -> str:
        """Flux panier→checkout OVH réel (paiement débité sur le compte). Aucun appel n'est
        déclenché sans demande explicite en amont dans le module métier."""
        panier_id = self._ouvrir_panier()
        if self._offre(panier_id, nom, action) is None:
            raise erreurs.conflit(
                f"« {nom} » n'est pas transférable au tarif courant : vérifiez qu'il est "
                "déverrouillé chez votre bureau d'enregistrement actuel."
                if action == "transfer"
                else f"« {nom} » n'est plus disponible à l'enregistrement au tarif courant.",
                code="domaine_non_commandable",
            )
        item = self._requete(
            "POST",
            f"/order/cart/{panier_id}/domain",
            {"domain": nom, "duration": f"P{duree_annees}Y"},
        )
        chemin_item = f"/order/cart/{panier_id}/item/{item['itemId']}"
        demandees = {
            c["label"] for c in self._requete("GET", f"{chemin_item}/requiredConfiguration") or []
        }
        for label, valeur in configuration.items():
            if label in demandees or label == "AUTH_INFO":
                self._requete(
                    "POST", f"{chemin_item}/configuration", {"label": label, "value": valeur}
                )
        commande = self._requete(
            "POST",
            f"/order/cart/{panier_id}/checkout",
            {"autoPayWithPreferredPaymentMethod": True, "waiveRetractationPeriod": True},
            commande=True,
        )
        if not (commande or {}).get("orderId"):
            raise CommandeIncertaine
        return str(commande["orderId"])

    def commander(self, nom: str, duree_annees: int) -> dict[str, Any]:
        return {
            "id": self._passer_commande(nom, "create", duree_annees, {"OWNER_LEGAL_AGE": True}),
            "code_auth": None,
            "expiration": duree_annees,
        }

    def transferer(self, nom: str, code_auth: str) -> dict[str, Any]:
        # `KEEP_DNS` : le site du client reste servi par ses serveurs de noms actuels.
        configuration = {"AUTH_INFO": code_auth, "KEEP_DNS": True, "OWNER_LEGAL_AGE": True}
        return {"id": self._passer_commande(nom, "transfer", 1, configuration), "code_auth": None}

    def suivre(self, nom: str, commande_id: str, *, transfert: bool) -> Suivi:
        """Commande livrée ≠ domaine acquis : la livraison ouvre une tâche `DomainCreate` ou
        `DomainIncomingTransfer`, et c'est elle qui dit quand le registre a tranché."""
        statut = self._requete("GET", f"/me/order/{commande_id}/status")
        if statut in ("cancelled", "cancelling"):
            return Suivi("echec", "La commande a été annulée par le registrar.")
        if statut != "delivered":
            return Suivi("en_cours", "Commande en cours de traitement par le registrar.")
        fonction = "DomainIncomingTransfer" if transfert else "DomainCreate"
        ids = self._requete("GET", f"/me/task/domain?domain={nom}&function={fonction}")
        if not ids:
            if not transfert and self.domaine_sous_gestion(nom):
                return Suivi("termine")
            return Suivi("en_cours", "Commande livrée, demande au registre en préparation.")
        tache = self._requete("GET", f"/me/task/domain/{max(ids)}")
        if tache["status"] == "done":
            return Suivi("termine")
        if tache["status"] == "cancelled":
            return Suivi("echec", tache.get("comment") or "Demande annulée par le registre.")
        if tache["status"] == "error":
            # Pas un échec : OVH relance la tâche, ou le support la corrige. Recommander
            # paierait une seconde fois.
            return Suivi("en_cours", f"Bloqué chez le registre : {tache.get('comment') or '—'}")
        return Suivi("en_cours", "Demande transmise, en attente du registre.")

    def expiration(self, nom: str) -> date | None:
        infos = self._requete("GET", f"/domain/{nom}/serviceInfos", accepter_404=True) or {}
        brute = infos.get("expiration")
        return date.fromisoformat(brute[:10]) if brute else None

    def renouveler(self, nom: str, duree_annees: int) -> None:
        self._requete("POST", f"/domain/{nom}/serviceInfos/renew", {"period": duree_annees * 12})

    def code_auth(self, nom: str) -> dict[str, Any]:
        verrou = self._requete("GET", f"/domain/{nom}")["transferLockStatus"]
        if verrou in ("locked", "locking"):
            self._requete("PUT", f"/domain/{nom}", {"transferLockStatus": "unlocked"})
        if verrou in ("locked", "locking", "unlocking"):
            raise erreurs.conflit(
                "Le verrou de transfert est en cours de levée chez le registrar. "
                "Redemandez le code dans quelques minutes.",
                code="verrou_en_cours",
            )
        return {"code": self._requete("GET", f"/domain/{nom}/authInfo")}

    def domaine_sous_gestion(self, nom: str) -> bool:
        zone = nom.strip().lower().rstrip(".")
        return self._requete("GET", f"/domain/{zone}", accepter_404=True) is not None

    def domaine_du_compte(self, nom: str) -> bool:
        return self.domaine_sous_gestion(nom)

    def configurer_enregistrements_entree(
        self, domaine: str, ip_apex: str, cname_wildcard: str, *, ttl: int = 3600
    ) -> None:
        """Apex `@` → IP publique edge ; wildcard `*` → CNAME (vhost dev01).

        Les domaines OVH arrivent avec un A `@` et un A/CNAME `www` (parking) : on retire `www`
        pour éviter un conflit avec le wildcard `*`."""
        zone = domaine.strip().lower().rstrip(".")
        cname_cible = cname_wildcard.strip().rstrip(".") + "."
        self._supprimer_sous_domaine_zone_ovh(zone, "www")
        self._upsert_enregistrement_zone_ovh(zone, "A", "", ip_apex.strip(), ttl)
        self._upsert_enregistrement_zone_ovh(zone, "CNAME", "*", cname_cible, ttl)
        self._requete("POST", f"/domain/zone/{zone}/refresh")

    def poser_txt(self, zone: str, sous_domaine: str, valeur: str) -> str:
        """Ajoute un TXT sans toucher à ses voisins ; rend l'identifiant qui le retirera."""
        r = self._requete(
            "POST",
            f"/domain/zone/{zone}/record",
            {"fieldType": "TXT", "subDomain": sous_domaine, "target": valeur, "ttl": 60},
        )
        self._requete("POST", f"/domain/zone/{zone}/refresh")
        return str(r["id"])

    def retirer_txt(self, zone: str, id_: str) -> None:
        self._requete("DELETE", f"/domain/zone/{zone}/record/{id_}", accepter_404=True)
        self._requete("POST", f"/domain/zone/{zone}/refresh")

    def _supprimer_sous_domaine_zone_ovh(self, zone: str, sub_domain: str) -> None:
        """Supprime tous les enregistrements OVH d'un sous-domaine (ex. `www` par défaut)."""
        from urllib.parse import quote

        for field_type in ("A", "AAAA", "CNAME", "TXT", "MX", "NS", "SRV", "CAA"):
            chemin_liste = (
                f"/domain/zone/{zone}/record?fieldType={quote(field_type)}"
                f"&subDomain={quote(sub_domain, safe='')}"
            )
            ids = self._requete("GET", chemin_liste) or []
            for record_id in ids:
                self._requete("DELETE", f"/domain/zone/{zone}/record/{record_id}")

    def _upsert_enregistrement_zone_ovh(
        self, zone: str, field_type: str, sub_domain: str, target: str, ttl: int
    ) -> None:
        from urllib.parse import quote

        chemin_liste = (
            f"/domain/zone/{zone}/record?fieldType={quote(field_type)}"
            f"&subDomain={quote(sub_domain, safe='')}"
        )
        ids = self._requete("GET", chemin_liste)
        corps = {
            "fieldType": field_type,
            "subDomain": sub_domain,
            "target": target,
            "ttl": ttl,
        }
        if ids:
            self._requete("PUT", f"/domain/zone/{zone}/record/{ids[0]}", corps)
        else:
            self._requete("POST", f"/domain/zone/{zone}/record", corps)


def choisir_registrar() -> RegistrarSimule:
    """Le réel seulement quand un partenaire est configuré — partout ailleurs
    (lab y compris, aucune URL partenaire posée) le simulé, explicitement."""
    if os.environ.get(ENV_URL) and os.environ.get(ENV_APPKEY):
        return RegistrarOvh()
    return RegistrarSimule()
