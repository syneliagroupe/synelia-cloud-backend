"""Magnum : clusters et pools Kubernetes."""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable
from typing import Any

from synelia_kernel import erreurs
from synelia_kernel.ids import nouvel_id

logger = logging.getLogger(__name__)

# Groupes de nœuds : 1.9 ; pool à 0 nœud : 1.10. Les labels et taints par groupe n'arrivent
# qu'en 1.14 (Magnum 2026) : non portés ici.
_MICROVERSION = {"OpenStack-API-Version": "container-infra 1.10"}
_ATTENTE_S = 3600.0
_SONDE_S = 10.0
_GRACE_ECHEC_S = 60.0  # un `*_FAILED` d'avant l'opération reste lisible le temps qu'elle parte


class MagnumSimule:
    def creer_cluster(self, **kw: Any) -> dict[str, Any]:
        return {"id": f"k8s-{nouvel_id()[:8]}", "statut": "CREATE_COMPLETE"}

    def regler_pool(self, cluster_id: str, pool: Any, connus: list[str]) -> None:
        return None

    def supprimer_pool(self, cluster_id: str, nom: str, connus: list[str]) -> None:
        return None

    def monter_version(self, cluster_id: str, version: str) -> None:
        return None

    def versions(self) -> list[str] | None:
        return None

    def supprimer_cluster(self, cluster_id: str) -> None:
        return None

    def cluster_statut(self, cluster_id: str) -> str:
        return "CREATE_COMPLETE"

    def cluster_nodes(self, cluster_id: str) -> list[dict[str, Any]]:
        return []


