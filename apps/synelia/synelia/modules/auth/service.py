"""Sessions : connexion, MFA, rafraîchissement rotatif, emprunt d'identité."""

from __future__ import annotations

from datetime import timedelta
from functools import cache
from typing import Any

from sqlalchemy import select, update
from synelia_contract import rbac
from synelia_db import rls
from synelia_db.modeles import Membership, Organisation, SessionAuth, Utilisateur
from synelia_kernel import erreurs
from synelia_kernel.chiffrement import chiffrer
from synelia_kernel.config import reglages
from synelia_kernel.dates import dans, depuis_iso, maintenant
from synelia_kernel.ids import jeton_opaque, nouvel_id

from synelia.audit import journaliser
from synelia.securite import (
    emettre_acces,
    hacher_jeton,
    hacher_mot_de_passe,
    nouveau_secret_totp,
    politiques_securite,
    role_effectif_equipe,
    roles_par_org,
    uri_totp,
    verifier_mot_de_passe,
)

DEFI_MFA_DUREE_S = 300
MFA_ECHECS_MAX = 5
MFA_ECHECS_FENETRE_S = 900
# Mots de passe refusés, par compte et par fenêtre : tant par adresse, et tant pour l'ensemble des
# adresses qui n'ont jamais ouvert de session sur ce compte.
MDP_ECHECS_PAR_ADRESSE = 10
MDP_ECHECS_INCONNUES = 30
MDP_ECHECS_FENETRE_S = 900
# Une réponse de `/auth/rafraichir` peut se perdre en route : le client rejoue alors le jeton
# qu'il a encore. Pendant ce délai c'est une reprise, au-delà c'est une réutilisation.
GRACE_RAFRAICHISSEMENT_S = 30
MOT_DE_PASSE_MIN = 8


def utilisateur_contrat(u: Utilisateur) -> dict[str, Any]:
    return {
        "id": u.id,
        "email": u.email,
        "nom": u.nom,
        "mfaEnabled": bool(u.mfa_active),
        "idpSource": u.idp_source,
        "lastLoginAt": u.dernier_login_le,
        "orgId": u.org_active_id,
        "fonction": u.fonction,
        # Inscrit sans avoir encore saisi le code reçu : pour le contrat, un compte à activer.
        "statut": "invite" if u.statut == "verification_requise" else u.statut,
    }


async def appartenances(session, u: Utilisateur) -> list[dict[str, Any]]:
    """Liste **toutes** les organisations de l'utilisateur (une appartenance limitée à une
    ressource y donne la lecture seule), pas seulement celle active dans la
    session courante — cf. `rls.sans_org` : sans lever temporairement la RLS de `memberships`
    ici, un utilisateur multi-organisation ne verrait jamais ses autres organisations dans le
    sélecteur (`/select-organisation`, la bascule de la barre supérieure)."""
    async with rls.sans_org(session):
        lignes = (
            await session.execute(
                select(Membership, Organisation)
                .join(Organisation, Organisation.id == Membership.org_id)
                .where(Membership.utilisateur_id == u.id)
                .order_by(Membership.cree_le)
            )
        ).all()
    roles = roles_par_org([m for m, _ in lignes])
    return [
        {
            "orgId": o.id,
            "nom": o.nom,
            "secteur": o.secteur,
            "role": roles[o.id],
            "logoUrl": o.logo_url,
            "defaut": o.id == u.org_active_id,
        }
        for o in {o.id: o for _, o in lignes}.values()
    ]


def est_equipe(u: Utilisateur) -> bool:
    return role_effectif_equipe(u.equipe) in rbac.ROLES_EQUIPE


def choisir_organisation(
    apps: list[dict[str, Any]], u: Utilisateur, demandee: str | None = None
) -> str | None:
    """L'organisation de la session : la demandée, l'active, puis la première. Un membre
    retiré n'y revient pas par son ancienne organisation active ; l'équipe les ouvre toutes."""
    connues = {a["orgId"] for a in apps}
    for org in (demandee, u.org_active_id):
        if org and (org in connues or est_equipe(u)):
            return org
    return apps[0]["orgId"] if apps else None


async def revoquer_sessions(session, *filtres) -> None:
    """Révoque les sessions encore ouvertes qui répondent aux filtres, dans toutes les
    organisations (la RLS de `sessions_auth` cacherait les autres que l'active)."""
    async with rls.sans_org(session):
        await session.execute(
            update(SessionAuth)
            .where(SessionAuth.revoquee_le.is_(None), *filtres)
            .values(revoquee_le=maintenant())
            .execution_options(synchronize_session="fetch")
        )


