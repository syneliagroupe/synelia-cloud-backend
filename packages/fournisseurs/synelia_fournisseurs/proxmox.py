"""Pilote Proxmox VE (cible 9.3) : le port `PiloteVm` sur l'API REST `/api2/json`.

Ce que Proxmox pense autrement qu'OpenStack, et comment ce pilote le traite :

- **Pas de Glance.** Une « image » est une VM-gabarit (`template: 1`) qu'on clone ; son id
  dans le port est son VMID.
- **Pas de flavors.** La taille se pose à la VM (`cores`, `memory`, disque redimensionné) ;
  le catalogue de gabarits vient de la configuration du backend.
- **Tâches asynchrones.** Toute mutation rend un UPID ; le pilote attend la fin de la tâche,
  borné, et traduit `exitstatus` en erreur. L'appelant ne voit jamais d'UPID.
- **Placement explicite.** Proxmox n'ordonnance pas : le nœud vient de la configuration.
- **Instantanés par VM**, ce que le contrat expose déjà (`/vms/{vmId}/instantanes`).
- **Identité.** L'id rendu est `<nœud>/<vmid>`. Un VMID peut changer à la restauration ;
  PVE 9.3 ajoute une identité d'invité stable — à adopter dès que le lab est en 9.3 et le
  schéma d'API relevé (aucun nom de champ n'est inventé ici).

Ce qui n'est pas porté est absent de `capacites` et lève `422 non_porte` :
console web (le ticket VNC exige la session de l'interface Proxmox), cloud-init libre
(un `user-data` complet exige un stockage `snippets` que l'API ne sait pas alimenter : les
clés SSH, l'utilisateur et le réseau passent par les champs cloud-init natifs de Proxmox).
"""

from __future__ import annotations

import hashlib
import ipaddress
import itertools
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx
from synelia_kernel import erreurs
from synelia_kernel.ids import nouvel_id

from synelia_fournisseurs import vm as v
from synelia_fournisseurs.espace import SpecEspace
from synelia_fournisseurs.reseau import IP_DEDIEE, RegleFlux

_STATUTS = {"running": v.StatutVm.en_marche, "stopped": v.StatutVm.arretee}
_ATTENTE_TACHE_S = 600  # même borne que `wait_for_server` côté Nova
_TIMEOUT_HTTP_S = 45  # cf. `synelia_openstack.fabrique._TIMEOUT_API_S` : jamais d'attente infinie


@dataclass(frozen=True)
class ConfigProxmox:
    url: str  # https://hote:8006/api2/json
    jeton_id: str  # utilisateur@royaume!nom
    jeton_secret: str
    noeud: str
    verifier_tls: bool = True
    stockage: str = "local-lvm"
    pont: str = "vmbr0"  # pont ou VNet SDN par défaut quand la spec ne donne pas de réseau
    pont_public: str | None = None  # pont relié au lien amont qui porte les plages publiques
    disque: str = "scsi0"
    pool: str | None = None  # pool Proxmox de l'Espace : la frontière de tenance (ACL)
    zone_sdn: str = "synelia"
    stockage_sauvegarde: str | None = (
        None  # PBS ou stockage `backup` : vzdump hors de l'hôte  # zone SDN « simple » (SNAT, dnsmasq) où naissent les VNets
    )
    gabarits: tuple[v.Gabarit, ...] = field(default_factory=tuple)