class MagnumOpenStack(MagnumSimule):
    def _c(self):
        from synelia_openstack.fabrique import connexion_magnum

        return connexion_magnum()

    def _modele_tpl(self, c) -> Any:
        """Un seul modèle public existe sur ce lab (`k8s-capi`) ; on prend le premier."""
        tpl = next(iter(c.container_infra.cluster_templates()), None)
        if tpl is None:
            raise RuntimeError("Aucun modèle de cluster Magnum disponible.")
        return tpl

    def creer_cluster(self, **kw: Any) -> dict[str, Any]:
        c = self._c()
        # Sans modèle à la version demandée, celui du lab : la version réellement posée est
        # rendue à l'appelant, qui l'affiche à la place de la demande.
        tpl = self._modele_de_version(c, kw.get("version") or "") or self._modele_tpl(c)
        modele_id = tpl.id
        # Le driver CAPI lit `kube_tag` dans les labels du CLUSTER (avec une valeur
        # par défaut obsolète s'ils sont absents) : on hérite ceux du modèle, qui
        # suivent la version Kubernetes réellement bakée dans l'image (`v1.33.12`).
        etiquettes = dict(getattr(tpl, "labels", None) or {})
        # Provider Octavia réellement activé sur le cloud cible. Le driver CAPI
        # (`magnum_cluster_api/utils.py`) défaut à `amphorav2` — provider VEXXHOST
        # absent d'un Octavia vanilla : chaque `Service type=LoadBalancer` échoue
        # alors en 400 « Provider 'amphorav2' is not enabled » (constaté en direct
        # sur ce lab, où seul `amphora` est activé). Surchargeable par label de
        # modèle, ou par `SYNELIA_PAAS_OCTAVIA_PROVIDER`.
        etiquettes.setdefault(
            "octavia_provider", os.environ.get("SYNELIA_PAAS_OCTAVIA_PROVIDER", "amphora")
        )
        # Le premier pool est le groupe par défaut du cluster ; les suivants sont des groupes
        # ajoutés une fois le cluster actif (`regler_pool`).
        pools = kw.get("pools") or []
        flavor = self._flavor(c, pools[0]) if pools else None
        if pools:
            etiquettes["boot_volume_size"] = str(pools[0].disque_go)
        attrs: dict[str, Any] = {
            "name": kw["nom"],
            "cluster_template_id": modele_id,
            "master_count": kw.get("master_count", 1),
            "node_count": max(1, pools[0].noeuds if pools else 1),
            "create_timeout": 60,
            "labels": etiquettes,
        }
        # Le modèle public fixe un réseau par défaut (`demo-net`) : on le remplace par le
        # réseau réel de l'Espace Cloud cible, sinon le cluster atterrit sur le mauvais réseau.
        if kw.get("reseau_id"):
            attrs["fixed_network"] = kw["reseau_id"]
        if kw.get("cle_ssh"):
            attrs["keypair"] = kw["cle_ssh"]
        if flavor:
            attrs["flavor_id"] = flavor
        cl = c.container_infra.create_cluster(**attrs)
        return {"id": cl.id, "statut": cl.status, "version": _version(tpl)}

    # ── versions ─────────────────────────────────────────────────────────
    def _modele_de_version(self, c: Any, version: str) -> Any | None:
        return next(
            (
                t
                for t in c.container_infra.cluster_templates()
                if version and _version(t) == version
            ),
            None,
        )

    def versions(self) -> list[str] | None:
        trouvees = {_version(t) for t in self._c().container_infra.cluster_templates()} - {""}
        return sorted(trouvees, key=lambda x: [int(n) for n in re.findall(r"\d+", x)])

    def monter_version(self, cluster_id: str, version: str) -> None:
        c = self._c()
        tpl = self._modele_de_version(c, version)
        if tpl is None:
            raise erreurs.validation(
                f"Kubernetes {version} n'est pas proposé par ce socle.",
                {"version": f"Disponibles : {', '.join(self.versions() or []) or 'aucune'}."},
            )
        cl = self._api(c, "GET", f"/clusters/{cluster_id}")
        if cl.get("cluster_template_id") != tpl.id:
            self._api(
                c,
                "POST",
                f"/clusters/{cluster_id}/actions/upgrade",
                {"cluster_template": tpl.id, "max_batch_size": 1},
            )

        def fini() -> bool:
            x = self._api(c, "GET", f"/clusters/{cluster_id}")
            _refuser_echec(x)
            return x.get("cluster_template_id") == tpl.id and _complet(x)

        self._attendre(fini, "La montée de version")

    # ── pools : groupes de nœuds ─────────────────────────────────────────
    def _api(self, c: Any, methode: str, chemin: str, corps: Any = None) -> Any:
        """Appel REST direct : le SDK ne connaît pas les groupes de nœuds, et ses `upgrade` et
        `resize` lisent mal la réponse."""
        from openstack import exceptions

        from synelia_openstack.erreurs import traduire

        try:
            r = c.container_infra.request(chemin, methode, json=corps, headers=_MICROVERSION)
            exceptions.raise_from_response(r)
        except Exception as exc:  # noqa: BLE001
            nom = type(exc).__name__
            if nom in {"NotFoundException", "ResourceNotFound"}:
                raise erreurs.introuvable("Cluster ou pool Magnum", chemin) from None
            raise traduire(exc, "Cluster Kubernetes") from None
        return r.json() if r.content else None

    def _attendre(self, fini: Callable[[], bool], quoi: str) -> None:
        debut = time.monotonic()
        while (ecoule := time.monotonic() - debut) < _ATTENTE_S:
            try:
                if fini():
                    return
            except _Echec as exc:
                if ecoule >= _GRACE_ECHEC_S:
                    raise erreurs.amont_indisponible(
                        "magnum", f"{quoi} a échoué : {exc or 'sans raison donnée'}"
                    ) from None
            except erreurs.AppError as exc:
                # Une lecture ratée n'est pas un échec de l'opération (Magnum répond 504 par
                # moments sur ce lab) : on relit.
                logger.debug("sondage Magnum impossible : %s", exc)
            time.sleep(_SONDE_S)
        raise erreurs.amont_indisponible(
            "magnum", f"{quoi} n'est pas terminée après {int(_ATTENTE_S / 60)} min ; relancez."
        )

    def _groupes(self, c: Any, cluster_id: str) -> list[dict[str, Any]]:
        r = self._api(c, "GET", f"/clusters/{cluster_id}/nodegroups")
        return [g for g in r["nodegroups"] if g.get("role") != "master"]

    def _groupe(self, c: Any, cluster_id: str, nom: str, connus: list[str]) -> dict | None:
        """Le groupe de nœuds d'un pool : celui de son nom, sinon le groupe par défaut quand
        c'est le seul pool connu du portail qui n'a pas de groupe à son nom."""
        groupes = self._groupes(c, cluster_id)
        noms = {g["name"] for g in groupes}
        if nom in noms:
            return next(g for g in groupes if g["name"] == nom)
        sans_groupe = [x for x in connus if x not in noms]
        if nom not in sans_groupe:
            return None  # pool nouveau
        if sans_groupe != [nom]:
            raise erreurs.conflit(
                "Ces pools partagent le même groupe de nœuds Magnum et ne se règlent pas "
                f"séparément : {', '.join(sans_groupe)}.",
                code="pools_confondus",
            )
        return next((g for g in groupes if g.get("is_default")), None)

    def _flavor(self, c: Any, pool: Any) -> str | None:
        """Le flavor nommé, sinon le plus petit flavor public qui contient la taille demandée."""
        publics = [f for f in c.compute.flavors() if f.is_public]
        for f in publics:
            if pool.gabarit_id in (f.id, f.name):
                return f.id
        assez = [f for f in publics if f.vcpus >= pool.vcpu and f.ram >= pool.ram_go * 1024]
        if not assez:
            raise erreurs.validation(
                f"Aucun gabarit de ce socle n'offre {pool.vcpu} vCPU et {pool.ram_go} Go.",
                {"flavor": "Choisissez une taille plus petite."},
            )
        return min(assez, key=lambda f: (f.vcpus, f.ram)).id

    def regler_pool(self, cluster_id: str, pool: Any, connus: list[str]) -> None:
        c, nom = self._c(), pool.nom
        g = self._groupe(c, cluster_id, nom, connus)
        if g and g["status"] == "CREATE_FAILED" and not g.get("is_default"):
            self._supprimer_groupe(c, cluster_id, g["uuid"])
            g = None
        if g is None:
            g = self._api(
                c,
                "POST",
                f"/clusters/{cluster_id}/nodegroups",
                {
                    "name": nom,
                    "role": "worker",
                    "node_count": pool.noeuds,
                    "flavor_id": self._flavor(c, pool),
                    "labels": {"boot_volume_size": str(pool.disque_go)},
                    "merge_labels": True,
                },
            )
            cle = nom  # l'UUID rendu à la création peut ne pas être celui enregistré
        else:
            cle = g["uuid"]
            if g["node_count"] != pool.noeuds or g["status"].endswith("FAILED"):
                self._redimensionner(c, cluster_id, cle, pool.noeuds)
        self._attendre_groupe(c, cluster_id, cle, pool.noeuds)

    def _redimensionner(self, c: Any, cluster_id: str, groupe: str, n: int) -> None:
        self._api(
            c,
            "POST",
            f"/clusters/{cluster_id}/actions/resize",
            {"node_count": n, "nodegroup": groupe},
        )

    def _attendre_groupe(self, c: Any, cluster_id: str, groupe: str, n: int) -> None:
        def fini() -> bool:
            g = self._api(c, "GET", f"/clusters/{cluster_id}/nodegroups/{groupe}")
            _refuser_echec(g)
            return g["node_count"] == n and _complet(g) and serveurs_la(g["name"])

        def serveurs_la(nom: str) -> bool:
            # Le pilote Cluster API dit parfois `UPDATE_COMPLETE` avant d'avoir créé le serveur
            # demandé. Le pilote Heat nomme autrement ses serveurs : rien à compter, on le croit.
            vus = [s for s in self.cluster_nodes(cluster_id) if f"-{nom}-" in s["nom"]]
            return not vus or [s["statut"] for s in vus] == ["ACTIVE"] * n

        self._attendre(fini, "L'opération sur le pool")

    def supprimer_pool(self, cluster_id: str, nom: str, connus: list[str]) -> None:
        c = self._c()
        g = self._groupe(c, cluster_id, nom, connus)
        if g is None:
            return
        if g.get("is_default"):
            # Magnum refuse de supprimer le groupe par défaut : vide, il ne coûte rien.
            if g["node_count"]:
                self._redimensionner(c, cluster_id, g["uuid"], 0)
                self._attendre_groupe(c, cluster_id, g["uuid"], 0)
            return
        self._supprimer_groupe(c, cluster_id, g["uuid"])

    def _supprimer_groupe(self, c: Any, cluster_id: str, groupe: str) -> None:
        self._api(c, "DELETE", f"/clusters/{cluster_id}/nodegroups/{groupe}")

        def fini() -> bool:
            for g in self._groupes(c, cluster_id):
                if g["uuid"] == groupe:
                    _refuser_echec(g)
                    return False
            return True

        self._attendre(fini, "La suppression du pool")

    def supprimer_cluster(self, cluster_id: str) -> None:
        """Rend la main une fois le cluster vraiment parti : ses load balancers et ses IP tiennent
        le routeur de l'Espace, et un échec tardif de Magnum passerait inaperçu."""
        infra = self._c().container_infra
        infra.delete_cluster(cluster_id, ignore_missing=True)

        def fini() -> bool:
            cl = infra.find_cluster(cluster_id, ignore_missing=True)
            if cl is not None:
                _refuser_echec({"status": cl.status or "", "status_reason": cl.status_reason})
            return cl is None

        self._attendre(fini, "La suppression du cluster")

    def cluster_statut(self, cluster_id: str) -> str:
        """Statut Magnum réel du cluster (`CREATE_COMPLETE`, `CREATE_FAILED`,
        `UPDATE_IN_PROGRESS`…) — `DELETE_COMPLETE` si Magnum ne le connaît plus du tout
        (supprimé hors bande) : même garde que `ComputeOpenStack.statut_serveur` pour Nova."""
        c = self._c()
        cl = c.container_infra.find_cluster(cluster_id, ignore_missing=True)
        return str(cl.status) if cl else "DELETE_COMPLETE"

    def cluster_nodes(self, cluster_id: str) -> list[dict[str, Any]]:
        """VM Nova réelles (masters + workers) derrière un cluster — retrouvées par la
        convention de nommage du driver CAPI (`<stack_id>-...`), pas par
        `node_addresses`/`master_addresses` : ces deux champs restent vides tant que la tâche
        périodique de synchronisation Magnum n'a pas abouti, y compris pour un cluster dont les
        VM tournent déjà réellement (même contournement que `_adresse_api_repli` dans
        `k8s_workload.py`, vérifié en direct sur ce lab). `[]` si le cluster est introuvable ou
        n'a pas encore de stack Heat (cluster tout juste soumis, avant que Magnum n'ait
        provisionné la moindre VM)."""
        c = self._c()
        cl = c.container_infra.find_cluster(cluster_id, ignore_missing=True)
        if cl is None or not cl.stack_id:
            return []
        prefixe = f"{cl.stack_id}-"
        noeuds = []
        for s in c.compute.servers(details=True):
            if not s.name or not s.name.startswith(prefixe):
                continue
            flavor = s.flavor
            vcpu = getattr(flavor, "vcpus", None)
            if vcpu is None and isinstance(flavor, dict):
                vcpu = flavor.get("vcpus")
            noeuds.append(
                {"id": s.id, "nom": s.name, "vcpu": int(vcpu or 0), "statut": str(s.status)}
            )
        return noeuds


class _Echec(Exception):
    """L'amont dit que l'opération a échoué (`*_FAILED`)."""


def _refuser_echec(x: dict[str, Any]) -> None:
    if str(x.get("status")).endswith("FAILED"):
        raise _Echec(x.get("status_reason") or "")


def _complet(x: dict[str, Any]) -> bool:
    return str(x.get("status")).endswith("COMPLETE")


def _version(modele: Any) -> str:
    return str((getattr(modele, "labels", None) or {}).get("kube_tag") or "").removeprefix("v")
