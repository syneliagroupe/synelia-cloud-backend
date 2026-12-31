"""Base de connaissances et ticket support : dépôts et règles."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db import rls
from synelia_db.modeles import Membership, Ressource, Utilisateur
from synelia_kernel import courriel, erreurs
from synelia_kernel.journal import journal

from synelia import fichiers
from synelia.depot import Depot
from synelia.deps.contexte import Contexte

log = journal("support")

detenteur_tickets = Depot("ticket", m.Ticket, libelle="Ticket", champ_nom="sujet")
# `champ_nom=""` : le nom du fichier reste hors de la colonne que lit `/recherche`.
detenteur_pieces = Depot(
    "ticket_piece", m.SupportPiecesPostResponse, libelle="Pièce jointe", champ_nom=""
)
# Une note interne vit hors du ticket et sans `org_id` : aucune lecture scellée par
# organisation (ticket, synthèse, recherche) ne peut la ramener au client, et une réponse du
# client, qui réécrit le ticket entier, ne peut pas la perdre.
depot_notes = Depot("ticket_note", m.Message, plateforme=True, libelle="Note interne", champ_nom="")

BUCKET_PIECES = "synelia-support-pieces"


async def avec_notes(ctx: Contexte, tickets: list[m.Ticket]) -> list[m.Ticket]:
    """Les tickets tels que l'équipe Synelia les lit, notes internes comprises. Réservé aux
    routes `/admin/**`. `Message` n'a pas de champ « interne » au contrat : l'auteur le dit."""
    q = select(Ressource).where(
        Ressource.type == depot_notes.type,
        Ressource.supprime_le.is_(None),
        Ressource.parent_id.in_([t.id for t in tickets]),
    )
    notes: dict[str | None, list[m.Message]] = {}
    for r in (await ctx.session.execute(q)).scalars():
        note = m.Message.model_validate(r.donnees)
        note.auteur = f"{note.auteur} (note interne)"
        notes.setdefault(r.parent_id, []).append(note)
    return [
        t.model_copy(
            update={"messages": sorted([*t.messages, *notes[t.id]], key=lambda msg: msg.date)}
        )
        if t.id in notes
        else t
        for t in tickets
    ]


async def enregistrer_ticket_plateforme(ctx: Contexte, ticket: m.Ticket) -> None:
    """L'organisation du ticket n'est pas forcément celle de la session : la RLS le masquerait."""
    async with rls.sans_org(ctx.session):
        await detenteur_tickets.creer(ctx, ticket, org_id=ticket.orgId)


async def exiger_mes_pieces(ctx: Contexte, ids: list[str] | None) -> list[Ressource]:
    """On ne joint que ce qu'on a soi-même téléversé : citer l'identifiant d'un autre fichier
    ne doit pas y donner accès."""
    pieces = []
    for id_ in ids or []:
        r = await detenteur_pieces.ligne(ctx, id_)
        if r is None or r.cree_par_id != ctx.utilisateur_id:
            raise erreurs.validation(
                f"Pièce jointe inconnue : {id_}. Téléversez-la d'abord.", {"pieces": id_}
            )
        pieces.append(r)
    return pieces


async def remettre_pieces(ctx: Contexte, pieces: list[Ressource], org_id: str | None) -> None:
    """Une pièce jointe à une réponse publique passe à l'organisation du ticket."""
    if not pieces:
        return
    async with rls.sans_org(ctx.session):
        for r in pieces:
            r.org_id = org_id
        await ctx.session.flush()


async def lire_piece(ctx: Contexte, piece_id: str) -> tuple[bytes, str]:
    admin = ctx.principal is not None and ctx.principal.est_admin_plateforme
    if admin:
        async with rls.sans_org(ctx.session):
            r = await ctx.session.get(Ressource, piece_id)
        if r is not None and r.type != detenteur_pieces.type:
            r = None
    else:
        r = await detenteur_pieces.ligne(ctx, piece_id)
        # Un fichier de l'équipe Synelia joint à une note interne peut appartenir à cette
        # organisation sans être visible dans ses tickets : il n'existe pas pour elle.
        if (
            r is not None
            and r.cree_par_id != ctx.utilisateur_id
            and not any(
                piece_id in (msg.pieces or [])
                for t in await detenteur_tickets.tous(ctx)
                for msg in t.messages
            )
        ):
            r = None
    contenu = await fichiers.lire(BUCKET_PIECES, piece_id) if r is not None else None
    if r is None or contenu is None:
        raise erreurs.introuvable("Pièce jointe", piece_id)
    return contenu, r.donnees["nom"]


