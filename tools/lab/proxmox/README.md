# Labo Proxmox VE jetable

Un vrai Proxmox VE 9 dans une VM iximiuz Labs, pour essayer les pilotes de
`packages/fournisseurs/synelia_fournisseurs/proxmox.py` et le portail contre la vraie API.

| Fichier | Rôle |
|---|---|
| `installer.sh` | Proxmox VE sur une Debian 13 vierge (~2 min) |
| `configurer.sh` | stockage LVM-thin, ponts, zone SDN `synelia`, rôle, jeton, gabarit (~2 min) ; écrit `/root/synelia-lab.env` |
| `role.sh` | le rôle `SyneliaPortail` : aussi celui à poser sur un socle client |
| `gabarit.sh` | gabarit Debian 13 cloud-init avec `qemu-guest-agent` |
| `copier-gabarit.sh` | copie un gabarit sur un autre nœud : aussi pour une vraie grappe |
| `grappe.sh` | trois nœuds : grappe, zone EVPN, stockage partagé, puis l'essai (`grappe.py`) ; voir plus bas |
| `essai.sh` | `test_lab_proxmox.py` contre ce Proxmox (~10 min) ; accepte les arguments de pytest |
| `portail.sh` | l'application, socle Proxmox réel et OpenStack simulé ; `portail.sh api` la laisse sur :4000 |
| `web.sh` | hébergement web, bases, SFTP, Drive et projets Docker : `web.sh prepare` puis `web.sh <étapes>` (fonctions de `web.py`), `web.sh relancer` après une correction |
| `portail.sh socle` | l'essai de mise en service d'un socle neuf, étape par étape ; il ne laisse rien |
| `portail.sh k8s [ha\|modules]` | un cluster Kubernetes par l'API (pools, modules, montée de version), vérifié avec le kubeconfig du client |
| `portail.sh bases postgresql 16 17` (ou `mysql`, `mariadb`, `mongodb`, `redis`) | une base managée, de la création à la montée de version, vérifiée dans le moteur |
| `portail.sh reseau` | adresses publiques, load balancer, accès VPN et tunnel IPsec, vérifiés par du vrai trafic |
| `portail.sh reprise` | sauvegarde lancée par l'horloge, exercices de reprise réussi et raté, restauration d'une machine, expiration des copies |

## Démarrer

Avec le connecteur labctl : `start_play` sur le playground privé noté dans la mémoire du projet
(ou `flexbox`, une machine nommée `pve`, `nestedVirt: true`, noyau `6.18`, disques
`debian-stable` 30 Gio et un second vierge de 60 Gio, 4 vCPU, 10 Gio), puis en root :

    git clone -b <branche> https://github.com/syneliagroupe/synelia-cloud-backend.git
    cd synelia-cloud-backend/tools/lab/proxmox && ./installer.sh && ./configurer.sh
    ./essai.sh && ./portail.sh

Tout ce qui dépasse 45 s se lance détaché : `setsid nohup … > journal 2>&1 < /dev/null &`.

## Trois nœuds

Un play `flexbox` de trois machines `pve1`, `pve2`, `pve3`, `nestedVirt`, 3 vCPU et 5 Gio chacune
(iximiuz borne un play à 10 vCPU et 16 Gio en tout), un disque système de 30 Gio et un disque vide
de 45 Gio (`/dev/vdb`, la réserve ZFS). Noyau `6.18-dev` : il porte de quoi compiler les modules
qui lui manquent. `./installer.sh` sur les trois, puis, sur `pve1` :

    ./modules.sh                     # VRF, softdog et ZFS pour ce noyau (~3 min)
    ./grappe.sh monter pve2 pve3     # grappe, EVPN, ZFS, sauvegardes, gabarit et sa copie (~3 min)
    ./grappe.sh essai                # réseau entre nœuds, isolation, internet
    ./grappe.sh disque               # migration à chaud, instantanés, copies, sauvegarde
    ./grappe.sh relance              # redémarre un nœud deux fois : VM allumées, puis éteintes
    ./grappe.sh panne                # éteint le nœud d'une VM et la regarde repartir ailleurs

Les disques des VM vivent sur ZFS, copiés entre nœuds. `pve1` porte en plus le partage NFS des
sauvegardes : ne pas l'éteindre.

## Limites

- **2 heures par labo**, non prolongeables : iximiuz borne la virtualisation imbriquée. Rien ne
  survit, on en relance un. N'y mettre aucun secret.
- 4 vCPU et 10 Gio : deux ou trois petites VM à la fois, un nœud k3s et un worker au plus.
- Un seul nœud avec `configurer.sh` ; `grappe.sh` en demande trois, sur ZFS. Pas de Ceph.
- `vmbr1` imite le lien public avec 203.0.113.0/24, joignable depuis l'hôte seulement : pas
  d'entrée depuis Internet, donc pas de certificat ACME ni de client VPN extérieur.
- Noyau de l'hébergeur, pas celui de Proxmox ; pas de PBS (les archives vont sur `local`).
