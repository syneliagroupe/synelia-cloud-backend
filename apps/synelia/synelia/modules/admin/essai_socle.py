"""Essai de mise en service d'un socle : un échantillon de vraies ressources, créées par les mêmes
pilotes que celles des clients, vérifiées une à une, puis toutes supprimées.

Un socle déclaré reste invisible des clients (`miseEnService.statut == "a_tester"`) jusqu'à un
essai réussi, ou jusqu'à ce qu'un administrateur l'ouvre malgré l'échec.

Une vérification qui échoue n'arrête pas les autres : le travail note son résultat dans
`contexte["resultats"]` et continue. Une fonction que le socle n'a pas est `absent`, sans bloquer.

Tout ce que l'essai crée vit dans un Espace à lui, au code tiré au hasard, noté sur le socle
(secret `essai`) **avant** la première création. Le nettoyage part de ce seul code : il vaut donc
aussi pour un essai interrompu, que le worker reprend jusqu'à ce qu'il ne reste rien."""

from __future__ import annotations

import asyncio
import json
import re
import secrets as alea
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from sqlalchemy import select, update
from synelia_contract import modeles as m
from synelia_contract import workflows
from synelia_db.modeles import Ressource, Travail
from synelia_fournisseurs import (
    Gabarit,
    PiloteEspace,
    PiloteKubernetes,
    PiloteLb,
    PiloteReseau,
    PiloteVm,
    PiloteVolume,
    PiloteVpn,
    PoolSpec,
    RegleFlux,
    SpecCluster,
    SpecEspace,
    SpecLb,
    SpecVm,
    SpecVpn,
    StatutVm,
    pilote,
)
from synelia_fournisseurs.proxmox import SocleProxmox
from synelia_fournisseurs.registre import PILOTES
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id
from synelia_kernel.journal import journal

from synelia import cibles
from synelia.cibles import depot_backend, depot_ip_essai
from synelia.deps.contexte import Contexte
from synelia.travaux import Executeur, demarrer_travail, executeur
from synelia.travaux.moteur import DELAI_SANS_PROGRES

log = journal("essai_socle")

TYPE = "socle.essai"
CLES = (
    "connexion",
    "images",
    "espace",
    "vm",
    "alimentation",
    "taille",
    "volume",
    "instantane",
    "sauvegarde",
    "ip",
    "flux",
    "lb",
    "vpn",
    "k8s",
    "copies",
    "migration",
    "nettoyage",
)
_NOMS: dict[str, str] = dict(zip(CLES, (e["nom"] for e in workflows.etapes(TYPE)), strict=True))
_AVANT = {
    "connexion": (),
    "images": ("connexion",),
    "espace": ("connexion",),
    "vm": ("images", "espace"),
    "vpn": ("images", "espace"),
    "k8s": ("images", "espace"),
}
_MAX_VM = 5  # une par serveur physique ; au-delà, l'essai durerait sans rien apprendre
_INTERNET = "curl -fsS -o /dev/null -m 20 --retry 3 --retry-all-errors https://github.com"


class Absent(Exception):
    """Le socle n'a pas cette fonction : elle n'est pas vendue, rien à vérifier."""


class NonExecute(Exception):
    """Impossible à vérifier : ce qu'il aurait fallu a échoué plus tôt."""


class Rate(Exception):
    """La ressource existe mais ne fait pas ce qu'un client en attendrait."""


async def _jusqu_a(essai: Callable[[], Awaitable[bool]], delai_s: float, sinon: str) -> None:
    fin = time.monotonic() + delai_s
    while not await essai():
        if time.monotonic() > fin:
            raise Rate(sinon)
        await asyncio.sleep(3)


async def _banniere(adresse: str) -> bool:
    """Vrai si le port 22 répond depuis ici, message d'accueil de SSH compris."""
    try:
        lire, ecrire = await asyncio.wait_for(asyncio.open_connection(adresse, 22), 8)
    except (OSError, TimeoutError):
        return False
    try:
        return (await asyncio.wait_for(lire.read(4), 8)) == b"SSH-"
    except (OSError, TimeoutError):
        return False
    finally:
        ecrire.close()


async def etat_note(ctx: Contexte, backend_id: str) -> dict[str, Any]:
    """Ce qu'un essai a pu laisser sur ce socle ; vide quand tout est supprimé."""
    return json.loads((await depot_backend.secrets(ctx, backend_id)).get("essai") or "{}")


