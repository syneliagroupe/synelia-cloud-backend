"""Services managés réellement installés : WordPress, PrestaShop, Matomo et Drive, par les
installateurs du Web Cloud. Les commandes envoyées au VPS sont relevées sur l'amont SSH simulé."""

from __future__ import annotations

import pytest
from synelia.modules.services_manages import installation
from synelia.modules.web_hebergement import service as web
from synelia_kernel import erreurs
from synelia_kernel.config import reglages
from synelia_testing import enregistrer_domaine

DOMAINE = "installe.ci"
CAS = {
    "wordpress": ("dedie", "blog", "wordpress:"),
    "prestashop": ("dedie", "boutique", "prestashop/prestashop:"),
    "analytics-web": ("mutualise", "matomo", "matomo:"),
    "drive-pro": ("mutualise", "drive", "nextcloud:"),
}


@pytest.fixture
def vps(monkeypatch):
    """Le VPS : ce qu'on y écrit et exécute. `panne` fait échouer les commandes qui la contiennent."""

    class Vps:
        reel = False
        panne: str | None = None

        def __init__(self) -> None:
            self.fichiers: dict[str, str] = {}
            self.commandes: list[str] = []

        async def ecrire(self, fichiers):
            self.fichiers.update(fichiers)

        async def executer(self, commande):
            self.commandes.append(commande)
            if self.panne and self.panne in commande:
                raise erreurs.amont_indisponible("hébergement (SSH)", "panne voulue")
            return "7.2.1\n" if "docker compose exec" in commande else ""

    v = Vps()

    async def acces(ctx, hebergement_id):
        return v

    async def sans_attendre(_s):
        return None

    monkeypatch.setattr(web, "acces_vps", acces)
    monkeypatch.setattr(web.asyncio, "sleep", sans_attendre)
    monkeypatch.setattr(reglages(), "services_ouverts", sorted(installation.INSTALLABLES))
    return v


async def _heberger(client_org, domaine: str = DOMAINE) -> None:
    await enregistrer_domaine(client_org, domaine)
    r = await client_org.post(
        "/v1/web/hebergements", json={"palier": "pro", "site": "ABJ", "domaine": domaine}
    )
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text


async def _commander(client_org, slug: str, **options):
    fiche = (await client_org.get(f"/v1/catalogue/services/{slug}")).json()
    corps = {
        "catalogSlug": slug,
        "nom": slug,
        "mode": CAS[slug][0],
        "site": "ABJ",
        "palier": fiche["paliers"][0]["code"],
        "domaine": DOMAINE,
        **options,
    }
    return await client_org.post("/v1/services", json=corps)


async def _services(client_org) -> dict[str, dict]:
    return {s["nom"]: s for s in (await client_org.get("/v1/services")).json()["donnees"]}


@pytest.mark.parametrize("slug", sorted(CAS))
async def test_commande_installe_puis_retire(client_org, vps, slug):
    await _heberger(client_org)
    r = await _commander(client_org, slug)
    assert r.status_code == 202, r.text
    assert r.json()["statut"] == "done", r.json()

    hote = f"{CAS[slug][1]}.{DOMAINE}"
    compose = [t for c, t in vps.fichiers.items() if c.endswith("docker-compose.yml")]
    assert len(compose) == 1 and f"image: {CAS[slug][2]}" in compose[0]
    assert any("docker compose up -d" in c for c in vps.commandes)
    # L'application a été interrogée sous son vrai nom avant d'être déclarée en service.
    assert any(c.startswith("curl -f") and f"Host: {hote}" in c for c in vps.commandes)

    s = (await _services(client_org))[slug]
    assert s["statut"] == "operationnel"
    assert (s["domaine"], s["urlNative"]) == (hote, f"https://{hote}")
    r = await client_org.post(f"/v1/services/{s['id']}/ouverture")
    assert r.json()["url"] == f"https://{hote}/"

    # Même objet que dans le Web Cloud, et l'hôte n'est vendu qu'une fois.
    liste = "/v1/web/drive" if slug == "drive-pro" else "/v1/web/sites"
    assert [x["hote"] for x in (await client_org.get(liste)).json()["donnees"]] == [hote]
    assert (await _commander(client_org, slug, nom="bis")).status_code == 409

    r = await client_org.get(f"/v1/services/{s['id']}/identifiants-admin")
    if slug in {"prestashop", "drive-pro"}:
        assert r.status_code == 200 and r.json()["motDePasse"] in compose[0], r.text
        if slug == "prestashop":
            dossier = r.json()["url"].rstrip("/").rsplit("/", 1)[1]
            assert f"PS_FOLDER_ADMIN={dossier}" in compose[0] and dossier != "admin"
    else:
        assert r.status_code == 404

    # La version affichée est celle du conteneur, et aucune autre n'est proposée.
    assert s["version"].endswith(" 7.2.1")
    versions = (await client_org.get(f"/v1/services/{s['id']}/versions")).json()
    assert [v["statut"] for v in versions] == ["courante"]

    # Ce qui ne toucherait que la ligne en base est refusé ; le nom, lui, n'est qu'une ligne.
    base = f"/v1/services/{s['id']}"
    for methode, chemin, corps in (
        ("POST", "/mise-a-jour", {}),
        ("POST", "/versions/rollback", {"confirmation": slug}),
        ("PUT", "/configuration", {"valeurs": {}}),
        ("PUT", "/sso", {"actif": True}),
        ("POST", "/sieges", {"userId": "u1"}),
        ("POST", "/export", {"perimetre": ["donnees"]}),
        ("PATCH", "", {"palier": "business"}),
    ):
        r = await client_org.request(methode, base + chemin, json=corps)
        assert r.status_code == 422, (methode, chemin, r.text)
        assert r.json()["erreur"]["code"] == "non_porte", (methode, chemin, r.text)
    assert (await client_org.patch(base, json={"nom": slug})).status_code == 200

    r = await client_org.delete(f"/v1/services/{s['id']}", params={"confirmation": slug})
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    assert any("docker compose down -v" in c for c in vps.commandes)
    assert (await client_org.get(liste)).json()["donnees"] == []
    assert slug not in await _services(client_org)


