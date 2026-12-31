"""Déploiements : une version d'un service de projet mise en service pour de vrai.

Un déploiement vise un environnement, qui appartient à un service de projet (`appId` = id du
service). Sur Docker (VM dédiée ou hôte partagé) : préparer l'hôte, récupérer ou construire
l'image, l'analyser, la démarrer et vérifier qu'elle tient. Sur Kubernetes : espace de noms, puis
déploiement attendu jusqu'au pod prêt ; ni construction ni analyse n'y sont annoncées.

L'image retenue est épinglée par empreinte (ou locale à l'hôte, si construite) : un retour
arrière ou une promotion remet exactement ce qui a tourné, sans reconstruire."""

from __future__ import annotations

import json
from typing import Any

from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id
from synelia_openstack import fournisseur
from synelia_openstack.plateforme_k8s import DepotsReel, DepotsSimule

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.deploiements import scripts
from synelia.modules.projets import service as projets
from synelia.modules.projets.service import depot_env, depot_projet, depot_service
from synelia.travaux import Executeur, demarrer_travail, executeur

depot_deploy = Depot(
    "deploiement",
    m.Deploiement,
    champ_nom="version",
    champs_recherche=("version", "branche", "envNom"),
)

SANTE_NULLE = m.Sante(cpu=0.0, ram=0.0, latenceMs=0.0, erreursPct=0.0)

_CLE_APPROBATION = "approbation_requise"
_IMAGES_GARDEES = 5  # versions construites conservées sur l'hôte pour le retour arrière

_STATUT_ETAPE = {
    "provision": "provisioning",
    "build": "building",
    "scan": "scanning",
    "deploy": "deploying",
}
_LIBELLES = {
    "provision": {"nom": "Préparer l'hébergement", "dureeS": 60},
    "build": {"nom": "Récupérer ou construire l'image", "dureeS": 90},
    "scan": {"nom": "Analyser les vulnérabilités", "dureeS": 60},
    "deploy": {"nom": "Mettre en service et vérifier", "dureeS": 30},
}


def depots() -> DepotsSimule:
    return fournisseur(DepotsSimule, DepotsReel)


async def _drapeau(ctx: Contexte, deploiement_id: str, cle: str) -> bool:
    secrets = await depot_deploy.secrets(ctx, deploiement_id)
    return secrets.get(cle) == "1"


async def _poser_drapeau(ctx: Contexte, deploiement_id: str, cle: str, valeur: bool) -> None:
    await depot_deploy.definir_secrets(ctx, deploiement_id, {cle: "1" if valeur else "0"})


def refuser_strategie(strategie: str | None) -> None:
    if strategie in {"canari", "blue_green"}:
        raise erreurs.non_porte(
            "Un service tourne en une seule instance : ni canari ni bleu/vert ne sont "
            "disponibles. Utilisez la stratégie `rolling`."
        )


async def service_et_projet(
    ctx: Contexte, env: m.Environnement
) -> tuple[m.ServiceProjet, m.Projet]:
    if not env.appId:
        raise erreurs.conflit(
            "Cet environnement n'est rattaché à aucun service : rien ne peut y être déployé.",
            code="environnement_sans_service",
        )
    service = await depot_service.obtenir(ctx, env.appId)
    return service, await depot_projet.obtenir(ctx, service.projetId)


async def env_du_service(ctx: Contexte, service: m.ServiceProjet) -> m.Environnement:
    existants = await depot_env.tous(ctx, parent_id=service.id)
    if existants:
        return existants[0]
    env = m.Environnement(
        id=nouvel_id(),
        appId=service.id,
        nom=service.environnement,
        domaines=[],
        couleur="#6366f1",
        statut="building",
        sante=SANTE_NULLE,
    )
    return await depot_env.creer(ctx, env, parent_id=service.id)


