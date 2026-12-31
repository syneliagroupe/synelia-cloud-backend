"""Vider puis supprimer l'Espace d'un essai de mise en service, retrouvé par son seul code.

L'essai a son propre domaine Keystone (`org-<code>`, code tiré au hasard) : tout ce qui vit dans
les projets de ce domaine est à lui, et à lui seul. Ce que la plateforme crée hors de ce domaine
(cluster Magnum, images d'instantané) porte le code pour nom."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from synelia_kernel import erreurs

from synelia_openstack.erreurs import traduire


def _attendre_vide(lire: Callable[[], Any], quoi: str, delai_s: float) -> None:
    fin = time.monotonic() + delai_s
    while lire():
        if time.monotonic() > fin:
            raise erreurs.amont_indisponible("openstack", f"{quoi} non supprimé à temps.")
        time.sleep(5)


def vider(code: str) -> None:
    if not code.startswith("essai-"):
        raise ValueError(f"« {code} » n'est pas un essai")
    try:
        _vider(code)
    except erreurs.AppError:
        raise
    except Exception as exc:
        raise traduire(exc, "Espace d'essai") from exc


def _vider(code: str) -> None:
    from synelia_openstack.fabrique import connexion, connexion_magnum

    c = connexion()
    if c.has_service("container-infra"):
        clusters = connexion_magnum().container_infra
        if cl := clusters.find_cluster(code, ignore_missing=True):
            clusters.delete_cluster(cl.id, ignore_missing=True)
            _attendre_vide(
                lambda: clusters.find_cluster(code, ignore_missing=True), "Cluster d'essai", 1500
            )
    for image in [i for i in c.image.images(name=code) if i.name == code]:
        c.image.delete_image(image.id, ignore_missing=True)
    c.compute.delete_keypair(code, ignore_missing=True)
    domaine = c.identity.find_domain(f"org-{code}", ignore_missing=True)
    if domaine is None:
        return
    for p in [p for p in c.identity.projects(domain_id=domaine.id) if p.domain_id == domaine.id]:
        _vider_projet(c, p.id)
    for u in [u for u in c.identity.users(domain_id=domaine.id) if u.domain_id == domaine.id]:
        for cle in list(c.compute.keypairs(user_id=u.id)):
            c.compute.delete_keypair(cle.name, user_id=u.id)
    # Keystone refuse de supprimer un domaine actif ; ses projets et comptes partent avec lui.
    c.identity.update_domain(domaine.id, is_enabled=False)
    c.identity.delete_domain(domaine.id, ignore_missing=True)


def _vider_projet(c: Any, projet: str) -> None:
    from synelia_openstack.block_storage import BlockStorageOpenStack
    from synelia_openstack.compute import ComputeOpenStack
    from synelia_openstack.identite import IdentiteOpenStack, insister

    def siens(liste: Any) -> list[Any]:
        """Relus un à un : un amont qui ignorerait le filtre rendrait ceux de tout le monde."""
        return [x for x in liste if x.project_id == projet]

    if c.has_service("load-balancer"):

        def lbs() -> list[Any]:
            return siens(c.load_balancer.load_balancers(project_id=projet))

        for lb in lbs():
            # Octavia refuse de supprimer ce qu'il est encore en train de construire.
            insister(
                c.load_balancer.delete_load_balancer,
                lb.id,
                cascade=True,
                ignore_missing=True,
                delai_s=900,
            )
        _attendre_vide(lbs, "Répartiteur d'essai", 600)
    for ip in siens(c.network.ips(project_id=projet)):
        c.network.delete_ip(ip.id, ignore_missing=True)
    for s in siens(c.compute.servers(all_projects=True, project_id=projet)):
        ComputeOpenStack().supprimer_serveur(s.id)
    if c.has_service("block-storage"):
        cinder = BlockStorageOpenStack()
        filtre = {"all_projects": True, "project_id": projet}
        for s in siens(c.block_storage.snapshots(**filtre)):
            cinder.supprimer_snapshot(s.id)
        for v in siens(c.block_storage.volumes(**filtre)):
            cinder.supprimer(v.id)
    for r in siens(c.network.routers(project_id=projet)):
        IdentiteOpenStack().supprimer_routeur(r.id)
    for n in siens(c.network.networks(project_id=projet)):
        c.network.delete_network(n.id, ignore_missing=True)
    for g in siens(c.network.security_groups(project_id=projet)):
        c.network.delete_security_group(g.id, ignore_missing=True)