class _Pve:
    """Transport commun : jeton d'API, erreurs traduites, tâches UPID attendues."""

    type = "proxmox"
    est_reel = True

    def __init__(self, config: ConfigProxmox, client: httpx.Client | None = None) -> None:
        self.cfg = config
        self._http = client or httpx.Client(
            base_url=config.url.rstrip("/"),
            headers={"Authorization": f"PVEAPIToken={config.jeton_id}={config.jeton_secret}"},
            verify=config.verifier_tls,
            timeout=_TIMEOUT_HTTP_S,
        )

    # ── transport ────────────────────────────────────────────────────────
    def _api(self, methode: str, chemin: str, **params: Any) -> Any:
        donnees = {k: v_ for k, v_ in params.items() if v_ is not None}
        try:
            r = self._http.request(
                methode,
                chemin,
                params=donnees if methode in ("GET", "DELETE") else None,
                data=donnees if methode in ("POST", "PUT") else None,
            )
        except httpx.HTTPError as exc:
            raise erreurs.amont_indisponible("proxmox", f"Proxmox injoignable : {exc}") from None
        if r.status_code >= 400:
            message = (r.json().get("message") if _json(r) else None) or r.reason_phrase
            if "does not exist" in str(message) or r.status_code == 404:
                raise erreurs.introuvable("Machine virtuelle", chemin)
            raise erreurs.amont_indisponible("proxmox", f"Proxmox {r.status_code} : {message}")
        return r.json().get("data")

    def _attendre(self, upid: str | None) -> None:
        if not upid:
            return
        fin = time.monotonic() + _ATTENTE_TACHE_S
        while time.monotonic() < fin:
            t = self._api("GET", f"/nodes/{self.cfg.noeud}/tasks/{quote(upid, safe='')}/status")
            if t.get("status") == "stopped":
                if t.get("exitstatus") != "OK":
                    raise erreurs.amont_indisponible(
                        "proxmox", f"Tâche Proxmox en échec : {t.get('exitstatus')}"
                    )
                return
            time.sleep(1)
        raise erreurs.amont_indisponible("proxmox", "Tâche Proxmox non terminée à temps.")

    def _qemu(self, vm_id: str) -> str:
        noeud, _, vmid = vm_id.partition("/")
        if not vmid.isdigit():
            raise erreurs.introuvable("Machine virtuelle", vm_id)
        return f"/nodes/{noeud}/qemu/{vmid}"

    def _tolerer_404(self, f) -> None:
        try:
            f()
        except erreurs.AppError as exc:
            if exc.statut != 404:
                raise

    def _appliquer_sdn(self) -> None:
        self._attendre(self._api("PUT", "/cluster/sdn"))


