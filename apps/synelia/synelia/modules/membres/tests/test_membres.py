"""Membres & invitations : ajout, retrait (avec confirmation), relance, révocation.

Le client est l'admin plateforme (super_admin) : on crée une organisation puis on y
travaille via `X-Organisation-Id` pour sceller les opérations sur les membres de celle-ci."""

import pyotp
from synelia_kernel import courriel
from synelia_testing import inscrire_et_verifier

ORG_NOM = "Membre Org"


async def _creer_org(client) -> tuple[str, str]:
    r = await client.post(
        "/v1/organisations",
        json={
            "nom": ORG_NOM,
            "pays": "CI",
            "administrateur": {"nom": "Kouassi Y.", "email": "kouassi@membre.ci"},
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["id"], "kouassi@membre.ci"


def _headers(org_id: str) -> dict[str, str]:
    return {"X-Organisation-Id": org_id}


async def test_cycle_membre(client):
    oid, email = await _creer_org(client)

    r = await client.get("/v1/membres", headers=_headers(oid))
    assert r.status_code == 200
    membres = r.json()["donnees"]
    assert any(mm["role"] == "org_admin" for mm in membres)
    mem = membres[0]
    memId = mem["id"]

    r = await client.get(f"/v1/membres/{memId}", headers=_headers(oid))
    assert r.status_code == 200 and r.json()["userId"] == mem["userId"]

    # Un second admin est nécessaire avant de pouvoir rétrograder le premier — sinon
    # `dernier_admin` bloque (voir test_patch_dernier_admin_bloque). L'inscription
    # impose désormais la vérification d'email (202 + code) : le helper rejoue ce flux.
    session = await inscrire_et_verifier(client, "co-admin@membre.ci", "Co Admin", "CoAdmin!2026")
    co_admin_id = session["utilisateur"]["id"]
    r = await client.post(
        "/v1/membres",
        json={"userId": co_admin_id, "role": "org_admin", "scopeType": "org"},
        headers=_headers(oid),
    )
    assert r.status_code == 201, r.text

    r = await client.patch(
        f"/v1/membres/{memId}", json={"role": "read_only"}, headers=_headers(oid)
    )
    assert r.status_code == 200 and r.json()["role"] == "read_only"

    r = await client.delete(
        f"/v1/membres/{memId}", params={"confirmation": "mauvais"}, headers=_headers(oid)
    )
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "confirmation_invalide"

    r = await client.delete(
        f"/v1/membres/{memId}", params={"confirmation": email}, headers=_headers(oid)
    )
    assert r.status_code == 204


async def test_patch_dernier_admin_bloque(client):
    """Rétrograder le seul `org_admin` d'une organisation doit être refusé — même garde que
    le retrait (`DELETE`), appliquée au changement de rôle (`PATCH`)."""
    oid, _ = await _creer_org(client)

    r = await client.get("/v1/membres", headers=_headers(oid))
    mem = r.json()["donnees"][0]
    assert mem["role"] == "org_admin"

    r = await client.patch(
        f"/v1/membres/{mem['id']}", json={"role": "read_only"}, headers=_headers(oid)
    )
    assert r.status_code == 409, r.text
    assert r.json()["erreur"]["code"] == "dernier_admin"

    r = await client.get(f"/v1/membres/{mem['id']}", headers=_headers(oid))
    assert r.status_code == 200 and r.json()["role"] == "org_admin"


async def test_role_change_effet_immediat_sans_relogin(client):
    """Un changement de rôle doit s'appliquer dès la requête suivante du membre déjà
    connecté — pas seulement à l'expiration/rafraîchissement de son jeton déjà émis
    (régression du bug : `claims.get("role")` figé à la connexion primait sur la base)."""
    session = await inscrire_et_verifier(
        client,
        "cible@membre.ci",
        "Cible",
        "Cible!2026",
        organisation={"nom": "Org Cible", "pays": "CI"},
    )
    membre_jeton = session["accessToken"]
    oid = session["organisationActive"]
    membre_headers = {"Authorization": f"Bearer {membre_jeton}"}

    # Encore `org_admin` selon son propre jeton : l'action réservée aux admins passe.
    r = await client.get("/v1/membres", headers=membre_headers)
    assert r.status_code == 200, r.text
    memId = next(mm["id"] for mm in r.json()["donnees"] if mm["role"] == "org_admin")

    # Un second admin, sinon `dernier_admin` bloque la rétrogradation.
    session = await inscrire_et_verifier(
        client, "co-admin-cible@membre.ci", "Co Admin Cible", "CoAdmin!2026"
    )
    co_admin_id = session["utilisateur"]["id"]
    r = await client.post(
        "/v1/membres",
        json={"userId": co_admin_id, "role": "org_admin", "scopeType": "org"},
        headers=_headers(oid),
    )
    assert r.status_code == 201, r.text

    # L'équipe plateforme rétrograde le membre — via la base, pas via son jeton.
    r = await client.patch(
        f"/v1/membres/{memId}", json={"role": "read_only"}, headers=_headers(oid)
    )
    assert r.status_code == 200 and r.json()["role"] == "read_only"

    # Même jeton qu'avant (jamais raffraîchi/relogué) : l'action réservée aux admins doit
    # désormais être refusée, immédiatement — pas seulement dans 15 minutes.
    r = await client.get("/v1/membres", headers=membre_headers)
    assert r.status_code == 403, r.text
    assert r.json()["erreur"]["code"] == "interdit"


async def test_ajout_membre_scopes_distincts_non_bloque(client):
    """Deux attributions de rôle au même utilisateur, sur deux portées `espace` distinctes,
    doivent toutes les deux réussir — seul un doublon exact (même `scopeType` + `scopeId`,
    tel que contraint par `uq_membership` en base) doit être refusé. Régression : la
    vérification de doublon ne comparait que `scopeType`, bloquant à tort toute deuxième
    attribution sur un espace différent dès qu'une première existait."""
    oid, _ = await _creer_org(client)
    session = await inscrire_et_verifier(
        client, "multi-scope@membre.ci", "Multi Scope", "Scope!2026"
    )
    user_id = session["utilisateur"]["id"]

    r = await client.post(
        "/v1/membres",
        json={"userId": user_id, "role": "read_only", "scopeType": "espace", "scopeId": "esp-a"},
        headers=_headers(oid),
    )
    assert r.status_code == 201, r.text

    # Même utilisateur, même scopeType, mais un `scopeId` différent : doit passer.
    r = await client.post(
        "/v1/membres",
        json={"userId": user_id, "role": "read_only", "scopeType": "espace", "scopeId": "esp-b"},
        headers=_headers(oid),
    )
    assert r.status_code == 201, r.text

    # Même utilisateur, même scopeType, même scopeId : doublon exact, refusé.
    r = await client.post(
        "/v1/membres",
        json={"userId": user_id, "role": "read_only", "scopeType": "espace", "scopeId": "esp-a"},
        headers=_headers(oid),
    )
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "membre_existant"


async def test_patch_membre_vers_scope_deja_occupe_refuse_proprement(client):
    """`PATCH /membres/{id}` qui déplacerait un membre vers une portée (scopeType, scopeId)
    déjà occupée par une autre de ses adhésions doit renvoyer un 409 propre — sans cette garde,
    la contrainte d'unicité `uq_membership` lève une `IntegrityError` non rattrapée (500 brut)
    au lieu d'une erreur applicative."""
    oid, _ = await _creer_org(client)
    session = await inscrire_et_verifier(
        client, "patch-scope@membre.ci", "Patch Scope", "Scope!2026"
    )
    user_id = session["utilisateur"]["id"]

    r = await client.post(
        "/v1/membres",
        json={"userId": user_id, "role": "read_only", "scopeType": "espace", "scopeId": "esp-a"},
        headers=_headers(oid),
    )
    assert r.status_code == 201, r.text

    r = await client.post(
        "/v1/membres",
        json={"userId": user_id, "role": "read_only", "scopeType": "espace", "scopeId": "esp-b"},
        headers=_headers(oid),
    )
    assert r.status_code == 201, r.text
    mem_b_id = r.json()["id"]

    # Tenter de déplacer l'adhésion esp-b vers esp-a, déjà occupée par l'autre adhésion.
    r = await client.patch(
        f"/v1/membres/{mem_b_id}",
        json={"scopeId": "esp-a"},
        headers=_headers(oid),
    )
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "membre_existant"


async def test_cycle_invitation(client):
    oid, _ = await _creer_org(client)

    r = await client.post(
        "/v1/invitations",
        json={"email": "nov@invite.ci", "role": "operator", "scopeType": "org"},
        headers=_headers(oid),
    )
    assert r.status_code == 201, r.text
    inv = r.json()
    assert inv["statut"] == "en_attente" and inv["email"] == "nov@invite.ci"
    iid = inv["id"]

    r = await client.post(
        "/v1/invitations",
        json={"email": "nov@invite.ci", "role": "operator", "scopeType": "org"},
        headers=_headers(oid),
    )
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "invitation_existante"

    r = await client.get("/v1/invitations", headers=_headers(oid))
    assert r.status_code == 200 and any(i["id"] == iid for i in r.json()["donnees"])

    r = await client.post(f"/v1/invitations/{iid}/relance", headers=_headers(oid))
    assert r.status_code == 200 and r.json()["statut"] == "en_attente"

    r = await client.delete(f"/v1/invitations/{iid}", headers=_headers(oid))
    assert r.status_code == 204


async def test_second_facteur_exige_pour_un_membre(client):
    oid, _ = await _creer_org(client)
    h = _headers(oid)
    mem = (await client.get("/v1/membres", headers=h)).json()["donnees"][0]
    assert mem["mfaExigee"] is False

    r = await client.patch(f"/v1/membres/{mem['id']}", json={"mfaExigee": True}, headers=h)
    assert r.status_code == 200 and r.json()["mfaExigee"] is True, r.text

    # Enregistrer la politique de l'organisation ne doit pas l'effacer, ni l'exposer.
    pol = (await client.get("/v1/securite/politiques", headers=h)).json()
    assert "mfaMembres" not in pol
    assert (await client.put("/v1/securite/politiques", json=pol, headers=h)).status_code == 200
    mem = (await client.get(f"/v1/membres/{mem['id']}", headers=h)).json()
    assert mem["mfaExigee"] is True

    r = await client.patch(f"/v1/membres/{mem['id']}", json={"mfaExigee": False}, headers=h)
    assert r.json()["mfaExigee"] is False


async def test_invitation_porte_l_exigence_et_la_relance_change_le_lien(client, monkeypatch):
    liens: list[str] = []

    async def envoyer(*_a, bouton_url: str, **_k):
        liens.append(bouton_url)

    monkeypatch.setattr(courriel, "envoyer", envoyer)
    oid, _ = await _creer_org(client)
    r = await client.post(
        "/v1/invitations",
        json={"email": "Nov@invite.ci", "role": "operator", "scopeType": "org", "mfaExigee": True},
        headers=_headers(oid),
    )
    assert r.status_code == 201 and r.json()["mfaExigee"] is True, r.text
    r = await client.post(f"/v1/invitations/{r.json()['id']}/relance", headers=_headers(oid))
    assert r.status_code == 200 and r.json()["mfaExigee"] is True, r.text
    ancien, nouveau = (lien.rsplit("/", 1)[-1] for lien in liens)
    assert (await client.get(f"/v1/auth/invitations/{ancien}")).status_code == 404
    assert (await client.get(f"/v1/auth/invitations/{nouveau}")).status_code == 200


async def test_membre_configure_a_la_connexion_le_second_facteur_exige(client):
    """Sans ce parcours, exiger le second facteur d'un compte qui n'en a pas l'enfermait dehors."""
    session = await inscrire_et_verifier(
        client,
        "seul@membre.ci",
        "Seul Membre",
        "Membre!2026",
        organisation={"nom": "Organisation MFA", "pays": "CI"},
    )
    h = {"Authorization": f"Bearer {session['accessToken']}"}
    mem = (await client.get("/v1/membres", headers=h)).json()["donnees"][0]
    r = await client.patch(f"/v1/membres/{mem['id']}", json={"mfaExigee": True}, headers=h)
    assert r.status_code == 200, r.text

    ids = {"email": "seul@membre.ci", "motDePasse": "Membre!2026"}
    rep = (await client.post("/v1/auth/connexion", json=ids)).json()
    assert rep["mfaRequis"] and rep["enrolementMfa"] and "accessToken" not in rep
    defi = rep["defiMfa"]

    r = await client.post("/v1/auth/mfa", json={"defiMfa": defi, "code": "000000"})
    assert r.status_code == 422, r.text
    r = await client.post("/v1/auth/mfa/enrolement", json={"defiMfa": defi})
    assert r.status_code == 201, r.text
    secret = r.json()["secret"]
    code = pyotp.TOTP(secret).now()
    r = await client.post("/v1/auth/mfa", json={"defiMfa": defi, "code": code})
    assert r.status_code == 200 and r.json()["accessToken"], r.text
    h = {"Authorization": f"Bearer {r.json()['accessToken']}"}

    # Exigé : on ne le retire pas. Actif : le mot de passe seul ne permet pas de le remplacer.
    r = await client.delete("/v1/moi/mfa", headers=h)
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "mfa_exigee", r.text
    rep = (await client.post("/v1/auth/connexion", json=ids)).json()
    assert rep["mfaRequis"] and not rep["enrolementMfa"]
    r = await client.post("/v1/auth/mfa/enrolement", json={"defiMfa": rep["defiMfa"]})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "mfa_deja_actif", r.text
