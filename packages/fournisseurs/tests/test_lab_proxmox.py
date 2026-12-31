"""Les pilotes Proxmox contre un **vrai** Proxmox VE. Ignoré sans `PVE_URL`.

Labo jetable et variables : `tools/lab/proxmox/` (README). Chaque test crée et supprime ses
propres ressources ; l'Espace, lui, est partagé par le module. ~10 min en tout.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Iterator

import httpx
import pytest
from synelia_fournisseurs import vm as v
from synelia_fournisseurs.espace import SpecEspace, SpecVpn
from synelia_fournisseurs.kubernetes import PoolSpec, SpecCluster
from synelia_fournisseurs.metriques import MetriquesProxmox, SpecMesure
from synelia_fournisseurs.proxmox import (
    ConfigProxmox,
    EspaceProxmox,
    HoteProxmox,
    K8sProxmox,
    LbProxmox,
    ReseauProxmox,
    VmProxmox,
    VolumeProxmox,
    VpnProxmox,
)
from synelia_fournisseurs.reseau import RegleFlux, SpecLb
from synelia_kernel import erreurs
from synelia_kernel.marque import marquer

pytestmark = pytest.mark.skipif(not os.getenv("PVE_URL"), reason="PVE_URL absent : pas de labo")

CIDR = "10.77.0.0/24"
PETIT = v.Gabarit("petit", "petit", 1, 1, 10)
MOYEN = v.Gabarit("moyen", "moyen", 2, 2, 12)


@pytest.fixture(scope="module")
def cfg() -> Iterator[ConfigProxmox]:
    from dataclasses import replace

    e = os.environ
    base = ConfigProxmox(
        url=e["PVE_URL"],
        jeton_id=e["PVE_JETON_ID"],
        jeton_secret=e["PVE_JETON_SECRET"],
        noeud=e["PVE_NOEUD"],
        verifier_tls=False,
        stockage=e.get("PVE_STOCKAGE", "local-lvm"),
        pont=e.get("PVE_PONT", "vmbr0"),
        pont_public=e.get("PVE_PONT_PUBLIC"),
        stockage_sauvegarde=e.get("PVE_STOCKAGE_SAUVEGARDE"),
        modele_linux=e.get("PVE_MODELE_LINUX"),
        gabarits=(PETIT, MOYEN),
    )
    esp = EspaceProxmox(base)
    sec = esp.creer(SpecEspace(f"lab-{int(time.time())}", "org-lab", "ABJ", CIDR, 8, 16, 1.0))
    try:
        yield replace(base, pool=sec["proxmox_pool"], pont=sec["reseau_id"])
    finally:
        esp.supprimer(sec)
        esp.supprimer(sec)  # idempotent


@pytest.fixture(scope="module")
def vm(cfg: ConfigProxmox) -> Iterator[str]:
    """Une VM de l'Espace, agent invité joignable, partagée par les tests qui la modifient peu."""
    pil = VmProxmox(cfg)
    x = pil.creer(v.SpecVm("web 01", cfg.modele_linux or "", PETIT, reseau_id=cfg.pont))
    try:
        assert pil._attendre_ip(x.id).startswith("10.77.0.")
        yield x.id
    finally:
        pil.supprimer(x.id)


def _ping(ip: str) -> bool:
    return subprocess.run(["ping", "-c1", "-W2", ip], capture_output=True).returncode == 0  # noqa: S603, S607


def _http(ip: str, port: int, essais: int = 5) -> bool:
    for _ in range(essais):
        try:
            return httpx.get(f"http://{ip}:{port}/", timeout=3).status_code < 500
        except httpx.HTTPError:
            time.sleep(1)
    return False


def test_images_et_statut(cfg: ConfigProxmox, vm: str) -> None:
    pil = VmProxmox(cfg)
    assert cfg.modele_linux in {i.id for i in pil.images()}
    assert pil.statut(vm) == v.StatutVm.en_marche
    assert pil.statut(f"{cfg.noeud}/99999") == v.StatutVm.absente