class VmProxmox(_Pve):
    capacites = frozenset({v.INSTANTANE, v.REDIMENSIONNER, v.TAILLE_LIBRE})

    # ── catalogue ────────────────────────────────────────────────────────
    def gabarits(self) -> list[v.Gabarit]:
        return list(self.cfg.gabarits)

    def images(self) -> list[v.ImageOs]:
        vms = self._api("GET", f"/nodes/{self.cfg.noeud}/qemu") or []
        return [
            v.ImageOs(str(x["vmid"]), x.get("name") or str(x["vmid"]))
            for x in vms
            if x.get("template")
        ]

    # ── cycle de vie ─────────────────────────────────────────────────────
    def creer(self, spec: v.SpecVm) -> v.VmAmont:
        if spec.cloud_init:
            raise erreurs.non_porte(
                "Proxmox : un cloud-init complet exige un stockage « snippets » que l'API "
                "n'alimente pas. Seuls l'utilisateur, la clé SSH et le réseau sont posés."
            )
        if not spec.image_id.isdigit():
            raise erreurs.validation(
                "Image inconnue sur ce backend Proxmox.", {"imageId": "VMID d'un gabarit attendu."}
            )
        n = self.cfg.noeud
        vmid = int(self._api("GET", "/cluster/nextid"))
        vm_id = f"{n}/{vmid}"
        self._attendre(
            self._api(
                "POST",
                f"/nodes/{n}/qemu/{spec.image_id}/clone",
                newid=vmid,
                name=_nom_dns(spec.nom),
                full=1,
                storage=self.cfg.stockage,
                pool=self.cfg.pool,
            )
        )
        try:
            self._api(
                "PUT",
                self._qemu(vm_id) + "/config",
                cores=spec.gabarit.vcpu,
                memory=spec.gabarit.ram_go * 1024,
                net0=f"virtio,bridge={spec.reseau_id or self.cfg.pont},firewall=1",
                ipconfig0="ip=dhcp",
                # Proxmox attend `sshkeys` encodé URL *dans* la valeur du formulaire.
                sshkeys=quote("\n".join(spec.cles_ssh_publiques), safe="")
                if spec.cles_ssh_publiques
                else None,
                tags=";".join(f"{k}-{val}" for k, val in spec.etiquettes.items() if val) or None,
            )
            self._attendre(
                self._api(
                    "PUT",
                    self._qemu(vm_id) + "/resize",
                    disk=self.cfg.disque,
                    size=f"{spec.gabarit.disque_go}G",
                )
            )
            # Refus par défaut en entrée : seuls les groupes de sécurité ouvrent un flux.
            self._api("PUT", self._qemu(vm_id) + "/firewall/options", enable=1, policy_in="DROP")
            for groupe in spec.groupes_securite:
                self._api(
                    "POST",
                    self._qemu(vm_id) + "/firewall/rules",
                    type="group",
                    action=groupe,
                    enable=1,
                )
            self._attendre(self._api("POST", self._qemu(vm_id) + "/status/start"))
        except Exception:
            # Même règle que Nova (`compute.py`) : pas d'orphelin dont personne n'a l'id.
            try:
                self.supprimer(vm_id)
            except Exception:  # noqa: BLE001, S110 — best effort, l'erreur d'origine prime
                pass
            raise
        return v.VmAmont(vm_id, v.StatutVm.en_marche, self.ip_privee(vm_id))

    def statut(self, vm_id: str) -> v.StatutVm:
        try:
            s = self._api("GET", self._qemu(vm_id) + "/status/current")
        except erreurs.AppError as exc:
            if exc.statut == 404:
                return v.StatutVm.absente
            raise
        if s.get("lock"):
            return v.StatutVm.en_cours
        return _STATUTS.get(s.get("status", ""), v.StatutVm.en_cours)

    def ip_privee(self, vm_id: str) -> str | None:
        """Par l'agent QEMU : `None` tant qu'il ne répond pas (démarrage, agent absent)."""
        try:
            r = self._api("GET", self._qemu(vm_id) + "/agent/network-get-interfaces")
        except erreurs.AppError:
            return None
        for itf in (r or {}).get("result", []):
            if itf.get("name") == "lo":
                continue
            for a in itf.get("ip-addresses", []):
                if a.get("ip-address-type") == "ipv4":
                    return a.get("ip-address")
        return None

    def action(self, vm_id: str, action: v.Action) -> None:
        cible = {"demarrage": "start", "arret": "shutdown", "redemarrage": "reboot"}[action]
        params = {"forceStop": 1, "timeout": 120} if cible == "shutdown" else {}
        self._attendre(self._api("POST", self._qemu(vm_id) + f"/status/{cible}", **params))

    def supprimer(self, vm_id: str) -> None:
        statut = self.statut(vm_id)
        if statut == v.StatutVm.absente:
            return  # déjà supprimée : succès de fait, comme `NotFound` côté Nova
        if statut != v.StatutVm.arretee:
            self._attendre(self._api("POST", self._qemu(vm_id) + "/status/stop"))
        self._attendre(
            self._api("DELETE", self._qemu(vm_id), purge=1, **{"destroy-unreferenced-disks": 1})
        )

    def redimensionner(self, vm_id: str, gabarit: v.Gabarit) -> None:
        self._api(
            "PUT", self._qemu(vm_id) + "/config", cores=gabarit.vcpu, memory=gabarit.ram_go * 1024
        )
        # Proxmox n'agrandit qu'un disque, jamais ne le réduit : `+0G` serait une erreur.
        self._attendre(
            self._api(
                "PUT",
                self._qemu(vm_id) + "/resize",
                disk=self.cfg.disque,
                size=f"{gabarit.disque_go}G",
            )
        )

    def instantane(self, vm_id: str, nom: str) -> str:
        ref = f"s{nouvel_id()[:8]}-{_nom_dns(nom)}"[:40].rstrip("-").replace(".", "-")
        self._attendre(self._api("POST", self._qemu(vm_id) + "/snapshot", snapname=ref))
        return ref

    # Une sauvegarde n'est pas un instantané : l'instantané vit sur le disque qu'il protège.
    # Avec `stockage_sauvegarde`, la sauvegarde est une archive vzdump (PBS) ; sa référence est
    # son volid (`pbs:backup/vm/100/…`), reconnaissable au `:` qu'un nom d'instantané n'a pas.
    def sauvegarder(self, vm_id: str, nom: str) -> str:
        st = self.cfg.stockage_sauvegarde
        if not st:
            return self.instantane(vm_id, nom)
        vmid = vm_id.partition("/")[2]
        self._attendre(
            self._api(
                "POST",
                f"/nodes/{self.cfg.noeud}/vzdump",
                vmid=vmid,
                storage=st,
                mode="snapshot",
                **{"notes-template": nom[:100]},
            )
        )
        archives = self._archives(vmid)
        if not archives:
            raise erreurs.amont_indisponible("proxmox", "vzdump terminé sans archive visible.")
        return max(archives, key=lambda a: a.get("ctime", 0))["volid"]

    def _archives(self, vmid: str) -> list[dict]:
        st = self.cfg.stockage_sauvegarde
        return (
            self._api(
                "GET", f"/nodes/{self.cfg.noeud}/storage/{st}/content", content="backup", vmid=vmid
            )
            or []
        )

    def restaurer(self, vm_id: str, instantane_id: str) -> None:
        if ":" not in instantane_id:
            self._attendre(
                self._api("POST", self._qemu(vm_id) + f"/snapshot/{instantane_id}/rollback")
            )
            return
        noeud, _, vmid = vm_id.partition("/")
        if self.statut(vm_id) != v.StatutVm.arretee:
            self._attendre(self._api("POST", self._qemu(vm_id) + "/status/stop"))
        self._attendre(
            self._api(
                "POST",
                f"/nodes/{noeud}/qemu",
                vmid=vmid,
                archive=instantane_id,
                force=1,
                storage=self.cfg.stockage,
                pool=self.cfg.pool,
            )
        )
        self._attendre(self._api("POST", self._qemu(vm_id) + "/status/start"))

    def instantane_utilisable(self, vm_id: str, instantane_id: str) -> bool:
        if ":" in instantane_id:
            return any(
                a.get("volid") == instantane_id for a in self._archives(vm_id.partition("/")[2])
            )
        try:
            snaps = self._api("GET", self._qemu(vm_id) + "/snapshot") or []
        except erreurs.AppError as exc:
            if exc.statut == 404:
                return False
            raise
        return any(s.get("name") == instantane_id for s in snaps)

    def supprimer_instantane(self, vm_id: str, instantane_id: str) -> None:
        if ":" in instantane_id:
            st = instantane_id.partition(":")[0]
            self._tolerer_404(
                lambda: self._api(
                    "DELETE",
                    f"/nodes/{self.cfg.noeud}/storage/{st}/content/{quote(instantane_id, safe='')}",
                )
            )
            return
        try:
            self._attendre(
                self._api("DELETE", self._qemu(vm_id) + f"/snapshot/{quote(instantane_id)}")
            )
        except erreurs.AppError as exc:
            if exc.statut != 404:
                raise

    def console(self, vm_id: str) -> str:
        raise erreurs.non_porte(
            "Proxmox : la console web exige la session de l'interface Proxmox, "
            "pas encore relayée par le portail."
        )

    def journaux(self, vm_id: str, lignes: int = 20) -> list[str]:
        raise erreurs.non_porte("Proxmox : la sortie console série n'est pas exposée par l'API.")

    def migrer(self, vm_id: str) -> str:
        # ponytail: placement fixé par la config ; `POST …/migrate` quand le multi-nœud arrive.
        raise erreurs.non_porte("Proxmox : migration entre nœuds non portée (nœud unique).")


