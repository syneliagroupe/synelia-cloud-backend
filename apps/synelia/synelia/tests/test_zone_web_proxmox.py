"""Web Cloud sur une zone placée sur Proxmox : hébergement, site, Drive, SFTP, sauvegarde et
suppression passent par les pilotes Proxmox (faux ici), jamais par Nova, Octavia ni SSH."""

from __future__ import annotations

import base64

import pytest
from synelia_contract import modeles as m
from synelia_db.session import fabrique
from synelia_fournisseurs import StatutVm
from synelia_kernel import erreurs
from synelia_kernel.config import reglages
from synelia_testing import enregistrer_domaine

from synelia.cibles import depot_backend, depot_placement
from synelia.modules.espaces import service as espaces
from synelia.modules.projets import hote_pve
from synelia.modules.web_hebergement import service as web
from synelia.tests.test_zone_vps_plateforme import ESPACE_ID_TEST, client_zone_vps  # noqa: F401

V = "/v1"


class FauxProxmox:
    """`PiloteHote` et `PiloteVm` à la fois, pour une seule VM à la fois."""

    type = "proxmox"

    def __init__(self) -> None:
        self.vms: dict[str, StatutVm] = {}
        self.fichiers: dict[str, str] = {}
        self.scripts: list[str] = []
        self.ouverts: list[int] = []
        self.gestes: list[str] = []
        self.panne: str | None = None

    async def creer(self, nom, gabarit, reseau_id, etiquettes):
        self.vms["pve/101"] = StatutVm.en_marche
        return {"hote_id": "pve/101", "ip_privee": "10.90.0.5"}

    async def executer(self, hote_id, script, delai_s=600):
        if self.panne and self.panne in script:
            raise erreurs.amont_indisponible("proxmox", "Commande en échec (1)")
        self.scripts.append(script)
        if "wc -c" in script:
            return "8\n"
        if "tail -c" in script:
            return base64.b64encode(b"-- sql").decode()
        return "2147483648\n" if "du -sb" in script else ""

    async def ecrire(self, hote_id, fichiers):
        self.fichiers.update(fichiers)

    async def mesurer(self, hote_id):
        return {"cpu": 12.0, "ram": 34.0}

    async def ouvrir(self, hote_id, source, port):
        self.ouverts.append(port)

    async def supprimer(self, hote_id):
        self.vms.pop(hote_id, None)

    async def statut(self, vm_id):
        return self.vms.get(vm_id, StatutVm.absente)

    async def action(self, vm_id, action):
        self.gestes.append(action)

    async def redimensionner(self, vm_id, gabarit):
        self.gestes.append(f"{gabarit.vcpu} vCPU")

    async def sauvegarder(self, vm_id, nom):
        return "pbs:backup/vm/101/1"

    async def restaurer(self, vm_id, ref):
        self.gestes.append(f"restaure {ref}")

    async def instantane_utilisable(self, vm_id, ref):
        return ref == "pbs:backup/vm/101/1"

    async def taille_instantane(self, vm_id, ref):
        return 2.5


@pytest.fixture
def pve(monkeypatch):
    faux = FauxProxmox()

    async def _pilote(ctx, port):
        return faux

    async def _entree(ctx):
        maj = {
            "paas_vip": "196.0.0.1",
            "paas_lb_ip_privee": "10.90.0.2",
            "paas_lb_vm_id": "pve/100",
            "paas_jeton": "j",
            "paas_sftp_ouverts": "20",
        }
        await hote_pve._ecrire_zone(ctx, maj)
        return await hote_pve._zone(ctx)

    def _interdit(*a, **k):
        raise AssertionError("chemin OpenStack emprunté sur une zone Proxmox")

    monkeypatch.setattr(hote_pve, "pilote_zone", _pilote)
    monkeypatch.setattr(hote_pve, "assurer_entree", _entree)
    for nom in ("amont", "amont_network", "amont_ssh"):
        monkeypatch.setattr(web, nom, _interdit)
    return faux


