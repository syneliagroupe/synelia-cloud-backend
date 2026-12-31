"""Projets PaaS sur une zone Proxmox : hôte Docker partagé ou dédié, piloté par l'agent invité,
derrière le répartiteur Traefik de la zone (pilotes et secrets remplacés par des faux)."""

from types import SimpleNamespace

import pytest
import yaml
from synelia_contract import modeles as m
from synelia_kernel import erreurs
from synelia_kernel.marque import marque_courante, marquer

from synelia import cibles
from synelia.modules.projets import hote_pve
from synelia.modules.projets import service as s
from synelia.modules.projets.installation import Recette


class FauxHote:
    def __init__(self) -> None:
        self.crees: list[str] = []
        self.scripts: list[str] = []
        self.ouverts: list[tuple] = []

    async def creer(self, nom, gabarit, reseau_id, etiquettes):
        self.crees.append(nom)
        return {"hote_id": f"pve/{100 + len(self.crees)}", "ip_privee": "10.9.0.5"}

    async def executer(self, hote_id, script, delai_s=600):
        self.scripts.append(script)
        return "ligne 1\nligne 2\n"

    async def ouvrir(self, hote_id, source, port):
        self.ouverts.append((hote_id, source, port))


def _ctx() -> SimpleNamespace:
    async def commit():
        return None

    return SimpleNamespace(
        org_id="org",
        session=SimpleNamespace(commit=commit),
        reglages=SimpleNamespace(
            vps_zone_espace_id="zone", url_publique="https://api", prefixe_api="/v1"
        ),
    )


@pytest.fixture
def zone(monkeypatch):
    secrets: dict[str, str] = {"paas_jeton": "j"}
    faux = FauxHote()

    async def _zone(ctx):
        return dict(secrets)

    async def _ecrire(ctx, maj):
        secrets.update(maj)

    async def _pilote(ctx, port):
        return faux

    async def _entree(ctx):
        return {"paas_lb_ip_privee": "10.9.0.2"}

    async def _sans_variables(ctx, service_id):
        return []

    async def _sans_recette(ctx, service):
        return Recette()

    monkeypatch.setattr(s, "recette_service", _sans_recette)
    monkeypatch.setattr(s, "variables_service", _sans_variables)
    monkeypatch.setattr(hote_pve, "_zone", _zone)
    monkeypatch.setattr(hote_pve, "_ecrire_zone", _ecrire)
    monkeypatch.setattr(hote_pve, "pilote_zone", _pilote)
    monkeypatch.setattr(hote_pve, "assurer_entree", _entree)
    return SimpleNamespace(secrets=secrets, faux=faux)


def _projet(pid: str) -> m.Projet:
    return m.Projet.model_construct(id=pid, cible="vm_partagee", variables=[])


def _service(sid: str, type_: str = "web") -> m.ServiceProjet:
    return m.ServiceProjet.model_construct(
        id=sid,
        type=type_,
        moteur=None,
        portConteneur=8080,
        environnement="production",
        ressources=m.Ressources(cpu=1, ramMo=512, diskGo=10),
    )


