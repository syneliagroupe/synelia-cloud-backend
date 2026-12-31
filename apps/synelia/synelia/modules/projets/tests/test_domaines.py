"""Domaines applicatifs : vérification DNS, route jusqu'au conteneur, certificat constaté, et un
nom qui n'a qu'un détenteur sur l'entrée partagée. L'entrée et l'hôte sont des faux."""

import json
import shlex
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from synelia_kernel import erreurs
from synelia_testing import inscrire_et_verifier

from synelia.modules.projets import entree_dev01, hote_pve
from synelia.modules.projets import service as s

FIN = datetime(2027, 3, 1, tzinfo=UTC)


async def _service(c, cible="vm", nom="web") -> str:
    r = await c.post(
        "/v1/espaces",
        json={
            "code": f"dom-{nom}",
            "offerId": "offre-espace-pro",
            "site": "ABJ",
            "cidr": "10.10.0.0/16",
            "quota": {"vcpu": 8, "ramGo": 16, "stockageTo": 1},
        },
    )
    assert r.status_code == 202, r.text
    espace = (await c.get("/v1/espaces")).json()["donnees"][0]["id"]
    r = await c.post("/v1/projets", json={"nom": nom, "espaceId": espace, "cible": cible})
    pid = r.json()["id"]
    r = await c.post(
        f"/v1/projets/{pid}/services",
        json={
            "nom": nom,
            "type": "application",
            "environnement": "production",
            "source": {"type": "image", "ref": "nginx:1.29"},
            "portConteneur": 80,
        },
    )
    assert r.json()["statut"] == "done", r.text
    return (await c.get(f"/v1/projets/{pid}/services")).json()[0]["id"]


@pytest.fixture
def entree(monkeypatch):
    """Une entrée dev01 active : ce que le DNS répond, ce qui est posé, ce qui est servi."""
    e = SimpleNamespace(dns={}, poses=[], scripts=[], certificat=("Autorité", FIN))

    def _resoudre(hote, *_a):
        if hote not in e.dns:
            raise OSError("inconnu")
        return [(None, None, None, None, (e.dns[hote], 80))]

    def _lire(hote):
        if not e.certificat:
            raise erreurs.conflit("Aucun certificat valide.", code="certificat_absent")
        return e.certificat

    original = s.executer_sur_hote

    async def _executer(ctx, projet, script):
        e.scripts.append(script)
        return await original(ctx, projet, script)

    from synelia_kernel.config import reglages

    monkeypatch.setattr(reglages(), "domaine_dns_entree_a", "203.0.113.5")
    monkeypatch.setattr(reglages(), "vps_zone_lb_fip", "10.0.0.9")
    monkeypatch.setattr(entree_dev01, "actif", lambda: True)
    monkeypatch.setattr(entree_dev01, "socket", SimpleNamespace(getaddrinfo=_resoudre, AF_INET=2))
    for f in ("publier", "emettre_certificat", "retirer"):
        monkeypatch.setattr(entree_dev01, f, lambda *a, f=f: e.poses.append((f, *a)))
    monkeypatch.setattr(entree_dev01, "lire_certificat", _lire)
    monkeypatch.setattr(s, "executer_sur_hote", _executer)
    return e


