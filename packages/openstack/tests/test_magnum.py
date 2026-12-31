"""Groupes de nœuds et montée de version Magnum, sur une API Magnum imitée."""

from __future__ import annotations

import re
from types import SimpleNamespace as Ns
from typing import Any

import pytest
from synelia_kernel import erreurs
from synelia_openstack import magnum


class FauxMagnum:
    """`/clusters/{id}` et ses groupes ; les noms d'attributs sont ceux du SDK."""

    def __init__(self) -> None:
        self.container_infra = self.compute = self
        self.modeles = [
            Ns(id="t32", labels={"kube_tag": "v1.32.2"}),
            Ns(id="t33", labels={"kube_tag": "v1.33.0"}),
        ]
        self.cluster = {"status": "CREATE_COMPLETE", "cluster_template_id": "t32"}
        self.groupes: list[dict[str, Any]] = [
            self._g("default-master", 1, role="master"),
            self._g("default-worker", 2, is_default=True),
        ]
        self.appels: list[tuple[str, str, Any]] = []
        self.cree: dict[str, Any] = {}
        self.refus = 0  # code HTTP rendu à toute écriture
        self.fin: list[str | None] = []  # statuts lus après la suppression, `None` : parti
        self.nova: list[list[str]] = [[]]  # statuts des serveurs de `lot`, lecture après lecture

    @staticmethod
    def _g(nom: str, n: int, **kw: Any) -> dict[str, Any]:
        base = {"uuid": f"u-{nom}", "name": nom, "node_count": n, "status": "CREATE_COMPLETE"}
        return {**base, "role": "worker", "is_default": False, **kw}

    def cluster_templates(self) -> list[Any]:
        return self.modeles

    def find_cluster(self, _id: str, **_: Any) -> Any:
        if self.fin:
            statut = self.fin.pop(0)
            return Ns(status=statut, status_reason="refus") if statut else None
        return Ns(stack_id="kube-x")

    def delete_cluster(self, _id: str, **_: Any) -> None:
        self.appels.append(("DELETE", "/clusters/c1", None))

    def servers(self, **_: Any) -> list[Any]:
        vus = self.nova.pop(0) if len(self.nova) > 1 else self.nova[0]
        return [
            Ns(id=str(i), name=f"kube-x-lot-{i}", status=s, flavor={}) for i, s in enumerate(vus)
        ]

    def flavors(self) -> list[Any]:
        return [
            Ns(id="f4", name="m.large", vcpus=4, ram=8192, is_public=True),
            Ns(id="f2", name="m.medium", vcpus=2, ram=4096, is_public=True),
            Ns(id="priv", name="cache", vcpus=2, ram=4096, is_public=False),
        ]

    def create_cluster(self, **kw: Any) -> Any:
        self.cree = kw
        return Ns(id="c1", status="CREATE_IN_PROGRESS")

    def request(self, chemin: str, methode: str, json: Any = None, headers: Any = None) -> Any:
        self.appels.append((methode, chemin, json))
        # Les groupes de nœuds n'existent qu'à partir de la microversion 1.9.
        assert headers["OpenStack-API-Version"] == "container-infra 1.10"
        return _Reponse(*self._repondre(methode, chemin, json))

    def _repondre(self, methode: str, chemin: str, corps: Any) -> tuple[int, Any]:
        if methode != "GET" and self.refus:
            return self.refus, {"errors": [{"detail": "refusé"}]}
        if chemin.endswith("/actions/upgrade"):
            self.cluster["cluster_template_id"] = corps["cluster_template"]
            return 202, {"uuid": "c1"}
        if chemin.endswith("/actions/resize"):
            self._groupe(corps["nodegroup"])["node_count"] = corps["node_count"]
            return 202, {"uuid": "c1"}
        if m := re.fullmatch(r"/clusters/c1/nodegroups(?:/(.+))?", chemin):
            if methode == "POST":
                self.groupes.append(self._g(corps["name"], corps["node_count"]))
                return 202, self.groupes[-1]
            if methode == "DELETE":
                self.groupes.remove(self._groupe(m[1]))
                return 204, None
            return 200, self._groupe(m[1]) if m[1] else {"nodegroups": self.groupes}
        return 200, self.cluster

    def _groupe(self, ref: str) -> dict[str, Any]:
        return next(g for g in self.groupes if ref in (g["uuid"], g["name"]))


class _Reponse:
    def __init__(self, code: int, corps: Any) -> None:
        self.status_code, self._corps = code, corps
        self.content = b"" if corps is None else b"x"
        self.headers = {"content-type": "application/json"}
        self.url, self.reason, self.request = "http://m", "refus", None
        self.text = str(corps)

    def json(self) -> Any:
        return self._corps