async def test_hote_partage_un_reseau_par_projet(zone):
    ctx = _ctx()
    a, b = _projet("projet-a"), _projet("projet-b")
    await s._installer_service_pve(ctx, _service("svc-a"), a, "nginx:1")
    await s._installer_service_pve(ctx, _service("svc-b"), b, "nginx:1")
    await s._installer_service_pve(ctx, _service("svc-db", "base"), b, "postgres:17")

    assert zone.faux.crees == ["paas-partage"]  # un seul hôte pour toute la zone
    assert zone.faux.ouverts == [("pve/101", "10.9.0.2", 80)]  # seul le répartiteur y entre
    installation, svc_a, svc_b, base = zone.faux.scripts
    assert "docker-compose-v2" in installation and "traefik" in installation
    assert "docker-cli docker-compose" in installation  # le gabarit Debian n'a pas `-v2`
    assert '"nofile"' in installation and '"max-size"' in installation
    res_a, res_b = hote_pve.reseau_projet(a), hote_pve.reseau_projet(b)
    assert res_a != res_b and f"name: {res_a}" in svc_a and f"name: {res_b}" in svc_b
    assert f"docker network connect {res_a}" in svc_a and "traefik-dynamic" in svc_a
    assert "traefik-dynamic" not in base  # une base reste interne au projet
    assert zone.secrets["paas_route_svc-a"] == f"{s.domaine_service_vm('svc-a')} 10.9.0.5"
    assert "paas_route_svc-db" not in zone.secrets

    conf = await hote_pve.configuration_traefik(ctx, "Bearer j")
    assert conf["http"]["routers"]["svc-b"]["rule"] == f"Host(`{s.domaine_service_vm('svc-b')}`)"
    assert conf["http"]["services"]["svc-b"]["loadBalancer"]["servers"] == [
        {"url": "http://10.9.0.5:80"}
    ]
    with pytest.raises(erreurs.AppError) as e:
        await hote_pve.configuration_traefik(ctx, "Bearer faux")
    assert e.value.statut == 401

    await s._supprimer_service_vm(ctx, _service("svc-a"), a)
    assert zone.secrets["paas_route_svc-a"] == ""
    await hote_pve.supprimer_hote_projet(ctx, a)
    assert zone.faux.scripts[-1].startswith(f"docker network rm {res_a}")


def test_compose_ne_laisse_rien_injecter():
    """Sur l'hôte partagé, l'image et les variables d'un client ne doivent ajouter aucune clé
    Compose ni fermer le heredoc du script exécuté en root."""
    image = "nginx\n    privileged: true"
    env = {"A": f"x\n{hote_pve._FIN}\nrm -rf /", "B": 'a"b: #é', "C": "${HOME}"}
    compose, _ = s.construire_service_stack_vm(_service("svc-a"), image, env, 80, None, "r")
    assert hote_pve._FIN not in compose.splitlines()
    (service,) = yaml.safe_load(compose)["services"].values()
    assert set(service) == {
        "container_name",
        "image",
        "restart",
        "environment",
        "networks",
        "mem_limit",
        "cpu_shares",
    }
    assert service["image"] == image
    assert service["environment"] == [f"A={env['A']}", f"B={env['B']}", "C=$${HOME}"]