@pytest.mark.parametrize("cible", ["vm", "k8s"])
async def test_domaine_mis_en_ligne_puis_retire(client_org, entree, cible):
    c = client_org
    sid = await _service(c, cible)
    hote = "boutique.exemple.ci"
    r = await c.post("/v1/domaines-applicatifs", json={"hote": hote.upper(), "serviceId": sid})
    assert r.status_code == 201, r.text
    d = r.json()
    url = f"/v1/domaines-applicatifs/{d['id']}"
    # Le nom ne pointe pas encore ici : dit tel quel, et rien n'est posé.
    assert d["hote"] == hote and d["verification"]["etat"] == "echec"
    assert d["verification"]["enregistrement"] == {
        "type": "A",
        "nom": hote,
        "valeur": "203.0.113.5",
    }
    assert "ne résout pas" in d["verification"]["detail"] and not entree.poses

    entree.dns[hote] = "203.0.113.5"
    r = await c.post(f"{url}/verification")
    d = r.json()
    assert d["verification"]["etat"] == "ok", d
    assert d["certificat"]["etat"] == "actif" and d["certificat"]["emetteur"] == "Autorité"
    assert d["certificat"]["expire"].startswith("2027-03-01")
    assert [p[:2] for p in entree.poses] == [("publier", hote), ("emettre_certificat", hote)]
    if cible == "vm":
        assert f"Host(`{hote}`)" in entree.scripts[-1] and ":80" in entree.scripts[-1]
        assert entree.poses[0][2] == "10.0.0.9"

    # Le certificat ne se prétend pas actif quand l'entrée n'en sert pas.
    entree.certificat = None
    r = await c.post(f"{url}/certificat")
    assert r.status_code == 202 and r.json()["certificat"]["etat"] == "echec", r.text

    # Changer de nom retire l'ancien et repart de la vérification.
    r = await c.patch(url, json={"hote": "neuf.exemple.ci", "serviceId": sid})
    assert r.status_code == 200, r.text
    assert ("retirer", hote) in entree.poses
    assert r.json()["verification"]["etat"] == "echec"
    r = await c.delete(url, params={"confirmation": "neuf.exemple.ci"})
    assert r.status_code == 204
    assert ("retirer", "neuf.exemple.ci") not in entree.poses  # jamais routé : rien à défaire


async def test_un_nom_n_a_qu_un_detenteur(client_org):
    c = client_org
    sid = await _service(c)
    corps = {"hote": "pris.exemple.ci", "serviceId": sid}
    assert (await c.post("/v1/domaines-applicatifs", json=corps)).status_code == 201
    for hote in (
        "a;id.ci",
        "*.exemple.ci",
        "x`)||Host(`y.ci",
        "nu",
        "svc-1.cloud.dev01.ovh.smile.ci",
    ):
        r = await c.post("/v1/domaines-applicatifs", json={"hote": hote, "serviceId": sid})
        assert r.status_code == 422, hote
    r = await c.post("/v1/domaines-applicatifs", json={**corps, "hote": "b.ci", "chemin": "/`"})
    assert r.status_code == 422

    autre = await inscrire_et_verifier(
        c, "voisin@exemple.ci", "Voisin", "Motdepasse!2026", {"nom": "Voisine", "pays": "CI"}
    )
    entete = {
        "Authorization": f"Bearer {autre['accessToken']}",
        "X-Organisation-Id": autre["organisationActive"],
    }
    c2 = SimpleNamespace(
        get=lambda u, **k: c.get(u, headers=entete, **k),
        post=lambda u, **k: c.post(u, headers=entete, **k),
    )
    sid2 = await _service(c2, nom="voisin")
    r = await c2.post("/v1/domaines-applicatifs", json={**corps, "serviceId": sid2})
    assert r.status_code == 409, r.text


async def test_sans_entree_configuree_rien_n_est_verifie(client_org, monkeypatch):
    sid = await _service(client_org)

    async def _aucune(ctx, projet):
        return s.Entree(manque="Aucune entrée publique n'est configurée sur cette plateforme.")

    monkeypatch.setattr(s, "entree_publique", _aucune)
    r = await client_org.post(
        "/v1/domaines-applicatifs", json={"hote": "a.exemple.ci", "serviceId": sid}
    )
    r = await client_org.post(f"/v1/domaines-applicatifs/{r.json()['id']}/verification")
    assert r.json()["verification"]["etat"] == "echec"
    assert "Aucune entrée" in r.json()["verification"]["detail"]