async def destinataires_reponse(ctx: Contexte, ticket: Ressource) -> list[tuple[str, str]]:
    """(adresse, nom) de l'auteur du ticket s'il est encore membre, sinon des org_admin."""
    async with rls.sans_org(ctx.session):
        lignes = (
            await ctx.session.execute(
                select(Utilisateur, Membership.role)
                .join(Membership, Membership.utilisateur_id == Utilisateur.id)
                .where(
                    Membership.org_id == ticket.org_id,
                    Membership.statut == "actif",
                    Utilisateur.statut != "suspendu",
                )
            )
        ).all()
    auteur = {u.email: u.nom for u, _ in lignes if u.id == ticket.cree_par_id}
    return list((auteur or {u.email: u.nom for u, r in lignes if r == "org_admin"}).items())


async def prevenir_reponse(
    destinataires: list[tuple[str, str]], numero: str, sujet: str, url: str
) -> None:
    """Tâche de fond, best effort. Le contenu de la réponse reste dans l'espace client."""
    for adresse, nom in destinataires:
        try:
            await courriel.envoyer(
                adresse,
                f"Réponse à votre ticket {numero} — Synelia Cloud",
                f"Bonjour {nom},",
                [f"Synelia a répondu à votre ticket {numero} : {sujet}."],
                bouton_texte="Lire la réponse",
                bouton_url=url,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("support.courriel_echoue", ticket=numero, erreur=str(exc))


ARTICLES_KB: list[dict[str, Any]] = [
    {
        "id": "kb-01",
        "titre": "Créer son premier Espace Cloud",
        "categorie": "prise-en-main",
        "resume": "Les étapes pour provisionner votre premier Espace Cloud.",
        "contenuMarkdown": "# Créer un Espace Cloud\n\n1. Renseignez l'offre et le site.\n2. Choisissez le CIDR du réseau privé.\n3. Validez. Le provisioning prend quelques minutes.",
        "minutes": 5,
        "maj": "2026-01-15",
        "motsCles": ["espace", "provisioning", "creation"],
    },
    {
        "id": "kb-02",
        "titre": "Lancer une machine virtuelle",
        "categorie": "compute",
        "resume": "Choisir un gabarit, une image et démarrer une VM.",
        "contenuMarkdown": "# Lancer une VM\n\nSélectionnez un gabarit, une image, puis une clé SSH.",
        "minutes": 6,
        "maj": "2026-02-01",
        "motsCles": ["vm", "gabarit", "image"],
    },
    {
        "id": "kb-03",
        "titre": "Comprendre la facturation FCFA",
        "categorie": "facturation",
        "resume": "Comment sont calculés les coûts et la TVA.",
        "contenuMarkdown": "# Facturation\n\nLes montants sont en FCFA HT, la TVA ivoirienne (18 %) est ajoutée.",
        "minutes": 4,
        "maj": "2026-02-10",
        "motsCles": ["facturation", "tva", "prix"],
    },
    {
        "id": "kb-04",
        "titre": "Configurer le second facteur (MFA)",
        "categorie": "securite",
        "resume": "Activer l'authentification à deux facteurs sur votre compte.",
        "contenuMarkdown": "# MFA\n\nActivez le second facteur dans l'onglet Compte.",
        "minutes": 3,
        "maj": "2026-03-05",
        "motsCles": ["mfa", "securite", "2fa"],
    },
    {
        "id": "kb-05",
        "titre": "Téléverser une pièce jointe",
        "categorie": "support",
        "resume": "Ajouter un fichier (≤ 10 Mo) à un ticket.",
        "contenuMarkdown": "# Pièces jointes\n\nLes fichiers doivent être encodés en base64 et ne pas dépasser 10 Mo.",
        "minutes": 2,
        "maj": "2026-03-12",
        "motsCles": ["piece", "fichier", "ticket"],
    },
    {
        "id": "kb-06",
        "titre": "Demander une escalade",
        "categorie": "support",
        "resume": "Faire monter un ticket vers une équipe senior.",
        "contenuMarkdown": "# Escalade\n\nUtilisez l'action escalade avec un motif. L'escalade n'est possible qu'une fois.",
        "minutes": 2,
        "maj": "2026-04-01",
        "motsCles": ["escalade", "support"],
    },
]
