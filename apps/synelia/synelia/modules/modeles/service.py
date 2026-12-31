"""Bibliothèque de modèles applicatifs : les fiches du code, que l'administrateur peut réécrire."""

from __future__ import annotations

from typing import Any

from synelia_contract import modeles as m
from synelia_kernel import argent, erreurs

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.facturation.metrologie import PRIX, mensuel

# Les fiches semées en base sous l'ancien type `modele_applicatif` promettaient une image, des
# versions et des sauvegardes qui n'existaient pas : elles ne sont plus lues.
depot = Depot(
    "fiche_modele",
    m.ModeleApplicatif,
    libelle="Modèle applicatif",
    plateforme=True,
    champ_nom="nom",
    champ_statut="statut",
    champs_recherche=("nom", "solution", "phrase"),
)

HEURES_MOIS = 730


def _fiche(
    slug: str,
    ressources: tuple[float, int, int],
    port: int,
    bases: tuple[tuple[str, str], ...] = (),
    volumes: tuple[tuple[str, int, str], ...] = (),
    **champs: Any,
) -> m.ModeleApplicatif:
    cpu, ram_mo, disque_go = ressources
    return m.ModeleApplicatif(
        slug=slug,
        chart=slug,
        configuration=slug,
        ressources=m.Ressources(cpu=cpu, ramMo=ram_mo, diskGo=disque_go),
        dependances=[m.Dependance(nom=n, type="base", detail=d) for n, d in bases],
        variables=[],
        volumes=[m.VolumeInline(chemin=c, tailleGo=t, role=r) for c, t, r in volumes],
        ports=[m.Port1(conteneur=port, protocole="http", role="http")],
        # Aucun service de projet n'est sauvegardé d'office : la fiche ne doit pas le promettre.
        sauvegardeParDefaut=m.SauvegardeParDefaut(frequence="aucune", retentionJours=0, inclut=[]),
        prixIndicatif=mensuel(cpu, ram_mo / 1024, disque_go),
        **champs,
    )


