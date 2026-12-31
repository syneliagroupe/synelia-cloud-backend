"""Un plan sur une base de projet : copie, restauration, suppression, et ce qu'on refuse.
Les scripts eux-mêmes s'essaient sur les vrais moteurs avec `tools/lab/modeles.py`."""

from __future__ import annotations

import pytest
from synelia.modules.projets import copies_base
from synelia.modules.projets.tests.test_projets import _projet
from synelia.modules.sauvegarde.tests.test_sauvegarde import _espace, _plan
from synelia_db.modeles import Ressource, Travail
from synelia_db.session import fabrique
from synelia_kernel import erreurs
from synelia_openstack.k8s_workload import K8sWorkloadReel
from synelia_openstack.minio import MinioSimule

V = "/v1"


class FauxCluster(K8sWorkloadReel):
    """Joue le conteneur de copie : retient les fichiers, et ce qui a été restauré."""

    def __init__(self) -> None:
        self.fichiers: set[str] = set()
        self.restaures: list[str] = []
        self.envois: list[dict[str, str]] = []
        self.recus: list[dict[str, str]] = []
        self.muet = False
        self.envoi_refuse = False

    def executer_tache(self, namespace, nom, image, commande, env, **k) -> str:
        if self.muet:
            return ""
        self.dernier = (namespace, nom, image, env)
        sortie, geste = "", commande[-1]
        if copies_base._COPIER in geste:
            self.fichiers.add(env["F"])
            sortie = (
                f"2026 table TAILLE 99999999999999\n2026 TAILLE 5368709120\n2026 SHA {'a' * 64}\n"
            )
        elif copies_base._ENVOYER in geste:
            assert image == copies_base.IMAGE_TRANSFERT and "MDP" not in env
            self.envois.append(env)
            if self.envoi_refuse:
                raise erreurs.amont_indisponible("kubernetes", "Envoi impossible.")
            self.fichiers.discard(env["F"])
        elif copies_base._RECUPERER in geste:
            self.recus.append(env)
            self.fichiers.add(env["F"])
        elif copies_base._VERIFIER in geste:
            sortie = "2026 PRESENTE\n" if env["F"] in self.fichiers else ""
        elif copies_base._RESTAURER in geste:
            self.restaures.append(env["F"])
        else:
            self.fichiers.discard(env["F"])
        return f"{sortie}2026 SYNELIA-FAIT\n"


@pytest.fixture
def cluster(monkeypatch):
    faux = FauxCluster()
    monkeypatch.setattr(copies_base, "k8s", lambda: faux)
    return faux


async def _base(c, moteur: str = "postgresql", nom: str = "clients") -> tuple[str, str]:
    projets = (await c.get(f"{V}/projets")).json()["donnees"]
    projet = projets[0] if projets else await _projet(c, await _espace(c))
    r = await c.post(
        f"{V}/projets/{projet['id']}/services",
        json={"nom": nom, "type": "base", "environnement": "production", "moteur": moteur},
    )
    assert r.status_code == 202, r.text
    services = (await c.get(f"{V}/projets/{projet['id']}/services")).json()
    return projet["id"], next(s["id"] for s in services if s["nom"] == nom)


async def _executer(c, plan_id: str) -> dict:
    return (await c.post(f"{V}/sauvegarde/plans/{plan_id}/execution")).json()


async def _restaurer(c, point_id: str) -> dict:
    corps = {"pointId": point_id, "cible": "origine", "granularite": "complete"}
    r = await c.post(f"{V}/sauvegarde/restaurations", json=corps)
    assert r.status_code == 202, r.text
    return r.json()


async def test_copie_et_restauration(client_org, cluster):
    pid, sid = await _base(client_org)
    r = await client_org.post(f"{V}/sauvegarde/plans", json=_plan(sid, "service", immutable=False))
    assert r.status_code == 201 and r.json()["ressourcesProtegees"] == 1, r.text
    plan_id = r.json()["id"]

    travail = await _executer(client_org, plan_id)
    assert travail["statut"] == "done", travail
    ns, volume, image, env = cluster.dernier
    assert (ns, volume, image) == (f"projet-{pid}", f"svc-{sid}-copies", "postgres:17")
    assert env["HOTE"].startswith(f"svc-{sid}.") and env["PORT"] == "5432" and env["MDP"]
    (point,) = (await client_org.get(f"{V}/sauvegarde/points")).json()["donnees"]
    assert (point["resourceType"], point["tailleGo"], point["type"]) == ("base", 5, "complete")
    (ligne,) = (await client_org.get(f"{V}/sauvegarde/conformite")).json()["donnees"]
    assert (ligne["type"], ligne["ressourceNom"]) == ("base", "clients")

    assert (await _restaurer(client_org, point["id"]))["statut"] == "done"
    assert set(cluster.restaures) == cluster.fichiers

    # Une base créée avant les volumes : la restauration ne tiendrait pas.
    async with fabrique()() as s:
        r = await s.get(Ressource, sid)
        r.secrets = {k: v for k, v in r.secrets.items() if k != "recette"}
        await s.commit()
    travail = await _restaurer(client_org, point["id"])
    assert travail["statut"] != "done" and "n'a pas de volume" in str(travail), travail

    # La base supprimée, sa copie reste, et s'efface encore.
    r = await client_org.delete(
        f"{V}/projets/{pid}/services/{sid}", params={"confirmation": "clients"}
    )
    assert r.status_code == 202, r.text
    travail = await _restaurer(client_org, point["id"])
    assert "n'existe plus" in str(travail) and len(cluster.restaures) == 1, travail
    r = await client_org.delete(
        f"{V}/sauvegarde/points/{point['id']}", params={"confirmation": "clients"}
    )
    assert r.status_code < 300 and not cluster.fichiers, r.text


