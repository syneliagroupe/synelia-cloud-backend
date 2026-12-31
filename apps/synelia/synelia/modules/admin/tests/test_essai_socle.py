"""Essai de mise en service : ce qu'il crée, vérifie et supprime, et la porte qu'il garde."""

import asyncio

import pytest
from sqlalchemy import select
from synelia.cibles import depot_backend, depot_ip_essai
from synelia.modules.admin import essai_socle
from synelia.tests.test_cibles import _ctx, _Deux
from synelia.travaux import local, worker_ctx
from synelia_db.modeles import Travail
from synelia_db.session import fabrique
from synelia_fournisseurs.registre import _vm_simulee
from synelia_fournisseurs.simule import VmSimulee
from synelia_kernel.config import reglages


@pytest.fixture(autouse=True)
def socles_imites(client_org, monkeypatch):  # après les réglages de l’API
    monkeypatch.setattr(reglages(), "simuler_socles", True)


async def _declarer(c, code="pve-neuf", type_="proxmox") -> str:
    corps = {
        "code": code,
        "type": type_,
        "site": "ABJ",
        "connexion": {
            "url": "https://pve:8006",
            "jetonId": "synelia@pve!portail",
            "jetonSecret": "s",
            "noeud": "pve1",
            "pontPublic": "vmbr1",
        },
        "affectation": {"mode": "toutes"},
    }
    r = await c.post("/v1/admin/backends", json=corps)
    assert r.status_code == 201, r.text
    assert r.json()["miseEnService"] == {"statut": "a_tester"}
    return r.json()["id"]


async def _visible(c, b: str) -> bool:
    return b in {s["id"] for s in (await c.get("/v1/catalogue/socles", qui="org")).json()}


async def _essayer(c, b: str) -> dict:
    r = await c.post(f"/v1/admin/backends/{b}/essais")
    assert r.status_code == 202, r.text
    return (await c.get(f"/v1/admin/backends/{b}/essais")).json()[0]


async def _reste(b: str) -> tuple[dict, list]:
    async with fabrique()() as s:
        ctx = _ctx(s)
        return await essai_socle.etat_note(ctx, b), await depot_ip_essai.tous(ctx, parent_id=b)


@pytest.mark.parametrize("type_", ["proxmox", "openstack"])
async def test_essai_reussi_ouvre_le_socle(client_org, type_):
    c = await _Deux(client_org).admin()
    avant = {s["id"] for s in (await c.get("/v1/catalogue/socles", qui="org")).json()}
    assert avant  # déclarés sans la mention : ils restent ouverts
    b = await _declarer(c, type_=type_)
    assert not await _visible(c, b)
    # Un administrateur ne peut pas non plus y placer un client avant l'essai.
    pl = [{"id": "x", "espaceId": "espace-x", "backendId": b, "percent": 100}]
    r = await c.put("/v1/admin/placements", json={"placements": pl})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "socle_non_teste", r.text

    vms = set(_vm_simulee()._vms)
    essai = await _essayer(c, b)
    assert essai["statut"] == "reussi" and not essai["resteANettoyer"], essai
    etapes = {e["cle"]: e for e in essai["etapes"]}
    assert ("copies" in etapes) == (type_ == "proxmox")
    assert {e["statut"] for e in essai["etapes"]} <= {"reussi", "absent"}, essai
    for cle in ("connexion", "espace", "vm", "taille", "instantane", "ip", "k8s", "nettoyage"):
        assert etapes[cle]["statut"] == "reussi", etapes[cle]
    assert etapes["migration"]["statut"] == "absent"  # aucun hôte relevé derrière un socle imité

    assert set(_vm_simulee()._vms) == vms and await _reste(b) == ({}, [])
    assert await _visible(c, b)
    fiche = (await c.get(f"/v1/admin/backends/{b}")).json()
    assert fiche["miseEnService"]["statut"] == "ouverte" and fiche["miseEnService"]["par"]
    # Le travail n'appartient à aucune organisation : aucun client ne le voit.
    assert (await c.get(f"/v1/travaux/{essai['id']}", qui="org")).status_code == 404

    # Changer l'adresse d'un socle sans client, c'est en déclarer un autre.
    connexion = {
        "url": "https://autre:8006",
        "jetonId": "synelia@pve!portail",
        "jetonSecret": "s",
        "noeud": "pve1",
    }
    r = await c.patch(f"/v1/admin/backends/{b}", json={"connexion": connexion})
    assert r.json()["miseEnService"]["statut"] == "a_tester", r.text
    assert not await _visible(c, b)


