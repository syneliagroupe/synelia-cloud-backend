"""`octavia.configurer` contre un Octavia en mémoire, qui vérifie ce que le vrai exige."""

from dataclasses import replace
from itertools import count
from types import SimpleNamespace as O

import pytest
from synelia_kernel import erreurs
from synelia_openstack.network import NetworkOpenStack
from synelia_openstack.octavia import REFUS, Etat, Membre, RegleL7, Sante, configurer

A, B = Membre("vm-a", "10.0.0.11"), Membre("vm-b", "10.0.0.12", 3)
WEB = Etat(
    "web",
    (("http", 80),),
    80,
    membres=(A, B),
    sante=Sante("http", "/sante", 204),
    regles=(
        RegleL7(REFUS, chemin="/admin"),
        RegleL7("vm-b", hote="api.exemple.ci", entete=("X-Canary", "oui")),
    ),
)


class FauxOctavia:
    """Le proxy `load_balancer` d'openstacksdk, réduit à ce que `configurer` appelle."""

    def __init__(self) -> None:
        self.statut, self.ecritures, self.n = "ACTIVE", [], count(1)
        self.t = {k: {} for k in ("listener", "pool", "member", "hm", "policy", "rule")}

    def _poser(self, table: str, **champs):
        self.ecritures.append(table)
        o = O(**{"id": f"{table}-{next(self.n)}", **champs})
        self.t[table][o.id] = o
        return o

    def _maj(self, table: str, id_: str, **champs):
        self.ecritures.append(f"maj {table}")
        vars(self.t[table][id_]).update(champs)

    def _oter(self, table: str, id_: str):
        self.ecritures.append(f"ote {table}")
        self.t[table].pop(id_, None)

    def get_load_balancer(self, _):
        return O(provisioning_status=self.statut)

    def listeners(self, load_balancer_id):
        return list(self.t["listener"].values())

    def create_listener(self, **c):
        return self._poser("listener", default_pool_id=None, **c)

    def delete_listener(self, id_, ignore_missing):
        self._oter("listener", id_)
        for p in [p for p in self.t["policy"].values() if p.listener_id == id_]:
            del self.t["policy"][p.id]

    def pools(self, loadbalancer_id):
        return list(self.t["pool"].values())

    def get_pool(self, id_):
        return self.t["pool"][id_]

    def create_pool(self, *, name, listener_id=None, **c):
        p = self._poser("pool", name=name, **c)
        if listener_id:
            self.t["listener"][listener_id].default_pool_id = p.id
        return p

    def update_pool(self, id_, **c):
        self._maj("pool", id_, **c)

    def delete_pool(self, id_, ignore_missing):
        assert not any(p.redirect_pool_id == id_ for p in self.t["policy"].values()), "409"
        self._oter("pool", id_)
        for table in ("member", "hm"):
            self.t[table] = {k: x for k, x in self.t[table].items() if x.pool_id != id_}

    def members(self, pool_id):
        return [x for x in self.t["member"].values() if x.pool_id == pool_id]

    def create_member(self, pool_id, **c):
        return self._poser("member", pool_id=pool_id, **c)

    def update_member(self, id_, _pool, **c):
        self._maj("member", id_, **c)

    def delete_member(self, id_, _pool, ignore_missing):
        self._oter("member", id_)

    def health_monitors(self, pool_id):
        return [x for x in self.t["hm"].values() if x.pool_id == pool_id]

    def create_health_monitor(self, **c):
        return self._poser("hm", **c)

    def update_health_monitor(self, id_, **c):
        self._maj("hm", id_, **c)

    def delete_health_monitor(self, id_, ignore_missing):
        self._oter("hm", id_)

    def l7_policies(self, listener_id):
        return [x for x in self.t["policy"].values() if x.listener_id == listener_id]

    def create_l7_policy(self, *, redirect_pool_id=None, **c):
        assert redirect_pool_id is None or redirect_pool_id in self.t["pool"], "404"
        return self._poser("policy", redirect_pool_id=redirect_pool_id, **c)

    def delete_l7_policy(self, id_, ignore_missing):
        self._oter("policy", id_)

    def create_l7_rule(self, policy_id, **c):
        return self._poser("rule", policy_id=policy_id, **c)

    # ce que verrait un client
    def pool_de(self, port: int):
        ln = next(x for x in self.t["listener"].values() if x.protocol_port == port)
        return self.get_pool(ln.default_pool_id)

    def poids(self, pool_id: str) -> dict:
        return {(x.address, x.protocol_port): x.weight for x in self.members(pool_id)}