@pytest.fixture
def faux(monkeypatch: pytest.MonkeyPatch) -> FauxMagnum:
    f = FauxMagnum()
    monkeypatch.setattr(magnum.MagnumOpenStack, "_c", lambda _self: f)
    monkeypatch.setattr(magnum, "_SONDE_S", 0.001)
    monkeypatch.setattr(magnum, "_GRACE_ECHEC_S", 0.01)
    return f


def _pool(nom: str, n: int, **kw: Any) -> Any:
    base = {"nom": nom, "noeuds": n, "vcpu": 4, "ram_go": 8, "disque_go": 50, "gabarit_id": None}
    return Ns(**{**base, **kw})


def test_creation_suit_la_version_et_le_premier_pool(faux: FauxMagnum) -> None:
    m = magnum.MagnumOpenStack()
    r = m.creer_cluster(nom="x", version="1.33.0", pools=[_pool("web", 3)])
    assert r["version"] == "1.33.0" and faux.cree["cluster_template_id"] == "t33"
    assert faux.cree["node_count"] == 3 and faux.cree["flavor_id"] == "f4"
    # Version absente du socle : celle qu'il pose est rendue, pas celle demandée.
    assert m.creer_cluster(nom="x", version="1.29.6", pools=[])["version"] == "1.32.2"
    with pytest.raises(erreurs.AppError):
        m.creer_cluster(nom="x", version="1.33.0", pools=[_pool("web", 1, vcpu=64)])


def test_pools(faux: FauxMagnum) -> None:
    m = magnum.MagnumOpenStack()
    m.regler_pool("c1", _pool("web", 5), ["web"])  # premier pool : le groupe par défaut
    assert faux._groupe("default-worker")["node_count"] == 5
    m.regler_pool("c1", _pool("lot", 2), ["web"])
    assert faux._groupe("lot")["node_count"] == 2
    creation = next(c for a, _, c in faux.appels if a == "POST" and c.get("name") == "lot")
    assert creation["flavor_id"] == "f4" and creation["labels"] == {"boot_volume_size": "50"}
    m.regler_pool("c1", _pool("lot", 1), ["web", "lot"])
    assert faux._groupe("lot")["node_count"] == 1
    m.supprimer_pool("c1", "lot", ["web", "lot"])
    assert [g["name"] for g in faux.groupes] == ["default-master", "default-worker"]
    m.supprimer_pool("c1", "web", ["web"])  # Magnum garde ce groupe : vidé
    assert faux._groupe("default-worker")["node_count"] == 0
    with pytest.raises(erreurs.AppError) as e:
        m.regler_pool("c1", _pool("a", 1), ["a", "b"])  # deux pools, un seul groupe amont
    assert e.value.code == "pools_confondus"


def test_un_pool_attend_ses_serveurs(faux: FauxMagnum) -> None:
    """Magnum dit `COMPLETE` dès la demande : le pool n'est en service qu'une fois Nova d'accord."""
    faux.nova = [["ACTIVE"], ["ACTIVE", "BUILD"], ["ACTIVE", "ACTIVE"]]
    magnum.MagnumOpenStack().regler_pool("c1", _pool("lot", 2), ["web"])
    assert faux.nova == [["ACTIVE", "ACTIVE"]]


def test_une_suppression_attend_le_depart_du_cluster(faux: FauxMagnum) -> None:
    faux.fin = ["DELETE_IN_PROGRESS", "DELETE_IN_PROGRESS", None]
    magnum.MagnumOpenStack().supprimer_cluster("c1")
    assert not faux.fin
    faux.fin = ["DELETE_FAILED"] * 1000
    with pytest.raises(erreurs.AppError):
        magnum.MagnumOpenStack().supprimer_cluster("c1")


def test_montee_de_version(faux: FauxMagnum) -> None:
    m = magnum.MagnumOpenStack()
    assert m.versions() == ["1.32.2", "1.33.0"]
    m.monter_version("c1", "1.33.0")
    m.monter_version("c1", "1.33.0")  # rejouée : pas de seconde demande
    assert sum(x.endswith("/actions/upgrade") for _, x, _ in faux.appels) == 1
    with pytest.raises(erreurs.AppError) as e:
        m.monter_version("c1", "1.34.0")
    assert e.value.statut == 422


def test_refus_et_echec_de_l_amont(faux: FauxMagnum) -> None:
    m = magnum.MagnumOpenStack()
    faux.refus = 409
    with pytest.raises(erreurs.AppError):
        m.regler_pool("c1", _pool("lot", 2), ["web"])
    with pytest.raises(erreurs.AppError):
        m.monter_version("c1", "1.33.0")
    faux.refus = 0
    faux.cluster = {
        "status": "UPDATE_FAILED",
        "status_reason": "quota",
        "cluster_template_id": "t33",
    }
    with pytest.raises(erreurs.AppError, match="quota"):
        m.monter_version("c1", "1.33.0")
