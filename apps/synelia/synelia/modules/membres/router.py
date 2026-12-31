from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import func, select
from synelia_contract import modeles as m
from synelia_contract.rbac import ROLE_LABEL, ROLES_CLIENT
from synelia_db.modeles import Invitation, Membership, Organisation, SessionAuth, Utilisateur
from synelia_kernel import courriel, erreurs
from synelia_kernel.dates import dans, maintenant
from synelia_kernel.ids import jeton_opaque, nouvel_id
from synelia_kernel.journal import journal

from synelia.audit import journaliser
from synelia.deps import Contexte, Page, exige, exiger_confirmation
from synelia.deps.contexte import exiger_membre
from synelia.deps.pagination import filtrer_trier_paginer
from synelia.modules.auth import service as auth
from synelia.securite import hacher_jeton

router = APIRouter(prefix="/membres", tags=["Membres & rôles"])
router_invitations = APIRouter(prefix="/invitations", tags=["Membres & rôles"])

DUREE_INVITATION_S = 7 * 24 * 3600

log = journal("membres")


def _verifier_attribution(role: str | None, scope_type: str | None) -> None:
    if role is not None and role not in ROLES_CLIENT:
        raise erreurs.validation(
            "Ce rôle ne s'attribue pas dans une organisation.", {"role": "invalide"}
        )
    # Les droits se calculent pour l'organisation entière (`deps.contexte`) : accepter une
    # portée plus étroite annoncerait une restriction que rien n'applique.
    if scope_type not in (None, "org"):
        raise erreurs.validation(
            "Un rôle s'applique à toute l'organisation : le limiter à un Espace, une application "
            "ou un service n'est pas encore possible.",
            {"scopeType": "Seule la portée « org » est disponible."},
        )


async def _refuser_equipe(ctx: Contexte, u: Utilisateur | None) -> None:
    if u is not None and u.equipe:
        await exiger_membre(ctx, "Ajouter une personne de l'équipe Synelia")


def membre_contrat(ctx: Contexte, mem: Membership, u: Utilisateur | None) -> dict[str, Any]:
    return {
        "id": mem.id,
        "userId": mem.utilisateur_id,
        "orgId": mem.org_id,
        "role": mem.role,
        "scopeType": mem.scope_type or "org",
        "scopeId": mem.scope_id,
        "scopeLabel": None,
        "utilisateur": auth.utilisateur_contrat(u) if u else None,
    }


async def obtenir_membership(ctx: Contexte, mem_id: str) -> tuple[Membership, Utilisateur | None]:
    mem = (
        await ctx.session.execute(
            select(Membership).where(Membership.id == mem_id, Membership.org_id == ctx.org_id)
        )
    ).scalar_one_or_none()
    if mem is None:
        raise erreurs.introuvable("Membre", mem_id)
    u = await ctx.session.get(Utilisateur, mem.utilisateur_id)
    return mem, u


async def _refuser_si_dernier_admin(ctx: Contexte, mem: Membership, message: str) -> None:
    """Bloque toute opération (retrait ou rétrogradation) qui laisserait l'organisation sans
    aucun `org_admin` — pas de chemin de récupération possible pour un compte encore
    authentifié qui se coupe (ou coupe le dernier autre admin) l'accès admin de l'org."""
    if mem.role != "org_admin" or mem.scope_type != "org":
        return
    nb = (
        await ctx.session.execute(
            select(func.count())
            .select_from(Membership)
            .where(
                Membership.org_id == ctx.org_id,
                Membership.role == "org_admin",
                Membership.scope_type == "org",
                Membership.id != mem.id,
            )
        )
    ).scalar_one()
    if nb == 0:
        raise erreurs.conflit(message, code="dernier_admin")


def invitation_contrat(
    inv: Invitation, org_nom: str | None, invite_par: str | None = None
) -> dict[str, Any]:
    statut = inv.statut or "en_attente"
    if statut == "en_attente" and inv.expire_le < maintenant():
        statut = "expiree"
    return {
        "id": inv.id,
        "email": inv.email,
        "orgId": inv.org_id,
        "orgNom": org_nom,
        "role": inv.role,
        "scopeType": inv.scope_type or "org",
        "scopeId": inv.scope_id,
        "invitePar": invite_par,
        "expire": inv.expire_le,
        "statut": statut,
    }


