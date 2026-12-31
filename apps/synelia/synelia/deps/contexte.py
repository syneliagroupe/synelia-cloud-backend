"""Le contexte d'une requête : session base, principal, organisation active, corrélation.

`Ctx` = authentifié (jeton ou clé d'API) ; `CtxPublic` = vitrine sans authentification."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Annotated, Any

from fastapi import Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from synelia_contract.rbac import ROLES_EQUIPE
from synelia_db import rls
from synelia_db.modeles import CleApi, Membership, Organisation, SessionAuth, Utilisateur
from synelia_db.session import fabrique
from synelia_kernel import erreurs
from synelia_kernel.config import Reglages, reglages
from synelia_kernel.dates import maintenant
from synelia_kernel.journal import org_id_courant, utilisateur_id_courant

from synelia.deps import limitation
from synelia.securite import (
    cle_api_ip_autorisee,
    hacher_jeton,
    ip_autorisee,
    lire_acces,
    politiques_securite,
    role_effectif_equipe,
    roles_par_org,
)


@dataclass
class Principal:
    utilisateur_id: str | None
    email: str
    nom: str
    org_id: str | None
    role: str
    session_id: str | None = None
    cle_api_id: str | None = None
    portee: list[str] = field(default_factory=list)
    emprunt: bool = False
    equipe: bool = False  # membre de l'équipe Synelia (super admin / opérateur)
    role_equipe: str | None = None
    roles_par_org: dict[str, str] = field(default_factory=dict)

    @property
    def est_admin_plateforme(self) -> bool:
        return self.equipe and (self.role_equipe in ROLES_EQUIPE)


@dataclass
class Contexte:
    request: Request
    session: AsyncSession
    reglages: Reglages
    correlation_id: str
    principal: Principal | None = None
    langue: str = "fr"

    @property
    def org_id(self) -> str:
        if self.principal is None or not self.principal.org_id:
            raise erreurs.AppError(
                "organisation_requise", 400, "Aucune organisation active pour cette session."
            )
        return self.principal.org_id

    @property
    def org_id_ou_none(self) -> str | None:
        return self.principal.org_id if self.principal else None

    @property
    def role(self) -> str:
        return self.principal.role if self.principal else "anonyme"

    @property
    def utilisateur_id(self) -> str | None:
        return self.principal.utilisateur_id if self.principal else None

    @property
    def ip(self) -> str | None:
        return self.request.client.host if self.request.client else None

    def entete(self, nom: str) -> str | None:
        return self.request.headers.get(nom)


async def _session() -> AsyncIterator[AsyncSession]:
    async with fabrique()() as s:
        try:
            yield s
            if s.in_transaction():
                await s.commit()
        except Exception:
            if s.in_transaction():
                await s.rollback()
            raise


# `function` : valider avant d'envoyer la réponse. Par défaut, FastAPI (≥ 0.118) ne referme une
# dépendance qu'après l'envoi : le client lisait « créé » avant l'écriture, ne retrouvait pas sa
# ressource à l'appel suivant (session « expirée » juste après la connexion, avec plusieurs
# processus), et ne savait rien d'une validation refusée par la base.
SessionRequete = Annotated[AsyncSession, Depends(_session, scope="function")]


async def contexte_public(
    request: Request,
    session: SessionRequete,
    accept_language: Annotated[str | None, Header(alias="Accept-Language")] = None,
) -> Contexte:
    limitation.verifier(request, publique=True)
    return Contexte(
        request=request,
        session=session,
        reglages=reglages(),
        correlation_id=getattr(request.state, "correlation_id", "-"),
        langue=(accept_language or "fr")[:2],
    )


async def contexte_machine(request: Request, session: SessionRequete) -> Contexte:
    """Appel d'une machine (répartiteur Traefik qui relit sa configuration toutes les 5 s) :
    ni session ni limitation par IP, plusieurs répartiteurs peuvent sortir par la même
    adresse. C'est la route qui vérifie le jeton."""
    return Contexte(
        request=request,
        session=session,
        reglages=reglages(),
        correlation_id=getattr(request.state, "correlation_id", "-"),
    )


