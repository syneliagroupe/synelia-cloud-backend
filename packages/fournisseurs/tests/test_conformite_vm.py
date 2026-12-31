"""Une seule suite pour tous les pilotes `PiloteVm` : même cycle, mêmes réponses attendues.

Proxmox est exercé contre un faux PVE en mémoire (`httpx.MockTransport`) qui ne connaît que
les chemins utilisés, avec les formes de réponse de l'API 9.x. OpenStack l'est sur lab réel
seulement (`tests/` des modules, `sur_lab_reel()`).
"""

from __future__ import annotations

import base64
import itertools
import re
from dataclasses import replace
from urllib.parse import parse_qs, unquote

import httpx
import pytest
from synelia_fournisseurs import vm as v
from synelia_fournisseurs.espace import PiloteEspace, SpecEspace
from synelia_fournisseurs.proxmox import ConfigProxmox, EspaceProxmox, ReseauProxmox, VmProxmox
from synelia_fournisseurs.registre import Cible, pilote
from synelia_fournisseurs.reseau import PiloteReseau, RegleFlux
from synelia_fournisseurs.simule import EspaceSimule, ReseauSimule, VmSimulee
from synelia_kernel import erreurs
from synelia_kernel.marque import marquer

GABARIT = v.Gabarit("g1.medium", "G1 Medium", 2, 4, 40)
GRAND = v.Gabarit("g1.large", "G1 Large", 4, 8, 80)


