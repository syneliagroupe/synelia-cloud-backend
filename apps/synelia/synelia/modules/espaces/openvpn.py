"""Passerelle OpenVPN par Espace Cloud (provisionnée dans le travail `espace.create`)."""

from __future__ import annotations

import asyncio
import shlex
import time
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

from synelia_contract import modeles as m
from synelia_kernel import erreurs
from synelia_kernel.config import reglages
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id
from synelia_kernel.journal import journal
from synelia_openstack import fournisseur
from synelia_openstack.compute import ComputeOpenStack, ComputeSimule
from synelia_openstack.identite import IdentiteOpenStack, IdentiteSimule
from synelia_openstack.network import NetworkOpenStack, NetworkSimule
from synelia_openstack.openvpn_cloudinit import construire_cloud_init, script_revocation
from synelia_openstack.ssh import SshReel, SshSimule

from synelia.cibles import connexion_propre, openstack_vise, sur_socle, sur_son_socle
from synelia.deps.contexte import Contexte
from synelia.modules.reseau.service import depot_vpn

log = journal("vpn")
NOM_TUNNEL_SUFFIX = "-nomade"


def _compute() -> ComputeSimule:
    return fournisseur(ComputeSimule, ComputeOpenStack)


def _identite() -> IdentiteSimule:
    return fournisseur(IdentiteSimule, IdentiteOpenStack)


def _network() -> NetworkSimule:
    return fournisseur(NetworkSimule, NetworkOpenStack)


def _ssh() -> SshSimule:
    return fournisseur(SshSimule, SshReel)


@sur_son_socle
async def est_reel(ctx: Contexte, espace_id: str) -> bool:
    """Cet Espace vit sur un vrai socle : une passerelle s'y crée, elle ne s'imite pas."""
    return await _pilote_vpn(ctx, espace_id) is not None or openstack_vise()


@sur_son_socle
async def exiger_active(ctx: Contexte, espace_id: str) -> None:
    if openstack_vise() and not reglages().openvpn_actif and not await _pilote_vpn(ctx, espace_id):
        raise erreurs.non_porte("Les passerelles VPN sont éteintes sur cette plateforme.", "vpn")


def _identifiants_espace(secrets: dict[str, str]) -> dict[str, str]:
    return {
        "application_credential_id": secrets["application_credential_id"],
        "application_credential_secret": secrets["application_credential_secret"],
    }


def _image_et_gabarit() -> tuple[str, str]:
    r = reglages()
    if r.openvpn_image_id and r.openvpn_flavor_id and not connexion_propre():
        return r.openvpn_image_id, r.openvpn_flavor_id
    c = _compute()
    imgs = c.images()
    img = next((i for i in imgs if "ubuntu-24" in i["nom"].lower()), None)
    if img is None and imgs:
        img = imgs[0]
    gabs = c.gabarits()
    gab = next((g for g in gabs if g.get("nom") == "small"), None)
    if gab is None and gabs:
        # Nova ne trie pas ses gabarits : prendre le premier donnait parfois le plus gros.
        assez = [g for g in gabs if g["ramGo"] >= 2] or gabs
        gab = min(assez, key=lambda g: (g["ramGo"], g["vcpu"], g["diskGo"]))
    if not img or not gab:
        raise erreurs.amont_indisponible("openvpn", "image ou gabarit introuvable")
    return img["id"], gab["id"]


