"""Tests du module Sauvegarde : plans, points, restaurations, conformité 3-2-1."""


def _plan(valeur: str = "vm-app-01") -> dict:
    return {
        "nom": "sauvegarde-prod",
        "scope": {"type": "ressource", "valeur": valeur},
        "frequence": "quotidien",
        "mode": "complete",
        "retentionJours": 30,
        "immutable": True,
        "destinations": [{"type": "local"}, {"type": "autre_site"}],
        "chiffrement": {"mode": "synelia"},
    }


async def _espace(client_org) -> str:
    existants = (await client_org.get("/v1/espaces")).json()["donnees"]
    for e in existants:
        if e["code"] == "demo-abj":
            return e["id"]
    r = await client_org.post(
        "/v1/espaces",
        json={
            "code": "demo-abj",
            "offerId": "offre-espace-pro",
            "site": "ABJ",
            "cidr": "10.10.0.0/16",
            "quota": {"vcpu": 16, "ramGo": 64, "stockageTo": 2},
        },
    )
    assert r.status_code == 202, r.text
    return (await client_org.get("/v1/espaces")).json()["donnees"][0]["id"]


async def _creer_vm(client_org, espace_id: str, nom: str) -> str:
    gabarits = (await client_org.get("/v1/catalogue/gabarits")).json()
    images = (await client_org.get("/v1/catalogue/images")).json()
    gabarit = next(
        (g["id"] for g in gabarits if g["id"].lower() in {"small", "g1.small", "s1.small"}),
        gabarits[0]["id"],
    )
    r = await client_org.post(
        "/v1/vms",
        json={"espaceId": espace_id, "nom": nom, "imageId": images[0]["id"], "gabarit": gabarit},
    )
    assert r.status_code == 202, r.text
    vms = (await client_org.get("/v1/vms")).json()["donnees"]
    return next(v["id"] for v in vms if v["nom"] == nom)


async def test_cycle_plan_sauvegarde(client_org):
    r = await client_org.post("/v1/sauvegarde/plans", json=_plan())
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["nom"] == "sauvegarde-prod" and plan["ressourcesProtegees"] == 1

    dup = await client_org.post("/v1/sauvegarde/plans", json=_plan())
    assert dup.status_code == 409

    r = await client_org.get("/v1/sauvegarde/plans")
    assert r.status_code == 200 and r.json()["pagination"]["total"] == 1

    plan_id = plan["id"]

    r = await client_org.patch(
        f"/v1/sauvegarde/plans/{plan_id}", json={**_plan(), "nom": "sauvegarde-prod-v2"}
    )
    assert r.status_code == 200 and r.json()["nom"] == "sauvegarde-prod-v2"


async def test_execution_creer_point_et_verification(client_org):
    """`backup-service-hasattr-always-true` : une VM sans volume Cinder supplémentaire
    attaché (le cas de la quasi-totalité du parc) ne doit plus jamais tomber sur l'appel
    voué à l'échec du service OpenStack « backup » (absent du catalogue Keystone) — elle
    est protégée pour de vrai par un instantané Nova/Glance de la VM entière, comme le
    fait déjà `vm.snapshot`."""
    espace_id = await _espace(client_org)
    vm_id = await _creer_vm(client_org, espace_id, "vm-sans-volume")
    r = await client_org.post("/v1/sauvegarde/plans", json=_plan(valeur=vm_id))
    plan_id = r.json()["id"]

    r = await client_org.post(f"/v1/sauvegarde/plans/{plan_id}/execution")
    assert r.status_code == 202, r.text
    travail = r.json()
    assert travail["type"] == "backup.run" and travail["statut"] == "done", travail

    r = await client_org.get("/v1/sauvegarde/points")
    assert r.status_code == 200
    points = r.json()["donnees"]
    assert len(points) == 1
    point = points[0]
    assert point["planId"] == plan_id and point["verifie"] is False

    r = await client_org.post(f"/v1/sauvegarde/points/{point['id']}/verification")
    assert r.status_code == 202, r.text
    assert r.json()["type"] == "backup.verify"

    r = await client_org.get("/v1/sauvegarde/points")
    assert all(p["verifie"] for p in r.json()["donnees"])


async def test_execution_sans_ressource_reelle_echoue_honnetement(client_org):
    """Ni VM identifiable ni volume Cinder attaché (scope qui ne désigne rien de réel) :
    échec honnête et actionnable, plus jamais l'erreur de catalogue de service confuse
    provoquée par l'ancien `hasattr(c, "backup")`, structurellement toujours vrai."""
    r = await client_org.post("/v1/sauvegarde/plans", json=_plan(valeur="rien-de-connu"))
    plan_id = r.json()["id"]

    r = await client_org.post(f"/v1/sauvegarde/plans/{plan_id}/execution")
    assert r.status_code == 202, r.text
    travail = r.json()
    assert travail["statut"] == "failed", travail
    assert "aucune vm" in travail["erreur"]["message"].lower()


async def test_restauration(client_org):
    espace_id = await _espace(client_org)
    vm_id = await _creer_vm(client_org, espace_id, "vm-restauration")
    await client_org.post("/v1/sauvegarde/plans", json=_plan(valeur=vm_id))
    plan_id = (await client_org.get("/v1/sauvegarde/plans")).json()["donnees"][0]["id"]
    await client_org.post(f"/v1/sauvegarde/plans/{plan_id}/execution")
    point = (await client_org.get("/v1/sauvegarde/points")).json()["donnees"][0]

    corps = {
        "pointId": point["id"],
        "cible": "nouvelle_ressource",
        "nomCible": "vm-recupere",
        "granularite": "fichiers",
    }
    r = await client_org.post("/v1/sauvegarde/restaurations", json=corps)
    assert r.status_code == 202, r.text
    assert r.json()["type"] == "backup.restore"

    r = await client_org.get("/v1/sauvegarde/restaurations")
    assert r.status_code == 200 and len(r.json()["donnees"]) == 1
    res_id = r.json()["donnees"][0]["id"]

    r = await client_org.get(f"/v1/sauvegarde/restaurations/{res_id}")
    assert r.status_code == 200 and r.json()["statut"] == "done"


