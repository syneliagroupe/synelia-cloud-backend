"""RBAC vu d'un compte CLIENT réel (`client_org`, rôle `org_admin`) — jamais admin.

Motif : l'admin plateforme court-circuite `rbac.autorise` (`ctx.principal.
est_admin_plateforme`), donc un endpoint cassé pour un rôle réel restait vert tant que
la suite tournait en `super_admin`. Ce fichier verrouille les deux côtés : le client
passe sur ses chemins, se fait refuser là où c'est l'équipe Synelia."""


async def test_client_accede_a_ses_chemins(client_org):
    for chemin in (
        "/v1/espaces",
        "/v1/vms",
        "/v1/web/hebergements",
        "/v1/web/domaines",
        "/v1/web/dns",
        "/v1/web/emails",
        "/v1/web/ssl",
        "/v1/web/backup",
        "/v1/web/bases",
        "/v1/audit",
        "/v1/anomalies",
        "/v1/attestations",
        "/v1/moi",
    ):
        r = await client_org.get(chemin)
        assert r.status_code == 200, (chemin, r.status_code, r.text)


async def test_client_refuse_sur_admin(client_org):
    for chemin in ("/v1/admin/capacite", "/v1/admin/espaces", "/v1/admin/sante"):
        r = await client_org.get(chemin)
        assert r.status_code == 403, (chemin, r.status_code, r.text)
        assert r.json()["erreur"]["code"] == "interdit"


async def test_client_ne_voit_pas_les_ressources_plateforme(client_org):
    # L'espace partagé `vps-zone` (infrastructure Synelia) n'apparaît jamais côté client.
    r = await client_org.get("/v1/espaces")
    assert r.status_code == 200
    assert all(e["code"] != "vps-zone" for e in r.json()["donnees"])


async def test_role_actif_est_org_admin(client_org):
    r = await client_org.get("/v1/moi")
    assert r.status_code == 200
    assert r.json()["roleActif"] == "org_admin"
    assert r.json()["utilisateur"]["email"] == "org-admin@test-client.ci"


async def test_lecture_seule_ne_touche_pas_aux_travaux(client_org):
    """Un membre en lecture seule suit les travaux sans pouvoir les relancer, annuler ou purger."""
    from synelia_testing import inscrire_et_verifier

    from synelia.modules.bases.tests.test_bases import _espace

    vm = {"nom": "panne-creation-rbac", "imageId": "ubuntu-24.04"}
    vm |= {"espaceId": await _espace(client_org), "vcpu": 2, "ramGo": 4, "diskGo": 40}
    travail = (await client_org.post("/v1/vms", json=vm)).json()
    assert travail["statut"] == "rolled_back", travail

    lecteur = await inscrire_et_verifier(
        client_org, "lecteur@test-client.ci", "Lecteur", "Lecteur!2026"
    )
    r = await client_org.post(
        "/v1/membres",
        json={"userId": lecteur["utilisateur"]["id"], "role": "read_only", "scopeType": "org"},
    )
    assert r.status_code == 201, r.text
    entetes = {"Authorization": f"Bearer {lecteur['accessToken']}"}
    chemin = f"/v1/travaux/{travail['id']}"

    assert (await client_org.get(chemin, headers=entetes)).status_code == 200
    for refuse in (
        await client_org.post(f"{chemin}/relance", headers=entetes),
        await client_org.post(f"{chemin}/annulation", headers=entetes),
        await client_org.delete(chemin, params={"confirmation": travail["id"]}, headers=entetes),
    ):
        assert refuse.status_code == 403, refuse.text
        assert "org_admin" in refuse.json()["rolesRequis"]

    r = await client_org.post(f"{chemin}/relance")
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
