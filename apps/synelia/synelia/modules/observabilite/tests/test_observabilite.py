"""Tests du module Observabilité : alertes, événements, journaux, métriques."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from synelia.modules.observabilite import alertes, mesures
from synelia.travaux.worker_ctx import contexte_travail
from synelia_db.modeles import Organisation, Ressource, Travail
from synelia_db.session import fabrique
from synelia_kernel import courriel, erreurs
from synelia_kernel.config import reglages
from synelia_kernel.dates import iso
from synelia_kernel.ids import nouvel_id
from synelia_testing import ORG_CLIENT_EMAIL

ALERTES = "/v1/observabilite/alertes"
MIDI = datetime(2026, 12, 31, 12, tzinfo=UTC)  # un jeudi


async def _vm(client_org, nom: str = "vm-app-01") -> str:
    r = await client_org.get("/v1/espaces")
    if not r.json()["donnees"]:
        r = await client_org.post(
            "/v1/espaces",
            json={
                "code": "sup-abj",
                "offerId": "offre-espace-pro",
                "site": "ABJ",
                "cidr": "10.10.0.0/16",
                "quota": {"vcpu": 32, "ramGo": 64, "stockageTo": 4},
            },
        )
        assert r.status_code == 202, r.text
    espace = (await client_org.get("/v1/espaces")).json()["donnees"][0]["id"]
    image = (await client_org.get("/v1/catalogue/images")).json()[0]["id"]
    r = await client_org.post(
        "/v1/vms",
        json={
            "espaceId": espace,
            "nom": nom,
            "imageId": image,
            "vcpu": 2,
            "ramGo": 4,
            "diskGo": 40,
        },
    )
    assert r.status_code == 202, r.text
    vms = (await client_org.get("/v1/vms")).json()["donnees"]
    return next(v["id"] for v in vms if v["nom"] == nom)


def _regle(**champs) -> dict:
    return {
        "cible": "vm-app-01",
        "metrique": "CPU moyen",
        "seuil": "> 85 %",
        "canaux": ["email"],
        "plage": "15 min",
        **champs,
    }


# ── règles ───────────────────────────────────────────────────────────────────
async def test_crud_regle_alerte(client_org):
    await _vm(client_org)
    r = await client_org.post(ALERTES, json=_regle())
    assert r.status_code == 201, r.text
    regle = r.json()
    assert regle["cible"] == "vm-app-01" and regle["actif"] is True
    alerte = f"{ALERTES}/{regle['id']}"

    assert (await client_org.get(ALERTES)).json()["pagination"]["total"] == 1
    assert (await client_org.get(alerte)).json()["metrique"] == "CPU moyen"

    r = await client_org.patch(alerte, json=_regle(seuil="< 5 %", actif=False))
    assert r.status_code == 200 and r.json()["actif"] is False
    assert r.json()["seuil"] == "< 5 %"

    r = await client_org.delete(alerte, params={"confirmation": "vm-app-01"})
    assert r.status_code == 204
    assert (await client_org.get(ALERTES)).json()["pagination"]["total"] == 0


@pytest.mark.parametrize(
    ("champs", "code", "champ"),
    [
        ({"cible": "vm-inconnue"}, "validation", "cible"),
        ({"cible": "étiquette absente"}, "validation", "cible"),
        ({"metrique": "Budget mensuel"}, "validation", "metrique"),
        ({"metrique": "Latence 95e centile", "seuil": "> 200 ms"}, "validation", "metrique"),
        ({"seuil": "beaucoup"}, "validation", "seuil"),
        ({"seuil": "> 85 ms"}, "validation", "seuil"),
        ({"plage": "parfois"}, "validation", "plage"),
        ({"canaux": []}, "validation", "canaux"),
        ({"canaux": ["email", "sms"]}, "non_porte", None),
        ({"canaux": ["whatsapp"]}, "non_porte", None),
        ({"canaux": ["webhook"]}, "validation", "urlWebhook"),
        ({"destinataires": ["inconnu@ailleurs.ci"]}, "validation", "destinataires"),
    ],
)
async def test_regle_active_impossible_refusee(client_org, champs, code, champ):
    await _vm(client_org)
    r = await client_org.post(ALERTES, json=_regle(**champs))
    assert r.status_code == 422, r.text
    erreur = r.json()["erreur"]
    assert erreur["code"] == code
    if champ:
        assert champ in r.json()["champs"]
    assert (await client_org.get(ALERTES)).json()["pagination"]["total"] == 0


async def test_regle_inactive_non_verifiee_puis_verifiee_a_l_activation(client_org):
    r = await client_org.post(ALERTES, json=_regle(actif=False))
    assert r.status_code == 201, r.text
    r = await client_org.patch(f"{ALERTES}/{r.json()['id']}", json=_regle(actif=True))
    assert r.status_code == 422 and "cible" in r.json()["champs"]


@pytest.mark.parametrize(
    ("metrique", "seuil", "plage", "attendu"),
    [
        ("CPU soutenu au-delà de 85 %", "> 85 %", "15 min", ("cpu", ">", 85, "%", 15)),
        ("CPU moyen", "> 85 % pendant 10 min", "24/7", ("cpu", ">", 85, "%", 10)),
        ("Mémoire", "≥ 3,5 Go", "1 h", ("ram", ">=", 3.5, "Go", 60)),
        ("Stockage", "> 1 To", "24 h / 24", ("disque", ">", 1024, "Go", 5)),
        ("Latence", "> 1.5 s", None, ("latence_p95", ">", 1500, "ms", 5)),
        ("Trafic réseau", "> 80 Mb/s", None, ("reseau_entrant", ">", 10, "Mo/s", 5)),
        ("Taux 5xx", "> 2 % pendant 5 min", None, ("erreurs_5xx", ">", 2, "%", 5)),
        ("Requêtes", "< 1", "5 min", ("rps", "<", 1, "req/s", 5)),
        ("processeur", "90", None, ("cpu", ">", 90, "%", 5)),
    ],
)
def test_lire_regle(metrique, seuil, plage, attendu):
    c = alertes.lire(metrique, seuil, plage)
    assert (c.metrique, c.operateur, c.seuil, c.unite, c.duree) == (
        *attendu[:4],
        timedelta(minutes=attendu[4]),
    )


@pytest.mark.parametrize(
    ("plage", "quand", "dedans"),
    [
        ("08:00-20:00", MIDI, True),
        ("08:00-20:00", MIDI.replace(hour=20), False),
        ("20:00-08:00", MIDI.replace(hour=23), True),
        ("20:00-08:00", MIDI, False),
        ("Heures ouvrées", MIDI, True),
        ("Heures ouvrées", MIDI + timedelta(days=2), False),  # samedi
        ("24/7", MIDI + timedelta(days=2), True),
    ],
)
def test_plage_horaire(plage, quand, dedans):
    assert alertes.lire("cpu", "> 1 %", plage).dans_plage(quand) is dedans


def test_taux_5xx_rapporte_aux_requetes():
    c = mesures.Mesurable("lb", "load_balancer", "lb", mesures.SpecMesure("lb", "lb"))
    cond = alertes.lire("Taux 5xx", "> 2 %", None)
    assert cond.mesure(c, {"erreurs_5xx": 60, "rps": 10}) == pytest.approx(10)
    assert cond.mesure(c, {"erreurs_5xx": 60}) is None


# ── envoi ────────────────────────────────────────────────────────────────────
@pytest.fixture
def reel(client_org, monkeypatch):
    """Envois réels vus des alertes, l'infrastructure restant simulée."""
    vrais = reglages()
    monkeypatch.setattr(
        alertes,
        "reglages",
        lambda: SimpleNamespace(simuler_socles=False, url_frontend=vrais.url_frontend),
    )


