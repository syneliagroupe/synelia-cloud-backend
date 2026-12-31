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

CYCLE, RELANCES, RELEVE, SSL, ALERTES = PLANIFICATIONS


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
    assert types == {"metrologie.releve", "web.ssl.renouvellement_auto", "supervision.alertes"}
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
    assert lances == ["metrologie.releve", "supervision.alertes"]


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
@pytest.fixture
def smtp(monkeypatch):
    monkeypatch.setenv(courriel.ENV_HOTE, "smtp.invalid")
    monkeypatch.setenv(courriel.ENV_UTILISATEUR, "test@invalid")


async def test_relances_par_palier_une_seule_fois(client, auto, smtp, courriels):
    jour = date(2027, 1, 20)
    for id_, retard, statut in [
        ("f-0", 0, "emise"),
        ("f-1", 1, "emise"),
        ("f-5", 5, "emise"),
        ("f-8", 8, "impayee"),
        ("f-16", 16, "impayee"),
        ("f-payee", 1, "payee"),
        ("f-vieille", 100, "emise"),
    ]:
        await _facture(id_, client.org_id, jour - timedelta(days=retard), statut)
    await _facture("f-nulle", client.org_id, jour - timedelta(days=1), total=0)

    await _passer(_le(2027, 1, 19, 12))
    [t] = [t for t in await _passer(_le(2027, 1, 20, 6)) if t.type == "facturation.relances"]
    assert t.statut == "done", t.erreur
    assert sorted(s for _, s in courriels) == [
        "Mise en demeure : facture TEST-f-16 — Synelia Cloud",
        "Rappel : facture TEST-f-1 — Synelia Cloud",
        "Rappel : facture TEST-f-8 — Synelia Cloud",
    ]
    courriels.clear()
    # Lendemain : mêmes paliers déjà envoyés ; f-0 vient d'atteindre J+1.
    await _passer(_le(2027, 1, 21, 6))
    assert [s for _, s in courriels] == ["Rappel : facture TEST-f-0 — Synelia Cloud"]
    statuts = {f["id"]: f["statut"] for f in await _factures("2026-01")}
    assert statuts["f-5"] == statuts["f-0"] == "impayee"
    assert statuts["f-payee"] == "payee" and statuts["f-nulle"] == "emise"


async def test_relance_non_partie_n_est_pas_comptee(client, auto, courriels, monkeypatch):
    """Sans SMTP, le travail échoue et rien n'est compté ; le lendemain rattrape."""

    async def _compte() -> int:
        async with fabrique()() as s:
            q = select(Ressource).where(Ressource.type == "relance_facture")
            return len((await s.execute(q)).scalars().all())

    await _facture("f-1", client.org_id, date(2027, 1, 19))
    await _passer(_le(2027, 1, 19, 12))
    [t] = [t for t in await _passer(_le(2027, 1, 20, 6)) if t.type == "facturation.relances"]
    assert t.statut == "failed" and "SMTP" in str(t.erreur)
    assert courriels == [] and await _compte() == 0

    monkeypatch.setenv(courriel.ENV_HOTE, "smtp.invalid")
    monkeypatch.setenv(courriel.ENV_UTILISATEUR, "test@invalid")
    [t] = [t for t in await _passer(_le(2027, 1, 21, 6)) if t.type == "facturation.relances"]
    assert t.statut == "done" and len(courriels) == 1 and await _compte() == 1


async def test_relance_respecte_le_recouvrement(client, auto, smtp, courriels):
    """Ni doublon d'une relance faite à la main, ni relance avant la date promise."""
    for i in ("f-manuelle", "f-ancienne", "f-promise", "f-expiree"):
        await _facture(i, client.org_id, date(2027, 1, 13))  # J+7 le 20 janvier
    async with fabrique()() as s:
        for parent, type_, donnees in [
            ("f-manuelle", "relance_facture", {"niveau": "rappel", "date": "2027-01-20"}),
            ("f-ancienne", "relance_facture", {"niveau": "rappel", "date": "2027-01-15"}),
            ("f-promise", "action_recouvrement", {"prochaineRelance": "2027-01-25"}),
            ("f-expiree", "action_recouvrement", {"prochaineRelance": "2027-01-20"}),
        ]:
            s.add(
                Ressource(
                    id=nouvel_id(),
                    org_id=client.org_id,
                    type=type_,
                    parent_id=parent,
                    donnees=donnees,
                )
            )
        await s.commit()
    await _passer(_le(2027, 1, 19, 12))
    await _passer(_le(2027, 1, 20, 7))
    assert sorted(s for _, s in courriels) == [
        "Rappel : facture TEST-f-ancienne — Synelia Cloud",
        "Rappel : facture TEST-f-expiree — Synelia Cloud",
    ]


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


async def test_releve_trafic_et_bases_sans_les_facturer(client, monkeypatch):
    """Le trafic se lit par différence de compteurs, à cheval sur minuit et malgré un redémarrage.
    Trafic et bases n'ont pas de prix : relevés, ils ne changent pas le montant."""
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

    async def _ajouter(type_: str, x) -> None:
        async with fabrique()() as s:
            s.add(
                Ressource(
                    id=x.id,
                    org_id=client.org_id,
                    type=type_,
                    nom=x.nom,
                    donnees=x.model_dump(mode="json"),
                )
            )
            await s.commit()

    async def _conso() -> dict:
        async with fabrique()() as s:
            ctx = contexte_travail(s, Travail(id="x", type="x", org_id=client.org_id, contexte={}))
            return await metrologie.consommation(ctx, "2026-09")

    await _ajouter("vm", vm)
    montant = (await _conso())["total"]
    await _ajouter("base_managee", base)
    await _ajouter("base_managee", en_creation)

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
    # Deux jours relevés, primaire et réplica ; la base sans adresse ne compte pas.
    [b] = [b for b in cons["nonFacture"]["bases"] if b["palier"] == "xl1"]
    assert b == {"palier": "xl1", "heures": 96, "stockageGoMois": 13.33}
    assert cons["total"] == montant

    r = await client.get("/v1/facturation/consommation", params={"periode": "2026-09"})
    par_jour = {j["date"]: j for j in r.json()["jours"]}
    assert par_jour["2026-09-10"]["egressGo"] == 3 and "egressGo" not in par_jour["2026-09-12"]
    # Avec un prix, les jours déjà relevés se facturent : 2 instances sur 2 jours de 30.
    monkeypatch.setattr(reglages(), "prix_bases", {"xl1": 90_000})
    chiffre = await _conso()
    assert not [b for b in chiffre["nonFacture"]["bases"] if b["palier"] == "xl1"]
    [p] = [p for p in chiffre["postes"] if p["application"] == "Bases managées"]
    # Après le dernier relevé, il vaut pour la suite du mois : du 10 au 30, plus les jours
    # d'avant au parc présent.
    assert p["Calcul"] == 180_000 * 30 and p["Stockage"] == 1080 * 30
    assert chiffre["total"] == montant + 180_000 + 1080
    monkeypatch.setattr(reglages(), "prix_bases", {})
    octobre = await client.get("/v1/facturation/consommation?periode=2026-10")
    assert octobre.json()["totalMoisPrecedent"] == montant
    assert "totalMoisPrecedent" not in r.json()
    apercu = await planification.apercu(_le(2026, 9, 20))
    assert any("bases xl1" in x and "trafic sortant des VM 3.5 Go" in x for x in apercu)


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
                donnees={"heures": [0], "postes": [ligne], "bases": []},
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