class FauxPve:
    """Le strict nécessaire de `/api2/json` pour un cycle de vie de VM."""

    def __init__(self) -> None:
        self.vms: dict[int, dict] = {9000: {"name": "ubuntu-2404", "template": 1}}
        self.ids = itertools.count(100)
        self.taches = itertools.count(1)
        self.appels: list[tuple[str, str, dict]] = []
        self.pools: set[str] = set()
        self.vnets: dict[str, list[str]] = {}
        self.groupes: dict[str, list[dict]] = {}
        self.archives: list[dict] = []
        self.clones: list[str] = []
        self.restaurations: list[str] = []
        self.executions: list[tuple[int, str]] = []  # (vmid, script) passés à l'agent QEMU
        self.fichiers: dict[str, bytes] = {}  # écrits par `agent/file-write`
        self.tronquee = 0
        self.clones_en_cours = 0  # nombre de relevés pendant lesquels un clone tourne encore
        self.copie = {"net0": "virtio,bridge=vmbr0", "net1": "virtio,bridge=x", "agent": "1"}
        self.pings_muets = 0  # l'agent invité se tait pendant ce nombre d'appels
        self.demarrees_avec_reseau: list[int] = []
        self.refus = ""  # un script qui contient ce texte échoue dans l'invité

    def __call__(self, req: httpx.Request) -> httpx.Response:
        multi = parse_qs(req.content.decode())
        corps = {k: x[0] for k, x in multi.items()}
        chemin = req.url.path.removeprefix("/api2/json")
        self.appels.append((req.method, chemin, corps))
        p = chemin.strip("/").split("/")

        def ok(data=None):
            return httpx.Response(200, json={"data": data})

        def tache():
            return ok(f"UPID:pve:0000:{next(self.taches)}:qmclone::root@pam:")

        if p[0] == "pools":
            poolid = corps.get("poolid") or req.url.params.get("poolid")
            (self.pools.add if req.method == "POST" else self.pools.discard)(poolid)
            return ok()
        if p[:3] == ["cluster", "firewall", "groups"]:
            if len(p) == 3:
                if req.method == "GET":
                    return ok([{"group": g} for g in self.groupes])
                self.groupes[corps["group"]] = []
                return ok()
            g = p[3]
            if g not in self.groupes:
                return httpx.Response(500, json={"message": f"security group '{g}' does not exist"})
            regles = self.groupes[g]
            if req.method == "GET":
                return ok([{**r, "pos": i} for i, r in enumerate(regles)])
            if req.method == "POST":
                regles.insert(0, corps)
            elif len(p) == 5:
                regles.pop(int(p[4]))
            else:
                del self.groupes[g]
            return ok()
        if p[0] == "access":
            return ok()
        if p == ["cluster", "sdn", "zones", "synelia"]:
            return ok({"zone": "synelia", "type": "simple", "dhcp": "dnsmasq"})
        if p == ["cluster", "resources"]:
            assert req.url.params["type"] == "vm"
            return ok([{"vmid": i, "node": "pve", "type": "qemu"} for i in self.vms])
        if p[:2] == ["cluster", "sdn"]:
            if p[2:] == []:
                return tache()
            vnet = corps.get("vnet") or p[3]
            if req.method != "POST" and vnet not in self.vnets:
                return httpx.Response(  # relevé sur PVE 9.3.1
                    400,
                    json={
                        "message": "Parameter verification failed.\n",
                        "errors": {"vnet": f"could not find vnet '{vnet}'"},
                    },
                )
            if req.method == "POST" and len(p) == 3:
                self.vnets[vnet] = []
            elif req.method == "POST":
                self.vnets[vnet].append(f"{vnet}-{corps['subnet'].replace('/', '-')}")
            elif req.method == "GET":
                return ok([{"subnet": x} for x in self.vnets.get(vnet, [])])
            elif len(p) == 4:
                del self.vnets[vnet]
            else:
                self.vnets[vnet].remove(p[5])
            return ok()
        if p[0] == "nodes" and p[2] == "vzdump":
            n = len(self.archives)
            self.archives.append(
                {"volid": f"pbs:backup/vm/{corps['vmid']}/{n}", "ctime": n, "vmid": corps["vmid"]}
            )
            return tache()
        if p[0] == "nodes" and p[2] == "storage":
            if req.method == "DELETE":
                self.archives = [a for a in self.archives if a["volid"] != unquote("/".join(p[5:]))]
                return ok()
            vmid = req.url.params.get("vmid")
            if p[3] == "local-lvm":
                etats = self.vms[int(vmid)]["etats"]
                return ok(
                    [{"volid": f"local-lvm:vm-{vmid}-state-{n}", "size": 5 * 2**30} for n in etats]
                )
            return ok([a for a in self.archives if a["vmid"] == vmid])
        if p[0] == "nodes" and p[2:] == ["qemu"] and req.method == "POST":
            self.restaurations.append(corps["archive"])
            self.vms[int(corps["vmid"])] = {  # la configuration archivée, puis ce qu'on y change
                "name": corps.get("name", "restaurée"),
                "status": "stopped",
                "snaps": set(),
                "config": {**self.copie, "description": corps.get("description", "")},
            }
            return tache()
        if p == ["cluster", "nextid"]:
            return ok(str(next(self.ids)))
        if p[0] == "nodes" and p[2:] == ["tasks"]:
            assert req.url.params["source"] == "active"
            self.clones_en_cours -= 1
            return ok(
                [{"upid": "UPID:clone", "type": "qmclone"}] if self.clones_en_cours >= 0 else []
            )
        if p[0] == "nodes" and p[2] == "tasks":
            return ok({"status": "stopped", "exitstatus": "OK"})
        if p[2:] == ["qemu"]:
            return ok(
                [
                    {
                        "vmid": i,
                        "name": x["name"],
                        "template": x.get("template", 0),
                        "status": x.get("status", "stopped"),
                        "cpus": 2,
                        "tags": x.get("config", {}).get("tags", ""),
                    }
                    for i, x in self.vms.items()
                ]
            )
        vmid = int(p[3])
        if vmid not in self.vms:
            return httpx.Response(500, json={"data": None, "message": f"VM {vmid} does not exist"})
        vm, reste = self.vms[vmid], p[4:]
        if reste == ["clone"]:
            self.clones.append(p[3])
            self.vms[int(corps["newid"])] = {
                "name": corps["name"],
                "status": "stopped",
                "snaps": set(),
                "config": {"description": f"{corps['description']}\n"}
                if "description" in corps
                else {},
            }
            if "snapname" in corps:
                assert corps["snapname"] in vm["snaps"]
                self.vms[int(corps["newid"])]["config"] |= self.copie
            return tache()
        if reste[:2] == ["firewall", "rules"] and req.method in ("GET", "DELETE"):
            regles = vm.setdefault("regles", [])
            if req.method == "GET":
                return ok([{**r, "pos": i} for i, r in enumerate(regles)])
            regles.pop(int(reste[2]))
            return ok()
        if reste[:2] == ["firewall", "rules"]:
            vm.setdefault("regles", []).insert(0, corps)
        if reste == ["config"] and req.method == "GET":
            return ok(vm.get("config", {}))
        if (reste == ["config"] and any(k.startswith(("scsi", "unused")) for k in corps)) or (
            reste == ["config"] and str(corps.get("delete", "")).startswith(("scsi", "unused"))
        ):
            conf = vm.setdefault("config", {})
            if (d := corps.pop("delete", None)) and d.startswith("scsi"):  # → disque inutilisé
                n = sum(k.startswith("unused") for k in conf)
                conf[f"unused{n}"] = conf.pop(d).split(",")[0]
            elif d:  # retirer `unusedN` détruit le disque, comme le vrai
                vm.setdefault("detruits", set()).add(conf.pop(d))
            for k, val in corps.items():  # `stockage:Go` alloue un disque neuf
                if re.fullmatch(r"[\w-]+:\d+", val):
                    n = sum("disk" in str(x) for x in conf.values())
                    val = f"{val.split(':')[0]}:vm-{vmid}-disk-{n + 1},size={val.split(':')[1]}G"
                if val.split(",")[0] in vm.get("detruits", ()):
                    return httpx.Response(500, json={"message": f"no such logical volume {val}"})
                for u in [u for u, x in conf.items() if u.startswith("unused") and x == val]:
                    conf.pop(u)
                conf[k] = val
            return ok()
        if (
            reste == ["config"]
            and vm.get("status") == "stopped"
            and str(corps.get("delete", "")).startswith("net")
        ):
            for k in corps.pop("delete").split(","):
                vm["config"].pop(k, None)
        if reste in (["config"], ["resize"], ["firewall", "rules"], ["firewall", "options"]):
            vm.setdefault("config", {}).update(corps)
            if str(corps.get("delete", "")).startswith("net"):  # gardé pour le redémarrage
                message = "net2 : hotplug problem - still busy in guest?"
                return httpx.Response(400, json={"message": message})
            return tache() if reste == ["resize"] else ok()
        if reste == ["status", "current"]:
            etat = vm["status"]
            if vm.pop("rallumage", False):  # l'hôte rallume après la fin de la tâche
                vm["status"] = "running"
            extra = {"uptime": vm["uptime"]} if "uptime" in vm else {}
            return ok({"status": etat, "cpu": 0.25, "mem": 1, "maxmem": 4, **extra})
        if reste[:1] == ["status"]:
            if reste[1] == "start" and any(k.startswith("net") for k in vm.get("config", {})):
                self.demarrees_avec_reseau.append(vmid)
            vm["status"] = "running" if reste[1] == "start" else "stopped"
            vm["rallumage"] = reste[1] == "reboot"
            return tache()
        if reste == ["agent", "ping"]:
            self.pings_muets -= 1
            if self.pings_muets >= 0:
                return httpx.Response(500, json={"message": "QEMU guest agent is not running"})
            return ok({"result": {}})
        if reste == ["agent", "exec"]:
            assert multi["command"][:2] == ["/bin/sh", "-c"]
            script = multi["command"][2]
            assert script.isascii()  # des accents bloquent l'agent : ils voyagent en base64
            if script.startswith('exec /bin/sh -c "$(echo '):
                script = base64.b64decode(script.split()[4]).decode()
            self.executions.append((vmid, script))
            return ok({"pid": len(self.executions)})
        if reste == ["agent", "exec-status"]:
            script = self.executions[int(req.url.params["pid"]) - 1][1]
            rate = bool(self.refus) and self.refus in script
            sortie = "" if rate else "client\nremote x 1194\n"
            if "k3s --version | awk" in script:
                sortie = "v1.32.2+k3s1\n"
            return ok(
                {
                    "exited": 1,
                    "exitcode": int(rate),
                    "err-data": "refusé par l'invité" if rate else "",
                    "out-data": sortie,
                    **({"out-truncated": 1} if self.tronquee else {}),
                }
            )
        if reste == ["agent", "file-write"]:
            assert corps["encode"] == "0" and len(corps.get("content", "")) <= 60 * 1024
            self.fichiers[corps["file"]] = base64.b64decode(corps.get("content", ""))
            return ok()
        if reste == ["agent", "file-read"]:
            lu = self.fichiers.get(req.url.params["file"], b"server: https://127.0.0.1:6443\n")
            return ok({"content": lu.decode()})
        if reste == ["rrddata"]:
            return ok([{"cpu": 0.5, "mem": 1, "maxmem": 4, "netin": 2e6}, {"time": 1}])
        if reste == ["agent", "network-get-interfaces"]:
            if vm.get("muet"):
                vm["muet"] -= 1
                return httpx.Response(500, json={"message": "QEMU guest agent is not running"})
            ips = [{"ip-address-type": "ipv4", "ip-address": f"10.0.0.{vmid}"}]
            return ok({"result": [{"name": "lo"}, {"name": "eth0", "ip-addresses": ips}]})
        if reste == ["snapshot"] and req.method == "POST":
            vm["snaps"].add(corps["snapname"])
            vm.setdefault("etats", {})[corps["snapname"]] = corps.get("vmstate") == "1"
            return tache()
        if reste == ["snapshot"] and req.method == "GET":
            return ok([{"name": n} for n in vm["snaps"]] + [{"name": "current"}])
        if reste[:1] == ["snapshot"] and reste[2:] == ["config"]:
            etat = vm["etats"][reste[1]]
            return ok({"vmstate": f"local-lvm:vm-{vmid}-state-{reste[1]}"} if etat else {})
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
    taille, memoire = pil.details_instantane(vm.id, ref)
    assert taille >= 0 and memoire is False
    pil.cartes_reseau(vm.id, 2)
    pil.restaurer(vm.id, ref)
    assert pil.instantane_utilisable(vm.id, ref)
    pil.supprimer_instantane(vm.id, ref)
    pil.supprimer_instantane(vm.id, ref)  # idempotent
    assert not pil.instantane_utilisable(vm.id, ref)

    pil.supprimer(vm.id)
    assert pil.statut(vm.id) == v.StatutVm.absente
    pil.supprimer(vm.id)  # idempotent