@pytest.fixture
def courriels(reel, monkeypatch):
    envois: list[tuple[str, str]] = []

    async def _envoyer(destinataire, sujet, *_a, **_k):
        envois.append((destinataire, sujet))

    monkeypatch.setattr(courriel, "configure", lambda: True)
    monkeypatch.setattr(courriel, "envoyer", _envoyer)
    return envois


async def test_essai_simule_sans_envoi(client_org, monkeypatch):
    monkeypatch.setattr(alertes, "reglages", lambda: SimpleNamespace(simuler_socles=True))
    await _vm(client_org)
    r = await client_org.post(ALERTES, json=_regle())
    r = await client_org.post(f"{ALERTES}/{r.json()['id']}/test")
    assert r.status_code == 200 and r.json() == {"envoye": True, "canaux": ["email"]}


async def test_essai_envoie_vraiment(client_org, courriels):
    await _vm(client_org)
    r = await client_org.post(ALERTES, json=_regle())
    r = await client_org.post(f"{ALERTES}/{r.json()['id']}/test")
    assert r.status_code == 200 and r.json()["canaux"] == ["email"]
    assert [d for d, _ in courriels] == [ORG_CLIENT_EMAIL]


async def test_essai_sans_courriel_configure_le_dit(client_org, reel, monkeypatch):
    monkeypatch.setattr(courriel, "configure", lambda: False)
    await _vm(client_org)
    r = await client_org.post(ALERTES, json=_regle())
    r = await client_org.post(f"{ALERTES}/{r.json()['id']}/test")
    assert r.status_code == 424 and r.json()["erreur"]["code"] == "amont_indisponible"