@sur_son_socle
async def provisionner_passerelle_openvpn(
    ctx: Contexte,
    espace: m.EspaceCloud,
    secrets_espace: dict[str, str],
    *,
    tunnel_id: str | None = None,
) -> dict[str, Any]:
    """Crée VM + FIP + tunnel SSL `type=ssl` en base (ou complète `tunnel_id`, déjà inscrit).
    No-op simulé hors OpenStack."""
    tunnel_id = tunnel_id or nouvel_id()
    if p := await _pilote_vpn(ctx, espace.id):
        return await _provisionner_par_pilote(ctx, espace, secrets_espace, p, tunnel_id)
    if not openstack_vise():
        return await _provisionner_simule(ctx, espace, tunnel_id)
    if espace.code == "vps-zone" or not reglages().openvpn_actif:
        return {}  # pas de passerelle : ne rien inscrire plutôt qu'un accès qui n'existe pas

    p = await creer_passerelle_openstack(
        espace.code, espace.cidr, espace.orgId, espace.id, secrets_espace
    )
    await _inscrire(ctx, espace, tunnel_id, {"openvpn": "1", **p})
    # Le client a besoin de cette adresse pour déclarer l'autre bout d'un tunnel IPsec.
    from synelia.modules.reseau.service import depot_ip

    ip = m.IpPublique(
        id=nouvel_id(),
        espaceId=espace.id,
        adresse=p["endpoint"],
        attachedTo=tunnel_id,
        attachedLabel="Passerelle VPN",
    )
    await depot_ip.creer(ctx, ip, secrets={"ip_flottante_id": p["fip_id"]})
    return {
        "vpn_tunnel_id": tunnel_id,
        "vpn_ip_id": ip.id,
        **{f"vpn_{k}": v for k, v in p.items()},
    }


async def creer_passerelle_openstack(
    code: str,
    cidr: str,
    org_id: str,
    espace_id: str,
    secrets_espace: dict[str, str],
    *,
    exposer: bool = True,
) -> dict[str, str]:
    """La passerelle elle-même, sur l'OpenStack visé : VM, règles, IP flottante, puis attente du
    script qui émet les profils. Rien n'en est inscrit ici."""
    ident = _identifiants_espace(secrets_espace)
    cle = await asyncio.to_thread(_ssh().generer_cle)
    nom_keypair = f"synelia-vpn-{code}"[:255]
    await asyncio.to_thread(_compute().assurer_keypair, nom_keypair, cle["publique"], ident)
    image_id, flavor_id = await asyncio.to_thread(_image_et_gabarit)
    cloud_init = construire_cloud_init(cidr, cle["publique"])
    nom_vm = f"vpn-{code}"[:255]
    srv = await asyncio.to_thread(
        _compute().creer_serveur,
        nom=nom_vm,
        image_id=image_id,
        gabarit_id=flavor_id,
        reseau_id=secrets_espace["reseau_id"],
        identifiants=ident,
        org_id=org_id,
        espace_id=espace_id,
        cle_ssh=nom_keypair,
        cloud_init=cloud_init,
    )
    fip: dict[str, Any] = {}
    try:
        net = _network()
        if isinstance(net, NetworkOpenStack):
            await asyncio.to_thread(net.assurer_regle_ssh, srv["id"])
            await asyncio.to_thread(net.assurer_regle_ingress_udp, srv["id"], 1194)

        projet_id = secrets_espace["projet_id"]
        fip = await asyncio.to_thread(_identite().creer_ip_flottante, projet_id)
        publique = await asyncio.to_thread(_identite().associer_ip_flottante, fip["id"], srv["id"])
        if not publique:
            raise erreurs.amont_indisponible("openvpn", "association IP flottante impossible")

        await _attendre_script_openvpn(publique, cle["prive"])

        client_host, client_port = publique, 1194
        if exposer and reglages().openvpn_dev01_firewall and not connexion_propre():
            from synelia.modules.espaces import openvpn_dev01

            client_host, client_port = await asyncio.to_thread(
                openvpn_dev01.exposer_udp_openvpn, publique
            )
    except Exception:
        # Reprendre la création repart d'une VM neuve : celle-ci ne servirait plus à personne.
        await _defaire_openstack(fip.get("id"), srv["id"])
        raise
    return {
        "serveur_id": srv["id"],
        "fip_id": fip["id"],
        "endpoint": publique,
        "ssh_prive": cle["prive"],
        "client_host": client_host,
        "client_port": str(client_port),
    }


