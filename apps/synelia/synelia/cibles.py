"""Où vit la ressource d'un Espace : Espace → placement → backend → `Cible` du pilote.

Le super admin déclare les backends (`/admin/backends`, connexion dans les secrets chiffrés de
la ligne) et place chaque Espace sur **un** backend (`/admin/placements`, une ligne à 100 %).
Un Espace sans placement suit le backend du processus (`SYNELIA_FOURNISSEUR`) : c'est le cas de
tout l'existant, qui tourne sur le lab OpenStack.

OpenStack lit encore sa connexion dans les réglages du processus (un seul OpenStack à ce jour) ;
Proxmox lit la sienne sur la ligne Backend — clés `url`, `jeton_id`, `jeton_secret`, `noeud`,
et facultativement `stockage`, `pont`, `pool`, `verifier_tls`.
"""

from __future__ import annotations

from synelia_contract import modeles as m
from synelia_fournisseurs import Cible, cible_par_defaut, pilote
from synelia_fournisseurs.proxmox import ConfigProxmox
from synelia_fournisseurs.vm import Gabarit
from synelia_kernel import erreurs
from synelia_openstack.compute import GABARITS

from synelia.depot import Depot
from synelia.deps.contexte import Contexte

depot_backend = Depot("backend", m.Backend, plateforme=True, libelle="Backend", champ_nom="code")
depot_placement = Depot("placement", m.Placement, plateforme=True, libelle="Placement")

# Le catalogue de gabarits est celui du produit, quel que soit le cloud : Proxmox n'a pas de
# flavors et dimensionne la VM à ces valeurs.
_CATALOGUE = tuple(Gabarit(g["id"], g["nom"], g["vcpu"], g["ramGo"], g["diskGo"]) for g in GABARITS)


async def backend_de_l_espace(ctx: Contexte, espace_id: str) -> m.Backend | None:
    placements = await depot_placement.tous(ctx, filtre=lambda p: p.espaceId == espace_id)
    if not placements:
        return None
    # ponytail: un seul placement à 100 % par Espace (décision du 2026-12-03) ; `max` tolère
    # les anciennes lignes réparties tant que `capacite.rebalance` n'est pas retiré.
    principal = max(placements, key=lambda p: p.percent)
    return await depot_backend.trouver(ctx, principal.backendId)


def config_proxmox(secrets: dict[str, str], pool: str | None = None) -> ConfigProxmox:
    manque = [k for k in ("url", "jeton_id", "jeton_secret", "noeud") if not secrets.get(k)]
    if manque:
        raise erreurs.amont_indisponible(
            "proxmox", f"Backend Proxmox incomplet : {', '.join(manque)} manquant(s)."
        )
    return ConfigProxmox(
        url=secrets["url"],
        jeton_id=secrets["jeton_id"],
        jeton_secret=secrets["jeton_secret"],
        noeud=secrets["noeud"],
        verifier_tls=secrets.get("verifier_tls", "1") not in ("0", "false", "non"),
        stockage=secrets.get("stockage") or "local-lvm",
        pont=secrets.get("pont") or "vmbr0",
        pool=pool or secrets.get("pool") or None,
        gabarits=_CATALOGUE,
    )


async def cible_espace(ctx: Contexte, espace_id: str | None) -> Cible:
    """La cible des ressources de cet Espace. Sans Espace (catalogue global) : le défaut."""
    if not espace_id:
        return cible_par_defaut()
    from synelia.modules.espaces.service import depot as depot_espaces

    try:
        secrets_espace = await depot_espaces.secrets(ctx, espace_id)
    except erreurs.AppError:
        secrets_espace = {}
    backend = await backend_de_l_espace(ctx, espace_id)
    if backend is None or backend.type == "openstack":
        return cible_par_defaut(secrets_espace)
    if backend.type == "proxmox":
        sec = await depot_backend.secrets(ctx, backend.id)
        return Cible("proxmox", config_proxmox(sec, secrets_espace.get("proxmox_pool")))
    return Cible(backend.type)  # `pilote()` répondra 422 non_porte : cloud non piloté


async def pilote_espace[P](ctx: Contexte, espace_id: str | None, port: type[P]):
    return pilote(await cible_espace(ctx, espace_id), port)
