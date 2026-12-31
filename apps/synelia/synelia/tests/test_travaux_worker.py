"""Worker Local des travaux (`travaux/local.py`, mode `SYNELIA_TRAVAUX_WORKER=1`, dev01) :
réclamation atomique d'un travail `queued`, exécution avec le principal réel de l'utilisateur
qui l'a demandé (pas un principal générique « worker »), reprise des orphelins au boot."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import text, update
from synelia_db.modeles import Travail
from synelia_db.session import fabrique
from synelia_kernel.dates import maintenant

from synelia.travaux import Executeur, PauseHumaine, local, moteur, worker_ctx


async def test_worker_reclame_execute_avec_le_principal_reel(client, monkeypatch):
    monkeypatch.setenv("SYNELIA_TRAVAUX_EN_LIGNE", "0")
    monkeypatch.setenv("SYNELIA_TRAVAUX_WORKER", "1")

    corps = {
        "code": "worker-abj",
        "offerId": "offre-espace-pro",
        "site": "ABJ",
        "cidr": "10.30.0.0/16",
        "quota": {"vcpu": 16, "ramGo": 64, "stockageTo": 2},
    }
    r = await client.post("/v1/espaces", json=corps)
    assert r.status_code == 202, r.text
    travail = r.json()
    assert travail["statut"] == "queued"
    travail_id = travail["id"]

    async with fabrique()() as session:
        # Le travail est `queued`, pas `running` : rien à reprendre au boot.
        assert await local.reprendre_orphelins(session) == 0

        ligne = await session.get(Travail, travail_id)
        # Étape 1.3 : le principal réel (pas un principal générique) est sérialisé dans
        # `contexte`, sans secret, pour que le worker rejoue le travail avec le même acteur
        # qu'un `create_task` en processus API.
        principal = ligne.contexte["principal"]
        assert principal["email"] == "admin@synelia.cloud"
        assert principal["equipe"] is True and principal["role_equipe"] == "super_admin"

        # `contexte_travail` (worker_ctx.py) reconstruit un Contexte fidèle à ce principal —
        # jamais `email="worker"` tant qu'un principal a été sérialisé.
        ctx = worker_ctx.contexte_travail(session, ligne)
        assert ctx.principal is not None
        assert ctx.principal.email == "admin@synelia.cloud"
        assert ctx.principal.est_admin_plateforme is True

        ids = await local.reclamer(session, 10)
        assert ids == [travail_id]

        # Réclamé : `reclamer` ne le rendra plus tant qu'il reste `running`.
        assert await local.reclamer(session, 10) == []

    await local.executer_un(travail_id)

    r = await client.get(f"/v1/travaux/{travail_id}")
    assert r.status_code == 200
    assert r.json()["statut"] == "done"


async def test_reprendre_orphelins_ignore_une_pause_humaine(client):
    async with fabrique()() as session:
        session.add(
            Travail(
                id="orphelin-sans-attente",
                type="test.orphelin",
                label="Orphelin",
                statut="running",
                taches=[{"ordre": 1, "nom": "x", "statut": "running", "dureeS": 0}],
                contexte={},
            )
        )
        session.add(
            Travail(
                id="orphelin-en-pause",
                type="test.orphelin",
                label="En pause",
                statut="running",
                taches=[{"ordre": 1, "nom": "x", "statut": "running", "dureeS": 0}],
                contexte={"attente": {"etapeIndex": 0}},
            )
        )
        await session.commit()

        n = await local.reprendre_orphelins(session)
        assert n == 1

        sans_attente = await session.get(Travail, "orphelin-sans-attente")
        assert sans_attente.statut == "failed"
        assert sans_attente.erreur["message"] == "Interrompu par un redémarrage du worker"
        assert sans_attente.taches[0]["statut"] == "failed"

        en_pause = await session.get(Travail, "orphelin-en-pause")
        assert en_pause.statut == "running"

    # Interrompu, il doit rester lisible : dans la liste d'exploitation comme sur sa fiche.
    r = await client.get("/v1/admin/travaux")
    assert r.status_code == 200, r.text
    lu = next(t for t in r.json()["donnees"] if t["id"] == "orphelin-sans-attente")
    assert lu["erreur"]["correlationId"] == "orphelin-sans-attente"


async def test_reclamer_est_atomique_meme_avec_deux_appels_concurrents(client):
    async with fabrique()() as session:
        session.add(
            Travail(
                id="a-reclamer",
                type="test.reclamer",
                label="À réclamer",
                statut="queued",
                taches=[],
                contexte={},
            )
        )
        await session.commit()

    async with fabrique()() as s1, fabrique()() as s2:
        ids1 = await local.reclamer(s1, 10)
        ids2 = await local.reclamer(s2, 10)
    # Un seul des deux appels a gagné la course (`UPDATE ... WHERE statut='queued'` conditionnel).
    assert sorted(ids1 + ids2) == ["a-reclamer"]


# ─── Échec, relance et annulation ───────────────────────────────────────────────

TYPE = "test.reprise"


class Amont:
    """Faux amont : ce qui a été créé et pas encore défait, et les pannes à provoquer."""

    def __init__(self) -> None:
        self.serveurs: list[str] = []
        self.crees = 0
        self.etapes: list[int] = []
        self.pannes: set[str] = set()
        self.pause = False
        self.entree_etape_2 = asyncio.Event()
        self.suite_etape_2 = asyncio.Event()
        self.suite_etape_2.set()


@pytest.fixture
def amont(monkeypatch):
    a = Amont()

    class Creation(Executeur):
        compensable = True

        async def etape(self, ctx, travail, index, nom):
            a.etapes.append(index)
            if index == 0:
                a.crees += 1
                sid = f"srv-{a.crees}"
                a.serveurs.append(sid)
                travail.contexte = {**travail.contexte, "serveur_id": sid}
                if "base" in a.pannes:
                    await ctx.session.execute(text("SELECT * FROM table_absente"))
            if index == 1:
                a.entree_etape_2.set()
                await a.suite_etape_2.wait()
                if a.pause:
                    raise PauseHumaine("En attente")
                if "etape" in a.pannes:
                    raise RuntimeError("étape en panne")

        async def terminer(self, ctx, travail):
            if "terminer" in a.pannes:
                travail.contexte = {**travail.contexte, "ecrit_par_terminer": True}
                await ctx.session.flush()
                raise RuntimeError("finalisation en panne")

        async def compenser(self, ctx, travail, index_echoue):
            if "compenser" in a.pannes:
                raise RuntimeError("amont injoignable")
            sid = travail.contexte.get("serveur_id")
            if sid in a.serveurs:
                a.serveurs.remove(sid)

    monkeypatch.setitem(moteur._EXECUTEURS, TYPE, Creation)
    monkeypatch.setenv("SYNELIA_TRAVAUX_EN_LIGNE", "0")
    monkeypatch.setenv("SYNELIA_TRAVAUX_WORKER", "1")
    return a


async def _ouvrir(client, statut="queued", **champs) -> str:
    id_ = f"travail-{maintenant().timestamp()}"
    async with fabrique()() as session:
        session.add(
            Travail(
                **{
                    "id": id_,
                    "org_id": client.org_id,
                    "type": TYPE,
                    "label": "Création",
                    "statut": statut,
                    "taches": moteur._taches([{"nom": "Créer"}, {"nom": "Configurer"}]),
                    "contexte": {},
                    **champs,
                }
            )
        )
        await session.commit()
    return id_


async def _tour_de_worker() -> None:
    async with fabrique()() as session:
        ids = await local.reclamer(session, 10)
    for id_ in ids:
        await local.executer_un(id_)


async def _lire(client, id_: str) -> dict:
    r = await client.get(f"/v1/travaux/{id_}")
    assert r.status_code == 200, r.text
    return r.json()


async def _poster(client, id_: str, action: str, attendu: int = 202) -> dict:
    r = await client.post(f"/v1/travaux/{id_}/{action}")
    assert r.status_code == attendu, r.text
    return r.json()


async def test_finalisation_en_echec_defait_puis_relance_de_zero(client, amont):
    amont.pannes = {"terminer"}
    id_ = await _ouvrir(client)
    await _tour_de_worker()
    t = await _lire(client, id_)
    assert t["statut"] == "rolled_back"
    assert "finalisation en panne" in t["erreur"]["message"]
    assert amont.serveurs == []
    async with fabrique()() as session:
        # Ce que `terminer()` avait commencé à écrire est parti avec son échec.
        assert "ecrit_par_terminer" not in (await session.get(Travail, id_)).contexte

    amont.pannes = set()
    await _poster(client, id_, "relance")
    await _tour_de_worker()
    assert (await _lire(client, id_))["statut"] == "done"
    assert amont.serveurs == ["srv-2"]


async def test_finalisation_en_echec_sans_compensation_ne_rejoue_pas_les_etapes(
    client, amont, monkeypatch
):
    monkeypatch.setattr(moteur._EXECUTEURS[TYPE], "compensable", False)
    amont.pannes = {"terminer"}
    id_ = await _ouvrir(client)
    await _tour_de_worker()
    assert (await _lire(client, id_))["statut"] == "failed"

    amont.pannes = set()
    await _poster(client, id_, "relance")
    await _tour_de_worker()
    assert (await _lire(client, id_))["statut"] == "done"
    assert amont.etapes == [0, 1]
    assert amont.serveurs == ["srv-1"]


async def test_compensation_en_echec_soldee_avant_la_relance(client, amont):
    amont.pannes = {"etape", "compenser"}
    id_ = await _ouvrir(client)
    await _tour_de_worker()
    assert (await _lire(client, id_))["statut"] == "failed"
    assert amont.serveurs == ["srv-1"]

    # L'amont refuse toujours de supprimer : relancer créerait un second serveur.
    await _poster(client, id_, "relance", attendu=424)
    assert (await _lire(client, id_))["statut"] == "failed"

    amont.pannes = set()
    await _poster(client, id_, "relance")
    await _tour_de_worker()
    assert (await _lire(client, id_))["statut"] == "done"
    assert amont.serveurs == ["srv-2"]


async def test_erreur_inattendue_ne_laisse_pas_le_travail_running(client, amont):
    """La base refuse une requête en pleine étape : la session est inutilisable, l'identifiant
    du serveur n'a jamais été enregistré, et pourtant rien ne doit rester derrière."""
    amont.pannes = {"base"}
    id_ = await _ouvrir(client)
    await _tour_de_worker()
    t = await _lire(client, id_)
    assert t["statut"] == "rolled_back", t
    assert t["taches"][0]["statut"] == "failed"
    assert amont.serveurs == []


