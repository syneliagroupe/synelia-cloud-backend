"""Sessions : défi de second facteur, session unique, reprise du rafraîchissement, membre
retiré, invitation et réinitialisation du mot de passe."""

from datetime import timedelta

import httpx
import pyotp
import pytest
from sqlalchemy import func, select, update
from synelia.modules.auth import service as auth
from synelia.securite import hacher_jeton
from synelia_db import session as db
from synelia_db.modeles import (
    Audit,
    Invitation,
    Membership,
    Organisation,
    SessionAuth,
    Utilisateur,
    VerificationEmail,
)
from synelia_kernel import courriel
from synelia_kernel.dates import maintenant
from synelia_testing import forcer_code_verification, inscrire_et_verifier, ouvrir_acces

MDP = "Awa!2026-secret"


@pytest.fixture
def liens(monkeypatch):
    """Les liens envoyés par courriel, dans l'ordre : la seule façon d'avoir le jeton."""
    recus: list[str] = []

    async def envoyer(*_a, bouton_url=None, **_k):
        recus.append(bouton_url or "")

    monkeypatch.setattr(courriel, "envoyer", envoyer)
    return recus


async def _bd(*ordres):
    """Exécute dans une transaction à part, rend la valeur du dernier ordre."""
    async with db.fabrique()() as s:
        for o in ordres:
            r = await s.execute(o)
        valeur = r.scalars().all() if o.is_select else None
        await s.commit()
        return valeur


async def _membre(client, nom: str) -> dict:
    return await inscrire_et_verifier(
        client,
        f"{nom}@sessions.ci",
        nom.title(),
        MDP,
        organisation={"nom": f"Org {nom}", "pays": "CI"},
    )


async def _connexion(client, nom: str, mdp: str = MDP) -> dict:
    r = await client.post(
        "/v1/auth/connexion", json={"email": f"{nom}@sessions.ci", "motDePasse": mdp}
    )
    assert r.status_code == 200, r.text
    return r.json()


async def _rafraichir(client, jeton: str):
    return await client.post("/v1/auth/rafraichir", json={"refreshToken": jeton})


async def _moi(client, session: dict, **entetes) -> int:
    r = await client.get(
        "/v1/moi", headers={"Authorization": f"Bearer {session['accessToken']}", **entetes}
    )
    return r.status_code


async def _activer_mfa(client, session: dict) -> pyotp.TOTP:
    r = await client.post(
        "/v1/moi/mfa",
        json={"methode": "totp"},
        headers={"Authorization": f"Bearer {session['accessToken']}"},
    )
    assert r.status_code == 201, r.text
    return pyotp.TOTP(r.json()["secret"])


async def _politique(org_id: str, **politiques) -> None:
    await _bd(update(Organisation).where(Organisation.id == org_id).values(politiques=politiques))


async def _vieillir(jeton: str, **delta) -> None:
    """Recule la rotation d'un jeton, comme si elle datait."""
    d = timedelta(**delta)
    async with db.fabrique()() as s:
        ligne = (
            await s.execute(
                select(SessionAuth).where(SessionAuth.rafraichissement_hash == hacher_jeton(jeton))
            )
        ).scalar_one()
        ligne.revoquee_le -= d
        ligne.expire_le -= d
        await s.commit()


async def test_rafraichissement_perdu_se_reprend(client):
    s = await _membre(client, "reprise")
    premiere = (await _rafraichir(client, s["refreshToken"])).json()
    # Réponse perdue : le client rejoue le même jeton et garde sa session.
    r = await _rafraichir(client, s["refreshToken"])
    assert r.status_code == 200, r.text
    assert await _moi(client, premiere) == 200 and await _moi(client, r.json()) == 200

    # Passé le délai, c'est une réutilisation : toute la famille tombe, avec sa trace.
    await _vieillir(s["refreshToken"], minutes=1)
    assert (await _rafraichir(client, s["refreshToken"])).status_code == 401
    assert await _moi(client, premiere) == 401 and await _moi(client, r.json()) == 401
    assert (await _rafraichir(client, r.json()["refreshToken"])).status_code == 401
    traces = await _bd(
        select(Audit.id).where(
            Audit.action == "auth.rafraichissement_reutilisation",
            Audit.cible_id == s["utilisateur"]["id"],
        )
    )
    assert traces