async def _defaire_openstack(fip_id: str | None, serveur_id: str | None) -> None:
    for retirer, id_ in (
        (_identite().supprimer_ip_flottante, fip_id),
        (_compute().supprimer_serveur, serveur_id),
    ):
        if id_:
            try:
                await asyncio.to_thread(retirer, id_)
            except Exception as exc:  # noqa: BLE001 — l'erreur d'origine prime
                log.warning("vpn.nettoyage_incomplet", id=id_, erreur=str(exc)[:200])


async def _inscrire(
    ctx: Contexte, espace: m.EspaceCloud, tunnel_id: str, secrets: dict[str, str]
) -> None:
    if await depot_vpn.trouver(ctx, tunnel_id) is not None:  # inscrit avant son travail
        await depot_vpn.definir_secrets(ctx, tunnel_id, secrets)
        return
    tunnel = m.TunnelVpn(
        id=tunnel_id,
        espaceId=espace.id,
        nom=f"{espace.code}{NOM_TUNNEL_SUFFIX}",
        type="ssl",
        reseauxAnnonces=[espace.cidr],
        statut="up",
        derniereNegociation=maintenant(),
        profils=[],
    )
    await depot_vpn.creer(ctx, tunnel, secrets=secrets)


async def _pilote_vpn(ctx: Contexte, espace_id: str | None):
    """Le pilote VPN du socle de l'Espace quand il en a un (Proxmox), sinon `None` : la
    passerelle OpenStack vit encore ici, plus bas."""
    from synelia_fournisseurs import PiloteVpn, pilote
    from synelia_fournisseurs.registre import PILOTES

    from synelia.cibles import cible_espace

    if not espace_id:
        return None
    cible = await cible_espace(ctx, espace_id)
    return pilote(cible, PiloteVpn) if (cible.type, PiloteVpn) in PILOTES else None


async def _provisionner_par_pilote(
    ctx: Contexte, espace: m.EspaceCloud, secrets_espace: dict[str, str], p: Any, tunnel_id: str
) -> dict[str, Any]:
    """Proxmox : VM clonée configurée par l'agent QEMU, sur une adresse des plages du socle.
    L'adresse est inscrite comme IP publique de l'Espace (« Passerelle VPN ») : c'est ce qui
    la retire des plages pour les réservations suivantes."""
    from synelia_fournisseurs import SpecVpn

    from synelia.modules.reseau.service import rendre_ip, reserver_ip
    from synelia.modules.web_hebergement.service import assurer_cle_ssh_zone

    cle = (await assurer_cle_ssh_zone(ctx)).get("ssh_publique")
    ip, adresse = await reserver_ip(
        ctx, espace.id, attachedTo=tunnel_id, attachedLabel="Passerelle VPN"
    )
    try:
        sec = await p.creer(
            SpecVpn(
                code=espace.code,
                cidr=espace.cidr,
                adresse=adresse,
                reseau_id=secrets_espace.get("reseau_id"),
                cles_ssh_publiques=(cle,) if cle else (),
                etiquettes={"org": espace.orgId, "espace": espace.id},
            )
        )
    except Exception:
        await rendre_ip(ctx, ip.id)
        raise
    await _inscrire(ctx, espace, tunnel_id, {"pilote": "1", "endpoint": sec["vpn_endpoint"], **sec})
    return {**sec, "vpn_tunnel_id": tunnel_id, "vpn_ip_id": ip.id}


async def _provisionner_simule(
    ctx: Contexte, espace: m.EspaceCloud, tunnel_id: str
) -> dict[str, Any]:
    await _inscrire(ctx, espace, tunnel_id, {})
    return {"vpn_tunnel_id": tunnel_id}


