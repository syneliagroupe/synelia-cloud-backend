import pytest
from synelia_db.modeles import Ressource
from synelia_db.session import fabrique
from synelia_testing import ignorer_si_fip_epuise

pytestmark = pytest.mark.anyio


async def _espace(client_org, code="projet-abj"):
    r = await client_org.post(
        "/v1/espaces",
        json={
            "code": code,
            "offerId": "offre-espace-pro",
            "site": "ABJ",
            "cidr": "10.10.0.0/16",
            "quota": {"vcpu": 32, "ramGo": 64, "stockageTo": 4},
        },
    )
    assert r.status_code == 202, r.text
    r = await client_org.get("/v1/espaces")
    return r.json()["donnees"][0]["id"]


async def _projet(client_org, espace_id, nom="Blog"):
    r = await client_org.post(
        "/v1/projets", json={"nom": nom, "description": "Blog d'équipe", "espaceId": espace_id}
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _service(client_org, projet_id, nom="web", type_="application"):
    r = await client_org.post(
        f"/v1/projets/{projet_id}/services",
        json={
            "nom": nom,
            "type": type_,
            "environnement": "production",
            "ressources": {"cpu": 1, "ramMo": 1024, "diskGo": 10},
        },
    )
    assert r.status_code == 202, r.text
    return r


async def test_cycle_projet(client_org):
    espace_id = await _espace(client_org)
    await _projet(client_org, espace_id, "CRM")

    r = await client_org.get("/v1/projets")
    assert r.status_code == 200 and len(r.json()["donnees"]) == 1
    pid = r.json()["donnees"][0]["id"]

    r = await client_org.get(f"/v1/projets/{pid}")
    assert r.status_code == 200 and r.json()["nom"] == "CRM"

    r = await client_org.post("/v1/projets", json={"nom": "CRM", "espaceId": espace_id})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "nom_deja_pris"

    r = await client_org.patch(f"/v1/projets/{pid}", json={"nom": "CRM 2", "espaceId": espace_id})
    assert r.status_code == 200 and r.json()["nom"] == "CRM 2"

    # `etiquettes` et `clusterId` sont documentés comme modifiables dans `ProjetCreation`
    # (seul `cible` est explicitement ignoré en modification) : une régression avait
    # laissé `modifier_projet` les lire sans jamais les appliquer.
    r = await client_org.patch(
        f"/v1/projets/{pid}",
        json={
            "nom": "CRM 2",
            "espaceId": espace_id,
            "etiquettes": ["qa", "test"],
            "clusterId": "cluster-abc",
        },
    )
    assert r.status_code == 200
    assert r.json()["etiquettes"] == ["qa", "test"]
    assert r.json()["clusterId"] == "cluster-abc"

    r = await client_org.delete(f"/v1/projets/{pid}", params={"confirmation": "mauvais"})
    assert r.status_code == 422

    r = await client_org.delete(f"/v1/projets/{pid}", params={"confirmation": "CRM 2"})
    assert r.status_code == 202
    r = await client_org.get("/v1/projets")
    assert r.json()["pagination"]["total"] == 0


async def test_synthese_projets(client_org):
    espace_id = await _espace(client_org)
    await _projet(client_org, espace_id, "Espace")
    r = await client_org.get("/v1/projets/synthese")
    assert r.status_code == 200
    corps = r.json()
    assert corps["projets"] == 1 and corps["services"] == 0
    assert isinstance(corps["coutMensuel"], int)


async def test_cycle_service(client_org):
    espace_id = await _espace(client_org)
    projet = await _projet(client_org, espace_id)
    pid = projet["id"]

    r = await _service(client_org, pid, "front", "application")
    travail = r.json()
    assert travail["statut"] == "done" and all(t["statut"] == "ok" for t in travail["taches"])

    r = await client_org.get(f"/v1/projets/{pid}/services")
    assert r.status_code == 200 and len(r.json()) == 1

    sid = r.json()[0]["id"]
    r = await client_org.get(f"/v1/projets/{pid}/services/{sid}")
    # Sans `source`, il n'y a rien de réel à exécuter : le service reste `stopped`
    # plutôt que d'afficher un faux « running » (cf. `image_service`).
    assert r.status_code == 200 and r.json()["statut"] == "stopped"

    r = await client_org.patch(
        f"/v1/projets/{pid}/services/{sid}",
        json={
            "nom": "front",
            "type": "application",
            "environnement": "production",
            "ressources": {"cpu": 2, "ramMo": 2048, "diskGo": 20},
        },
    )
    assert r.status_code == 200 and r.json()["ressources"]["cpu"] == 2

    r = await client_org.post(f"/v1/projets/{pid}/services/{sid}/arret")
    assert r.status_code == 202
    r = await client_org.get(f"/v1/projets/{pid}/services/{sid}")
    assert r.json()["statut"] == "stopped"

    r = await client_org.post(f"/v1/projets/{pid}/services/{sid}/demarrage")
    assert r.status_code == 202

    r = await client_org.post(f"/v1/projets/{pid}/services/{sid}/redemarrage")
    assert r.status_code == 202

    r = await client_org.delete(
        f"/v1/projets/{pid}/services/{sid}", params={"confirmation": "front"}
    )
    assert r.status_code == 202
    r = await client_org.get(f"/v1/projets/{pid}/services")
    assert len(r.json()) == 0


async def test_service_avec_image_reelle_tourne(client_org):
    """Une `source` de type `image` a quelque chose de réel à exécuter : `running`."""
    espace_id = await _espace(client_org)
    projet = await _projet(client_org, espace_id)
    pid = projet["id"]

    r = await client_org.post(
        f"/v1/projets/{pid}/services",
        json={
            "nom": "web",
            "type": "application",
            "environnement": "production",
            "ressources": {"cpu": 1, "ramMo": 512, "diskGo": 10},
            "source": {"type": "image", "ref": "nginx:alpine"},
        },
    )
    assert r.status_code == 202
    sid = (await client_org.get(f"/v1/projets/{pid}/services")).json()[0]["id"]
    r = await client_org.get(f"/v1/projets/{pid}/services/{sid}")
    assert r.json()["statut"] == "running"


async def test_service_base_moteur_tourne(client_org):
    """Un service `base` avec un `moteur` connu se traduit en image officielle : `running`."""
    espace_id = await _espace(client_org)
    projet = await _projet(client_org, espace_id)
    pid = projet["id"]

    r = await client_org.post(
        f"/v1/projets/{pid}/services",
        json={
            "nom": "pg",
            "type": "base",
            "environnement": "production",
            "ressources": {"cpu": 2, "ramMo": 4096, "diskGo": 100},
            "moteur": "postgresql",
            "version": "16.4",
        },
    )
    assert r.status_code == 202
    sid = (await client_org.get(f"/v1/projets/{pid}/services")).json()[0]["id"]
    r = await client_org.get(f"/v1/projets/{pid}/services/{sid}")
    corps = r.json()
    assert corps["statut"] == "running"
    assert corps["base"]["port"] == 5432
    # Bug réel vécu en direct (VM de projet) : un service `postgresql` nommé `pg` — le choix
    # le plus naturel — donne `pg_user`, refusé par `initdb` (préfixe `pg_` réservé aux rôles
    # système), conteneur en boucle d'échec. `utilisateur_base()` évite ce préfixe.
    assert not corps["base"]["utilisateur"].startswith("pg_")


async def test_execution_cron_et_refus(client_org):
    espace_id = await _espace(client_org)
    projet = await _projet(client_org, espace_id)
    pid = projet["id"]

    r = await client_org.post(
        f"/v1/projets/{pid}/services",
        json={
            "nom": "cron",
            "type": "cron",
            "environnement": "production",
            "source": {"type": "image", "ref": "alpine:3.23"},
            "cron": {"expression": "0  2 * * *", "commande": "backup"},
        },
    )
    assert r.status_code == 202
    services = await client_org.get(f"/v1/projets/{pid}/services")
    sid = services.json()[0]["id"]

    r = await client_org.post(f"/v1/projets/{pid}/services/{sid}/execution")
    assert r.status_code == 202

    url = f"/v1/projets/{pid}/services/{sid}"
    fiche = {"nom": "cron", "type": "cron", "environnement": "production"}
    r = await client_org.patch(url, json={**fiche, "cron": {"expression": "60 2 * * *"}})
    assert r.status_code == 422, r.text
    r = await client_org.patch(url, json={**fiche, "cron": {"expression": "0 4 * * *"}})
    assert r.status_code == 200, r.text
    cron = (await client_org.get(url)).json()["cron"]
    assert (cron["expression"], cron["commande"]) == ("0 4 * * *", "backup")
    assert (await client_org.post(f"{url}/arret")).status_code == 202
    r = await client_org.post(f"{url}/execution")
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "service_arrete"

    r = await client_org.post(
        f"/v1/projets/{pid}/services",
        json={"nom": "sans-horaire", "type": "cron", "environnement": "production"},
    )
    assert r.status_code == 422, r.text

    r = await _service(client_org, pid, "app", "application")
    sid2 = (await client_org.get(f"/v1/projets/{pid}/services")).json()[0]["id"]
    r2 = await client_org.post(f"/v1/projets/{pid}/services/{sid2}/execution")
    assert r2.status_code == 409


async def test_identifiants_journaux_metriques(client_org):
    espace_id = await _espace(client_org)
    projet = await _projet(client_org, espace_id)
    pid = projet["id"]
    r = await _service(client_org, pid, "api", "application")
    assert r.status_code == 202
    sid = (await client_org.get(f"/v1/projets/{pid}/services")).json()[0]["id"]

    r = await client_org.get(f"/v1/projets/{pid}/services/{sid}/identifiants")
    assert r.status_code == 200
    corps = r.json()
    assert corps["hoteInterne"].endswith(".svc.cluster.local")
    assert corps["port"]

    r = await client_org.get(f"/v1/projets/{pid}/services/{sid}/journaux")
    assert r.status_code == 200 and r.json() == {"lignes": [], "tronque": False}

    # Sans image, le service est arrêté : aucune mesure. En marche, le simulateur en donne.
    r = await client_org.get(f"/v1/projets/{pid}/services/{sid}/metriques")
    assert r.status_code == 200 and all(s["points"] == [] for s in r.json()["series"])
    async with fabrique()() as session:
        ligne = await session.get(Ressource, sid)
        ligne.donnees = {**ligne.donnees, "statut": "running"}
        await session.commit()
    r = await client_org.get(f"/v1/projets/{pid}/services/{sid}/metriques")
    assert r.status_code == 200, r.text
    series = r.json()["series"]
    assert {s["metrique"] for s in series} == {"cpu", "ram", "reseau_entrant"}
    assert all(len(s["points"]) == 24 for s in series)


async def test_variables_projet(client_org):
    espace_id = await _espace(client_org)
    projet = await _projet(client_org, espace_id)
    pid = projet["id"]

    r = await client_org.put(
        f"/v1/projets/{pid}/variables",
        json={
            "variables": [
                {
                    "cle": "DB_URL",
                    "valeur": "postgres://x",
                    "secret": True,
                    "portee": "runtime",
                    "environnements": ["production"],
                }
            ]
        },
    )
    assert r.status_code == 200 and r.json()["appliquees"] == 1

    r = await client_org.get(f"/v1/projets/{pid}/variables")
    assert r.status_code == 200
    v = r.json()[0]
    assert v["cle"] == "DB_URL" and v["secret"] is True and v["valeur"] is None


async def test_domaines_applicatifs(client_org):
    espace_id = await _espace(client_org)
    projet = await _projet(client_org, espace_id)
    pid = projet["id"]
    r = await _service(client_org, pid, "web", "application")
    assert r.status_code == 202
    sid = (await client_org.get(f"/v1/projets/{pid}/services")).json()[0]["id"]

    r = await client_org.post(
        "/v1/domaines-applicatifs", json={"hote": "foo.apps.synelia.cloud", "serviceId": sid}
    )
    assert r.status_code == 201, r.text
    did = r.json()["id"]
    assert r.json()["verification"]["etat"] == "attente"

    r = await client_org.get(f"/v1/domaines-applicatifs/{did}")
    assert r.status_code == 200

    r = await client_org.post(f"/v1/domaines-applicatifs/{did}/certificat")
    assert r.status_code == 409

    r = await client_org.post(f"/v1/domaines-applicatifs/{did}/verification")
    assert r.status_code == 200 and r.json()["verification"]["etat"] == "ok"

    r = await client_org.post(f"/v1/domaines-applicatifs/{did}/certificat")
    assert r.status_code == 202

    r = await client_org.patch(
        f"/v1/domaines-applicatifs/{did}",
        json={"hote": "foo.apps.synelia.cloud", "serviceId": sid, "https": True},
    )
    assert r.status_code == 200 and r.json()["https"] is True

    r = await client_org.get("/v1/domaines-applicatifs")
    assert r.status_code == 200 and len(r.json()["donnees"]) == 1

    r = await client_org.delete(
        f"/v1/domaines-applicatifs/{did}", params={"confirmation": "foo.apps.synelia.cloud"}
    )
    assert r.status_code == 204


async def test_zone_applicative(client_org):
    r = await client_org.get("/v1/zone-applicative")
    assert r.status_code == 200
    corps = r.json()
    assert corps["zone"] == "apps.synelia.cloud" and corps["wildcard"] == "*.apps.synelia.cloud"
    assert corps["ingress"] and corps["certificat"]["emetteur"]
    assert "total" in corps["quotaDomaines"]
    assert corps["ciblesDisponibles"] == ["k8s", "vm", "vm_partagee"]  # simulé : tout


async def _projet_vm(client_org, espace_id, nom="Site VM"):
    r = await client_org.post(
        "/v1/projets",
        json={"nom": nom, "description": "Projet cible VM", "espaceId": espace_id, "cible": "vm"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["cible"] == "vm"
    return r.json()


async def test_projet_cible_vm_par_defaut_k8s(client_org):
    """Sans `cible`, un projet reste en `k8s` : comportement inchangé pour tout projet déjà
    existant ou créé sans y penser."""
    espace_id = await _espace(client_org)
    projet = await _projet(client_org, espace_id, "Defaut")
    assert projet["cible"] == "k8s"


async def test_cycle_service_vm(client_org):
    """Une cible `vm` : deux services du même projet deviennent deux conteneurs Docker sur
    UNE SEULE VM Nova partagée (pas un namespace K8s) — provisionnée paresseusement, au
    premier service ayant réellement une image à exécuter. Reste instantané/sans réseau en
    mode simulé, comme tout le reste de la plateforme."""
    # Sur lab réel, `_assurer_vm_projet` alloue une vraie IP flottante de gestion SSH :
    # pool épuisé → saut honnête, pas échec applicatif (même politique que `test_reseau`).
    ignorer_si_fip_epuise()
    espace_id = await _espace(client_org)
    projet = await _projet_vm(client_org, espace_id)
    pid = projet["id"]

    r = await client_org.post(
        f"/v1/projets/{pid}/services",
        json={
            "nom": "web",
            "type": "application",
            "environnement": "production",
            "ressources": {"cpu": 1, "ramMo": 512, "diskGo": 10},
            "source": {"type": "image", "ref": "nginx:alpine"},
        },
    )
    assert r.status_code == 202, r.text
    assert r.json()["statut"] == "done", r.json()
    web_id = (await client_org.get(f"/v1/projets/{pid}/services")).json()[0]["id"]
    r = await client_org.get(f"/v1/projets/{pid}/services/{web_id}")
    assert r.json()["statut"] == "running"

    r = await client_org.post(
        f"/v1/projets/{pid}/services",
        json={
            "nom": "pg",
            "type": "base",
            "environnement": "production",
            "ressources": {"cpu": 1, "ramMo": 1024, "diskGo": 20},
            "moteur": "postgresql",
            "version": "16.4",
        },
    )
    assert r.status_code == 202, r.text
    assert r.json()["statut"] == "done", r.json()
    services = (await client_org.get(f"/v1/projets/{pid}/services")).json()
    pg = next(s for s in services if s["nom"] == "pg")
    r = await client_org.get(f"/v1/projets/{pid}/services/{pg['id']}")
    assert r.json()["statut"] == "running"

    # Un service `base` en cible `vm` reste interne (comme un `ClusterIP` en cible k8s) :
    # jamais le domaine `*.cloud.dev01.ovh.smile.ci` d'un service HTTP.
    r = await client_org.get(f"/v1/projets/{pid}/services/{pg['id']}/identifiants")
    assert r.status_code == 200
    assert not r.json()["hoteInterne"].endswith(".svc.cluster.local")
    assert not r.json()["hoteInterne"].endswith(".cloud.dev01.ovh.smile.ci")

    r = await client_org.post(f"/v1/projets/{pid}/services/{web_id}/arret")
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client_org.get(f"/v1/projets/{pid}/services/{web_id}")
    assert r.json()["statut"] == "stopped"

    r = await client_org.delete(
        f"/v1/projets/{pid}/services/{web_id}", params={"confirmation": "web"}
    )
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client_org.delete(
        f"/v1/projets/{pid}/services/{pg['id']}", params={"confirmation": "pg"}
    )
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client_org.get(f"/v1/projets/{pid}/services")
    assert len(r.json()) == 0

    # Le projet (donc sa VM dédiée) ne se supprime qu'une fois vide, exactement comme en
    # cible k8s.
    r = await client_org.delete(f"/v1/projets/{pid}", params={"confirmation": "Site VM"})
    assert r.status_code == 202 and r.json()["statut"] == "done"


async def test_journaux_service_vm_scope_conteneur(client_org, monkeypatch):
    """Régression : les journaux d'un service en cible `vm` doivent lire réellement le
    conteneur applicatif de CE service (`docker logs`) sur la VM Docker Compose de son
    projet — jamais rester une liste vide inconditionnelle, ni renvoyer ceux d'un autre
    service partageant la même VM."""
    ignorer_si_fip_epuise()
    from synelia.modules.projets import service as projets_service

    espace_id = await _espace(client_org, "projet-journaux-vm")
    projet = await _projet_vm(client_org, espace_id, "Site VM Journaux")
    pid = projet["id"]
    r = await client_org.post(
        f"/v1/projets/{pid}/services",
        json={
            "nom": "web",
            "type": "application",
            "environnement": "production",
            "ressources": {"cpu": 1, "ramMo": 512, "diskGo": 10},
            "source": {"type": "image", "ref": "nginx:alpine"},
        },
    )
    assert r.status_code == 202, r.text
    web_id = (await client_org.get(f"/v1/projets/{pid}/services")).json()[0]["id"]

    appels: list[str] = []
    JOURNAL = (  # noqa: N806
        "2026-12-31T10:00:00.123456789Z ligne 1 nginx\n"
        "2026-12-31T10:00:01.5Z [error] ligne 2 nginx\n"
        "sans date\n"
    )

    class _SshFactice:
        def executer(
            self, hote: str, cle_privee: str, commande: str, utilisateur: str = "root"
        ) -> str:
            appels.append(commande)
            return JOURNAL

        def ecrire_fichier(self, hote, cle_privee, chemin, contenu, utilisateur="root"):
            appels.append(contenu)

    monkeypatch.setattr(projets_service, "amont_ssh", lambda: _SshFactice())

    r = await client_org.get(f"/v1/projets/{pid}/services/{web_id}/journaux")
    assert r.status_code == 200, r.text
    corps = r.json()
    assert [ligne["message"] for ligne in corps["lignes"]] == [
        "ligne 1 nginx",
        "[error] ligne 2 nginx",
    ]
    assert [x["niveau"] for x in corps["lignes"]] == ["INFO", "ERROR"]
    assert corps["lignes"][0]["ts"].startswith("2026-12-31T10:00:00.123456")
    assert corps["tronque"] is False
    r = await client_org.get(
        f"/v1/projets/{pid}/services/{web_id}/journaux", params={"niveau": "error"}
    )
    assert [x["niveau"] for x in r.json()["lignes"]] == ["ERROR"]

    conteneur = projets_service.nom_conteneur_service_vm(web_id)
    assert appels, "aucun appel SSH : l'endpoint n'a rien lu de réel"
    assert "docker logs" in appels[0] and conteneur in appels[0]


async def test_variables_et_ressources_du_service(client_org, monkeypatch):
    """Les variables propres au service arrivent dans son conteneur, l'emportent sur celles du
    projet et ne se relisent jamais ; sa mémoire est plafonnée."""
    from synelia.modules.projets import service as projets_service

    composes: list[str] = []
    original = projets_service.construire_service_stack_vm

    def _capture(*a, **k):
        r = original(*a, **k)
        composes.append(r[0])
        return r

    monkeypatch.setattr(projets_service, "construire_service_stack_vm", _capture)
    espace_id = await _espace(client_org)
    pid = (await _projet_vm(client_org, espace_id, "Vars"))["id"]
    await client_org.put(
        f"/v1/projets/{pid}/variables",
        json={"variables": [{"cle": "A", "valeur": "projet"}, {"cle": "B", "valeur": "projet"}]},
    )
    corps = {
        "nom": "web",
        "type": "application",
        "environnement": "production",
        "ressources": {"cpu": 0.5, "ramMo": 256, "diskGo": 10},
        "source": {"type": "image", "ref": "nginx:alpine"},
    }
    r = await client_org.post(
        f"/v1/projets/{pid}/services",
        json={
            **corps,
            "variables": [
                {"cle": "A", "valeur": "service", "secret": True, "scope": "runtime"},
                {"cle": "C", "valeur": "construction", "secret": False, "scope": "build"},
            ],
        },
    )
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    assert "A=service" in composes[-1] and "B=projet" in composes[-1]
    assert "construction" not in composes[-1]
    assert "mem_limit: 256m" in composes[-1] and "cpu_shares: 512" in composes[-1]
    sid = (await client_org.get(f"/v1/projets/{pid}/services")).json()[0]["id"]

    # Valeur omise : gardée. Le nom sort, jamais la valeur.
    r = await client_org.patch(
        f"/v1/projets/{pid}/services/{sid}",
        json={**corps, "variables": [{"cle": "A", "secret": True, "scope": "runtime"}]},
    )
    assert r.status_code == 200 and "service" not in r.text.replace("serviceId", ""), r.text
    await client_org.post(f"/v1/projets/{pid}/services/{sid}/redemarrage")
    assert "A=service" in composes[-1]
    r = await client_org.get(f"/v1/projets/{pid}/services/{sid}/identifiants")
    assert r.json()["variablesInjectees"] == ["A", "B"]

    r = await client_org.patch(
        f"/v1/projets/{pid}/services/{sid}",
        json={**corps, "exposeExterne": {"actif": True, "port": 25432}},
    )
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"


async def test_routage(client_org):
    espace_id = await _espace(client_org)
    projet = await _projet(client_org, espace_id)
    pid = projet["id"]
    r = await _service(client_org, pid, "web", "application")
    assert r.status_code == 202
    sid = (await client_org.get(f"/v1/projets/{pid}/services")).json()[0]["id"]
    await client_org.post(
        "/v1/domaines-applicatifs", json={"hote": "foo.apps.synelia.cloud", "serviceId": sid}
    )

    r = await client_org.get("/v1/routage")
    assert r.status_code == 200
    corps = r.json()
    assert len(corps["donnees"]) == 1
    assert corps["donnees"][0]["serviceNom"] == "web"
    assert corps["donnees"][0]["actif"] is True


async def test_projet_hote_docker_partage(client_org, monkeypatch):
    """`vm_partagee` : en simulation, le chemin simulé des VM de projet le joue ; sur le lab
    OpenStack réel (zone hors Proxmox), refusé franchement en 422."""
    from synelia_testing import sur_lab_reel

    if sur_lab_reel():
        pytest.skip("le lab réel refuse vm_partagee : couvert par la seconde moitié")
    espace_id = await _espace(client_org)
    corps = {"nom": "Partage", "espaceId": espace_id, "cible": "vm_partagee"}
    r = await client_org.post("/v1/projets", json=corps)
    assert r.status_code == 201 and r.json()["cible"] == "vm_partagee", r.text
    r = await client_org.post(
        f"/v1/projets/{r.json()['id']}/services",
        json={
            "nom": "web",
            "type": "application",
            "environnement": "production",
            "ressources": {"cpu": 1, "ramMo": 512, "diskGo": 10},
            "source": {"type": "image", "ref": "nginx:alpine"},
        },
    )
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text

    async def _journaux(*_a):
        return "2026-12-31T10:00:00Z démarré\n"

    monkeypatch.setattr("synelia.modules.projets.service.executer_sur_hote", _journaux)
    pid = (await client_org.get("/v1/projets")).json()["donnees"][0]["id"]
    sid = (await client_org.get(f"/v1/projets/{pid}/services")).json()[0]["id"]
    r = await client_org.get(f"/v1/projets/{pid}/services/{sid}/journaux")
    assert [x["message"] for x in r.json()["lignes"]] == ["démarré"], r.text

    from synelia_fournisseurs.simule import VmSimulee

    monkeypatch.setattr(VmSimulee, "est_reel", True)  # comme le lab OpenStack réel
    r = await client_org.post("/v1/projets", json={**corps, "nom": "Partage 2"})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte", r.text
