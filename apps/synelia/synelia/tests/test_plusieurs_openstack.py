"""Un centre de données porte OpenStack, Proxmox VE ou les deux, et chaque OpenStack déclaré est
joint par sa propre connexion."""

import asyncio
from types import SimpleNamespace

import pytest
from synelia_db.session import fabrique as sessions
from synelia_kernel.config import reglages
from synelia_openstack import fabrique
from synelia_openstack.compute import GABARITS, ComputeOpenStack

from synelia import cibles
from synelia.deps.contexte import Contexte

SITES = {"os-abj-2": "ABJ", "os-gbm": "GBM"}


def _ctx(session, **r) -> Contexte:
    req = SimpleNamespace(headers={}, client=None, state=SimpleNamespace(correlation_id="-"))
    conf = reglages().model_copy(update=r)
    return Contexte(request=req, session=session, reglages=conf, correlation_id="-")


@pytest.fixture
def nuages(monkeypatch):
    """Les connexions ouvertes, par URL : aucune ne sort."""
    ouvertes: list[dict] = []

    def ouvrir(**options):
        ouvertes.append(options)
        return SimpleNamespace(options=options)

    monkeypatch.setattr(fabrique, "_ouvrir", ouvrir)
    fabrique._connexion.cache_clear()
    yield ouvertes
    fabrique._connexion.cache_clear()


async def _declarer(client, code: str, **connexion) -> str:
    corps = {
        "code": code,
        "type": "openstack",
        "site": SITES[code],
        "connexion": {
            "url": f"https://{code}:5000/v3",
            "jetonId": f"ac-{code}",
            "jetonSecret": "ne-sort-jamais",
            **connexion,
        },
        "affectation": {"mode": "toutes"},
    }
    r = await client.post("/v1/admin/backends", json=corps)
    assert r.status_code == 201, r.text
    assert "ne-sort-jamais" not in r.text
    async with sessions()() as sess:  # l'essai de mise en service a ses propres tests
        ouverte = {"miseEnService": {"statut": "ouverte"}}
        await cibles.depot_backend.modifier(_ctx(sess), r.json()["id"], ouverte)
        await sess.commit()
    return r.json()["id"]


async def _placer(client, places: dict[str, str]) -> None:
    pl = [{"id": e, "espaceId": e, "backendId": b, "percent": 100} for e, b in places.items()]
    r = await client.put("/v1/admin/placements", json={"placements": pl})
    assert r.status_code == 200, r.text


async def test_chaque_openstack_a_sa_connexion(client, nuages):
    a = await _declarer(client, "os-abj-2", region="RegionTwo", verifierTls=False)
    b = await _declarer(client, "os-gbm")
    await _placer(client, {"espace-a": a, "espace-b": b})

    async with sessions()() as s:
        ctx = _ctx(s)

        # Appels directs (Octavia, bases, VPN), en parallèle : aucun ne déborde sur l'autre.
        # (`sur_socle` d'abord : une session SQLAlchemy ne se partage pas entre tâches.)
        async def vu(espace_id, verrou=asyncio.Lock()):
            async with verrou:
                bloc = cibles.sur_socle(ctx, espace_id)
                await bloc.__aenter__()
            await asyncio.sleep(0)
            c = await asyncio.to_thread(fabrique.connexion)
            await bloc.__aexit__(None, None, None)
            return c.options

        oa, ob = await asyncio.gather(vu("espace-a"), vu("espace-b"))
        assert (oa["auth_url"], oa["region_name"], oa["verify"]) == (
            "https://os-abj-2:5000/v3",
            "RegionTwo",
            False,
        )
        assert (ob["auth_url"], ob["region_name"], ob["verify"]) == (
            "https://os-gbm:5000/v3",
            "RegionOne",
            True,
        )
        assert ob["application_credential_id"] == "ac-os-gbm"
        assert fabrique.cible_visee() is None

        # Le même chemin par les pilotes, et l'Espace non placé garde le défaut.
        c = await cibles.cible_espace(ctx, "espace-b")
        assert (c.type, c.config.auth_url) == ("openstack", "https://os-gbm:5000/v3")
        assert (await cibles.cible_espace(ctx, "espace-ailleurs")).type == "simule"

        # Base neuve, sans que personne ait ouvert /admin : le socle par défaut est connu.
        assert await cibles.depot_backend.trouver(ctx, cibles.BACKEND_PAR_DEFAUT)

    # La région se relit, le secret jamais.
    vus = {x["id"]: x for x in (await client.get("/v1/admin/backends")).json()["donnees"]}
    assert vus[a]["connexion"]["region"] == "RegionTwo"


async def test_le_test_de_connexion_eteint_les_services_absents(client, nuages, monkeypatch):
    b = await _declarer(client, "os-gbm")
    await _placer(client, {"espace-b": b})
    monkeypatch.setattr(
        fabrique, "releve", lambda: {"absentes": ["k8s", "lb", "lb.algo_avance"], "gabarits": 6}
    )
    monkeypatch.setattr(
        ComputeOpenStack,
        "capacite_plateforme",
        lambda self: {"hosts": 3, "vcpu": 96, "ramGo": 512, "stockageTo": 40},
    )
    r = await client.post(f"/v1/admin/backends/{b}/test")
    assert r.status_code == 200, r.text

    fiche = next(
        x for x in (await client.get("/v1/admin/backends")).json()["donnees"] if x["id"] == b
    )
    assert fiche["hosts"] == 3 and fiche["capacite"]["vcpu"] == 96
    assert "k8s" not in fiche["capacites"] and "volume_detache" in fiche["capacites"]
    async with sessions()() as s:
        c = await cibles.cible_espace(_ctx(s), "espace-b")
        assert {"k8s", "lb"} <= c.desactivees


async def test_catalogue_de_chaque_socle(client, nuages, monkeypatch):
    b = await _declarer(client, "os-gbm")
    await _placer(client, {"espace-b": b})
    a_lui = {**GABARITS[0], "id": "uuid-gbm"}
    monkeypatch.setattr(ComputeOpenStack, "gabarits", lambda self: [a_lui])

    async def ids(**q):
        r = await client.get("/v1/catalogue/gabarits", params=q)
        assert r.status_code == 200, r.text
        return {g["id"] for g in r.json()}

    assert await ids(espaceId="espace-b") == {"uuid-gbm"}
    assert await ids(espaceId="espace-ailleurs") == {g["id"] for g in GABARITS}


async def test_un_socle_imite_ne_se_propose_pas_en_production(client, nuages):
    b = await _declarer(client, "os-gbm")
    async with sessions()() as s:
        hors_prod = {x.id for x in await cibles.socles_autorises(_ctx(s), None)}
        prod = await cibles.socles_autorises(_ctx(s, env="production", simuler_socles=False), None)
        assert cibles.BACKEND_PAR_DEFAUT in hors_prod
        assert [x.id for x in prod] == [b]


async def test_la_zone_web_refuse_un_openstack_a_connexion_propre(client, nuages, monkeypatch):
    """Hébergements et projets partagés appellent l'OpenStack du processus : les placer ailleurs
    les créerait au mauvais endroit."""
    monkeypatch.setattr(reglages(), "vps_zone_espace_id", "zone")
    b = await _declarer(client, "os-gbm")
    pl = [{"id": "x", "espaceId": "zone", "backendId": b, "percent": 100}]
    r = await client.put("/v1/admin/placements", json={"placements": pl})
    assert r.status_code == 422 and "zone web" in r.text, r.text
