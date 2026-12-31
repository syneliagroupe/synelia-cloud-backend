"""Tests du module Conformité : anomalies, attestations, rapports.

Les anomalies restent sur `client` (admin plateforme) : elles sont **seedées** par le peupleur
de démo ; une organisation cliente fraîche les voit vides mais fonctionnelles.
L'accès `org_admin` aux endpoints est couvert par `test_rbac_client.py`."""

import hashlib

from synelia.modules.sauvegarde.tests.test_sauvegarde import _creer_vm, _espace, _plan
from synelia_kernel import pdf


async def test_lister_anomalies(client):
    r = await client.get("/v1/anomalies")
    assert r.status_code == 200, r.text
    corps = r.json()
    assert "donnees" in corps and "pagination" in corps
    assert len(corps["donnees"]) == 2


async def test_traiter_anomalie(client):
    r = await client.get("/v1/anomalies")
    anomalie = r.json()["donnees"][0]
    a_id = anomalie["id"]

    r = await client.post(
        f"/v1/anomalies/{a_id}/correctif", json={"decision": "appliquer", "motif": "plan home"}
    )
    assert r.status_code == 202, r.text
    assert r.json()["type"] == "conformite.correctif" and r.json()["statut"] == "done"

    r = await client.get("/v1/anomalies")
    updated = next(a for a in r.json()["donnees"] if a["id"] == a_id)
    assert updated["statut"] == "corrigee"


def _chemin(url: str) -> str:
    return url[url.index("/v1/") :]


async def test_attestations_disent_ce_qui_manque(client_org):
    r = await client_org.get("/v1/attestations")
    assert r.status_code == 200, r.text
    assert {a["type"] for a in r.json()} == {"hebergement", "sauvegarde", "conformite_321"}
    for a in r.json():
        assert a["disponible"] is False and a["motifIndisponible"] and "url" not in a
        r = await client_org.post(f"/v1/attestations/{a['id']}", json={})
        assert r.status_code == 409, r.text
    assert (await client_org.post("/v1/attestations/iso27001", json={})).status_code == 404


async def test_attestation_hebergement(client_org):
    espace = await _espace(client_org)
    r = await client_org.post(
        "/v1/attestations/hebergement", json={"periode": "2020-01", "destinataire": "Banque (CI)"}
    )
    assert r.status_code == 202, r.text
    a = r.json()
    assert a["disponible"] is True and a["periode"] != "2020-01" and "signataire" not in a
    r = await client_org.get(_chemin(a["url"]))
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    assert hashlib.sha256(r.content).hexdigest() == a["empreinte"]
    for attendu in ("demo-abj", "Abidjan", "Banque \\(CI\\)", "DÉMONSTRATION", "2020-01"):
        assert attendu.encode("cp1252") in r.content, attendu

    # Un point de restauration n'est attesté que s'il existe chez le socle.
    vm = await _creer_vm(client_org, espace, "vm-attestee")
    r = await client_org.post("/v1/sauvegarde/plans", json=_plan(vm))
    r = await client_org.post(f"/v1/sauvegarde/plans/{r.json()['id']}/execution")
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    r = await client_org.post("/v1/attestations/sauvegarde", json={})
    assert r.status_code == 202, r.text
    r = await client_org.get("/v1/attestations")
    dispo = {x["type"]: x["disponible"] for x in r.json()}
    assert dispo == {"hebergement": True, "sauvegarde": True, "conformite_321": False}


async def test_rapports_conformite(client_org):
    corps = {"referentiel": "3-2-1", "periode": "2026-09", "perimetre": ["vm-app-01"]}
    for refus in ({"referentiel": "ISO 27001"}, {"periode": "septembre"}):
        r = await client_org.post("/v1/conformite/rapports", json=corps | refus)
        assert r.status_code == 422, r.text
    r = await client_org.post("/v1/conformite/rapports", json=corps)
    assert r.status_code == 202, r.text
    assert r.json()["type"] == "conformite.rapport" and r.json()["statut"] == "done"

    r = await client_org.get("/v1/conformite/rapports")
    assert r.status_code == 200, r.text
    (rapport,) = r.json()
    r = await client_org.get(_chemin(rapport["url"]))
    assert r.status_code == 200 and b"Aucun plan ne vise : vm-app-01" in r.content
    r = await client_org.get("/v1/conformite/rapports/inconnu/document")
    assert r.status_code == 404


def test_pdf_pagine():
    contenu = pdf.document("Titre", [f"ligne {i} é (x)" for i in range(150)])
    assert contenu.count(b"/Type/Page/") == 3 and b"ligne 149" in contenu
