"""Choisir un pilote : `(type de backend, port) -> pilote`, enveloppé pour l'asynchrone.

    vms = pilote(Cible("openstack", identifiants=secrets_espace), PiloteVm)
    srv = await vms.creer(spec)          # asyncio.to_thread est fait ici, une fois pour toutes

`Cible` décrit *où* l'on travaille : un backend (son type, sa configuration) et, pour une
ressource d'Espace, les identifiants de l'Espace sur ce backend. Phase 4 : la cible vient de la
ligne `Backend` et du placement de l'Espace ; d'ici là, `cible_par_defaut()` lit les réglages.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from synelia_kernel import erreurs

from synelia_fournisseurs import vm as v
from synelia_fournisseurs.espace import PiloteEspace
from synelia_fournisseurs.reseau import PiloteReseau


@dataclass(frozen=True)
class Cible:
    type: str  # "openstack" | "proxmox" | "simule"
    config: Any = None  # ConfigProxmox… ; rien pour OpenStack (réglages du processus)
    identifiants: dict[str, Any] = field(default_factory=dict)


def _vm_openstack(c: Cible) -> v.PiloteVm:
    from synelia_fournisseurs.openstack import VmOpenStack

    return VmOpenStack(c.identifiants)


def _vm_proxmox(c: Cible) -> v.PiloteVm:
    from synelia_fournisseurs.proxmox import VmProxmox

    return VmProxmox(c.config)


@functools.cache
def _vm_simulee() -> v.PiloteVm:
    # Une seule instance par processus : le simulé garde l'état d'un appel à l'autre.
    from synelia_fournisseurs.simule import VmSimulee

    return VmSimulee()


def _espace_openstack(_c: Cible) -> PiloteEspace:
    from synelia_fournisseurs.openstack import EspaceOpenStack

    return EspaceOpenStack()


def _espace_proxmox(c: Cible) -> PiloteEspace:
    from synelia_fournisseurs.proxmox import EspaceProxmox

    return EspaceProxmox(c.config)


def _espace_simule(_c: Cible) -> PiloteEspace:
    from synelia_fournisseurs.simule import EspaceSimule

    return EspaceSimule()


def _reseau(c: Cible) -> PiloteReseau:
    from synelia_fournisseurs import openstack, proxmox, simule

    if c.type == "proxmox":
        return proxmox.ReseauProxmox(c.config)
    return openstack.ReseauOpenStack() if c.type == "openstack" else simule.ReseauSimule()


PILOTES: dict[tuple[str, type], Callable[[Cible], Any]] = {
    ("simule", v.PiloteVm): lambda _c: _vm_simulee(),
    ("openstack", v.PiloteVm): _vm_openstack,
    ("proxmox", v.PiloteVm): _vm_proxmox,
    ("simule", PiloteEspace): _espace_simule,
    ("openstack", PiloteEspace): _espace_openstack,
    ("proxmox", PiloteEspace): _espace_proxmox,
    **{(t, PiloteReseau): _reseau for t in ("simule", "openstack", "proxmox")},
}


class Asynchrone[P]:
    """Façade : chaque méthode du pilote devient une coroutine exécutée hors de la boucle.

    Les attributs (`type`, `est_reel`, `capacites`) restent lus tels quels."""

    def __init__(self, pilote: P) -> None:
        self.synchrone = pilote

    def __getattr__(self, nom: str) -> Any:
        attr = getattr(self.synchrone, nom)
        if not callable(attr):
            return attr

        async def appel(*args: Any, **kw: Any) -> Any:
            return await asyncio.to_thread(attr, *args, **kw)

        return appel

    def exiger(self, capacite: str, libelle: str) -> None:
        """`422 non_porte` quand ce cloud ne sait pas faire — jamais un succès creux."""
        if capacite not in self.synchrone.capacites:  # type: ignore[attr-defined]
            raise erreurs.non_porte(f"{libelle} : non disponible sur ce site.")


def pilote[P](cible: Cible, port: type[P]) -> Any:
    try:
        fabrique = PILOTES[cible.type, port]
    except KeyError:
        raise erreurs.non_porte(
            f"Le backend « {cible.type} » ne porte pas {port.__name__}."
        ) from None
    return Asynchrone(fabrique(cible))


def cible_par_defaut(identifiants: dict[str, Any] | None = None) -> Cible:
    """Le fournisseur du processus (`SYNELIA_FOURNISSEUR`), en attendant la phase 4."""
    from synelia_openstack.fabrique import mode

    return Cible(mode(), identifiants=identifiants or {})
