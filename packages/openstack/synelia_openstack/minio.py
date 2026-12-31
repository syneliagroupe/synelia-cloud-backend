"""Amont stockage objet (S3-compatible) : MinIO, une instance unique partagée (comme AWS S3).

L'isolation par organisation se fait par le nommage des buckets (préfixés par l'organisation,
voir `synelia.modules.stockage.service.nom_reel_bucket`) et par des utilisateurs + policies IAM
scopés aux buckets demandés — pas par une instance MinIO dédiée par organisation.

Paire `MinioSimule` / `MinioReel`. Le réel n'est appelé que si `SYNELIA_MINIO_URL` est défini.
Le SDK officiel `minio` gère les buckets/objets (S3 API) ; il ne couvre pas l'administration
IAM (utilisateurs, policies), qui n'existe que dans l'API d'admin MinIO — on y accède via le
client `mc` (présent dans l'image `minio/minio` et installé dans l'image de l'API).

Réglages d'un bucket, vérifiés contre RustFS 1.1.0 et MinIO 2025-05 :
- versioning : les deux ;
- verrouillage (WORM, mode conformité) : à la création sur les deux ; après coup sur RustFS
  seulement, et il ne couvre que les objets écrits ensuite ;
- réplication : RustFS, vers une seconde instance (`SYNELIA_MINIO_REPLICATION_*`) ;
- journaux d'accès : aucun des deux. RustFS accepte `PutBucketLogging` mais n'écrit rien."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from typing import Any

from synelia_kernel import erreurs
from synelia_kernel.ids import jeton_opaque, nouvel_id

ENV_URL = "SYNELIA_MINIO_URL"
# L'adresse du même stockage vue des hôtes de projets et des clusters, qui ne sont pas sur le réseau
# de l'API. Sans elle, les copies des bases de projet restent sur l'hébergement du projet.
ENV_URL_HOTES = "SYNELIA_MINIO_URL_HOTES"
ENV_ROOT_USER = "SYNELIA_MINIO_ROOT_USER"
ENV_ROOT_PASSWORD = "SYNELIA_MINIO_ROOT_PASSWORD"
# Second site : une autre instance S3, joignable depuis la première.
ENV_REPLICATION_URL = "SYNELIA_MINIO_REPLICATION_URL"
ENV_REPLICATION_USER = "SYNELIA_MINIO_REPLICATION_USER"
ENV_REPLICATION_PASSWORD = "SYNELIA_MINIO_REPLICATION_PASSWORD"
ENV_REPLICATION_SITE = "SYNELIA_MINIO_REPLICATION_SITE"

_ALIAS = "synelia"
_ALIAS_REPLIQUE = "synelia-replique"

_ACTIONS_PAR_DROITS = {
    "lecture": ["s3:GetObject", "s3:ListBucket"],
    "ecriture": ["s3:PutObject", "s3:DeleteObject", "s3:ListBucket"],
    "lecture_ecriture": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"],
}


def _client_s3(url: str, utilisateur: str, mot_de_passe: str, region: str | None = None):
    from minio import Minio  # import paresseux : dépendance non nécessaire en simulé

    return Minio(
        url.split("://", 1)[-1],
        access_key=utilisateur,
        secret_key=mot_de_passe,
        secure=url.startswith("https://"),
        region=region,
    )


def _verrouiller(client, nom: str, retention_jours: int) -> None:
    """Rétention par défaut en mode conformité : même le compte racine ne peut ni supprimer un
    objet retenu ni raccourcir sa rétention. Relue après écriture : c'est une promesse de
    sécurité, un amont qui l'accepterait sans l'appliquer doit se voir."""
    from minio.error import S3Error
    from minio.objectlockconfig import COMPLIANCE, DAYS, ObjectLockConfig

    try:
        client.set_object_lock_config(nom, ObjectLockConfig(COMPLIANCE, retention_jours, DAYS))
        lu = client.get_object_lock_config(nom)
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, S3Error) and exc.code == "InvalidBucketState":
            raise erreurs.non_porte(
                "Le stockage objet de cette plateforme ne sait verrouiller un bucket qu'à sa "
                "création : créez un nouveau bucket verrouillé et copiez-y vos objets."
            ) from exc
        raise erreurs.amont_indisponible("minio", str(exc)) from exc
    if (lu.mode, lu.duration) != (COMPLIANCE, retention_jours):
        raise erreurs.amont_indisponible("minio", "Le verrouillage n'a pas été appliqué.")


def _premiere_retention(client, nom: str, versions: list) -> datetime | None:
    """Échéance du premier objet encore sous rétention, `None` si tout est supprimable."""
    from minio.error import S3Error

    try:
        client.get_object_lock_config(nom)
    except S3Error as exc:
        if exc.code == "ObjectLockConfigurationNotFoundError":
            return None
        raise
    for o in versions:
        if o.is_delete_marker:
            continue
        r = client.get_object_retention(nom, o.object_name, version_id=o.version_id)
        if r and r.retain_until_date > datetime.now(UTC):
            return r.retain_until_date
    return None


class MinioSimule:
    est_reel = False

    # Stockage en mémoire du processus, partagé entre toutes les instances (chaque appelant
    # recrée un `MinioSimule()` via `choisir_minio()`) : suffisant pour qu'un job simulé écrive
    # un objet et qu'une route de téléchargement le relise ensuite dans le même processus.
    _OBJETS: dict[tuple[str, str], bytes] = {}

    def creer_bucket(
        self, nom: str, region: str | None = None, verrouillable: bool = False
    ) -> dict[str, Any]:
        return {"id": nom, "taille_go": 0.0, "objets": 0}

    def supprimer_bucket(self, nom: str) -> None:
        return None

    def definir_versioning(self, nom: str, actif: bool) -> None:
        return None

    def verrouiller_bucket(self, nom: str, retention_jours: int) -> None:
        return None

    def repliquer_bucket(self, nom: str, site: str, retention_jours: int | None = None) -> None:
        return None

    def arreter_replication(self, nom: str) -> None:
        return None

    def tailles(self) -> dict[str, dict[str, Any]]:
        """Volume et nombre d'objets par bucket réel, en un seul appel."""
        return {}

    def definir_policy_bucket(self, nom: str, policy: str, policy_json: str | None = None) -> None:
        return None

    def deposer_objet(self, bucket: str, cle: str, contenu: bytes, content_type: str) -> None:
        self.creer_bucket(bucket)
        MinioSimule._OBJETS[(bucket, cle)] = contenu

    def recuperer_objet(self, bucket: str, cle: str) -> bytes | None:
        return MinioSimule._OBJETS.get((bucket, cle))

    def adresse_signee(self, methode: str, bucket: str, cle: str) -> str:
        """Une adresse qui permet, deux heures durant, `GET` ou `PUT` sur ce seul objet."""
        return f"https://obj.synelia.cloud/{bucket}/{cle}"

    def tailles_objets(self, bucket: str, prefixe: str) -> dict[str, int]:
        return {}

    def supprimer_objets(self, bucket: str, prefixe: str) -> None:
        return None

    def usage(self, nom: str) -> dict[str, Any]:
        return {"taille_go": 0.0, "objets": 0, "requetes": 0, "egress_go": 0.0}

    def creer_cle_s3(self, nom: str, buckets: list[str] | None, droits: str) -> dict[str, str]:
        return {
            "access_key_id": f"AKIA{nouvel_id()[:16].upper()}",
            "secret_access_key": jeton_opaque(32),
            "endpoint": "https://obj.synelia.cloud",
        }

    def revoquer_cle_s3(self, cle_id: str) -> None:
        return None


