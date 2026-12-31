"""Sauvegardes planifiées et expiration : l'horloge ouvre, le worker copie, la rétention efface."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from synelia import planification
from synelia.modules.sauvegarde.tests.test_sauvegarde import _creer_vm, _espace, _plan
from synelia.travaux import local
from synelia_db.modeles import Audit, Organisation, Ressource, Travail
from synelia_db.session import fabrique
from synelia_fournisseurs.simule import VmSimulee
from synelia_kernel import erreurs
from synelia_kernel.dates import depuis_iso, iso, maintenant
from synelia_openstack.block_storage import BlockStorageSimule

V = "/v1"


async def _passer(quand) -> list[Travail]:
    """Une passe de l'horloge, puis le worker jusqu'à file vide ; rend les sauvegardes menées."""
    async with fabrique()() as s:
        avant = set((await s.execute(select(Travail.id))).scalars())
    await planification.passer(quand)
    while True:
        async with fabrique()() as s:
            ids = await local.reclamer(s, 50)
        if not ids:
            break
        for i in ids:
            await local.executer_un(i)
    async with fabrique()() as s:
        q = select(Travail).where(Travail.type.in_(("backup.run", "web.backup.run")))
        return [t for t in (await s.execute(q)).scalars() if t.id not in avant]


async def _creer_plan(c, corps: dict) -> dict:
    r = await c.post(f"{V}/sauvegarde/plans", json=corps)
    assert r.status_code == 201, r.text
    return r.json()


async def _points(c) -> list[dict]:
    return (await c.get(f"{V}/sauvegarde/points")).json()["donnees"]


async def _donnees(id_: str, **champs) -> None:
    async with fabrique()() as s:
        r = await s.get(Ressource, id_)
        r.donnees = {**r.donnees, **champs}
        await s.commit()


@pytest.fixture
async def c(client_org):
    await _passer(maintenant())  # la toute première passe ne pose qu'un point de départ
    return client_org


async def test_plan_d_espace_execute_a_l_echeance(c):
    espace = await _espace(c)
    a, b = await _creer_vm(c, espace, "vm-a"), await _creer_vm(c, espace, "vm-b")
    plan = await _creer_plan(c, _plan(espace, "espace"))
    assert plan["ressourcesProtegees"] == 2
    echeance = depuis_iso(plan["prochaineExecution"])

    assert await _passer(echeance - timedelta(minutes=10)) == []
    [t] = await _passer(echeance + timedelta(minutes=5))
    assert t.statut == "done" and t.org_id == c.org_id, t.erreur
    assert {p["resourceId"] for p in await _points(c)} == {a, b}
    # La même échéance ne repasse pas ; trois jours d'arrêt valent une copie, pas trois.
    assert await _passer(echeance + timedelta(minutes=10)) == []
    assert len(await _passer(echeance + timedelta(days=3, hours=1))) == 1
    suivant = (await c.get(f"{V}/sauvegarde/plans/{plan['id']}")).json()
    assert depuis_iso(suivant["prochaineExecution"]) == echeance + timedelta(days=4)


async def test_plan_par_etiquette(c):
    espace = await _espace(c)
    a, b = await _creer_vm(c, espace, "vm-a"), await _creer_vm(c, espace, "vm-b")
    await _donnees(a, tags=["prod"])
    plan = await _creer_plan(c, _plan("prod", "tag"))
    await c.post(f"{V}/sauvegarde/plans/{plan['id']}/execution")
    assert [p["resourceId"] for p in await _points(c)] == [a]
    # Une machine étiquetée après coup entre dans le plan sans qu'on y touche.
    await _donnees(b, tags=["prod"])
    await c.post(f"{V}/sauvegarde/plans/{plan['id']}/execution")
    assert {p["resourceId"] for p in await _points(c)} == {a, b}


async def test_machine_en_echec_ne_prive_pas_les_autres(c, monkeypatch):
    espace = await _espace(c)
    for nom in ("vm-a", "vm-b"):
        await _creer_vm(c, espace, nom)
    plan = await _creer_plan(c, _plan(espace, "espace"))
    origine, appels = VmSimulee.sauvegarder, []

    def _une_sur_deux(self, vm_id, nom):
        appels.append(vm_id)
        if len(appels) == 1:
            raise erreurs.amont_indisponible("hyperviseur", "panne")
        return origine(self, vm_id, nom)

    monkeypatch.setattr(VmSimulee, "sauvegarder", _une_sur_deux)
    await c.post(f"{V}/sauvegarde/plans/{plan['id']}/execution")
    assert len(await _points(c)) == 1
    lu = (await c.get(f"{V}/sauvegarde/plans/{plan['id']}")).json()
    assert lu["dernierResultat"] == "partiel"

    def _panne(self, vm_id, nom):
        raise erreurs.amont_indisponible("hyperviseur", "panne")

    monkeypatch.setattr(VmSimulee, "sauvegarder", _panne)
    r = await c.post(f"{V}/sauvegarde/plans/{plan['id']}/execution")
    assert r.json()["statut"] == "rolled_back" and len(await _points(c)) == 1
    lu = (await c.get(f"{V}/sauvegarde/plans/{plan['id']}")).json()
    assert lu["dernierResultat"] == "echec"


async def test_volumes_de_donnees_copies_avec_la_machine(c, monkeypatch):
    espace = await _espace(c)
    vm = await _creer_vm(c, espace, "vm-a")
    r = await c.post(
        f"{V}/volumes", json={"espaceId": espace, "nom": "data", "tailleGo": 20, "classe": "ssd"}
    )
    assert r.status_code == 202, r.text
    vol = (await c.get(f"{V}/volumes")).json()["donnees"][0]["id"]
    await _donnees(vol, attachedTo=vm)
    plan = await _creer_plan(c, _plan(vm, immutable=False))
    await c.post(f"{V}/sauvegarde/plans/{plan['id']}/execution")
    [p] = await _points(c)
    assert p["resourceType"] == "vm" and p["tailleGo"] == 24.0  # disque système et données

    corps = {"pointId": p["id"], "cible": "origine", "granularite": "complete"}
    r = await c.post(f"{V}/sauvegarde/restaurations", json=corps)
    assert r.json()["statut"] == "done", r.text
    vols = (await c.get(f"{V}/volumes")).json()["donnees"]
    # L'état d'avant reste au client, détaché ; le volume restauré garde sa place.
    assert {v["id"]: v.get("attachedTo") for v in vols}[vol] == vm and len(vols) == 2

    supprimes = []
    monkeypatch.setattr(
        BlockStorageSimule, "supprimer_snapshot", lambda _s, i, **_k: supprimes.append(i)
    )
    r = await c.delete(f"{V}/sauvegarde/points/{p['id']}", params={"confirmation": "vm-a"})
    assert r.status_code == 204 and len(supprimes) == 1


async def test_worker_tue_entre_la_machine_et_ses_volumes(c, monkeypatch):
    """L'image de la machine est faite, pas la copie de son disque de données : la reprise la
    prenait pour une copie entière, et la restauration rendait la machine sans ses données."""
    espace = await _espace(c)
    vm = await _creer_vm(c, espace, "vm-a")
    volume = {"espaceId": espace, "nom": "data", "tailleGo": 20, "classe": "ssd"}
    assert (await c.post(f"{V}/volumes", json=volume)).status_code == 202
    vol = (await c.get(f"{V}/volumes")).json()["donnees"][0]["id"]
    await _donnees(vol, attachedTo=vm)
    plan = await _creer_plan(c, _plan(vm, immutable=False))
    monkeypatch.setenv("SYNELIA_TRAVAUX_EN_LIGNE", "0")
    monkeypatch.setenv("SYNELIA_TRAVAUX_WORKER", "1")
    r = await c.post(f"{V}/sauvegarde/plans/{plan['id']}/execution")
    assert r.status_code == 202, r.text

    def mourir(*_a, **_k):
        raise asyncio.CancelledError  # échappe à `except Exception`, comme un SIGKILL

    jetees = []
    monkeypatch.setattr(VmSimulee, "supprimer_instantane", lambda _s, _v, i: jetees.append(i))
    with monkeypatch.context() as mp:
        mp.setattr(BlockStorageSimule, "creer_snapshot", mourir)
        async with fabrique()() as s:
            ids = await local.reclamer(s, 10)
        with pytest.raises(asyncio.CancelledError):
            await local.executer_un(ids[0])
    async with fabrique()() as s:
        assert await local.reprendre_orphelins(s) == 1
        assert await local.reclamer(s, 10) == ids  # repris seul, sans que personne relance
    await local.executer_un(ids[0])
    [p] = await _points(c)
    assert p["tailleGo"] == 24.0 and len(jetees) == 1  # disque système et données


async def test_expiration(c, monkeypatch):
    espace = await _espace(c)
    vm = await _creer_vm(c, espace, "vm-a")
    plan = await _creer_plan(c, _plan(vm, immutable=False))
    for _ in range(3):
        await c.post(f"{V}/sauvegarde/plans/{plan['id']}/execution")
    # Plus de nouvelle copie pour la suite : seul le ménage nous intéresse.
    await _donnees(plan["id"], prochaineExecution=iso(maintenant() + timedelta(days=900)))
    trois = sorted(await _points(c), key=lambda p: p["date"])
    assert len(trois) == 3
    await _donnees(trois[0]["id"], immuableJusquau=iso(maintenant() + timedelta(days=60)))

    await _passer(maintenant() + timedelta(days=29))
    assert len(await _points(c)) == 3

    # Le socle refuse : la copie reste listée, l'échec se voit, la passe suivante la reprend.
    def _panne(self, vm_id, ref):
        raise erreurs.amont_indisponible("hyperviseur", "panne")

    with monkeypatch.context() as mp:
        mp.setattr(VmSimulee, "supprimer_instantane", _panne)
        await _passer(maintenant() + timedelta(days=32))
    assert len(await _points(c)) == 3
    async with fabrique()() as s:
        q = select(Travail).where(Travail.type == "backup.expiration", Travail.statut == "failed")
        assert len((await s.execute(q)).scalars().all()) == 1

    # La plus récente survit à sa rétention tant que le plan existe, l'immuable à la sienne.
    await _passer(maintenant() + timedelta(days=33))
    assert {p["id"] for p in await _points(c)} == {trois[0]["id"], trois[2]["id"]}
    async with fabrique()() as s:
        q = select(Audit).where(Audit.action == "sauvegarde.copie.expiration")
        assert [a.org_id for a in (await s.execute(q)).scalars()] == [c.org_id]

    r = await c.delete(
        f"{V}/sauvegarde/plans/{plan['id']}", params={"confirmation": "sauvegarde-prod"}
    )
    assert r.status_code == 204
    await _passer(maintenant() + timedelta(days=61))
    assert await _points(c) == []


async def test_une_copie_en_echec_n_arrete_pas_le_menage(c, monkeypatch):
    espace = await _espace(c)
    vm = await _creer_vm(c, espace, "vm-a")
    plan = await _creer_plan(c, _plan(vm, immutable=False))
    for _ in range(4):
        await c.post(f"{V}/sauvegarde/plans/{plan['id']}/execution")
    await _donnees(plan["id"], prochaineExecution=iso(maintenant() + timedelta(days=900)))
    origine, appels = VmSimulee.supprimer_instantane, []

    def _premiere_en_panne(self, vm_id, ref):
        appels.append(ref)
        if len(appels) == 1:
            raise RuntimeError("connexion coupée")
        origine(self, vm_id, ref)

    monkeypatch.setattr(VmSimulee, "supprimer_instantane", _premiere_en_panne)
    await _passer(maintenant() + timedelta(days=32))
    assert len(appels) == 3 and len(await _points(c)) == 2


async def test_organisation_suspendue_et_file_bornee(c):
    from synelia.modules.sauvegarde.planifie import EN_VOL_MAX

    espace = await _espace(c)
    vm = await _creer_vm(c, espace, "vm-a")
    for i in range(EN_VOL_MAX + 2):
        await _creer_plan(c, _plan(vm, nom=f"plan-{i}"))
    demain = maintenant() + timedelta(days=2)

    async def _statut(valeur: str) -> None:
        async with fabrique()() as s:
            q = update(Organisation).where(Organisation.id == c.org_id).values(statut=valeur)
            await s.execute(q)
            await s.commit()

    await _statut("suspendue")
    assert await _passer(demain) == []
    await _statut("active")
    assert len(await _passer(demain + timedelta(minutes=5))) == EN_VOL_MAX
    assert len(await _passer(demain + timedelta(minutes=10))) == 2


async def test_sauvegarde_web_planifiee_puis_expiree(c):
    from synelia.modules.web_backup.tests.test_web_backup import _creer_hebergement

    h = await _creer_hebergement(c, "backup-planifie.com")
    url = f"{V}/web/backup"
    s = (await c.get(url, params={"hebergementId": h["id"]})).json()["donnees"][0]
    d = maintenant() + timedelta(days=2)
    [t] = await _passer(d)
    assert t.type == "web.backup.run" and t.statut == "done", t.erreur
    assert await _passer(d + timedelta(minutes=5)) == []
    [t2] = await _passer(d + timedelta(days=1))
    executions = (await c.get(f"{url}/{s['id']}")).json()["executions"]
    assert [e["id"] for e in executions] == [t2.id, t.id]

    # Suspendue par le client : plus de copie, mais les anciennes expirent quand même.
    await c.patch(f"{url}/{s['id']}", json={"actif": False})
    assert await _passer(d + timedelta(days=20)) == []
    lu = (await c.get(f"{url}/{s['id']}")).json()
    assert lu["executions"] == [] and lu["espaceOccupeGo"] == 0
