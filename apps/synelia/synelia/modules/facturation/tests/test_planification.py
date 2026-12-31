"""Horloge des tâches planifiées, et ce que chacune fait : cycle, relances, relevé, certificats.

Tourne sur SQLite ; `SYNELIA_TEST_PG_URL` (rôle non superutilisateur) ajoute la concurrence
réelle entre workers et la RLS, que SQLite ne sait pas éprouver."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select, update
from synelia import planification
from synelia.modules.facturation import cycle, metrologie
from synelia.planification import PLANIFICATIONS
from synelia.travaux import local, moteur
from synelia.travaux.worker_ctx import contexte_travail
from synelia_contract import modeles as m
from synelia_db.modeles import Organisation, Ressource, Travail
from synelia_db.session import fabrique
from synelia_kernel import courriel
from synelia_kernel.config import reglages
from synelia_kernel.dates import iso, maintenant
from synelia_kernel.ids import nouvel_id

CYCLE, RELANCES, RELEVE, SSL, ALERTES, *_ = PLANIFICATIONS


def _le(*a: int) -> datetime:
    return datetime(*a, tzinfo=UTC)


@pytest.fixture
def auto(client, monkeypatch):
    monkeypatch.setattr(reglages(), "facturation_auto", True)


@pytest.fixture
def courriels(monkeypatch):
    envois: list[tuple[str, str]] = []

    async def _envoyer(destinataire, sujet, *_a, **_k):
        envois.append((destinataire, sujet))

    monkeypatch.setattr(courriel, "envoyer", _envoyer)
    monkeypatch.setattr(courriel, "configure", lambda: True)
    return envois


async def _vider_file() -> None:
    async with fabrique()() as s:
        ids = await local.reclamer(s, 50)
    for i in ids:
        await local.executer_un(i)


async def _passer(quand: datetime) -> list[Travail]:
    """Une passe de l'horloge puis du worker ; rend les travaux qu'elle a ouverts."""
    ouverts = await planification.passer(quand)
    await _vider_file()
    async with fabrique()() as s:
        return [await s.get(Travail, i) for i in ouverts]


async def _factures(mois: str) -> list[dict]:
    async with fabrique()() as s:
        q = select(Ressource.donnees).where(Ressource.type == "facture")
        return [d for d in (await s.execute(q)).scalars() if d["periode"] == mois]


async def _org(nom: str, **champs) -> str:
    async with fabrique()() as s:
        o = Organisation(
            **{"nom": nom, "tenant_plan": "espace-pro", "cree_le": _le(2026, 1, 1), **champs}
        )
        s.add(o)
        await s.commit()
        return o.id


async def _facture(id_: str, org_id: str, echeance: date, statut="emise", total=1180) -> None:
    f = {
        "id": id_,
        "orgId": org_id,
        "numero": f"TEST-{id_}",
        "periode": "2026-01",
        "lignes": [],
        "sousTotal": 1000,
        "tvaPct": 18,
        "total": total,
        "devise": "XOF",
        "statut": statut,
        "pdfUrl": "",
        "echeance": echeance.isoformat(),
    }
    async with fabrique()() as s:
        s.add(Ressource(id=id_, org_id=org_id, type="facture", nom=f["numero"], donnees=f))
        await s.commit()


# ── horloge ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("p", "quand", "precedente", "suivante"),
    [
        (CYCLE, _le(2026, 12, 31, 14), _le(2026, 12, 1, 2), _le(2027, 1, 1, 2)),
        (CYCLE, _le(2027, 1, 1, 1, 59), _le(2026, 12, 1, 2), _le(2027, 1, 1, 2)),
        (CYCLE, _le(2027, 1, 1, 2), _le(2027, 1, 1, 2), _le(2027, 2, 1, 2)),
        (CYCLE, _le(2027, 2, 28, 5), _le(2027, 2, 1, 2), _le(2027, 3, 1, 2)),
        (RELANCES, _le(2027, 1, 1, 5), _le(2026, 12, 31, 6), _le(2027, 1, 1, 6)),
        (RELEVE, _le(2027, 1, 1, 0, 30), _le(2027, 1, 1), _le(2027, 1, 1, 1)),
        (SSL, _le(2027, 1, 1, 3, 0, 1), _le(2027, 1, 1, 3), _le(2027, 1, 2, 3)),
        (ALERTES, _le(2027, 1, 1, 0, 4, 59), _le(2027, 1, 1), _le(2027, 1, 1, 0, 5)),
        (ALERTES, _le(2027, 1, 1, 0, 5), _le(2027, 1, 1, 0, 5), _le(2027, 1, 1, 0, 10)),
    ],
)
def test_echeances(p, quand, precedente, suivante):
    assert p.precedente(quand) == precedente
    assert p.suivante(quand) == suivante


def test_rattrapage_borne():
    # Trois cycles manqués : les deux derniers seulement ; les autres tâches, la dernière.
    assert CYCLE.dues(_le(2026, 9, 1, 2), _le(2026, 12, 5)) == [
        _le(2026, 11, 1, 2),
        _le(2026, 12, 1, 2),
    ]
    assert RELEVE.dues(_le(2026, 12, 1), _le(2026, 12, 5)) == [_le(2026, 12, 5)]
    assert CYCLE.dues(_le(2026, 12, 1, 2), _le(2026, 12, 5)) == []


async def test_chaque_planification_a_un_executeur(client):
    """La panne d'origine : sans exécuteur, un type tombe sur la simulation et finit `done`."""
    for p in PLANIFICATIONS:
        assert p.type_travail in moteur._EXECUTEURS, p.type_travail


