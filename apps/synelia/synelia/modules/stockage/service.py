from __future__ import annotations

import asyncio
import logging

from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_openstack import fournisseur
from synelia_openstack.block_storage import BlockStorageOpenStack, BlockStorageSimule
from synelia_openstack.minio import MinioSimule, choisir_minio

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.travaux import Executeur, executeur

logger = logging.getLogger(__name__)

depot_volume = Depot("volume", m.Volume)
depot_bucket = Depot("bucket", m.Bucket, champ_nom="nom")
depot_cle = Depot("cle_s3", m.CleS3)


def amont_cinder() -> BlockStorageSimule:
    return fournisseur(BlockStorageSimule, BlockStorageOpenStack)


async def bloc(ctx: Contexte, espace_id: str):
    """Le pilote de volumes du socle de l'Espace (Proxmox : disques de VM), sinon Cinder."""
    from synelia_fournisseurs import PiloteVolume, pilote
    from synelia_fournisseurs.registre import PILOTES

    from synelia.cibles import cible_espace

    cible = await cible_espace(ctx, espace_id)
    if (cible.type, PiloteVolume) in PILOTES:
        return pilote(cible, PiloteVolume).synchrone
    return amont_cinder()


async def exiger_attache_si_besoin(ctx: Contexte, espace_id: str, vm_id: str | None) -> None:
    """Sans la capacité `volume_detache` (Proxmox), un volume naît attaché à une VM."""
    from synelia_fournisseurs.registre import capacites_du_type

    from synelia.cibles import cible_espace

    cible = await cible_espace(ctx, espace_id)
    if not vm_id and "volume_detache" not in capacites_du_type(cible.type) - cible.desactivees:
        from synelia_kernel import erreurs

        raise erreurs.non_porte(
            "Sur ce socle, un volume se crée attaché à une machine : choisissez-la.",
            "volume_detache",
        )


def amont_objet() -> MinioSimule:
    return choisir_minio()


def prefixe_bucket(ctx: Contexte) -> str:
    """Préfixe de nommage réel du bucket dans MinIO (instance partagée, comme AWS S3 : les
    noms de bucket sont uniques globalement, pas seulement au sein de l'organisation)."""
    return ctx.org_id.lower().replace("_", "-")


def nom_reel_bucket(ctx: Contexte, nom: str) -> str:
    return f"{prefixe_bucket(ctx)}-{nom}".lower()[:63]


async def nom_reel_bucket_existant(ctx: Contexte, bucket_id: str, nom: str) -> str:
    """Nom réel MinIO d'un bucket déjà créé : celui posé dans ses secrets à la création,
    sinon reconstruit (mode simulé, ou bucket créé avant l'ajout de ce champ)."""
    try:
        secrets = await depot_bucket.secrets(ctx, bucket_id)
    except Exception:  # noqa: BLE001
        secrets = {}
    return str(secrets.get("bucket_reel") or nom_reel_bucket(ctx, nom))


def iops_pour(classe: str) -> int:
    return {"nvme": 30000, "ssd": 6000, "hdd": 1200, "archive": 200}.get(classe, 1000)


async def identifiants_espace(ctx: Contexte, espace_id: str) -> dict[str, str]:
    """Secrets (application credential, projet) de l'Espace Cloud propriétaire du volume."""
    from synelia.modules.espaces.service import depot as depot_espaces

    return await depot_espaces.secrets(ctx, espace_id)


async def volume_id_reel(ctx: Contexte, volume_id: str, travail: Travail | None = None) -> str:
    """Identifiant Cinder du volume : dans les secrets du volume (posé à la création), sinon le
    contexte du travail (même job), sinon l'identifiant plateforme (mode simulé)."""
    if travail and travail.contexte.get("volume_id"):
        return str(travail.contexte["volume_id"])
    try:
        sec = await depot_volume.secrets(ctx, volume_id)
    except Exception:  # noqa: BLE001
        sec = {}
    return str(sec.get("volume_id") or volume_id)


