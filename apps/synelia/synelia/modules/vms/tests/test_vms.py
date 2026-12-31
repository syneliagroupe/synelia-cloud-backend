"""Modules /vms : cycle de vie d'une machine virtuelle, services amont, instantanés, lot."""

from synelia_fournisseurs.openstack import statut_nova
from synelia_kernel import erreurs
from synelia_testing import corriger_amont, sur_lab_reel


def _affirmer_amont_reel():
    """Garde-fou anti-fumée : sur lab réel, l'amont actif doit être Nova, jamais le
    simulé — sinon le test validerait une coquille sans impact OpenStack."""
    if sur_lab_reel():
        from synelia.modules.vms import service as _svc

        assert _svc.pilote_vm().type == "openstack", "lab réel mais amont simulé : test en fumée"


def _ids_serveurs_nova(nom: str) -> set | None:
    """Ids Nova portant `nom` (`None` hors lab) : instantanés avant/après — les noms
    de VM de test se répètent d'une passe à l'autre, un `find_server` par nom y est
    ambigu et lève `DuplicateResource`. `all_projects=True` : l'amont crée le serveur
    dans le projet de l'Espace (credential scellée), invisible au scope par défaut
    de la connexion admin (constaté : `db-xxx` créé mais `servers()` vide)."""
    if not sur_lab_reel():
        return None
    from synelia_testing import connexion_lab

    c = connexion_lab()
    assert c is not None, "lab réel injoignable"
    return {s.id for s in c.compute.servers(name=nom, all_projects=True)}


def _affirmer_serveur_nova(nom: str, avant: set):
    apres = _ids_serveurs_nova(nom)
    if apres is None:
        return
    assert len(apres - avant) == 1, (
        f"aucun serveur Nova {nom!r} créé : création sans impact OpenStack"
    )


def _affirmer_serveur_nova_absent(nom: str, avant: set):
    apres = _ids_serveurs_nova(nom)
    if apres is None:
        return
    # La suppression Nova est asynchrone : le serveur reste listé un temps (task_state
    # `deleting`, purge différée) après que l'API a rendu `done` — constaté en direct
    # (deux passes consécutives : le serveur de la passe N-1 avait disparu à la passe N).
    # On attend la disparition réelle au lieu d'exiger l'immédiat.
    import time

    for _ in range(30):
        if apres == avant:
            return
        time.sleep(3)
        apres = _ids_serveurs_nova(nom)
        assert apres is not None
    assert apres == avant, (
        f"serveur Nova {nom!r} toujours présent : suppression sans impact OpenStack"
    )


async def _espace_demo(client) -> str:
    r = await client.get("/v1/espaces")
    assert r.status_code == 200
    espaces = r.json()["donnees"]
    demo = next(e for e in espaces if e["code"] == "demo-abj")
    return demo["id"]


async def _gabarit_id(client, nom: str = "small") -> str:
    r = await client.get("/v1/catalogue/gabarits")
    assert r.status_code == 200
    gabarits = r.json()
    cible = nom.lower()
    for g in gabarits:
        if g["id"].lower() in {cible, f"g1.{cible}"} or g["nom"].lower() == cible:
            return g["id"]
    for g in gabarits:
        if cible in g["nom"].lower() or cible in g["id"].lower():
            return g["id"]
    raise AssertionError(f"gabarit {nom!r} introuvable: {[(g['id'], g['nom']) for g in gabarits]}")


async def _image_id(client) -> str:
    r = await client.get("/v1/catalogue/images")
    assert r.status_code == 200
    images = r.json()
    assert images, "No images available in catalogue"
    return images[0]["id"]


async def _creer_vm(client, espace_id: str, nom: str = "vm-test") -> str:
    _affirmer_amont_reel()
    avant = _ids_serveurs_nova(nom) or set()
    gabarit = await _gabarit_id(client)
    image_id = await _image_id(client)
    corps = {"espaceId": espace_id, "nom": nom, "imageId": image_id, "gabarit": gabarit}
    r = await client.post("/v1/vms", json=corps)
    assert r.status_code == 202, r.text
    assert r.json()["statut"] == "done"
    r2 = await client.get("/v1/vms")
    vms = r2.json()["donnees"]
    vm = next(v for v in vms if v["nom"] == nom)
    assert vm["statut"] == "running"
    _affirmer_serveur_nova(nom, avant)
    return vm["id"]


async def test_creer_et_lister_vm(client):
    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "web-nouveau")
    r = await client.get(f"/v1/vms/{vid}")
    assert r.status_code == 200
    vm = r.json()
    assert vm["statut"] == "running"
    assert vm["espaceId"] == espace_id
    assert vm["vcpu"] == 1 and vm["ramGo"] == 2
    assert any(i["type"] == "privee" for i in vm["ips"])