def test_marque_retrouve_un_clone_abandonne(cfg: ConfigProxmox, vm: str) -> None:
    """Worker mort pendant le clone : la VM finit de naître sans lui, la marque la retrouve."""
    pil = VmProxmox(cfg)
    with marquer("essai-lab/1"):
        posee = pil.creer(v.SpecVm("marquee", cfg.modele_linux or "", PETIT, reseau_id=cfg.pont))
    vmid = int(pil._api("GET", "/cluster/nextid"))
    pil._api(  # lancé, jamais attendu
        "POST",
        f"/nodes/{cfg.noeud}/qemu/{cfg.modele_linux}/clone",
        newid=vmid,
        name="abandonnee",
        full=1,
        storage=cfg.stockage,
        pool=cfg.pool,
        description="synelia:travail:essai-lab/2",
    )
    pil.supprimer_marquees("essai-lab")
    assert pil.statut(posee.id) == v.StatutVm.absente
    assert pil.statut(f"{cfg.noeud}/{vmid}") == v.StatutVm.absente
    assert pil.statut(vm) == v.StatutVm.en_marche


def test_invite_taille_et_internet(cfg: ConfigProxmox, vm: str) -> None:
    pil = VmProxmox(cfg)
    sortie = pil.executer(vm, "cloud-init status --wait; nproc; df -BG --output=size / | tail -1")
    assert "status: done" in sortie and int(sortie.split()[-1].rstrip("G")) >= 9
    assert "200" in pil.executer(
        vm, "curl -sS -o /dev/null -w '%{http_code}' https://deb.debian.org/debian/"
    )
    with pytest.raises(erreurs.AppError):
        pil.executer(vm, "echo raté >&2; exit 3")


def test_fichiers_et_mesure(cfg: ConfigProxmox, vm: str) -> None:
    hote = HoteProxmox(cfg)
    gros = "é" * 60_000  # 120 Ko : trois envois à l'agent
    hote.ecrire(vm, {"/opt/lab/petit": "mot de passe : é'$x", "/opt/lab/gros": gros})
    assert hote.lire_fichier(vm, "/opt/lab/petit") == "mot de passe : é'$x"
    assert hote.executer(vm, "wc -c </opt/lab/gros").strip() == "120000"
    m = hote.mesurer(vm)
    assert m and 0 < m["ram"] <= 100


def test_arret_demarrage(cfg: ConfigProxmox, vm: str) -> None:
    pil = VmProxmox(cfg)
    pil.action(vm, "arret")
    assert pil.statut(vm) == v.StatutVm.arretee
    pil.action(vm, "demarrage")
    assert pil.statut(vm) == v.StatutVm.en_marche
    pil._attendre_ip(vm)
    pil.action(vm, "redemarrage")
    pil._attendre_ip(vm)


def test_instantane_restaure(cfg: ConfigProxmox, vm: str) -> None:
    pil = VmProxmox(cfg)
    pil.executer(vm, "echo avant >/root/t; sync")
    ref = pil.instantane(vm, "avant maj")
    assert pil.instantane_utilisable(vm, ref)
    pil.executer(vm, "echo apres >/root/t; sync")
    pil.restaurer(vm, ref)
    if pil.statut(vm) == v.StatutVm.arretee:
        pil.action(vm, "demarrage")
    assert pil.executer(vm, "cat /root/t").strip() == "avant"
    pil.supprimer_instantane(vm, ref)
    pil.supprimer_instantane(vm, ref)
    assert not pil.instantane_utilisable(vm, ref)


def test_instantane_avec_memoire(cfg: ConfigProxmox, vm: str) -> None:
    pil = VmProxmox(cfg)
    pil.executer(vm, "echo vive >/run/t")  # tmpfs : ne survit que si la mémoire est figée
    ref = pil.instantane(vm, "chaud", memoire=True)
    taille, memoire = pil.details_instantane(vm, ref)
    assert memoire and taille > 0
    pil.executer(vm, "rm /run/t")
    pil.restaurer(vm, ref)
    assert pil.statut(vm) == v.StatutVm.en_marche
    assert pil.executer(vm, "cat /run/t").strip() == "vive"
    pil.supprimer_instantane(vm, ref)
    froid = pil.instantane(vm, "froid")
    assert pil.details_instantane(vm, froid) == (0.0, False)
    pil.restaurer(vm, froid)
    assert pil.statut(vm) == v.StatutVm.en_marche  # rallumée après la restauration
    pil._attendre_ip(vm)
    pil.supprimer_instantane(vm, froid)


