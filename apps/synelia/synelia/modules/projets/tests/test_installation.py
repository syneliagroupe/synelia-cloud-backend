"""Modèles d'application et bases : image réelle, volumes, compte, base compagne. L'installation
elle-même se joue sur un vrai Docker avec `tools/lab/modeles.py`."""

import pytest
import yaml
from synelia_kernel import erreurs
from synelia_testing import sur_lab_reel

from synelia.modules.modeles.service import FICHES
from synelia.modules.projets import installation as inst
from synelia.modules.projets import service as s
from synelia.modules.projets.tests.test_projets import _espace, _projet, _projet_vm

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(sur_lab_reel(), reason="installerait de vraies applications"),
]


@pytest.fixture
def piles(monkeypatch) -> list[dict]:
    """Les piles Compose posées, dans l'ordre."""
    posees: list[dict] = []
    original = s.construire_service_stack_vm

    def capturer(*a, **k):
        r = original(*a, **k)
        posees.append(yaml.safe_load(r[0]))
        return r

    monkeypatch.setattr(s, "construire_service_stack_vm", capturer)
    return posees


async def _installer(client, pid: str, slug: str, nom: str = "app", **champs):
    corps = {"nom": nom, "type": "application", "environnement": "production", "modeleSlug": slug}
    return await client.post(f"/v1/projets/{pid}/services", json={**corps, **champs})


async def _services(client, pid: str) -> dict[str, dict]:
    return {x["nom"]: x for x in (await client.get(f"/v1/projets/{pid}/services")).json()}


def test_chaque_modele_a_sa_recette():
    assert {f.slug for f in FICHES} == set(inst.MODELES)
    for f in FICHES:
        modele = inst.MODELES[f.slug]
        assert [v.chemin for v in f.volumes or []] == list(modele.recette.volumes), f.slug
        assert bool(f.dependances) == bool(modele.base), f.slug
        assert f.prixIndicatif > 0
        assert not (modele.image or "x:1").endswith(":latest")


async def test_modele_avec_base(client_org, piles):
    """La base démarre d'abord, les deux gardent leurs données, l'image du client est ignorée et
    seule la machine se paie."""
    pid = (await _projet_vm(client_org, await _espace(client_org)))["id"]
    r = await _installer(
        client_org,
        pid,
        "wordpress",
        "site",
        source={"type": "image", "ref": "synelia/wordpress:1.0"},
        variables=[{"cle": "WORDPRESS_DEBUG", "valeur": "1", "secret": False, "scope": "runtime"}],
    )
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    sv = await _services(client_org, pid)
    assert {x["statut"] for x in sv.values()} == {"running"} and set(sv) == {"site", "site-db"}
    assert sv["site"]["source"]["ref"] == inst.MODELES["wordpress"].image
    # Sur une VM dédiée, la machine se paie ; les services qu'elle porte n'ajoutent rien.
    assert {x["coutMensuel"] for x in sv.values()} == {0}
    fiche = next(f for f in FICHES if f.slug == "wordpress")
    synthese = (await client_org.get("/v1/projets/synthese")).json()
    assert synthese["coutMensuel"] >= fiche.prixIndicatif

    base, app = (next(iter(p["services"].values())) for p in piles)
    assert base["image"] == "mariadb:11.8" and base["volumes"] == ["v0:/var/lib/mysql"]
    assert app["volumes"] == ["v0:/var/www/html"]
    assert piles[1]["volumes"]["v0"]["name"] == f"{app['container_name']}-v0"
    env = dict(x.split("=", 1) for x in app["environment"])
    assert env["WORDPRESS_DB_HOST"] == base["container_name"] and env["WORDPRESS_DEBUG"] == "1"
    assert "MARIADB_PASSWORD=" + env["WORDPRESS_DB_PASSWORD"] in base["environment"]
    # `$` doublé : Compose l'interpolerait avec l'environnement de l'hôte.
    assert "$$_SERVER" in env["WORDPRESS_CONFIG_EXTRA"]

    acces = (
        await client_org.get(f"/v1/projets/{pid}/services/{sv['site']['id']}/identifiants")
    ).json()
    assert acces["utilisateur"] == "admin" and acces["motDePasse"] == env["COMPTE_MOT_DE_PASSE"]

    # Un redémarrage repose la même recette ; la base, déjà en service, n'est pas touchée.
    avant = len(piles)
    await client_org.post(f"/v1/projets/{pid}/services/{sv['site']['id']}/redemarrage")
    assert len(piles) == avant + 1 and piles[-1] == piles[1]


async def test_base_compagne_nom_pris(client_org):
    pid = (await _projet(client_org, await _espace(client_org)))["id"]
    corps = {"nom": "erp-db", "type": "worker", "environnement": "production"}
    await client_org.post(f"/v1/projets/{pid}/services", json=corps)
    r = await _installer(client_org, pid, "odoo", "erp")
    assert r.status_code == 409, r.text
    assert set(await _services(client_org, pid)) == {"erp-db"}