async def test_creer_vm_explicite_et_image_inconnue(client):
    espace_id = await _espace_demo(client)
    image_id = await _image_id(client)
    r = await client.post(
        "/v1/vms",
        json={
            "espaceId": espace_id,
            "nom": "vm-specs",
            "imageId": image_id,
            "vcpu": 1,
            "ramGo": 2,
            "diskGo": 20,
        },
    )
    assert r.status_code == 202, r.text
    r = await client.post(
        "/v1/vms",
        json={
            "espaceId": espace_id,
            "nom": "vm-bad-img",
            "imageId": "inexistante",
            "vcpu": 1,
            "ramGo": 2,
            "diskGo": 20,
        },
    )
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "validation"
    r = await client.post(
        "/v1/vms", json={"espaceId": espace_id, "nom": "vm-rien", "imageId": "debian-12"}
    )
    assert r.status_code == 422


async def test_creer_vm_nom_deja_pris(client):
    espace_id = await _espace_demo(client)
    await _creer_vm(client, espace_id, "dup")
    gabarit = await _gabarit_id(client)
    image_id = await _image_id(client)
    r = await client.post(
        "/v1/vms",
        json={
            "espaceId": espace_id,
            "nom": "dup",
            "imageId": image_id,
            "gabarit": gabarit,
        },
    )
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "nom_deja_pris"


async def test_modifier_vm(client):
    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "patch-me")
    r = await client.patch(f"/v1/vms/{vid}", json={"nom": "patch-me", "tags": ["web", "prod"]})
    assert r.status_code == 200
    assert set(r.json()["tags"]) == {"web", "prod"}
    await _creer_vm(client, espace_id, "autre")
    r = await client.patch(f"/v1/vms/{vid}", json={"nom": "autre"})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "nom_deja_pris"


async def test_supprimer_vm_confirmation(client):
    espace_id = await _espace_demo(client)
    avant = _ids_serveurs_nova("a-supprimer") or set()
    vid = await _creer_vm(client, espace_id, "a-supprimer")
    r = await client.delete(f"/v1/vms/{vid}", params={"confirmation": "mauvais"})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "confirmation_invalide"
    r = await client.delete(f"/v1/vms/{vid}", params={"confirmation": "a-supprimer"})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get("/v1/vms")
    assert all(v["nom"] != "a-supprimer" for v in r.json()["donnees"])
    _affirmer_serveur_nova_absent("a-supprimer", avant)


async def test_arret_demarrage_redemarrage(client):
    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "power")
    r = await client.post(f"/v1/vms/{vid}/arret", json={})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get(f"/v1/vms/{vid}")
    assert r.json()["statut"] == "stopped"
    r = await client.post(f"/v1/vms/{vid}/arret", json={})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "etat_deja_atteint"
    r = await client.post(f"/v1/vms/{vid}/demarrage", json={})
    assert r.status_code == 202
    r = await client.get(f"/v1/vms/{vid}")
    assert r.json()["statut"] == "running"
    r = await client.post(f"/v1/vms/{vid}/demarrage", json={})
    assert r.status_code == 409
    r = await client.post(f"/v1/vms/{vid}/redemarrage", json={})
    assert r.status_code == 202 and r.json()["statut"] == "done"


async def test_arret_demarrage_redemarrage_sans_corps(client):
    """Le contrat déclare le corps optionnel (requestBody.required=false) : un appel
    sans JSON du tout doit fonctionner, pas renvoyer 400 « Corps JSON illisible ou
    absent »."""
    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "power-sans-corps")
    r = await client.post(f"/v1/vms/{vid}/arret")
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.post(f"/v1/vms/{vid}/demarrage")
    assert r.status_code == 202
    r = await client.post(f"/v1/vms/{vid}/redemarrage")
    assert r.status_code == 202 and r.json()["statut"] == "done"


async def test_console_vm(client):
    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "console")
    r = await client.post(f"/v1/vms/{vid}/console")
    assert r.status_code == 201
    corps = r.json()
    assert corps["protocole"] == "vnc" and corps["url"]


async def test_journaux_vm(client):
    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "journaux")
    r = await client.get(f"/v1/vms/{vid}/journaux")
    assert r.status_code == 200
    corps = r.json()
    assert corps["lignes"] and all(
        x["niveau"] in ("INFO", "WARN", "ERROR", "DEBUG") for x in corps["lignes"]
    )