async def test_premiere_passe_ne_fait_rien_pour_le_passe(auto, courriels):
    assert await _passer(_le(2026, 12, 31, 14)) == []
    assert await _factures("2026-11") == [] and courriels == []
    # Une seconde passe dans la même minute non plus.
    assert await _passer(_le(2026, 12, 31, 14)) == []


async def test_facturation_eteinte_par_defaut(client, courriels):
    assert reglages().facturation_auto is False
    await _passer(_le(2026, 12, 31, 14))
    types = {t.type for t in await _passer(_le(2027, 1, 1, 7))}
    assert types == {p.type_travail for p in PLANIFICATIONS if not p.facturation}
    assert types.isdisjoint({CYCLE.type_travail, RELANCES.type_travail})
    assert await _factures("2026-12") == [] and courriels == []


async def test_deux_horloges_une_seule_execution(auto):
    await planification.passer(_le(2026, 12, 31, 14))
    passes = await asyncio.gather(*(planification.passer(_le(2027, 1, 1, 7)) for _ in range(3)))
    ouverts = [i for p in passes for i in p]
    assert len(ouverts) == len(set(ouverts)) == len(PLANIFICATIONS)


async def test_un_echec_est_repris_puis_abandonne(auto, monkeypatch):
    async def _casse(*_a, **_k):
        raise RuntimeError("panne")

    await _passer(_le(2026, 12, 31, 14))
    monkeypatch.setattr(cycle.ExecuteurCycleFacturation, "terminer", _casse)
    maint = maintenant()
    [t] = [t for t in await _passer(_le(2027, 1, 1, 2)) if t.type == "facturation.cycle"]
    assert t.statut == "failed" and t.essai == 1
    for _ in range(planification.ESSAIS_MAX + 2):
        async with fabrique()() as s:
            # Pas de reprise avant le délai, une seule après.
            await planification._reprendre(s, CYCLE, maint + timedelta(minutes=1))
            assert (await s.get(Travail, t.id, populate_existing=True)).statut == "failed"
            await planification._reprendre(s, CYCLE, maint + timedelta(minutes=20))
        await _vider_file()
    async with fabrique()() as s:
        assert (await s.get(Travail, t.id)).essai == planification.ESSAIS_MAX


async def test_temporal_recoit_le_travail(client, monkeypatch):
    lances = []

    async def _lancer(travail):
        lances.append(travail.type)

    from synelia.travaux import temporal

    monkeypatch.setattr(reglages(), "temporal_adresse", "temporal:7233")
    monkeypatch.setattr(temporal, "lancer", _lancer)
    await planification.passer(_le(2026, 12, 31, 14))
    await planification.passer(_le(2026, 12, 31, 15))
    assert RELEVE.type_travail in lances
    assert lances == [
        p.type_travail for p in PLANIFICATIONS if p.heure is None and not p.facturation
    ]


