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