async def test_materiel_vm(client):
    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "materiel")
    corps = {"scsiControllers": 1, "nics": 2, "usb": False, "secureBoot": False}
    r = await client.put(f"/v1/vms/{vid}/materiel", json=corps)
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get(f"/v1/vms/{vid}")
    assert r.json()["hardware"] == corps
    # Ce qu'aucun socle ne pose est refusé, jamais écrit sur la fiche.
    for refuse in ({"scsiControllers": 2}, {"usb": True}, {"secureBoot": True}, {"vtpm": True}):
        r = await client.put(f"/v1/vms/{vid}/materiel", json={**corps, **refuse})
        assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte", refuse
    r = await client.put(f"/v1/vms/{vid}/materiel", json={**corps, "nics": 9})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "validation"
    assert (await client.get(f"/v1/vms/{vid}")).json()["hardware"] == corps


async def test_site_de_la_vm_est_celui_de_son_espace(client):
    espace_id = await _espace_demo(client)
    corps = await _corps_vm(client, espace_id, "autre-site", site="GBM")
    r = await client.post("/v1/vms", json=corps)
    assert r.status_code == 422 and "site" in r.json()["champs"], r.text


def _amont_refuse(*_a, **_k):
    raise erreurs.amont_indisponible("hyperviseur", "Refus de la plateforme.")


async def test_materiel_refuse_par_l_amont_laisse_la_fiche(client, monkeypatch):
    from synelia.modules.vms import service as vms_service

    vid = await _creer_vm(client, await _espace_demo(client), "materiel-refus")
    corriger_amont(
        monkeypatch, vms_service, "VmSimulee", "VmOpenStack", "cartes_reseau", _amont_refuse
    )
    corps = {"scsiControllers": 1, "nics": 3, "usb": False, "secureBoot": False}
    r = await client.put(f"/v1/vms/{vid}/materiel", json=corps)
    assert r.status_code == 202 and r.json()["statut"] == "failed"
    assert "Refus de la plateforme" in r.json()["erreur"]["message"]
    assert (await client.get(f"/v1/vms/{vid}")).json()["hardware"]["nics"] == 1


async def _corps_vm(client, espace_id: str, nom: str, **autres) -> dict:
    return {
        "espaceId": espace_id,
        "nom": nom,
        "imageId": await _image_id(client),
        "gabarit": await _gabarit_id(client),
        **autres,
    }


async def _vm_nommee(client, nom: str) -> dict:
    r = await client.get("/v1/vms", params={"parPage": 200})
    return next(v for v in r.json()["donnees"] if v["nom"] == nom)


async def _ips(client) -> list[dict]:
    return (await client.get("/v1/ips", params={"parPage": 200})).json()["donnees"]


async def test_ip_publique_a_la_creation_est_reservee_attachee_puis_rendue(client):
    espace_id = await _espace_demo(client)
    avant = {i["id"] for i in await _ips(client)}
    materiel = {"scsiControllers": 1, "nics": 2, "usb": False, "secureBoot": False}
    corps = await _corps_vm(
        client, espace_id, "avec-ip", ipPubliqueDemandee=True, hardware=materiel
    )
    r = await client.post("/v1/vms", json={**corps, "hardware": {**materiel, "usb": True}})
    assert r.status_code == 422
    r = await client.post("/v1/vms", json=corps)
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    vm = await _vm_nommee(client, "avec-ip")
    assert vm["hardware"]["nics"] == 2
    (ip,) = [i for i in await _ips(client) if i["id"] not in avant]
    assert ip["attachedTo"] == vm["id"] and ip["attachedLabel"] == "avec-ip"
    assert [i["adresse"] for i in vm["ips"] if i["type"] == "publique"] == [ip["adresse"]]
    assert sum(i["type"] == "privee" for i in vm["ips"]) == 1

    # Une seconde IP, réservée à part : elle survit à la machine, celle de la création non.
    r = await client.post("/v1/ips", json={"espaceId": espace_id, "site": "ABJ"})
    a_part = r.json()["id"]
    r = await client.put(f"/v1/ips/{a_part}/attachement", json={"cibleId": vm["id"]})
    assert r.status_code == 200, r.text
    r = await client.delete(f"/v1/vms/{vm['id']}", params={"confirmation": "avec-ip"})
    assert r.json()["statut"] == "done", r.text
    restantes = {i["id"]: i for i in await _ips(client)}
    assert ip["id"] not in restantes and not restantes[a_part].get("attachedTo")
    await client.delete(f"/v1/ips/{a_part}", params={"confirmation": restantes[a_part]["adresse"]})