# ── cycle mensuel ────────────────────────────────────────────────────────────
async def test_cycle_facture_une_fois_le_mois_precedent(auto, courriels):
    a = await _org("Alpha")
    await _org("Née après", cree_le=_le(2027, 1, 1, 1))
    await _org("Suspendue", statut="suspendue")
    vide = await _org("Vide", tenant_plan=None)
    await _passer(_le(2026, 12, 31, 14))
    [t] = [t for t in await _passer(_le(2027, 1, 1, 2)) if t.type == "facturation.cycle"]
    assert t.statut == "done", t.erreur

    factures = {f["orgId"]: f for f in await _factures("2026-12")}
    assert a in factures and vide not in factures  # rien à facturer : pas de facture à 0
    assert factures[a]["numero"].startswith("SYN-2026-")
    assert date.fromisoformat(factures[a]["echeance"]) == date.today() + timedelta(days=10)
    async with fabrique()() as s:
        noms = {o.id: o.nom for o in (await s.execute(select(Organisation))).scalars()}
    assert not {"Née après", "Suspendue"} & {noms[o] for o in factures}
    envois = len(courriels)

    # Rejouer le même travail ne facture ni n'écrit à personne une seconde fois.
    async with fabrique()() as s:
        await s.execute(update(Travail).where(Travail.id == t.id).values(statut="running"))
        await s.commit()
    await local.executer_un(t.id)
    assert {f["orgId"]: f for f in await _factures("2026-12")} == factures
    assert len(courriels) == envois
    async with fabrique()() as s:
        c = (await s.get(Ressource, "2027-01")).donnees
    assert c["statut"] == "termine" and c["facturesEmises"] == len(factures)


@pytest.mark.parametrize("espace_supprime", [False, True])
async def test_avance_deduite_des_factures(auto, courriels, monkeypatch, espace_supprime):
    """Premier mois partiel couvert, reste reporté sur la facture suivante, même si l'Espace payé
    d'avance n'existe plus. Chaque franc ne sert qu'une fois."""
    from types import SimpleNamespace

    from synelia.modules.facturation import avance, paystack, service

    usage = {"2026-12": 10_000, "2027-01": 50_000}
    vraie = metrologie.consommation

    async def _consommation(ctx, periode, *a, **k):
        cons = await vraie(ctx, periode, *a, **k)
        ht = usage[periode] if ctx.org_id in (org, autre) else 0
        return {**cons, "total": ht, "postes": [dict.fromkeys(metrologie.FAMILLES, 1)]}

    monkeypatch.setattr(metrologie, "consommation", _consommation)
    org = await _org("Avance", tenant_plan=None, cree_le=_le(2026, 12, 20))
    autre = await _org("Sans avance", tenant_plan=None)
    espace = nouvel_id()
    async with fabrique()() as s:
        ctx = SimpleNamespace(session=s)
        await service.crediter(ctx, org, "Prépaiement Paystack", 53_100)
        await service.crediter(
            ctx, org, "Paiement facture SYN-1", 999
        )  # un règlement, pas un solde
        s.add(Ressource(id=espace, org_id=org, type="espace", nom="EC-ABJ-01", donnees={}))
        retenue = service.Ecriture(
            id=nouvel_id(), orgId=org, libelle="Avance", type=avance.RETENUE, montant=53_100
        ).model_dump()
        s.add(
            Ressource(
                id=retenue["id"], org_id=org, type="ecriture", parent_id=espace, donnees=retenue
            )
        )
        await s.commit()

    async def etat() -> tuple[int, int]:
        """(solde, part encore réservée à l'Espace)"""
        async with fabrique()() as s:
            ctx = paystack._ContexteService(session=s, reglages=reglages(), org_id_force=org)
            reserve = (await s.get(Ressource, retenue["id"])).donnees["montant"]
            return await service.solde_credit(ctx), reserve

    await _passer(_le(2026, 12, 31, 14))
    [t] = [t for t in await _passer(_le(2027, 1, 1, 2)) if t.type == "facturation.cycle"]
    f = {f["orgId"]: f for f in await _factures("2026-12")}
    assert (f[org]["sousTotal"], f[org]["total"], f[org]["avanceDeduite"]) == (
        10_000,
        11_800,
        11_800,
    )
    assert (f[org]["statut"], f[org]["moyen"]) == ("payee", "prepaye")
    assert cycle._annonce(f[org]).endswith("Vous n'avez rien à payer.")
    assert "avanceDeduite" not in f[autre] and f[autre]["statut"] == "emise"
    assert await etat() == (41_300, 41_300)

    # Rejouer le cycle ne déduit pas une seconde fois.
    async with fabrique()() as s:
        await s.execute(update(Travail).where(Travail.id == t.id).values(statut="running"))
        if espace_supprime:
            await s.execute(
                update(Ressource).where(Ressource.id == espace).values(supprime_le=maintenant())
            )
        await s.commit()
    await local.executer_un(t.id)
    assert await etat() == (41_300, 41_300)

    await _passer(_le(2027, 2, 1, 2))
    f = {f["orgId"]: f for f in await _factures("2027-01")}[org]
    # L'horloge simulée a pu dépasser l'échéance : due, relancée ou non.
    assert (f["total"], f["avanceDeduite"]) == (59_000, 41_300) and f["statut"] != "payee"
    assert "Net à payer : 17700 XOF." in cycle._annonce(f)
    assert await etat() == (0, 41_300 if espace_supprime else 0)

    async with fabrique()() as s:
        ctx = paystack._ContexteService(session=s, reglages=reglages(), org_id_force=org)
        contenu = (await service.pdf_facture(ctx, f["id"]))[1]
        assert b"-41 300 FCFA" in contenu and b"17 700 FCFA" in contenu

    # Seul le net solde la facture.
    async def payer(montant: int) -> bool:
        ref = paystack.generer_reference(org, f["id"])
        return await paystack.enregistrer_paiement(
            org, f["id"], montant, moyen="carte", reference=ref
        )

    assert not await payer(59_000)
    assert await payer(17_700)
    assert {f["orgId"]: f for f in await _factures("2027-01")}[org]["statut"] == "payee"
    assert (await etat())[0] == 0