# La présentation. Image, volumes et variables réels : `projets.installation.MODELES`.
FICHES: list[m.ModeleApplicatif] = [
    _fiche(
        "wordpress",
        (1, 2048, 20),
        80,
        bases=(("MariaDB", "Contenus et réglages du site"),),
        volumes=(("/var/www/html", 10, "contenu"),),
        nom="WordPress",
        solution="WordPress",
        categorie="web",
        phrase="Site vitrine ou blog : le CMS le plus répandu au monde.",
        description="WordPress avec Apache et PHP, déjà installé, et sa base MariaDB dans le même projet.",
        logoInitiales="WP",
        logoTeinte="#21759b",
        version="7.2",
        sousDomaine="site",
        certifie=True,
        populaire=True,
        horsPerimetre="Les extensions premium et les thèmes payants ne sont pas gérés.",
    ),
    _fiche(
        "nextjs",
        (1, 1024, 10),
        3000,
        nom="Next.js",
        solution="Next.js",
        categorie="developpement",
        phrase="Framework React pour applications web et rendu serveur.",
        description="Votre dépôt Git (avec un Dockerfile) ou votre image. Le portail la construit, la met en ligne et lui indique son port par la variable PORT.",
        logoInitiales="N",
        logoTeinte="#000000",
        version="selon votre code",
        sousDomaine="app",
        certifie=False,
        populaire=True,
        horsPerimetre="Le portail n'écrit ni le code ni le Dockerfile.",
    ),
    _fiche(
        "django",
        (1, 1536, 20),
        8000,
        bases=(("PostgreSQL", "Base de données de l'application"),),
        nom="Django",
        solution="Django",
        categorie="developpement",
        phrase="Framework web Python robuste avec admin intégrée.",
        description="Votre dépôt Git (avec un Dockerfile) ou votre image, et une base PostgreSQL dont l'accès arrive dans DATABASE_URL et les variables DB_*.",
        logoInitiales="Dj",
        logoTeinte="#092e20",
        version="selon votre code",
        sousDomaine="api",
        certifie=False,
        populaire=False,
        horsPerimetre="Migrations, tâches Celery et files Redis restent à votre code.",
    ),
    _fiche(
        "laravel",
        (1, 1536, 20),
        8080,
        bases=(("MySQL", "Base de données de l'application"),),
        nom="Laravel",
        solution="Laravel",
        categorie="developpement",
        phrase="Framework PHP élégant pour applications web et API.",
        description="Votre dépôt Git (avec un Dockerfile) ou votre image, et une base MySQL dont l'accès arrive dans DATABASE_URL et les variables DB_*.",
        logoInitiales="L",
        logoTeinte="#ff2d20",
        version="selon votre code",
        sousDomaine="web",
        certifie=False,
        populaire=False,
        horsPerimetre="Migrations, files d'attente et cache Redis restent à votre code.",
    ),
    _fiche(
        "odoo",
        (2, 4096, 40),
        8069,
        bases=(("PostgreSQL", "Données de l'ERP"),),
        volumes=(("/var/lib/odoo", 15, "documents"), ("/mnt/extra-addons", 15, "modules")),
        nom="Odoo",
        solution="Odoo Community",
        categorie="metier",
        phrase="ERP et CRM : gestion commerciale, comptabilité et e-commerce.",
        description="Odoo Community avec sa base PostgreSQL dans le même projet et un volume pour les documents. Une seule base ; le compte administrateur est prêt.",
        logoInitiales="O",
        logoTeinte="#714b67",
        version="20.0",
        sousDomaine="erp",
        certifie=True,
        populaire=True,
        horsPerimetre="Les modules payants et l'édition Enterprise restent hors du portail.",
    ),
    _fiche(
        "n8n",
        (1, 1024, 10),
        5678,
        volumes=(("/home/node/.n8n", 10, "workflows"),),
        nom="n8n",
        solution="n8n",
        categorie="automatisation",
        phrase="Workflow d'automatisation low-code avec plus de 400 intégrations.",
        description="n8n avec un volume pour les workflows et les identifiants chiffrés. Le compte propriétaire est prêt.",
        logoInitiales="n",
        logoTeinte="#ea4b71",
        version="3.7.9",
        sousDomaine="automation",
        certifie=False,
        populaire=False,
        horsPerimetre="Une seule instance : pas d'exécution répartie. Les fonctions sous licence ne sont pas incluses.",
    ),
    _fiche(
        "metabase",
        (1, 3072, 20),
        3000,
        bases=(("PostgreSQL", "Questions, tableaux de bord et comptes"),),
        nom="Metabase",
        solution="Metabase",
        categorie="donnees",
        phrase="Business intelligence : exploration des données et tableaux de bord.",
        description="Metabase avec sa base PostgreSQL dans le même projet. Le compte administrateur est prêt ; vos bases s'y connectent ensuite.",
        logoInitiales="Mb",
        logoTeinte="#509ee3",
        version="0.66",
        sousDomaine="bi",
        certifie=False,
        populaire=False,
        horsPerimetre="L'envoi des alertes par e-mail demande votre serveur SMTP.",
    ),
    _fiche(
        "gitlab",
        (4, 8192, 60),
        80,
        volumes=(("/etc/gitlab", 30, "configuration"), ("/var/opt/gitlab", 30, "donnees")),
        nom="GitLab",
        solution="GitLab Community Edition",
        categorie="developpement",
        phrase="Référentiel Git, CI/CD et suivi de projet.",
        description="GitLab CE en un conteneur, base et cache compris, sur une VM dédiée. Premier démarrage : dix minutes environ. Compte root prêt, inscriptions fermées.",
        logoInitiales="GL",
        logoTeinte="#fc6d26",
        version="19.7.0",
        sousDomaine="git",
        certifie=False,
        populaire=False,
        horsPerimetre="Ni runner, ni registre d'images, ni accès Git par SSH : les dépôts se clonent en HTTPS.",
    ),
    _fiche(
        "nextcloud",
        (1, 2048, 50),
        80,
        bases=(("PostgreSQL", "Comptes et index des fichiers"),),
        volumes=(("/var/www/html", 40, "fichiers"),),
        nom="Nextcloud",
        solution="Nextcloud",
        categorie="collaboration",
        phrase="Fichiers, agenda et contacts partagés, sur vos propres serveurs.",
        description="Nextcloud avec sa base PostgreSQL dans le même projet et un volume pour les fichiers. Le compte administrateur est prêt.",
        logoInitiales="NC",
        logoTeinte="#0082c9",
        version="35",
        sousDomaine="cloud",
        certifie=False,
        populaire=False,
        horsPerimetre="La suite bureautique en ligne n'est pas incluse.",
    ),
    _fiche(
        "grafana",
        (0.5, 512, 10),
        3000,
        volumes=(("/var/lib/grafana", 10, "donnees"),),
        nom="Grafana",
        solution="Grafana OSS",
        categorie="observabilite",
        phrase="Tableaux de bord pour vos métriques, journaux et traces.",
        description="Grafana avec un volume pour les tableaux de bord et les comptes. Le compte administrateur est prêt.",
        logoInitiales="G",
        logoTeinte="#f46800",
        version="13.4",
        sousDomaine="grafana",
        certifie=False,
        populaire=False,
        horsPerimetre="Aucune source de données n'est raccordée d'avance.",
    ),
    _fiche(
        "vaultwarden",
        (0.5, 512, 10),
        80,
        volumes=(("/data", 10, "coffres"),),
        nom="Vaultwarden",
        solution="Vaultwarden",
        categorie="collaboration",
        phrase="Coffre de mots de passe d'équipe, compatible avec les applications Bitwarden.",
        description="Vaultwarden avec un volume pour les coffres. Inscriptions fermées : invitez vos membres depuis la page /admin, avec le mot de passe du service.",
        logoInitiales="VW",
        logoTeinte="#175ddc",
        version="1.38.0",
        sousDomaine="coffre",
        certifie=False,
        populaire=False,
        horsPerimetre="Serveur non officiel : Bitwarden n'en assure pas le support. Les invitations par e-mail demandent votre serveur SMTP.",
    ),
]


