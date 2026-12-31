#!/usr/bin/env bash
# De trois Debian vierges à un portail prêt à déclarer la grappe, d'un trait (~20 min).
# À jouer en root sur le premier, détaché, avec les noms des deux autres :
#   nohup ./neuf.sh pve2 pve3 >/root/neuf.log 2>&1 &
set -euo pipefail
ICI=$(cd "$(dirname "$0")" && pwd)
export DEBIAN_FRONTEND=noninteractive
etape() { echo "=== $(date +%T) $*"; }

etape "Proxmox VE sur les trois, modules du noyau sur celui-ci"
pids=()
for n in "$@"; do
  scp -q -o StrictHostKeyChecking=accept-new "$ICI/installer.sh" "root@$n:/root/"
  ssh "root@$n" /root/installer.sh >"/root/installer-$n.log" 2>&1 & pids+=($!)
done
"$ICI/installer.sh" >/root/installer.log 2>&1
"$ICI/modules.sh" >/root/modules.log 2>&1
for p in "${pids[@]}"; do wait "$p"; done

etape "grappe"
"$ICI/grappe.sh" monter "$@"
"$ICI/restes.sh" avant

etape "portail"
"$ICI/../pile.sh"
etape "console"
"$ICI/../console.sh" prepare >/root/console.log 2>&1
etape "prêt"