class Essai:
    def __init__(self, ctx: Contexte, travail: Travail, b: m.Backend, etat: dict) -> None:
        self.ctx, self.travail, self.b, self.etat = ctx, travail, b, etat
        self.code: str = travail.entree["code"]
        self.resultats: dict[str, dict] = travail.contexte.get("resultats") or {}

    # ── outils ───────────────────────────────────────────────────────────
    async def garder(self, **quoi: Any) -> None:
        self.etat.update(quoi)
        await depot_backend.definir_secrets(self.ctx, self.b.id, {"essai": json.dumps(self.etat)})
        await self.ctx.session.commit()

    @property
    def espace(self) -> dict[str, str]:
        return self.etat["espace"]

    @property
    def vms(self) -> list[str]:
        return self.etat["vms"]

    @property
    def grappe(self) -> bool:
        """Plusieurs serveurs Proxmox ; l'étape « connexion » vient de les compter."""
        return self.b.type == "proxmox" and self.b.hosts > 1

    async def cible(self):
        return await cibles.cible_du_socle(self.ctx, self.b, self.etat.get("espace") or {})

    async def pilote(self, port: type) -> Any:
        return pilote(await self.cible(), port)

    async def exiger(self, capacite: str, sinon: str) -> None:
        if capacite not in await cibles.capacites_du_socle(self.ctx, self.b):
            raise Absent(sinon)

    async def proxmox(self) -> SocleProxmox | None:
        """L'accès à l'intérieur des machines, par l'agent invité ; `None` ailleurs."""
        c = await self.cible()
        return SocleProxmox(c.config) if c.type == "proxmox" else None

    async def dans(self, vm: str, script: str, sinon: str = "", delai_s: float = 600) -> str:
        p = await self.proxmox()
        assert p is not None
        try:
            return (await asyncio.to_thread(p.executer, vm, script, delai_s)).strip()
        except erreurs.AppError as exc:
            raise Rate(f"{sinon} ({exc.message})" if sinon else exc.message) from exc

    async def attendre(self, vm: str, voulu: StatutVm) -> None:
        p = await self.pilote(PiloteVm)

        async def y_est() -> bool:
            return await p.statut(vm) == voulu

        await _jusqu_a(y_est, 300, f"La machine n'est pas passée à l'état « {voulu.value} ».")

    async def vivante(self, vm: str) -> None:
        """Le système répond : l'agent invité sur Proxmox, une invite à la console sur OpenStack."""
        c = await self.cible()
        if c.type == "proxmox":
            await self.dans(vm, "true", "L'agent invité (qemu-guest-agent) ne répond pas")
        elif c.type == "openstack":
            p = pilote(c, PiloteVm)

            async def invite() -> bool:
                return any("login:" in ligne for ligne in await p.journaux(vm, 50))

            await _jusqu_a(invite, 600, "La console ne montre pas d'invite de connexion.")

    async def adresse(self) -> str:
        """Une adresse des plages du socle, inscrite pour qu'aucun client ne la reçoive."""
        a = await cibles.adresse_libre_du_socle(self.ctx, self.b)
        if a is None:
            raise Rate("Aucune adresse libre : déclarez une plage d'IP publiques sur ce socle.")
        ip = m.IpPublique(id=nouvel_id(), espaceId=self.code, adresse=a.partition("/")[0])
        await depot_ip_essai.creer(self.ctx, ip, parent_id=self.b.id)
        await self.ctx.session.commit()
        return a

    # ── vérifications ────────────────────────────────────────────────────
    async def connexion(self) -> str:
        dit = await cibles.relever_socle(self.ctx, self.b)
        version = f"Version {dit['version']}. " if dit.get("version") else ""
        return f"{version}{dit.get('message') or 'Connexion acceptée.'}"

    async def _image(self) -> Any:
        images = await (await self.pilote(PiloteVm)).images()
        voulue = (await depot_backend.secrets(self.ctx, self.b.id)).get("modele_linux")
        if im := next((i for i in images if voulue and i.id == voulue), None):
            return im
        for motif in (r"ubuntu.*24", r"ubuntu", r"debian", r"^(?!.*windows)"):
            if im := next((i for i in images if re.search(motif, i.nom, re.I)), None):
                return im
        raise Rate("Aucun système Linux n'est proposé : ajoutez une image ou un gabarit.")

    async def images(self) -> str:
        p = await self.pilote(PiloteVm)
        tailles, images = await p.gabarits(), await p.images()
        if not tailles:
            raise Rate("Aucune taille de machine n'est proposée.")
        choisie = await self._image()
        dit = f"{len(images)} systèmes, {len(tailles)} tailles. Essai avec « {choisie.nom} »."
        if (px := await self.proxmox()) and self.grappe:
            if sans := await asyncio.to_thread(px.noeuds_sans_modele, choisie.id):
                dit += (
                    f" Gabarit non copié sur {', '.join(sans)} : y créer une machine demandera "
                    "que le serveur qui l'a soit allumé."
                )
        return dit

    async def creer_espace(self) -> str:
        if self.etat and self.etat["code"] != self.code:
            autre = await self.ctx.session.get(Travail, self.etat["travail"])
            if autre is not None and en_cours(autre):
                raise Rate("Un autre essai de ce socle est en cours.")
            await _vider(self.ctx, self.b, self.etat)
        cidr = await cibles.plage_d_essai(self.ctx, self.b, self.code)
        self.etat = {}
        await self.garder(code=self.code, travail=self.travail.id, cidr=cidr, espace={}, vms=[])
        spec = SpecEspace(self.code, self.code, self.b.site, cidr, 32, 64, 1)
        espace = await (await self.pilote(PiloteEspace)).creer(spec)
        await self.garder(espace=espace)
        return f"Réseau {cidr}."

    async def _taille(self) -> Gabarit:
        c = await self.cible()
        if c.type == "proxmox":
            return Gabarit("essai", "essai", 1, 1, 10)
        toutes = sorted(
            await pilote(c, PiloteVm).gabarits(), key=lambda g: (g.vcpu, g.ram_go, g.disque_go)
        )
        for disque in (10, 5, 0):  # sous 5 Go, un système courant ne démarre pas
            if g := next((g for g in toutes if g.disque_go >= disque and g.ram_go >= 1), None):
                return g
        return toutes[0]

    async def vm(self) -> str:
        p, image, taille = await self.pilote(PiloteVm), await self._image(), await self._taille()
        px = await self.proxmox()
        nombre = 1 if p.type == "openstack" else 2
        if self.grappe:
            nombre = max(2, min(self.b.hosts, _MAX_VM))
        for i in range(nombre):
            spec = SpecVm(
                nom=f"{self.code}-{i + 1}",
                image_id=image.id,
                gabarit=taille,
                reseau_id=self.espace.get("reseau_id"),
                # Sur une grappe, ce groupe répartit les machines entre les serveurs.
                etiquettes={"org": self.code, "espace": self.code, "k8s": f"{self.code}-vm"},
            )
            await self.garder(vms=[*self.vms, (await p.creer(spec)).id])
        noeuds = {v.partition("/")[0] for v in self.vms}
        if self.grappe and len(noeuds) < nombre:
            raise Rate(
                f"Les {nombre} machines sont nées sur {', '.join(sorted(noeuds))} seulement."
            )
        for v in self.vms:
            await self.attendre(v, StatutVm.en_marche)
            await self.vivante(v)
            if px:
                ou = f" depuis {v.partition('/')[0]}" if self.grappe else ""
                await self.dans(v, _INTERNET, f"Pas d'accès à Internet{ou}")
        if self.grappe:
            return (
                f"Une machine sur chacun des serveurs {', '.join(sorted(noeuds))}, avec Internet."
            )
        fin = ", avec accès à Internet." if px else "."
        return f"{nombre} machines créées et démarrées{fin}" if nombre > 1 else "Créée, démarrée."

    async def alimentation(self) -> str:
        p, v = await self.pilote(PiloteVm), self.vms[0]
        for action, voulu in (
            ("arret", StatutVm.arretee),
            ("demarrage", StatutVm.en_marche),
            ("redemarrage", StatutVm.en_marche),
        ):
            await p.action(v, action)
            await self.attendre(v, voulu)
        await self.vivante(v)
        return "Arrêtée, démarrée, redémarrée."

    async def taille(self) -> str:
        c, v = await self.cible(), self.vms[0]
        p = pilote(c, PiloteVm)
        await self.exiger("vm.redimensionner", "Changement de taille éteint sur ce socle.")
        if c.type != "proxmox":
            avant = await self._taille()
            plus = [
                g
                for g in await p.gabarits()
                if g.id != avant.id
                and g.vcpu >= avant.vcpu
                and g.ram_go >= avant.ram_go
                and g.disque_go >= avant.disque_go
            ]
            if not plus:
                raise Absent("Une seule taille de machine est proposée.")
            apres = min(plus, key=lambda g: (g.vcpu, g.ram_go, g.disque_go))
            await p.redimensionner(v, apres)
            await self.attendre(v, StatutVm.en_marche)
            return f"De {avant.nom} à {apres.nom}."
        await p.redimensionner(v, Gabarit("essai", "essai", 1, 2, 11))
        await p.action(v, "redemarrage")
        vu = await self.dans(
            v,
            "awk '/MemTotal/{print int($2/1024)}' /proc/meminfo; "
            "lsblk -bdnro SIZE,TYPE | awk '$2==\"disk\"{print $1}' | sort -n | tail -1",
        )
        ram_mo, disque = (int(x) for x in vu.split())
        if ram_mo < 1500 or disque < 11 * 2**30:
            raise Rate(
                f"La machine voit {ram_mo} Mo de mémoire et {disque / 2**30:.0f} Go de disque, "
                "au lieu de 2 Go et 11 Go."
            )
        return "Mémoire et disque agrandis, vus par le système de la machine."

    async def volume(self) -> str:
        c, v = await self.cible(), self.vms[0]
        px = c.type == "proxmox"
        if (c.type, PiloteVolume) in PILOTES:
            p = pilote(c, PiloteVolume).synchrone
        else:
            from synelia.modules.stockage.service import amont_cinder

            if self.b.type == "openstack":
                sinon = "Le service de volumes (Cinder) n'est pas installé."
                await self.exiger("volume_detache", sinon)
            async with cibles.sur_backend(self.ctx, self.b) as epingler:
                p = epingler(amont_cinder())

        async def etat(voulu: str, vol: str) -> None:
            async def y_est() -> bool:
                return await asyncio.to_thread(p.statut_volume, vol) == voulu

            if c.type != "simule":
                await _jusqu_a(y_est, 180, f"Le volume n'est pas passé à l'état « {voulu} ».")

        async def vu(go: int, sinon: str) -> None:
            if px:
                octets = go * 2**30

                async def y_est() -> bool:
                    return str(octets) in (await self.dans(v, "lsblk -bdno SIZE")).split()

                await _jusqu_a(y_est, 60, sinon)

        ne = await asyncio.to_thread(
            p.creer_volume, nom=self.code, taille_go=1, identifiants=self.espace
        )
        vol = await asyncio.to_thread(p.attacher, ne["id"], v) or ne["id"]
        await etat("in-use", vol)
        await vu(1, "Le volume attaché n'apparaît pas dans la machine.")
        await asyncio.to_thread(p.etendre, vol, 2)
        await vu(2, "La machine ne voit pas le volume agrandi.")
        await asyncio.to_thread(p.detacher, vol, v)
        await etat("available", vol)
        await asyncio.to_thread(p.supprimer, vol)
        return "Volume de 1 Go attaché, porté à 2 Go, retiré puis supprimé."

    async def instantane(self) -> str:
        await self.exiger("vm.instantane", "Les instantanés sont éteints sur ce socle.")
        p, v, px = await self.pilote(PiloteVm), self.vms[0], await self.proxmox()
        if px:
            await self.dans(v, "echo avant >/root/essai && sync")
        ref = await p.instantane(v, self.code)
        if px:
            await self.dans(v, "echo apres >/root/essai && sync")
        await p.restaurer(v, ref)
        await self.attendre(v, StatutVm.en_marche)
        await self.vivante(v)
        if px and (lu := await self.dans(v, "cat /root/essai")) != "avant":
            raise Rate(f"Le retour en arrière n'a pas rendu le fichier d'origine (lu : « {lu} »).")
        await p.supprimer_instantane(v, ref)
        return "Pris, restauré, supprimé."

    async def sauvegarde(self) -> str:
        c, v = await self.cible(), self.vms[0]
        if c.type == "proxmox" and not c.config.stockage_sauvegarde:
            raise Absent(
                "Aucun stockage de sauvegarde n'est déclaré : les copies resteraient sur le "
                "disque qu'elles protègent."
            )
        p = pilote(c, PiloteVm)
        ref = await p.sauvegarder(v, self.code)
        if not await p.essayer_copie(v, ref):
            raise Rate("La copie démarre mais son système ne donne pas signe de vie.")
        await p.supprimer_instantane(v, ref)
        return "Copie faite, démarrée dans une machine à part, puis supprimée."

    async def ip(self) -> str:
        await self.exiger(
            "ip_dediee",
            "Aucun pont public déclaré."
            if self.b.type == "proxmox"
            else "Cet OpenStack n'a pas de réseau externe.",
        )
        p, v = await self.pilote(PiloteReseau), self.vms[0]
        if not p.ip_depuis_plages:
            r = await p.reserver_ip(self.espace, None)
            await p.associer_ip(r["id"], v)
            await self.garder(ip=r["adresse"])
            return f"Adresse {r['adresse'] or 'simulée'} posée sur la machine."
        a = await self.adresse()
        r = await p.reserver_ip(self.espace, a)
        await p.associer_ip(r["id"], v)
        adresse, _, passerelle = a.partition("@")
        await self.dans(
            v,
            f"ip -4 -o addr | grep -q ' {adresse} '",
            f"L'adresse {r['adresse']} n'apparaît pas dans la machine",
        )
        await self.dans(
            v,
            # Une passerelle peut taire le ping, jamais l'ARP.
            f"ping -c 3 -W 2 {passerelle} >/dev/null 2>&1; "
            f"ip neigh show to {passerelle} | grep -q lladdr",
            f"La passerelle {passerelle} ne répond pas sur le pont public",
        )
        await p.dissocier_ip(r["id"], v)
        return f"Adresse {r['adresse']} posée, passerelle {passerelle} jointe, adresse rendue."

    async def flux(self) -> str:
        p, px = await self.pilote(PiloteReseau), await self.proxmox()
        if px:
            membres = self.vms[1:]
            adresses = [await (await self.pilote(PiloteVm)).ip_privee(v) for v in membres]

            async def ouvert(ip: str | None) -> bool:
                essai = f"timeout 8 bash -c 'exec 3<>/dev/tcp/{ip}/22; head -c 4 <&3' 2>/dev/null"
                return await self.dans(self.vms[0], f"{essai} || true") == "SSH-"

            source = self.etat["cidr"]
            sans_regle = "Le pare-feu de Proxmox n'est pas actif au niveau du centre de données"
        else:
            membres, adresses = self.vms, [self.etat.get("ip")] * len(self.vms)
            if p.type == "openstack" and not adresses[0]:
                if self.resultats["ip"]["statut"] == "absent":
                    raise Absent("Sans adresse publique, le trafic ne s'essaie pas d'ici.")
                raise NonExecute(f"Demande d'abord : {_NOMS['ip']}.")

            async def ouvert(ip: str | None) -> bool:
                return await _banniere(ip or "")

            source = "0.0.0.0/0"
            sans_regle = "Les groupes de sécurité ne filtrent rien"

        reel = p.type != "simule"
        if reel:
            for ip in adresses:
                if await ouvert(ip):
                    raise Rate(f"Le port 22 est joignable sans aucune règle. {sans_regle}.")
        groupe = await p.creer_groupe(self.espace, f"{self.code}-ssh", None)
        await p.ajouter_regle(groupe, RegleFlux("essai", "in", "tcp", "22", source))
        for v, ip in zip(membres, adresses, strict=True):
            await p.attacher_groupe(groupe, v)
            if reel:
                await _jusqu_a(
                    lambda ip=ip: ouvert(ip), 90, f"Le port 22 de {ip}, ouvert, reste injoignable."
                )
        return "Fermé sans règle, ouvert par un groupe de sécurité, entre toutes les machines."

    async def lb(self) -> str:
        await self.exiger("lb", "Le répartiteur de charge (Octavia) n'est pas installé.")
        c = await self.cible()
        if (c.type, PiloteLb) in PILOTES:
            return await self._lb_traefik(pilote(c, PiloteLb))
        from synelia.modules.reseau.service import amont

        public = "ip_dediee" in await cibles.capacites_du_socle(self.ctx, self.b)
        async with cibles.sur_backend(self.ctx, self.b) as epingler:
            net = epingler(amont())
        r = await asyncio.to_thread(
            net.creer_load_balancer,
            projet_id=self.espace.get("projet_id"),
            nom=self.code,
            reseau_id=self.espace.get("reseau_id"),
            layer="l7",
            exposure="public" if public else "private",
            listeners=[{"protocole": "http", "port": 80}],
        )
        if c.type == "openstack" and public:
            adresse = r.get("fip_adresse")

            async def repond() -> bool:
                try:  # sans membre, Octavia répond 503 : c'est bien lui
                    async with httpx.AsyncClient(timeout=8, trust_env=False) as h:
                        await h.get(f"http://{adresse}/")
                except httpx.HTTPError:
                    return False
                return True

            await _jusqu_a(repond, 120, f"Le répartiteur ne répond pas sur {adresse}.")
        await asyncio.to_thread(net.supprimer_load_balancer, r["id"])
        if r.get("fip_id"):
            await asyncio.to_thread(net.supprimer_ip_flottante_lb, r["fip_id"])
        return "Créé, joint, supprimé."

    async def _lb_traefik(self, p: Any) -> str:
        r = self.ctx.reglages
        config = f"{r.url_publique}{r.prefixe_api}/interne/lb/{self.code}/essai/traefik"
        s = await p.creer(
            SpecLb(
                nom=self.code,
                ecouteurs=(("http", 80),),
                url_config=config,
                jeton=alea.token_urlsafe(24),
                reseau_id=self.espace.get("reseau_id"),
                cidr=self.etat["cidr"],
                etiquettes={"org": self.code, "espace": self.code},
            )
        )
        code_http = "curl -s -o /dev/null -m 10 -w '%{http_code}' "

        async def repond() -> bool:
            vu = await self.dans(self.vms[0], f"{code_http} http://{s['lb_ip_privee']}/ || true")
            return vu not in ("", "000")

        await _jusqu_a(repond, 120, "Le répartiteur ne répond pas aux machines de l'Espace.")
        if await self.dans(s["lb_vm_id"], f"{code_http} '{config}' || true") in ("", "000"):
            raise Rate(
                f"Le répartiteur ne joint pas Synelia Cloud à l'adresse {r.url_publique}, où il lit "
                "ses réglages : corrigez SYNELIA_URL_PUBLIQUE ou la route réseau."
            )
        await p.supprimer(s)
        return "Créé, joint depuis une machine, supprimé."

    async def vpn(self) -> str:
        from synelia.modules.espaces import openvpn

        await self.exiger(
            "vpn",
            "Aucun pont public déclaré."
            if self.b.type == "proxmox"
            else "Cet OpenStack n'a pas de réseau externe.",
        )
        if not self.ctx.reglages.openvpn_actif:
            raise Absent("Le VPN est éteint dans les réglages de la plateforme.")
        c, cidr = await self.cible(), self.etat["cidr"]
        if c.type == "simule":
            return "Passerelle simulée."
        if (c.type, PiloteVpn) in PILOTES:
            p = pilote(c, PiloteVpn)
            reseau = self.espace.get("reseau_id")
            s = await p.creer(SpecVpn(self.code, cidr, await self.adresse(), reseau))
            profil = await p.emettre_profil(s, "essai", s["vpn_endpoint"], "1194")
            await p.supprimer(s)
        else:
            async with cibles.sur_backend(self.ctx, self.b):
                s = await openvpn.creer_passerelle_openstack(
                    self.code, cidr, self.code, self.code, self.espace, exposer=False
                )
                profil = await openvpn.profil_par_ssh(
                    s["endpoint"], s["ssh_prive"], "essai", s["client_host"], s["client_port"]
                )
        if "client" not in profil:
            raise Rate("La passerelle n'a pas émis de profil de connexion.")
        return "Passerelle créée, profil de connexion émis."

    async def k8s(self) -> str:
        await self.exiger("k8s", "Kubernetes (Magnum) n'est pas installé.")
        c = await self.cible()
        p, cle = pilote(c, PiloteKubernetes), None
        if c.type == "openstack":  # Magnum attend une paire de clés, comme pour un client
            from synelia_openstack.ssh import SshReel

            from synelia.modules.vms.service import amont as nova

            async with cibles.sur_backend(self.ctx, self.b) as epingler:
                compute = epingler(nova())
            paire = await asyncio.to_thread(SshReel().generer_cle)
            cle = await asyncio.to_thread(compute.assurer_keypair, self.code, paire["publique"])
        cl = await p.creer(
            SpecCluster(
                nom=self.code,
                pools=(PoolSpec("essai", 1, 2, 2, 20),),
                reseau_id=self.espace.get("reseau_id"),
                cidr=self.etat["cidr"],
                cle_ssh=cle,
                etiquettes={"org": self.code, "espace": self.code},
            )
        )

        async def pret() -> bool:
            statut = await p.statut(cl["id"])
            if "FAILED" in statut:
                raise Rate(f"Le socle annonce l'échec du cluster ({statut}).")
            return statut.endswith("COMPLETE")

        # Sous DELAI_SANS_PROGRES : au-delà, l'essai passerait pour mort.
        await _jusqu_a(pret, 25 * 60, "Le cluster n'est pas prêt après 25 minutes.")
        if p.est_reel and "clusters" not in (await p.kubeconfig(cl["id"]) or ""):
            raise Rate("Le cluster est prêt mais son fichier d'accès (kubeconfig) manque.")
        await p.supprimer(cl["id"])
        return "Un control plane et un nœud prêts, fichier d'accès lu."

    async def copies(self) -> str:
        px = await self.proxmox()
        if px is None:
            raise Absent("Socle simulé.")
        return await asyncio.to_thread(px.attendre_copies, self.vms[0])

    async def migration(self) -> str:
        await self.exiger("vm.migrer", "Un seul serveur : rien où déplacer une machine.")
        if self.b.hosts < 2:
            raise Absent("Un seul serveur : rien où déplacer une machine.")
        p, v, px = await self.pilote(PiloteVm), self.vms[0], await self.proxmox()
        duree = "cut -d. -f1 /proc/uptime"
        avant = int(await self.dans(v, duree)) if px else 0
        arrivee = await p.migrer(v)
        await self.attendre(v, StatutVm.en_marche)
        if px:
            if int(await self.dans(v, duree)) < avant:
                raise Rate("La machine a redémarré pendant son déplacement.")
            await self.dans(v, _INTERNET, f"Plus d'accès à Internet une fois sur {arrivee}")
        elif self.resultats["flux"]["statut"] == "reussi" and p.type == "openstack":
            await _jusqu_a(
                lambda: _banniere(self.etat["ip"]), 90, "Injoignable après son déplacement."
            )
        return f"Déplacée sans arrêt vers {arrivee}, réseau conservé."