async def test_ip_publique_refusee_par_l_amont_defait_la_creation(client, monkeypatch):
    from synelia.modules.vms import service as vms_service
    from synelia_fournisseurs.openstack import ReseauOpenStack
    from synelia_fournisseurs.simule import ReseauSimule

    detruits: list[str] = []
    for cls in (vms_service.VmSimulee, vms_service.VmOpenStack):
        origine = cls.supprimer
        monkeypatch.setattr(
            cls, "supprimer", lambda self, sid, o=origine: (detruits.append(sid), o(self, sid))[1]
        )
    espace_id = await _espace_demo(client)
    avant = await _ips(client)
    corps = await _corps_vm(client, espace_id, "ip-refusee", ipPubliqueDemandee=True)
    with monkeypatch.context() as mp:
        for cls in (ReseauSimule, ReseauOpenStack):
            mp.setattr(cls, "associer_ip", _amont_refuse)
        r = await client.post("/v1/vms", json=corps)
    travail = r.json()
    assert r.status_code == 202 and travail["statut"] == "rolled_back", r.text
    assert len(set(detruits)) == 1 and await _ips(client) == avant
    # La fiche reste, en erreur et sans adresse : relue, elle n'est pas prise pour une orpheline.
    vm = await _vm_nommee(client, "ip-refusee")
    vm = (await client.get(f"/v1/vms/{vm['id']}")).json()
    assert vm["statut"] == "error" and vm["ips"] == []
    # La relance refait tout, serveur compris.
    r = await client.post(f"/v1/travaux/{travail['id']}/relance")
    assert r.json()["statut"] == "done", r.text
    vm = (await client.get(f"/v1/vms/{vm['id']}")).json()
    assert vm["statut"] == "running" and {i["type"] for i in vm["ips"]} == {"privee", "publique"}


async def test_adresse_privee_inconnue_puis_completee_et_fausse_publique_retiree(
    client, monkeypatch
):
    from synelia.modules.vms import service as vms_service
    from synelia_fournisseurs import vm as v

    if sur_lab_reel():
        import pytest

        pytest.skip("le réel donne toujours l'adresse : cas Proxmox, joué sur le simulé")
    monkeypatch.setattr(vms_service, "_ATTENTE_IP_S", 0)
    creer = vms_service.VmSimulee.creer
    with monkeypatch.context() as mp:
        mp.setattr(
            vms_service.VmSimulee,
            "creer",
            lambda self, spec: v.VmAmont(creer(self, spec).id, v.StatutVm.en_marche, None),
        )
        mp.setattr(vms_service.VmSimulee, "ip_privee", lambda self, sid: None)
        vid = await _creer_vm(client, await _espace_demo(client), "sans-ip")
        r = await client.get(f"/v1/vms/{vid}")
        assert r.json()["statut"] == "running" and r.json()["ips"] == []

    # Fiche d'avant : une adresse publique calculée, qu'aucune réservation ne porte.
    from synelia_db.modeles import Ressource
    from synelia_db.session import fabrique

    async with fabrique()() as s:
        ligne = await s.get(Ressource, vid)
        fausse = {"adresse": "196.202.7.7", "type": "publique"}
        ligne.donnees = {**ligne.donnees, "ips": [fausse]}
        await s.commit()
    ips = (await client.get(f"/v1/vms/{vid}")).json()["ips"]
    assert [i["type"] for i in ips] == ["privee"] and ips[0]["adresse"].startswith("10.0.0.")


async def test_lot_interrompu_detruit_les_serveurs_deja_crees(client, monkeypatch):
    from synelia.modules.vms import service as vms_service

    espace_id = await _espace_demo(client)
    crees, detruits = [], []
    for cls in (vms_service.VmSimulee, vms_service.VmOpenStack):
        creer = cls.creer

        def _creer(self, spec, o=creer):
            if crees:
                _amont_refuse()
            srv = o(self, spec)
            crees.append(srv.id)
            return srv

        supprimer = cls.supprimer
        monkeypatch.setattr(cls, "creer", _creer)
        monkeypatch.setattr(
            cls, "supprimer", lambda self, sid, o=supprimer: (detruits.append(sid), o(self, sid))[1]
        )
    r = await client.get("/v1/catalogue/gabarits")
    g = r.json()[0] if isinstance(r.json(), list) else r.json()["donnees"][0]
    machine = {
        "nom": "lot-coupe",
        "quantite": 2,
        "imageId": await _image_id(client),
        "vcpu": g["vcpu"],
        "ramGo": g["ramGo"],
        "diskGo": g["diskGo"],
    }
    r = await client.post("/v1/vms/lot", json={"espaceId": espace_id, "machines": [machine]})
    assert r.status_code == 202 and r.json()["statut"] == "rolled_back", r.text
    assert crees and set(detruits) == set(crees)  # la suppression est idempotente


async def test_metriques_vm(client):
    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "metriques")
    r = await client.get(f"/v1/vms/{vid}/metriques", params={"fenetre": "7j"})
    assert r.status_code == 200
    corps = r.json()
    assert all(s["fenetre"] == "7j" for s in corps["series"])
    assert any(s["metrique"] == "cpu" for s in corps["series"])


