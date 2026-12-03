"""Pilote OpenStack : traduit le port `PiloteVm` vers `ComputeOpenStack` (Nova + Glance).

Adaptateur, pas réécriture : le code openstacksdk éprouvé en lab reste dans
`synelia_openstack.compute`. Ce module ne fait que deux choses — typer les retours et
traduire le vocabulaire Nova (statuts, gabarits) vers celui du produit.
"""

from __future__ import annotations

from typing import Any

from synelia_openstack.compute import ComputeOpenStack
from synelia_openstack.identite import IdentiteOpenStack

from synelia_fournisseurs import cloudinit
from synelia_fournisseurs import vm as v
from synelia_fournisseurs.espace import VPN, SpecEspace

# Statuts publics de Nova (`Server.status`) vers le port. Ce qui n'est pas listé est transitoire.
_STATUTS = {
    "ACTIVE": v.StatutVm.en_marche,
    "SHUTOFF": v.StatutVm.arretee,
    "SUSPENDED": v.StatutVm.arretee,
    "PAUSED": v.StatutVm.arretee,
    "SHELVED": v.StatutVm.arretee,
    "SHELVED_OFFLOADED": v.StatutVm.arretee,
    "ERROR": v.StatutVm.erreur,
    "DELETED": v.StatutVm.absente,
    "SOFT_DELETED": v.StatutVm.absente,
    "ABSENTE": v.StatutVm.absente,
}


def statut_nova(brut: str) -> v.StatutVm:
    return _STATUTS.get(str(brut).upper(), v.StatutVm.en_cours)


class VmOpenStack:
    type = "openstack"
    est_reel = True
    capacites = frozenset({v.INSTANTANE, v.REDIMENSIONNER, v.MIGRER, v.CONSOLE, v.JOURNAUX})

    def __init__(self, identifiants: dict[str, Any] | None = None) -> None:
        # Application credential de l'Espace (projet Keystone) ; `None` = connexion admin.
        self._ident = identifiants or None
        self._nova = ComputeOpenStack()

    def gabarits(self) -> list[v.Gabarit]:
        return [
            v.Gabarit(str(g["id"]), g["nom"], g["vcpu"], g["ramGo"], g["diskGo"])
            for g in self._nova.gabarits()
        ]

    def images(self) -> list[v.ImageOs]:
        return [v.ImageOs(str(i["id"]), i["nom"]) for i in self._nova.images()]

    def creer(self, spec: v.SpecVm) -> v.VmAmont:
        srv = self._nova.creer_serveur(
            nom=spec.nom,
            image_id=spec.image_id,
            gabarit_id=spec.gabarit.id,
            reseau_id=spec.reseau_id,
            cle_ssh=spec.cle_ssh,
            cloud_init=cloudinit.construire(list(spec.cles_ssh_publiques), spec.cloud_init),
            groupes_securite=list(spec.groupes_securite),
            identifiants=self._ident,
            org_id=spec.etiquettes.get("org"),
            espace_id=spec.etiquettes.get("espace"),
        )
        return v.VmAmont(srv["id"], statut_nova(srv["statut"]), srv.get("ip_privee"))

    # Lectures et actions en admin (comme avant le port) : seule la création se fait sous
    # l'identité de l'Espace, pour que le serveur naisse dans son projet Keystone.
    def statut(self, vm_id: str) -> v.StatutVm:
        return statut_nova(self._nova.statut_serveur(vm_id))

    def ip_privee(self, vm_id: str) -> str | None:
        return self._nova.ip_privee_serveur(vm_id)

    def action(self, vm_id: str, action: v.Action) -> None:
        self._nova.action(vm_id, action)

    def supprimer(self, vm_id: str) -> None:
        self._nova.supprimer_serveur(vm_id)

    def redimensionner(self, vm_id: str, gabarit: v.Gabarit) -> None:
        self._nova.redimensionner(vm_id, gabarit.id)

    def instantane(self, vm_id: str, nom: str) -> str:
        return self._nova.instantane(vm_id, nom)

    def restaurer(self, vm_id: str, instantane_id: str) -> None:
        self._nova.restaurer(vm_id, instantane_id)

    def instantane_utilisable(self, vm_id: str, instantane_id: str) -> bool:
        return self._nova.statut_image(instantane_id) == "active"

    def supprimer_instantane(self, vm_id: str, instantane_id: str) -> None:
        self._nova.supprimer_image(instantane_id)  # un instantané Nova est une image Glance

    def console(self, vm_id: str) -> str:
        return self._nova.console(vm_id)

    def journaux(self, vm_id: str, lignes: int = 20) -> list[str]:
        return self._nova.journaux(vm_id, lignes)

    def migrer(self, vm_id: str) -> str:
        return self._nova.migrer(vm_id)


class EspaceOpenStack:
    """Projet Keystone + quotas + réseau routé + application credential (`identite.py`)."""

    type = "openstack"
    est_reel = True
    capacites = frozenset({VPN})

    def __init__(self) -> None:
        self._id = IdentiteOpenStack()

    def creer(self, spec: SpecEspace) -> dict[str, str]:
        a = self._id
        domaine = a.creer_domaine(f"org-{spec.org_id}")
        projet = a.creer_projet(
            domaine, f"espace-{spec.code}", "RegionOne" if spec.site == "ABJ" else "GBM"
        )
        try:
            a.poser_quotas(projet, spec.vcpu, spec.ram_go, spec.stockage_to)
            r = a.creer_reseau(projet, f"{spec.code}-net", spec.cidr)
            ac = a.creer_application_credential(projet, domaine)
        except Exception:
            try:
                a.supprimer_projet(projet)
            except Exception:  # noqa: BLE001, S110 — best effort, l'erreur d'origine prime
                pass
            raise
        return {
            "projet_id": projet,
            "reseau_id": r["reseau_id"],
            "routeur_id": r["routeur_id"],
            "application_credential_id": ac["id"],
            "application_credential_secret": ac["secret"],
        }

    def supprimer(self, secrets: dict[str, str]) -> None:
        pid = secrets.get("projet_id")
        if not pid:
            return
        rid, rtid = secrets.get("reseau_id"), secrets.get("routeur_id")
        if rid and rtid:
            self._id.supprimer_reseau(rid, rtid)
        self._id.supprimer_projet(pid)
