"""Tests de `/moi/*` : profil, MFA, organisation active."""

import pyotp


async def test_moi_expose_les_permissions_equipe(client):
    r = await client.get("/v1/moi")
    assert r.status_code == 200, r.text
    corps = r.json()
    assert corps["roleActif"] == "super_admin"
    assert "catalog.edit" in corps["permissions"]


async def test_cycle_mfa(client):
    r = await client.post("/v1/moi/mfa", json={"methode": "totp"})
    assert r.status_code == 201, r.text
    assert (await client.get("/v1/moi")).json()["utilisateur"]["mfaEnabled"] is True

    r = await client.delete("/v1/moi/mfa")
    assert r.status_code == 204, r.text
    assert (await client.get("/v1/moi")).json()["utilisateur"]["mfaEnabled"] is False

    # Déjà désactivé : un second appel est un conflit, pas un succès silencieux.
    r = await client.delete("/v1/moi/mfa")
    assert r.status_code == 409


async def test_organisation_active_inexistante_rejetee(client):
    """Un identifiant d'organisation inexistant doit être rejeté avant d'atteindre la RLS
    Postgres de `sessions_auth` (qui répondait par un 500 brut, constaté en direct sur
    dev01) — même pour l'équipe Synelia, non bornée à `roles_par_org`."""
    r = await client.put(
        "/v1/moi/organisation-active", json={"orgId": "org-inconnue", "memoriser": False}
    )
    assert r.status_code == 422, r.text

    org = (await client.get("/v1/moi")).json()["organisationActive"]
    r = await client.put("/v1/moi/organisation-active", json={"orgId": org, "memoriser": False})
    assert r.status_code == 200, r.text


CLE = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"


async def test_cles_ssh_du_compte(client):
    assert (await client.get("/v1/moi/cles-ssh")).json() == []
    r = await client.post(
        "/v1/moi/cles-ssh", json={"nom": "portable", "publique": CLE + " jean@pc"}
    )
    assert r.status_code == 201, r.text
    cle = r.json()
    assert cle["empreinte"].startswith("SHA256:") and cle["publique"] == CLE
    assert (
        await client.post("/v1/moi/cles-ssh", json={"nom": "bis", "publique": CLE})
    ).status_code == 409
    assert (
        await client.post("/v1/moi/cles-ssh", json={"nom": "x", "publique": "pas une clé"})
    ).status_code == 422
    assert [c["id"] for c in (await client.get("/v1/moi/cles-ssh")).json()] == [cle["id"]]
    assert (await client.delete(f"/v1/moi/cles-ssh/{cle['id']}")).status_code == 204
    assert (await client.delete(f"/v1/moi/cles-ssh/{cle['id']}")).status_code == 404


async def test_appareils_push(client):
    corps = {"jeton": "ExponentPushToken[abc]", "plateforme": "android", "nom": "Pixel"}
    r = await client.post("/v1/moi/appareils", json=corps)
    assert r.status_code == 201, r.text
    a = r.json()
    assert "jeton" not in a and a["plateforme"] == "android" and a["enregistreLe"]
    r = await client.post("/v1/moi/appareils", json={**corps, "nom": "Pixel 9"})
    assert r.json()["id"] == a["id"] and r.json()["nom"] == "Pixel 9"  # idempotent
    assert (await client.delete(f"/v1/moi/appareils/{a['id']}")).status_code == 204
    assert (await client.delete(f"/v1/moi/appareils/{a['id']}")).status_code == 404


async def test_mfa_actif_seulement_apres_un_code_valide(client):
    identifiants = {"email": "admin@synelia.cloud", "motDePasse": "Synelia!2026"}

    async def actif():
        return (await client.get("/v1/moi")).json()["utilisateur"]["mfaEnabled"]

    async def confirmer(code):
        r = await client.post("/v1/moi/mfa/confirmation", json={"code": code})
        return r.status_code

    async def enroler():
        r = await client.post("/v1/moi/mfa", json={"methode": "totp", "avecConfirmation": True})
        assert r.status_code == 201 and r.json()["aConfirmer"] is True, r.text
        return r.json()

    assert await confirmer("000000") == 409  # rien en attente
    premier = await enroler()
    bon = pyotp.TOTP(premier["secret"]).now()
    try:
        # Écran quitté ou code faux : la connexion reste au mot de passe seul.
        assert await confirmer(str((int(bon) + 1) % 1_000_000).zfill(6)) == 422
        assert await actif() is False
        r = await client.post("/v1/auth/connexion", json=identifiants)
        assert r.json()["mfaRequis"] is False

        assert await confirmer(bon) == 204
        assert await actif() is True
        assert await confirmer(bon) == 409  # déjà consommé

        # Un nouvel enrôlement abandonné laisse l'ancien secret et ses codes de secours en place.
        second = await enroler()
        defi = (await client.post("/v1/auth/connexion", json=identifiants)).json()["defiMfa"]
        for code, attendu in ((second["codesSecours"][0], 422), (premier["codesSecours"][0], 200)):
            r = await client.post("/v1/auth/mfa", json={"defiMfa": defi, "code": code})
            assert r.status_code == attendu, r.text
    finally:
        await client.delete("/v1/moi/mfa")
    # La désactivation efface aussi l'enrôlement en attente.
    assert await confirmer(pyotp.TOTP(second["secret"]).now()) == 409


async def test_session_mfa_se_rafraichit(client):
    """Le jeton rendu par `/auth/mfa` doit être celui de la session : sinon elle meurt à la
    première expiration de l'accès."""
    identifiants = {"email": "admin@synelia.cloud", "motDePasse": "Synelia!2026"}
    secret = (await client.post("/v1/moi/mfa", json={"methode": "totp"})).json()["secret"]
    try:
        defi = (await client.post("/v1/auth/connexion", json=identifiants)).json()["defiMfa"]
        r = await client.post(
            "/v1/auth/mfa", json={"defiMfa": defi, "code": pyotp.TOTP(secret).now()}
        )
        assert r.status_code == 200, r.text
        jeton = {"refreshToken": r.json()["refreshToken"]}
        r = await client.post("/v1/auth/rafraichir", json=jeton)
        assert r.status_code == 200, r.text
        assert r.json()["mfaRequis"] is False and r.json()["accessToken"]
        # La rotation s'applique aussi à ce jeton : il ne sert qu'une fois.
        assert (await client.post("/v1/auth/rafraichir", json=jeton)).status_code == 401
    finally:
        await client.delete("/v1/moi/mfa")
