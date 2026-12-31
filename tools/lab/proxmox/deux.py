"""Deux OpenStack déclarés en même temps : un Espace et une machine sur chacun, créés ensemble. Chaque
Nova doit porter les siens et rien de l'autre, y compris après suppression."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from invites import dire, machines
from portail import SITE, client, declarer_openstack, image, principal, travail

ACCES = {"nuage-a": "OS_LABO", "nuage-b": "OS_LABO2"}


async def espace(c: Any, code: str, socle: str, offre: str) -> dict:
    corps = {
        "code": code,
        "offerId": offre,
        "site": SITE,
        "cidr": "10.79.0.0/24",  # le même des deux côtés : rien ne les relie
        "quota": {"vcpu": 8, "ramGo": 16, "stockageTo": 1},
        "backendId": socle,
    }
    await travail(c, await c.post("/espaces", json=corps))
    espaces = (await c.get("/espaces?parPage=200")).json()["donnees"]
    return next(x for x in espaces if x["code"] == code)


async def vm(c: Any, esp: dict) -> dict:
    nom = f"vm-{esp['code']}"
    corps = {"espaceId": esp["id"], "nom": nom, "imageId": await image(c, esp)}
    corps |= {"vcpu": 1, "ramGo": 1, "diskGo": 10, "ipPubliqueDemandee": True}
    await travail(c, await c.post("/vms", json=corps))
    vms = (await c.get(f"/vms?parPage=200&espaceId={esp['id']}")).json()["donnees"]
    x = next(v for v in vms if v["nom"] == nom)
    fin = time.monotonic() + 120
    while len(x["ips"]) < 2 and time.monotonic() < fin:
        await asyncio.sleep(3)
        x = (await c.get(f"/vms/{x['id']}")).json()
    return x


async def essai(app: Any) -> None:
    c = await client(app, "admin@synelia.cloud", "Synelia!2026")
    offres = (await c.get("/admin/catalogue/offres?parPage=50")).json()["donnees"]
    offre = next(
        o["id"] for o in offres if o["statut"] == "publiee" and o["categorie"] == "espace_cloud"
    )
    socles = {code: await declarer_openstack(c, code, a) for code, a in ACCES.items()}
    espaces = await asyncio.gather(*(espace(c, k, s, offre) for k, s in socles.items()))
    dire("Espaces :", [(e["code"], e["backendId"]) for e in espaces])
    vms = await asyncio.gather(*(vm(c, e) for e in espaces))
    for (code, acces), x in zip(ACCES.items(), vms, strict=True):
        vues = set(machines(acces))
        publique = next(i["adresse"] for i in x["ips"] if i["type"] == "publique")
        dire(code, ":", x["statut"], publique, sorted(vues))
        assert x["statut"] == "running" and vues == {f"vm-{code}", f"vpn-{code}"}
        assert publique.startswith("203.0.113." if acces == "OS_LABO" else "198.51.100.")
    # L'un s'en va : l'autre ne bouge pas.
    a, b = espaces
    noms = [f"vm-{e['code']}" for e in espaces]
    r = await c.delete(f"/vms/{vms[0]['id']}", params={"confirmation": noms[0]})
    await travail(c, r)
    await travail(c, await c.delete(f"/espaces/{a['id']}", params={"confirmation": a["code"]}))
    assert not machines("OS_LABO") and set(machines("OS_LABO2")) == {noms[1], "vpn-nuage-b"}
    r = await c.delete(f"/vms/{vms[1]['id']}", params={"confirmation": noms[1]})
    await travail(c, r)
    await travail(c, await c.delete(f"/espaces/{b['id']}", params={"confirmation": b["code"]}))
    assert not machines("OS_LABO2")
    dire("OK : deux OpenStack servis ensemble, sans mélange.")


if __name__ == "__main__":
    asyncio.run(principal(essai))
