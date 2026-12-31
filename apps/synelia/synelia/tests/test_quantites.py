"""Une quantité négative n'entre nulle part : ni sous le quota, ni sur la facture."""

import json

import pytest

from synelia.deps.contexte import _quantites_invalides


@pytest.mark.parametrize(
    ("corps", "champ"),
    [
        ('{"nom": "v", "tailleGo": -50}', "tailleGo"),
        ('{"domaine": "a.ci", "palier": "pro", "sieges": -9}', "sieges"),
        ('{"ressources": {"cpu": 1, "ramMo": -9}}', "ressources.ramMo"),
        ('{"ressources": {"cpu": NaN}}', "ressources.cpu"),
        ('{"machines": [{"quantite": 1}, {"quantite": -9}]}', "machines.1.quantite"),
        ('{"tailleGo": 1e12}', "tailleGo"),
    ],
)
def test_quantite_reperee(corps, champ):
    assert list(_quantites_invalides(json.loads(corps))) == [champ]


async def test_refus_a_l_entree(client_org):
    r = await client_org.post(
        "/v1/web/drive", json={"domaine": "negatif.ci", "palier": "pro", "sieges": -9}
    )
    assert r.status_code == 422, r.text
    assert r.json()["champs"] == {"sieges": "Doit être positif."}
    assert (await client_org.get("/v1/web/drive")).json()["donnees"] == []
    # Un corps illisible reste l'affaire de la route.
    r = await client_org.post(
        "/v1/web/drive", content=b"{", headers={"content-type": "application/json"}
    )
    assert r.status_code == 422, r.text