_ETAPES: dict[str, Callable[[Essai], Awaitable[str]]] = {
    c: getattr(Essai, "creer_espace" if c == "espace" else c) for c in CLES if c != "nettoyage"
}


async def _verifier(e: Essai, cle: str) -> tuple[str, str]:
    """(statut, détail) d'une vérification ; seule une panne de la base remonte."""
    requis = _AVANT.get(cle, ("vm",))
    if manque := [c for c in requis if e.resultats.get(c, {}).get("statut") != "reussi"]:
        return "non_execute", f"Demande d'abord : {_NOMS[manque[0]]}."
    if "espace" in requis or "vm" in requis:
        if e.etat.get("code") != e.code:  # essai interrompu, nettoyé puis relancé à cette étape
            return "echoue", "Les ressources d'essai ont été supprimées : lancez un nouvel essai."
    try:
        return "reussi", await _ETAPES[cle](e)
    except Absent as exc:
        return "absent", str(exc)
    except NonExecute as exc:
        return "non_execute", str(exc)
    except Rate as exc:
        return "echoue", str(exc)
    except erreurs.AppError as exc:
        return ("absent" if exc.code == "non_porte" else "echoue"), exc.message
    except Exception as exc:  # noqa: BLE001 — un bug de pilote est aussi un résultat d'essai
        log.error("essai_socle.erreur", etape=cle, exc_info=True)
        return "echoue", f"Erreur inattendue ({type(exc).__name__}) : {str(exc)[:200]}"


