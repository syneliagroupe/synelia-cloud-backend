from __future__ import annotations

import secrets as _secrets
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Body, status
from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_contract import rbac
from synelia_db.modeles import (
    Invitation,
    Membership,
    Organisation,
    SessionAuth,
    Utilisateur,
    VerificationEmail,
)
from synelia_kernel import agentmail, courriel, erreurs
from synelia_kernel.chiffrement import dechiffrer
from synelia_kernel.dates import dans, maintenant
from synelia_kernel.ids import jeton_opaque

from synelia.audit import journaliser
from synelia.deps import CtxPublic
from synelia.deps.contexte import Contexte, Ctx
from synelia.modules.auth import service
from synelia.securite import (
    emettre_acces,
    hacher_jeton,
    hacher_mot_de_passe,
    ip_autorisee,
    politiques_securite,
    role_effectif_equipe,
    verifier_mot_de_passe,
    verifier_totp,
)

router = APIRouter(prefix="/auth", tags=["Authentification"])


async def _utilisateur_par_email(ctx: Contexte, email: str) -> Utilisateur | None:
    return (
        await ctx.session.execute(select(Utilisateur).where(Utilisateur.email == email.lower()))
    ).scalar_one_or_none()


@router.post("/connexion", response_model=m.Session, response_model_exclude_none=True)
async def se_connecter(ctx: CtxPublic, corps: m.DemandeConnexion) -> Any:
    email = str(corps.email).lower()
    u = await _utilisateur_par_email(ctx, email)
    if (
        not await service.verifier_mdp_limite(ctx, u, email, corps.motDePasse.get_secret_value())
        or u is None
    ):
        raise erreurs.non_authentifie("Identifiants incorrects.")
    if u.statut == "suspendu":
        raise erreurs.interdit("Compte suspendu.", code="compte_suspendu")
    if u.statut == "verification_requise":
        raise erreurs.interdit(
            "Email non vérifié : saisissez le code reçu par email pour activer le compte.",
            code="email_non_verifie",
        )
    org = service.choisir_organisation(await service.appartenances(ctx.session, u), u)
    if org:
        o = await ctx.session.get(Organisation, org)
        # Une organisation suspendue coupe l'accès de ses membres — l'équipe Synelia garde
        # le sien pour pouvoir la consulter/la réactiver (jamais bloquée par sa propre action).
        if (
            o is not None
            and o.statut == "suspendue"
            and role_effectif_equipe(u.equipe or {}) not in rbac.ROLES_EQUIPE
        ):
            await journaliser(
                ctx,
                action="auth.connexion_refusee_organisation_suspendue",
                acteur=(u.id, u.email),
                cible_type="utilisateur",
                cible_id=u.id,
                cible=u.email,
                org_id=org,
                resultat="refus",
            )
            await ctx.session.commit()  # l'exception annulerait la trace du refus
            raise erreurs.interdit(
                "Organisation suspendue : connexion impossible.", code="organisation_suspendue"
            )
        restriction = politiques_securite(o.politiques if o else None).get("restrictionIp", {})
        if restriction.get("actif") and not ip_autorisee(
            ctx.ip, restriction.get("plages", []), "portail"
        ):
            await journaliser(
                ctx,
                action="auth.connexion_refusee_ip",
                acteur=(u.id, u.email),
                cible_type="utilisateur",
                cible_id=u.id,
                cible=u.email,
                org_id=org,
                resultat="refus",
                details={"ip": ctx.ip},
            )
            await ctx.session.commit()
            raise erreurs.interdit(
                "Connexion refusée : adresse IP non autorisée.", code="ip_non_autorisee"
            )
    mfa = await service.mfa_exigee(ctx.session, u, org)
    rep = await service.ouvrir_session(
        ctx.session,
        u,
        ip=ctx.ip,
        user_agent=ctx.entete("user-agent"),
        org_id=org,
        mfa_validee=not mfa,
    )
    await journaliser(
        ctx,
        action="auth.connexion",
        acteur=(u.id, u.email),
        cible_type="utilisateur",
        cible_id=u.id,
        cible=u.email,
        org_id=org,
        details={"mfaRequis": mfa},
    )
    return rep