@executeur("volume.create")
class ExecuteurVolumeCreate(Executeur):
    compensable = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 0:
            vol = await depot_volume.obtenir(ctx, travail.cible_id or "")
            secrets_espace = await identifiants_espace(ctx, vol.espaceId)
            v = await asyncio.to_thread(
                (await bloc(ctx, vol.espaceId)).creer_volume,
                nom=vol.nom,
                taille_go=vol.tailleGo,
                classe=vol.classe,
                chiffre=vol.chiffre,
                identifiants=secrets_espace,
            )
            await depot_volume.definir_secrets(ctx, vol.id, {"volume_id": v["id"]})
            message = f"Volume Cinder {v['id']} créé"
            vm_id = travail.entree.get("attacherA")
            if vm_id:
                # Création + attachement en un temps (bouton « Attacher un volume » de
                # l'onglet Stockage d'une VM) : le routeur pose déjà `attachedTo` sur la
                # ligne Volume dès la création (avant même que ce travail ne s'exécute),
                # mais jusqu'ici aucun attachement Cinder/Nova réel n'avait jamais lieu —
                # le volume restait `available` côté Cinder alors que l'API affichait
                # « attaché ». Constaté en direct sur dev01 (`audit-stockage-attachtest`,
                # nettoyé ensuite) : un détachement immédiat réussissait quand même car
                # `BlockStorageOpenStack.detacher` appelle Nova avec `ignore_missing=True`,
                # masquant qu'il n'y avait rien à détacher. Même logique d'attachement que
                # `ExecuteurVolumeAttach` ci-dessous.
                from synelia.modules.vms.service import serveur_id

                sid = await serveur_id(ctx, str(vm_id))
                pilote_bloc = await bloc(ctx, vol.espaceId)
                nouvel = await asyncio.to_thread(
                    pilote_bloc.attacher,
                    v["id"],
                    sid,
                    travail.entree.get("montage"),
                    identifiants=secrets_espace,
                )
                if nouvel:  # Proxmox : le disque naît ici
                    v["id"] = nouvel
                    await depot_volume.definir_secrets(ctx, vol.id, {"volume_id": nouvel})
                statut = await _attendre_in_use(v["id"], secrets_espace, pilote_bloc)
                message += f" et attaché au serveur {sid}"
                if statut != "in-use":
                    message += (
                        f" (statut Cinder `{statut}` après {int(_DELAI_ATTACH_MAX_S)} s : "
                        "pas encore `in-use`, un détachement immédiat peut être refusé)"
                    )
            return message
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot_volume.definir_statut(ctx, travail.cible_id or "", "disponible")

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        vol = await depot_volume.obtenir(ctx, travail.cible_id or "")
        secrets = await depot_volume.secrets(ctx, vol.id)
        vid = secrets.get("volume_id")
        if vid:
            secrets_espace = await identifiants_espace(ctx, vol.espaceId)
            await asyncio.to_thread(
                (await bloc(ctx, vol.espaceId)).supprimer, vid, identifiants=secrets_espace
            )
        # `remplacer` (pas `definir_statut`) : si l'attachement demandé à la création a
        # échoué, le volume est supprimé côté Cinder ci-dessus mais `attachedTo`/`montage`
        # posés par le routeur avant l'exécution du travail doivent être effacés aussi —
        # `definir_statut`/`modifier` ignorent les valeurs `None` (fusion superficielle),
        # ils ne peuvent donc pas servir à les vider.
        await depot_volume.remplacer(
            ctx,
            travail.cible_id or "",
            vol.model_copy(
                update={
                    "statut": "erreur",
                    "attachedTo": None,
                    "attachedLabel": None,
                    "montage": None,
                }
            ),
        )


# Après un attachement Nova, Cinder propage le statut du volume `attaching` →
# `in-use` de façon asynchrone : un `detach` appelé quelques secondes après un
# `attach` (test automatisé enchaîné) recevait un 400 Nova (« Volume status must
# be 'in-use' ») alors même que l'attachement avait bien eu lieu — constaté en
# direct sur le lab réel (RESULTS-INFRA.md, 2026-09-18). On attend donc la
# convergence avant de déclarer l'étape ok.
_DELAI_ATTACH_MAX_S = 180.0
_DELAI_ATTACH_SONDE_S = 2.0


async def _attendre_in_use(vid: str, secrets_espace: dict, pilote_bloc=None) -> str:
    """Sonde le statut Cinder jusqu'à `in-use` (ou expiration du délai). Ne lève
    jamais : en cas d'amont illisible on renvoie le dernier statut vu (ou
    `inconnu`), l'appelant le mentionne dans son message plutôt que de faire
    échouer un attachement que Nova a déjà accepté."""
    statut = "inconnu"
    delai = 0.0
    while delai < _DELAI_ATTACH_MAX_S:
        try:
            statut = await asyncio.to_thread(
                (pilote_bloc or amont_cinder()).statut_volume, vid, identifiants=secrets_espace
            )
        except Exception as exc:  # noqa: BLE001 — lecture best effort, on ressonde
            logger.debug("sondage Cinder %s impossible : %s", vid, exc)
        if statut == "in-use":
            return statut
        await asyncio.sleep(_DELAI_ATTACH_SONDE_S)
        delai += _DELAI_ATTACH_SONDE_S
    return statut


