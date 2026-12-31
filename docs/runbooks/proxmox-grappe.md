# Proxmox VE sur trois nœuds

Monter une grappe Proxmox VE 9.3 et la déclarer au portail comme un seul socle.

État : joué le 31 décembre 2026 sur trois Proxmox 9.3.1 en ZFS, dans un labo
(`tools/lab/proxmox/grappe.sh`). Petites machines, noyau de l'hébergeur, une dizaine de VM : les
fonctions sont prouvées, pas les performances ni la tenue dans la durée.

| Essai | Relevé au labo |
|---|---|
| Réseau d'un Espace sur trois nœuds, sortie Internet, isolation entre deux Espaces | oui |
| Migration à chaud | oui, sans redémarrer, réseau conservé |
| Nœud redémarré | les VM allumées se rallument, celles éteintes au portail le restent |
| Nœud coupé net | les VM repartent ailleurs en deux minutes et demie, même adresse ; perdu : ce qui suit la dernière copie (36 s lors d'un essai, 5 min au plus prévues). Le portail prévient. Au retour du nœud, les copies vers lui reprennent seules |
| Instantané, puis retour en arrière, puis reprise des copies | oui, le plus récent seulement |
| Sauvegarde, puis démarrage de cette sauvegarde | oui |
| Copies entre nœuds | la première de chaque VM : une à trois minutes par nœud ; les suivantes : deux secondes |

## Ce que fait le portail

| Sujet | Nœud seul | Grappe |
|---|---|---|
| Reconnue à | zone SDN `synelia` de type `simple` | zone SDN `synelia` de type `evpn` |
| Réseau d'un Espace | un VNet dans la zone `synelia` | sa propre zone EVPN, copiée de `synelia` : même réseau sur les trois nœuds, table de routage à part |
| Adresse d'une VM | DHCP | fixe, choisie par le portail ; EVPN n'a pas de DHCP. La VM la porte en étiquette (`ip-10.20.0.7`) |
| Nœud d'une VM | celui de la connexion | celui qui a promis le moins de mémoire ; les nœuds d'un même cluster Kubernetes sont répartis |
| Nœud qui tombe | tout s'arrête | les VM repartent ailleurs si le stockage le permet |
| Migration à chaud | refusée (`422`) | oui |

Pourquoi EVPN et non VXLAN : une zone VXLAN n'a ni passerelle ni sortie vers Internet. Il faudrait
une VM routeur par Espace, donc un point de panne chacune.

Un groupe de nœuds dont la zone `synelia` est restée `simple` marche encore, mais tout reste sur le
nœud de la connexion. Le test de connexion le dit.

**Passer d'un nœud seul à une grappe ne se fait pas en changeant le type de la zone** : ses Espaces
y ont leurs réseaux. Monter la grappe à part, la déclarer comme un nouveau socle.

## 1. Avant de commencer

- Trois serveurs au même Proxmox, à la même heure (NTP), qui se résolvent par leur nom.
- Les mêmes noms partout : ponts (`vmbr0`, `vmbr1`), stockages. Le portail suppose que ce qui existe
  sur un nœud existe sur les autres.
- Des liens séparés : corosync (la grappe perd ses nœuds si ce lien sature), stockage, réseau des
  VM, administration.
- **Garder la place d'un nœud.** Quand un nœud tombe, les deux autres portent tout : ne pas vendre
  plus des deux tiers de la mémoire. Le portail affiche la capacité totale, il ne retire pas ce tiers.

## 2. La grappe

Sur le premier nœud, puis sur chacun des autres (vides : un nœud qui a des VM est refusé) :

    pvecm create synelia --link0 <IP corosync>
    pvecm add <IP du premier> --link0 <IP corosync du nœud>
    pvecm status        # Quorate: Yes, trois votes

Avec trois nœuds, un seul peut manquer. À deux de moins, plus rien ne s'écrit.

## 3. Le réseau

Sur chaque nœud :

    apt install frr frr-pythontools && systemctl enable --now frr
    cat >/etc/sysctl.d/90-synelia-grappe.conf <<S
    net.ipv4.ip_forward = 1
    net.ipv4.conf.all.rp_filter = 0
    net.ipv4.conf.default.rp_filter = 0
    S
    sysctl --system

`rp_filter` à zéro : avec plusieurs nœuds de sortie, une réponse peut revenir par un autre nœud que
l'aller, et le noyau la jetterait.

Une fois, sur n'importe quel nœud :

    pvesh create /cluster/sdn/controllers --controller evpn --type evpn --asn 65000 \
      --peers <IP1>,<IP2>,<IP3>
    pvesh create /cluster/sdn/zones --zone synelia --type evpn --controller evpn \
      --vrf-vxlan 10000 --exitnodes <nœud1>,<nœud2>,<nœud3> --ipam pve --mtu <voir ci-dessous>
    pvesh set /cluster/sdn
    pvesh set /cluster/firewall/options --enable 1

La zone `synelia` ne reçoit aucun réseau : c'est le modèle que le portail copie pour chaque Espace,
avec un numéro VXLAN au-dessus du sien. Les trois nœuds sont des sorties ; chaque Espace en emploie
une, et passe à une autre si elle tombe.

- **Taille des paquets.** L'encapsulation prend 50 octets. Le mieux : régler les cartes et le
  commutateur qui relient les nœuds à 9000 (1550 au moins) et la zone à `--mtu 1500`. Sinon, zone à
  `--mtu 1450` : les VM le savent, mais Docker et certaines appliances supposent 1500 et perdent
  alors leurs gros paquets.
- **DNS.** Une VM reçoit les serveurs DNS de son nœud (`/etc/resolv.conf`) : ils doivent être
  joignables depuis les réseaux des Espaces.
- **Plages.** Deux réseaux d'un même socle ne peuvent pas se recouvrir, même entre clients : le
  portail refuse le second (`422`) et propose une plage libre.
- **Administration.** Une VM sort par son nœud de sortie, avec l'adresse de celui-ci. Le pare-feu
  amont doit donc empêcher ces adresses d'atteindre l'administration de Proxmox (8006, 22), le
  stockage et corosync. Vérifier depuis une VM de test avant d'ouvrir aux clients.
- **Adresses publiques.** `vmbr1` porte la même plage sur les trois nœuds, reliée au même réseau : une
  VM garde son adresse quand elle change de nœud.

## 4. Le stockage : ZFS répliqué

Chaque nœud a ses disques, en miroirs ZFS. Proxmox recopie chaque VM sur les deux autres nœuds toutes
les 5 minutes ; quand un nœud tombe, elle repart de sa dernière copie.

**Ce qui se perd** : les dernières minutes d'écritures, 5 au plus si les copies vont bien. Une base qui
ne peut rien perdre se protège au-dessus : réplique PostgreSQL ou MySQL sur une autre VM.

Sur **chaque** nœud, la même réserve au même nom (les disques par leur identifiant, pas `/dev/sdX`) :

    zpool create -o ashift=12 -O compression=lz4 -O atime=off vmdata \
      mirror /dev/disk/by-id/<A> /dev/disk/by-id/<B> \
      mirror /dev/disk/by-id/<C> /dev/disk/by-id/<D>

Puis une seule fois :

    pvesm add zfspool vmdata --pool vmdata --content images,rootdir --sparse 1

- **Disques** : SSD d'entreprise à protection contre la coupure. Pas de RAID matériel dessous. Des
  miroirs, pas de RAIDZ : il est lent pour des VM et prend plus de place qu'annoncé.
- **Mémoire** : ZFS en garde pour son cache. Borner, par exemple à 16 Gio :
  `echo "options zfs zfs_arc_max=17179869184" >/etc/modprobe.d/zfs.conf && update-initramfs -u`,
  puis redémarrer. Compter cette part en moins pour les VM.
- **Place** : chaque disque compte trois fois, et les copies ont besoin d'air. Le portail affiche le
  tiers du total ; s'arrêter à 80 % de chaque réserve.
- **Réseau** : les copies passent par le réseau de la grappe. Leur donner un lien à elles :
  `migration: secure,network=<plage>` dans `/etc/pve/datacenter.cfg` ; la réplication suit ce réglage.

Le portail lit le type de stockage dans Proxmox, sans réglage. À la création d'une VM il pose les deux
copies et la haute disponibilité ; à la suppression il les retire. **Ne pas les poser à la main.**

**Surveiller les copies.** Une copie qui échoue ne se voit pas : la VM marche, mais repartirait de
données anciennes. Toutes les 5 minutes, le portail relève les trois nœuds et envoie un courriel aux
super administrateurs et opérateurs quand un nœud ne répond plus, quand une copie échoue deux fois de
suite ou a plus de 15 minutes de retard, ou quand le socle ne se joint plus ; puis un autre au retour à
la normale. Les alertes ouvertes sont dans `GET /admin/sante`. Sur un nœud : `pvesr status`.

**Limites de ZFS**

- Une VM créée depuis moins de quelques minutes n'a pas sa première copie : elle ne repartirait pas.
- Une migration demandée pendant une copie échoue chez Proxmox ; le portail la redemande jusqu'à ce que
  la copie finisse. Celle d'une VM toute neuve peut donc durer quelques minutes.
- Seul l'instantané le plus récent se restaure ; le portail refuse les autres (`409`).
- Un exercice de reprise demande un stockage de sauvegarde (`422` sans lui).

**Sauvegardes** : un stockage partagé, hors des trois nœuds (Proxmox Backup Server). Les copies entre
nœuds n'en tiennent pas lieu : une suppression s'y recopie. Le test de connexion signale un stockage
de sauvegarde local.

**Autres stockages.** Le pilote sait aussi un stockage partagé (Ceph : reprise sans perte) et un disque
local LVM (aucune reprise : la VM attend son nœud). Ni l'un ni l'autre n'est le chemin retenu ici.

## 5. Les droits et les gabarits

    GRAPPE=1 tools/lab/proxmox/role.sh

ajoute au rôle du portail `VM.Migrate`, `VM.Replicate` et `Sys.Console`. Ce dernier est large : c'est
sous lui que Proxmox range la haute disponibilité. Le jeton du portail vaut donc un accès
d'administration ; le garder comme tel.

Le gabarit Linux se crée une fois, puis se copie sur chaque autre nœud :

    CPU=x86-64-v3 STOCKAGE=<stockage> tools/lab/proxmox/gabarit.sh 9000 <URL de l'image>
    tools/lab/proxmox/copier-gabarit.sh 9000 <nœud2>
    tools/lab/proxmox/copier-gabarit.sh 9000 <nœud3>

Les copies portent l'étiquette `copie-de-9000` ; le portail n'affiche que l'original. Sans copie, les
créations marchent, plus lentes (au labo : 2 min 40 au lieu de 30 s), mais **s'arrêtent si le nœud du gabarit tombe**.
`CPU=x86-64-v3` : avec le type `host`, une VM ne migre à chaud qu'entre processeurs identiques.

## 6. La déclarer au portail

Un seul backend de type Proxmox pour les trois nœuds :

- **Adresse** : les trois, séparées par des virgules
  (`https://pve1:8006,https://pve2:8006,https://pve3:8006`). Le portail passe à la suivante si
  l'une ne répond plus. Chaque certificat doit être valable, ou la vérification désactivée.
- **Nœud** : n'importe lequel ; il ne sert plus qu'à un nœud seul.
- **Stockage, stockage de sauvegarde, pont public** : les noms communs aux trois.

Tester la connexion : le message donne les nœuds en ligne et ce qui manque pour tenir une panne ; la
capacité devient celle des trois nœuds.

Déclarer ensuite une plage d'adresses publiques, puis lancer l'**essai de mise en service** :
il crée de vraies ressources sur le socle, vérifie que chaque nœud a son gabarit, que les machines de
deux nœuds se parlent, que les copies partent et qu'une machine se déplace allumée, puis supprime tout.
Les clients ne voient le socle qu'une fois l'essai passé (détail : `lab-openstack.md`, « Déclarer »).

## 7. Quand un nœud tombe

1. Pendant deux à trois minutes, Proxmox attend d'être sûr. Le portail répond que ces machines sont
   injoignables ; il ne les croit jamais supprimées.
2. Les VM redémarrent sur les deux autres nœuds, avec les mêmes adresses, depuis leur dernière copie. Kubernetes à
   trois serveurs continue ; son troisième serveur attend le retour du nœud, pour ne pas en mettre
   deux au même endroit.
3. Les créations continuent sur les deux nœuds restants.
4. Au retour du nœud, les VM ne reviennent pas seules. Répartir par la migration du portail.
5. L'ancien nœud garde un petit disque `vm-<n>-cloudinit` de chaque VM partie. Le portail évite ce
   numéro pour ses créations. Pour l'effacer, une fois sûr que la VM n'est plus sur ce nœud :
   `pvesm free vmdata:vm-<n>-cloudinit` sur lui.

Quand un nœud redémarre, une VM allumée ou créée par le portail se rallume ; éteinte au portail, elle
reste éteinte. C'est vrai aussi d'un nœud seul. Deux limites :

- Une VM éteinte depuis son propre système se rallume avec son nœud. L'éteindre au portail.
- Une VM créée avant cette version n'a pas le réglage. L'arrêter puis la démarrer au portail, ou, sur
  son nœud : `qm set <vmid> --onboot 1`.

Vider un nœud pour une maintenance : `ha-manager crm-command node-maintenance enable <nœud>`. Ses VM
partent, et le portail n'y pose plus rien.

**À savoir** : une VM protégée qu'on éteint *de l'intérieur* (`poweroff`) est rallumée par Proxmox.
Pour l'arrêter, passer par le portail.

## 8. Limites

- La passerelle VPN et le répartiteur d'un Espace restent une VM chacun : ils repartent ailleurs,
  avec une coupure de quelques minutes.
- Deux créations simultanées peuvent choisir le même nœud.
- Un orphelin laissé par une opération interrompue sur un nœud éteint n'est pas nettoyé tout seul.