async def creer(
    ctx: Contexte,
    env: m.Environnement,
    service: m.ServiceProjet,
    projet: m.Projet,
    *,
    type_source: str,
    ref: str,
    branche: str | None = None,
    commit: str | None = None,
    message: str | None = None,
    version: str | None = None,
    bloquer_critiques: bool = True,
) -> m.Deploiement:
    """Inscrit le déploiement (`queued`) ; `lancer` ou `derouler` l'exécute."""
    if service.type == "base":
        raise erreurs.conflit(
            "Une base de données ne se déploie pas : changez sa version sur la fiche du service.",
            code="service_non_deployable",
        )
    docker = projet.cible in projets.CIBLES_DOCKER
    ident = nouvel_id()
    d = m.Deploiement(
        id=ident,
        envId=env.id,
        envNom=env.nom,
        appId=service.id,
        version=version or (ref if type_source == "image" else commit or branche or "HEAD"),
        commit=commit,
        commitMessage=message,
        branche=branche,
        auteur=ctx.principal.email if ctx.principal else "systeme",
        statut="queued",
        etapes=[
            m.Etape(nom=n, statut="pending", logRef=f"{ident}/{n}")  # type: ignore[arg-type]
            for n in (
                ("provision", "build", "scan", "deploy") if docker else ("provision", "deploy")
            )
        ],
        findings=[],
        startedAt=maintenant(),
    )
    await depot_deploy.creer(
        ctx,
        d,
        parent_id=env.id,
        secrets={
            "type_source": type_source,
            "ref": ref,
            "ref_git": commit or branche or "",
            "bloquer_critiques": "1" if bloquer_critiques else "0",
        },
    )
    return d


async def lancer(ctx: Contexte, d: m.Deploiement) -> dict[str, Any]:
    return await demarrer_travail(
        ctx,
        "app.deploy",
        d.version,
        cible_type="deploiement",
        cible_id=d.id,
        etapes=[_LIBELLES[e.nom] for e in d.etapes],
    )


async def deployer_source(ctx: Contexte, service: m.ServiceProjet, projet: m.Projet) -> None:
    """Le déploiement né de la fiche du service (création, source changée), dans le travail en
    cours. Les vulnérabilités y sont signalées sans bloquer : cette route n'a pas de quoi passer
    outre."""
    env = await env_du_service(ctx, service)
    if env.protection and env.protection.approbationRequise:
        raise erreurs.conflit(
            "Cet environnement exige une approbation : lancez un déploiement au lieu de "
            "redémarrer le service.",
            code="approbation_requise",
        )
    refuser_gel(env)
    assert service.source  # vérifié par l'appelant
    # Une fiche d'avant ces contrôles peut porter une source qui ne se déploie pas ici.
    projets.valider_source(projet, service.source.type, service.source.ref, service.source.branche)
    d = await creer(
        ctx,
        env,
        service,
        projet,
        type_source=service.source.type,
        ref=service.source.ref,
        branche=service.source.branche,
        bloquer_critiques=False,
    )
    for i in range(len(d.etapes)):
        await executer_etape(ctx, d.id, i)
    await conclure(ctx, d.id)


def refuser_gel(env: m.Environnement) -> None:
    gel = env.protection.gelJusquau if env.protection else None
    if gel and gel > maintenant():
        raise erreurs.conflit(
            f"Déploiements gelés sur cet environnement jusqu'au {gel:%d/%m/%Y %H:%M} UTC.",
            code="environnement_gele",
        )


# ── exécution ────────────────────────────────────────────────────────────


async def _marquer(
    ctx: Contexte,
    d: m.Deploiement,
    index: int,
    statut: str,
    *,
    statut_deploiement: str | None = None,
    **champs: Any,
) -> m.Deploiement:
    etapes = [e.model_dump(mode="json") for e in d.etapes]
    etapes[index] = {**etapes[index], "statut": statut, **champs}
    patch: dict[str, Any] = {"etapes": etapes}
    if statut_deploiement:
        patch["statut"] = statut_deploiement
    d = await depot_deploy.modifier(ctx, d.id, patch)
    await ctx.session.commit()  # visible pendant que l'étape tourne (cf. `travaux/moteur.py`)
    return d


