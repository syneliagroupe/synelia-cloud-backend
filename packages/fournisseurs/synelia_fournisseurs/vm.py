"""Port `PiloteVm` : une machine virtuelle, quel que soit le cloud qui la porte.

Le port parle le vocabulaire du produit (une VM, un gabarit, une image d'OS) et jamais celui
d'un amont : ni `flavorRef`, ni VMID, ni statut Nova. Chaque pilote traduit chez lui.

Les méthodes sont **synchrones** — openstacksdk et l'API Proxmox par httpx le sont. L'appelant
asynchrone passe par `registre.pilote()`, qui enveloppe chaque appel dans `asyncio.to_thread` :
l'invariant n° 1 de `docs/GUIDE-MODULE.md` tient alors en un seul endroit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable


class StatutVm(StrEnum):
    en_marche = "en_marche"
    arretee = "arretee"
    en_cours = "en_cours"  # construction, redimensionnement, migration, verrou Proxmox…
    erreur = "erreur"
    absente = "absente"  # l'amont ne la connaît plus : base de la réconciliation à la lecture


Action = Literal["demarrage", "arret", "redemarrage"]

# Ce qu'un cloud sait faire ou non. Un pilote ne déclare que ce qu'il fait vraiment ;
# `exiger()` transforme l'absence en `422 non_porte`, jamais en succès creux.
INSTANTANE = "vm.instantane"
REDIMENSIONNER = "vm.redimensionner"
MIGRER = "vm.migrer"
CONSOLE = "vm.console"
JOURNAUX = "vm.journaux"
# Dimensionner hors catalogue (vcpu/ramGo/diskGo quelconques) : pas de flavor à respecter.
TAILLE_LIBRE = "taille_libre"


@dataclass(frozen=True)
class Gabarit:
    id: str
    nom: str
    vcpu: int
    ram_go: int
    disque_go: int


@dataclass(frozen=True)
class ImageOs:
    id: str  # identifiant propre au pilote (id Glance, VMID de gabarit Proxmox…)
    nom: str


@dataclass(frozen=True)
class SpecVm:
    nom: str
    image_id: str
    gabarit: Gabarit
    reseau_id: str | None = None
    cles_ssh_publiques: tuple[str, ...] = ()  # posées par cloud-init, sur tout pilote
    cloud_init: str | None = None  # celui de l'utilisateur, fusionné aux clés par le pilote
    cle_ssh: str | None = None  # nom d'une paire Nova existante : OpenStack seulement
    groupes_securite: tuple[str, ...] = ()
    etiquettes: dict[str, str] = field(default_factory=dict)  # org, espace : traçabilité amont


@dataclass(frozen=True)
class VmAmont:
    id: str  # identifiant stable côté amont, à stocker tel quel
    statut: StatutVm
    ip_privee: str | None = None


@runtime_checkable
class PiloteVm(Protocol):
    type: str  # "openstack" | "proxmox" | "simule"
    est_reel: bool
    capacites: frozenset[str]
    instantane_memoire: bool  # sait-il figer la mémoire vive dans un instantané ?

    def gabarits(self) -> list[Gabarit]: ...
    def images(self) -> list[ImageOs]: ...
    def creer(self, spec: SpecVm) -> VmAmont: ...
    def statut(self, vm_id: str) -> StatutVm: ...
    def ip_privee(self, vm_id: str) -> str | None: ...
    def action(self, vm_id: str, action: Action) -> None: ...
    def supprimer(self, vm_id: str) -> None: ...
    def supprimer_marquees(self, marque: str) -> None: ...  # cf. `synelia_kernel.marque`
    def redimensionner(self, vm_id: str, gabarit: Gabarit) -> None: ...
    # Nombre total de cartes sur le réseau privé, hors celle d'une IP publique. L'amont fait
    # foi : l'appel converge vers `nombre`, quel que soit l'état de départ.
    def cartes_reseau(self, vm_id: str, nombre: int) -> None: ...
    def instantane(self, vm_id: str, nom: str, memoire: bool = False) -> str: ...
    # (taille en Go, mémoire vive incluse) tels que l'amont les donne.
    def details_instantane(self, vm_id: str, instantane_id: str) -> tuple[float, bool]: ...
    def sauvegarder(self, vm_id: str, nom: str) -> str: ...  # restaurée par `restaurer`
    def restaurer(self, vm_id: str, instantane_id: str) -> None: ...
    def instantane_utilisable(self, vm_id: str, instantane_id: str) -> bool: ...
    def taille_instantane(self, vm_id: str, instantane_id: str) -> float | None: ...  # Go
    def supprimer_instantane(self, vm_id: str, instantane_id: str) -> None: ...  # idempotent
    def essayer_copie(self, vm_id: str, instantane_id: str) -> bool:
        """Démarre la copie dans une machine temporaire **sans réseau**, puis la supprime. Vrai si
        son système a donné signe de vie ; faux si elle tourne sans qu'on puisse l'affirmer."""
        ...

    def console(self, vm_id: str) -> str: ...
    def journaux(self, vm_id: str, lignes: int = 20) -> list[str]: ...
    def migrer(self, vm_id: str) -> str: ...  # rend l'hôte d'arrivée


@runtime_checkable
class PiloteHote(Protocol):
    """Une VM Linux que le portail configure lui-même, sans SSH (agent invité) : hôte Docker
    des projets PaaS, serveur d'hébergement web. Proxmox seulement ; OpenStack garde son
    chemin cloud-init + SSH."""

    type: str
    capacites: frozenset[str]

    def creer(
        self,
        nom: str,
        gabarit: Gabarit,
        reseau_id: str | None,
        etiquettes: dict[str, str],
        source: str | None = None,  # hôte à copier, disque compris
    ) -> dict[str, str]: ...  # hote_id, ip_privee
    def executer(
        self, hote_id: str, script: str, delai_s: float = ...
    ) -> str: ...  # sortie ; échec = AppError
    def ecrire(self, hote_id: str, fichiers: dict[str, str]) -> None: ...  # chemin → contenu
    def redimensionner(self, hote_id: str, gabarit: Gabarit) -> None: ...  # redémarre
    def mesurer(self, hote_id: str) -> dict[str, float] | None: ...  # cpu et ram, en %
    def ouvrir(self, hote_id: str, source: str, port: int) -> None: ...
    def supprimer(self, hote_id: str) -> None: ...  # idempotent


@runtime_checkable
class PiloteVolume(Protocol):
    """Volumes en bloc, à l'interface de Cinder (`synelia_openstack.block_storage`), que les
    socles OpenStack et simulé gardent tel quel. `attacher` peut rendre le nouvel identifiant
    du volume (Proxmox : le disque naît à l'attachement)."""

    def creer_volume(self, **kw: Any) -> dict[str, Any]: ...
    def attacher(
        self, volume_id: str, vm_id: str, montage: str | None = None, identifiants: Any = None
    ) -> str | None: ...
    def detacher(self, volume_id: str, vm_id: str, identifiants: Any = None) -> None: ...
    def statut_volume(self, volume_id: str, identifiants: Any = None) -> str: ...
    def etendre(self, volume_id: str, taille_go: int, identifiants: Any = None) -> None: ...
    def supprimer(self, volume_id: str, identifiants: Any = None) -> None: ...