async def test_pas_de_reprise_apres_deconnexion(client):
    s = await _membre(client, "sortie")
    neuve = (await _rafraichir(client, s["refreshToken"])).json()
    r = await client.post(
        "/v1/auth/deconnexion", headers={"Authorization": f"Bearer {neuve['accessToken']}"}
    )
    assert r.status_code == 200
    for jeton in (s["refreshToken"], neuve["refreshToken"]):
        assert (await _rafraichir(client, jeton)).status_code == 401


async def test_compte_suspendu_ne_se_rafraichit_pas(client):
    s = await _membre(client, "suspendue")
    await _bd(
        update(Utilisateur)
        .where(Utilisateur.id == s["utilisateur"]["id"])
        .values(statut="suspendu")
    )
    assert (await _rafraichir(client, s["refreshToken"])).status_code == 401


async def test_defi_mfa_expire_et_se_limite(client):
    s = await _membre(client, "defi")
    totp = await _activer_mfa(client, s)
    uid = s["utilisateur"]["id"]

    async def valider(defi, code):
        return await client.post("/v1/auth/mfa", json={"defiMfa": defi, "code": code})

    defi = (await _connexion(client, "defi"))["defiMfa"]
    await _bd(
        update(SessionAuth)
        .where(SessionAuth.mfa_defi == defi)
        .values(cree_le=maintenant() - timedelta(seconds=301))
    )
    assert (await valider(defi, totp.now())).status_code == 401

    # Les refus se comptent par compte : redemander un défi ne remet pas le compteur à zéro.
    for _ in range(5):
        defi = (await _connexion(client, "defi"))["defiMfa"]
        assert (await valider(defi, "abcdef")).status_code == 422
    r = await valider(defi, totp.now())
    assert r.status_code == 403 and r.json()["erreur"]["code"] == "mfa_bloque"

    # La fenêtre passée, le bon code ouvre et efface le compteur.
    async with db.fabrique()() as bd:
        u = await bd.get(Utilisateur, uid)
        ancien = (maintenant() - timedelta(minutes=16)).isoformat()
        u.preferences = {**u.preferences, "mfa_echecs": {"nombre": 5, "depuis": ancien}}
        await bd.commit()
    assert (await valider(defi, totp.now())).status_code == 200
    [prefs] = await _bd(select(Utilisateur.preferences).where(Utilisateur.id == uid))
    assert "mfa_echecs" not in prefs


async def test_session_unique_apres_second_facteur(client):
    s = await _membre(client, "unique")
    await _politique(s["organisationActive"], session={"sessionUniqueParUtilisateur": True})
    totp = await _activer_mfa(client, s)
    defi = (await _connexion(client, "unique"))["defiMfa"]
    assert await _moi(client, s) == 200  # un mot de passe seul ne ferme rien
    r = await client.post("/v1/auth/mfa", json={"defiMfa": defi, "code": totp.now()})
    assert r.status_code == 200
    assert await _moi(client, s) == 401 and await _moi(client, r.json()) == 200
    # La rotation de la session unique ne se ferme pas elle-même.
    neuve = await _rafraichir(client, r.json()["refreshToken"])
    assert neuve.status_code == 200 and await _moi(client, neuve.json()) == 200


async def test_membre_retire_perd_tout_acces(client):
    s = await _membre(client, "retiree")
    autre = await _membre(client, "accueil")
    uid = s["utilisateur"]["id"]
    async with db.fabrique()() as bd:
        bd.add(Membership(utilisateur_id=uid, org_id=autre["organisationActive"], role="read_only"))
        await bd.commit()
    await _bd(
        Membership.__table__.delete().where(
            Membership.utilisateur_id == uid, Membership.org_id == s["organisationActive"]
        )
    )
    assert await _moi(client, s) == 401
    # Le rafraîchissement ouvre l'organisation qui lui reste, jamais l'ancienne.
    r = await _rafraichir(client, s["refreshToken"])
    assert r.status_code == 200 and r.json()["organisationActive"] == autre["organisationActive"]
    assert r.json()["roleActif"] == "read_only" and await _moi(client, r.json()) == 200