async def _envoyer_invitation(ctx: Contexte, inv: Invitation) -> dict[str, Any]:
    """Pose un lien neuf (le précédent cesse de fonctionner) et l'envoie. `courrielEnvoye` dit
    si le message est parti : le lien n'est rendu à personne d'autre que l'invité."""
    jeton = jeton_opaque()
    inv.jeton_hash = hacher_jeton(jeton)
    inv.expire_le = dans(DUREE_INVITATION_S)
    await ctx.session.flush()
    org = await ctx.session.get(Organisation, inv.org_id)
    org_nom = org.nom if org else "une organisation"
    paragraphes = [
        f"Vous avez été invité·e à rejoindre {org_nom} en tant que "
        f"{ROLE_LABEL.get(inv.role, inv.role)}."
    ]
    if inv.message:
        paragraphes.append(inv.message)
    paragraphes.append("Ce lien est valable 7 jours.")
    envoye = courriel.configure()
    try:
        await courriel.envoyer(
            inv.email,
            f"Invitation à rejoindre {org_nom} sur Synelia Cloud",
            f"Rejoignez {org_nom}",
            paragraphes,
            bouton_texte="Accepter l'invitation",
            bouton_url=f"{ctx.reglages.url_frontend}/invitation/{jeton}",
        )
    except Exception:  # noqa: BLE001 — l'invitation existe, on dit que le message n'est pas parti
        log.warning("invitation.courriel_echoue", invitation=inv.id, exc_info=True)
        envoye = False
    par = await ctx.session.get(Utilisateur, inv.invite_par) if inv.invite_par else None
    return {
        **invitation_contrat(inv, org.nom if org else None, par.nom if par else None),
        "courrielEnvoye": envoye,
    }


@router.get("", response_model=m.MembresGetResponse, response_model_exclude_none=True)
async def lister_membres(  # noqa: PLR0917
    page: Page,
    role: str | None = None,
    scopeType: str | None = None,  # noqa: N803
    scopeId: str | None = None,  # noqa: N803
    statut: str | None = None,
    ctx: Contexte = Depends(exige("member.invite", lecture=True)),
) -> Any:
    q = (
        select(Membership, Utilisateur)
        .join(Utilisateur, Utilisateur.id == Membership.utilisateur_id)
        .where(Membership.org_id == ctx.org_id)
    )
    if role:
        q = q.where(Membership.role == role)
    if scopeType:
        q = q.where(Membership.scope_type == scopeType)
    if scopeId:
        q = q.where(Membership.scope_id == scopeId)
    if statut:
        q = q.where(Membership.statut == statut)
    lignes = (await ctx.session.execute(q.order_by(Membership.cree_le))).all()
    resultats = [membre_contrat(ctx, mem, u) for mem, u in lignes]
    return filtrer_trier_paginer(
        resultats, page, champs_recherche=("nom", "email", "role"), tri_defaut="nom"
    )


