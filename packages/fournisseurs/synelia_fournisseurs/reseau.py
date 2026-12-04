"""Port `PiloteReseau` : réseaux internes d'un Espace et groupes de sécurité.

OpenStack : réseaux Neutron dans le projet de l'Espace, groupes de sécurité Neutron posés sur
le port de la VM. Proxmox : un VNet SDN de plus dans la zone, et des **groupes de pare-feu de
cluster** référencés par la VM (règle `type=group`). Proxmox n'a pas de « groupe distant » :
une règle dont la cible est un autre groupe lève `422 non_porte` — seules les cibles CIDR
passent. Les IP publiques et les load balancers ne sont pas dans ce port : capacités
`ip_dediee` et `lb`, OpenStack seulement à ce jour.

`existe()` rend `None` quand le pilote ne sait pas (simulé) : « inconnu » n'est pas « perdu ».
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

IP_DEDIEE = "ip_dediee"
# Attacher ou détacher une IP sans redémarrer la VM (Neutron) ; sans elle, l'écran prévient.
IP_A_CHAUD = "ip_a_chaud"
LB = "lb"


@dataclass(frozen=True)
class RegleFlux:
    ref: str  # identifiant applicatif de la règle : sert à la retrouver côté amont
    direction: Literal["in", "out"]
    protocole: Literal["tcp", "udp", "icmp", "any"]
    ports: str | None  # « 443 » ou « 8000-8100 »
    cible: str  # CIDR, ou identifiant amont d'un autre groupe


@runtime_checkable
class PiloteReseau(Protocol):
    type: str
    est_reel: bool
    capacites: frozenset[str]

    def creer_reseau(self, espace: dict[str, str], nom: str, cidr: str) -> dict[str, str]: ...
    def supprimer_reseau(self, reseau_id: str) -> None: ...
    def reseau_existe(self, reseau_id: str) -> bool | None: ...

    def creer_groupe(self, espace: dict[str, str], nom: str, description: str | None) -> str: ...
    def supprimer_groupe(self, groupe_id: str) -> None: ...
    def groupe_existe(self, groupe_id: str) -> bool | None: ...
    def ajouter_regle(self, groupe_id: str, regle: RegleFlux) -> str: ...
    def supprimer_regle(self, groupe_id: str, regle_id: str) -> None: ...
    def attacher_groupe(self, groupe_id: str, vm_id: str) -> None: ...
    def detacher_groupe(self, groupe_id: str, vm_id: str) -> None: ...

    # IP publique dédiée (capacité `ip_dediee`). `adresse` : celle que l'application a tirée
    # des plages du socle quand le pilote ne sait pas allouer lui-même (`ip_depuis_plages`),
    # au format `adresse/préfixe@passerelle`. L'id rendu est opaque, rangé tel quel.
    ip_depuis_plages: bool

    def reserver_ip(self, espace: dict[str, str], adresse: str | None) -> dict[str, str | None]: ...
    def liberer_ip(self, ip_id: str) -> None: ...
    def associer_ip(self, ip_id: str, vm_id: str) -> None: ...
    def dissocier_ip(self, ip_id: str, vm_id: str | None) -> None: ...