async def _vider(ctx: Contexte, b: m.Backend, etat: dict[str, Any]) -> None:
    cible = await cibles.cible_du_socle(ctx, b, etat.get("espace") or {})
    await pilote(cible, PiloteVm).supprimer_marquees(etat["travail"])
    await pilote(cible, PiloteEspace).vider(etat["code"])
    for ip in await depot_ip_essai.tous(ctx, parent_id=b.id):
        if ip.espaceId == etat["code"]:
            await depot_ip_essai.supprimer(ctx, ip.id)
    await depot_backend.definir_secrets(ctx, b.id, {"essai": ""})


async def purger(ctx: Contexte, travail: Travail) -> None:
    """Supprime tout ce que cet essai a pu créer. Lève tant qu'il en reste ; le worker réessaie
    toutes les cinq minutes, sur la foi de `etape_interrompue`."""
    b = await depot_backend.trouver(ctx, travail.entree["backendId"])
    etat = await etat_note(ctx, b.id) if b else {}
    if b and etat.get("code") == travail.entree["code"]:
        if "etape_interrompue" not in travail.contexte:
            travail.contexte = {**travail.contexte, "etape_interrompue": 0}
            await ctx.session.commit()
        await _vider(ctx, b, etat)
    dettes = {"etape_interrompue", "compensation_due"}
    travail.contexte = {k: v for k, v in travail.contexte.items() if k not in dettes}


