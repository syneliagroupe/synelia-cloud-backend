"""Tests du module PRA : plans, bascules, retours, exercices."""

import pytest
from synelia.modules.sauvegarde.tests.test_sauvegarde import _creer_vm, _espace, _plan
from synelia_fournisseurs.simule import VmSimulee
from synelia_kernel import erreurs
from synelia_testing import inscrire_et_verifier


def _pra() -> dict:
    return {
        "nom": "pra-prod",
        "siteSource": "ABJ",
        "siteRepli": "GBM",
        "rpoCibleMin": 30,
        "rtoCibleMin": 120,
        "groupes": [
            {"ordre": 1, "nom": "Bases", "ressources": ["vm-bd-01"], "dependances": []},
            {"ordre": 2, "nom": "Front", "ressources": ["vm-web-01"], "dependances": ["Bases"]},
        ],
        "replication": {"mode": "planifie", "retardS": 300},
    }


async def test_cycle_plan_pra(client_org):
    r = await client_org.post("/v1/pra", json=_pra())
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["nom"] == "pra-prod" and plan["statut"] == "jamais_teste"
    pra_id = plan["id"]

    r = await client_org.get(f"/v1/pra/{pra_id}")
    assert r.status_code == 200 and r.json()["exercices"] == []

    r = await client_org.patch(f"/v1/pra/{pra_id}", json={**_pra(), "nom": "pra-prod-v2"})
    assert r.status_code == 200 and r.json()["nom"] == "pra-prod-v2"

    r = await client_org.delete(f"/v1/pra/{pra_id}", params={"confirmation": "pra-prod-v2"})
    assert r.status_code == 204