@pytest.mark.parametrize(
    "url",
    [
        "http://1.1.1.1/x",
        "https://127.0.0.1/x",
        "https://10.0.0.5/x",
        "https://169.254.169.254/latest",
        "https://100.64.0.1/x",
        "https://224.0.0.1/x",
        "https://localhost/x",
        "https://[::1]/x",
        "https://a:b@1.1.1.1/x",
        "pas une url",
    ],
)
async def test_webhook_adresse_non_publique_refusee(url):
    with pytest.raises(erreurs.AppError) as e:
        await alertes._adresse(url)
    assert e.value.statut == 422


async def test_webhook_joint_l_adresse_verifiee(monkeypatch):
    recues: list[httpx.Request] = []

    def _repondre(req: httpx.Request) -> httpx.Response:
        recues.append(req)
        return httpx.Response(302, headers={"location": "https://127.0.0.1/"})

    vrai = httpx.AsyncClient

    def _client(**k):
        assert k["trust_env"] is False
        return vrai(**k, transport=httpx.MockTransport(_repondre))

    async def _resoudre(_url):
        return httpx.URL("https://hooks.exemple.ci:8443/a?b=1"), "1.1.1.1"

    monkeypatch.setattr(alertes, "_adresse", _resoudre)
    monkeypatch.setattr(httpx, "AsyncClient", _client)
    with pytest.raises(RuntimeError, match="302"):  # une redirection n'est pas suivie
        await alertes._appeler_webhook("https://hooks.exemple.ci:8443/a?b=1", {"evenement": "x"})
    [r] = recues
    assert str(r.url) == "https://1.1.1.1:8443/a?b=1"
    assert r.headers["host"] == "hooks.exemple.ci:8443"
    assert r.extensions["sni_hostname"] == "hooks.exemple.ci"


# ── évaluation ───────────────────────────────────────────────────────────────
async def _passe(quand: datetime) -> None:
    async with fabrique()() as s:
        t = Travail(id=nouvel_id(), type="supervision.alertes", contexte={"echeance": iso(quand)})
        await alertes.ExecuteurAlertes().terminer(contexte_travail(s, t), t)


@pytest.fixture
def cpu(monkeypatch):
    """Fait dire au socle le CPU voulu."""
    valeurs = {"cpu": 95.0}

    async def _releve(_c):
        return dict(valeurs)

    monkeypatch.setattr(mesures, "releve", _releve)
    return valeurs


async def test_alerte_une_fois_puis_retour_a_la_normale(client_org, courriels, cpu):
    vm = await _vm(client_org)
    r = await client_org.post(ALERTES, json=_regle())
    assert r.status_code == 201, r.text

    for minutes in (0, 5, 10):  # le seuil doit tenir 15 min
        await _passe(MIDI + timedelta(minutes=minutes))
    assert courriels == []
    for minutes in (15, 15, 20, 25):  # rejouée ou non, une passe n'écrit pas deux fois
        await _passe(MIDI + timedelta(minutes=minutes))
    assert [s for _, s in courriels] == ["Alerte : vm-app-01"]

    del cpu["cpu"]  # sans mesure, rien ne change
    await _passe(MIDI + timedelta(minutes=30))
    cpu["cpu"] = 10.0
    for minutes in (35, 40):
        await _passe(MIDI + timedelta(minutes=minutes))
    assert [s for _, s in courriels][1:] == ["Retour à la normale : vm-app-01"]

    r = await client_org.get("/v1/observabilite/evenements", params={"ressourceId": vm})
    alertes_ = [e for e in r.json()["donnees"] if e["ressource"] == "vm-app-01"]
    assert [e["gravite"] for e in alertes_][:2] == ["info", "majeure"]
    r = await client_org.get("/v1/observabilite/evenements", params={"ressourceId": "autre"})
    assert r.json()["donnees"] == []


