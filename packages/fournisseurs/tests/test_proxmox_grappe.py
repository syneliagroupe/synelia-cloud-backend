"""Le pilote Proxmox sur trois nœuds : réseau EVPN, placement, gabarits, panne d'un nœud.

Le faux PVE de `test_conformite_vm` y gagne ce qu'une grappe a de plus, avec les réponses de la
9.3.1 : une VM n'existe que sur son nœud, un nœud éteint répond 595, la haute disponibilité agit
après la fin de la tâche.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from synelia_fournisseurs import proxmox as px
from synelia_fournisseurs import vm as v
from synelia_fournisseurs.espace import SpecEspace
from synelia_fournisseurs.kubernetes import PoolSpec, SpecCluster
from synelia_kernel import erreurs
from synelia_kernel.marque import marquer
from test_conformite_vm import GABARIT, FauxPve

NOEUDS = ("pve1", "pve2", "pve3")
Go = 2**30


class FauxGrappe(FauxPve):
    def __init__(self, stockage: str = "ceph") -> None:
        super().__init__()
        self.stockage = stockage  # ceph, zfs, lvm
        self.ou = {9000: "pve1"}  # vmid → nœud
        self.pool_de: dict[int, str] = {}
        self.eteints: set[str] = set()
        self.zones: dict[str, dict] = {
            "synelia": {
                "type": "evpn",
                "controller": "evpn",
                "exitnodes": ",".join(NOEUDS),
                "vrf-vxlan": 10000,
                "mtu": 1450,
                "ipam": "pve",
            }
        }
        self.reseaux: dict[str, dict] = {}
        self.ha: dict[int, str] = {}
        self.souhaits: dict[int, str] = {}
        self.regles_ha: list[dict] = []
        self.replication: dict[str, dict] = {}
        self.copie_en_cours = 0
        self.restes: dict[str, list[int]] = {}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        corps = {k: x[0] for k, x in parse_qs(req.content.decode()).items()}
        p = req.url.path.removeprefix("/api2/json").strip("/").split("/")
        if req.url.host in self.eteints:
            raise httpx.ConnectTimeout("muet", request=req)
        dit = getattr(self, f"_{p[0]}", lambda *_: None)(req, p, corps)
        if dit is not None:
            self.appels.append((req.method, "/" + "/".join(p), corps))
            return dit
        avant = set(self.vms)
        r = super().__call__(req)
        for vmid in set(self.vms) - avant:
            self.ou[vmid] = p[1]
            if corps.get("pool"):
                self.pool_de[vmid] = corps["pool"]
        for vmid in avant - set(self.vms):
            self.ou.pop(vmid)
            assert vmid not in self.ha
        if p[0] == "nodes" and r.status_code == 200 and "UPID" in r.text:
            return ok(f"UPID:{p[1]}:0000:1:t::root@pam:")
        return r

    def _nodes(self, req, p, corps):
        noeud = p[1]
        if noeud in self.eteints:
            return httpx.Response(595, json={"message": "Connection timed out"})
        if p[2] == "tasks" and len(p) > 3:
            assert p[3].split("%3A")[0].split(":")[1] == noeud, "tâche demandée au mauvais nœud"
        if p[2] == "storage" and p[4:] == ["content"] and "vmid" not in req.url.params:
            return ok([{"vmid": i} for i in self.restes.get(noeud, [])])
        if p[2:] == ["replication"]:
            return ok([j for j in self.replication.values() if self.ou[j["guest"]] == noeud])
        if p[2:] == ["qemu"] and req.method == "GET":
            return ok(
                [
                    {
                        "vmid": i,
                        "name": x["name"],
                        "template": x.get("template", 0),
                        "status": x.get("status", "stopped"),
                        "maxmem": int(x.get("config", {}).get("memory", 1024)) * 2**20,
                        "tags": x.get("config", {}).get("tags", ""),
                    }
                    for i, x in self.vms.items()
                    if self.ou[i] == noeud
                ]
            )
        if p[2] != "qemu" or len(p) < 4:
            return None
        vmid = int(p[3])
        if self.ou.get(vmid) != noeud:
            m = f"Configuration file 'nodes/{noeud}/qemu-server/{vmid}.conf' does not exist"
            return httpx.Response(500, json={"message": m})
        vm = self.vms[vmid]
        if p[4:] == ["migrate"]:
            assert corps["target"] not in self.eteints
            assert ("online" in corps) == (vm["status"] == "running")
            if vmid in self.ha and self.copie_en_cours:
                self.copie_en_cours -= 1  # l'échec ne se voit que dans la tâche de l'autre nœud
            elif vmid in self.ha:
                self.souhaits[vmid] = f"vers:{corps['target']}"
            else:
                self.ou[vmid] = corps["target"]
            return ok(f"UPID:{noeud}:0000:1:qmigrate::root@pam:")
        if p[4:] == ["status", "current"] and vmid in self.ha:
            etat = vm["status"]
            if vm.pop("rallumage", False):
                vm["status"] = "running"
            if souhait := self.souhaits.pop(vmid, None):  # fait après la fin de la tâche
                if souhait.startswith("vers:"):
                    self.ou[vmid] = souhait[5:]
                    vm["verrou"] = True  # l'ancien nœud se range encore
                else:
                    vm["status"] = souhait
            etat = {"status": etat, "uptime": 999, "ha": {"managed": 1, "state": "started"}}
            if "verrou" in vm and self.ou[vmid] == noeud:
                del vm["verrou"]
                etat["lock"] = "migrate"
            return ok(etat)
        assert "verrou" not in vm, "VM is locked (migrate)"
        if p[4:5] == ["status"] and vmid in self.ha and p[5] in ("start", "stop", "shutdown"):
            self.souhaits[vmid] = "running" if p[5] == "start" else "stopped"
            return ok(f"UPID:{noeud}:0000:1:ha{p[5]}::root@pam:")
        return None

    def _cluster(self, req, p, corps):
        if p[1] == "resources":
            return ok(self._ressources(req.url.params["type"]))
        if p[1] == "replication":
            if req.method == "POST":
                self.replication[corps["id"]] = {**corps, "guest": int(corps["id"].split("-")[0])}
            elif req.method == "DELETE":
                del self.replication[p[2]]
            return ok(list(self.replication.values()))
        if p[1:3] == ["ha", "resources"]:
            if req.method == "POST":
                vmid = int(corps["sid"].removeprefix("vm:"))
                assert self.vms[vmid]["status"] == "running"
                self.ha[vmid] = corps["state"]
            elif req.method == "DELETE":
                del self.ha[int(p[3].removeprefix("vm:"))]
            return ok([{"sid": f"vm:{i}"} for i in self.ha])
        if p[1:3] == ["ha", "rules"]:
            self.regles_ha.append(corps)
            return ok()
        if p[1] == "sdn" and len(p) > 2:
            return self._sdn(req.method, p[2:], corps)
        return None

    def _ressources(self, genre: str) -> list[dict]:
        if genre == "node":
            return [
                {"node": n, "status": "offline"}
                if n in self.eteints
                else {"node": n, "status": "online", "maxmem": 64 * Go, "maxcpu": 16}
                for n in NOEUDS
            ]
        if genre == "storage":
            plugin = {"ceph": "rbd", "zfs": "zfspool", "lvm": "lvmthin"}[self.stockage]
            partage = int(self.stockage == "ceph")
            return [
                {
                    "storage": "local-lvm",
                    "node": n,
                    "plugintype": plugin,
                    "shared": partage,
                    "maxdisk": 3 * 2**40,
                }
                for n in NOEUDS
            ]
        return [  # le nom et l'état d'une VM d'un nœud éteint manquent
            {
                "vmid": i,
                "node": self.ou[i],
                "type": "qemu",
                "tags": x.get("config", {}).get("tags", ""),
                **({"pool": self.pool_de[i]} if i in self.pool_de else {}),
            }
            for i, x in self.vms.items()
        ]

    def _sdn(self, methode, p, corps):
        def refus(champ, m):
            return httpx.Response(
                400, json={"message": "Parameter verification failed.", "errors": {champ: m}}
            )

        if p[0] == "zones":
            if methode == "POST":
                if any(z.get("vrf-vxlan") == int(corps["vrf-vxlan"]) for z in self.zones.values()):
                    m = f"vrf-vxlan {corps['vrf-vxlan']} is already declared in x"
                    return httpx.Response(500, json={"message": m})
                self.zones[corps["zone"]] = {**corps, "vrf-vxlan": int(corps["vrf-vxlan"])}
            elif len(p) == 2 and p[1] not in self.zones:
                return httpx.Response(500, json={"message": f"sdn '{p[1]}' does not exist"})
            elif methode == "DELETE":
                assert not any(x["zone"] == p[1] for x in self.reseaux.values())
                del self.zones[p[1]]
            elif len(p) == 2:
                return ok({"zone": p[1], **self.zones[p[1]]})
            return ok([{"zone": z, **x} for z, x in self.zones.items()])
        if len(p) == 1:
            if methode == "POST":
                if any(x["tag"] == corps["tag"] for x in self.reseaux.values()):
                    return refus("tag", f"vxlan tag {corps['tag']} already exist in vnet x")
                self.reseaux[corps["vnet"]] = {**corps, "sous": []}
            return ok([{k: x for k, x in r.items() if k != "sous"} for r in self.reseaux.values()])
        if p[1] not in self.reseaux:
            return refus("vnet", f"could not find vnet '{p[1]}'")
        r = self.reseaux[p[1]]
        if len(p) == 2:
            if methode == "DELETE":
                assert not r["sous"]
                del self.reseaux[p[1]]
            return ok()
        if methode == "POST":
            assert "dhcp-range" not in corps  # EVPN n'a pas de DHCP
            r["sous"].append(
                {
                    "subnet": f"{r['zone']}-{corps['subnet'].replace('/', '-')}",
                    "cidr": corps["subnet"],
                    "gateway": corps["gateway"],
                    "snat": corps.get("snat"),
                }
            )
        elif methode == "DELETE":
            r["sous"] = [s for s in r["sous"] if s["subnet"] != p[3]]
        return ok(r["sous"])


def ok(data=None) -> httpx.Response:
    return httpx.Response(200, json={"data": data})


@pytest.fixture(autouse=True)
def _oublier(monkeypatch):
    px._POSITIONS.clear()
    px._ENTREES.clear()
    horloge = itertools.count(0)  # chaque lecture avance d'une seconde : une attente finit
    monkeypatch.setattr(
        px, "time", SimpleNamespace(sleep=lambda _s: None, monotonic=lambda: next(horloge))
    )


def _grappe(stockage: str = "ceph", url: str = "https://pve1:8006", pool: str | None = None):
    faux = FauxGrappe(stockage)
    cfg = px.ConfigProxmox(url, "root@pam!t", "s", "pve1", gabarits=(GABARIT,), pool=pool)
    base = url.split(",")[0] + "/api2/json"
    client = httpx.Client(base_url=base, transport=httpx.MockTransport(faux))
    return cfg, client, faux


def _espace(cfg, client, code="prod", cidr="10.20.0.0/24") -> dict[str, str]:
    return px.EspaceProxmox(cfg, client).creer(SpecEspace(code, "o", "ABJ", cidr, 8, 16, 1.0))


def _spec(nom: str, reseau: str | None, **etiquettes: str) -> v.SpecVm:
    return v.SpecVm(nom, "9000", GABARIT, reseau_id=reseau, etiquettes=etiquettes)


def test_chaque_espace_a_sa_zone_et_rend_tout() -> None:
    cfg, client, faux = _grappe()
    a, b = _espace(cfg, client), _espace(cfg, client, "autre", "10.21.0.0/24")
    assert len({"synelia", a["proxmox_zone"], b["proxmox_zone"]}) == 3
    za = faux.zones[a["proxmox_zone"]]
    assert za["controller"] == "evpn" and za["exitnodes-primary"] in NOEUDS and za["mtu"] == "1450"
    # Zones et VNets ne partagent aucun numéro VXLAN : Proxmox ne le vérifie pas entre les deux.
    numeros = [z["vrf-vxlan"] for z in faux.zones.values()]
    numeros += [int(r["tag"]) for r in faux.reseaux.values()]
    assert len(set(numeros)) == len(numeros)
    # Deux plages qui se recouvrent se gêneraient à la sortie vers Internet.
    with pytest.raises(erreurs.AppError) as exc:
        _espace(cfg, client, "tiers", "10.20.0.128/25")
    assert exc.value.statut == 422 and not any("tiers" in p for p in faux.pools)
    esp = px.EspaceProxmox(cfg, client)
    res = px.ReseauProxmox(cfg, client)
    plus = res.creer_reseau(a, "back", "10.22.0.0/24")["reseau_id"]
    assert faux.reseaux[plus]["zone"] == a["proxmox_zone"]
    assert faux.reseaux[plus]["sous"][0]["snat"] is None
    esp.supprimer(a)  # emporte le réseau de plus, sans quoi la zone resterait
    esp.supprimer(a)
    esp.supprimer(b)
    assert not faux.reseaux and set(faux.zones) == {"synelia"} and not faux.pools


def test_deux_clients_avec_le_meme_code() -> None:
    cfg, client, faux = _grappe()
    esp = px.EspaceProxmox(cfg, client)
    a, b = (
        esp.creer(SpecEspace("prod", org, "ABJ", cidr, 8, 16, 1.0, id=org))
        for org, cidr in (("o1", "10.20.0.0/24"), ("o2", "10.21.0.0/24"))
    )
    assert not set(a.values()) & set(b.values())
    esp.supprimer(a)
    assert set(faux.pools) == {b["proxmox_pool"]} and set(faux.reseaux) == {b["reseau_id"]}


def test_vms_reparties_avec_adresse_fixe() -> None:
    cfg, client, faux = _grappe()
    reseau = _espace(cfg, client)["reseau_id"]
    pil = px.VmProxmox(cfg, client)
    vms = [pil.creer(_spec(f"web{i}", reseau)) for i in range(3)]
    assert {x.id.partition("/")[0] for x in vms} == set(NOEUDS)
    adresses = set()
    for x in vms:
        vmid = int(x.id.partition("/")[2])
        conf = faux.vms[vmid]["config"]
        m = re.fullmatch(r"ip=(10\.20\.0\.\d+)/24,gw=10\.20\.0\.1", conf["ipconfig0"])
        assert m and f"ip-{m[1]}" in conf["tags"] and conf["net0"].endswith(",mtu=1")
        adresses.add(m[1])
        assert vmid in faux.ha and faux.ou[vmid] == x.id.partition("/")[0]
    assert len(adresses) == 3


def test_adresse_prise_au_meme_moment_ou_reseau_plein() -> None:
    cfg, client, faux = _grappe()
    reseau = _espace(cfg, client, cidr="10.20.0.0/29")["reseau_id"]  # quatre adresses de VM
    pil = px.VmProxmox(cfg, client)
    prises = [pil.creer(_spec(f"v{i}", reseau)) for i in range(4)]
    with pytest.raises(erreurs.AppError) as exc:
        pil.creer(_spec("trop", reseau))
    assert exc.value.code == "reseau_plein" and len(faux.vms) == 5  # rien ne reste
    pil.supprimer(prises[0].id)
    pil.creer(_spec("place", reseau))
    # Une autre création écrit la même adresse entre notre lecture et la sienne.
    pil.supprimer(prises[1].id)
    vus = []
    lire = pil._adresses

    def en_course(sauf: str) -> set[str]:
        vus.append(sauf)
        conf = faux.vms[int(sauf)].get("config", {})
        volee = {e[3:] for e in conf.get("tags", "").split(";") if len(vus) == 2 and e[:3] == "ip-"}
        return lire(sauf) | volee

    pil._adresses = en_course
    faux.vms.pop(int(prises[2].id.partition("/")[2]))
    x = pil.creer(_spec("course", reseau))
    conf = faux.vms[int(x.id.partition("/")[2])]["config"]
    assert len(vus) == 4 and conf["tags"].count("ip-") == 1


def test_vm_demenagee_se_retrouve_et_panne_n_est_pas_absence() -> None:
    cfg, client, faux = _grappe(pool="espace-prod")
    pil = px.VmProxmox(cfg, client)
    x = pil.creer(_spec("web", None))
    vmid = int(x.id.partition("/")[2])
    ne = faux.ou[vmid]
    # Le nœud tombe : la VM est injoignable, jamais « absente » (le portail l'effacerait).
    faux.eteints = {ne}
    px._ENTREES[cfg.url] = "https://autre/api2/json"
    client.base_url = "https://autre/api2/json"
    with pytest.raises(erreurs.AppError) as exc:
        pil.statut(x.id)
    assert exc.value.statut == 424
    # La haute disponibilité la relance ailleurs ; l'identifiant enregistré ne change pas.
    ailleurs = next(n for n in NOEUDS if n != ne)
    faux.ou[vmid] = ailleurs
    assert pil.statut(x.id) == v.StatutVm.en_marche
    pil.action(x.id, "arret")
    assert faux.vms[vmid]["status"] == "stopped"
    faux.eteints = set()  # elle revient, sans la VM
    px._POSITIONS.clear()
    assert pil.statut(x.id) == v.StatutVm.arretee
    # Un VMID repris par un autre Espace n'est pas la VM cherchée.
    faux.pool_de[vmid] = "espace-autre"
    px._POSITIONS.clear()
    assert pil.statut(x.id) == v.StatutVm.absente
    faux.pool_de[vmid] = "espace-prod"
    pil.supprimer(x.id)
    assert vmid not in faux.vms and pil.statut(x.id) == v.StatutVm.absente


def test_api_par_un_autre_noeud() -> None:
    url = "https://pve1:8006,https://pve2:8006/, https://pve3:8006/api2/json"
    cfg, client, faux = _grappe(url=url)
    faux.vms[9001] = {"name": "debian-13", "template": 1, "config": {"tags": "copie-de-9000"}}
    faux.ou[9001] = "pve3"
    faux.eteints = {"pve1", "pve2"}
    assert px.VmProxmox(cfg, client).images()[0].id == "9000"
    assert client.base_url.host == "pve3" and "pve3" in px._ENTREES[url]
    faux.eteints = set(NOEUDS)
    with pytest.raises(erreurs.AppError) as exc:
        px.VmProxmox(cfg, client).images()
    assert exc.value.statut == 424


def test_gabarit_copie_par_noeud_ou_vm_deplacee_avant_allumage() -> None:
    cfg, client, faux = _grappe("zfs")
    faux.vms[9001] = {"name": "ubuntu-2404", "template": 1, "config": {"tags": "copie-de-9000"}}
    faux.ou[9001] = "pve2"
    pil = px.VmProxmox(cfg, client)
    assert [i.id for i in pil.images()] == ["9000"] and pil._modele_linux() == "9000"
    for _ in range(3):
        pil.creer(_spec("web", None))
    assert sorted(faux.clones) == ["9000", "9000", "9001"]
    migrees = [c for m, c, _ in faux.appels if c.endswith("/migrate")]
    assert len(migrees) == 1 and migrees[0].startswith("/nodes/pve1/")  # vers pve3, sans copie
    assert sorted(faux.ou[i] for i in faux.vms if i < 9000) == list(NOEUDS)
    faux.eteints = {"pve1"}
    client.base_url = "https://autre/api2/json"
    pil.creer(_spec("web", None))
    assert faux.clones[-1] == "9001"


def test_vider_un_essai_ne_touche_que_lui(monkeypatch) -> None:
    cfg, client, faux = _grappe("zfs")
    cfg = replace(cfg, stockage_sauvegarde="pbs")
    esp, pil = px.EspaceProxmox(cfg, client), px.VmProxmox(cfg, client)
    client_final = _espace(cfg, client, "prod", "10.20.0.0/24")
    essai = _espace(cfg, client, "essai-ab12cd34", "10.99.0.0/24")
    garde = pil.creer(_spec("web", client_final["reseau_id"]))
    dans_l_essai = px.VmProxmox(replace(cfg, pool=essai["proxmox_pool"]), client)
    dans_l_essai.creer(_spec("a", essai["reseau_id"]))
    dans_l_essai.creer(_spec("b", essai["reseau_id"]))
    avant, archives = faux._nodes, {"pbs:essai": "essai-ab12cd34 a", "pbs:prod": "prod web"}

    def _nodes(req, p, corps):
        if p[2:5] == ["storage", "pbs", "content"]:
            if req.method == "DELETE":
                del archives[p[5].replace("%3A", ":")]
                return ok(f"UPID:{p[1]}:0000:1:t::root@pam:")
            return ok([{"volid": k, "notes": n} for k, n in archives.items()])
        return avant(req, p, corps)

    monkeypatch.setattr(faux, "_nodes", _nodes)
    for code in ("", "prod"):
        with pytest.raises(ValueError):
            esp.vider(code)
    esp.vider("essai-ab12cd34")
    esp.vider("essai-ab12cd34")  # rejouable
    assert set(faux.vms) == {9000, int(garde.id.partition("/")[2])}
    assert set(faux.reseaux) == {client_final["reseau_id"]} and len(faux.zones) == 2
    assert archives == {"pbs:prod": "prod web"}


def test_modele_et_copies_de_chaque_noeud(monkeypatch) -> None:
    monkeypatch.setattr(px.time, "sleep", lambda _: None)
    cfg, client, faux = _grappe("zfs")
    socle = px.SocleProxmox(cfg, client)
    assert socle.noeuds_sans_modele("9000") == ["pve2", "pve3"]
    faux.vms[9001] = {"name": "ubuntu-2404", "template": 1, "config": {"tags": "copie-de-9000"}}
    faux.ou[9001] = "pve2"
    assert socle.noeuds_sans_modele("9000") == ["pve3"]
    x = px.VmProxmox(cfg, client).creer(_spec("web", None))
    un, deux = faux.replication.values()
    un["last_sync"], deux["error"] = 1, "no route to host"
    with pytest.raises(erreurs.AppError, match="no route to host"):
        socle.attendre_copies(x.id, delai_s=-1)
    deux["last_sync"] = 1
    assert un["target"] in (dit := socle.attendre_copies(x.id)) and deux["target"] in dit
    cfg, client, _ = _grappe("lvm")
    with pytest.raises(erreurs.AppError) as exc:
        px.SocleProxmox(cfg, client).attendre_copies(x.id)
    assert exc.value.statut == 422


def test_numero_dont_un_noeud_garde_les_disques_n_est_pas_repris() -> None:
    cfg, client, faux = _grappe("zfs")
    pil = px.VmProxmox(cfg, client)
    premier = pil._vmid_libre()
    faux.restes = {"pve2": [premier + 1], "pve3": [premier + 2]}
    assert pil._vmid_libre() == premier + 3


@pytest.mark.parametrize("stockage", ["ceph", "zfs", "lvm"])
def test_protection_selon_le_stockage(stockage: str) -> None:
    cfg, client, faux = _grappe(stockage)
    pil = px.VmProxmox(cfg, client)
    x = pil.creer(_spec("web", None))
    vmid = int(x.id.partition("/")[2])
    assert (vmid in faux.ha) == (stockage != "lvm")
    cibles = {j["target"] for j in faux.replication.values()}
    assert cibles == (set(NOEUDS) - {faux.ou[vmid]} if stockage == "zfs" else set())
    depart = faux.ou[vmid]
    faux.copie_en_cours = 2 if stockage == "zfs" else 0
    assert pil.migrer(x.id) == faux.ou[vmid] != depart
    assert not faux.copie_en_cours
    params = next(c for _, ch, c in reversed(faux.appels) if ch.endswith("/migrate"))
    assert ("with-local-disks" in params) == (stockage != "ceph")
    if stockage == "zfs":
        s = pil.instantane(x.id, "avant")
        with pytest.raises(erreurs.AppError) as exc:
            pil.essayer_copie(x.id, s)
        assert exc.value.statut == 422
    pil.supprimer(x.id)
    assert not faux.ha and not faux.replication


def test_cartes_et_ip_publique_sans_dhcp() -> None:
    cfg, client, faux = _grappe()
    cfg = replace(cfg, pont_public="vmbr1")
    reseau = _espace(cfg, client)["reseau_id"]
    pil, res = px.VmProxmox(cfg, client), px.ReseauProxmox(cfg, client)
    x = pil.creer(_spec("web", reseau))
    conf = faux.vms[int(x.id.partition("/")[2])]["config"]
    prive = conf["ipconfig0"]
    res.associer_ip("203.0.113.5/24@203.0.113.1", x.id)
    assert conf["ipconfig0"] == prive.partition(",gw")[0]  # une seule route par défaut
    assert conf["ipconfig1"] == "ip=203.0.113.5/24,gw=203.0.113.1"
    pil.cartes_reseau(x.id, 3)
    plus = [conf[f"ipconfig{i}"] for i in (2, 3)]
    assert all(re.fullmatch(r"ip=10\.20\.0\.\d+/24", a) for a in plus)
    assert len({prive.split("/")[0], *(a.split("/")[0] for a in plus)}) == 3
    assert conf["tags"].count("ip-10.20.0.") == 3
    faux.vms[int(x.id.partition("/")[2])]["status"] = "stopped"
    pil.cartes_reseau(x.id, 1)
    assert conf["tags"].count("ip-") == 1
    res.dissocier_ip("203.0.113.5/24@203.0.113.1", x.id)
    assert conf["ipconfig0"] == prive and "net1" not in conf


def test_k3s_trois_serveurs_sur_trois_noeuds() -> None:
    cfg, client, faux = _grappe()
    reseau = _espace(cfg, client)["reseau_id"]
    k8s = px.K8sProxmox(cfg, client)
    spec = SpecCluster(
        nom="prod",
        version="1.33.0",
        maitres=3,
        pools=(PoolSpec("web", 2, 2, 4, 40),),
        reseau_id=reseau,
        cidr="10.20.0.0/24",
        etiquettes={},
        cles_ssh_publiques=(),
    )
    cid = k8s.creer(spec)["id"]
    serveurs = [int(i.partition("/")[2]) for i in cid.split(";")]
    assert {faux.ou[i] for i in serveurs} == set(NOEUDS)
    assert faux.regles_ha[0]["affinity"] == "negative"
    assert faux.regles_ha[0]["resources"] == ",".join(f"vm:{i}" for i in serveurs)
    assert k8s.statut(cid) == "CREATE_COMPLETE" and len(k8s._inventaire(cid)[1]) == 2
    # Un serveur déménagé reste le même ; un nœud éteint n'efface personne de l'inventaire.
    faux.ou[serveurs[1]] = faux.ou[serveurs[0]]
    assert k8s.statut(cid) == "CREATE_COMPLETE"
    faux.eteints = {faux.ou[serveurs[2]]}
    client.base_url = "https://autre/api2/json"
    maitres, workers = k8s._inventaire(cid)
    assert (len(maitres), len(workers)) == (3, 2) and k8s.statut(cid) == "UPDATE_FAILED"
    faux.eteints = set()
    k8s.supprimer(cid)
    assert set(faux.vms) == {9000}


def test_volumes_et_marques_ou_que_soit_la_vm() -> None:
    cfg, client, faux = _grappe()
    pil, vol = px.VmProxmox(cfg, client), px.VolumeProxmox(cfg, client)
    vms = []
    with marquer("t1/1"):
        vms = [pil.creer(_spec(f"w{i}", None)) for i in range(3)]
    for x in vms:
        volid = vol.attacher("attente:10", x.id)
        assert vol.statut_volume(volid) == "in-use"
        vol.detacher(volid, x.id)
        faux.ou[int(x.id.partition("/")[2])] = "pve2"
        assert vol.attacher(volid, x.id) == volid
    pil.supprimer_marquees("t1")
    assert set(faux.vms) == {9000}


@pytest.mark.parametrize(("stockage", "to"), [("ceph", 3), ("zfs", 3), ("lvm", 9)])
def test_capacite_et_diagnostic(stockage: str, to: int) -> None:
    cfg, client, faux = _grappe(stockage)
    socle = px.SocleProxmox(cfg, client)
    assert socle.capacite() == {"noeuds": 3, "vcpu": 48, "ram_go": 192, "stockage_to": to}
    dit = socle.diagnostic()
    assert "3 nœud(s) sur 3" in dit and ("Stockage local" in dit) == (stockage == "lvm")
    # Zone « simple » : les réseaux ne traversent pas les nœuds, tout reste sur le premier.
    faux.zones["synelia"] = {"type": "simple"}
    socle = px.SocleProxmox(cfg, client)
    assert socle.capacite()["noeuds"] == 1 and "ne les traverse pas" in socle.diagnostic()
    with pytest.raises(erreurs.AppError) as exc:
        px.VmProxmox(cfg, client).migrer("pve1/9000")
    assert exc.value.statut == 422


def test_incidents_copies_en_retard_et_noeud_eteint() -> None:
    cfg, client, faux = _grappe("zfs")
    pil, socle = px.VmProxmox(cfg, client), px.SocleProxmox(cfg, client)
    px.time.time = lambda: 100_000
    vmid = int(pil.creer(_spec("web", None)).id.partition("/")[2])
    ici = faux.ou[vmid]
    a, b = faux.replication.values()
    a |= {"last_sync": 99_900}
    b |= {"last_sync": 99_900, "fail_count": 1, "error": "bruit"}  # se reprend seul
    assert socle.incidents() == {}
    b |= {"fail_count": 2, "error": "ligne\ncannot open 'vmdata'"}
    [(cle, texte)] = socle.incidents().items()
    assert cle == f"copie:{ici}:{b['target']}"
    assert str(vmid) in texte and "cannot open" in texte
    b |= {"fail_count": 0, "last_sync": 100_000 - 16 * 60}  # l'ordonnanceur est arrêté
    assert list(socle.incidents()) == [cle]
    b |= {"last_sync": 0, "next_sync": 100_100}  # VM neuve : la première copie est à venir
    assert socle.incidents() == {}
    b |= {"fail_count": 9}
    faux.eteints.add(b["target"])  # le nœud éteint est le sujet, pas ses copies
    assert list(px.SocleProxmox(cfg, client).incidents()) == [f"noeud:{b['target']}"]
