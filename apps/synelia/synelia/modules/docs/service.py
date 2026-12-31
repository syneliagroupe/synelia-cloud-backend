"""Parcours de formation, bac à sable, sections de documentation, progression."""

from __future__ import annotations

from typing import Any

from synelia_contract import modeles as m
from synelia_kernel import pdf

from synelia.depot import Depot

detenteur_bac = Depot("bac_a_sable", m.BacASable, libelle="Bac à sable", champ_nom="statut")
detenteur_progression = Depot(
    "docs_progression",
    m.ProgressionFormation,
    libelle="Progression de formation",
    champ_nom="parcoursSlug",
)


def certificat(
    nom: str, email: str, parcours: dict[str, Any], prog: m.ProgressionFormation
) -> bytes:
    """Attestation de suivi. Elle dit ce que la plateforme sait : des modules cochés par la
    personne elle-même, pas un examen."""
    assert prog.termine is not None
    return pdf.document(
        "Attestation de suivi de formation",
        [
            f"Participant : {nom} ({email})",
            f"Parcours : {parcours['titre']}",
            f"Terminé le : {prog.termine:%d/%m/%Y}",
            "",
            "Modules marqués comme terminés par le participant :",
            *(f"- {mo['titre']}" for mo in parcours["modules"]),
            "",
            "Ce document constate un suivi déclaré par le participant sur Synelia Cloud. "
            "Aucun examen n'a été passé : il ne vaut ni certification ni diplôme.",
        ],
    )


PARCOURS: list[dict[str, Any]] = [
    {
        "slug": "decouverte",
        "titre": "Découverte de la plateforme",
        "description": "Prenez en main le portail, votre premier Espace Cloud et vos premières VMs.",
        "niveau": "debutant",
        "publicVise": ["org_admin", "espace_admin"],
        "dureeMinutes": 120,
        "certifiant": False,
        "modules": [
            {
                "slug": "mod-premiers-pas",
                "titre": "Premiers pas",
                "format": "article",
                "dureeMinutes": 15,
                "articleId": "kb-01",
            },
            {
                "slug": "mod-espace",
                "titre": "Créer un Espace Cloud",
                "format": "atelier",
                "dureeMinutes": 30,
                "articleId": "kb-01",
            },
            {
                "slug": "mod-vm",
                "titre": "Lancer une VM",
                "format": "atelier",
                "dureeMinutes": 30,
                "articleId": "kb-02",
            },
            {
                "slug": "mod-securite",
                "titre": "Sécurité et MFA",
                "format": "quiz",
                "dureeMinutes": 15,
                "articleId": "kb-04",
            },
            {"slug": "mod-quiz-final", "titre": "Quiz final", "format": "quiz", "dureeMinutes": 30},
        ],
    },
    {
        "slug": "administration",
        "titre": "Administrer son organisation",
        "description": "Gérez les membres, les rôles, la facturation et la supervision.",
        "niveau": "intermediaire",
        "publicVise": ["org_admin", "super_admin"],
        "dureeMinutes": 180,
        "certifiant": False,
        "modules": [
            {
                "slug": "mod-membres",
                "titre": "Inviter et gérer les membres",
                "format": "article",
                "dureeMinutes": 25,
            },
            {
                "slug": "mod-facturation",
                "titre": "Facturation et devis",
                "format": "article",
                "dureeMinutes": 25,
                "articleId": "kb-03",
            },
            {
                "slug": "mod-escalade",
                "titre": "Gérer le support et l'escalade",
                "format": "atelier",
                "dureeMinutes": 20,
            },
            {
                "slug": "mod-quiz",
                "titre": "Quiz de validation",
                "format": "quiz",
                "dureeMinutes": 20,
            },
        ],
    },
    {
        "slug": "services-manages",
        "titre": "Exploiter les services managés",
        "description": "Drive, E-mail, sites web : provisionner et administrer les services managés.",
        "niveau": "avance",
        "publicVise": ["service_admin", "project_owner"],
        "dureeMinutes": 150,
        "certifiant": False,
        "modules": [
            {
                "slug": "mod-drive",
                "titre": "Drive souverain",
                "format": "article",
                "dureeMinutes": 20,
            },
            {
                "slug": "mod-email",
                "titre": "Messagerie professionnelle",
                "format": "article",
                "dureeMinutes": 20,
            },
            {
                "slug": "mod-web",
                "titre": "Hébergement web",
                "format": "atelier",
                "dureeMinutes": 25,
            },
        ],
    },
]

SECTIONS: list[dict[str, Any]] = [
    {
        "titre": "Prise en main",
        "articles": ["Créer un Espace Cloud", "Lancer une VM"],
    },
    {"titre": "Administration", "articles": ["Gérer les membres", "Facturation", "Support"]},
    {"titre": "Sécurité", "articles": ["Second facteur", "Clés SSH", "Sauvegardes"]},
    {"titre": "Services managés", "articles": ["Drive", "E-mail", "Hébergement web"]},
]
