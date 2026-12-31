"""Le portail de bout en bout sur un socle réel : l'application en mémoire, base SQLite neuve,
puis Espace → VM → suppression par l'API. Avec `PVE_URL`, le socle est un Proxmox déclaré comme
le ferait le super admin ; sans, c'est l'OpenStack de `SYNELIA_OS_*`. Lancé par `portail.sh`
(`tools/lab/proxmox/` ou `tools/lab/openstack/`)."""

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


async def declarer_proxmox(c: Any) -> str:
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
    return socle["id"]


async def essai(app: Any) -> None:
    c = await client(app, "admin@synelia.cloud", "Synelia!2026")
    proxmox = "PVE_URL" in os.environ
    socle = {"backendId": await declarer_proxmox(c)} if proxmox else {}
    code, site = ("lab-pve", "GBM") if proxmox else ("lab-os", "ABJ")
    offre = next(
        o
        for o in (await c.get("/admin/catalogue/offres?parPage=50")).json()["donnees"]
        if o["statut"] == "publiee" and o["categorie"] == "espace_cloud"
    )
    r = await c.post(
        "/espaces",
        json={
            "code": code,
            "offerId": offre["id"],
            "site": site,
            "cidr": "10.79.0.0/24",
            "quota": {"vcpu": 8, "ramGo": 16, "stockageTo": 1},
            **socle,
        },
    )
    await travail(c, r)
    espaces = (await c.get("/espaces?parPage=200")).json()["donnees"]
    esp = next(x for x in espaces if x["code"] == code)
    print("Espace :", esp["backendType"], esp["capacites"])
    images = await c.get(f"/catalogue/images?espaceId={esp['id']}")
    print("Images :", images.status_code, images.text[:300])
    liste = images.json()
    liste = liste["donnees"] if isinstance(liste, dict) else liste
    image = os.environ.get("PVE_MODELE_LINUX") or next(
        i["id"] for i in liste if i["nom"].startswith("ubuntu")
    )
    r = await c.post(
        "/vms",
        json={
            "espaceId": esp["id"],
            "nom": "web-01",
            "imageId": image,
            "vcpu": 1,
            "ramGo": 1,
            "diskGo": 10,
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
    print("VM :", {k: x.get(k) for k in ("statut", "ips", "vcpu", "ramGo", "diskGo")})
    assert x["statut"] == "running" and x["ips"][0]["adresse"].startswith("10.79.0.")
    await travail(c, await c.delete(f"/vms/{x['id']}", params={"confirmation": "web-01"}))
    await travail(c, await c.delete(f"/espaces/{esp['id']}", params={"confirmation": code}))
    print("OK : Espace et VM créés puis supprimés par le portail.")


async def principal() -> None:
    app = creer_app()
    async with app.router.lifespan_context(app):
        await essai(app)


asyncio.run(principal())
