"""Organisations : création (avec administrateur), liste, synthèse, suspension, emprunt d'identité.

Reste sur `client` (admin plateforme) : `org.manage` est réservé `super_admin` par le
RBAC (créer/modifier une Organisation est une action d'équipe — un client s'inscrit via
`/auth/inscription`, il ne crée pas d'organisation par cette API). Le côté client est
vérifié par `test_rbac_client.py` (accès refusé là où il faut)."""

from synelia_db.modeles import CleApi
from synelia_db.session import fabrique
from synelia_kernel import courriel

from synelia.securite import hacher_jeton


async def test_cycle_organisation(client):
    r = await client.get("/v1/organisations")
    assert r.status_code == 200
    assert r.json()["pagination"]["total"] >= 1

    corps = {
        "nom": "Acme CI",
        "pays": "CI",
        "secteur": "Fintech",
        "administrateur": {"nom": "Awa K.", "email": "awa@acme.ci"},
    }
    r = await client.post("/v1/organisations", json=corps)
    assert r.status_code == 201, r.text
    org = r.json()
    assert org["nom"] == "Acme CI" and org["statut"] == "active"
    oid = org["id"]
    assert org["utilisateurs"] == 1

    r = await client.get(f"/v1/organisations/{oid}")
    assert r.status_code == 200 and r.json()["nom"] == "Acme CI"

    r = await client.get(f"/v1/organisations/{oid}/synthese")
    assert r.status_code == 200
    syn = r.json()
    assert syn["organisation"]["id"] == oid
    assert syn["synthese"]["espaces"] == 0
    assert syn["impayes"] == [] and syn["tickets"] == []

    r = await client.patch(f"/v1/organisations/{oid}", json={"secteur": "Banque"})
    assert r.status_code == 200 and r.json()["secteur"] == "Banque"

    r = await client.post(
        f"/v1/organisations/{oid}/suspension",
        params={"confirmation": "mauvais"},
        json={"motif": "test"},
    )
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "confirmation_invalide"

    r = await client.post(
        f"/v1/organisations/{oid}/suspension",
        params={"confirmation": "Acme CI"},
        json={"motif": "impayés"},
    )
    assert r.status_code == 200 and r.json()["statut"] == "suspendue"

    r = await client.delete(f"/v1/organisations/{oid}/suspension")
    assert r.status_code == 200 and r.json()["statut"] == "active"

    r = await client.post(
        f"/v1/organisations/{oid}/emprunt-identite", json={"motif": "support", "dureeMin": 5}
    )
    assert r.status_code == 201 and r.json()["accessToken"]


async def test_organisations_doublon_nom(client):
    corps = {"nom": "Unique Org", "pays": "CI"}
    r = await client.post("/v1/organisations", json=corps)
    assert r.status_code == 201
    r = await client.post("/v1/organisations", json=corps)
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "nom_deja_pris"


async def test_utilisateurs(client):
    r = await client.get("/v1/utilisateurs")
    assert r.status_code == 200
    assert r.json()["pagination"]["total"] >= 1


async def test_suspension_previent_et_coupe_les_cles(client, monkeypatch):
    boite = []
    monkeypatch.setenv(courriel.ENV_HOTE, "smtp.invalid")
    monkeypatch.setenv(courriel.ENV_UTILISATEUR, "test@invalid")
    monkeypatch.setattr(courriel, "_envoyer_bloquant", lambda *a: boite.append(a[:2]))
    r = await client.post(
        "/v1/organisations",
        json={
            "nom": "Suspendue CI",
            "pays": "CI",
            "administrateur": {"nom": "Ama K.", "email": "ama@suspendue.example"},
        },
    )
    assert r.status_code == 201, r.text
    oid = r.json()["id"]
    async with fabrique()() as s:  # une clé se crée par un membre, ici posée d'avance
        s.add(
            CleApi(
                org_id=oid,
                nom="ci",
                prefixe="syn_ci",
                secret_hash=hacher_jeton("syn_ci.secret"),
                portee=["org.dashboard.view"],
                role_emetteur="org_admin",
            )
        )
        await s.commit()
    cle = {"X-Api-Key": "syn_ci.secret", "Authorization": ""}
    assert (await client.get("/v1/organisations", headers=cle)).status_code == 200

    boite.clear()
    r = await client.post(
        f"/v1/organisations/{oid}/emprunt-identite", json={"motif": "SYN-1", "dureeMin": 5}
    )
    assert r.status_code == 201, r.text
    r = await client.post(
        f"/v1/organisations/{oid}/suspension",
        params={"confirmation": "Suspendue CI"},
        json={"motif": "impayés", "notifier": True},
    )
    assert r.status_code == 200, r.text
    assert [a for a, _ in boite] == ["ama@suspendue.example"] * 2
    r = await client.get("/v1/organisations", headers=cle)
    assert r.status_code == 403 and r.json()["erreur"]["code"] == "organisation_suspendue"