async def _politiques_org(session: AsyncSession, org_id: str | None) -> dict[str, Any]:
    if not org_id:
        return {}
    o = await session.get(Organisation, org_id)
    return politiques_securite(o.politiques) if o else {}


async def _verifier_organisation_active(
    session: AsyncSession, org_id: str | None, *, admin_plateforme: bool
) -> None:
    """Une organisation suspendue coupe l'accès de ses membres à *chaque* requête (pas
    seulement à la connexion) — une session déjà ouverte avant la suspension ne doit pas
    survivre jusqu'à son expiration naturelle. L'équipe Synelia garde l'accès (elle doit
    pouvoir consulter/réactiver l'organisation qu'elle vient de suspendre)."""
    if not org_id or admin_plateforme:
        return
    o = await session.get(Organisation, org_id)
    if o is not None and o.statut == "suspendue":
        raise erreurs.interdit("Organisation suspendue.", code="organisation_suspendue")


async def verifier_mfa_organisation(
    session: AsyncSession, principal: Principal, org_id: str
) -> None:
    """Passer dans une organisation qui impose le second facteur l'exige comme à la connexion."""
    if principal.est_admin_plateforme or not principal.utilisateur_id:
        return
    u = await session.get(Utilisateur, principal.utilisateur_id)
    politiques = await _politiques_org(session, org_id)
    if politiques.get("mfa", {}).get("obligatoire") and not (u and u.mfa_active):
        raise erreurs.interdit(
            "Cette organisation impose le second facteur : activez-le dans votre compte.",
            code="mfa_requise",
        )


async def _principal_depuis_jeton(session: AsyncSession, jeton: str) -> Principal:
    claims = lire_acces(jeton)
    sid = claims.get("sid")
    if sid:
        s = await session.get(SessionAuth, sid)
        if s is None or s.revoquee_le is not None or s.expire_le < maintenant():
            raise erreurs.non_authentifie("Session révoquée ou expirée.")
        if not s.mfa_validee:
            raise erreurs.non_authentifie("Second facteur requis.")
        inactivite_min = (
            (await _politiques_org(session, s.org_id)).get("session", {}).get("inactiviteMin")
        )
        reference = s.derniere_activite_le or s.cree_le
        if (
            inactivite_min
            and reference
            and maintenant() - reference > timedelta(minutes=inactivite_min)
        ):
            s.revoquee_le = maintenant()
            await session.commit()  # l'exception annulerait la révocation
            raise erreurs.non_authentifie("Session expirée pour inactivité.")
        s.derniere_activite_le = maintenant()
    u = await session.get(Utilisateur, claims["sub"])
    if u is None or u.statut == "suspendu":
        raise erreurs.non_authentifie("Compte inconnu ou suspendu.")
    membres = (
        (await session.execute(select(Membership).where(Membership.utilisateur_id == u.id)))
        .scalars()
        .all()
    )
    roles = roles_par_org(membres)
    equipe = u.equipe or {}
    role_equipe = role_effectif_equipe(equipe)
    org_id = claims.get("org")
    admin_plateforme = bool(equipe) and role_equipe in ROLES_EQUIPE
    await _verifier_organisation_active(session, org_id, admin_plateforme=admin_plateforme)
    if admin_plateforme:
        role = role_equipe or claims.get("role") or "read_only"
    elif org_id:
        # Rôle réel de l'organisation à *cette* requête, jamais celui figé dans le jeton à
        # la connexion (`claims["role"]`) : sinon un changement de rôle via
        # `PATCH /v1/membres/{id}` ne prend effet qu'à l'expiration/rafraîchissement du
        # jeton déjà émis (jusqu'à 15 min), ce qui vide de son sens toute rétrogradation
        # de sécurité (compte compromis, offboarding). `roles` vient d'une lecture Membership
        # fraîche faite plus haut pour *chaque* requête authentifiée (déjà nécessaire pour
        # `roles_par_org`) : pas de requête supplémentaire, donc pas de coût additionnel.
        # Absent de `roles` (membre retiré entre-temps) : plus aucun accès, même en lecture. Le
        # rafraîchissement ouvre alors une session sur une autre de ses organisations.
        if org_id not in roles:
            raise erreurs.non_authentifie("Vous n'appartenez plus à cette organisation.")
        role = roles[org_id]
    else:
        role = claims.get("role") or "read_only"
    return Principal(
        utilisateur_id=u.id,
        email=u.email,
        nom=u.nom,
        org_id=org_id,
        role=role,
        session_id=sid,
        emprunt=bool(claims.get("emprunt")),
        equipe=bool(equipe),
        role_equipe=role_equipe,
        roles_par_org=roles,
    )


