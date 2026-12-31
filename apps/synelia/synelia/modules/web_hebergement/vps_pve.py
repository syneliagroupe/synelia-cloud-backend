"""Serveur d'hébergement web quand la zone VPS est placée sur Proxmox.

Même serveur que sur OpenStack (Docker, Traefik local, moteurs de bases, SFTP, sites, Drive),
mais né d'une VM clonée et piloté par l'agent invité : ni cloud-init libre, ni SSH, ni IP
publique par VM. La porte publique est l'entrée Traefik de la zone (`projets.hote_pve`).

Une ligne d'hébergement née ici porte `socle = proxmox` dans ses secrets : c'est elle qui dit
où elle vit, pas le placement courant de la zone. Sans cela, une zone déplacée ferait chercher
ces VM chez Nova, qui les dirait absentes, et un orphelin est supprimé à la lecture.
"""

from __future__ import annotations

from typing import Any

from synelia_contract import modeles as m
from synelia_fournisseurs import Gabarit, PiloteHote, PiloteVm
from synelia_kernel import erreurs

from synelia.deps.contexte import Contexte
from synelia.modules.projets import hote_pve

RACINE = hote_pve.RACINE
_LECTURE = 4_000_000  # caractères relus par appel : l'agent invité plafonne une sortie à 16 Mo


def ici(secrets: dict[str, str]) -> bool:
    return secrets.get("socle") == "proxmox"


async def _pilote[P](ctx: Contexte, port: type[P]) -> Any:
    p = await hote_pve.pilote_zone(ctx, port)
    if p is None or p.type != "proxmox":
        raise erreurs.amont_indisponible(
            "proxmox", "Ce serveur vit sur Proxmox, où la zone d'hébergement n'est plus placée."
        )
    return p


async def pilote_hote(ctx: Contexte) -> Any:
    return await _pilote(ctx, PiloteHote)


async def pilote_vm(ctx: Contexte) -> Any:
    return await _pilote(ctx, PiloteVm)


class VpsPve:
    """Même interface que `service.VpsSsh`, par l'agent invité."""

    reel = True

    def __init__(self, hote: Any, hote_id: str) -> None:
        self.hote, self.hote_id = hote, hote_id

    async def executer(self, commande: str, delai_s: float = 600) -> str:
        return await self.hote.executer(self.hote_id, commande, delai_s)

    async def ecrire(self, fichiers: dict[str, str]) -> None:
        await self.hote.ecrire(self.hote_id, fichiers)

    async def lire_sortie(self, commande: str) -> str:
        """La sortie d'une commande, aussi longue soit-elle (export de base) : passée par un
        fichier de l'invité, relu par morceaux."""
        f = f"{RACINE}/bases/export.tmp"
        try:
            taille = int(await self.executer(f"( {commande}\n) >{f} && wc -c <{f}"))
            return "".join(
                [
                    await self.executer(f"tail -c +{debut + 1} {f} | head -c {_LECTURE}")
                    for debut in range(0, taille, _LECTURE)
                ]
            )
        finally:
            await self.executer(f"rm -f {f}")


async def creer_vm(ctx: Contexte, h: m.Hebergement) -> dict[str, str]:
    """La VM seule ; l'appelant l'inscrit avant `configurer`, pour qu'un échec la supprime.
    L'entrée d'abord : sans adresse publique libre, rien n'est créé."""
    await hote_pve.assurer_entree(ctx)
    zone = await hote_pve._zone(ctx)
    s = h.serveur
    vm = await (await pilote_hote(ctx)).creer(
        s.nom,
        Gabarit(h.palier, h.palier, s.vcpu, s.ramGo, s.diskGo),
        zone.get("reseau_id") or None,
        {"org": ctx.org_id_ou_none or "", "zone": "web"},
    )
    return {"serveur_id": vm["hote_id"], "ip_privee": vm["ip_privee"]}


async def configurer(ctx: Contexte, hote_id: str, fichiers: dict[str, str]) -> None:
    p = await pilote_hote(ctx)
    await p.ecrire(hote_id, fichiers)
    await p.executer(
        hote_id,
        f"""set -eu
systemctl daemon-reload
if ! command -v docker >/dev/null; then
  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker.io docker-compose-v2
fi
systemctl enable --now docker
cd {RACINE} && docker compose up -d
""",
        1800,  # Docker, puis sept images à tirer
    )
    entree = (await hote_pve.assurer_entree(ctx))["paas_lb_ip_privee"]
    await p.ouvrir(hote_id, entree, 80)
    await p.ouvrir(hote_id, entree, hote_pve.PORT_SFTP_VM)