def _regler(api: FauxOctavia, etat: Etat) -> list[str]:
    api.ecritures.clear()
    configurer(api, "lb", etat, attente_s=0.05, pause_s=0.01)
    return list(api.ecritures)


def test_regles_poids_et_sante_arrivent_chez_octavia():
    api = FauxOctavia()
    _regler(api, WEB)
    pool = api.pool_de(80)
    assert api.poids(pool.id) == {("10.0.0.11", 80): 1, ("10.0.0.12", 80): 3}
    hm = api.health_monitors(pool.id)[0]
    assert (hm.type, hm.url_path, hm.expected_codes, hm.max_retries_down) == (
        "HTTP",
        "/sante",
        "204",
        3,
    )
    refus, vers_b = sorted(api.t["policy"].values(), key=lambda p: p.position)
    assert refus.action == "REJECT" and vers_b.action == "REDIRECT_TO_POOL"
    assert api.poids(vers_b.redirect_pool_id) == {("10.0.0.12", 80): 3}
    conditions = {r.type: r for r in api.t["rule"].values() if r.policy_id == vers_b.id}
    assert conditions["HOST_NAME"].value == "api.exemple.ci"
    assert (conditions["HEADER"].key, conditions["HEADER"].value) == ("X-Canary", "oui")
    # Rejouer le même état n'écrit rien.
    assert _regler(api, WEB) == []


def test_seuls_les_ecarts_sont_ecrits():
    api = FauxOctavia()
    _regler(api, WEB)
    # Drainage : poids 0 au pool commun, et la règle de cette cible rend la main à celui-ci.
    _regler(api, replace(WEB, membres=(A, replace(B, poids=0))))
    commun = api.pool_de(80)
    assert api.poids(commun.id)[("10.0.0.12", 80)] == 0
    vers_b = max(api.t["policy"].values(), key=lambda p: p.position)
    assert vers_b.redirect_pool_id == commun.id
    assert len(api.t["pool"]) == 1  # le pool propre à la cible est parti

    assert _regler(api, replace(WEB, membres=(A,), regles=())) == [
        "ote member",
        "ote policy",
        "ote policy",
    ]
    assert _regler(api, replace(WEB, membres=(A,), regles=(), algo="least_conn")) == ["maj pool"]
    assert api.pool_de(80).lb_algorithm == "LEAST_CONNECTIONS"
    # Le type d'un moniteur ne se change pas chez Octavia : il est remplacé.
    _regler(api, replace(WEB, membres=(A,), regles=(), algo="least_conn", sante=Sante()))
    assert [x.type for x in api.t["hm"].values()] == ["TCP"]


def test_ecouteurs_ajoutes_et_retires():
    api = FauxOctavia()
    _regler(api, WEB)
    _regler(api, replace(WEB, ecouteurs=(("https", 443),), affinite="cookie"))
    assert [(x.protocol, x.protocol_port) for x in api.t["listener"].values()] == [("HTTPS", 443)]
    pool = api.pool_de(443)
    # HTTPS passe chiffré : les machines le reçoivent sur 443, sans cookie possible.
    assert api.poids(pool.id) == {("10.0.0.11", 443): 1, ("10.0.0.12", 443): 3}
    assert pool.session_persistence == {"type": "SOURCE_IP"}
    assert list(api.t["pool"]) == [pool.id] and not api.t["policy"]


@pytest.mark.parametrize("statut", ["ERROR", "PENDING_UPDATE"])
def test_un_load_balancer_qui_refuse_est_signale(statut: str):
    api = FauxOctavia()
    api.statut = statut
    with pytest.raises(erreurs.AppError) as e:
        _regler(api, WEB)
    assert e.value.statut == 424 and api.ecritures == []


@pytest.mark.parametrize("publique", ["203.0.113.9", None])
def test_un_lb_s_annonce_a_l_adresse_ou_on_le_joint(publique: str | None) -> None:
    lb = O(
        id="lb",
        provisioning_status="ACTIVE",
        operating_status="ONLINE",
        vip_address="10.0.0.5",
        vip_port_id="p",
    )
    ips = [O(floating_ip_address=publique)] if publique else []
    c = O(
        load_balancer=O(get_load_balancer=lambda _: lb),
        network=O(ips=lambda port_id: iter(ips)),
    )
    reseau = NetworkOpenStack()
    reseau._c = lambda: c
    assert (reseau.details_lb("lb") or {})["vip"] == (publique or "10.0.0.5")
