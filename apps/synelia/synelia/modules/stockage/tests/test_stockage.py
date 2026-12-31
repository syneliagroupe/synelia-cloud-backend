"""Stockage : volumes (bloc), buckets (objets), clés S3."""

import pytest
from synelia.modules.stockage import service
from synelia_kernel import erreurs
from synelia_openstack.minio import MinioSimule
from synelia_testing import connexion_lab, sur_lab_reel


def _ids_volumes_cinder(nom: str) -> set | None:
    if not sur_lab_reel():
        return None
    c = connexion_lab()
    assert c is not None, "lab réel injoignable"
    # `all_projects=True` : le volume est créé dans le projet de l'Espace, pas celui
    # de la connexion admin (même leçon que Nova : scope par défaut aveugle).
    return {v.id for v in c.block_storage.volumes(name=nom, all_projects=True)}


def _affirmer_volume_cinder(nom: str, avant: set):
    """Le volume doit exister pour de vrai côté Cinder (exactement un de plus)."""
    apres = _ids_volumes_cinder(nom)
    if apres is None:
        return
    assert len(apres - avant) == 1, (
        f"aucun volume Cinder {nom!r} créé : création sans impact OpenStack"
    )


def _affirmer_volume_cinder_absent(nom: str, avant: set):
    # Même asynchronisme que Nova : Cinder purge le volume après le `done` de l'API —
    # on attend la disparition réelle au lieu d'exiger l'immédiat.
    import time

    for _ in range(30):
        apres = _ids_volumes_cinder(nom)
        if apres is None:
            return
        if apres == avant:
            return
        time.sleep(3)
    assert False, f"volume Cinder {nom!r} toujours présent : suppression sans impact OpenStack"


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
    """VM de l'organisation cliente elle-même (jamais la VM de démo seedée, qui
    n'existe que dans l'organisation de démo) : l'attachement d'un volume se teste
    sur une vraie VM du client, comme le fait l'interface.

    Sur lab réel, un build Nova peut légitimement échouer faute de capacité
    (`NoValidHost`, hyperviseurs pleins — constaté) : le test est alors sauté
    honnêtement plutôt que de faire porter l'échec à l'attachement de volume."""
    import pytest
    from synelia_testing import sur_lab_reel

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
    if sur_lab_reel() and r.json().get("statut") != "done":
        pytest.skip(f"création de VM impossible sur le lab (capacité) : {r.json().get('erreur')}")
    vms = (await client_org.get("/v1/vms")).json()["donnees"]
    return next(v["id"] for v in vms if v["nom"] == nom)


async def test_cycle_volume(client_org):
    avant = _ids_volumes_cinder("data-01") or set()
    espace_id = await _espace(client_org)
    vm_id = await _creer_vm(client_org, espace_id, "vm-volume")
    vid = None
    corps = {
        "espaceId": espace_id,
        "nom": "data-01",
        "tailleGo": 20,
        "classe": "ssd",
        "chiffre": True,
    }
    r = await client_org.post("/v1/volumes", json=corps)
    assert r.status_code == 202, r.text
    travail = r.json()
    assert travail["type"] == "volume.create" and travail["statut"] == "done"

    r = await client_org.get("/v1/volumes")
    assert r.status_code == 200
    vols = [v for v in r.json()["donnees"] if v["nom"] == "data-01"]
    assert len(vols) == 1 and vols[0]["nom"] == "data-01"
    vid = vols[0]["id"]
    _affirmer_volume_cinder("data-01", avant)

    r = await client_org.get(f"/v1/volumes/{vid}")
    assert r.status_code == 200 and r.json()["classe"] == "ssd"

    r = await client_org.put(f"/v1/volumes/{vid}/attachement", json={"vmId": vm_id})
    assert r.status_code == 202, r.text
    assert r.json()["type"] == "volume.attach" and r.json()["statut"] == "done"

    r = await client_org.put(f"/v1/volumes/{vid}/attachement", json={"vmId": vm_id})
    assert r.status_code == 409

    r = await client_org.delete(f"/v1/volumes/{vid}", params={"confirmation": "data-01"})
    assert r.status_code == 409  # encore attaché

    r = await client_org.delete(f"/v1/volumes/{vid}/attachement")
    assert r.status_code == 202 and r.json()["statut"] == "done"

    r = await client_org.delete(f"/v1/volumes/{vid}", params={"confirmation": "le-mauvais"})
    assert r.status_code == 422

    r = await client_org.delete(f"/v1/volumes/{vid}", params={"confirmation": "data-01"})
    assert r.status_code == 204

    r = await client_org.get("/v1/volumes")
    assert all(v["id"] != vid for v in r.json()["donnees"])
    _affirmer_volume_cinder_absent("data-01", avant)


