"""Cloud-init pour la passerelle OpenVPN d'un Espace Cloud (accès nomade)."""

import shlex
from ipaddress import ip_network

# Au premier démarrage, les mises à jour automatiques de l'invité tiennent les verrous d'apt.
# `DPkg::Lock::Timeout` attend celui de l'installation, mais rien n'attend celui des listes.
APT_MAJ = "for _ in $(seq 60); do apt-get update -q && break; sleep 5; done"
APT_INSTALLER = "apt-get -o DPkg::Lock::Timeout=300 install -y -q"


def _route(cidr: str) -> str:
    """« réseau masque » : OpenVPN refuse la notation `/24` et le client ignorerait la route."""
    return ip_network(cidr, strict=False).with_netmask.replace("/", " ")


def _scripts(cidr_espace: str) -> tuple[str, str]:
    """(installation, émission de profils) : OpenVPN + easy-rsa, route vers `cidr_espace`."""
    script_setup = f"""#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
{APT_MAJ}
{APT_INSTALLER} openvpn easy-rsa iptables-persistent
make-cadir /etc/openvpn/easy-rsa
cd /etc/openvpn/easy-rsa
./easyrsa init-pki
EASYRSA_BATCH=1 ./easyrsa build-ca nopass
EASYRSA_BATCH=1 ./easyrsa build-server-full server nopass
EASYRSA_BATCH=1 ./easyrsa gen-dh
openvpn --genkey secret /etc/openvpn/ta.key
mkdir -p /etc/openvpn/server
cat >/etc/openvpn/server/server.conf <<OVPN
port 1194
proto udp
dev tun
ca /etc/openvpn/easy-rsa/pki/ca.crt
cert /etc/openvpn/easy-rsa/pki/issued/server.crt
key /etc/openvpn/easy-rsa/pki/private/server.key
dh /etc/openvpn/easy-rsa/pki/dh.pem
tls-auth /etc/openvpn/ta.key 0
server 10.8.0.0 255.255.255.0
push "route {_route(cidr_espace)}"
keepalive 10 120
cipher AES-256-GCM
user nobody
group nogroup
persist-key
persist-tun
status /var/log/openvpn-status.log
verb 3
OVPN
systemctl enable openvpn-server@server
systemctl restart openvpn-server@server
echo 'net.ipv4.ip_forward = 1' >/etc/sysctl.d/99-synelia-vpn.conf
sysctl -q -p /etc/sysctl.d/99-synelia-vpn.conf
iptables -t nat -A POSTROUTING -s 10.8.0.0/24 -d {cidr_espace} -j MASQUERADE
iptables-save >/etc/iptables/rules.v4
"""
    script_issue = """#!/bin/bash
set -euo pipefail
NOM="${1:?nom client requis}"
cd /etc/openvpn/easy-rsa
if [[ ! -f "pki/issued/${NOM}.crt" ]]; then
  EASYRSA_BATCH=1 ./easyrsa build-client-full "$NOM" nopass >/dev/null
fi
REMOTE="${SYNELIA_VPN_PUBLIC_HOST:?}"
PORT="${SYNELIA_VPN_PUBLIC_PORT:-1194}"
cat <<CFG
client
dev tun
proto udp
remote ${REMOTE} ${PORT}
resolv-retry infinite
nobind
persist-key
persist-tun
remote-cert-tls server
cipher AES-256-GCM
verb 3
<ca>
$(cat pki/ca.crt)
</ca>
<cert>
$(cat pki/issued/${NOM}.crt)
</cert>
<key>
$(cat pki/private/${NOM}.key)
</key>
<tls-auth>
$(cat /etc/openvpn/ta.key)
</tls-auth>
key-direction 1
CFG
"""
    return script_setup, script_issue


def script_revocation(noms: list[str], cidr_espace: str) -> str:
    """Révoque ces profils et fait respecter la liste par le serveur, installé par ce portail
    à n'importe quelle date. Rejouable : un profil déjà révoqué est ignoré. Le redémarrage
    coupe les sessions ouvertes ; les profils encore valides se reconnectent d'eux-mêmes.

    La liste est copiée hors de `easy-rsa` (0700) : le serveur la relit en `nobody`. Elle
    expire comme un certificat, et périmée elle refuserait tout le monde : dix ans.

    La route poussée est réécrite au passage : les premières passerelles l'annonçaient en
    notation `/24`, qu'aucun client n'accepte."""
    return f"""set -eu
cd /etc/openvpn/easy-rsa
export EASYRSA_BATCH=1 EASYRSA_CRL_DAYS=3650
for NOM in {" ".join(shlex.quote(n) for n in noms)}; do
  if [ -f "pki/issued/$NOM.crt" ]; then ./easyrsa revoke "$NOM" >/dev/null; fi
done
./easyrsa gen-crl >/dev/null
install -m 0644 pki/crl.pem /etc/openvpn/crl.pem
CONF=/etc/openvpn/server/server.conf
grep -q '^crl-verify ' "$CONF" || echo 'crl-verify /etc/openvpn/crl.pem' >>"$CONF"
sed -i 's|^push "route .*|push "route {_route(cidr_espace)}"|' "$CONF"
systemctl restart openvpn-server@server
systemctl is-active openvpn-server@server
"""


def script_installation(cidr_espace: str) -> str:
    """Le même travail en un script shell, pour un invité sans cloud-init libre (Proxmox,
    lancé par l'agent QEMU) : pose le script d'émission, puis installe."""
    setup, issue = _scripts(cidr_espace)
    return (
        "cat >/usr/local/bin/synelia-vpn-issue-client <<'SYNELIA_ISSUE'\n"
        f"{issue}SYNELIA_ISSUE\n"
        "chmod 0755 /usr/local/bin/synelia-vpn-issue-client\n"
        f"bash <<'SYNELIA_SETUP'\n{setup}SYNELIA_SETUP\n"
    )


def construire_cloud_init(cidr_espace: str, cle_publique_ssh: str) -> str:
    """Installe OpenVPN + easy-rsa, pousse la route vers `cidr_espace`, expose un script d'émission
    de profils client (`synelia-vpn-issue-client`) invoqué par l'API via SSH."""
    script_setup, script_issue = _scripts(cidr_espace)
    return (
        "#cloud-config\n"
        "disable_root: false\n"
        f"ssh_authorized_keys:\n  - {cle_publique_ssh}\n"
        "runcmd:\n"
        "  - bash /var/lib/cloud/instance/scripts/part-001\n"
        "write_files:\n"
        "  - path: /var/lib/cloud/instance/scripts/part-001\n"
        "    permissions: '0755'\n"
        "    content: |\n"
        + "".join(f"      {ligne}\n" for ligne in script_setup.splitlines())
        + "  - path: /usr/local/bin/synelia-vpn-issue-client\n"
        "    permissions: '0755'\n"
        "    content: |\n" + "".join(f"      {ligne}\n" for ligne in script_issue.splitlines())
    )
