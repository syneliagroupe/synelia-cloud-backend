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

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

VPN = "espace.vpn"  # passerelle OpenVPN de l'Espace (OpenStack : VM + IP flottante)


@dataclass(frozen=True)
class SpecEspace:
    code: str
    org_id: str
    site: str
    cidr: str
    vcpu: int
    ram_go: int
    stockage_to: float


@runtime_checkable
class PiloteEspace(Protocol):
    type: str
    est_reel: bool
    capacites: frozenset[str]

    def creer(self, spec: SpecEspace) -> dict[str, str]: ...
    def supprimer(self, secrets: dict[str, str]) -> None: ...  # idempotent