def test_proxmox_rallume_au_retour_du_noeud_sauf_si_eteinte() -> None:
    pil, faux = _proxmox()
    vm = pil.creer(v.SpecVm("web", pil.images()[0].id, pil.gabarits()[0]))

    def onboot() -> str:
        return next(c["onboot"] for _, _, c in reversed(faux.appels) if "onboot" in c)

    assert onboot() == "1"
    ref = pil.instantane(vm.id, "avant")
    pil.action(vm.id, "arret")
    assert onboot() == "0"
    pil.action(vm.id, "demarrage")
    assert onboot() == "1"
    pil.action(vm.id, "arret")
    pil.restaurer(vm.id, ref)  # la restauration rallume
    assert onboot() == "1"


def test_essayer_copie_ne_laisse_rien(pil: v.PiloteVm) -> None:
    vm = pil.creer(v.SpecVm("web", pil.images()[0].id, GABARIT))
    ref = pil.sauvegarder(vm.id, "nuit")
    assert pil.essayer_copie(vm.id, ref) is True
    assert pil.statut(vm.id) == v.StatutVm.en_marche


@pytest.mark.parametrize("stockage", [None, "pbs"])
def test_proxmox_essaie_une_copie_sans_reseau(monkeypatch, stockage) -> None:
    monkeypatch.setattr("synelia_fournisseurs.proxmox.time.sleep", lambda _s: None)
    pve, faux = _proxmox()
    pve.cfg = replace(pve.cfg, stockage_sauvegarde=stockage)
    vm = pve.creer(v.SpecVm("web", "9000", GABARIT))
    ref = pve.sauvegarder(vm.id, "nuit")
    avant, faux.demarrees_avec_reseau = set(faux.vms), []

    faux.pings_muets = 2  # le système met du temps à répondre
    with marquer("t1/1"):
        assert pve.essayer_copie(vm.id, ref) is True
    creation = next(c for m, u, c in reversed(faux.appels) if m == "POST" and "description" in c)
    assert creation["description"] == "synelia:travail:t1/1"
    assert faux.demarrees_avec_reseau == [] and set(faux.vms) == avant

    faux.copie = {"net0": "virtio"}  # pas d'agent invité : on ne peut rien affirmer
    assert pve.essayer_copie(vm.id, ref) is False
    faux.copie, faux.pings_muets = {"agent": "enabled=1"}, 10**9
    monkeypatch.setattr("synelia_fournisseurs.proxmox._ATTENTE_SYSTEME_S", 0)
    with pytest.raises(erreurs.AppError, match="ne répond pas"):
        pve.essayer_copie(vm.id, ref)
    assert set(faux.vms) == avant