async def appliquer_session_unique(session, s: SessionAuth) -> None:
    """Une seule session par utilisateur et par organisation quand la politique l'exige. À
    l'ouverture, ou après le second facteur s'il est demandé. La famille est épargnée : ce
    sont les rotations de la même session."""
    if not s.org_id:
        return
    o = await session.get(Organisation, s.org_id)
    politiques = politiques_securite(o.politiques if o else None).get("session", {})
    if politiques.get("sessionUniqueParUtilisateur"):
        await revoquer_sessions(
            session,
            SessionAuth.utilisateur_id == s.utilisateur_id,
            SessionAuth.org_id == s.org_id,
            SessionAuth.famille != s.famille,
            # Un accès temporaire n'est pas une connexion : il se ferme à son heure.
            SessionAuth.emprunt.is_(False),
        )


def role_dans(apps: list[dict[str, Any]], org_id: str | None, u: Utilisateur) -> str:
    for a in apps:
        if a["orgId"] == org_id:
            return a["role"]
    if u.equipe and u.equipe.get("role") in rbac.ROLES_EQUIPE:
        return u.equipe["role"]
    return "read_only"


async def ouvrir_session(
    session,
    u: Utilisateur,
    *,
    ip: str | None,
    user_agent: str | None,
    org_id: str | None = None,
    mfa_validee: bool = True,
    emprunt: bool = False,
    duree_s: int | None = None,
    famille: str | None = None,
    role: str | None = None,
) -> dict[str, Any]:
    """Crée la ligne de session et renvoie la `Session` du contrat (ou le défi MFA)."""
    r = reglages()
    apps = await appartenances(session, u)
    org = choisir_organisation(apps, u, org_id)
    role = role or role_dans(apps, org, u)
    politiques_session: dict[str, Any] = {}
    if org:
        o = await session.get(Organisation, org)
        if o:
            politiques_session = politiques_securite(o.politiques).get("session", {})
    duree_effective = duree_s
    if duree_effective is None and politiques_session.get("dureeMaxMin"):
        duree_effective = politiques_session["dureeMaxMin"] * 60
    brut = jeton_opaque()
    s = SessionAuth(
        id=nouvel_id(),
        utilisateur_id=u.id,
        org_id=org,
        role=role,
        famille=famille or nouvel_id(),
        rafraichissement_hash=hacher_jeton(brut),
        ip=ip,
        user_agent=(user_agent or "")[:400],
        expire_le=dans(duree_effective or r.rafraichissement_duree_s),
        derniere_activite_le=maintenant(),
        emprunt=emprunt,
        mfa_validee=mfa_validee,
        mfa_defi=None if mfa_validee else nouvel_id(),
    )
    # Changer d'organisation ouvre la session de la nouvelle depuis une transaction scellée sur
    # l'ancienne : la RLS refuserait la ligne.
    async with rls.sans_org(session):
        session.add(s)
        await session.flush()
    u.dernier_login_le = maintenant()
    if org and choisir_organisation(apps, u) != u.org_active_id:
        u.org_active_id = org
    await session.flush()
    if mfa_validee:
        await appliquer_session_unique(session, s)
    if not mfa_validee:
        rep = {
            "expiresIn": DEFI_MFA_DUREE_S,
            "mfaRequis": True,
            "defiMfa": s.mfa_defi,
            "utilisateur": utilisateur_contrat(u),
        }
        # L'organisation impose un second facteur que le compte n'a pas encore : sans de quoi
        # le créer ici, son membre ne pourrait plus jamais entrer.
        if not u.mfa_active:
            rep["enrolementMfa"] = preparer_mfa(u)
        return rep
    acces = emettre_acces(
        {"sub": u.id, "org": org, "role": role, "sid": s.id, "emprunt": emprunt}, duree_s
    )
    return {
        "accessToken": acces,
        "refreshToken": brut,
        "expiresIn": duree_s or r.acces_duree_s,
        "utilisateur": utilisateur_contrat(u),
        "organisations": apps,
        "organisationActive": org,
        "roleActif": role,
        "mfaRequis": False,
    }


async def valider_defi(session, defi: str) -> SessionAuth | None:
    s = (
        await session.execute(
            select(SessionAuth).where(
                SessionAuth.mfa_defi == defi,
                SessionAuth.mfa_validee.is_(False),
                SessionAuth.revoquee_le.is_(None),
                SessionAuth.expire_le > maintenant(),
                SessionAuth.cree_le > maintenant() - timedelta(seconds=DEFI_MFA_DUREE_S),
            )
        )
    ).scalar_one_or_none()
    return s


def mfa_echecs(u: Utilisateur) -> dict[str, Any]:
    """Codes refusés dans la fenêtre en cours : `{nombre, depuis}`. Compté par compte et non
    par défi, puisqu'un nouveau défi s'obtient à chaque connexion."""
    e = (u.preferences or {}).get("mfa_echecs")
    if e and depuis_iso(e["depuis"]) > maintenant() - timedelta(seconds=MFA_ECHECS_FENETRE_S):
        return e
    return {"nombre": 0, "depuis": maintenant().isoformat()}


# Essais sur des adresses de courriel sans compte : comptés pareil, pour que la réponse ne dise
# pas quels comptes existent. En mémoire et borné, puisque n'importe qui peut en inventer.
_echecs_sans_compte: dict[str, dict[str, Any]] = {}