async def test_migration_vm(client, monkeypatch):
    # `vm.migrate` rendait `done` en quelques secondes sans jamais appeler l'amont (cf.
    # memoire `vm-migrate-fake-success-bug`) : on verifie ici que `Compute.migrer()` est
    # bien invoque avec le bon serveur, pas seulement que le job se termine.
    from synelia.modules.vms import service as vms_service

    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "migrate")
    appels = []
    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "migrer",
        lambda self, serveur_id: appels.append(serveur_id) or "hote-b",
    )
    r = await client.post(f"/v1/vms/{vid}/migration", json={"site": "ABJ"})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    assert len(appels) == 1  # l'amont a bien ete appele, pas seulement la fiche DB
    r = await client.post(f"/v1/vms/{vid}/migration", json={"site": "GBM"})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"


def test_migrer_sans_second_hote_echoue_franchement():
    """`ComputeOpenStack.migrer` doit echouer franchement (`amont_indisponible`, pas un faux
    succes) quand Nova ne connait aucun hyperviseur autre que celui qui heberge deja le
    serveur -- la vraie limite d'un lab a un seul hote compute que `vm.migrate` doit
    honnetement heurter plutot que de la masquer (cf. memoire `vm-migrate-fake-success-bug`)."""
    from types import SimpleNamespace

    from synelia_kernel import erreurs
    from synelia_openstack.compute import ComputeOpenStack

    class _ConnexionUnSeulHote:
        class compute:
            @staticmethod
            def hypervisors():
                return [SimpleNamespace(name="seul-hote")]

    c = ComputeOpenStack()
    c._c = lambda: _ConnexionUnSeulHote
    try:
        c.migrer("srv-1")
        raise AssertionError("devait lever amont_indisponible")
    except erreurs.AppError as exc:
        assert exc.code == "amont_indisponible"


async def test_redimensionner_vm(client):
    # `small` → cible {2,4,20+40} : la source diffère de la cible (Nova refuse un
    # redimensionnement vers le gabarit identique), le disque ne fait que croître
    # (`Un disque ne se réduit pas` — cf. assertion 422 ci-dessous) et la cible mappe
    # un gabarit réel du catalogue simulé (`g1.medium`). L'ancien montage `medium` →
    # {1,2,20} était un rétrécissement disque 40→20, rejeté 422 à juste titre.
    espace_id = await _espace_demo(client)
    gabarit = await _gabarit_id(client, "small")
    image_id = await _image_id(client)
    r = await client.post(
        "/v1/vms",
        json={"espaceId": espace_id, "nom": "resize", "imageId": image_id, "gabarit": gabarit},
    )
    assert r.status_code == 202 and r.json()["statut"] == "done"
    vid = next(
        v["id"] for v in (await client.get("/v1/vms")).json()["donnees"] if v["nom"] == "resize"
    )
    r = await client.post(
        f"/v1/vms/{vid}/redimensionnement", json={"vcpu": 2, "ramGo": 4, "diskGo": 40}
    )
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get(f"/v1/vms/{vid}")
    assert r.json()["vcpu"] == 2 and r.json()["ramGo"] == 4 and r.json()["diskGo"] == 40
    r = await client.post(f"/v1/vms/{vid}/redimensionnement", json={"diskGo": 15})
    assert r.status_code == 422


async def test_redimensionner_sans_gabarit_echoue_franchement(client):
    """Un triplet sans gabarit correspondant est rejeté 422 au routeur (Nova ne sait
    redimensionner que vers un gabarit existant) — et non plus un travail `done` qui
    ne touchait que la fiche DB."""
    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "resize-fantome")
    avant = (await client.get(f"/v1/vms/{vid}")).json()
    r = await client.post(
        f"/v1/vms/{vid}/redimensionnement", json={"vcpu": 3, "ramGo": 6, "diskGo": 60}
    )
    assert r.status_code == 422
    apres = (await client.get(f"/v1/vms/{vid}")).json()
    assert (apres["vcpu"], apres["ramGo"], apres["diskGo"]) == (
        avant["vcpu"],
        avant["ramGo"],
        avant["diskGo"],
    )


async def test_lot_vms(client):
    espace_id = await _espace_demo(client)
    image_id = await _image_id(client)
    machines = [
        {
            "nom": "compose-web",
            "quantite": 2,
            "imageId": image_id,
            "vcpu": 1,
            "ramGo": 2,
            "diskGo": 20,
        }
    ]
    r = await client.post("/v1/vms/lot", json={"espaceId": espace_id, "machines": machines})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get("/v1/vms", params={"espaceId": espace_id, "q": "compose-web"})
    noms = [v["nom"] for v in r.json()["donnees"]]
    assert "compose-web1" in noms and "compose-web2" in noms


