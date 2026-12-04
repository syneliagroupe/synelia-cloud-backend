"""Port `PiloteKubernetes` : un cluster Kubernetes dans un Espace.

- **OpenStack** — Magnum (driver Cluster API) : le cloud fabrique et répare le cluster.
- **Proxmox** — décision du 2026-12-04, « le plus simple » : des VM clonées d'un gabarit
  Linux, k3s installé par l'agent QEMU (un serveur, ou trois en etcd embarqué pour le mode HA,
  puis les workers). Pas d'auto-réparation ni de mise à jour pilotée : le portail crée,
  observe et supprime ; Cluster API + Talos reste l'option si l'offre grandit.

`statut` parle le vocabulaire Magnum (`CREATE_COMPLETE`, `*_IN_PROGRESS`, `*_FAILED`,
`DELETE_COMPLETE`) : c'est celui que le module `kubernetes` traduit déjà. Les pools de workers
ajoutés après la création restent des lignes du portail, sur les deux clouds.
"""

from __future__ import annotations

from dataclasses import dataclass, field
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


@dataclass(frozen=True)
class SpecCluster:
    nom: str
    maitres: int = 1
    pools: tuple[PoolSpec, ...] = ()
    reseau_id: str | None = None
    cidr: str | None = None  # réseau de l'Espace : ouvert entre nœuds sur Proxmox
    cle_ssh: str | None = None  # paire Nova (OpenStack)
    cles_ssh_publiques: tuple[str, ...] = ()
    etiquettes: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class PiloteKubernetes(Protocol):
    type: str
    est_reel: bool
    capacites: frozenset[str]

    def creer(self, spec: SpecCluster) -> dict[str, str]: ...  # {"id", "statut"}
    def statut(self, cluster_id: str) -> str: ...
    def supprimer(self, cluster_id: str) -> None: ...  # idempotent
    def kubeconfig(self, cluster_id: str) -> str | None: ...  # YAML admin, None si simulé


class KubernetesMagnum:
    """Magnum réel ou simulé (`synelia_openstack.magnum`), selon le mode du processus."""

    capacites = frozenset({K8S})

    def __init__(self, magnum: Any, type_: str) -> None:
        self._m, self.type = magnum, type_
        self.est_reel = type_ == "openstack"

    def creer(self, spec: SpecCluster) -> dict[str, str]:
        return self._m.creer_cluster(
            nom=spec.nom,
            pools=[{"nom": p.nom, "nodes": p.noeuds, "flavor": p.gabarit_id} for p in spec.pools],
            master_count=spec.maitres,
            reseau_id=spec.reseau_id,
            cle_ssh=spec.cle_ssh,
        )

    def statut(self, cluster_id: str) -> str:
        return self._m.cluster_statut(cluster_id)

    def supprimer(self, cluster_id: str) -> None:
        self._m.supprimer_cluster(cluster_id)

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