async def _principal_depuis_cle(session: AsyncSession, cle: str, ip: str | None) -> Principal:
    ligne = (
        await session.execute(
            select(CleApi).where(
                CleApi.secret_hash == hacher_jeton(cle), CleApi.revoquee_le.is_(None)
            )
        )
    ).scalar_one_or_none()
    if ligne is None or (ligne.expire_le and ligne.expire_le < maintenant()):
        raise erreurs.non_authentifie("Clé d'API inconnue, révoquée ou expirée.")
    if ligne.ips_autorisees and not cle_api_ip_autorisee(ip, ligne.ips_autorisees):
        # `ipsAutorisees` est affiché et modifiable via `/securite/cles-api` comme une
        # restriction réelle : sans ce contrôle, une clé déclarée restreinte à une liste
        # d'IP continuait de fonctionner depuis n'importe où.
        raise erreurs.interdit(
            "Cette clé d'API n'est pas autorisée depuis cette adresse IP.",
            code="ip_non_autorisee",
        )
    await _verifier_organisation_active(session, ligne.org_id, admin_plateforme=False)
    ligne.derniere_utilisation_le = maintenant()
    ligne.utilisations = (ligne.utilisations or 0) + 1
    if ligne.org_id is None:
        # Jeton plateforme (super admin) : pas d'organisation, l'équipe Synelia est reconnue
        # par `est_admin_plateforme` — mêmes droits que le rôle qui l'a émis, bornés par la
        # `portee` du jeton (respectée par `exige` comme par `exige_admin`).
        return Principal(
            utilisateur_id=None,
            email=f"cle:{ligne.prefixe}",
            nom=ligne.nom,
            org_id=None,
            role=ligne.role_emetteur,
            cle_api_id=ligne.id,
            portee=list(ligne.portee or []),
            equipe=True,
            role_equipe=ligne.role_emetteur,
        )
    return Principal(
        utilisateur_id=None,
        email=f"cle:{ligne.prefixe}",
        nom=ligne.nom,
        org_id=ligne.org_id,
        role=ligne.role_emetteur,
        cle_api_id=ligne.id,
        portee=list(ligne.portee or []),
    )


async def _verifier_restriction_ip(
    session: AsyncSession, request: Request, principal: Principal
) -> None:
    """`restrictionIp` réelle : coupe l'accès si l'IP de la requête n'est dans aucune plage
    autorisée couvrant la portée (portail/API) de ce principal."""
    politiques = await _politiques_org(session, principal.org_id)
    restriction = politiques.get("restrictionIp", {})
    if not restriction.get("actif"):
        return
    if restriction.get("appliqueAuxAdmins") is False and principal.est_admin_plateforme:
        return
    portee_requise = "api" if principal.cle_api_id else "portail"
    ip = request.client.host if request.client else None
    if not ip_autorisee(ip, restriction.get("plages", []), portee_requise):
        raise erreurs.interdit(
            "Adresse IP non autorisée par la politique de sécurité de l'organisation.",
            code="ip_non_autorisee",
        )


