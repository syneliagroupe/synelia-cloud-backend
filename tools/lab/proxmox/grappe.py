"""Les pilotes contre une vraie grappe de trois nœuds. `essai` : placement, réseau entre nœuds,
Internet, isolation entre Espaces, migration. `panne` : un nœud s'éteint, sa VM repart ailleurs.
Lancé par `grappe.sh`, depuis le premier nœud. Supprime ce qu'il crée, même en cas d'échec."""

from __future__ import annotations

import os
import subprocess
import sys
import time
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
        for pil, i in reversed(self.vms):
            pil.supprimer(i)
        for _, sec in self.espaces:
            EspaceProxmox(BASE).supprimer(sec)
        dire("tout est supprimé")


def joint(cfg: ConfigProxmox, depuis: str, ip: str) -> bool:
    """3 Mo, pas un ping : un réseau dont la taille de paquet est fausse laisse passer les petits."""
    lu = VmProxmox(cfg).executer(
        depuis, f"curl -s -m 10 -o /dev/null -w '%{{size_download}}' http://{ip}:8000/gros || true"
    )
    return lu.strip() == "3000000"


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
    boot = pil.executer(vms[0][0], "cat /proc/sys/kernel/random/boot_id")
    cible = pil.migrer(vms[0][0])
    exiger(pil._noeud_de(vms[0][0]) == cible, f"migrée à chaud vers {cible}")
    exiger(
        pil.executer(vms[0][0], "cat /proc/sys/kernel/random/boot_id") == boot, "sans redémarrer"
    )
    exiger(all(joint(a, vms[0][0], ip) for _, ip in vms), "le réseau l'a suivie")
    copie = pil.sauvegarder(vms[0][0], "essai")
    exiger(pil.essayer_copie(vms[0][0], copie), "sa sauvegarde démarre")
    pil.supprimer_instantane(vms[0][0], copie)


def panne(t: Essai) -> None:
    a = t.espace("p", "10.73.0.0/24")
    pil = VmProxmox(a)
    vms = [t.vm(a, f"p{i}") for i in range(3)]
    perdue, ip = next(x for x in vms if pil._noeud_de(x[0]) != BASE.noeud)
    temoin = next(i for i, _ in vms if pil._noeud_de(i) == BASE.noeud)
    noeud = pil._noeud_de(perdue)
    subprocess.run(  # noqa: S603, S607 — l'arrêt brutal, comme une coupure de courant
        ["ssh", f"root@{noeud}", "echo o >/proc/sysrq-trigger"], timeout=15, check=False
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
    exiger(pil.ip_privee(perdue) == ip, "avec la même adresse")
    code = pil.executer(
        temoin, "curl -sS -m 20 -o /dev/null -w '%{http_code}' https://deb.debian.org/debian/"
    )
    exiger("200" in code, "les autres VM ont toujours Internet")
    t.vm(a, "apres")
    dire("une VM se crée encore, à deux nœuds")
    dire(f"Rallumer {noeud} avant de rejouer `essai`.")


if __name__ == "__main__":
    t = Essai()
    try:
        {"essai": essai, "panne": panne}[sys.argv[1] if len(sys.argv) > 1 else "essai"](t)
    finally:
        t.nettoyer()
