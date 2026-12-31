#!/usr/bin/env bash
# Les modules que le noyau d'iximiuz n'a pas et qu'une grappe demande : `vrf` (réseaux EVPN),
# `softdog` (chien de garde de la haute disponibilité), `zfs`. Labo seulement : le noyau de
# Proxmox les a tous. Il faut le noyau `6.18-dev`, livré avec de quoi compiler.
#   ./modules.sh              compile et charge (~8 min)
#   ./modules.sh ARCHIVE.tgz  pose ce qu'un autre nœud a compilé
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
V=${NOYAU:-$(uname -r)} ZFS=${ZFS:-2.4.4}
M=/lib/modules/$V
if [ -n "${1:-}" ]; then
  tar xzf "$1" -C /
else
  [ -e "$M/build/Module.symvers" ] || { echo "Noyau sans sources : prendre 6.18-dev" >&2; exit 1; }
  apt-get install -qy build-essential bc file bison flex libelf-dev libssl-dev uuid-dev libblkid-dev \
    zlib1g-dev python3 kmod >/dev/null
  T=$(mktemp -d /var/tmp/modules.XXXX)
  cd "$T"
  for f in drivers/net/vrf.c drivers/watchdog/softdog.c; do
    curl -fsSLO "https://raw.githubusercontent.com/gregkh/linux/v$V/$f"
  done
  echo 'obj-m := vrf.o softdog.o' >Makefile
  make -s -C "$M/build" M="$T" modules
  curl -fsSL "https://github.com/openzfs/zfs/releases/download/zfs-$ZFS/zfs-$ZFS.tar.gz" | tar xz
  (cd "zfs-$ZFS" && ./configure -q --with-config=kernel --with-linux="$M/build" \
    --with-linux-obj="$M/build" && make -s -j"$(nproc)")
  mkdir -p "$M/extra"
  cp vrf.ko softdog.ko "zfs-$ZFS"/module/{spl,zfs}.ko "$M/extra/"
  strip --strip-debug "$M"/extra/*.ko
  tar czf /root/modules.tgz -C / "${M#/}/extra"
  cd / && rm -rf "$T"
fi
depmod "$V"
printf 'vrf\nsoftdog\nzfs\n' >/etc/modules-load.d/synelia-labo.conf
[ -n "${NOYAU:-}" ] || modprobe -a vrf softdog zfs
