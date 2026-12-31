"""Déploiements : étapes réelles, retour arrière, promotion, approbation, analyse, journaux.

Le socle est simulé ; l'hôte Docker est remplacé par un faux qui note les scripts et répond ce
que répondrait le vrai (`@empreinte`, `@commit`, sortie de Trivy)."""

import pytest
from synelia.modules.deploiements import scripts
from synelia.modules.projets import service as projets
from synelia_kernel import erreurs
from synelia_testing import inscrire_et_verifier

SHA = "a" * 64
COMMIT = "0123456789abcdef0123456789abcdef01234567"


class FauxDocker:
    def __init__(self) -> None:
        self.scripts: list[str] = []
        self.installees: list[str] = []
        self.trivy = ""
        self.en_panne: set[str] = set()  # images qui ne tiennent pas

    async def executer(self, ctx, projet, script):
        self.scripts.append(script)
        if script.startswith("docker pull"):
            depot = script.split()[3].strip("'").split("@")[0].split(":")[0]
            return f"@empreinte {depot}@sha256:{SHA}\n"
        if "git fetch" in script:
            return f"@commit {COMMIT}\n@message feat: accueil\nétape 1\nétape 2\n"
        if "trivy" in script:
            return f"{self.trivy}\n@analyse ok\n"
        if "docker inspect" in script and self.installees[-1] in self.en_panne:
            raise erreurs.amont_indisponible("projet", "Le conteneur ne reste pas démarré.")
        return ""

    async def installer(self, ctx, service, projet, image):
        self.installees.append(image)


@pytest.fixture
def docker(monkeypatch):
    faux = FauxDocker()
    monkeypatch.setattr(projets, "executer_sur_hote", faux.executer)
    monkeypatch.setattr(projets, "_installer_service_vm", faux.installer)
    return faux