async def _zone(cle: str = "") -> dict[str, str]:
    async with fabrique()() as s:
        z = await espaces.depot_plateforme.secrets(
            espaces._ctx_amorcage_plateforme(s), ESPACE_ID_TEST
        )
    return {k: v for k, v in z.items() if k.startswith(cle) and v}


async def _creer(client, domaine: str) -> tuple[dict, dict]:
    await enregistrer_domaine(client, domaine)
    r = await client.post(
        f"{V}/web/hebergements", json={"palier": "pro", "site": "ABJ", "domaine": domaine}
    )
    assert r.status_code == 202, r.text
    liste = (await client.get(f"{V}/web/hebergements")).json()["donnees"]
    return r.json(), next((h for h in liste if h.get("domaine") == domaine), {})


async def _fait(r) -> dict:
    assert r.status_code == 202, r.text
    assert r.json()["statut"] == "done", r.text
    return r.json()


async def test_web_cloud_complet_sur_proxmox(client_zone_vps, pve):  # noqa: F811
    c = client_zone_vps
    travail, h = await _creer(c, "client-pve.ci")
    assert travail["statut"] == "done", travail
    hid = h["id"]
    assert h["statut"] == "en_ligne" and pve.vms and sorted(set(pve.ouverts)) == [80, 2222]
    assert "/srv/synelia/docker-compose.yml" in pve.fichiers
    assert any("docker compose up -d" in s for s in pve.scripts)
    routes = await _zone(f"paas_route_{hid}")
    assert {v.split(" ")[0] for v in routes.values()} == {h["domaineProvisoire"], "client-pve.ci"}

    # Accès : un port de l'entrée pour le SFTP, et un refus franc du SSH direct.
    r = await c.put(f"{V}/web/hebergements/{hid}/acces", json={"sftp": True, "ssh": False})
    assert r.status_code == 200, r.text
    acces = r.json()["acces"]
    assert acces["portSftp"] == 49000 and acces["hoteTransfert"] == "196.0.0.1"
    r = await c.put(
        f"{V}/web/hebergements/{hid}/acces", json={"sftp": True, "ssh": True, "portSsh": 22}
    )
    assert r.status_code == 422, r.text

    r = await c.get(f"{V}/web/hebergements/{hid}/metriques", params={"fenetre": "24h"})
    assert r.status_code == 200, r.text

    # Site, puis Drive, sur le même serveur.
    site = {"hote": "blog.client-pve.ci", "type": "wordpress", "ssl": True}
    await _fait(await c.post(f"{V}/web/sites", json={"hebergementId": hid, "site": site}))
    sid = (await c.get(f"{V}/web/sites")).json()["donnees"][0]["id"]
    assert f"/srv/synelia/traefik-dynamic/site-{sid}.yml" in pve.fichiers
    assert (await _zone(f"paas_route_{hid}_{sid}")).popitem()[1] == "blog.client-pve.ci 10.90.0.5"
    await _fait(
        await c.post(
            f"{V}/web/drive", json={"domaine": "client-pve.ci", "palier": "pro", "sieges": 1}
        )
    )
    did = (await c.get(f"{V}/web/drive")).json()["donnees"][0]["id"]
    assert f"/srv/synelia/traefik-dynamic/drive-{did}.yml" in pve.fichiers
    assert await _zone(f"paas_route_{hid}_{did}")
    racine = {"hote": "client-pve.ci", "type": "wordpress", "ssl": True}
    await _fait(await c.post(f"{V}/web/sites", json={"hebergementId": hid, "site": racine}))
    r = await c.delete(f"{V}/web/sites/{sid}", params={"confirmation": site["hote"]})
    await _fait(r)
    assert not await _zone(f"paas_route_{hid}_{sid}")

    # Palier et redémarrage.
    r = await c.patch(f"{V}/web/hebergements/{hid}", json={"palier": "business", "site": "ABJ"})
    await _fait(r)
    assert pve.gestes == ["4 vCPU", "redemarrage"]
    await _fait(await c.post(f"{V}/web/hebergements/{hid}/redemarrage", json={"services": ["web"]}))

    # Sauvegarde : le point est celui de Proxmox, et c'est lui qu'on restaure.
    plan = (await c.get(f"{V}/web/backup", params={"hebergementId": hid})).json()["donnees"][0]
    await _fait(await c.post(f"{V}/web/backup/{plan['id']}/execution"))
    await _fait(await c.post(f"{V}/web/backup/{plan['id']}/test-restauration"))
    plan = (await c.get(f"{V}/web/backup/{plan['id']}")).json()
    assert plan["dernierTestRestauration"]["resultat"] == "ok"
    corps = {"executionId": plan["executions"][-1]["id"], "granularite": "complete"}
    await _fait(await c.post(f"{V}/web/backup/{plan['id']}/restauration", json=corps))
    assert pve.gestes[-1] == "restaure pbs:backup/vm/101/1"

    # Une VM migrée paraît absente : signalée, jamais supprimée.
    pve.vms.clear()
    r = await c.get(f"{V}/web/hebergements/{hid}")
    assert r.status_code == 200 and r.json()["statut"] == "suspendu"
    pve.vms["pve/101"] = StatutVm.en_marche

    r = await c.delete(
        f"{V}/web/hebergements/{hid}", params={"confirmation": h["domaineProvisoire"]}
    )
    await _fait(r)
    assert not pve.vms
    assert not await _zone(f"paas_route_{hid}") and not await _zone("sftp_route_")