@router.post("/mfa", response_model=m.Session, response_model_exclude_none=True)
async def valider_mfa(ctx: CtxPublic, corps: m.AuthMfaPostRequest) -> Any:
    s = await service.valider_defi(ctx.session, corps.defiMfa)
    if s is None:
        raise erreurs.non_authentifie("Défi MFA inconnu ou expiré.")
    # Verrou : des essais simultanés se comptent un par un.
    u = await ctx.session.get(Utilisateur, s.utilisateur_id, with_for_update=True)
    if u is None or u.statut == "suspendu":
        raise erreurs.interdit("Compte suspendu.", code="compte_suspendu")
    echecs = service.mfa_echecs(u)
    if echecs["nombre"] >= service.MFA_ECHECS_MAX:
        raise erreurs.interdit(
            "Trop de codes refusés : réessayez dans quelques minutes.", code="mfa_bloque"
        )
    # Second facteur imposé et pas encore créé : le premier code valide l'active.
    attente = None if u.mfa_active else (u.preferences or {}).get("mfa_en_attente")
    chiffre = attente["secret_chiffre"] if attente else u.mfa_secret_chiffre
    secret = dechiffrer(chiffre) if chiffre else None
    totp_valide = secret is not None and verifier_totp(secret, corps.code)
    code_secours_utilise = None
    if not totp_valide:
        # `POST /moi/mfa` génère et présente huit codes de secours à usage unique
        # (hachés dans `preferences.codes_secours_hash`), mais jusqu'ici rien ne les
        # vérifiait jamais ici : un compte qui perd l'accès à son application TOTP
        # n'avait donc aucun moyen réel de se reconnecter malgré la promesse de l'UI
        # (« codes de secours, utilisables une fois chacun »). Chaque code haché est
        # comparé, puis retiré de la liste (nouveau dict réassigné, pas de mutation
        # en place, pour que SQLAlchemy détecte le changement sur la colonne JSON).
        hachages = (u.preferences or {}).get("codes_secours_hash") or []
        for hachage in hachages:
            if verifier_mot_de_passe(corps.code, hachage):
                code_secours_utilise = hachage
                break
    if not totp_valide and code_secours_utilise is None:
        u.preferences = {
            **(u.preferences or {}),
            "mfa_echecs": {**echecs, "nombre": echecs["nombre"] + 1},
        }
        await ctx.session.commit()  # l'exception annulerait le compteur
        raise erreurs.validation(
            "Code invalide.", {"code": "Le code à six chiffres ne correspond pas."}
        )
    if code_secours_utilise is not None:
        restants = [h for h in u.preferences["codes_secours_hash"] if h != code_secours_utilise]
        u.preferences = {**u.preferences, "codes_secours_hash": restants}
    if attente and totp_valide:
        await service.activer_mfa(ctx, u)
    if "mfa_echecs" in (u.preferences or {}):
        u.preferences = {k: v for k, v in u.preferences.items() if k != "mfa_echecs"}
    s.mfa_validee = True
    s.mfa_defi = None
    # Le jeton émis à l'ouverture n'a jamais été rendu au client : on le remplace.
    brut = jeton_opaque()
    s.rafraichissement_hash = hacher_jeton(brut)
    await ctx.session.flush()
    await service.appliquer_session_unique(ctx.session, s)
    acces = emettre_acces({"sub": u.id, "org": s.org_id, "role": s.role, "sid": s.id})
    await journaliser(
        ctx,
        action="auth.mfa_validee",
        cible_type="utilisateur",
        cible_id=u.id,
        cible=u.email,
        org_id=s.org_id,
        details={"codeSecoursUtilise": code_secours_utilise is not None},
    )
    return {
        "accessToken": acces,
        "refreshToken": brut,
        "expiresIn": ctx.reglages.acces_duree_s,
        "utilisateur": service.utilisateur_contrat(u),
        "organisations": await service.appartenances(ctx.session, u),
        "organisationActive": s.org_id,
        "roleActif": s.role,
        "mfaRequis": False,
    }


