from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, Header, Response, status
from synelia_contract import modeles as m
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import jeton_opaque, nouvel_id

from synelia import cibles, cron
from synelia.audit import journaliser
from synelia.depot import Depot
from synelia.deps import Contexte, CtxMachine, Page, exige, exiger_confirmation
from synelia.deps.pagination import filtrer_trier_paginer
from synelia.modules.facturation.metrologie import mensuel
from synelia.modules.modeles import service as modeles_service
from synelia.modules.observabilite.mesures import series_ressource
from synelia.modules.projets import hote_pve
from synelia.modules.projets import installation as inst
from synelia.modules.projets import service as s
from synelia.travaux import demarrer_travail

router = APIRouter(tags=["Projets applicatifs"])

router_projets = APIRouter(prefix="/projets")
router_domaines = APIRouter(prefix="/domaines-applicatifs")
router_zone = APIRouter(prefix="/zone-applicative")
router_routage = APIRouter(prefix="/routage")
# Hors contrat : seul le répartiteur Traefik de la zone PaaS (Proxmox) l'appelle, avec son jeton.
router_interne = APIRouter(prefix="/interne", include_in_schema=False)


@router_interne.get("/paas/traefik")
async def lire_configuration_traefik_paas(
    ctx: CtxMachine, authorization: str | None = Header(None)
) -> dict[str, Any]:
    return await hote_pve.configuration_traefik(ctx, authorization)


PORT_DEFAUT = 8080


def _mot_de_passe() -> str:
    # `random` n'est pas un générateur cryptographique : un mot de passe de service réel
    # doit sortir de `secrets` (via `jeton_opaque`, même convention que `bases`/`web_smtp`).
    return jeton_opaque(16)


def _cout(projet: m.Projet, ressources: m.Ressources) -> int:
    """Sur une VM dédiée, c'est la machine qui se paie : ses services n'ajoutent rien."""
    if projet.cible == "vm":
        return 0
    return mensuel(ressources.cpu, ressources.ramMo / 1024, ressources.diskGo)


# ─────────────── Projets ───────────────


def _sans_secrets(p: m.Projet) -> m.Projet:
    """Un projet se lit avec un droit bien plus large que ses secrets."""
    return p.model_copy(
        update={
            "variables": [
                v.model_copy(update={"valeur": None}) if v.secret else v for v in p.variables
            ]
        }
    )


async def _a_lire(ctx: Contexte, p: m.Projet) -> m.Projet:
    """Sans ses secrets, avec le prix de sa machine dédiée : ses services, eux, sont à 0."""
    machine = await s.machine_projet(ctx, p)
    return _sans_secrets(p).model_copy(
        update={"coutMachine": mensuel(*machine) if machine else None}
    )


@router_projets.get("/synthese", response_model=m.SyntheseProjets, response_model_exclude_none=True)
async def obtenir_synthese_projets(ctx: Contexte = Depends(exige(None))) -> Any:
    projets = await s.depot_projet.tous(ctx)
    services = []
    cout = 0
    for p in projets:
        du_projet = await s.depot_service.tous(ctx, parent_id=p.id)
        services += du_projet
        if p.cible != "vm":
            cout += sum(x.coutMensuel or 0 for x in du_projet)
        elif machine := await s.machine_projet(ctx, p):
            cout += mensuel(*machine)
    domaines = await s.depot_domaine.tous(ctx)
    en_echec = len([x for x in services if x.statut == "failed"])
    a_verifier = len([d for d in domaines if d.certificat.etat != "actif"])
    return m.SyntheseProjets(
        projets=len(projets),
        services=len(services),
        enEchec=en_echec,
        domaines=len(domaines),
        domainesAVerifier=a_verifier,
        coutMensuel=cout,
    )


@router_projets.get("/services", response_model=list[m.ServiceProjet])
async def lister_tous_services(ctx: Contexte = Depends(exige(None))) -> Any:
    services: list[Any] = []
    for p in await s.depot_projet.tous(ctx):
        services += await s.depot_service.tous(ctx, parent_id=p.id)
    return services


@router_projets.get("", response_model=m.ProjetsGetResponse, response_model_exclude_none=True)
async def lister_projets(
    page: Page,
    espaceId: str | None = None,
    ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True)),
) -> Any:  # noqa: N803
    projets = await s.depot_projet.tous(
        ctx, filtre=lambda p: not espaceId or p.espaceId == espaceId
    )
    # Masqués avant la recherche et le tri : leur résultat ne doit rien dire des valeurs.
    return filtrer_trier_paginer(
        [await _a_lire(ctx, p) for p in projets],
        page,
        champs_recherche=s.depot_projet.champs_recherche,
        tri_defaut="nom",
    )


