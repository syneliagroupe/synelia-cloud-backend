"""Tests des services managés : catalogue hébergé et cycle de vie des souscriptions."""

from __future__ import annotations

import pytest
from synelia.modules.audit.service import details_lus
from synelia_db.modeles import Audit
from synelia_kernel.config import reglages

CORPS = {
    "catalogSlug": "drive-pro",
    "nom": "Drive",
    "mode": "mutualise",
    "site": "ABJ",
    "palier": "starter",
}


@pytest.fixture
def demo(monkeypatch):
    """Démo simulée : tout se commande, sans rien installer."""
    monkeypatch.setattr(reglages(), "simuler_socles", True)


async def _id_service(client_org, nom: str) -> str:
    r = await client_org.get("/v1/services")
    assert r.status_code == 200
    for s in r.json()["donnees"]:
        if s["nom"] == nom:
            return s["id"]
    raise AssertionError(f"service {nom} introuvable")


async def test_catalogue(client_org):
    r = await client_org.get("/v1/catalogue/services")
    assert r.status_code == 200, r.text
    fiches = r.json()["donnees"]
    slugs = [f["slug"] for f in fiches]
    assert len(slugs) == 13 and "drive-pro" in slugs

    r = await client_org.get("/v1/catalogue/services/drive-pro")
    assert r.status_code == 200 and r.json()["solutionOSS"] == "Nextcloud"

    r = await client_org.get("/v1/catalogue/services/inconnu")
    assert r.status_code == 404

    r = await client_org.get("/v1/catalogue/services/drive-pro/configuration")
    assert r.status_code == 200 and r.json()["slug"] == "drive-pro" and r.json()["sections"]

    r = await client_org.get("/v1/catalogue/services/inconnu/configuration")
    assert r.status_code == 404

    r = await client_org.get("/v1/catalogue/services-partages")
    assert r.status_code == 200 and len(r.json()) == 13

    r = await client_org.get("/v1/catalogue/contrat-integration")
    assert r.status_code == 200 and r.json()["capacites"]


async def test_cycle_souscription(client_org, demo):
    corps = {
        "catalogSlug": "drive-pro",
        "nom": "Drive Pro Test",
        "mode": "mutualise",
        "site": "ABJ",
        "palier": "starter",
        "sieges": 5,
        "sso": True,
    }
    r = await client_org.post("/v1/services", json=corps)
    assert r.status_code == 202, r.text
    travail = r.json()
    assert travail["type"] == "service_manage.subscribe" and travail["statut"] == "done"

    sid = await _id_service(client_org, "Drive Pro Test")

    r = await client_org.get(f"/v1/services/{sid}")
    assert r.status_code == 200 and r.json()["id"] == sid and r.json()["statut"] == "operationnel"
    assert r.json()["urlNative"].startswith("https://drive-pro-")

    r = await client_org.patch(f"/v1/services/{sid}", json={"nom": "Renommé"})
    assert r.status_code == 200 and r.json()["nom"] == "Renommé"

    r = await client_org.put(f"/v1/services/{sid}/configuration", json={"valeurs": {"inconnu": 1}})
    assert r.status_code == 422

    r = await client_org.put(
        f"/v1/services/{sid}/configuration", json={"valeurs": {"motDePasseObligatoire": True}}
    )
    assert r.status_code == 200 and r.json()["configuration"]["slug"] == "drive-pro"

    r = await client_org.get("/v1/audit")
    assert r.status_code == 200 and any(
        "motDePasseObligatoire" in (e.get("detail") or "") for e in r.json()["donnees"]
    )
    # Les lignes d'avant portent une liste, et le journal ne se réécrit pas.
    assert details_lus(Audit(details=["motDePasseObligatoire"])) == {
        "champs": ["motDePasseObligatoire"]
    }

    r = await client_org.get(f"/v1/services/{sid}/configuration")
    assert r.status_code == 200

    r = await client_org.post(f"/v1/services/{sid}/export", json={"format": "zip"})
    assert r.status_code == 202, r.text
    assert r.json()["statut"] == "done", r.text

    r = await client_org.get(f"/v1/services/{sid}/exports")
    assert r.status_code == 200 and len(r.json()) >= 1
    # Avant correctif : `ExecuteurServiceExport` était une classe vide, la ligne restait
    # `en_cours` indéfiniment sans qu'aucun fichier ne soit jamais produit.
    assert r.json()[-1]["statut"] == "pret"

    # Mise à jour puis rollback : la version précédente doit être réellement restaurée
    # (avant correctif, `ExecuteurServiceRollback` était une classe vide — no-op silencieux).
    version_avant = (await client_org.get(f"/v1/services/{sid}")).json()["version"]
    r = await client_org.post(f"/v1/services/{sid}/mise-a-jour", json={})
    assert r.status_code == 202, r.text
    assert r.json()["statut"] == "done", r.text
    version_apres_maj = (await client_org.get(f"/v1/services/{sid}")).json()["version"]
    assert version_apres_maj != version_avant

    r = await client_org.post(
        f"/v1/services/{sid}/versions/rollback", json={"confirmation": "Renommé"}
    )
    assert r.status_code == 202, r.text
    assert r.json()["statut"] == "done", r.text
    version_apres_rollback = (await client_org.get(f"/v1/services/{sid}")).json()["version"]
    assert version_apres_rollback == version_avant

    r = await client_org.get(f"/v1/services/{sid}/metriques")
    assert r.status_code == 200 and r.json()["series"][0]["points"] == []

    r = await client_org.post(f"/v1/services/{sid}/mise-a-jour", json={})
    assert r.status_code == 202, r.text

    r = await client_org.post(f"/v1/services/{sid}/mise-a-jour", json={})
    assert r.status_code == 409

    r = await client_org.get(f"/v1/services/{sid}/versions")
    assert r.status_code == 200 and len(r.json()) == 2

    r = await client_org.put(f"/v1/services/{sid}/sso", json={"actif": False, "groupMappings": []})
    assert r.status_code == 200 and r.json()["sso"]["actif"] is False

    r = await client_org.post(f"/v1/services/{sid}/ouverture")
    assert r.status_code == 201 and r.json()["url"]

    r = await client_org.post(f"/v1/services/{sid}/sieges", json={"userId": "user-1"})
    assert r.status_code == 422, r.text  # pas membre de l'organisation
    r = await client_org.get("/v1/membres")
    membre = r.json()["donnees"][0]["userId"]
    r = await client_org.post(
        f"/v1/services/{sid}/sieges", json={"userId": membre, "quotaTotal": 100}
    )
    assert r.status_code == 201, r.text
    siege_id = r.json()["id"]

    r = await client_org.post(f"/v1/services/{sid}/sieges", json={"userId": membre})
    assert r.status_code == 409

    r = await client_org.get(f"/v1/services/{sid}/sieges")
    assert r.status_code == 200 and r.json()["pagination"]["total"] >= 1

    r = await client_org.patch(f"/v1/services/{sid}/sieges/{siege_id}", json={"statut": "suspendu"})
    assert r.status_code == 200 and r.json()["statut"] == "suspendu"

    r = await client_org.delete(f"/v1/services/{sid}/sieges/{siege_id}")
    assert r.status_code == 204

    r = await client_org.post(
        f"/v1/services/{sid}/versions/rollback", json={"confirmation": "Renommé"}
    )
    assert r.status_code == 202, r.text

    r = await client_org.delete(f"/v1/services/{sid}", params={"confirmation": "mauvais"})
    assert r.status_code == 422

    r = await client_org.delete(f"/v1/services/{sid}", params={"confirmation": "Renommé"})
    assert r.status_code == 202