@router.post(
    "",
    response_model=m.Membre,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def ajouter_appartenance(
    corps: m.MembresPostRequest, ctx: Contexte = Depends(exige("member.invite"))
) -> Any:
    _verifier_attribution(corps.role, corps.scopeType)
    u = await ctx.session.get(Utilisateur, corps.userId)
    if u is None:
        raise erreurs.introuvable("Utilisateur", corps.userId)
    await _refuser_equipe(ctx, u)
    existant = (
        await ctx.session.execute(
            select(Membership).where(
                Membership.org_id == ctx.org_id,
                Membership.utilisateur_id == corps.userId,
                Membership.scope_type == (corps.scopeType or "org"),
                Membership.scope_id == corps.scopeId,
            )
        )
    ).scalar_one_or_none()
    if existant:
        raise erreurs.conflit(
            "Ce membre est déjà rattaché à l'organisation.", code="membre_existant"
        )
    mem = Membership(
        id=nouvel_id(),
        utilisateur_id=u.id,
        org_id=ctx.org_id,
        role=corps.role,
        scope_type=corps.scopeType or "org",
        scope_id=corps.scopeId,
        statut="actif",
    )
    ctx.session.add(mem)
    await ctx.session.flush()
    await journaliser(
        ctx,
        action="membre.ajout",
        cible_type="membre",
        cible_id=mem.id,
        cible=u.email,
        details={"role": corps.role},
    )
    return membre_contrat(ctx, mem, u)


@router.get("/{membreId}", response_model=m.Membre, response_model_exclude_none=True)
async def obtenir_membre(membreId: str, ctx: Contexte = Depends(exige(None))) -> Any:  # noqa: N803
    mem, u = await obtenir_membership(ctx, membreId)
    return membre_contrat(ctx, mem, u)


@router.patch("/{membreId}", response_model=m.Membre, response_model_exclude_none=True)
async def modifier_membre(
    membreId: str,
    corps: m.MembresMembreIdPatchRequest,
    ctx: Contexte = Depends(exige("member.invite")),
) -> Any:  # noqa: N803
    _verifier_attribution(corps.role, corps.scopeType)
    mem, u = await obtenir_membership(ctx, membreId)
    if corps.role is not None and corps.role != mem.role:
        if corps.role != "org_admin":
            await _refuser_si_dernier_admin(
                ctx,
                mem,
                "Impossible de rétrograder le dernier administrateur de l'organisation.",
            )
        mem.role = corps.role
    if corps.scopeType is not None or corps.scopeId is not None:
        # Même garde que la création (`ajouter_appartenance`) : sans elle, déplacer ce membre
        # vers une portée (scopeType, scopeId) déjà occupée par une autre de ses adhésions
        # viole `uq_membership` en base et remonte en 500 brut au lieu d'un 409 propre. La
        # vérification doit précéder toute mutation de `mem` : la muter d'abord déclencherait
        # un autoflush pendant ce `SELECT` et ferait échouer la requête elle-même avant même
        # d'atteindre ce test.
        scope_type_vise = corps.scopeType if corps.scopeType is not None else mem.scope_type
        scope_id_vise = corps.scopeId if corps.scopeId is not None else mem.scope_id
        doublon = (
            await ctx.session.execute(
                select(Membership).where(
                    Membership.org_id == ctx.org_id,
                    Membership.utilisateur_id == mem.utilisateur_id,
                    Membership.scope_type == scope_type_vise,
                    Membership.scope_id == scope_id_vise,
                    Membership.id != mem.id,
                )
            )
        ).scalar_one_or_none()
        if doublon:
            raise erreurs.conflit(
                "Ce membre a déjà une adhésion sur cette portée.", code="membre_existant"
            )
    if corps.scopeType is not None:
        mem.scope_type = corps.scopeType
    if corps.scopeId is not None:
        mem.scope_id = corps.scopeId
    await ctx.session.flush()
    await journaliser(
        ctx,
        action="membre.modification",
        cible_type="membre",
        cible_id=mem.id,
        cible=(u.email if u else None),
        details=corps.model_dump(mode="json", exclude_none=True),
    )
    return membre_contrat(ctx, mem, u)


@router.delete("/{membreId}", status_code=status.HTTP_204_NO_CONTENT)
async def retirer_membre(
    membreId: str, confirmation: str | None = None, ctx: Contexte = Depends(exige("member.invite"))
) -> Response:  # noqa: N803
    mem, u = await obtenir_membership(ctx, membreId)
    email = u.email if u else f"membre:{membreId}"
    exiger_confirmation(email, confirmation)
    await _refuser_si_dernier_admin(
        ctx, mem, "Impossible de retirer le dernier administrateur de l'organisation."
    )
    await ctx.session.delete(mem)
    # Sans cela la personne garderait sa session ouverte ici, et y reviendrait à la connexion.
    for s in (
        await ctx.session.execute(
            select(SessionAuth).where(
                SessionAuth.utilisateur_id == mem.utilisateur_id,
                SessionAuth.org_id == ctx.org_id,
                SessionAuth.revoquee_le.is_(None),
            )
        )
    ).scalars():
        s.revoquee_le = maintenant()
    if u is not None and u.org_active_id == ctx.org_id:
        u.org_active_id = None
    await ctx.session.flush()
    await journaliser(
        ctx, action="membre.retrait", cible_type="membre", cible_id=mem.id, cible=email
    )
    return Response(status_code=204)


@router_invitations.get(
    "", response_model=m.InvitationsGetResponse, response_model_exclude_none=True
)
async def lister_invitations(
    page: Page,
    statut: str | None = None,
    ctx: Contexte = Depends(exige("member.invite", lecture=True)),
) -> Any:
    q = (
        select(Invitation, Organisation.nom, Utilisateur.nom)
        .join(Organisation, Organisation.id == Invitation.org_id)
        .outerjoin(Utilisateur, Utilisateur.id == Invitation.invite_par)
        .where(Invitation.org_id == ctx.org_id)
    )
    lignes = (await ctx.session.execute(q.order_by(Invitation.cree_le.desc()))).all()
    resultats = [invitation_contrat(inv, org_nom, par) for inv, org_nom, par in lignes]
    if statut:  # « expiree » se calcule, la base garde « en_attente »
        resultats = [i for i in resultats if i["statut"] == statut]
    return filtrer_trier_paginer(
        resultats, page, champs_recherche=("email", "role"), tri_defaut="email"
    )


@router_invitations.post(
    "",
    response_model=m.Invitation,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def inviter_membre(
    corps: m.InvitationCreation, ctx: Contexte = Depends(exige("member.invite"))
) -> Any:
    _verifier_attribution(corps.role, corps.scopeType)
    email = corps.email.lower()
    invite = select(Utilisateur).where(func.lower(Utilisateur.email) == email)
    await _refuser_equipe(ctx, (await ctx.session.execute(invite)).scalars().first())
    if (
        await ctx.session.execute(
            select(Membership.id)
            .join(Utilisateur, Utilisateur.id == Membership.utilisateur_id)
            .where(Membership.org_id == ctx.org_id, Utilisateur.email == email)
        )
    ).first():
        raise erreurs.conflit(
            "Cette personne est déjà membre de l'organisation.", code="membre_existant"
        )
    if (
        await ctx.session.execute(
            select(Invitation.id).where(
                Invitation.org_id == ctx.org_id,
                Invitation.email == email,
                Invitation.statut == "en_attente",
            )
        )
    ).first():
        raise erreurs.conflit(
            "Une invitation existe déjà pour cet email : relancez-la.", code="invitation_existante"
        )
    inv = Invitation(
        id=nouvel_id(),
        org_id=ctx.org_id,
        email=email,
        role=corps.role,
        scope_type="org",
        jeton_hash=hacher_jeton(jeton_opaque()),
        invite_par=ctx.utilisateur_id,
        statut="en_attente",
        expire_le=dans(DUREE_INVITATION_S),
        message=corps.message,
    )
    ctx.session.add(inv)
    rep = await _envoyer_invitation(ctx, inv)
    await journaliser(
        ctx,
        action="membre.invitation",
        cible_type="invitation",
        cible_id=inv.id,
        cible=email,
        details={"role": corps.role, "scopeType": corps.scopeType},
    )
    return rep


async def _obtenir_invitation(ctx: Contexte, inv_id: str) -> Invitation:
    inv = (
        await ctx.session.execute(
            select(Invitation).where(Invitation.id == inv_id, Invitation.org_id == ctx.org_id)
        )
    ).scalar_one_or_none()
    if inv is None:
        raise erreurs.introuvable("Invitation", inv_id)
    return inv


@router_invitations.post(
    "/{invitationId}/relance", response_model=m.Invitation, response_model_exclude_none=True
)
async def relancer_invitation(
    invitationId: str, ctx: Contexte = Depends(exige("member.invite"))
) -> Any:  # noqa: N803
    inv = await _obtenir_invitation(ctx, invitationId)
    if inv.statut != "en_attente":
        raise erreurs.conflit(
            "Seule une invitation en attente peut être relancée.", code="invitation_non_relancable"
        )
    rep = await _envoyer_invitation(ctx, inv)
    await journaliser(
        ctx,
        action="membre.invitation_relance",
        cible_type="invitation",
        cible_id=inv.id,
        cible=inv.email,
    )
    return rep


@router_invitations.delete(
    "/{invitationId}", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
async def revoquer_invitation(
    invitationId: str, ctx: Contexte = Depends(exige("member.invite"))
) -> Response:  # noqa: N803
    inv = await _obtenir_invitation(ctx, invitationId)
    inv.statut = "revoquee"
    await ctx.session.flush()
    await journaliser(
        ctx,
        action="membre.invitation_revocation",
        cible_type="invitation",
        cible_id=inv.id,
        cible=inv.email,
    )
    return Response(status_code=204)