async def test_erreur_hors_des_etapes_est_consignee(client, amont, monkeypatch):
    vrai, appels = worker_ctx.contexte_travail, []

    def capricieux(session, travail):
        appels.append(1)
        if len(appels) < 3:
            raise RuntimeError("panne passagère")
        return vrai(session, travail)

    async def sans_attendre(_s):
        return None

    monkeypatch.setattr(worker_ctx, "contexte_travail", capricieux)
    monkeypatch.setattr(moteur.asyncio, "sleep", sans_attendre)
    id_ = await _ouvrir(client)
    await _tour_de_worker()
    # Première consignation impossible, la seconde aboutit : on a insisté.
    assert len(appels) == 3
    assert (await _lire(client, id_))["statut"] == "rolled_back"


async def test_erreur_inattendue_en_ligne_repond_quand_meme(client, amont, monkeypatch):
    amont.pannes = {"etape"}
    id_ = await _ouvrir(client)
    await _tour_de_worker()
    amont.pannes = {"base"}
    monkeypatch.setenv("SYNELIA_TRAVAUX_EN_LIGNE", "1")
    assert (await _poster(client, id_, "relance"))["statut"] == "rolled_back"
    assert amont.serveurs == []


async def test_annulation_arrete_un_travail_en_vol_ailleurs(client, amont):
    amont.suite_etape_2.clear()
    id_ = await _ouvrir(client)
    execution = asyncio.create_task(_tour_de_worker())
    await asyncio.wait_for(amont.entree_etape_2.wait(), 5)

    t = await _poster(client, id_, "annulation")
    # Encore en cours : l'étape n'est pas finie, rien n'est défait sous ses pieds.
    assert t["statut"] == "running" and "erreur" not in t
    assert t["taches"][1]["message"].startswith("Annulation demandée")
    assert amont.serveurs == ["srv-1"]
    await _poster(client, id_, "annulation")  # redemander ne change rien
    await _poster(client, id_, "relance", attendu=409)

    amont.suite_etape_2.set()
    await execution
    t = await _lire(client, id_)
    assert t["statut"] == "rolled_back"
    assert t["erreur"]["message"] == "Travail annulé."
    assert amont.serveurs == []


