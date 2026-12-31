"""Protège `ComputeOpenStack._deja_dans_etat_cible` / `action()` : bug réel trouvé en démo
(2026-09-08) — `vm.power.stop` remontait un 409 brut « Cannot 'stop' instance ... while it is in
vm_state stopped » quand la base croyait la VM `running` mais Nova l'avait déjà `SHUTOFF`
(dérive DB/Nova, ex. coupure lab avec redémarrage des invités). Un `stop`/`start` déjà atteint
côté Nova doit être un succès sincère (DB resynchronisée), pas une erreur — mais un vrai conflit
(état différent, ou 409 sur un `redemarrage`, sans équivalent « déjà atteint ») doit continuer de
remonter tel quel."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from synelia_kernel import erreurs
from synelia_kernel.marque import marquer
from synelia_openstack.compute import ComputeOpenStack
from synelia_testing import connexion_lab, sur_lab_reel


class ConflictException(Exception):
    """Doublure minimale : le code de production identifie le conflit Nova par
    `type(exc).__name__ == "ConflictException"` (même motif que `synelia_openstack.erreurs`),
    jamais par `isinstance` — inutile de dépendre de la vraie classe `openstack.exceptions.*`
    pour ce test."""


class AutreException(Exception):
    pass


def _connexion(statut_reel: str):
    return SimpleNamespace(
        compute=SimpleNamespace(get_server=lambda serveur_id: SimpleNamespace(status=statut_reel))
    )


def test_arret_deja_shutoff_est_un_succes():
    compute = ComputeOpenStack()
    exc = ConflictException("Cannot 'stop' instance abc while it is in vm_state stopped")
    assert compute._deja_dans_etat_cible(exc, "arret", _connexion("SHUTOFF"), "abc") is True


def test_demarrage_deja_active_est_un_succes():
    compute = ComputeOpenStack()
    exc = ConflictException("Cannot 'start' instance abc while it is in vm_state active")
    assert compute._deja_dans_etat_cible(exc, "demarrage", _connexion("ACTIVE"), "abc") is True


def test_conflit_dans_un_autre_etat_reste_une_erreur():
    # Le message ne mentionne pas l'état visé par CETTE action (ex. verrouillé/task_state en
    # cours) : un vrai conflit, ne pas absorber.
    compute = ComputeOpenStack()
    exc = ConflictException("Cannot 'stop' instance abc while it is in vm_state building")
    assert compute._deja_dans_etat_cible(exc, "arret", _connexion("BUILDING"), "abc") is False


def test_message_correspond_mais_relecture_nova_contredit():
    # Le message dit « stopped » mais un GET frais montre autre chose (état changé entre-temps,
    # ou format de message trompeur) : pas de succès affirmé sans confirmation réelle.
    compute = ComputeOpenStack()
    exc = ConflictException("Cannot 'stop' instance abc while it is in vm_state stopped")
    assert compute._deja_dans_etat_cible(exc, "arret", _connexion("ACTIVE"), "abc") is False


def test_redemarrage_n_a_pas_d_etat_deja_atteint():
    # Pas d'entrée pour `redemarrage` dans `_VM_STATE_CIBLE` : un 409 dessus est toujours un
    # vrai conflit (aucun « état déjà redémarré » n'existe côté Nova).
    compute = ComputeOpenStack()
    exc = ConflictException("Cannot 'reboot' instance abc while it is in vm_state active")
    assert compute._deja_dans_etat_cible(exc, "redemarrage", _connexion("ACTIVE"), "abc") is False


def test_autre_type_d_exception_nest_jamais_absorbe():
    compute = ComputeOpenStack()
    exc = AutreException("Cannot 'stop' instance abc while it is in vm_state stopped")
    assert compute._deja_dans_etat_cible(exc, "arret", _connexion("SHUTOFF"), "abc") is False


def test_serveur_marque_a_la_creation_et_retrouve_par_sa_marque(monkeypatch):
    crees, supprimes, filtres = [], [], []

    def lister(**kw):
        filtres.append(kw)
        return [
            SimpleNamespace(id="a", metadata={"synelia_travail": "t1/1"}),
            SimpleNamespace(id="b", metadata={"synelia_travail": "t10/1"}),
            SimpleNamespace(id="c", metadata={}),
        ]

    nova = SimpleNamespace(
        create_server=lambda **kw: crees.append(kw) or SimpleNamespace(id="a"),
        wait_for_server=lambda s, wait: SimpleNamespace(id="a", status="ACTIVE", addresses={}),
        servers=lister,
    )
    compute = ComputeOpenStack()
    images = [
        SimpleNamespace(id="img-a", properties={"synelia_travail": "t1/2"}),
        SimpleNamespace(id="img-b", properties={}),
    ]
    glance = SimpleNamespace(
        images=lambda: images, delete_image=lambda i, ignore_missing: supprimes.append(i)
    )
    connexion = SimpleNamespace(compute=nova, image=glance, current_project_id="plateforme")
    monkeypatch.setattr(compute, "_c", lambda: connexion)
    monkeypatch.setattr(compute, "supprimer_serveur", supprimes.append)
    with marquer("t1/1"):
        compute.creer_serveur(nom="x", image_id="i", gabarit_id="g")
    compute.creer_serveur(nom="y", image_id="i", gabarit_id="g")
    assert crees[0]["metadata"]["synelia_travail"] == "t1/1"
    assert "synelia_travail" not in crees[1]["metadata"]
    compute.supprimer_marques("t1", "projet")
    assert set(supprimes) == {"a", "img-a"}
    assert [f["project_id"] for f in filtres] == ["projet", "plateforme"]


def test_essayer_image_sans_reseau_puis_supprimee(monkeypatch):
    crees, supprimes = [], []
    nova = SimpleNamespace(
        get_server=lambda _id: SimpleNamespace(flavor=SimpleNamespace(original_name="g1", id=None)),
        find_flavor=lambda nom, ignore_missing: SimpleNamespace(id=f"id-{nom}"),
        create_server=lambda **kw: crees.append(kw) or SimpleNamespace(id="essai"),
        wait_for_server=lambda s, wait: s,
    )
    compute = ComputeOpenStack()
    monkeypatch.setattr(compute, "_c", lambda: SimpleNamespace(compute=nova))
    monkeypatch.setattr(compute, "supprimer_serveur", supprimes.append)
    monkeypatch.setattr(compute, "journaux", lambda _id, _n: ["Debian GNU/Linux 13", "vm login: "])
    with marquer("t1/2"):
        assert compute.essayer_image("srv-1", "img-1") is True
    assert crees[0]["networks"] == "none" and crees[0]["flavor_id"] == "id-g1"
    assert crees[0]["metadata"] == {"synelia_travail": "t1/2"}

    def _erreur(_s, wait):
        raise RuntimeError("NoValidHost")

    nova.wait_for_server = _erreur
    with pytest.raises(Exception, match="NoValidHost"):
        compute.essayer_image("srv-1", "img-1")
    assert supprimes == ["essai", "essai"]


def test_lab_nova_glance_reels():
    """Impact OpenStack réel : les gabarits viennent des flavors Nova du lab (publics
    seulement, pas l'amphora Octavia privée), les images de Glance (sans l'appliance
    `amphora` taguée). Sans lab joignable, saut honnête plutôt que faux-positif."""
    if not sur_lab_reel():
        pytest.skip("réservé au lab réel (SYNELIA_FOURNISSEUR=openstack)")
    if connexion_lab() is None:
        pytest.skip("lab réel injoignable")
    compute = ComputeOpenStack()
    gabarits = compute.gabarits()
    assert gabarits, "Nova ne renvoie aucun flavor public"
    assert all(g["vcpu"] >= 1 and g["ramGo"] >= 1 for g in gabarits)
    images = compute.images()
    assert images, "Glance ne renvoie aucune image publique"
    assert not any("amphora" in str(i.get("nom", "")).lower() for i in images), (
        "l'image amphora Octavia fuit dans le catalogue"
    )
    capacite = compute.capacite_plateforme()
    assert capacite is not None and capacite["hosts"] >= 1, (
        "capacité hyperviseurs illisible sur lab réel"
    )


@pytest.mark.parametrize("statut", ["completed", "error"])
def test_migration_jugee_sur_son_etat_pas_sur_la_machine(statut: str) -> None:
    """Nova accepte la demande puis peut la refuser ; la machine, elle, reste `ACTIVE`."""
    ancienne = SimpleNamespace(id="1", status="completed", dest_compute="comp1")
    faites = [ancienne]
    c = SimpleNamespace(
        compute=SimpleNamespace(
            hypervisors=lambda: ["comp1", "comp2"],
            migrations=lambda **_: list(faites),
            live_migrate_server=lambda *_, **__: faites.insert(
                0, SimpleNamespace(id="2", status=statut, dest_compute="comp2")
            ),
        )
    )
    compute = ComputeOpenStack()
    compute._c = lambda: c
    if statut == "completed":
        assert compute.migrer("srv") == "comp2"
    else:
        with pytest.raises(erreurs.AppError, match="n'a pas abouti"):
            compute.migrer("srv")


@pytest.mark.parametrize("fin", ["active", "killed"])
def test_instantane_attend_un_glance_lent_et_ne_laisse_pas_d_image(
    monkeypatch: pytest.MonkeyPatch, fin: str
) -> None:
    pytest.importorskip("openstack")
    from keystoneauth1.exceptions import ConnectTimeout

    monkeypatch.setattr("time.sleep", lambda _: None)
    reponses = iter(["saving", ConnectTimeout("timed out"), fin])
    supprimees: list[str] = []

    def get_image(_: str) -> SimpleNamespace:
        if isinstance(r := next(reponses), Exception):
            raise r
        return SimpleNamespace(status=r)

    serveur = SimpleNamespace(create_image=lambda *_, metadata: "img")
    c = SimpleNamespace(
        compute=SimpleNamespace(get_server=lambda _: serveur),
        image=SimpleNamespace(
            get_image=get_image, delete_image=lambda i, **_: supprimees.append(i)
        ),
    )
    compute = ComputeOpenStack()
    compute._connexion_pour = lambda _: c
    if fin == "active":
        assert compute.instantane("srv", "nuit") == "img" and not supprimees
    else:
        with pytest.raises(erreurs.AppError, match="n'a pas abouti"):
            compute.instantane("srv", "nuit")
        assert supprimees == ["img"]


@pytest.mark.parametrize("suite", [["RESIZE", "VERIFY_RESIZE", "ACTIVE"], ["RESIZE", "ACTIVE"]])
def test_redimensionnement_sans_hote_ne_passe_pas_pour_fait(
    monkeypatch: pytest.MonkeyPatch, suite: list[str]
) -> None:
    """Sans place, Nova rend la machine `ACTIVE` : on attendait `VERIFY_RESIZE` dix minutes."""
    monkeypatch.setattr("time.sleep", lambda _: None)
    statuts, confirmes = iter(suite), []
    c = SimpleNamespace(
        compute=SimpleNamespace(
            resize_server=lambda *_: None,
            get_server=lambda _: SimpleNamespace(status=next(statuts)),
            confirm_server_resize=confirmes.append,
        )
    )
    compute = ComputeOpenStack()
    compute._c = lambda: c
    if "VERIFY_RESIZE" in suite:
        compute.redimensionner("srv", "g")
        assert confirmes == ["srv"]
    else:
        with pytest.raises(erreurs.AppError, match="aucun hôte"):
            compute.redimensionner("srv", "g")


def test_ip_publique_sur_la_carte_principale(monkeypatch):
    """Neutron rend les ports sans ordre : la seconde carte ne doit pas recevoir l'adresse."""
    from synelia_openstack import fabrique
    from synelia_openstack.identite import IdentiteOpenStack

    ports = [
        SimpleNamespace(id="seconde", fixed_ips=[{"ip_address": "10.0.0.9"}]),
        SimpleNamespace(id="principale", fixed_ips=[{"ip_address": "10.0.0.5"}]),
    ]
    adresses = {"net": [{"addr": "10.0.0.5", "version": 4}, {"addr": "10.0.0.9", "version": 4}]}
    pose = {}
    c = SimpleNamespace(
        network=SimpleNamespace(
            ports=lambda device_id: iter(ports),
            update_ip=lambda ip, port_id: (
                pose.update(port=port_id) or SimpleNamespace(floating_ip_address="203.0.113.9")
            ),
        ),
        compute=SimpleNamespace(find_server=lambda *_, **__: SimpleNamespace(addresses=adresses)),
    )
    monkeypatch.setattr(fabrique, "connexion", lambda: c)
    assert IdentiteOpenStack().associer_ip_flottante("ip", "vm") == "203.0.113.9"
    assert pose == {"port": "principale"}


