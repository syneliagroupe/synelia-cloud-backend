"""Pilote simulé : un cloud en mémoire qui **retient** ce qu'on lui fait.

Indépendant de tout pilote réel (aucun héritage) : un pilote réel incomplet échoue, il ne
retombe jamais sur une donnée inventée. Et il garde l'état — une VM arrêtée reste arrêtée,
une VM supprimée devient `absente` — pour que la réconciliation à la lecture se teste sans lab.

Il sait aussi tomber en panne, au nom de la machine, pour voir les échecs sans lab :
- `panne-creation…` : la première création échoue, la reprise aboutit ;
- `panne-amont…` : la machine se crée, puis l'hyperviseur ne répond plus pour elle (`424`)."""

from __future__ import annotations

import ipaddress

from synelia_kernel import erreurs
from synelia_kernel.ids import nouvel_id
from synelia_kernel.marque import marque_courante, porte
from synelia_openstack.compute import GABARITS, IMAGES

from synelia_fournisseurs import vm as v
from synelia_fournisseurs.espace import SpecEspace
from synelia_fournisseurs.reseau import IP_A_CHAUD, IP_DEDIEE, LB, LB_ALGO_AVANCE, RegleFlux


class VmSimulee:
    type = "simule"
    est_reel = False
    # Le simulé sait tout ; `cible_espace` retire ce que le type du backend imité ne porte pas.
    capacites = frozenset(
        {v.INSTANTANE, v.REDIMENSIONNER, v.MIGRER, v.CONSOLE, v.JOURNAUX, v.TAILLE_LIBRE}
    )
    instantane_memoire = False

    def __init__(self) -> None:
        self._vms: dict[str, dict] = {}
        self._supprimees: set[str] = set()
        self._instantanes: dict[str, str] = {}  # instantané -> vm
        self._creations_ratees: set[str] = set()

    def _joindre(self, vm_id: str) -> dict:
        vm = self._vm(vm_id)
        if vm.get("nom", "").startswith("panne-amont"):
            raise erreurs.amont_indisponible("hyperviseur")
        return vm

    def _vm(self, vm_id: str) -> dict:
        # Une VM inconnue de ce processus a été créée par un autre (graine sur un port privé,
        # autre instance serverless de la démo publique) : on l'adopte plutôt que de la
        # déclarer absente, ce que la réconciliation traduirait en suppression. Seule une VM
        # supprimée ici est absente.
        if vm_id in self._supprimees:
            raise erreurs.introuvable("Machine virtuelle", vm_id)
        return self._vms.setdefault(
            vm_id, {"statut": v.StatutVm.en_marche, "ip": "10.0.0.250", "gabarit": None}
        )

    def gabarits(self) -> list[v.Gabarit]:
        return [v.Gabarit(g["id"], g["nom"], g["vcpu"], g["ramGo"], g["diskGo"]) for g in GABARITS]

    def images(self) -> list[v.ImageOs]:
        return [v.ImageOs(i["id"], i["nom"]) for i in IMAGES]

    def creer(self, spec: v.SpecVm) -> v.VmAmont:
        if spec.nom.startswith("panne-creation") and spec.nom not in self._creations_ratees:
            self._creations_ratees.add(spec.nom)
            raise erreurs.amont_indisponible("hyperviseur", "Capacité insuffisante sur l'hôte.")
        vm_id = f"srv-{nouvel_id()[-12:]}"  # la tête d'un UUIDv7 est l'horloge : collisions
        ip = f"10.0.0.{len(self._vms) % 250 + 2}"
        self._vms[vm_id] = {
            "nom": spec.nom,
            "statut": v.StatutVm.en_marche,
            "ip": ip,
            "gabarit": spec.gabarit,
            "marque": marque_courante.get(),
        }
        return v.VmAmont(vm_id, v.StatutVm.en_marche, ip)

    def statut(self, vm_id: str) -> v.StatutVm:
        if vm_id in self._supprimees:
            return v.StatutVm.absente
        return self._vm(vm_id)["statut"]

    def ip_privee(self, vm_id: str) -> str | None:
        return self._vm(vm_id)["ip"]

    def action(self, vm_id: str, action: v.Action) -> None:
        cible = v.StatutVm.arretee if action == "arret" else v.StatutVm.en_marche
        self._joindre(vm_id)["statut"] = cible

    def supprimer(self, vm_id: str) -> None:
        self._vms.pop(vm_id, None)  # idempotent, comme Nova et Proxmox
        self._supprimees.add(vm_id)

    def supprimer_marquees(self, marque: str) -> None:
        for vm_id in [i for i, x in self._vms.items() if porte(x.get("marque"), marque)]:
            self.supprimer(vm_id)

    def redimensionner(self, vm_id: str, gabarit: v.Gabarit) -> None:
        self._vm(vm_id)["gabarit"] = gabarit

    def sauvegarder(self, vm_id: str, nom: str) -> str:
        return self.instantane(vm_id, nom)  # image hors de l'hyperviseur (Glance) / simulé

    def cartes_reseau(self, vm_id: str, nombre: int) -> None:
        self._joindre(vm_id)["cartes"] = nombre

    def details_instantane(self, vm_id: str, instantane_id: str) -> tuple[float, bool]:
        gabarit = self._vm(vm_id)["gabarit"]
        return float(gabarit.disque_go if gabarit else 0), False

    def instantane(self, vm_id: str, nom: str, memoire: bool = False) -> str:
        self._vm(vm_id)
        ref = f"snap-{nouvel_id()[-12:]}"  # même raison que `creer`
        self._instantanes[ref] = vm_id
        return ref

    def restaurer(self, vm_id: str, instantane_id: str) -> None:
        if self._instantanes.get(instantane_id) != vm_id:
            raise erreurs.introuvable("Instantané", instantane_id)

    def instantane_utilisable(self, vm_id: str, instantane_id: str) -> bool:
        return self._instantanes.get(instantane_id) == vm_id

    def taille_instantane(self, vm_id: str, instantane_id: str) -> float | None:
        return 4.0

    def supprimer_instantane(self, vm_id: str, instantane_id: str) -> None:
        self._instantanes.pop(instantane_id, None)

    def essayer_copie(self, vm_id: str, instantane_id: str) -> bool:
        self._joindre(vm_id)
        self.restaurer(vm_id, instantane_id)  # refuse une copie inconnue
        return True

    def console(self, vm_id: str) -> str:
        self._joindre(vm_id)
        return f"https://console.synelia.cloud/novnc/{vm_id}"

    def journaux(self, vm_id: str, lignes: int = 20) -> list[str]:
        self._joindre(vm_id)
        return [f"[cloud-init] ligne {i} — démarrage nominal" for i in range(1, lignes + 1)]

    def migrer(self, vm_id: str) -> str:
        self._vm(vm_id)
        return "hote-simule-2"


