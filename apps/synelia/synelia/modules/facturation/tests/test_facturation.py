"""Facturation : estimation, consommation, factures, paiement, prépayé, SLA, souscriptions, devis."""

from datetime import UTC, date, datetime, timedelta


async def _espace(client) -> str:
    existants = (await client.get("/v1/espaces")).json()["donnees"]
    for e in existants:
        if e["code"] == "demo-abj":
            return e["id"]
    r = await client.post(
        "/v1/espaces",
        json={
            "code": "demo-abj",
            "offerId": "offre-espace-pro",
            "site": "ABJ",
            "cidr": "10.10.0.0/16",
            "quota": {"vcpu": 16, "ramGo": 64, "stockageTo": 2},
        },
    )
    assert r.status_code == 202, r.text
    return (await client.get("/v1/espaces")).json()["donnees"][0]["id"]


async def test_consommation_couvre_volumes_lb_et_web_cloud(client):
    """Régression : un volume Cinder, un load balancer Octavia et une VM d'hébergement Web
    Cloud sont de vraies ressources OpenStack — elles doivent alourdir la facture, pas
    disparaître dans un angle mort de la métrologie."""
    espace_id = await _espace(client)
    total_avant = (
        await client.get("/v1/facturation/consommation", params={"periode": "2026-08"})
    ).json()["total"]

    r = await client.post(
        "/v1/volumes",
        json={
            "espaceId": espace_id,
            "nom": "data-conso",
            "tailleGo": 100,
            "classe": "ssd",
            "chiffre": True,
        },
    )
    assert r.status_code == 202, r.text
    total_apres_volume = (
        await client.get("/v1/facturation/consommation", params={"periode": "2026-08"})
    ).json()["total"]
    assert total_apres_volume > total_avant, "un volume Cinder doit être facturé"

    r = await client.post(
        "/v1/load-balancers",
        json={
            "espaceId": espace_id,
            "nom": "lb-conso",
            "layer": "l7",
            "exposure": "public",
            "algo": "round_robin",
            "listeners": [{"protocole": "http", "port": 80}],
        },
    )
    assert r.status_code == 202, r.text
    total_apres_lb = (
        await client.get("/v1/facturation/consommation", params={"periode": "2026-08"})
    ).json()["total"]
    assert total_apres_lb > total_apres_volume, "un load balancer doit être facturé"

    from synelia_testing import enregistrer_domaine

    await enregistrer_domaine(client, "conso-web.test")
    r = await client.post(
        "/v1/web/hebergements",
        json={"palier": "pro", "site": "ABJ", "domaine": "conso-web.test"},
    )
    assert r.status_code == 202, r.text
    total_apres_web = (
        await client.get("/v1/facturation/consommation", params={"periode": "2026-08"})
    ).json()["total"]
    assert total_apres_web > total_apres_lb, "une VM d'hébergement Web Cloud doit être facturée"


async def test_offre_souscrite_dans_la_facture(client):
    """L'abonnement réel de l'organisation (`tenantPlan` → code d'une Offre du catalogue)
    doit apparaître comme ligne de base sur la facture, en plus de la consommation."""
    r = await client.get("/v1/admin/catalogue/offres", params={"categorie": "espace_cloud"})
    assert r.status_code == 200, r.text
    codes = {o["code"]: o for o in r.json()["donnees"]}
    assert "espace-pro" in codes

    r = await client.patch(f"/v1/organisations/{client.org_id}", json={"tenantPlan": "espace-pro"})
    assert r.status_code == 200 and r.json()["tenantPlan"] == "espace-pro"

    r = await client.post("/v1/admin/facturation/cycle", json={"periode": "2026-10"})
    assert r.status_code == 202, r.text

    r = await client.get("/v1/admin/facturation/cycles", params={"periode": "2026-10"})
    assert r.status_code == 200, r.text
    cycle = r.json()["donnees"][0]
    assert cycle["statut"] == "termine"
    assert cycle["facturesEmises"] >= 1
    assert cycle["montantTotal"] > 0

    r = await client.get(
        "/v1/admin/facturation/factures",
        params={"orgId": client.org_id, "periode": "2026-09"},
    )
    assert r.status_code == 200, r.text
    factures = r.json()["donnees"]
    assert len(factures) == 1, r.text
    lignes = factures[0]["lignes"]
    assert any(ligne["libelle"].startswith("Abonnement Espace Pro") for ligne in lignes)
    assert any("consommation" in ligne["libelle"].lower() for ligne in lignes)
    assert factures[0]["sousTotal"] == sum(ligne["total"] for ligne in lignes)