async def test_entree_sert_les_noms_clients_en_https_et_le_sftp(zone, monkeypatch):
    ctx = SimpleNamespace(org_id="org")
    zone.secrets["paas_sftp_ouverts"] = "20"
    await hote_pve.publier_route(ctx, "h1_provisoire", "a.cloud.dev01.ovh.smile.ci", "10.9.0.5")
    await hote_pve.publier_route(ctx, "h1_site", "www.client.ci", "10.9.0.5")
    # L'entrée est partagée entre organisations : ni règle injectée, ni nom d'un autre client.
    for hote, code in (
        ("x`) || Host(`y.ci", "hote_invalide"),
        ("WWW.client.ci", "hote_deja_route"),
    ):
        with pytest.raises(erreurs.AppError) as e:
            await hote_pve.publier_route(ctx, "h2_site", hote, "10.9.0.6")
        assert e.value.code == code
    await hote_pve.publier_route(ctx, "h1_site", "www.client.ci", "10.9.0.7")  # rejouable

    entrees: list[int] = []

    async def _entree(ctx):
        return {**zone.secrets, "paas_vip": "196.0.0.1", "paas_lb_vm_id": "pve/1"}

    async def _ecouteurs(secrets, spec):
        entrees.append(len(spec.ecouteurs))

    monkeypatch.setattr(hote_pve, "assurer_entree", _entree)
    monkeypatch.setattr(
        hote_pve, "_spec_entree", lambda c, z, n: SimpleNamespace(ecouteurs=[0] * n)
    )
    zone.faux.ecouteurs = _ecouteurs
    assert await hote_pve.ouvrir_sftp(ctx, "h1", "10.9.0.7") == ("196.0.0.1", 49000)
    assert await hote_pve.ouvrir_sftp(ctx, "h1", "10.9.0.7") == ("196.0.0.1", 49000)
    for i in range(2, 21):
        await hote_pve.ouvrir_sftp(ctx, f"h{i}", "10.9.0.8")
    assert entrees == []  # l'entrée ne redémarre pas dans un lot déjà ouvert
    assert (await hote_pve.ouvrir_sftp(ctx, "h21", "10.9.0.8"))[1] == 49020
    assert entrees == [40]

    conf = await hote_pve.configuration_traefik(ctx, "Bearer j")
    assert conf["http"]["routers"]["h1_site-tls"]["tls"] == {"certResolver": "le"}
    assert "h1_provisoire-tls" not in conf["http"]["routers"]
    assert conf["tcp"]["services"]["sftp-49000"]["loadBalancer"]["servers"] == [
        {"address": "10.9.0.7:2222"}
    ]
    await hote_pve.fermer_hebergement(ctx, "h1", sftp_seul=True)
    conf = await hote_pve.configuration_traefik(ctx, "Bearer j")
    assert "sftp-49000" not in conf["tcp"]["routers"] and "h1_site" in conf["http"]["routers"]
    await hote_pve.fermer_hebergement(ctx, "h1")
    conf = await hote_pve.configuration_traefik(ctx, "Bearer j")
    assert "http" not in conf and len(conf["tcp"]["routers"]) == 20  # h2 à h21 intacts


async def test_serveurs_d_un_essai_coupe_supprimes_avant_d_en_creer(monkeypatch):
    """L'entrée partagée porte la marque de son IP, jamais celle du travail qui l'a fait naître ;
    l'hôte d'un projet porte celle du travail."""
    purges, marques = [], []
    secrets = {"paas_ip_id": "ip-ancienne"}

    class Faux(FauxHote):
        async def creer(self, *a):
            marques.append(marque_courante.get())
            if len(a) == 1:
                return {"lb_vm_id": "pve/9", "lb_ip_privee": "10.9.0.2", "vip": "196.0.0.2"}
            return await super().creer(*a)

    class FauxDepot:
        def __init__(self, *_a, **_kw): ...
        async def trouver(self, *_a):
            return None

        async def creer(self, *_a, **_kw): ...

    async def _zone(_ctx):
        return dict(secrets)

    async def _ecrire(_ctx, maj):
        secrets.update(maj)

    async def _pilote(_ctx, _port, faux=Faux()):
        return faux

    async def _purger(_ctx, espace_id, marque):
        purges.append((espace_id, marque))

    async def _adresse(_ctx, _espace_id):
        return "196.0.0.2/24@196.0.0.1"

    async def _besoin(_ctx, _projet):
        return 1, 2, 20

    monkeypatch.setattr(s, "besoin_projet", _besoin)
    monkeypatch.setattr(hote_pve, "Depot", FauxDepot)
    monkeypatch.setattr(hote_pve, "_zone", _zone)
    monkeypatch.setattr(hote_pve, "_ecrire_zone", _ecrire)
    monkeypatch.setattr(hote_pve, "pilote_zone", _pilote)
    monkeypatch.setattr(cibles, "adresse_libre", _adresse)
    monkeypatch.setattr(cibles, "supprimer_serveurs_marques", _purger)
    with marquer("travail/0"):
        await hote_pve.assurer_hote(_ctx(), _projet("projet-a"), "services: {}")
    assert purges == [("zone", "travail"), ("zone", "ip-ancienne")]
    assert marques == ["travail/0", secrets["paas_ip_id"]]
    assert secrets["paas_ip_id"] != "ip-ancienne"
