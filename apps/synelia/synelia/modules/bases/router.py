from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, status
from synelia_contract import modeles as m
from synelia_kernel import erreurs

from synelia.audit import journaliser
from synelia.deps import Contexte, Page, exige, exiger_confirmation
from synelia.modules.bases import service
from synelia.modules.bases.service import PORTS, depot
from synelia.travaux import demarrer_travail

router = APIRouter(prefix="/bases", tags=["Bases managées"])


@router.get("", response_model=m.BasesGetResponse, response_model_exclude_none=True)
async def lister_bases_managees(
    page: Page,
    espaceId: str | None = None,
    moteur: str | None = None,
    statut: str | None = None,
    ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True)),
) -> Any:
    return await depot.lister(
        ctx,
        page,
        filtre=lambda b: (
            (not espaceId or b.espaceId == espaceId)
            and (not moteur or b.moteur == moteur)
            and (not statut or b.statut == statut)
        ),
        tri_defaut="nom",
    )


@router.post(
    "",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def creer_base_managee(
    corps: m.BaseManageeCreation, ctx: Contexte = Depends(exige("vm.create_delete"))
) -> Any:
    await depot.exiger_nom_libre(ctx, corps.nom)
    base, travail = await service.creer(ctx, corps)
    await journaliser(
        ctx,
        action="base.creation",
        cible_type="base_managee",
        cible_id=base.id,
        cible=base.nom,
        details=corps.model_dump(mode="json"),
    )
    return travail


@router.get("/{baseId}", response_model=m.BaseManagee, response_model_exclude_none=True)
async def obtenir_base_managee(
    baseId: str, ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True))
) -> Any:  # noqa: N803
    return await depot.obtenir(ctx, baseId)


@router.patch("/{baseId}", response_model=m.BaseManagee, response_model_exclude_none=True)
async def modifier_base_managee(
    baseId: str, corps: m.BaseManageeCreation, ctx: Contexte = Depends(exige("vm.create_delete"))
) -> Any:  # noqa: N803
    base = await depot.obtenir(ctx, baseId)
    changements = await service.modifier(ctx, base, corps)
    if changements:
        await journaliser(
            ctx,
            action="base.modification",
            cible_type="base_managee",
            cible_id=baseId,
            cible=base.nom,
            details=changements,
        )
    return await depot.obtenir(ctx, baseId)


@router.delete(
    "/{baseId}",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def supprimer_base_managee(
    baseId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("vm.create_delete"))
) -> Any:  # noqa: N803
    base = await depot.obtenir(ctx, baseId)
    exiger_confirmation(base.nom, confirmation)
    await journaliser(
        ctx, action="base.suppression", cible_type="base_managee", cible_id=baseId, cible=base.nom
    )
    return await demarrer_travail(
        ctx,
        "base.delete",
        base.nom,
        cible_type="base_managee",
        cible_id=baseId,
        etapes=[
            {"nom": "Sauvegarder puis supprimer l'instance", "dureeS": 30},
            {"nom": "Libérer les ressources", "dureeS": 6},
        ],
    )


@router.get(
    "/{baseId}/identifiants",
    response_model=m.BasesBaseIdIdentifiantsGetResponse,
    response_model_exclude_none=True,
)
async def obtenir_identifiants_base(
    baseId: str, ctx: Contexte = Depends(exige("secrets.update"))
) -> Any:  # noqa: N803
    base = await depot.obtenir(ctx, baseId)
    secrets = await depot.secrets(ctx, baseId)
    port = PORTS.get(base.moteur, 5432)
    nom = service.nom_sql(base, secrets)
    return m.BasesBaseIdIdentifiantsGetResponse(
        host=base.host,
        port=port,
        utilisateur=secrets.get("utilisateur", ""),
        base=nom,
        uri=_uri(base, nom, secrets.get("utilisateur", ""), port),
    )


def _uri(base: m.BaseManagee, nom: str, utilisateur: str, port: int) -> str:
    scheme = {
        "postgresql": "postgresql",
        "mysql": "mysql",
        "mariadb": "mysql",
        "mongodb": "mongodb",
        "redis": "redis",
    }.get(base.moteur, "postgresql")
    # Redis numérote ses bases ; MongoDB range le compte dans `admin`.
    chemin = {"redis": "0", "mongodb": f"{quote(nom)}?authSource=admin"}.get(
        base.moteur, quote(nom)
    )
    return f"{scheme}://{utilisateur}:***@{base.host}:{port}/{chemin}"


