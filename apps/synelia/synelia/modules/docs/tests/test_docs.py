"""Tests de la documentation & formation."""

PUB = {"Authorization": ""}


async def test_bac_a_sable_refuse(client_org):
    # Aucun environnement n'est créé : l'API le dit au lieu d'annoncer un bac « actif ».
    r = await client_org.post("/v1/docs/bac-a-sable", json={"dureeHeures": 4})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte", r.text
    r = await client_org.get("/v1/docs/bac-a-sable")
    assert r.status_code == 404


async def test_attestation_de_suivi(client_org):
    url = "/v1/docs/certificats/services-manages"
    assert (await client_org.get(url)).status_code == 404
    for module in ("mod-drive", "mod-email", "mod-web"):
        r = await client_org.post(
            f"/v1/docs/parcours/services-manages/modules/{module}/completion", json={}
        )
        assert r.status_code == 200, r.text
        assert ("attestationUrl" in r.json()) is (module == "mod-web")
    assert r.json()["attestationUrl"].endswith(url)
    r = await client_org.get(url)
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    assert b"ni certification" in r.content


async def test_parcours_liste(client_org):
    r = await client_org.get("/v1/docs/parcours")
    assert r.status_code == 200
    assert len(r.json()) == 3


async def test_parcours_obtenir(client_org):
    r = await client_org.get("/v1/docs/parcours/decouverte")
    assert r.status_code == 200, r.text
    assert r.json()["parcours"]["slug"] == "decouverte"
    r = await client_org.get("/v1/docs/parcours/inconnu")
    assert r.status_code == 404


async def test_progression_completion(client_org):
    r = await client_org.post(
        "/v1/docs/parcours/decouverte/modules/mod-premiers-pas/completion", json={"score": 80}
    )
    assert r.status_code == 200, r.text
    assert r.json()["pctComplete"] == 20.0
    assert r.json()["modulesTermines"] == ["mod-premiers-pas"]

    r = await client_org.get("/v1/docs/progression")
    assert r.status_code == 200
    assert len(r.json()) == 1


async def test_module_inconnu(client_org):
    r = await client_org.post("/v1/docs/parcours/decouverte/modules/inconnu/completion", json={})
    assert r.status_code == 404


async def test_sections_public(client_org):
    r = await client_org.get("/v1/docs/sections", headers=PUB)
    assert r.status_code == 200
    assert len(r.json()) == 4