def _echecs_mdp(e: dict[str, Any] | None) -> dict[str, Any]:
    if e and depuis_iso(e["depuis"]) > maintenant() - timedelta(seconds=MDP_ECHECS_FENETRE_S):
        return e
    return {"depuis": maintenant().isoformat(), "adresses": {}, "inconnues": 0}


async def verifier_mdp_limite(ctx, u: Utilisateur | None, email: str, mot_de_passe: str) -> bool:
    """Compare le mot de passe en comptant les refus par compte. Un tiers qui les accumule ne
    ferme la porte qu'aux adresses nouvelles : celles d'où une session a déjà été ouverte gardent
    leur propre compte d'essais. Un mot de passe réinitialisé par courriel remet tout à zéro."""
    ip = ctx.ip or "?"
    connue = False
    if u is None:
        brut = _echecs_sans_compte.get(email)
    else:
        # Verrou : des essais simultanés se comptent un par un.
        await ctx.session.refresh(u, with_for_update=True)
        brut = (u.preferences or {}).get("mdp_echecs")
        q = select(SessionAuth.id).where(
            SessionAuth.utilisateur_id == u.id,
            SessionAuth.ip == ip,
            SessionAuth.mfa_validee.is_(True),
            SessionAuth.emprunt.is_(False),
        )
        async with rls.sans_org(ctx.session):
            connue = (await ctx.session.execute(q.limit(1))).first() is not None
    echecs = _echecs_mdp(brut)
    ici = echecs["adresses"].get(ip, 0)
    if ici >= MDP_ECHECS_PAR_ADRESSE or (
        not connue and echecs["inconnues"] >= MDP_ECHECS_INCONNUES
    ):
        raise erreurs.AppError(
            "connexion_limitee",
            429,
            "Trop d'essais refusés : réessayez dans quelques minutes, ou choisissez un nouveau mot "
            "de passe avec « Mot de passe oublié ».",
        )
    if u is not None and verifier_mot_de_passe(mot_de_passe, u.mot_de_passe_hash):
        if ici:
            restants = {k: v for k, v in echecs["adresses"].items() if k != ip}
            u.preferences = {**u.preferences, "mdp_echecs": {**echecs, "adresses": restants}}
        return True
    if u is None or not u.mot_de_passe_hash:
        verifier_mot_de_passe(mot_de_passe, _hachage_leurre())  # même durée de réponse
    echecs = {
        **echecs,
        "adresses": {**echecs["adresses"], ip: ici + 1},
        "inconnues": echecs["inconnues"] + (0 if connue else 1),
    }
    if u is None:
        _echecs_sans_compte.pop(email, None)
        _echecs_sans_compte[email] = echecs
        if len(_echecs_sans_compte) > 10_000:
            _echecs_sans_compte.pop(next(iter(_echecs_sans_compte)))
    else:
        u.preferences = {**(u.preferences or {}), "mdp_echecs": echecs}
        await ctx.session.commit()  # l'exception que lève l'appelant annulerait le compteur
    return False


@cache
def _hachage_leurre() -> str:
    return hacher_mot_de_passe(jeton_opaque())


def preparer_mfa(u: Utilisateur) -> dict[str, Any]:
    """Secret et codes de secours neufs, en attente dans `preferences` : rien ne change pour le
    compte avant un premier code valide (`/moi/mfa/confirmation` ou `/auth/mfa`)."""
    secret = nouveau_secret_totp()
    codes = [jeton_opaque(6)[:10] for _ in range(8)]
    u.preferences = {
        **(u.preferences or {}),
        "mfa_en_attente": {
            "secret_chiffre": chiffrer(secret),
            "codes_secours_hash": [hacher_mot_de_passe(c) for c in codes],
        },
    }
    return {"secret": secret, "urlOtpauth": uri_totp(secret, u.email), "codesSecours": codes}


def sans_mfa(u: Utilisateur) -> dict[str, Any]:
    return {
        k: v
        for k, v in (u.preferences or {}).items()
        if k not in ("mfa_en_attente", "codes_secours_hash")
    }


async def activer_mfa(ctx, u: Utilisateur) -> None:
    """Le second facteur en attente devient celui du compte."""
    attente = (u.preferences or {})["mfa_en_attente"]
    u.mfa_secret_chiffre = attente["secret_chiffre"]
    u.mfa_active = True
    u.preferences = {**sans_mfa(u), "codes_secours_hash": attente["codes_secours_hash"]}
    await journaliser(
        ctx,
        action="compte.mfa_activee",
        acteur=(u.id, u.email),
        cible_type="utilisateur",
        cible_id=u.id,
    )


async def mfa_exigee(session, u: Utilisateur, org_id: str | None) -> bool:
    if u.mfa_active:
        return True
    if org_id:
        o = await session.get(Organisation, org_id)
        if o and (o.politiques or {}).get("mfa", {}).get("obligatoire"):
            return True
    return False
