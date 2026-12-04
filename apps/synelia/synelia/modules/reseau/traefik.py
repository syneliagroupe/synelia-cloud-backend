"""La configuration dynamique d'un répartiteur Traefik (Proxmox), telle que son fournisseur
HTTP la relit sur le portail toutes les 5 s : l'API est la seule source de vérité.

Ce qui n'est pas porté par Traefik lève `422 non_porte` à la création ou à la modification
(`exiger_porte`) plutôt que d'être ignoré : moindres connexions, hachage de source et
affinité par IP.
"""

from __future__ import annotations

from typing import Any

from synelia_contract import modeles as m
from synelia_kernel import erreurs

ALGOS = ("round_robin", "weighted")


def exiger_porte(algo: str | None, sticky: str | None) -> None:
    if algo and algo not in ALGOS:
        raise erreurs.non_porte(
            f"Répartition « {algo} » non disponible sur ce socle (Traefik : tourniquet pondéré).",
            "lb",
        )
    if sticky == "ip":
        raise erreurs.non_porte(
            "Affinité par IP non disponible sur ce socle : choisissez l'affinité par cookie.", "lb"
        )


def point_entree(protocole: str, port: int) -> str:
    return f"{'udp' if protocole == 'udp' else 'tcp'}-{port}"


def configuration(lb: m.LoadBalancer, adresses: dict[str, str]) -> dict[str, Any]:
    """`adresses` : identifiant de cible → IP privée. Une cible sans adresse connue ou en
    drainage n'est pas servie. Les membres écoutent sur le port du premier écouteur (même
    convention que le pool Octavia)."""
    port = lb.listeners[0].port if lb.listeners else 80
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
            lb_http["healthCheck"] = {"path": hc.chemin, "interval": f"{hc.intervalleS}s"}
        if lb.sticky == "cookie":
            lb_http["sticky"] = {"cookie": {"name": "synelia_lb"}}
        return {"loadBalancer": lb_http}

    adresses_l4 = [{"address": f"{adresses[p.targetId]}:{port}"} for p in actifs]
    for ln in lb.listeners:
        ep = point_entree(ln.protocole, ln.port)
        if ln.protocole == "udp":
            udp["routers"][ep] = {"entryPoints": [ep], "service": "pool"}
            udp["services"]["pool"] = {"loadBalancer": {"servers": adresses_l4}}
        elif lb.layer == "l4" or ln.protocole == "tcp":
            tcp["routers"][ep] = {"entryPoints": [ep], "rule": "HostSNI(`*`)", "service": "pool"}
            tcp["services"]["pool"] = {"loadBalancer": {"servers": adresses_l4}}
        else:
            tls = {"tls": {"certResolver": "le"}} if ln.protocole == "https" else {}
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
                    conditions.append(f"PathPrefix(`{r.chemin}`)")
                if r.entete and ":" in r.entete:
                    nom, _, valeur = r.entete.partition(":")
                    conditions.append(f"Header(`{nom.strip()}`, `{valeur.strip()}`)")
                if not conditions:
                    continue
                cible = [p for p in actifs if p.targetId == r.cible]
                nom_svc = f"regle-{i}" if cible else "pool"
                if cible:
                    http["services"][nom_svc] = service_http(cible)
                http["routers"][f"{ep}-regle-{i}"] = {
                    "entryPoints": [ep],
                    "rule": " && ".join(conditions),
                    "service": nom_svc,
                    **tls,
                }
    return {k: v for k, v in (("http", http), ("tcp", tcp), ("udp", udp)) if v["routers"]}
