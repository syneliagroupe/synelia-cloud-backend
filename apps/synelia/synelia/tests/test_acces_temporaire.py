"""L'équipe Synelia ouvre un accès temporaire avant de lire ou modifier les données d'un client."""

from datetime import timedelta

import pytest
from sqlalchemy import update
from synelia_db.modeles import SessionAuth
from synelia_db.session import fabrique
from synelia_kernel.config import reglages
from synelia_kernel.dates import maintenant
from synelia_testing import ouvrir_acces


async def _cliente(client, nom="Cliente Accès") -> tuple[str, dict[str, str]]:
    r = await client.post("/v1/organisations", json={"nom": nom, "pays": "CI"})
    assert r.status_code == 201, r.text
    return r.json()["id"], {"X-Organisation-Id": r.json()["id"]}


def _code(r) -> str:
    assert r.status_code == 403, r.text
    return r.json()["erreur"]["code"]


@pytest.mark.parametrize("chemin", ["/vms", "/membres", "/travaux", "/support/tickets", "/audit"])
async def test_les_donnees_d_un_client_demandent_un_acces(client, chemin):
    oid, h = await _cliente(client)
    assert _code(await client.get(f"/v1{chemin}", headers=h)) == "acces_temporaire_requis"
    await ouvrir_acces(client, oid, ecriture=False)
    r = await client.get(f"/v1{chemin}", headers=h)
    assert r.status_code == 200, r.text


async def test_l_acces_est_borne_au_client_au_temps_et_a_la_lecture(client):
    oid, h = await _cliente(client)
    _, autre = await _cliente(client, "Autre cliente")
    emprunt = await ouvrir_acces(client, oid, ecriture=False)
    assert _code(await client.get("/v1/vms", headers=autre)) == "acces_temporaire_requis"

    cle = {"nom": "ci", "portee": ["org.dashboard.view"]}
    r = await client.post("/v1/securite/cles-api", json=cle, headers=h)
    assert _code(r) == "acces_temporaire_lecture"
    # Rafraîchir la session d'emprunt ne l'élargit pas.
    r = await client.post("/v1/auth/rafraichir", json={"refreshToken": emprunt["refreshToken"]})
    assert r.status_code == 200, r.text
    r = await client.post("/v1/securite/cles-api", json=cle, headers=h)
    assert _code(r) == "acces_temporaire_lecture"
    await ouvrir_acces(client, oid)
    projet = {"nom": "Intervention"}
    r = await client.post("/v1/projets", json=projet, headers=h)
    assert r.status_code == 422, r.text  # l'écriture passe, le corps est incomplet

    async with fabrique()() as s:
        await s.execute(
            update(SessionAuth)
            .where(SessionAuth.emprunt.is_(True))
            .values(expire_le=maintenant() - timedelta(seconds=1))
        )
        await s.commit()
    assert _code(await client.get("/v1/vms", headers=h)) == "acces_temporaire_requis"

    r = await client.post(
        f"/v1/organisations/{oid}/emprunt-identite", json={"motif": "x", "dureeMin": 481}
    )
    assert r.status_code == 422


async def test_l_ouverture_est_au_journal_du_client(client):
    oid, h = await _cliente(client)
    await ouvrir_acces(client, oid, ecriture=False)
    evenements = (await client.get("/v1/audit", headers=h)).json()["donnees"]
    assert any(e["action"] == "organisation.emprunt_identite" for e in evenements)


async def test_choisir_un_client_demande_un_acces_et_ne_se_memorise_pas(client):
    maison = client.org_id
    oid, _ = await _cliente(client)
    corps = {"orgId": oid, "memoriser": True}
    r = await client.put("/v1/moi/organisation-active", json=corps)
    assert _code(r) == "acces_temporaire_requis"
    await ouvrir_acces(client, oid)
    r = await client.put("/v1/moi/organisation-active", json=corps)
    assert r.status_code == 200 and r.json()["organisationActive"] == oid
    assert (await client.connecter())["organisationActive"] == maison


