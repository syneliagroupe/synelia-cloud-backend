"""Budget IA de l'organisation : il compte et refuse vraiment, avec ou sans clé, flux compris."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from synelia.modules.ia_agents import budget
from synelia.modules.ia_agents.tests.test_flux import LITELLM_URL, _creer_agent, _etape

pytestmark = pytest.mark.anyio

# 0,01 USD x 610 = 6,1 FCFA par appel.
COUT_USD = 0.01


def _llm(contenu: str | None = "ok"):
    return respx.post(f"{LITELLM_URL}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": contenu}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": COUT_USD},
            },
        )
    )


async def _budget(client) -> dict:
    r = await client.get("/v1/ia/budget")
    assert r.status_code == 200, r.text
    return r.json()


async def _regler(client, **corps) -> dict:
    r = await client.patch("/v1/ia/budget", json=corps)
    assert r.status_code == 200, r.text
    return r.json()


async def _invoquer(client, agent: str) -> httpx.Response:
    return await client.post(f"/v1/ia/agents/{agent}/invoquer", json={"message": "Bonjour"})


@respx.mock
async def test_plafond_refuse_les_appels_sans_cle(client):
    llm = _llm()
    agent = await _creer_agent(client)
    initial = await _budget(client)
    assert (initial["plafondMensuel"], initial["consomme"]) == (0, 0)
    assert set(initial) == {
        "plafondMensuel",
        "seuilAlertePct",
        "bloquerAuPlafond",
        "consomme",
        "periode",
    }

    await _regler(client, plafondMensuel=12, bloquerAuPlafond=True)
    assert (await _invoquer(client, agent)).status_code == 200
    assert (await _budget(client))["consomme"] == 6
    assert (await _invoquer(client, agent)).status_code == 200  # 12,2 F : plafond atteint
    r = await _invoquer(client, agent)
    assert r.status_code == 402, r.text
    assert r.json()["erreur"]["code"] == "quota_depasse"
    assert llm.call_count == 2  # refusé avant de dépenser

    # Relever le plafond ou retirer la coupure rouvre tout de suite.
    await _regler(client, bloquerAuPlafond=False)
    assert (await _invoquer(client, agent)).status_code == 200
    await _regler(client, bloquerAuPlafond=True, plafondMensuel=0)
    assert (await _invoquer(client, agent)).status_code == 200
    assert (await _budget(client))["consomme"] == 24  # 4 x 6,1 : les fractions sont reportées


@respx.mock
async def test_plafond_arrete_un_flux_et_garde_la_depense(client):
    llm = _llm()
    agent = await _creer_agent(client)
    await _regler(client, plafondMensuel=6)
    r = await client.post(
        "/v1/ia/flux",
        json={
            "nom": "Flux budget",
            "declencheur": {"type": "message", "libelle": "Message", "detail": "x"},
            "etapes": [_etape("a1", "agent", agentId=agent), _etape("a2", "agent", agentId=agent)],
        },
    )
    r = await client.post(f"/v1/ia/flux/{r.json()['id']}/executer", json={"entree": "Bonjour"})
    travail = r.json()
    assert travail["statut"] == "failed", travail
    assert "budget IA" in travail["erreur"]["message"]
    assert llm.call_count == 1
    assert (await _budget(client))["consomme"] == 6


@respx.mock
async def test_reponse_vide_est_comptee(client):
    _llm(None)
    agent = await _creer_agent(client)
    assert (await _invoquer(client, agent)).status_code == 424
    assert (await _budget(client))["consomme"] == 6


@respx.mock
async def test_remise_a_zero_au_changement_de_mois(client, monkeypatch):
    _llm()
    agent = await _creer_agent(client)
    await _regler(client, plafondMensuel=6)
    await _invoquer(client, agent)
    assert (await _invoquer(client, agent)).status_code == 402
    monkeypatch.setattr(budget, "_periode", lambda: "2099-01")
    b = await _budget(client)
    assert (b["consomme"], b["periode"], b["plafondMensuel"]) == (0, "2099-01", 6)
    assert (await _invoquer(client, agent)).status_code == 200


@respx.mock
async def test_une_alerte_par_palier(client, monkeypatch):
    _llm()
    envois: list[str] = []

    async def _notifier(_session, titre, _corps, _donnees=None, **dest):
        assert dest["action"] == "ia.budget.update"
        envois.append(titre)

    courriels: list[tuple[str, int]] = []

    async def _courriels(membres, sujet, _paragraphes, **_bouton):
        courriels.append((sujet, len(membres)))
        return set()

    monkeypatch.setattr(budget.push, "notifier", _notifier)
    monkeypatch.setattr(budget.admin_service, "envoyer_courriels", _courriels)
    agent = await _creer_agent(client)
    await _regler(client, plafondMensuel=20, seuilAlertePct=50, bloquerAuPlafond=False)
    for _ in range(5):
        await _invoquer(client, agent)
    assert envois == ["Budget IA bientôt atteint", "Budget IA épuisé"]
    await asyncio.gather(*budget._envois)
    assert [sujet for sujet, _ in courriels] == envois
    assert all(n > 0 for _, n in courriels)  # au moins un administrateur prévenu


@respx.mock
async def test_appels_simultanes_s_additionnent(client):
    _llm()
    agent = await _creer_agent(client)
    reponses = await asyncio.gather(*(_invoquer(client, agent) for _ in range(5)))
    assert [r.status_code for r in reponses] == [200] * 5
    assert (await _budget(client))["consomme"] == 30


async def test_valeurs_refusees(client):
    assert (await client.patch("/v1/ia/budget", json={"plafondMensuel": -1})).status_code == 422
    assert (await client.patch("/v1/ia/budget", json={"seuilAlertePct": 0})).status_code == 422
