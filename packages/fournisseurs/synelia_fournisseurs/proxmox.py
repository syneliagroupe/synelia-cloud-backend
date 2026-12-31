"""Pilote Proxmox VE (cible 9.3) : le port `PiloteVm` sur l'API REST `/api2/json`.

Ce que Proxmox pense autrement qu'OpenStack, et comment ce pilote le traite :

- **Pas de Glance.** Une « image » est une VM-gabarit (`template: 1`) qu'on clone ; son id
  dans le port est son VMID.
- **Pas de flavors.** La taille se pose à la VM (`cores`, `memory`, disque redimensionné) ;
  le catalogue de gabarits vient de la configuration du backend.
- **Tâches asynchrones.** Toute mutation rend un UPID ; le pilote attend la fin de la tâche,
  borné, et traduit `exitstatus` en erreur. L'appelant ne voit jamais d'UPID.
- **Placement explicite.** Proxmox n'ordonnance pas. Nœud seul : celui de la configuration.
  Grappe (la zone SDN du portail est de type EVPN) : le nœud allumé qui a le moins promis de
  mémoire. Cf. `docs/runbooks/proxmox-grappe.md`.
- **Instantanés par VM**, ce que le contrat expose déjà (`/vms/{vmId}/instantanes`).
- **Identité.** L'id rendu est `<nœud>/<vmid>`, où le nœud est celui de **naissance** : la VM
  peut avoir déménagé (migration, reprise après panne) et `_api` la retrouve. Un VMID peut changer à la restauration ;
  PVE 9.3 ajoute une identité d'invité stable — à adopter dès que le lab est en 9.3 et le
  schéma d'API relevé (aucun nom de champ n'est inventé ici).

Ce qui n'est pas porté est absent de `capacites` et lève `422 non_porte` :
console web (le ticket VNC exige la session de l'interface Proxmox), cloud-init libre
(un `user-data` complet exige un stockage `snippets` que l'API ne sait pas alimenter : les
clés SSH, l'utilisateur et le réseau passent par les champs cloud-init natifs de Proxmox).
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import itertools
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cached_property
from shlex import quote as shq
from typing import Any
from urllib.parse import quote

import httpx
from synelia_kernel import erreurs
from synelia_kernel.ids import nouvel_id
from synelia_kernel.marque import marque_courante, porte

from synelia_fournisseurs import vm as v
from synelia_fournisseurs.espace import VPN, SpecEspace
from synelia_fournisseurs.kubernetes import CHARTS, K8S, Chart, nom_k8s
from synelia_fournisseurs.reseau import IP_DEDIEE, LB, RegleFlux

_STATUTS = {"running": v.StatutVm.en_marche, "stopped": v.StatutVm.arretee}
_ATTENTE_TACHE_S = 600  # même borne que `wait_for_server` côté Nova
_ATTENTE_SYSTEME_S = 600  # premier démarrage sans réseau : cloud-init attend longtemps
_ATTENTE_DEMARRAGE_S = 60  # au-delà, un invité muet n'a pas d'agent : on ne l'attend plus
# Sauvegarder ou restaurer lit tout le disque (40 Go : 3 min au labo). Abandonner une restauration
# en cours laisserait la VM éteinte.
_ATTENTE_ARCHIVE_S = 4 * 3600
_MIGRATION_IMMOBILE = 20  # relevés de 2 s ; la haute disponibilité en met jusqu'à 10 à partir
_MIGRATION_DEMANDES = 20
_ATTENTE_VERROU_S = 60  # qmeventd garde le verrou d'une VM ~30 s quand on la relance aussitôt
_VERROU = "can't lock file"
_ABSENT = re.compile(r"does not exist|could not find")  # PVE dit rarement 404
_MORCEAU = 45_000  # octets par `file-write` : 60 000 caractères une fois en base64
_MARQUE = "synelia:travail:"  # en tête de la description d'une VM, cf. `synelia_kernel.marque`
# Copie des disques sur les autres nœuds (stockage ZFS) : ce qu'une panne peut faire perdre.
_RETARD_COPIE_S = 15 * 60  # trois passages manqués
_REPLICATION = "*/5"
_ATTENTE_REPLICATION_S = 180  # le planificateur de Proxmox passe chaque minute
_CHEMIN_VM = re.compile(r"/nodes/([^/]+)/qemu/(\d+)(?=/|$)")
# Où vit une VM qui a quitté son nœud de naissance, et l'entrée d'API qui a répondu en dernier.
# De simples indices, propres au processus : faux, ils sont corrigés à la première réponse.
_POSITIONS: dict[tuple[str, str], str] = {}
_ENTREES: dict[str, str] = {}
_TIMEOUT_HTTP_S = 45  # cf. `synelia_openstack.fabrique._TIMEOUT_API_S` : jamais d'attente infinie


@dataclass(frozen=True)
class ConfigProxmox:
    # https://hote:8006, `/api2/json` facultatif. Une grappe en donne plusieurs, séparées par des
    # virgules : si un nœud tombe, l'API répond encore par un autre.
    url: str
    jeton_id: str  # utilisateur@royaume!nom
    jeton_secret: str
    noeud: str
    verifier_tls: bool = True
    stockage: str = "local-lvm"
    pont: str = "vmbr0"  # pont ou VNet SDN par défaut quand la spec ne donne pas de réseau
    pont_public: str | None = None  # pont relié au lien amont qui porte les plages publiques
    disque: str = "scsi0"
    pool: str | None = None  # pool Proxmox de l'Espace : la frontière de tenance (ACL)
    # Zone SDN du portail. « simple » (SNAT, dnsmasq) : les VNets y naissent, tout tient sur un
    # nœud. « evpn » : elle sert de modèle à la zone que reçoit chaque Espace, sur toute la grappe.
    zone_sdn: str = "synelia"
    stockage_sauvegarde: str | None = None  # PBS ou stockage `backup` : vzdump hors de l'hôte
    # VMID du gabarit Linux (cloud-init + qemu-guest-agent) des appliances : nœuds k3s,
    # passerelle VPN. Sans lui, le premier gabarit dont le nom dit ubuntu ou debian.
    modele_linux: str | None = None
    gabarits: tuple[v.Gabarit, ...] = field(default_factory=tuple)


class _Pve:
    """Transport commun : jeton d'API, erreurs traduites, tâches UPID attendues."""

    type = "proxmox"
    est_reel = True

    def __init__(self, config: ConfigProxmox, client: httpx.Client | None = None) -> None:
        self.cfg = config
        # `https://hote:8006` tel qu'on l'ouvre au navigateur, ou l'URL d'API entière.
        self._entrees = [
            u.strip().rstrip("/").removesuffix("/api2/json") + "/api2/json"
            for u in config.url.split(",")
            if u.strip()
        ]
        self._http = client or httpx.Client(
            base_url=_ENTREES.get(config.url, self._entrees[0]),
            headers={"Authorization": f"PVEAPIToken={config.jeton_id}={config.jeton_secret}"},
            verify=config.verifier_tls,
            # Un nœud éteint ne refuse pas la connexion, il se tait : passer vite au suivant.
            timeout=httpx.Timeout(
                _TIMEOUT_HTTP_S, connect=3 if len(self._entrees) > 1 else _TIMEOUT_HTTP_S
            ),
        )

    # ── transport ────────────────────────────────────────────────────────
    def _api(self, methode: str, chemin: str, **params: Any) -> Any:
        """Une requête ; si elle vise une VM partie sur un autre nœud, elle y est rejouée.

        Proxmox répond « n'existe pas » pour une VM qui a déménagé : pris au mot, le portail
        effacerait une machine en marche. On ne conclut à l'absence que si la grappe entière
        ignore ce VMID."""
        m_ = _CHEMIN_VM.match(chemin)
        if not m_:
            return self._requete(methode, chemin, params)
        noeud, vmid = _POSITIONS.get((self.cfg.url, m_[2]), m_[1]), m_[2]
        suite = chemin[m_.end() :]
        try:
            return self._requete(methode, f"/nodes/{noeud}/qemu/{vmid}{suite}", params)
        except erreurs.AppError as exc:
            # 595 : le nœud n'a pas pu être joint, rien n'a été fait. 596 et 599 : la réponse n'est
            # pas revenue, donc seule une lecture se rejoue.
            muets = "Proxmox 59[569] " if methode == "GET" else "Proxmox 595 "
            if exc.statut != 404 and not re.search(muets, str(exc)):
                raise
            actuel = self._position(vmid)
            if actuel in (None, noeud):
                raise
        _POSITIONS[(self.cfg.url, vmid)] = str(actuel)
        return self._requete(methode, f"/nodes/{actuel}/qemu/{vmid}{suite}", params)

    def _requete(self, methode: str, chemin: str, params: dict[str, Any]) -> Any:
        donnees = {k: v_ for k, v_ in params.items() if v_ is not None}
        fin = time.monotonic() + _ATTENTE_VERROU_S
        essais = len(self._entrees)
        while True:
            try:
                r = self._http.request(
                    methode,
                    chemin,
                    params=donnees if methode in ("GET", "DELETE") else None,
                    data=donnees if methode in ("POST", "PUT") else None,
                )
            except httpx.HTTPError as exc:
                essais -= 1
                # Rien n'est parti : la requête peut l'être vers un autre nœud.
                if essais > 0 and isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
                    self._entree_suivante()
                    continue
                raise erreurs.amont_indisponible(
                    "proxmox", f"Proxmox injoignable : {exc}"
                ) from None
            if r.status_code < 400:
                return r.json().get("data")
            corps = r.json() if _json(r) else {}
            # Un 400 ne dit rien dans `message` : le champ fautif est dans `errors`.
            details = " ".join(f"{k} : {x}" for k, x in (corps.get("errors") or {}).items())
            message = f"{corps.get('message') or r.reason_phrase} {details}".strip()
            if _VERROU in message and time.monotonic() < fin:
                time.sleep(2)  # rien n'a été fait : la requête n'a pas eu le verrou de la VM
                continue
            if "no quorum" in message and essais > 1:
                essais -= 1  # nœud coupé des autres : il répond encore, mais n'écrit plus
                self._entree_suivante()
                continue
            if r.status_code == 404 or _ABSENT.search(message):
                raise erreurs.introuvable("Machine virtuelle", chemin)
            raise erreurs.amont_indisponible("proxmox", f"Proxmox {r.status_code} : {message}")

    def _entree_suivante(self) -> None:
        actuelle = str(self._http.base_url).rstrip("/")
        i = self._entrees.index(actuelle) if actuelle in self._entrees else -1
        suivante = self._entrees[(i + 1) % len(self._entrees)]
        self._http.base_url = _ENTREES[self.cfg.url] = suivante

    # ── grappe ───────────────────────────────────────────────────────────
    def _ressources(self, type_: str) -> list[dict]:
        return self._api("GET", "/cluster/resources", type=type_) or []

    def _position(self, vmid: str) -> str | None:
        """Le nœud où vit cette VM, éteint ou non ; `None` si la grappe l'ignore. Un VMID réemployé
        dans le pool d'un autre Espace n'est pas la VM cherchée."""
        for x in self._ressources("vm"):
            if str(x["vmid"]) == vmid:
                autre = self.cfg.pool and x.get("pool") and x["pool"] != self.cfg.pool
                return None if autre else x["node"]
        return None

    @cached_property
    def _zone(self) -> dict[str, Any]:
        try:
            return self._api("GET", f"/cluster/sdn/zones/{self.cfg.zone_sdn}") or {}
        except erreurs.AppError as exc:
            if exc.statut != 404:
                raise
            return {}

    @property
    def grappe(self) -> bool:
        """Vrai si les réseaux traversent les nœuds (zone EVPN). Sinon tout reste sur le nœud de la
        configuration, même quand il a des voisins : une VM posée ailleurs n'y verrait pas son
        réseau."""
        return self._zone.get("type") == "evpn"

    def _noeuds(self) -> list[dict]:
        """Les nœuds allumés que le portail utilise."""
        if not self.grappe:
            return [{"node": self.cfg.noeud}]
        return [n for n in self._ressources("node") if n.get("status") == "online"]

    def _vms(self) -> list[dict]:
        """Toutes les VM, gabarits compris, avec leur `node`. Celles d'un nœud éteint y sont aussi,
        sans état ni nom : les croire disparues ferait recréer ce qui va revenir."""
        vus = {}
        for n in self._noeuds():
            for x in self._api("GET", f"/nodes/{n['node']}/qemu") or []:
                vus[int(x["vmid"])] = {**x, "node": n["node"]}
        if self.grappe:
            for x in self._ressources("vm"):
                if x.get("type", "qemu") == "qemu":
                    vus.setdefault(
                        int(x["vmid"]), {"name": f"vm-{x['vmid']}", **x, "status": "unknown"}
                    )
        return list(vus.values())

    def _noeud_de(self, vm_id: str) -> str:
        """Où demander ce qui touche cette VM (archives, restauration) : son nœud actuel."""
        noeud, _, vmid = vm_id.partition("/")
        if not self.grappe:
            return noeud
        vivants = [n["node"] for n in self._noeuds()]
        actuel = self._position(vmid) or noeud
        return actuel if actuel in vivants or not vivants else vivants[0]

    @cached_property
    def _stockage(self) -> dict[str, Any]:
        """Ce que Proxmox dit du stockage des disques : `shared`, `plugintype`. Rien n'est supposé :
        Ceph, ZFS local ou LVM se distinguent ici, sans réglage du portail."""
        return next(
            (x for x in self._ressources("storage") if x.get("storage") == self.cfg.stockage), {}
        )

    def _placer(self, groupe: str | None = None, sauf: str | None = None) -> str:
        """Le nœud d'une VM neuve : celui qui porte le moins de VM du même groupe (les serveurs d'un
        cluster k3s ne doivent pas tomber ensemble), puis celui qui a promis le moins de mémoire.

        ponytail: deux créations simultanées peuvent choisir le même nœud ; Proxmox sait déplacer
        ensuite, et un verrou ralentirait toutes les créations."""
        if not self.grappe:
            return self.cfg.noeud
        noeuds = {
            n["node"]: n
            for n in self._noeuds()
            if n["node"] != sauf and n.get("hastate") != "maintenance"
        }
        if not noeuds:
            raise erreurs.amont_indisponible("proxmox", "Aucun nœud Proxmox disponible.")
        promis = dict.fromkeys(noeuds, 0)
        voisins = dict.fromkeys(noeuds, 0)
        for x in self._vms():
            if x["node"] in noeuds and not x.get("template"):
                promis[x["node"]] += int(x.get("maxmem") or 0)
                voisins[x["node"]] += bool(groupe and groupe in _etiquettes(x))
        return min(
            sorted(noeuds),
            key=lambda n: (voisins[n], promis[n] / (noeuds[n].get("maxmem") or 1)),
        )

    def _attendre_etat(self, vm_id: str, voulu: str) -> None:
        """Une VM surveillée par la haute disponibilité ne s'allume ni ne s'éteint dans la tâche
        demandée : la tâche dépose le souhait, un nœud l'exécute quelques secondes après."""
        if not self.grappe:
            return
        fin = time.monotonic() + _ATTENTE_TACHE_S
        while True:
            etat = self._api("GET", self._qemu(vm_id) + "/status/current") or {}
            if etat.get("status") == voulu:
                return
            if (etat.get("ha") or {}).get("state") == "error" or time.monotonic() > fin:
                raise erreurs.amont_indisponible(
                    "proxmox", "La machine virtuelle n'a pas atteint l'état demandé."
                )
            time.sleep(1)

    def _au_retour_du_noeud(self, vm_id: str, allumer: bool) -> None:
        """Rallumer cette VM quand son nœud redémarre, ou la laisser éteinte : le dernier choix fait
        au portail. Proxmox ignore ce réglage tant que la haute disponibilité surveille la VM : elle
        a son propre état voulu, que l'allumage et l'extinction règlent aussi.

        ponytail: une VM éteinte depuis son propre système se rallume au retour du nœud, faute de
        pouvoir distinguer ce geste de l'arrêt du nœud ; l'éteindre au portail la laisse éteinte."""
        self._api("PUT", self._qemu(vm_id) + "/config", onboot=int(allumer))

    def _allumer(self, vm_id: str) -> None:
        self._tache("POST", self._qemu(vm_id) + "/status/start")
        self._attendre_etat(vm_id, "running")
        self._au_retour_du_noeud(vm_id, True)

    def _proteger(self, vm_id: str) -> None:
        """Fait redémarrer la VM ailleurs si son nœud tombe. Il faut que son disque y soit : partagé
        (Ceph), ou répliqué (ZFS). Sur un disque local, la surveillance déplacerait une VM vers un
        nœud qui n'a rien d'elle : on ne la pose pas."""
        if not self.grappe:
            return
        vmid = vm_id.partition("/")[2]
        if not self._stockage.get("shared"):
            if self._stockage.get("plugintype") != "zfspool":
                return
            ici = self._position(vmid)
            # Vers tous les autres : une VM ne se déplace à chaud que vers un nœud qui a sa copie.
            autres = [n["node"] for n in self._ressources("node") if n["node"] != ici]
            for i, n in enumerate(autres):
                self._api(
                    "POST",
                    "/cluster/replication",
                    id=f"{vmid}-{i}",
                    type="local",
                    target=n,
                    schedule=_REPLICATION,
                )
        self._api("POST", "/cluster/ha/resources", sid=f"vm:{vmid}", state="started")

    def _vmid_libre(self) -> int:
        """Proxmox propose le premier numéro sans VM. Mais une VM repartie ailleurs après une panne
        laisse des disques sur son ancien nœud : reprendre son numéro y ferait échouer le clone.

        ponytail: ces restes sont évités, pas effacés ; quelques Mo, à la main (cf. le guide)."""
        vmid = int(self._api("GET", "/cluster/nextid"))
        if not self.grappe or self._stockage.get("plugintype") != "zfspool":
            return vmid
        pris = {int(x["vmid"]) for x in self._ressources("vm")}
        for n in self._noeuds():
            volumes = self._api("GET", f"/nodes/{n['node']}/storage/{self.cfg.stockage}/content")
            pris |= {int(x["vmid"]) for x in volumes or [] if x.get("vmid")}
        while vmid in pris:
            vmid += 1
        return vmid

    def _deproteger(self, vm_id: str) -> None:
        """Avant de détruire : sans cela la haute disponibilité rallume ce qu'on éteint, et les
        copies ZFS restent sur les autres nœuds, où elles bloquent la VM qui reprendra ce VMID."""
        if not self.grappe:
            return
        vmid = vm_id.partition("/")[2]
        etat = self._api("GET", self._qemu(vm_id) + "/status/current") or {}
        if (etat.get("ha") or {}).get("managed"):
            self._api("DELETE", f"/cluster/ha/resources/vm:{vmid}")

        def copies() -> list[dict]:
            return [
                j
                for j in self._api("GET", "/cluster/replication") or []
                if str(j.get("guest")) == vmid
            ]

        if self._stockage.get("plugintype") != "zfspool":
            return
        for j in copies():
            self._tolerer_404(lambda j=j: self._api("DELETE", f"/cluster/replication/{j['id']}"))
        fin = time.monotonic() + _ATTENTE_REPLICATION_S
        # Au-delà (nœud cible éteint), la suppression continue : `purge` retire le reste.
        while copies() and time.monotonic() < fin:
            time.sleep(5)

    # ── adresses : une zone EVPN n'a pas de DHCP, le portail les donne ───
    def _sous_reseau(self, pont: str) -> dict | None:
        """Le sous-réseau d'un VNet sans DHCP ; `None` : la VM demandera son adresse."""
        if not self.grappe:
            return None
        try:
            sous = self._api("GET", f"/cluster/sdn/vnets/{pont}/subnets") or []
        except erreurs.AppError as exc:
            if exc.statut != 404:
                raise
            return None  # un pont ordinaire (`vmbr0`), pas un VNet
        return sous[0] if sous else None

    def _adresses(self, sauf: str) -> set[str]:
        """Celles des autres VM de la grappe, nœuds éteints compris, en une lecture : chaque VM porte
        la sienne en étiquette. Rien à libérer, donc rien à perdre : l'adresse part avec la VM."""
        return {
            e.removeprefix(_ETIQUETTE_IP)
            for x in self._ressources("vm")
            if str(x["vmid"]) != sauf
            for e in _etiquettes(x)
            if e.startswith(_ETIQUETTE_IP)
        }

    def _donner_adresse(self, vm_id: str, carte: int, sous_reseau: dict, passerelle: bool) -> None:
        vmid = vm_id.partition("/")[2]
        reseau = ipaddress.ip_network(sous_reseau["cidr"])
        hotes = [str(h) for h in itertools.islice(reseau.hosts(), 2, None)]
        # Départ propre à chaque VM : deux créations simultanées ne visent pas la même adresse.
        depart = (int(vmid) + 7 * carte) % max(1, len(hotes))
        hotes = hotes[depart:] + hotes[:depart]
        for _ in range(20):
            prises = self._adresses(vmid)
            conf = self._api("GET", self._qemu(vm_id) + "/config") or {}
            etiquettes = _etiquettes(conf) - _etiquettes_ip(conf, [carte])
            prises |= {e.removeprefix(_ETIQUETTE_IP) for e in etiquettes}
            ip = next((h for h in hotes if h not in prises), None)
            if ip is None:
                raise erreurs.conflit("Plus d'adresse libre dans ce réseau.", "reseau_plein")
            gw = (
                f",gw={sous_reseau['gateway']}" if passerelle and sous_reseau.get("gateway") else ""
            )
            self._api(
                "PUT",
                self._qemu(vm_id) + "/config",
                tags=";".join(sorted(etiquettes | {f"{_ETIQUETTE_IP}{ip}"})),
                **{f"ipconfig{carte}": f"ip={ip}/{reseau.prefixlen}{gw}"},
            )
            # Relire après avoir écrit : si une autre VM a pris la même au même moment, au moins
            # l'une des deux le voit, et celle qui le voit change.
            if ip not in self._adresses(vmid):
                return
        raise erreurs.conflit("Aucune adresse n'a pu être réservée.", "reseau_plein")

    def _attendre(self, upid: str | None, delai_s: float = _ATTENTE_TACHE_S) -> None:
        if not upid:
            return
        fin = time.monotonic() + delai_s
        noeud = upid.split(":")[1]  # celui qui exécute, pas celui qui a répondu
        while time.monotonic() < fin:
            t = self._api("GET", f"/nodes/{noeud}/tasks/{quote(upid, safe='')}/status")
            if t.get("status") == "stopped":
                if t.get("exitstatus") != "OK":
                    if _ABSENT.search(str(t.get("exitstatus"))):
                        raise erreurs.introuvable("Ressource Proxmox", str(t["exitstatus"]))
                    raise erreurs.amont_indisponible(
                        "proxmox", f"Tâche Proxmox en échec : {t.get('exitstatus')}"
                    )
                return
            time.sleep(1)
        raise erreurs.amont_indisponible("proxmox", "Tâche Proxmox non terminée à temps.")

    def _tache(
        self, methode: str, chemin: str, delai_s: float = _ATTENTE_TACHE_S, **params: Any
    ) -> None:
        """Lance une tâche et attend sa fin. Un verrou de VM pris ailleurs se retente : la
        tâche qui n'a pas eu le verrou n'a rien fait."""
        fin = time.monotonic() + _ATTENTE_VERROU_S
        while True:
            try:
                return self._attendre(self._api(methode, chemin, **params), delai_s)
            except erreurs.AppError as exc:
                if _VERROU not in str(exc) or time.monotonic() > fin:
                    raise
                time.sleep(2)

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
        self._tache("PUT", "/cluster/sdn")

    def _avec_vni(self, parite: int, creer: Callable[[int], Any]) -> None:
        """Crée avec le premier numéro VXLAN libre au-dessus de celui de la zone modèle. Zones en
        pair, VNets en impair : Proxmox refuse un doublon parmi les zones ou parmi les VNets, pas
        entre les deux. Un numéro pris entre la lecture et l'écriture se retente."""
        refuses: set[int] = set()
        for _ in range(10):
            pris = refuses | {
                int(x.get("tag") or x.get("vrf-vxlan") or 0)
                for liste in ("zones", "vnets")
                for x in self._api("GET", f"/cluster/sdn/{liste}") or []
            }
            debut = int(self._zone.get("vrf-vxlan") or 0) + 1
            vni = next(n for n in itertools.count(debut + (debut + parite) % 2, 2) if n not in pris)
            try:
                creer(vni)
                return
            except erreurs.AppError as exc:
                if not re.search(r"vxlan.* already", str(exc)):
                    raise
                refuses.add(vni)
        raise erreurs.amont_indisponible("proxmox", "Aucun numéro de réseau libre.")

    def _creer_vnet(self, vnet: str, zone: str, alias: str) -> None:
        def creer(tag: int | None = None) -> None:
            self._api("POST", "/cluster/sdn/vnets", vnet=vnet, zone=zone, alias=alias, tag=tag)

        if self.grappe:
            self._avec_vni(1, creer)
        else:
            creer()

    def _creer_sous_reseau(self, vnet: str, reseau: Any, snat: int | None = None) -> None:
        hotes = list(itertools.islice(reseau.hosts(), 2, None))
        plage = f"start-address={hotes[0]},end-address={hotes[-1]}"
        self._api(
            "POST",
            f"/cluster/sdn/vnets/{vnet}/subnets",
            subnet=str(reseau),
            type="subnet",
            gateway=str(next(reseau.hosts())),
            snat=snat,
            **{"dhcp-range": None if self.grappe else plage},
        )

    def _exiger_plage_libre(self, reseau: Any) -> None:
        """Un nœud de sortie EVPN relie les tables de tous les Espaces : deux plages qui se
        recouvrent y perdraient leur accès à Internet.

        ponytail: une lecture par réseau de la grappe ; à garder en base au-delà de quelques
        centaines."""
        if not self.grappe:
            return
        for x in self._api("GET", "/cluster/sdn/vnets") or []:
            for s in self._api("GET", f"/cluster/sdn/vnets/{x['vnet']}/subnets") or []:
                if ipaddress.ip_network(s["cidr"]).overlaps(reseau):
                    raise erreurs.validation(
                        "Cette plage d'adresses n'est pas disponible sur ce socle.",
                        {"cidr": "Choisissez-en une autre."},
                    )

    # ── dans l'invité, par l'agent QEMU : ni SSH, ni IP publique ─────────
    def executer(self, vm_id: str, script: str, delai_s: float = _ATTENTE_TACHE_S) -> str:
        """Lance `script` en root et rend sa sortie. Attend que l'agent réponde (invité qui
        démarre) ; un code de sortie non nul est une erreur."""
        if not script.isascii():
            # Proxmox compte mal les octets d'une commande accentuée : au-delà de quelques
            # caractères, l'agent attend la suite et ne répond plus. Constaté sur la 9.3.
            b64 = base64.b64encode(script.encode()).decode()
            script = f'exec /bin/sh -c "$(echo {b64} | base64 -d)"'
        fin = time.monotonic() + delai_s
        while True:
            try:
                r = self._api(
                    "POST", self._qemu(vm_id) + "/agent/exec", command=["/bin/sh", "-c", script]
                )
                break
            except erreurs.AppError as exc:
                if exc.statut == 404 or time.monotonic() > fin:
                    raise
                time.sleep(5)
        while time.monotonic() < fin:
            s = self._api("GET", self._qemu(vm_id) + "/agent/exec-status", pid=r["pid"])
            if s.get("exited"):
                if s.get("exitcode"):
                    raise erreurs.amont_indisponible(
                        "proxmox",
                        f"Commande en échec ({s['exitcode']}) : {_utf8(s.get('err-data'))[-300:]}",
                    )
                if s.get("out-truncated"):  # l'agent plafonne : jamais une sortie amputée
                    raise erreurs.amont_indisponible(
                        "proxmox", "Sortie de commande trop longue pour l'agent invité."
                    )
                return _utf8(s.get("out-data"))
            time.sleep(2)
        raise erreurs.amont_indisponible("proxmox", "Commande dans l'invité non terminée à temps.")

    def ecrire(self, vm_id: str, fichiers: dict[str, str]) -> None:
        """Écrit des fichiers dans l'invité, sans que leur contenu (mots de passe) passe par une
        ligne de commande. `file-write` borne un envoi à 60 Ko : au-delà, par morceaux."""
        dossiers = sorted({c.rsplit("/", 1)[0] for c in fichiers})
        self.executer(vm_id, "mkdir -p " + " ".join(shq(d) for d in dossiers))
        finir = []
        for chemin, contenu in fichiers.items():
            brut = contenu.encode()
            morceaux = [brut[i : i + _MORCEAU] for i in range(0, len(brut), _MORCEAU)] or [b""]
            for i, morceau in enumerate(morceaux):
                self._api(
                    "POST",
                    self._qemu(vm_id) + "/agent/file-write",
                    file=chemin if len(morceaux) == 1 else f"{chemin}.part{i:06d}",
                    content=base64.b64encode(morceau).decode(),
                    encode=0,  # déjà en base64 : Proxmox n'encode pas l'UTF-8 lui-même
                )
            if len(morceaux) > 1:
                q = shq(chemin)
                finir.append(f"cat {q}.part* >{q} && rm -f {q}.part*")
        # L'agent crée ses fichiers en 0666 : n'importe quel compte de la VM les modifierait.
        finir.append("chmod go-w " + " ".join(shq(c) for c in fichiers))
        self.executer(vm_id, " && ".join(finir))

    def lire_fichier(self, vm_id: str, chemin: str) -> str:
        r = self._api("GET", self._qemu(vm_id) + "/agent/file-read", file=chemin) or {}
        return _utf8(r.get("content"))

    def _gabarits(self) -> list[dict]:
        """Un gabarit peut avoir une copie par nœud (étiquette `copie-de-<vmid>`) : le client voit
        un système, sous le VMID de l'original, même quand le nœud de celui-ci est éteint."""
        vus: dict[int, dict] = {}
        for x in self._vms():
            if x.get("template"):
                copie = next((e for e in _etiquettes(x) if e.startswith(_COPIE_DE)), None)
                if copie is None:
                    vus[int(x["vmid"])] = x
                elif (origine := copie.removeprefix(_COPIE_DE)).isdigit():
                    vus.setdefault(int(origine), {**x, "vmid": int(origine)})
        return list(vus.values())

    def _modele_linux(self) -> str:
        if self.cfg.modele_linux:
            return self.cfg.modele_linux
        for x in self._gabarits():
            if re.search(r"ubuntu|debian", x.get("name") or "", re.I):
                return str(x["vmid"])
        raise erreurs.amont_indisponible(
            "proxmox", "Aucun gabarit Linux (ubuntu, debian) sur ce socle pour les appliances."
        )

    def _config_avant_redemarrage(self, vm_id: str, **params: Any) -> None:
        """Un invité qui démarre ne rend pas une carte retirée à chaud : Proxmox répond en
        erreur mais garde le changement en attente, et le redémarrage qui suit l'applique."""
        try:
            self._api("PUT", self._qemu(vm_id) + "/config", **params)
        except erreurs.AppError as exc:
            if "hotplug problem" not in str(exc):
                raise

    def _laisser_demarrer(self, vm_id: str) -> None:
        """Un invité qui démarre perd la demande d'extinction (ACPI) : Proxmox l'attend trois
        minutes puis échoue. On la fait une fois l'invité joignable."""
        vms = VmProxmox(self.cfg, self._http)
        fin = time.monotonic() + _ATTENTE_DEMARRAGE_S
        while time.monotonic() < fin:
            etat = self._api("GET", self._qemu(vm_id) + "/status/current") or {}
            allumee_depuis = etat.get("uptime", _ATTENTE_DEMARRAGE_S)
            if etat.get("status") != "running" or allumee_depuis >= _ATTENTE_DEMARRAGE_S:
                return
            if vms.ip_privee(vm_id):
                return
            time.sleep(2)

    def _redemarrer(self, vm_id: str) -> None:
        """La tâche de redémarrage finit à l'extinction ; l'hôte rallume ensuite, à part. Rendre
        la main plus tôt laisse l'opération suivante trouver la VM éteinte et bloquer l'allumage."""
        self._laisser_demarrer(vm_id)
        self._tache("POST", self._qemu(vm_id) + "/status/reboot")
        fin = time.monotonic() + _ATTENTE_TACHE_S
        while True:
            etat = self._api("GET", self._qemu(vm_id) + "/status/current") or {}
            if etat.get("status") == "running":
                return
            if time.monotonic() > fin:
                raise erreurs.amont_indisponible(
                    "proxmox", "La machine virtuelle ne s'est pas rallumée après le redémarrage."
                )
            time.sleep(1)

    def _attendre_ip(self, vm_id: str, delai_s: float = 300) -> str:
        fin = time.monotonic() + delai_s
        while time.monotonic() < fin:
            if ip := VmProxmox(self.cfg, self._http).ip_privee(vm_id):
                return ip
            time.sleep(5)
        raise erreurs.amont_indisponible("proxmox", "L'agent QEMU ne donne pas d'adresse.")