async def test_volume_create_avec_attacherA_attache_reellement(client_org, monkeypatch):
    """`attacherA` (bouton « Attacher un volume » de l'onglet Stockage d'une VM, création +
    attachement en un temps) doit réellement appeler l'amont Cinder/Nova, pas seulement poser
    `attachedTo` sur la ligne Volume : avant correctif, aucun attachement réel n'avait jamais
    lieu (le volume restait `available` côté Cinder) alors que l'API affichait déjà « attaché »
    — un détachement immédiat réussissait quand même (`ignore_missing=True` côté Nova masquant
    qu'il n'y avait rien à détacher)."""
    from synelia.modules.stockage import service as stockage_service

    espace_id = await _espace(client_org)
    vm_id = await _creer_vm(client_org, espace_id, "vm-volume-attacherA")

    appels: list[tuple] = []

    class _CinderEspion:
        def creer_volume(self, **kw):
            return {"id": "vol-espion-1", "statut": "available", "taille_go": kw["taille_go"]}

        def attacher(self, volume_id, vm_id, montage=None, identifiants=None):
            appels.append((volume_id, vm_id, montage))

        def statut_volume(self, volume_id, identifiants=None):
            return "in-use"

    monkeypatch.setattr(stockage_service, "amont_cinder", lambda: _CinderEspion())

    corps = {
        "espaceId": espace_id,
        "nom": "data-attache-direct",
        "tailleGo": 20,
        "classe": "ssd",
        "chiffre": False,
        "attacherA": vm_id,
        "montage": "/srv/direct",
    }
    r = await client_org.post("/v1/volumes", json=corps)
    assert r.status_code == 202, r.text
    assert r.json().get("statut") == "done", r.text

    assert len(appels) == 1, "l'amont Cinder/Nova n'a jamais été appelé pour attacher le volume"
    vid, _sid, montage = appels[0]
    assert vid == "vol-espion-1"
    assert montage == "/srv/direct"

    vols = (await client_org.get("/v1/volumes")).json()["donnees"]
    vol = next(v for v in vols if v["nom"] == "data-attache-direct")
    assert vol["attachedTo"] == vm_id and vol["statut"] == "disponible"


async def test_volume_create_echoue_ne_laisse_pas_de_fantome(client_org, monkeypatch):
    """Un `volume.create` qui échoue côté Cinder ne doit pas laisser un volume qui a
    l'air sain dans l'API : `statut` doit refléter l'échec (`erreur`) et le volume ne
    doit plus compter dans le quota/usage de l'Espace."""
    from synelia.modules.stockage import service as stockage_service

    class _CinderEnPanne:
        def creer_volume(self, **kw):
            raise RuntimeError("Cinder injoignable (simulé pour ce test)")

    espace_id = await _espace(client_org)
    stockage_avant = (await client_org.get(f"/v1/espaces/{espace_id}")).json()["usage"][
        "stockageTo"
    ]

    monkeypatch.setattr(stockage_service, "amont_cinder", lambda: _CinderEnPanne())

    corps = {
        "espaceId": espace_id,
        "nom": "volume-fantome",
        "tailleGo": 500,
        "classe": "ssd",
        "chiffre": False,
    }
    r = await client_org.post("/v1/volumes", json=corps)
    assert r.status_code == 202, r.text
    assert r.json()["statut"] == "rolled_back"

    vols = (await client_org.get("/v1/volumes")).json()["donnees"]
    vol = next(v for v in vols if v["nom"] == "volume-fantome")
    assert vol["statut"] == "erreur"

    # Le volume en erreur (500 Go) ne doit pas gonfler l'usage de stockage de l'Espace.
    stockage_apres = (await client_org.get(f"/v1/espaces/{espace_id}")).json()["usage"][
        "stockageTo"
    ]
    assert stockage_apres == stockage_avant


