#!/usr/bin/env bash
# Sur `ctrl` : ce qu'un essai a laissé dans cet OpenStack, tous projets confondus.
#   ./restes.sh photo   avant l'essai
#   ./restes.sh         après : liste ce qui n'y était pas, code de retour 1 s'il en reste
set -euo pipefail
set +u; . /opt/stack/devstack/openrc admin admin >/dev/null 2>&1; set -u
photo=/root/restes.photo
d=$(mktemp -d)
lister() { # nom, puis la commande ; un service absent (Octavia, Designate) ne liste rien
  local nom=$1; shift
  { openstack "$@" -f value 2>/dev/null || true; } | sed "s/^/$nom /" > "$d/$nom" &
}
lister machine server list --all-projects -c ID -c Name -c Status
lister volume volume list --all-projects -c ID -c Name -c Status
lister instantane volume snapshot list --all-projects -c ID -c Name
lister copie volume backup list --all-projects -c ID -c Name
lister ip floating ip list -c ID -c "Floating IP Address"
lister reseau network list -c ID -c Name
lister routeur router list -c ID -c Name
lister port port list -c ID -c Name -c Status
lister groupe security group list -c ID -c Name -c Project
lister image image list -c ID -c Name
lister repartiteur loadbalancer list -c id -c name
lister zone zone list --all-projects -c id -c name
lister domaine domain list -c ID -c Name
lister projet project list -c ID -c Name
lister compte user list -c ID -c Name
wait
if [ "${1:-}" = photo ]; then cat "$d"/* | sort > "$photo"; wc -l < "$photo"; exit; fi
reste=$(cat "$d"/* | sort | awk 'NR==FNR {vu[$1" "$2]; next} !(($1" "$2) in vu)' "$photo" -)
[ -z "$reste" ] && { echo "Rien ne reste."; exit; }
echo "$reste"; exit 1
