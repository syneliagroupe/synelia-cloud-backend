"""Port `PiloteKubernetes` : un cluster Kubernetes dans un Espace.

- **OpenStack** — Magnum (driver Cluster API) : le cloud fabrique et répare le cluster. Un pool
  est un groupe de nœuds Magnum, une montée de version un changement de modèle de cluster.
- **Proxmox** — décision du 2026-12-04, « le plus simple » : des VM clonées d'un gabarit
  Linux, k3s installé par l'agent QEMU (un serveur, ou trois en etcd embarqué pour le mode HA,
  puis les workers). Pas d'auto-réparation ; Cluster API + Talos reste l'option si l'offre
  grandit.

`statut` parle le vocabulaire Magnum (`CREATE_COMPLETE`, `*_IN_PROGRESS`, `*_FAILED`,
`DELETE_COMPLETE`) : c'est celui que le module `kubernetes` traduit déjà. Toutes les opérations
sont rejouables : un travail relancé reprend là où l'amont en est.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, runtime_checkable

K8S = "k8s"


@dataclass(frozen=True)
class PoolSpec:
    nom: str
    noeuds: int
    vcpu: int = 2
    ram_go: int = 4
    disque_go: int = 40
    gabarit_id: str | None = None  # flavor Magnum, quand le pool en nomme un
    etiquettes: tuple[str, ...] = ()  # labels Kubernetes `cle=valeur`
    marques: tuple[str, ...] = ()  # taints Kubernetes `cle=valeur:Effet`


@dataclass(frozen=True)
class SpecCluster:
    nom: str
    version: str = ""  # `1.33.0` ; vide : celle que le socle sert par défaut
    maitres: int = 1
    pools: tuple[PoolSpec, ...] = ()
    reseau_id: str | None = None
    cidr: str | None = None  # réseau de l'Espace : ouvert entre nœuds sur Proxmox
    cle_ssh: str | None = None  # paire Nova (OpenStack)
    cles_ssh_publiques: tuple[str, ...] = ()
    etiquettes: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Chart:
    depot: str
    chart: str
    version: str
    espace: str
    valeurs: dict[str, Any] = field(default_factory=dict)


# Modules installables, versions relevées le 2026-12-31.
CHARTS = {
    "traefik": Chart("https://traefik.github.io/charts", "traefik", "43.4.0", "traefik"),
    # Projet amont arrêté en mars 2026 : 4.15.1 est la dernière version publiée.
    "ingress-nginx": Chart(
        "https://kubernetes.github.io/ingress-nginx", "ingress-nginx", "4.15.1", "ingress-nginx"
    ),
    "cert-manager": Chart(
        "https://charts.jetstack.io",
        "cert-manager",
        "v1.21.3",
        "cert-manager",
        {"crds": {"enabled": True}},
    ),
    "monitoring": Chart(
        "https://prometheus-community.github.io/helm-charts",
        "kube-prometheus-stack",
        "96.14.2",
        "monitoring",
    ),
    # L'autoscaler horizontal est dans Kubernetes : il ne lui manque que les mesures.
    "autoscaler": Chart(
        "https://kubernetes-sigs.github.io/metrics-server/",
        "metrics-server",
        "3.14.0",
        "kube-system",
        {"args": ["--kubelet-insecure-tls"]},
    ),
    "argocd": Chart("https://argoproj.github.io/argo-helm", "argo-cd", "10.21.2", "argocd"),
}
MODULES_INTEGRES = frozenset({"cni"})  # posés avec le cluster, jamais retirés


def nom_k8s(nom: str) -> str:
    """Le nom d'un pool tel que Kubernetes, Magnum et Proxmox l'acceptent (RFC 1123)."""
    return re.sub(r"[^a-z0-9]+", "-", nom.lower()).strip("-")[:30].rstrip("-")


@runtime_checkable
class PiloteKubernetes(Protocol):
    type: str
    est_reel: bool
    capacites: frozenset[str]
    # Labels, taints, et changement de taille d'un pool existant (nœuds remplacés).
    pools_libres: bool

    def creer(self, spec: SpecCluster) -> dict[str, str]: ...  # {"id", "statut"[, "version"]}
    def statut(self, cluster_id: str) -> str: ...
    def supprimer(self, cluster_id: str) -> None: ...  # idempotent
    def kubeconfig(self, cluster_id: str) -> str | None: ...  # YAML admin, None si simulé
    def versions(self) -> list[str] | None: ...  # celles du socle ; None : pas de liste fermée

    # Montée de version, dans cet ordre. Chaque méthode rend la phrase affichée à l'étape.
    def sauvegarder(self, cluster_id: str, version: str) -> str: ...
    def monter_maitres(self, cluster_id: str, version: str) -> str: ...
    def monter_noeuds(self, cluster_id: str, version: str) -> str: ...

    # `connus` : les noms de tous les pools que le portail tient pour ce cluster.
    def regler_pool(
        self, cluster_id: str, spec: SpecCluster, pool: PoolSpec, connus: Sequence[str]
    ) -> None: ...  # crée le pool ou l'amène à la taille voulue
    def supprimer_pool(self, cluster_id: str, nom: str, connus: Sequence[str]) -> None: ...
    def regler_modules(
        self, cluster_id: str, voulus: Sequence[str], retires: Sequence[str]
    ) -> None: ...
    def noeuds(self, cluster_id: str) -> list[dict[str, Any]] | None: ...  # None : non mesuré


class KubernetesMagnum:
    """Magnum réel ou simulé (`synelia_openstack.magnum`), selon le mode du processus."""

    capacites = frozenset({K8S})

    def __init__(self, magnum: Any, type_: str) -> None:
        self._m, self.type = magnum, type_
        self.est_reel = type_ == "openstack"
        self.pools_libres = not self.est_reel

    def creer(self, spec: SpecCluster) -> dict[str, str]:
        return self._m.creer_cluster(
            nom=spec.nom,
            version=spec.version,
            pools=list(spec.pools),
            master_count=spec.maitres,
            reseau_id=spec.reseau_id,
            cle_ssh=spec.cle_ssh,
        )

    def statut(self, cluster_id: str) -> str:
        return self._m.cluster_statut(cluster_id)

    def supprimer(self, cluster_id: str) -> None:
        self._m.supprimer_cluster(cluster_id)

    def versions(self) -> list[str] | None:
        return self._m.versions()

    def sauvegarder(self, cluster_id: str, version: str) -> str:
        return (
            "Sans copie d'etcd : Magnum remplace les nœuds un à un, l'état passe de l'un à l'autre."
        )

    def monter_maitres(self, cluster_id: str, version: str) -> str:
        self._m.monter_version(cluster_id, version)
        return f"Control plane et workers remplacés en {version}"

    def monter_noeuds(self, cluster_id: str, version: str) -> str:
        return "Fait par Magnum avec le control plane"

    def regler_pool(
        self, cluster_id: str, spec: SpecCluster, pool: PoolSpec, connus: Sequence[str]
    ) -> None:
        self._m.regler_pool(
            cluster_id, replace(pool, nom=nom_k8s(pool.nom)), [nom_k8s(x) for x in connus]
        )

    def supprimer_pool(self, cluster_id: str, nom: str, connus: Sequence[str]) -> None:
        self._m.supprimer_pool(cluster_id, nom_k8s(nom), [nom_k8s(x) for x in connus])

    def regler_modules(
        self, cluster_id: str, voulus: Sequence[str], retires: Sequence[str]
    ) -> None:
        if not self.est_reel:
            return
        from synelia_fournisseurs.helm import appliquer

        appliquer(
            self.kubeconfig(cluster_id) or "",
            {x: CHARTS[x] for x in voulus if x in CHARTS},
            {x: CHARTS[x] for x in retires if x in CHARTS},
        )

    def noeuds(self, cluster_id: str) -> list[dict[str, Any]] | None:
        return None

    def kubeconfig(self, cluster_id: str) -> str | None:
        if not self.est_reel:
            return None
        from synelia_openstack.k8s_workload import construire_kubeconfig

        return _yaml_magnum(construire_kubeconfig(cluster_id))


def _yaml_magnum(kc: dict[str, Any]) -> str:
    cluster, utilisateur, contexte = kc["clusters"][0], kc["users"][0], kc["contexts"][0]
    return (
        "apiVersion: v1\nkind: Config\n"
        "clusters:\n"
        f"- name: {cluster['name']}\n"
        "  cluster:\n"
        f"    server: {cluster['cluster']['server']}\n"
        f"    certificate-authority-data: {cluster['cluster']['certificate-authority-data']}\n"
        "contexts:\n"
        f"- name: {contexte['name']}\n"
        "  context:\n"
        f"    cluster: {contexte['context']['cluster']}\n"
        f"    user: {contexte['context']['user']}\n"
        f"current-context: {kc['current-context']}\n"
        "users:\n"
        f"- name: {utilisateur['name']}\n"
        "  user:\n"
        f"    client-certificate-data: {utilisateur['user']['client-certificate-data']}\n"
        f"    client-key-data: {utilisateur['user']['client-key-data']}\n"
    )
