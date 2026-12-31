"""Relais SMTP (Web Cloud) : relais par org, clés, identifiants, messages, test, webhooks."""


async def test_cycle_relais(client_org):
    r = await client_org.get("/v1/web/smtp")
    assert r.status_code == 200
    assert r.json()["actif"] is False  # relais par défaut inactif

    r = await client_org.post(
        "/v1/web/smtp", json={"domainesAutorises": ["exemple.ci"], "quotaJour": 500}
    )
    assert r.status_code == 202, r.text
    assert r.json()["type"] == "smtp.activate" and r.json()["statut"] == "done"

    relais = (await client_org.get("/v1/web/smtp")).json()
    assert relais["actif"] is True
    assert relais["hote"] == "smtp.synelia.cloud"
    assert 587 in relais["ports"]

    r = await client_org.post("/v1/web/smtp", json={"domainesAutorises": ["autre.ci"]})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "relais_deja_actif"

    r = await client_org.patch("/v1/web/smtp", json={"domainesAutorises": ["exemple.ci", "b.ci"]})
    assert r.status_code == 200 and "b.ci" in r.json()["domainesAutorises"]

    # Régression : `quotaJour` (champ plat du contrat) doit se répercuter sur le quota
    # imbriqué réellement appliqué par le relais, pas se perdre à côté de `quota`.
    r = await client_org.patch("/v1/web/smtp", json={"quotaJour": 4000})
    assert r.status_code == 200 and r.json()["quota"]["parJour"] == 4000
    relais = (await client_org.get("/v1/web/smtp")).json()
    assert relais["quota"]["parJour"] == 4000

    r = await client_org.post(
        "/v1/web/smtp/test", json={"destinataire": "x@exemple.ci", "de": "y@exemple.ci"}
    )
    assert r.status_code == 200 and r.json()["envoye"] is True

    r = await client_org.get("/v1/web/smtp/messages")
    assert r.status_code == 200 and r.json()["donnees"] == []


async def test_cles_smtp(client_org):
    await client_org.post("/v1/web/smtp", json={"domainesAutorises": ["exemple.ci"]})
    r = await client_org.post("/v1/web/smtp/cles", json={"nom": "app-prod", "quotaJour": 200})
    assert r.status_code == 201, r.text
    secret = r.json()
    assert secret["motDePasse"] and secret["hote"] == "smtp.synelia.cloud"
    cle = secret["cle"]
    cid = cle["id"]

    r = await client_org.patch(f"/v1/web/smtp/cles/{cid}", json={"quotaJour": 300})
    assert r.status_code == 200 and r.json()["quotaJour"] == 300

    r = await client_org.delete(f"/v1/web/smtp/cles/{cid}", params={"confirmation": "mauvais"})
    assert r.status_code == 422
    r = await client_org.delete(f"/v1/web/smtp/cles/{cid}", params={"confirmation": "app-prod"})
    assert r.status_code == 204
    cles = (await client_org.get("/v1/web/smtp/cles")).json()
    assert cles[0]["statut"] == "revoquee"


