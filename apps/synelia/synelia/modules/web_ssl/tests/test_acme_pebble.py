"""Émission de bout en bout contre une vraie autorité ACME de test (Pebble, de Let's Encrypt) et
un vrai Traefik qui lit la configuration du portail. Sans ces binaires dans le PATH, sauté :

    GOBIN=/usr/local/bin go install github.com/letsencrypt/pebble/v2/cmd/pebble@v2.10.3
    GOBIN=/usr/local/bin go install github.com/letsencrypt/pebble/v2/cmd/pebble-challtestsrv@v2.10.3

Traefik : l'archive de https://github.com/traefik/traefik/releases (même version que
`synelia_fournisseurs.proxmox.TRAEFIK`)."""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import ssl
import subprocess
import time
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from types import SimpleNamespace

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from synelia.modules.espaces import service as espaces
from synelia.modules.web_dns import service as web_dns
from synelia.modules.web_ssl import service
from synelia.tests.test_zone_vps_plateforme import ESPACE_ID_TEST, client_zone_vps  # noqa: F401
from synelia.tests.test_zone_web_proxmox import _creer, pve  # noqa: F401
from synelia_db.session import fabrique
from synelia_kernel.config import reglages
from synelia_openstack import acme, courriel_dns

pytestmark = pytest.mark.skipif(
    not (shutil.which("pebble") and shutil.which("pebble-challtestsrv")),
    reason="Pebble absent du PATH",
)

V = "/v1/web/ssl"
EAB = ("kid-1", "zWNDZM6eQGHWpSRTPal5eIUYFTu7EajVIoguysqZ9wG44nMEtx3MUAsUDkMTQ12W")


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _attendre(port: int) -> None:
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"rien n'écoute sur {port}")