def test_cartes_reseau(cfg: ConfigProxmox, vm: str) -> None:
    pil, res = VmProxmox(cfg), ReseauProxmox(cfg)
    pil._attendre_ip(vm)
    compte = "cloud-init status --wait >/dev/null; ip -4 -o addr | grep -c 'inet 10.77.0.'"
    ip = res.reserver_ip({}, "203.0.113.21/24@203.0.113.1")
    pil.cartes_reseau(vm, 2)
    privee = pil._attendre_ip(vm)
    assert pil.executer(vm, compte).strip() == "2"
    res.associer_ip(ip["id"] or "", vm)
    pil._attendre_ip(vm)
    assert pil.executer(vm, compte).strip() == "2"
    assert "203.0.113.21" in pil.executer(vm, "ip -4 -o addr")
    assert pil.ip_privee(vm) == privee
    pil.cartes_reseau(vm, 1)
    pil._attendre_ip(vm)
    assert pil.executer(vm, compte).strip() == "1"
    assert "203.0.113.21" in pil.executer(vm, "ip -4 -o addr")  # l'IP publique est restée
    res.dissocier_ip(ip["id"] or "", vm)
    pil._attendre_ip(vm)


def test_sauvegarde_vzdump(cfg: ConfigProxmox, vm: str) -> None:
    pil = VmProxmox(cfg)
    pil.executer(vm, "echo archive >/root/t; sync")
    ref = pil.sauvegarder(vm, "nuit")
    assert ":" in ref and pil.instantane_utilisable(vm, ref)
    pil.executer(vm, "rm /root/t; sync")
    pil.restaurer(vm, ref)
    assert pil.executer(vm, "cat /root/t").strip() == "archive"
    pil.supprimer_instantane(vm, ref)
    assert not pil.instantane_utilisable(vm, ref)


@pytest.mark.parametrize("archive", [True, False])
def test_essayer_copie(cfg: ConfigProxmox, vm: str, archive: bool) -> None:
    """L'exercice de reprise : la copie démarre à côté, sans réseau, et rien n'en reste."""
    pil = VmProxmox(cfg)
    ref = pil.sauvegarder(vm, "exercice") if archive else pil.instantane(vm, "exercice")

    def vmids() -> set[int]:
        return {x["vmid"] for x in pil._api("GET", f"/nodes/{cfg.noeud}/qemu")}

    avant = vmids()
    vues: list[dict] = []
    origine = pil._attendre_agent

    def _observer(essai: str) -> None:
        vues.append(pil._api("GET", pil._qemu(essai) + "/config"))
        origine(essai)

    pil._attendre_agent = _observer  # type: ignore[method-assign]
    try:
        with marquer("lab-essai/1"):
            assert pil.essayer_copie(vm, ref) is True
        assert not [k for k in vues[0] if k.startswith("net")]
        assert "lab-essai/1" in vues[0]["description"]
        assert vmids() == avant and pil.statut(vm) == v.StatutVm.en_marche
    finally:
        pil.supprimer_instantane(vm, ref)


def test_pare_feu_et_groupes(cfg: ConfigProxmox, vm: str) -> None:
    pil, res = VmProxmox(cfg), ReseauProxmox(cfg)
    ip = pil._attendre_ip(vm)
    pil.executer(vm, "systemd-run --unit=web -p Restart=always python3 -m http.server 8080")
    time.sleep(2)
    assert not _http(ip, 8080, 1)  # refus par défaut en entrée
    g = res.creer_groupe({"proxmox_pool": cfg.pool or ""}, "web", None)
    try:
        res.ajouter_regle(g, RegleFlux("r1", "in", "tcp", "8080", "0.0.0.0/0"))
        r2 = res.ajouter_regle(g, RegleFlux("r2", "in", "icmp", None, "0.0.0.0/0"))
        res.attacher_groupe(g, vm)
        res.attacher_groupe(g, vm)
        time.sleep(12)  # pve-firewall recompile toutes les 10 s
        assert _http(ip, 8080) and _ping(ip)
        res.supprimer_regle(g, r2)
        res.detacher_groupe(g, vm)
        time.sleep(12)
        assert not _http(ip, 8080, 1)
    finally:
        res.detacher_groupe(g, vm)
        res.supprimer_groupe(g)
    assert not res.groupe_existe(g)


def test_reseau_supplementaire(cfg: ConfigProxmox) -> None:
    res = ReseauProxmox(cfg)
    net = res.creer_reseau({"proxmox_pool": cfg.pool or ""}, "back", "10.78.0.0/24")
    assert res.reseau_existe(net["reseau_id"])
    res.supprimer_reseau(net["reseau_id"])
    res.supprimer_reseau(net["reseau_id"])
    assert not res.reseau_existe(net["reseau_id"])