class EspaceProxmox(_Pve):
    """Pool + groupe avec ACL sur le pool + VNet SDN et son sous-réseau. Isolation applicative."""

    capacites: frozenset[str] = frozenset()  # pas de VPN : il faudrait une IP publique (phase IP)

    def creer(self, spec: SpecEspace) -> dict[str, str]:
        pool = f"espace-{_nom_dns(spec.code)}"[:40]
        vnet = _nom_vnet(spec.code)
        reseau = ipaddress.ip_network(spec.cidr)
        hotes = list(itertools.islice(reseau.hosts(), 2, None))
        if len(hotes) < 4:
            raise erreurs.validation("Réseau trop petit.", {"cidr": "Au moins un /29."})
        fait: list[str] = []
        try:
            self._api("POST", "/pools", poolid=pool, comment=f"Espace {spec.code} ({spec.org_id})")
            fait.append("pool")
            self._api("POST", "/access/groups", groupid=pool, comment=f"Espace {spec.code}")
            fait.append("groupe")
            self._api("PUT", "/access/acl", path=f"/pool/{pool}", roles="PVEVMUser", groups=pool)
            self._api("POST", "/cluster/sdn/vnets", vnet=vnet, zone=self.cfg.zone_sdn, alias=pool)
            fait.append("vnet")
            self._api(
                "POST",
                f"/cluster/sdn/vnets/{vnet}/subnets",
                subnet=str(reseau),
                type="subnet",
                gateway=str(next(reseau.hosts())),
                snat=1,
                **{"dhcp-range": f"start-address={hotes[0]},end-address={hotes[-1]}"},
            )
            self._appliquer_sdn()
        except Exception:
            self._defaire(pool, vnet, fait)
            raise
        return {"proxmox_pool": pool, "reseau_id": vnet, "proxmox_zone": self.cfg.zone_sdn}

    def supprimer(self, secrets: dict[str, str]) -> None:
        pool, vnet = secrets.get("proxmox_pool"), secrets.get("reseau_id")
        if pool and vnet:
            self._defaire(pool, vnet, ["pool", "groupe", "vnet"], strict=True)

    def _defaire(self, pool: str, vnet: str, fait: list[str], strict: bool = False) -> None:
        etapes = []
        if "vnet" in fait:
            etapes += [
                lambda: [
                    self._api("DELETE", f"/cluster/sdn/vnets/{vnet}/subnets/{s['subnet']}")
                    for s in self._api("GET", f"/cluster/sdn/vnets/{vnet}/subnets") or []
                ],
                lambda: self._api("DELETE", f"/cluster/sdn/vnets/{vnet}"),
                self._appliquer_sdn,
            ]
        if "groupe" in fait:
            etapes.append(lambda: self._api("DELETE", f"/access/groups/{pool}"))
        if "pool" in fait:
            # Proxmox refuse de supprimer un pool qui contient encore des VM : voulu.
            etapes.append(lambda: self._api("DELETE", "/pools", poolid=pool))
        for etape in etapes:
            try:
                etape()
            except erreurs.AppError as exc:
                if strict and exc.statut != 404:
                    raise


