"""Les pilotes contre une vraie grappe de trois nœuds. `essai` : placement, réseau entre nœuds,
Internet, isolation entre Espaces, migration. `relance` : un nœud redémarre, ses VM se rallument
sauf celles qu'on avait éteintes. `panne` : un nœud s'éteint, sa VM repart ailleurs.
Lancé par `grappe.sh`, depuis le premier nœud. Supprime ce qu'il crée, même en cas d'échec."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from synelia_fournisseurs import vm as v
from synelia_fournisseurs.espace import SpecEspace
from synelia_fournisseurs.proxmox import (
    ConfigProxmox,
    EspaceProxmox,
    HoteProxmox,
    SocleProxmox,
    VmProxmox,
)
from synelia_kernel import erreurs

e = os.environ
PETIT = v.Gabarit("petit", "petit", 1, 1, 10)
BASE = ConfigProxmox(
    url=e["PVE_URL"],
    jeton_id=e["PVE_JETON_ID"],
    jeton_secret=e["PVE_JETON_SECRET"],
    noeud=e["PVE_NOEUD"],
    verifier_tls=False,
    stockage=e["PVE_STOCKAGE"],
    pont_public=e["PVE_PONT_PUBLIC"],
    stockage_sauvegarde=e["PVE_STOCKAGE_SAUVEGARDE"],
    modele_linux=e["PVE_MODELE_LINUX"],
    gabarits=(PETIT,),
)
DEBUT = time.monotonic()


def dire(texte: str) -> None:
    print(f"[{time.monotonic() - DEBUT:5.0f} s] {texte}", flush=True)


def exiger(vrai: object, quoi: str) -> None:
    if not vrai:
        raise SystemExit(f"ÉCHEC : {quoi}")
    dire(f"ok : {quoi}")


class Essai:
    def __init__(self) -> None:
        self.espaces: list[tuple[ConfigProxmox, dict]] = []
        self.vms: list[tuple[VmProxmox, str]] = []

    def espace(self, code: str, cidr: str) -> ConfigProxmox:
        code = f"{code}-{int(time.time())}"
        sec = EspaceProxmox(BASE).creer(SpecEspace(code, "org-lab", "ABJ", cidr, 8, 16, 1.0))
        cfg = replace(BASE, pool=sec["proxmox_pool"], pont=sec["reseau_id"])
        self.espaces.append((cfg, sec))
        dire(f"Espace {code} : zone {sec['proxmox_zone']}, réseau {sec['reseau_id']}")
        return cfg

    def vm(self, cfg: ConfigProxmox, nom: str) -> tuple[str, str]:
        pil = VmProxmox(cfg)
        x = pil.creer(v.SpecVm(nom, cfg.modele_linux or "", PETIT, reseau_id=cfg.pont))
        self.vms.append((pil, x.id))
        ip = pil._attendre_ip(x.id)
        # Ouvert à tous : si un autre Espace ne le joint pas, c'est le routage qui l'arrête.
        HoteProxmox(cfg).ouvrir(x.id, "0.0.0.0/0", 8000)
        pil.executer(
            x.id,
            "cd /srv && head -c 3000000 /dev/urandom >gros && "
            "(setsid nohup python3 -m http.server 8000 >/dev/null 2>&1 </dev/null &)",
        )
        dire(f"{nom} : {x.id}, {ip}")
        return x.id, ip

    def nettoyer(self) -> None:
        # Ensemble : chacune attend une minute que Proxmox retire ses copies ZFS.
        with ThreadPoolExecutor() as ex:
            list(ex.map(lambda x: x[0].supprimer(x[1]), self.vms))
        for _, sec in self.espaces:
            EspaceProxmox(BASE).supprimer(sec)
        dire("tout est supprimé")


def joint(cfg: ConfigProxmox, depuis: str, ip: str) -> bool:
    """3 Mo, pas un ping : un réseau dont la taille de paquet est fausse laisse passer les petits."""
    lu = VmProxmox(cfg).executer(
        depuis, f"curl -s -m 10 -o /dev/null -w '%{{size_download}}' http://{ip}:8000/gros || true"
    )
    return lu.strip() == "3000000"


def copies(pil: VmProxmox, i: str) -> list[dict]:
    vmid = i.partition("/")[2]
    return pil._api("GET", f"/nodes/{pil._noeud_de(i)}/replication", guest=vmid) or []


def copier(pil: VmProxmox, i: str) -> None:
    """Demande la réplication maintenant et l'attend, sur les deux autres nœuds."""
    avant, fin = int(time.time()), time.monotonic() + 420
    while tard := [j for j in copies(pil, i) if int(j.get("last_sync") or 0) < avant - 1]:
        if time.monotonic() > fin:
            raise SystemExit(f"ÉCHEC : copies de {i} : {tard}")
        for j in tard:  # refusé tant qu'une copie de cette VM tourne
            subprocess.run(  # noqa: S603, S607 — au portail, seule l'horloge de Proxmox la lance
                ["ssh", f"root@{pil._noeud_de(i)}", f"pvesr schedule-now {j['id']}"],
                check=False,
                capture_output=True,
            )
        time.sleep(3)
    exiger(len(copies(pil, i)) == 2, f"{i} copiée sur les deux autres nœuds")