async def test_siege_quota(client_org, demo):
    corps = {
        "catalogSlug": "drive-pro",
        "nom": "Quota",
        "mode": "mutualise",
        "site": "ABJ",
        "palier": "starter",
        "sieges": 10,
    }
    r = await client_org.post("/v1/services", json=corps)
    assert r.status_code == 202, r.text
    sid = await _id_service(client_org, "Quota")

    r = await client_org.post(f"/v1/services/{sid}/sieges", json={"userId": "x"})
    assert r.status_code == 402


async def test_commande_fermee_par_defaut(client_org, monkeypatch):
    """La commande est refusée, sauf slug installable et ouvert, ou démo simulée."""

    async def noms() -> set[str]:
        return {s["nom"] for s in (await client_org.get("/v1/services")).json()["donnees"]}

    avant = await noms()
    for f in (await client_org.get("/v1/catalogue/services")).json()["donnees"]:
        corps = {
            "catalogSlug": f["slug"],
            "nom": "Refusé",
            "mode": f["modes"][0],
            "site": "ABJ",
            "palier": f["paliers"][0]["code"],
        }
        r = await client_org.post("/v1/services", json=corps)
        assert r.status_code == 422, r.text
        assert r.json()["erreur"]["code"] == "non_porte"
        assert f["nom"] in r.json()["erreur"]["message"]
        assert f["commandeOuverte"] is False
    assert await noms() == avant

    # Un slug ouvert n'ouvre que lui ; nommer un service sans installateur ne l'ouvre pas.
    monkeypatch.setattr(reglages(), "services_ouverts", ["wordpress", "visio"])
    for slug in ("drive-pro", "visio"):
        r = await client_org.post("/v1/services", json={**CORPS, "catalogSlug": slug})
        assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte", r.text
    for chemin in ("/v1/catalogue/services", "/v1/public/catalogue/services"):
        d = (await client_org.get(chemin)).json()
        fiches = d["donnees"] if isinstance(d, dict) else d
        assert [f["slug"] for f in fiches if f["commandeOuverte"]] == ["wordpress"], chemin

    # La démo simulée ouvre tout ; un vrai OpenStack ne se fait pas passer pour elle.
    monkeypatch.setattr(reglages(), "simuler_socles", True)
    r = await client_org.post("/v1/services", json=CORPS)
    assert r.status_code == 202, r.text
    monkeypatch.setattr(reglages(), "fournisseur", "openstack")
    r = await client_org.post("/v1/services", json=CORPS)
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte", r.text


async def test_souscription_existante_reste_gerable(client_org, monkeypatch):
    """Fermer la commande ne touche pas aux souscriptions déjà là."""
    monkeypatch.setattr(reglages(), "simuler_socles", True)
    r = await client_org.post("/v1/services", json={**CORPS, "nom": "Ancien", "sieges": 5})
    assert r.status_code == 202, r.text
    monkeypatch.setattr(reglages(), "simuler_socles", False)
    sid = await _id_service(client_org, "Ancien")
    r = await client_org.get(f"/v1/services/{sid}")
    assert r.status_code == 200 and r.json()["statut"] == "operationnel"
    r = await client_org.patch(f"/v1/services/{sid}", json={"siegesSouscrits": 6})
    assert r.status_code == 200, r.text
    r = await client_org.get("/v1/membres")
    membre = r.json()["donnees"][0]["userId"]
    r = await client_org.post(f"/v1/services/{sid}/sieges", json={"userId": membre})
    assert r.status_code == 201, r.text
    r = await client_org.delete(f"/v1/services/{sid}", params={"confirmation": "Ancien"})
    assert r.status_code == 202, r.text