async def test_identifiants_regenerer(client_org):
    await client_org.post("/v1/web/smtp", json={"domainesAutorises": ["exemple.ci"]})
    r = await client_org.post("/v1/web/smtp/identifiants", json={"confirmation": "regenerer"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["motDePasse"] and body["identifiant"]


async def test_webhooks_smtp(client_org):
    await client_org.post("/v1/web/smtp", json={"domainesAutorises": ["exemple.ci"]})
    r = await client_org.post(
        "/v1/web/smtp/webhooks",
        json={"url": "https://app.ci/cb", "evenements": ["rebond", "rejete"]},
    )
    assert r.status_code == 201, r.text
    w = r.json()
    wid = w["id"]
    assert w["actif"] is True and w["secretDefini"] is False

    r = await client_org.patch(
        f"/v1/web/smtp/webhooks/{wid}",
        json={"url": "https://app.ci/cb2", "evenements": ["rebond"], "actif": False},
    )
    assert r.status_code == 200 and r.json()["actif"] is False

    r = await client_org.post(f"/v1/web/smtp/webhooks/{wid}/test")
    assert r.status_code == 200 and r.json()["envoye"] is True

    r = await client_org.delete(f"/v1/web/smtp/webhooks/{wid}")
    assert r.status_code == 204
    assert (await client_org.get("/v1/web/smtp/webhooks")).json() == []


async def test_erreurs_smtp(client_org):
    # Branches d'erreur simule-couvrables : PATCH avant activation (404), 404 sur les
    # endpoints détail (clés, webhooks), 422 confirmation, liste filtrée.
    r = await client_org.patch("/v1/web/smtp", json={"domainesAutorises": ["x.ci"]})
    assert r.status_code == 404

    for methode, chemin, kwargs in [
        ("patch", "/v1/web/smtp/cles/cle-inexistante", {"json": {"quotaJour": 1}}),
        ("delete", "/v1/web/smtp/cles/cle-inexistante", {"params": {"confirmation": "x"}}),
        ("delete", "/v1/web/smtp/webhooks/wh-inexistant", {}),
    ]:
        r = await getattr(client_org, methode)(chemin, **kwargs)
        assert r.status_code == 404, (methode, chemin, r.text)

    await client_org.post("/v1/web/smtp", json={"domainesAutorises": ["exemple.ci"]})
    r = await client_org.post("/v1/web/smtp/cles", json={"nom": "ci", "quotaJour": 10})
    assert r.status_code == 201, r.text
    cid = r.json()["cle"]["id"]
    r = await client_org.delete(f"/v1/web/smtp/cles/{cid}", params={"confirmation": "mauvais"})
    assert r.status_code == 422
    r = await client_org.get("/v1/web/smtp/cles", params={"statut": "active"})
    assert r.status_code == 200 and any(c["id"] == cid for c in r.json())


async def test_domaine_d_une_autre_organisation_refuse(client_org):
    from synelia_db.modeles import Organisation, Ressource
    from synelia_db.session import fabrique
    from synelia_kernel.ids import nouvel_id

    autre = nouvel_id()
    async with fabrique()() as s:
        s.add(Organisation(id=autre, nom=f"Autre {autre}"))
        await s.flush()
        s.add(Ressource(id=nouvel_id(), org_id=autre, type="web_domaine", nom="voisin.ci"))
        await s.commit()
    for domaine in ("voisin.ci", "Mail.Voisin.ci", "pas un domaine"):
        r = await client_org.post("/v1/web/smtp", json={"domainesAutorises": [domaine]})
        assert r.status_code == 422, (domaine, r.text)
    r = await client_org.post("/v1/web/smtp", json={"domainesAutorises": ["Exemple.ci"]})
    assert r.status_code == 202, r.text
    r = await client_org.patch("/v1/web/smtp", json={"domainesAutorises": ["voisin.ci"]})
    assert r.status_code == 422, r.text
    r = await client_org.post(
        "/v1/web/smtp/cles", json={"nom": "k", "domainesAutorises": ["voisin.ci"]}
    )
    assert r.status_code == 422, r.text
    assert (await client_org.get("/v1/web/smtp")).json()["domainesAutorises"] == ["exemple.ci"]


async def test_authentification_relue_dans_le_dns(client_org, monkeypatch):
    from synelia.modules.web_smtp import service
    from synelia_openstack.courriel_dns import DNSException
    from synelia_openstack.relais_smtp import RelaisSmtpSimule

    dns = {
        "bon.ci": {"spf": "valide", "dkim": "valide", "dmarc": "p=reject"},
        "moyen.ci": {"spf": "invalide", "dkim": "valide", "dmarc": "p=none"},
    }

    def verifier(_self, domaine):
        if domaine not in dns:
            raise DNSException
        return dns[domaine]

    monkeypatch.setattr(RelaisSmtpSimule, "verifier_domaine", verifier)
    monkeypatch.setattr(service, "RELECTURE_DNS_S", -1)

    async def etat() -> dict:
        a = (await client_org.get("/v1/web/smtp")).json()["authentification"]
        assert a.pop("selecteurDkim", "synelia") == "synelia"
        return a

    corps = {"domainesAutorises": ["bon.ci"], "quotaJour": 500}
    assert (await client_org.post("/v1/web/smtp", json=corps)).status_code == 202
    assert await etat() == dns["bon.ci"]
    # Un état n'est bon que s'il l'est pour tous les domaines.
    corps = {"domainesAutorises": ["bon.ci", "moyen.ci"]}
    r = await client_org.patch("/v1/web/smtp", json=corps)
    assert r.json()["authentification"]["spf"] == "invalide"
    assert await etat() == dns["moyen.ci"]
    # DNS en panne : le dernier état lu, y compris après un redémarrage ; jamais celui
    # d'autres domaines.
    lu = dict(dns["moyen.ci"])
    dns.clear()
    assert await etat() == lu
    service._relus.clear()
    assert await etat() == lu
    await client_org.patch("/v1/web/smtp", json={"domainesAutorises": ["neuf.ci"]})
    assert await etat() == {"spf": "absent", "dkim": "absent", "dmarc": ""}