@pytest.fixture
def stockage(monkeypatch):
    """Un stockage objet joignable des hôtes ; retient les préfixes effacés."""
    monkeypatch.setenv("SYNELIA_MINIO_URL_HOTES", "https://obj.example.com")
    effaces: list[tuple[str, str]] = []
    monkeypatch.setattr(
        MinioSimule,
        "supprimer_objets",
        lambda _, bucket, prefixe: effaces.append((bucket, prefixe)),
    )
    return effaces


async def test_copie_au_stockage_objet(client_org, cluster, stockage):
    _, sid = await _base(client_org)
    plan = (
        await client_org.post(f"{V}/sauvegarde/plans", json=_plan(sid, "service", immutable=False))
    ).json()
    assert plan["destinations"] == [{"type": "objet"}]

    travail = await _executer(client_org, plan["id"])
    assert travail["statut"] == "done" and not cluster.fichiers, travail
    (envoi,) = cluster.envois
    adresses = envoi["ADRESSES"].split("\n")
    assert len(adresses) == 2 and "/sauvegardes-" in adresses[0]  # 5 Go, par tranches de 4
    async with fabrique()() as s:  # la clé de la copie n'est nulle part en clair
        fiche = await s.get(Travail, travail["id"])
        assert (
            envoi["CLE"] not in str(fiche.contexte) and fiche.contexte["copies"][0]["dump"]["cle"]
        )
    (point,) = (await client_org.get(f"{V}/sauvegarde/points")).json()["donnees"]
    assert point["destination"] == "objet"
    (ligne,) = (await client_org.get(f"{V}/sauvegarde/conformite")).json()["donnees"]
    assert ligne["regle321"]["supports"] is True and ligne["regle321"]["horsSite"] is False

    assert (await _restaurer(client_org, point["id"]))["statut"] == "done"
    (recu,) = cluster.recus
    assert (recu["CLE"], recu["SHA"]) == (envoi["CLE"], "a" * 64)
    assert len(cluster.restaures) == 1 and not cluster.fichiers

    # Une seconde copie a sa propre clé.
    assert (await _executer(client_org, plan["id"]))["statut"] == "done"
    assert cluster.envois[1]["CLE"] != envoi["CLE"]

    r = await client_org.delete(
        f"{V}/sauvegarde/points/{point['id']}", params={"confirmation": "clients"}
    )
    assert r.status_code < 300 and stockage[-1][1] == f"{sid}/{envoi['F']}.", r.text


async def test_envoi_refuse_garde_la_copie_sur_place(client_org, cluster, stockage):
    _, sid = await _base(client_org)
    plan = (await client_org.post(f"{V}/sauvegarde/plans", json=_plan(sid, "service"))).json()
    cluster.envoi_refuse = True
    travail = await _executer(client_org, plan["id"])
    assert travail["statut"] == "done" and "gardée sur l'hébergement" in str(travail), travail
    (point,) = (await client_org.get(f"{V}/sauvegarde/points")).json()["donnees"]
    assert point["destination"] == "local" and cluster.fichiers and stockage
    plan = (await client_org.get(f"{V}/sauvegarde/plans/{plan['id']}")).json()
    assert plan["dernierResultat"] == "partiel"


async def test_hote_muet_est_un_echec(client_org, cluster):
    _, sid = await _base(client_org)
    r = await client_org.post(f"{V}/sauvegarde/plans", json=_plan(sid, "service"))
    cluster.muet = True
    travail = await _executer(client_org, r.json()["id"])
    assert travail["statut"] != "done", travail
    assert (await client_org.get(f"{V}/sauvegarde/points")).json()["donnees"] == []


async def test_refus(client_org):
    _, redis = await _base(client_org, "redis", "cache")
    corps = _plan("esp-1", "espace") | {"destinations": [{"type": "objet"}]}
    r = await client_org.post(f"{V}/sauvegarde/plans", json=corps)
    assert r.status_code == 422 and "base de projet" in r.text, r.text
    for valeur, mot in ((redis, "redis"), ("inconnu", "Aucun service")):
        r = await client_org.post(f"{V}/sauvegarde/plans", json=_plan(valeur, "service"))
        assert r.status_code == 422 and mot in r.text, r.text