async def test_cycle_rattrape_un_mois_manque(auto, courriels):
    a = await _org("Alpha")
    await _passer(_le(2026, 9, 20))
    travaux = [t for t in await _passer(_le(2026, 11, 3)) if t.type == "facturation.cycle"]
    assert [t.contexte["periode"] for t in travaux] == ["2026-10", "2026-11"]
    for mois in ("2026-09", "2026-10"):
        assert [f["orgId"] for f in await _factures(mois)].count(a) == 1


async def test_cycle_manuel_puis_planifie(client, auto, courriels):
    """Un cycle partiel lancé à la main n'est pas refacturé, le planifié complète."""
    a, b = await _org("Alpha"), await _org("Beta")
    r = await client.post("/v1/admin/facturation/cycle", json={"periode": "2027-01", "orgIds": [a]})
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    await _passer(_le(2026, 12, 31, 14))
    await _passer(_le(2027, 1, 1, 2))
    orgs = [f["orgId"] for f in await _factures("2026-12")]
    assert orgs.count(a) == 1 and orgs.count(b) == 1


async def test_cycle_reprend_apres_un_echec_partiel(auto, courriels, monkeypatch):
    a, b = await _org("Alpha"), await _org("Beta")
    origine = cycle.construire_facture

    async def _casse(ctx, org, periode):
        if org.id == b:
            raise RuntimeError("amont muet")
        return await origine(ctx, org, periode)

    monkeypatch.setattr(cycle, "construire_facture", _casse)
    await _passer(_le(2026, 12, 31, 14))
    [t] = [t for t in await _passer(_le(2027, 1, 1, 2)) if t.type == "facturation.cycle"]
    assert t.statut == "failed"
    async with fabrique()() as s:
        c = (await s.get(Ressource, "2027-01")).donnees
    assert c["statut"] == "partiel" and c["echecs"][0]["orgId"] == b

    monkeypatch.setattr(cycle, "construire_facture", origine)
    async with fabrique()() as s:
        await planification._reprendre(s, CYCLE, maintenant() + timedelta(minutes=20))
    await _vider_file()
    factures = await _factures("2026-12")
    orgs = [f["orgId"] for f in factures]
    assert orgs.count(a) == 1 and orgs.count(b) == 1
    assert len({f["numero"] for f in factures}) == len(factures)


async def test_panne_smtp_ne_defait_pas_la_facture(auto, monkeypatch):
    async def _panne(*_a, **_k):
        raise OSError("SMTP muet")

    monkeypatch.setattr(courriel, "envoyer", _panne)
    await _passer(_le(2026, 12, 31, 14))
    [t] = [t for t in await _passer(_le(2027, 1, 1, 2)) if t.type == "facturation.cycle"]
    assert t.statut == "done" and await _factures("2026-12")


async def test_apercu_n_ecrit_rien(auto, courriels):
    await _org("Alpha")
    lignes = await planification.apercu(_le(2026, 12, 31, 14))
    assert any("Alpha" in x for x in lignes)
    assert await _factures("2026-12") == [] and courriels == []
    async with fabrique()() as s:
        q = select(Travail).where(Travail.cible_type == planification.CIBLE)
        assert (await s.execute(q)).first() is None


