"""Port `PiloteEspace` : la frontière de tenance d'un Espace Cloud sur un backend.

Ce qu'elle est dépend du cloud, pas du produit :

- **OpenStack** — un projet Keystone dans le domaine de l'organisation, des quotas, un réseau
  routé, une application credential. Isolation forte : c'est Keystone qui la garantit.
- **Proxmox** — un pool (où vivent les VM de l'Espace), un groupe avec ACL sur ce pool, un VNet
  SDN avec son sous-réseau, et le pare-feu en refus par défaut sur chaque VM. Isolation
  **applicative** : le portail tient un jeton de service, Proxmox n'a pas de quotas (le portail
  les vérifie, `verifier_quota`).

`creer` rend des **secrets opaques** que l'application range sur l'Espace et redonne tels quels
à `supprimer` et aux autres pilotes. Deux clés ont un sens partagé : `reseau_id` (où brancher
une VM) et, sur Proxmox, `proxmox_pool` (où la créer). Un `creer` qui échoue nettoie derrière
lui : pas de tenance à moitié faite dont personne n'a les identifiants.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

VPN = "vpn"  # passerelle OpenVPN de l'Espace (OpenStack : VM + IP flottante ; Proxmox : VM + plage)


@dataclass(frozen=True)
class SpecEspace:
    code: str
    org_id: str
    site: str
    cidr: str
    vcpu: int
    ram_go: int
    stockage_to: float
    id: str = ""  # rend uniques les noms posés sur un socle partagé : deux clients, même code


@runtime_checkable
class PiloteEspace(Protocol):
    type: str
    est_reel: bool
    capacites: frozenset[str]

    def creer(self, spec: SpecEspace) -> dict[str, str]: ...
    def supprimer(self, secrets: dict[str, str]) -> None: ...  # idempotent
    def vider(self, code: str) -> None:
        """Supprime l'Espace de ce code **et tout ce qu'il contient**, retrouvé sur l'amont sans
        rien savoir d'autre : une création interrompue n'a rendu aucun identifiant. Idempotent ;
        lève s'il reste quelque chose. Réservé aux essais de mise en service, dont le code est
        tiré au hasard et sert aussi d'organisation."""
        ...


@dataclass(frozen=True)
class SpecVpn:
    code: str  # de l'Espace
    cidr: str  # réseau annoncé aux clients
    adresse: str  # IP publique tirée des plages du socle, `adresse/préfixe@passerelle`
    reseau_id: str | None = None
    cles_ssh_publiques: tuple[str, ...] = ()
    etiquettes: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class PiloteVpn(Protocol):
    """La passerelle VPN comme pilote. Porté par Proxmox ; sur OpenStack, la passerelle vit
    encore dans `modules/espaces/openvpn.py` (VM Nova + IP flottante + SSH).

    ponytail: un seul chemin quand OpenStack passera lui aussi par ce port."""

    type: str
    capacites: frozenset[str]

    def creer(self, spec: SpecVpn) -> dict[str, str]: ...  # vpn_serveur_id, vpn_endpoint
    def emettre_profil(self, secrets: dict[str, str], nom: str, hote: str, port: str) -> str: ...
    def supprimer(self, secrets: dict[str, str]) -> None: ...