async def _attendre_script_openvpn(hote: str, cle_privee: str, delai_s: int = 420) -> None:
    """Attend que cloud-init ait posé le script d'émission de profils."""
    if not openstack_vise():
        return
    fin = time.monotonic() + delai_s
    cmd = "test -x /usr/local/bin/synelia-vpn-issue-client"
    while time.monotonic() < fin:
        try:
            await asyncio.to_thread(_ssh().executer, hote, cle_privee, cmd)
            return
        except Exception:  # noqa: BLE001
            await asyncio.sleep(10)
    raise erreurs.amont_indisponible(
        "openvpn", "cloud-init OpenVPN non prêt (synelia-vpn-issue-client absent)"
    )


async def supprimer_passerelle_openvpn(
    ctx: Contexte, secrets_espace: dict[str, str], espace_id: str | None = None
) -> None:
    from synelia.modules.reseau.service import depot_ip

    if secrets_espace.get("vpn_ip_id") and (p := await _pilote_vpn(ctx, espace_id)):
        await p.supprimer(secrets_espace)
        for ref, depot_ in (("vpn_ip_id", depot_ip), ("vpn_tunnel_id", depot_vpn)):
            try:
                await depot_.supprimer(ctx, secrets_espace[ref])
            except erreurs.AppError:
                pass
        return
    sid = secrets_espace.get("vpn_serveur_id")
    fid = secrets_espace.get("vpn_fip_id")
    tid = secrets_espace.get("vpn_tunnel_id")
    if tid and reglages().openvpn_dev01_firewall:
        try:
            sec = await depot_vpn.secrets(ctx, tid)
            port = sec.get("client_port")
            fip = sec.get("endpoint")
            if port and fip:
                from synelia.modules.espaces import openvpn_dev01

                await asyncio.to_thread(openvpn_dev01.retirer_udp_openvpn, int(port), fip)
        except erreurs.AppError:
            pass
    for id_, depot_ in ((secrets_espace.get("vpn_ip_id"), depot_ip), (tid, depot_vpn)):
        if id_:
            try:
                await depot_.supprimer(ctx, id_)
            except erreurs.AppError:
                pass
    async with sur_socle(ctx, espace_id):
        if fid:
            await asyncio.to_thread(_identite().supprimer_ip_flottante, fid)
        if sid and openstack_vise():
            await asyncio.to_thread(_compute().supprimer_serveur, sid)


async def preparer_sur_passerelle(
    ctx: Contexte, tunnel_id: str, script: str
) -> Callable[[], Awaitable[str | None]]:
    """L'appel qui exécute `script` en root sur la passerelle qui porte ce tunnel : agent QEMU
    sur Proxmox, SSH sur OpenStack. Séparé de son exécution pour que plusieurs passerelles
    soient lues en parallèle sans partager la session de base."""
    secrets = await depot_vpn.secrets(ctx, tunnel_id)
    if secrets.get("pilote"):
        tunnel = await depot_vpn.obtenir(ctx, tunnel_id)
        if p := await _pilote_vpn(ctx, tunnel.espaceId):
            return partial(p.executer, secrets["vpn_serveur_id"], script)
    if not secrets.get("ssh_prive"):
        return partial(asyncio.sleep, 0)
    async with sur_socle(ctx, (await depot_vpn.obtenir(ctx, tunnel_id)).espaceId):
        ssh = _ssh()
    return partial(
        asyncio.to_thread,
        ssh.executer,
        secrets["endpoint"],
        secrets["ssh_prive"],
        script,
        "root",
    )


async def sur_passerelle(ctx: Contexte, tunnel_id: str, script: str) -> str | None:
    """Exécute `script` sur la passerelle ; `None` quand aucune n'existe (simulé)."""
    return await (await preparer_sur_passerelle(ctx, tunnel_id, script))()


async def ouvrir_ports_udp(ctx: Contexte, tunnel_id: str, ports: tuple[int, ...]) -> None:
    """Sur OpenStack, le groupe de sécurité de la passerelle ; sur Proxmox, son pare-feu les
    ouvre dès la création."""
    serveur = (await depot_vpn.secrets(ctx, tunnel_id)).get("serveur_id")
    if serveur:
        async with sur_socle(ctx, (await depot_vpn.obtenir(ctx, tunnel_id)).espaceId):
            net = _network()
            for port in ports:
                await asyncio.to_thread(net.assurer_regle_ingress_udp, serveur, port)


