"""Ce qui entoure l'émission : refus d'emblée, travail de nuit, entrée dev01, TXT chez OVH."""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from synelia import planification
from synelia.modules.projets import entree_dev01, hote_pve
from synelia.modules.web_ssl import service
from synelia.travaux import local
from synelia_db.modeles import Ressource, Travail
from synelia_db.session import fabrique
from synelia_kernel import erreurs
from synelia_kernel.config import reglages
from synelia_openstack import acme
from synelia_openstack.registrar import RegistrarOvh

V = "/v1/web/ssl"
CORPS = {"hote": "www.exemple.ci", "type": "letsencrypt", "validationDomaine": "dns"}


@pytest.fixture
def reelle(monkeypatch):
    """Une plateforme qui n'est plus simulée, sans autorité ni entrée web configurées."""
    monkeypatch.setattr(reglages(), "fournisseur", "openstack")
    monkeypatch.setattr(entree_dev01, "actif", lambda: False)

    async def _aucune(*_a):
        return None

    monkeypatch.setattr(hote_pve, "pilote_zone", _aucune)


async def _commander(c, **champs) -> dict:
    r = await c.post(V, json={**CORPS, **champs})
    assert r.status_code == 202, r.text
    hote = champs.get("hote", CORPS["hote"])
    return next(f for f in (await c.get(V)).json()["donnees"] if f["hote"] == hote)


async def test_sans_autorite_rien_n_est_dit_actif(client_org, reelle, monkeypatch):
    r = await client_org.post(V, json=CORPS)
    assert r.status_code == 424, r.text
    assert acme.ENV_URL in r.json()["erreur"]["message"]
    assert (await client_org.get(V)).json()["donnees"] == []
    # Une autorité, mais nulle part où poser le certificat.
    monkeypatch.setenv(acme.ENV_URL, "https://127.0.0.1:1/dir")
    r = await client_org.post(V, json=CORPS)
    assert r.status_code == 424, r.text


@pytest.mark.parametrize(
    "champs",
    [
        {"csr": "-----BEGIN CERTIFICATE REQUEST-----"},
        {"hote": "pas un nom"},
        {"hote": "*.exemple.ci", "type": "wildcard", "validationDomaine": "http"},
    ],
)
async def test_commandes_refusees(client_org, champs):
    r = await client_org.post(V, json={**CORPS, **champs})
    assert r.status_code == 422, r.text


async def _vieillir(cid: str, jours: int) -> None:
    async with fabrique()() as s:
        r = (await s.execute(select(Ressource).where(Ressource.id == cid))).scalar_one()
        fin = date.today() + timedelta(days=jours)
        r.donnees = {**r.donnees, "expire": fin.isoformat()}
        await s.commit()


async def test_nuit(client_org, monkeypatch):
    """Renouvelle ce qui finit bientôt, laisse le reste, et dit expiré ce qui l'est."""
    c = client_org
    proche = await _commander(c, hote="proche.ci", renouvellementAuto=True)
    loin = await _commander(c, hote="loin.ci", renouvellementAuto=True)
    manuel = await _commander(c, hote="manuel.ci", renouvellementAuto=False)
    await _vieillir(proche["id"], 10)
    await _vieillir(loin["id"], 40)
    await _vieillir(manuel["id"], -2)

    nuit = datetime.now(UTC).replace(hour=3, minute=5) + timedelta(days=1)
    await planification.passer(nuit - timedelta(days=1))
    await planification.passer(nuit)
    for _ in range(3):  # le travail de nuit en ouvre d'autres
        async with fabrique()() as s:
            ids = await local.reclamer(s, 50)
        for i in ids:
            await local.executer_un(i)

    etats = {f["hote"]: f for f in (await c.get(V)).json()["donnees"]}
    assert date.fromisoformat(etats["proche.ci"]["expire"]) == date.today() + timedelta(days=90)
    assert date.fromisoformat(etats["loin.ci"]["expire"]) == date.today() + timedelta(days=40)
    assert etats["manuel.ci"]["etat"] == "expire"
    async with fabrique()() as s:
        q = select(Travail).where(Travail.type == "web.ssl.renew")
        [t] = (await s.execute(q)).scalars().all()
        assert t.cible_id == proche["id"] and t.org_id == c.org_id and t.statut == "done"


