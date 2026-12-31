"""Pilote OpenStack : traduit le port `PiloteVm` vers `ComputeOpenStack` (Nova + Glance).

Adaptateur, pas réécriture : le code openstacksdk éprouvé en lab reste dans
`synelia_openstack.compute`. Ce module ne fait que deux choses — typer les retours et
traduire le vocabulaire Nova (statuts, gabarits) vers celui du produit.
"""

from __future__ import annotations

import ipaddress
from typing import Any

from synelia_kernel import erreurs
from synelia_openstack.block_storage import BlockStorageOpenStack
from synelia_openstack.compute import ComputeOpenStack
from synelia_openstack.identite import IdentiteOpenStack
from synelia_openstack.network import NetworkOpenStack

from synelia_fournisseurs import cloudinit
from synelia_fournisseurs import vm as v
from synelia_fournisseurs.espace import VPN, SpecEspace
from synelia_fournisseurs.reseau import IP_A_CHAUD, IP_DEDIEE, LB, LB_ALGO_AVANCE, RegleFlux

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
    instantane_memoire = False  # une image Glance ne contient que le disque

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

    def supprimer_marquees(self, marque: str) -> None:
        projet = (self._ident or {}).get("projet_id")
        # Les serveurs d'abord : ils tiennent les volumes et les membres des load balancers.
        for amont in (self._nova, NetworkOpenStack(), BlockStorageOpenStack()):
            amont.supprimer_marques(marque, projet)

    def redimensionner(self, vm_id: str, gabarit: v.Gabarit) -> None:
        self._nova.redimensionner(vm_id, gabarit.id)

    def sauvegarder(self, vm_id: str, nom: str) -> str:
        return self.instantane(vm_id, nom)  # image hors de l'hyperviseur (Glance) / simulé

    def cartes_reseau(self, vm_id: str, nombre: int) -> None:
        self._nova.cartes_reseau(vm_id, nombre)

    def instantane(self, vm_id: str, nom: str, memoire: bool = False) -> str:
        return self._nova.instantane(vm_id, nom)

    def details_instantane(self, vm_id: str, instantane_id: str) -> tuple[float, bool]:
        return self._nova.taille_image_go(instantane_id), False

    def restaurer(self, vm_id: str, instantane_id: str) -> None:
        self._nova.restaurer(vm_id, instantane_id)

    def instantane_utilisable(self, vm_id: str, instantane_id: str) -> bool:
        return self._nova.statut_image(instantane_id) == "active"

    def taille_instantane(self, vm_id: str, instantane_id: str) -> float | None:
        return self._nova.taille_image(instantane_id)

    def supprimer_instantane(self, vm_id: str, instantane_id: str) -> None:
        self._nova.supprimer_image(instantane_id)  # un instantané Nova est une image Glance

    def essayer_copie(self, vm_id: str, instantane_id: str) -> bool:
        return self._nova.essayer_image(vm_id, instantane_id)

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
        projet = a.creer_projet(domaine, f"espace-{spec.code}")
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

    def vider(self, code: str) -> None:
        from synelia_openstack.vidage import vider

        vider(code)


class ReseauOpenStack:
    type = "openstack"
    est_reel = True
    capacites = frozenset({IP_DEDIEE, IP_A_CHAUD, LB, LB_ALGO_AVANCE})

    def __init__(self) -> None:
        self._id = IdentiteOpenStack()
        self._net = NetworkOpenStack()

    def creer_reseau(self, espace: dict[str, str], nom: str, cidr: str) -> dict[str, str]:
        r = self._id.creer_reseau_secondaire(espace.get("projet_id"), nom, cidr)
        return {"reseau_id": r["reseau_id"], "sous_reseau_id": r.get("sous_reseau_id") or ""}

    def supprimer_reseau(self, reseau_id: str) -> None:
        self._id.supprimer_reseau_secondaire(reseau_id)

    def reseau_existe(self, reseau_id: str) -> bool | None:
        return self._id.details_reseau_secondaire(reseau_id) is not None

    def creer_groupe(self, espace: dict[str, str], nom: str, description: str | None) -> str:
        return self._net.creer_groupe(nom, description, espace.get("projet_id"))

    def supprimer_groupe(self, groupe_id: str) -> None:
        self._net.supprimer_groupe(groupe_id)

    def groupe_existe(self, groupe_id: str) -> bool | None:
        return self._net.details_groupe(groupe_id) is not None

    def ajouter_regle(self, groupe_id: str, regle: RegleFlux) -> str:
        return self._net.ajouter_regle_securite(groupe_id, **regle_neutron(regle))

    def supprimer_regle(self, groupe_id: str, regle_id: str) -> None:
        self._net.supprimer_regle_securite(regle_id)

    def attacher_groupe(self, groupe_id: str, vm_id: str) -> None:
        self._net.attacher_groupe_serveur(groupe_id, vm_id)

    def detacher_groupe(self, groupe_id: str, vm_id: str) -> None:
        self._net.detacher_groupe_serveur(groupe_id, vm_id)

    ip_depuis_plages = False  # Neutron alloue l'IP flottante sur son réseau externe

    def reserver_ip(self, espace: dict[str, str], adresse: str | None) -> dict[str, str | None]:
        fip = self._id.creer_ip_flottante(espace.get("projet_id"))
        return {"id": fip["id"], "adresse": fip.get("adresse")}

    def liberer_ip(self, ip_id: str) -> None:
        self._id.supprimer_ip_flottante(ip_id)

    def associer_ip(self, ip_id: str, vm_id: str) -> None:
        if self._id.associer_ip_flottante(ip_id, vm_id) is None:
            raise erreurs.amont_indisponible(
                "neutron", "La machine n'a aucun port réseau où poser l'IP publique."
            )

    def dissocier_ip(self, ip_id: str, vm_id: str | None) -> None:
        self._id.dissocier_ip_flottante(ip_id)


def regle_neutron(regle: RegleFlux) -> dict[str, object]:
    """Une règle du produit en attributs Neutron. Sans elle, un groupe créé par l'API n'avait
    aucun effet réel (constaté en direct : un port « refusé » restait joignable)."""
    port_min = port_max = None
    protocole = None if regle.protocole == "any" else regle.protocole
    if regle.ports and protocole in ("tcp", "udp"):
        lo, _, hi = regle.ports.partition("-")
        port_min, port_max = int(lo), int(hi or lo)
    attrs: dict[str, object] = {
        "direction": "ingress" if regle.direction == "in" else "egress",
        "protocol": protocole,
        "port_range_min": port_min,
        "port_range_max": port_max,
        "ethertype": "IPv4",
    }
    try:
        ipaddress.ip_network(regle.cible, strict=False)
        attrs["remote_ip_prefix"] = regle.cible
    except ValueError:
        attrs["remote_group_id"] = regle.cible  # un autre groupe, par son id Neutron
    return attrs