async def test_entree_proxmox(client_org, entree, monkeypatch):
    """Zone Proxmox : la route va au Traefik de la zone, qui demande lui-même le certificat."""
    c = client_org
    sid = await _service(c)
    zone: dict[str, str] = {"paas_vip": "203.0.113.80/24"}

    async def _zone(ctx):
        return dict(zone)

    async def _ecrire(ctx, maj):
        zone.update(maj)

    async def _pilote(ctx, port):
        return SimpleNamespace(type="proxmox")

    async def _executer(ctx, projet, script):
        entree.scripts.append(script)
        return ""

    async def _ip(ctx, projet):
        return "10.9.0.5"

    monkeypatch.setattr(hote_pve, "_zone", _zone)
    monkeypatch.setattr(hote_pve, "_ecrire_zone", _ecrire)
    monkeypatch.setattr(hote_pve, "pilote_zone", _pilote)
    monkeypatch.setattr(hote_pve, "ip_hote", _ip)
    monkeypatch.setattr(s, "executer_sur_hote", _executer)
    entree.dns["a.exemple.ci"] = "203.0.113.80"
    r = await c.post("/v1/domaines-applicatifs", json={"hote": "a.exemple.ci", "serviceId": sid})
    d = r.json()
    assert d["verification"]["etat"] == "ok" and d["certificat"]["etat"] == "actif", d
    assert zone[f"paas_route_{d['id']}"] == "a.exemple.ci 10.9.0.5"
    assert not entree.poses  # Apache dev01 n'y est pour rien
    r = await c.delete(
        f"/v1/domaines-applicatifs/{d['id']}", params={"confirmation": "a.exemple.ci"}
    )
    assert r.status_code == 204 and zone[f"paas_route_{d['id']}"] == ""
    assert entree.scripts[-1].startswith("rm -f ")


async def test_les_secrets_du_projet_ne_se_relisent_pas(client_org):
    c = client_org
    await _service(c)
    pid = (await c.get("/v1/projets")).json()["donnees"][0]["id"]
    variables = [
        {"cle": "CLE", "valeur": "tres-secret", "secret": True, "environnements": ["production"]},
        {"cle": "LANGUE", "valeur": "fr", "environnements": ["production"]},
    ]
    r = await c.put(f"/v1/projets/{pid}/variables", json={"variables": variables})
    assert r.status_code == 200, r.text
    r = await c.patch(f"/v1/projets/{pid}", json={"nom": "web", "espaceId": ""})
    reponses = [r]
    for url in ("/v1/projets", f"/v1/projets/{pid}", f"/v1/projets/{pid}/variables"):
        reponses.append(await c.get(url))
    for r in reponses:
        assert r.status_code == 200 and "LANGUE" in r.text and "tres-secret" not in r.text


async def test_redirections(client_org, entree):
    """Posées dans la route de l'hôte ; ce qui bouclerait, ou viserait un autre nom, est refusé."""
    c, hote = client_org, "ancien.exemple.ci"
    sid = await _service(c)
    entree.dns[hote] = "203.0.113.5"
    base = {"hote": hote, "serviceId": sid}
    for de, vers in (
        ("/a", "/a/"),
        ("/a", f"https://{hote}/a"),
        ("autre.ci", "/b"),
        ("/a`) || Host(`x", "/b"),
        ("/a", "javascript:x"),
        ("/a", "https://b.ci/$1"),
    ):
        r = await c.post(
            "/v1/domaines-applicatifs", json={**base, "redirections": [{"de": de, "vers": vers}]}
        )
        assert r.status_code == 422, (de, vers, r.text)
    voulues = [{"de": "/a", "vers": "/b"}, {"de": "/", "vers": "https://c.ci/x?y=1", "code": 302}]
    r = await c.post("/v1/domaines-applicatifs", json={**base, "redirections": voulues})
    assert r.status_code == 201, r.text
    d = r.json()
    assert [x["code"] for x in d["redirections"]] == [301, 302]
    route = json.loads(shlex.split(entree.scripts[-1])[2])["http"]
    ident = f"domaine-{d['id']}"
    assert (
        route["routers"][f"{ident}-r0"]["rule"] == f"Host(`{hote}`) && (Path(`/a/`) || Path(`/a`))"
    )
    vers = route["middlewares"][f"{ident}-r0"]["redirectRegex"]
    assert (vers["replacement"], vers["permanent"]) == (f"https://{hote}/b", True)

    r = await c.patch(f"/v1/domaines-applicatifs/{d['id']}", json={**base, "redirections": []})
    assert r.status_code == 200 and r.json()["redirections"] == []
    assert "redirectRegex" not in entree.scripts[-1]


async def test_redirections_refusees_sur_kubernetes(client_org):
    sid = await _service(client_org, "k8s")
    corps = {"hote": "k.exemple.ci", "serviceId": sid, "redirections": [{"de": "/a", "vers": "/b"}]}
    r = await client_org.post("/v1/domaines-applicatifs", json=corps)
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"