async def test_organisation_a_second_facteur_impose(client):
    s = await _membre(client, "passage")
    stricte = await _membre(client, "stricte")
    org = stricte["organisationActive"]
    async with db.fabrique()() as bd:
        bd.add(Membership(utilisateur_id=s["utilisateur"]["id"], org_id=org, role="org_admin"))
        await bd.commit()
    await _politique(org, mfa={"obligatoire": True})
    entetes = {"Authorization": f"Bearer {s['accessToken']}"}

    async def changer():
        return await client.put("/v1/moi/organisation-active", json={"orgId": org}, headers=entetes)

    r = await changer()
    assert r.status_code == 403 and r.json()["erreur"]["code"] == "mfa_requise"
    assert await _moi(client, s, **{"X-Organisation-Id": org}) == 403
    await _activer_mfa(client, s)
    assert (await changer()).status_code == 200
    # Et l'organisation qui l'impose empêche de le retirer.
    r = await client.delete("/v1/moi/mfa", headers=entetes)
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "mfa_obligatoire"


async def test_second_facteur_impose_se_cree_a_la_connexion(client):
    s = await _membre(client, "acreer")
    await _politique(s["organisationActive"], mfa={"obligatoire": True})
    r = await _connexion(client, "acreer")
    assert r["mfaRequis"] is True and "accessToken" not in r
    enrolement = r["enrolementMfa"]
    assert len(enrolement["codesSecours"]) == 8 and enrolement["secret"] in enrolement["urlOtpauth"]

    async def valider(defi, code):
        return await client.post("/v1/auth/mfa", json={"defiMfa": defi, "code": code})

    # Un code de secours ne prouve pas que l'application est réglée.
    refus = await valider(r["defiMfa"], enrolement["codesSecours"][0])
    assert refus.status_code == 422
    ouverte = await valider(r["defiMfa"], pyotp.TOTP(enrolement["secret"]).now())
    assert ouverte.status_code == 200 and ouverte.json()["utilisateur"]["mfaEnabled"] is True
    assert await _moi(client, ouverte.json()) == 200

    # Créé une fois pour toutes : la connexion suivante demande un code, sans rien redonner.
    r = await _connexion(client, "acreer")
    assert r["mfaRequis"] is True and "enrolementMfa" not in r
    assert (await valider(r["defiMfa"], enrolement["codesSecours"][0])).status_code == 200


async def test_changer_de_mot_de_passe_ferme_les_autres_sessions(client):
    ici = await _membre(client, "motpasse")
    ailleurs = await _connexion(client, "motpasse")
    r = await client.put(
        "/v1/moi/mot-de-passe",
        json={"actuel": MDP, "nouveau": MDP + "2"},
        headers={"Authorization": f"Bearer {ici['accessToken']}"},
    )
    assert r.status_code == 200, r.text
    assert await _moi(client, ici) == 200 and await _moi(client, ailleurs) == 401


async def _inviter(client, email: str, liens: list[str], org: str, role="read_only") -> str:
    await ouvrir_acces(client, org)
    r = await client.post(
        "/v1/invitations",
        json={"email": email, "role": role, "scopeType": "org"},
        headers={"X-Organisation-Id": org},
    )
    assert r.status_code == 201, r.text
    return "/v1/auth/invitations/" + liens[-1].rsplit("/", 1)[-1]


