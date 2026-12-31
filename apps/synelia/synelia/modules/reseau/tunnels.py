"""Ce que le portail fait d'un tunnel VPN sur la passerelle de l'Espace : accès nomade (`ssl`,
la passerelle elle-même) et site à site (`ipsec`, strongSwan sur cette passerelle)."""

from __future__ import annotations

import asyncio
import ipaddress
import re
from datetime import timedelta
from typing import Any

from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.journal import journal
from synelia_openstack import ipsec

from synelia.deps.contexte import Contexte
from synelia.modules.espaces import openvpn
from synelia.modules.reseau.service import depot_vpn
from synelia.travaux import Executeur, executeur

log = journal("vpn")

_NOMADE = ipaddress.ip_network("10.8.0.0/24")  # adresses des postes OpenVPN
_HOTE = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.I)
_DELAI_ETAT_S = 8  # un écran de liste n'attend pas une passerelle muette


async def _espace(ctx: Contexte, espace_id: str) -> m.EspaceCloud:
    from synelia.modules.espaces.service import depot

    return await depot.obtenir(ctx, espace_id)


async def tunnels_de(ctx: Contexte, espace_id: str, type_: str) -> list[m.TunnelVpn]:
    return await depot_vpn.tous(ctx, filtre=lambda t: t.espaceId == espace_id and t.type == type_)


async def _passerelle(ctx: Contexte, espace_id: str) -> tuple[str, dict[str, str]] | None:
    """(tunnel nomade, secrets) de la passerelle réelle de l'Espace."""
    for t in await tunnels_de(ctx, espace_id, "ssl"):
        sec = await depot_vpn.secrets(ctx, t.id)
        if sec.get("endpoint"):
            return t.id, sec
    return None


async def exiger_passerelle(ctx: Contexte, espace_id: str) -> tuple[str, dict[str, str]] | None:
    """La passerelle, ou `None` en simulation ; sur un vrai socle sans passerelle, un refus."""
    p = await _passerelle(ctx, espace_id)
    if p is None and await openvpn.est_reel(ctx, espace_id):
        raise erreurs.conflit(
            "Cet Espace n'a pas encore de passerelle VPN : créez d'abord son accès nomade.",
            "passerelle_requise",
        )
    return p


async def exiger_sans_passerelle(ctx: Contexte, espace_id: str) -> None:
    await openvpn.exiger_active(ctx, espace_id)
    if deja := await tunnels_de(ctx, espace_id, "ssl"):
        raise erreurs.conflit(
            f"Cet Espace a déjà son accès nomade, « {deja[0].nom} » : ajoutez-y des profils.",
            "passerelle_existante",
        )


# ── site à site ───────────────────────────────────────────────────────────
async def valider_ipsec(
    ctx: Contexte,
    espace: m.EspaceCloud,
    distant: str | None,
    reseaux: list[str] | None,
    secret: str | None,
    propositions: m.Propositions | None,
    tunnel_id: str | None = None,
) -> dict[str, str]:
    """Refuse avant toute écriture ce que la passerelle ne saurait pas tenir ; rend les secrets
    du tunnel. Tout ce qui part dans un script est validé ici."""
    champs: dict[str, str] = {}
    distant = (distant or "").strip()
    try:
        ipaddress.IPv4Address(distant)
    except ValueError:
        if not _HOTE.fullmatch(distant):
            champs["passerelleDistante"] = "Adresse IPv4 publique ou nom de domaine du site."
    if not reseaux:
        champs["reseauxAnnonces"] = "Au moins un réseau du site, par exemple 192.168.10.0/24."
    pris = [("le réseau de l'Espace", ipaddress.ip_network(espace.cidr, strict=False))]
    pris.append(("les adresses de l'accès nomade", _NOMADE))
    for t in await tunnels_de(ctx, espace.id, "ipsec"):
        if t.id != tunnel_id:
            pris += [
                (f"le tunnel {t.nom}", ipaddress.ip_network(r)) for r in t.reseauxAnnonces or []
            ]
    for r in reseaux or []:
        try:
            net = ipaddress.IPv4Network(r)
        except ValueError:
            champs["reseauxAnnonces"] = f"« {r} » n'est pas un réseau IPv4 (ex. 192.168.10.0/24)."
            break
        if conflit := next((quoi for quoi, n in pris if n.overlaps(net)), None):
            champs["reseauxAnnonces"] = f"{r} recouvre {conflit}."
            break
    if not secret or not 16 <= len(secret) <= 256 or not secret.isprintable():
        champs["secretPartage"] = (
            "Clé partagée de 16 à 256 caractères, identique sur les deux sites."
        )
    p = propositions or m.Propositions()
    ike = esp = ""
    try:
        ike, esp = ipsec.propositions(p.chiffrement, p.integrite, p.dhGroupe)
    except ValueError as exc:
        champs[f"propositions.{exc}"] = (
            "Acceptés : AES-128/256 (GCM ou CBC), SHA-256/384/512, groupes 14, 15, 16, 19, 20, 21, 31."
        )
    if champs:
        raise erreurs.validation("Tunnel IPsec incomplet ou invalide.", champs)
    return {"secret_partage": secret or "", "ike": ike, "esp": esp}


