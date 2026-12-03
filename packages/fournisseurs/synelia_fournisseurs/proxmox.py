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

import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx
from synelia_kernel import erreurs
from synelia_kernel.ids import nouvel_id

from synelia_fournisseurs import vm as v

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
    disque: str = "scsi0"
    pool: str | None = None  # pool Proxmox de l'Espace : la frontière de tenance (ACL)
    gabarits: tuple[v.Gabarit, ...] = field(default_factory=tuple)


class VmProxmox:
    type = "proxmox"
    est_reel = True
    capacites = frozenset({v.INSTANTANE, v.REDIMENSIONNER})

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

    def restaurer(self, vm_id: str, instantane_id: str) -> None:
        self._attendre(self._api("POST", self._qemu(vm_id) + f"/snapshot/{instantane_id}/rollback"))

    def instantane_utilisable(self, vm_id: str, instantane_id: str) -> bool:
        try:
            snaps = self._api("GET", self._qemu(vm_id) + "/snapshot") or []
        except erreurs.AppError as exc:
            if exc.statut == 404:
                return False
            raise
        return any(s.get("name") == instantane_id for s in snaps)

    def supprimer_instantane(self, vm_id: str, instantane_id: str) -> None:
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


def _json(r: httpx.Response) -> bool:
    return "json" in r.headers.get("content-type", "")


def _nom_dns(nom: str) -> str:
    """Proxmox n'accepte qu'un nom DNS valide pour une VM ou un instantané."""
    return re.sub(r"[^a-z0-9-]+", "-", nom.lower()).strip("-")[:60] or "vm"