async def test_une_seule_session_par_utilisateur_ne_ferme_pas_l_acces(client):
    oid, h = await _cliente(client)
    await ouvrir_acces(client, oid)
    r = await client.get("/v1/securite/politiques", headers=h)
    assert r.status_code == 200, r.text
    politiques = r.json()
    politiques["session"]["sessionUniqueParUtilisateur"] = True
    r = await client.put("/v1/securite/politiques", json=politiques, headers=h)
    assert r.status_code == 200, r.text
    r = await client.put("/v1/moi/organisation-active", json={"orgId": oid})
    assert r.status_code == 200, r.text
    assert (await client.get("/v1/vms", headers=h)).status_code == 200


async def test_l_espace_d_administration_se_passe_d_acces(client):
    oid, h = await _cliente(client)
    for chemin in (
        "/moi",
        "/organisations",
        f"/organisations/{oid}",
        f"/organisations/{oid}/synthese",
        f"/admin/organisations/{oid}/espaces",
        f"/admin/organisations/{oid}/membres",
        f"/admin/organisations/{oid}/tickets",
        "/admin/tickets",
        "/admin/travaux",
        "/admin/backends",
        "/admin/placements",
        "/admin/facturation/factures",
        "/admin/facturation/impayes",
        "/admin/audit",
        "/audit/integrite",
    ):
        r = await client.get(f"/v1{chemin}", headers=h)
        assert r.status_code == 200, f"{chemin} : {r.text}"
    r = await client.post(
        f"/v1/organisations/{oid}/suspension",
        params={"confirmation": "Cliente Accès"},
        json={"motif": "impayés"},
        headers=h,
    )
    assert r.status_code == 200, r.text


async def test_un_jeton_plateforme_suit_son_auteur(client):
    oid, h = await _cliente(client)
    r = await client.post("/v1/admin/jetons", json={"nom": "s", "portee": ["sso.configure"]})
    h |= {"Authorization": "", "X-Api-Key": r.json()["secret"]}
    r = await client.get("/v1/securite/cles-api", headers=h)
    assert _code(r) == "acces_temporaire_requis"
    await ouvrir_acces(client, oid)
    assert (await client.get("/v1/securite/cles-api", headers=h)).status_code == 200


async def test_le_reglage_rend_l_entree_directe(client, monkeypatch):
    _, h = await _cliente(client)
    monkeypatch.setattr(reglages(), "acces_temporaire_requis", False)
    assert (await client.get("/v1/vms", headers=h)).status_code == 200


async def test_un_client_n_est_pas_concerne(client_org):
    assert (await client_org.get("/v1/vms")).status_code == 200


async def test_un_acces_en_lecture_ne_revele_pas_les_secrets(client):
    oid, h = await _cliente(client)
    chemins = (
        "/projets/x/variables",
        "/projets/x/services/x/identifiants",
        "/bases/x/identifiants",
        "/kubernetes/x/kubeconfig",
        "/web/sites/x/identifiants-admin",
        "/web/drive/x/identifiants-admin",
    )
    await ouvrir_acces(client, oid, ecriture=False)
    for c in chemins:
        assert _code(await client.get(f"/v1{c}", headers=h)) == "acces_temporaire_lecture", c
    await ouvrir_acces(client, oid)
    for c in chemins:
        assert (await client.get(f"/v1{c}", headers=h)).status_code == 404, c


async def test_un_acces_temporaire_ne_laisse_pas_d_acces_permanent(client):
    oid, h = await _cliente(client)
    await ouvrir_acces(client, oid)
    moi = (await client.get("/v1/moi")).json()
    moi = moi.get("utilisateur", moi)
    for chemin, corps in (
        ("/securite/cles-api", {"nom": "ci", "portee": ["org.dashboard.view"]}),
        ("/securite/cles-api/x/rotation", {}),
        ("/membres", {"userId": moi["id"], "role": "org_admin", "scopeType": "org"}),
        ("/invitations", {"email": moi["email"], "role": "org_admin", "scopeType": "org"}),
    ):
        assert _code(await client.post(f"/v1{chemin}", json=corps, headers=h)) == (
            "reserve_aux_membres"
        ), chemin
    # Chez soi, rien ne change.
    corps = {"nom": "ci", "portee": ["org.dashboard.view"]}
    assert (await client.post("/v1/securite/cles-api", json=corps)).status_code == 201
