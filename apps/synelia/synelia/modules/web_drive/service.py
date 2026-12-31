"""Règles drive (Web Cloud) : dépôt, exécuteurs d'activation/désactivation.

Un domaine n'a qu'un seul serveur (VPS) : Drive n'obtient pas sa propre VM, il s'installe
comme une application Docker de plus sur la VM d'hébergement **déjà en service** pour ce
domaine — exactement le mécanisme déjà réel de `web_hebergement.ExecuteurSiteInstaller`
(`installer_stack` : `docker-compose.yml` dédié, route Traefik supplémentaire, puis une route de
plus sur l'entrée partagée, sur OpenStack comme sur Proxmox), juste appelé depuis l'exécuteur
`web.drive.*` plutôt que `site.installer` : Drive garde son propre dépôt (quotas, sièges, facturation), pas un `SiteWeb`."""

from __future__ import annotations

from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_kernel import erreurs
from synelia_kernel.ids import jeton_opaque

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.web_hebergement.service import (
    construire_site_stack,
    derouter_hote,
    hebergement_pour_domaine,
    installer_stack,
    retirer_stack,
    router_hote,
)
from synelia.travaux import Executeur, executeur

depot = Depot(
    "web_drive",
    m.Drive,
    libelle="Drive",
    champ_nom="domaine",
    champ_statut="actif",
    champs_recherche=("domaine",),
)
depot_siege = Depot("web_drive_siege", m.Siege, libelle="Siège drive", champ_nom="userId")

PALIERS = {
    "starter": {"sieges": 10, "prixSiege": 1500},
    "pro": {"sieges": 50, "prixSiege": 1000},
    "business": {"sieges": 200, "prixSiege": 800},
}


def palier(cle: str) -> dict:
    return PALIERS.get(cle, PALIERS["starter"])


async def _hebergement_ou_erreur(ctx: Contexte, drive: m.Drive) -> m.Hebergement:
    hebergement = await hebergement_pour_domaine(ctx, drive.domaine)
    if hebergement is None:
        raise erreurs.conflit(
            "Aucun hébergement web (VPS) actif pour ce domaine. Activez d'abord "
            "l'hébergement web sur ce domaine avant d'y installer Drive.",
            code="hebergement_requis",
        )
    return hebergement


@executeur("web.drive.activate")
class ExecuteurDriveActivate(Executeur):
    compensable = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        drive = await depot.obtenir(ctx, travail.cible_id or "")
        if index == 0:
            hebergement = await _hebergement_ou_erreur(ctx, drive)
            mdp = jeton_opaque(16)
            compose, routage, fichiers = construire_site_stack(
                "nextcloud", drive.hote, "", mdp, drive.id
            )
            await installer_stack(ctx, hebergement, "drive", drive.id, compose, routage, fichiers)
            await depot.definir_secrets(
                ctx,
                drive.id,
                {
                    "hebergement_id": hebergement.id,
                    "admin_utilisateur": "admin",
                    "admin_mdp": mdp,
                },
            )
            c = dict(travail.contexte)
            c["hebergement_id"] = hebergement.id
            travail.contexte = c
            return f"Nextcloud installé sur le VPS de {hebergement.domaine}"
        if index == 1:
            hid = travail.contexte.get("hebergement_id")
            if not hid:
                return None
            policy_id = await router_hote(ctx, hid, drive.id, drive.hote)
            await depot.definir_secrets(ctx, drive.id, {"lb_policy_id": policy_id})
            travail.contexte = {**travail.contexte, "lb_policy_id": policy_id}
            return f"Domaine {drive.hote} routé sur le load balancer partagé"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot.modifier(ctx, travail.cible_id or "", {"actif": True})

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        did = travail.cible_id or ""
        try:
            secrets = await depot.secrets(ctx, did)
        except Exception:  # noqa: BLE001
            secrets = {}
        policy_id = travail.contexte.get("lb_policy_id") or secrets.get("lb_policy_id")
        hid = travail.contexte.get("hebergement_id") or secrets.get("hebergement_id")
        await derouter_hote(ctx, hid, did, policy_id)
        await retirer_stack(ctx, hid, "drive", did)
        # `depot.definir_statut` écrit `champ_statut` ("actif" pour ce dépôt, un booléen dans
        # le contrat) — `"suspendu"` y plantait la validation Pydantic à la prochaine lecture
        # (`Input should be a valid boolean`), empêchant même la compensation de se terminer
        # proprement. `actif=False` est le pendant exact de `terminer()` juste au-dessus.
        await depot.modifier(ctx, did, {"actif": False})


@executeur("web.drive.desactiver")
class ExecuteurDriveDesactiver(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        did = travail.cible_id or ""
        try:
            secrets = await depot.secrets(ctx, did)
        except Exception:  # noqa: BLE001
            secrets = {}
        hid = secrets.get("hebergement_id")
        await derouter_hote(ctx, hid, did, secrets.get("lb_policy_id"))
        await retirer_stack(ctx, hid, "drive", did)
        await depot_siege.supprimer_enfants(ctx, did)
        await depot.supprimer(ctx, did, logique=True)
