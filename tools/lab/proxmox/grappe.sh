#!/usr/bin/env bash
# Labo à trois nœuds, après `installer.sh` sur chacun. À jouer en root sur le premier.
#   ./grappe.sh monter pve2 pve3    grappe, zone EVPN, partage, rôle, jeton, gabarit
#   ./grappe.sh essai | relance | panne   les pilotes contre cette grappe (grappe.py)
# Pour une vraie grappe : docs/runbooks/proxmox-grappe.md.
set -euo pipefail
ICI=$(cd "$(dirname "$0")" && pwd)
ip_de() { getent ahostsv4 "$1" | awk '$1 !~ /^127/ {print $1; exit}'; }

if [ "${1:-}" != monter ]; then
  export PATH="$HOME/.local/bin:$PATH"
  command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
  set -a; . /root/synelia-lab.env; set +a
  cd "$ICI/../../.."
  exec uv run python -u tools/lab/proxmox/grappe.py "$@"
fi
shift
MOI=$(hostname -s) IP=$(ip_de "$(hostname -s)")
NOEUDS=$MOI PAIRS=$IP

[ -e /etc/pve/corosync.conf ] || pvecm create labo --link0 "$IP"
for n in "$@"; do
  a=$(ip_de "$n")
  NOEUDS=$NOEUDS,$n PAIRS=$PAIRS,$a
  if [ ! -d "/etc/pve/nodes/$n" ]; then
    ssh -o StrictHostKeyChecking=accept-new "root@$n" "pvecm add $IP --link0 $a --use_ssh"
    sleep 5
  fi
done
pvecm status | grep -q 'Quorate: *Yes'

# Relayer, et accepter un retour par un autre nœud que l'aller.
for n in "$MOI" "$@"; do
  ssh -o StrictHostKeyChecking=accept-new "root@$n" 'cat >/etc/sysctl.d/90-synelia-grappe.conf <<S
net.ipv4.ip_forward = 1
net.ipv4.conf.all.rp_filter = 0
net.ipv4.conf.default.rp_filter = 0
S
sysctl -q --system; ifreload -a || true; systemctl enable --now frr; apt-get install -qy nfs-common >/dev/null'
done

# ── stockage : un partage NFS sur ce nœud, que Proxmox dit « shared » comme il le dit de Ceph
DEBIAN_FRONTEND=noninteractive apt-get install -qy nfs-kernel-server >/dev/null
mkdir -p /srv/partage
echo '/srv/partage *(rw,sync,no_subtree_check,no_root_squash)' >/etc/exports.d/synelia.exports
systemctl restart nfs-server
exportfs -ra
pvesm status --storage partage >/dev/null 2>&1 ||
  pvesm add nfs partage --server "$IP" --export /srv/partage --content images,backup,import

pvesh set /cluster/firewall/options --enable 1 --policy_in ACCEPT
pvesh get /cluster/sdn/controllers/evpn >/dev/null 2>&1 ||
  pvesh create /cluster/sdn/controllers --controller evpn --type evpn --asn 65000 --peers "$PAIRS"
pvesh get /cluster/sdn/zones/synelia >/dev/null 2>&1 ||
  pvesh create /cluster/sdn/zones --zone synelia --type evpn --controller evpn \
    --vrf-vxlan 10000 --exitnodes "$NOEUDS" --ipam pve --mtu 1450
pvesh set /cluster/sdn

GRAPPE=1 "$ICI/role.sh"
pveum user add synelia@pve --comment 'Portail Synelia Cloud' 2>/dev/null || true
pveum acl modify / --users synelia@pve --roles SyneliaPortail
pveum user token remove synelia@pve portail >/dev/null 2>&1 || true
SECRET=$(pveum user token add synelia@pve portail --privsep 0 --output-format json |
  perl -MJSON -0ne 'print decode_json($_)->{value}')

# Une copie sur le deuxième nœud, aucune sur le troisième : les deux chemins du pilote sont joués.
if ! qm config 9000 >/dev/null 2>&1; then
  STOCKAGE=partage FORMAT=qcow2 "$ICI/gabarit.sh" 9000 \
    "${IMAGE:-https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2}"
  "$ICI/copier-gabarit.sh" 9000 "$1"
fi

umask 077
cat >/root/synelia-lab.env <<S
PVE_URL=$(for a in ${PAIRS//,/ }; do printf 'https://%s:8006,' "$a"; done | sed 's/,$//')
PVE_JETON_ID=synelia@pve!portail
PVE_JETON_SECRET=$SECRET
PVE_NOEUD=$MOI
PVE_STOCKAGE=partage
PVE_STOCKAGE_SAUVEGARDE=partage
PVE_PONT=vmbr0
PVE_PONT_PUBLIC=vmbr1
PVE_MODELE_LINUX=9000
S
echo "Grappe prête : $NOEUDS"
