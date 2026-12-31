"""Projets PaaS sur une zone Proxmox : hôte Docker partagé ou dédié, piloté par l'agent invité,
derrière le répartiteur Traefik de la zone (pilotes et secrets remplacés par des faux)."""

from types import SimpleNamespace

import pytest
import yaml
from synelia_contract import modeles as m
from synelia_kernel import erreurs

from synelia.modules.projets import hote_pve
from synelia.modules.projets import service as s


class FauxHote:
    def __init__(self) -> None:
        self.crees: list[str] = []
        self.scripts: list[str] = []
        self.ouverts: list[tuple] = []

    async def creer(self, nom, gabarit, reseau_id, etiquettes):
        self.crees.append(nom)
        return {"hote_id": f"pve/{100 + len(self.crees)}", "ip_privee": "10.9.0.5"}

    async def executer(self, hote_id, script):
        self.scripts.append(script)
        return "ligne 1\nligne 2\n"

    async def ouvrir(self, hote_id, source, port):
        self.ouverts.append((hote_id, source, port))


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

    monkeypatch.setattr(hote_pve, "_zone", _zone)
    monkeypatch.setattr(hote_pve, "_ecrire_zone", _ecrire)
    monkeypatch.setattr(hote_pve, "pilote_zone", _pilote)
    monkeypatch.setattr(hote_pve, "assurer_entree", _entree)
    return SimpleNamespace(secrets=secrets, faux=faux)


def _projet(pid: str) -> m.Projet:
    return m.Projet.model_construct(id=pid, cible="vm_partagee", variables=[])


def _service(sid: str, type_: str = "web") -> m.ServiceProjet:
    return m.ServiceProjet.model_construct(
        id=sid, type=type_, moteur=None, portConteneur=8080, environnement="production"
    )


async def test_hote_partage_un_reseau_par_projet(zone):
    ctx = SimpleNamespace(org_id="org")
    a, b = _projet("projet-a"), _projet("projet-b")
    await s._installer_service_pve(ctx, _service("svc-a"), a, "nginx:1")
    await s._installer_service_pve(ctx, _service("svc-b"), b, "nginx:1")
    await s._installer_service_pve(ctx, _service("svc-db", "base"), b, "postgres:17")

    assert zone.faux.crees == ["paas-partage"]  # un seul hôte pour toute la zone
    assert zone.faux.ouverts == [("pve/101", "10.9.0.2", 80)]  # seul le répartiteur y entre
    installation, svc_a, svc_b, base = zone.faux.scripts
    assert "docker-compose-v2" in installation and "traefik" in installation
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

    assert await s.journaux_service_vm(ctx, _service("svc-a"), a) == ["ligne 1", "ligne 2"]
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
    assert set(service) == {"image", "restart", "environment", "networks"}
    assert service["image"] == image
    assert service["environment"] == [f"A={env['A']}", f"B={env['B']}", "C=$${HOME}"]