class SocleProxmox(_Pve):
    """Ce que l'exploitant lit de son socle : la place, et ce qui manque pour tenir une panne."""

    def capacite(self) -> dict[str, float]:
        """Celle de tous les nœuds utilisés, pas de ce qui reste si l'un tombe : garder la part
        d'un nœud libre est une décision de vente (cf. le guide de la grappe)."""
        noms = {n["node"] for n in self._noeuds()}
        if self.grappe:  # un nœud éteint pendant le test fait partie du socle
            noms = {n["node"] for n in self._ressources("node")}
        noeuds = [n for n in self._ressources("node") if n["node"] in noms]
        disques = [
            x
            for x in self._ressources("storage")
            if x.get("storage") == self.cfg.stockage and x["node"] in noms and x.get("maxdisk")
        ]
        octets = sum(x["maxdisk"] for x in disques)
        if disques and disques[0].get("shared"):
            octets = max(x["maxdisk"] for x in disques)  # le même, vu de chaque nœud
        elif self.grappe and self._stockage.get("plugintype") == "zfspool":
            octets /= len(noms)  # chaque disque est copié sur tous les nœuds
        return {
            "noeuds": len(noms),
            "vcpu": sum(int(n["maxcpu"]) for n in noeuds if n.get("maxcpu")),
            "ram_go": round(sum(n.get("maxmem") or 0 for n in noeuds) / 2**30),
            "stockage_to": round(octets / 2**40, 3),
        }

    def diagnostic(self) -> str:
        tous = self._ressources("node")
        if not self.grappe:
            suite = (
                " Le socle a d'autres nœuds, mais son réseau ne les traverse pas : tout reste ici."
                if len(tous) > 1
                else ""
            )
            return f"Nœud {self.cfg.noeud}.{suite}"
        allumes = [n for n in tous if n.get("status") == "online"]
        dit = [f"{len(allumes)} nœud(s) sur {len(tous)} en ligne."]
        if len(tous) < 3:
            dit.append("Il en faut trois pour survivre à la perte d'un nœud.")
        genre = self._stockage.get("plugintype")
        if not self._stockage:
            dit.append(f"Stockage {self.cfg.stockage} introuvable.")
        elif not self._stockage.get("shared") and genre != "zfspool":
            dit.append("Stockage local : si un nœud tombe, ses machines ne repartent pas ailleurs.")
        archives = self.cfg.stockage_sauvegarde
        if archives and not any(
            x.get("shared") for x in self._ressources("storage") if x.get("storage") == archives
        ):
            dit.append("Stockage de sauvegarde local : les copies partent avec leur nœud.")
        return " ".join(dit)

    def noeuds_sans_modele(self, image_id: str) -> list[str]:
        """Les nœuds allumés qui n'ont pas leur copie de ce gabarit : créer une VM y passe par le
        nœud qui l'a, et devient impossible quand celui-ci est éteint."""
        ont = {
            x["node"]
            for x in self._vms()
            if x.get("template")
            and (str(x["vmid"]) == image_id or f"{_COPIE_DE}{image_id}" in _etiquettes(x))
        }
        return sorted(n["node"] for n in self._noeuds() if n["node"] not in ont)

    def attendre_copies(self, vm_id: str, delai_s: float = 1200) -> str:
        """Attend que le disque de cette VM soit sur tous les autres nœuds : avant, elle ne
        survivrait pas à la perte du sien."""
        if not self.grappe:
            raise erreurs.non_porte("Un seul serveur : rien où copier les disques.")
        if self._stockage.get("shared"):
            return f"Stockage {self.cfg.stockage} partagé : chaque serveur voit déjà les disques."
        if self._stockage.get("plugintype") != "zfspool":
            raise erreurs.non_porte(
                f"Stockage {self.cfg.stockage} local et sans copie : si un serveur tombe, ses "
                "machines ne repartent pas ailleurs."
            )
        vmid = vm_id.partition("/")[2]
        fin = time.monotonic() + delai_s
        while True:
            ici = self._position(vmid)
            jobs = [
                j
                for j in self._api("GET", f"/nodes/{ici}/replication") or []
                if str(j.get("guest")) == vmid
            ]
            if jobs and all(int(j.get("last_sync") or 0) for j in jobs):
                return f"Disque copié sur {', '.join(sorted(j['target'] for j in jobs))}."
            if time.monotonic() > fin:
                dit = next((str(j["error"]).strip() for j in jobs if j.get("error")), "")
                raise erreurs.amont_indisponible(
                    "proxmox",
                    "Le disque n'a pas été copié sur les autres serveurs."
                    + (f" Proxmox dit : {dit.splitlines()[-1][:200]}" if dit else ""),
                )
            time.sleep(10)

    def incidents(self) -> dict[str, str]:
        """Ce qui ferait perdre des données ou des machines sans que rien ne le montre : un nœud
        éteint, une copie ZFS qui échoue ou prend du retard. Par sujet, une phrase stable : elle ne
        change pas à chaque relevé, celui qui prévient ne se répète donc pas."""
        if not self.grappe:
            return {}
        vus: dict[str, str] = {}
        allumes = []
        for n in self._ressources("node"):
            if n.get("status") == "online":
                allumes.append(n["node"])
            else:
                vus[f"noeud:{n['node']}"] = (
                    f"Le serveur {n['node']} ne répond plus. Tant qu'il est absent, un second arrêt "
                    "peut bloquer tout le socle."
                )
        if self._stockage.get("shared") or self._stockage.get("plugintype") != "zfspool":
            return vus
        quand = time.time()
        en_defaut: dict[tuple[str, str], list[dict]] = {}
        for source in allumes:
            for j in self._api("GET", f"/nodes/{source}/replication") or []:
                if j.get("target") not in allumes or j.get("disable"):
                    continue  # vers un nœud éteint, l'échec va de soi : c'est lui le sujet
                attendue = int(j.get("last_sync") or 0) or int(j.get("next_sync") or 0)
                retard = attendue and quand - attendue > _RETARD_COPIE_S
                # Un premier échec se reprend seul cinq minutes après.
                if int(j.get("fail_count") or 0) >= 2 or retard:
                    en_defaut.setdefault((source, j["target"]), []).append(j)
        for (source, cible), jobs in en_defaut.items():
            vmids = sorted(int(j["guest"]) for j in jobs)
            erreur = next((str(j["error"]).strip() for j in jobs if j.get("error")), "")
            vus[f"copie:{source}:{cible}"] = (
                f"Les copies de {source} vers {cible} ne se font plus (VM "
                f"{', '.join(map(str, vmids[:10]))}{'…' if len(vmids) > 10 else ''}). Si {source} "
                "tombe, ce qui a été écrit depuis la dernière copie est perdu."
                + (f" Proxmox dit : {erreur.splitlines()[-1][:200]}" if erreur else "")
            )
        return vus


