"""Les pilotes OpenStack contre un **vrai** OpenStack. Ignoré sans `LABO_OPENSTACK`.

Labo jetable et variables : `tools/lab/openstack/` (README). À lancer sur le nœud `ctrl`, d'où
les IP flottantes répondent. L'Espace et la VM sont partagés par le module.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from synelia_fournisseurs import vm as v
from synelia_fournisseurs.espace import SpecEspace
from synelia_fournisseurs.openstack import EspaceOpenStack, ReseauOpenStack, VmOpenStack
from synelia_fournisseurs.reseau import RegleFlux
from synelia_openstack.block_storage import BlockStorageOpenStack
from synelia_openstack.designate import DesignateOpenStack
from synelia_openstack.fabrique import connexion
from synelia_openstack.network import NetworkOpenStack

pytestmark = pytest.mark.skipif(not os.getenv("LABO_OPENSTACK"), reason="pas de labo OpenStack")

SSH = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]
SSH += ["-o", "ConnectTimeout=5", "-o", "BatchMode=yes", "-o", "LogLevel=ERROR"]
WEB = "systemctl is-active -q web || systemd-run --unit=web -p Restart=always "
WEB += "python3 -m http.server 8080"


def jusqu_a(essai: Callable[[], object], delai: int = 180) -> bool:
    fin = time.monotonic() + delai
    while time.monotonic() < fin:
        if essai():
            return True
        time.sleep(3)
    return False


def http(ip: str, port: int, hote: str = "labo") -> int | None:
    try:
        r = httpx.get(f"http://{ip}:{port}/", timeout=3, headers={"Host": hote}, trust_env=False)
        return r.status_code
    except httpx.HTTPError:
        return None


@pytest.fixture(scope="module")
def cle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    f = tmp_path_factory.mktemp("ssh") / "cle"
    subprocess.run(["ssh-keygen", "-qt", "ed25519", "-N", "", "-f", f], check=True)  # noqa: S603, S607
    return f


@pytest.fixture(scope="module")
def espace() -> Iterator[dict[str, str]]:
    esp = EspaceOpenStack()
    code = f"lab-{int(time.time())}"
    sec = esp.creer(SpecEspace(code, "org-lab", "ABJ", "10.77.0.0/24", 8, 16, 1.0))
    try:
        yield sec
    finally:
        esp.supprimer(sec)
        esp.supprimer(sec)  # idempotent


@pytest.fixture(scope="module")
def pil(espace: dict[str, str]) -> VmOpenStack:
    return VmOpenStack(espace)


def gabarit(pil: VmOpenStack, nom: str) -> v.Gabarit:
    return next(g for g in pil.gabarits() if g.nom == nom)


class Invite:
    """La VM du module et son IP flottante, SSH ouvert par un groupe de sécurité."""

    def __init__(self, vm: str, ip: str, cle: Path) -> None:
        self.vm, self.ip, self.cle = vm, ip, cle

    def executer(self, commande: str) -> str:
        r = subprocess.run(  # noqa: S603
            [*SSH, "-i", str(self.cle), f"ubuntu@{self.ip}", f"sudo sh -c '{commande}'"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert r.returncode == 0, r.stderr
        return r.stdout

    def joignable(self) -> bool:
        cmd = [*SSH, "-i", str(self.cle), f"ubuntu@{self.ip}", "true"]
        return subprocess.run(cmd, capture_output=True).returncode == 0  # noqa: S603


@pytest.fixture(scope="module")
def invite(espace: dict[str, str], pil: VmOpenStack, cle: Path) -> Iterator[Invite]:
    res = ReseauOpenStack()
    image = next(i.id for i in pil.images() if i.nom == "ubuntu-24.04")
    g = res.creer_groupe(espace, "ssh", None)
    res.ajouter_regle(g, RegleFlux("r1", "in", "tcp", "22", "0.0.0.0/0"))
    pub = cle.with_suffix(".pub").read_text().strip()
    x = pil.creer(
        v.SpecVm(
            "web-01",
            image,
            gabarit(pil, "g1.micro"),
            reseau_id=espace["reseau_id"],
            cles_ssh_publiques=(pub,),
        )
    )
    ip = None
    try:
        assert (x.ip_privee or "").startswith("10.77.0.")
        res.attacher_groupe(g, x.id)
        ip = res.reserver_ip(espace, None)
        res.associer_ip(ip["id"] or "", x.id)
        inv = Invite(x.id, ip["adresse"] or "", cle)
        assert jusqu_a(inv.joignable, 300), "\n".join(pil.journaux(x.id, 40))
        yield inv
    finally:
        if ip:
            res.liberer_ip(ip["id"] or "")
        pil.supprimer(x.id)
        res.supprimer_groupe(g)


def test_statut_et_capacite(pil: VmOpenStack, invite: Invite) -> None:
    assert pil.statut(invite.vm) == v.StatutVm.en_marche
    assert pil.statut("00000000-0000-0000-0000-000000000000") == v.StatutVm.absente
    assert "token" in pil.console(invite.vm)
    assert pil.journaux(invite.vm, 5)
    assert not any("amphora" in i.nom for i in pil.images())


def test_invite_a_internet(invite: Invite) -> None:
    sortie = invite.executer(
        'python3 -c "import urllib.request as u; '
        'print(u.urlopen(\\"https://deb.debian.org/debian/\\", timeout=20).status)"'
    )
    assert "200" in sortie


def test_pare_feu(espace: dict[str, str], invite: Invite) -> None:
    res = ReseauOpenStack()
    invite.executer(WEB)
    time.sleep(2)
    assert http(invite.ip, 8080) is None  # refus par défaut en entrée
    g = res.creer_groupe(espace, "web", None)
    try:
        res.ajouter_regle(g, RegleFlux("r1", "in", "tcp", "8080", "0.0.0.0/0"))
        res.attacher_groupe(g, invite.vm)
        assert jusqu_a(lambda: http(invite.ip, 8080), 30)
    finally:
        res.detacher_groupe(g, invite.vm)
        res.supprimer_groupe(g)
    assert jusqu_a(lambda: http(invite.ip, 8080) is None, 30)
    assert not res.groupe_existe(g)


def test_reseau_supplementaire(espace: dict[str, str]) -> None:
    res = ReseauOpenStack()
    net = res.creer_reseau(espace, "back", "10.78.0.0/24")["reseau_id"]
    assert res.reseau_existe(net)
    res.supprimer_reseau(net)
    res.supprimer_reseau(net)
    assert not res.reseau_existe(net)


def test_volume(espace: dict[str, str], invite: Invite) -> None:
    vol = BlockStorageOpenStack()
    vid = vol.creer_volume(nom="data", taille_go=1, classe="ssd", identifiants=espace)["id"]
    disques = "lsblk -bdno SIZE"
    try:
        vol.attacher(vid, invite.vm, identifiants=espace)
        assert jusqu_a(lambda: vol.statut_volume(vid, espace) == "in-use", 60)
        assert jusqu_a(lambda: str(2**30) in invite.executer(disques).split(), 30)
        snap = vol.creer_snapshot(vid, "nuit", espace)["id"]
        copie = vol.restaurer_snapshot(snap, "copie", espace)
        assert copie["taille_go"] == 1
        vol.supprimer(copie["id"], espace)
        vol.supprimer_snapshot(snap, espace)
        vol.detacher(vid, invite.vm, espace)
        assert jusqu_a(lambda: vol.statut_volume(vid, espace) == "available", 60)
        vol.etendre(vid, 2, espace)
        assert jusqu_a(lambda: vol.statut_volume(vid, espace) == "available", 60)
    finally:
        vol.supprimer(vid, espace)


def test_repartiteur_par_nom_d_hote(espace: dict[str, str], invite: Invite) -> None:
    """Octavia avec amphore : écouteur, pool, membre et règle L7, comme l'hébergement web."""
    net = NetworkOpenStack()
    invite.executer(WEB)
    lb = net.creer_load_balancer(
        projet_id=espace["projet_id"],
        nom="lb-lab",
        reseau_id=espace["reseau_id"],
        layer="l7",
        exposure="public",
    )
    try:
        pool = net.creer_pool(loadbalancer_id=lb["id"], nom="site")["id"]
        prive = VmOpenStack(espace).ip_privee(invite.vm) or ""
        net.ajouter_membre(pool_id=pool, adresse=prive, port=8080, loadbalancer_id=lb["id"])
        net.assurer_regle_port(invite.vm, 8080)
        net.ajouter_regle_hote(
            listener_id=lb["listener_id"],
            loadbalancer_id=lb["id"],
            pool_id=pool,
            hote="site.labo",
        )
        assert jusqu_a(lambda: http(lb["fip_adresse"], 80, "site.labo") == 200, 120)
        assert http(lb["fip_adresse"], 80, "autre.labo") == 503
    finally:
        net.retirer_regle_port(invite.vm, 8080)
        if lb.get("fip_id"):
            net.supprimer_ip_flottante_lb(lb["fip_id"])
        net.supprimer_load_balancer(lb["id"])
        c = connexion()
        assert jusqu_a(
            lambda: not [x for x in c.load_balancer.load_balancers() if x.id == lb["id"]], 180
        )


