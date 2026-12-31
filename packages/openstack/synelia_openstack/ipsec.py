"""Tunnels site à site IPsec (IKEv2, strongSwan) sur la passerelle VPN d'un Espace : les
scripts que le portail y exécute et la lecture de leur état. Un tunnel, un fichier."""

from __future__ import annotations

import base64
import re

from synelia_openstack.openvpn_cloudinit import APT_INSTALLER, APT_MAJ

_CHIFFREMENT = {
    "aes256gcm": "aes256gcm16",
    "aes128gcm": "aes128gcm16",
    "aes256cbc": "aes256",
    "aes128cbc": "aes128",
    "aes256gcm16": "aes256gcm16",
    "aes128gcm16": "aes128gcm16",
    "aes256": "aes256",
    "aes128": "aes128",
}
_INTEGRITE = {"sha256", "sha384", "sha512"}
_GROUPES = {
    "14": "modp2048",
    "15": "modp3072",
    "16": "modp4096",
    "19": "ecp256",
    "20": "ecp384",
    "21": "ecp521",
    "31": "curve25519",
}
_GROUPES |= {nom: nom for nom in _GROUPES.values()}
# Sans exigence du client : le meilleur d'abord, puis ce que savent les routeurs courants.
_IKE_DEFAUT = "aes256gcm16-prfsha384-ecp384,aes256gcm16-prfsha256-modp2048,aes256-sha256-modp2048"
_ESP_DEFAUT = "aes256gcm16-ecp384,aes256gcm16-modp2048,aes256-sha256-modp2048"


def propositions(
    chiffrement: str | None = None, integrite: str | None = None, dh: str | None = None
) -> tuple[str, str]:
    """(IKE, ESP) au format strongSwan. `ValueError` nomme le champ que l'on ne sait pas tenir."""
    if not (chiffrement or integrite or dh):
        return _IKE_DEFAUT, _ESP_DEFAUT

    def net(v: str) -> str:
        return re.sub(r"[^a-z0-9]", "", v.lower())

    c = _CHIFFREMENT.get(net(chiffrement or "aes256gcm"))
    if c is None:
        raise ValueError("chiffrement")
    i = re.sub(r"^sha2(?=\d{3}$)", "sha", net(integrite or "sha256"))
    if i not in _INTEGRITE:
        raise ValueError("integrite")
    g = _GROUPES.get(re.sub(r"^(dh|groupe?)+", "", net(dh or "14")))
    if g is None:
        raise ValueError("dhGroupe")
    if "gcm" in c:  # le chiffrement authentifie déjà : l'intégrité ne sert qu'à dériver les clés
        return f"{c}-prf{i}-{g}", f"{c}-{g}"
    return f"{c}-{i}-{g}", f"{c}-{i}-{g}"


def _nom(tunnel_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9-]+", tunnel_id):
        raise ValueError("tunnel_id")
    return f"t-{tunnel_id}"


def _retirer_nat(nom: str) -> str:
    return f"iptables-save -t nat | grep -v -- '--comment {nom} ' | iptables-restore -T nat"


def script_poser(
    tunnel_id: str,
    *,
    adresse: str,
    distant: str,
    reseaux: list[str],
    cidr_espace: str,
    secret: str,
    ike: str,
    esp: str,
) -> str:
    """Installe strongSwan au premier tunnel, écrit la configuration et lance la négociation.
    Rejouable. `encap` force l'UDP 4500 : les pare-feu n'ont pas à laisser passer ESP.

    Le site joint l'Espace derrière l'adresse privée de la passerelle : les machines de
    l'Espace répondent sans connaître les réseaux du site. L'inverse (une machine qui ouvre
    une connexion vers le site) demande une route vers la passerelle sur cette machine."""
    nom = _nom(tunnel_id)
    cle = base64.b64encode(secret.encode()).decode()
    nat = "\n".join(
        f"iptables -t nat -A POSTROUTING -s {r} -d {cidr_espace} -m comment --comment {nom} "
        "-j MASQUERADE"
        for r in reseaux
    )
    return f"""set -eu
export DEBIAN_FRONTEND=noninteractive
if ! command -v swanctl >/dev/null; then
  {APT_MAJ} >/dev/null
  {APT_INSTALLER} strongswan-swanctl charon-systemd iptables-persistent >/dev/null
fi
mkdir -p /etc/swanctl/conf.d
umask 077
cat >/etc/swanctl/conf.d/{nom}.conf <<'SYNELIA_IPSEC'
connections {{
  {nom} {{
    version = 2
    remote_addrs = {distant}
    proposals = {ike}
    encap = yes
    dpd_delay = 30s
    keyingtries = 0
    local {{
      auth = psk
      id = {adresse}
    }}
    remote {{
      auth = psk
      id = {distant}
    }}
    children {{
      {nom} {{
        local_ts = {cidr_espace}
        remote_ts = {",".join(reseaux)}
        esp_proposals = {esp}
        start_action = start
        close_action = start
        dpd_action = restart
      }}
    }}
  }}
}}
secrets {{
  ike-{nom} {{
    id-1 = {distant}
    secret = 0s{cle}
  }}
}}
SYNELIA_IPSEC
umask 022
{_retirer_nat(nom)}
{nat}
iptables-save >/etc/iptables/rules.v4
systemctl enable --now strongswan >/dev/null 2>&1
{_renegocier(nom)}
"""


def _renegocier(nom: str) -> str:
    # Terminer un tunnel jamais monté échoue : sans importance. On laisse dix secondes au
    # distant avant de rendre l'état ; au-delà strongSwan continue seul.
    return f"""swanctl --terminate --ike {nom} --force --timeout 5 >/dev/null 2>&1 || true
swanctl --load-all --noprompt >/dev/null 2>&1
swanctl --initiate --child {nom} --timeout 10 >/dev/null 2>&1 || true
{script_etat()}"""


def script_renegocier(tunnel_id: str) -> str:
    nom = _nom(tunnel_id)
    return f"set -eu\ntest -s /etc/swanctl/conf.d/{nom}.conf\n{_renegocier(nom)}\n"


def script_retirer(tunnel_id: str) -> str:
    """Idempotent : un tunnel déjà absent de la passerelle ne bloque pas sa suppression. Le
    fichier est vidé (tunnel et clé disparaissent) plutôt qu'effacé."""
    nom = _nom(tunnel_id)
    return f"""set -eu
command -v swanctl >/dev/null || exit 0
: >/etc/swanctl/conf.d/{nom}.conf
swanctl --load-all --noprompt >/dev/null 2>&1
swanctl --terminate --ike {nom} --force --timeout 5 >/dev/null 2>&1 || true
{_retirer_nat(nom)}
iptables-save >/etc/iptables/rules.v4
"""


def script_etat() -> str:
    return """echo "openvpn=$(systemctl is-active openvpn-server@server || true)"
swanctl --list-sas 2>/dev/null || true"""


def lire_etat(sortie: str, tunnel_id: str) -> tuple[str, int | None]:
    """(statut du contrat, secondes depuis la négociation) d'après `swanctl --list-sas`."""
    nom = re.escape(_nom(tunnel_id))
    bloc = re.search(rf"^{nom}: #\d+, (\w+).*\n((?:[ \t]+.*\n?)*)", sortie, re.M)
    if bloc is None:
        return "down", None
    if not re.search(rf"^\s+{nom}: .*\bINSTALLED\b", bloc[2], re.M):
        return "negociation", None
    depuis = re.search(r"\bestablished (\d+)s ago", bloc[2])
    return "up", int(depuis[1]) if depuis else None