@executeur(TYPE)
class ExecuteurEssaiSocle(Executeur):
    compensable = True
    cree_serveurs = True  # la compensation passe par `cibles.purger_travail`, donc `purger`

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str:
        cle = travail.entree["etapes"][index]
        debut = time.monotonic()
        if cle == "nettoyage":
            travail.contexte = {**travail.contexte, "termine": True}
            await ctx.session.commit()
            await purger(ctx, travail)
            statut, detail = "reussi", "Il ne reste rien sur le socle."
        else:
            b = await depot_backend.obtenir(ctx, travail.entree["backendId"])
            essai = Essai(ctx, travail, b, await etat_note(ctx, b.id))
            statut, detail = await _verifier(essai, cle)
        resultat = {"statut": statut, "detail": detail, "dureeS": int(time.monotonic() - debut)}
        resultats = {**(travail.contexte.get("resultats") or {}), cle: resultat}
        travail.contexte = {**travail.contexte, "resultats": resultats}
        return {"echoue": "Échec : ", "absent": "Absent : "}.get(statut, "") + detail

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        if dit := _rates(travail):
            raise erreurs.conflit(dit, code="essai_echoue")
        b = await depot_backend.obtenir(ctx, travail.entree["backendId"])
        if b.miseEnService is not None and b.miseEnService.statut != "ouverte":
            await _ouvrir(ctx, b, "ouverte")