async def lister(ctx: Contexte) -> list[m.ModeleApplicatif]:
    """Les fiches d'ici, remplacées ou complétées par celles que l'administrateur a écrites."""
    fiches = {f.slug: f for f in FICHES}
    fiches |= {f.slug: f for f in await depot.tous(ctx)}
    return list(fiches.values())


async def obtenir(ctx: Contexte, slug: str) -> m.ModeleApplicatif:
    fiche = next((f for f in await lister(ctx) if f.slug == slug), None)
    if fiche is None:
        raise erreurs.introuvable("Modèle applicatif", slug)
    return fiche


def _ht(cpu: float, ram_go: float, disk_go: float, sieges: int) -> tuple[list[m.Ligne], int, float]:
    lignes: list[m.Ligne] = []
    cpu_mensuel = mensuel(cpu, 0)
    lignes.append(
        m.Ligne(
            libelle="Processeur",
            quantite=cpu,
            unite="vCPU",
            prixUnitaire=PRIX["vcpu_mois"],
            total=cpu_mensuel,
        )
    )
    ram_mensuel = mensuel(0, ram_go)
    lignes.append(
        m.Ligne(
            libelle="Mémoire vive",
            quantite=round(ram_go, 1),
            unite="Go",
            prixUnitaire=PRIX["ram_go_mois"],
            total=ram_mensuel,
        )
    )
    disk_mensuel = mensuel(0, 0, disk_go)
    lignes.append(
        m.Ligne(
            libelle="Stockage",
            quantite=round(disk_go / 100, 2),
            unite="100 Go",
            prixUnitaire=round(PRIX["stockage_go_mois"] * 100),
            total=disk_mensuel,
        )
    )
    total_ht = cpu_mensuel + ram_mensuel + disk_mensuel
    total_horaire = (cpu * PRIX["vcpu_mois"] + ram_go * PRIX["ram_go_mois"]) / HEURES_MOIS
    if sieges and sieges > 0:
        siege_prix = 7500
        siege_total = siege_prix * sieges
        lignes.append(
            m.Ligne(
                libelle="Sièges",
                quantite=sieges,
                unite="sièges",
                prixUnitaire=siege_prix,
                total=siege_total,
            )
        )
        total_ht += siege_total
    return lignes, total_ht, total_horaire


def estimer(
    modele: m.ModeleApplicatif, ressources: m.Ressources3 | None, sieges: int | None
) -> m.EstimationCout:
    res = ressources or m.Ressources3()
    cpu = res.cpu if res.cpu is not None else modele.ressources.cpu
    ram_go = (res.ramMo if res.ramMo is not None else modele.ressources.ramMo) / 1024
    disk_go = res.diskGo if res.diskGo is not None else modele.ressources.diskGo
    lignes, total_ht, total_horaire = _ht(cpu, ram_go, disk_go, sieges)
    tva_montant = argent.tva(total_ht)
    total_mensuel = total_ht + tva_montant
    return m.EstimationCout(
        lignes=lignes,
        totalMensuel=total_mensuel,
        totalHoraire=round(total_horaire, 2),
        devise="XOF",
        engagement="aucun",
        remisePct=0,
        avertissements=["Hors egress réseau et licences tierces."],
    )