def test_volume(cfg: ConfigProxmox, vm: str) -> None:
    pil, vol = VmProxmox(cfg), VolumeProxmox(cfg)
    volid = vol.attacher(vol.creer_volume(nom="data", taille_go=2)["id"], vm)
    assert vol.statut_volume(volid) == "in-use"
    disques = "lsblk -bdno SIZE,TYPE | awk '$2==\"disk\"{print $1/1073741824}' | sort -n"
    assert "2" in pil.executer(vm, disques).split()  # vu à chaud par l'invité
    vol.etendre(volid, 3)
    assert "3" in pil.executer(vm, disques).split()
    dernier = "$(lsblk -bdno NAME,SIZE | awk '$2==3221225472{print \"/dev/\"$1}')"
    pil.executer(vm, f"echo donnees | dd of={dernier} conv=notrunc,fsync")
    vol.detacher(volid, vm)
    assert vol.statut_volume(volid) == "available"
    assert vol.attacher(volid, vm) == volid
    assert vol.attacher(volid, vm) == volid  # déjà attaché : rien à faire
    # Vu une fois : l'invité a mis un instant à revoir le disque rattaché à chaud.
    attendre = f'for _ in $(seq 20); do [ -n "{dernier}" ] && break; sleep 1; done'
    assert "donnees" in pil.executer(vm, f"{attendre}; head -c 7 {dernier}")
    vol.detacher(volid, vm)
    vol.supprimer(volid)
    assert vol._emplacement(vm, volid) is None


def test_ip_publique(cfg: ConfigProxmox, vm: str) -> None:
    pil, res = VmProxmox(cfg), ReseauProxmox(cfg)
    ip = res.reserver_ip({}, "203.0.113.20/24@203.0.113.1")
    res.associer_ip(ip["id"] or "", vm)
    pil._attendre_ip(vm)
    pil.executer(vm, "cloud-init status --wait >/dev/null; true")
    assert "203.0.113.20" in pil.executer(vm, "ip -4 -o addr")
    assert "via 203.0.113.1 " in pil.executer(vm, "ip route get 1.1.1.1")
    assert (pil.ip_privee(vm) or "").startswith("10.77.0.")  # pas la publique
    res.dissocier_ip(ip["id"] or "", vm)
    pil._attendre_ip(vm)
    assert "203.0.113.20" not in pil.executer(vm, "ip -4 -o addr")


def test_redimensionner(cfg: ConfigProxmox, vm: str) -> None:
    pil = VmProxmox(cfg)
    pil.redimensionner(vm, MOYEN)
    pil.action(vm, "redemarrage")
    pil._attendre_ip(vm)
    sortie = pil.executer(vm, "nproc; awk '/MemTotal/{print int($2/1024)}' /proc/meminfo")
    coeurs, mem = map(int, sortie.split())
    assert coeurs == 2 and mem > 1500


def test_repartiteur_traefik(cfg: ConfigProxmox) -> None:
    lb = LbProxmox(cfg)
    # L'hôte du labo n'a pas de portail : Traefik démarre et ouvre son point d'entrée quand
    # même (404 tant qu'aucun routeur n'est lu).
    sec = lb.creer(SpecLb("web", (("http", 80),), "http://10.77.0.1:9/x", "jeton", cfg.pont, CIDR))
    try:
        assert _http(sec["vip"], 80, 20)
    finally:
        lb.supprimer(sec)


def test_passerelle_vpn(cfg: ConfigProxmox) -> None:
    vpn = VpnProxmox(cfg)
    sec = vpn.creer(SpecVpn("lab", CIDR, "203.0.113.30/24@203.0.113.1", reseau_id=cfg.pont))
    try:
        VmProxmox(cfg)._attendre_ip(sec["vpn_serveur_id"])
        profil = vpn.emettre_profil(sec, "alice", "203.0.113.30", "1194")
        assert "remote 203.0.113.30 1194" in profil and "BEGIN CERTIFICATE" in profil
    finally:
        vpn.supprimer(sec)


def test_hote_docker(cfg: ConfigProxmox) -> None:
    hote = HoteProxmox(cfg)
    h = hote.creer("paas", MOYEN, cfg.pont, {"zone": "lab"})
    try:
        hote.executer(h["hote_id"], "curl -fsSL https://get.docker.com | sh")
        assert "Hello from Docker" in hote.executer(
            h["hote_id"], "docker run --rm mirror.gcr.io/library/hello-world"
        )
    finally:
        hote.supprimer(h["hote_id"])