async def test_invitation_nouveau_compte(client, liens):
    org = (await _membre(client, "hote"))["organisationActive"]
    url = await _inviter(client, "neuve@sessions.ci", liens, org)
    r = await client.post(url, json={"nom": "Neuve", "motDePasse": "court"})
    assert r.status_code == 422 and "motDePasse" in r.json()["champs"]
    r = await client.post(url, json={"nom": "Neuve", "motDePasse": MDP})
    assert r.status_code == 200, r.text
    assert r.json()["organisationActive"] == org and await _moi(client, r.json()) == 200
    # Le lien ne sert qu'une fois.
    assert (await client.post(url, json={"nom": "Neuve", "motDePasse": MDP})).status_code == 409


async def test_invitation_compte_existant(client, liens):
    org = (await _membre(client, "hote2"))["organisationActive"]
    s = await _membre(client, "connue")
    await _activer_mfa(client, s)
    url = await _inviter(client, "connue@sessions.ci", liens, org)
    for corps in ({}, {"nom": "Autre", "motDePasse": "Remplace!2026"}):
        r = await client.post(url, json=corps)
        assert r.status_code == 422 and "motDePasse" in r.json()["champs"], r.text
    r = await client.post(url, json={"motDePasse": MDP})
    assert r.status_code == 200, r.text
    assert r.json()["mfaRequis"] is True and "accessToken" not in r.json()
    # Devenu membre entre-temps par une autre voie : l'invitation s'accepte sans doublon.
    await _bd(
        update(Invitation)
        .where(Invitation.email == "connue@sessions.ci")
        .values(statut="en_attente", role="org_admin")
    )
    assert (await client.post(url, json={"motDePasse": MDP})).status_code == 200
    roles = await _bd(
        select(Membership.role).where(
            Membership.org_id == org, Membership.utilisateur_id == s["utilisateur"]["id"]
        )
    )
    assert roles == ["read_only"]


async def test_reinitialisation_garde_le_second_facteur(client, liens):
    s = await _membre(client, "oubli")
    totp = await _activer_mfa(client, s)

    async def lien() -> str:
        await client.post("/v1/auth/mot-de-passe/oubli", json={"email": "oubli@sessions.ci"})
        return liens[-1].split("jeton=")[1]

    async def poser(jeton, mdp):
        return await client.post(
            "/v1/auth/mot-de-passe/reinitialiser", json={"jeton": jeton, "motDePasse": mdp}
        )

    jeton = await lien()
    assert (await poser(jeton, "court")).status_code == 422
    r = await poser(jeton, MDP + "3")
    assert r.status_code == 200 and r.json()["mfaRequis"] is True
    assert "accessToken" not in r.json() and await _moi(client, s) == 401
    r = await client.post("/v1/auth/mfa", json={"defiMfa": r.json()["defiMfa"], "code": totp.now()})
    assert r.status_code == 200, r.text
    assert (await poser(jeton, MDP)).status_code == 422  # lien déjà servi

    jeton = await lien()
    await _bd(
        update(Utilisateur)
        .where(Utilisateur.id == s["utilisateur"]["id"])
        .values(statut="suspendu")
    )
    assert (await poser(jeton, MDP)).status_code == 403


async def test_code_de_verification_limite_a_cinq_essais(client):
    email = "essais@sessions.ci"
    r = await client.post(
        "/v1/auth/inscription",
        json={"email": email, "nom": "Essais", "motDePasse": MDP, "accepteConditions": True},
    )
    assert r.status_code == 202, r.text
    await forcer_code_verification(email)

    async def essayer(code):
        r = await client.post("/v1/auth/verification-email", json={"email": email, "code": code})
        return r.json()["erreur"]["code"]

    assert [await essayer("000000") for _ in range(5)] == ["code_invalide"] * 5
    assert await essayer("123456") == "code_bloque"
    assert await _bd(select(func.max(VerificationEmail.essais))) == [5]


async def test_refus_rbac_journalise(client):
    s = await _membre(client, "refus")
    r = await client.get("/v1/admin/audit", headers={"Authorization": f"Bearer {s['accessToken']}"})
    assert r.status_code == 403, r.text
    assert await _bd(
        select(Audit.id).where(
            Audit.action == "rbac.refus", Audit.acteur_id == s["utilisateur"]["id"]
        )
    )


