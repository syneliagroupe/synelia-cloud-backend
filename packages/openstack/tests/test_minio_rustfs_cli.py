"""Adaptation CLI RustFS (`rc` symlinké en `mc`) pour IAM et policies anonymes."""

from __future__ import annotations

import io
import os
import secrets
import time

import pytest
from minio.error import S3Error
from synelia_kernel.erreurs import AppError
from synelia_openstack.minio import MinioReel, _client_s3


def test_adapter_anonymous_set_vers_rc(monkeypatch):
    m = MinioReel.__new__(MinioReel)
    m._cli_rustfs = True
    assert m._adapter_args_mc(("anonymous", "set", "none", "syn/bkt")) == [
        "bucket",
        "anonymous",
        "set",
        "private",
        "syn/bkt",
    ]
    assert m._adapter_args_mc(("anonymous", "set", "download", "syn/bkt")) == [
        "bucket",
        "anonymous",
        "set",
        "download",
        "syn/bkt",
    ]


def test_adapter_passe_minio_mc_inchange(monkeypatch):
    m = MinioReel.__new__(MinioReel)
    m._cli_rustfs = False
    args = ("admin", "user", "add", "syn", "k", "s")
    assert m._adapter_args_mc(args) == list(args)


# ── Réglages d'un bucket, contre un vrai serveur ─────────────────────────────
# Sautés sans serveur. Pour les jouer, deux RustFS sur un même réseau docker, le binaire `rc`
# (image rustfs/rc) lié en `mc` dans le PATH, puis :
#   SYNELIA_TEST_S3_URL=http://<ip1>:9000 SYNELIA_TEST_S3_REPLIQUE_URL=http://<ip2>:9000
#   SYNELIA_TEST_S3_USER=… SYNELIA_TEST_S3_PASSWORD=…
URL = os.environ.get("SYNELIA_TEST_S3_URL")
REPLIQUE = os.environ.get("SYNELIA_TEST_S3_REPLIQUE_URL")
avec_serveur = pytest.mark.skipif(not URL, reason="SYNELIA_TEST_S3_URL absent")
avec_replique = pytest.mark.skipif(not REPLIQUE, reason="SYNELIA_TEST_S3_REPLIQUE_URL absent")


@pytest.fixture
def amont(monkeypatch):
    user = os.environ.get("SYNELIA_TEST_S3_USER", "")
    mdp = os.environ.get("SYNELIA_TEST_S3_PASSWORD", "")
    monkeypatch.setenv("SYNELIA_MINIO_URL", URL or "")
    monkeypatch.setenv("SYNELIA_MINIO_ROOT_USER", user)
    monkeypatch.setenv("SYNELIA_MINIO_ROOT_PASSWORD", mdp)
    if REPLIQUE:
        monkeypatch.setenv("SYNELIA_MINIO_REPLICATION_URL", REPLIQUE)
        monkeypatch.setenv("SYNELIA_MINIO_REPLICATION_USER", user)
        monkeypatch.setenv("SYNELIA_MINIO_REPLICATION_PASSWORD", mdp)
    return MinioReel()


def _nom() -> str:
    return f"test-{secrets.token_hex(6)}"


def _ecrire(c, bucket: str, cle: str = "k", contenu: bytes = b"x") -> str:
    return c.put_object(bucket, cle, io.BytesIO(contenu), len(contenu)).version_id


@avec_serveur
def test_versioning_conserve_puis_bucket_supprimable(amont):
    nom, c = _nom(), amont._client()
    amont.creer_bucket(nom)
    amont.definir_versioning(nom, True)
    premiere = _ecrire(c, nom, contenu=b"avant")
    _ecrire(c, nom, contenu=b"apres")
    c.remove_object(nom, "k")
    assert c.get_object(nom, "k", version_id=premiere).read() == b"avant"
    assert amont.usage(nom)["objets"] == 0
    amont.supprimer_bucket(nom)  # versions antérieures et marqueur compris
    assert not c.bucket_exists(nom)


@avec_serveur
def test_verrou_resiste_au_compte_racine(amont):
    nom, c = _nom(), amont._client()
    amont.creer_bucket(nom, verrouillable=True)
    amont.verrouiller_bucket(nom, 1)
    version = _ecrire(c, nom)
    with pytest.raises(S3Error):
        c.remove_object(nom, "k", version_id=version)
    with pytest.raises(AppError) as exc:
        amont.supprimer_bucket(nom)
    assert exc.value.code == "bucket_verrouille"
    # Rien n'a été touché : pas même un marqueur de suppression.
    assert c.get_object(nom, "k").read() == b"x"


@avec_serveur
def test_verrou_vide_reste_supprimable(amont):
    nom = _nom()
    amont.creer_bucket(nom, verrouillable=True)
    amont.verrouiller_bucket(nom, 1)
    amont.supprimer_bucket(nom)
    assert not amont._client().bucket_exists(nom)


@avec_serveur
def test_verrou_apres_coup_applique_ou_refuse(amont):
    """RustFS sait verrouiller un bucket existant, MinIO non : jamais un faux succès."""
    nom, c = _nom(), amont._client()
    amont.creer_bucket(nom)
    amont.definir_versioning(nom, True)
    try:
        amont.verrouiller_bucket(nom, 1)
    except AppError as exc:
        assert exc.code == "non_porte"
    else:
        with pytest.raises(S3Error):
            c.remove_object(nom, "k", version_id=_ecrire(c, nom))


@avec_serveur
def test_tailles_lisibles(amont):
    assert all({"taille_go", "objets"} == set(t) for t in amont.tailles().values())


@avec_serveur
@avec_replique
def test_replication_copie_et_s_arrete(amont):
    nom, c = _nom(), amont._client()
    distant = _client_s3(REPLIQUE, amont.root_user, amont.root_password)
    amont.creer_bucket(nom, verrouillable=True)
    amont.verrouiller_bucket(nom, 1)
    amont.repliquer_bucket(nom, "GBM", 1)
    amont.repliquer_bucket(nom, "GBM", 1)  # rejouable
    _ecrire(c, nom)
    for _ in range(40):
        if copies := list(distant.list_objects(nom, include_version=True)):
            break
        time.sleep(0.25)
    assert [o.object_name for o in copies] == ["k"]
    with pytest.raises(S3Error):  # la copie est verrouillée comme la source
        distant.remove_object(nom, "k", version_id=copies[0].version_id)
    amont.arreter_replication(nom)
    _ecrire(c, nom, "apres")
    time.sleep(3)
    assert [o.object_name for o in distant.list_objects(nom)] == ["k"]
    amont.repliquer_bucket(nom, "GBM", 1)  # et se relance


def test_replication_sans_second_site_refusee(monkeypatch):
    monkeypatch.delenv("SYNELIA_MINIO_REPLICATION_URL", raising=False)
    with pytest.raises(AppError) as exc:
        MinioReel.__new__(MinioReel).repliquer_bucket("b", "GBM")
    assert exc.value.code == "non_porte"