def test_kubernetes_k3s(cfg: ConfigProxmox) -> None:
    """Création en 1.32.2, agrandissement, montée en 1.33.0, module, réduction, retrait."""
    k8s = K8sProxmox(cfg)
    spec = SpecCluster("prod", "1.32.2", 1, (PoolSpec("Web", 1, 1, 2, 12),), cfg.pont, CIDR)
    cl = k8s.creer(spec)["id"]
    cp = cl.split(";")[0]

    def noeuds() -> dict[str, str]:
        """Nom → version des nœuds prêts, tels que Kubernetes les voit."""
        lignes = k8s.executer(cp, "k3s kubectl get nodes --no-headers").splitlines()
        return {x.split()[0]: x.split()[4] for x in lignes if x.split()[1] == "Ready"}

    try:
        assert k8s.statut(cl) == "CREATE_COMPLETE"
        assert "server: https://10.77.0." in (k8s.kubeconfig(cl) or "")
        depart = noeuds()
        assert len(depart) == 2 and set(depart.values()) == {"v1.32.2+k3s1"}, depart

        k8s.executer(cp, "k3s kubectl create deployment essai --image=nginx:alpine --replicas=2")
        grand = PoolSpec("Web", 2, 1, 2, 12)
        k8s.regler_pool(cl, spec, grand, ["Web"])
        k8s.regler_pool(cl, spec, grand, ["Web"])  # rejoué : rien de plus
        assert len(noeuds()) == 3
        assert set(depart) < set(noeuds())

        for v_ in ("1.33.0", "1.33.0"):  # rejoué : sans effet
            k8s.sauvegarder(cl, v_)
            k8s.monter_maitres(cl, v_)
            k8s.monter_noeuds(cl, v_)
        apres = noeuds()
        assert len(apres) == 3 and set(apres.values()) == {"v1.33.0+k3s1"}, apres
        k8s.executer(cp, "k3s kubectl rollout status deployment/essai --timeout=180s")
        with pytest.raises(erreurs.AppError):
            k8s.monter_maitres(cl, "1.33.99")  # version qui n'existe pas
        assert noeuds() == apres

        k8s.regler_modules(cl, ["cert-manager"], [])
        assert "cert-manager" in k8s.executer(cp, "k3s kubectl -n cert-manager get deploy -o name")
        k8s.regler_modules(cl, [], ["cert-manager"])
        assert "deployment" not in k8s.executer(
            cp, "k3s kubectl -n cert-manager get deploy -o name"
        )

        mesures = k8s.noeuds(cl)
        assert mesures and len(mesures) == 3 and all(x["statut"] == "ACTIVE" for x in mesures)
        assert any(x.get("ram") for x in mesures), mesures

        k8s.regler_pool(cl, spec, PoolSpec("Web", 1, 1, 2, 12), ["Web"])
        assert len(noeuds()) == 2
        k8s.supprimer_pool(cl, "Web", ["Web"])
        assert list(noeuds()) == ["prod-cp0"]
        assert k8s.statut(cl) == "CREATE_COMPLETE"
    finally:
        k8s.supprimer(cl)
    assert k8s.statut(cl) == "DELETE_COMPLETE"


def test_metriques(cfg: ConfigProxmox, vm: str) -> None:
    """Une charge posée dans la VM se lit dans ses mesures, et le disque vient de l'agent."""
    VmProxmox(cfg).executer(vm, "nohup timeout 240 sh -c 'while :; do :; done' >/dev/null 2>&1 &")
    pil, spec = MetriquesProxmox(cfg), SpecMesure("vm", vm)
    fin = time.monotonic() + 240  # `rrddata` a un point par minute, avec retard
    r: dict[str, float] = {}
    while time.monotonic() < fin and r.get("cpu", 0) < 40:
        time.sleep(10)
        r = pil.releve(spec)
    print("relevé", r)
    assert r["cpu"] >= 40, r
    assert 0 < r["ram"] <= 100 and 0 < r["disque"] < 100 and r["reseau_entrant"] >= 0
    for fenetre in ("24h", "7j", "30j"):
        h = pil.historique(spec, fenetre)
        print(fenetre, h)
        assert set(h) == {"cpu", "ram", "reseau_entrant"}
    assert pil.historique(spec, "24h")["cpu"], "aucun point sur 24 h"
    assert pil.releve(SpecMesure("vm", "pve/99999")) == {}