def test_route_publique_limitee_par_adresse():
    from starlette.requests import Request
    from synelia.deps.limitation import cle_client

    def requete(jeton):
        return Request(
            {
                "type": "http",
                "headers": [(b"authorization", jeton)],
                "client": ("203.0.113.7", 1),
            }
        )

    a, b = requete(b"Bearer a"), requete(b"Bearer b")
    assert cle_client(a, publique=True) == cle_client(b, publique=True) == "ip:203.0.113.7"
    assert cle_client(a) != cle_client(b)


def _depuis(client, ip: str) -> httpx.AsyncClient:
    """Le même serveur, appelé depuis une autre adresse."""
    transport = httpx.ASGITransport(app=client._transport.app, client=(ip, 1))
    return httpx.AsyncClient(transport=transport, base_url=client.base_url)


async def test_essais_de_mot_de_passe_limites_par_compte(client, liens):
    email = (await _membre(client, "limite"))["utilisateur"]["email"]

    async def essai(ip: str, mdp: str, adresse: str = email):
        async with _depuis(client, ip) as c:
            return await c.post("/v1/auth/connexion", json={"email": adresse, "motDePasse": mdp})

    assert (await essai("198.51.100.7", MDP)).status_code == 200  # l'adresse habituelle

    # Une adresse seule s'arrête après ses essais, même avec le bon mot de passe ensuite.
    for _ in range(auth.MDP_ECHECS_PAR_ADRESSE):
        assert (await essai("203.0.113.1", "faux")).status_code == 401
    r = await essai("203.0.113.1", MDP)
    assert (r.status_code, r.json()["erreur"]["code"]) == (429, "connexion_limitee")

    # Un tiers qui change d'adresse épuise le compte commun des adresses inconnues…
    for i in range(auth.MDP_ECHECS_INCONNUES - auth.MDP_ECHECS_PAR_ADRESSE):
        assert (await essai(f"203.0.113.{i + 10}", "faux")).status_code == 401
    assert (await essai("203.0.113.200", MDP)).status_code == 429
    # … sans fermer la porte au titulaire, qui garde le droit de se tromper.
    assert (await essai("198.51.100.7", "faux")).status_code == 401
    assert (await essai("198.51.100.7", MDP)).status_code == 200

    # Le lien reçu par courriel fait entrer d'où que ce soit et remet le compte à zéro.
    await client.post("/v1/auth/mot-de-passe/oubli", json={"email": email})
    async with _depuis(client, "203.0.113.200") as c:
        r = await c.post(
            "/v1/auth/mot-de-passe/reinitialiser",
            json={"jeton": liens[-1].split("jeton=")[1], "motDePasse": "Nouveau!2026-mdp"},
        )
    assert r.status_code == 200, r.text
    assert (await essai("203.0.113.1", "Nouveau!2026-mdp")).status_code == 200

    # Une adresse de courriel sans compte répond exactement pareil.
    for _ in range(auth.MDP_ECHECS_PAR_ADRESSE):
        assert (await essai("203.0.113.1", "faux", "personne@exemple.ci")).status_code == 401
    assert (await essai("203.0.113.1", "faux", "personne@exemple.ci")).status_code == 429


async def test_les_essais_de_mot_de_passe_se_perdent_avec_le_temps(client, monkeypatch):
    email = (await _membre(client, "limitetemps"))["utilisateur"]["email"]
    corps = {"email": email, "motDePasse": "faux"}
    for _ in range(auth.MDP_ECHECS_PAR_ADRESSE):
        assert (await client.post("/v1/auth/connexion", json=corps)).status_code == 401
    corps["motDePasse"] = MDP
    assert (await client.post("/v1/auth/connexion", json=corps)).status_code == 429
    monkeypatch.setattr(auth, "MDP_ECHECS_FENETRE_S", 0)
    assert (await client.post("/v1/auth/connexion", json=corps)).status_code == 200