async def test_volume_quota_depasse(client_org):
    espace_id = await _espace(client_org)
    corps = {
        "espaceId": espace_id,
        "nom": "gros-01",
        "tailleGo": 3000,
        "classe": "hdd",
        "chiffre": False,
    }
    r = await client_org.post("/v1/volumes", json=corps)
    assert r.status_code == 402, r.text
    r = await client_org.post("/v1/volumes", json={**corps, "tailleGo": 2000})
    assert r.status_code == 202, r.text
    vid = (await client_org.get("/v1/volumes")).json()["donnees"][0]["id"]

    r = await client_org.post(f"/v1/volumes/{vid}/extension", json={"tailleGo": 3100})
    assert r.status_code == 402 and r.json()["erreur"]["code"] == "quota_depasse"


async def test_cycle_bucket(client_org):
    espace_id = await _espace(client_org)
    corps = {
        "espaceId": espace_id,
        "nom": "archives-prod",
        "region": "ABJ",
        "classe": "froid",
        "versioning": True,
        "policy": "prive",
    }
    r = await client_org.post("/v1/buckets", json=corps)
    assert r.status_code == 201, r.text
    bucket = r.json()
    assert bucket["nom"] == "archives-prod" and bucket["versioning"] is True

    bid = bucket["id"]
    r = await client_org.get(f"/v1/buckets/{bid}/usage")
    assert r.status_code == 200 and r.json()["objets"] == 0

    r = await client_org.patch(
        f"/v1/buckets/{bid}",
        json={
            "espaceId": espace_id,
            "nom": "archives-prod",
            "region": "ABJ",
            "classe": "chaud",
            "policy": "prive",
        },
    )
    assert r.status_code == 200 and r.json()["classe"] == "chaud"

    r = await client_org.delete(f"/v1/buckets/{bid}", params={"confirmation": "archives-prod"})
    assert r.status_code == 204

    r = await client_org.get("/v1/buckets")
    assert r.json()["pagination"]["total"] == 0


async def test_cycle_cle_s3(client_org):
    r = await client_org.post(
        "/v1/cles-s3", json={"nom": "ci-deploy", "buckets": ["archives-prod"], "droits": "lecture"}
    )
    assert r.status_code == 201, r.text
    corps = r.json()
    assert corps["accessKeyId"] and corps["secretAccessKey"]
    assert corps["endpoint"].startswith("https://")

    cid = corps["cle"]["id"]

    r = await client_org.get(f"/v1/cles-s3/{cid}")
    assert r.status_code == 200 and r.json()["droits"] == "lecture"

    r = await client_org.delete(f"/v1/cles-s3/{cid}", params={"confirmation": "ci-deploy"})
    assert r.status_code == 204

    r = await client_org.get("/v1/cles-s3")
    assert r.json()["pagination"]["total"] == 0


class _AmontTemoin(MinioSimule):
    """Relève ce qui part vers le stockage ; `refuse` nomme un appel que l'amont rejette."""

    def __init__(self, refuse: str | None = None) -> None:
        self.appels: list[tuple] = []
        self.refuse = refuse

    def _note(self, *appel) -> None:
        if appel[0] == self.refuse:
            raise erreurs.amont_indisponible("minio", "refus simulé")
        self.appels.append(appel)

    def creer_bucket(self, nom, region=None, verrouillable=False):
        self._note("creer", verrouillable)
        return super().creer_bucket(nom, region)

    def definir_versioning(self, nom, actif):
        self._note("versioning", actif)

    def verrouiller_bucket(self, nom, retention_jours):
        self._note("verrou", retention_jours)

    def repliquer_bucket(self, nom, site, retention_jours=None):
        self._note("replication", site, retention_jours)

    def arreter_replication(self, nom):
        self._note("arret_replication")

    def tailles(self):
        return {self.nom_reel: {"taille_go": 2.5, "objets": 7}} if hasattr(self, "nom_reel") else {}


@pytest.fixture
def amont(monkeypatch):
    temoin = _AmontTemoin()
    monkeypatch.setattr(service, "amont_objet", lambda: temoin)
    return temoin


async def _bucket(client, **reglages) -> dict:
    corps = {
        "espaceId": await _espace(client),
        "nom": "sauvegardes",
        "region": "ABJ",
        "classe": "chaud",
        **reglages,
    }
    r = await client.post("/v1/buckets", json=corps)
    assert r.status_code == 201, r.text
    return r.json()


async def _regler(client, bucket: dict, **reglages):
    """Comme la console : les quatre champs obligatoires, plus le réglage changé."""
    base = {c: bucket[c] for c in ("espaceId", "nom", "region", "classe")}
    return await client.patch(f"/v1/buckets/{bucket['id']}", json={**base, **reglages})