def _tls_local(dossier) -> str:
    cle = ec.generate_private_key(ec.SECP256R1())
    nom = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pebble")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(nom)
        .issuer_name(nom)
        .public_key(cle.public_key())
        .serial_number(1)
        .not_valid_before(datetime.now(UTC) - timedelta(days=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False
        )
        .add_extension(x509.BasicConstraints(True, None), True)
        .sign(cle, hashes.SHA256())
    )
    (dossier / "ca.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (dossier / "ca.key").write_bytes(
        cle.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return str(dossier / "ca.pem")


@pytest.fixture
def pebble(tmp_path, monkeypatch):
    """Une autorité ouverte (Let's Encrypt), une qui exige un compte rattaché (commerciale), et
    leur DNS, piloté par `txt`."""
    ca = _tls_local(tmp_path)
    dns, gestion, http = _port(), _port(), _port()
    enfants = [
        subprocess.Popen(
            [
                *("pebble-challtestsrv", "-defaultIPv4", "127.0.0.1", "-defaultIPv6", ""),
                *("-dnsserver", f"127.0.0.1:{dns}", "-management", f"127.0.0.1:{gestion}"),
                *("-http01", "", "-https01", "", "-tlsalpn01", "", "-doh", ""),
            ],
            stdout=subprocess.DEVNULL,
        )
    ]
    env = {"PEBBLE_VA_NOSLEEP": "1", "PEBBLE_AUTHZREUSE": "0", "PATH": "/usr/bin"}
    # Pebble refuse au hasard 5 % des nonces valides ; `acme` réessaie une fois, pas deux : sans
    # cette ligne, le test échouerait de temps en temps.
    env["PEBBLE_WFE_NONCEREJECT"] = "0"
    urls = []
    for i, exige in enumerate((False, True)):
        port, admin = _port(), _port()
        conf = {
            "listenAddress": f"127.0.0.1:{port}",
            "managementListenAddress": f"127.0.0.1:{admin}",
            "certificate": ca,
            "privateKey": str(tmp_path / "ca.key"),
            "httpPort": http,
            "tlsPort": _port(),
            "externalAccountBindingRequired": exige,
            "externalAccountMACKeys": dict([EAB]) if exige else {},
            "retryAfter": {"authz": 1, "order": 1},
        }
        fichier = tmp_path / f"pebble{i}.json"
        fichier.write_text(json.dumps({"pebble": conf}))
        enfants.append(
            subprocess.Popen(
                [
                    *(shutil.which("pebble"), "-config", str(fichier)),
                    *("-dnsserver", f"127.0.0.1:{dns}", "-strict"),
                ],
                env=env,
                stdout=subprocess.DEVNULL,
            )
        )
        urls.append((port, admin))
    try:
        for p in (gestion, *(p for couple in urls for p in couple)):
            _attendre(p)
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", ca)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv(acme.ENV_URL, f"https://127.0.0.1:{urls[0][0]}/dir")
        monkeypatch.setenv(acme.ENV_URL_COMMERCIAL, f"https://127.0.0.1:{urls[1][0]}/dir")
        monkeypatch.setenv(acme.ENV_EAB_KID, EAB[0])
        monkeypatch.setenv(acme.ENV_EAB_HMAC, EAB[1])
        monkeypatch.setenv(courriel_dns.ENV_RESOLVEUR, f"127.0.0.1:{dns}")
        monkeypatch.setattr(service, "PROPAGATION_PAS_S", 0)

        def _admin(chemin: str, i: int = 0) -> httpx.Response:
            contexte = ssl.create_default_context(cafile=ca)
            return httpx.get(f"https://127.0.0.1:{urls[i][1]}{chemin}", verify=contexte)

        def _txt(nom: str, valeur: str) -> None:
            corps = {"host": f"{nom.rstrip('.')}.", "value": valeur}
            httpx.post(f"http://127.0.0.1:{gestion}/set-txt", json=corps).raise_for_status()

        def _oublier(nom: str) -> None:
            corps = {"host": f"{nom.rstrip('.')}."}
            httpx.post(f"http://127.0.0.1:{gestion}/clear-txt", json=corps).raise_for_status()

        yield SimpleNamespace(txt=_txt, oublier=_oublier, admin=_admin, http=http)
    finally:
        for e in enfants:
            e.kill()
            e.wait()


async def _commander(c, hote: str, methode: str = "dns", type_: str = "letsencrypt"):
    r = await c.post(V, json={"hote": hote, "type": type_, "validationDomaine": methode})
    assert r.status_code == 202, r.text
    fiches = (await c.get(V)).json()["donnees"]
    return r.json(), next(f for f in fiches if f["hote"] == hote)


async def _secrets(c, cid: str) -> dict[str, str]:
    async with fabrique()() as s:
        return await service.depot.secrets(SimpleNamespace(session=s), cid, org_id=c.org_id)


def _etat(pebble, chaine: str, i: int = 0) -> str:
    serie = x509.load_pem_x509_certificate(chaine.encode()).serial_number
    return pebble.admin(f"/cert-status-by-serial/{serie:x}", i).json()["Status"]


async def test_zone_du_client_puis_renouvellement_et_revocation(client_org, pebble):
    c = client_org
    travail, fiche = await _commander(c, "www.exterieur.ci")
    cid = fiche["id"]
    assert travail["statut"] == "failed" and fiche["etat"] == "en_emission"
    assert "_acme-challenge.www.exterieur.ci" in travail["erreur"]["message"]

    # La valeur à poser est celle de l'autorité, la même à chaque lecture.
    r1, r2 = [(await c.post(f"{V}/{cid}/validation")).json() for _ in range(2)]
    assert r1["etat"] == "attente" and r1["enregistrement"] == r2["enregistrement"]
    enr = r1["enregistrement"]
    assert enr["nom"] == "_acme-challenge.www.exterieur.ci"
    pebble.txt(enr["nom"], enr["valeur"])
    r = await c.post(f"{V}/{cid}/validation")
    assert r.json()["etat"] == "ok", r.text

    fiche = (await c.get(f"{V}/{cid}")).json()
    sec = await _secrets(c, cid)
    cert = x509.load_pem_x509_certificate(sec["chaine"].encode())
    cle = serialization.load_pem_private_key(sec["cle"].encode(), None)
    assert cert.public_key() == cle.public_key()
    assert fiche["etat"] == "actif" and "Pebble" in fiche["emetteur"]
    assert fiche["expire"] == cert.not_valid_after_utc.date().isoformat()
    assert not sec["commande"] and _etat(pebble, sec["chaine"]) == "Valid"

    # Renouvellement impossible (l'ancienne preuve ne vaut plus) : l'ancien certificat reste.
    r = await c.post(f"{V}/{cid}/renouvellement", json={})
    assert r.json()["statut"] == "rolled_back", r.text
    assert (await c.get(f"{V}/{cid}")).json()["etat"] == "actif"
    apres = await _secrets(c, cid)
    assert apres["chaine"] == sec["chaine"]
    [defi] = json.loads(apres["commande"])["defis"]
    pebble.oublier(defi["nom"])
    pebble.txt(defi["nom"], defi["valeur"])
    r = await c.post(f"{V}/{cid}/renouvellement", json={})
    assert r.json()["statut"] == "done", r.text
    neuf = (await _secrets(c, cid))["chaine"]
    assert neuf != sec["chaine"]

    r = await c.delete(f"{V}/{cid}", params={"confirmation": "www.exterieur.ci"})
    assert r.status_code == 204, r.text
    assert _etat(pebble, neuf) == "Revoked"
    assert (await c.get(f"{V}/{cid}")).json()["etat"] == "revoque"
    await _commander(c, "www.exterieur.ci")  # un nom révoqué se recommande


async def test_preuve_fausse_puis_commande_neuve(client_org, pebble, monkeypatch):
    """L'autorité refuse : sa raison arrive au client, et la reprise ouvre une autre commande."""
    c = client_org
    _, fiche = await _commander(c, "faux.exterieur.ci")
    pebble.txt("_acme-challenge.faux.exterieur.ci", "autre-chose")
    monkeypatch.setattr(acme.AcmeReel, "visible", lambda self, defi: True)
    avant = json.loads((await _secrets(c, fiche["id"]))["commande"])["url"]
    r = (await c.post(f"{V}/{fiche['id']}/validation")).json()
    assert r["etat"] == "echec" and "faux.exterieur.ci" in r["detail"]
    await c.post(f"{V}/{fiche['id']}/validation")
    sec = await _secrets(c, fiche["id"])
    assert not sec["commande"] or json.loads(sec["commande"])["url"] != avant


async def test_joker_commercial_dans_une_zone_geree(client_org, pebble, monkeypatch):
    """Compte rattaché (EAB), deux preuves sous un même nom, publiées et retirées par nous."""
    poses: dict[str, str] = {}

    class Dns(web_dns.DesignateSimule):
        def creer_enregistrement(self, zone_id, nom, type_, valeurs, ttl):
            for v in valeurs:
                pebble.txt(nom, v.strip('"'))
            poses["rs-1"] = nom
            return {"id": "rs-1"}

        def supprimer_enregistrement(self, zone_id, recordset_id):
            pebble.oublier(poses.pop(recordset_id))

    monkeypatch.setattr(web_dns, "amont", Dns)
    c = client_org
    r = await c.post("/v1/web/dns", json={"domaine": "gere.ci"})
    assert r.status_code == 201, r.text
    travail, fiche = await _commander(c, "*.gere.ci", type_="wildcard")
    assert travail["statut"] == "done", travail
    chaine = (await _secrets(c, fiche["id"]))["chaine"]
    cert = x509.load_pem_x509_certificate(chaine.encode())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert set(san.get_values_for_type(x509.DNSName)) == {"*.gere.ci", "gere.ci"}
    assert _etat(pebble, chaine, 1) == "Valid" and not poses


@pytest.mark.skipif(not shutil.which("traefik"), reason="Traefik absent du PATH")
async def test_http_et_pose_sur_l_entree_proxmox(
    client_zone_vps,  # noqa: F811
    pve,  # noqa: F811
    pebble,
    monkeypatch,
    tmp_path,
):
    """L'autorité lit la preuve à travers Traefik, qui sert ensuite le certificat émis."""
    import uvicorn

    c = client_zone_vps
    portail, https = _port(), _port()
    monkeypatch.setattr(reglages(), "url_publique", f"http://127.0.0.1:{portail}")
    _, h = await _creer(c, "client-pve.ci")
    serveur = uvicorn.Server(
        uvicorn.Config(c.transport.app, port=portail, lifespan="off", log_level="warning")
    )
    tache = asyncio.create_task(serveur.serve())
    async with fabrique()() as s:
        ctx = espaces._ctx_amorcage_plateforme(s)
        jeton = (await espaces.depot_plateforme.secrets(ctx, ESPACE_ID_TEST))["paas_jeton"]
    conf = {
        "entryPoints": {
            "tcp-80": {"address": f"127.0.0.1:{pebble.http}"},
            "tcp-443": {"address": f"127.0.0.1:{https}"},
        },
        "providers": {
            "http": {
                "endpoint": f"http://127.0.0.1:{portail}/v1/interne/paas/traefik",
                "pollInterval": "1s",
                "headers": {"Authorization": f"Bearer {jeton}"},
            }
        },
    }
    (tmp_path / "traefik.yml").write_text(json.dumps(conf))
    journal = (tmp_path / "traefik.log").open("w")
    traefik = subprocess.Popen(  # noqa: ASYNC220 — la boucle n'a rien d'autre à faire
        ["traefik", f"--configFile={tmp_path}/traefik.yml"], stdout=journal, stderr=journal
    )

    def _servi() -> bytes:
        contexte = ssl._create_unverified_context()
        with (
            socket.create_connection(("127.0.0.1", https), 5) as brut,
            contexte.wrap_socket(brut, server_hostname="client-pve.ci") as tls,
        ):
            return tls.getpeercert(True) or b""

    async def _devient(attendu: bool, der: bytes) -> bool:
        for _ in range(60):
            if (await asyncio.to_thread(_servi) == der) is attendu:
                return True
            await asyncio.sleep(0.25)
        return False

    try:
        await asyncio.to_thread(_attendre, https)
        async with httpx.AsyncClient(trust_env=False) as nu:
            url = f"http://127.0.0.1:{pebble.http}/.well-known/acme-challenge/{'a' * 32}"
            for _ in range(40):  # première lecture de la configuration
                r = await nu.get(url, headers={"Host": "client-pve.ci"})
                if r.status_code == 200:
                    break
                await asyncio.sleep(0.25)
            assert r.text == acme.reponse_http("a" * 32), r.text

        r = await c.post(
            V, json={"hote": "ailleurs.ci", "type": "letsencrypt", "validationDomaine": "http"}
        )
        assert r.status_code == 422  # HTTP ne prouve que ce que ce client sert ici
        travail, fiche = await _commander(c, "client-pve.ci", "http")
        assert travail["statut"] == "done", travail
        assert fiche["etat"] == "actif" and fiche["hebergementId"] == h["id"]
        chaine = (await _secrets(c, fiche["id"]))["chaine"]
        der = x509.load_pem_x509_certificate(chaine.encode()).public_bytes(
            serialization.Encoding.DER
        )
        assert await _devient(True, der), (tmp_path / "traefik.log").read_text()

        r = await c.delete(f"{V}/{fiche['id']}", params={"confirmation": "client-pve.ci"})
        assert r.status_code == 204, r.text
        assert await _devient(False, der)
    finally:
        traefik.kill()
        traefik.wait()
        journal.close()
        serveur.should_exit = True
        await tache