class Edge:
    def __init__(self, monkeypatch, presents: tuple[str, ...] = ()) -> None:
        self.commandes: list[str] = []
        self.fichiers: dict[str, str] = {}
        self.presents = presents
        monkeypatch.setattr(entree_dev01, "_edge_actif", lambda: True)
        monkeypatch.setattr(entree_dev01, "actif", lambda: True)
        monkeypatch.setattr(entree_dev01, "_ssh_hote", self._ssh)
        monkeypatch.setattr(entree_dev01, "_ecrire_hote", self.fichiers.__setitem__)
        monkeypatch.setattr(entree_dev01, "_ecrire_et_recharger", self._vhost)
        self.vhosts: dict[str, str] = {}

    def _ssh(self, commande: str) -> str:
        self.commandes.append(commande)
        return "oui\n" if any(p in commande for p in self.presents) else ""

    def _vhost(self, hote: str, suffixe: str, contenu: str) -> None:
        self.vhosts[hote + suffixe] = contenu


async def test_pose_sur_l_entree_dev01(client_org, monkeypatch):
    """La clé part par SFTP, jamais dans une ligne de commande ; la révocation rend le nom au
    certificat automatique."""
    edge = Edge(monkeypatch)
    monkeypatch.setattr(reglages(), "vps_zone_lb_fip", "192.0.2.10")

    async def _servis(_ctx):
        return {"www.exemple.ci": "heb-1"}

    monkeypatch.setattr(service, "hotes_servis", _servis)
    fiche = await _commander(client_org)
    dossier = "/etc/pki/tls/synelia/www.exemple.ci"
    assert "PRIVATE KEY" in edge.fichiers[f"{dossier}/privkey.pem.neuf"]
    assert "BEGIN CERTIFICATE" in edge.fichiers[f"{dossier}/fullchain.pem.neuf"]
    assert not any("PRIVATE KEY" in c for c in edge.commandes)
    vhost = edge.vhosts["www.exemple.ci-le-ssl"]
    assert f"{dossier}/privkey.pem" in vhost and "http://192.0.2.10:80/" in vhost

    r = await client_org.delete(f"{V}/{fiche['id']}", params={"confirmation": "www.exemple.ci"})
    assert r.status_code == 204, r.text
    assert any("rm -rf" in c and dossier in c for c in edge.commandes)
    assert "/etc/letsencrypt/live/" in edge.vhosts["www.exemple.ci-le-ssl"]


def test_entree_dev01_garde_le_certificat_commande(monkeypatch):
    edge = Edge(monkeypatch, presents=("/etc/pki/tls/synelia/",))
    entree_dev01.emettre_certificat("www.exemple.ci", "192.0.2.10")
    assert "/etc/pki/tls/synelia/" in edge.vhosts["www.exemple.ci-le-ssl"]
    assert not any("certbot" in c for c in edge.commandes)
    entree_dev01.poser_defi("jeton_1", "jeton_1.empreinte")
    assert list(edge.fichiers) == ["/var/www/html/.well-known/acme-challenge/jeton_1"]
    avant = len(edge.commandes)
    entree_dev01.retirer_defi("../../etc; rm")
    assert len(edge.commandes) == avant
    with pytest.raises(erreurs.AppError):
        entree_dev01.installer_certificat("a;b", "c", "k", "192.0.2.10")


def test_txt_chez_ovh(monkeypatch):
    appels = []

    def _requete(_soi, methode, chemin, corps=None, **_k):
        appels.append((methode, chemin, corps))
        return {"id": 42}

    monkeypatch.setattr(RegistrarOvh, "_requete", _requete)
    ovh = RegistrarOvh.__new__(RegistrarOvh)
    assert ovh.poser_txt("exemple.ci", "_acme-challenge", "v") == "42"
    ovh.retirer_txt("exemple.ci", "42")
    assert [a[:2] for a in appels] == [
        ("POST", "/domain/zone/exemple.ci/record"),
        ("POST", "/domain/zone/exemple.ci/refresh"),
        ("DELETE", "/domain/zone/exemple.ci/record/42"),
        ("POST", "/domain/zone/exemple.ci/refresh"),
    ]
    assert appels[0][2]["target"] == "v" and appels[0][2]["fieldType"] == "TXT"
