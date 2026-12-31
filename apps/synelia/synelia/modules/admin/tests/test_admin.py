"""Module admin (super admin — pilotage / infrastructure / exploitation / clients)."""

import datetime
import re

from synelia_kernel import courriel
from synelia_testing import ouvrir_acces

MAINTENANT = datetime.datetime.now(datetime.UTC).isoformat()


async def _creer_membre(client, email="support.ci@synelia.cloud"):
    r = await client.post(
        "/v1/admin/equipe",
        json={
            "nom": "Awa S.",
            "email": email,
            "role": "platform_operator",
            "equipe": "Plateforme",
            "privilegie": True,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _creer_ticket(client):
    r = await client.post(
        "/v1/support/tickets",
        json={
            "sujet": "Latence élevée",
            "gravite": "majeure",
            "contenu": "Les VM répondent lentement.",
            "service": "VM",
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _creer_lead(client):
    r = await client.post(
        "/v1/public/contact",
        json={
            "nom": "Koffi D.",
            "email": "koffi@demo.ci",
            "sujet": "commercial",
            "message": "Devis cloud.",
            "organisation": "Demo SA",
        },
    )
    assert r.status_code == 201, r.text
    return r


# ── pilotage ─────────────────────────────────────────────────────────────


async def test_audit_plateforme(client):
    r = await client.get("/v1/admin/audit")
    assert r.status_code == 200, r.text
    assert "pagination" in r.json()


async def test_audit_plateforme_filtre_depuis_jusqua(client):
    # `depuis`/`jusqua` doivent être lus depuis la valeur passée en requête, pas depuis
    # l'horloge serveur — régression : le filtre comparait `Audit.date` à `maintenant()`
    # quelle que soit la date demandée, donc `depuis` dans le passé ne renvoyait rien et
    # `jusqua` dans le passé renvoyait tout.
    await _creer_lead(client)  # garantit au moins une entrée d'audit récente
    r = await client.get("/v1/admin/audit?depuis=2020-01-01T00:00:00Z")
    assert r.status_code == 200, r.text
    assert r.json()["pagination"]["total"] >= 1

    r = await client.get("/v1/admin/audit?jusqua=2020-01-01T00:00:00Z")
    assert r.status_code == 200, r.text
    assert r.json()["pagination"]["total"] == 0


async def test_travaux_plateforme(client):
    r = await client.get("/v1/admin/travaux")
    assert r.status_code == 200, r.text
    assert "pagination" in r.json()


async def test_tableau_de_bord_plateforme(client):
    r = await client.get("/v1/admin/tableau-de-bord")
    assert r.status_code == 200, r.text
    corps = r.json()
    assert "tenantsActifs" in corps and "espacesTotal" in corps


async def test_sante_plateforme(client):
    r = await client.get("/v1/admin/sante")
    assert r.status_code == 200, r.text
    assert "backends" in r.json() and "filesProvisioning" in r.json()
    from synelia_testing import sur_lab_reel

    if sur_lab_reel():
        # Sur lab réel, l'intégration OpenStack doit être vérifiée `ok` (appel Nova
        # réel), jamais un « ok » figé ni une panne silencieuse.
        integrations = {i["nom"]: i["statut"] for i in r.json().get("integrations", [])}
        if "OpenStack" in integrations:
            assert integrations["OpenStack"] == "ok", integrations


async def test_sites_physiques(client):
    r = await client.get("/v1/admin/sites")
    assert r.status_code == 200, r.text
    assert any(s["code"] == "ABJ" for s in r.json())


# ── infrastructure ───────────────────────────────────────────────────────


async def test_backends_cycle(client):
    r = await client.get("/v1/admin/backends")
    assert r.status_code == 200, r.text
    backends = r.json()["donnees"]
    assert len(backends) >= 1
    bid = backends[0]["id"]

    r = await client.get(f"/v1/admin/backends/{bid}")
    assert r.status_code == 200 and r.json()["id"] == bid

    r = await client.patch(f"/v1/admin/backends/{bid}", json={"statut": "maintenance"})
    assert r.status_code == 200 and r.json()["statut"] == "maintenance"

    r = await client.patch(f"/v1/admin/backends/{bid}", json={"statut": "en_ligne"})
    assert r.status_code == 200


async def test_capacite(client):
    r = await client.get("/v1/admin/capacite")
    assert r.status_code == 200, r.text
    assert "backends" in r.json() and "capaciteParSite" in r.json()
    from synelia_testing import connexion_lab, sur_lab_reel

    if sur_lab_reel():
        # La capacité `backend-abj` doit refléter les hyperviseurs Nova réels, pas les
        # valeurs de secours de l'amorçage (hosts=24) : preuve d'un appel amont réel.
        c = connexion_lab()
        assert c is not None, "lab réel injoignable"
        stats = c.compute.get("/os-hypervisors/statistics")
        stats.raise_for_status()
        vrais_hosts = int(stats.json()["hypervisor_statistics"]["count"])
        backends = {b["id"]: b for b in r.json()["backends"]}
        assert "backend-abj" in backends
        assert backends["backend-abj"]["hosts"] == vrais_hosts, (
            f"capacité figée (hosts={backends['backend-abj']['hosts']}) "
            f"alors que Nova rapporte {vrais_hosts} hyperviseurs"
        )


async def test_placements(client):
    r = await client.get("/v1/admin/backends")
    backends = r.json()["donnees"]
    assert len(backends) >= 1
    bid = backends[0]["id"]
    r = await client.put(
        "/v1/admin/placements",
        json={
            "placements": [
                {"id": "pl-demo-abj-1", "espaceId": "demo-abj", "backendId": bid, "percent": 100}
            ]
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()[0]["percent"] == 100

    r = await client.get("/v1/admin/placements")
    assert r.status_code == 200, r.text
    assert any(p["percent"] == 100 for p in r.json())


async def test_marketplace_campagnes_cycle(client):
    r = await client.get("/v1/admin/marketplace/campagnes")
    assert r.status_code == 200, r.text

    r = await client.post(
        "/v1/admin/marketplace/campagnes",
        json={
            "nom": "Maj VM 1",
            "catalogSlug": "vm",
            "versionCible": "2.1.0",
            "fenetre": "2026-02-01T00:00:00Z",
            "strategie": "par_vagues",
            "instances": [],
        },
    )
    assert r.status_code == 201, r.text
    cid = r.json()["id"]

    r = await client.post(f"/v1/admin/marketplace/campagnes/{cid}/suspension")
    assert r.status_code == 202, r.text
    assert r.json()["type"] == "admin.suspension" and r.json()["statut"] == "done"

    # Rien ne met à jour les instances : le lancement est refusé, la campagne ne bouge pas.
    r = await client.post(f"/v1/admin/marketplace/campagnes/{cid}/lancement")
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte", r.text
    c = next(
        c
        for c in (await client.get("/v1/admin/marketplace/campagnes")).json()["donnees"]
        if c["id"] == cid
    )
    assert c["statut"] == "suspendue" and c["faites"] == 0


async def test_marketplace_instances(client):
    r = await client.get("/v1/admin/marketplace/instances")
    assert r.status_code == 200, r.text
    assert "pagination" in r.json()


async def test_migration_campagnes_cycle(client):
    r = await client.get("/v1/admin/migration/campagnes")
    assert r.status_code == 200, r.text

    r = await client.post(
        "/v1/admin/migration/campagnes",
        json={
            "nom": "Mig ABJ→GBM",
            "backendSource": "backend-abj",
            "backendCible": "backend-gbm",
            "ressources": [],
            "fenetre": "2026-03-01T00:00:00Z",
            "notifierClients": True,
        },
    )
    assert r.status_code == 201, r.text
    cid = r.json()["id"]

    r = await client.post(f"/v1/admin/migration/campagnes/{cid}/suspension")
    assert r.status_code == 202, r.text

    r = await client.post(f"/v1/admin/migration/campagnes/{cid}/lancement")
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte", r.text

    r = await client.post(
        f"/v1/admin/migration/campagnes/{cid}/rollback", params={"confirmation": "Mig ABJ→GBM"}
    )
    assert r.status_code == 202, r.text
    assert r.json()["type"] == "admin.migration.rollback" and r.json()["statut"] == "done"
    r = await client.get("/v1/admin/migration/campagnes")
    mig = next(c for c in r.json()["donnees"] if c["id"] == cid)
    assert mig["statut"] == "planifiee" and mig["migrees"] == 0


async def test_migration_campagne_replanifiee(client):
    corps = {"nom": "Vague 3", "backendSource": "a", "backendCible": "b", "fenetre": "Samedi 22h"}
    r = await client.post("/v1/admin/migration/campagnes", json=corps)
    url = f"/v1/admin/migration/campagnes/{r.json()['id']}"
    assert (await client.post(f"{url}/suspension")).status_code == 202

    r = await client.patch(url, json={"fenetre": "Dimanche 02h", "statut": "planifiee"})
    assert r.status_code == 200, r.text
    c = r.json()
    assert (c["nom"], c["fenetre"], c["statut"]) == ("Vague 3", "Dimanche 02h", "planifiee")

    assert (await client.patch(url, json={"fenetre": " "})).status_code == 422
    assert (await client.patch(url, json={"statut": "terminee"})).status_code == 422
    assert (await client.patch(f"{url}x", json={})).status_code == 404


async def test_migration_campagne_en_cours_non_replanifiable(client):
    from synelia_db.modeles import Ressource
    from synelia_db.session import fabrique

    corps = {"nom": "Vague 4", "backendSource": "a", "backendCible": "b", "fenetre": "Samedi 22h"}
    cid = (await client.post("/v1/admin/migration/campagnes", json=corps)).json()["id"]
    async with fabrique()() as s:
        ligne = await s.get(Ressource, cid)
        ligne.donnees = {**ligne.donnees, "statut": "en_cours"}
        await s.commit()
    r = await client.patch(f"/v1/admin/migration/campagnes/{cid}", json={"fenetre": "Dimanche"})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "etat_invalide", r.text


async def test_conformite(client):
    r = await client.get("/v1/admin/conformite")
    assert r.status_code == 200, r.text
    assert r.json()["referentiels"] == []


async def test_fenetres_patching_cycle(client):
    r = await client.get("/v1/admin/conformite/fenetres-patching")
    assert r.status_code == 200, r.text

    r = await client.post(
        "/v1/admin/conformite/fenetres-patching",
        json={
            "libelle": "Fenêtre mensuelle",
            "perimetre": "Socle Linux",
            "debut": MAINTENANT,
            "dureeMin": 60,
            "recurrence": "mensuelle",
            "impactClient": "Aucune",
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["statut"] == "planifiee"


async def test_tests_restauration(client):
    r = await client.post(
        "/v1/admin/conformite/tests-restauration",
        json={"perimetre": "toutes", "echantillonPct": 10.0},
    )
    assert r.status_code == 202, r.text


# ── exploitation ─────────────────────────────────────────────────────────


async def test_equipe_cycle(client):
    r = await client.get("/v1/admin/equipe")
    assert r.status_code == 200, r.text

    membre = await _creer_membre(client)
    mid = membre["id"]

    r = await client.patch(
        f"/v1/admin/equipe/{mid}", json={"role": "org_admin", "equipe": "Support"}
    )
    assert r.status_code == 200 and r.json()["role"] == "org_admin"

    r = await client.get(f"/v1/admin/equipe/{mid}/elevation")
    assert r.status_code == 200, r.text

    r = await client.post(
        f"/v1/admin/equipe/{mid}/elevation",
        json={"role": "platform_operator", "motif": "Incident", "dureeMin": 120},
    )
    assert r.status_code == 201, r.text
    assert r.json()["actif"] is True

    r = await client.delete(f"/v1/admin/equipe/{mid}/elevation")
    assert r.status_code == 204

    r = await client.delete(f"/v1/admin/equipe/{mid}")
    assert r.status_code == 204


async def test_equipe_ne_pas_perdre_le_dernier_super_admin(client):
    membres = (await client.get("/v1/admin/equipe")).json()["donnees"]
    supers = [x["id"] for x in membres if x["role"] == "super_admin"]
    assert len(supers) == 1
    url = f"/v1/admin/equipe/{supers[0]}"
    for r in (
        await client.delete(url),
        await client.patch(url, json={"role": "platform_operator"}),
    ):
        assert r.status_code == 409 and r.json()["erreur"]["code"] == "dernier_super_admin"
    r = await client.patch(url, json={"role": "super_admin", "equipe": "Direction"})
    assert r.status_code == 200, r.text


async def test_equipe_invitation_puis_depart(client, monkeypatch):
    """Le nouveau membre choisit son mot de passe par le lien reçu ; son départ coupe tout."""
    boite = []
    monkeypatch.setenv(courriel.ENV_HOTE, "smtp.invalid")
    monkeypatch.setenv(courriel.ENV_UTILISATEUR, "test@invalid")
    monkeypatch.setattr(courriel, "_envoyer_bloquant", lambda *a: boite.append(a))
    membre = await _creer_membre(client, "depart.ci@synelia.cloud")
    assert [a[0] for a in boite] == ["depart.ci@synelia.cloud"]
    jeton = re.search(r"jeton=([\w-]+)", boite[0][2]).group(1)
    r = await client.post(
        "/v1/auth/mot-de-passe/reinitialiser",
        json={"jeton": jeton, "motDePasse": "Un-Mot-De-Passe!2026"},
    )
    assert r.status_code == 200, r.text
    acces = {"Authorization": f"Bearer {r.json()['accessToken']}"}
    r = await client.get("/v1/admin/tickets", headers=acces)
    assert r.status_code == 200, r.text

    r = await client.post(
        f"/v1/admin/equipe/{membre['id']}/elevation",
        json={"role": "super_admin", "motif": "Trop long", "dureeMin": 481},
    )
    assert r.status_code == 422, r.text

    r = await client.delete(f"/v1/admin/equipe/{membre['id']}")
    assert r.status_code == 204
    r = await client.get("/v1/moi", headers=acces)
    assert r.status_code == 401, r.text


async def test_ia_un_modele_par_ligne(client):
    await client.get("/v1/ia/modeles")
    slugs = [x["slug"] for x in (await client.get("/v1/admin/ia")).json()["modeles"]]
    assert slugs and len(slugs) == len(set(slugs))


async def test_leads_cycle(client):
    r = await client.get("/v1/admin/leads")
    assert r.status_code == 200, r.text

    await _creer_lead(client)
    r = await client.get("/v1/admin/leads")
    donnees = r.json()["donnees"]
    assert len(donnees) >= 1
    lead = donnees[0]

    r = await client.patch(
        f"/v1/admin/leads/{lead['id']}", json={"statut": "qualifie", "assigneA": "support"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["statut"] == "qualifie"


async def test_incidents_cycle(client):
    r = await client.get("/v1/admin/statut/incidents")
    assert r.status_code == 200, r.text

    r = await client.post(
        "/v1/admin/statut/incidents",
        json={
            "titre": "Panne réseau",
            "gravite": "majeur",
            "services": ["Réseau"],
            "sites": ["ABJ"],
            "message": "Perturbation détectée.",
        },
    )
    assert r.status_code == 201, r.text
    iid = r.json()["id"]

    r = await client.post(
        f"/v1/admin/statut/incidents/{iid}",
        json={"texte": "Rétablissement en cours.", "statut": "surveille"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["statut"] == "surveille"


async def test_statut_services(client):
    r = await client.put(
        "/v1/admin/statut/services",
        json={
            "services": [
                {
                    "nom": "Compute",
                    "categorie": "Compute",
                    "etats": {"ABJ": "operationnel", "GBM": "operationnel"},
                    "uptime90j": 99.9,
                }
            ]
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()[0]["nom"] == "Compute"

    r = await client.get("/v1/admin/statut/services")
    assert r.status_code == 200, r.text
    assert r.json()[0]["nom"] == "Compute"


async def test_tickets_cycle(client):
    r = await client.get("/v1/admin/tickets")
    assert r.status_code == 200, r.text

    ticket = await _creer_ticket(client)
    tid = ticket["id"]

    r = await client.patch(
        f"/v1/admin/tickets/{tid}", json={"statut": "en_cours", "gravite": "critique"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["statut"] == "en_cours"

    r = await client.post(
        f"/v1/admin/tickets/{tid}/messages", json={"contenu": "Nous investiguons."}
    )
    assert r.status_code == 201, r.text


async def test_ticket_interne_ou_pour_un_client(client):
    """Interne : jamais chez un client, même si l'opérateur est en train de le regarder."""
    synelia = client.org_id
    r = await client.post("/v1/organisations", json={"nom": "Cliente SA", "pays": "CI"})
    assert r.status_code == 201, r.text
    cliente = r.json()["id"]
    corps = {"sujet": "Travail bloqué", "gravite": "majeure", "contenu": "Étape 3 en échec."}

    vue_cliente = {"X-Organisation-Id": cliente}
    r = await client.post(
        "/v1/admin/tickets", json={**corps, "ressourcesLiees": ["job-1"]}, headers=vue_cliente
    )
    assert r.status_code == 201, r.text
    interne = r.json()
    assert interne["orgId"] == synelia and interne["ressourcesLiees"] == ["job-1"]
    assert interne["messages"][0]["role"] == "synelia" and interne["slaRestantMin"] > 0

    r = await client.post("/v1/admin/tickets", json={**corps, "orgId": cliente})
    assert r.status_code == 201 and r.json()["orgId"] == cliente, r.text
    await ouvrir_acces(client, cliente)
    vus = (await client.get("/v1/support/tickets", headers=vue_cliente)).json()["donnees"]
    assert [t["id"] for t in vus] == [r.json()["id"]]

    r = await client.post("/v1/admin/tickets", json={**corps, "orgId": "inconnue"})
    assert r.status_code == 404, r.text
    r = await client.post("/v1/admin/tickets", json={**corps, "sujet": " "})
    assert r.status_code == 422, r.text


# ── clients ──────────────────────────────────────────────────────────────


async def test_notifier_organisation(client):
    org_id = client.org_id
    r = await client.post(
        f"/v1/admin/organisations/{org_id}/notification",
        json={
            "sujet": "Maintenance planifiée",
            "message": "Maintenance dimanche.",
            "canaux": ["portail"],
            "roles": ["org_admin"],
        },
    )
    assert r.status_code == 200, r.text
    assert "destinataires" in r.json()


async def test_membres_d_une_organisation_dont_l_adresse_n_est_pas_verifiee(client):
    r = await client.post(
        "/v1/auth/inscription",
        json={
            "email": "neuf@client.example",
            "nom": "Neuf",
            "motDePasse": "Inscription!2026",
            "organisation": {"nom": "Organisation neuve", "pays": "CI"},
            "accepteConditions": True,
        },
    )
    assert r.status_code < 300, r.text
    orgs = (await client.get("/v1/organisations")).json()["donnees"]
    oid = next(o["id"] for o in orgs if o["nom"] == "Organisation neuve")
    r = await client.get(f"/v1/admin/organisations/{oid}/membres")
    assert r.status_code == 200, r.text
    assert [x["utilisateur"]["statut"] for x in r.json()] == ["invite"]
