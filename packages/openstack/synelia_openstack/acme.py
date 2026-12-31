"""Autorité de certification, protocole ACME (RFC 8555) : commande, validation, émission, révocation.

Paire `AcmeSimule` / `AcmeReel` (bibliothèque `acme`, celle de Certbot). Le réel n'est choisi que
si l'annuaire de l'autorité est configuré :

- `SYNELIA_ACME_URL` : certificats gratuits, p. ex.
  `https://acme-v02.api.letsencrypt.org/directory` ;
- `SYNELIA_ACME_COMMERCIAL_URL`, `…_EAB_KID` et `…_EAB_HMAC` : autorité payante (offres DV et
  joker), dont le compte est rattaché par « external account binding ».

Une commande est un dictionnaire de chaînes que l'appelant range chiffré : elle survit d'une étape
d'un travail à l'autre, et au client qui met deux jours à poser son enregistrement DNS.

La clé de compte est dérivée de la clé maître : rien à stocker, et la réponse à un défi HTTP se
calcule depuis le jeton seul (`reponse_http`), sans que les processus aient à se parler."""

from __future__ import annotations

import base64
import hashlib
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from synelia_kernel import erreurs
from synelia_kernel.chiffrement import deriver
from synelia_kernel.ids import nouvel_id

ENV_URL = "SYNELIA_ACME_URL"
ENV_URL_COMMERCIAL = "SYNELIA_ACME_COMMERCIAL_URL"
ENV_EAB_KID = "SYNELIA_ACME_COMMERCIAL_EAB_KID"
ENV_EAB_HMAC = "SYNELIA_ACME_COMMERCIAL_EAB_HMAC"
# Résolveur (`ip` ou `ip:port`) qui vérifie les enregistrements ; vide : celui du système.
ENV_RESOLVEUR = "SYNELIA_ACME_RESOLVEUR"

ALGORITHME = "RSA-2048"
_ORDRE_P256 = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _cle_compte() -> ec.EllipticCurvePrivateKey:
    graine = int.from_bytes(deriver("acme-compte"))
    return ec.derive_private_key(graine % (_ORDRE_P256 - 1) + 1, ec.SECP256R1())