def test_dns() -> None:
    dns = DesignateOpenStack()
    nom = f"lab-{int(time.time())}.ci"
    zone = dns.creer_zone(nom)
    try:
        dns.creer_enregistrement(zone["id"], f"www.{nom}.", "A", ["203.0.113.9"], 300)
        serveur = os.environ["LABO_OPENSTACK"]
        dig = ["dig", "+short", f"@{serveur}", f"www.{nom}"]
        assert jusqu_a(
            lambda: "203.0.113.9" in subprocess.run(dig, capture_output=True, text=True).stdout,  # noqa: S603
            60,
        )
    finally:
        dns.supprimer_zone(zone["id"])


def test_arret_demarrage(pil: VmOpenStack, invite: Invite) -> None:
    pil.action(invite.vm, "arret")
    assert pil.statut(invite.vm) == v.StatutVm.arretee
    pil.action(invite.vm, "demarrage")
    assert pil.statut(invite.vm) == v.StatutVm.en_marche
    assert jusqu_a(invite.joignable)


def test_instantane_restaure(pil: VmOpenStack, invite: Invite) -> None:
    invite.executer("echo avant >/root/t; sync")
    ref = pil.instantane(invite.vm, "avant-maj")
    try:
        assert pil.instantane_utilisable(invite.vm, ref)
        invite.executer("echo apres >/root/t; sync")
        pil.restaurer(invite.vm, ref)
        assert jusqu_a(invite.joignable)
        assert invite.executer("cat /root/t").strip() == "avant"
    finally:
        pil.supprimer_instantane(invite.vm, ref)
    assert not pil.instantane_utilisable(invite.vm, ref)


def test_migrer_a_chaud(pil: VmOpenStack, invite: Invite) -> None:
    avant = invite.executer("cat /proc/sys/kernel/random/boot_id")
    c = connexion()
    source = c.compute.get_server(invite.vm).compute_host
    pil.migrer(invite.vm)
    assert jusqu_a(lambda: c.compute.get_server(invite.vm).compute_host != source, 60)
    assert jusqu_a(invite.joignable, 60)
    assert invite.executer("cat /proc/sys/kernel/random/boot_id") == avant  # pas redémarrée


def test_redimensionner(pil: VmOpenStack, invite: Invite) -> None:
    pil.redimensionner(invite.vm, gabarit(pil, "g1.small"))
    assert jusqu_a(invite.joignable)
    assert int(invite.executer("grep MemTotal /proc/meminfo").split()[1]) > 1_500_000