async def test_annulation_pendant_une_etape_qui_se_met_en_pause(client, amont):
    amont.pause = True
    amont.suite_etape_2.clear()
    id_ = await _ouvrir(client)
    execution = asyncio.create_task(_tour_de_worker())
    await asyncio.wait_for(amont.entree_etape_2.wait(), 5)
    await _poster(client, id_, "annulation")
    amont.suite_etape_2.set()
    await execution
    assert (await _lire(client, id_))["statut"] == "rolled_back"
    assert amont.serveurs == []


async def test_annulation_d_un_travail_en_file_ou_en_pause_est_immediate(client, amont):
    id_ = await _ouvrir(client)
    assert (await _poster(client, id_, "annulation"))["statut"] == "rolled_back"
    await _tour_de_worker()
    assert amont.etapes == []

    amont.pause = True
    id_ = await _ouvrir(client)
    await _tour_de_worker()
    assert (await _lire(client, id_))["statut"] == "running"
    assert (await _poster(client, id_, "annulation"))["statut"] == "rolled_back"
    assert amont.serveurs == []


async def test_annulation_incomplete_le_dit_et_se_rejoue(client, amont):
    amont.pause = True
    id_ = await _ouvrir(client)
    await _tour_de_worker()
    amont.pannes = {"compenser"}
    t = await _poster(client, id_, "annulation")
    assert t["statut"] == "failed"
    assert t["erreur"]["message"].startswith("Annulation incomplète")
    amont.pannes = set()
    assert (await _poster(client, id_, "annulation"))["statut"] == "rolled_back"
    assert amont.serveurs == []