def _rates(t: Travail) -> str | None:
    resultats = t.contexte.get("resultats") or {}
    noms = [_NOMS[c] for c, r in resultats.items() if r["statut"] == "echoue"]
    return f"En échec : {', '.join(noms)}." if noms else None


def _message(t: Travail) -> str | None:
    if en_cours(t) or t.statut == "done":
        return None
    nettoye = "nettoyage" in (t.contexte.get("resultats") or {})
    return (_rates(t) if nettoye else None) or (t.erreur or {}).get("message")


async def _ouvrir(ctx: Contexte, b: m.Backend, statut: Any, motif: str | None = None) -> m.Backend:
    par = ctx.principal.email if ctx.principal else None
    mise = m.MiseEnService(statut=statut, le=maintenant(), par=par, motif=motif)
    return await depot_backend.modifier(ctx, b.id, {"miseEnService": mise.model_dump(mode="json")})


# ── ce que l'écran d'administration en voit ──────────────────────────────────
def en_cours(t: Travail) -> bool:
    return t.statut in {"queued", "running"} and maintenant() - t.modifie_le < DELAI_SANS_PROGRES


def _statut(t: Travail) -> str:
    if en_cours(t):
        return "en_cours"
    if t.statut == "done":
        return "reussi"
    return "echoue" if t.contexte.get("termine") else "interrompu"