async def _journaliser(ctx: Contexte, d_id: str, etape: str, texte: str, niveau: str) -> None:
    secrets = await depot_deploy.secrets(ctx, d_id)
    journal = json.loads(secrets.get("journal") or "[]")
    ts = maintenant().isoformat()
    journal += [[ts, niveau, etape, x[:500]] for x in texte.splitlines() if x.strip()]
    await depot_deploy.definir_secrets(ctx, d_id, {"journal": json.dumps(journal[-200:])})


async def executer_etape(ctx: Contexte, deploiement_id: str, index: int) -> str | None:
    """Une étape du déploiement, réelle. Rejouable : une relance du travail reprend ici."""
    d = await depot_deploy.obtenir(ctx, deploiement_id)
    etape = d.etapes[index].nom
    debut = maintenant()
    d = await _marquer(ctx, d, index, "running", statut_deploiement=_STATUT_ETAPE[etape])
    try:
        service, projet = await service_et_projet(ctx, await depot_env.obtenir(ctx, d.envId))
        detail = await _ETAPES[etape](ctx, d, service, projet)
    except Exception as exc:
        message = exc.message if isinstance(exc, erreurs.AppError) else str(exc)
        await _journaliser(ctx, d.id, etape, message, "ERROR")
        d = await depot_deploy.obtenir(ctx, d.id)
        await _marquer(
            ctx,
            d,
            index,
            "failed",
            statut_deploiement="failed",
            detail=message[:500],
            dureeS=int((maintenant() - debut).total_seconds()),
        )
        raise
    if detail:
        await _journaliser(ctx, d.id, etape, detail, "INFO")
    # Relu : l'étape a pu écrire sur la fiche (commit construit, constats).
    d = await depot_deploy.obtenir(ctx, d.id)
    await _marquer(
        ctx, d, index, "ok", detail=detail, dureeS=int((maintenant() - debut).total_seconds())
    )
    return detail


async def _provision(
    ctx: Contexte, d: m.Deploiement, service: m.ServiceProjet, projet: m.Projet
) -> str:
    if projet.cible in projets.CIBLES_DOCKER:
        await projets.preparer_hote_docker(ctx, projet)
        return "Hôte Docker prêt"
    await projets.creer_namespace(projet)
    return "Espace de noms prêt"


async def _build(
    ctx: Contexte, d: m.Deploiement, service: m.ServiceProjet, projet: m.Projet
) -> str:
    sec = await depot_deploy.secrets(ctx, d.id)
    ref = sec["ref"]
    if sec["type_source"] == "image":
        sortie = await projets.executer_sur_hote(ctx, projet, scripts.recuperer(ref))
        image = scripts.epingler(ref, scripts.valeurs(sortie, "empreinte"))
        await depot_deploy.definir_secrets(ctx, d.id, {"image": image})
        return f"Image {image}"
    image = f"{projets.depot_images(service.id)}:{d.id}"
    args = await projets.env_service(ctx, projet, service, "build")
    sortie = await projets.executer_sur_hote(
        ctx, projet, scripts.construire(ref, sec["ref_git"] or None, image, args)
    )
    await depot_deploy.definir_secrets(ctx, d.id, {"image": image})
    journal = "\n".join(x for x in sortie.splitlines() if not x.startswith("@"))
    await _journaliser(ctx, d.id, "build", journal, "INFO")
    commit = next(iter(scripts.valeurs(sortie, "commit")), None)
    if commit:
        await depot_deploy.modifier(
            ctx,
            d.id,
            {
                "commit": commit,
                "version": commit[:7],
                "commitMessage": d.commitMessage
                or next(iter(scripts.valeurs(sortie, "message")), None),
            },
        )
        return f"Construit depuis le commit {commit[:7]}"
    return "Construction simulée"