@executeur("volume.attach")
class ExecuteurVolumeAttach(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 0:
            vol = await depot_volume.obtenir(ctx, travail.cible_id or "")
            vid = await volume_id_reel(ctx, vol.id, travail)
            from synelia.modules.vms.service import serveur_id

            sid = await serveur_id(ctx, str(travail.contexte.get("vm_id") or ""))
            secrets_espace = await identifiants_espace(ctx, vol.espaceId)
            # `attacher` (openstacksdk synchrone/bloquant) + sondage Cinder : déchargés via
            # `asyncio.to_thread` pour ne pas geler la boucle asyncio — même garde que
            # `vms.service` (cf. `ExecuteurVmResize`, qui gelait l'API entière sans ça).
            pilote_bloc = await bloc(ctx, vol.espaceId)
            nouvel = await asyncio.to_thread(
                pilote_bloc.attacher,
                vid,
                sid,
                travail.contexte.get("montage"),
                identifiants=secrets_espace,
            )
            if nouvel and nouvel != vid:
                vid = nouvel
                await depot_volume.definir_secrets(ctx, vol.id, {"volume_id": nouvel})
            statut = await _attendre_in_use(vid, secrets_espace, pilote_bloc)
            if statut == "in-use":
                return f"Volume {vid} attaché au serveur {sid}"
            # Nova a accepté l'attachement mais Cinder n'a pas convergé à temps : on ne
            # fait pas échouer le travail pour autant (le volume finit par se stabiliser
            # seul), mais on le dit franchement — un `detach` immédiat peut encore être
            # refusé par Nova (400 « Volume status must be 'in-use' »), il suffit alors
            # d'attendre quelques secondes et de réessayer.
            return (
                f"Volume {vid} attaché au serveur {sid} "
                f"(statut Cinder `{statut}` après {int(_DELAI_ATTACH_MAX_S)} s : "
                f"pas encore `in-use`, un détachement immédiat peut être refusé)"
            )
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        vol = await depot_volume.obtenir(ctx, travail.cible_id or "")
        await depot_volume.remplacer(
            ctx,
            travail.cible_id or "",
            vol.model_copy(
                update={
                    "attachedTo": travail.contexte.get("vm_id"),
                    "montage": travail.contexte.get("montage"),
                }
            ),
        )


@executeur("volume.detach")
class ExecuteurVolumeDetach(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 1:
            vol = await depot_volume.obtenir(ctx, travail.cible_id or "")
            vid = await volume_id_reel(ctx, vol.id, travail)
            from synelia.modules.vms.service import serveur_id

            sid = await serveur_id(ctx, str(travail.contexte.get("vm_id") or ""))
            secrets_espace = await identifiants_espace(ctx, vol.espaceId)
            await asyncio.to_thread(
                (await bloc(ctx, vol.espaceId)).detacher, vid, sid, identifiants=secrets_espace
            )
            return f"Volume {vid} détaché du serveur {sid}"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        vol = await depot_volume.obtenir(ctx, travail.cible_id or "")
        await depot_volume.remplacer(
            ctx,
            travail.cible_id or "",
            vol.model_copy(update={"attachedTo": None, "attachedLabel": None, "montage": None}),
        )


@executeur("volume.extend")
class ExecuteurVolumeExtend(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 0:
            vol = await depot_volume.obtenir(ctx, travail.cible_id or "")
            vid = await volume_id_reel(ctx, vol.id, travail)
            taille_go = travail.contexte.get("taille_go")
            secrets_espace = await identifiants_espace(ctx, vol.espaceId)
            await asyncio.to_thread(
                (await bloc(ctx, vol.espaceId)).etendre, vid, taille_go, identifiants=secrets_espace
            )
            return f"Volume {vid} étendu à {taille_go} Go"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        vol = await depot_volume.obtenir(ctx, travail.cible_id or "")
        await depot_volume.remplacer(
            ctx,
            travail.cible_id or "",
            vol.model_copy(update={"tailleGo": travail.contexte.get("taille_go")}),
        )