@router_projets.post(
    "",
    response_model=m.Projet,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def creer_projet(
    corps: m.ProjetCreation, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:
    await Depot("espace", m.EspaceCloud).obtenir(ctx, corps.espaceId)
    await s.depot_projet.exiger_nom_libre(ctx, corps.nom)
    projet = m.Projet(
        id=nouvel_id(),
        nom=corps.nom,
        description=corps.description or "",
        espaceId=corps.espaceId,
        cree=maintenant(),
        environnements=corps.environnements or ["production"],
        etiquettes=corps.etiquettes or [],
        clusterId=corps.clusterId or "",
        variables=[],
        cible=corps.cible or "k8s",
    )
    if projet.cible == "vm_partagee" and not await hote_pve.partage_disponible(ctx):
        raise erreurs.non_porte(
            "L'hôte Docker partagé n'est pas encore disponible sur ce socle : choisissez une "
            "VM dédiée ou Kubernetes."
        )
    await s.depot_projet.creer(ctx, projet, parent_id=corps.espaceId)
    if projet.cible in s.CIBLES_DOCKER:
        # Provisionnement paresseux : contrairement à un namespace Kubernetes (objet API sans
        # coût réel propre, créé ici sans attendre un premier service), la VM Nova dédiée
        # d'un projet en cible `vm` a un coût réel — elle n'est provisionnée qu'au premier
        # service ayant réellement quelque chose à exécuter (`_assurer_vm_projet`).
        pass
    else:
        await s.creer_namespace(projet)
    await journaliser(
        ctx, action="projet.creation", cible_type="projet", cible_id=projet.id, cible=projet.nom
    )
    return projet


@router_projets.get("/{projetId}", response_model=m.Projet, response_model_exclude_none=True)
async def obtenir_projet(
    projetId: str, ctx: Contexte = Depends(exige("org.dashboard.view", lecture=True))
) -> Any:  # noqa: N803
    return await _a_lire(ctx, await s.depot_projet.obtenir(ctx, projetId))


@router_projets.patch("/{projetId}", response_model=m.Projet, response_model_exclude_none=True)
async def modifier_projet(
    projetId: str, corps: m.ProjetCreation, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:  # noqa: N803
    p = await s.depot_projet.obtenir(ctx, projetId)
    if corps.nom and corps.nom != p.nom:
        await s.depot_projet.exiger_nom_libre(ctx, corps.nom)
    changements: dict[str, Any] = {}
    if corps.nom:
        changements["nom"] = corps.nom
    if corps.description is not None:
        changements["description"] = corps.description
    if corps.espaceId:
        changements["espaceId"] = corps.espaceId
    if corps.environnements is not None:
        changements["environnements"] = corps.environnements
    if corps.etiquettes is not None:
        changements["etiquettes"] = corps.etiquettes
    if corps.clusterId is not None:
        changements["clusterId"] = corps.clusterId
    await s.depot_projet.modifier(ctx, projetId, changements)
    await journaliser(
        ctx, action="projet.modification", cible_type="projet", cible_id=projetId, cible=p.nom
    )
    return await _a_lire(ctx, await s.depot_projet.obtenir(ctx, projetId))


@router_projets.delete(
    "/{projetId}",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def supprimer_projet(
    projetId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:  # noqa: N803
    p = await s.depot_projet.obtenir(ctx, projetId)
    exiger_confirmation(p.nom, confirmation)
    if await s.depot_service.compter(ctx, parent_id=projetId):
        raise erreurs.conflit("Le projet contient encore des services.", code="projet_non_vide")
    await journaliser(
        ctx, action="projet.suppression", cible_type="projet", cible_id=projetId, cible=p.nom
    )
    return await demarrer_travail(
        ctx,
        "projet.delete",
        p.nom,
        cible_type="projet",
        cible_id=projetId,
        etapes=[
            {"nom": "Décommissionner les environnements", "dureeS": 8},
            {"nom": "Libérer les ressources du projet", "dureeS": 20},
        ],
    )


def _source(projet: m.Projet, from_: m.Source2 | None) -> m.Source1 | None:
    if from_ is None or not from_.type or not from_.ref:
        return None
    s.valider_source(projet, from_.type, from_.ref, from_.branche)
    return m.Source1(type=from_.type, ref=from_.ref, branche=from_.branche)


def _cron(from_: m.Cron1 | None) -> m.Cron | None:
    if from_ is None:
        return None
    expression = cron.normaliser(from_.expression) if from_.expression else None
    return m.Cron(expression=expression, commande=from_.commande or None)


def _file(from_: m.File1 | None) -> m.File | None:
    if from_ is None:
        return None
    return m.File(nom=from_.nom, concurrence=from_.concurrence)


async def _projet(ctx: Contexte, projet_id: str) -> m.Projet:
    return await s.depot_projet.obtenir(ctx, projet_id)


@router_projets.get("/{projetId}/services", response_model=list[m.ServiceProjet])
async def lister_services_projet(
    projetId: str,
    environnement: str | None = None,
    type: str | None = None,
    ctx: Contexte = Depends(exige(None)),
) -> Any:  # noqa: A002,N803
    await _projet(ctx, projetId)
    return await s.depot_service.tous(
        ctx,
        parent_id=projetId,
        filtre=lambda sv: (
            (not environnement or sv.environnement == environnement)
            and (not type or sv.type == type)
        ),
    )


def _refuser_exposition(corps: m.ServiceProjetCreation) -> None:
    if corps.exposeExterne and corps.exposeExterne.actif:
        raise erreurs.non_porte(
            "L'ouverture d'un port TCP sur Internet n'est pas disponible : le service reste "
            "joignable depuis le projet, et en HTTP par un domaine."
        )


def _ressources(corps: m.ServiceProjetCreation, modele: m.ModeleApplicatif | None) -> m.Ressources:
    if corps.ressources and corps.ressources.cpu:
        return m.Ressources(
            cpu=corps.ressources.cpu,
            ramMo=corps.ressources.ramMo or 512,
            diskGo=corps.ressources.diskGo or 10,
        )
    if modele:
        return m.Ressources(
            cpu=modele.ressources.cpu,
            ramMo=modele.ressources.ramMo,
            diskGo=modele.ressources.diskGo,
        )
    return m.Ressources(cpu=0.5, ramMo=512, diskGo=10)


async def _emplacement(ctx: Contexte, projet: m.Projet) -> m.Emplacement1:
    """Où le projet s'exécute vraiment : la zone applicative partagée, pas l'Espace auquel il est
    rattaché, qui peut être sur un autre site ou un autre socle."""
    zone = ctx.reglages.vps_zone_espace_id if projet.cible == "vm" else None
    b = await cibles.backend_de_l_espace(ctx, zone) if zone else None
    b = b or await cibles.depot_backend.trouver(ctx, cibles.BACKEND_PAR_DEFAUT)
    return m.Emplacement1(site=b.site if b else "ABJ", backend=b.code if b else "openstack-abj")


async def _controler_modele(
    ctx: Contexte, projet: m.Projet, corps: m.ServiceProjetCreation, modele: inst.Modele
) -> None:
    """Tout refus tombe avant la création de quoi que ce soit."""
    if modele.vm_dediee and projet.cible != "vm":
        raise erreurs.non_porte(
            "Ce modèle demande plusieurs gigaoctets de mémoire pour lui seul : installez-le dans "
            "un projet hébergé sur une VM dédiée."
        )
    if modele.image is None and _source(projet, corps.source) is None:
        raise erreurs.validation(
            "Ce modèle attend votre code : indiquez un dépôt Git public avec un Dockerfile, ou "
            "une image déjà construite.",
            {"source": "Obligatoire pour ce modèle."},
        )
    if modele.base:
        await s.depot_service.exiger_nom_libre(ctx, _nom_compagne(corps), parent_id=projet.id)


def _nom_compagne(corps: m.ServiceProjetCreation) -> str:
    return f"{corps.nom}-db"


async def _inscrire_base(
    ctx: Contexte,
    projet: m.Projet,
    corps: m.ServiceProjetCreation,
    ressources: m.Ressources,
    emplacement: m.Emplacement1,
    ident: str | None = None,
) -> tuple[m.ServiceProjet, str]:
    """La fiche d'une base et ses accès, sans la démarrer ; rend aussi son mot de passe."""
    moteur, mdp, service_id = corps.moteur, _mot_de_passe(), nouvel_id()
    version = corps.version or inst.VERSIONS.get(moteur or "")
    port = s.MOTEUR_PORT.get(moteur or "", 5432)
    utilisateur, nom_base = ident or s.utilisateur_base(corps.nom), ident or corps.nom
    service = m.ServiceProjet(
        id=service_id,
        projetId=projet.id,
        nom=corps.nom,
        type="base",
        environnement=corps.environnement,
        statut="building",
        ressources=ressources,
        emplacement=emplacement,
        derniereMaj=maintenant(),
        coutMensuel=_cout(projet, ressources),
        sieges=m.Sieges(attribues=0, souscrits=0),
        source=_source(projet, corps.source),
        portConteneur=corps.portConteneur or (port if moteur else PORT_DEFAUT),
        moteur=moteur,
        version=version,
        exposeExterne=corps.exposeExterne,
    )
    secrets = {"motDePasse": mdp, "utilisateur": utilisateur, "base": nom_base}
    if moteur and version:
        hote = s.hote_interne(service, projet)
        # Redis n'a pas de base nommée ni de compte propre : `default` porte le mot de passe.
        if moteur == "redis":
            secrets |= {"utilisateur": "default", "base": ""}
        service.base = m.Base1(
            nom=nom_base, utilisateur=secrets["utilisateur"], hoteInterne=hote, port=port
        )
        secrets["uri"] = inst.uri_base(moteur, utilisateur, mdp, hote, port, nom_base)
        secrets["recette"] = inst.recette_base(moteur, version, mdp).json()
    await s.depot_service.creer(ctx, service, parent_id=projet.id, secrets=secrets)
    return service, mdp


async def _inscrire_modele(
    ctx: Contexte,
    projet: m.Projet,
    corps: m.ServiceProjetCreation,
    service: m.ServiceProjet,
    modele: inst.Modele,
) -> dict[str, str]:
    """La base du modèle et ses variables. Rend les secrets du service."""
    # Au moins un chiffre et une majuscule : Metabase l'exige.
    mdp = f"{_mot_de_passe()}A1"
    base, base_mdp = None, ""
    if modele.base:
        base, base_mdp = await _inscrire_base(
            ctx,
            projet,
            m.ServiceProjetCreation(
                nom=_nom_compagne(corps),
                type="base",
                environnement=corps.environnement,
                moteur=modele.base[0],  # type: ignore[arg-type]
                version=modele.base[1],
            ),
            inst.BASE_COMPAGNE,
            service.emplacement,
            inst.IDENT_BASE,
        )
    email = (ctx.principal.email if ctx.principal else None) or "admin@example.com"
    acces = inst.Acces(
        email=email,
        mot_de_passe=mdp,
        port=service.portConteneur or PORT_DEFAUT,
        url=f"https://{s.domaine_service_vm(service.id)}"
        if projet.cible in s.CIBLES_DOCKER
        else None,
        base_hote=s.hote_interne(base, projet) if base else "",
        base_mdp=base_mdp,
    )
    variables = inst.variables_modele(modele, acces)
    secrets = {
        "recette": modele.recette.json(),
        "variables": s.serialiser_variables(variables),
        "base_compagne": base.id if base else "",
    }
    if modele.compte:
        secrets |= {
            "motDePasse": mdp,
            "utilisateur": email if modele.compte == "email" else modele.compte,
        }
    return secrets


@router_projets.post(
    "/{projetId}/services",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def creer_service_projet(
    projetId: str, corps: m.ServiceProjetCreation, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:  # noqa: N803
    projet = await _projet(ctx, projetId)
    _refuser_exposition(corps)
    if corps.type == "cron" and not (corps.cron and corps.cron.expression):
        raise erreurs.validation(
            "Une tâche planifiée demande une expression cron.", champs={"cron.expression": "requis"}
        )
    await s.depot_service.exiger_nom_libre(ctx, corps.nom, parent_id=projetId)
    fiche = await modeles_service.obtenir(ctx, corps.modeleSlug) if corps.modeleSlug else None
    modele = inst.MODELES.get(corps.modeleSlug or "")
    ressources, emplacement = _ressources(corps, fiche), await _emplacement(ctx, projet)
    if modele:
        await _controler_modele(ctx, projet, corps, modele)
        await s.exiger_place(ctx, projet, ressources)
    if corps.type == "base" and not modele:
        service, _ = await _inscrire_base(ctx, projet, corps, ressources, emplacement)
    else:
        if modele and modele.base:
            ressources = inst.part_application(ressources)
        port = (
            next((x.conteneur for x in fiche.ports if x.protocole == "http"), None) if fiche else 0
        )
        image = modele.image if modele else None
        service = m.ServiceProjet(
            id=nouvel_id(),
            projetId=projetId,
            nom=corps.nom,
            type="application" if modele else corps.type,
            environnement=corps.environnement,
            statut="building",
            ressources=ressources,
            emplacement=emplacement,
            derniereMaj=maintenant(),
            coutMensuel=_cout(projet, ressources),
            modeleSlug=corps.modeleSlug,
            sieges=m.Sieges(attribues=0, souscrits=0),
            source=m.Source1(type="image", ref=image) if image else _source(projet, corps.source),
            portConteneur=(port if image else corps.portConteneur or port) or PORT_DEFAUT,
            moteur=corps.moteur,
            version=fiche.version if fiche and image else corps.version,
            exposeExterne=corps.exposeExterne,
            cron=_cron(corps.cron),
            file=_file(corps.file),
        )
        secrets = await _inscrire_modele(ctx, projet, corps, service, modele) if modele else {}
        await s.depot_service.creer(ctx, service, parent_id=projetId, secrets=secrets)
    if corps.variables:
        await s.definir_variables_service(ctx, service.id, corps.variables)
    await journaliser(
        ctx,
        action="service.creation",
        cible_type="projet_service",
        cible_id=service.id,
        cible=corps.nom,
    )
    return await demarrer_travail(
        ctx,
        "projet_service.create",
        corps.nom,
        cible_type="projet_service",
        cible_id=service.id,
        entree=corps.model_dump(mode="json"),
        etapes=[
            {"nom": "Construire l'image", "dureeS": 5},
            {"nom": "Déployer l'instance", "dureeS": 8},
            {"nom": "Router et vérifier les sondes", "dureeS": 4},
        ],
    )


@router_projets.get(
    "/{projetId}/services/{serviceId}",
    response_model=m.ServiceProjet,
    response_model_exclude_none=True,
)
async def obtenir_service_projet(
    projetId: str, serviceId: str, ctx: Contexte = Depends(exige(None))
) -> Any:  # noqa: N803
    projet = await _projet(ctx, projetId)
    svc = await s.depot_service.obtenir(ctx, serviceId)
    if svc.type != "cron":
        return svc
    try:
        return svc.model_copy(update={"cron": await s.etat_cron(ctx, svc, projet)})
    except erreurs.AppError:
        return svc  # hôte injoignable : la fiche reste lisible, sans dernière exécution


@router_projets.patch(
    "/{projetId}/services/{serviceId}",
    response_model=m.ServiceProjet,
    response_model_exclude_none=True,
)
async def modifier_service_projet(
    projetId: str,
    serviceId: str,
    corps: m.ServiceProjetCreation,
    ctx: Contexte = Depends(exige("app.deploy")),
) -> Any:  # noqa: N803
    projet = await _projet(ctx, projetId)
    svc = await s.depot_service.obtenir(ctx, serviceId)
    _refuser_exposition(corps)
    inst.verifier_changement_base(svc, corps.moteur, corps.version)
    changements: dict[str, Any] = {}
    if corps.nom and corps.nom != svc.nom:
        await s.depot_service.exiger_nom_libre(ctx, corps.nom, parent_id=projetId)
        changements["nom"] = corps.nom
    if corps.ressources and corps.ressources.cpu:
        ressources = m.Ressources(
            cpu=corps.ressources.cpu,
            ramMo=corps.ressources.ramMo or svc.ressources.ramMo,
            diskGo=corps.ressources.diskGo or svc.ressources.diskGo,
        )
        changements["ressources"] = ressources
        changements["coutMensuel"] = _cout(projet, ressources)
    if corps.source is not None:
        source = _source(projet, corps.source)
        if source and source != svc.source:
            changements["source"] = source
            # La version en service ne vaut plus : le prochain démarrage déploie la nouvelle.
            await s.depot_service.definir_secrets(ctx, serviceId, {"image": ""})
    for champ in (
        "type",
        "environnement",
        "portConteneur",
        "version",
        "moteur",
        "exposeExterne",
    ):
        valeur = getattr(corps, champ, None)
        if valeur is not None:
            changements[champ] = valeur
    if corps.cron is not None:
        nouveau = _cron(corps.cron)
        if svc.cron and nouveau:  # un champ omis est gardé
            nouveau = svc.cron.model_copy(update=nouveau.model_dump(exclude_none=True))
        changements["cron"] = nouveau
    if corps.file is not None:
        changements["file"] = _file(corps.file)
    if corps.variables:
        await s.definir_variables_service(ctx, serviceId, corps.variables)
    changements["derniereMaj"] = maintenant()
    await s.depot_service.modifier(ctx, serviceId, changements)
    await journaliser(
        ctx,
        action="service.modification",
        cible_type="projet_service",
        cible_id=serviceId,
        cible=svc.nom,
    )
    return await s.depot_service.obtenir(ctx, serviceId)


@router_projets.delete(
    "/{projetId}/services/{serviceId}",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def supprimer_service_projet(
    projetId: str,
    serviceId: str,
    confirmation: str | None = None,
    ctx: Contexte = Depends(exige("app.deploy")),
) -> Any:  # noqa: N803
    await _projet(ctx, projetId)
    svc = await s.depot_service.obtenir(ctx, serviceId)
    exiger_confirmation(svc.nom, confirmation)
    await journaliser(
        ctx,
        action="service.suppression",
        cible_type="projet_service",
        cible_id=serviceId,
        cible=svc.nom,
    )
    return await demarrer_travail(
        ctx,
        "projet_service.delete",
        svc.nom,
        cible_type="projet_service",
        cible_id=serviceId,
        etapes=[
            {"nom": "Retirer les instances", "dureeS": 4},
            {"nom": "Nettoyer les ressources", "dureeS": 6},
        ],
    )


async def _operation_service(
    ctx: Contexte, projet_id: str, service_id: str, type_travail: str, label: str
) -> dict[str, Any]:
    await _projet(ctx, projet_id)
    svc = await s.depot_service.obtenir(ctx, service_id)
    await journaliser(
        ctx,
        action=f"service.{label}",
        cible_type="projet_service",
        cible_id=service_id,
        cible=svc.nom,
    )
    return await demarrer_travail(
        ctx,
        type_travail,
        svc.nom,
        cible_type="projet_service",
        cible_id=service_id,
        etapes=[
            {"nom": "Appliquer l'opération", "dureeS": 3},
            {"nom": "Vérifier le service", "dureeS": 3},
        ],
    )


@router_projets.post(
    "/{projetId}/services/{serviceId}/arret",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def arreter_service_projet(
    projetId: str, serviceId: str, ctx: Contexte = Depends(exige("component.restart"))
) -> Any:  # noqa: N803
    return await _operation_service(ctx, projetId, serviceId, "projet_service.stopped", "arret")


@router_projets.post(
    "/{projetId}/services/{serviceId}/demarrage",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def demarrer_service_projet(
    projetId: str, serviceId: str, ctx: Contexte = Depends(exige("component.restart"))
) -> Any:  # noqa: N803
    return await _operation_service(ctx, projetId, serviceId, "projet_service.create", "demarrage")


@router_projets.post(
    "/{projetId}/services/{serviceId}/execution",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def executer_service_projet(
    projetId: str, serviceId: str, ctx: Contexte = Depends(exige("component.restart"))
) -> Any:  # noqa: N803
    await _projet(ctx, projetId)
    svc = await s.depot_service.obtenir(ctx, serviceId)
    if svc.type not in ("cron", "worker"):
        raise erreurs.conflit(
            "L'exécution manuelle n'est possible que pour les services cron ou worker.",
            code="execution_non_supportee",
        )
    if svc.type == "cron" and svc.statut != "running":
        raise erreurs.conflit(
            "Cette tâche n'est pas en service : démarrez-la d'abord.", code="service_arrete"
        )
    await journaliser(
        ctx,
        action="service.execution",
        cible_type="projet_service",
        cible_id=serviceId,
        cible=svc.nom,
    )
    return await demarrer_travail(
        ctx,
        # Un worker tourne en continu : l'exécuter, c'est le relancer.
        "projet_service.execution" if svc.type == "cron" else "projet_service.create",
        svc.nom,
        cible_type="projet_service",
        cible_id=serviceId,
        etapes=[
            {"nom": "Lancer l'exécution", "dureeS": 4},
            {"nom": "Collecter les résultats", "dureeS": 6},
        ],
    )


@router_projets.post(
    "/{projetId}/services/{serviceId}/redemarrage",
    response_model=m.TravailProvisioning,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def redemarrer_service_projet(
    projetId: str, serviceId: str, ctx: Contexte = Depends(exige("component.restart"))
) -> Any:  # noqa: N803
    return await _operation_service(
        ctx, projetId, serviceId, "projet_service.create", "redemarrage"
    )


@router_projets.get(
    "/{projetId}/services/{serviceId}/identifiants",
    response_model=m.ProjetsProjetIdServicesServiceIdIdentifiantsGetResponse,
    response_model_exclude_none=True,
)
async def obtenir_identifiants_service_projet(
    projetId: str, serviceId: str, ctx: Contexte = Depends(exige("secrets.update"))
) -> Any:  # noqa: N803
    projet = await _projet(ctx, projetId)
    svc = await s.depot_service.obtenir(ctx, serviceId)
    secrets = await s.depot_service.secrets(ctx, serviceId)
    port = svc.portConteneur or (svc.base.port if svc.base else None) or PORT_DEFAUT
    return m.ProjetsProjetIdServicesServiceIdIdentifiantsGetResponse(
        hoteInterne=s.hote_interne(svc, projet),
        port=port,
        utilisateur=svc.base.utilisateur if svc.base else secrets.get("utilisateur"),
        motDePasse=secrets.get("motDePasse"),
        base=secrets.get("base"),
        uri=secrets.get("uri"),
        variablesInjectees=sorted(await s.env_service(ctx, projet, svc)),
    )


@router_projets.get(
    "/{projetId}/services/{serviceId}/journaux",
    response_model=m.ExtraitLogs,
    response_model_exclude_none=True,
)
async def obtenir_journaux_service_projet(
    projetId: str, serviceId: str, niveau: str | None = None, ctx: Contexte = Depends(exige(None))
) -> Any:  # noqa: N803
    projet = await _projet(ctx, projetId)
    svc = await s.depot_service.obtenir(ctx, serviceId)
    # Un filtre cherche plus loin que les vingt dernières lignes, sans en rendre davantage.
    lignes = await s.journaux_service(ctx, svc, projet, 500 if niveau else s.LIGNES_JOURNAL + 1)
    retenues = [x for x in lignes if not niveau or x.niveau == niveau.upper()]
    return m.ExtraitLogs(
        lignes=retenues[-s.LIGNES_JOURNAL :], tronque=len(retenues) > s.LIGNES_JOURNAL
    )


@router_projets.get(
    "/{projetId}/services/{serviceId}/metriques",
    response_model=m.ProjetsProjetIdServicesServiceIdMetriquesGetResponse,
    response_model_exclude_none=True,
)
async def obtenir_metriques_service_projet(
    projetId: str, serviceId: str, fenetre: str | None = None, ctx: Contexte = Depends(exige(None))
) -> Any:  # noqa: N803
    await _projet(ctx, projetId)
    svc = await s.depot_service.obtenir(ctx, serviceId)
    if svc.projetId != projetId:
        raise erreurs.introuvable("Service de projet", serviceId)
    return {"series": await series_ressource(ctx, serviceId, fenetre, "projet_service")}


@router_projets.get("/{projetId}/variables", response_model=m.ProjetsProjetIdVariablesGetResponse)
async def lister_variables_projet(
    projetId: str, ctx: Contexte = Depends(exige("secrets.update"))
) -> Any:  # noqa: N803
    return _sans_secrets(await _projet(ctx, projetId)).variables


@router_projets.put(
    "/{projetId}/variables",
    response_model=m.ProjetsProjetIdVariablesPutResponse,
    response_model_exclude_none=True,
)
async def modifier_variables_projet(
    projetId: str,
    corps: m.ProjetsProjetIdVariablesPutRequest,
    ctx: Contexte = Depends(exige("secrets.update")),
) -> Any:  # noqa: N803
    p = await _projet(ctx, projetId)
    existantes: dict[tuple[str, str], m.Variable1] = {(v.cle, v.portee): v for v in p.variables}
    for v in corps.variables:
        portee = v.portee or "runtime"
        cle = (v.cle, portee)
        if v.supprimer:
            existantes.pop(cle, None)
            continue
        existantes[cle] = m.Variable1(
            cle=v.cle,
            valeur=v.valeur
            if v.valeur is not None
            else (existantes[cle].valeur if cle in existantes else None),
            secret=v.secret
            if v.secret is not None
            else (existantes[cle].secret if cle in existantes else False),
            portee=portee,
            environnements=[e for e in (v.environnements or ["production"])],
        )
    await s.depot_projet.modifier(
        ctx, projetId, {"variables": [e for _, e in sorted(existantes.items())]}
    )
    await journaliser(
        ctx,
        action="projet.variables",
        cible_type="projet",
        cible_id=projetId,
        details={"appliquees": len(existantes)},
    )
    return m.ProjetsProjetIdVariablesPutResponse(appliquees=len(existantes))


# ─────────────── Domaines applicatifs ───────────────


def _est_verifie(d: m.DomaineApplicatif) -> bool:
    return bool(d.verification and d.verification.etat == "ok")


def _enregistrement(hote: str, adresse: str | None) -> m.Enregistrement:
    if adresse:
        return m.Enregistrement(type="A", nom=hote, valeur=adresse)
    if hote == s.ZONE:
        return m.Enregistrement(type="A", nom=hote, valeur=s.INGRESS[0].ip)
    return m.Enregistrement(type="CNAME", nom=hote, valeur=f"ingress.{s.ZONE}")


async def _lancer_routage(ctx: Contexte, d: m.DomaineApplicatif, projet: m.Projet) -> None:
    docker = projet.cible in s.CIBLES_DOCKER
    await demarrer_travail(
        ctx,
        "domaine_routage.appliquer",
        d.hote,
        cible_type="domaine_applicatif",
        cible_id=d.id,
        etapes=[
            {"nom": "Vérifier l'enregistrement DNS", "dureeS": 5},
            {"nom": "Exposer le service", "dureeS": 10 if docker else 90},
            {"nom": "Déclarer la route sur l'entrée", "dureeS": 5},
            *([{"nom": "Émettre le certificat", "dureeS": 15}] if d.https else []),
        ],
    )


async def _projet_du_domaine(ctx: Contexte, service_id: str) -> tuple[m.ServiceProjet, m.Projet]:
    svc = await s.depot_service.obtenir(ctx, service_id)
    return svc, await s.depot_projet.obtenir(ctx, svc.projetId)


@router_domaines.get(
    "", response_model=m.DomainesApplicatifsGetResponse, response_model_exclude_none=True
)
async def lister_domaines_applicatifs(
    page: Page,
    serviceId: str | None = None,
    origine: str | None = None,
    verification: str | None = None,
    ctx: Contexte = Depends(exige(None)),
) -> Any:  # noqa: N803
    def filtre(d: m.DomaineApplicatif) -> bool:
        if serviceId and d.serviceId != serviceId:
            return False
        if origine and d.origine != origine:
            return False
        if verification:
            attendu = verification == "verifie"
            if _est_verifie(d) != attendu:
                return False
        return True

    return await s.depot_domaine.lister(ctx, page, filtre=filtre, tri_defaut="hote")


@router_domaines.post(
    "",
    response_model=m.DomaineApplicatif,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def creer_domaine_applicatif(
    corps: m.DomaineApplicatifCreation, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:
    svc, projet = await _projet_du_domaine(ctx, corps.serviceId)
    if not s.expose_http_vm(svc):
        raise erreurs.validation(
            "Une base de données reste interne au projet : elle ne reçoit pas de domaine.",
            {"serviceId": corps.serviceId},
        )
    hote = await s.exiger_hote_libre(ctx, corps.hote)
    s.valider_chemin(corps.chemin)
    origine = "genere" if hote.endswith("." + s.ZONE) else "personnalise"
    entree = await s.entree_publique(ctx, projet)
    port = corps.portConteneur or svc.portConteneur or PORT_DEFAUT
    https = corps.https if corps.https is not None else True
    domaine = m.DomaineApplicatif(
        id=nouvel_id(),
        hote=hote,
        origine=origine,
        serviceId=corps.serviceId,
        chemin=corps.chemin or "/",
        portConteneur=port,
        https=https,
        certificat=m.Certificat1(etat="en_emission" if https else "aucun"),
        verification=m.Verification(
            etat="attente", enregistrement=_enregistrement(hote, entree.adresse)
        ),
        redirections=s.redirections(projet, hote, corps.redirections),
    )
    await s.depot_domaine.creer(ctx, domaine, parent_id=corps.serviceId)
    await s.depot_domaine.definir_statut(ctx, domaine.id, "en_verification")
    if entree.adresse:
        await _lancer_routage(ctx, domaine, projet)
    await journaliser(
        ctx,
        action="domaine.creation",
        cible_type="domaine_applicatif",
        cible_id=domaine.id,
        cible=hote,
    )
    return await s.depot_domaine.obtenir(ctx, domaine.id)


@router_domaines.get(
    "/{domaineId}", response_model=m.DomaineApplicatif, response_model_exclude_none=True
)
async def obtenir_domaine_applicatif(domaineId: str, ctx: Contexte = Depends(exige(None))) -> Any:  # noqa: N803
    return await s.depot_domaine.obtenir(ctx, domaineId)


@router_domaines.patch(
    "/{domaineId}", response_model=m.DomaineApplicatif, response_model_exclude_none=True
)
async def modifier_domaine_applicatif(
    domaineId: str, corps: m.DomaineApplicatifCreation, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:  # noqa: N803
    d = await s.depot_domaine.obtenir(ctx, domaineId)
    if corps.serviceId != d.serviceId:
        raise erreurs.conflit(
            "Un domaine ne change pas de service : supprimez-le, puis recréez-le sur l'autre.",
            code="service_non_modifiable",
        )
    s.valider_chemin(corps.chemin)
    _, projet = await _projet_du_domaine(ctx, d.serviceId)
    entree = await s.entree_publique(ctx, projet)
    route = await s.domaine_route(ctx, d)
    changements: dict[str, Any] = {}
    if corps.hote.lower() != d.hote:
        hote = await s.exiger_hote_libre(ctx, corps.hote)
        await s.retirer_domaine(ctx, d)
        https = d.https if corps.https is None else corps.https
        changements = {
            "hote": hote,
            "origine": "genere" if hote.endswith("." + s.ZONE) else "personnalise",
            "certificat": m.Certificat1(etat="en_emission" if https else "aucun").model_dump(),
            "verification": m.Verification(
                etat="attente", enregistrement=_enregistrement(hote, entree.adresse)
            ).model_dump(mode="json"),
        }
    if corps.redirections is not None:
        demandees = s.redirections(projet, changements.get("hote", d.hote), corps.redirections)
        changements["redirections"] = [r.model_dump() for r in demandees or []]
    for champ in ("chemin", "portConteneur", "https"):
        valeur = getattr(corps, champ, None)
        if valeur is not None:
            changements[champ] = valeur
    modifie = await s.depot_domaine.modifier(ctx, domaineId, changements)
    if entree.adresse and (route or "hote" in changements):
        await _lancer_routage(ctx, modifie, projet)
    await journaliser(
        ctx,
        action="domaine.modification",
        cible_type="domaine_applicatif",
        cible_id=domaineId,
        cible=d.hote,
    )
    return await s.depot_domaine.obtenir(ctx, domaineId)


@router_domaines.delete("/{domaineId}", response_model=None, status_code=status.HTTP_204_NO_CONTENT)
async def supprimer_domaine_applicatif(
    domaineId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("app.deploy"))
) -> Response:  # noqa: N803
    d = await s.depot_domaine.obtenir(ctx, domaineId)
    exiger_confirmation(d.hote, confirmation)
    await journaliser(
        ctx,
        action="domaine.suppression",
        cible_type="domaine_applicatif",
        cible_id=domaineId,
        cible=d.hote,
    )
    await s.retirer_domaine(ctx, d)
    await s.depot_domaine.supprimer(ctx, domaineId, logique=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router_domaines.post(
    "/{domaineId}/verification",
    response_model=m.DomaineApplicatif,
    response_model_exclude_none=True,
)
async def verifier_domaine_applicatif(
    domaineId: str, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:  # noqa: N803
    d = await s.depot_domaine.obtenir(ctx, domaineId)
    _, projet = await _projet_du_domaine(ctx, d.serviceId)
    entree = await s.entree_publique(ctx, projet)
    if entree.adresse:
        await _lancer_routage(ctx, d, projet)
    else:
        verification = m.Verification(
            etat="ok" if entree.simulee else "echec",
            enregistrement=_enregistrement(d.hote, None),
            verifieLe=maintenant(),
            detail="Enregistrement trouvé en simulation." if entree.simulee else entree.manque,
        )
        await s.depot_domaine.modifier(
            ctx, domaineId, {"verification": verification.model_dump(mode="json")}
        )
        if entree.simulee:
            await s.depot_domaine.definir_statut(ctx, domaineId, "verifie")
    await journaliser(
        ctx,
        action="domaine.verification",
        cible_type="domaine_applicatif",
        cible_id=domaineId,
        cible=d.hote,
    )
    return await s.depot_domaine.obtenir(ctx, domaineId)


@router_domaines.post(
    "/{domaineId}/certificat",
    response_model=m.DomaineApplicatif,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def emettre_certificat_domaine_applicatif(
    domaineId: str, ctx: Contexte = Depends(exige("app.deploy"))
) -> Any:  # noqa: N803
    d = await s.depot_domaine.obtenir(ctx, domaineId)
    if not _est_verifie(d):
        raise erreurs.conflit(
            "Le domaine doit être vérifié avant l'émission du certificat.",
            code="domaine_non_verifie",
        )
    await demarrer_travail(
        ctx,
        "domaine_certificat.emission",
        d.hote,
        cible_type="domaine_applicatif",
        cible_id=domaineId,
        etapes=[
            {"nom": "Publier la validation DNS", "dureeS": 3},
            {"nom": "Émettre le certificat", "dureeS": 4},
        ],
    )
    await journaliser(
        ctx,
        action="domaine.certificat",
        cible_type="domaine_applicatif",
        cible_id=domaineId,
        cible=d.hote,
    )
    return await s.depot_domaine.obtenir(ctx, domaineId)


# ─────────────── Zone applicative ───────────────


@router_zone.get("", response_model=m.ZoneApplicative, response_model_exclude_none=True)
async def obtenir_zone_applicative(ctx: Contexte = Depends(exige(None))) -> Any:
    domaines = await s.depot_domaine.tous(ctx)
    return m.ZoneApplicative(
        zone=s.ZONE,
        wildcard=f"*.{s.ZONE}",
        ingress=s.INGRESS,
        certificat=m.Certificat3(
            emetteur="Let's Encrypt",
            renouvellementAuto=True,
            expire=maintenant() + timedelta(days=90),
        ),
        quotaDomaines=m.QuotaDomaines(utilises=len(domaines), total=20),
        ciblesDisponibles=[
            "k8s",
            "vm",
            *(["vm_partagee"] if await hote_pve.partage_disponible(ctx) else []),
        ],
    )


# ─────────────── Routage ───────────────


@router_routage.get("", response_model=m.RoutageGetResponse, response_model_exclude_none=True)
async def lister_regles_routage(
    page: Page,
    hote: str | None = None,
    environnement: str | None = None,
    ctx: Contexte = Depends(exige(None)),
) -> Any:  # noqa: N803
    domaines = await s.depot_domaine.tous(ctx)
    regles: list[m.RegleRoutage] = []
    for d in domaines:
        svc = await s.depot_service.trouver(ctx, d.serviceId)
        regles.append(
            m.RegleRoutage(
                id=d.id,
                hote=d.hote,
                chemin=d.chemin,
                serviceId=d.serviceId,
                serviceNom=svc.nom if svc else None,
                environnement=svc.environnement if svc else None,
                portConteneur=d.portConteneur,
                https=d.https,
                actif=True,
            )
        )
    regles = [
        r
        for r in regles
        if (not hote or r.hote == hote) and (not environnement or r.environnement == environnement)
    ]
    total = len(regles)
    debut = (page.page - 1) * page.par_page
    return m.RoutageGetResponse(
        donnees=regles[debut : debut + page.par_page],
        pagination=m.Pagination(
            page=page.page,
            parPage=page.par_page,
            total=total,
            totalPages=max(1, -(-total // page.par_page)) if total else 0,
        ),
    )


routers = [router_projets, router_domaines, router_zone, router_routage, router_interne]