def essai(t: Essai) -> None:
    socle = SocleProxmox(BASE)
    dire(socle.diagnostic())
    exiger(socle.capacite()["noeuds"] == 3, "la grappe a trois nœuds")
    a, b = t.espace("a", "10.71.0.0/24"), t.espace("b", "10.72.0.0/24")
    vms = [t.vm(a, f"a{i}") for i in range(3)]
    etranger = t.vm(b, "b0")
    pil = VmProxmox(a)
    exiger(len({pil._noeud_de(i) for i, _ in vms}) == 3, "une VM par nœud")
    for i, _ in vms:
        exiger(all(joint(a, i, ip) for _, ip in vms), f"{i} joint les VM des trois nœuds")
        code = pil.executer(
            i, "curl -sS -o /dev/null -w '%{http_code}' https://deb.debian.org/debian/"
        )
        exiger("200" in code, f"{i} joint Internet")
    exiger(not joint(a, vms[0][0], etranger[1]), "un Espace ne joint pas l'autre")
    exiger(not joint(b, etranger[0], vms[0][1]), "ni l'inverse")


def disque(t: Essai) -> None:
    a = t.espace("d", "10.75.0.0/24")
    vms = [t.vm(a, f"d{i}") for i in range(2)]
    pil = VmProxmox(a)
    boot = pil.executer(vms[0][0], "cat /proc/sys/kernel/random/boot_id")
    cible = pil.migrer(vms[0][0])  # pendant sa première copie : elle attend
    exiger(pil._noeud_de(vms[0][0]) == cible, f"migrée à chaud vers {cible}")
    exiger(
        pil.executer(vms[0][0], "cat /proc/sys/kernel/random/boot_id") == boot, "sans redémarrer"
    )
    exiger(all(joint(a, vms[0][0], ip) for _, ip in vms), "le réseau l'a suivie")
    v0 = vms[0][0]
    un, deux = pil.instantane(v0, "un"), pil.instantane(v0, "deux")
    try:
        pil.restaurer(v0, un)
        raise SystemExit("ÉCHEC : un instantané ancien s'est restauré sur ZFS")
    except erreurs.AppError as exc:
        exiger(exc.statut == 409, f"instantané ancien refusé : {exc}")
    pil.executer(v0, "echo apres >/srv/temoin && sync")
    pil.restaurer(v0, deux)
    pil._attendre_ip(v0)
    exiger("non" in pil.executer(v0, "test -e /srv/temoin || echo non"), "le dernier se restaure")
    pil.supprimer_instantane(v0, un)
    copier(pil, v0)
    copie = pil.sauvegarder(v0, "essai")
    exiger(pil.essayer_copie(vms[0][0], copie), "sa sauvegarde démarre")
    pil.supprimer_instantane(vms[0][0], copie)


