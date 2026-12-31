"""Commandes et transferts contre un registrar bouchonné : jamais d'appel réel."""

import threading
from datetime import date, timedelta

import pytest
from synelia.modules.web_domaines import service
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_openstack.registrar import CommandeIncertaine, RegistrarSimule, Suivi

TITULAIRE = {
    "nom": "Synelia",
    "email": "admin@synelia.cloud",
    "telephone": "+2250102030405",
    "adresse": "Abidjan",
    "ville": "Abidjan",
    "pays": "CI",
}


class Registrar(RegistrarSimule):
    def __init__(self) -> None:
        self.commandes: list[tuple[str, ...]] = []
        self.suivi = Suivi("en_cours", "En attente du registre.")
        self.erreur: Exception | None = None

    def domaine_sous_gestion(self, nom):
        return False

    def _commande(self, *args):
        self.commandes.append(args)
        if self.erreur:
            raise self.erreur
        return {"id": f"cmd-{len(self.commandes)}", "code_auth": None}

    def commander(self, nom, duree_annees):
        return self._commande(nom, str(duree_annees))

    def transferer(self, nom, code_auth):
        return self._commande(nom, code_auth)

    def suivre(self, nom, commande_id, *, transfert):
        if isinstance(self.suivi, Exception):
            raise self.suivi
        return self.suivi

    def expiration(self, nom):
        return date(2031, 5, 4)


@pytest.fixture
def registrar(monkeypatch):
    reg = Registrar()
    monkeypatch.setattr(service, "amont", lambda: reg)
    monkeypatch.setattr(service, "DELAI_SUIVI", timedelta(0))
    return reg


async def _transferer(client, nom="a-transferer.com", code="CODE-1"):
    r = await client.post("/v1/web/domaines/transferts", json={"nom": nom, "codeAuth": code})
    assert r.status_code == 202, r.text
    return r.json()


async def _domaine(client, nom="a-transferer.com"):
    r = await client.get("/v1/web/domaines")
    assert r.status_code == 200, r.text
    return next((d for d in r.json()["donnees"] if d["nom"] == nom), None)


async def _travail(client, travail):
    return (await client.get(f"/v1/travaux/{travail['id']}")).json()


async def test_transfert_reste_en_cours_jusqu_au_registre(client_org, registrar):
    travail = await _transferer(client_org)
    assert travail["statut"] == "running"
    assert travail["taches"][2]["message"] == "En attente du registre."
    d = await _domaine(client_org)
    assert d["provisionnement"] == "manuel"

    # Tant que le registre n'a pas tranché : ni code, ni renouvellement, ni résiliation.
    base = f"/v1/web/domaines/{d['id']}"
    for r in (
        await client_org.post(f"{base}/code-auth"),
        await client_org.post(f"{base}/renouvellement", json={"dureeAnnees": 1}),
        await client_org.delete(base, params={"confirmation": d["nom"]}),
    ):
        assert r.status_code == 409, r.text
        assert r.json()["erreur"]["code"] == "enregistrement_en_cours"

    # Une panne du registrar pendant le suivi n'est pas un refus du transfert.
    registrar.suivi = erreurs.amont_indisponible("registrar")
    await _domaine(client_org)
    assert (await _travail(client_org, travail))["statut"] == "running"

    registrar.suivi = Suivi("termine")
    d = (await client_org.get(base)).json()["domaine"]
    assert d["provisionnement"] == "automatique" and d["expiration"] == "2031-05-04"
    assert (await _travail(client_org, travail))["statut"] == "done"
    assert registrar.commandes == [("a-transferer.com", "CODE-1")]


async def test_suivi_par_la_tache_planifiee(client_org, registrar):
    """Un transfert aboutit sans que personne n'ouvre ses domaines."""
    from synelia import planification
    from synelia.travaux.local import executer_un, reclamer
    from synelia_db.session import fabrique

    travail = await _transferer(client_org)
    registrar.suivi = Suivi("termine")
    quand = maintenant()
    await planification.passer(quand)  # pose le point de départ
    ouverts = await planification.passer(quand + timedelta(minutes=10))
    async with fabrique()() as session:
        for id_ in await reclamer(session, 50):
            if id_ in ouverts:
                await executer_un(id_)
    assert (await _travail(client_org, travail))["statut"] == "done"


async def test_suivi_espace(client_org, registrar, monkeypatch):
    monkeypatch.setattr(service, "DELAI_SUIVI", timedelta(minutes=5))
    travail = await _transferer(client_org)
    registrar.suivi = Suivi("termine")
    await _domaine(client_org)
    assert (await _travail(client_org, travail))["statut"] == "running"


