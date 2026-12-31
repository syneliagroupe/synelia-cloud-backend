#!/usr/bin/env bash
# Ce qu'une grappe porte, une ligne par objet : relevé avant les essais et comparé après.
#   ./restes.sh avant     garde le relevé dans /root/avant.txt
#   ./restes.sh           dit ce qui est resté (sort en erreur) ; à jouer sur le premier nœud
set -euo pipefail
lire() { pvesh get "$1" --output-format json; }
releve() {
  lire /cluster/resources | jq -r '.[] | select(.type=="qemu" or .type=="pool") |
    if .type=="qemu" then "vm \(.vmid) \(.name)" else "pool \(.pool)" end'
  lire /access/groups | jq -r '.[] | "groupe \(.groupid)"'
  lire /access/acl | jq -r '.[] | "droit \(.path) \(.ugid) \(.roleid)"'
  lire /cluster/sdn/zones | jq -r '.[] | "zone \(.zone)"'
  lire /cluster/sdn/vnets | jq -r '.[] | "vnet \(.vnet) \(.zone)"'
  lire /cluster/firewall/groups | jq -r '.[] | "pare-feu \(.group)"'
  lire /cluster/ha/resources | jq -r '.[] | "ha \(.sid)"'
  lire /cluster/ha/rules 2>/dev/null | jq -r '.[] | "règle ha \(.rule)"' || true
  lire /cluster/replication | jq -r '.[] | "copie \(.id)"'
  for n in $(ls /etc/pve/nodes); do
    ssh -o BatchMode=yes "root@$n" 'zfs list -H -t all -o name -r vmdata' |
      sed -E "s/@__replicate_.*/@copie/; s/^/zfs $n /" | sort -u
    ssh -o BatchMode=yes "root@$n" 'ls /etc/pve/firewall 2>/dev/null; ls /sys/class/net |
      grep -E "^(tap|fwbr|vrf_|e[0-9a-f]{7}$)"' | sed "s/^/fichier ou lien $n /" || true
  done
  for s in $(pvesm status --content backup | awk 'NR>1{print $1}'); do
    pvesm list "$s" --content backup | awk 'NR>1{print "archive "$1}'
  done
}
if [ "${1:-}" = avant ]; then releve | sort >/root/avant.txt; wc -l /root/avant.txt; exit; fi
restes=$(comm -13 /root/avant.txt <(releve | sort))
[ -z "$restes" ] && { echo "rien n'est resté"; exit; }
echo "$restes"; exit 1
