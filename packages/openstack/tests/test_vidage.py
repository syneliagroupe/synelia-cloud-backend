"""Le vidage d'un essai ne supprime que ce qui est dans son domaine, même si l'amont ignore les
filtres et rend les ressources de tout le monde."""

from types import SimpleNamespace as N
from unittest.mock import MagicMock

import pytest
from synelia_openstack import block_storage, compute, fabrique, identite, vidage


def test_vider_ne_touche_que_l_essai(monkeypatch):
    code, faits = "essai-ab12cd34", []
    ici = lambda i: [N(id=f"{i}-essai", project_id="p"), N(id=f"{i}-client", project_id="autre")]  # noqa: E731
    c = MagicMock()
    c.has_service = lambda s: s == "block-storage"
    c.image.images.return_value = [N(id="i-essai", name=code), N(id="i-client", name="ubuntu")]
    c.identity.find_domain.return_value = N(id="d")
    c.identity.projects.return_value = [N(id="p", domain_id="d"), N(id="autre", domain_id="x")]
    c.identity.users.return_value = [N(id="u", domain_id="x")]
    c.compute.servers.return_value = ici("vm")
    c.block_storage.snapshots.return_value = ici("snap")
    c.block_storage.volumes.return_value = ici("vol")
    c.network.ips.return_value = ici("ip")
    c.network.routers.return_value = ici("rtr")
    c.network.networks.return_value = ici("net")
    c.network.security_groups.return_value = ici("sg")
    monkeypatch.setattr(fabrique, "connexion", lambda: c)
    for cls, nom in (
        (compute.ComputeOpenStack, "supprimer_serveur"),
        (block_storage.BlockStorageOpenStack, "supprimer_snapshot"),
        (block_storage.BlockStorageOpenStack, "supprimer"),
        (identite.IdentiteOpenStack, "supprimer_routeur"),
    ):
        monkeypatch.setattr(cls, nom, lambda self, i: faits.append(i))
    vidage.vider(code)
    assert faits == ["vm-essai", "snap-essai", "vol-essai", "rtr-essai"]
    for appel, attendu in (
        (c.image.delete_image, "i-essai"),
        (c.network.delete_ip, "ip-essai"),
        (c.network.delete_network, "net-essai"),
        (c.network.delete_security_group, "sg-essai"),
        (c.identity.delete_domain, "d"),
    ):
        appel.assert_called_once_with(attendu, ignore_missing=True)
    c.compute.delete_keypair.assert_called_once_with(code, ignore_missing=True)
    c.identity.find_domain.return_value = None
    vidage.vider(code)  # rejouable
    with pytest.raises(ValueError):
        vidage.vider("")