async def test_envoi_echoue_est_retente(client_org, courriels, cpu, monkeypatch):
    await _vm(client_org)
    await client_org.post(ALERTES, json=_regle(plage="5 min"))
    bon = courriel.envoyer

    async def _panne(*_a, **_k):
        raise OSError("connexion refusée")

    monkeypatch.setattr(courriel, "envoyer", _panne)
    for minutes in (0, 5, 10):
        await _passe(MIDI + timedelta(minutes=minutes))
    monkeypatch.setattr(courriel, "envoyer", bon)
    await _passe(MIDI + timedelta(minutes=15))
    await _passe(MIDI + timedelta(minutes=20))
    assert len(courriels) == 1
    r = await client_org.get("/v1/observabilite/evenements", params={"gravite": "majeure"})
    assert r.json()["pagination"]["total"] == 1  # signalée une fois, envoyée plus tard


async def test_regle_modifiee_repart_de_zero(client_org, courriels, cpu):
    await _vm(client_org)
    r = await client_org.post(ALERTES, json=_regle(plage="5 min"))
    await _passe(MIDI)
    r = await client_org.patch(f"{ALERTES}/{r.json()['id']}", json=_regle(seuil="> 99 %"))
    assert r.status_code == 200, r.text
    await _passe(MIDI + timedelta(minutes=10))
    assert courriels == []


async def test_une_organisation_en_echec_ne_prive_pas_les_autres(
    client_org, courriels, cpu, monkeypatch
):
    await _vm(client_org)
    await client_org.post(ALERTES, json=_regle(plage="5 min"))
    async with fabrique()() as s:
        autre = Organisation(nom="En panne")
        s.add(autre)
        await s.commit()
    vrai = alertes.evaluer

    async def _evaluer(ctx, quand):
        if ctx.org_id == autre.id:
            raise RuntimeError("panne")
        await vrai(ctx, quand)

    monkeypatch.setattr(alertes, "evaluer", _evaluer)
    await _passe(MIDI)
    await _passe(MIDI + timedelta(minutes=5))
    assert len(courriels) == 1


async def test_releves_conserves_pour_l_historique(client_org, cpu, monkeypatch):
    vm = await _vm(client_org)
    ecrites: list[str] = []

    class Victoria:
        def ecrit(self):
            return True

        def ecrire(self, lignes):
            ecrites.extend(lignes)

    monkeypatch.setattr(mesures, "victoria", Victoria)
    await _passe(MIDI)
    assert ecrites == []  # rien de simulé dans l'historique
    from synelia_fournisseurs.metriques import MetriquesSimulees

    monkeypatch.setattr(MetriquesSimulees, "est_reel", True)
    await _passe(MIDI)
    assert (
        f'synelia_ressource{{org="{client_org.org_id}",ressource="{vm}",metrique="cpu"}} 95.0'
        in (ecrites)
    )


async def test_courbes_completees_par_le_point_du_moment():
    """Un répartiteur Proxmox : trafic historisé par le socle, requêtes lues à l'instant."""
    from synelia_fournisseurs import SpecMesure

    class Pilote:
        portees = {"lb": frozenset({"reseau_entrant", "rps"})}

        async def historique(self, spec, fenetre):
            return {"reseau_entrant": [(0.0, 1.0), (3600.0, 2.0)]}

        async def releve(self, spec):
            return {"reseau_entrant": 9.0, "rps": 12.5}

    c = mesures.Mesurable("lb", "load_balancer", "lb", SpecMesure("lb", "pve/1"), Pilote())
    points = {s.metrique: [p.valeur for p in s.points] for s in await mesures.series(c, "24h")}
    assert points["reseau_entrant"] == [1.0, 2.0] and points["rps"] == [12.5]
    assert points["latence_p95"] == []


