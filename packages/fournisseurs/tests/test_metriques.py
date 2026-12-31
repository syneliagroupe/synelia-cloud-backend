"""`PiloteMetriques` : ce que chaque socle rend, dans les mêmes unités."""

from __future__ import annotations

import time

import httpx
import pytest
from synelia_fournisseurs import PiloteMetriques, SpecMesure, metriques
from synelia_fournisseurs.metriques import (
    MetriquesOpenStack,
    MetriquesProxmox,
    MetriquesSimulees,
    traefik_vers_valeurs,
)
from synelia_fournisseurs.proxmox import ConfigProxmox
from synelia_kernel import erreurs
from synelia_openstack.compute import ComputeOpenStack


def _proxmox(repondre) -> MetriquesProxmox:
    cfg = ConfigProxmox("https://pve:8006/api2/json", "root@pam!t", "s", "pve")
    client = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(repondre))
    return MetriquesProxmox(cfg, client)


def test_proxmox_historique_et_releve(monkeypatch) -> None:
    t = time.time() // 3600 * 3600

    def pve(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/rrddata"):
            assert "/qemu/104/" in req.url.path
            point = {"cpu": 0.5, "mem": 1e9, "maxmem": 4e9, "netin": 2e6}
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"time": t},  # pas encore rempli
                        {"time": t - 3600, **point},
                        {"time": t - 3000, **point, "cpu": 0.7},
                        {"time": t - 3 * 86400, **point},  # hors de la fenêtre
                    ]
                },
            )
        assert req.url.path.endswith("/agent/get-fsinfo")
        fs = [
            {"type": "ext4", "used-bytes": 30, "total-bytes": 100},
            {"type": "squashfs", "used-bytes": 9, "total-bytes": 9},
        ]
        return httpx.Response(200, json={"data": {"result": fs}})

    p = _proxmox(pve)
    assert isinstance(p, PiloteMetriques)
    spec = SpecMesure("vm", "pve/104", vcpu=2)
    h = p.historique(spec, "24h")
    assert h["cpu"] == [(t - 3600, pytest.approx(60))]  # deux points de la même heure
    assert h["ram"] == [(t - 3600, 25)] and h["reseau_entrant"] == [(t - 3600, 2)]
    r = p.releve(spec)
    assert r["disque"] == 30 and r["cpu"] == pytest.approx(70)

    # Un répartiteur dont l'agent ne répond pas garde son trafic, vu de Proxmox.
    def muet(*_):
        raise erreurs.amont_indisponible("proxmox", "agent QEMU muet")

    monkeypatch.setattr(p, "executer", muet)
    assert set(p.releve(SpecMesure("lb", "pve/104"))) == {"reseau_entrant"}
    assert p.releve(SpecMesure("vm", "pve/104", actif=False)) == {}


def test_proxmox_vm_disparue_ou_agent_muet() -> None:
    p = _proxmox(lambda _r: httpx.Response(500, json={"message": "VM 104 does not exist"}))
    assert p.releve(SpecMesure("vm", "pve/104")) == {}
    assert not any(p.historique(SpecMesure("vm", "pve/104"), "24h").values())


def test_openstack_deux_diagnostics(monkeypatch) -> None:
    ns = metriques.DELTA_S * 1e9
    releves = iter(
        [
            {"cpu0_time": 0, "tap_rx": 0, "memory-actual": 100, "memory-unused": 75},
            {"cpu0_time": ns, "tap_rx": 6e5, "memory-actual": 100, "memory-unused": 75},
        ]
    )
    monkeypatch.setattr(ComputeOpenStack, "__init__", lambda self: None)
    monkeypatch.setattr(ComputeOpenStack, "diagnostics", lambda self, _id: next(releves))
    monkeypatch.setattr(metriques.time, "sleep", lambda _s: None)
    r = MetriquesOpenStack().releve(SpecMesure("vm", "srv", vcpu=2))
    assert r == {"cpu": pytest.approx(50), "ram": 25, "reseau_entrant": pytest.approx(1)}