async def test_lot_refus(client, monkeypatch):
    """Ce que le lot ne sait pas faire se refuse, et le réseau choisi part sous son nom amont."""
    espace_id, image_id = await _espace_demo(client), await _image_id(client)
    base = {"imageId": image_id, "vcpu": 1, "ramGo": 2, "diskGo": 20}

    async def lot(*machines, **commun):
        corps = {"espaceId": espace_id, "machines": [base | mac for mac in machines], **commun}
        return await client.post("/v1/vms/lot", json=corps)

    r = await lot({"nom": "a"}, antiAffinite=True)
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"
    r = await lot({"nom": "a", "logicielsPreinstalles": ["Nginx"]})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"
    assert (await lot({"nom": "a"}, reseauId="ailleurs")).status_code == 422
    assert (await lot({"nom": "a", "quantite": 2}, {"nom": "a1"})).status_code == 422

    r = await client.post(
        "/v1/reseaux", json={"espaceId": espace_id, "nom": "lot-net", "cidr": "10.77.0.0/24"}
    )
    from synelia.modules.vms import service

    demandes = []
    creer = service.VmSimulee.creer
    monkeypatch.setattr(
        service.VmSimulee, "creer", lambda self, spec: demandes.append(spec) or creer(self, spec)
    )
    assert (await lot({"nom": "a", "role": "web"}, reseauId=r.json()["id"])).status_code == 202
    assert demandes[0].reseau_id.startswith("net-")
    assert (await lot({"nom": "a"})).status_code == 409  # le nom est pris


async def test_supprimer_une_vm_supprime_ses_instantanes(client, monkeypatch):
    """Constaté sur un vrai OpenStack : l'image Glance survivait à la machine, introuvable."""
    from synelia.modules.vms import service as vms_service

    supprimees = []
    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "supprimer_instantane",
        lambda self, vm, i: supprimees.append(i),
    )
    vid = await _creer_vm(client, await _espace_demo(client), "ephemere")
    r = await client.post(f"/v1/vms/{vid}/instantanes", json={"nom": "s"})
    assert r.status_code == 202, r.text
    r = await client.delete(f"/v1/vms/{vid}", params={"confirmation": "ephemere"})
    assert r.status_code == 202, r.text
    assert len(supprimees) == 1


async def test_instantanes_vm(client):
    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "instantane")
    r = await client.post(f"/v1/vms/{vid}/instantanes", json={"nom": "snap-1", "avecMemoire": True})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"
    r = await client.post(f"/v1/vms/{vid}/instantanes", json={"nom": "snap-1"})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get(f"/v1/vms/{vid}/instantanes")
    assert r.status_code == 200
    snap = r.json()[0]
    vm = (await client.get(f"/v1/vms/{vid}")).json()
    assert snap["nom"] == "snap-1" and snap["avecMemoire"] is False
    if not sur_lab_reel():  # le simulé rend la taille du disque ; Glance, celle de l'image
        assert snap["tailleGo"] == vm["diskGo"]
    snap_id = snap["id"]
    r = await client.post(
        f"/v1/vms/{vid}/instantanes/{snap_id}", params={"confirmation": "mauvais"}
    )
    assert r.status_code == 422
    r = await client.post(f"/v1/vms/{vid}/instantanes/{snap_id}", params={"confirmation": "snap-1"})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.delete(f"/v1/vms/{vid}/instantanes/{snap_id}")
    assert r.status_code == 204
    r = await client.get(f"/v1/vms/{vid}/instantanes")
    assert r.json() == []


def test_mapper_statut():
    from synelia.modules.vms.service import _mapper_statut
    from synelia_fournisseurs import StatutVm

    assert _mapper_statut(statut_nova("absente")) == "error"
    assert _mapper_statut(statut_nova("DELETED")) == "error"
    assert _mapper_statut(statut_nova("ERROR")) == "error"
    # Les transitions vivantes ne sont pas traduites : elles sont portées par les propres
    # travaux de l'application (traduire `en_marche` en `running` annulerait l'arrêt que
    # `vm.power.stop` vient de poser).
    for vivant in ("ACTIVE", "SHUTOFF", "BUILDING", "PAUSED", "SHELVED"):
        assert _mapper_statut(statut_nova(vivant)) is None
    assert _mapper_statut(StatutVm.en_cours) is None


