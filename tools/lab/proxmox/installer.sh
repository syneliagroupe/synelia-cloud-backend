#!/usr/bin/env bash
# Proxmox VE 9 sur une Debian 13 vierge (étape 1 sur 2 ; la suite : configurer.sh).
# Le noyau reste celui de la machine : on installe pve-manager, pas le méta-paquet proxmox-ve.
# Rejouable. ~5 min. Usage : ./installer.sh  (root)
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
IP=$(ip -4 -o addr show dev "$(ip r | awk '/^default/{print $5; exit}')" | awk '{print $4}' | cut -d/ -f1 | head -1)
NOM=$(hostname -s)

# pmxcfs refuse un nom d'hôte qui se résout en boucle locale.
sed -i "/[[:space:]]$NOM\([[:space:]]\|$\)/d" /etc/hosts
echo "$IP $NOM.lab.internal $NOM" >>/etc/hosts

apt-get update -q
apt-get install -qy ca-certificates curl gnupg jq lvm2 thin-provisioning-tools
curl -fsSL https://enterprise.proxmox.com/debian/proxmox-archive-keyring-trixie.gpg \
  -o /usr/share/keyrings/proxmox-archive-keyring.gpg
cat >/etc/apt/sources.list.d/proxmox.sources <<'S'
Types: deb
URIs: http://download.proxmox.com/debian/pve
Suites: trixie
Components: pve-no-subscription
Signed-By: /usr/share/keyrings/proxmox-archive-keyring.gpg
S
apt-get update -q

# Le réseau de la machine appartient à l'hébergeur : ifupdown2 ne gère que lo et nos ponts.
mkdir -p /etc/network/interfaces.d
cat >/etc/network/interfaces <<'S'
auto lo
iface lo inet loopback

# Pont par défaut des VM sans réseau d'Espace
auto vmbr0
iface vmbr0 inet static
    address 10.10.10.1/24
    bridge-ports none
    bridge-stp off
    bridge-fd 0
    post-up iptables -t nat -A POSTROUTING -s 10.10.10.0/24 -o eth0 -j MASQUERADE
    post-down iptables -t nat -D POSTROUTING -s 10.10.10.0/24 -o eth0 -j MASQUERADE

# « Pont public » : plage de documentation RFC 5737, joignable depuis l'hôte seulement
auto vmbr1
iface vmbr1 inet static
    address 203.0.113.1/24
    bridge-ports none
    bridge-stp off
    bridge-fd 0
    post-up iptables -t nat -A POSTROUTING -s 203.0.113.0/24 -o eth0 -j MASQUERADE
    post-down iptables -t nat -D POSTROUTING -s 203.0.113.0/24 -o eth0 -j MASQUERADE

source /etc/network/interfaces.d/*
S
echo 'postfix postfix/main_mailer_type select Local only' | debconf-set-selections
echo "postfix postfix/mailname string $NOM.lab.internal" | debconf-set-selections
apt-get install -qy --no-install-recommends -o Dpkg::Options::=--force-confold \
  pve-manager ifupdown2 postfix open-iscsi dnsmasq libpve-network-perl nftables iptables frr frr-pythontools
systemctl disable --now dnsmasq 2>/dev/null || true   # le SDN lance le sien, un par zone
rm -f /etc/apt/sources.list.d/pve-enterprise.sources /etc/apt/sources.list.d/ceph.sources
apt-get clean
rm -f /etc/network/interfaces.new

# Sur iximiuz, une policy-rc.d empêche les paquets de lancer leurs services.
systemctl start rrdcached pve-cluster
# frr : le routage des zones EVPN (grappe). Sans zone de ce type, il ne fait rien.
systemctl enable --now frr 2>/dev/null || true
systemctl start networking qmeventd pvedaemon pveproxy pvestatd pvescheduler pve-firewall \
  pve-lxc-syscalld pve-ha-crm pve-ha-lrm pve-notify-worker pve-query-machine-capabilities
pveversion