def _etape(t: Travail, cle: str, tache: dict[str, Any]) -> dict[str, Any]:
    if r := (t.contexte.get("resultats") or {}).get(cle):
        return {"cle": cle, "nom": tache["nom"], **r}
    if en_cours(t):
        statut = "en_cours" if tache["statut"] == "running" else "a_venir"
    else:
        rate = cle == "nettoyage" and tache["statut"] == "failed"
        statut = "echoue" if rate else "non_execute"
    vu = {"cle": cle, "nom": tache["nom"], "statut": statut}
    return {**vu, "detail": tache["message"]} if tache.get("message") else vu


async def _essais(ctx: Contexte, backend_id: str, n: int) -> list[Travail]:
    q = select(Travail).where(Travail.type == TYPE, Travail.cible_id == backend_id)
    return list((await ctx.session.scalars(q.order_by(Travail.started_at.desc()).limit(n))).all())


async def lister(ctx: Contexte, backend_id: str) -> list[dict[str, Any]]:
    await depot_backend.obtenir(ctx, backend_id)
    reste = (await etat_note(ctx, backend_id)).get("code")
    return [
        {
            "id": t.id,
            "backendId": backend_id,
            "statut": _statut(t),
            "lanceLe": t.started_at,
            "termineLe": t.termine_le,
            "dureeS": t.duree_s,
            "message": _message(t),
            "resteANettoyer": reste == t.entree["code"] and not en_cours(t),
            "etapes": [
                _etape(t, cle, x) for cle, x in zip(t.entree["etapes"], t.taches, strict=True)
            ],
        }
        for t in await _essais(ctx, backend_id, 20)
    ]