async def test_modifier_plan_pra_sans_dependances(client_org):
    """Régression : `dependances` est optionnel sur `GroupePra` (le contrat de création), mais
    requis sur le `Groupe` stocké — un client_org qui l'omet sur un PATCH (comme le fait le
    formulaire d'édition de l'app mobile) faisait planter la revalidation de `Depot.modifier`
    en 500 nu avant le correctif de `modifier_plan_pra`."""
    r = await client_org.post("/v1/pra", json=_pra())
    pra_id = r.json()["id"]

    r = await client_org.patch(
        f"/v1/pra/{pra_id}",
        json={
            **_pra(),
            "rtoCibleMin": 90,
            "groupes": [{"ordre": 1, "nom": "Bases", "ressources": ["vm-bd-01", "vm-bd-02"]}],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["rtoCibleMin"] == 90
    assert r.json()["groupes"] == [
        {"ordre": 1, "nom": "Bases", "ressources": ["vm-bd-01", "vm-bd-02"], "dependances": []}
    ]


async def test_replication_continue_refusee(client_org):
    r = await client_org.post(
        "/v1/pra", json={**_pra(), "replication": {"mode": "continu", "retardS": 0}}
    )
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"
    assert "réplication continue" in r.json()["erreur"]["message"]


@pytest.fixture
async def machines(client_org):
    """`vm-bd-01` et `vm-web-01`, sauvegardées une fois."""
    espace = await _espace(client_org)
    ids = [await _creer_vm(client_org, espace, nom) for nom in ("vm-bd-01", "vm-web-01")]
    r = await client_org.post("/v1/sauvegarde/plans", json=_plan(espace, "espace"))
    await client_org.post(f"/v1/sauvegarde/plans/{r.json()['id']}/execution")
    return ids


async def _exercer(c, plan: dict, **corps) -> tuple[dict, dict, dict]:
    """(travail, dernier exercice, plan relu)"""
    r = await c.post(f"/v1/pra/{plan['id']}/bascule", json={"type": "test", **corps})
    assert r.status_code == 202, r.text
    lu = (await c.get(f"/v1/pra/{plan['id']}")).json()
    return r.json(), (lu["exercices"] or [None])[0], lu


async def test_exercice_restaure_chaque_machine_dans_l_ordre(client_org, machines, monkeypatch):
    essayees = []
    origine = VmSimulee.essayer_copie

    def _noter(self, vm_id, ref):
        essayees.append(self._vms[vm_id]["nom"])
        return origine(self, vm_id, ref)

    monkeypatch.setattr(VmSimulee, "essayer_copie", _noter)
    plan = (await client_org.post("/v1/pra", json=_pra())).json()
    travail, exercice, lu = await _exercer(client_org, plan)
    assert travail["type"] == "dr.failover.test" and travail["statut"] == "done", travail
    assert essayees == ["vm-bd-01", "vm-web-01"]
    assert exercice["succes"] is True and "incidents" not in exercice
    assert lu["statut"] == "operationnel"
    assert lu["rtoConstateMin"] == 1 and lu["rpoConstateMin"] <= 1

    # Un seul groupe : l'exercice compte, mais ne prouve pas le plan entier.
    essayees.clear()
    await _exercer(client_org, plan, groupes=["Front"])
    assert essayees == ["vm-web-01"]
    r = await client_org.post(
        f"/v1/pra/{plan['id']}/bascule", json={"type": "test", "groupes": ["Inconnu"]}
    )
    assert r.status_code == 422


async def test_exercice_dit_ce_qui_ne_repart_pas(client_org, machines, monkeypatch):
    corps = _pra()
    corps["groupes"][1]["ressources"].append("vm-sans-copie")
    await _creer_vm(client_org, await _espace(client_org), "vm-sans-copie")
    plan = (await client_org.post("/v1/pra", json=corps)).json()

    def _panne(self, vm_id, ref):
        if self._vms[vm_id]["nom"] == "vm-bd-01":
            raise erreurs.amont_indisponible("proxmox", "système muet")
        return False

    monkeypatch.setattr(VmSimulee, "essayer_copie", _panne)
    travail, exercice, lu = await _exercer(client_org, plan)
    assert travail["statut"] == "done" and exercice["succes"] is False
    texte = " ".join(exercice["incidents"])
    assert "vm-bd-01 : système muet" in texte
    assert "vm-web-01 : la copie démarre, mais rien ne confirme" in texte
    assert "vm-sans-copie : aucune copie" in texte
    assert lu["statut"] == "degrade" and "rtoConstateMin" not in lu


async def test_exercice_sans_aucune_machine_echoue(client_org):
    plan = (await client_org.post("/v1/pra", json=_pra())).json()
    travail, exercice, lu = await _exercer(client_org, plan)
    assert travail["statut"] in ("failed", "rolled_back") and exercice is None
    assert lu["statut"] == "jamais_teste"


async def test_un_exercice_ne_demande_pas_le_droit_de_bascule_reelle(client_org):
    plan = (await client_org.post("/v1/pra", json=_pra())).json()
    chemin = f"/v1/pra/{plan['id']}/bascule"

    async def _membre(role: str) -> dict:
        jeton = await inscrire_et_verifier(
            client_org, f"{role}@test-client.ci".replace("_", "-"), role, "Membre!2026"
        )
        corps = {"userId": jeton["utilisateur"]["id"], "role": role, "scopeType": "org"}
        r = await client_org.post("/v1/membres", json=corps)
        assert r.status_code == 201, r.text
        return {"Authorization": f"Bearer {jeton['accessToken']}"}

    chef = await _membre("project_owner")
    r = await client_org.post(chemin, json={"type": "test"}, headers=chef)
    assert r.status_code == 202, r.text
    reelle = {"type": "reel", "confirmation": "pra-prod"}
    assert (await client_org.post(chemin, json=reelle, headers=chef)).status_code == 403
    lecteur = await _membre("read_only")
    assert (
        await client_org.post(chemin, json={"type": "test"}, headers=lecteur)
    ).status_code == 403


async def test_bascule_reelle_avec_confirmation(client_org):
    r = await client_org.post("/v1/pra", json=_pra())
    pra_id = r.json()["id"]

    r = await client_org.post(f"/v1/pra/{pra_id}/bascule", json={"type": "reel"})
    assert r.status_code == 422

    r = await client_org.post(
        f"/v1/pra/{pra_id}/bascule", json={"type": "reel", "confirmation": "pra-prod"}
    )
    assert r.status_code == 202, r.text
    assert r.json()["type"] == "dr.failover.real"

    # La bascule réelle est désactivée sur ce socle (pas de site de repli réel provisionné) :
    # le travail échoue franchement plutôt que de prétendre avoir basculé quelque chose.
    r = await client_org.get(f"/v1/travaux/{r.json()['id']}")
    assert r.json()["statut"] == "failed"
    assert "site de repli" in r.json()["erreur"]["message"].lower()


async def test_retour_site_source(client_org):
    r = await client_org.post("/v1/pra", json=_pra())
    pra_id = r.json()["id"]

    r = await client_org.post(f"/v1/pra/{pra_id}/retour", json={"confirmation": "pra-prod"})
    assert r.status_code == 202, r.text
    assert r.json()["type"] == "dr.failover.retour" and r.json()["statut"] == "failed"
