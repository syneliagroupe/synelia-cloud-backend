#!/usr/bin/env bash
# Ce que DevStack ne repose pas au démarrage : adresses des ponts, NAT, mode de virtualisation.
# Rejouable ; lancé par systemd à chaque démarrage.
set -euo pipefail
sysctl -qw net.ipv4.ip_forward=1
nat() { iptables -t nat -C "$@" 2>/dev/null || iptables -t nat -A "$@"; }

ici=$(hostname -s)
plage=203.0.113 api=172.16.0.10
case $ici in
  solo2) plage=198.51.100 api=127.0.0.1 ;;
  solo1) ip route replace 198.51.100.0/24 via 172.16.0.11 ;;
esac

if [[ $ici != comp* ]]; then
  ip addr replace $plage.1/24 dev br-ex
  ip link set br-ex up
  nat POSTROUTING -s $plage.0/24 ! -d $plage.0/24 -o eth0 -j MASQUERADE
fi
if [ "$ici" = ctrl ]; then
  # Port de gestion d'Octavia : son adresse MAC et son IP viennent de Neutron.
  hm=$(crudini --get /etc/octavia/octavia.conf health_manager bind_ip)
  mac=$(ovs-vsctl get Interface o-hm0 external_ids:attached-mac | tr -d '"')
  ip link set o-hm0 address "$mac"
  ip addr replace "$hm/24" dev o-hm0
  ip link set o-hm0 up
else
  # KVM si l'hébergeur le donne (nestedVirt), sinon émulation : lent, mais l'installation passe.
  if [ -c /dev/kvm ]; then type=kvm mode=host-passthrough; else type=qemu mode=none; fi
  for f in /etc/nova/nova-cpu.conf /etc/nova/nova.conf; do
    [ -f $f ] || continue
    crudini --set $f libvirt virt_type $type
    crudini --set $f libvirt cpu_mode $mode
    crudini --del $f libvirt cpu_models # posé par DevStack ; Nova refuse de démarrer avec ce mode
    # Sous virtualisation imbriquée, libvirt juge incompatibles deux processeurs identiques.
    crudini --set $f workarounds skip_cpu_compare_on_dest True
    # Deux paliers de base et une copie sur des nœuds de 4 Gio : mémoire et disque annoncés dépassent les vrais.
    crudini --set $f DEFAULT ram_allocation_ratio 4
    crudini --set $f DEFAULT disk_allocation_ratio 4
  done
  # Une machine de 4 Gio (palier s2) ne tient pas sur un nœud de 4 Gio moins la réserve du noyau.
  sed -i "s/'max_unit': memory_mb,/'max_unit': memory_mb * 2,/" /opt/stack/nova/nova/virt/libvirt/driver.py
  until curl -fs -o /dev/null http://$api/identity; do sleep 5; done
fi
systemctl restart 'devstack@*'