@router.post(
    "/{baseId}/identifiants/rotation",
    response_model=m.BasesBaseIdIdentifiantsRotationPostResponse,
    response_model_exclude_none=True,
)
async def rotationner_identifiants_base(
    baseId: str,
    corps: m.BasesBaseIdIdentifiantsRotationPostRequest,
    ctx: Contexte = Depends(exige("secrets.update")),
) -> Any:  # noqa: N803
    # Rotation locale du secret : génère et stocke un nouveau mot de passe réel. Le moteur
    # tournant dans le conteneur Docker de la VM garde l'ancien tant qu'il n'est pas mis à jour
    # via une exécution distante (hors périmètre ici, pas d'accès SSH/exec depuis l'API) : en
    # fournisseur réel, on refuse franchement plutôt que de renvoyer un 200 qui ferait croire
    # que l'ancien mot de passe (potentiellement fuité) vient d'être révoqué — cf. `web_hebergement.
    # executer_commande_vps`, même discipline (424 franc quand le canal d'exécution n'existe pas).
    base = await depot.obtenir(ctx, baseId)
    # ponytail: sur Proxmox l'agent invité pourrait appliquer le mot de passe (ALTER USER par
    # moteur) ; refusé comme sur OpenStack tant qu'une rotation n'est pas demandée là-bas.
    if await service.reel(ctx, base):
        raise erreurs.amont_indisponible(
            "base (rotation moteur)",
            "Le mot de passe n'a pas été appliqué au moteur en cours d'exécution : aucun canal "
            "d'exécution distante (SSH/exec) vers la VM n'existe encore pour ce module. "
            "L'ancien mot de passe reste valide auprès du moteur — rotation refusée.",
        )
    secrets_actuels = await depot.secrets(ctx, baseId)
    utilisateur = secrets_actuels.get("utilisateur") or service.utilisateur_pour_moteur(base.moteur)
    nouveau_mdp = service.nouveau_mot_de_passe()
    await depot.definir_secrets(ctx, baseId, {"mot_de_passe": nouveau_mdp})
    await journaliser(
        ctx,
        action="base.identifiants.rotation",
        cible_type="base_managee",
        cible_id=baseId,
        cible=base.nom,
    )
    return m.BasesBaseIdIdentifiantsRotationPostResponse(
        host=base.host,
        port=PORTS.get(base.moteur, 5432),
        utilisateur=utilisateur,
        motDePasse=nouveau_mdp,
    )


_SERIES_BASE: tuple[tuple[str, str], ...] = (
    ("cpu", "%"),
    ("ram", "Go"),
    ("disque", "Go"),
    ("connexions", "conn"),
)


@router.get(
    "/{baseId}/metriques",
    response_model=m.BasesBaseIdMetriquesGetResponse,
    response_model_exclude_none=True,
)
async def obtenir_metriques_base(
    baseId: str, fenetre: str | None = None, ctx: Contexte = Depends(exige(None))
) -> Any:  # noqa: N803
    await depot.obtenir(ctx, baseId)
    fen = fenetre if fenetre in ("24h", "7j", "30j") else "24h"
    # Pas d'intégration de supervision temps réel pour les bases managées aujourd'hui (même
    # limite que services_manages) : on déclare les séries attendues, avec `fenetre` honorée,
    # plutôt qu'un stub vide qui ignore le paramètre. Aucun point historique n'est encore
    # disponible tant qu'aucun amont de métriques n'est branché.
    series = [
        m.Serie(metrique=metrique, unite=unite, fenetre=fen, points=[])
        for metrique, unite in _SERIES_BASE
    ]
    return m.BasesBaseIdMetriquesGetResponse(series=series)


@router.post(
    "/{baseId}/replicas",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def ajouter_replica_base(
    baseId: str,
    corps: m.BasesBaseIdReplicasPostRequest,
    ctx: Contexte = Depends(exige("vm.create_delete")),
) -> Any:  # noqa: N803
    base = await depot.obtenir(ctx, baseId)
    travail = await service.ajouter_replica(ctx, base, corps.site)
    await journaliser(
        ctx,
        action="base.replica",
        cible_type="base_managee",
        cible_id=baseId,
        cible=base.nom,
        details=corps.model_dump(mode="json"),
    )
    return travail


@router.post(
    "/{baseId}/restauration",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def restaurer_base_dans_le_temps(
    baseId: str,
    corps: m.BasesBaseIdRestaurationPostRequest,
    ctx: Contexte = Depends(exige("backup.restore")),
) -> Any:  # noqa: N803
    base = await depot.obtenir(ctx, baseId)
    travail = await service.restaurer(ctx, base, corps.instant, corps.nomCible)
    await journaliser(
        ctx,
        action="base.restauration",
        cible_type="base_managee",
        cible_id=baseId,
        cible=base.nom,
        details=corps.model_dump(mode="json"),
    )
    return travail