@pytest.mark.parametrize("genre", ["vm", "lb", "service"])
def test_simulateur_plausible_et_stable(genre) -> None:
    p, spec = MetriquesSimulees(), SpecMesure(genre, "a")
    assert isinstance(p, PiloteMetriques)
    for fenetre, n in (("24h", 24), ("7j", 7), ("30j", 30)):
        h = p.historique(spec, fenetre)
        assert set(h) == p.portees[genre] and all(len(x) == n for x in h.values())
        assert all(v >= 0 for x in h.values() for _, v in x)
        assert [v for _, v in p.historique(SpecMesure(genre, "b"), fenetre)["reseau_entrant"]] != [
            v for _, v in h["reseau_entrant"]
        ]
        assert len({v for _, v in h["reseau_entrant"]}) > 1
    assert p._valeur(spec, "cpu", 1e9) == MetriquesSimulees()._valeur(spec, "cpu", 1e9)
    assert p.releve(SpecMesure(genre, "a", actif=False)) == {}


def test_octets_sortants(monkeypatch) -> None:
    """Un compteur cumulé, ou rien : jamais le zéro d'une VM éteinte."""
    spec, eteinte = SpecMesure("vm", "pve/104"), SpecMesure("vm", "pve/104", actif=False)
    etat = {"status": "running", "netin": 5, "netout": 42}

    def pve(req: httpx.Request) -> httpx.Response:
        assert req.url.path.endswith("/nodes/pve/qemu/104/status/current")
        return httpx.Response(200, json={"data": etat})

    p = _proxmox(pve)
    assert p.octets_sortants(spec) == 42 and p.octets_sortants(eteinte) is None
    etat |= {"status": "stopped", "netout": 0}
    assert p.octets_sortants(spec) is None

    diag = {"tapa_tx": 10, "tapb_tx": 5, "tapa_rx": 99, "tapa_tx_drop": 7}
    monkeypatch.setattr(ComputeOpenStack, "__init__", lambda self: None)
    monkeypatch.setattr(ComputeOpenStack, "diagnostics", lambda self, _id: diag)
    assert MetriquesOpenStack().octets_sortants(spec) == 15
    monkeypatch.setattr(ComputeOpenStack, "diagnostics", lambda self, _id: None)
    assert MetriquesOpenStack().octets_sortants(spec) is None

    s = MetriquesSimulees()
    premier = s.octets_sortants(spec)
    assert premier <= s.octets_sortants(spec) and s.octets_sortants(eteinte) is None


def test_traefik_compteurs_en_debits() -> None:
    """Lignes relevées sur un Traefik 3.8 : débits entre deux relevés, point de mesure exclu."""

    def relever(t: int, ok: int, ko: int, lent: int) -> str:
        p, seau = 'entrypoint="tcp-80"', "traefik_entrypoint_request_duration_seconds_bucket"
        return f"""instant {t}.5
traefik_entrypoint_requests_total{{code="200",{p},method="GET",protocol="http"}} {ok}
traefik_entrypoint_requests_total{{code="502",{p},method="GET",protocol="http"}} {ko}
traefik_entrypoint_requests_total{{code="200",entrypoint="synelia-mesures",method="GET"}} 999{t}
{seau}{{code="200",{p},method="GET",protocol="http",le="0.1"}} {ok - lent}
{seau}{{code="200",{p},method="GET",protocol="http",le="0.5"}} {ok}
{seau}{{code="200",{p},method="GET",protocol="http",le="+Inf"}} {ok}
{seau}{{code="502",{p},method="GET",protocol="http",le="0.1"}} {ko}
{seau}{{code="502",{p},method="GET",protocol="http",le="0.5"}} {ko}
{seau}{{code="502",{p},method="GET",protocol="http",le="+Inf"}} {ko}
traefik_open_connections{{{p},protocol="TCP"}} 7
"""

    v = traefik_vers_valeurs(relever(1000, 100, 10, 0) + "---\n" + relever(1010, 190, 20, 10))
    assert (v["rps"], v["erreurs_5xx"], v["connexions"]) == (10, 60, 7)
    assert v["taux_5xx"] == 10 and v["taux_4xx"] == 0
    assert v["latence_p50"] == pytest.approx(55.6, abs=0.1)
    assert v["latence_p95"] == pytest.approx(300)  # 95e requête : au milieu des dix lentes
    # Sans requête, aucune latence ; Traefik redémarré, aucun débit négatif ; muet, rien.
    v = traefik_vers_valeurs(relever(1000, 100, 0, 0) + "---\n" + relever(1010, 100, 0, 0))
    assert v["rps"] == 0 and "latence_p95" not in v
    v = traefik_vers_valeurs(relever(1000, 100, 0, 0) + "---\n" + relever(1010, 5, 0, 0))
    assert v["rps"] == 0
    assert traefik_vers_valeurs("") == {}
