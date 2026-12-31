"""Deux organisations : aucune ne crée, ne branche ni n'attribue chez l'autre."""

ESPACE = "espace-demo-abj"
CREATIONS = {
    "/v1/reseaux": {"nom": "r", "cidr": "10.9.0.0/24"},
    "/v1/ips": {"site": "ABJ"},
    "/v1/groupes-securite": {"nom": "g"},
    "/v1/load-balancers": {"nom": "lb", "layer": "l7", "exposure": "interne"},
    "/v1/vpn": {
        "nom": "v",
        "type": "ipsec",
        "passerelleDistante": "1.2.3.4",
        "reseauxAnnonces": ["10.8.0.0/24"],
    },
    "/v1/volumes": {"nom": "v", "tailleGo": 10, "classe": "ssd"},
    "/v1/buckets": {"nom": "b-voisin", "region": "ABJ", "classe": "chaud"},
    "/v1/bases": {"nom": "b", "moteur": "postgresql", "version": "16", "palier": "s1"},
}


async def test_rien_ne_se_cree_dans_l_espace_d_une_autre(client_org):
    for chemin, corps in CREATIONS.items():
        r = await client_org.post(chemin, json={"espaceId": ESPACE, **corps})
        assert r.status_code == 404, (chemin, r.status_code, r.text)
        assert "Espace" in r.json()["erreur"]["message"], (chemin, r.text)


async def _vm(client, **champs):
    images = (await client.get("/v1/catalogue/images")).json()
    corps = {
        "espaceId": ESPACE,
        "imageId": images[0]["id"],
        "vcpu": 2,
        "ramGo": 4,
        "diskGo": 40,
        **champs,
    }
    return await client.post("/v1/vms", json=corps)


async def test_une_machine_se_branche_sur_un_reseau_de_son_espace(client):
    r = await _vm(client, nom="pontee", reseauId="vmbr0")
    assert r.status_code == 422 and "reseauId" in r.json()["champs"], r.text
    r = await client.post(
        "/v1/bases",
        json={"espaceId": ESPACE, "reseauId": "vmbr0", **CREATIONS["/v1/bases"]},
    )
    assert r.status_code == 422, r.text
    r = await client.post(
        "/v1/reseaux", json={"espaceId": ESPACE, "nom": "branche", "cidr": "10.77.0.0/24"}
    )
    assert r.status_code == 201, r.text
    r = await _vm(client, nom="branchee", reseauId=r.json()["id"])
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text


async def test_groupe_et_volume_refusent_une_machine_inconnue(client):
    r = await client.post("/v1/groupes-securite", json={"espaceId": ESPACE, "nom": "gs-iso"})
    assert r.status_code == 201, r.text
    r = await client.put(
        f"/v1/groupes-securite/{r.json()['id']}/attachements", json={"cibles": ["101"]}
    )
    assert r.status_code == 404, r.text
    r = await client.post(
        "/v1/volumes",
        json={
            "espaceId": ESPACE,
            "nom": "vol-iso",
            "tailleGo": 10,
            "classe": "ssd",
            "attacherA": "101",
        },
    )
    assert r.status_code == 404, r.text


async def test_une_ressource_ne_change_pas_d_espace(client):
    r = await client.get("/v1/reseaux/reseau-demo-prod")
    corps = {"nom": r.json()["nom"], "cidr": r.json()["cidr"]}
    r = await client.patch(
        "/v1/reseaux/reseau-demo-prod", json={**corps, "espaceId": "un-autre-espace"}
    )
    assert r.status_code == 422, r.text
    r = await client.patch("/v1/reseaux/reseau-demo-prod", json={**corps, "espaceId": ESPACE})
    assert r.status_code == 200, r.text


async def test_catalogue_des_modeles_reserve_a_l_equipe(client_org):
    r = await client_org.post(
        "/v1/ia/modeles",
        json={
            "nom": "X",
            "slug": "x/y",
            "editeur": "X",
            "famille": "texte",
            "hebergement": "externe",
            "residence": "US",
            "licence": "x",
        },
    )
    assert r.status_code == 403, r.text


async def test_une_cle_d_api_ne_lit_que_sa_portee(client):
    cles = {}
    for portee in ("vm.power", "org.dashboard.view"):
        r = await client.post("/v1/securite/cles-api", json={"nom": portee, "portee": [portee]})
        assert r.status_code == 201, r.text
        cles[portee] = {"X-Api-Key": r.json()["secret"]}
    client.headers.pop("Authorization")
    r = await client.get("/v1/deploiements", headers=cles["vm.power"])
    assert r.status_code == 403, r.text
    r = await client.get("/v1/deploiements", headers=cles["org.dashboard.view"])
    assert r.status_code == 200, r.text
