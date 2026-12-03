"""Une seule suite pour tous les pilotes `PiloteVm` : même cycle, mêmes réponses attendues.

Proxmox est exercé contre un faux PVE en mémoire (`httpx.MockTransport`) qui ne connaît que
les chemins utilisés, avec les formes de réponse de l'API 9.x. OpenStack l'est sur lab réel
seulement (`tests/` des modules, `sur_lab_reel()`).
"""

from __future__ import annotations

import itertools
from urllib.parse import parse_qs

import httpx
import pytest
from synelia_fournisseurs import vm as v
from synelia_fournisseurs.proxmox import ConfigProxmox, VmProxmox
from synelia_fournisseurs.registre import Cible, pilote
from synelia_fournisseurs.simule import VmSimulee
from synelia_kernel import erreurs

GABARIT = v.Gabarit("g1.medium", "G1 Medium", 2, 4, 40)
GRAND = v.Gabarit("g1.large", "G1 Large", 4, 8, 80)


class FauxPve:
    """Le strict nécessaire de `/api2/json` pour un cycle de vie de VM."""

    def __init__(self) -> None:
        self.vms: dict[int, dict] = {9000: {"name": "ubuntu-2404", "template": 1}}
        self.ids = itertools.count(100)
        self.taches = itertools.count(1)
        self.appels: list[tuple[str, str, dict]] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        corps = {k: x[0] for k, x in parse_qs(req.content.decode()).items()}
        chemin = req.url.path.removeprefix("/api2/json")
        self.appels.append((req.method, chemin, corps))
        p = chemin.strip("/").split("/")

        def ok(data=None):
            return httpx.Response(200, json={"data": data})

        def tache():
            return ok(f"UPID:pve:0000:{next(self.taches)}:qmclone::root@pam:")

        if p == ["cluster", "nextid"]:
            return ok(str(next(self.ids)))
        if p[0] == "nodes" and p[2] == "tasks":
            return ok({"status": "stopped", "exitstatus": "OK"})
        if p[2:] == ["qemu"]:
            return ok([{"vmid": i, **x} for i, x in self.vms.items()])
        vmid = int(p[3])
        if vmid not in self.vms:
            return httpx.Response(500, json={"data": None, "message": f"VM {vmid} does not exist"})
        vm, reste = self.vms[vmid], p[4:]
        if reste == ["clone"]:
            self.vms[int(corps["newid"])] = {
                "name": corps["name"],
                "status": "stopped",
                "snaps": set(),
            }
            return tache()
        if reste in (["config"], ["resize"], ["firewall", "rules"]):
            vm.setdefault("config", {}).update(corps)
            return tache() if reste == ["resize"] else ok()
        if reste == ["status", "current"]:
            return ok({"status": vm["status"]})
        if reste[:1] == ["status"]:
            vm["status"] = "running" if reste[1] in ("start", "reboot") else "stopped"
            return tache()
        if reste == ["agent", "network-get-interfaces"]:
            ips = [{"ip-address-type": "ipv4", "ip-address": f"10.0.0.{vmid}"}]
            return ok({"result": [{"name": "lo"}, {"name": "eth0", "ip-addresses": ips}]})
        if reste == ["snapshot"] and req.method == "POST":
            vm["snaps"].add(corps["snapname"])
            return tache()
        if reste == ["snapshot"] and req.method == "GET":
            return ok([{"name": n} for n in vm["snaps"]] + [{"name": "current"}])
        if reste[:1] == ["snapshot"] and len(reste) == 2 and req.method == "DELETE":
            vm["snaps"].discard(reste[1])
            return tache()
        if reste[:1] == ["snapshot"] and reste[2:] == ["rollback"]:
            return (
                tache()
                if reste[1] in vm["snaps"]
                else httpx.Response(500, json={"message": "no such snapshot"})
            )
        if reste == [] and req.method == "DELETE":
            del self.vms[vmid]
            return tache()
        return httpx.Response(501, json={"message": f"non simulé : {req.method} {chemin}"})


def _proxmox() -> tuple[VmProxmox, FauxPve]:
    faux = FauxPve()
    cfg = ConfigProxmox(
        "https://pve:8006/api2/json", "root@pam!t", "s", "pve", gabarits=(GABARIT, GRAND)
    )
    client = httpx.Client(base_url=cfg.url, transport=httpx.MockTransport(faux))
    return VmProxmox(cfg, client), faux


@pytest.fixture(params=["simule", "proxmox"])
def pil(request) -> v.PiloteVm:
    return VmSimulee() if request.param == "simule" else _proxmox()[0]


def test_cycle_de_vie(pil: v.PiloteVm) -> None:
    assert isinstance(pil, v.PiloteVm)
    image = pil.images()[0]
    gabarit = next(g for g in pil.gabarits() if g.vcpu == 2)
    vm = pil.creer(v.SpecVm(nom="Web 01", image_id=image.id, gabarit=gabarit))
    assert vm.statut == v.StatutVm.en_marche
    assert pil.statut(vm.id) == v.StatutVm.en_marche
    assert pil.ip_privee(vm.id)

    pil.action(vm.id, "arret")
    assert pil.statut(vm.id) == v.StatutVm.arretee
    pil.action(vm.id, "demarrage")
    assert pil.statut(vm.id) == v.StatutVm.en_marche

    pil.redimensionner(vm.id, next(g for g in pil.gabarits() if g.vcpu == 4))
    ref = pil.instantane(vm.id, "avant maj")
    pil.restaurer(vm.id, ref)
    assert pil.instantane_utilisable(vm.id, ref)
    pil.supprimer_instantane(vm.id, ref)
    pil.supprimer_instantane(vm.id, ref)  # idempotent
    assert not pil.instantane_utilisable(vm.id, ref)

    pil.supprimer(vm.id)
    assert pil.statut(vm.id) == v.StatutVm.absente
    pil.supprimer(vm.id)  # idempotent


def test_proxmox_pose_taille_et_cle() -> None:
    pve, faux = _proxmox()
    vm = pve.creer(
        v.SpecVm(
            "Base",
            "9000",
            GABARIT,
            cles_ssh_publiques=("ssh-ed25519 AAAA x@y",),
            groupes_securite=("web",),
        )
    )
    cfg = faux.vms[int(vm.id.split("/")[1])]["config"]
    assert cfg["cores"] == "2" and cfg["memory"] == "4096" and cfg["size"] == "40G"
    assert cfg["sshkeys"] == "ssh-ed25519%20AAAA%20x%40y"  # encodé dans la valeur, exigence PVE
    assert cfg["action"] == "web" and cfg["type"] == "group"


def test_proxmox_refuse_ce_qu_il_ne_porte_pas() -> None:
    pve, _ = _proxmox()
    with pytest.raises(erreurs.AppError) as e:
        pve.creer(v.SpecVm("x", "9000", GABARIT, cloud_init="#cloud-config\n"))
    assert e.value.statut == 422
    with pytest.raises(erreurs.AppError):
        pve.console("pve/100")
    assert v.CONSOLE not in pve.capacites


async def test_facade_asynchrone_et_capacites() -> None:
    p = pilote(Cible("simule"), v.PiloteVm)
    vm = await p.creer(v.SpecVm("a", "ubuntu-24.04", GABARIT))
    assert await p.statut(vm.id) == v.StatutVm.en_marche
    assert p.est_reel is False
    p.exiger(v.INSTANTANE, "Instantané")
    with pytest.raises(erreurs.AppError) as e:
        pilote(Cible("vsphere"), v.PiloteVm)
    assert e.value.statut == 422