# ── relances ─────────────────────────────────────────────────────────────────
async def test_relances_par_palier_une_seule_fois(client, auto, courriels):
    jour = date(2027, 1, 20)
    for id_, retard, statut in [
        ("f-0", 0, "emise"),
        ("f-1", 1, "emise"),
        ("f-5", 5, "emise"),
        ("f-8", 8, "impayee"),
        ("f-payee", 1, "payee"),
        ("f-vieille", 100, "emise"),
    ]:
        await _facture(id_, client.org_id, jour - timedelta(days=retard), statut)
    await _facture("f-nulle", client.org_id, jour - timedelta(days=1), total=0)

    await _passer(_le(2027, 1, 19, 12))
    [t] = [t for t in await _passer(_le(2027, 1, 20, 6)) if t.type == "facturation.relances"]
    assert t.statut == "done", t.erreur
    assert sorted(s for _, s in courriels) == [
        "Rappel : facture TEST-f-1 — Synelia Cloud",
        "Rappel : facture TEST-f-8 — Synelia Cloud",
    ]
    statuts = {f["id"]: f["statut"] for f in await _factures("2026-01")}
    assert statuts == {
        "f-0": "emise",  # échéance le jour même : pas encore en retard
        "f-1": "impayee",
        "f-5": "impayee",
        "f-8": "impayee",
        "f-payee": "payee",
        "f-vieille": "impayee",
        "f-nulle": "emise",
    }
    courriels.clear()
    # Lendemain : mêmes paliers déjà envoyés ; f-0 vient d'atteindre J+1.
    await _passer(_le(2027, 1, 21, 6))
    assert [s for _, s in courriels] == ["Rappel : facture TEST-f-0 — Synelia Cloud"]


async def test_relance_sans_smtp_reste_due(client, auto, courriels, monkeypatch):
    """Rien n'est noté comme envoyé tant que rien ne peut partir ; la reprise relance."""
    await _facture("f-1", client.org_id, date(2027, 1, 19))
    monkeypatch.setattr(courriel, "configure", lambda: False)
    await _passer(_le(2027, 1, 19, 12))
    [t] = [t for t in await _passer(_le(2027, 1, 20, 6)) if t.type == "facturation.relances"]
    assert t.statut == "failed" and "SMTP" in t.erreur["message"] and courriels == []

    monkeypatch.setattr(courriel, "configure", lambda: True)
    await _passer(_le(2027, 1, 21, 6))
    assert [s for _, s in courriels] == ["Rappel : facture TEST-f-1 — Synelia Cloud"]


# ── métrologie ───────────────────────────────────────────────────────────────
async def test_releve_horaire_alimente_la_consommation(client):
    """Une VM supprimée avant la fin du mois reste facturée pour les heures où elle a tourné."""
    vm = m.Vm(
        id=nouvel_id(),
        espaceId="espace-test",
        nom="vm-relevee",
        os="ubuntu-24.04",
        vcpu=4,
        ramGo=8,
        diskGo=100,
        ips=[],
        statut="running",
        hardware=m.MateielVirtuel(scsiControllers=1, nics=1, usb=False, secureBoot=False),
        site="ABJ",
    )
    async with fabrique()() as s:
        ctx = contexte_travail(s, Travail(id="x", type="x", org_id=client.org_id, contexte={}))
        socle = sum(p["vcpu"] for p in await metrologie.postes(ctx))
        s.add(
            Ressource(
                id=vm.id,
                org_id=client.org_id,
                type="vm",
                nom=vm.nom,
                donnees=vm.model_dump(mode="json"),
            )
        )
        await s.commit()

    await _passer(_le(2026, 9, 10, 9, 5))
    [t] = [t for t in await _passer(_le(2026, 9, 10, 10, 5)) if t.type == "metrologie.releve"]
    assert t.statut == "done", t.erreur
    async with fabrique()() as s:
        await s.delete(await s.get(Ressource, vm.id))
        await s.execute(update(Travail).where(Travail.id == t.id).values(statut="running"))
        await s.commit()
    await local.executer_un(t.id)  # rejouée, la même heure ne compte pas deux fois
    await _passer(_le(2026, 9, 10, 11, 5))

    r = await client.get("/v1/facturation/consommation", params={"periode": "2026-09"})
    jours = {j["date"]: j["vcpuHeures"] for j in r.json()["jours"]}
    # Une heure avec la VM, une sans : la moitié. Avant le premier relevé, le parc présent.
    assert jours["2026-09-10"] == (socle + vm.vcpu / 2) * 24
    assert jours["2026-09-11"] == jours["2026-09-10"]
    assert jours["2026-09-09"] == socle * 24


