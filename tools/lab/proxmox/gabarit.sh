#!/usr/bin/env bash
# Gabarit Linux cloud-init + qemu-guest-agent. Usage : gabarit.sh VMID URL_QCOW2
# Sur une grappe aux processeurs différents : CPU=x86-64-v3, sans quoi une VM ne migre pas à chaud.
set -euo pipefail
VMID=$1 IMAGE=$2 NOM=${3:-debian-13}
STOCKAGE=${STOCKAGE:-local-lvm} CPU=${CPU:-host}
export DEBIAN_FRONTEND=noninteractive
T=$(mktemp -d /var/tmp/gabarit.XXXX)
trap 'umount -R "$T/m" 2>/dev/null || true; losetup -D; rm -rf "$T"' EXIT
curl -fsSL "$IMAGE" -o "$T/i.qcow2"
qemu-img convert -O raw "$T/i.qcow2" "$T/i.raw"
BOUCLE=$(losetup -fP --show "$T/i.raw")
mkdir "$T/m"
mount "${BOUCLE}p1" "$T/m"
for d in dev proc sys; do mount --bind "/$d" "$T/m/$d"; done
mv "$T/m/etc/resolv.conf" "$T/resolv" 2>/dev/null || true
cp /etc/resolv.conf "$T/m/etc/resolv.conf"
chroot "$T/m" sh -c 'apt-get update -q && apt-get install -qy qemu-guest-agent curl && apt-get clean'
rm "$T/m/etc/resolv.conf"
[ -e "$T/resolv" ] || [ -L "$T/resolv" ] && mv "$T/resolv" "$T/m/etc/resolv.conf"
: >"$T/m/etc/machine-id"
umount -R "$T/m"
losetup -d "$BOUCLE"
qm create "$VMID" --name "$NOM" --memory 1024 --cores 1 --cpu "$CPU" --ostype l26 \
  --scsihw virtio-scsi-single --net0 virtio,bridge=vmbr0 --agent enabled=1 \
  --serial0 socket --vga serial0
qm set "$VMID" --scsi0 "$STOCKAGE:0,import-from=$T/i.raw,discard=on${FORMAT:+,format=$FORMAT}" \
  --ide2 "$STOCKAGE:cloudinit" --boot order=scsi0 --ciuser synelia --ipconfig0 ip=dhcp
qm template "$VMID"