def test_supprimer_marquees(pil: v.PiloteVm) -> None:
    def creer(nom: str) -> str:
        return pil.creer(v.SpecVm(nom, pil.images()[0].id, GABARIT)).id

    libre = creer("libre")
    with marquer("t1/1"):
        un = creer("un")
    with marquer("t1/2"):
        deux = creer("deux")
    with marquer("t10/1"):
        autre = creer("autre")
    pil.supprimer_marquees("t1/1")
    assert pil.statut(un) == v.StatutVm.absente and pil.statut(deux) == v.StatutVm.en_marche
    pil.supprimer_marquees("t1")
    assert pil.statut(deux) == v.StatutVm.absente
    assert pil.statut(libre) == pil.statut(autre) == v.StatutVm.en_marche


def test_proxmox_attend_les_clones_en_cours_avant_de_chercher(monkeypatch) -> None:
    """Un clone survit au processus qui l'a lancé, et sa VM n'est reconnaissable qu'à la fin."""
    pve, faux = _proxmox()
    faux.clones_en_cours = 2

    def fin_du_clone(_s: float) -> None:
        faux.vms[777] = {
            "name": "tardive",
            "status": "stopped",
            "snaps": set(),
            "config": {"description": "synelia:travail:t1/1\n"},
        }

    monkeypatch.setattr("synelia_fournisseurs.proxmox.time.sleep", fin_du_clone)
    pve.supprimer_marquees("t1/1")
    assert 777 not in faux.vms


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
    assert cfg["policy_in"] == "DROP"  # refus par défaut en entrée


@pytest.mark.parametrize("nom", ["simule", "proxmox"])
def test_cycle_espace(nom: str) -> None:
    spec = SpecEspace("prod", "org-1", "ABJ", "10.20.0.0/24", 8, 16, 1.0)
    if nom == "simule":
        pil, faux = EspaceSimule(), None
    else:
        vm, faux = _proxmox()
        pil = EspaceProxmox(vm.cfg, vm._http)
    assert isinstance(pil, PiloteEspace)
    secrets = pil.creer(spec)
    assert secrets["reseau_id"]
    if faux:
        assert secrets["proxmox_pool"] in faux.pools and faux.vnets[secrets["reseau_id"]]
    pil.supprimer(secrets)
    pil.supprimer(secrets)  # idempotent
    if faux:
        assert not faux.pools and not faux.vnets


@pytest.mark.parametrize("nom", ["simule", "proxmox"])
def test_cycle_reseau(nom: str) -> None:
    if nom == "simule":
        pil, vm_id = ReseauSimule(), "srv-x"
    else:
        vms, faux = _proxmox()
        pil = ReseauProxmox(vms.cfg, vms._http)
        vm_id = vms.creer(v.SpecVm("w", "9000", GABARIT)).id
    assert isinstance(pil, PiloteReseau)
    espace = {"proxmox_pool": "espace-prod", "projet_id": "p"}
    net = pil.creer_reseau(espace, "back", "10.30.0.0/24")
    assert pil.reseau_existe(net["reseau_id"]) in (True, None)
    g = pil.creer_groupe(espace, "web", None)
    r1 = pil.ajouter_regle(g, RegleFlux("r1", "in", "tcp", "443", "0.0.0.0/0"))
    r2 = pil.ajouter_regle(g, RegleFlux("r2", "in", "tcp", "8000-8100", "10.0.0.0/8"))
    pil.supprimer_regle(g, r1)
    pil.attacher_groupe(g, vm_id)
    pil.attacher_groupe(g, vm_id)  # idempotent
    if nom == "proxmox":
        assert [r["comment"] for r in faux.groupes[g]] == ["synelia:r2"] and r2 == "r2"
        assert faux.groupes[g][0]["dport"] == "8000:8100"
        vmid = int(vm_id.split("/")[1])
        assert sum(r.get("action") == g for r in faux.vms[vmid]["regles"]) == 1
        with pytest.raises(erreurs.AppError) as e:
            pil.ajouter_regle(g, RegleFlux("r3", "in", "tcp", "22", "sg-autre"))
        assert e.value.statut == 422
    pil.detacher_groupe(g, vm_id)
    pil.supprimer_groupe(g)
    pil.supprimer_groupe(g)  # idempotent
    pil.supprimer_reseau(net["reseau_id"])
    pil.supprimer_reseau(net["reseau_id"])
    assert pil.reseau_existe(net["reseau_id"]) in (False, None)
    if nom == "proxmox":
        assert not faux.groupes and not faux.vnets
        assert not pil.groupe_existe(g)