async def exiger_libre(ctx: Contexte, backend_id: str) -> Travail | None:
    """Refuse pendant un essai. Rend le dernier. Verrouille le socle jusqu'au prochain commit."""
    await ctx.session.execute(
        update(Ressource).where(Ressource.id == backend_id).values(modifie_le=Ressource.modifie_le)
    )
    dernier = next(iter(await _essais(ctx, backend_id, 1)), None)
    if dernier is not None and en_cours(dernier):
        raise erreurs.conflit("Un essai de ce socle est en cours.", code="essai_en_cours")
    return dernier


async def lancer(ctx: Contexte, b: m.Backend) -> dict[str, Any]:
    if b.type not in cibles.ISOLATION:
        raise erreurs.non_porte(f"Aucun pilote pour le type {b.type}.")
    dernier = await exiger_libre(ctx, b.id)
    if dernier is not None and dernier.statut in {"queued", "running"}:
        # Son exécutant est mort ; s'il ne l'est pas, il s'arrêtera à sa prochaine étape.
        dernier.statut, dernier.termine_le = "failed", maintenant()
        dernier.erreur = {"message": "Interrompu : aucun progrès depuis 30 minutes."}
    cles = [c for c in CLES if c != "copies" or b.type == "proxmox"]
    durees: dict[str, Any] = dict(zip(CLES, workflows.etapes(TYPE), strict=True))
    return await demarrer_travail(
        ctx,
        TYPE,
        b.code,
        cible_type="backend",
        cible_id=b.id,
        entree={"backendId": b.id, "code": f"essai-{alea.token_hex(4)}", "etapes": cles},
        etapes=[durees[c] for c in cles],
        plateforme=True,
    )


async def ouvrir_malgre_tout(ctx: Contexte, b: m.Backend, motif: str) -> m.Backend:
    if not cibles.non_teste(b):
        raise erreurs.conflit("Ce socle est déjà ouvert.", code="socle_ouvert")
    dernier = await exiger_libre(ctx, b.id)
    if dernier is None or not dernier.contexte.get("termine"):
        raise erreurs.conflit(
            "Menez d'abord un essai à son terme : son résultat dit ce que vous acceptez.",
            code="essai_requis",
        )
    return await _ouvrir(ctx, b, "forcee", motif)