async def test_annulation_d_un_travail_dont_l_executant_est_mort(client, amont):
    amont.serveurs = ["srv-perdu"]
    id_ = await _ouvrir(client, statut="running", contexte={"serveur_id": "srv-perdu"})
    async with fabrique()() as session:
        await session.execute(
            update(Travail)
            .where(Travail.id == id_)
            .values(modifie_le=maintenant() - moteur.DELAI_SANS_PROGRES - timedelta(seconds=1))
        )
        await session.commit()
    assert (await _poster(client, id_, "annulation"))["statut"] == "rolled_back"
    assert amont.serveurs == []


async def test_redemarrage_pendant_une_annulation_garde_la_dette(client, amont):
    amont.serveurs = ["srv-0"]
    id_ = await _ouvrir(
        client,
        statut="running",
        contexte={"serveur_id": "srv-0"},
        erreur={"message": "Annulation demandée", "motif": None},
    )
    async with fabrique()() as session:
        assert await local.reprendre_orphelins(session) == 1
    await _poster(client, id_, "relance")
    await _tour_de_worker()
    assert amont.serveurs == ["srv-1"]


async def test_travail_remis_en_file_avec_son_ancienne_erreur_s_execute(client, amont):
    """La planification remet elle-même en file ses travaux échoués."""
    id_ = await _ouvrir(client, erreur={"message": "essai précédent"})
    await _tour_de_worker()
    assert (await _lire(client, id_))["statut"] == "done"


async def test_relance_hors_worker_reprend_a_l_etape_echouee(client, amont, monkeypatch):
    monkeypatch.setenv("SYNELIA_TRAVAUX_WORKER", "0")
    monkeypatch.setattr(moteur._EXECUTEURS[TYPE], "compensable", False)
    amont.pannes = {"etape"}
    id_ = await _ouvrir(client)
    await _tour_de_worker()
    amont.pannes = set()
    await _poster(client, id_, "relance")
    for _ in range(100):
        if (await _lire(client, id_))["statut"] == "done":
            break
        await asyncio.sleep(0.05)
    assert amont.etapes == [0, 1, 1]
    assert amont.serveurs == ["srv-1"]