def relance(t: Essai) -> None:
    a = t.espace("r", "10.74.0.0/24")
    pil = VmProxmox(a)
    vms = [t.vm(a, f"r{i}")[0] for i in range(6)]
    noeud = next(pil._noeud_de(i) for i in vms if pil._noeud_de(i) != BASE.noeud)
    # Deux VM par nœud : le même nœud joue la VM surveillée, puis celle d'un serveur seul.
    seule, surveillee = [i for i in vms if pil._noeud_de(i) == noeud][:2]
    pil._api("DELETE", f"/cluster/ha/resources/vm:{seule.partition('/')[2]}")

    def boot(i: str) -> str:
        return pil.executer(i, "cat /proc/sys/kernel/random/boot_id")

    def sur_le_noeud(commande: str) -> str:
        try:
            r = subprocess.run(  # noqa: S603, S607
                ["ssh", "-o", "ConnectTimeout=5", f"root@{noeud}", commande],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except subprocess.TimeoutExpired:  # coupé en plein redémarrage
            return ""
        return r.stdout.strip()

    def redemarrer() -> None:
        avant = sur_le_noeud("cat /proc/sys/kernel/random/boot_id")
        sur_le_noeud("systemctl reboot")
        fin = time.monotonic() + 600
        # `pve-guests` n'est actif qu'une fois les VM du nœud rallumées.
        pret = "systemctl is-active -q pve-guests && cat /proc/sys/kernel/random/boot_id"
        while sur_le_noeud(pret) in ("", avant):
            if time.monotonic() > fin:
                raise SystemExit(f"ÉCHEC : {noeud} n'est pas revenu")
            time.sleep(5)
        time.sleep(60)  # la haute disponibilité agit après coup
        dire(f"{noeud} a redémarré")

    avant = {i: boot(i) for i in (seule, surveillee)}
    redemarrer()
    for i, nom in ((seule, "seule"), (surveillee, "surveillée")):
        pil._attendre_ip(i)
        exiger(boot(i) != avant[i], f"la VM {nom} s'est rallumée")
    for i in (seule, surveillee):
        pil.action(i, "arret")
    redemarrer()
    for i, nom in ((seule, "seule"), (surveillee, "surveillée")):
        exiger(pil.statut(i) == v.StatutVm.arretee, f"la VM {nom}, éteinte avant, le reste")


def panne(t: Essai) -> None:
    a = t.espace("p", "10.73.0.0/24")
    pil = VmProxmox(a)
    vms = [t.vm(a, f"p{i}") for i in range(3)]
    perdue, ip = next(x for x in vms if pil._noeud_de(x[0]) != BASE.noeud)
    temoin = next(i for i, _ in vms if pil._noeud_de(i) == BASE.noeud)
    noeud = pil._noeud_de(perdue)
    # Un témoin par seconde, forcé sur le disque : ce qui manquera au réveil est la perte.
    pil.executer(
        perdue,
        "(setsid nohup sh -c 'while :; do date +%s >>/srv/temoin; sync; sleep 1; done' "
        ">/dev/null 2>&1 </dev/null &)",
    )
    time.sleep(5)
    copier(pil, perdue)
    time.sleep(90)
    mort = int(pil.executer(perdue, "tail -n1 /srv/temoin"))
    subprocess.run(  # noqa: S603, S607 — l'arrêt brutal, comme une coupure de courant
        # iximiuz rallume la machine aussitôt : sans corosync, elle reste morte pour la grappe.
        [
            "ssh",
            f"root@{noeud}",
            "systemctl mask -q corosync && sync && echo o >/proc/sysrq-trigger",
        ],
        timeout=15,
        check=False,
    )
    dire(f"{noeud} éteint, il portait {perdue}")
    debut, fin = time.monotonic(), time.monotonic() + 600
    while time.monotonic() < fin:
        try:
            statut = pil.statut(perdue)
        except erreurs.AppError:
            statut = None  # injoignable : ce n'est pas « absente »
        if statut == v.StatutVm.absente:
            raise SystemExit("ÉCHEC : la VM d'un nœud éteint passe pour absente")
        if statut == v.StatutVm.en_marche and pil.ip_privee(perdue):
            break
        time.sleep(5)
    exiger(pil._position(perdue.partition("/")[2]) != noeud, "la VM est repartie ailleurs")
    dire(f"coupure : {time.monotonic() - debut:.0f} s")
    reste = pil.executer(perdue, "tail -n1 /srv/temoin").strip()
    dire(f"perdu : {mort - int(reste)} s d'écritures, copie faite 90 s avant")
    exiger(pil.ip_privee(perdue) == ip, "avec la même adresse")
    code = pil.executer(
        temoin, "curl -sS -m 20 -o /dev/null -w '%{http_code}' https://deb.debian.org/debian/"
    )
    exiger("200" in code, "les autres VM ont toujours Internet")
    alertes = SocleProxmox(BASE).incidents()
    exiger(f"noeud:{noeud}" in alertes, f"le portail prévient : {list(alertes.values())}")
    t.vm(a, "apres")
    dire("une VM se crée encore, à deux nœuds")
    subprocess.run(  # noqa: S603, S607 — le retour du nœud
        [
            "ssh",
            f"root@{noeud}",
            "systemctl unmask -q corosync && systemctl start corosync && systemctl restart pve-cluster",
        ],
        check=True,
    )
    fin = time.monotonic() + 180
    while SocleProxmox(BASE).incidents():
        if time.monotonic() > fin:
            raise SystemExit(f"ÉCHEC : {SocleProxmox(BASE).incidents()}")
        time.sleep(5)
    dire(f"{noeud} est revenu, plus d'alerte")
    copier(pil, perdue)
    exiger(pil._position(perdue.partition("/")[2]) != noeud, "la VM reste où elle est repartie")


if __name__ == "__main__":
    t = Essai()
    try:
        {"essai": essai, "disque": disque, "relance": relance, "panne": panne}[
            sys.argv[1] if len(sys.argv) > 1 else "essai"
        ](t)
    finally:
        t.nettoyer()