async def modifier_ipsec(
    ctx: Contexte, t: m.TunnelVpn, corps: m.TunnelVpnCreation
) -> dict[str, Any]:
    """Ce que `corps` ne dit pas garde sa valeur. Écrit sur la passerelle avant la base."""
    sec = await depot_vpn.secrets(ctx, t.id)
    distant = corps.passerelleDistante or t.passerelleDistante
    reseaux = corps.reseauxAnnonces or t.reseauxAnnonces
    nouveaux = await valider_ipsec(
        ctx,
        await _espace(ctx, t.espaceId),
        distant,
        reseaux,
        corps.secretPartage or sec.get("secret_partage"),
        corps.propositions,
        t.id,
    )
    if corps.propositions is None and sec.get("ike"):
        nouveaux |= {"ike": sec["ike"], "esp": sec["esp"]}
    maj: dict[str, Any] = {"passerelleDistante": distant, "reseauxAnnonces": reseaux}
    if nouveaux == {k: sec.get(k) for k in nouveaux} and maj == {k: getattr(t, k) for k in maj}:
        return {}  # seul le nom change : ne pas couper le tunnel
    etat = await appliquer_ipsec(ctx, t.model_copy(update=maj), nouveaux)
    await depot_vpn.definir_secrets(ctx, t.id, nouveaux)
    return maj | etat


async def appliquer_ipsec(ctx: Contexte, t: m.TunnelVpn, sec: dict[str, str]) -> dict[str, Any]:
    """Pose le tunnel sur la passerelle et rend l'état lu là-bas, au format du contrat."""
    p = await exiger_passerelle(ctx, t.espaceId)
    if p is None:
        return {"statut": "up", "derniereNegociation": maintenant()}
    pid, psec = p
    espace = await _espace(ctx, t.espaceId)
    await openvpn.ouvrir_ports_udp(ctx, pid, (500, 4500))
    sortie = await openvpn.sur_passerelle(
        ctx,
        pid,
        ipsec.script_poser(
            t.id,
            adresse=psec["endpoint"],
            distant=t.passerelleDistante or "",
            reseaux=list(t.reseauxAnnonces or []),
            cidr_espace=espace.cidr,
            secret=sec["secret_partage"],
            ike=sec["ike"],
            esp=sec["esp"],
        ),
    )
    return _etat(t, sortie or "")


def _etat(t: m.TunnelVpn, sortie: str) -> dict[str, Any]:
    if t.type == "ssl":
        return {"statut": "up" if "openvpn=active" in sortie.split() else "down"}
    statut, age = ipsec.lire_etat(sortie, t.id)
    if age is None:
        return {"statut": statut}
    return {"statut": statut, "derniereNegociation": maintenant() - timedelta(seconds=age)}


async def renegocier(ctx: Contexte, t: m.TunnelVpn) -> None:
    if t.type == "ssl":
        # Le serveur redémarre : chaque poste renégocie, avec la liste des profils à jour.
        revoques = [p.nom for p in (t.profils or []) if p.revoque]
        await openvpn.revoquer_profils_openvpn(ctx, t.id, revoques)
        etat: dict[str, Any] = {"statut": "up", "derniereNegociation": maintenant()}
    else:
        etat = await appliquer_ipsec(ctx, t, await depot_vpn.secrets(ctx, t.id))
    await depot_vpn.modifier(ctx, t.id, etat)


