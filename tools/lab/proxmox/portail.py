"""Le portail de bout en bout sur un socle réel : l'application en mémoire, base SQLite neuve,
puis Espace → VM → arrêt → suppression par l'API. Avec `PVE_URL`, le socle est un Proxmox déclaré
comme le ferait le super admin ; sans, c'est l'OpenStack de `SYNELIA_OS_*`. Lancé par `portail.sh`
(`tools/lab/proxmox/` ou `tools/lab/openstack/`)."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from typing import Any

from synelia.app import creer_app
from synelia.cibles import depot_backend
from synelia.deps.contexte import Contexte
from synelia.graine import attendre_travail, client
from synelia_db.session import fabrique as sessions
from synelia_kernel.config import reglages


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


PROXMOX = "PVE_URL" in os.environ
CODE, SITE = ("lab-pve", "GBM") if PROXMOX else ("lab-os", "ABJ")


async def mettre_en_service(c: Any, backend_id: str) -> None:
    """Sans `ESSAI_SOCLE`, ouvre le socle sans l'essayer : ces scripts sont des essais à eux seuls."""
    if "ESSAI_SOCLE" not in os.environ:
        async with sessions()() as s:
            etat = SimpleNamespace(correlation_id="labo")
            contexte = Contexte(SimpleNamespace(state=etat), s, reglages(), "labo")  # type: ignore[arg-type]
            ouverte = {"miseEnService": {"statut": "ouverte"}}
            await depot_backend.modifier(contexte, backend_id, ouverte)
            await s.commit()
        return
    chemin = f"/admin/backends/{backend_id}/essais"
    r = await c.post(chemin)
    assert r.status_code == 202, r.text
    while (vu := (await c.get(chemin)).json()[0])["statut"] == "en_cours":
        await asyncio.sleep(5)
    for e in vu["etapes"]:
        print(f"  {e['statut']:12} {e.get('dureeS', 0):4} s  {e['nom']} : {e.get('detail', '')}")
    print("Essai du socle :", vu["statut"], vu.get("message") or "", vu.get("dureeS"), "s")
    assert vu["statut"] == "reussi" and not vu["resteANettoyer"], vu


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
    await mettre_en_service(c, socle["id"])
    return socle["id"]


async def declarer_openstack(c: Any, code: str = "os-lab", acces: str = "OS_LABO") -> str:
    """L'OpenStack du labo déclaré par le super admin, absent de l'environnement de l'API."""
    e = os.environ
    corps = {
        "code": code,
        "type": "openstack",
        "site": SITE,
        "connexion": {
            "url": e[f"{acces}_URL"],
            "jetonId": e[f"{acces}_ID"],
            "jetonSecret": e[f"{acces}_SECRET"],
            "region": "RegionOne",
        },
        "affectation": {"mode": "toutes"},
    }
    socle = await travail(c, await c.post("/admin/backends", json=corps))
    t = (await c.post(f"/admin/backends/{socle['id']}/test")).json()
    print("Test de connexion :", t)
    assert t["ok"], t
    fiche = (await c.get(f"/admin/backends/{socle['id']}")).json()
    print("Socle :", {k: fiche.get(k) for k in ("capacites", "capacite", "statut")})
    await mettre_en_service(c, socle["id"])
    return socle["id"]


async def ouvrir_espace(app: Any) -> tuple[Any, dict]:
    """Client connecté et Espace sur le socle du labo."""
    c = await client(app, "admin@synelia.cloud", "Synelia!2026")
    for e in (await c.get("/espaces?parPage=200")).json()["donnees"]:
        if e["code"] == CODE:  # essai repris sur sa base (`LABO_BASE`)
            return c, e
    declarer = declarer_proxmox if PROXMOX else declarer_openstack
    declare = PROXMOX or "OS_LABO_DECLARE" in os.environ
    socle = {"backendId": await declarer(c)} if declare else {}
    offre = next(
        o
        for o in (await c.get("/admin/catalogue/offres?parPage=50")).json()["donnees"]
        if o["statut"] == "publiee" and o["categorie"] == "espace_cloud"
    )
    r = await c.post(
        "/espaces",
        json={
            "code": CODE,
            "offerId": offre["id"],
            "site": SITE,
            "cidr": "10.79.0.0/24",
            "quota": {"vcpu": 8, "ramGo": 16, "stockageTo": 1},
            **socle,
        },
    )
    await travail(c, r)
    espaces = (await c.get("/espaces?parPage=200")).json()["donnees"]
    esp = next(x for x in espaces if x["code"] == CODE)
    print("Espace :", esp.get("backendType"), esp.get("capacites"))
    return c, esp


async def fermer_espace(c: Any, esp: dict) -> None:
    await travail(c, await c.delete(f"/espaces/{esp['id']}", params={"confirmation": CODE}))


async def image(c: Any, esp: dict) -> str:
    if modele := os.environ.get("PVE_MODELE_LINUX"):
        return modele
    liste = (await c.get(f"/catalogue/images?espaceId={esp['id']}")).json()
    liste = liste["donnees"] if isinstance(liste, dict) else liste
    return next(i["id"] for i in liste if i["nom"].startswith("ubuntu"))


async def essai_volume(c: Any, esp: dict, vm_id: str) -> None:
    corps = {"espaceId": esp["id"], "nom": "donnees", "tailleGo": 1, "classe": "ssd"}
    await travail(c, await c.post("/volumes", json={**corps, "attacherA": vm_id}))
    volumes = (await c.get(f"/volumes?parPage=200&espaceId={esp['id']}")).json()["donnees"]
    v = next(x for x in volumes if x["nom"] == "donnees")
    assert v["attachedTo"] == vm_id, v
    # Agrandi en service, détaché, agrandi encore, supprimé : sans attente entre les actions.
    await travail(c, await c.post(f"/volumes/{v['id']}/extension", json={"tailleGo": 2}))
    await travail(c, await c.delete(f"/volumes/{v['id']}/attachement"))
    await travail(c, await c.post(f"/volumes/{v['id']}/extension", json={"tailleGo": 3}))
    v = (await c.get(f"/volumes/{v['id']}")).json()
    print("Volume :", v)
    assert not v.get("attachedTo") and v["tailleGo"] == 3
    r = await c.delete(f"/volumes/{v['id']}", params={"confirmation": "donnees"})
    assert r.status_code == 204, r.text


async def essai(app: Any) -> None:
    c, esp = await ouvrir_espace(app)
    r = await c.post(
        "/vms",
        json={
            "espaceId": esp["id"],
            "nom": "web-01",
            "imageId": await image(c, esp),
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
    corps = {"nom": "chaud", "avecMemoire": PROXMOX}  # refusé sur OpenStack
    await travail(c, await c.post(f"/vms/{x['id']}/instantanes", json=corps))
    (snap,) = (await c.get(f"/vms/{x['id']}/instantanes")).json()
    print("Instantané :", snap)
    assert snap["avecMemoire"] is PROXMOX and snap["tailleGo"] > 0
    x = (await c.get(f"/vms/{x['id']}")).json()
    print("VM :", x["statut"], x["ips"], x["hardware"])
    assert x["hardware"]["nics"] == 1 and len(x["ips"]) == 2
    if not PROXMOX:
        await essai_volume(c, esp, x["id"])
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