async def _projet(client_org, cible="vm") -> str:
    r = await client_org.post(
        "/v1/espaces",
        json={
            "code": "deploiements",
            "offerId": "offre-espace-pro",
            "site": "ABJ",
            "cidr": "10.10.0.0/16",
            "quota": {"vcpu": 32, "ramGo": 64, "stockageTo": 4},
        },
    )
    assert r.status_code == 202, r.text
    espace = (await client_org.get("/v1/espaces")).json()["donnees"][0]["id"]
    r = await client_org.post(
        "/v1/projets", json={"nom": "Site", "espaceId": espace, "cible": cible}
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _service(
    client_org, pid, source=None, nom="web", type_="application"
) -> tuple[dict, dict]:
    """(travail, service)"""
    r = await client_org.post(
        f"/v1/projets/{pid}/services",
        json={
            "nom": nom,
            "type": type_,
            "environnement": "production",
            "ressources": {"cpu": 1, "ramMo": 512, "diskGo": 10},
            "source": source or {"type": "image", "ref": "nginx:1.27"},
        },
    )
    assert r.status_code == 202, r.text
    services = (await client_org.get(f"/v1/projets/{pid}/services")).json()
    return r.json(), next(s for s in services if s["nom"] == nom)


async def _deploiements(client_org, **params) -> list[dict]:
    r = await client_org.get("/v1/deploiements", params=params)
    assert r.status_code == 200, r.text
    return sorted(r.json()["donnees"], key=lambda d: d["startedAt"])


async def _deployer(client_org, env_id, attendu=202, **corps) -> dict:
    r = await client_org.post("/v1/deploiements", json={"envId": env_id, **corps})
    assert r.status_code == attendu, r.text
    return r.json()


async def _autre_approbateur(client_org, *, email: str = "co-approbateur@test-client.ci") -> str:
    """Inscrit un second `org_admin` dans l'organisation de `client_org` et renvoie son jeton
    d'accès — un véritable second principal, distinct de l'auteur des déploiements créés par
    `client_org`, pour les scénarios d'approbation à quatre yeux."""
    session = await inscrire_et_verifier(client_org, email, "Co Approbateur", "CoApprob!2026")
    r = await client_org.post(
        "/v1/membres",
        json={"userId": session["utilisateur"]["id"], "role": "org_admin", "scopeType": "org"},
        headers={"X-Organisation-Id": client_org.org_id},
    )
    assert r.status_code == 201, r.text
    return session["accessToken"]


async def test_creation_d_un_service_inscrit_un_deploiement(client_org, docker):
    pid = await _projet(client_org)
    travail, svc = await _service(client_org, pid)
    assert travail["statut"] == "done", travail
    (d,) = await _deploiements(client_org, appId=svc["id"])
    assert svc["appId"] == svc["id"] and svc["statut"] == "running"
    assert d["statut"] == "live" and d["version"] == "nginx:1.27"
    assert [(e["nom"], e["statut"]) for e in d["etapes"]] == [
        ("provision", "ok"),
        ("build", "ok"),
        ("scan", "ok"),
        ("deploy", "ok"),
    ]
    assert docker.installees == [f"nginx@sha256:{SHA}"]  # épinglée, pas l'étiquette mobile

    # Un redémarrage remet la même version, sans nouveau déploiement.
    r = await client_org.post(f"/v1/projets/{pid}/services/{svc['id']}/redemarrage")
    assert r.json()["statut"] == "done"
    assert docker.installees == [f"nginx@sha256:{SHA}"] * 2
    assert len(await _deploiements(client_org)) == 1

    # Changer la source, puis redémarrer : c'est un déploiement.
    r = await client_org.patch(
        f"/v1/projets/{pid}/services/{svc['id']}",
        json={
            "nom": "web",
            "type": "application",
            "environnement": "production",
            "source": {"type": "image", "ref": "httpd:2.4"},
        },
    )
    assert r.status_code == 200, r.text
    await client_org.post(f"/v1/projets/{pid}/services/{svc['id']}/redemarrage")
    assert [d["version"] for d in await _deploiements(client_org)] == ["nginx:1.27", "httpd:2.4"]


async def test_construction_depuis_git_journaux_et_retour_arriere(client_org, docker):
    pid = await _projet(client_org)
    await client_org.put(
        f"/v1/projets/{pid}/variables",
        json={
            "variables": [
                {
                    "cle": "API",
                    "valeur": "l'url $(id)",
                    "portee": "build",
                    "environnements": ["production"],
                }
            ]
        },
    )
    source = {"type": "git", "ref": "https://github.com/acme/site", "branche": "main"}
    _, svc = await _service(client_org, pid, source)
    (d1,) = await _deploiements(client_org)
    image1 = f"{projets.depot_images(svc['id'])}:{d1['id']}"
    assert d1["statut"] == "live" and d1["version"] == COMMIT[:7] and d1["commit"] == COMMIT
    assert d1["commitMessage"] == "feat: accueil" and docker.installees == [image1]
    construction = next(x for x in docker.scripts if "git fetch" in x)
    assert "https://github.com/acme/site main" in construction
    assert """--build-arg 'API=l'"'"'url $(id)'""" in construction

    r = await client_org.get(f"/v1/deploiements/{d1['id']}/journaux", params={"etape": "build"})
    assert [x["message"] for x in r.json()["lignes"]][:2] == ["étape 1", "étape 2"]

    r = await client_org.post(f"/v1/deploiements/{d1['id']}/rollback", json={})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "rien_a_annuler"

    d2 = await _deployer(client_org, d1["envId"], branche="v2")
    assert d2["statut"] == "live" and docker.installees[-1] != image1
    r = await client_org.post(f"/v1/deploiements/{d1['id']}/rollback", json={})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "pas_en_service"
    r = await client_org.post(
        f"/v1/deploiements/{d2['id']}/rollback", json={"versionCible": "jamais-vue"}
    )
    assert r.status_code == 409

    constructions = sum("git fetch" in x for x in docker.scripts)
    r = await client_org.post(f"/v1/deploiements/{d2['id']}/rollback", json={})
    assert r.status_code == 202 and r.json()["statut"] == "rolled_back", r.text
    assert docker.installees[-1] == image1  # l'image d'avant, réellement remise
    assert sum("git fetch" in x for x in docker.scripts) == constructions  # rien reconstruit
    r = await client_org.get("/v1/travaux", params={"type": "app.rollback"})
    assert [t["statut"] for t in r.json()["donnees"]] == ["done"]


async def test_mauvaise_version_la_precedente_est_remise(client_org, docker):
    pid = await _projet(client_org)
    _, svc = await _service(client_org, pid)
    (d1,) = await _deploiements(client_org)
    docker.en_panne = {f"casse@sha256:{SHA}"}
    d2 = await _deployer(client_org, d1["envId"], image="casse:1")
    assert d2["statut"] == "failed" and d2["etapes"][-1]["statut"] == "failed"
    assert "précédente a été remise" in d2["etapes"][-1]["detail"]
    assert docker.installees[-1] == f"nginx@sha256:{SHA}"
    r = await client_org.get(f"/v1/projets/{pid}/services/{svc['id']}")
    assert r.json()["statut"] == "running" and r.json()["source"]["ref"] == "nginx:1.27"
    r = await client_org.get("/v1/travaux", params={"type": "app.deploy"})
    assert r.json()["donnees"][0]["statut"] == "rolled_back"

    # Première version en panne : rien à remettre, le service est en échec et le dit.
    docker.en_panne.add(f"kaput@sha256:{SHA}")
    travail, svc = await _service(client_org, pid, {"type": "image", "ref": "kaput:1"}, "autre")
    assert travail["statut"] == "failed" and svc["statut"] == "failed"


@pytest.mark.parametrize("pendant", ["trivy", "docker inspect"])
async def test_annulation_en_cours_de_route(client_org, docker, monkeypatch, pendant):
    """Annulé avant la mise en service, rien ne bouge ; annulé juste après, la version
    précédente revient. Le déploiement ne reste jamais « en cours »."""
    from sqlalchemy import select
    from synelia.travaux import moteur
    from synelia_db.modeles import Travail

    pid = await _projet(client_org)
    _, svc = await _service(client_org, pid)
    (d1,) = await _deploiements(client_org)
    original, fait = docker.executer, []

    async def _executer(ctx, projet, script):
        if pendant in script and not fait:
            fait.append(1)
            q = select(Travail).where(Travail.type == "app.deploy", Travail.statut == "running")
            await moteur.annuler(ctx, (await ctx.session.execute(q)).scalar_one())
        return await original(ctx, projet, script)

    monkeypatch.setattr(projets, "executer_sur_hote", _executer)
    d2 = await _deployer(client_org, d1["envId"], image="httpd:2.4")
    d2 = (await client_org.get(f"/v1/deploiements/{d2['id']}")).json()
    assert d2["statut"] == "failed", d2
    assert not {e["statut"] for e in d2["etapes"]} & {"pending", "running"}
    assert docker.installees[-1] == f"nginx@sha256:{SHA}"
    r = await client_org.get(f"/v1/projets/{pid}/services/{svc['id']}")
    assert r.json()["statut"] == "running"
    r = await client_org.get("/v1/travaux", params={"type": "app.deploy"})
    assert r.json()["donnees"][0]["statut"] == "rolled_back"


async def test_analyse_bloque_les_critiques_corrigeables(client_org, docker):
    pid = await _projet(client_org)
    await _service(client_org, pid)
    (d1,) = await _deploiements(client_org)
    docker.trivy = (
        "CRITICAL|CVE-2026-1|openssl|3.0|3.1|Dépassement | de tampon\nHIGH|CVE-2026-2|zlib|1.2||"
    )
    avant = len(docker.installees)
    d = await _deployer(client_org, d1["envId"], image="nginx:1.28")
    assert d["statut"] == "failed" and len(docker.installees) == avant
    assert [e["statut"] for e in d["etapes"]] == ["ok", "ok", "failed", "pending"]
    assert [f["severite"] for f in d["findings"]] == ["eleve", "moyen"]
    assert d["findings"][0]["detail"] == "Dépassement | de tampon"
    assert d["findings"][0]["correctif"]["libelle"] == "Passer à 3.1"
    assert "correctif" not in d["findings"][1]

    d = await _deployer(client_org, d1["envId"], image="nginx:1.28", ignorerScan=True)
    assert d["statut"] == "live" and d["etapes"][2]["detail"].startswith("1 critique(s)")


def test_analyse_jamais_annoncee_sans_avoir_tourne():
    assert scripts.lire_analyse("") is None
    assert scripts.lire_analyse("@analyse ok") == (
        [],
        "Aucune vulnérabilité moyenne ou plus grave",
        0,
    )


def test_epingler_garde_le_depot_demande():
    vus = [f"autre/nginx@sha256:{SHA}", f"nginx@sha256:{SHA}"]
    assert scripts.epingler("docker.io/library/nginx:1.27", vus) == vus[1]
    assert scripts.epingler("registre:5000/x:1", [f"registre:5000/x@sha256:{SHA}"]).startswith(
        "registre:5000/x@"
    )
    assert scripts.epingler("nginx:1.27", []) == "nginx:1.27"


async def test_approbation_gel_et_promotion(client_org, docker):
    pid = await _projet(client_org)
    await _service(client_org, pid)
    await _service(client_org, pid, nom="web-prod")
    dev, prod = await _deploiements(client_org)

    r = await client_org.patch(
        f"/v1/environnements/{prod['envId']}",
        json={"nom": "production", "protection": {"approbationRequise": True}},
    )
    assert r.status_code == 200, r.text
    # La promotion passe par la même barrière qu'un déploiement direct.
    r = await client_org.post(
        f"/v1/deploiements/{dev['id']}/promotion", json={"envCibleId": prod["envId"]}
    )
    assert r.status_code == 202 and r.json()["statut"] == "queued", r.text
    d = r.json()
    r = await client_org.post(
        f"/v1/deploiements/{d['id']}/approbation", json={"decision": "approuver"}
    )
    assert r.status_code == 403 and r.json()["erreur"]["code"] == "auto_approbation_interdite"

    entete = {"Authorization": f"Bearer {await _autre_approbateur(client_org)}"}
    r = await client_org.post(
        f"/v1/deploiements/{d['id']}/approbation", json={"decision": "approuver"}, headers=entete
    )
    assert r.status_code == 200 and r.json()["statut"] == "live", r.text
    assert r.json()["version"] == dev["version"]
    r = await client_org.post(
        f"/v1/deploiements/{d['id']}/approbation", json={"decision": "approuver"}, headers=entete
    )
    assert r.status_code == 409

    # Redémarrer avec une autre source ne contourne pas l'approbation.
    await client_org.patch(
        f"/v1/projets/{pid}/services/{prod['appId']}",
        json={
            "nom": "web-prod",
            "type": "application",
            "environnement": "production",
            "source": {"type": "image", "ref": "httpd:2.4"},
        },
    )
    r = await client_org.post(f"/v1/projets/{pid}/services/{prod['appId']}/redemarrage")
    assert r.json()["statut"] == "failed" and "approbation" in r.json()["erreur"]["message"]

    r = await client_org.patch(
        f"/v1/environnements/{dev['envId']}",
        json={"nom": "production", "protection": {"gelJusquau": "2099-01-01T00:00:00Z"}},
    )
    assert r.status_code == 200, r.text
    r = await _deployer(client_org, dev["envId"], attendu=409, image="nginx:1.28")
    assert r["erreur"]["code"] == "environnement_gele"


async def test_environnements(client_org, docker):
    r = await client_org.post("/v1/environnements", json={"nom": "autonome"})
    assert r.status_code == 201, r.text
    env = r.json()["id"]
    r = await _deployer(client_org, env, attendu=409, image="nginx:1.27")
    assert r["erreur"]["code"] == "environnement_sans_service"
    r = await client_org.delete(f"/v1/environnements/{env}", params={"confirmation": "autonome"})
    assert r.status_code == 202

    pid = await _projet(client_org)
    _, svc = await _service(client_org, pid)
    (d,) = await _deploiements(client_org)
    r = await client_org.post("/v1/environnements", json={"nom": "x", "appId": svc["id"]})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "environnement_existant"
    r = await client_org.delete(
        f"/v1/environnements/{d['envId']}", params={"confirmation": "production"}
    )
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "environnement_utilise"
    r = await client_org.delete(
        f"/v1/projets/{pid}/services/{svc['id']}", params={"confirmation": "web"}
    )
    assert r.json()["statut"] == "done", r.text
    assert (await client_org.get(f"/v1/environnements/{d['envId']}")).status_code == 404


async def test_ce_qui_n_existe_pas_est_refuse(client_org, docker):
    pid = await _projet(client_org)
    await _service(client_org, pid)
    (d,) = await _deploiements(client_org)
    r = await _deployer(client_org, d["envId"], attendu=422, image="nginx", strategie="canari")
    assert r["erreur"]["code"] == "non_porte"
    r = await client_org.post(f"/v1/deploiements/{d['id']}/canari", json={"action": "avancer"})
    assert r.status_code == 422
    r = await client_org.post("/v1/environnements", json={"nom": "c", "strategie": "blue_green"})
    assert r.status_code == 422
    for image in ("localhost/synelia/svc-autre:1", "-v/:/h", "nginx\nprivileged: true", "a;id"):
        await _deployer(client_org, d["envId"], attendu=422, image=image)
    for ref in ("http://x.ci/a", "https://jeton@github.com/a/b", "--upload-pack=id", "file:///etc"):
        r = await client_org.post(
            f"/v1/projets/{pid}/services",
            json={
                "nom": "g",
                "type": "application",
                "environnement": "production",
                "source": {"type": "git", "ref": ref},
            },
        )
        assert r.status_code == 422, ref


async def test_kubernetes_sans_construction_ni_analyse_annoncees(client_org, monkeypatch):
    from synelia_openstack.k8s_workload import K8sWorkloadSimule

    vues: list[str] = []

    def _appliquer(self, ns, nom, image, **kw):
        vues.append(image)

    monkeypatch.setattr(K8sWorkloadSimule, "appliquer_deployment", _appliquer)
    monkeypatch.setattr(
        K8sWorkloadSimule,
        "attendre_deployment",
        lambda *a, **k: f"docker.io/library/nginx@sha256:{SHA}",
    )
    pid = await _projet(client_org, "k8s")
    await _service(client_org, pid)
    (d1,) = await _deploiements(client_org)
    assert [e["nom"] for e in d1["etapes"]] == ["provision", "deploy"]
    d2 = await _deployer(client_org, d1["envId"], image="httpd:2.4")
    r = await client_org.post(f"/v1/deploiements/{d2['id']}/rollback", json={})
    assert r.json()["statut"] == "rolled_back"
    assert vues == ["nginx:1.27", "httpd:2.4", f"docker.io/library/nginx@sha256:{SHA}"]

    r = await client_org.post(
        f"/v1/projets/{pid}/services",
        json={
            "nom": "g",
            "type": "application",
            "environnement": "production",
            "source": {"type": "git", "ref": "https://github.com/acme/site"},
        },
    )
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"


async def test_branches_sans_token(client_org):
    r = await client_org.get(
        "/v1/depots/branches",
        params={"provider": "github", "url": "https://github.com/acme/app-deploy"},
    )
    assert r.status_code == 424, r.text
    corps = r.json()
    assert corps["erreur"]["code"] == "amont_indisponible"
