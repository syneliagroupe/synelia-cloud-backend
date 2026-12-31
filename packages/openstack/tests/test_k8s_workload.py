"""Protège `K8sWorkloadReel._construire_kubeconfig` : bug réel trouvé en audit du module
observabilité (2026-09-14) — quand Magnum répond une erreur sur `GET /certificates/{id}`
(ex. cluster PaaS dont le certificat a disparu côté Barbican, cas déjà documenté dans
DEMO-TODO.md), l'exception `openstack.exceptions.HttpException` brute remontait telle
quelle jusqu'au routeur, qui la laissait passer en `500 erreur_interne` opaque au lieu du
`424 amont_indisponible` attendu partout ailleurs quand une intégration amont ne répond
pas (`synelia_openstack.erreurs.traduire`, déjà utilisé par `compute.py`/`block_storage.py`
pour le même motif)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from synelia_kernel.erreurs import AppError
from synelia_openstack.k8s_workload import ETIQUETTE_ORG, ETIQUETTE_RESSOURCE, K8sWorkloadReel


class HttpException(Exception):
    """Doublure minimale : `synelia_openstack.erreurs.traduire` identifie l'exception par
    `type(exc).__name__`, jamais par `isinstance` — inutile de dépendre de la vraie classe."""


def test_certificat_manquant_devient_un_424_pas_un_500(monkeypatch):
    cim = SimpleNamespace(
        get_cluster=lambda cluster_id: SimpleNamespace(api_address="https://k8s:6443"),
        get_cluster_certificate=lambda cluster_id: (_ for _ in ()).throw(
            HttpException(f"No ClusterCertificate found for {cluster_id}")
        ),
    )
    conn = SimpleNamespace(container_infrastructure_management=cim)
    monkeypatch.setattr("synelia_openstack.fabrique.connexion_magnum", lambda: conn)
    monkeypatch.setattr("synelia_openstack.k8s_workload.time.sleep", lambda _: None)

    with pytest.raises(AppError) as exc_info:
        K8sWorkloadReel()._construire_kubeconfig("cluster-1")  # noqa: SLF001

    assert exc_info.value.statut == 424


def _pod(attente=None, image_id=""):
    etat = SimpleNamespace(state=SimpleNamespace(waiting=attente), image_id=image_id)
    return SimpleNamespace(
        metadata=SimpleNamespace(creation_timestamp=1),
        status=SimpleNamespace(container_statuses=[etat]),
    )


@pytest.mark.parametrize("pret", [True, False])
def test_attendre_deployment_ne_croit_pas_l_ancienne_version(monkeypatch, pret):
    """L'ancien pod sert encore pendant la mise à jour : « disponible » ne suffit pas."""
    from kubernetes import client

    ancienne = SimpleNamespace(
        observed_generation=1, updated_replicas=1, available_replicas=1, replicas=1
    )
    nouvelle = SimpleNamespace(
        observed_generation=2, updated_replicas=1, available_replicas=1, replicas=1
    )
    statuts = iter([ancienne, nouvelle if pret else ancienne])
    deploiement = lambda *_: SimpleNamespace(  # noqa: E731
        status=next(statuts, ancienne),
        spec=SimpleNamespace(replicas=1),
        metadata=SimpleNamespace(generation=2),
    )
    attente = SimpleNamespace(reason="ImagePullBackOff", message="introuvable")
    pod = _pod(image_id="docker.io/x@sha256:abc") if pret else _pod(attente)
    monkeypatch.setattr(
        client, "AppsV1Api", lambda _: SimpleNamespace(read_namespaced_deployment=deploiement)
    )
    monkeypatch.setattr(
        client,
        "CoreV1Api",
        lambda _: SimpleNamespace(list_namespaced_pod=lambda *a, **k: SimpleNamespace(items=[pod])),
    )
    monkeypatch.setattr(K8sWorkloadReel, "_api_client", lambda self: None)
    horloge = iter(range(0, 1000, 10))
    monkeypatch.setattr(
        "synelia_openstack.k8s_workload.time",
        SimpleNamespace(monotonic=lambda: next(horloge), sleep=lambda _: None),
    )
    if pret:
        assert K8sWorkloadReel().attendre_deployment("ns", "x", 60) == "docker.io/x@sha256:abc"
    else:
        with pytest.raises(AppError, match="ImagePullBackOff") as exc_info:
            K8sWorkloadReel().attendre_deployment("ns", "x", 60)
        assert exc_info.value.statut == 424