# ── événements, journaux, métriques ──────────────────────────────────────────
async def test_evenements_supervision(client_org):
    await _vm(client_org)
    r = await client_org.get("/v1/observabilite/evenements")
    assert r.status_code == 200, r.text
    dates = [e["ts"] for e in r.json()["donnees"]]
    assert dates and dates == sorted(dates, reverse=True)
    r = await client_org.get(
        "/v1/observabilite/evenements", params={"depuis": "2100-01-01T00:00:00Z"}
    )
    assert r.json()["donnees"] == []


async def test_journaux(client_org):
    r = await client_org.get("/v1/observabilite/journaux")
    assert r.status_code == 200, r.text
    corps = r.json()
    assert isinstance(corps["lignes"], list)
    assert corps.get("lienVictoriaLogs") is None  # la console montre toute la plateforme

    r = await client_org.get("/v1/observabilite/journaux", params={"ressourceId": "vm-demo-web"})
    assert r.status_code == 404, r.text
    r = await client_org.get("/v1/observabilite/journaux", params={"niveau": "ERROR or *"})
    assert r.status_code == 422, r.text


async def test_journaux_bornes_a_l_organisation(client_org, monkeypatch):
    envois = []

    class Journaux:
        def lien_logs(self, _):
            return "x"

        def extrait_logs(self, org_id, *_):
            envois.append(org_id)
            return [
                {"ts": "2026-12-31T10:00:00Z", "niveau": "ERROR", "source": "s", "message": "m"}
            ] * 21

    monkeypatch.setattr(sys.modules["synelia.modules.observabilite.router"], "_victoria", Journaux)
    r = await client_org.get("/v1/observabilite/journaux")
    assert r.status_code == 200 and r.json()["tronque"] and len(r.json()["lignes"]) == 20
    assert envois == [client_org.headers["X-Organisation-Id"]]


async def test_metriques_sans_ressource_ni_tuile_a_zero(client_org):
    r = await client_org.get("/v1/observabilite/metriques")
    assert r.status_code == 200, r.text
    corps = r.json()
    assert corps["tuiles"] == [] and all(s["points"] == [] for s in corps["series"])


async def test_metriques_par_ressource(client_org):
    a, b = await _vm(client_org, "vm-a"), await _vm(client_org, "vm-b")

    async def _lire(**params) -> dict:
        r = await client_org.get("/v1/observabilite/metriques", params=params)
        assert r.status_code == 200, r.text
        return r.json()

    va, vb, tout = await _lire(ressourceId=a), await _lire(ressourceId=b), await _lire()
    cpu = [next(s for s in x["series"] if s["metrique"] == "cpu") for x in (va, vb, tout)]
    assert cpu[0]["points"] != cpu[1]["points"]
    assert all(len(s["points"]) >= 24 for s in cpu)
    assert {t["cle"] for t in tout["tuiles"]} == {
        "cpu.moyen",
        "ram.utilisation",
        "disque.occupation",
    }
    dernier = [s["points"][-1]["valeur"] for s in cpu]
    assert dernier[2] == pytest.approx((dernier[0] + dernier[1]) / 2, abs=0.02)

    seule = await _lire(ressourceId=a, metriques="cpu", fenetre="7j")
    assert [s["metrique"] for s in seule["series"]] == ["cpu"]
    assert len(seule["series"][0]["points"]) == 7


async def test_metriques_d_une_autre_organisation_introuvables(client_org):
    vm = await _vm(client_org)
    async with fabrique()() as s:
        autre = Organisation(nom="Voisine")
        s.add(autre)
        await s.flush()
        r = (await s.execute(select(Ressource).where(Ressource.id == vm))).scalar_one()
        r.org_id = autre.id
        await s.commit()
    r = await client_org.get("/v1/observabilite/metriques", params={"ressourceId": vm})
    assert r.status_code == 404
    r = await client_org.post(ALERTES, json=_regle(cible=vm))
    assert r.status_code == 422