async def test_releve_trafic_sans_le_facturer_et_bases_facturees(client, monkeypatch):
    """Le trafic se lit par différence de compteurs, à cheval sur minuit et malgré un redémarrage ;
    sans prix, il ne change pas le montant. Une base se paie comme des VM de sa taille."""
    from synelia_fournisseurs.metriques import MetriquesSimulees

    vm = m.Vm(
        id=nouvel_id(),
        espaceId="espace-test",
        nom="vm-bavarde",
        os="ubuntu-24.04",
        vcpu=1,
        ramGo=2,
        diskGo=20,
        ips=[],
        statut="running",
        hardware=m.MateielVirtuel(scsiControllers=1, nics=1, usb=False, secureBoot=False),
        site="ABJ",
    )
    base = m.BaseManagee(
        id=nouvel_id(),
        espaceId="espace-test",
        nom="base-relevee",
        moteur="postgresql",
        version="16",
        palier="xl1",
        ha=False,
        tailleGo=100,
        connexions=m.Connexions(actives=0, max=100),
        replicas=1,
        statut="running",
        pitr=False,
        host="10.0.0.5",
    )
    en_creation = base.model_copy(update={"id": nouvel_id(), "nom": "base-a-venir", "host": ""})
    compteur: dict[str, int | None] = {}
    monkeypatch.setattr(
        MetriquesSimulees, "octets_sortants", lambda _s, spec: compteur.get(spec.id)
    )

    async def _ajouter(type_: str, x, secrets=None) -> None:
        async with fabrique()() as s:
            s.add(
                Ressource(
                    id=x.id,
                    org_id=client.org_id,
                    type=type_,
                    nom=x.nom,
                    donnees=x.model_dump(mode="json"),
                    secrets=secrets or {},
                )
            )
            await s.commit()

    async def _conso() -> dict:
        async with fabrique()() as s:
            ctx = contexte_travail(s, Travail(id="x", type="x", org_id=client.org_id, contexte={}))
            return await metrologie.consommation(ctx, "2026-09")

    await _ajouter("vm", vm)
    montant = (await _conso())["total"]
    await _ajouter("base_managee", en_creation)
    assert (await _conso())["total"] == montant
    # D'avant les machines à la taille du palier : xl1 y tournait sur la même que m1.
    ancienne = base.model_copy(update={"id": nouvel_id(), "nom": "ancienne", "replicas": 0})
    await _ajouter("base_managee", ancienne)
    avec_ancienne = (await _conso())["total"]
    assert avec_ancienne - montant == pytest.approx(metrologie.mensuel(2, 8, 100), abs=30)
    montant = avec_ancienne
    await _ajouter("base_managee", base, {"gestion": "x"})
    avec_base = (await _conso())["total"]
    # Primaire et réplica : deux fois 16 vCPU, 64 Go de RAM et 100 Go, sur les 30 jours de septembre.
    assert avec_base - montant == pytest.approx(2 * metrologie.mensuel(16, 64, 100), abs=30)
    estimee = await client.post(
        "/v1/facturation/estimation",
        json={"type": "base", "specification": {"palier": "xl1", "tailleGo": 100, "replicas": 1}},
    )
    assert estimee.json()["lignes"][0]["prixUnitaire"] == 2 * metrologie.mensuel(16, 64, 100)

    await _passer(_le(2026, 9, 10, 20, 5))
    for heure, lu in [
        (_le(2026, 9, 10, 21, 5), 5_000_000_000),  # premier passage : point de départ
        (_le(2026, 9, 10, 22, 5), 7_000_000_000),
        (_le(2026, 9, 10, 23, 5), None),  # socle muet : rattrapé au passage suivant
        (_le(2026, 9, 11, 0, 5), 8_000_000_000),  # minuit : encore le 10
        (_le(2026, 9, 11, 1, 5), 500_000_000),  # redémarrée
    ]:
        compteur[vm.id] = lu
        [t] = [t for t in await _passer(heure) if t.type == "metrologie.releve"]
        assert t.statut == "done", t.erreur

    cons = await _conso()
    jours = {j["date"].isoformat(): j["egressGo"] for j in cons["jours"]}
    assert jours["2026-09-10"] == 3 and jours["2026-09-11"] == 0.5
    assert jours["2026-09-12"] is None
    assert cons["nonFacture"]["traficSortantGo"] == 3.5
    assert cons["total"] == avec_base

    r = await client.get("/v1/facturation/consommation", params={"periode": "2026-09"})
    par_jour = {j["date"]: j for j in r.json()["jours"]}
    assert par_jour["2026-09-10"]["egressGo"] == 3 and "egressGo" not in par_jour["2026-09-12"]
    apercu = await planification.apercu(_le(2026, 9, 20))
    assert any(x.endswith(" : 3.5 Go") for x in apercu)