async def test_cycle_ne_refacture_pas_un_mois_deja_facture(client):
    """La démo porte déjà une facture d'août : le cycle de septembre n'en ajoute pas."""
    r = await client.post("/v1/admin/facturation/cycle", json={"periode": "2026-09"})
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    r = await client.get(
        "/v1/admin/facturation/factures", params={"orgId": client.org_id, "periode": "2026-08"}
    )
    assert [f["id"] for f in r.json()["donnees"]] == ["facture-demo"]


async def test_estimation(client):
    r = await client.post(
        "/v1/facturation/estimation",
        json={"type": "vm", "quantite": 1, "specification": {"vcpu": 2, "ramGo": 4, "diskGo": 40}},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["devise"] == "XOF" and body["totalMensuel"] > 0


async def test_consommation(client):
    r = await client.get("/v1/facturation/consommation?periode=2026-08")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "periode" in body and "jours" in body


async def test_consommation_avant_creation_espace(client):
    # L'espace de démo est créé "maintenant" (au démarrage du test) : une période
    # antérieure au mois courant est donc entièrement avant sa création et ne doit
    # fabriquer aucune consommation, même si le snapshot courant des VM est non nul.
    mois_precedent = (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    r = await client.get(f"/v1/espaces/espace-demo-abj/consommation?periode={mois_precedent}")
    assert r.status_code == 200, r.text
    jours = r.json()["jours"]
    assert jours, "la période devrait contenir des jours"
    assert all(j["montant"] == 0 and j["vcpuHeures"] == 0 for j in jours)
    assert r.json()["total"] == 0


async def test_consommation_exclut_vm_en_erreur(client):
    """Une VM au statut 'error' (provisionnement échoué) ne doit pas être facturée."""
    from synelia_contract import modeles as m
    from synelia_db.modeles import Ressource
    from synelia_db.session import session as db_session
    from synelia_kernel.ids import nouvel_id

    hardware = m.MateielVirtuel(scsiControllers=1, nics=1, usb=False, secureBoot=False)

    def _vm(nom: str, statut: str) -> m.Vm:
        return m.Vm(
            id=nouvel_id(),
            espaceId="espace-test",
            nom=nom,
            os="ubuntu-24.04",
            vcpu=4,
            ramGo=8,
            diskGo=100,
            ips=[],
            statut=statut,
            hardware=hardware,
            site="ABJ",
        )

    en_cours = _vm("vm-running", "running")
    en_erreur = _vm("vm-erreur", "error")

    periode = date.today().strftime("%Y-%m")
    avant = (await client.get(f"/v1/facturation/consommation?periode={periode}")).json()["jours"][0]

    async with db_session() as s:
        for vm in (en_cours, en_erreur):
            s.add(
                Ressource(
                    id=vm.id,
                    org_id=client.org_id,
                    type="vm",
                    nom=vm.nom,
                    statut=vm.statut,
                    donnees=vm.model_dump(mode="json"),
                )
            )
        await s.commit()

    r = await client.get(f"/v1/facturation/consommation?periode={periode}")
    assert r.status_code == 200, r.text
    apres = r.json()["jours"][0]
    # Seule la VM "running" doit alourdir la consommation ; la VM "error" est ignorée.
    assert apres["vcpuHeures"] - avant["vcpuHeures"] == en_cours.vcpu * 24
    assert apres["ramGoHeures"] - avant["ramGoHeures"] == en_cours.ramGo * 24


async def test_consommation_export(client):
    r = await client.post(
        "/v1/facturation/consommation/export", json={"periode": "2026-08", "format": "csv"}
    )
    assert r.status_code == 202, r.text
    url = r.json()["url"]
    assert "url" in r.json()

    # Avant correctif : aucun exécuteur `facturation.export` n'existait, et
    # `GET /travaux/{id}/export` n'existait pas du tout — l'URL rendue par l'API ne menait
    # jamais nulle part. On vérifie maintenant que le fichier est réellement produit et
    # téléchargeable.
    travail_id = url.split("/")[3]
    r = await client.get(f"/v1/travaux/{travail_id}")
    assert r.status_code == 200 and r.json()["statut"] == "done", r.text

    r = await client.get(url)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert b"date" in r.content and b"montant" in r.content


def _simuler(monkeypatch) -> None:
    from synelia_kernel.config import reglages

    monkeypatch.delenv("PAYSTACK_SECRET_KEY", raising=False)
    monkeypatch.setattr(reglages(), "simuler_socles", True)


async def _ecritures(org_id: str) -> list[tuple[str, int]]:
    from sqlalchemy import select
    from synelia_db.modeles import Ressource
    from synelia_db.session import fabrique

    async with fabrique()() as s:
        q = select(Ressource.donnees).where(
            Ressource.type == "ecriture", Ressource.org_id == org_id
        )
        return sorted((d["type"], d["montant"]) for d in (await s.execute(q)).scalars())


async def test_factures(client, monkeypatch):
    r = await client.get("/v1/facturation/factures")
    assert r.status_code == 200, r.text
    factures = r.json()["donnees"]
    assert len(factures) == 1 and factures[0]["statut"] == "emise"
    fid = factures[0]["id"]

    r = await client.get(f"/v1/facturation/factures/{fid}")
    assert r.status_code == 200 and r.json()["numero"] == "SYN-2026-000001"

    r = await client.get(f"/v1/facturation/factures/{fid}/pdf")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert r.content.startswith(b"%PDF")

    # Rien n'est encaissé par cette route : elle ne solde une facture que dans la démo simulée.
    r = await client.post(f"/v1/facturation/factures/{fid}/paiement", json={"moyenId": "moyen-x"})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "paiement_en_ligne_requis"
    r = await client.get(f"/v1/facturation/factures/{fid}")
    assert r.json()["statut"] == "emise"

    _simuler(monkeypatch)
    r = await client.post(f"/v1/facturation/factures/{fid}/paiement", json={"moyenId": "moyen-x"})
    assert r.status_code == 200, r.text
    assert r.json()["statut"] == "payee"

    r = await client.post(f"/v1/facturation/factures/{fid}/paiement", json={"moyenId": "moyen-x"})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "facture_deja_payee"


async def test_moyens_paiement(client):
    r = await client.post(
        "/v1/facturation/moyens-paiement",
        json={"type": "carte", "numero": "4242424242424242", "defaut": True},
    )
    assert r.status_code == 201, r.text
    mid = r.json()["id"]
    r = await client.get("/v1/facturation/moyens-paiement")
    assert r.status_code == 200 and len(r.json()) == 1
    r = await client.patch(f"/v1/facturation/moyens-paiement/{mid}", json={"libelle": "Visa Pro"})
    assert r.status_code == 200 and r.json()["libelle"] == "Visa Pro"
    r = await client.delete(f"/v1/facturation/moyens-paiement/{mid}")
    assert r.status_code == 204


async def test_prepaye_rechargement(client, monkeypatch):
    corps = {"montant": 25000, "moyenId": "moyen-x"}
    r = await client.post("/v1/facturation/prepaye/rechargement", json=corps)
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "paiement_en_ligne_requis"
    assert await _ecritures(client.org_id) == []

    _simuler(monkeypatch)
    r = await client.post("/v1/facturation/prepaye/rechargement", json=corps)
    assert r.status_code == 200, r.text
    assert r.json()["statut"] == "credite" and r.json()["solde"] == 25000


async def test_sla(client):
    periode = f"{datetime.now(UTC):%Y-%m}"
    r = await client.get("/v1/facturation/sla")
    assert r.status_code == 200 and len(r.json()["engagements"]) == 3

    # Aucune opération mesurée sur 30 jours pour cette organisation : `sla_engagements`
    # considère l'engagement respecté (pas de manquement constaté) — la réclamation doit
    # être refusée, pas créditée à l'aveugle (fraude interne triviale sinon).
    r = await client.post(
        "/v1/facturation/sla/reclamations",
        json={"periode": periode, "composant": "compute", "motif": "Coupure 2h"},
    )
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "sla_non_manque"

    r = await client.post(
        "/v1/facturation/sla/reclamations",
        json={"periode": periode, "composant": "inconnu", "motif": "x"},
    )
    assert r.status_code == 422

    # Manquement réel : assez de travaux `failed` récents sur une cible "compute" pour faire
    # passer la dispo constatée sous l'engagement (99.9 %) — la réclamation doit alors passer.
    from sqlalchemy import select
    from synelia_db.modeles import Ressource, Travail
    from synelia_db.session import fabrique
    from synelia_kernel.dates import maintenant
    from synelia_kernel.ids import nouvel_id

    org_id = client.org_id
    async with fabrique()() as s:
        for i in range(20):
            s.add(
                Travail(
                    id=nouvel_id(),
                    org_id=org_id,
                    type="vm.create",
                    label="x",
                    statut="failed" if i == 0 else "done",
                    cible_type="vm",
                    started_at=maintenant(),
                    taches=[],
                )
            )
        await s.commit()

    r = await client.post(
        "/v1/facturation/sla/reclamations",
        json={"periode": periode, "composant": "compute", "motif": "Coupure 2h"},
    )
    assert r.status_code == 201 and "reference" in r.json()

    # Une seule fois par composant et par fenêtre de mesure.
    r = await client.post(
        "/v1/facturation/sla/reclamations",
        json={"periode": periode, "composant": "compute", "motif": "Encore"},
    )
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "sla_deja_credite"
    async with fabrique()() as s:
        q = select(Ressource).where(
            Ressource.type == "ecriture",
            Ressource.org_id == org_id,
            Ressource.nom.like("Crédit SLA%"),
        )
        assert len((await s.execute(q)).scalars().all()) == 1
    credits = (await client.get("/v1/facturation/sla")).json()["credits"]
    assert [(c["composant"], c["periode"], c["credit"]) for c in credits] == [
        ("compute", periode, 5000)
    ]
    r = await client.post(
        "/v1/facturation/sla/reclamations",
        json={"periode": "2026-01", "composant": "compute", "motif": "Vieux"},
    )
    assert r.status_code == 422, r.text


async def test_souscriptions(client):
    r = await client.get("/v1/facturation/souscriptions")
    assert r.status_code == 200


async def test_devis_acceptation(client):
    # créer un devis via le dépôt n'est pas exposé ; on teste la route lister
    r = await client.get("/v1/facturation/devis")
    assert r.status_code == 200


async def test_ventilation(client):
    r = await client.get("/v1/facturation/ventilation?axe=espace")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "lignes" in body and body["total"] >= 0


async def test_ventilation_par_espace_affiche_le_code_pas_luuid(client):
    """Régression : la répartition « Par Espace Cloud » affichait l'UUID technique de
    l'Espace comme libellé au lieu de son code lisible (`espace-abj`, par exemple)."""
    espace_id = await _espace(client)
    # Pas d'id de maquette (`debian-12`) : ce dépôt exécute ses tests contre le vrai
    # catalogue Glance (`SYNELIA_FOURNISSEUR=openstack` dans `.env`), dont le seul système
    # actuellement publié sur dev01 est `ubuntu-24.04-v1.33.12` — voir `catalogue/router.py`.
    images = (await client.get("/v1/catalogue/images")).json()
    image_id = images[0]["id"]
    # Ne pas figer vcpu/ramGo/diskGo en dur : le catalogue simulé (CI,
    # s1.small/g1.medium/...) et le catalogue réel du lab (k8s.worker/
    # k8s.master seulement) divergent et aucune combinaison fixe ne
    # correspond aux deux — déjà vu deux fois de suite en écrivant ce
    # correctif. Reprendre le premier gabarit réellement au catalogue,
    # quel que soit l'environnement.
    gabarits = (await client.get("/v1/catalogue/gabarits")).json()
    assert gabarits, "Aucun gabarit au catalogue"
    g = gabarits[0]
    r = await client.post(
        "/v1/vms",
        json={
            "espaceId": espace_id,
            "nom": "vm-vent",
            "imageId": image_id,
            "vcpu": g["vcpu"],
            "ramGo": g["ramGo"],
            "diskGo": g["diskGo"],
        },
    )
    assert r.status_code == 202, r.text
    r = await client.get("/v1/facturation/ventilation?axe=espace")
    assert r.status_code == 200, r.text
    labels = [ligne["label"] for ligne in r.json()["lignes"]]
    assert "demo-abj" in labels, labels
    assert espace_id not in labels, labels


async def test_ventilation_egale_prevision_mensuelle(client):
    """Une seule grille : la ventilation (par axe) et la projection de fin de mois racontent
    le même montant mensuel, à l'arrondi journalier près."""
    await _espace(client)
    mois = date.today().strftime("%Y-%m")
    prevision = (await client.get(f"/v1/facturation/consommation?periode={mois}")).json()[
        "prevision"
    ]
    assert prevision > 0
    for axe in ("espace", "famille", "application", "site"):
        r = await client.get(f"/v1/facturation/ventilation?axe={axe}")
        assert r.status_code == 200, r.text
        assert abs(r.json()["total"] - prevision) <= 31, axe


async def test_prepaiement_simule_sans_paystack(client, monkeypatch):
    """Démo sans infrastructure : sans clé Paystack et en amont simulé, le prépaiement est
    confirmé sans popup ; une clé configurée remet le vrai circuit."""
    from synelia_kernel.config import reglages

    monkeypatch.delenv("PAYSTACK_SECRET_KEY", raising=False)
    init = (await client.post("/v1/facturation/paystack/prepayer", json={"montant": 5000})).json()
    assert init["simule"] is False  # amont simulé seul : pas de paiement gratuit
    monkeypatch.setattr(reglages(), "simuler_socles", True)
    init = (await client.post("/v1/facturation/paystack/prepayer", json={"montant": 5000})).json()
    assert init["simule"] is True
    r = await client.get(f"/v1/facturation/paystack/verifier/{init['reference']}")
    assert r.status_code == 200 and r.json()["statut"] == "payee", r.text

    monkeypatch.setenv("PAYSTACK_SECRET_KEY", "sk_test")
    init = (await client.post("/v1/facturation/paystack/prepayer", json={"montant": 5000})).json()
    assert init["simule"] is False


async def test_paiement_de_facture_simule(client, monkeypatch):
    """Démo simulée : une facture se paie sans popup, au montant de la facture."""
    from synelia_kernel.config import reglages

    monkeypatch.delenv("PAYSTACK_SECRET_KEY", raising=False)
    monkeypatch.setattr(reglages(), "simuler_socles", True)
    fid = (await client.get("/v1/facturation/factures")).json()["donnees"][0]["id"]
    init = (await client.post(f"/v1/facturation/factures/{fid}/paystack/initier")).json()
    assert init["simule"] is True
    r = await client.get(f"/v1/facturation/paystack/verifier/{init['reference']}")
    assert r.status_code == 200 and r.json()["statut"] == "payee", r.text
    facture = next(
        f
        for f in (await client.get("/v1/facturation/factures")).json()["donnees"]
        if f["id"] == fid
    )
    assert facture["statut"] == "payee"


async def test_pdf_de_facture_complet(client):
    """Le PDF porte ce qui fait une facture : client, dates, lignes, HT, TVA et TTC."""
    r = await client.get("/v1/facturation/factures/facture-demo/pdf")
    assert r.status_code == 200 and r.content.startswith(b"%PDF-")
    assert "SYN-2026-000001.pdf" in r.headers["content-disposition"]
    texte = r.content.decode("cp1252").replace("\\(", "(").replace("\\)", ")")
    org = (await client.get(f"/v1/organisations/{client.org_id}")).json()["nom"]
    for attendu in (org, "2026-08", "15/09/2026", "Consommation Espace Pro", "À régler"):
        assert attendu in texte, attendu
    for libelle, montant in (("Total HT", "45 000"), ("TVA 18 %", "8 100"), ("TTC", "53 100")):
        [ligne] = [x for x in texte.splitlines() if libelle in x and "Désignation" not in x]
        assert f"{montant} FCFA" in ligne
    assert (await client.get("/v1/facturation/factures/inconnue/pdf")).status_code == 404


async def test_paiement_verifie_aupres_de_paystack(client, monkeypatch):
    """Une transaction ne compte qu'une fois, pour son montant exact et en FCFA."""
    from synelia.modules.facturation import paystack

    monkeypatch.setenv("PAYSTACK_SECRET_KEY", "sk_test")
    transactions: dict[str, dict] = {}

    async def verifier(reference):
        return transactions.get(reference)

    monkeypatch.setattr(paystack, "verifier_aupres_de_paystack", verifier)

    async def payer(reference, montant, **autres):
        transactions[reference] = {
            "reference": reference,
            "status": "success",
            "currency": "XOF",
            "channel": "card",
            "amount": montant * 100,
            **autres,
        }
        r = await client.get(f"/v1/facturation/paystack/verifier/{reference}")
        assert r.status_code == 200, r.text
        return r.json()["statut"]

    facture = (await client.get("/v1/facturation/factures")).json()["donnees"][0]
    fid, total = facture["id"], facture["total"]
    url = f"/v1/facturation/factures/{fid}/paystack/initier"
    ref1 = (await client.post(url)).json()["reference"]
    ref2 = (await client.post(url)).json()["reference"]

    assert await payer(ref1, total, currency="NGN") == "en_attente"
    assert await payer(ref1, total - 1) == "en_attente"
    assert await payer(ref1, total, status="abandoned") == "en_attente"
    assert await _ecritures(client.org_id) == []

    assert await payer(ref1, total) == "payee"
    assert await payer(ref1, total) == "payee"  # webhook et retour du popup
    assert await _ecritures(client.org_id) == [("paiement", total)]
    r = await client.get(f"/v1/facturation/factures/{fid}")
    assert r.json()["statut"] == "payee" and r.json()["moyen"] == "carte"

    # Payée deux fois : le second versement va au prépayé, une seule fois.
    assert await payer(ref2, total) == "payee"
    assert await payer(ref2, total) == "payee"
    assert await _ecritures(client.org_id) == [("credit", total), ("paiement", total)]

    prepaye = paystack.generer_reference_prepaiement(client.org_id, 5000)
    assert await payer(prepaye, 50) == "en_attente"
    assert await payer(prepaye, 5000) == "payee"
    inconnue = paystack.generer_reference_prepaiement("org-inconnue", 5000)
    assert await payer(inconnue, 5000) == "en_attente"
    assert len(await _ecritures(client.org_id)) == 3


async def test_avance_exigee_avant_un_espace(client, monkeypatch):
    from types import SimpleNamespace

    from synelia.modules.facturation import service
    from synelia_db.session import fabrique
    from synelia_testing import inscrire_et_verifier

    s = await inscrire_et_verifier(
        client,
        "awa@avance.ci",
        "Awa",
        "Awa!2026-secret",
        organisation={"nom": "Avance", "pays": "CI"},
    )
    entetes = {"Authorization": f"Bearer {s['accessToken']}"}
    org = s["organisationActive"]

    async def creer(n: int, offre: str = "offre-espace-pro", **k):
        corps = {
            "code": f"EC-ABJ-0{n}",
            "offerId": offre,
            "site": "ABJ",
            "cidr": f"10.{n}.0.0/22",
            "quota": {"vcpu": 4, "ramGo": 16, "stockageTo": 0.5},
        }
        return await client.post("/v1/espaces", json=corps, **{"headers": entetes, **k})

    async def crediter(montant: int) -> None:
        async with fabrique()() as session:
            await service.crediter(SimpleNamespace(session=session), org, "Avance", montant)
            await session.commit()

    async def codes() -> list[str]:
        r = await client.get("/v1/espaces", headers=entetes)
        return [e["code"] for e in r.json()["donnees"]]

    monkeypatch.setenv("PAYSTACK_SECRET_KEY", "sk_test")
    r = await creer(1)
    assert (r.status_code, r.json()["erreur"]["code"]) == (402, "avance_requise"), r.text
    assert r.json()["erreur"]["details"]["montant"] == 53_100 and await codes() == []
    await crediter(53_099)
    assert (await creer(1)).status_code == 402
    await crediter(1)
    assert (await creer(1)).status_code == 202

    # La même avance n'en ouvre pas un second, jusqu'à la suppression du premier.
    assert (await creer(2)).status_code == 402
    [e] = (await client.get("/v1/espaces", headers=entetes)).json()["donnees"]
    r = await client.delete(
        f"/v1/espaces/{e['id']}", params={"confirmation": e["code"]}, headers=entetes
    )
    assert r.status_code == 202 and await codes() == []
    assert (await creer(2)).status_code == 202

    assert (await creer(3, "offre-inconnue")).status_code == 422
    assert (await creer(3, headers={})).status_code == 202  # l'équipe Synelia


async def test_ancien_paiement_reverifie_ne_compte_pas_deux_fois(client, monkeypatch):
    """Les paiements d'avant n'ont que leur ligne d'audit pour porter la référence."""
    from synelia.audit import journaliser
    from synelia.modules.facturation import paystack
    from synelia_db.session import fabrique
    from synelia_kernel.config import reglages

    fid = (await client.get("/v1/facturation/factures")).json()["donnees"][0]["id"]
    reference = paystack.generer_reference(client.org_id, fid)
    async with fabrique()() as s:
        ctx = paystack._ContexteService(session=s, reglages=reglages(), org_id_force=client.org_id)
        await journaliser(
            ctx,
            action="facture.paiement",
            cible_type="facture",
            cible_id=fid,
            details={"reference": reference},
        )
        await s.commit()
    assert await paystack.enregistrer_paiement(
        client.org_id, fid, 53100, moyen="carte", reference=reference
    )
    assert await _ecritures(client.org_id) == []
