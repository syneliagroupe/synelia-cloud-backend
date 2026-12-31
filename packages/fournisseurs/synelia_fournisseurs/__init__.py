"""Pilotes de cloud derrière des ports par objet produit — voir `registre.py`."""

# Traduction des exceptions du SDK OpenStack (les pilotes Proxmox lèvent déjà des AppError).
from synelia_openstack.erreurs import traduire

from synelia_fournisseurs.espace import PiloteEspace, PiloteVpn, SpecEspace, SpecVpn
from synelia_fournisseurs.kubernetes import PiloteKubernetes, PoolSpec, SpecCluster
from synelia_fournisseurs.metriques import PiloteMetriques, SpecMesure
from synelia_fournisseurs.registre import Cible, cible_par_defaut, pilote
from synelia_fournisseurs.reseau import PiloteLb, PiloteReseau, RegleFlux, SpecLb
from synelia_fournisseurs.vm import (
    Gabarit,
    ImageOs,
    PiloteHote,
    PiloteVm,
    PiloteVolume,
    SpecVm,
    StatutVm,
    VmAmont,
)

__all__ = [
    "Cible",
    "Gabarit",
    "ImageOs",
    "PiloteEspace",
    "PiloteHote",
    "PiloteKubernetes",
    "PiloteLb",
    "PiloteMetriques",
    "PiloteReseau",
    "PiloteVm",
    "PiloteVolume",
    "PiloteVpn",
    "PoolSpec",
    "RegleFlux",
    "SpecCluster",
    "SpecEspace",
    "SpecLb",
    "SpecMesure",
    "SpecVm",
    "SpecVpn",
    "StatutVm",
    "VmAmont",
    "cible_par_defaut",
    "pilote",
    "traduire",
]