@pytest.mark.parametrize("slug", ["prestashop", "drive-pro"])
@pytest.mark.parametrize("panne", ["docker compose up", "curl", "127.0.0.1/admin-"])
async def test_installation_ratee_est_defaite_puis_relancee(client_org, vps, slug, panne):
    if slug != "prestashop" and "admin-" in panne:
        pytest.skip("seul PrestaShop a un dossier d'administration à lui")
    await _heberger(client_org)
    vps.panne = panne
    r = await _commander(client_org, slug)
    travail = r.json()
    assert r.status_code == 202 and travail["statut"] == "rolled_back", travail
    assert any("docker compose down -v" in c for c in vps.commandes)
    s = (await _services(client_org))[slug]
    assert s["statut"] == "erreur"
    r = await client_org.get(f"/v1/services/{s['id']}/identifiants-admin")
    assert r.status_code == 409

    vps.panne = None
    r = await client_org.post(f"/v1/travaux/{travail['id']}/relance")
    assert r.status_code in (200, 202) and r.json()["statut"] == "done", r.text
    assert (await _services(client_org))[slug]["statut"] == "operationnel"


async def test_commande_sans_hebergement_refusee(client_org, vps):
    for domaine in (None, "sans-hebergement.ci"):
        r = await _commander(client_org, "wordpress", domaine=domaine)
        assert r.status_code == 409, r.text
        assert r.json()["erreur"]["code"] == "hebergement_requis"
    assert "wordpress" not in await _services(client_org)
    assert vps.commandes == []


async def test_sieges_au_dela_du_palier_refuses(client_org, vps):
    await _heberger(client_org)
    r = await _commander(client_org, "drive-pro", sieges=11)
    assert r.status_code == 402, r.text
    assert (await client_org.get("/v1/web/drive")).json()["donnees"] == []


async def test_option_non_appliquee_refusee(client_org, vps):
    await _heberger(client_org)
    r = await _commander(client_org, "wordpress", sso=True)
    assert r.status_code == 422 and "sso" in r.json()["erreur"]["message"], r.text


async def test_resiliation_apres_retrait_depuis_le_web_cloud(client_org, vps):
    await _heberger(client_org)
    assert (await _commander(client_org, "wordpress")).json()["statut"] == "done"
    site = (await client_org.get("/v1/web/sites")).json()["donnees"][0]
    r = await client_org.delete(
        f"/v1/web/sites/{site['id']}", params={"confirmation": site["hote"]}
    )
    assert r.json()["statut"] == "done", r.text
    sid = (await _services(client_org))["wordpress"]["id"]
    r = await client_org.delete(f"/v1/services/{sid}", params={"confirmation": "wordpress"})
    assert r.json()["statut"] == "done", r.text


async def test_demo_simulee_sans_hebergement(client_org, monkeypatch):
    monkeypatch.setattr(reglages(), "simuler_socles", True)
    r = await _commander(client_org, "wordpress", domaine=None)
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text


async def test_site_pose_depuis_le_web_cloud_attend_que_l_application_reponde(client_org, vps):
    await _heberger(client_org)
    hid = (await client_org.get("/v1/web/hebergements")).json()["donnees"][0]["id"]
    corps = {"hebergementId": hid, "site": {"hote": f"moodle.{DOMAINE}", "type": "php"}}
    vps.panne = "curl"
    r = await client_org.post("/v1/web/sites", json=corps)
    assert r.json()["statut"] == "rolled_back", r.json()
    vps.panne = None
    assert (await client_org.post("/v1/web/sites", json=corps)).json()["statut"] == "done"