async def test_cadre_applicatif(client_org, piles):
    """Sans code du client, refusé avant toute création ; avec, sa base lui est donnée."""
    pid = (await _projet_vm(client_org, await _espace(client_org)))["id"]
    r = await _installer(client_org, pid, "django")
    assert r.status_code in {400, 422}, r.text
    assert await _services(client_org, pid) == {}
    r = await _installer(
        client_org, pid, "django", source={"type": "image", "ref": "moi/app:1"}, portConteneur=9001
    )
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    app = next(iter(piles[-1]["services"].values()))
    assert app["image"].startswith("moi/app") and "volumes" not in app
    env = dict(x.split("=", 1) for x in app["environment"])
    assert env["PORT"] == "9001" and env["DATABASE_URL"].startswith("postgresql://app:")


async def test_gitlab_sur_vm_dediee_seulement(client_org):
    esp = await _espace(client_org)
    pid = (await _projet(client_org, esp))["id"]
    r = await _installer(client_org, pid, "gitlab")
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte", r.text
    pid = (await _projet_vm(client_org, esp))["id"]
    r = await _installer(client_org, pid, "gitlab")
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text


async def test_vm_du_projet_trop_petite(client_org):
    """La VM naît à la taille des premiers services : un gros modèle ajouté après est refusé."""
    pid = (await _projet_vm(client_org, await _espace(client_org)))["id"]
    corps = {"nom": "web", "type": "application", "environnement": "production"}
    corps |= {"source": {"type": "image", "ref": "nginx:alpine"}}
    await client_org.post(f"/v1/projets/{pid}/services", json=corps)
    r = await _installer(client_org, pid, "odoo", "erp")
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "vm_trop_petite", r.text
    r = await _installer(client_org, pid, "vaultwarden", "coffre")
    assert r.status_code == 202, r.text


async def test_base_moteur_et_version_majeure_figes(client_org, piles):
    pid = (await _projet_vm(client_org, await _espace(client_org)))["id"]
    corps = {"nom": "cache", "type": "base", "environnement": "production", "moteur": "redis"}
    r = await client_org.post(f"/v1/projets/{pid}/services", json=corps)
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    sid = (await _services(client_org, pid))["cache"]["id"]
    url = f"/v1/projets/{pid}/services/{sid}"
    acces = (await client_org.get(f"{url}/identifiants")).json()
    redis = next(iter(piles[0]["services"].values()))
    assert redis["entrypoint"][-2:] == ["--requirepass", acces["motDePasse"]]
    assert acces["utilisateur"] == "default" and acces["uri"].startswith("redis://default:")
    for change, code in (
        ({"moteur": "mysql"}, "moteur_fige"),
        ({"version": "7"}, "version_majeure"),
    ):
        r = await client_org.patch(url, json={**corps, **change})
        assert r.status_code == 409 and r.json()["erreur"]["code"] == code, r.text
    assert (await client_org.patch(url, json={**corps, "version": "8.2"})).status_code == 200


def test_volume_postgres_selon_la_version():
    assert inst.recette_base("postgresql", "17.2", "x").volumes == ("/var/lib/postgresql/data",)
    assert inst.recette_base("postgresql", "18", "x").volumes == ("/var/lib/postgresql",)


def test_gabarit_introuvable():
    assert s.gabarit_vm_projet(1, 2) == s.web_heb.gabarit_pour_palier("starter")
    with pytest.raises(erreurs.AppError):
        s.gabarit_vm_projet(512, 4096)


async def test_tache_planifiee_et_worker(client_org, piles):
    """La commande remplace l'entrée de l'image, le conteneur ne se relance pas de lui-même, et
    un worker connaît sa file."""
    pid = (await _projet_vm(client_org, await _espace(client_org)))["id"]
    for corps in (
        {"type": "cron", "cron": {"expression": "0 2 * * *", "commande": "./purge $JOURS"}},
        {"type": "worker", "file": {"nom": "mails", "concurrence": 4}},
    ):
        r = await client_org.post(
            f"/v1/projets/{pid}/services",
            json={
                "nom": corps["type"],
                "environnement": "production",
                "source": {"type": "image", "ref": "alpine:3.23"},
                **corps,
            },
        )
        assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    tache, worker = (next(iter(p["services"].values())) for p in piles)
    assert tache["restart"] == "no"
    assert tache["entrypoint"] == ["/bin/sh", "-c", "./purge $$JOURS"]
    assert worker["restart"] == "unless-stopped"
    assert set(worker["environment"]) == {"WORKER_QUEUE=mails", "WORKER_CONCURRENCY=4"}

    ids = {n: x["id"] for n, x in (await _services(client_org, pid)).items()}
    r = await client_org.post(f"/v1/projets/{pid}/services/{ids['cron']}/execution")
    assert r.json()["type"] == "projet_service.execution" and r.json()["statut"] == "done"
