"""Un load balancer Octavia amené à l'état demandé : écouteurs, pools, membres, santé, règles.

Une seule fonction, rejouable, pour la création comme pour chaque modification : elle lit
l'amont et n'écrit que les écarts. Octavia verrouille le load balancer à chaque écriture,
d'où l'attente de `ACTIVE` entre deux."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Any

from synelia_kernel import erreurs

REFUS = "refus-403"
_ALGOS = {"least_conn": "LEAST_CONNECTIONS", "source_hash": "SOURCE_IP"}


@dataclass(frozen=True)
class Membre:
    cible: str
    adresse: str
    poids: int = 1  # 0 : drainage, plus de nouvelle connexion


@dataclass(frozen=True)
class Sante:
    protocole: str = "tcp"
    chemin: str | None = None
    code: int | None = None
    intervalle_s: int = 30
    seuil_ko: int = 3
    seuil_ok: int = 2


@dataclass(frozen=True)
class RegleL7:
    cible: str  # un `Membre.cible`, ou `REFUS`
    hote: str | None = None
    chemin: str | None = None
    entete: tuple[str, str] | None = None


@dataclass(frozen=True)
class Etat:
    nom: str
    ecouteurs: tuple[tuple[str, int], ...]  # (tcp|udp|http|https, port)
    port_membres: int
    algo: str = "round_robin"
    affinite: str | None = None  # cookie | ip
    membres: tuple[Membre, ...] = ()
    sante: Sante = field(default_factory=Sante)
    regles: tuple[RegleL7, ...] = ()


class _Ecrivain:
    """Chaque écriture attend que le load balancer accepte la suivante."""

    def __init__(self, api: Any, lb_id: str, attente_s: float, pause_s: float) -> None:
        self.api, self.lb_id, self.attente_s, self.pause_s = api, lb_id, attente_s, pause_s

    def pret(self) -> None:
        fin = time.monotonic() + self.attente_s
        while True:
            statut = self.api.get_load_balancer(self.lb_id).provisioning_status
            if statut == "ACTIVE":
                return
            if statut == "ERROR" or time.monotonic() > fin:
                raise erreurs.amont_indisponible(
                    "octavia", f"Le load balancer n'accepte pas de modification ({statut})."
                )
            time.sleep(self.pause_s)

    def __call__(self, methode: str, *args: Any, **kw: Any) -> Any:
        self.pret()
        return getattr(self.api, methode)(*args, **kw)


def _persistance(affinite: str | None, protocole: str) -> dict[str, str] | None:
    if not affinite:
        return None
    # HTTPS traverse l'amphore sans être déchiffré : pas de cookie possible, l'adresse du
    # client tient l'affinité.
    return {"type": "HTTP_COOKIE" if affinite == "cookie" and protocole == "HTTP" else "SOURCE_IP"}


def _pool(ecrire: _Ecrivain, pool: Any, voulu: dict[str, Any], **creation: Any) -> Any:
    if pool is None:
        return ecrire("create_pool", **creation, **voulu)
    actuel = pool.session_persistence or None
    if pool.lb_algorithm != voulu["lb_algorithm"] or (actuel or {}).get("type") != (
        voulu["session_persistence"] or {}
    ).get("type"):
        ecrire("update_pool", pool.id, **voulu)
    return pool


def _membres(ecrire: _Ecrivain, pool_id: str, voulus: dict[tuple[str, int], int]) -> None:
    restants = dict(voulus)
    for m in list(ecrire.api.members(pool_id)):
        poids = restants.pop((m.address, m.protocol_port), None)
        if poids is None:
            ecrire("delete_member", m.id, pool_id, ignore_missing=True)
        elif m.weight != poids:
            ecrire("update_member", m.id, pool_id, weight=poids)
    for (adresse, port), poids in restants.items():
        ecrire("create_member", pool_id, address=adresse, protocol_port=port, weight=poids)


def _moniteur(ecrire: _Ecrivain, pool_id: str, protocole: str, s: Sante) -> None:
    http = s.protocole in ("http", "https")
    if protocole == "UDP":
        type_, http = "UDP-CONNECT", False
    elif http:
        type_ = "HTTPS" if protocole == "HTTPS" else "HTTP"
    else:
        type_ = "TCP"
    voulu: dict[str, Any] = {
        "delay": s.intervalle_s,
        "timeout": max(1, min(s.intervalle_s - 1, 10)),
        "max_retries": s.seuil_ok,
        "max_retries_down": s.seuil_ko,
    }
    if http:
        voulu |= {"url_path": s.chemin or "/", "expected_codes": str(s.code or 200)}
    actuel = next(iter(ecrire.api.health_monitors(pool_id=pool_id)), None)
    if actuel is not None and actuel.type != type_:  # le type d'un moniteur ne se change pas
        ecrire("delete_health_monitor", actuel.id, ignore_missing=True)
        actuel = None
    if actuel is None:
        ecrire("create_health_monitor", pool_id=pool_id, type=type_, **voulu)
    elif any(getattr(actuel, k) != v for k, v in voulu.items()):
        ecrire("update_health_monitor", actuel.id, **voulu)


def _conditions(r: RegleL7) -> list[dict[str, str]]:
    c: list[dict[str, str]] = []
    if r.hote:
        c.append({"type": "HOST_NAME", "compare_type": "EQUAL_TO", "value": r.hote})
    if r.chemin:
        c.append({"type": "PATH", "compare_type": "STARTS_WITH", "value": r.chemin})
    if r.entete:
        cle, valeur = r.entete
        c.append({"type": "HEADER", "compare_type": "EQUAL_TO", "key": cle, "value": valeur})
    return c


def _politiques(
    ecrire: _Ecrivain, ecouteur_id: str, regles: tuple[RegleL7, ...], pools: dict[str, str]
) -> None:
    """`pools` : cible → pool à servir. Le nom d'une politique porte l'empreinte de son contenu :
    rien n'est touché quand rien ne change.

    ponytail: au moindre écart toute la liste est refaite, et le pool par défaut répond pendant
    quelques secondes ; ne refaire que la queue de liste si cela se voit."""
    voulues = []
    for r in regles:
        cible = {} if r.cible == REFUS else {"redirect_pool_id": pools[r.cible]}
        conditions = _conditions(r)
        empreinte = hashlib.sha256(repr((cible, conditions)).encode()).hexdigest()[:12]
        voulues.append((f"synelia-l7-{empreinte}", cible, conditions))
    actuelles = sorted(ecrire.api.l7_policies(listener_id=ecouteur_id), key=lambda p: p.position)
    siennes = [p for p in actuelles if (p.name or "").startswith("synelia-l7-")]
    if [p.name for p in siennes] == [nom for nom, *_ in voulues]:
        return
    for p in siennes:
        ecrire("delete_l7_policy", p.id, ignore_missing=True)
    for i, (nom, cible, conditions) in enumerate(voulues):
        p = ecrire(
            "create_l7_policy",
            listener_id=ecouteur_id,
            name=nom,
            position=i + 1,
            action="REDIRECT_TO_POOL" if cible else "REJECT",
            **cible,
        )
        for c in conditions:
            ecrire("create_l7_rule", p.id, **c)


def configurer(
    api: Any, lb_id: str, etat: Etat, *, attente_s: float = 240, pause_s: float = 2
) -> None:
    """`api` : le proxy `load_balancer` d'openstacksdk."""
    ecrire = _Ecrivain(api, lb_id, attente_s, pause_s)
    algo = _ALGOS.get(etat.algo, "ROUND_ROBIN")
    actifs = {m.cible: m for m in etat.membres if m.poids > 0}

    def membres(liste: list[Membre], port: int) -> dict[tuple[str, int], int]:
        return {(m.adresse, port): m.poids for m in liste}

    voulus = {(p.upper(), port) for p, port in etat.ecouteurs}
    existants = {}
    for ln in list(api.listeners(load_balancer_id=lb_id)):
        if (ln.protocol, ln.protocol_port) in voulus:
            existants[ln.protocol, ln.protocol_port] = ln
        else:  # d'abord libérer les ports : un écouteur ne change pas de protocole
            ecrire("delete_listener", ln.id, ignore_missing=True)
            if ln.default_pool_id:
                ecrire("delete_pool", ln.default_pool_id, ignore_missing=True)

    prefixe = "synelia-cible-"
    pools_cibles = {
        p.name.removeprefix(prefixe): p
        for p in list(api.pools(loadbalancer_id=lb_id))
        if (p.name or "").startswith(prefixe)
    }
    sert_l7 = any(p == "http" for p, _ in etat.ecouteurs)
    utiles = {r.cible for r in etat.regles if r.cible in actifs} if sert_l7 else set()
    for cible in sorted(utiles):
        voulu = {
            "lb_algorithm": "ROUND_ROBIN",
            "session_persistence": None,
        }
        pool = _pool(
            ecrire,
            pools_cibles.get(cible),
            voulu,
            name=prefixe + cible,
            loadbalancer_id=lb_id,
            protocol="HTTP",
        )
        pools_cibles[cible] = pool
        _membres(ecrire, pool.id, membres([actifs[cible]], etat.port_membres))
        _moniteur(ecrire, pool.id, "HTTP", etat.sante)

    for protocole_, port in etat.ecouteurs:
        protocole = protocole_.upper()
        ln = existants.get((protocole, port)) or ecrire(
            "create_listener",
            name=f"{etat.nom}-{protocole_}-{port}",
            loadbalancer_id=lb_id,
            protocol=protocole,
            protocol_port=port,
        )
        pool = api.get_pool(ln.default_pool_id) if ln.default_pool_id else None
        voulu = {
            "lb_algorithm": algo,
            "session_persistence": _persistance(etat.affinite, protocole),
        }
        pool = _pool(
            ecrire,
            pool,
            voulu,
            name=f"{etat.nom}-{protocole_}-{port}",
            listener_id=ln.id,
            protocol=protocole,
        )
        # HTTPS n'est pas déchiffré ici : la cible le reçoit tel quel, sur le même port.
        port_cible = port if protocole == "HTTPS" else etat.port_membres
        _membres(ecrire, pool.id, membres(list(etat.membres), port_cible))
        _moniteur(ecrire, pool.id, protocole, etat.sante)
        if protocole == "HTTP":
            # Une cible en drainage n'est plus servie : sa règle rend la main au pool commun.
            _politiques(
                ecrire,
                ln.id,
                etat.regles,
                {
                    r.cible: pools_cibles[r.cible].id if r.cible in utiles else pool.id
                    for r in etat.regles
                    if r.cible != REFUS
                },
            )
    for cible, pool in pools_cibles.items():
        if cible not in utiles:
            ecrire("delete_pool", pool.id, ignore_missing=True)
    ecrire.pret()