async def test_lot_de_vms_defait_les_machines_deja_creees(client, monkeypatch):
    from types import SimpleNamespace

    from synelia.modules.vms import service

    espace = (await client.get("/v1/espaces")).json()["donnees"][0]["id"]
    vivants: list[str] = []

    class Pilote:
        async def gabarits(self):
            return []

        async def creer(self, spec):
            if len(vivants) == 2:
                raise RuntimeError("quota dépassé")
            vivants.append(spec.nom)
            return SimpleNamespace(id=spec.nom, ip_privee="10.0.0.9")

        async def supprimer(self, sid):
            vivants.remove(sid)

    async def pilote(_ctx, _espace_id):
        return Pilote()

    monkeypatch.setattr(service, "pilote_vm", pilote)
    machine = {"nom": "m", "imageId": "img", "vcpu": 1, "ramGo": 1, "diskGo": 10, "quantite": 3}
    id_ = await _ouvrir(
        client, type="vm.compose", entree={"espaceId": espace, "machines": [machine]}
    )
    await _tour_de_worker()
    assert (await _lire(client, id_))["statut"] == "rolled_back"
    assert vivants == []


# ─── Worker tué au milieu d'une étape ───────────────────────────────────────────


@pytest.fixture
async def vm_interrompue(client, monkeypatch):
    """Une VM dont le serveur existe chez l'hyperviseur, mais dont l'identifiant n'a jamais été
    enregistré : le worker est mort entre la création et la fin de l'étape."""
    from synelia_fournisseurs.registre import _vm_simulee

    from synelia.modules.vms import service

    monkeypatch.setenv("SYNELIA_TRAVAUX_EN_LIGNE", "0")
    monkeypatch.setenv("SYNELIA_TRAVAUX_WORKER", "1")
    socle = _vm_simulee()
    avant = set(socle._vms)
    espace = (await client.get("/v1/espaces")).json()["donnees"][0]["id"]
    corps = {"espaceId": espace, "nom": "coupee", "imageId": "debian-12", "gabarit": "g1.medium"}
    r = await client.post("/v1/vms", json=corps)
    assert r.status_code == 202, r.text

    vrai = service.depot.definir_secrets

    async def mourir(*_a, **_kw):
        raise asyncio.CancelledError  # échappe à `except Exception`, comme un SIGKILL

    monkeypatch.setattr(service.depot, "definir_secrets", mourir)
    with pytest.raises(asyncio.CancelledError):
        await _tour_de_worker()
    monkeypatch.setattr(service.depot, "definir_secrets", vrai)

    def vivants() -> set[str]:
        return set(socle._vms) - avant

    assert len(vivants()) == 1
    return r.json()["id"], vivants, socle


async def test_worker_mort_en_pleine_etape_le_boot_supprime_le_serveur(client, vm_interrompue):
    id_, vivants, _ = vm_interrompue
    async with fabrique()() as session:
        assert await local.reprendre_orphelins(session) == 1
    assert await local.purger_interrompus() == 0
    assert vivants() == set()

    await _poster(client, id_, "relance")
    await _tour_de_worker()
    assert (await _lire(client, id_))["statut"] == "done"
    assert len(vivants()) == 1
    # Un travail abouti n'a plus rien à purger : son serveur reste.
    assert await local.purger_interrompus() == 0
    assert len(vivants()) == 1


async def test_socle_injoignable_la_purge_reste_due_et_bloque_la_relance(
    client, vm_interrompue, monkeypatch
):
    id_, vivants, socle = vm_interrompue
    async with fabrique()() as session:
        await local.reprendre_orphelins(session)

    def panne(_marque):
        raise RuntimeError("socle injoignable")

    with monkeypatch.context() as mp:
        mp.setattr(socle, "supprimer_marquees", panne)
        assert await local.purger_interrompus() == 1
        await _poster(client, id_, "relance", attendu=424)
    assert len(vivants()) == 1
    # Le socle revenu, la relance nettoie elle-même avant de recréer.
    await _poster(client, id_, "relance")
    assert vivants() == set()


async def test_annuler_un_travail_dont_le_worker_est_mort_supprime_le_serveur(
    client, vm_interrompue
):
    id_, vivants, _ = vm_interrompue
    async with fabrique()() as session:
        await local.reprendre_orphelins(session)
    assert (await _poster(client, id_, "annulation"))["statut"] == "rolled_back"
    assert vivants() == set()


async def test_travail_repris_sans_relance_ne_cree_pas_de_doublon(client, vm_interrompue):
    """Temporal rejoue lui-même l'activité d'un worker mort : le travail est encore `running`."""
    id_, vivants, _ = vm_interrompue
    await local.executer_un(id_)
    assert (await _lire(client, id_))["statut"] == "done"
    assert len(vivants()) == 1