def test_espace_proxmox_defait_ce_qu_il_a_fait() -> None:
    vm, faux = _proxmox()
    pil = EspaceProxmox(vm.cfg, vm._http)
    with pytest.raises(erreurs.AppError):
        pil.creer(SpecEspace("x", "o", "ABJ", "10.0.0.0/30", 1, 1, 1.0))  # trop petit
    assert not faux.pools and not faux.vnets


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


def test_proxmox_sauvegarde_hors_hote() -> None:
    from dataclasses import replace

    vms, faux = _proxmox()
    pve = VmProxmox(replace(vms.cfg, stockage_sauvegarde="pbs"), vms._http)
    vm = pve.creer(v.SpecVm("db", "9000", GABARIT))
    ref = pve.sauvegarder(vm.id, "nuit")
    assert ref.startswith("pbs:backup/vm/") and pve.instantane_utilisable(vm.id, ref)
    pve.restaurer(vm.id, ref)
    assert faux.restaurations == [ref] and pve.statut(vm.id) == v.StatutVm.en_marche
    pve.supprimer_instantane(vm.id, ref)
    assert not pve.instantane_utilisable(vm.id, ref)
    # Sans stockage de sauvegarde : un instantané, et le dire n'est pas mentir sur le 3-2-1.
    assert ":" not in vms.sauvegarder(vm.id, "x")


def test_proxmox_ip_publique_seconde_interface() -> None:
    from dataclasses import replace

    vms, faux = _proxmox()
    vm = vms.creer(v.SpecVm("web", "9000", GABARIT))
    sans_pont = ReseauProxmox(vms.cfg, vms._http)
    with pytest.raises(erreurs.AppError) as e:
        sans_pont.reserver_ip({}, "196.201.10.2/28@196.201.10.1")
    assert e.value.statut == 422

    pil = ReseauProxmox(replace(vms.cfg, pont_public="vmbr1"), vms._http)
    ip = pil.reserver_ip({}, "196.201.10.2/28@196.201.10.1")
    assert ip["adresse"] == "196.201.10.2"
    pil.associer_ip(ip["id"], vm.id)
    cfg = faux.vms[int(vm.id.split("/")[1])]["config"]
    assert cfg["net1"] == "virtio,bridge=vmbr1,firewall=1"
    assert cfg["ipconfig1"] == "ip=196.201.10.2/28,gw=196.201.10.1"
    pil.dissocier_ip(ip["id"], vm.id)
    assert cfg["delete"] == "net1,ipconfig1"
    with pytest.raises(erreurs.AppError) as e:
        pil.reserver_ip({}, None)  # plages épuisées
    assert e.value.statut == 409


def _k3s(maitres: int = 1, noeuds: int = 2):
    from synelia_fournisseurs.kubernetes import PoolSpec, SpecCluster
    from synelia_fournisseurs.proxmox import K8sProxmox

    vms, faux = _proxmox()
    k8s = K8sProxmox(vms.cfg, vms._http)
    pool = PoolSpec("Web", noeuds, 4, 8)
    spec = SpecCluster("prod", "1.32.2", maitres, (pool,), cidr="10.9.0.0/24")
    return k8s, faux, spec, pool, k8s.creer(spec)["id"]


def _workers(faux: FauxPve) -> dict[int, dict]:
    return {i: x for i, x in faux.vms.items() if "k8spool-web" in str(x.get("config", {}))}


def test_proxmox_k3s_sur_vms_clonees() -> None:
    from synelia_fournisseurs.kubernetes import PiloteKubernetes

    k8s, faux, _, _, cl = _k3s(maitres=3)
    assert isinstance(k8s, PiloteKubernetes)
    ids = cl.split(";")
    assert len(ids) == 3 and len(_workers(faux)) == 2 and k8s.statut(cl) == "CREATE_COMPLETE"
    poses = [s for _, s in faux.executions if "get.k3s.io" in s]
    premier = ids[0].split("/")[1]
    assert "--cluster-init" in poses[0] and "server --server https://10.0.0." in poses[1]
    assert all("INSTALL_K3S_VERSION=v1.32.2+k3s1" in s for s in poses)
    assert all(f"agent --server https://10.0.0.{premier}:6443" in s for s in poses[3:])
    w = next(iter(_workers(faux).values()))
    assert w["config"]["cores"] == "4" and w["regles"][0]["source"] == "10.9.0.0/24"
    assert k8s.kubeconfig(cl) == f"server: https://10.0.0.{premier}:6443\n"
    mesures = k8s.noeuds(cl)
    assert len(mesures) == 5 and mesures[0]["cpu"] == 50 and mesures[0]["ram"] == 25
    k8s.supprimer(cl)
    assert k8s.statut(cl) == "DELETE_COMPLETE" and list(faux.vms) == [9000]
    k8s.supprimer(cl)  # idempotent


