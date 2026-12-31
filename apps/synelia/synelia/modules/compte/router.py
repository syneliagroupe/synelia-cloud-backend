"""`/moi/*` : compte et organisation active de la session."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Response, status
from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_contract.rbac import permissions_effectives
from synelia_db.modeles import Organisation, SessionAuth, Utilisateur
from synelia_kernel import erreurs
from synelia_kernel.chiffrement import chiffrer, dechiffrer
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import jeton_opaque, nouvel_id

from synelia.audit import journaliser
from synelia.deps import Ctx
from synelia.deps.contexte import verifier_mfa_organisation
from synelia.modules.auth import service as auth
from synelia.modules.compte import cles_ssh
from synelia.securite import (
    hacher_mot_de_passe,
    nouveau_secret_totp,
    politiques_securite,
    uri_totp,
    verifier_mot_de_passe,
    verifier_totp,
)

router = APIRouter(prefix="/moi", tags=["Compte & organisation active"])


async def _moi(ctx) -> Utilisateur:
    p = ctx.principal
    if not p or not p.utilisateur_id:
        raise erreurs.interdit("Une clé d'API n'a pas de compte.", code="cle_api")
    u = await ctx.session.get(Utilisateur, p.utilisateur_id)
    assert u is not None
    return u


@router.get("", response_model=m.MoiGetResponse, response_model_exclude_none=True)
async def obtenir_mon_compte(ctx: Ctx) -> Any:
    u = await _moi(ctx)
    apps = await auth.appartenances(ctx.session, u)
    role = ctx.role
    p = ctx.principal
    if p and p.est_admin_plateforme:
        role = (
            p.role_equipe or role
        )  # l'équipe Synelia voit ses droits plateforme, pas ceux du rôle d'org
    perms = [a for a, perm in permissions_effectives(role).items() if perm != "none"]
    return {
        "utilisateur": auth.utilisateur_contrat(u),
        "organisations": apps,
        "organisationActive": ctx.org_id_ou_none,
        "roleActif": role,
        "permissions": perms,
    }


@router.patch("", response_model=m.Utilisateur, response_model_exclude_none=True)
async def modifier_mon_compte(ctx: Ctx, corps: m.MoiPatchRequest) -> Any:
    u = await _moi(ctx)
    if corps.nom:
        u.nom = corps.nom
    if corps.fonction is not None:
        u.fonction = corps.fonction
    if corps.telephone is not None:
        u.preferences = {**(u.preferences or {}), "telephone": corps.telephone}
    await journaliser(ctx, action="compte.modification", cible_type="utilisateur", cible_id=u.id)
    return auth.utilisateur_contrat(u)


@router.get(
    "/organisations",
    response_model=list[m.AppartenanceOrganisation],
    response_model_exclude_none=True,
)
async def lister_mes_organisations(ctx: Ctx) -> Any:
    return await auth.appartenances(ctx.session, await _moi(ctx))


@router.put("/organisation-active", response_model=m.Session, response_model_exclude_none=True)
async def choisir_organisation_active(ctx: Ctx, corps: m.MoiOrganisationActivePutRequest) -> Any:
    u = await _moi(ctx)
    p = ctx.principal
    assert p is not None
    if corps.orgId not in p.roles_par_org and not p.est_admin_plateforme:
        raise erreurs.validation(
            "Vous n'appartenez pas à cette organisation.", {"orgId": "inconnue"}
        )
    if p.est_admin_plateforme and await ctx.session.get(Organisation, corps.orgId) is None:
        # L'équipe Synelia n'est pas bornée à `roles_par_org` (elle peut ouvrir n'importe
        # quelle organisation cliente), mais un identifiant inexistant filait quand même
        # jusqu'à l'insertion de la session, où la RLS Postgres le refusait en 500 brut.
        raise erreurs.validation("Organisation introuvable.", {"orgId": "inconnue"})
    await verifier_mfa_organisation(ctx.session, p, corps.orgId)
    if corps.memoriser:
        u.org_active_id = corps.orgId
    rep = await auth.ouvrir_session(
        ctx.session, u, ip=ctx.ip, user_agent=ctx.entete("user-agent"), org_id=corps.orgId
    )
    await journaliser(
        ctx,
        action="compte.organisation_active_changee",
        cible_type="organisation",
        cible_id=corps.orgId,
        org_id=corps.orgId,
    )
    return rep


@router.get("/preferences", response_model=m.Preferences, response_model_exclude_none=True)
async def obtenir_mes_preferences(ctx: Ctx) -> Any:
    u = await _moi(ctx)
    return {
        "langue": "fr",
        "fuseau": "Africa/Abidjan",
        "deviseAffichee": "XOF",
        **(u.preferences or {}),
    }


@router.put("/preferences", response_model=m.Preferences, response_model_exclude_none=True)
async def modifier_mes_preferences(ctx: Ctx, corps: m.Preferences) -> Any:
    u = await _moi(ctx)
    u.preferences = {**(u.preferences or {}), **corps.model_dump(mode="json", exclude_none=True)}
    return u.preferences


@router.put("/mot-de-passe", response_model=m.MoiMotDePassePutResponse)
async def changer_mon_mot_de_passe(ctx: Ctx, corps: m.MoiMotDePassePutRequest) -> Any:
    u = await _moi(ctx)
    if not verifier_mot_de_passe(corps.actuel.get_secret_value(), u.mot_de_passe_hash):
        raise erreurs.validation("Mot de passe actuel incorrect.", {"actuel": "incorrect"})
    if len(corps.nouveau.get_secret_value()) < 8:
        raise erreurs.validation("Mot de passe trop court.", {"nouveau": "8 caractères minimum"})
    u.mot_de_passe_hash = hacher_mot_de_passe(corps.nouveau.get_secret_value())
    # Changer de mot de passe ferme les autres appareils ; celui-ci garde sa session.
    courante = await ctx.session.get(SessionAuth, ctx.principal.session_id or "")
    await auth.revoquer_sessions(
        ctx.session,
        SessionAuth.utilisateur_id == u.id,
        SessionAuth.famille != (courante.famille if courante else ""),
    )
    await journaliser(
        ctx, action="compte.mot_de_passe_change", cible_type="utilisateur", cible_id=u.id
    )
    return {"change": True}


@router.post(
    "/mfa",
    response_model=m.MoiMfaPostResponse,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def activer_mon_mfa(ctx: Ctx, corps: m.MoiMfaPostRequest) -> Any:
    if corps.methode != "totp":
        raise erreurs.non_porte("Seule la méthode TOTP est disponible pour l'instant.")
    u = await _moi(ctx)
    secret = nouveau_secret_totp()
    codes = [jeton_opaque(6)[:10] for _ in range(8)]
    hachages = [hacher_mot_de_passe(c) for c in codes]
    rep = {"secret": secret, "urlOtpauth": uri_totp(secret, u.email), "codesSecours": codes}
    if corps.avecConfirmation:
        # En attente dans `preferences` : ni la connexion ni un second facteur déjà actif ne
        # changent avant `/moi/mfa/confirmation`.
        u.preferences = {
            **(u.preferences or {}),
            "mfa_en_attente": {
                "secret_chiffre": chiffrer(secret),
                "codes_secours_hash": hachages,
            },
        }
        return {**rep, "aConfirmer": True}
    # Client d'avant la confirmation : il annonce « activée » dès cette réponse.
    await _activer_mfa(ctx, u, chiffrer(secret), hachages)
    return rep


async def _activer_mfa(ctx, u: Utilisateur, secret_chiffre: str, hachages: list[str]) -> None:
    u.mfa_secret_chiffre = secret_chiffre
    u.mfa_active = True
    u.preferences = {**_sans_mfa(u), "codes_secours_hash": hachages}
    await journaliser(ctx, action="compte.mfa_activee", cible_type="utilisateur", cible_id=u.id)


def _sans_mfa(u: Utilisateur) -> dict[str, Any]:
    return {
        k: v
        for k, v in (u.preferences or {}).items()
        if k not in ("mfa_en_attente", "codes_secours_hash")
    }


@router.post("/mfa/confirmation", status_code=status.HTTP_204_NO_CONTENT)
async def confirmer_mon_mfa(ctx: Ctx, corps: m.MoiMfaConfirmationPostRequest) -> Response:
    u = await _moi(ctx)
    attente = (u.preferences or {}).get("mfa_en_attente")
    if not attente:
        raise erreurs.conflit("Aucun second facteur en attente.", code="mfa_sans_attente")
    if not verifier_totp(dechiffrer(attente["secret_chiffre"]), corps.code):
        raise erreurs.validation(
            "Code invalide.", {"code": "Le code à six chiffres ne correspond pas."}
        )
    await _activer_mfa(ctx, u, attente["secret_chiffre"], attente["codes_secours_hash"])
    return Response(status_code=204)


@router.delete("/mfa", status_code=status.HTTP_204_NO_CONTENT)
async def desactiver_mon_mfa(ctx: Ctx) -> Response:
    u = await _moi(ctx)
    if not u.mfa_active:
        raise erreurs.conflit("Le MFA n'est pas activé.", code="mfa_inactif")
    for a in await auth.appartenances(ctx.session, u):
        o = await ctx.session.get(Organisation, a["orgId"])
        if politiques_securite(o.politiques if o else None)["mfa"].get("obligatoire"):
            raise erreurs.conflit(
                f"{a['nom']} impose le second facteur à ses membres.", code="mfa_obligatoire"
            )
    u.mfa_active = False
    u.mfa_secret_chiffre = None
    u.preferences = _sans_mfa(u)
    await journaliser(ctx, action="compte.mfa_desactivee", cible_type="utilisateur", cible_id=u.id)
    return Response(status_code=204)


@router.get("/cles-ssh", response_model=list[m.CleSshCompte], response_model_exclude_none=True)
async def lister_mes_cles_ssh(ctx: Ctx) -> Any:
    return cles_ssh.lister((await _moi(ctx)).preferences)


@router.post(
    "/cles-ssh",
    response_model=m.CleSshCompte,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def ajouter_une_cle_ssh(ctx: Ctx, corps: m.MoiClesSshPostRequest) -> Any:
    u = await _moi(ctx)
    try:
        ligne, type_, empreinte = cles_ssh.analyser(corps.publique)
    except ValueError as e:
        raise erreurs.validation(str(e), {"publique": str(e)}) from e
    cles = cles_ssh.lister(u.preferences)
    if any(c["empreinte"] == empreinte for c in cles):
        raise erreurs.conflit("Cette clé est déjà enregistrée.", code="cle_ssh_existante")
    cle = {
        "id": nouvel_id(),
        "nom": corps.nom.strip(),
        "publique": ligne,
        "empreinte": empreinte,
        "type": type_,
        "ajouteeLe": maintenant().isoformat(),
    }
    u.preferences = {**(u.preferences or {}), "cles_ssh": [*cles, cle]}
    await journaliser(
        ctx,
        action="compte.cle_ssh_ajoutee",
        cible_type="utilisateur",
        cible_id=u.id,
        details={"empreinte": empreinte},
    )
    return cle


@router.delete("/cles-ssh/{cleId}", status_code=status.HTTP_204_NO_CONTENT)
async def retirer_une_cle_ssh(ctx: Ctx, cleId: str) -> Response:
    u = await _moi(ctx)
    cles = cles_ssh.lister(u.preferences)
    if not any(c["id"] == cleId for c in cles):
        raise erreurs.introuvable("Clé SSH", cleId)
    u.preferences = {**(u.preferences or {}), "cles_ssh": [c for c in cles if c["id"] != cleId]}
    await journaliser(
        ctx,
        action="compte.cle_ssh_retiree",
        cible_type="utilisateur",
        cible_id=u.id,
        details={"cleId": cleId},
    )
    return Response(status_code=204)


# ── appareils mobiles : jetons push Expo, dans `Utilisateur.preferences["appareils"]` ──
def _appareils(u: Utilisateur) -> list[dict[str, Any]]:
    return [dict(a) for a in (u.preferences or {}).get("appareils") or []]


def _sans_jeton(a: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in a.items() if k != "jeton"}


@router.post(
    "/appareils",
    response_model=m.MoiAppareilsPostResponse,
    status_code=status.HTTP_201_CREATED,
    response_model_exclude_none=True,
)
async def enregistrer_un_appareil(ctx: Ctx, corps: m.MoiAppareilsPostRequest) -> Any:
    """Idempotent sur le jeton : un appareil qui se réenregistre garde son identifiant.
    ponytail: le même jeton reste chez un autre compte qui s'est connecté sur l'appareil avant ;
    Expo le signale `DeviceNotRegistered` seulement à la désinstallation."""
    u = await _moi(ctx)
    appareils = _appareils(u)
    a = next((x for x in appareils if x["jeton"] == corps.jeton), None)
    if a is None:
        a = {"id": nouvel_id(), "jeton": corps.jeton, "enregistreLe": maintenant().isoformat()}
        appareils.append(a)
    a.update(plateforme=corps.plateforme, nom=corps.nom)
    u.preferences = {**(u.preferences or {}), "appareils": appareils}
    return _sans_jeton(a)


@router.delete("/appareils/{appareilId}", status_code=status.HTTP_204_NO_CONTENT)
async def retirer_un_appareil(ctx: Ctx, appareilId: str) -> Response:  # noqa: N803
    u = await _moi(ctx)
    appareils = _appareils(u)
    if not any(a["id"] == appareilId for a in appareils):
        raise erreurs.introuvable("Appareil", appareilId)
    u.preferences = {
        **(u.preferences or {}),
        "appareils": [a for a in appareils if a["id"] != appareilId],
    }
    return Response(status_code=204)


def session_contrat(s: SessionAuth, u: Utilisateur | None, courante: str | None) -> dict[str, Any]:
    return {
        "id": s.id,
        "userId": s.utilisateur_id,
        "utilisateurNom": u.nom if u else None,
        "email": u.email if u else None,
        "ip": s.ip or "-",
        "agent": s.user_agent,
        "idpSource": u.idp_source if u else None,
        "debut": s.cree_le or maintenant(),
        "derniereActivite": s.derniere_activite_le or s.cree_le or maintenant(),
        "courante": s.id == courante,
    }


@router.get("/sessions", response_model=list[m.SessionActive], response_model_exclude_none=True)
async def lister_mes_sessions(ctx: Ctx) -> Any:
    u = await _moi(ctx)
    lignes = (
        await ctx.session.execute(
            select(SessionAuth)
            .where(
                SessionAuth.utilisateur_id == u.id,
                SessionAuth.revoquee_le.is_(None),
                SessionAuth.mfa_validee.is_(True),
                SessionAuth.expire_le > maintenant(),
            )
            .order_by(SessionAuth.cree_le.desc())
        )
    ).scalars()
    return [
        session_contrat(s, u, ctx.principal.session_id if ctx.principal else None) for s in lignes
    ]


@router.get("/lanceur", response_model=m.MoiLanceurGetResponse)
async def obtenir_mon_lanceur(ctx: Ctx) -> Any:
    from synelia.depot import Depot

    services = await Depot("service_manage", m.ServiceManage).tous(ctx)
    return [
        {"service": s, "urlOuverture": f"{ctx.reglages.url_publique}/v1/services/{s.id}/ouverture"}
        for s in services
    ]
