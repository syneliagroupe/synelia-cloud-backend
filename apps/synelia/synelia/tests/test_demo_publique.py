"""La démo publique ne déborde pas sur une vraie installation : `vercel.json` est partagé avec
la production et `CRON_SECRET` y est un nom standard."""

import json
from importlib.resources import files

import pytest
from synelia_kernel.config import reglages
from synelia_testing import _application_neuve

from synelia import demo, graine
from synelia.app import creer_app

ROUTE = "/v1/interne/demo/reinitialiser"


def _route_montee() -> bool:
    return any(getattr(x, "path", "") == ROUTE for x in creer_app().routes)


def test_remise_a_zero_reservee_a_la_demo(monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "secret")
    monkeypatch.setattr(reglages(), "graine_demo", False)
    assert not _route_montee()
    monkeypatch.setattr(reglages(), "graine_demo", True)
    assert _route_montee()


async def test_comptes_au_mot_de_passe_public_reserves_a_la_demo(monkeypatch):
    class Session:
        def add(self, _x):
            pytest.fail("compte de démonstration créé hors de la démo")

    monkeypatch.setattr(reglages(), "graine_demo", False)
    await demo.clients_de_demo(Session(), None, None)


VIDES = {
    "/admin/espaces",  # la zone partagée de l'hébergement web : vient de la configuration
    "/admin/jetons",  # aucun écran ne les montre, et leur secret n'est lisible qu'à la création
    "/admin/facturation/cycles",  # le cycle du mois se lance à la main, pendant la démo
    "/docs/progression",  # la progression du visiteur
    "/public/couverture",
    "/web/smtp/messages",  # aucun courriel n'est parti
}
# Aucune route du portail n'en crée : seule l'organisation Synelia en reçoit de l'amorçage.
SYNELIA_SEULE = {"/anomalies", "/attestations"}


@pytest.fixture
async def demo_semee(monkeypatch):
    monkeypatch.setenv("SYNELIA_FOURNISSEUR", "simule")
    monkeypatch.setenv("SYNELIA_SIMULER_SOCLES", "1")
    monkeypatch.setenv("SYNELIA_GRAINE_DEMO", "1")
    async with _application_neuve() as c:
        yield c
    reglages.cache_clear()


async def test_aucune_liste_vide(demo_semee):
    """La graine remplit chaque liste, pour chaque compte. Les listes viennent du contrat : une
    nouvelle collection entre dans la graine, ou dit dans `VIDES` pourquoi elle reste vide."""
    app = demo_semee._transport.app
    contrat = json.loads(files("synelia_contract").joinpath("openapi.json").read_text())
    listes = [ch for ch, o in contrat["paths"].items() if "get" in o and "{" not in ch]
    vides = []
    for email, mdp in (
        ("admin@synelia.cloud", "Synelia!2026"),
        ("kanga@demo.synelia.cloud", "Demo!2026"),
        ("lagune@demo.synelia.cloud", "Demo!2026"),
    ):
        c = await graine.client(app, email, mdp)
        espace = (await c.get("/espaces")).json()["donnees"][0]
        for chemin in listes:
            r = await c.get(chemin)
            if not r.is_success or "json" not in r.headers["content-type"]:
                continue
            corps = r.json()
            donnees = corps.get("donnees") if isinstance(corps, dict) else corps
            if donnees != [] or chemin in VIDES:
                continue
            if chemin in SYNELIA_SEULE and not email.startswith("admin"):
                continue
            if chemin == "/volumes" and "volume_detache" not in espace["capacites"]:
                continue
            vides.append(f"{email} {chemin}")
        travaux = (await c.get("/travaux?parPage=200")).json()["donnees"]
        assert {t["statut"] for t in travaux} == {"done"}
        await c.aclose()
    assert vides == []

    # Rejouer la graine ne double rien.
    await graine.semer(app)
    c = await graine.client(app, "kanga@demo.synelia.cloud", "Demo!2026")
    assert len((await c.get("/projets")).json()["donnees"]) == 1
    assert len((await c.get("/buckets")).json()["donnees"]) == 1