def test_proxmox_k3s_pools() -> None:
    from dataclasses import replace

    k8s, faux, spec, pool, cl = _k3s()
    depart = set(_workers(faux))
    k8s.regler_pool(cl, spec, replace(pool, noeuds=3), ["Web"])
    assert len(_workers(faux)) == 3 and depart < set(_workers(faux))
    n = len(faux.executions)
    k8s.regler_pool(cl, spec, replace(pool, noeuds=3), ["Web"])
    assert len(faux.executions) == n  # rejoué : rien à faire

    # Autre taille : les nouveaux nœuds d'abord, puis chaque ancien vidé avant d'être détruit.
    avant = set(_workers(faux))
    k8s.regler_pool(cl, spec, replace(pool, noeuds=1, vcpu=2, ram_go=4), ["Web"])
    assert len(_workers(faux)) == 1 and not avant & set(_workers(faux))
    suite = [s for _, s in faux.executions[n:]]
    pose = next(i for i, s in enumerate(suite) if "get.k3s.io" in s)
    assert all(i > pose for i, s in enumerate(suite) if " drain " in s)
    assert sum(" drain " in s for s in suite) == 3

    # Le nœud ne se vide pas : la VM reste.
    faux.refus = " drain "
    with pytest.raises(erreurs.AppError):
        k8s.supprimer_pool(cl, "Web", ["Web"])
    assert len(_workers(faux)) == 1
    faux.refus = ""
    k8s.supprimer_pool(cl, "Web", ["Web"])
    assert not _workers(faux) and k8s.statut(cl) == "CREATE_COMPLETE"

    # L'installation d'un nœud échoue : la VM à moitié faite ne reste pas.
    faux.refus = "get.k3s.io"
    with pytest.raises(erreurs.AppError):
        k8s.regler_pool(cl, spec, pool, [])
    assert not _workers(faux)


def test_proxmox_k3s_version_et_modules() -> None:
    k8s, faux, _, _, cl = _k3s(maitres=3)
    debut = len(faux.executions)
    k8s.sauvegarder(cl, "1.33.0")
    k8s.monter_maitres(cl, "1.33.0")
    k8s.monter_noeuds(cl, "1.33.0")
    montes = [i for i, s in faux.executions[debut:] if "v='v1.33.0+k3s1'\nk3s --version" in s]
    serveurs = [int(x.split("/")[1]) for x in cl.split(";")]
    assert montes == serveurs + sorted(_workers(faux))  # control plane d'abord
    faux.refus = "k3s --version | grep"
    with pytest.raises(erreurs.AppError):
        k8s.monter_maitres(cl, "1.33.1")
    faux.refus = ""

    k8s.regler_modules(cl, ["cni", "cert-manager", "autoscaler"], ["traefik"])
    script = faux.executions[-1][1]
    assert "delete helmchart traefik" in script and '"chart": "cert-manager"' in script
    assert "metrics-server" not in script  # k3s l'apporte déjà


def test_proxmox_passerelle_vpn() -> None:
    from dataclasses import replace

    from synelia_fournisseurs.espace import PiloteVpn, SpecVpn
    from synelia_fournisseurs.proxmox import VpnProxmox

    vms, faux = _proxmox()
    spec = SpecVpn("prod", "10.20.0.0/24", "196.201.10.2/28@196.201.10.1", reseau_id="evnet")
    with pytest.raises(erreurs.AppError) as e:
        VpnProxmox(vms.cfg, vms._http).creer(spec)  # sans pont public : pas de passerelle
    assert e.value.statut == 422
    vpn = VpnProxmox(replace(vms.cfg, pont_public="vmbr1"), vms._http)
    assert isinstance(vpn, PiloteVpn)
    sec = vpn.creer(spec)
    assert sec["vpn_endpoint"] == "196.201.10.2"
    vm = faux.vms[int(sec["vpn_serveur_id"].split("/")[1])]
    assert vm["config"]["ipconfig1"] == "ip=196.201.10.2/28,gw=196.201.10.1"
    assert (
        vm["regles"][0]["dport"] == "500,1194,4500" and "-d 10.20.0.0/24" in faux.executions[0][1]
    )
    assert vpn.emettre_profil(sec, "alice", "196.201.10.2", "1194").startswith("client")
    vpn.supprimer(sec)
    assert int(sec["vpn_serveur_id"].split("/")[1]) not in faux.vms


def test_proxmox_repartiteur_traefik() -> None:
    import json
    from dataclasses import replace

    from synelia_fournisseurs.proxmox import LbProxmox
    from synelia_fournisseurs.reseau import PiloteLb, SpecLb

    vms, faux = _proxmox()
    spec = SpecLb(
        "web",
        (("https", 443), ("udp", 53)),
        "https://api/v1/interne/lb/o/l/traefik",
        "jeton",
        reseau_id="evnet",
        cidr="10.20.0.0/24",
    )
    lb = LbProxmox(vms.cfg, vms._http)
    assert isinstance(lb, PiloteLb)
    with pytest.raises(erreurs.AppError) as e:
        lb.creer(replace(spec, adresse="196.201.10.3/28@196.201.10.1"))  # pas de pont public
    assert e.value.statut == 422

    sec = lb.creer(spec)  # interne : pas d'IP publique, écouteurs ouverts au seul réseau
    vm = faux.vms[int(sec["lb_vm_id"].split("/")[1])]
    assert sec["vip"] == sec["lb_ip_privee"] and "ipconfig1" not in vm["config"]
    assert {(r["proto"], r["dport"], r["source"]) for r in vm["regles"]} == {
        ("tcp", "443", "10.20.0.0/24"),
        ("udp", "53", "10.20.0.0/24"),
    }
    script = faux.executions[-1][1]
    statique = json.loads(script.split("<<'SYNELIA'\n")[1].split("\nSYNELIA")[0])
    assert statique["providers"]["http"]["headers"]["Authorization"] == "Bearer jeton"
    assert statique["entryPoints"]["udp-53"]["address"] == ":53/udp"
    assert "le" in statique["certificatesResolvers"]

    lb.ouvrir_membre(sec["lb_vm_id"], sec["lb_ip_privee"], 8080)
    assert any(r["comment"] == "synelia:lb-membre" for r in vm["regles"])

    lb.supprimer(sec)
    assert int(sec["lb_vm_id"].split("/")[1]) not in faux.vms

    vms, faux = _proxmox()
    public = LbProxmox(replace(vms.cfg, pont_public="vmbr1"), vms._http)
    sec = public.creer(replace(spec, adresse="196.201.10.3/28@196.201.10.1"))
    vm = faux.vms[int(sec["lb_vm_id"].split("/")[1])]
    assert sec["vip"] == "196.201.10.3" and vm["config"]["ipconfig1"].startswith("ip=196.201.10.3")
    assert all("source" not in r for r in vm["regles"])  # public : ouvert à tous