class ReseauProxmox(_Pve):
    """VNets SDN supplémentaires et groupes de pare-feu de cluster."""

    capacites: frozenset[str] = frozenset({IP_DEDIEE})  # pas de LB : pas d'Octavia

    # IP publique : une seconde interface sur `pont_public`, adresse fixe posée par cloud-init
    # (décision du 2026-12-04). La passerelle publique devient la route par défaut (métrique 0,
    # contre 100 pour le DHCP privé) : les réponses repartent par où la requête est entrée. Une
    # configuration réseau cloud-init ne s'applique qu'au démarrage : attacher ou détacher
    # **redémarre la VM**, et le portail le dit.
    ip_depuis_plages = True

    def reserver_ip(self, espace: dict[str, str], adresse: str | None) -> dict[str, str | None]:
        if not self.cfg.pont_public:
            raise erreurs.non_porte("Ce socle Proxmox n'a pas de pont public déclaré.", IP_DEDIEE)
        if not adresse:
            raise erreurs.conflit(
                "Plus aucune adresse libre dans les plages de ce socle.", "plages_epuisees"
            )
        return {"id": adresse, "adresse": adresse.partition("/")[0]}

    def liberer_ip(self, ip_id: str) -> None:
        return None  # l'adresse retourne à la plage avec la ligne qui la portait

    def associer_ip(self, ip_id: str, vm_id: str) -> None:
        cidr, _, passerelle = ip_id.partition("@")
        self._api(
            "PUT",
            self._qemu(vm_id) + "/config",
            net1=f"virtio,bridge={self.cfg.pont_public},firewall=1",
            ipconfig1=f"ip={cidr},gw={passerelle}",
        )
        self._redemarrer_si_allumee(vm_id)

    def dissocier_ip(self, ip_id: str, vm_id: str | None) -> None:
        if not vm_id:
            return
        try:
            self._api("PUT", self._qemu(vm_id) + "/config", delete="net1,ipconfig1")
        except erreurs.AppError as exc:
            if exc.statut == 404:
                return
            raise
        self._redemarrer_si_allumee(vm_id)

    def _redemarrer_si_allumee(self, vm_id: str) -> None:
        etat = self._api("GET", self._qemu(vm_id) + "/status/current") or {}
        if etat.get("status") == "running":
            self._attendre(self._api("POST", self._qemu(vm_id) + "/status/reboot"))

    def creer_reseau(self, espace: dict[str, str], nom: str, cidr: str) -> dict[str, str]:
        vnet = _nom_vnet(f"{espace.get('proxmox_pool')}/{nom}")
        reseau = ipaddress.ip_network(cidr)
        hotes = list(itertools.islice(reseau.hosts(), 2, None))
        self._api("POST", "/cluster/sdn/vnets", vnet=vnet, zone=self.cfg.zone_sdn, alias=nom[:60])
        try:
            self._api(
                "POST",
                f"/cluster/sdn/vnets/{vnet}/subnets",
                subnet=str(reseau),
                type="subnet",
                gateway=str(next(reseau.hosts())),
                **{"dhcp-range": f"start-address={hotes[0]},end-address={hotes[-1]}"},
            )
            self._appliquer_sdn()
        except Exception:
            self._tolerer_absent(lambda: self.supprimer_reseau(vnet))
            raise
        return {"reseau_id": vnet, "sous_reseau_id": ""}

    def supprimer_reseau(self, reseau_id: str) -> None:
        try:
            for x in self._api("GET", f"/cluster/sdn/vnets/{reseau_id}/subnets") or []:
                self._api("DELETE", f"/cluster/sdn/vnets/{reseau_id}/subnets/{x['subnet']}")
            self._api("DELETE", f"/cluster/sdn/vnets/{reseau_id}")
        except erreurs.AppError as exc:
            if exc.statut != 404:
                raise
            return
        self._appliquer_sdn()

    def reseau_existe(self, reseau_id: str) -> bool | None:
        return self._tolerer_absent(lambda: self._api("GET", f"/cluster/sdn/vnets/{reseau_id}"))

    def creer_groupe(self, espace: dict[str, str], nom: str, description: str | None) -> str:
        # Les groupes sont globaux au cluster : un nom dérivé d'un id neuf, jamais du nom client.
        groupe = "sg" + hashlib.sha1(nouvel_id().encode(), usedforsecurity=False).hexdigest()[:12]
        comment = f"{espace.get('proxmox_pool', '')} · {nom}"[:200]
        self._api("POST", "/cluster/firewall/groups", group=groupe, comment=comment)
        return groupe

    def supprimer_groupe(self, groupe_id: str) -> None:
        try:
            regles = self._api("GET", f"/cluster/firewall/groups/{groupe_id}") or []
            for r in sorted(regles, key=lambda r: -int(r["pos"])):
                self._api("DELETE", f"/cluster/firewall/groups/{groupe_id}/{r['pos']}")
            self._api("DELETE", f"/cluster/firewall/groups/{groupe_id}")
        except erreurs.AppError as exc:
            if exc.statut != 404:
                raise

    def groupe_existe(self, groupe_id: str) -> bool | None:
        groupes = self._api("GET", "/cluster/firewall/groups") or []
        return any(g.get("group") == groupe_id for g in groupes)

    def ajouter_regle(self, groupe_id: str, regle: RegleFlux) -> str:
        try:
            ipaddress.ip_network(regle.cible, strict=False)
        except ValueError:
            raise erreurs.non_porte(
                "Proxmox : une règle vise une plage d'adresses (CIDR), pas un autre groupe."
            ) from None
        self._api(
            "POST",
            f"/cluster/firewall/groups/{groupe_id}",
            type=regle.direction,
            action="ACCEPT",
            enable=1,
            proto=None if regle.protocole == "any" else regle.protocole,
            dport=regle.ports.replace("-", ":") if regle.ports else None,
            **{"source" if regle.direction == "in" else "dest": regle.cible},
            comment=f"synelia:{regle.ref}",
        )
        return regle.ref  # les positions Proxmox bougent : la règle se retrouve par son commentaire

    def supprimer_regle(self, groupe_id: str, regle_id: str) -> None:
        regles = self._api("GET", f"/cluster/firewall/groups/{groupe_id}") or []
        for r in regles:
            if r.get("comment") == f"synelia:{regle_id}":
                self._api("DELETE", f"/cluster/firewall/groups/{groupe_id}/{r['pos']}")
                return

    def attacher_groupe(self, groupe_id: str, vm_id: str) -> None:
        if self._position_groupe(groupe_id, vm_id) is None:
            self._api(
                "POST",
                self._qemu(vm_id) + "/firewall/rules",
                type="group",
                action=groupe_id,
                enable=1,
            )

    def detacher_groupe(self, groupe_id: str, vm_id: str) -> None:
        pos = self._position_groupe(groupe_id, vm_id)
        if pos is not None:
            self._api("DELETE", self._qemu(vm_id) + f"/firewall/rules/{pos}")

    def _position_groupe(self, groupe_id: str, vm_id: str) -> int | None:
        regles = self._api("GET", self._qemu(vm_id) + "/firewall/rules") or []
        return next(
            (
                int(r["pos"])
                for r in regles
                if r.get("type") == "group" and r.get("action") == groupe_id
            ),
            None,
        )

    def _tolerer_absent(self, f) -> bool:
        try:
            f()
        except erreurs.AppError as exc:
            if exc.statut == 404:
                return False
            raise
        return True


def _nom_vnet(code: str) -> str:
    """Un VNet Proxmox : 8 caractères au plus, une lettre d'abord. Dérivé du code : stable."""
    return "e" + hashlib.sha1(code.encode(), usedforsecurity=False).hexdigest()[:7]


def _json(r: httpx.Response) -> bool:
    return "json" in r.headers.get("content-type", "")


def _nom_dns(nom: str) -> str:
    """Proxmox n'accepte qu'un nom DNS valide pour une VM ou un instantané."""
    return re.sub(r"[^a-z0-9-]+", "-", nom.lower()).strip("-")[:60] or "vm"
