"""Une lecture coupée par l'amont se relit une fois ; une écriture, jamais."""

import socket
import threading

import pytest
from synelia_openstack import fabrique


@pytest.fixture
def amont_qui_coupe():
    """Ferme la première connexion sans répondre, puis répond `{}` ; note chaque requête."""
    pytest.importorskip("openstack")
    vues: list[str] = []
    s = socket.create_server(("127.0.0.1", 0))

    def servir() -> None:
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            with c:
                vues.append(c.recv(4096).split(b" ")[0].decode())
                if len(vues) > 1:
                    c.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
                    )

    threading.Thread(target=servir, daemon=True).start()
    yield f"http://127.0.0.1:{s.getsockname()[1]}", vues
    s.close()


def test_une_lecture_coupee_se_relit(amont_qui_coupe):
    url, vues = amont_qui_coupe
    c = fabrique._ouvrir(auth_type="none", endpoint=url)
    assert c.session.get(url).status_code == 200
    assert vues == ["GET", "GET"]


def test_une_ecriture_coupee_n_est_pas_rejouee(amont_qui_coupe):
    url, vues = amont_qui_coupe
    c = fabrique._ouvrir(auth_type="none", endpoint=url)
    with pytest.raises(Exception, match="connect"):
        c.session.post(url, json={})
    assert vues == ["POST"]


def test_kubernetes_est_releve_quand_magnum_est_au_catalogue():
    """`has_service` attend le nom officiel du type, pas l'alias publié par Magnum : sans lui, un
    OpenStack déclaré n'offrait jamais Kubernetes."""
    types = pytest.importorskip("os_service_types").ServiceTypes()
    assert all(types.is_official(s) for s in fabrique._SERVICES)


def test_une_image_de_noeud_kubernetes_n_est_pas_un_systeme(monkeypatch):
    from types import SimpleNamespace as N

    from synelia_openstack.compute import ComputeOpenStack

    def image(nom: str) -> N:
        return N(
            id=nom, name=nom, tags=[], os_distro="ubuntu", os_version="", architecture="", size=0
        )

    glance = N(images=lambda **_: [image("ubuntu-24.04-kube-v1.33.12"), image("ubuntu-24.04")])
    monkeypatch.setattr(ComputeOpenStack, "_c", lambda _: N(image=glance))
    assert [i["nom"] for i in ComputeOpenStack().images()] == ["ubuntu-24.04"]


def test_kubeconfig_d_un_client_sans_cluster_paas(monkeypatch):
    from synelia_openstack import k8s_workload

    monkeypatch.delenv(k8s_workload.ENV_CLUSTER_ID, raising=False)
    monkeypatch.setattr(
        k8s_workload.K8sWorkloadReel, "_construire_kubeconfig", lambda _, cid: {"pour": cid}
    )
    assert k8s_workload.construire_kubeconfig("client") == {"pour": "client"}