def test_proxmox_sortie_de_l_agent_en_utf8() -> None:
    from synelia_fournisseurs.proxmox import _utf8

    assert _utf8("sauvegardé € 日".encode().decode("latin-1")) == "sauvegardé € 日"
    assert _utf8("déjà décodé") == "déjà décodé" and _utf8(None) == ""


def test_proxmox_hote_docker_pilote_par_l_agent() -> None:
    from synelia_fournisseurs.proxmox import HoteProxmox
    from synelia_fournisseurs.vm import Gabarit, PiloteHote

    vms, faux = _proxmox()
    hote = HoteProxmox(vms.cfg, vms._http)
    assert isinstance(hote, PiloteHote)
    h = hote.creer("paas-partage", Gabarit("p", "p", 4, 8, 80), "evnet", {"zone": "paas"})
    vm = faux.vms[int(h["hote_id"].split("/")[1])]
    assert h["ip_privee"] and str(vm["config"]["cores"]) == "4"
    assert hote.executer(h["hote_id"], "docker ps").startswith("client")  # sortie du faux
    hote.ouvrir(h["hote_id"], "10.0.0.9", 80)
    assert vm["regles"][-1]["source"] == "10.0.0.9" and vm["regles"][-1]["dport"] == "80"

    gros = "é" * 50_000  # 100 Ko : au-delà d'un seul `file-write`
    hote.ecrire(h["hote_id"], {"/srv/a/x.yml": "clé: 1\n", "/srv/b/gros": gros, "/srv/a/vide": ""})
    assert faux.fichiers["/srv/a/x.yml"].decode() == "clé: 1\n"
    assert faux.fichiers["/srv/a/vide"] == b""
    morceaux = sorted(f for f in faux.fichiers if f.startswith("/srv/b/gros.part"))
    assert len(morceaux) == 3 and b"".join(faux.fichiers[f] for f in morceaux).decode() == gros
    scripts = [s for _, s in faux.executions]
    assert any(s.startswith("mkdir -p /srv/a /srv/b") for s in scripts)
    assert scripts[-1].startswith("cat /srv/b/gros.part* >/srv/b/gros")

    assert hote.mesurer(h["hote_id"]) == {"cpu": 25.0, "ram": 25.0}
    copie = hote.creer("copie", Gabarit("p", "p", 1, 2, 80), "evnet", {}, h["hote_id"])
    assert faux.clones[-1] == h["hote_id"].split("/")[1]  # la VM, pas le gabarit
    hote.redimensionner(copie["hote_id"], Gabarit("p", "p", 2, 4, 90))
    vm = faux.vms[int(copie["hote_id"].split("/")[1])]
    assert str(vm["config"]["cores"]) == "2" and vm["status"] == "running"
    faux.fichiers["/proc/meminfo"] = b"MemTotal: 2000 kB\nMemFree: 100 kB\nMemAvailable: 1200 kB\n"
    assert hote.mesurer(h["hote_id"]) == {"cpu": 25.0, "ram": pytest.approx(40)}  # cache exclu
    faux.tronquee = 1
    with pytest.raises(erreurs.AppError):  # jamais un export amputé pris pour entier
        hote.executer(h["hote_id"], "cat gros")
    faux.tronquee = 0
    hote.supprimer(h["hote_id"])
    assert int(h["hote_id"].split("/")[1]) not in faux.vms


def test_proxmox_volume_est_un_disque_de_vm() -> None:
    from synelia_fournisseurs.proxmox import VolumeProxmox
    from synelia_fournisseurs.vm import PiloteVolume

    vms, faux = _proxmox()
    vm = vms.creer(v.SpecVm("web", "9000", GABARIT)).id
    autre = vms.creer(v.SpecVm("db", "9000", GABARIT)).id
    vol = VolumeProxmox(vms.cfg, vms._http)
    assert isinstance(vol, PiloteVolume)

    neuf = vol.creer_volume(nom="data", taille_go=20)["id"]
    assert vol.statut_volume(neuf) == "available"
    volid = vol.attacher(neuf, vm)  # le disque naît à l'attachement
    conf = faux.vms[int(vm.split("/")[1])]["config"]
    assert volid.startswith("local-lvm:vm-") and conf["scsi1"].startswith(volid)
    assert vol.statut_volume(volid) == "in-use"

    vol.etendre(volid, 30)
    vol.detacher(volid, vm)
    assert vol.statut_volume(volid) == "available" and "scsi1" not in conf
    with pytest.raises(erreurs.AppError) as e:
        vol.attacher(volid, autre)  # pas de déplacement vers une autre VM
    assert e.value.statut == 422
    assert vol.attacher(volid, vm) == volid and vol.statut_volume(volid) == "in-use"
    vol.detacher(volid, vm)
    vol.supprimer(volid)
    assert not any(str(x).startswith(volid) for x in conf.values())