async def test_conformite_calculee_depuis_plans_points(client_org):
    await client_org.post("/v1/sauvegarde/plans", json=_plan())
    # plan créé sans exécution → pas de point → non protégé (données réelles, aucune valeur inventée)
    r = await client_org.get("/v1/sauvegarde/conformite")
    assert r.status_code == 200, r.text
    lignes = r.json()["donnees"]
    assert len(lignes) == 1
    assert lignes[0]["protection"] in ("protegee", "non_protegee", "echec")
    assert "regle321" in lignes[0]


async def test_supprimer_plan_avec_confirmation(client_org):
    r = await client_org.post("/v1/sauvegarde/plans", json=_plan())
    plan_id = r.json()["id"]

    r = await client_org.delete(
        f"/v1/sauvegarde/plans/{plan_id}", params={"confirmation": "mauvais"}
    )
    assert r.status_code == 422

    r = await client_org.delete(
        f"/v1/sauvegarde/plans/{plan_id}", params={"confirmation": "sauvegarde-prod"}
    )
    assert r.status_code == 204

    r = await client_org.get("/v1/sauvegarde/plans")
    assert r.json()["pagination"]["total"] == 0


async def test_plan_rattache_aux_machines(client_org, monkeypatch):
    """`Vm.backupPlanId` protège vraiment : le plan compte la machine, son exécution produit un
    point par machine, et un plan inconnu est refusé au lieu d'afficher une fausse protection."""
    espace_id = await _espace(client_org)
    vms = [await _creer_vm(client_org, espace_id, f"vm-plan-{i}") for i in (1, 2, 3)]
    corps = {**_plan(), "scope": {"type": "tag", "valeur": "personne"}, "immutable": False}
    plan_id = (await client_org.post("/v1/sauvegarde/plans", json=corps)).json()["id"]

    r = await client_org.patch(f"/v1/vms/{vms[0]}", json={"backupPlanId": "inconnu"})
    assert r.status_code == 422 and "backupPlanId" in r.text, r.text
    assert "backupPlanId" not in (await client_org.get(f"/v1/vms/{vms[0]}")).json()

    for vm in vms[:2]:
        r = await client_org.patch(f"/v1/vms/{vm}", json={"backupPlanId": plan_id})
        assert r.status_code == 200 and r.json()["backupPlanId"] == plan_id, r.text
    plan = (await client_org.get(f"/v1/sauvegarde/plans/{plan_id}")).json()
    assert plan["ressourcesProtegees"] == 2
    r = await client_org.get("/v1/sauvegarde/plans", params={"ressourceId": vms[0]})
    assert [p["id"] for p in r.json()["donnees"]] == [plan_id]
    r = await client_org.get("/v1/sauvegarde/plans", params={"ressourceId": vms[2]})
    assert r.json()["donnees"] == []

    # Une machine en échec : l'autre est sauvegardée, et le plan ne se dit pas « ok ».
    from synelia.modules.sauvegarde import service

    vrai = service._capturer

    async def capturer(ctx, plan, vm, volumes):
        if vm.id == vms[1]:
            raise RuntimeError("hyperviseur injoignable")
        return await vrai(ctx, plan, vm, volumes)

    monkeypatch.setattr(service, "_capturer", capturer)
    travail = (await client_org.post(f"/v1/sauvegarde/plans/{plan_id}/execution")).json()
    assert travail["statut"] == "done" and "vm-plan-2" in travail["taches"][1]["message"], travail
    plan = (await client_org.get(f"/v1/sauvegarde/plans/{plan_id}")).json()
    assert plan["dernierResultat"] == "partiel"
    monkeypatch.undo()

    travail = (await client_org.post(f"/v1/sauvegarde/plans/{plan_id}/execution")).json()
    assert travail["statut"] == "done", travail
    points = (await client_org.get("/v1/sauvegarde/points")).json()["donnees"]
    assert sorted(p["resourceNom"] for p in points) == ["vm-plan-1", "vm-plan-1", "vm-plan-2"]
    lignes = (await client_org.get("/v1/sauvegarde/conformite")).json()["donnees"]
    assert sorted(ligne["ressourceId"] for ligne in lignes) == sorted(vms[:2])

    # Détacher (chaîne vide), puis supprimer le plan : aucune machine ne garde un plan disparu.
    r = await client_org.patch(f"/v1/vms/{vms[0]}", json={"backupPlanId": ""})
    assert r.status_code == 200 and "backupPlanId" not in r.json(), r.text
    r = await client_org.delete(
        f"/v1/sauvegarde/plans/{plan_id}", params={"confirmation": corps["nom"]}
    )
    assert r.status_code == 204, r.text
    assert "backupPlanId" not in (await client_org.get(f"/v1/vms/{vms[1]}")).json()


async def test_creation_vm_refuse_un_plan_inconnu(client_org):
    espace_id = await _espace(client_org)
    image = (await client_org.get("/v1/catalogue/images")).json()[0]["id"]
    gabarit = (await client_org.get("/v1/catalogue/gabarits")).json()[0]
    r = await client_org.post(
        "/v1/vms",
        json={
            "espaceId": espace_id,
            "nom": "vm-x",
            "imageId": image,
            "gabarit": gabarit["id"],
            "backupPlanId": "inconnu",
        },
    )
    assert r.status_code == 422 and "backupPlanId" in r.text, r.text
