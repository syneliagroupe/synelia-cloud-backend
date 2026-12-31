"""Push Expo : un appareil enregistré reçoit l'échec de ses travaux et les validations de flux."""

import pytest

from synelia import push
from synelia.modules.bases.tests.test_bases import _espace
from synelia.modules.ia_agents.tests.test_flux import _etape


@pytest.fixture
def envois(monkeypatch):
    recus: list[dict] = []

    async def _poster(messages):
        recus.extend(messages)

    monkeypatch.setattr(push, "_poster", _poster)
    return recus


async def _appareil(client, jeton="ExponentPushToken[test]"):
    r = await client.post("/v1/moi/appareils", json={"jeton": jeton, "plateforme": "ios"})
    assert r.status_code == 201, r.text


async def test_echec_de_travail_pousse_au_demandeur(client_org, envois, monkeypatch):
    from synelia.modules.bases import service

    class HotePanne:
        async def creer(self, *a):
            raise RuntimeError("clone refusé")

    async def _hote(ctx, espace_id):
        return HotePanne()

    monkeypatch.setattr(service, "hote", _hote)
    espace_id = await _espace(client_org)
    await _appareil(client_org)
    corps = {
        "espaceId": espace_id,
        "nom": "en-panne",
        "moteur": "redis",
        "version": "7",
        "palier": "s1",
    }
    r = await client_org.post("/v1/bases", json=corps)
    assert r.json()["statut"] in {"failed", "rolled_back"}, r.text
    await _attendre(envois)
    assert envois[0]["to"] == "ExponentPushToken[test]" and envois[0]["title"].startswith("Échec")
    assert "clone refusé" in envois[0]["body"]


async def test_validation_de_flux_pousse_aux_approbateurs(client, envois):
    await _appareil(client, "ExponentPushToken[approbateur]")
    flux = {
        "nom": "Flux push",
        "declencheur": {"type": "message", "libelle": "Message entrant", "detail": "test"},
        "etapes": [_etape("e-decl", "declencheur"), _etape("e-h", "humain", detail="On envoie ?")],
    }
    fid = (await client.post("/v1/ia/flux", json=flux)).json()["id"]
    r = await client.post(f"/v1/ia/flux/{fid}/executer", json={"entree": "test"})
    assert r.json()["statut"] == "running", r.text
    await _attendre(envois)
    assert envois[0]["to"] == "ExponentPushToken[approbateur]"
    assert envois[0]["title"].startswith("Validation demandée")
    assert envois[0]["data"]["lien"] == f"/app/ia/orchestration/{fid}"


async def _attendre(envois):
    import asyncio

    for _ in range(50):
        if envois:
            return
        await asyncio.sleep(0.02)
