"""`RegistrarOvh` contre une API OVH bouchonnée : aucun appel réseau, aucune commande."""

from __future__ import annotations

from datetime import date

import httpx
import pytest
from synelia_kernel import erreurs
from synelia_openstack import registrar


class Ovh:
    """Réponses par `(méthode, chemin)` ; tout appel non prévu fait échouer le test."""

    def __init__(self, reponses):
        self.reponses = reponses
        self.appels = []

    def __call__(self, methode, url, *, headers, content, timeout):
        chemin = url.removeprefix("https://ovh.test/1.0")
        self.appels.append((methode, chemin, content))
        reponse = self.reponses[methode, chemin]
        if isinstance(reponse, Exception):
            raise reponse
        if isinstance(reponse, httpx.Response):
            return reponse
        return httpx.Response(200, json=reponse)

    def corps(self, methode, chemin):
        return [c.decode() for m, ch, c in self.appels if (m, ch) == (methode, chemin)]


@pytest.fixture
def ovh(monkeypatch):
    for cle in (registrar.ENV_APPKEY, registrar.ENV_APPSECRET, registrar.ENV_CONSUMERKEY):
        monkeypatch.setenv(cle, "x")
    monkeypatch.setenv(registrar.ENV_URL, "https://ovh.test/1.0")
    monkeypatch.setattr(registrar.RegistrarOvh, "_decalage", lambda self: 0)

    def _installer(reponses):
        faux = Ovh(reponses)
        monkeypatch.setattr(registrar.httpx, "request", faux)
        return registrar.RegistrarOvh(), faux

    return _installer


CONFIG = "/order/cart/c1/item/7/configuration"
CHECKOUT = "/order/cart/c1/checkout"


def _panier(action, tarif=None, **autres):
    offre = {"action": action, "orderable": True, "pricingMode": tarif or f"{action}-default"}
    return {
        ("POST", "/order/cart"): {"cartId": "c1"},
        ("POST", "/order/cart/c1/assign"): None,
        ("GET", "/order/cart/c1/domain?domain=ex.com&exclusiveOption=false"): [offre],
        ("POST", "/order/cart/c1/domain"): {"itemId": 7},
        ("GET", "/order/cart/c1/item/7/requiredConfiguration"): [
            {"label": "OWNER_LEGAL_AGE"},
            {"label": "KEEP_DNS"},
        ],
        ("POST", CONFIG): {"id": 1},
        ("POST", CHECKOUT): {"orderId": 42},
        ("DELETE", "/order/cart/c1"): None,
        **autres,
    }


def test_transfert_envoie_le_code_et_garde_les_dns(ovh):
    reg, faux = ovh(_panier("transfer"))
    assert reg.transferer("ex.com", "CODE")["id"] == "42"
    assert faux.corps("POST", CONFIG) == [
        '{"label":"AUTH_INFO","value":"CODE"}',
        '{"label":"KEEP_DNS","value":true}',
        '{"label":"OWNER_LEGAL_AGE","value":true}',
    ]


@pytest.mark.parametrize("action,tarif", [("create", None), ("transfer", "transfer-aftermarket1")])
def test_transfert_refuse_sans_offre_au_tarif_courant(ovh, action, tarif):
    reg, faux = ovh(_panier(action, tarif))
    with pytest.raises(erreurs.AppError) as e:
        reg.transferer("ex.com", "CODE")
    assert e.value.code == "domaine_non_commandable"
    assert not faux.corps("POST", CHECKOUT)


def test_nom_premium_ni_disponible_ni_commandable(ovh):
    reg, faux = ovh(_panier("create", "create-premium"))
    assert reg.verifier("ex.com") is False
    with pytest.raises(erreurs.AppError):
        reg.commander("ex.com", 1)
    assert not faux.corps("POST", CHECKOUT)


@pytest.mark.parametrize(
    "reponse,incertaine",
    [
        (httpx.ReadTimeout("trop long"), True),
        (httpx.Response(502, text="bad gateway"), True),
        (httpx.Response(200, json={}), True),
        (httpx.Response(400, text="moyen de paiement absent"), False),
    ],
)
def test_validation_du_panier_sans_reponse(ovh, reponse, incertaine):
    reg, _ = ovh({**_panier("create"), ("POST", CHECKOUT): reponse})
    with pytest.raises(erreurs.AppError) as e:
        reg.commander("ex.com", 1)
    assert isinstance(e.value, registrar.CommandeIncertaine) is incertaine


TACHES = "/me/task/domain?domain=ex.com&function="


@pytest.mark.parametrize(
    "commande,tache,etat",
    [
        ("notPaid", None, "en_cours"),
        ("cancelled", None, "echec"),
        ("delivered", None, "en_cours"),
        ("delivered", {"status": "doing"}, "en_cours"),
        ("delivered", {"status": "error", "comment": "auth code"}, "en_cours"),
        ("delivered", {"status": "cancelled"}, "echec"),
        ("delivered", {"status": "done"}, "termine"),
    ],
)
def test_suivi_du_transfert(ovh, commande, tache, etat):
    reg, _ = ovh(
        {
            ("GET", "/me/order/42/status"): commande,
            ("GET", f"{TACHES}DomainIncomingTransfer"): [3, 9] if tache else [],
            ("GET", "/me/task/domain/9"): tache,
        }
    )
    assert reg.suivre("ex.com", "42", transfert=True).etat == etat


def test_suivi_creation_sans_tache(ovh):
    reg, _ = ovh(
        {
            ("GET", "/me/order/42/status"): "delivered",
            ("GET", f"{TACHES}DomainCreate"): [],
            ("GET", "/domain/ex.com"): {"domain": "ex.com"},
        }
    )
    assert reg.suivre("ex.com", "42", transfert=False).etat == "termine"


def test_code_auth(ovh):
    reponses = {
        ("GET", "/domain/ex.com"): {"transferLockStatus": "locked"},
        ("PUT", "/domain/ex.com"): None,
        ("GET", "/domain/ex.com/authInfo"): "le-vrai-code",
    }
    reg, faux = ovh(reponses)
    with pytest.raises(erreurs.AppError) as e:
        reg.code_auth("ex.com")
    assert e.value.code == "verrou_en_cours"
    assert faux.corps("PUT", "/domain/ex.com") == ['{"transferLockStatus":"unlocked"}']
    reponses["GET", "/domain/ex.com"] = {"transferLockStatus": "unlocked"}
    assert reg.code_auth("ex.com") == {"code": "le-vrai-code"}


def test_expiration(ovh):
    reg, _ = ovh({("GET", "/domain/ex.com/serviceInfos"): {"expiration": "2028-02-03"}})
    assert reg.expiration("ex.com") == date(2028, 2, 3)