# Ce que l'équipe Synelia fait depuis son propre espace, quelle que soit l'organisation active :
# administration, organisations, son compte, suivi des travaux, pièces jointes des tickets.
_SANS_ACCES_TEMPORAIRE = re.compile(
    r"/(?:(?:admin|organisations|auth|moi|support/pieces)(?:/.*)?"
    r"|travaux/[^/]+(?:/relance|/annulation)?|audit/integrite)/?"
)
LECTURES = {"GET", "HEAD", "OPTIONS"}


async def exiger_acces_temporaire(
    session: AsyncSession, principal: Principal, org_id: str | None, *, ecriture: bool = False
) -> None:
    """L'équipe Synelia n'entre chez un client dont elle n'est pas membre que par un accès
    temporaire ouvert (`POST /organisations/{id}/emprunt-identite`) : une session d'emprunt en
    cours, en lecture seule sauf demande contraire. Un jeton plateforme suit son auteur."""
    if (
        not reglages().acces_temporaire_requis
        or not principal.est_admin_plateforme
        or not org_id
        or org_id in principal.roles_par_org
    ):
        return
    async with rls.sans_org(session):
        auteur = principal.utilisateur_id
        if principal.cle_api_id:
            cle = await session.get(CleApi, principal.cle_api_id)
            auteur = cle.cree_par if cle else None
            membre = select(Membership.id).where(
                Membership.utilisateur_id == auteur, Membership.org_id == org_id
            )
            if (await session.execute(membre.limit(1))).first():
                return
        ouverts = (
            await session.execute(
                select(SessionAuth.role).where(
                    SessionAuth.utilisateur_id == auteur,
                    SessionAuth.org_id == org_id,
                    SessionAuth.emprunt.is_(True),
                    SessionAuth.revoquee_le.is_(None),
                    SessionAuth.expire_le > maintenant(),
                )
            )
        ).scalars()
        roles = set(ouverts)
    if not roles:
        raise erreurs.interdit(
            "Ouvrez un accès temporaire à cette organisation pour consulter ses données.",
            code="acces_temporaire_requis",
        )
    if ecriture and roles == {"read_only"}:
        raise erreurs.interdit(
            "Votre accès temporaire est en lecture seule : ouvrez-en un pour intervenir.",
            code="acces_temporaire_lecture",
        )


async def exiger_membre(ctx: Contexte, action: str) -> None:
    """Ce qui survivrait à un accès temporaire revient aux membres de l'organisation."""
    p = ctx.principal
    if (
        ctx.reglages.acces_temporaire_requis
        and p is not None
        and p.est_admin_plateforme
        and p.org_id not in p.roles_par_org
    ):
        raise erreurs.interdit(
            f"{action} revient à un membre de l'organisation : un accès temporaire se termine, "
            "il ne laisse pas d'accès permanent.",
            code="reserve_aux_membres",
        )


# Une taille négative passerait sous le quota et se déduirait de la facture.
_QUANTITES = {
    *("cpu", "vcpu", "ramMo", "ramGo", "diskGo", "tailleGo", "stockageGo", "stockageTo"),
    *("quotaGo", "quotaMo", "quantite", "replicas", "sieges", "siegesSouscrits", "boites"),
}


def _quantites_invalides(corps: Any, chemin: str = "") -> dict[str, str]:
    if isinstance(corps, list):
        paires = [(str(i), v) for i, v in enumerate(corps)]
    elif isinstance(corps, dict):
        paires = list(corps.items())
    else:
        return {}
    fautes: dict[str, str] = {}
    for cle, v in paires:
        ici = f"{chemin}.{cle}" if chemin else cle
        # `not 0 <= v` écarte aussi NaN, que JSON laisse passer.
        if cle in _QUANTITES and isinstance(v, int | float) and not 0 <= v <= 10**9:
            fautes[ici] = "Doit être positif."
        fautes |= _quantites_invalides(v, ici)
    return fautes