async def test_essai_echoue_puis_ouverture_en_connaissance_de_cause(client_org, monkeypatch):
    c = await _Deux(client_org).admin()
    b = await _declarer(c)
    force = {"motif": "Taille corrigée la semaine prochaine", "confirmation": "pve-neuf"}
    url = f"/v1/admin/backends/{b}/ouverture"
    assert (await c.post(url, json=force)).json()["erreur"]["code"] == "essai_requis"

    def refuser(*_a):
        raise RuntimeError("disque plein")

    with monkeypatch.context() as mp:
        mp.setattr(VmSimulee, "redimensionner", refuser)
        essai = await _essayer(c, b)
    etapes = {e["cle"]: e for e in essai["etapes"]}
    assert essai["statut"] == "echoue" and "Changement de taille" in essai["message"]
    assert "disque plein" in etapes["taille"]["detail"]
    # Un échec n'arrête pas les autres vérifications, et n'empêche pas le nettoyage.
    assert etapes["volume"]["statut"] == etapes["nettoyage"]["statut"] == "reussi"
    assert await _reste(b) == ({}, []) and not await _visible(c, b)

    r = await c.post(url, json={**force, "confirmation": "autre"})
    assert r.status_code == 422, r.text
    assert (await c.post(url, json={**force, "motif": " "})).status_code == 422
    r = await c.post(url, json=force)
    assert r.status_code == 200 and r.json()["miseEnService"]["statut"] == "forcee", r.text
    assert await _visible(c, b)
    assert (await c.post(url, json=force)).status_code == 409

    # L'essai suivant, réussi, efface la réserve ; un échec ultérieur ne referme rien.
    await _essayer(c, b)
    fiche = (await c.get(f"/v1/admin/backends/{b}")).json()
    assert fiche["miseEnService"]["statut"] == "ouverte" and "motif" not in fiche["miseEnService"]
    monkeypatch.setattr(VmSimulee, "redimensionner", refuser)
    assert (await _essayer(c, b))["statut"] == "echoue"
    assert await _visible(c, b)


async def test_connexion_refusee_rien_n_est_cree(client_org, monkeypatch):
    from synelia import cibles
    from synelia_kernel import erreurs

    c = await _Deux(client_org).admin()
    b = await _declarer(c)

    async def refus(*_a):
        raise erreurs.amont_indisponible("proxmox", "401 authentication failure")

    monkeypatch.setattr(cibles, "tester_backend", refus)
    essai = await _essayer(c, b)
    statuts = {e["cle"]: e["statut"] for e in essai["etapes"]}
    assert statuts.pop("connexion") == "echoue" and statuts.pop("nettoyage") == "reussi"
    assert set(statuts.values()) == {"non_execute"} and essai["statut"] == "echoue"


async def test_essai_interrompu_le_worker_nettoie(client_org, monkeypatch):
    """Le worker meurt au milieu ; le socle refuse d'abord le nettoyage, puis l'accepte."""
    c = await _Deux(client_org).admin()
    b = await _declarer(c)
    vms = set(_vm_simulee()._vms)
    monkeypatch.setenv("SYNELIA_TRAVAUX_EN_LIGNE", "false")
    monkeypatch.setenv("SYNELIA_TRAVAUX_WORKER", "true")

    async def mourir(_self):
        raise asyncio.CancelledError

    with monkeypatch.context() as mp:
        mp.setitem(essai_socle._ETAPES, "volume", mourir)
        essai = await _essayer(c, b)
        assert essai["statut"] == "en_cours" and essai["etapes"][0]["statut"] == "a_venir"
        assert (await c.post(f"/v1/admin/backends/{b}/essais")).json()["erreur"][
            "code"
        ] == "essai_en_cours"
        async with fabrique()() as s:
            assert await local.reclamer(s, 1) == [essai["id"]]
        with pytest.raises(asyncio.CancelledError):
            await worker_ctx.executer_depuis_worker(essai["id"])
    assert len(set(_vm_simulee()._vms) - vms) == 2
    assert (await _reste(b))[0]["vms"]

    async with fabrique()() as s:
        assert await local.reprendre_orphelins(s) == 1

    def panne(*_a):
        raise RuntimeError("socle injoignable")

    with monkeypatch.context() as mp:
        mp.setattr(_vm_simulee(), "supprimer_marquees", panne)
        assert await local.purger_interrompus() == 1
    essai = (await c.get(f"/v1/admin/backends/{b}/essais")).json()[0]
    assert essai["statut"] == "interrompu" and essai["resteANettoyer"]
    assert await local.purger_interrompus() == 0
    essai = (await c.get(f"/v1/admin/backends/{b}/essais")).json()[0]
    assert essai["statut"] == "interrompu" and not essai["resteANettoyer"]
    assert set(_vm_simulee()._vms) == vms and await _reste(b) == ({}, [])
    assert not await _visible(c, b)


async def test_nettoyage_refuse_est_un_echec_que_l_essai_suivant_solde(client_org, monkeypatch):
    c = await _Deux(client_org).admin()
    b = await _declarer(c)
    vms = set(_vm_simulee()._vms)

    def panne(*_a):
        raise RuntimeError("socle injoignable")

    with monkeypatch.context() as mp:
        mp.setattr(_vm_simulee(), "supprimer_marquees", panne)
        essai = await _essayer(c, b)
    assert essai["statut"] == "echoue" and essai["resteANettoyer"]
    assert essai["etapes"][-1]["statut"] == "echoue"
    assert len(set(_vm_simulee()._vms) - vms) == 2
    async with fabrique()() as s:
        t = await s.scalar(select(Travail).where(Travail.id == essai["id"]))
        assert t.org_id is None and "etape_interrompue" in t.contexte  # le worker réessaiera
        assert "essai" in await depot_backend.secrets(_ctx(s), b)
    assert (await _essayer(c, b))["statut"] == "reussi"
    assert set(_vm_simulee()._vms) == vms and await _reste(b) == ({}, [])