class MinioReel(MinioSimule):
    est_reel = True

    def __init__(self) -> None:
        self.url = os.environ[ENV_URL].rstrip("/")
        self.root_user = os.environ.get(ENV_ROOT_USER, "")
        self.root_password = os.environ.get(ENV_ROOT_PASSWORD, "")
        self._alias_pret = False
        self._cli_rustfs: bool | None = None

    # ── S3 (buckets, objets) via le SDK `minio` ───────────────────────────
    def _client(self):
        return _client_s3(self.url, self.root_user, self.root_password)

    def creer_bucket(
        self, nom: str, region: str | None = None, verrouillable: bool = False
    ) -> dict[str, Any]:
        c = self._client()
        try:
            if not c.bucket_exists(nom):
                c.make_bucket(nom, object_lock=verrouillable)
        except Exception as exc:  # noqa: BLE001
            raise erreurs.amont_indisponible("minio", str(exc)) from exc
        return {"id": nom, "taille_go": 0.0, "objets": 0}

    def supprimer_bucket(self, nom: str) -> None:
        """Vide le bucket version par version : sur un bucket versionné, supprimer une clé ne
        pose qu'un marqueur et le bucket resterait non vide. La rétention est vérifiée sur
        toutes les versions AVANT la première suppression, pour ne pas détruire à moitié."""
        c = self._client()
        try:
            if not c.bucket_exists(nom):
                return
            versions = list(c.list_objects(nom, recursive=True, include_version=True))
            protege = _premiere_retention(c, nom, versions)
        except Exception as exc:  # noqa: BLE001
            raise erreurs.amont_indisponible("minio", str(exc)) from exc
        if protege:
            raise erreurs.conflit(
                "Ce bucket est verrouillé : au moins un objet reste sous rétention jusqu'au "
                f"{protege:%d/%m/%Y}. Personne ne peut le supprimer avant cette date.",
                "bucket_verrouille",
            )
        try:
            for o in versions:
                c.remove_object(nom, o.object_name, version_id=o.version_id)
            c.remove_bucket(nom)
        except Exception as exc:  # noqa: BLE001
            raise erreurs.amont_indisponible("minio", str(exc)) from exc

    def definir_versioning(self, nom: str, actif: bool) -> None:
        from minio.versioningconfig import ENABLED, SUSPENDED, VersioningConfig

        try:
            self._client().set_bucket_versioning(
                nom, VersioningConfig(ENABLED if actif else SUSPENDED)
            )
        except Exception as exc:  # noqa: BLE001
            raise erreurs.amont_indisponible("minio", str(exc)) from exc

    def verrouiller_bucket(self, nom: str, retention_jours: int) -> None:
        _verrouiller(self._client(), nom, retention_jours)

    def repliquer_bucket(self, nom: str, site: str, retention_jours: int | None = None) -> None:
        """Copie asynchrone de chaque nouvel objet vers le bucket de même nom du second site.
        La copie est elle aussi verrouillée quand la source l'est."""
        url = os.environ.get(ENV_REPLICATION_URL, "").rstrip("/")
        if not url or site != os.environ.get(ENV_REPLICATION_SITE, "GBM"):
            raise erreurs.non_porte(
                "La réplication est indisponible : la plateforme n'a pas de stockage objet "
                f"sur le site {site}."
            )
        if not self._est_cli_rustfs():
            raise erreurs.non_porte(
                "La réplication est indisponible sur le stockage objet de cette plateforme."
            )
        utilisateur = os.environ.get(ENV_REPLICATION_USER, "")
        mot_de_passe = os.environ.get(ENV_REPLICATION_PASSWORD, "")
        distant = _client_s3(url, utilisateur, mot_de_passe)
        try:
            if not distant.bucket_exists(nom):
                # Verrouillable d'emblée : la source peut être verrouillée plus tard.
                distant.make_bucket(nom, object_lock=True)
        except Exception as exc:  # noqa: BLE001
            raise erreurs.amont_indisponible("minio", str(exc)) from exc
        if retention_jours:
            _verrouiller(distant, nom, retention_jours)
        try:
            if self._client().get_bucket_replication(nom):
                return  # règle déjà en place : le CLI refuserait un doublon
        except Exception as exc:  # noqa: BLE001
            raise erreurs.amont_indisponible("minio", str(exc)) from exc
        self._mc("alias", "set", _ALIAS_REPLIQUE, url, utilisateur, mot_de_passe)
        # fmt: off
        self._mc(
            "bucket", "replication", "add",
            "--remote-bucket", f"{_ALIAS_REPLIQUE}/{nom}",
            "--replicate", "delete-marker",
            "--id", "synelia",
            f"{_ALIAS}/{nom}",
        )
        # fmt: on

    def arreter_replication(self, nom: str) -> None:
        try:
            self._client().delete_bucket_replication(nom)
        except Exception as exc:  # noqa: BLE001
            raise erreurs.amont_indisponible("minio", str(exc)) from exc

    def tailles(self) -> dict[str, dict[str, Any]]:
        """Relevé du scanner de l'amont (`datausageinfo`) : un appel pour tous les buckets, à
        quelques minutes près, là où `usage` parcourt chaque objet."""
        import urllib3
        from minio.credentials import StaticProvider
        from minio.minioadmin import MinioAdmin

        try:
            admin = MinioAdmin(
                endpoint=self.url.split("://", 1)[-1],
                credentials=StaticProvider(self.root_user, self.root_password),
                secure=self.url.startswith("https://"),
                # Une liste ne doit pas attendre les cinq minutes par défaut du SDK.
                http_client=urllib3.PoolManager(timeout=5, retries=False),
            )
            corps = json.loads(admin.get_data_usage_info())
        except Exception as exc:  # noqa: BLE001
            raise erreurs.amont_indisponible("minio", str(exc)) from exc
        # RustFS écrit en snake_case, MinIO en camelCase.
        releve = corps.get("buckets_usage") or corps.get("bucketsUsageInfo") or {}
        return {
            nom: {
                "taille_go": round((u.get("size") or 0) / 2**30, 3),
                "objets": u.get("objects_count", u.get("objectsCount")) or 0,
            }
            for nom, u in releve.items()
        }

    def definir_policy_bucket(self, nom: str, policy: str, policy_json: str | None = None) -> None:
        """Accès anonyme réel sur le bucket (`mc anonymous set`) : sans cet appel, le champ
        `policy` posé par l'API ne vit qu'en base — un bucket marqué "prive" resterait
        téléchargeable anonymement si MinIO n'a jamais reçu l'instruction (constaté en
        testant en direct : `policy=prive` en base, `curl` anonyme pourtant accepté)."""
        cible = f"{_ALIAS}/{nom}"
        if policy == "lecture_publique":
            self._mc("anonymous", "set", "download", cible)
        elif policy == "json" and policy_json:
            fd, chemin = tempfile.mkstemp(suffix=".json")
            try:
                with os.fdopen(fd, "w") as f:
                    f.write(policy_json)
                if self._est_cli_rustfs():
                    self._mc("bucket", "anonymous", "set-json", chemin, cible)
                else:
                    self._mc("anonymous", "set-json", chemin, cible)
            finally:
                os.unlink(chemin)
        else:
            self._mc("anonymous", "set", "none", cible)

    def usage(self, nom: str) -> dict[str, Any]:
        c = self._client()
        try:
            if not c.bucket_exists(nom):
                return {"taille_go": 0.0, "objets": 0, "requetes": 0, "egress_go": 0.0}
            # Les versions antérieures occupent de la place : elles comptent dans la taille.
            objets = list(c.list_objects(nom, recursive=True, include_version=True))
        except Exception as exc:  # noqa: BLE001
            raise erreurs.amont_indisponible("minio", str(exc)) from exc
        total = sum((o.size or 0) for o in objets)
        return {
            "taille_go": round(total / 2**30, 3),
            "objets": sum(o.is_latest == "true" and not o.is_delete_marker for o in objets),
            "requetes": 0,
            "egress_go": 0.0,
        }

    def deposer_objet(self, bucket: str, cle: str, contenu: bytes, content_type: str) -> None:
        import io

        c = self._client()
        try:
            if not c.bucket_exists(bucket):
                c.make_bucket(bucket)
            c.put_object(
                bucket, cle, io.BytesIO(contenu), length=len(contenu), content_type=content_type
            )
        except Exception as exc:  # noqa: BLE001
            raise erreurs.amont_indisponible("minio", str(exc)) from exc

    def recuperer_objet(self, bucket: str, cle: str) -> bytes | None:
        c = self._client()
        try:
            if not c.bucket_exists(bucket):
                return None
            reponse = c.get_object(bucket, cle)
        except Exception as exc:  # noqa: BLE001
            from minio.error import (
                S3Error,
            )  # import paresseux : dépendance non nécessaire en simulé

            if isinstance(exc, S3Error) and exc.code == "NoSuchKey":
                return None
            raise erreurs.amont_indisponible("minio", str(exc)) from exc
        try:
            return reponse.read()
        finally:
            reponse.close()
            reponse.release_conn()

    def adresse_signee(self, methode: str, bucket: str, cle: str) -> str:
        """Signée hors ligne : l'hôte fait partie de la signature, et l'API ne joint pas forcément
        cette adresse. ponytail: région par défaut de MinIO et RustFS, un réglage si elle change."""
        client = _client_s3(
            os.environ[ENV_URL_HOTES].rstrip("/"), self.root_user, self.root_password, "us-east-1"
        )
        return client.get_presigned_url(methode, bucket, cle, expires=timedelta(hours=2))

    def tailles_objets(self, bucket: str, prefixe: str) -> dict[str, int]:
        c = self._client()
        try:
            if not c.bucket_exists(bucket):
                return {}
            return {
                o.object_name: o.size or 0
                for o in c.list_objects(bucket, prefix=prefixe, recursive=True)
            }
        except Exception as exc:  # noqa: BLE001
            raise erreurs.amont_indisponible("minio", str(exc)) from exc

    def supprimer_objets(self, bucket: str, prefixe: str) -> None:
        c = self._client()
        for cle in self.tailles_objets(bucket, prefixe):
            try:
                c.remove_object(bucket, cle)
            except Exception as exc:  # noqa: BLE001
                raise erreurs.amont_indisponible("minio", str(exc)) from exc

    # ── IAM (utilisateurs, policies) via `mc admin` ou RustFS `rc` (symlink `mc`) ──
    def _config_dir(self) -> str:
        chemin = os.environ.get("HOME") or os.path.join(tempfile.gettempdir(), "mc-synelia")
        os.makedirs(chemin, exist_ok=True)
        return chemin

    def _env_cli(self) -> dict[str, str]:
        env = os.environ.copy()
        env["HOME"] = self._config_dir()
        return env

    def _est_cli_rustfs(self) -> bool:
        if self._cli_rustfs is not None:
            return self._cli_rustfs
        try:
            r = subprocess.run(
                ["mc", "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                env=self._env_cli(),
                check=False,
            )
            out = (r.stdout or "") + (r.stderr or "")
            self._cli_rustfs = "Rust S3" in out or out.strip().startswith("rc ")
        except (FileNotFoundError, subprocess.TimeoutExpired):
            self._cli_rustfs = False
        return self._cli_rustfs

    def _adapter_args_mc(self, args: tuple[str, ...]) -> list[str]:
        """Traduit les sous-commandes MinIO Client vers RustFS `rc` quand l'image n'embarque
        que `rc` (symlink `mc`), sans support de `--config-dir`."""
        if not self._est_cli_rustfs():
            return list(args)
        if len(args) >= 4 and args[0] == "anonymous" and args[1] == "set":
            perm = {"none": "private", "download": "download"}.get(args[2], args[2])
            return ["bucket", "anonymous", "set", perm, args[3]]
        if len(args) >= 4 and args[0] == "anonymous" and args[1] == "set-json":
            return ["bucket", "anonymous", "set-json", args[2], args[3]]
        return list(args)

    def _preparer_alias(self) -> None:
        if self._alias_pret:
            return
        if self._est_cli_rustfs():
            cmd = ["mc", "alias", "set", _ALIAS, self.url, self.root_user, self.root_password]
        else:
            cmd = [
                "mc",
                "--config-dir",
                self._config_dir(),
                "alias",
                "set",
                _ALIAS,
                self.url,
                self.root_user,
                self.root_password,
            ]
        subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=self._env_cli(),
        )
        self._alias_pret = True

    def _mc(self, *args: str) -> str:
        self._preparer_alias()
        adapte = self._adapter_args_mc(args)
        cmd: list[str] = ["mc"]
        if not self._est_cli_rustfs():
            cmd.extend(["--config-dir", self._config_dir()])
        cmd.extend(adapte)
        if not self._est_cli_rustfs():
            cmd.append("--json")
        try:
            r = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                env=self._env_cli(),
            )
        except FileNotFoundError as exc:
            raise erreurs.amont_indisponible("minio", "client `mc` introuvable") from exc
        if r.returncode != 0:
            raise erreurs.amont_indisponible("minio", (r.stderr or r.stdout).strip()[:300])
        return r.stdout

    def creer_cle_s3(self, nom: str, buckets: list[str] | None, droits: str) -> dict[str, str]:
        access_key_id = f"SYN{secrets.token_hex(8).upper()}"
        secret_access_key = jeton_opaque(32)
        self._mc("admin", "user", "add", _ALIAS, access_key_id, secret_access_key)
        actions = _ACTIONS_PAR_DROITS.get(droits, _ACTIONS_PAR_DROITS["lecture"])
        cibles = buckets or ["*"]
        ressources = []
        for b in cibles:
            ressources.append(f"arn:aws:s3:::{b}")
            ressources.append(f"arn:aws:s3:::{b}/*")
        politique = {
            "Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Action": actions, "Resource": ressources}],
        }
        nom_politique = f"pol-{access_key_id.lower()}"
        fd, chemin = tempfile.mkstemp(suffix=".json")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(politique, f)
            self._mc("admin", "policy", "create", _ALIAS, nom_politique, chemin)
        finally:
            os.unlink(chemin)
        self._mc("admin", "policy", "attach", _ALIAS, nom_politique, "--user", access_key_id)
        return {
            "access_key_id": access_key_id,
            "secret_access_key": secret_access_key,
            "endpoint": self.url,
        }

    def revoquer_cle_s3(self, cle_id: str) -> None:
        self._mc("admin", "user", "remove", _ALIAS, cle_id)


def choisir_minio() -> MinioSimule:
    if os.environ.get(ENV_URL):
        return MinioReel()
    return MinioSimule()