async def test_projet_sur_sa_machine_drive_et_gabarits(client):
    """La machine d'un projet se paie à sa taille de création, sans ses services ; un Drive au
    siège souscrit ; un gabarit s'affiche au prix facturé."""
    from synelia.modules.projets.service import depot_projet, depot_service, taille_hote
    from synelia.modules.web_drive.service import construire_drive
    from synelia.modules.web_drive.service import depot as depot_drive

    async with fabrique()() as s:
        ctx = contexte_travail(s, Travail(id="x", type="x", org_id=client.org_id, contexte={}))

        async def cout() -> int:
            return sum(p[f] for p in await metrologie.postes(ctx) for f in metrologie.FAMILLES)

        depart = await cout()
        projet = m.Projet.model_validate(
            {
                "id": nouvel_id(),
                "nom": "Dédié",
                "description": "",
                "icone": "",
                "espaceId": "espace-test",
                "cree": maintenant(),
                "environnements": ["production"],
                "etiquettes": [],
                "clusterId": "",
                "variables": [],
                "cible": "vm",
            }
        )
        await depot_projet.creer(ctx, projet)
        assert await cout() == depart  # pas encore de machine
        await depot_projet.definir_secrets(
            ctx, projet.id, {"pve_hote_id": "h1", **taille_hote(4, 8, 60)}
        )
        service = m.ServiceProjet(
            id=nouvel_id(),
            projetId=projet.id,
            nom="web",
            type="application",
            environnement="production",
            statut="running",
            ressources=m.Ressources(cpu=2, ramMo=4096, diskGo=30),
            emplacement=m.Emplacement1(site="ABJ", backend="openstack-abj"),
            derniereMaj=maintenant(),
            coutMensuel=0,
            sieges=m.Sieges(attribues=0, souscrits=0),
            portConteneur=80,
        )
        await depot_service.creer(ctx, service, parent_id=projet.id)
        machine = metrologie.mensuel(4, 8, 60)
        assert await cout() - depart == pytest.approx(machine, abs=2)

        drive = construire_drive("facture.test", "pro", 12)
        await depot_drive.creer(ctx, drive)
        assert await cout() - depart == pytest.approx(machine, abs=2)  # pas encore livré
        await depot_drive.modifier(ctx, drive.id, {"actif": True})
        assert await cout() - depart == pytest.approx(machine + 12 * 1000, abs=2)
        await s.commit()

    r = await client.get("/v1/projets/synthese")
    assert r.json()["coutMensuel"] >= machine
    assert (await client.get(f"/v1/projets/{projet.id}")).json()["coutMachine"] == machine
    for g in (await client.get("/v1/catalogue/gabarits")).json():
        assert g["prixMensuel"] == metrologie.mensuel(g["vcpu"], g["ramGo"], g["diskGo"])


