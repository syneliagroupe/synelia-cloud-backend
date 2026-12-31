"""Ce que le portail envoie au load balancer, et ce qu'il garde quand celui-ci refuse."""

import pytest
from synelia.modules.reseau import service
from synelia_kernel import erreurs
from synelia_openstack.octavia import REFUS

ESPACE = "espace-demo-abj"
VM = "vm-demo-web"


@pytest.fixture
async def lb(client, monkeypatch):
    """Un load balancer créé, puis un Octavia imité qui retient l'état demandé."""
    corps = {
        "espaceId": ESPACE,
        "nom": "lb",
        "layer": "l7",
        "exposure": "interne",
        "listeners": [{"protocole": "HTTP", "port": 80}],
        "cibles": [{"targetId": VM, "poids": 2}],
    }
    amont = service.amont()
    recus: list = []
    etat = {"panne": False}

    def configurer_lb(_, lb_id, voulu):
        if etat["panne"]:
            raise erreurs.amont_indisponible("octavia", "Le load balancer refuse (ERROR).")
        recus.append(voulu)

    monkeypatch.setattr(type(amont), "configurer_lb", configurer_lb)
    r = await client.post("/v1/load-balancers", json=corps)
    assert r.status_code == 202, r.text
    lb_id = (await client.get("/v1/load-balancers")).json()["donnees"][0]["id"]
    corps.pop("listeners"), corps.pop("cibles")
    return f"/v1/load-balancers/{lb_id}", corps, recus, etat


async def test_regles_sante_et_poids_arrivent_au_load_balancer(client, lb):
    url, corps, recus, _ = lb
    assert recus[-1].ecouteurs == (("http", 80),)
    assert [(x.cible, x.poids) for x in recus[-1].membres] == [(VM, 2)]
    assert recus[-1].sante.protocole == "tcp"

    regles = [
        {"chemin": "/admin/*", "cible": REFUS},
        {"hote": "api.exemple.ci", "entete": "X-Canary: oui", "cible": VM},
    ]
    r = await client.put(f"{url}/regles-l7", json={"regles": regles})
    assert r.status_code == 200, r.text
    refus, vers_vm = recus[-1].regles
    assert (refus.cible, refus.chemin) == (REFUS, "/admin")
    assert (vers_vm.cible, vers_vm.entete) == (VM, ("X-Canary", "oui"))

    r = await client.patch(
        url,
        json={
            **corps,
            "algo": "source_hash",
            "sticky": "ip",
            "healthCheck": {"protocole": "HTTP", "chemin": "/sante", "intervalleS": 10},
        },
    )
    assert r.status_code == 200, r.text
    e = recus[-1]
    assert (e.algo, e.affinite, e.sante.chemin, e.sante.code) == (
        "source_hash",
        "ip",
        "/sante",
        200,
    )
    assert len(e.regles) == 2 and e.membres


async def test_refus_du_load_balancer_rien_n_est_enregistre(client, lb):
    url, corps, _, etat = lb
    avant = (await client.get(url)).json()
    etat["panne"] = True
    appels = [
        client.put(f"{url}/regles-l7", json={"regles": [{"chemin": "/v1", "cible": VM}]}),
        client.put(f"{url}/pool", json={"cibles": []}),
        client.patch(url, json={**corps, "algo": "least_conn"}),
    ]
    for appel in appels:
        r = await appel
        assert r.status_code == 424, r.text
    apres = (await client.get(url)).json()
    for champ in ("reglesL7", "pool", "algo"):
        assert apres.get(champ) == avant.get(champ)


@pytest.mark.parametrize(
    ("regle", "champ"),
    [
        ({"cible": VM}, "regles.0"),
        ({"chemin": "/v1", "cible": "inconnue"}, "regles.0.cible"),
        ({"chemin": "/`) || Path(`/", "cible": VM}, "regles.0.chemin"),
        ({"hote": "a b", "cible": VM}, "regles.0.hote"),
        ({"entete": "X-Canary", "cible": VM}, "regles.0.entete"),
    ],
)
async def test_regle_impossible_refusee(client, lb, regle, champ):
    url, _, recus, _ = lb
    n = len(recus)
    r = await client.put(f"{url}/regles-l7", json={"regles": [regle]})
    assert r.status_code == 422 and champ in r.json()["champs"], r.text
    assert len(recus) == n


async def test_regles_sans_ecouteur_http_refusees(client, lb):
    url, corps, _, _ = lb
    r = await client.patch(url, json={**corps, "listeners": [{"protocole": "https", "port": 443}]})
    assert r.status_code == 200, r.text
    r = await client.put(f"{url}/regles-l7", json={"regles": [{"chemin": "/v1", "cible": VM}]})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"


async def test_ancienne_page_health_jamais_exigee_d_un_coup(client, lb, monkeypatch):
    """Les fiches d'avant affichent `/health` sans qu'Octavia l'ait jamais su."""
    url, corps, recus, _ = lb
    sante = {"protocole": "http", "chemin": "/health"}
    assert (await client.patch(url, json={**corps, "healthCheck": sante})).status_code == 200
    assert recus[-1].sante.chemin == "/health"  # demandé en connaissance de cause : appliqué
    lire = service.depot_lb.secrets

    async def d_avant(*a, **kw):
        return {k: v for k, v in (await lire(*a, **kw)).items() if k != "ports_ouverts"}

    monkeypatch.setattr(service.depot_lb, "secrets", d_avant)
    r = await client.patch(url, json={**corps, "algo": "least_conn"})
    assert r.status_code == 200 and r.json()["healthCheck"]["protocole"] == "tcp", r.text
    assert recus[-1].sante.protocole == "tcp"
