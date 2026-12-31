#!/usr/bin/env bash
# DevStack sur un des 3 nœuds du labo (`ctrl`, `comp1`, `comp2`) ; le rôle vient du nom d'hôte.
# À lancer en root sur les trois en même temps : les calculs attendent le contrôleur.
# `solo1` et `solo2` : deux OpenStack séparés, un par machine, sans Octavia ni Designate.
# Mots de passe sans valeur : réseau privé d'un labo jetable, aucun port exposé.
set -euo pipefail
ici=$(cd "$(dirname "$0")" && pwd)
branche=${BRANCHE:-stable/2026.2}
ctrl=172.16.0.10
ip=$(ip -4 -o addr show eth0 | awk '{print $4}' | cut -d/ -f1)
plage=203.0.113
case $(hostname -s) in
  solo2) ctrl=$ip plage=198.51.100 ;;
  solo*) ctrl=$ip ;;
esac
export DEBIAN_FRONTEND=noninteractive

apt-get update -q
apt-get install -yq git curl lvm2 rsync iptables sudo crudini python3-dev build-essential
if [ ! -f /swap ]; then
  fallocate -l 6G /swap && chmod 600 /swap && mkswap /swap && echo '/swap none swap sw 0 0' >> /etc/fstab
fi
swapon -a
id stack 2>/dev/null || useradd -s /bin/bash -d /opt/stack -m stack
chmod 755 /opt/stack
echo 'stack ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/stack
[ -d /opt/stack/devstack ] ||
  sudo -u stack git clone -q --depth 1 -b "$branche" https://opendev.org/openstack/devstack /opt/stack/devstack

commun="[[local|localrc]]
HOST_IP=$ip
SERVICE_HOST=$ctrl
ADMIN_PASSWORD=synelia-lab
DATABASE_PASSWORD=synelialab
RABBIT_PASSWORD=synelialab
SERVICE_PASSWORD=synelia-lab
LOGFILE=/opt/stack/logs/stack.sh.log
VERBOSE=False
LOG_COLOR=False
IP_VERSION=4
API_WORKERS=1
GIT_DEPTH=1
MULTI_HOST=1
FLOATING_RANGE=$plage.0/24
PUBLIC_NETWORK_GATEWAY=$plage.1
Q_FLOATING_ALLOCATION_POOL=start=$plage.10,end=$plage.250
IPV4_ADDRS_SAFE_TO_USE=10.250.0.0/22
Q_USE_PROVIDERNET_FOR_PUBLIC=True"

if [[ $(hostname -s) = solo* ]]; then
  cat > /opt/stack/devstack/local.conf <<EOF
${commun/MULTI_HOST=1/}
VNCSERVER_LISTEN=$ip
VNCSERVER_PROXYCLIENT_ADDRESS=$ip
disable_service tempest etcd3 dstat horizon
GLANCE_LIMIT_IMAGE_SIZE_TOTAL=20000

[[post-config|/\$Q_PLUGIN_CONF_FILE]]
[ovn]
dns_servers = 1.1.1.1,8.8.8.8
EOF
elif [ "$(hostname -s)" = ctrl ]; then
  # Cinder sur le second disque ; sans lui, DevStack se rabat sur un fichier en boucle.
  if [ -b /dev/vdb ] && ! vgs stack-volumes-lvmdriver-1 2>/dev/null; then
    vgcreate stack-volumes-lvmdriver-1 /dev/vdb
  fi
  # Amphore préconstruite : sa fabrication locale (diskimage-builder) prend dix minutes de plus.
  amphore=/opt/stack/amphora-x64-haproxy.qcow2
  [ -f $amphore ] || sudo -u stack curl -fsSL -o $amphore \
    https://tarballs.opendev.org/openstack/octavia/test-images/test-only-amphora-x64-haproxy-ubuntu-noble.qcow2
  # MAGNUM=1 : Kubernetes à la place de Designate, les deux ne tiennent pas ensemble en mémoire.
  options="enable_plugin designate https://opendev.org/openstack/designate $branche
enable_service designate designate-central designate-api designate-worker designate-producer designate-mdns"
  [ -z "${MAGNUM:-}" ] || options="enable_plugin magnum https://opendev.org/openstack/magnum $branche"
  cat > /opt/stack/devstack/local.conf <<EOF
$commun
disable_service n-cpu tempest etcd3 dstat horizon
# Le greffon Neutron pose l'interface de gestion d'Octavia (o-hm0) : sans lui, l'installation s'arrête.
enable_plugin neutron https://opendev.org/openstack/neutron $branche
enable_plugin octavia https://opendev.org/openstack/octavia $branche
enable_service octavia o-api o-cw o-hm o-hk o-da
OCTAVIA_AMP_IMAGE_FILE=$amphore
$options
GLANCE_LIMIT_IMAGE_SIZE_TOTAL=20000

[[post-config|\$NOVA_CONF]]
[scheduler]
discover_hosts_in_cells_interval = 60

[[post-config|/\$Q_PLUGIN_CONF_FILE]]
[ovn]
dns_servers = 1.1.1.1,8.8.8.8
EOF
else
  # Le contrôleur n'ouvre l'API d'Octavia qu'en toute fin d'installation.
  until curl -fs -o /dev/null "http://$ctrl/load-balancer"; do sleep 10; done
  cat > /opt/stack/devstack/local.conf <<EOF
$commun
DATABASE_TYPE=mysql
MYSQL_HOST=$ctrl
RABBIT_HOST=$ctrl
Q_HOST=$ctrl
GLANCE_HOSTPORT=$ctrl:9292
ENABLED_SERVICES=n-cpu,placement-client,ovn-controller,ovs-vswitchd,ovsdb-server,q-ovn-agent
ENABLE_CHASSIS_AS_GW=False
NOVA_VNC_ENABLED=True
NOVNCPROXY_URL=http://$ctrl:6080/vnc_lite.html
VNCSERVER_LISTEN=$ip
VNCSERVER_PROXYCLIENT_ADDRESS=$ip
EOF
fi
chown stack: /opt/stack/devstack/local.conf
sudo -iu stack bash -c 'cd devstack && ./stack.sh'

install -m 755 "$ici/reveil.sh" /usr/local/sbin/synelia-reveil
cat > /etc/systemd/system/synelia-reveil.service <<'EOF'
[Unit]
Description=Remet DevStack en marche apres un redemarrage
After=network-online.target openvswitch-switch.service ovn-controller.service
[Service]
Type=oneshot
RemainAfterExit=yes
TimeoutStartSec=900
ExecStart=/usr/local/sbin/synelia-reveil
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable synelia-reveil
/usr/local/sbin/synelia-reveil
echo "Nœud $(hostname -s) prêt."