def reponse_http(jeton: str) -> str | None:
    """Ce que l'autorité doit lire sous `/.well-known/acme-challenge/<jeton>`. Répondre pour un
    jeton quelconque ne prouve rien pour personne d'autre : la valeur porte l'empreinte de notre
    compte, seul à pouvoir s'en servir."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", jeton):
        return None
    n = _cle_compte().public_key().public_numbers()
    x, y = (base64.urlsafe_b64encode(v.to_bytes(32)).rstrip(b"=").decode() for v in (n.x, n.y))
    jwk = f'{{"crv":"P-256","kty":"EC","x":"{x}","y":"{y}"}}'  # ordre imposé par la RFC 7638
    empreinte = base64.urlsafe_b64encode(hashlib.sha256(jwk.encode()).digest()).rstrip(b"=")
    return f"{jeton}.{empreinte.decode()}"


def lire(chaine: str) -> dict[str, Any]:
    """Ce que dit vraiment le certificat émis (le premier de la chaîne)."""
    c = x509.load_pem_x509_certificate(chaine.encode())
    emetteur = [
        *c.issuer.get_attributes_for_oid(NameOID.ORGANIZATION_NAME),
        *c.issuer.get_attributes_for_oid(NameOID.COMMON_NAME),
    ]
    return {
        "emis_le": c.not_valid_before_utc.date(),
        "expire": c.not_valid_after_utc.date(),
        "emetteur": str(emetteur[0].value) if emetteur else "",
    }


def _demande(noms: list[str]) -> tuple[str, str]:
    """(clé privée, demande de signature), en PEM."""
    cle = rsa.generate_private_key(65537, 2048)
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([]))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in noms]), False)
        .sign(cle, hashes.SHA256())
    )
    pem = cle.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return pem.decode(), csr.public_bytes(serialization.Encoding.PEM).decode()


class AcmeSimule:
    reel = False

    def commander(self, noms: list[str], methode: str, jours: int) -> dict[str, Any]:
        """Ouvre la commande. `defis` : ce qu'il faut publier, un par nom à prouver."""
        cle, csr = _demande(noms)
        defis = [
            {
                "hote": n.removeprefix("*."),
                "nom": f"_acme-challenge.{n.removeprefix('*.')}",
                "jeton": nouvel_id(),
                "valeur": nouvel_id(),
            }
            for n in noms
        ]
        return {"url": "", "cle": cle, "csr": csr, "jours": jours, "defis": defis}

    def ouverte(self, commande: dict[str, Any]) -> bool:
        """La commande peut-elle encore aboutir ? Une validation refusée la perd pour de bon."""
        return True

    def visible(self, defi: dict[str, str]) -> bool:
        """L'enregistrement TXT est-il publié ?"""
        return True

    def valider(self, commande: dict[str, Any]) -> None:
        """Demande la vérification et attend le verdict."""

    def emettre(self, commande: dict[str, Any]) -> str:
        """La chaîne PEM du certificat, l'hôte d'abord."""
        cle: Any = serialization.load_pem_private_key(commande["cle"].encode(), None)
        csr = x509.load_pem_x509_csr(commande["csr"].encode())
        debut = datetime.now(UTC)
        certificat = (
            x509.CertificateBuilder()
            .subject_name(csr.subject)
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Simulation")]))
            .public_key(cle.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(debut)
            .not_valid_after(debut + timedelta(days=commande["jours"]))
            .add_extension(csr.extensions[0].value, False)
            .sign(cle, hashes.SHA256())
        )
        return certificat.public_bytes(serialization.Encoding.PEM).decode()

    def revoquer(self, chaine: str) -> None:
        return None


class AcmeReel(AcmeSimule):
    """Chaque appel est synchrone et peut attendre l'autorité : à décharger (`to_thread`)."""

    reel = True

    def __init__(self, url: str, eab: tuple[str, str] | None = None) -> None:
        self.url, self.eab = url, eab

    @contextmanager
    def _client(self) -> Iterator[Any]:
        """Un client dont le compte existe ; toute erreur du protocole en ressort lisible."""
        import josepy
        import requests
        from acme import client, errors, messages

        try:
            jwk = josepy.JWKEC(key=josepy.ComparableECKey(_cle_compte()))
            net = client.ClientNetwork(jwk, alg=josepy.ES256, user_agent="synelia-cloud")
            c = client.ClientV2(client.ClientV2.get_directory(self.url, net), net)
            rattachement = {}
            if self.eab:
                rattachement["external_account_binding"] = (
                    messages.ExternalAccountBinding.from_data(
                        jwk.public_key(), self.eab[0], self.eab[1], c.directory
                    )
                )
            try:
                c.new_account(
                    messages.NewRegistration(terms_of_service_agreed=True, **rattachement)
                )
            except errors.ConflictError as existe:
                net.account = messages.RegistrationResource(
                    uri=existe.location, body=messages.Registration()
                )
            yield c
        except errors.ValidationError as exc:
            motifs = [
                f"{a.body.identifier.value} : {d.error.detail or d.error.typ}"
                for a in exc.failed_authzrs
                for d in a.body.challenges
                if d.error is not None
            ]
            raise erreurs.conflit(
                f"L'autorité n'a pas pu vérifier le domaine. {' ; '.join(motifs)}",
                code="validation_refusee",
            ) from exc
        except errors.TimeoutError as exc:
            raise erreurs.amont_indisponible(
                "acme", "L'autorité de certification n'a pas répondu dans le délai."
            ) from exc
        except errors.IssuanceError as exc:
            raise erreurs.amont_indisponible("acme", str(exc.error.detail or exc.error)) from exc
        except messages.Error as exc:
            raise erreurs.amont_indisponible(
                "acme", f"Refus de l'autorité : {exc.detail or exc.typ}"
            ) from exc
        except (errors.Error, requests.RequestException, ValueError) as exc:
            raise erreurs.amont_indisponible(
                "acme", f"Autorité de certification injoignable : {str(exc)[:200]}"
            ) from exc

    @staticmethod
    def _type(methode: str) -> Any:
        from acme import challenges

        return challenges.DNS01 if methode == "dns" else challenges.HTTP01

    def _lire(self, c: Any, commande: dict[str, Any]) -> Any:
        """La commande telle que l'autorité la connaît maintenant."""
        from acme import messages

        corps = messages.Order.from_json(c._post_as_get(commande["url"]).json())  # noqa: SLF001
        return messages.OrderResource(
            uri=commande["url"], body=corps, csr_pem=commande["csr"].encode()
        )

    def commander(self, noms: list[str], methode: str, jours: int) -> dict[str, Any]:
        cle, csr = _demande(noms)
        type_ = self._type(methode)
        with self._client() as c:
            ordre = c.new_order(csr.encode())
            defis = []
            for a in ordre.authorizations:
                # Un nom prouvé récemment n'est pas redemandé.
                if a.body.status.name == "valid":
                    continue
                hote = a.body.identifier.value
                corps = next((x for x in a.body.challenges if isinstance(x.chall, type_)), None)
                if corps is None:
                    raise erreurs.non_porte(
                        f"L'autorité ne propose pas la validation {methode.upper()} pour {hote}."
                    )
                defis.append(
                    {
                        "hote": hote,
                        "nom": f"_acme-challenge.{hote}",
                        "jeton": corps.chall.encode("token"),
                        "valeur": corps.chall.validation(c.net.key),
                    }
                )
        return {
            "url": ordre.uri,
            "cle": cle,
            "csr": csr,
            "jours": jours,
            "methode": methode,
            "defis": defis,
        }

    def ouverte(self, commande: dict[str, Any]) -> bool:
        from acme import messages

        with self._client() as c:
            try:
                return self._lire(c, commande).body.status.name != "invalid"
            except messages.Error:  # commande expirée, oubliée, ou d'un autre compte
                return False

    def visible(self, defi: dict[str, str]) -> bool:
        import dns.exception
        import dns.resolver

        if adresse := os.environ.get(ENV_RESOLVEUR):
            resolveur = dns.resolver.Resolver(configure=False)
            ip, _, port = adresse.partition(":")
            resolveur.nameservers, resolveur.port = [ip], int(port or 53)
        else:
            resolveur = dns.resolver.Resolver()
        try:
            reponses = resolveur.resolve(defi["nom"], "TXT", lifetime=10)
        except dns.exception.DNSException:
            return False
        return any(b"".join(r.strings).decode(errors="replace") == defi["valeur"] for r in reponses)

    def valider(self, commande: dict[str, Any]) -> None:
        type_ = self._type(commande["methode"])
        with self._client() as c:
            ordre = self._lire(c, commande)
            for url in ordre.body.authorizations:
                a = c._authzr_from_response(c._post_as_get(url), uri=url)  # noqa: SLF001
                for corps in a.body.challenges:
                    if (
                        a.body.status.name == "pending"
                        and corps.status.name == "pending"
                        and isinstance(corps.chall, type_)
                    ):
                        c.answer_challenge(corps, corps.chall.response(c.net.key))
            c.poll_authorizations(ordre, datetime.now() + timedelta(seconds=120))

    def emettre(self, commande: dict[str, Any]) -> str:
        with self._client() as c:
            ordre = self._lire(c, commande)
            # Rejeu après une coupure : la commande a pu être finalisée sans que la chaîne soit lue.
            if ordre.body.status.name == "ready":
                c.begin_finalization(ordre)
            fini = c.poll_finalization(ordre, datetime.now() + timedelta(seconds=120))
        return fini.fullchain_pem

    def revoquer(self, chaine: str) -> None:
        from acme import messages

        certificat = x509.load_pem_x509_certificate(chaine.encode())
        with self._client() as c:
            try:
                c.revoke(certificat, 5)  # cessationOfOperation
            except messages.Error as exc:
                if exc.code != "alreadyRevoked":
                    raise


def choisir_acme(commercial: bool = False) -> AcmeSimule:
    if commercial:
        if url := os.environ.get(ENV_URL_COMMERCIAL):
            kid, hmac = os.environ.get(ENV_EAB_KID), os.environ.get(ENV_EAB_HMAC)
            return AcmeReel(url, (kid, hmac) if kid and hmac else None)
        return AcmeSimule()
    url = os.environ.get(ENV_URL)
    return AcmeReel(url) if url else AcmeSimule()