async def test_bucket_reglages_portes_a_la_creation(client_org, amont):
    b = await _bucket(
        client_org,
        objectLock={"actif": True, "retentionJours": 35},
        replication={"cible": "GBM"},
        accessLogs=True,
    )
    assert amont.appels == [
        ("creer", True),
        ("versioning", True),
        ("verrou", 35),
        ("replication", "GBM", 35),
    ]
    assert b["versioning"] is True and b["objectLock"] == {"actif": True, "retentionJours": 35}
    assert b["accessLogs"] is False  # aucun stockage n'en écrit : la réponse dit l'état réel


async def test_bucket_verrou_definitif(client_org, amont):
    b = await _bucket(client_org)
    r = await _regler(client_org, b, objectLock={"actif": True, "retentionJours": 35})
    assert r.status_code == 200 and r.json()["objectLock"]["retentionJours"] == 35
    assert amont.appels[1:] == [("versioning", True), ("verrou", 35)]

    for refus in (
        {"objectLock": {"actif": False}},
        {"objectLock": {"actif": True, "retentionJours": 34}},
        {"versioning": False},
    ):
        r = await _regler(client_org, b, **refus)
        assert r.status_code == 409, r.text
    assert len(amont.appels) == 3  # aucun refus n'a atteint l'amont

    r = await _regler(client_org, b, objectLock={"actif": True, "retentionJours": 90})
    assert r.json()["objectLock"]["retentionJours"] == 90

    r = await _regler(client_org, b, classe="froid")  # un autre réglage garde le verrou
    assert r.json()["objectLock"]["retentionJours"] == 90 and r.json()["versioning"] is True


@pytest.mark.parametrize("verrou", [{"actif": True}, {"actif": True, "retentionJours": 0}])
async def test_bucket_verrou_sans_duree_refuse(client_org, amont, verrou):
    b = await _bucket(client_org)
    assert (await _regler(client_org, b, objectLock=verrou)).status_code == 422


async def test_bucket_amont_qui_refuse_ne_change_pas_la_base(client_org, amont):
    b = await _bucket(client_org)
    amont.refuse = "verrou"
    r = await _regler(client_org, b, objectLock={"actif": True, "retentionJours": 35})
    assert r.status_code == 424
    r = await client_org.get(f"/v1/buckets/{b['id']}")
    assert "objectLock" not in r.json()


async def test_bucket_replication_s_arrete_par_null(client_org, amont):
    b = await _bucket(client_org, replication={"cible": "GBM"})
    r = await _regler(client_org, b, classe="froid")
    assert r.json()["replication"] == {"cible": "GBM"}
    r = await _regler(client_org, b, replication=None)
    assert r.status_code == 200 and "replication" not in r.json()
    assert amont.appels[-1] == ("arret_replication",)
    r = await _regler(client_org, b, replication={"cible": "ABJ"})
    assert r.status_code == 422


async def test_bucket_journaux_acces_refuses(client_org, amont):
    b = await _bucket(client_org)
    r = await _regler(client_org, b, accessLogs=True)
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"


async def test_buckets_liste_mesuree(client_org, amont):
    b = await _bucket(client_org)
    amont.nom_reel = f"{b['orgId']}-sauvegardes".lower().replace("_", "-")
    # Le nom qu'un client S3 doit employer, partout où le bucket est rendu.
    fiche = (await client_org.get(f"/v1/buckets/{b['id']}")).json()
    modifie = (await _regler(client_org, b, classe="froid")).json()
    assert {b["nomReel"], fiche["nomReel"], modifie["nomReel"]} == {amont.nom_reel}
    r = await client_org.get("/v1/buckets")
    assert r.json()["donnees"][0]["nomReel"] == amont.nom_reel
    assert (r.json()["donnees"][0]["tailleGo"], r.json()["donnees"][0]["objets"]) == (2.5, 7)


async def test_bucket_nom_reel_en_collision_refuse(client_org, amont):
    b = await _bucket(client_org, nom="a" * 60)
    base = {c: b[c] for c in ("espaceId", "region", "classe")}
    r = await client_org.post("/v1/buckets", json={**base, "nom": "a" * 60 + "b"})
    assert r.status_code == 409, r.text


async def test_bucket_region_non_servie_refusee(client_org, amont):
    corps = {"espaceId": await _espace(client_org), "nom": "gbm", "classe": "chaud"}
    r = await client_org.post("/v1/buckets", json={**corps, "region": "GBM"})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"
    assert amont.appels == []
    b = await _bucket(client_org)
    assert (await _regler(client_org, b, region="GBM")).status_code == 422