async def test_reconciliation_statut_vm_orpheline(client, monkeypatch):
    # La ligne en base peut survivre à son infra réelle : une VM Nova supprimée hors bande
    # (nettoyage manuel du lab, travail tombé sans compensation) continuait d'afficher
    # `running` dans les listes et les tableaux de bord, et l'écart ne se voyait qu'au
    # premier usage (SSH, console…). Décision propriétaire : un orphelin confirmé est
    # **supprimé** par le chemin métier du DELETE (exécuteur `vm.delete`), pas seulement
    # marqué en erreur — la ligne disparaît réellement.
    from synelia.modules.vms import service as vms_service

    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "vm-reconcile")

    # Serveur toujours connu de Nova (simulé : ACTIVE) : la lecture ne change rien.
    r = await client.get(f"/v1/vms/{vid}")
    assert r.status_code == 200 and r.json()["statut"] == "running"

    # Nova ne connaît plus le serveur : suppression réelle déclenchée à la lecture.
    # `corriger_amont` patch SIMULÉ + RÉEL : sur lab, `pilote_vm()` renvoie
    # `VmOpenStack`, un patch du seul `VmSimulee` serait sans effet (faux-positif).
    supprime = []
    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "statut",
        lambda self, vm_id: statut_nova("absente"),
    )
    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "supprimer",
        lambda self, serveur_id: supprime.append(serveur_id),
    )
    r = await client.get(f"/v1/vms/{vid}")
    # La lecture répond avec le marquage sincère posé avant le lancement du travail
    # (en mode en ligne, le travail `vm.delete` a déjà tourné et retiré la ligne).
    assert r.status_code == 200 and r.json()["statut"] == "error"
    assert len(supprime) == 1  # le serveur amont restant a bien visé par le chemin métier

    # La ligne a réellement disparu : plus de zombie dans la liste, détail en 404.
    r = await client.get("/v1/vms", params={"statut": "error"})
    assert all(v["id"] != vid for v in r.json()["donnees"])
    r = await client.get(f"/v1/vms/{vid}")
    assert r.status_code == 404


async def test_reconciliation_vm_orpheline_nova_deleted_pas_supprimee_attendu(client, monkeypatch):
    # Un serveur fraîchement supprimé reste un temps visible de Nova (ligne soft-delete,
    # statut `DELETED`, purge asynchrone) : c'est déjà un orphelin confirmé (pas
    # d'hyperviseur, pas d'IP) — la suppression réelle part sans attendre la purge.
    from synelia.modules.vms import service as vms_service

    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "vm-nova-deleted")

    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "statut",
        lambda self, vm_id: statut_nova("DELETED"),
    )
    supprime = []
    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "supprimer",
        lambda self, serveur_id: supprime.append(serveur_id),
    )
    r = await client.get(f"/v1/vms/{vid}")
    assert r.status_code == 200 and r.json()["statut"] == "error"
    assert len(supprime) == 1
    r = await client.get("/v1/vms", params={"statut": "error"})
    assert all(v["id"] != vid for v in r.json()["donnees"])
    r = await client.get(f"/v1/vms/{vid}")
    assert r.status_code == 404


async def test_reconciliation_vm_orpheline_nova_error_pas_supprimee(client, monkeypatch):
    # Nova `ERROR` : le serveur existe toujours (build raté, hyperviseur) — ce n'est PAS un
    # orphelin : la ligne est marquée `error` mais jamais supprimée automatiquement.
    from synelia.modules.vms import service as vms_service

    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "vm-nova-error")

    def _interdit(self, serveur_id):
        raise AssertionError("Un serveur Nova `ERROR` existe : jamais supprimé automatiquement")

    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "statut",
        lambda self, vm_id: statut_nova("ERROR"),
    )
    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "supprimer",
        _interdit,
    )
    r = await client.get(f"/v1/vms/{vid}")
    assert r.status_code == 200 and r.json()["statut"] == "error"
    r = await client.get("/v1/vms", params={"statut": "error"})
    assert any(v["id"] == vid for v in r.json()["donnees"])


async def test_reconciliation_vm_orpheline_zone_vps_protegee(client, monkeypatch):
    # Garde-fou de la décision propriétaire : une VM de l'espace partagé `vps-zone`
    # (infrastructure de plateforme) n'est jamais supprimée automatiquement — un orphelin
    # confirmé y reste marqué `error`, requalifiable à la main. On simule la protection en
    # faisant de l'espace de démo l'espace protégé.
    from synelia.modules import espaces
    from synelia.modules.vms import service as vms_service

    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "vm-zone-vps")

    def _interdit(self, serveur_id):
        raise AssertionError("L'espace vps-zone n'est jamais supprimé automatiquement")

    monkeypatch.setattr(espaces.service, "ESPACE_ZONE_VPS_ID", espace_id)
    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "statut",
        lambda self, vm_id: statut_nova("absente"),
    )
    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "supprimer",
        _interdit,
    )
    r = await client.get(f"/v1/vms/{vid}")
    assert r.status_code == 200 and r.json()["statut"] == "error"
    r = await client.get("/v1/vms", params={"statut": "error"})
    assert any(v["id"] == vid for v in r.json()["donnees"])


