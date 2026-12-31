"""Port `PiloteMetriques` : ce que consomme une ressource, vue de son socle.

- **Proxmox** garde l'historique de chaque VM (`rrddata`) : les courbes viennent de lui.
- **OpenStack** ne donne qu'un instantané (diagnostics Nova, statistiques Octavia) : l'historique
  se construit en déposant un relevé toutes les cinq minutes dans VictoriaMetrics.
- **Simulé** : des courbes plausibles et déterministes, pour la démo et les tests.

Vocabulaire commun à tous les pilotes : `cpu`, `ram`, `disque` en % de la capacité,
`reseau_entrant` en Mo/s, `latence_p95` en ms, `erreurs_5xx` par minute, `rps`, `connexions`.
Une métrique que le socle ne sait pas mesurer est absente, jamais à zéro.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from synelia_kernel import erreurs

from synelia_fournisseurs.proxmox import POINT_MESURES, _Pve

Genre = Literal["vm", "lb", "service"]
Points = list[tuple[float, float]]  # (instant Unix, valeur)

# fenêtre -> (durée, pas) en secondes, et la profondeur `rrddata` qui la couvre.
FENETRES = {"24h": (86400, 3600), "7j": (7 * 86400, 86400), "30j": (30 * 86400, 86400)}
_RRD = {"24h": "day", "7j": "week", "30j": "month"}
DELTA_S = 0.6  # écart entre deux relevés Nova : ses compteurs sont cumulés


@dataclass(frozen=True)
class SpecMesure:
    genre: Genre
    id: str  # identifiant amont
    vcpu: float = 1
    actif: bool = True


@runtime_checkable
class PiloteMetriques(Protocol):
    type: str
    est_reel: bool
    capacites: frozenset[str]
    portees: dict[str, frozenset[str]]  # genre -> métriques mesurables sur ce socle

    def releve(self, spec: SpecMesure) -> dict[str, float]: ...  # maintenant
    def historique(self, spec: SpecMesure, fenetre: str) -> dict[str, Points]: ...  # {} si aucun

    def octets_sortants(self, spec: SpecMesure) -> int | None:
        """Octets envoyés par la VM depuis son démarrage, toutes interfaces et trafic privé
        compris ; `None` si elle est éteinte ou illisible."""
        ...


def diagnostics_vers_valeurs(
    avant: dict, apres: dict, delta_s: float, vcpu: float
) -> dict[str, float]:
    """CPU et réseau sont des compteurs cumulés côté hyperviseur (temps CPU en ns depuis le
    démarrage, octets depuis le démarrage de l'interface) : un seul relevé `diagnostics` ne
    donne qu'un total, jamais un pourcentage ni un débit — d'où les deux relevés espacés de
    `delta_s` passés par l'appelant. La mémoire, elle, est déjà une jauge instantanée
    (`memory-actual`/`memory-unused`), lue sur le second relevé seul."""

    def _somme(d: dict, suffixe: str, prefixe: str = "") -> float:
        return sum(v for k, v in d.items() if k.endswith(suffixe) and k.startswith(prefixe))

    cpu_pct = 0.0
    if delta_s > 0 and vcpu > 0:
        delta_ns = _somme(apres, "_time", "cpu") - _somme(avant, "_time", "cpu")
        cpu_pct = max(0.0, min(100.0, delta_ns / (delta_s * 1e9 * vcpu) * 100))

    reseau_mo_s = 0.0
    if delta_s > 0:
        delta_rx = _somme(apres, "_rx") - _somme(avant, "_rx")
        reseau_mo_s = max(0.0, delta_rx / delta_s / 1_000_000)

    actuelle = float(apres.get("memory-actual") or 0)
    libre = float(apres.get("memory-unused") or apres.get("memory-available") or 0)
    ram_pct = max(0.0, min(100.0, (1 - libre / actuelle) * 100)) if actuelle else 0.0

    return {"cpu": cpu_pct, "ram": ram_pct, "reseau_entrant": reseau_mo_s}


class MetriquesOpenStack:
    type = "openstack"
    est_reel = True
    capacites: frozenset[str] = frozenset()
    portees = {
        "vm": frozenset({"cpu", "ram", "reseau_entrant"}),
        "lb": frozenset({"connexions"}),
    }

    def __init__(self) -> None:
        from synelia_openstack.compute import ComputeOpenStack
        from synelia_openstack.network import NetworkOpenStack

        self._nova, self._octavia = ComputeOpenStack(), NetworkOpenStack()

    def releve(self, spec: SpecMesure) -> dict[str, float]:
        if not spec.actif:
            return {}
        if spec.genre == "lb":
            n = self._octavia.connexions_lb(spec.id)
            return {} if n is None else {"connexions": float(n)}
        if spec.genre != "vm":
            return {}
        avant = self._nova.diagnostics(spec.id)
        if avant is None:
            return {}
        time.sleep(DELTA_S)
        apres = self._nova.diagnostics(spec.id)
        return {} if apres is None else diagnostics_vers_valeurs(avant, apres, DELTA_S, spec.vcpu)

    def historique(self, spec: SpecMesure, fenetre: str) -> dict[str, Points]:
        return {}

    def octets_sortants(self, spec: SpecMesure) -> int | None:
        d = self._nova.diagnostics(spec.id) if spec.actif else None
        envoyes = [v for k, v in (d or {}).items() if k.endswith("_tx")]
        return int(sum(envoyes)) if envoyes else None


# Deux relevés des compteurs de Traefik, séparés par `---`. Le premier est celui qu'a laissé la
# lecture précédente s'il a entre 5 s et 10 min ; sinon on en prend deux à 2 s d'écart.
_LIRE_TRAEFIK = f"""set -eu
a=$(sed -n 's/.*"{POINT_MESURES}": {{"address": "\\([0-9.:]*\\)".*/\\1/p' /etc/traefik/traefik.yml)
[ -n "$a" ] || exit 0
d=/run/synelia-mesures; mkdir -p $d
lire() {{ date +'instant %s.%N'; curl -fsS -m 5 "http://$a/metrics" | \
  grep -E '^traefik_(entrypoint_request(s_total|_duration_seconds_bucket)|open_connections)' || :; }}
age=9999; [ -s $d/avant ] && age=$(( $(date +%s) - $(stat -c %Y $d/avant) ))
garder=1
if [ $age -lt 5 ] || [ $age -gt 600 ]; then lire >$d/avant; sleep 2
elif [ $age -lt 60 ]; then garder=0; fi
cat $d/avant; echo ---; lire >$d/apres; cat $d/apres
[ $garder = 0 ] || mv $d/apres $d/avant
"""
_LIGNE = re.compile(r"^(\w+)(?:\{(.*)\})? (\S+)")


def _compteurs(texte: str) -> dict[tuple[str, str], float]:
    """(série, code ou seau) -> cumul, tous points d'entrée du client confondus."""
    res: dict[tuple[str, str], float] = {}
    for ligne in texte.splitlines():
        if ligne.startswith("instant "):
            res["instant", ""] = float(ligne.split()[1])
        elif trouve := _LIGNE.match(ligne):
            nom, etiquettes, valeur = trouve.groups()
            e = dict(re.findall(r'(\w+)="([^"]*)"', etiquettes or ""))
            if e.get("entrypoint") != POINT_MESURES:
                cle = (nom.removeprefix("traefik_"), e.get("le") or e.get("code") or "")
                res[cle] = res.get(cle, 0) + float(valeur)
    return res


def traefik_vers_valeurs(sortie: str) -> dict[str, float]:
    """Débits entre deux relevés. Sans requête sur la période, pas de latence à afficher."""
    avant, _, apres = (_compteurs(p) for p in sortie.partition("---"))
    delta_s = apres.get(("instant", ""), 0) - avant.get(("instant", ""), 0)
    if delta_s <= 0:
        return {}
    # Traefik redémarré entre les deux : ses compteurs repartent de zéro.
    delta = {k: max(0.0, v - avant.get(k, 0)) for k, v in apres.items()}
    codes = {code: v for (nom, code), v in delta.items() if nom == "entrypoint_requests_total"}
    total = sum(codes.values())
    par_classe = {c: sum(v for code, v in codes.items() if code[:1] == c) for c in "45"}
    res = {
        "rps": total / delta_s,
        "erreurs_5xx": par_classe["5"] / delta_s * 60,
        "connexions": sum(v for (nom, _), v in apres.items() if nom == "open_connections"),
    }
    if not total:
        return res
    res |= {f"taux_{c}xx": v / total * 100 for c, v in par_classe.items()}
    seaux = sorted(
        (float(le), v)
        for (nom, le), v in delta.items()
        if nom == "entrypoint_request_duration_seconds_bucket"
    )
    for q in (50, 95, 99):
        if (s := _quantile(seaux, q / 100)) is not None:
            res[f"latence_p{q}"] = s * 1000
    return res


def _quantile(seaux: list[tuple[float, float]], q: float) -> float | None:
    """Interpolation linéaire dans le seau, comme `histogram_quantile` ; plafonnée au dernier
    seau borné."""
    if not seaux or not seaux[-1][1]:
        return None
    rang, bas, cumul = q * seaux[-1][1], 0.0, 0.0
    for haut, n in seaux:
        if n >= rang and n > cumul:
            return bas if math.isinf(haut) else bas + (haut - bas) * (rang - cumul) / (n - cumul)
        bas, cumul = haut, n
    return bas


class MetriquesProxmox(_Pve):
    capacites: frozenset[str] = frozenset()
    # Un répartiteur est une VM Traefik : son trafic vient de Proxmox, ses requêtes de Traefik.
    portees = {
        "vm": frozenset({"cpu", "ram", "disque", "reseau_entrant"}),
        "lb": frozenset({"rps", "latence_p95", "erreurs_5xx", "connexions", "reseau_entrant"}),
    }

    def releve(self, spec: SpecMesure) -> dict[str, float]:
        if not spec.actif or spec.genre not in self.portees:
            return {}
        points = self._rrd(spec, "hour")
        # Le dernier point est souvent vide : Proxmox n'a pas fini de le remplir.
        res = {k: p[-1][1] for k, p in points.items() if p}
        if spec.genre == "vm" and (d := self._disque(spec.id)) is not None:
            res["disque"] = d
        if spec.genre == "lb":
            try:
                res |= traefik_vers_valeurs(self.executer(spec.id, _LIRE_TRAEFIK, 10))
            except erreurs.AppError:  # agent muet : il reste le trafic
                pass
        return res

    def historique(self, spec: SpecMesure, fenetre: str) -> dict[str, Points]:
        if spec.genre not in self.portees:
            return {}
        duree, pas = FENETRES[fenetre]
        debut = time.time() - duree
        return {
            k: _regrouper([(t, x) for t, x in p if t >= debut], pas)
            for k, p in self._rrd(spec, _RRD[fenetre]).items()
        }

    def octets_sortants(self, spec: SpecMesure) -> int | None:
        if not spec.actif:
            return None
        s = self._api("GET", self._qemu(spec.id) + "/status/current") or {}
        # Éteinte, Proxmox rend un compteur à zéro : ce n'est pas une mesure.
        return int(s["netout"]) if s.get("status") == "running" and "netout" in s else None

    def _rrd(self, spec: SpecMesure, profondeur: str) -> dict[str, Points]:
        try:
            lignes = (
                self._api(
                    "GET", self._qemu(spec.id) + "/rrddata", timeframe=profondeur, cf="AVERAGE"
                )
                or []
            )
        except erreurs.AppError as exc:
            if exc.statut == 404:
                return {}
            raise
        res: dict[str, Points] = {
            k: [] for k in self.portees[spec.genre] & {"cpu", "ram", "reseau_entrant"}
        }
        for x in sorted(lignes, key=lambda x: x["time"]):
            valeurs = {
                "cpu": x["cpu"] * 100 if x.get("cpu") is not None else None,
                "ram": x["mem"] / x["maxmem"] * 100
                if x.get("mem") is not None and x.get("maxmem")
                else None,
                "reseau_entrant": x["netin"] / 1e6 if x.get("netin") is not None else None,
            }
            for k, points in res.items():
                if valeurs[k] is not None:
                    points.append((float(x["time"]), float(valeurs[k])))
        return res

    def _disque(self, vm_id: str) -> float | None:
        """Le système de fichiers le plus rempli, par l'agent QEMU ; `None` s'il ne répond pas."""
        try:
            r = self._api("GET", self._qemu(vm_id) + "/agent/get-fsinfo")
        except erreurs.AppError:
            return None
        taux = [
            f["used-bytes"] / f["total-bytes"] * 100
            for f in (r or {}).get("result", [])
            # Une image squashfs (snap) ou un ISO est toujours plein à 100 %.
            if f.get("total-bytes")
            and f.get("used-bytes") is not None
            and f.get("type") not in ("squashfs", "iso9660")
        ]
        return max(taux) if taux else None


def _regrouper(points: Points, pas: int) -> Points:
    """Moyenne par pas de temps : `SparkChart` attend 24, 7 ou 30 points, pas des centaines."""
    lots: dict[int, list[float]] = {}
    for t, x in points:
        lots.setdefault(int(t // pas) * pas, []).append(x)
    return [(float(t), sum(xs) / len(xs)) for t, xs in sorted(lots.items())]


class MetriquesSimulees:
    type = "simule"
    est_reel = False
    capacites: frozenset[str] = frozenset()
    # métrique -> (plancher, amplitude)
    _BORNES = {
        "cpu": (12, 60),
        "ram": (35, 45),
        "disque": (25, 40),
        "reseau_entrant": (0.4, 12),
        "rps": (20, 380),
        "latence_p50": (8, 20),
        "latence_p95": (40, 160),
        "latence_p99": (210, 240),
        "taux_4xx": (0.2, 2),
        "taux_5xx": (0, 0.4),
        "erreurs_5xx": (0, 6),
        "connexions": (4, 60),
    }
    portees = {
        "vm": frozenset({"cpu", "ram", "disque", "reseau_entrant", "connexions"}),
        "lb": frozenset(_BORNES) - {"cpu", "ram", "disque"},
        "service": frozenset({"cpu", "ram", "reseau_entrant"}),
    }

    def _valeur(self, spec: SpecMesure, metrique: str, t: float) -> float:
        """Même ressource, même instant : même valeur, dans tous les processus. Un niveau propre
        à la ressource, le creux de la nuit, et un peu de bruit."""

        def alea(*cles: Any) -> float:
            h = hashlib.sha256(":".join(map(str, (spec.id, metrique, *cles))).encode())
            return int.from_bytes(h.digest()[:4]) / 2**32

        bas, amplitude = self._BORNES[metrique]
        jour = (1 - math.cos(2 * math.pi * (t % 86400) / 86400)) / 2
        x = 0.4 * alea("niveau") + 0.4 * jour + 0.2 * alea(int(t // 300))
        if metrique == "disque":
            x = alea("niveau")  # un disque ne se vide pas la nuit
        valeur = bas + amplitude * x
        return round(valeur) if metrique == "connexions" else round(valeur, 2)

    def releve(self, spec: SpecMesure) -> dict[str, float]:
        if not spec.actif:
            return {}
        t = time.time()
        return {k: self._valeur(spec, k, t) for k in sorted(self.portees[spec.genre])}

    def historique(self, spec: SpecMesure, fenetre: str) -> dict[str, Points]:
        if not spec.actif:
            return {}
        duree, pas = FENETRES[fenetre]
        fin = time.time()
        # À l'échelle du jour, l'heure de la mesure fixerait la même phase partout : midi.
        instants = [fin - i * pas for i in range(duree // pas - 1, -1, -1)]
        decalage = 43200 if pas == 86400 else 0
        return {
            k: [(t, self._valeur(spec, k, t // pas * pas + decalage)) for t in instants]
            for k in sorted(self.portees[spec.genre])
        }

    def octets_sortants(self, spec: SpecMesure) -> int | None:
        """Débit constant propre à la VM, de l'ordre de 1 à 10 Go par jour."""
        if not spec.actif:
            return None
        h = hashlib.sha256(f"{spec.id}:sortant".encode()).digest()
        return int(time.time() * (12_000 + 100_000 * int.from_bytes(h[:4]) / 2**32))