async def revoquer_profils_openvpn(ctx: Contexte, tunnel_id: str, noms: list[str]) -> None:
    from synelia.modules.espaces.service import depot as depot_espace

    tunnel = await depot_vpn.obtenir(ctx, tunnel_id)
    espace = await depot_espace.obtenir(ctx, tunnel.espaceId)
    await sur_passerelle(ctx, tunnel_id, script_revocation(noms, espace.cidr))


async def emettre_profil_openvpn(
    ctx: Contexte, tunnel_id: str, nom_profil: str, utilisateur: str
) -> str:
    async with sur_socle(ctx, (await depot_vpn.obtenir(ctx, tunnel_id)).espaceId):
        return await _emettre_profil(ctx, tunnel_id, nom_profil, utilisateur)


async def _emettre_profil(ctx: Contexte, tunnel_id: str, nom_profil: str, utilisateur: str) -> str:
    secrets = await depot_vpn.secrets(ctx, tunnel_id)
    ssh_host = secrets.get("endpoint") or "vpn.synelia.cloud"
    client_host = secrets.get("client_host") or ssh_host
    client_port = secrets.get("client_port") or "1194"
    if secrets.get("pilote"):
        tunnel = await depot_vpn.obtenir(ctx, tunnel_id)
        if p := await _pilote_vpn(ctx, tunnel.espaceId):
            return await p.emettre_profil(secrets, nom_profil, client_host, client_port)
    if not secrets.get("openvpn") or not secrets.get("ssh_prive"):
        tunnel = await depot_vpn.obtenir(ctx, tunnel_id)
        if await est_reel(ctx, tunnel.espaceId):
            raise erreurs.conflit(
                "La passerelle VPN de cet Espace n'est pas en service.", "passerelle_requise"
            )
        return _ovpn_bidon(nom_profil, utilisateur, client_host, client_port)
    if not openstack_vise():
        return _ovpn_bidon(nom_profil, utilisateur, client_host, client_port)
    return await profil_par_ssh(
        ssh_host, secrets["ssh_prive"], nom_profil, client_host, client_port
    )


async def profil_par_ssh(
    ssh_host: str, cle_privee: str, nom_profil: str, client_host: str, client_port: str
) -> str:
    cmd = (
        f"export SYNELIA_VPN_PUBLIC_HOST={shlex.quote(client_host)}; "
        f"export SYNELIA_VPN_PUBLIC_PORT={shlex.quote(client_port)}; "
        f"/usr/local/bin/synelia-vpn-issue-client {shlex.quote(nom_profil)}"
    )
    brut = await asyncio.to_thread(_ssh().executer, ssh_host, cle_privee, cmd, "root")
    idx = brut.find("client\n")
    profil = brut[idx:] if idx >= 0 else brut
    # VM créées avant SYNELIA_VPN_PUBLIC_PORT : forcer remote public (dev01 DNAT).
    ligne_remote = f"remote {client_host} {client_port}\n"
    if profil.startswith("client\n"):
        lignes = profil.splitlines(keepends=True)
        for i, ln in enumerate(lignes):
            if ln.startswith("remote "):
                lignes[i] = ligne_remote
                break
        profil = "".join(lignes)
    return profil


def _ovpn_bidon(nom: str, utilisateur: str, endpoint: str, port: str = "1194") -> str:
    return (
        "client\n"
        "dev tun\n"
        "proto udp\n"
        f"remote {endpoint} {port}\n"
        "auth-user-pass\n"
        f"<ca>\n-----BEGIN CERTIFICATE-----\n{nom}://{utilisateur}/{nouvel_id()}\n"
        "-----END CERTIFICATE-----\n</ca>\n"
    )