async def supprimer(ctx: Contexte, t: m.TunnelVpn) -> None:
    p = await _passerelle(ctx, t.espaceId)
    if t.type == "ipsec":
        if p:
            await openvpn.sur_passerelle(ctx, p[0], ipsec.script_retirer(t.id))
        await depot_vpn.supprimer(ctx, t.id)
        return
    if p is None or p[0] != t.id:
        await depot_vpn.supprimer(ctx, t.id)
        return
    if portes := await tunnels_de(ctx, t.espaceId, "ipsec"):
        raise erreurs.conflit(
            f"Cette passerelle porte encore {len(portes)} tunnel(s) IPsec : supprimez-les d'abord.",
            "passerelle_utilisee",
        )
    from synelia.modules.espaces.service import depot as depot_espaces

    sec = await depot_espaces.secrets(ctx, t.espaceId)
    await openvpn.supprimer_passerelle_openvpn(ctx, sec, t.espaceId)
    vides = {k: "" for k in sec if k.startswith("vpn_")}
    await depot_espaces.definir_secrets(ctx, t.espaceId, vides)


async def rafraichir(ctx: Contexte, tunnels: list[m.TunnelVpn]) -> dict[str, m.TunnelVpn]:
    """L'état lu sur les passerelles, une lecture par Espace, toutes en parallèle. Une
    passerelle qui ne répond pas ne porte plus rien : ses tunnels sont `down`."""
    par_passerelle: dict[str, tuple[dict[str, str], list[m.TunnelVpn]]] = {}
    for espace_id in {t.espaceId for t in tunnels}:
        if p := await _passerelle(ctx, espace_id):
            # Un tunnel sans passerelle posée est en cours de création : le travail tranchera.
            siens = [t for t in tunnels if t.espaceId == espace_id and t.type == "ipsec"]
            siens += [t for t in tunnels if t.id == p[0]]
            par_passerelle[p[0]] = (p[1], siens)

    lectures = [
        await openvpn.preparer_sur_passerelle(ctx, pid, ipsec.script_etat())
        for pid in par_passerelle
    ]

    async def lire(appel) -> str:
        try:
            return await asyncio.wait_for(appel(), _DELAI_ETAT_S) or ""
        except Exception as exc:  # noqa: BLE001 — l'écran affiche « down », pas une erreur
            log.warning("vpn.etat_illisible", erreur=str(exc)[:200])
            return ""

    sorties = await asyncio.gather(*(lire(a) for a in lectures))
    maj: dict[str, m.TunnelVpn] = {}
    for (_sec, siens), sortie in zip(par_passerelle.values(), sorties, strict=True):
        for t in siens:
            etat = _etat(t, sortie)
            vue, lue = t.derniereNegociation, etat.get("derniereNegociation")
            renegocie = lue and (vue is None or abs(lue - vue) > timedelta(minutes=1))
            if etat["statut"] != t.statut or renegocie:
                maj[t.id] = await depot_vpn.modifier(ctx, t.id, etat)
    return maj


@executeur("network.vpn.create")
class ExecuteurVpnCreate(Executeur):
    """Rejouable : poser un tunnel réécrit sa configuration, la passerelle nomade défait ce
    qu'elle a commencé quand sa création échoue."""

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index != 0:
            return None
        t = await depot_vpn.obtenir(ctx, travail.cible_id or "")
        try:
            if t.type == "ssl":
                await self._nomade(ctx, t)
                etat: dict[str, Any] = {"statut": "up", "derniereNegociation": maintenant()}
            else:
                etat = await appliquer_ipsec(ctx, t, await depot_vpn.secrets(ctx, t.id))
        except Exception:
            await depot_vpn.definir_statut(ctx, t.id, "down")
            raise
        await depot_vpn.modifier(ctx, t.id, etat)
        return {
            "up": "Tunnel établi",
            "negociation": "Passerelle prête, en attente du site distant",
            "down": "Passerelle prête, le site distant n'a pas accepté la négociation",
        }[etat["statut"]]

    async def _nomade(self, ctx: Contexte, t: m.TunnelVpn) -> None:
        from synelia.modules.espaces.service import depot as depot_espaces

        espace = await _espace(ctx, t.espaceId)
        sec = await depot_espaces.secrets(ctx, espace.id)
        vpn = await openvpn.provisionner_passerelle_openvpn(ctx, espace, sec, tunnel_id=t.id)
        await depot_espaces.definir_secrets(
            ctx, espace.id, {k: str(v) for k, v in vpn.items() if k.startswith("vpn_")}
        )