def test_le_collecteur_lit_les_etiquettes_posees_sur_les_pods(monkeypatch):
    from kubernetes import client

    poses = []
    api = SimpleNamespace(
        create_namespaced_deployment=lambda ns, d: poses.append(d),
        create_namespaced_service=lambda ns, s: None,
    )
    monkeypatch.setattr(K8sWorkloadReel, "_api_client", lambda self: None)
    monkeypatch.setattr(K8sWorkloadReel, "_retirer_cronjob", lambda self, *a: None)
    monkeypatch.setattr(client, "AppsV1Api", lambda _: api)
    monkeypatch.setattr(client, "CoreV1Api", lambda _: api)
    etiquettes = {ETIQUETTE_ORG: "org-a", ETIQUETTE_RESSOURCE: "svc-1"}
    K8sWorkloadReel().appliquer_deployment("ns", "web", "nginx", etiquettes=etiquettes)
    [d] = poses
    assert d.spec.template.metadata.labels == {**etiquettes, "app": "web"}
    assert d.spec.selector.match_labels == {"app": "web"}  # immuable une fois posé

    collecteur = Path(__file__).parents[3] / "docs/runbooks/journaux-vector.yaml"
    assert all(e in collecteur.read_text() for e in etiquettes)


@pytest.mark.parametrize("reussit", [True, False])
def test_executer_tache(monkeypatch, reussit):
    """Le Job porte sa propre étiquette : ses pods ne doivent pas répondre à la place du service."""
    from kubernetes import client

    volumes, jobs = [], []
    etat = SimpleNamespace(succeeded=reussit, failed=not reussit, conditions=None)
    lots = SimpleNamespace(
        create_namespaced_job=lambda ns, corps: jobs.append(corps),
        read_namespaced_job=lambda *_: SimpleNamespace(status=etat),
    )
    k = K8sWorkloadReel()
    monkeypatch.setattr(client, "BatchV1Api", lambda _: lots)
    monkeypatch.setattr(k, "_api_client", lambda: None)
    monkeypatch.setattr(k, "_assurer_volumes", lambda *a: volumes.append(a))
    monkeypatch.setattr(k, "journaux", lambda ns, nom, n: f"journal de {nom}")

    def lancer():
        return k.executer_tache(
            "ns",
            "svc-a-copies",
            "i:1",
            ["true"],
            {"A": "b"},
            montage="/c",
            disque_go=10,
            attente_s=5,
        )

    if reussit:
        assert lancer().startswith("journal de svc-a-copies-")
    else:
        with pytest.raises(AppError, match="journal de svc-a-copies-"):
            lancer()
    (job,) = jobs
    assert volumes == [("ns", "svc-a-copies", ["svc-a-copies"], 10)]
    assert job.spec.template.metadata.labels == {"app": job.metadata.name}
    assert job.spec.backoff_limit == 0 and job.spec.template.spec.restart_policy == "Never"


def test_journaux_rend_des_lignes(monkeypatch):
    """Le vrai client, sur une réponse de cluster : il rendait « b'…\\n' » d'un seul tenant."""
    import json

    import urllib3
    from kubernetes import client

    def repondre(self, methode, url, **_k):
        pod = {"metadata": {"name": "p", "creationTimestamp": "2026-12-31T17:00:00Z"}}
        corps = "2026-12-31T17:00:01Z prêt\n2026-12-31T17:00:02Z écoute\n"
        if not url.partition("?")[0].endswith("/log"):
            corps = json.dumps({"items": [pod]})
        return urllib3.HTTPResponse(body=corps.encode(), status=200, preload_content=True)

    monkeypatch.setattr(urllib3.PoolManager, "request", repondre)
    monkeypatch.setattr(K8sWorkloadReel, "_api_client", lambda _: client.ApiClient())
    assert K8sWorkloadReel().journaux("ns", "svc", 5).splitlines() == [
        "2026-12-31T17:00:01Z prêt",
        "2026-12-31T17:00:02Z écoute",
    ]
