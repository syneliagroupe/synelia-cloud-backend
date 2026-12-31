"""Le portail de bout en bout sur ce Proxmox : l'application en mémoire, base SQLite neuve,
socle Proxmox réel déclaré comme le ferait le super admin, puis Espace → VM → arrêt → suppression
par l'API. Lancé par `portail.sh`."""

from __future__ import annotations

import asyncio
import os
from typing import Any

from synelia.app import creer_app
from synelia.graine import attendre_travail, client


async def travail(c: Any, r: Any) -> dict:
    assert r.status_code < 400, f"{r.request.method} {r.request.url} → {r.status_code} {r.text}"
    corps = r.json() if r.content else {}
    if r.status_code == 202:
        for _ in range(10):  # la graine borne à 120 s ; un vrai clone peut durer plus
            try:
                await attendre_travail(c, corps)
                break
            except RuntimeError as exc:
                if "n'a pas abouti" not in str(exc):
                    raise
    return corps


async def ouvrir_espace(app: Any) -> tuple[Any, dict]:
    """Client connecté et Espace sur ce Proxmox."""
    c = await client(app, "admin@synelia.cloud", "Synelia!2026")
    e = os.environ
    socle = await travail(
        c,
        await c.post(
            "/admin/backends",
            json={
                "code": "pve-lab",
                "type": "proxmox",
                "site": "GBM",
                "connexion": {
                    "url": e["PVE_URL"].removesuffix("/api2/json"),
                    "jetonId": e["PVE_JETON_ID"],
                    "jetonSecret": e["PVE_JETON_SECRET"],
                    "noeud": e["PVE_NOEUD"],
                    "stockage": e["PVE_STOCKAGE"],
                    "stockageSauvegarde": e["PVE_STOCKAGE_SAUVEGARDE"],
                    "pontPublic": e["PVE_PONT_PUBLIC"],
                    "verifierTls": False,
                },
                "affectation": {"mode": "toutes"},
            },
        ),
    )
    t = (await c.post(f"/admin/backends/{socle['id']}/test")).json()
    print("Test de connexion :", t)
    assert t["ok"], t
    # Un socle à pont public pose une passerelle VPN par Espace : il lui faut une plage.
    r = await c.post(f"/admin/backends/{socle['id']}/plages-ip", json={"cidr": "203.0.113.0/24"})
    await travail(c, r)
    offre = next(
        o
        for o in (await c.get("/admin/catalogue/offres?parPage=50")).json()["donnees"]
        if o["statut"] == "publiee" and o["categorie"] == "espace_cloud"
    )
    r = await c.post(
        "/espaces",
        json={
            "code": "lab-pve",
            "offerId": offre["id"],
            "site": "GBM",
            "cidr": "10.79.0.0/24",
            "quota": {"vcpu": 8, "ramGo": 16, "stockageTo": 1},
            "backendId": socle["id"],
        },
    )
    await travail(c, r)
    espaces = (await c.get("/espaces?parPage=200")).json()["donnees"]
    esp = next(x for x in espaces if x["code"] == "lab-pve")
    print("Espace :", esp["backendType"], esp["capacites"])
    return c, esp


async def fermer_espace(c: Any, esp: dict) -> None:
    await travail(c, await c.delete(f"/espaces/{esp['id']}", params={"confirmation": "lab-pve"}))


async def essai(app: Any) -> None:
    c, esp = await ouvrir_espace(app)
    images = await c.get(f"/catalogue/images?espaceId={esp['id']}")
    print("Images :", images.status_code, images.text[:300])
    r = await c.post(
        "/vms",
        json={
            "espaceId": esp["id"],
            "nom": "web-01",
            "imageId": os.environ["PVE_MODELE_LINUX"],
            "vcpu": 1,
            "ramGo": 1,
            "diskGo": 10,
            "ipPubliqueDemandee": True,
            "hardware": {"scsiControllers": 1, "nics": 2, "usb": False, "secureBoot": False},
        },
    )
    await travail(c, r)

    async def vm() -> dict:
        vms = (await c.get(f"/vms?parPage=200&espaceId={esp['id']}")).json()["donnees"]
        return next(x for x in vms if x["nom"] == "web-01")

    x = await vm()
    for _ in range(30):
        x = (await c.get(f"/vms/{x['id']}")).json()
        if x["ips"]:
            break
        await asyncio.sleep(3)
    print("VM :", {k: x.get(k) for k in ("statut", "ips", "hardware", "vcpu", "ramGo", "diskGo")})
    assert x["statut"] == "running" and x["ips"][0]["adresse"].startswith("10.79.0.")

    async def ips() -> list[dict]:
        return (await c.get("/ips?parPage=200")).json()["donnees"]

    publique = next(i["adresse"] for i in x["ips"] if i["type"] == "publique")
    ligne = next(i for i in await ips() if i["adresse"] == publique)
    assert ligne["attachedTo"] == x["id"] and x["hardware"]["nics"] == 2
    await travail(c, await c.put(f"/vms/{x['id']}/materiel", json={**x["hardware"], "nics": 1}))
    corps = {"nom": "chaud", "avecMemoire": True}
    await travail(c, await c.post(f"/vms/{x['id']}/instantanes", json=corps))
    (snap,) = (await c.get(f"/vms/{x['id']}/instantanes")).json()
    print("Instantané :", snap)
    assert snap["avecMemoire"] and snap["tailleGo"] > 0
    x = (await c.get(f"/vms/{x['id']}")).json()
    print("VM :", x["statut"], x["ips"], x["hardware"])
    assert x["hardware"]["nics"] == 1 and len(x["ips"]) == 2
    await travail(c, await c.delete(f"/vms/{x['id']}", params={"confirmation": "web-01"}))
    assert publique not in {i["adresse"] for i in await ips()}  # rendue avec la machine
    await fermer_espace(c, esp)
    print("OK : Espace et VM créés puis supprimés par le portail.")


async def principal(essai: Any) -> None:
    app = creer_app()
    async with app.router.lifespan_context(app):
        await essai(app)


if __name__ == "__main__":
    asyncio.run(principal(essai))
