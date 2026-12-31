#!/usr/bin/env bash
# À lancer en root sur `ctrl` une fois les trois nœuds installés : migration entre calculs,
# gabarits, types de volume, image Ubuntu, accès du portail (/root/synelia-lab.env). Rejouable.
set -euo pipefail
cd /root
set +u; . /opt/stack/devstack/openrc admin admin >/dev/null; set -u

ip=$(ip -4 -o addr show eth0 | awk '{print $4}' | cut -d/ -f1)
calculs="" processus=3
for n in comp1 comp2; do getent hosts $n >/dev/null && calculs+=" $n"; done
[[ $(hostname -s) = solo* ]] && processus=2

until [ "$(openstack compute service list --service nova-compute -f value -c State | grep -c up)" = "$(set -- $calculs; echo $(($# > 0 ? $# : 1)))" ]; do
  sleep 10
done

# DevStack ne lance qu'un processus par API : Glance se tait pendant qu'il reçoit une image, et Nova,
# qui attend Neutron, ne peut plus en recevoir la réponse.
for f in $(grep -l '^processes = 1$' /etc/{nova/nova-api,glance/glance,neutron/neutron-api,cinder/cinder-api}-uwsgi.ini \
  /etc/keystone/keystone-uwsgi-public.ini); do
  sed -i 's/^processes = 1$/processes = '$processus'/' "$f"
  systemctl restart $(case $f in
    *nova*) echo devstack@n-api ;; *glance*) echo devstack@g-api ;; *cinder*) echo devstack@c-api ;;
    *neutron*) echo devstack@neutron-api ;; *) echo devstack@keystone ;;
  esac)
done

# Redimensionner et migrer passent par SSH de calcul à calcul : `stack` (Nova) et root (libvirtd).
[ -f /root/.ssh/labo ] || ssh-keygen -q -t ed25519 -N '' -f /root/.ssh/labo
for n in $calculs; do
  tar -C /root/.ssh -c labo labo.pub | ssh -o StrictHostKeyChecking=accept-new "$n" '
    set -e; t=$(mktemp -d); tar -C "$t" -x
    for u in root stack; do
      d=$(eval echo ~$u)/.ssh
      install -d -m 700 -o $u -g $u "$d"
      install -m 600 -o $u -g $u "$t/labo" "$d/labo"
      printf "Host 172.16.0.* comp*\n  IdentityFile ~/.ssh/labo\n  StrictHostKeyChecking no\n  UserKnownHostsFile /dev/null\n" > "$d/config"
      chown $u: "$d/config"
    done
    grep -qf "$t/labo.pub" /opt/stack/.ssh/authorized_keys 2>/dev/null ||
      cat "$t/labo.pub" >> /opt/stack/.ssh/authorized_keys
    chown stack: /opt/stack/.ssh/authorized_keys; chmod 600 /opt/stack/.ssh/authorized_keys
    rm -r "$t"'
done

# Seulement des gabarits qui tiennent sur les calculs, et annoncés à leur vraie taille.
for f in $(openstack flavor list -f value -c Name | grep -v ^g1); do openstack flavor delete "$f"; done
gabarit() { openstack flavor show "$1" >/dev/null 2>&1 ||
  openstack flavor create "$1" --vcpus "$2" --ram "$3" --disk "$4" >/dev/null; }
gabarit g1.micro 1 1024 10
gabarit g1.small 1 2048 10
gabarit g1.medium 2 2048 20
gabarit g1.large 2 4096 20 # le palier s2 des bases
gabarit g1.xlarge 2 4096 30 # le même, quand son disque grandit (Nova en annonce 39 par calcul)
for t in nvme ssd hdd archive; do
  openstack volume type show $t >/dev/null 2>&1 || openstack volume type create $t >/dev/null
done

if ! openstack image show ubuntu-24.04 >/dev/null 2>&1; then
  curl -fsSL -o u.img https://cloud-images.ubuntu.com/minimal/releases/noble/release/ubuntu-24.04-minimal-cloudimg-amd64.img
  # L'agent invité : les essais y passent leurs commandes, sans clé ni adresse publique.
  qemu-img convert -O raw u.img u.raw
  boucle=$(losetup -fP --show u.raw) racine=$(mktemp -d)
  mount "${boucle}p1" "$racine"
  mv "$racine/etc/resolv.conf" "$racine/etc/resolv.sav"
  cp /etc/resolv.conf "$racine/etc/resolv.conf"
  for d in dev proc sys; do mount --bind /$d "$racine/$d"; done
  chroot "$racine" sh -c 'apt-get update -q && DEBIAN_FRONTEND=noninteractive \
    apt-get install -yq --no-install-recommends qemu-guest-agent && apt-get clean'
  mv "$racine/etc/resolv.sav" "$racine/etc/resolv.conf"
  umount "$racine"/{dev,proc,sys} "$racine"
  losetup -d "$boucle"
  qemu-img convert -c -O qcow2 u.raw u.img
  openstack image create ubuntu-24.04 --public --disk-format qcow2 --container-format bare \
    --property os_distro=ubuntu --property os_version=24.04 \
    --property hw_qemu_guest_agent=yes --file u.img >/dev/null
  rm u.raw u.img
fi

if [ ! -f /root/synelia-lab.env ]; then
  # Sans restriction : le portail crée des utilisateurs de service et leurs propres accès.
  secret=$(openssl rand -hex 24)
  id=$(openstack application credential create "portail-$(date +%s)" --unrestricted --secret "$secret" -f value -c id)
  cat > /root/synelia-lab.env <<EOF
SYNELIA_FOURNISSEUR=openstack
SYNELIA_OS_AUTH_URL=http://$ip/identity/v3
SYNELIA_OS_APPLICATION_CREDENTIAL_ID=$id
SYNELIA_OS_APPLICATION_CREDENTIAL_SECRET=$secret
SYNELIA_OS_REGION=RegionOne
EOF
  chmod 600 /root/synelia-lab.env
fi
openstack hypervisor list
echo "Labo configuré."