class VmProxmox(_Pve):
    # `MIGRER` : seulement sur une grappe, cf. `cibles._absentes`.
    capacites = frozenset({v.INSTANTANE, v.REDIMENSIONNER, v.TAILLE_LIBRE, v.MIGRER})
    instantane_memoire = True

    # ── catalogue ────────────────────────────────────────────────────────
    def gabarits(self) -> list[v.Gabarit]:
        return list(self.cfg.gabarits)

    def images(self) -> list[v.ImageOs]:
        return [
            v.ImageOs(str(x["vmid"]), x.get("name") or str(x["vmid"])) for x in self._gabarits()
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
        k8s = spec.etiquettes.get("k8s")
        cible = self._placer(f"k8s-{k8s}" if k8s else None)
        n, source = self._origine(spec.image_id, cible)
        vmid = self._vmid_libre()
        vm_id = f"{n}/{vmid}"
        pont = spec.reseau_id or self.cfg.pont
        sous_reseau = self._sous_reseau(pont)
        self._tache(
            "POST",
            f"/nodes/{n}/qemu/{source}/clone",
            newid=vmid,
            name=_nom_dns(spec.nom),
            full=1,
            storage=self.cfg.stockage,
            pool=self.cfg.pool,
            description=f"{_MARQUE}{marque}" if (marque := marque_courante.get()) else None,
        )
        try:
            if n != cible:
                # Éteinte. `clone?target=` éviterait ce pas, mais seulement si le gabarit lui-même
                # est sur un stockage partagé.
                self._tache(
                    "POST", self._qemu(vm_id) + "/migrate", _ATTENTE_ARCHIVE_S, target=cible
                )
                vm_id = f"{cible}/{vmid}"
            self._api(
                "PUT",
                self._qemu(vm_id) + "/config",
                cores=spec.gabarit.vcpu,
                memory=spec.gabarit.ram_go * 1024,
                onboot=1,  # cf. `_au_retour_du_noeud`
                net0=_carte(pont, sous_reseau),
                ipconfig0=None if sous_reseau else "ip=dhcp",
                # Proxmox attend `sshkeys` encodé URL *dans* la valeur du formulaire.
                sshkeys=quote("\n".join(spec.cles_ssh_publiques), safe="")
                if spec.cles_ssh_publiques
                else None,
                tags=";".join(f"{k}-{val}" for k, val in spec.etiquettes.items() if val) or None,
            )
            if sous_reseau:
                self._donner_adresse(vm_id, 0, sous_reseau, passerelle=True)
            self._tache(
                "PUT",
                self._qemu(vm_id) + "/resize",
                disk=self.cfg.disque,
                size=f"{spec.gabarit.disque_go}G",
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
            self._tache("POST", self._qemu(vm_id) + "/status/start")
            self._proteger(vm_id)
        except Exception:
            # Même règle que Nova (`compute.py`) : pas d'orphelin dont personne n'a l'id.
            try:
                self.supprimer(vm_id)
            except Exception:  # noqa: BLE001, S110 — best effort, l'erreur d'origine prime
                pass
            raise
        return v.VmAmont(vm_id, v.StatutVm.en_marche, self.ip_privee(vm_id))

    def _origine(self, image_id: str, cible: str) -> tuple[str, str]:
        """(nœud, VMID) à cloner : la copie du gabarit déjà sur le nœud visé, sinon l'original."""
        if not self.grappe:
            return cible, image_id
        vms = self._vms()
        for x in vms:
            if x["node"] == cible and x.get("template"):
                if str(x["vmid"]) == image_id or f"{_COPIE_DE}{image_id}" in _etiquettes(x):
                    return cible, str(x["vmid"])
        copies = {f"{_COPIE_DE}{image_id}"}
        vivants = {n["node"] for n in self._noeuds()}
        # L'original d'abord ; une copie d'un autre nœud si le sien est éteint.
        for x in sorted(vms, key=lambda x: str(x["vmid"]) != image_id):
            if x["node"] in vivants and (str(x["vmid"]) == image_id or copies & _etiquettes(x)):
                return x["node"], str(x["vmid"])
        raise erreurs.introuvable("Image", image_id)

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
        if action == "redemarrage":
            return self._redemarrer(vm_id)
        if action == "demarrage":
            return self._allumer(vm_id)
        self._laisser_demarrer(vm_id)
        self._tache("POST", self._qemu(vm_id) + "/status/shutdown", forceStop=1, timeout=120)
        self._attendre_etat(vm_id, "stopped")
        self._au_retour_du_noeud(vm_id, False)

    def supprimer(self, vm_id: str) -> None:
        statut = self.statut(vm_id)
        if statut == v.StatutVm.absente:
            return  # déjà supprimée : succès de fait, comme `NotFound` côté Nova
        self._deproteger(vm_id)
        if statut != v.StatutVm.arretee:
            self._tache("POST", self._qemu(vm_id) + "/status/stop")
            self._attendre_etat(vm_id, "stopped")
        self._tache("DELETE", self._qemu(vm_id), purge=1, **{"destroy-unreferenced-disks": 1})

    def supprimer_marquees(self, marque: str) -> None:
        """Supprime les VM nées sous cette marque. Un clone lancé par un processus mort continue
        chez Proxmox, et sa VM ne porte ni nom ni description avant la fin : on attend donc les
        clones en cours, sinon elle passerait inaperçue.

        ponytail: relit la configuration de chaque VM (la liste ne donne pas la description) ; ne
        sert qu'après un échec. Un nœud éteint n'est pas fouillé : l'orphelin qu'il porterait
        reste visible dans Proxmox."""
        noeuds = [n["node"] for n in self._noeuds()]
        fin = time.monotonic() + _ATTENTE_TACHE_S
        attendus: set[str] | None = None
        while True:
            # `qmrestore` : la copie qu'un exercice de reprise essaie.
            actifs = {
                t["upid"]
                for n in noeuds
                for t in self._api("GET", f"/nodes/{n}/tasks", source="active") or []
                if t.get("type") in ("qmclone", "qmrestore")
            }
            attendus = actifs if attendus is None else attendus & actifs
            if not attendus:
                break
            if time.monotonic() > fin:
                raise erreurs.amont_indisponible("proxmox", "Clones Proxmox non terminés à temps.")
            time.sleep(2)
        for x in self._vms():
            if x.get("template") or x["node"] not in noeuds:
                continue
            vm_id = f"{x['node']}/{x['vmid']}"
            try:
                conf = self._api("GET", self._qemu(vm_id) + "/config") or {}
            except erreurs.AppError as exc:
                if exc.statut != 404:
                    raise
                continue  # supprimée entre-temps
            description = str(conf.get("description") or "")
            if description.startswith(_MARQUE) and porte(description[len(_MARQUE) :], marque):
                self.supprimer(vm_id)

    def redimensionner(self, vm_id: str, gabarit: v.Gabarit) -> None:
        self._api(
            "PUT", self._qemu(vm_id) + "/config", cores=gabarit.vcpu, memory=gabarit.ram_go * 1024
        )
        # Proxmox n'agrandit qu'un disque, jamais ne le réduit : `+0G` serait une erreur.
        self._tache(
            "PUT",
            self._qemu(vm_id) + "/resize",
            disk=self.cfg.disque,
            size=f"{gabarit.disque_go}G",
        )
        # Processeurs et mémoire ne changent qu'au redémarrage ; le système y agrandit aussi sa
        # partition au nouveau disque (cloud-init). Une machine éteinte le reste.
        if self.statut(vm_id) == v.StatutVm.en_marche:
            self._redemarrer(vm_id)

    def cartes_reseau(self, vm_id: str, nombre: int) -> None:
        """`net0` est la carte privée, `net1` celle de l'IP publique (`ReseauProxmox`) : les
        cartes en plus vont de `net2` à `net<nombre>`, sur le pont de `net0`."""
        conf = self._api("GET", self._qemu(vm_id) + "/config") or {}
        pont = re.search(r"bridge=([^,]+)", conf.get("net0") or "")
        voulues = set(range(2, nombre + 1))
        posees = {int(k[3:]) for k in conf if re.fullmatch(r"net\d+", k)} - {0, 1}
        params: dict[str, str] = {}
        nom_pont = pont[1] if pont else self.cfg.pont
        sous_reseau = self._sous_reseau(nom_pont)
        for i in sorted(voulues - posees):
            params[f"net{i}"] = _carte(nom_pont, sous_reseau)
            if not sous_reseau:
                params[f"ipconfig{i}"] = "ip=dhcp"
        if en_trop := sorted(posees - voulues):
            params["delete"] = ",".join(
                k for i in en_trop for k in (f"net{i}", f"ipconfig{i}") if k in conf
            )
            if partent := _etiquettes_ip(conf, en_trop):
                params["tags"] = ";".join(sorted(_etiquettes(conf) - partent))
        if params:
            self._config_avant_redemarrage(vm_id, **params)
        if sous_reseau:
            for i in sorted(voulues):  # rejoué, il complète une carte restée sans adresse
                if i not in posees or f"ipconfig{i}" not in conf:
                    self._donner_adresse(vm_id, i, sous_reseau, passerelle=False)
        # Même sans changement : un essai précédent a pu poser la configuration puis rater le
        # redémarrage, sans lequel cloud-init ne configure pas les cartes.
        ReseauProxmox(self.cfg, self._http)._redemarrer_si_allumee(vm_id)

    def details_instantane(self, vm_id: str, instantane_id: str) -> tuple[float, bool]:
        """Un instantané Proxmox est en copie sur écriture : il naît vide et l'API ne mesure
        pas sa croissance. Seul le volume d'état (mémoire vive) a une taille."""
        chemin = self._qemu(vm_id) + f"/snapshot/{quote(instantane_id)}/config"
        etat = (self._api("GET", chemin) or {}).get("vmstate")
        if not etat:
            return 0.0, False
        vmid = vm_id.partition("/")[2]
        volumes = self._api(
            "GET",
            f"/nodes/{self._noeud_de(vm_id)}/storage/{etat.partition(':')[0]}/content",
            vmid=vmid,
        )
        octets = next((x.get("size") or 0 for x in volumes or [] if x.get("volid") == etat), 0)
        return round(octets / 2**30, 2), True

    def instantane(self, vm_id: str, nom: str, memoire: bool = False) -> str:
        ref = f"s{nouvel_id()[:8]}-{_nom_dns(nom)}"[:40].rstrip("-").replace(".", "-")
        self._tache("POST", self._qemu(vm_id) + "/snapshot", snapname=ref, vmstate=int(memoire))
        return ref

    # Une sauvegarde n'est pas un instantané : l'instantané vit sur le disque qu'il protège.
    # Avec `stockage_sauvegarde`, la sauvegarde est une archive vzdump (PBS) ; sa référence est
    # son volid (`pbs:backup/vm/100/…`), reconnaissable au `:` qu'un nom d'instantané n'a pas.
    def sauvegarder(self, vm_id: str, nom: str) -> str:
        st = self.cfg.stockage_sauvegarde
        if not st:
            return self.instantane(vm_id, nom)
        vmid = vm_id.partition("/")[2]
        self._tache(
            "POST",
            f"/nodes/{self._noeud_de(vm_id)}/vzdump",
            _ATTENTE_ARCHIVE_S,
            vmid=vmid,
            storage=st,
            mode="snapshot",
            compress="zstd",  # sans effet vers PBS ; ailleurs, l'archive brute pèse le disque écrit
            **{"notes-template": nom[:100]},
        )
        archives = self._archives(vm_id)
        if not archives:
            raise erreurs.amont_indisponible("proxmox", "vzdump terminé sans archive visible.")
        return max(archives, key=lambda a: a.get("ctime", 0))["volid"]

    def _archives(self, vm_id: str) -> list[dict]:
        chemin = f"/nodes/{self._noeud_de(vm_id)}/storage/{self.cfg.stockage_sauvegarde}/content"
        return self._api("GET", chemin, content="backup", vmid=vm_id.partition("/")[2]) or []

    def restaurer(self, vm_id: str, instantane_id: str) -> None:
        if ":" not in instantane_id:
            try:
                self._tache("POST", self._qemu(vm_id) + f"/snapshot/{instantane_id}/rollback")
            except erreurs.AppError as exc:
                if "not most recent snapshot" not in str(exc):
                    raise
                raise erreurs.conflit(
                    "Sur ce stockage (ZFS), seul l'instantané le plus récent se restaure : "
                    "supprimez d'abord les plus récents que lui.",
                    "instantane_ancien",
                ) from None
            # Sans mémoire figée, la VM revient éteinte. `rollback?start=1` ne sert pas : il
            # lance l'allumage à part, sans qu'on puisse l'attendre.
            if self.statut(vm_id) == v.StatutVm.arretee:
                self._allumer(vm_id)
            else:  # l'instantané a ramené le réglage du jour où il fut pris
                self._au_retour_du_noeud(vm_id, True)
            return
        noeud, vmid = self._noeud_de(vm_id), vm_id.partition("/")[2]
        if self.statut(vm_id) != v.StatutVm.arretee:
            self._tache("POST", self._qemu(vm_id) + "/status/stop")
            self._attendre_etat(vm_id, "stopped")
        self._tache(
            "POST",
            f"/nodes/{noeud}/qemu",
            _ATTENTE_ARCHIVE_S,
            vmid=vmid,
            archive=instantane_id,
            force=1,
            storage=self.cfg.stockage,
            pool=self.cfg.pool,
        )
        self._allumer(vm_id)

    def essayer_copie(self, vm_id: str, instantane_id: str) -> bool:
        n = self._noeud_de(vm_id)
        if (
            ":" not in instantane_id
            and self.grappe
            and self._stockage.get("plugintype") == "zfspool"
        ):
            raise erreurs.non_porte(
                "Sur un stockage ZFS, un instantané ne se copie pas : l'exercice de reprise demande "
                "un stockage de sauvegarde."
            )
        vmid = self._vmid_libre()
        essai = f"{n}/{vmid}"
        nom = f"essai-reprise-{vmid}"
        marque = marque_courante.get()
        description = f"{_MARQUE}{marque}" if marque else None
        try:
            if ":" in instantane_id:
                self._tache(
                    "POST",
                    f"/nodes/{n}/qemu",
                    _ATTENTE_ARCHIVE_S,
                    vmid=vmid,
                    archive=instantane_id,
                    unique=1,  # ni l'adresse MAC ni l'identité de l'original
                    storage=self.cfg.stockage,
                    pool=self.cfg.pool,
                    name=nom,
                    description=description,
                )
            else:
                self._tache(
                    "POST",
                    self._qemu(vm_id) + "/clone",
                    _ATTENTE_ARCHIVE_S,
                    newid=vmid,
                    snapname=instantane_id,
                    name=nom,
                    full=1,
                    storage=self.cfg.stockage,
                    pool=self.cfg.pool,
                    description=description,
                )
            conf = self._api("GET", self._qemu(essai) + "/config") or {}
            # Sans carte réseau : la copie ne doit ni répondre à la place de l'original, ni
            # rejouer ses envois (courriels, tâches planifiées vers d'autres systèmes).
            cartes = ",".join(k for k in conf if re.fullmatch(r"net\d+", k))
            self._api("PUT", self._qemu(essai) + "/config", onboot=0, delete=cartes or None)
            self._tache("POST", self._qemu(essai) + "/status/start")
            # Sans agent invité, rien ne dit ce que fait le système.
            vivante = bool(re.match(r"(enabled=)?1\b", str(conf.get("agent") or "")))
            if vivante:
                self._attendre_agent(essai)
        except Exception:
            try:
                self.supprimer(essai)
            except Exception:  # noqa: BLE001, S110 — l'erreur d'origine prime ; l'appelant purge
                pass
            raise
        self.supprimer(essai)
        return vivante

    def _attendre_agent(self, vm_id: str) -> None:
        fin = time.monotonic() + _ATTENTE_SYSTEME_S
        while True:
            try:
                self._api("POST", self._qemu(vm_id) + "/agent/ping")
                return
            except erreurs.AppError as exc:
                if exc.statut == 404:
                    raise
                if time.monotonic() > fin:
                    raise erreurs.amont_indisponible(
                        "proxmox", "La copie démarre, mais son système ne répond pas."
                    ) from None
            time.sleep(5)

    def instantane_utilisable(self, vm_id: str, instantane_id: str) -> bool:
        if ":" in instantane_id:
            return any(a.get("volid") == instantane_id for a in self._archives(vm_id))
        try:
            snaps = self._api("GET", self._qemu(vm_id) + "/snapshot") or []
        except erreurs.AppError as exc:
            if exc.statut == 404:
                return False
            raise
        return any(s.get("name") == instantane_id for s in snaps)

    def taille_instantane(self, vm_id: str, instantane_id: str) -> float | None:
        """Celle de l'archive ; Proxmox ne mesure pas un instantané, qui vit dans le disque."""
        if ":" not in instantane_id:
            return None
        archives = self._archives(vm_id)
        octets = next((a.get("size") for a in archives if a.get("volid") == instantane_id), None)
        return round(octets / 1e9, 1) if octets else None

    def supprimer_instantane(self, vm_id: str, instantane_id: str) -> None:
        if ":" in instantane_id:
            st = instantane_id.partition(":")[0]
            self._tolerer_404(
                lambda: self._api(
                    "DELETE",
                    f"/nodes/{self._noeud_de(vm_id)}/storage/{st}/content/"
                    + quote(instantane_id, safe=""),
                )
            )
            return
        try:
            self._tache("DELETE", self._qemu(vm_id) + f"/snapshot/{quote(instantane_id)}")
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
        if not self.grappe:
            raise erreurs.non_porte("Ce socle Proxmox n'a qu'un nœud : rien où migrer.")
        vmid = vm_id.partition("/")[2]
        cible = self._placer(sauf=self._noeud_de(vm_id))
        en_marche = self.statut(vm_id) == v.StatutVm.en_marche

        def demander() -> None:
            local = en_marche and not self._stockage.get("shared")
            self._tache(
                "POST",
                self._qemu(vm_id) + "/migrate",
                _ATTENTE_ARCHIVE_S,
                target=cible,
                online=1 if en_marche else None,
                **{"with-local-disks": 1 if local else None},
            )

        demander()
        # Sous haute disponibilité, la tâche ne fait que demander : seul le nœud d'arrivée prouve.
        # Arrivée, elle reste verrouillée le temps de ranger l'ancien nœud : attendre aussi cela,
        # sinon l'opération suivante (instantané, extinction) est refusée.
        fin = time.monotonic() + _ATTENTE_ARCHIVE_S
        immobile = demandes = 0
        while True:
            arrivee = self._position(vmid) == cible  # avant l'état, lu sinon sur l'ancien nœud
            etat = self._api("GET", self._qemu(vm_id) + "/status/current") or {}
            if arrivee and not etat.get("lock"):
                return cible
            ha = (etat.get("ha") or {}).get("state")
            # Une copie ZFS en cours tient le verrou : la migration échoue sans un mot, et la
            # haute disponibilité ne la retente pas. La redemander, la première copie est longue.
            immobile = 0 if arrivee or ha == "migrate" or etat.get("lock") else immobile + 1
            if immobile >= _MIGRATION_IMMOBILE:
                if demandes < _MIGRATION_DEMANDES:
                    demander()
                    immobile, demandes = 0, demandes + 1
                    continue
                ha = "error"
            if ha == "error" or time.monotonic() > fin:
                raise erreurs.amont_indisponible(
                    "proxmox", "La migration n'a pas abouti : la machine est restée sur son nœud."
                )
            time.sleep(2)


class EspaceProxmox(_Pve):
    """Pool + groupe avec ACL sur le pool + VNet SDN et son sous-réseau. Isolation applicative."""

    # La passerelle elle-même est `VpnProxmox` ; il lui faut un pont public (cf. `cibles`).
    capacites: frozenset[str] = frozenset({VPN})

    def creer(self, spec: SpecEspace) -> dict[str, str]:
        vnet = _nom_vnet(spec.id or spec.code)
        pool = _nom_pool(spec.code, vnet)
        reseau = ipaddress.ip_network(spec.cidr)
        hotes = list(itertools.islice(reseau.hosts(), 2, None))
        if len(hotes) < 4:
            raise erreurs.validation("Réseau trop petit.", {"cidr": "Au moins un /29."})
        self._exiger_plage_libre(reseau)
        fait: list[str] = []
        zone = None
        try:
            self._api("POST", "/pools", poolid=pool, comment=f"Espace {spec.code} ({spec.org_id})")
            fait.append("pool")
            self._api("POST", "/access/groups", groupid=pool, comment=f"Espace {spec.code}")
            fait.append("groupe")
            self._api("PUT", "/access/acl", path=f"/pool/{pool}", roles="PVEVMUser", groups=pool)
            if self.grappe:
                zone = self._creer_zone(vnet)
            self._creer_vnet(vnet, zone or self.cfg.zone_sdn, pool)
            fait.append("vnet")
            self._creer_sous_reseau(vnet, reseau, snat=1)
            self._appliquer_sdn()
        except Exception:
            self._defaire(pool, vnet, fait, zone)
            raise
        return {
            "proxmox_pool": pool,
            "reseau_id": vnet,
            "proxmox_zone": zone or self.cfg.zone_sdn,
        }

    def _creer_zone(self, vnet: str) -> str:
        """Une zone par Espace, donc une table de routage par Espace : dans une même zone EVPN, tous
        les VNets se joignent."""
        zone = "z" + vnet[1:]
        noeuds = str(self._zone.get("exitnodes") or "").split(",")
        self._avec_vni(
            0,
            lambda vni: self._api(
                "POST",
                "/cluster/sdn/zones",
                zone=zone,
                type="evpn",
                **{"vrf-vxlan": vni},
                **{k: self._zone.get(k) for k in _ZONE_COPIEE},
                # Une seule sortie à la fois, sans quoi une réponse revient par un nœud qui n'a pas
                # traduit l'aller ; répartie d'un Espace à l'autre, et relayée si elle tombe.
                **{"exitnodes-primary": noeuds[int(zone[1:], 16) % len(noeuds)]}
                if len(noeuds) > 1
                else {},
            ),
        )
        return zone

    def supprimer(self, secrets: dict[str, str]) -> None:
        pool, vnet = secrets.get("proxmox_pool"), secrets.get("reseau_id")
        if pool and vnet:
            zone = secrets.get("proxmox_zone")
            propre = zone if zone != self.cfg.zone_sdn else None
            self._defaire(pool, vnet, ["pool", "groupe", "vnet"], propre, strict=True)

    def vider(self, code: str) -> None:
        """Les clones encore en cours ne sont dans aucun pool : `supprimer_marquees` passe avant."""
        if not code.startswith("essai-"):  # un code vide désignerait les sauvegardes de tous
            raise ValueError(f"« {code} » n'est pas un essai")
        vnet = _nom_vnet(code)  # un essai n'a pas d'autre identité que son code
        pool = _nom_pool(code, vnet)
        vms = VmProxmox(self.cfg, self._http)
        for x in self._ressources("vm"):
            if x.get("pool") == pool:
                vms.supprimer(f"{x['node']}/{x['vmid']}")
        if archives := self.cfg.stockage_sauvegarde:
            # Par la note, jamais par le numéro de VM : il a pu être celui d'une autre.
            for n in self._noeuds():
                contenu = f"/nodes/{n['node']}/storage/{archives}/content"
                for a in self._api("GET", contenu, content="backup") or []:
                    if str(a.get("notes") or "").startswith(code):
                        self._tolerer_404(
                            lambda u=f"{contenu}/{quote(a['volid'], safe='')}": self._tache(
                                "DELETE", u
                            )
                        )
        reseau = ReseauProxmox(self.cfg, self._http)
        for g in self._api("GET", "/cluster/firewall/groups") or []:
            if str(g.get("comment") or "").startswith(f"{pool} "):
                reseau.supprimer_groupe(g["group"])
        zone = "z" + vnet[1:] if self.grappe else None
        self._defaire(pool, vnet, ["pool", "groupe", "vnet"], zone, strict=True)

    def _defaire(
        self, pool: str, vnet: str, fait: list[str], zone: str | None = None, strict: bool = False
    ) -> None:
        etapes = []
        vnets = [vnet] if "vnet" in fait else []
        if zone:  # Proxmox refuse de retirer une zone qui porte encore un VNet
            vnets += [
                x["vnet"]
                for x in self._api("GET", "/cluster/sdn/vnets") or []
                if x.get("zone") == zone and x["vnet"] != vnet
            ]
        for n in vnets:
            etapes += [
                lambda n=n: [
                    self._api("DELETE", f"/cluster/sdn/vnets/{n}/subnets/{s['subnet']}")
                    for s in self._api("GET", f"/cluster/sdn/vnets/{n}/subnets") or []
                ],
                lambda n=n: self._api("DELETE", f"/cluster/sdn/vnets/{n}"),
            ]
        if zone:
            etapes.append(lambda: self._api("DELETE", f"/cluster/sdn/zones/{zone}"))
        if etapes:
            etapes.append(self._appliquer_sdn)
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
        conf = self._api("GET", self._qemu(vm_id) + "/config") or {}
        prive = str(conf.get("ipconfig0") or "")
        self._api(
            "PUT",
            self._qemu(vm_id) + "/config",
            net1=f"virtio,bridge={self.cfg.pont_public},firewall=1",
            ipconfig1=f"ip={cidr},gw={passerelle}",
            # Adresse privée fixe : deux passerelles par défaut se disputeraient la route.
            ipconfig0=prive.partition(",gw=")[0] if ",gw=" in prive else None,
        )
        self._redemarrer_si_allumee(vm_id)

    def dissocier_ip(self, ip_id: str, vm_id: str | None) -> None:
        if not vm_id:
            return
        try:
            conf = self._api("GET", self._qemu(vm_id) + "/config") or {}
            prive = re.fullmatch(r"ip=([\d.]+/\d+)", str(conf.get("ipconfig0") or ""))
            rendue = None
            if prive:  # la passerelle retirée par `associer_ip` : première adresse du réseau
                passerelle = next(ipaddress.ip_interface(prive[1]).network.hosts())
                rendue = f"{prive[0]},gw={passerelle}"
            self._config_avant_redemarrage(vm_id, delete="net1,ipconfig1", ipconfig0=rendue)
        except erreurs.AppError as exc:
            if exc.statut == 404:
                return
            raise
        self._redemarrer_si_allumee(vm_id)

    def _redemarrer_si_allumee(self, vm_id: str) -> None:
        etat = self._api("GET", self._qemu(vm_id) + "/status/current") or {}
        if etat.get("status") == "running":
            self._redemarrer(vm_id)

    def creer_reseau(self, espace: dict[str, str], nom: str, cidr: str) -> dict[str, str]:
        vnet = _nom_vnet(f"{espace.get('proxmox_pool')}/{nom}")
        reseau = ipaddress.ip_network(cidr)
        self._exiger_plage_libre(reseau)
        self._creer_vnet(vnet, espace.get("proxmox_zone") or self.cfg.zone_sdn, nom[:60])
        try:
            self._creer_sous_reseau(vnet, reseau)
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


_COPIE_DE = "copie-de-"
_ETIQUETTE_IP = "ip-"
# Ce que la zone d'un Espace reprend de la zone modèle.
_ZONE_COPIEE = (
    "controller",
    "exitnodes",
    "exitnodes-local-routing",
    "advertise-subnets",
    "disable-arp-nd-suppression",
    "mtu",
    "nodes",
    "ipam",
)


def _etiquettes(x: dict) -> set[str]:
    return {e for e in re.split(r"[;, ]+", str(x.get("tags") or "")) if e}


def _etiquettes_ip(conf: dict, cartes: list[int]) -> set[str]:
    """Les étiquettes d'adresse que portent ces cartes."""
    lues = (re.match(r"ip=([\d.]+)/", str(conf.get(f"ipconfig{i}") or "")) for i in cartes)
    return {f"{_ETIQUETTE_IP}{m_[1]}" for m_ in lues if m_} & _etiquettes(conf)


def _carte(pont: str, sous_reseau: dict | None) -> str:
    # `mtu=1` : celui du pont. Le réseau entre nœuds est encapsulé, donc un peu plus étroit ; une
    # VM qui l'ignore perd ses gros paquets sans message.
    return f"virtio,bridge={pont},firewall=1" + (",mtu=1" if sous_reseau else "")


def _nom_pool(code: str, vnet: str) -> str:
    """Le suffixe distingue deux clients qui ont choisi le même code."""
    return f"espace-{_nom_dns(code)[:24]}-{vnet[1:]}"


def _nom_vnet(graine: str) -> str:
    """Un VNet Proxmox : 8 caractères au plus, une lettre d'abord. Stable pour une graine."""
    return "e" + hashlib.sha1(graine.encode(), usedforsecurity=False).hexdigest()[:7]


def _utf8(texte: str | None) -> str:
    """L'agent invité rend des octets, que Proxmox recopie un par caractère dans son JSON :
    « é » arrive « Ã© »."""
    try:
        return (texte or "").encode("latin-1").decode()
    except UnicodeError:
        return texte or ""


def _json(r: httpx.Response) -> bool:
    return "json" in r.headers.get("content-type", "")


def _nom_dns(nom: str) -> str:
    """Proxmox n'accepte qu'un nom DNS valide pour une VM ou un instantané."""
    return re.sub(r"[^a-z0-9-]+", "-", nom.lower()).strip("-")[:60] or "vm"


# ── appliances : des VM clonées du gabarit Linux, configurées par l'agent QEMU ──
_GABARIT_CP = v.Gabarit("k8s-cp", "k8s-cp", 2, 4, 40)
_GABARIT_VPN = v.Gabarit("vpn", "vpn", 1, 1, 10)
_K3S = (
    "set -e; curl -sfL https://get.k3s.io -o /tmp/k3s.sh; "
    "{version}K3S_TOKEN={jeton} sh /tmp/k3s.sh {role} --node-name {nom}"
)
_KUBECTL = "k3s kubectl"

# Copie de la base du serveur avant une montée de version : etcd en HA, sinon SQLite (dont
# l'API de sauvegarde rend une copie cohérente sans arrêter k3s). Rejouée, elle ne remplace pas
# une copie déjà prise. k3s crée `db/etcd` même en SQLite : seul `member` prouve etcd.
_COPIE = r"""set -e
if [ -d /var/lib/rancher/k3s/server/db/etcd/member ]; then
  k3s etcd-snapshot save --name avant-{version} >/dev/null; exit 0
fi
umask 077; f=/var/lib/rancher/k3s-avant-{version}.db
[ -e "$f" ] || {{ python3 - "$f.tmp" <<'SYNELIA'
import sqlite3, sys
s = sqlite3.connect("/var/lib/rancher/k3s/server/db/state.db")
d = sqlite3.connect(sys.argv[1])
s.backup(d)
d.close()
SYNELIA
mv "$f.tmp" "$f"; }}"""

# Procédure « Upgrade K3s Using the Binary » de docs.k3s.io : le binaire change, l'unité systemd
# (rôle, jeton, options) reste celle de l'installation ; les pods tournent pendant ce temps.
_MONTER = r"""set -e
v='{version}'
k3s --version | grep -qF "k3s version $v " && [ ! -e /run/k3s-a-relancer ] && exit 0
case $(uname -m) in aarch64) a=arm64; b=k3s-arm64;; *) a=amd64; b=k3s;; esac
u="https://github.com/k3s-io/k3s/releases/download/$(echo "$v" | sed 's/+/%2B/')"
d=$(mktemp -d); trap 'rm -rf "$d"' EXIT; cd "$d"
curl -sfL -o "$b" "$u/$b" || {{ echo "k3s $v introuvable" >&2; exit 1; }}
curl -sfL -o sommes "$u/sha256sum-$a.txt"
grep -E " $b\$" sommes | sha256sum -c - >/dev/null
touch /run/k3s-a-relancer
install -m 755 "$b" /usr/local/bin/k3s.neuf; mv -f /usr/local/bin/k3s.neuf /usr/local/bin/k3s
if [ -f /etc/systemd/system/k3s-agent.service ]; then systemctl restart k3s-agent
else systemctl restart k3s; fi
rm -f /run/k3s-a-relancer"""

# Joué sur le serveur : attend que le nœud réponde, à la bonne version si elle est donnée.
_PRET = r"""n={nom}; v='{version}'; i=0
while [ $i -lt 60 ]; do
  k=$(k3s kubectl get node "$n" -o 'jsonpath={{.status.nodeInfo.kubeletVersion}}' 2>/dev/null)
  if [ -n "$k" ] && {{ [ -z "$v" ] || [ "$k" = "$v" ]; }}; then
    k3s kubectl wait --for=condition=Ready "node/$n" --timeout=300s && exit 0
  fi
  i=$((i+1)); sleep 5
done
echo "Le nœud $n n'est pas prêt" >&2; exit 1"""

# Vide un nœud puis l'oublie. Refus si un volume local y vit : supprimer la VM le détruirait.
_VIDER = r"""n={nom}
e=$(k3s kubectl get node "$n" --ignore-not-found -o name) || exit 1
[ -z "$e" ] && exit 0
pv=$(k3s kubectl get pv -o 'jsonpath={{range .items[?(@.status.phase=="Bound")]}}{{.spec.claimRef.namespace}}/{{.spec.claimRef.name}} {{.spec.nodeAffinity.required.nodeSelectorTerms[*].matchExpressions[*].values[*]}}{{"\n"}}{{end}}') || exit 1
pv=$(echo "$pv" | awk -v n="$n" '{{for (i=2; i<=NF; i++) if ($i == n) printf "%s ", $1}}')
if [ -n "$pv" ]; then echo "Volumes locaux sur le nœud $n, à déplacer avant de le retirer : $pv" >&2; exit 1; fi
k3s kubectl drain "$n" --ignore-daemonsets --delete-emptydir-data --force --timeout=300s >/dev/null || {{
  k3s kubectl uncordon "$n" >/dev/null; echo "Le nœud $n ne se vide pas (budget de disruption ?)" >&2; exit 1; }}
k3s kubectl delete node "$n" >/dev/null"""

# Le contrôleur Helm de k3s installe un chart par un Job `helm-install-<nom>`.
_ATTENDRE_CHART = r"""i=0; sleep 5
while ! k3s kubectl -n kube-system get job helm-install-{nom} >/dev/null 2>&1; do
  i=$((i+1)); [ $i -gt 30 ] && {{ echo "Module {nom} non pris en charge par k3s" >&2; exit 1; }}; sleep 2
done
k3s kubectl -n kube-system wait --for=condition=complete job/helm-install-{nom} --timeout=600s >/dev/null || {{
  k3s kubectl -n kube-system logs job/helm-install-{nom} --tail=5 >&2; exit 1; }}
"""


def _version_k3s(version: str) -> str:
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise erreurs.validation("Version Kubernetes invalide.", {"version": "Forme 1.33.0."})
    return f"v{version}+k3s1"


class K8sProxmox(_Pve):
    """k3s sur des VM clonées (décision du 2026-12-04) : un serveur, ou trois en etcd
    embarqué pour le mode HA, puis les workers.

    L'id du cluster est la liste de ses serveurs. Les workers se retrouvent par les étiquettes
    Proxmox de leur VM (premier serveur, pool, forme) : rien à tenir en base, donc pas de VM
    perdue quand une opération s'arrête au milieu.

    ponytail: installation synchrone (~5 à 10 min dans le thread du travail) et par
    `get.k3s.io` : l'invité doit joindre Internet (SNAT de la zone). Un gabarit avec k3s
    pré-installé et un dépôt local quand le volume le justifiera."""

    est_reel = True
    capacites = frozenset({K8S})
    pools_libres = True

    def creer(self, spec: Any) -> dict[str, str]:
        import secrets as sec

        jeton = sec.token_hex(24)
        version = _version_k3s(spec.version) if spec.version else ""
        ids: list[str] = []
        try:
            serveur = ""
            for i in range(max(1, spec.maitres)):
                nom = f"{_nom_dns(spec.nom)[:50]}-cp{i}"
                ids.append(self._vm(spec, nom, _GABARIT_CP, {}))
                if i == 0:
                    ip = self._attendre_ip(ids[0])
                    role = f"server --tls-san {ip} --write-kubeconfig-mode 600"
                    if spec.maitres > 1:
                        role += " --cluster-init"
                    serveur = f"server --server https://{ip}:6443"
                else:
                    role = serveur
                # Le contrôleur d'entrée est un module que le client choisit, pas un acquis.
                self._installer(ids[-1], nom, version, jeton, role + " --disable traefik")
            self._separer(ids)
            for p in spec.pools:
                self.regler_pool(";".join(ids), spec, p, ())
        except Exception:
            if ids:
                try:
                    self.supprimer(";".join(ids))
                except Exception:  # noqa: BLE001, S110 — best effort, l'erreur d'origine prime
                    pass
            raise
        return {"id": ";".join(ids), "statut": "CREATE_COMPLETE"}

    def _separer(self, ids: list[str]) -> None:
        """Trois serveurs sur trois nœuds, même après une reprise : etcd survit à la perte d'un
        serveur, pas de deux."""
        if len(ids) < 2 or not self.grappe:
            return
        sids = [f"vm:{i.partition('/')[2]}" for i in ids]
        surveillees = {x.get("sid") for x in self._api("GET", "/cluster/ha/resources") or []}
        if surveillees >= set(sids):
            self._api(
                "POST",
                "/cluster/ha/rules",
                rule=f"k3s-{sids[0].removeprefix('vm:')}",
                type="resource-affinity",
                affinity="negative",
                resources=",".join(sids),
            )

    def _vm(self, spec: Any, nom: str, g: v.Gabarit, etiquettes: dict[str, str]) -> str:
        vms = VmProxmox(self.cfg, self._http)
        vm = vms.creer(
            v.SpecVm(
                nom=nom,
                image_id=self._modele_linux(),
                gabarit=g,
                reseau_id=spec.reseau_id,
                cles_ssh_publiques=spec.cles_ssh_publiques,
                etiquettes={**spec.etiquettes, "k8s": _nom_dns(spec.nom), **etiquettes},
            )
        )
        if spec.cidr:  # API, kubelet, flannel : tout est ouvert entre nœuds de l'Espace
            try:
                self._api(
                    "POST",
                    self._qemu(vm.id) + "/firewall/rules",
                    type="in",
                    action="ACCEPT",
                    source=spec.cidr,
                    enable=1,
                    comment="synelia:k8s",
                )
            except Exception:
                vms.supprimer(vm.id)
                raise
        return vm.id

    def _installer(self, vm_id: str, nom: str, version: str, jeton: str, role: str) -> None:
        pose = f"INSTALL_K3S_VERSION={shq(version)} " if version else ""
        self.executer(vm_id, _K3S.format(version=pose, jeton=shq(jeton), role=role, nom=shq(nom)))

    # ── inventaire ───────────────────────────────────────────────────────
    def _inventaire(self, cluster_id: str) -> tuple[list[dict], list[dict]]:
        """(serveurs, workers), chaque VM avec `id`, `name` et son jeu d'étiquettes."""
        serveurs = cluster_id.split(";")
        marque = f"k8scp-{serveurs[0].partition('/')[2]}"
        # Par VMID : le nœud écrit dans l'identifiant est celui de naissance.
        vus = {
            str(x["vmid"]): {**x, "id": f"{x['node']}/{x['vmid']}", "tags": _etiquettes(x)}
            for x in self._vms()
        }
        connus = [i.partition("/")[2] for i in serveurs]
        workers = [x for i, x in vus.items() if marque in x["tags"] and i not in connus]
        return [vus[i] for i in connus if i in vus], sorted(workers, key=lambda x: int(x["vmid"]))

    def statut(self, cluster_id: str) -> str:
        serveurs, workers = self._inventaire(cluster_id)
        if not serveurs:
            return "DELETE_COMPLETE"
        if len(serveurs) == len(cluster_id.split(";")) and all(
            x.get("status") == "running" for x in serveurs + workers
        ):
            return "CREATE_COMPLETE"
        return "UPDATE_FAILED"

    def supprimer(self, cluster_id: str) -> None:
        vms = VmProxmox(self.cfg, self._http)
        # Le premier serveur en dernier : c'est lui qui fait retrouver les autres.
        ids = [x["id"] for x in self._inventaire(cluster_id)[1]]
        for vm_id in ids + cluster_id.split(";")[::-1]:
            vms.supprimer(vm_id)

    def kubeconfig(self, cluster_id: str) -> str | None:
        cp = cluster_id.split(";", maxsplit=1)[0]
        ip = self._attendre_ip(cp, delai_s=30)
        brut = self.lire_fichier(cp, "/etc/rancher/k3s/k3s.yaml")
        return brut.replace("https://127.0.0.1:6443", f"https://{ip}:6443")

    def noeuds(self, cluster_id: str) -> list[dict[str, Any]] | None:
        res = []
        for x in itertools.chain(*self._inventaire(cluster_id)):
            n: dict[str, Any] = {
                "id": x["name"],
                "statut": "ACTIVE" if x.get("status") == "running" else "SHUTOFF",
                "vcpu": int(x.get("cpus") or 0),
            }
            # Moyennes de la dernière minute relevée ; la toute dernière ligne peut être vide.
            points = self._api(
                "GET", self._qemu(x["id"]) + "/rrddata", timeframe="hour", cf="AVERAGE"
            )
            p = next((p for p in reversed(points or []) if p.get("maxmem") and "cpu" in p), None)
            if p and n["statut"] == "ACTIVE":
                n["cpu"] = float(p["cpu"]) * 100
                n["ram"] = float(p.get("mem") or 0) / float(p["maxmem"]) * 100
                n["reseau"] = float(p.get("netin") or 0) / 1e6
            res.append(n)
        return res

    # ── version ──────────────────────────────────────────────────────────
    def versions(self) -> list[str] | None:
        return None

    def sauvegarder(self, cluster_id: str, version: str) -> str:
        cp = cluster_id.split(";", maxsplit=1)[0]
        self.executer(cp, _COPIE.format(version=_version_k3s(version).partition("+")[0]))
        return "Base du control plane copiée sur le premier serveur"

    def monter_maitres(self, cluster_id: str, version: str) -> str:
        return self._monter(cluster_id, self._inventaire(cluster_id)[0], version)

    def monter_noeuds(self, cluster_id: str, version: str) -> str:
        return self._monter(cluster_id, self._inventaire(cluster_id)[1], version)

    def _monter(self, cluster_id: str, vms: list[dict], version: str) -> str:
        # Un nœud à la fois ; un nœud déjà à la bonne version est passé sans y toucher.
        cible = _version_k3s(version)
        cp = cluster_id.split(";", maxsplit=1)[0]
        for x in vms:
            self.executer(x["id"], _MONTER.format(version=cible))
            self.executer(cp, _PRET.format(nom=shq(x["name"]), version=cible))
        return f"{len(vms)} nœud(s) en {version}"

    # ── pools ────────────────────────────────────────────────────────────
    def regler_pool(self, cluster_id: str, spec: Any, pool: Any, connus: Any) -> None:
        """Amène le pool à `pool.noeuds` nœuds de la forme voulue : les nœuds d'une autre forme
        (taille, labels, taints) sont remplacés, les nouveaux d'abord, puis les anciens vidés."""
        forme = hashlib.sha1(
            repr((pool.vcpu, pool.ram_go, pool.disque_go, pool.etiquettes, pool.marques)).encode(),
            usedforsecurity=False,
        ).hexdigest()[:8]
        actuels = self._noeuds_du_pool(cluster_id, pool.nom)
        bons = [x for x in actuels if f"k8sforme-{forme}" in x["tags"]]
        manque = pool.noeuds - len(bons)
        if manque > 0:
            self._ajouter(cluster_id, spec, pool, forme, manque)
        self._retirer(
            cluster_id, [x for x in actuels if x not in bons] + bons[max(0, pool.noeuds) :]
        )

    def supprimer_pool(self, cluster_id: str, nom: str, connus: Any) -> None:
        self._retirer(cluster_id, self._noeuds_du_pool(cluster_id, nom))

    def _noeuds_du_pool(self, cluster_id: str, nom: str) -> list[dict]:
        return [
            x for x in self._inventaire(cluster_id)[1] if f"k8spool-{nom_k8s(nom)}" in x["tags"]
        ]

    def _ajouter(self, cluster_id: str, spec: Any, pool: Any, forme: str, n: int) -> None:
        cp = cluster_id.split(";", maxsplit=1)[0]
        ip = self._attendre_ip(cp)
        # Le jeton complet du serveur : rien d'autre à garder. Un agent ne doit jamais être plus
        # récent que son serveur, d'où la version lue sur place.
        jeton = self.lire_fichier(cp, "/var/lib/rancher/k3s/server/node-token").strip()
        version = self.executer(cp, "k3s --version | awk 'NR==1 {print $3}'").strip()
        role = f"agent --server https://{ip}:6443"
        for e in pool.etiquettes:
            role += f" --node-label {shq(e)}"
        for t in pool.marques:
            role += f" --node-taint {shq(t)}"
        g = v.Gabarit(pool.nom, pool.nom, pool.vcpu, pool.ram_go, pool.disque_go)
        etiquettes = {
            "k8scp": cp.partition("/")[2],
            "k8spool": nom_k8s(pool.nom),
            "k8sforme": forme,
        }
        for _ in range(n):
            # Suffixe aléatoire : un nom de nœud retiré n'est jamais réemployé.
            nom = f"{_nom_dns(spec.nom)[:22]}-{nom_k8s(pool.nom)}-{nouvel_id()[-6:].lower()}"
            vm_id = self._vm(spec, nom, g, etiquettes)
            try:
                self._installer(vm_id, nom, version, jeton, role)
                self.executer(cp, _PRET.format(nom=shq(nom), version=""))
            except Exception:
                try:
                    VmProxmox(self.cfg, self._http).supprimer(vm_id)
                    self.executer(cp, f"{_KUBECTL} delete node {shq(nom)} --ignore-not-found")
                except Exception:  # noqa: BLE001, S110 — best effort, l'erreur d'origine prime
                    pass
                raise

    def _retirer(self, cluster_id: str, vms: list[dict]) -> None:
        cp = cluster_id.split(";", maxsplit=1)[0]
        for x in vms:
            self.executer(cp, _VIDER.format(nom=shq(x["name"])))
            VmProxmox(self.cfg, self._http).supprimer(x["id"])

    # ── modules : le contrôleur Helm de k3s ──────────────────────────────
    def regler_modules(self, cluster_id: str, voulus: Any, retires: Any) -> None:
        cp = cluster_id.split(";", maxsplit=1)[0]
        # k3s apporte déjà metrics-server.
        poses = [x for x in voulus if x in CHARTS and x != "autoscaler"]
        script = "set -e\n"
        for x in retires:
            if x in CHARTS and x != "autoscaler":
                script += (
                    f"{_KUBECTL} -n kube-system delete helmchart {x} --ignore-not-found "
                    "--timeout=300s >/dev/null\n"
                )
        if poses:
            liste = {
                "apiVersion": "v1",
                "kind": "List",
                "items": [_helmchart(x, CHARTS[x]) for x in poses],
            }
            script += (
                f"{_KUBECTL} apply -f - >/dev/null <<'SYNELIA'\n{json.dumps(liste)}\nSYNELIA\n"
            )
            script += "".join(_ATTENDRE_CHART.format(nom=x) for x in poses)
        self.executer(cp, script, delai_s=300 + 700 * (len(poses) + len(retires)))


def _helmchart(nom: str, c: Chart) -> dict[str, Any]:
    return {
        "apiVersion": "helm.cattle.io/v1",
        "kind": "HelmChart",
        "metadata": {"name": nom, "namespace": "kube-system"},
        "spec": {
            "repo": c.depot,
            "chart": c.chart,
            "version": c.version,
            "targetNamespace": c.espace,
            "createNamespace": True,
            "valuesContent": json.dumps(c.valeurs),
            "backOffLimit": 5,
            "timeout": "10m",
        },
    }


class VpnProxmox(_Pve):
    """Passerelle OpenVPN de l'Espace : une VM clonée, configurée par l'agent QEMU, et une
    adresse des plages publiques du socle sur `pont_public` (même script qu'OpenStack)."""

    est_reel = True
    capacites = frozenset({VPN})

    def creer(self, spec: Any) -> dict[str, str]:
        from synelia_openstack.openvpn_cloudinit import script_installation

        if not self.cfg.pont_public:
            raise erreurs.non_porte("Ce socle Proxmox n'a pas de pont public déclaré.", VPN)
        vms = VmProxmox(self.cfg, self._http)
        vm = vms.creer(
            v.SpecVm(
                nom=f"vpn-{spec.code}",
                image_id=self._modele_linux(),
                gabarit=_GABARIT_VPN,
                reseau_id=spec.reseau_id,
                cles_ssh_publiques=spec.cles_ssh_publiques,
                etiquettes=spec.etiquettes,
            )
        )
        try:
            self.executer(vm.id, script_installation(spec.cidr))
            self._api(
                "POST",
                self._qemu(vm.id) + "/firewall/rules",
                type="in",
                action="ACCEPT",
                proto="udp",
                dport="500,1194,4500",  # IPsec (toujours en UDP) et OpenVPN
                enable=1,
                comment="synelia:vpn",
            )
            ReseauProxmox(self.cfg, self._http).associer_ip(spec.adresse, vm.id)
        except Exception:
            try:
                vms.supprimer(vm.id)
            except Exception:  # noqa: BLE001, S110 — best effort, l'erreur d'origine prime
                pass
            raise
        return {"vpn_serveur_id": vm.id, "vpn_endpoint": spec.adresse.partition("/")[0]}

    def emettre_profil(self, secrets: dict[str, str], nom: str, hote: str, port: str) -> str:
        return self.executer(
            secrets["vpn_serveur_id"],
            f"export SYNELIA_VPN_PUBLIC_HOST={shq(hote)} SYNELIA_VPN_PUBLIC_PORT={shq(port)}; "
            f"/usr/local/bin/synelia-vpn-issue-client {shq(nom)}",
        )

    def supprimer(self, secrets: dict[str, str]) -> None:
        if vm_id := secrets.get("vpn_serveur_id"):
            VmProxmox(self.cfg, self._http).supprimer(vm_id)


TRAEFIK = "v3.8.0"  # 2026-11-23 ; une montée de version se fait en recréant le répartiteur


def _point_entree(protocole: str, port: int) -> str:
    return f"{'udp' if protocole == 'udp' else 'tcp'}-{port}"


# Les métriques de Traefik, lues sur place par l'agent QEMU : jamais ouvertes au réseau.
POINT_MESURES = "synelia-mesures"
_SEAUX = [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10]


def _traefik_statique(spec: Any) -> str:
    """Configuration statique : points d'entrée et fournisseur HTTP. Tout le reste (routeurs,
    services, membres, santé) vient du portail à chaque lecture."""
    import json

    points = {
        _point_entree(proto, port): {"address": f":{port}" + ("/udp" if proto == "udp" else "")}
        for proto, port in spec.ecouteurs
    }
    pris = {port for _, port in spec.ecouteurs}
    libre = next(p for p in range(8082, 8200) if p not in pris)
    points[POINT_MESURES] = {"address": f"127.0.0.1:{libre}"}
    conf: dict[str, Any] = {
        "entryPoints": points,
        "metrics": {"prometheus": {"entryPoint": POINT_MESURES, "buckets": _SEAUX}},
        "providers": {
            "http": {
                "endpoint": spec.url_config,
                "pollInterval": "5s",
                "headers": {"Authorization": f"Bearer {spec.jeton}"},
            }
        },
    }
    if any(proto == "https" for proto, _ in spec.ecouteurs):
        conf["certificatesResolvers"] = {
            "le": {"acme": {"storage": "/var/lib/traefik/acme.json", "tlsChallenge": {}}}
        }
    return json.dumps(conf)  # le YAML est un sur-ensemble du JSON : traefik.yml le lit


def _script_traefik(spec: Any) -> str:
    url = (
        f"https://github.com/traefik/traefik/releases/download/{TRAEFIK}/"
        f"traefik_{TRAEFIK}_linux_amd64.tar.gz"
    )
    return f"""set -eu
mkdir -p /etc/traefik /var/lib/traefik
if [ ! -x /usr/local/bin/traefik ]; then
  curl -fsSL {shq(url)} | tar -xz -C /usr/local/bin traefik
fi
cat >/etc/traefik/traefik.yml <<'SYNELIA'
{_traefik_statique(spec)}
SYNELIA
cat >/etc/systemd/system/traefik.service <<'SYNELIA'
[Unit]
Description=Traefik (configuré par Synelia Cloud)
After=network-online.target
Wants=network-online.target
[Service]
ExecStart=/usr/local/bin/traefik --configFile=/etc/traefik/traefik.yml
Restart=always
AmbientCapabilities=CAP_NET_BIND_SERVICE
[Install]
WantedBy=multi-user.target
SYNELIA
systemctl daemon-reload
systemctl enable traefik
systemctl restart traefik
"""


_DISQUES = tuple(f"scsi{i}" for i in range(1, 31))  # scsi0 : disque système


class VolumeProxmox(_Pve):
    """Volume en bloc = disque d'une VM. Proxmox n'a pas de volume sans propriétaire : il naît
    à l'attachement (`attente:<Go>` jusque-là), et détaché il reste disque inutilisé de la
    même VM (`unusedN`), rattachable à elle seule. Même interface que Cinder (`identifiants`
    ignorés) ; l'identifiant est le volid Proxmox (`stockage:vm-101-disk-1`).

    ponytail: pas de déplacement vers une autre VM (`move_disk target-vmid`) ni d'instantané
    de volume seul ; la sauvegarde de la VM les couvre."""

    def creer_volume(self, **kw: Any) -> dict[str, Any]:
        return {"id": f"attente:{kw.get('taille_go', 10)}", "statut": "available"}

    def _proprietaire(self, volid: str) -> str:
        m_ = re.search(r":(?:[^/]*/)?vm-(\d+)-disk-", volid)
        if not m_:
            raise erreurs.introuvable("Volume", volid)
        return f"{self.cfg.noeud}/{m_.group(1)}"  # `_api` la retrouve si elle est ailleurs

    def _emplacement(self, vm_id: str, volid: str) -> str | None:
        conf = self._api("GET", self._qemu(vm_id) + "/config") or {}
        return next((k for k, val in conf.items() if str(val).split(",")[0] == volid), None)

    def attacher(
        self, volume_id: str, vm_id: str, montage: str | None = None, identifiants: Any = None
    ) -> str:
        """Rend le volid : il n'existe qu'à partir d'ici pour un volume neuf."""
        conf = self._api("GET", self._qemu(vm_id) + "/config") or {}
        libre = next((d for d in _DISQUES if d not in conf), None)
        if libre is None:
            raise erreurs.conflit("Plus d'emplacement disque libre sur cette VM.", "disques_pleins")
        if volume_id.startswith("attente:"):
            valeur = f"{self.cfg.stockage}:{volume_id.partition(':')[2]}"
        else:
            if self._proprietaire(volume_id).partition("/")[2] != vm_id.partition("/")[2]:
                raise erreurs.non_porte(
                    "Sur ce socle, un volume ne se rattache qu'à la VM qui l'a créé.",
                    "volume_detache",
                )
            # Ne jamais `delete=unusedN` avant de rattacher : Proxmox détruit alors le disque et
            # ses données. Poser le volid sur `scsiN` suffit, l'entrée `unusedN` part seule.
            if (self._emplacement(vm_id, volume_id) or "").startswith("scsi"):
                return volume_id
            valeur = volume_id
        self._api("PUT", self._qemu(vm_id) + "/config", **{libre: valeur})
        apres = self._api("GET", self._qemu(vm_id) + "/config") or {}
        return str(apres.get(libre, valeur)).split(",")[0]

    def detacher(self, volume_id: str, vm_id: str, identifiants: Any = None) -> None:
        if emplacement := self._emplacement(vm_id, volume_id):
            # Un disque retiré de `scsiN` devient `unusedN` : les données restent.
            self._api("PUT", self._qemu(vm_id) + "/config", delete=emplacement)

    def statut_volume(self, volume_id: str, identifiants: Any = None) -> str:
        if volume_id.startswith("attente:"):
            return "available"
        e = self._emplacement(self._proprietaire(volume_id), volume_id)
        return "in-use" if e and not e.startswith("unused") else "available"

    def etendre(self, volume_id: str, taille_go: int, identifiants: Any = None) -> None:
        vm_id = self._proprietaire(volume_id)
        e = self._emplacement(vm_id, volume_id)
        if not e or e.startswith("unused"):
            raise erreurs.conflit("Attachez le volume pour l'étendre.", "volume_detache")
        self._tache("PUT", self._qemu(vm_id) + "/resize", disk=e, size=f"{taille_go}G")

    def supprimer(self, volume_id: str, identifiants: Any = None) -> None:
        if volume_id.startswith("attente:"):
            return
        vm_id = self._proprietaire(volume_id)
        try:
            e = self._emplacement(vm_id, volume_id)
        except erreurs.AppError as exc:
            if exc.statut == 404:
                return  # la VM et ses disques sont déjà partis
            raise
        if e:  # retirer `unusedN` de la configuration libère le disque
            self._api("PUT", self._qemu(vm_id) + "/config", delete=e)

    def creer_snapshot(self, *a: Any, **kw: Any) -> dict[str, Any]:
        raise erreurs.non_porte(
            "Pas d'instantané d'un volume seul sur ce socle : sauvegardez la VM.", "volume_detache"
        )


class HoteProxmox(_Pve):
    """VM clonée du gabarit Linux que le portail pilote par l'agent invité : l'hôte Docker
    d'un projet PaaS, ou le serveur d'un hébergement web. Le pare-feu de la VM refuse tout en
    entrée sauf ce qu'on y ouvre."""

    est_reel = True
    capacites: frozenset[str] = frozenset()

    def creer(
        self,
        nom: str,
        gabarit: Any,
        reseau_id: str | None,
        etiquettes: dict[str, str],
        source: str | None = None,
    ) -> dict[str, str]:
        """`source` : une VM en marche à copier, disque compris, au lieu du gabarit Linux."""
        vms = VmProxmox(self.cfg, self._http)
        vm = vms.creer(
            v.SpecVm(
                nom=nom,
                image_id=source.partition("/")[2] if source else self._modele_linux(),
                gabarit=gabarit,
                reseau_id=reseau_id,
                etiquettes=etiquettes,
            )
        )
        try:
            return {"hote_id": vm.id, "ip_privee": self._attendre_ip(vm.id)}
        except Exception:
            vms.supprimer(vm.id)
            raise

    def ouvrir(self, hote_id: str, source: str, port: int) -> None:
        self._api(
            "POST",
            self._qemu(hote_id) + "/firewall/rules",
            type="in",
            action="ACCEPT",
            proto="tcp",
            dport=str(port),
            source=source,
            enable=1,
            comment="synelia:hote",
        )

    def redimensionner(self, hote_id: str, gabarit: Any) -> None:
        VmProxmox(self.cfg, self._http).redimensionner(hote_id, gabarit)

    def mesurer(self, hote_id: str) -> dict[str, float] | None:
        s = self._api("GET", self._qemu(hote_id) + "/status/current") or {}
        if s.get("status") != "running" or not s.get("maxmem"):
            return None
        ram = float(s.get("mem") or 0) / float(s["maxmem"]) * 100
        try:
            # `mem` compte le cache disque de Linux comme occupé : ~90 % en permanence sur un hôte
            # Docker. Seul le noyau de la VM sait ce qui reste disponible.
            lu = dict(re.findall(r"(\w+):\s+(\d+)", self.lire_fichier(hote_id, "/proc/meminfo")))
            ram = (1 - int(lu["MemAvailable"]) / int(lu["MemTotal"])) * 100
        except (erreurs.AppError, KeyError):
            pass  # agent muet : la mesure de l'hyperviseur vaut mieux que rien
        return {"cpu": float(s.get("cpu") or 0) * 100, "ram": ram}

    def supprimer(self, hote_id: str) -> None:
        VmProxmox(self.cfg, self._http).supprimer(hote_id)


class LbProxmox(_Pve):
    """Répartiteur Traefik : une VM clonée, configurée par l'agent QEMU, qui lit ses routeurs
    et ses membres sur le portail (fournisseur HTTP). Une seule VM : sur une grappe, elle
    redémarre sur un autre nœud si le sien tombe, avec une coupure de quelques minutes."""

    est_reel = True
    capacites = frozenset({LB})

    def creer(self, spec: Any) -> dict[str, str]:
        vms = VmProxmox(self.cfg, self._http)
        if spec.adresse and not self.cfg.pont_public:
            raise erreurs.non_porte("Ce socle Proxmox n'a pas de pont public déclaré.", LB)
        vm = vms.creer(
            v.SpecVm(
                nom=f"lb-{spec.nom}",
                image_id=self._modele_linux(),
                gabarit=_GABARIT_VPN,
                reseau_id=spec.reseau_id,
                cles_ssh_publiques=spec.cles_ssh_publiques,
                etiquettes=spec.etiquettes,
            )
        )
        try:
            prive = self._attendre_ip(vm.id)
            self.executer(vm.id, _script_traefik(spec))
            self._ouvrir_ecouteurs(vm.id, spec)
            if spec.adresse:
                ReseauProxmox(self.cfg, self._http).associer_ip(spec.adresse, vm.id)
        except Exception:
            try:
                vms.supprimer(vm.id)
            except Exception:  # noqa: BLE001, S110 — best effort, l'erreur d'origine prime
                pass
            raise
        vip = spec.adresse.partition("/")[0] if spec.adresse else prive
        return {"lb_vm_id": vm.id, "vip": vip, "lb_ip_privee": prive}

    def ecouteurs(self, secrets: dict[str, str], spec: Any) -> None:
        """Les points d'entrée sont statiques chez Traefik : on réécrit et on redémarre."""
        vm_id = secrets["lb_vm_id"]
        self.executer(vm_id, _script_traefik(spec))
        regles = self._api("GET", self._qemu(vm_id) + "/firewall/rules") or []
        for r in sorted(regles, key=lambda r: -int(r["pos"])):
            if r.get("comment") == "synelia:lb":
                self._api("DELETE", self._qemu(vm_id) + f"/firewall/rules/{r['pos']}")
        self._ouvrir_ecouteurs(vm_id, spec)

    def _ouvrir_ecouteurs(self, vm_id: str, spec: Any) -> None:
        for proto, port in spec.ecouteurs:
            self._api(
                "POST",
                self._qemu(vm_id) + "/firewall/rules",
                type="in",
                action="ACCEPT",
                proto="udp" if proto == "udp" else "tcp",
                dport=str(port),
                source=None if spec.adresse else spec.cidr,
                enable=1,
                comment="synelia:lb",
            )

    def ouvrir_membre(self, vm_id: str, source: str, port: int, proto: str = "tcp") -> None:
        """Le pare-feu d'une VM refuse tout en entrée : le répartiteur doit y être admis.
        ponytail: la règle reste quand la cible quitte le pool ; elle n'admet que le
        répartiteur, la retirer quand une cible changera souvent de pool."""
        self._api(
            "POST",
            self._qemu(vm_id) + "/firewall/rules",
            type="in",
            action="ACCEPT",
            proto="udp" if proto == "udp" else "tcp",
            dport=str(port),
            source=source,
            enable=1,
            comment="synelia:lb-membre",
        )

    def supprimer(self, secrets: dict[str, str]) -> None:
        if vm_id := secrets.get("lb_vm_id"):
            VmProxmox(self.cfg, self._http).supprimer(vm_id)
