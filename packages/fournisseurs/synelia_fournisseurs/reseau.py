"""Port `PiloteReseau` : réseaux internes d'un Espace et groupes de sécurité.

OpenStack : réseaux Neutron dans le projet de l'Espace, groupes de sécurité Neutron posés sur
le port de la VM. Proxmox : un VNet SDN de plus dans la zone, et des **groupes de pare-feu de
cluster** référencés par la VM (règle `type=group`). Proxmox n'a pas de « groupe distant » :
une règle dont la cible est un autre groupe lève `422 non_porte` — seules les cibles CIDR
passent. Les IP publiques passent par ce port (`ip_dediee`) ; les load balancers Proxmox ont
le leur, `PiloteLb` (Octavia vit encore dans `modules/reseau`).

`existe()` rend `None` quand le pilote ne sait pas (simulé) : « inconnu » n'est pas « perdu ».
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

IP_DEDIEE = "ip_dediee"
# Attacher ou détacher une IP sans redémarrer la VM (Neutron) ; sans elle, l'écran prévient.
IP_A_CHAUD = "ip_a_chaud"
# Moindres connexions, hachage de source, affinité par IP : Octavia oui, Traefik non.
LB_ALGO_AVANCE = "lb.algo_avance"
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


@dataclass(frozen=True)
class SpecLb:
    nom: str
    ecouteurs: tuple[tuple[str, int], ...]  # (protocole, port) : les points d'entrée
    url_config: str  # où le répartiteur lit sa configuration (fournisseur HTTP de Traefik)
    jeton: str  # porteur envoyé à chaque lecture de la configuration
    reseau_id: str | None = None
    cidr: str | None = None  # source admise quand le répartiteur est interne
    adresse: str | None = None  # IP publique des plages (`adresse/préfixe@passerelle`)
    cles_ssh_publiques: tuple[str, ...] = ()
    etiquettes: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class PiloteLb(Protocol):
    """Un répartiteur que le portail configure par son API : sur Proxmox, une VM Traefik qui
    relit sa configuration dynamique sur le portail toutes les 5 s (décision du 2026-12-04).
    Le pilote ne pousse donc que ce qui est statique : points d'entrée, pare-feu, adresse."""

    type: str
    capacites: frozenset[str]

    def creer(self, spec: SpecLb) -> dict[str, str]: ...  # lb_vm_id, vip, lb_ip_privee
    def ecouteurs(self, secrets: dict[str, str], spec: SpecLb) -> None: ...
    def ouvrir_membre(self, vm_id: str, source: str, port: int, proto: str = "tcp") -> None: ...
    def supprimer(self, secrets: dict[str, str]) -> None: ...
