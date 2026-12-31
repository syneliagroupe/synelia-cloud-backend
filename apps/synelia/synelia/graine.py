"""Graine de démonstration multi-socle, posée par l'API publique elle-même.

L'amorçage livre déjà l'organisation Synelia, l'Espace `demo-abj` (OpenStack imité) et deux
clients (`demo.clients_de_demo`). Ceci ajoute un socle Proxmox imité
(`SYNELIA_SIMULER_SOCLES=1`), ouvre chaque socle à un seul client, et crée leurs Espaces et
une VM chacun : la démo montre les deux jeux de fonctions — et ce qu'un Espace Proxmox n'offre
pas. Idempotent : un socle ou un Espace déjà là n'est pas recréé.

Passe par l'application en mémoire (`ASGITransport`), pas par le réseau : elle tourne au
démarrage d'une base neuve quand `SYNELIA_GRAINE_DEMO` est posé (`tools/e2e/api.sh`, démo
publique sur Vercel), et à chaque remise à zéro de la démo publique (`reinitialiser`)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from sqlalchemy import text
from synelia_kernel.config import reglages
from synelia_kernel.journal import journal

from synelia.graine_ressources import Profil, garnir, plateforme

log = journal("graine")

SYNELIA = Profil("synelia", "synelia-demo.example", "Portail interne", "Administrateur Synelia")
KANGA = Profil("kanga", "kanga-distribution.example", "Boutique en ligne", "Awa Koné")
LAGUNE = Profil("lagune", "clinique-lagune.example", "Prise de rendez-vous", "Yao N'Guessan")
Client = httpx.AsyncClient


async def attendre_travail(c: Client, travail: dict) -> None:
    for _ in range(240):
        t = (await c.get(f"/travaux/{travail['id']}")).json()
        if t["statut"] not in ("queued", "running"):
            if t["statut"] != "done":
                raise RuntimeError(f"graine : {t['label']} → {t['statut']} {t.get('erreur')}")
            return
        await asyncio.sleep(0.5)
    raise RuntimeError(f"graine : {travail['label']} n'a pas abouti")


async def client(app: Any, email: str, mot_de_passe: str) -> Client:
    c = Client(
        transport=httpx.ASGITransport(app=app),
        base_url=f"http://graine{reglages().prefixe_api}",
        timeout=60,
    )
    r = await c.post("/auth/connexion", json={"email": email, "motDePasse": mot_de_passe})
    r.raise_for_status()
    c.headers["Authorization"] = f"Bearer {r.json()['accessToken']}"
    return c


async def espace_avec_vm(
    c: Client, offre: dict, code: str, site: str, cidr: str, backend_id: str, vm: str
) -> None:
    """Crée l'Espace `code` sur le socle donné et une VM dedans, sauf s'il existe déjà."""
    if any(e["code"] == code for e in (await c.get("/espaces?parPage=200")).json()["donnees"]):
        return
    travail = await c.post(
        "/espaces",
        json={
            "code": code,
            "offerId": offre["id"],
            "site": site,
            "cidr": cidr,
            "quota": {"vcpu": 64, "ramGo": 128, "stockageTo": 4},
            "backendId": backend_id,
        },
    )
    travail.raise_for_status()
    await attendre_travail(c, travail.json())
    e = next(
        e for e in (await c.get("/espaces?parPage=200")).json()["donnees"] if e["code"] == code
    )
    travail = await c.post(
        "/vms",
        json={
            "espaceId": e["id"],
            "nom": vm,
            "imageId": "ubuntu-24.04",
            "vcpu": 2,
            "ramGo": 4,
            "diskGo": 40,
        },
    )
    travail.raise_for_status()
    await attendre_travail(c, travail.json())


async def socle_proxmox(c: Any, socles: list[Any], code: str, site: str) -> Any:
    if deja := next((b for b in socles if b["code"] == code), None):
        return deja
    r = await c.post(
        "/admin/backends",
        json={
            "code": code,
            "type": "proxmox",
            "site": site,
            # Jamais contacté : `SYNELIA_SIMULER_SOCLES` le fait tourner sur le simulé.
            "connexion": {
                "url": f"https://{code}.simule.invalid:8006",
                "jetonId": "e2e@pve!simule",
                "jetonSecret": "simule",
                "noeud": "pve1",
                # Sans pont public, un socle Proxmox n'offre ni IP publique ni VPN.
                "pontPublic": "vmbr1",
            },
            "affectation": {"mode": "toutes"},
        },
    )
    r.raise_for_status()
    socle = r.json()
    # Comme un administrateur : un socle neuf ne sert qu'une fois son essai passé.
    r = await c.post(f"/admin/backends/{socle['id']}/essais")
    r.raise_for_status()
    await attendre_travail(c, r.json())
    return socle


async def semer(app: Any) -> None:
    # Les travaux de la graine ne s'attendent pas : la durée simulée des étapes est pour l'écran.
    duree, reglages().simulation_duree_etape_ms = reglages().simulation_duree_etape_ms, 0
    try:
        await _semer(app)
    finally:
        reglages().simulation_duree_etape_ms = duree


async def _semer(app: Any) -> None:
    c = await client(app, "admin@synelia.cloud", "Synelia!2026")

    socles = (await c.get("/admin/backends")).json()["donnees"]
    # Un centre de données porte une plateforme ou les deux : Abidjan a OpenStack et Proxmox VE,
    # Grand-Bassam Proxmox VE seul.
    pve = await socle_proxmox(c, socles, "pve-bassam", "GBM")
    pve_abidjan = await socle_proxmox(c, socles, "pve-abidjan", "ABJ")

    offre = next(
        o
        for o in (await c.get("/admin/catalogue/offres?parPage=50")).json()["donnees"]
        if o["statut"] == "publiee" and o["categorie"] == "espace_cloud"
    )
    await espace_avec_vm(c, offre, "demo-pve", "GBM", "10.20.0.0/24", pve["id"], "pve-web-01")

    # Un client par socle (comptes posés par `synelia.demo.clients_de_demo`) : chaque socle
    # n'est ouvert qu'à l'organisation Synelia et à son client. Kanga a le choix à Abidjan.
    kanga = await client(app, "kanga@demo.synelia.cloud", "Demo!2026")
    lagune = await client(app, "lagune@demo.synelia.cloud", "Demo!2026")
    synelia = (await c.get("/moi")).json()["utilisateur"]["orgId"]
    openstack = next(b for b in socles if b["type"] == "openstack")
    for socle, cl in ((openstack, kanga), (pve_abidjan, kanga), (pve, lagune)):
        org = (await cl.get("/moi")).json()["utilisateur"]["orgId"]
        r = await c.put(
            f"/admin/backends/{socle['id']}/affectation",
            json={"mode": "choisies", "orgIds": [synelia, org]},
        )
        r.raise_for_status()
    await espace_avec_vm(
        kanga, offre, "kanga-prod", "ABJ", "10.30.0.0/24", openstack["id"], "kanga-erp-01"
    )
    await espace_avec_vm(
        lagune, offre, "lagune-dpi", "GBM", "10.40.0.0/24", pve["id"], "lagune-dpi-01"
    )
    await garnir(c, SYNELIA, "demo-abj", "web-01")
    await garnir(kanga, KANGA, "kanga-prod", "kanga-erp-01")
    await garnir(lagune, LAGUNE, "lagune-dpi", "lagune-dpi-01")
    await plateforme(c, openstack["id"], pve["id"])
    for x in (c, kanga, lagune):
        await x.aclose()
    log.info("graine.posee", clients=["kanga", "lagune"])


async def reinitialiser(app: Any) -> None:
    """Remet la démo publique à zéro : base vidée, amorçage et graine rejoués. Appelé par la
    tâche planifiée Vercel (`vercel.json`, `crons`), la nuit — ce que les visiteurs ont créé,
    renommé ou supprimé dans la journée disparaît."""
    from synelia_db.base import Base
    from synelia_db.session import engine, initialiser_schema

    from synelia import amorcage

    async with engine().begin() as conn:
        if reglages().est_postgres:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        else:
            await conn.run_sync(Base.metadata.drop_all)
    await initialiser_schema()
    amorcage._AMORCE = False  # noqa: SLF001 — le drapeau du processus, pas celui de la base
    await amorcage.amorcer()
    await semer(app)
