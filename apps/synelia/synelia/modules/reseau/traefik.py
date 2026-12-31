"""La configuration dynamique d'un répartiteur Traefik (Proxmox), telle que son fournisseur
HTTP la relit sur le portail toutes les 5 s : l'API est la seule source de vérité.

Ce que Traefik ne porte pas (moindres connexions, hachage de source, affinité par IP) est
la capacité `lb.algo_avance`, que Proxmox ne déclare pas : `422 non_porte` à la création
ou à la modification plutôt qu'une demande ignorée.
"""

from __future__ import annotations

import re
from typing import Any

from synelia_contract import modeles as m
from synelia_openstack.octavia import REFUS

ALGOS = ("round_robin", "weighted")

# Ce qui entre dans une règle de routage : ni accent grave ni espace, qui en sortiraient.
HOTE = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9-]{1,63}", re.I)
CHEMIN = re.compile(r"/[A-Za-z0-9/_.~%!$&'()+,;=:@-]*")
_ENTETE = re.compile(r"([A-Za-z0-9-]+)\s*:\s*([!-_a-~][ -_a-~]*)")


def prefixe(chemin: str | None) -> str | None:
    """« /v1/* » et « /v1 » disent la même chose : tout ce qui commence par /v1."""
    return (chemin.removesuffix("*").rstrip("/") or "/") if chemin else None


def entete(texte: str | None) -> tuple[str, str] | None:
    trouve = _ENTETE.fullmatch((texte or "").strip())
    return (trouve[1], trouve[2].rstrip()) if trouve else None


def cible_regle(lb: m.LoadBalancer, cible: str) -> str | None:
    """L'identifiant de la cible, désignée par lui ou par le nom de la machine."""
    if cible == REFUS:
        return REFUS
    return next((p.targetId for p in lb.pool if cible in (p.targetId, p.targetLabel)), None)


def port_membres(lb: m.LoadBalancer) -> int:
    """Le port des cibles : celui du premier écouteur en clair. Un écouteur HTTPS est déchiffré
    par le répartiteur, les cibles le reçoivent en HTTP."""
    clairs = [x.port for x in lb.listeners if x.protocole.lower() != "https"]
    return clairs[0] if clairs else 80


def point_entree(protocole: str, port: int) -> str:
    return f"{'udp' if protocole == 'udp' else 'tcp'}-{port}"


def configuration(lb: m.LoadBalancer, adresses: dict[str, str]) -> dict[str, Any]:
    """`adresses` : identifiant de cible → IP privée. Une cible sans adresse connue ou en
    drainage n'est pas servie."""
    port = port_membres(lb)
    actifs = [p for p in lb.pool if p.sante != "drain" and adresses.get(p.targetId)]
    http: dict[str, Any] = {"routers": {}, "services": {}}
    tcp: dict[str, Any] = {"routers": {}, "services": {}}
    udp: dict[str, Any] = {"routers": {}, "services": {}}

    def service_http(membres: list[m.PoolItem]) -> dict[str, Any]:
        lb_http: dict[str, Any] = {
            "servers": [
                {"url": f"http://{adresses[p.targetId]}:{port}", "weight": p.poids or 1}
                for p in membres
            ]
        }
        hc = lb.healthCheck
        if hc and hc.protocole.lower() in ("http", "https") and hc.chemin:
            lb_http["healthCheck"] = {
                "path": hc.chemin,
                "interval": f"{hc.intervalleS}s",
                "timeout": f"{max(1, min(hc.intervalleS - 1, 10))}s",
                "status": hc.codeAttendu or 200,
            }
        if lb.sticky == "cookie":
            lb_http["sticky"] = {"cookie": {"name": "synelia_lb"}}
        return {"loadBalancer": lb_http}

    adresses_l4 = [{"address": f"{adresses[p.targetId]}:{port}"} for p in actifs]
    for ln in lb.listeners:
        proto = ln.protocole.lower()  # la console écrit « HTTPS »
        ep = point_entree(proto, ln.port)
        if proto == "udp":
            udp["routers"][ep] = {"entryPoints": [ep], "service": "pool"}
            udp["services"]["pool"] = {"loadBalancer": {"servers": adresses_l4}}
        elif lb.layer == "l4" or proto == "tcp":
            tcp["routers"][ep] = {"entryPoints": [ep], "rule": "HostSNI(`*`)", "service": "pool"}
            tcp["services"]["pool"] = {"loadBalancer": {"servers": adresses_l4}}
        else:
            tls = {"tls": {"certResolver": "le"}} if proto == "https" else {}
            http["services"]["pool"] = service_http(actifs)
            http["routers"][ep] = {
                "entryPoints": [ep],
                "rule": "PathPrefix(`/`)",
                "priority": 1,
                "service": "pool",
                **tls,
            }
            for i, r in enumerate(lb.reglesL7 or []):
                conditions = []
                if r.hote:
                    conditions.append(f"Host(`{r.hote}`)")
                if r.chemin:
                    conditions.append(f"PathPrefix(`{prefixe(r.chemin)}`)")
                if e := entete(r.entete):
                    conditions.append(f"Header(`{e[0]}`, `{e[1]}`)")
                if not conditions:
                    continue
                cible = cible_regle(lb, r.cible)
                membres = [p for p in actifs if p.targetId == cible]
                nom_svc = f"regle-{i}" if membres else "pool"
                if membres:
                    http["services"][nom_svc] = service_http(membres)
                routeur = {
                    "entryPoints": [ep],
                    "rule": " && ".join(conditions),
                    "priority": 10_000 - i,  # la première règle qui correspond l'emporte
                    "service": nom_svc,
                    **tls,
                }
                if cible == REFUS:  # aucune adresse admise : 403
                    http["middlewares"] = {
                        REFUS: {"ipAllowList": {"sourceRange": ["255.255.255.255/32"]}}
                    }
                    routeur["middlewares"] = [REFUS]
                http["routers"][f"{ep}-regle-{i}"] = routeur
    return {k: v for k, v in (("http", http), ("tcp", tcp), ("udp", udp)) if v["routers"]}