@pytest.mark.parametrize("etat", ["SHUTOFF", "ACTIVE"])
def test_restauration_attend_l_etat_de_depart(monkeypatch, etat):
    """Nova rend éteinte une machine qui l'était : attendre `ACTIVE` échouait au bout de 10 min."""
    attendus = []
    nova = SimpleNamespace(
        get_server=lambda _i: SimpleNamespace(status=etat),
        rebuild_server=lambda *_a: None,
        wait_for_server=lambda _s, status, wait: attendus.append(status),
    )
    monkeypatch.setattr(ComputeOpenStack, "_c", lambda _s: SimpleNamespace(compute=nova))
    ComputeOpenStack().restaurer("srv", "img")
    assert attendus == [etat]


def test_console_d_un_openstack_declare_garde_son_adresse(monkeypatch):
    from synelia_openstack import fabrique

    url = "http://10.0.0.5:6080/vnc_lite.html?path=%3Ftoken%3Dabc"
    nova = SimpleNamespace(create_console=lambda _i, console_type: {"url": url})
    monkeypatch.setattr(ComputeOpenStack, "_c", lambda _s: SimpleNamespace(compute=nova))
    publique = ComputeOpenStack().console("srv")
    assert publique.startswith("https://console.") and publique.endswith("?path=%3Ftoken%3Dabc")
    with fabrique.sur(fabrique.ConfigOpenStack("https://autre:5000", "id", "secret")):
        assert ComputeOpenStack().console("srv") == url