async def test_reconciliation_vm_orpheline_suppression_deja_en_vol(client, monkeypatch):
    # Un travail `vm.delete` est déjà en vol pour cette VM (DELETE utilisateur, lecture
    # concurrente) : la réconciliation ne redéclenche pas une seconde suppression — elle se
    # borne au marquage sincère, le travail en vol retirera la ligne.
    from synelia.modules.vms import service as vms_service

    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "vm-delete-en-vol")

    from synelia_db import session as db_session
    from synelia_db.modeles import Travail
    from synelia_kernel.ids import nouvel_id

    async with db_session.fabrique()() as s:
        s.add(
            Travail(
                id=nouvel_id(),
                type="vm.delete",
                label="vm.delete — en vol",
                statut="running",
                cible_id=vid,
            )
        )
        await s.commit()

    def _interdit(self, serveur_id):
        raise AssertionError("Suppression déjà en vol : la réconciliation ne redéclenche pas")

    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "statut",
        lambda self, vm_id: statut_nova("absente"),
    )
    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "supprimer",
        _interdit,
    )
    r = await client.get(f"/v1/vms/{vid}")
    assert r.status_code == 200 and r.json()["statut"] == "error"
    r = await client.get("/v1/vms", params={"statut": "error"})
    assert any(v["id"] == vid for v in r.json()["donnees"])


async def test_reconciliation_statut_vm_shutoff_pas_un_orphelin(client, monkeypatch):
    # Un serveur éteint hors bande (SHUTOFF) n'est pas un orphelin : les invités du lab
    # s'éteignent la nuit et sont redémarrés — la réconciliation ne doit ni le marquer
    # `error`, ni contredire le statut posé par le propre flux de l'application.
    from synelia.modules.vms import service as vms_service

    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "vm-shutoff")
    corriger_amont(
        monkeypatch,
        vms_service,
        "VmSimulee",
        "VmOpenStack",
        "statut",
        lambda self, vm_id: statut_nova("SHUTOFF"),
    )
    r = await client.get(f"/v1/vms/{vid}")
    assert r.status_code == 200 and r.json()["statut"] == "running"
    r = await client.get("/v1/vms", params={"statut": "error"})
    assert all(v["id"] != vid for v in r.json()["donnees"])


async def test_reconciliation_vm_sans_serveur_id(client, monkeypatch):
    # Une ligne sans secret `serveur_id` (démo, VM antérieure au câblage Nova) n'a jamais
    # référencé d'infrastructure réelle identifiable : sans cette garde, le contrôle sur
    # l'id applicatif de repli (que Nova ignore toujours) la marquerait orpheline à tort.
    from synelia.modules.vms import service as vms_service

    espace_id = await _espace_demo(client)
    vid = await _creer_vm(client, espace_id, "vm-sans-serveur")

    async def _secrets_vides(ctx, id_, **kw):
        return {}

    def _interdit(self, vm_id):
        raise AssertionError("Nova ne doit pas être interrogé sans secret serveur_id")

    monkeypatch.setattr(vms_service.depot, "secrets", _secrets_vides)
    corriger_amont(monkeypatch, vms_service, "VmSimulee", "VmOpenStack", "statut", _interdit)
    r = await client.get(f"/v1/vms/{vid}")
    assert r.status_code == 200 and r.json()["statut"] == "running"


async def test_ip_privee_relevee_jamais_inventee(client, monkeypatch):
    """Proxmox ne rend l'adresse qu'une fois l'agent invité démarré : la VM n'en montre aucune
    d'ici là (elle en affichait une inventée), puis la lecture la relève."""
    from dataclasses import replace

    from synelia.modules.vms import service as vms_service
    from synelia_fournisseurs.simule import VmSimulee

    monkeypatch.setattr(vms_service, "_ATTENTE_IP_S", 0)
    creer, connue = VmSimulee.creer, {"ip": None}
    monkeypatch.setattr(VmSimulee, "est_reel", True)
    monkeypatch.setattr(
        VmSimulee, "creer", lambda self, spec: replace(creer(self, spec), ip_privee=None)
    )
    monkeypatch.setattr(VmSimulee, "ip_privee", lambda self, vm_id: connue["ip"])
    vid = await _creer_vm(client, await _espace_demo(client), "vm-sans-ip")
    assert (await client.get(f"/v1/vms/{vid}")).json()["ips"] == []
    connue["ip"] = "10.20.0.7"
    ips = (await client.get(f"/v1/vms/{vid}")).json()["ips"]
    assert [(i["adresse"], i["type"]) for i in ips] == [("10.20.0.7", "privee")]
