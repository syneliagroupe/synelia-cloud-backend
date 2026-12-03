"""Pilotes de cloud derrière des ports par objet produit — voir `registre.py`."""

from synelia_fournisseurs.registre import Cible, cible_par_defaut, pilote
from synelia_fournisseurs.vm import Gabarit, ImageOs, PiloteVm, SpecVm, StatutVm, VmAmont

__all__ = [
    "Cible",
    "Gabarit",
    "ImageOs",
    "PiloteVm",
    "SpecVm",
    "StatutVm",
    "VmAmont",
    "cible_par_defaut",
    "pilote",
]