def test_projet_supprime_avec_tout_ce_qui_en_depend(monkeypatch):
    from unittest.mock import MagicMock

    from synelia_openstack.identite import IdentiteOpenStack

    c = MagicMock()
    c.network.routers.return_value = [SimpleNamespace(id="rtr")]
    c.network.networks.return_value = [SimpleNamespace(id="net")]
    c.network.security_groups.return_value = ["sg"]
    monkeypatch.setattr(IdentiteOpenStack, "_conn", lambda _s: c)
    IdentiteOpenStack().supprimer_projet("proj")
    c.network.delete_router.assert_called_once()
    c.network.delete_network.assert_called_once_with("net", ignore_missing=True)
    c.network.delete_security_group.assert_called_once_with("sg", ignore_missing=True)
    c.identity.delete_user.assert_called_once()
    c.identity.delete_project.assert_called_once()
    # Projet déjà parti : rien à lister sous un identifiant inconnu.
    c.identity.find_project.return_value = None
    IdentiteOpenStack().supprimer_projet("proj")
    c.identity.delete_project.assert_called_once()


def test_marques_load_balancer_et_volume(monkeypatch):
    """Ce qu'un travail interrompu a créé hors de Nova se retrouve par sa marque, pas le reste."""
    from unittest.mock import MagicMock

    from synelia_openstack.block_storage import BlockStorageOpenStack
    from synelia_openstack.network import NetworkOpenStack

    c = MagicMock()
    lb = {"vip_port_id": "port"}
    c.load_balancer.load_balancers.return_value = [
        SimpleNamespace(id="lb1", description="t1/1", **lb),
        SimpleNamespace(id="lb2", description="t10/1", **lb),
    ]
    c.load_balancer.find_load_balancer.return_value = None
    c.network.ips.return_value = ["fip"]
    monkeypatch.setattr(NetworkOpenStack, "_c", lambda _s: c)
    NetworkOpenStack().supprimer_marques("t1", "projet")
    c.load_balancer.delete_load_balancer.assert_called_once_with(
        "lb1", cascade=True, ignore_missing=True
    )
    c.network.delete_ip.assert_called_once()

    c.block_storage.volumes.return_value = [
        SimpleNamespace(
            id="v1", metadata={"synelia_travail": "t1/0"}, attachments=[{"server_id": "s"}]
        ),
        SimpleNamespace(id="v2", metadata={}, attachments=[]),
    ]
    monkeypatch.setattr(BlockStorageOpenStack, "_c", lambda _s: c)
    BlockStorageOpenStack().supprimer_marques("t1", "projet")
    c.compute.delete_volume_attachment.assert_called_once()
    c.block_storage.delete_volume.assert_called_once_with("v1", ignore_missing=True)


def test_volume_ne_en_erreur_est_retire(monkeypatch):
    from unittest.mock import MagicMock

    from synelia_openstack.block_storage import BlockStorageOpenStack

    c = MagicMock()
    c.block_storage.wait_for_status.side_effect = RuntimeError("volume en erreur")
    monkeypatch.setattr(BlockStorageOpenStack, "_c", lambda _s: c)
    with pytest.raises(erreurs.AppError):
        BlockStorageOpenStack().creer_volume(nom="v", taille_go=1)
    c.block_storage.delete_volume.assert_called_once()