async def test_ventilation_suit_l_usage_releve(client):
    """Une ressource disparue garde sa part, sous son application, dans le mois où elle a tourné."""
    ligne = {"espace": "parti", "site": "ABJ", "application": "Ancienne", "vcpu": 1, "ram": 0}
    ligne |= {"go": 0, "Calcul": 6000, "Stockage": 0, "Réseau": 2000}
    async with fabrique()() as s:
        s.add(
            Ressource(
                id=nouvel_id(),
                org_id=client.org_id,
                type=metrologie.TYPE_RELEVE,
                nom="2026-09-01",
                donnees={"heures": [0], "postes": [ligne]},
            )
        )
        await s.commit()
    total = (await client.get("/v1/facturation/consommation?periode=2026-09")).json()["total"]
    for axe, attendu in [
        ("application", {"Ancienne": total}),
        ("espace", {"parti": total}),
        ("famille", {"Calcul": total * 3 // 4, "Stockage": 0, "Réseau": total // 4}),
    ]:
        r = await client.get(f"/v1/facturation/ventilation?axe={axe}&periode=2026-09")
        obtenu = {x["label"]: x["montant"] for x in r.json()["lignes"]}
        assert obtenu.keys() == attendu.keys()
        assert all(abs(obtenu[k] - v) <= 1 for k, v in attendu.items()), (axe, obtenu)


# ── certificats ──────────────────────────────────────────────────────────────
async def _certificat(org_id: str, hote: str, jours: int, **champs) -> None:
    c = m.Certificat(
        **{
            "id": hote,
            "hote": hote,
            "type": "letsencrypt",
            "emetteur": "Let's Encrypt",
            "emisLe": date.today(),
            "expire": date.today() + timedelta(days=jours),
            "renouvellementAuto": True,
            "prixAnnuel": 0,
            "etat": "actif",
            "algorithme": "RSA-2048",
            "validationDomaine": "dns",
            **champs,
        }
    )
    async with fabrique()() as s:
        s.add(
            Ressource(
                id=c.id,
                org_id=org_id,
                type="web_certificat",
                nom=hote,
                statut=c.etat,
                donnees=c.model_dump(mode="json"),
            )
        )
        await s.commit()


async def _expirations() -> dict[str, str]:
    async with fabrique()() as s:
        q = select(Ressource).where(Ressource.id.like("%.auto.test"))
        return {r.id: r.donnees["expire"] for r in (await s.execute(q)).scalars()}


async def test_ssl_renouvelle_les_certificats_proches_de_la_fin(client, monkeypatch):
    autre = await _org("Alpha")
    await _certificat(client.org_id, "proche.auto.test", 10)
    await _certificat(autre, "voisin.auto.test", 10)
    await _certificat(client.org_id, "loin.auto.test", 60)
    await _certificat(client.org_id, "manuel.auto.test", 10, renouvellementAuto=False)
    await _certificat(client.org_id, "revoque.auto.test", 10, etat="revoque")
    avant = await _expirations()
    trois_h = maintenant().replace(hour=3, minute=0, second=0, microsecond=0)

    # Infrastructure réelle sans autorité : ne rien prétendre.
    await _passer(trois_h - timedelta(days=2))
    monkeypatch.setattr(reglages(), "fournisseur", "openstack")
    await _passer(trois_h - timedelta(days=1))
    assert await _expirations() == avant

    monkeypatch.setattr(reglages(), "fournisseur", "simule")
    [t] = [t for t in await _passer(trois_h) if t.type == "web.ssl.renouvellement_auto"]
    assert t.statut == "done", t.erreur
    apres = await _expirations()
    neuf = (date.today() + timedelta(days=90)).isoformat()
    assert apres == {**avant, "proche.auto.test": neuf, "voisin.auto.test": neuf}


# ── Postgres : concurrence réelle et RLS ─────────────────────────────────────
@pytest.mark.skipif(not os.environ.get("SYNELIA_TEST_PG_URL"), reason="SYNELIA_TEST_PG_URL absente")
async def test_postgres_workers_concurrents(monkeypatch, courriels):
    """Quatre exécutions simultanées du même cycle, dont une scellée sur une organisation
    (cycle lancé par un administrateur) : une facture par organisation, numéros sans doublon."""
    from sqlalchemy import text
    from synelia.app import routeurs_modules
    from synelia_db import session as db
    from synelia_db.base import Base

    routeurs_modules()
    await db.fermer()
    monkeypatch.setenv("SYNELIA_DATABASE_URL", os.environ["SYNELIA_TEST_PG_URL"])
    reglages.cache_clear()
    try:
        async with db.engine().begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await db.initialiser_schema()
        async with fabrique()() as s:
            assert not (
                await s.execute(text("SELECT rolsuper FROM pg_roles WHERE rolname=current_user"))
            ).scalar_one()
            s.add(
                Ressource(
                    id="offre-pro",
                    type="offre",
                    nom="Espace Pro",
                    donnees={
                        "id": "offre-pro",
                        "code": "espace-pro",
                        "nom": "Espace Pro",
                        "categorie": "espace_cloud",
                        "specs": "",
                        "caracteristiques": [],
                        "prix": 50000,
                        "statut": "publiee",
                        "souscriptionsActives": 0,
                    },
                )
            )
            await s.commit()
        orgs = [await _org(f"Org {i}") for i in range(8)]
        async with fabrique()() as s:
            for i in range(4):
                s.add(
                    Travail(
                        id=f"cycle-{i}",
                        org_id=orgs[0] if i == 0 else None,
                        type="facturation.cycle",
                        label="cycle",
                        statut="running",
                        taches=[],
                        started_at=maintenant(),
                        contexte={"periode": "2027-01", "echeance": iso(_le(2027, 1, 1, 2))},
                    )
                )
            await s.commit()
        await asyncio.gather(
            *(asyncio.create_task(local.executer_un(f"cycle-{i}")) for i in range(4))
        )
        async with fabrique()() as s:
            for i in range(4):
                t = await s.get(Travail, f"cycle-{i}")
                assert t.statut == "done", t.erreur
        factures = await _factures("2026-12")
        assert sorted(f["orgId"] for f in factures) == sorted(orgs)
        assert sorted(f["numero"] for f in factures) == [f"SYN-2026-{n:06d}" for n in range(1, 9)]

        monkeypatch.setattr(reglages(), "facturation_auto", True)
        await planification.passer(_le(2027, 1, 1, 5))
        passes = await asyncio.gather(*(planification.passer(_le(2027, 1, 1, 7)) for _ in range(4)))
        assert sorted(i for p in passes for i in p) == sorted({i for p in passes for i in p})
        await _vider_file()
    finally:
        await db.fermer()
        reglages.cache_clear()
