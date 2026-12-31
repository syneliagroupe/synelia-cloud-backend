#!/usr/bin/env bash
# Prépare un Proxmox VE neuf pour le pilote (étape 2 sur 2) : stockage, réseau, zone SDN,
# rôle, jeton d'API, gabarit Linux. Rejouable ; le jeton est renouvelé à chaque passage.
# Écrit /root/synelia-lab.env (droits 600) : la connexion que le portail attend.
# Usage : DISQUE=/dev/vdb ./configurer.sh  (root)
set -euo pipefail
DISQUE=${DISQUE:-/dev/vdb}
VMID=${VMID:-9000}
IMAGE=${IMAGE:-https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2}
NOM=$(hostname -s)
IP=$(getent ahostsv4 "$NOM" | awk '{print $1; exit}')
ICI=$(cd "$(dirname "$0")" && pwd)

modprobe -a dm_thin_pool vhost_net tun 2>/dev/null || true
cat >/etc/sysctl.d/90-synelia-lab.conf <<'S'
net.ipv4.ip_forward = 1
S
sysctl -q --system
ifreload -a || true

# ── stockage : LVM-thin comme sur un Proxmox installé par l'ISO, archives sur `local`
if ! vgs pve >/dev/null 2>&1; then
  wipefs -aq "$DISQUE"
  vgcreate -y pve "$DISQUE"
  lvcreate -y -l 95%FREE --thinpool data pve
fi
pvesm status --storage local-lvm >/dev/null 2>&1 ||
  pvesm add lvmthin local-lvm --vgname pve --thinpool data --content images,rootdir
pvesm set local --content iso,vztmpl,backup,import

# ── pare-feu : actif au centre de données (sans quoi celui des VM ne l'est pas), hôte ouvert
pvesh set /cluster/firewall/options --enable 1 --policy_in ACCEPT

# ── SDN : zone simple, SNAT, DHCP par dnsmasq
pvesh get /cluster/sdn/zones/synelia >/dev/null 2>&1 ||
  pvesh create /cluster/sdn/zones --zone synelia --type simple --ipam pve --dhcp dnsmasq
pvesh set /cluster/sdn

# ── rôle du portail : le strict nécessaire au pilote, pas root
"$ICI/role.sh"
pveum user add synelia@pve --comment 'Portail Synelia Cloud' 2>/dev/null || true
pveum acl modify / --users synelia@pve --roles SyneliaPortail
pveum user token remove synelia@pve portail >/dev/null 2>&1 || true
SECRET=$(pveum user token add synelia@pve portail --privsep 0 --output-format json |
  perl -MJSON -0ne 'print decode_json($_)->{value}')

# ── gabarit Linux : image cloud Debian + qemu-guest-agent (absent de l'image d'origine)
if ! qm config "$VMID" >/dev/null 2>&1; then
  "$ICI/gabarit.sh" "$VMID" "$IMAGE"
fi

umask 077
cat >/root/synelia-lab.env <<S
PVE_URL=https://$IP:8006/api2/json
PVE_JETON_ID=synelia@pve!portail
PVE_JETON_SECRET=$SECRET
PVE_NOEUD=$NOM
PVE_STOCKAGE=local-lvm
PVE_STOCKAGE_SAUVEGARDE=local
PVE_PONT=vmbr0
PVE_PONT_PUBLIC=vmbr1
PVE_MODELE_LINUX=$VMID
S
echo "Prêt : $(pveversion)"