async def test_acces_au_site_sous_tous_ses_noms(client_zone_vps, pve):  # noqa: F811
    """Le site répond aussi au domaine du client, et deux hébergements créés dans la même minute
    n'ont pas le même nom provisoire."""
    _, a = await _creer(client_zone_vps, "un.ci")
    _, b = await _creer(client_zone_vps, "deux.ci")
    assert a["domaineProvisoire"] != b["domaineProvisoire"]
    assert a["serveur"]["nom"] != b["serveur"]["nom"]
    route = next(v for k, v in pve.fichiers.items() if k.endswith("traefik-dynamic/site.yml"))
    assert "PathPrefix(`/`)" in route and "priority: 1" in route and "Host(" not in route


async def test_installation_echouee_ne_laisse_rien(client_zone_vps, pve):  # noqa: F811
    pve.panne = "docker compose up -d"
    travail, _ = await _creer(client_zone_vps, "rate-pve.ci")
    assert travail["statut"] == "rolled_back"
    assert not pve.vms and not await _zone("paas_route_")


async def test_export_de_base_relu_par_morceaux(pve):
    from synelia.modules.web_hebergement.vps_pve import VpsPve

    sortie = await VpsPve(pve, "pve/101").lire_sortie("mariadb-dump x | base64")
    assert base64.b64decode(sortie) == b"-- sql"
    assert pve.scripts[-1].startswith("rm -f")


async def _declarer_proxmox(client, id_: str) -> None:
    b0 = (await client.get(f"{V}/admin/backends")).json()["donnees"][0]
    async with fabrique()() as s:
        await depot_backend.creer(
            espaces._ctx_amorcage_plateforme(s),
            m.Backend.model_validate({**b0, "id": id_, "code": id_, "type": "proxmox"}),
        )
        await s.commit()


