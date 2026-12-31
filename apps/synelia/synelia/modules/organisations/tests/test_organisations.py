"""Organisations : création (avec administrateur), liste, synthèse, suspension, emprunt d'identité.

Reste sur `client` (admin plateforme) : `org.manage` est réservé `super_admin` par le
RBAC (créer/modifier une Organisation est une action d'équipe — un client s'inscrit via
`/auth/inscription`, il ne crée pas d'organisation par cette API). Le côté client est
vérifié par `test_rbac_client.py` (accès refusé là où il faut)."""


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


async def test_demande_de_cloture_enregistree_sans_rien_supprimer(client_org):
    org = (await client_org.get("/v1/organisations")).json()["donnees"][0]
    url = f"/v1/organisations/{org['id']}/demande-fermeture"
    tickets = "/v1/support/tickets"

    assert (await client_org.delete(url)).json()["erreur"]["code"] == "cloture_non_demandee"
    r = await client_org.post(url, params={"confirmation": "faux"}, json={})
    assert r.status_code == 422, r.text

    r = await client_org.post(
        url, params={"confirmation": org["nom"]}, json={"motif": "Fin de projet"}
    )
    assert r.status_code == 201, r.text
    demande = r.json()["demandeFermeture"]
    assert demande["motif"] == "Fin de projet" and "@" in demande["demandeePar"]
    # L'organisation reste telle quelle ; l'équipe support a un ticket à traiter.
    assert r.json()["statut"] == org["statut"] == "active"
    ticket = (await client_org.get(tickets)).json()["donnees"][0]
    assert ticket["numero"] == demande["ticketNumero"] and ticket["statut"] == "ouvert"

    r = await client_org.post(url, params={"confirmation": org["nom"]}, json={})
    assert r.status_code == 409, r.text

    r = await client_org.delete(url)
    assert r.status_code == 200 and "demandeFermeture" not in r.json(), r.text
    assert (await client_org.get(tickets)).json()["donnees"][0]["statut"] == "resolu"


async def test_cloture_refusee_pour_une_autre_organisation(client_org):
    r = await client_org.post(
        "/v1/organisations/org-voisine/demande-fermeture",
        params={"confirmation": "Voisine"},
        json={},
    )
    assert r.status_code == 404, r.text