def test_proxmox_cartes_reseau_et_instantane_avec_memoire() -> None:
    pve, faux = _proxmox()
    vm = pve.creer(v.SpecVm("w", "9000", GABARIT, reseau_id="vnet1")).id
    vmid = int(vm.split("/")[1])
    # `net1` porte l'IP publique : ni touchée, ni comptée.
    faux.vms[vmid]["config"].update(net1="virtio,bridge=vmbr1", ipconfig1="ip=1.2.3.4/28")
    pve.cartes_reseau(vm, 3)
    conf = faux.vms[vmid]["config"]
    assert conf["net2"] == conf["net3"] == "virtio,bridge=vnet1,firewall=1"
    assert conf["ipconfig2"] == "ip=dhcp" and "net4" not in conf
    assert any(a[1].endswith("/status/reboot") for a in faux.appels)  # cloud-init relit alors
    assert pve.statut(vm) == v.StatutVm.en_marche  # attend le rallumage, pas la seule extinction
    pve.cartes_reseau(vm, 1)
    retrait = [c for m_, ch, c in faux.appels if ch.endswith("/config") and "delete" in c]
    assert retrait == [{"delete": "net2,ipconfig2,net3,ipconfig3"}]
    assert sum(a[1].endswith("/status/reboot") for a in faux.appels) == 2

    ref = pve.instantane(vm, "chaud", memoire=True)
    assert pve.details_instantane(vm, ref) == (5.0, True)


def test_proxmox_ne_redemarre_pas_un_invite_qui_demarre_encore(monkeypatch) -> None:
    """Relevé au labo : la demande d'extinction reçue pendant le démarrage est perdue."""
    monkeypatch.setattr("synelia_fournisseurs.proxmox.time.sleep", lambda _s: None)
    pve, faux = _proxmox()
    vm = pve.creer(v.SpecVm("w", "9000", GABARIT)).id
    for action in ("redemarrage", "arret"):
        faux.vms[int(vm.split("/")[1])].update(uptime=5, muet=2)
        faux.appels.clear()
        pve.action(vm, action)
        chemins = [a[1] for a in faux.appels]
        ordre = next(i for i, ch in enumerate(chemins) if ch.endswith(("/reboot", "/shutdown")))
        assert sum(ch.endswith("get-interfaces") for ch in chemins[:ordre]) == 3


def test_openstack_cartes_reseau(monkeypatch) -> None:
    """Nova et Neutron réduits à ce que `cartes_reseau` appelle."""
    from types import SimpleNamespace as N

    from synelia_openstack.compute import ComputeOpenStack

    cartes = [N(port_id="b", net_id="n", fixed_ips=[{"ip_address": "10.0.0.9"}])]
    groupes = {"b": ["sg-web"]}
    porte_ip: set[str] = set()

    def creer(serveur, net_id):
        pid = f"a{len(cartes)}"
        groupes[pid] = ["default"]
        cartes.insert(0, N(port_id=pid, net_id=net_id, fixed_ips=[]))  # Nova trie à sa façon

    def retirer(port_id, server):
        cartes[:] = [c for c in cartes if c.port_id != port_id]

    port = lambda i: N(id=i, security_group_ids=groupes[i])  # noqa: E731
    c = N(
        compute=N(
            server_interfaces=lambda s: list(cartes),
            create_server_interface=creer,
            delete_server_interface=retirer,
        ),
        network=N(
            get_port=port,
            ports=lambda device_id: [port(x.port_id) for x in cartes],
            update_port=lambda i, security_group_ids: groupes.update({i: security_group_ids}),
            ips=lambda port_id: [1] if port_id in porte_ip else [],
        ),
    )
    nova = ComputeOpenStack()
    monkeypatch.setattr(nova, "_c", lambda: c)
    monkeypatch.setattr(nova, "ip_privee_serveur", lambda s: "10.0.0.9")
    nova.cartes_reseau("s", 3)
    assert len(cartes) == 3 and set(map(tuple, groupes.values())) == {("sg-web",)}
    porte_ip.add("a1")
    with pytest.raises(erreurs.AppError) as e:
        nova.cartes_reseau("s", 1)
    assert e.value.statut == 409 and len(cartes) == 3
    nova.cartes_reseau("s", 2)
    assert {x.port_id for x in cartes} == {"b", "a1"}


def test_openstack_ip_publique_sans_port_echoue(monkeypatch) -> None:
    from synelia_fournisseurs.openstack import ReseauOpenStack

    pil = ReseauOpenStack()
    monkeypatch.setattr(pil._id, "associer_ip_flottante", lambda ip, vm: None)
    with pytest.raises(erreurs.AppError) as e:
        pil.associer_ip("fip", "srv")
    assert e.value.statut == 424


def test_pannes_simulees_au_nom_de_la_machine() -> None:
    p = VmSimulee()
    spec = v.SpecVm("panne-creation-01", "ubuntu-24.04", GABARIT)
    with pytest.raises(erreurs.AppError):
        p.creer(spec)
    assert p.statut(p.creer(spec).id) == v.StatutVm.en_marche  # la reprise aboutit

    vm = p.creer(v.SpecVm("panne-amont-01", "ubuntu-24.04", GABARIT)).id
    for appel in (p.console, p.journaux, lambda i: p.action(i, "arret")):
        with pytest.raises(erreurs.AppError) as e:
            appel(vm)
        assert e.value.statut == 424 and e.value.integration == "hyperviseur"
    p.supprimer(vm)  # la suppression reste possible : rien ne traîne après un test
