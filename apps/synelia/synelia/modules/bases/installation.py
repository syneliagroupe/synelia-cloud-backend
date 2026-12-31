"""Ce qui part dans la VM d'une base : `base.sh` (statique) et ses réglages (`env`).

Le même script d'amorce passe par l'agent invité (Proxmox) ou par cloud-init (OpenStack). Il pose
les fichiers puis lance l'opération **détachée** : ni la borne de l'agent (10 min) ni celle de
cloud-init ne coupent une copie longue. L'avancement se lit ensuite dans la ligne `etat` du
script, par l'agent ou sur la console série (`lire_etat`).
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from pathlib import Path
from shlex import quote as shq

DOSSIER = "/opt/synelia-base"
_SCRIPT = (Path(__file__).parent / "base.sh").read_text(encoding="utf-8")

ETAT = f"bash {DOSSIER}/base.sh etat"

# Moteurs dont on sait rejouer les journaux jusqu'à un instant donné.
# ponytail: Redis (AOF horodaté) et MongoDB (oplog) le permettraient ; à écrire à la demande.
MOTEURS_PITR = frozenset({"postgresql", "mysql", "mariadb"})


@dataclass(frozen=True)
class Reglages:
    moteur: str
    version: str
    port: int
    utilisateur: str
    mot_de_passe: str
    base: str  # nom de la base SQL créée à l'installation
    op: str  # opération en cours : `etat` la rappelle, pour ne pas lire celui d'avant
    pitr: bool = False
    role: str = "primaire"  # ou "replica"
    serveur_id: int = 1  # MySQL/MariaDB : unique parmi les serveurs qui se répliquent
    console: bool = False  # battement sur la console série : socle sans agent invité
    majeure: bool = False  # `appliquer` : passage à une autre version majeure

    def env(self) -> str:
        valeurs = {
            "MOTEUR": self.moteur,
            "VERSION": self.version or "latest",
            "PORT": self.port,
            "UTILISATEUR": self.utilisateur,
            "MDP": self.mot_de_passe,
            "BASE": self.base,
            "OP": self.op,
            "PITR": int(self.pitr),
            "ROLE": self.role,
            "SERVEUR_ID": self.serveur_id,
            "CONSOLE": int(self.console),
            "MAJEURE": int(self.majeure),
        }
        return "".join(f"{k}={shq(str(v))}\n" for k, v in valeurs.items())


def amorce(r: Reglages, operation: str, *arguments: str) -> str:
    """Script (sh, root) qui pose `base.sh` et ses réglages et lance l'opération détachée."""
    fichier = "env.neuf" if operation == "appliquer" else "env"
    commande = " ".join(shq(a) for a in ("faire", operation, *arguments))
    return f"""set -eu
umask 077
mkdir -p {DOSSIER}
printf %s {shq(r.env())} >{DOSSIER}/{fichier}
cat >{DOSSIER}/base.sh <<'SYNELIA_FIN'
{_SCRIPT}SYNELIA_FIN
touch {DOSSIER}/en_cours
systemd-run --collect --unit=synelia-base-{shq(r.op)} bash {DOSSIER}/base.sh {commande}
"""


def cloud_init(script: str) -> str:
    """`#cloud-config` qui joue `script` au premier démarrage ; en base64, rien à échapper."""
    b64 = base64.b64encode(script.encode()).decode()
    commande = ["/bin/sh", "-c", f"echo {b64} | base64 -d | /bin/sh"]
    return f"#cloud-config\nruncmd:\n  - {json.dumps(commande)}\n"


@dataclass(frozen=True)
class Etat:
    ts: int
    op: str
    etat: str  # ok | attente | echec | panne
    service: bool  # le moteur répond, quel que soit le sort de l'opération
    depuis: int | None  # première sauvegarde de base : début de la fenêtre PITR
    raison: str


_LIGNE = re.compile(
    r"SYNELIA-BASE ts=(\d+) op=(\S*) etat=(ok|attente|echec|panne) service=(ok|ko)"
    r" depuis=(\d*) raison=([^\r\n]*)"
)


def lire_etat(sortie: str) -> Etat | None:
    """Le dernier état écrit dans une sortie (console série comprise), ou `None`."""
    trouves = _LIGNE.findall(sortie)
    if not trouves:
        return None
    ts, op, etat, service, depuis, raison = trouves[-1]
    return Etat(int(ts), op, etat, service == "ok", int(depuis) if depuis else None, raison.strip())


def version_valide(version: str) -> bool:
    return re.fullmatch(r"\d+(\.\d+){0,2}(-[a-z0-9.]+)?", version) is not None


def _parties(version: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", version.split("-", maxsplit=1)[0]))


def est_majeure(moteur: str, avant: str, apres: str) -> bool:
    """PostgreSQL et Redis : premier nombre ; MySQL, MariaDB, MongoDB : les deux premiers."""
    n = 1 if moteur in ("postgresql", "redis") else 2
    return _parties(avant)[:n] != _parties(apres)[:n]


def recule(avant: str, apres: str) -> bool:
    """`16.4` → `16` n'est pas un recul : `16` désigne la dernière `16.x`."""
    a, b = _parties(avant), _parties(apres)
    n = min(len(a), len(b))
    return b[:n] < a[:n]