@router.post("/rafraichir", response_model=m.Session, response_model_exclude_none=True)
async def rafraichir_session(ctx: CtxPublic, corps: m.AuthRafraichirPostRequest) -> Any:
    s = (
        await ctx.session.execute(
            select(SessionAuth)
            .where(SessionAuth.rafraichissement_hash == hacher_jeton(corps.refreshToken))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if s is None or not s.mfa_validee:
        raise erreurs.non_authentifie("Jeton de rafraîchissement inconnu ou expiré.")
    if s.revoquee_le is not None and not await _reprise_permise(ctx, s):
        # réutilisation d'un jeton déjà tourné : on révoque toute la famille
        await service.revoquer_sessions(ctx.session, SessionAuth.famille == s.famille)
        await journaliser(
            ctx,
            action="auth.rafraichissement_reutilisation",
            cible_type="utilisateur",
            cible_id=s.utilisateur_id,
            org_id=s.org_id,
            resultat="alerte",
            details={"famille": s.famille},
        )
        await ctx.session.commit()  # l'exception annulerait la révocation
        raise erreurs.non_authentifie("Réutilisation détectée : sessions révoquées.")
    if s.expire_le < maintenant():
        raise erreurs.non_authentifie("Jeton de rafraîchissement inconnu ou expiré.")
    u = await ctx.session.get(Utilisateur, s.utilisateur_id)
    if u is None or u.statut == "suspendu":
        raise erreurs.non_authentifie("Compte inconnu ou suspendu.")
    # Un emprunt d'identité garde sa fin d'origine : le rafraîchir ne le prolonge pas.
    reste = int((s.expire_le - maintenant()).total_seconds()) if s.emprunt else None
    if s.revoquee_le is None:
        s.revoquee_le = maintenant()
        # Marque la rotation (voir `_reprise_permise`) et ferme le délai de reprise.
        s.expire_le = min(s.expire_le, s.revoquee_le + _GRACE)
    rep = await service.ouvrir_session(
        ctx.session,
        u,
        ip=ctx.ip,
        user_agent=ctx.entete("user-agent"),
        org_id=s.org_id,
        famille=s.famille,
        emprunt=s.emprunt,
        role=s.role if s.emprunt else None,
        duree_s=reste,
    )
    await journaliser(
        ctx,
        action="auth.rafraichissement",
        acteur=(u.id, u.email),
        cible_type="utilisateur",
        cible_id=u.id,
        cible=u.email,
        org_id=s.org_id,
    )
    return rep


_GRACE = timedelta(seconds=service.GRACE_RAFRAICHISSEMENT_S)


async def _reprise_permise(ctx: Contexte, s: SessionAuth) -> bool:
    """Le jeton vient d'être tourné et la session qui l'a remplacé vit encore : le client n'a
    pas reçu la réponse. Une session fermée (déconnexion, révocation) n'y a pas droit."""
    if s.revoquee_le is None or s.expire_le - s.revoquee_le > _GRACE or s.expire_le < maintenant():
        return False
    vivante = await ctx.session.execute(
        select(SessionAuth.id)
        .where(SessionAuth.famille == s.famille, SessionAuth.revoquee_le.is_(None))
        .limit(1)
    )
    return vivante.scalar_one_or_none() is not None


@router.post("/deconnexion", response_model=m.AuthDeconnexionPostResponse)
async def se_deconnecter(ctx: Ctx) -> Any:
    p = ctx.principal
    assert p is not None
    if p.session_id:
        s = await ctx.session.get(SessionAuth, p.session_id)
        if s:
            await service.revoquer_sessions(ctx.session, SessionAuth.famille == s.famille)
    await journaliser(ctx, action="auth.deconnexion", cible_type="session", cible_id=p.session_id)
    return {"ferme": True}


@router.post(
    "/inscription",
    response_model=m.VerificationEmailEtat,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def s_inscrire(ctx: CtxPublic, corps: m.Inscription) -> Any:
    if not corps.accepteConditions:
        raise erreurs.validation(
            "Les conditions doivent être acceptées.", {"accepteConditions": "requis"}
        )
    if await _utilisateur_par_email(ctx, str(corps.email)):
        raise erreurs.conflit("Un compte existe déjà avec cet email.", code="email_deja_utilise")
    mdp = corps.motDePasse.get_secret_value()
    _verifier_longueur(mdp)
    # Le compte naît non vérifié : aucune session n'est ouverte tant que l'email
    # n'est pas prouvé (POST /auth/verification-email). Les comptes existants
    # (statut `actif`, seed admin, invitations acceptées) ne sont pas concernés.
    u = Utilisateur(
        email=str(corps.email).lower(),
        nom=corps.nom,
        mot_de_passe_hash=hacher_mot_de_passe(mdp),
        idp_source="local",
        statut="verification_requise",
    )
    ctx.session.add(u)
    await ctx.session.flush()
    org_id = None
    if corps.organisation:
        o = corps.organisation
        if (
            await ctx.session.execute(select(Organisation).where(Organisation.nom == o.nom))
        ).scalar_one_or_none():
            raise erreurs.nom_deja_pris(o.nom)
        org = Organisation(
            nom=o.nom,
            pays=o.pays,
            secteur=o.secteur,
            tva=o.tva,
            tenant_plan=o.tenantPlan,
            statut="active",
        )
        ctx.session.add(org)
        await ctx.session.flush()
        ctx.session.add(
            Membership(utilisateur_id=u.id, org_id=org.id, role="org_admin", scope_type="org")
        )
        u.org_active_id = org.id
        org_id = org.id
    etat = await _emettre_code(ctx, u)
    await ctx.session.flush()
    await journaliser(
        ctx,
        action="auth.inscription",
        acteur=(u.id, u.email),
        cible_type="utilisateur",
        cible_id=u.id,
        cible=u.email,
        org_id=org_id,
    )
    return etat


def _verifier_longueur(mdp: str) -> None:
    if len(mdp) < service.MOT_DE_PASSE_MIN:
        raise erreurs.validation(
            "Mot de passe trop court.",
            {"motDePasse": f"{service.MOT_DE_PASSE_MIN} caractères minimum"},
        )


CODE_VERIFICATION_DUREE_S = 900
CODE_VERIFICATION_ESSAIS_MAX = 5
CODE_VERIFICATION_RENVOI_DELAI_S = 60


def _nouveau_code() -> str:
    return f"{_secrets.randbelow(900000) + 100000:06d}"


async def _envoyer_code_verification(ctx: CtxPublic, u: Utilisateur, code: str) -> None:
    """AgentMail en priorité, repli SMTP admin (`courriel`), best-effort dans tous
    les cas : un échec d'envoi ne fait jamais échouer l'inscription (le renvoi
    permet de réessayer), il est seulement journalisé."""
    try:
        await agentmail.envoyer_code(u.email, code)
        return
    except Exception as exc:  # noqa: BLE001 — repli ci-dessous
        await journaliser(
            ctx,
            action="auth.code_envoi_agentmail_echec",
            cible_type="utilisateur",
            cible_id=u.id,
            cible=u.email,
            resultat="echec",
            details={"erreur": str(exc)[:200]},
        )
    try:
        await courriel.envoyer(
            u.email,
            "Synelia Cloud — vérifiez votre email",
            "Vérifiez votre email",
            [f"Votre code de vérification : {code}", "Ce code expire dans 15 minutes."],
        )
    except Exception as exc:  # noqa: BLE001 — best-effort, renvoi possible
        await journaliser(
            ctx,
            action="auth.code_envoi_smtp_echec",
            cible_type="utilisateur",
            cible_id=u.id,
            cible=u.email,
            resultat="echec",
            details={"erreur": str(exc)[:200]},
        )


async def _emettre_code(ctx: CtxPublic, u: Utilisateur) -> dict[str, Any]:
    """Invalide les codes précédents encore actifs, émet un code frais, l'envoie."""
    precedents = (
        await ctx.session.execute(
            select(VerificationEmail).where(
                VerificationEmail.utilisateur_id == u.id,
                VerificationEmail.consommee_le.is_(None),
            )
        )
    ).scalars()
    for p in precedents:
        p.consommee_le = maintenant()
    code = _nouveau_code()
    v = VerificationEmail(
        utilisateur_id=u.id,
        code_hash=hacher_jeton(code),
        expire_le=dans(CODE_VERIFICATION_DUREE_S),
    )
    ctx.session.add(v)
    await _envoyer_code_verification(ctx, u, code)
    return {
        "email": u.email,
        "expire": v.expire_le,
        "essaisRestants": CODE_VERIFICATION_ESSAIS_MAX,
    }


async def _verification_active(ctx: CtxPublic, u: Utilisateur) -> VerificationEmail | None:
    return (
        (
            await ctx.session.execute(
                select(VerificationEmail)
                .where(
                    VerificationEmail.utilisateur_id == u.id,
                    VerificationEmail.consommee_le.is_(None),
                )
                .order_by(VerificationEmail.cree_le.desc())
                .with_for_update()
            )
        )
        .scalars()
        .first()
    )


@router.post(
    "/verification-email",
    response_model=m.Session,
    response_model_exclude_none=True,
)
async def verifier_email(ctx: CtxPublic, corps: m.VerificationEmailConfirmation) -> Any:
    u = await _utilisateur_par_email(ctx, str(corps.email))
    if u is None:
        raise erreurs.non_authentifie("Identifiants incorrects.")
    if u.statut != "verification_requise":
        raise erreurs.conflit("Email déjà vérifié.", code="email_deja_verifie")
    v = await _verification_active(ctx, u)
    if v is None or v.expire_le < maintenant():
        raise erreurs.validation("Code expiré : demandez un nouveau code.", {"code": "code_expire"})
    if v.essais >= CODE_VERIFICATION_ESSAIS_MAX:
        raise erreurs.interdit("Trop de tentatives : demandez un nouveau code.", code="code_bloque")
    if hacher_jeton(corps.code.strip()) != v.code_hash:
        v.essais += 1
        await ctx.session.commit()  # l'exception annulerait le compteur
        raise erreurs.interdit("Code incorrect.", code="code_invalide")
    v.consommee_le = maintenant()
    u.statut = "actif"
    await ctx.session.flush()
    rep = await service.ouvrir_session(
        ctx.session, u, ip=ctx.ip, user_agent=ctx.entete("user-agent"), org_id=u.org_active_id
    )
    await journaliser(
        ctx,
        action="auth.email_verifie",
        acteur=(u.id, u.email),
        cible_type="utilisateur",
        cible_id=u.id,
        cible=u.email,
        org_id=u.org_active_id,
    )
    return rep


@router.post(
    "/verification-email/renvoi",
    response_model=m.VerificationEmailEtat,
    status_code=status.HTTP_202_ACCEPTED,
    response_model_exclude_none=True,
)
async def renvoyer_code_verification(ctx: CtxPublic, corps: m.VerificationEmailDemande) -> Any:
    u = await _utilisateur_par_email(ctx, str(corps.email))
    if u is None:
        raise erreurs.non_authentifie("Identifiants incorrects.")
    if u.statut != "verification_requise":
        raise erreurs.conflit("Email déjà vérifié.", code="email_deja_verifie")
    v = await _verification_active(ctx, u)
    if v is not None:
        delai = (maintenant() - v.cree_le).total_seconds()
        if delai < CODE_VERIFICATION_RENVOI_DELAI_S:
            raise erreurs.interdit(
                f"Patientez {int(CODE_VERIFICATION_RENVOI_DELAI_S - delai)} s avant un renvoi.",
                code="renvoi_trop_tot",
            )
    return await _emettre_code(ctx, u)


def _invitation_contrat(i: Invitation, org_nom: str | None) -> dict[str, Any]:
    statut = i.statut
    if statut == "en_attente" and i.expire_le < maintenant():
        statut = "expiree"
    return {
        "id": i.id,
        "email": i.email,
        "orgId": i.org_id,
        "orgNom": org_nom,
        "role": i.role,
        "scopeType": i.scope_type,
        "scopeId": i.scope_id,
        "invitePar": i.invite_par,
        "expire": i.expire_le,
        "statut": statut,
    }


async def _invitation(ctx: Contexte, jeton: str) -> tuple[Invitation, Organisation | None]:
    i = (
        await ctx.session.execute(
            select(Invitation).where(Invitation.jeton_hash == hacher_jeton(jeton))
        )
    ).scalar_one_or_none()
    if i is None:
        raise erreurs.introuvable("Invitation")
    return i, await ctx.session.get(Organisation, i.org_id)


@router.get("/invitations/{jeton}", response_model=m.Invitation, response_model_exclude_none=True)
async def obtenir_invitation(ctx: CtxPublic, jeton: str) -> Any:
    i, o = await _invitation(ctx, jeton)
    return _invitation_contrat(i, o.nom if o else None)


@router.post("/invitations/{jeton}", response_model=m.Session, response_model_exclude_none=True)
async def accepter_invitation(
    ctx: CtxPublic,
    jeton: str,
    corps: m.AuthInvitationsJetonPostRequest = Body(default=m.AuthInvitationsJetonPostRequest()),
) -> Any:
    i, _ = await _invitation(ctx, jeton)
    if i.statut != "en_attente":
        raise erreurs.conflit("Invitation déjà utilisée ou révoquée.", code="invitation_close")
    if i.expire_le < maintenant():
        raise erreurs.conflit("Invitation expirée.", code="invitation_expiree")
    u = await _utilisateur_par_email(ctx, i.email)
    mdp = corps.motDePasse.get_secret_value() if corps.motDePasse else ""
    if u is not None and u.statut == "suspendu":
        raise erreurs.interdit("Compte suspendu.", code="compte_suspendu")
    if u is not None and u.statut == "actif" and u.mot_de_passe_hash:
        # Le compte sert déjà : le lien fait entrer dans l'organisation, il ne remplace ni le
        # mot de passe ni le second facteur.
        if not mdp or not await service.verifier_mdp_limite(ctx, u, u.email, mdp):
            raise erreurs.validation(
                "Un compte existe déjà pour cette adresse : saisissez son mot de passe.",
                {"motDePasse": "incorrect" if mdp else "requis"},
            )
    else:
        # Compte absent, ou créé sans avoir jamais servi (administrateur désigné à la création
        # de l'organisation, inscription non vérifiée) : le lien reçu par courriel prouve
        # l'adresse, le mot de passe se choisit ici.
        nom = corps.nom or (u.nom if u else None)
        if not nom or not mdp:
            raise erreurs.validation(
                "Nom et mot de passe requis pour créer le compte.",
                {"nom": "requis", "motDePasse": "requis"},
            )
        _verifier_longueur(mdp)
        if u is None:
            u = Utilisateur(email=i.email.lower(), nom=nom)
            ctx.session.add(u)
        u.nom = nom
        u.mot_de_passe_hash = hacher_mot_de_passe(mdp)
        u.statut = "actif"
        await ctx.session.flush()
    deja = await ctx.session.execute(
        select(Membership.id)
        .where(
            Membership.utilisateur_id == u.id,
            Membership.org_id == i.org_id,
            Membership.scope_type == i.scope_type,
            Membership.scope_id == i.scope_id if i.scope_id else Membership.scope_id.is_(None),
        )
        .limit(1)
    )
    # Déjà membre : le rôle en place reste, il se change depuis l'écran des membres.
    if deja.scalar_one_or_none() is None:
        ctx.session.add(
            Membership(
                utilisateur_id=u.id,
                org_id=i.org_id,
                role=i.role,
                scope_type=i.scope_type,
                scope_id=i.scope_id,
            )
        )
    i.statut = "acceptee"
    u.org_active_id = u.org_active_id or i.org_id
    await ctx.session.flush()
    rep = await service.ouvrir_session(
        ctx.session,
        u,
        ip=ctx.ip,
        user_agent=ctx.entete("user-agent"),
        org_id=i.org_id,
        mfa_validee=not await service.mfa_exigee(ctx.session, u, i.org_id),
    )
    await journaliser(
        ctx,
        action="invitation.acceptee",
        cible_type="invitation",
        cible_id=i.id,
        cible=i.email,
        org_id=i.org_id,
    )
    return rep


@router.post(
    "/mot-de-passe/oubli", response_model=m.AccuseReception, response_model_exclude_none=True
)
async def demander_reinitialisation(ctx: CtxPublic, corps: m.AuthMotDePasseOubliPostRequest) -> Any:
    u = await _utilisateur_par_email(ctx, str(corps.email))
    if u is not None:
        brut = jeton_opaque()
        u.reinit_jeton_hash = hacher_jeton(brut)
        u.reinit_expire_le = dans(3600)
        lien = f"{ctx.reglages.url_frontend}/reinitialiser-mot-de-passe?jeton={brut}"
        await courriel.envoyer(
            u.email,
            "Réinitialiser votre mot de passe Synelia Cloud",
            f"Bonjour {u.nom},",
            [
                "Une réinitialisation de mot de passe a été demandée pour votre compte. "
                "Ce lien est valable une heure.",
            ],
            bouton_texte="Réinitialiser mon mot de passe",
            bouton_url=lien,
        )
        await journaliser(
            ctx,
            action="auth.reinitialisation_demandee",
            cible_type="utilisateur",
            cible_id=u.id,
        )
    return {
        "reference": ctx.correlation_id,
        "message": "Si un compte existe, un lien de réinitialisation a été envoyé.",
        "delaiReponseHeures": 1,
    }


@router.post(
    "/mot-de-passe/reinitialiser", response_model=m.Session, response_model_exclude_none=True
)
async def reinitialiser_mot_de_passe(
    ctx: CtxPublic, corps: m.AuthMotDePasseReinitialiserPostRequest
) -> Any:
    u = (
        await ctx.session.execute(
            select(Utilisateur).where(Utilisateur.reinit_jeton_hash == hacher_jeton(corps.jeton))
        )
    ).scalar_one_or_none()
    if u is None or not u.reinit_expire_le or u.reinit_expire_le < maintenant():
        raise erreurs.validation(
            "Jeton de réinitialisation invalide ou expiré.", {"jeton": "invalide"}
        )
    if u.statut == "suspendu":
        raise erreurs.interdit("Compte suspendu.", code="compte_suspendu")
    mdp = corps.motDePasse.get_secret_value()
    _verifier_longueur(mdp)
    u.mot_de_passe_hash = hacher_mot_de_passe(mdp)
    u.reinit_jeton_hash = None
    u.preferences = {k: v for k, v in (u.preferences or {}).items() if k != "mdp_echecs"}
    u.statut = "actif"  # le lien reçu par courriel prouve l'adresse
    await service.revoquer_sessions(ctx.session, SessionAuth.utilisateur_id == u.id)
    org = service.choisir_organisation(await service.appartenances(ctx.session, u), u)
    rep = await service.ouvrir_session(
        ctx.session,
        u,
        ip=ctx.ip,
        user_agent=ctx.entete("user-agent"),
        org_id=org,
        mfa_validee=not await service.mfa_exigee(ctx.session, u, org),
    )
    await journaliser(
        ctx,
        action="auth.reinitialisation",
        cible_type="utilisateur",
        cible_id=u.id,
        cible=u.email,
        acteur=(u.id, u.email),
    )
    return rep


@router.get("/sso/decouverte", response_model=m.DecouverteSso, response_model_exclude_none=True)
async def decouvrir_sso(ctx: CtxPublic, email: str) -> Any:
    domaine = email.rsplit("@", 1)[-1].lower() if "@" in email else email.lower()
    o = (
        await ctx.session.execute(select(Organisation).where(Organisation.domaine == domaine))
    ).scalar_one_or_none()
    sso = (o.sso or {}) if o else {}
    if not o or not sso.get("actif"):
        return {"federationDisponible": False}
    return {
        "federationDisponible": True,
        "orgId": o.id,
        "orgNom": o.nom,
        "protocole": sso.get("protocole", "oidc"),
        "urlDemarrage": f"{ctx.reglages.url_publique}{ctx.reglages.prefixe_api}/auth/sso/demarrage?org={o.id}",
        "libelleBouton": f"Continuer avec {o.nom}",
    }


@router.post("/sso/callback", response_model=m.Session, response_model_exclude_none=True)
async def terminer_sso(ctx: CtxPublic, corps: m.AuthSsoCallbackPostRequest) -> Any:
    # ponytail: l'échange de code OIDC (Authlib) arrive avec la fédération réelle ; refus explicite d'ici là
    raise erreurs.non_porte("La fédération SSO n'est pas encore activée sur cette plateforme.")