async def test_transfert_refuse_libere_le_nom(client_org, registrar):
    travail = await _transferer(client_org)
    registrar.suivi = Suivi("echec", "Code d'autorisation refusé.")
    assert await _domaine(client_org) is None  # la lecture déclenche la vérification
    travail = await _travail(client_org, travail)
    assert travail["statut"] == "failed"
    assert "Code d'autorisation refusé." in travail["erreur"]["message"]

    registrar.suivi = Suivi("termine")
    assert (await _transferer(client_org, code="CODE-2"))["statut"] == "done"
    assert registrar.commandes[-1] == ("a-transferer.com", "CODE-2")

    # Le premier travail ne ressuscite pas un nom repris depuis.
    r = await client_org.post(f"/v1/travaux/{travail['id']}/relance")
    assert r.json()["statut"] == "failed"
    assert len(registrar.commandes) == 2


async def test_commande_refusee_puis_relancee(client_org, registrar):
    corps = {"nom": "a-commander.com", "dureeAnnees": 2, "titulaire": TITULAIRE}
    registrar.erreur = erreurs.amont_indisponible("registrar")
    travail = (await client_org.post("/v1/web/domaines", json=corps)).json()
    assert travail["statut"] == "failed"
    assert await _domaine(client_org, "a-commander.com") is None

    registrar.erreur, registrar.suivi = None, Suivi("termine")
    r = await client_org.post(f"/v1/travaux/{travail['id']}/relance")
    assert r.json()["statut"] == "done", r.text
    d = await _domaine(client_org, "a-commander.com")
    assert d["provisionnement"] == "automatique"


async def test_commande_incertaine_jamais_repassee(client_org, registrar):
    corps = {"nom": "incertaine.com", "dureeAnnees": 1, "titulaire": TITULAIRE}
    registrar.erreur = CommandeIncertaine()
    travail = (await client_org.post("/v1/web/domaines", json=corps)).json()
    assert travail["statut"] == "failed"
    registrar.erreur = None
    r = await client_org.post(f"/v1/travaux/{travail['id']}/relance")
    assert r.json()["statut"] == "failed"
    assert len(registrar.commandes) == 1
    assert await _domaine(client_org, "incertaine.com") is not None


async def test_registrar_appele_hors_de_la_boucle(client_org, registrar, monkeypatch):
    fils = []
    for methode in ("commander", "transferer", "suivre", "expiration", "domaine_sous_gestion"):
        reel = getattr(registrar, methode)

        def espion(*args, _reel=reel, **kw):
            fils.append(threading.current_thread())
            return _reel(*args, **kw)

        monkeypatch.setattr(registrar, methode, espion)
    registrar.suivi = Suivi("termine")
    corps = {"nom": "hors-boucle.com", "dureeAnnees": 1, "titulaire": TITULAIRE}
    assert (await client_org.post("/v1/web/domaines", json=corps)).json()["statut"] == "done"
    await _transferer(client_org)
    assert len(fils) >= 8 and threading.current_thread() not in fils


@pytest.mark.parametrize("nom", ["x/../../me", "a.com?b=1", "sans-extension", "é.com", "-a.com"])
async def test_nom_invalide(client_org, registrar, nom):
    r = await client_org.post("/v1/web/domaines/transferts", json={"nom": nom, "codeAuth": "CODE"})
    assert r.status_code == 422, r.text
    assert registrar.commandes == []


async def test_code_auth_transfert_absent_du_travail(client_org, registrar):
    from synelia_db.modeles import Travail
    from synelia_db.session import fabrique

    travail = await _transferer(client_org, code="TRES-SECRET")
    async with fabrique()() as session:
        assert "TRES-SECRET" not in str((await session.get(Travail, travail["id"])).entree)


async def test_nom_unique_sans_egard_a_la_casse(client_org, registrar):
    await _transferer(client_org, nom="Casse.com")
    assert (await _domaine(client_org, "casse.com")) is not None
    r = await client_org.post(
        "/v1/web/domaines/transferts", json={"nom": "CASSE.com", "codeAuth": "CODE"}
    )
    assert r.status_code == 409, r.text
    assert len(registrar.commandes) == 1


async def test_commande_avec_zone_dns(client_org, registrar):
    registrar.suivi = Suivi("termine")
    corps = {"nom": "avec-zone.com", "dureeAnnees": 1, "titulaire": TITULAIRE}
    r = await client_org.post("/v1/web/domaines", json={**corps, "creerZoneDns": True})
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    d = await _domaine(client_org, "avec-zone.com")
    zone = await client_org.get(f"/v1/web/dns/{d['zoneId']}")
    assert zone.status_code == 200 and zone.json()["domaine"] == "avec-zone.com", zone.text

    r = await client_org.post("/v1/web/domaines", json={**corps, "nom": "sans-zone.com"})
    assert r.status_code == 202, r.text
    assert not (await _domaine(client_org, "sans-zone.com")).get("zoneId")
