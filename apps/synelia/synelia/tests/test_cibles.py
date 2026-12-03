"""Un Espace placé sur un backend Proxmox est piloté par Proxmox ; les autres suivent le défaut."""

from types import SimpleNamespace

from synelia_contract import modeles as m
from synelia_db.session import fabrique
from synelia_kernel.config import reglages

from synelia.cibles import cible_espace, depot_backend
from synelia.deps.contexte import Contexte


def _ctx(session) -> Contexte:
    req = SimpleNamespace(headers={}, client=None, state=SimpleNamespace(correlation_id="-"))
    return Contexte(request=req, session=session, reglages=reglages(), correlation_id="-")


async def test_espace_place_sur_proxmox(client):
    b0 = (await client.get("/v1/admin/backends")).json()["donnees"][0]
    async with fabrique()() as s:
        ctx = _ctx(s)
        pve = m.Backend.model_validate(
            {**b0, "id": "backend-pve", "code": "pve-abj", "type": "proxmox"}
        )
        await depot_backend.creer(ctx, pve)
        await depot_backend.definir_secrets(
            ctx,
            pve.id,
            {
                "url": "https://pve:8006/api2/json",
                "jeton_id": "synelia@pve!portail",
                "jeton_secret": "s",
                "noeud": "pve1",
            },
        )
        await s.commit()

    pl = {"id": "x", "espaceId": "espace-vide", "backendId": "backend-pve", "percent": 100}
    r = await client.put("/v1/admin/placements", json={"placements": [pl]})
    assert r.status_code == 200, r.text

    async with fabrique()() as s:
        c = await cible_espace(_ctx(s), "espace-vide")
        assert c.type == "proxmox" and c.config.noeud == "pve1" and c.config.gabarits
        assert (await cible_espace(_ctx(s), "espace-non-place")).type == "simule"

    # Un Espace, un backend : la répartition en pourcentages est refusée.
    moitie = [{**pl, "percent": 50}, {**pl, "id": "y", "backendId": b0["id"], "percent": 50}]
    r = await client.put("/v1/admin/placements", json={"placements": moitie})
    assert r.status_code == 422, r.text
