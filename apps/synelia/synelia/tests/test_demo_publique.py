"""La démo publique ne déborde pas sur une vraie installation : `vercel.json` est partagé avec
la production et `CRON_SECRET` y est un nom standard."""

import pytest
from synelia_kernel.config import reglages

from synelia import demo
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
