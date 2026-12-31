"""Messageries, domaines et certificats : au prix affiché, une seule fois, jamais sur un échec."""

from __future__ import annotations

from datetime import timedelta

from synelia.modules.facturation import achats, cycle, metrologie
from synelia.modules.web_domaines import service as domaines
from synelia.modules.web_emails import service as emails
from synelia.travaux.worker_ctx import contexte_travail
from synelia_contract import modeles as m
from synelia_db.modeles import Organisation, Travail
from synelia_db.session import fabrique
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_openstack.registrar import RegistrarSimule

D, S = "/v1/web/domaines", "/v1/web/ssl"
TITULAIRE = {
    "nom": "Test",
    "email": "test@exemple.ci",
    "telephone": "+2250700000000",
    "adresse": "Plateau",
    "ville": "Abidjan",
    "pays": "CI",
}


def _contexte(s, org_id: str):
    return contexte_travail(s, Travail(id="x", type="x", org_id=org_id, contexte={}))


async def _lignes(org_id: str, mois: str | None = None) -> list[tuple[str, int]]:
    """Les lignes de la facture de ce mois, hors abonnement et consommation."""
    mois = mois or f"{maintenant():%Y-%m}"
    async with fabrique()() as s:
        org = await s.get(Organisation, org_id)
        f = await cycle.construire_facture(_contexte(s, org_id), org, mois)
        assert f["sousTotal"] == sum(x["total"] for x in f["lignes"])
        return sorted(
            (x["libelle"], x["total"])
            for x in f["lignes"]
            if x["libelle"].startswith(("Domaine", "Certificat", "Renouvellement"))
        )


async def test_domaines(client_org, monkeypatch):
    c = client_org

    async def commander(nom: str, annees: int = 1):
        corps = {"nom": nom, "dureeAnnees": annees, "titulaire": TITULAIRE}
        return await c.post(D, json=corps)

    assert (await commander("achat.ci", 2)).json()["statut"] == "done"
    attendu = [("Domaine achat.ci (2 ans)", 13000)]
    assert await _lignes(c.org_id) == attendu
    avant = maintenant().replace(day=1) - timedelta(days=1)
    assert await _lignes(c.org_id, f"{avant:%Y-%m}") == []

    # Extension hors grille, transfert sans prix affiché, durée absurde : rien.
    assert (await commander("achat.xyz")).json()["statut"] == "done"
    r = await c.post(f"{D}/transferts", json={"nom": "venu.com", "codeAuth": "C"})
    assert r.json()["statut"] == "done"
    assert (await commander("negatif.ci", -5)).status_code == 422
    assert await _lignes(c.org_id) == attendu

    did = next(d["id"] for d in (await c.get(D)).json()["donnees"] if d["nom"] == "achat.ci")

    class EnPanne(RegistrarSimule):
        def renouveler(self, nom, duree_annees):
            raise erreurs.amont_indisponible("registrar")

    with monkeypatch.context() as mp:
        mp.setattr(domaines, "amont", EnPanne)
        r = await c.post(f"{D}/{did}/renouvellement", json={"dureeAnnees": 1})
        assert r.json()["statut"] == "failed"
    assert await _lignes(c.org_id) == attendu
    # Le prix du jour de la commande, même si la grille change avant la relance.
    monkeypatch.setitem(domaines.PRIX_TLD, ".ci", 99999)
    r = await c.post(f"/v1/travaux/{r.json()['id']}/relance")
    assert r.json()["statut"] == "done", r.text
    attendu.append(("Renouvellement du domaine achat.ci (1 an)", 6500))
    assert await _lignes(c.org_id) == attendu

    monkeypatch.setitem(metrologie.PRODUITS_FACTURES, "domaine", False)
    assert await _lignes(c.org_id) == []


async def test_certificats(client_org):
    c = client_org

    async def commander(hote: str, type_: str) -> str:
        corps = {"hote": hote, "type": type_, "validationDomaine": "dns"}
        r = await c.post(S, json=corps)
        assert r.json()["statut"] == "done", r.text
        return next(x["id"] for x in (await c.get(S)).json()["donnees"] if x["hote"] == hote)

    await commander("gratuit.ci", "letsencrypt")
    cid = await commander("payant.ci", "dv")
    une = [("Certificat DV payant.ci (1 an)", 35000)]
    assert await _lignes(c.org_id) == une
    # Réémis en cours d'année : compris. À moins de 30 jours de la fin : une année de plus.
    assert (await c.post(f"{S}/{cid}/renouvellement", json={})).json()["statut"] == "done"
    assert await _lignes(c.org_id) == une
    fin = maintenant().date() + timedelta(days=20)
    async with fabrique()() as s:
        ctx = _contexte(s, c.org_id)
        [a] = await achats.depot_achat.tous(ctx)
        await achats.depot_achat.modifier(ctx, a.id, {"couvertJusquAu": fin.isoformat()})
        await s.commit()
    assert (await c.post(f"{S}/{cid}/renouvellement", json={})).json()["statut"] == "done"
    assert await _lignes(c.org_id) == une * 2
    async with fabrique()() as s:
        fins = [a.couvertJusquAu for a in await achats.depot_achat.tous(_contexte(s, c.org_id))]
    assert max(fins) == fin + timedelta(days=365)


async def test_messagerie(client_org, monkeypatch):
    c = client_org

    async def cout() -> int:
        async with fabrique()() as s:
            postes = await metrologie.postes(_contexte(s, c.org_id))
            return sum(p[f] for p in postes for f in metrologie.FAMILLES)

    depart = await cout()
    r = await c.post("/v1/web/emails", json={"domaine": "poste.ci", "palier": "pro"})
    assert r.status_code == 202, r.text
    async with fabrique()() as s:
        ctx = _contexte(s, c.org_id)
        mess = await emails.depot.par_nom(ctx, "poste.ci")
        boites = [
            m.BoiteMail(
                adresse=f"{n}@poste.ci", nom=n, quotaGo=5, utiliseGo=0, statut="active", mfa=False
            ).model_dump(mode="json")
            for n in "abc"
        ]
        await emails.depot.modifier(ctx, mess.id, {"actif": False, "boites": boites})
        await s.commit()
    assert await cout() == depart  # pas activée
    async with fabrique()() as s:
        await emails.depot.modifier(_contexte(s, c.org_id), mess.id, {"actif": True})
        await s.commit()
    assert await cout() == depart + 3 * 800
    monkeypatch.setitem(metrologie.PRODUITS_FACTURES, "messagerie", False)
    assert await cout() == depart
