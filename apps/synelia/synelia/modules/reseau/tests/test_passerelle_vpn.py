"""La passerelle VPN d'un Espace, imitée : ce que le portail y exécute, et ce qu'il affiche
quand elle refuse ou quand le site distant ne répond pas."""

import re
from types import SimpleNamespace

import pytest
from synelia.modules.espaces import openvpn
from synelia.modules.reseau import service
from synelia_kernel import erreurs
from synelia_openstack import ipsec
from synelia_openstack.openvpn_cloudinit import script_installation, script_revocation

ESPACE = "espace-demo-abj"
CLE = "une clé partagée de test"


class PasserelleImitee:
    """Exécute « pour de faux » : retient les scripts, joue `swanctl --list-sas`."""

    def __init__(self) -> None:
        self.scripts: list[str] = []
        self.panne = False
        self.poses: set[str] = set()
        self.site_repond = True
        self.supprimee = False

    def creer(self, spec) -> dict[str, str]:
        if self.panne:
            raise erreurs.amont_indisponible("proxmox", "plus de stockage")
        return {"vpn_serveur_id": "pve/101", "vpn_endpoint": "203.0.113.2"}

    def supprimer(self, secrets) -> None:
        self.supprimee = True

    def executer(self, vm_id: str, script: str) -> str:
        if self.panne:
            raise erreurs.amont_indisponible("proxmox", "agent QEMU muet")
        self.scripts.append(script)
        for nom in re.findall(r"^cat >/etc/swanctl/conf.d/(\S+)\.conf", script, re.M):
            self.poses.add(nom)
        for nom in re.findall(r"^: >/etc/swanctl/conf.d/(\S+)\.conf", script, re.M):
            self.poses.discard(nom)
        sas = "".join(
            f"{n}: #1, ESTABLISHED, IKEv2, 1_i* 2_r\n  established 90s ago\n"
            + (f"  {n}: #1, reqid 1, INSTALLED, TUNNEL-in-UDP, ESP:X\n" * self.site_repond)
            for n in sorted(self.poses)
        )
        return "openvpn=active\n" + sas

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

    async def reserver(ctx, espace_id, **champs):
        return SimpleNamespace(id="ip-vpn"), "203.0.113.2/24@203.0.113.1"

    async def rendre(ctx, ip_id):
        p.ip_rendue = ip_id

    monkeypatch.setattr(openvpn, "_pilote_vpn", pilote)
    monkeypatch.setattr(service, "reserver_ip", reserver)
    monkeypatch.setattr(service, "rendre_ip", rendre)
    return p


async def _nomade(client) -> dict:
    r = await client.post("/v1/vpn", json={"espaceId": ESPACE, "nom": "nomade", "type": "ssl"})
    assert r.status_code == 201, r.text
    return r.json()


def _site(**autres) -> dict:
    return {
        "espaceId": ESPACE,
        "nom": "usine",
        "type": "ipsec",
        "passerelleDistante": "198.51.100.7",
        "reseauxAnnonces": ["192.168.50.0/24"],
        "secretPartage": CLE,
        **autres,
    }


async def test_revocation_atteint_la_passerelle(client, passerelle):
    url = f"/v1/vpn/{(await _nomade(client))['id']}"
    for nom in ("alice", "bob"):
        r = await client.post(f"{url}/profils", json={"nom": nom, "utilisateur": nom})
        assert r.status_code == 201, r.text
    r = await client.post(f"{url}/profils", json={"nom": "a;reboot", "utilisateur": "x"})
    assert r.status_code == 422

    # La passerelle ne répond pas : l'appel échoue, le profil ne s'affiche pas révoqué.
    passerelle.panne = True
    assert (await client.delete(f"{url}/profils/alice")).status_code == 424
    t = (await client.get(url)).json()
    assert t["statut"] == "down" and not any(p.get("revoque") for p in t["profils"])

    passerelle.panne = False
    assert (await client.delete(f"{url}/profils/alice")).status_code == 204
    script = passerelle.scripts[-1]
    assert "for NOM in alice; do" in script and "crl-verify" in script
    assert (await client.get(f"{url}/profils/alice")).status_code == 409
    assert (await client.get(f"{url}/profils/bob")).status_code == 200

    # Renégocier rejoue la liste entière.
    r = await client.post(f"{url}/renegociation")
    assert r.status_code == 200 and r.json()["statut"] == "up"
    assert "for NOM in alice; do" in passerelle.scripts[-1]