async def test_zone_naît_sur_le_backend_choisi_et_simulée(client_zone_vps, monkeypatch):  # noqa: F811
    """Mode simulé : la zone sur un Proxmox imité sert les mêmes écrans, sans aucun amont."""
    c, r = client_zone_vps, reglages()
    monkeypatch.setattr(r, "simuler_socles", True)
    monkeypatch.setattr(r, "vps_zone_espace_id", "zone-pve")
    monkeypatch.setattr(r, "vps_zone_backend_id", "b-pve")
    async with fabrique()() as s:
        await espaces.semer_zone_vps(s)  # backend pas encore déclaré : rien, surtout pas ailleurs
        ctx = espaces._ctx_amorcage_plateforme(s)
        assert await espaces.depot_plateforme.trouver(ctx, "zone-pve") is None
    await _declarer_proxmox(c, "b-pve")
    async with fabrique()() as s:
        info = await espaces.semer_zone_vps_hebergement(s)
        await s.commit()
        assert info == {"espace_id": "zone-pve"}  # ni LB Octavia ni clé SSH
        ctx = espaces._ctx_amorcage_plateforme(s)
        assert [p.backendId for p in await depot_placement.tous(ctx) if p.espaceId == "zone-pve"]
        assert await espaces._zone_sur_proxmox(ctx, "zone-pve")
        secrets = await espaces.depot_plateforme.secrets(ctx, "zone-pve")
        assert not [k for k in secrets if k.startswith("vpn_")]  # aucun client n'y entre

    travail, h = await _creer(c, "simule-pve.ci")
    assert travail["statut"] == "done" and h["statut"] == "en_ligne"
    site = {"hote": "www.simule-pve.ci", "type": "wordpress", "ssl": True}
    await _fait(await c.post(f"{V}/web/sites", json={"hebergementId": h["id"], "site": site}))
    corps = {"domaine": "simule-pve.ci", "palier": "pro", "sieges": 1}
    await _fait(await c.post(f"{V}/web/drive", json=corps))


async def test_relais_smtp_ne_depend_pas_du_socle(client_zone_vps, monkeypatch):  # noqa: F811
    """Le relais est un processus de la plateforme : il sert un client dont l'Espace vit sur
    Proxmox sans rien y créer."""
    from synelia import cibles

    c = client_zone_vps
    await _declarer_proxmox(c, "b-pve")
    monkeypatch.setattr(cibles, "BACKEND_PAR_DEFAUT", "b-pve")

    async def _interdit(*a, **k):
        raise AssertionError("le relais SMTP n'a pas à chercher de socle")

    monkeypatch.setattr(cibles, "cible_espace", _interdit)
    await _fait(await c.post(f"{V}/web/smtp", json={"domainesAutorises": ["client-pve.ci"]}))
    r = await c.post(f"{V}/web/smtp/identifiants", json={"confirmation": "regenerer"})
    assert r.status_code == 200, r.text
    from synelia import relais_smtp as rs

    creds = r.json()
    await rs._rafraichir_cache()
    assert rs._CACHE[creds["identifiant"]]["mot_de_passe"] == creds["motDePasse"]


async def test_deux_travaux_n_effacent_pas_leurs_routes(client_zone_vps):  # noqa: F811
    """Chaque travail garde sa session des minutes durant : celle qui a lu la zone avant qu'une
    autre n'y publie une route ne doit pas l'effacer en publiant la sienne."""
    async with fabrique()() as lente, fabrique()() as vive:
        a, b = map(espaces._ctx_amorcage_plateforme, (lente, vive))
        depot = espaces.depot_plateforme
        lue = await depot.ligne(a, ESPACE_ID_TEST)  # tenue, comme par une étape en cours
        await lente.commit()
        await hote_pve.publier_route(b, "b", "b.essai.ci", "10.0.0.2")
        await depot.modifier(b, ESPACE_ID_TEST, {"code": "de-b"})
        await vive.commit()
        await hote_pve.publier_route(a, "a", "a.essai.ci", "10.0.0.1")
        with pytest.raises(erreurs.AppError):  # vue malgré la lecture d'avant
            await hote_pve.publier_route(a, "c", "b.essai.ci", "10.0.0.3")
        await depot.modifier(a, ESPACE_ID_TEST, {"offreNom": "de a"})
        assert (await depot.obtenir(a, ESPACE_ID_TEST)).code == "de-b"
        await lente.commit()
        assert lue is not None
    assert {"paas_route_a", "paas_route_b"} <= set(await _zone("paas_route_"))