async def _scan(ctx: Contexte, d: m.Deploiement, service: m.ServiceProjet, projet: m.Projet) -> str:
    sec = await depot_deploy.secrets(ctx, d.id)
    try:
        sortie = await projets.executer_sur_hote(ctx, projet, scripts.analyser(sec["image"]))
    except erreurs.AppError as exc:
        # Le scanner ou sa base peuvent manquer (réseau, registre) : on le dit, sans priver le
        # client de son déploiement.
        await _journaliser(ctx, d.id, "scan", exc.message, "WARN")
        return "Analyse impossible : cette version n'a pas été vérifiée"
    lu = scripts.lire_analyse(sortie)
    if lu is None:
        return "Aucune analyse sur un socle simulé"
    constats, resume, corrigeables = lu
    await depot_deploy.modifier(
        ctx, d.id, {"findings": [c.model_dump(mode="json") for c in constats]}
    )
    if corrigeables and sec.get("bloquer_critiques") == "1":
        raise erreurs.conflit(
            f"{corrigeables} vulnérabilité(s) critique(s) ont un correctif disponible ({resume}). "
            "Mettez l'image à jour, ou relancez en ignorant l'analyse.",
            code="vulnerabilites_critiques",
        )
    return resume


async def _deploy(
    ctx: Contexte, d: m.Deploiement, service: m.ServiceProjet, projet: m.Projet
) -> str:
    sec = await depot_deploy.secrets(ctx, d.id)
    await mettre_en_service(ctx, d, service, projet, sec.get("image") or sec["ref"])
    return "Le service répond" if service.type in projets.TYPES_HTTP else "Le service tourne"


_ETAPES = {"provision": _provision, "build": _build, "scan": _scan, "deploy": _deploy}


async def mettre_en_service(
    ctx: Contexte, d: m.Deploiement, service: m.ServiceProjet, projet: m.Projet, image: str
) -> None:
    """Fait tourner `image` et retient `d` comme la version en service. En échec, la version
    précédente est remise : une mauvaise version ne laisse pas le service à terre."""
    sec = await depot_service.secrets(ctx, service.id)
    try:
        resolue = await projets.appliquer_image(ctx, service, projet, image)
    except Exception as exc:
        precedente = sec.get("image")
        if not precedente or precedente == image or service.statut == "stopped":
            await depot_service.definir_statut(ctx, service.id, "failed")
            raise
        cause = exc.message if isinstance(exc, erreurs.AppError) else str(exc)
        try:
            await projets.appliquer_image(ctx, service, projet, precedente)
        except Exception:
            await depot_service.definir_statut(ctx, service.id, "failed")
            raise exc from None
        await depot_service.definir_statut(ctx, service.id, "running")
        raise erreurs.amont_indisponible(
            "déploiement", f"{cause}\nLa version précédente a été remise en service."
        ) from exc
    await depot_deploy.definir_secrets(ctx, d.id, {"image": resolue})
    await depot_service.definir_secrets(ctx, service.id, {"image": resolue, "deploiement_id": d.id})
    await depot_service.definir_statut(
        ctx, service.id, "running", appId=service.id, derniereMaj=maintenant()
    )
    await depot_env.definir_statut(ctx, d.envId, "running")