class EspaceSimule:
    type = "simule"
    est_reel = False
    capacites = frozenset({"vpn"})

    def creer(self, spec: SpecEspace) -> dict[str, str]:
        ipaddress.ip_network(spec.cidr)
        return {
            "projet_id": f"proj-{nouvel_id()[:8]}",
            "reseau_id": f"net-{nouvel_id()[:8]}",
            "routeur_id": f"rtr-{nouvel_id()[:8]}",
            "application_credential_id": f"ac-{nouvel_id()[:8]}",
            "application_credential_secret": nouvel_id(),
        }

    def supprimer(self, secrets: dict[str, str]) -> None:
        return None

    def vider(self, code: str) -> None:
        return None  # les VM simulées partent par leur marque


class ReseauSimule:
    """Sans état : les tests du module réseau patchent déjà l'amont là où ils ont besoin."""

    type = "simule"
    est_reel = False
    capacites = frozenset({IP_DEDIEE, IP_A_CHAUD, LB, LB_ALGO_AVANCE})

    def creer_reseau(self, espace: dict[str, str], nom: str, cidr: str) -> dict[str, str]:
        ipaddress.ip_network(cidr)
        return {"reseau_id": f"net-{nouvel_id()[:8]}", "sous_reseau_id": f"sub-{nouvel_id()[:8]}"}

    def supprimer_reseau(self, reseau_id: str) -> None:
        return None

    def reseau_existe(self, reseau_id: str) -> bool | None:
        return None

    def creer_groupe(self, espace: dict[str, str], nom: str, description: str | None) -> str:
        return f"sg-{nouvel_id()[:8]}"

    def supprimer_groupe(self, groupe_id: str) -> None:
        return None

    def groupe_existe(self, groupe_id: str) -> bool | None:
        return None

    def ajouter_regle(self, groupe_id: str, regle: RegleFlux) -> str:
        return f"sgr-{nouvel_id()[:8]}"

    def supprimer_regle(self, groupe_id: str, regle_id: str) -> None:
        return None

    def attacher_groupe(self, groupe_id: str, vm_id: str) -> None:
        return None

    def detacher_groupe(self, groupe_id: str, vm_id: str) -> None:
        return None

    ip_depuis_plages = False

    def reserver_ip(self, espace: dict[str, str], adresse: str | None) -> dict[str, str | None]:
        return {"id": f"fip-{nouvel_id()[:8]}", "adresse": None}  # l'appelant numérote

    def liberer_ip(self, ip_id: str) -> None:
        return None

    def associer_ip(self, ip_id: str, vm_id: str) -> None:
        return None

    def dissocier_ip(self, ip_id: str, vm_id: str | None) -> None:
        return None