async def test_tunnel_ipsec_pose_lu_modifie_retire(client, passerelle):
    # Sans passerelle, rien à configurer : refus, et aucune ligne.
    r = await client.post("/v1/vpn", json=_site())
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "passerelle_requise"
    nomade = await _nomade(client)
    assert nomade["statut"] == "up"

    r = await client.post("/v1/vpn", json=_site())
    assert r.status_code == 201 and CLE not in r.text, r.text
    t = r.json()
    url = f"/v1/vpn/{t['id']}"
    assert t["statut"] == "up" and t["derniereNegociation"]
    script = next(s for s in passerelle.scripts if "remote_addrs" in s)
    for attendu in ("remote_addrs = 198.51.100.7", "remote_ts = 192.168.50.0/24", "encap = yes"):
        assert attendu in script

    # L'état vient de la passerelle, dans la fiche comme dans la liste.
    passerelle.site_repond = False
    assert (await client.get(url)).json()["statut"] == "negociation"
    passerelle.poses.clear()
    liste = (await client.get("/v1/vpn")).json()["donnees"]
    assert {x["nom"]: x["statut"] for x in liste} == {"nomade": "up", "usine": "down"}
    passerelle.site_repond = True
    r = await client.post(f"{url}/renegociation")
    assert r.status_code == 200 and r.json()["statut"] == "up"

    # Renommer ne coupe pas ; changer de réseau réécrit la configuration ; refusé, rien ne bouge.
    avant = len([s for s in passerelle.scripts if "remote_addrs" in s])
    corps = _site(nom="usine-2")
    assert (await client.patch(url, json=corps)).json()["nom"] == "usine-2"
    assert len([s for s in passerelle.scripts if "remote_addrs" in s]) == avant
    corps["reseauxAnnonces"] = ["192.168.60.0/24"]
    passerelle.panne = True
    assert (await client.patch(url, json=corps)).status_code == 424
    passerelle.panne = False
    assert (await client.get(url)).json()["reseauxAnnonces"] == ["192.168.50.0/24"]
    r = await client.patch(url, json=corps)
    assert r.json()["reseauxAnnonces"] == ["192.168.60.0/24"], r.text
    assert "remote_ts = 192.168.60.0/24" in passerelle.scripts[-1]

    # Suppression : la passerelle porte encore un tunnel, puis plus.
    sup = {"params": {"confirmation": "nomade"}}
    assert (await client.delete(f"/v1/vpn/{nomade['id']}", **sup)).status_code == 409
    passerelle.panne = True
    r = await client.delete(url, params={"confirmation": "usine-2"})
    assert r.status_code == 424 and (await client.get(url)).status_code == 200
    passerelle.panne = False
    r = await client.delete(url, params={"confirmation": "usine-2"})
    assert r.status_code == 204 and not passerelle.poses
    assert (await client.delete(f"/v1/vpn/{nomade['id']}", **sup)).status_code == 204
    assert passerelle.supprimee
    await _nomade(client)  # la place est libre


async def test_tunnel_ipsec_refuse_ce_qu_il_ne_tiendra_pas(client, passerelle):
    await _nomade(client)
    for champ, valeur in (
        ("passerelleDistante", "x; reboot"),
        ("passerelleDistante", None),
        ("reseauxAnnonces", []),
        ("reseauxAnnonces", ["0.0.0.0/0"]),
        ("reseauxAnnonces", ["192.168.50.0/24}\n"]),
        ("secretPartage", "court"),
    ):
        r = await client.post("/v1/vpn", json=_site(**{champ: valeur}))
        assert r.status_code == 422 and f'"{champ}"' in r.text, (champ, r.text)
    r = await client.post("/v1/vpn", json=_site(propositions={"chiffrement": "DES"}))
    assert r.status_code == 422
    assert (await client.get("/v1/vpn")).json()["pagination"]["total"] == 1


async def test_creation_de_passerelle_en_echec(client, passerelle):
    """Le tunnel ne s'affiche pas établi, l'adresse est rendue, la tâche dit pourquoi."""
    passerelle.panne = True
    t = await _nomade(client)
    assert t["statut"] == "down" and passerelle.ip_rendue == "ip-vpn"
    travaux = (await client.get("/v1/travaux")).json()["donnees"]
    tr = next(x for x in travaux if x["type"] == "network.vpn.create")
    assert tr["statut"] == "failed" and "plus de stockage" in tr["erreur"]["message"]


def test_route_poussee_avec_masque():
    """OpenVPN refuse `route 10.40.0.0/24` : le client se connectait sans joindre l'Espace."""
    attendu = 'push "route 10.40.0.0 255.255.255.0"'
    assert attendu in script_installation("10.40.0.0/24")
    assert attendu in script_revocation(["a"], "10.40.0.0/24")


def test_propositions_ipsec():
    assert ipsec.propositions("AES-256-GCM", "SHA2-384", "group 20") == (
        "aes256gcm16-prfsha384-ecp384",
        "aes256gcm16-ecp384",
    )
    assert ipsec.propositions("AES-128-CBC", "SHA-512", "DH14")[0] == "aes128-sha512-modp2048"
    with pytest.raises(ValueError, match="dhGroupe"):
        ipsec.propositions(None, None, "2")