async def abandonner(ctx: Contexte, deploiement_id: str) -> None:
    """Un déploiement annulé ne reste pas « en cours ». L'échec d'une étape, lui, a déjà été
    inscrit et la version précédente déjà remise : il n'y a alors rien à défaire."""
    d = await depot_deploy.obtenir(ctx, deploiement_id)
    if d.statut in {"failed", "live", "rolled_back"}:
        return
    service, projet = await service_et_projet(ctx, await depot_env.obtenir(ctx, d.envId))
    sec = await depot_service.secrets(ctx, service.id)
    if sec.get("deploiement_id") == d.id:  # annulé alors que la version servait déjà
        try:
            precedente = await version_precedente(ctx, d)
        except erreurs.AppError:
            await projets.arreter_service(ctx, service, projet)
        else:
            image = (await depot_deploy.secrets(ctx, precedente.id))["image"]
            await mettre_en_service(ctx, precedente, service, projet, image)
    elif service.statut == "building":
        await depot_service.definir_statut(ctx, service.id, "stopped")
    await _journaliser(ctx, d.id, "deploy", "Déploiement annulé.", "WARN")
    etapes = [
        e.model_copy(update={"statut": "failed", "detail": "Annulé"})
        if e.statut in {"pending", "running"}
        else e
        for e in d.etapes
    ]
    await depot_deploy.modifier(
        ctx, d.id, {"statut": "failed", "etapes": [e.model_dump(mode="json") for e in etapes]}
    )


async def conclure(ctx: Contexte, deploiement_id: str) -> None:
    d = await depot_deploy.obtenir(ctx, deploiement_id)
    await depot_deploy.modifier(
        ctx,
        d.id,
        {"statut": "live", "dureeS": int((maintenant() - d.startedAt).total_seconds())},
    )
    service, projet = await service_et_projet(ctx, await depot_env.obtenir(ctx, d.envId))
    sec = await depot_deploy.secrets(ctx, d.id)
    if sec["type_source"] == "git":
        await projets.executer_sur_hote(
            ctx, projet, projets.commande_retirer_images(service.id, garder=_IMAGES_GARDEES)
        )
    elif service.source and service.source.type == "image" and "@" not in sec["ref"]:
        # La fiche du service suit ce qui tourne ; un artefact promu garde la sienne.
        source = service.source.model_copy(update={"ref": sec["ref"]})
        if not sec["ref"].startswith("localhost/"):
            await depot_service.modifier(
                ctx, service.id, {"source": source.model_dump(mode="json")}
            )


@executeur("app.deploy")
class ExecuteurAppDeploy(Executeur):
    compensable = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        return await executer_etape(ctx, travail.cible_id or "", index)

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await conclure(ctx, travail.cible_id or "")

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        await abandonner(ctx, travail.cible_id or "")


async def version_precedente(
    ctx: Contexte, d: m.Deploiement, version: str | None = None
) -> m.Deploiement:
    """La version à remettre : celle demandée, ou la dernière mise en service avant `d`."""
    candidats = await depot_deploy.tous(
        ctx,
        parent_id=d.envId,
        filtre=lambda x: (
            x.statut == "live"
            and x.id != d.id
            and (version in {x.version, x.commit} if version else x.startedAt < d.startedAt)
        ),
    )
    if not candidats:
        raise erreurs.conflit(
            f"La version « {version} » n'a jamais été en service ici."
            if version
            else "Aucune version antérieure à remettre en service.",
            code="rien_a_annuler",
        )
    return max(candidats, key=lambda x: x.startedAt)


@executeur("app.rollback")
class ExecuteurAppRollback(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        d = await depot_deploy.obtenir(ctx, travail.cible_id or "")
        cible = await depot_deploy.obtenir(ctx, travail.entree["cibleId"])
        service, projet = await service_et_projet(ctx, await depot_env.obtenir(ctx, d.envId))
        image = (await depot_deploy.secrets(ctx, cible.id))["image"]
        await mettre_en_service(ctx, cible, service, projet, image)
        await _journaliser(
            ctx, d.id, "deploy", f"Retour arrière vers la version {cible.version}", "INFO"
        )
        await depot_deploy.modifier(ctx, d.id, {"statut": "rolled_back"})


@executeur("environnement.delete")
class ExecuteurEnvDelete(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot_env.supprimer(ctx, travail.cible_id or "", logique=True)
