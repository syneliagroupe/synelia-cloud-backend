"""La passerelle VPN d'un Espace, imitée : ce que le portail y exécute, et ce qu'il affiche
quand elle refuse."""

import pytest
from synelia.modules.espaces import openvpn
from synelia_db.modeles import Ressource
from synelia_db.session import fabrique
from synelia_kernel import erreurs
from synelia_kernel.chiffrement import chiffrer
from synelia_openstack.openvpn_cloudinit import script_installation, script_revocation

ESPACE = "espace-demo-abj"


class PasserelleImitee:
    def __init__(self) -> None:
        self.scripts: list[str] = []
        self.panne = False

    def executer(self, vm_id: str, script: str) -> str:
        if self.panne:
            raise erreurs.amont_indisponible("proxmox", "agent QEMU muet")
        self.scripts.append(script)
        return "active\n"

    def emettre_profil(self, secrets, nom, hote, port) -> str:
        return f"client\nremote {hote} {port}\n# {nom}\n"


class _Pilote:
    """Même forme que l'enveloppe asynchrone du registre."""

    def __init__(self, p) -> None:
        self.p = p

    def __getattr__(self, nom):
        async def appel(*a, **kw):
            return getattr(self.p, nom)(*a, **kw)

        return appel


@pytest.fixture
async def passerelle(client, monkeypatch):
    p = PasserelleImitee()

    async def pilote(ctx, espace_id):
        return _Pilote(p)

    monkeypatch.setattr(openvpn, "_pilote_vpn", pilote)
    r = await client.post("/v1/vpn", json={"espaceId": ESPACE, "nom": "nomade", "type": "ssl"})
    assert r.status_code == 201, r.text
    p.tunnel = r.json()["id"]
    async with fabrique()() as s:
        ligne = await s.get(Ressource, p.tunnel)
        sec = {"pilote": "1", "vpn_serveur_id": "pve/101", "endpoint": "203.0.113.2"}
        ligne.secrets = {k: chiffrer(v) for k, v in sec.items()}
        await s.commit()
    return p


async def test_revocation_atteint_la_passerelle(client, passerelle):
    url = f"/v1/vpn/{passerelle.tunnel}"
    for nom in ("alice", "bob"):
        r = await client.post(f"{url}/profils", json={"nom": nom, "utilisateur": nom})
        assert r.status_code == 201, r.text
    r = await client.post(f"{url}/profils", json={"nom": "a;reboot", "utilisateur": "x"})
    assert r.status_code == 422

    # La passerelle ne répond pas : l'appel échoue, le profil ne s'affiche pas révoqué.
    passerelle.panne = True
    assert (await client.delete(f"{url}/profils/alice")).status_code == 424
    profils = (await client.get(url)).json()["profils"]
    assert not any(p.get("revoque") for p in profils)

    passerelle.panne = False
    assert (await client.delete(f"{url}/profils/alice")).status_code == 204
    script = passerelle.scripts[-1]
    assert "for NOM in alice; do" in script and "crl-verify" in script
    assert (await client.get(f"{url}/profils/alice")).status_code == 409
    assert (await client.get(f"{url}/profils/bob")).status_code == 200

    # Renégocier rejoue la liste entière.
    assert (await client.post(f"{url}/renegociation")).status_code == 200
    assert "for NOM in alice; do" in passerelle.scripts[-1]


def test_route_poussee_avec_masque():
    """OpenVPN refuse `route 10.40.0.0/24` : le client se connectait sans joindre l'Espace."""
    attendu = 'push "route 10.40.0.0 255.255.255.0"'
    assert attendu in script_installation("10.40.0.0/24")
    assert attendu in script_revocation(["a"], "10.40.0.0/24")