async def _exiger_quantites(request: Request) -> None:
    if request.method in LECTURES or "json" not in request.headers.get("content-type", ""):
        return
    try:
        fautes = _quantites_invalides(json.loads(await request.body() or b"null"))
    except (ValueError, RecursionError):  # corps illisible : la route qui l'attend le dira
        return
    if fautes:
        raise erreurs.validation("Quantité invalide.", fautes)


async def contexte(
    request: Request,
    session: SessionRequete,
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias="X-Api-Key")] = None,
    x_organisation_id: Annotated[str | None, Header(alias="X-Organisation-Id")] = None,
    accept_language: Annotated[str | None, Header(alias="Accept-Language")] = None,
) -> Contexte:
    limitation.verifier(request)
    if authorization and authorization.lower().startswith("bearer "):
        principal = await _principal_depuis_jeton(session, authorization[7:].strip())
    elif x_api_key:
        ip = request.client.host if request.client else None
        principal = await _principal_depuis_cle(session, x_api_key, ip)
    else:
        raise erreurs.non_authentifie()

    if x_organisation_id and x_organisation_id != principal.org_id:
        if principal.est_admin_plateforme:
            principal.org_id = x_organisation_id
            principal.role = principal.role_equipe or principal.role
        elif x_organisation_id in principal.roles_par_org:
            await _verifier_organisation_active(session, x_organisation_id, admin_plateforme=False)
            await verifier_mfa_organisation(session, principal, x_organisation_id)
            principal.org_id = x_organisation_id
            principal.role = principal.roles_par_org[x_organisation_id]
        else:
            raise erreurs.interdit(
                "Vous n'appartenez pas à cette organisation.", code="organisation_interdite"
            )

    chemin = request.scope["path"].removeprefix(reglages().prefixe_api)
    if not _SANS_ACCES_TEMPORAIRE.fullmatch(chemin):
        await exiger_acces_temporaire(
            session, principal, principal.org_id, ecriture=request.method not in LECTURES
        )

    rls.org_id_transaction.set(principal.org_id)
    org_id_courant.set(principal.org_id)
    utilisateur_id_courant.set(principal.utilisateur_id)
    # La résolution du principal ci-dessus (`_principal_depuis_jeton`/`_principal_depuis_cle`)
    # a déjà exécuté des requêtes (lecture de `sessions_auth`/`utilisateurs`/`memberships`/
    # `cles_api`) avant que `org_id` soit connu — la transaction Postgres est donc déjà ouverte,
    # avec `app.org_id` posé à `''` par l'écouteur `begin` (RLS no-op le temps de cette
    # résolution, nécessaire : on ne sait pas encore à quelle organisation restreindre). Poser
    # `org_id_transaction.set(...)` seul ne suffit plus à corriger `app.org_id` sur cette
    # transaction déjà commencée (l'écouteur ne se redéclenche pas) : `rls.poser()` l'applique
    # directement, pour que toutes les requêtes métier qui suivent dans cette même transaction
    # soient bien filtrées par la RLS Postgres, pas seulement par les filtres applicatifs.
    await rls.poser(session, principal.org_id)
    if principal.org_id:
        await _verifier_restriction_ip(session, request, principal)
    await _exiger_quantites(request)
    request.state.principal = principal
    return Contexte(
        request=request,
        session=session,
        reglages=reglages(),
        correlation_id=getattr(request.state, "correlation_id", "-"),
        principal=principal,
        langue=(accept_language or "fr")[:2],
    )


Ctx = Annotated[Contexte, Depends(contexte)]
CtxPublic = Annotated[Contexte, Depends(contexte_public)]
CtxMachine = Annotated[Contexte, Depends(contexte_machine)]
