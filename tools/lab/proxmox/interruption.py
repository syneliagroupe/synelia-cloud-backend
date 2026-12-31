"""Le worker tué net (`kill -9`) pendant une création, puis relancé : le travail finit en échec, aucun
serveur ne reste sur le socle, et la relance aboutit. L'API et le worker sont deux processus, comme
en production."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
from asyncio.subprocess import DEVNULL, Process
from pathlib import Path
from typing import Any

from invites import dire, jusqu_a, machines
from portail import fermer_espace, image, ouvrir_espace, principal

os.environ |= {"SYNELIA_TRAVAUX_WORKER": "true", "SYNELIA_TRAVAUX_EN_LIGNE": "0"}
BASE = Path(os.environ["SYNELIA_DATABASE_URL"].partition(":///")[2])


async def worker() -> Process:
    journal = (BASE.parent / "worker.log").open("ab")
    commande = (sys.executable, "-m", "synelia", "worker")
    return await asyncio.create_subprocess_exec(
        *commande, stdout=journal, stderr=journal, stdin=DEVNULL
    )


async def interrompre(c: Any, w: Process, chemin: str, corps: dict, prefixe: str) -> Process:
    """Lance la création, tue le worker dès que la machine existe, et vérifie la suite."""

    async def vues() -> set[str]:
        return {n for n in await asyncio.to_thread(machines) if n.startswith(prefixe)}

    async def etat() -> dict:
        return (await c.get(f"/travaux/{t['id']}")).json()

    async def fini() -> dict | None:
        x = await etat()
        return x if x["statut"] not in ("queued", "running") else None

    r = await c.post(chemin, json=corps)
    assert r.status_code == 202, r.text
    t = r.json()
    dire(chemin, ": worker tué, le socle porte", await jusqu_a("la machine existe", vues, 180))
    w.kill()
    await w.wait()
    w = await worker()
    x = await jusqu_a("le travail est arrêté", fini, 60)
    dire("après redémarrage :", x["statut"], x.get("erreur"))
    assert x["statut"] == "failed", x

    async def propre() -> bool:
        return not await vues()

    await jusqu_a("la machine orpheline a disparu", propre, 180)
    r = await c.post(f"/travaux/{t['id']}/relance")
    assert r.status_code == 202, r.text
    x = await jusqu_a("la relance se termine", fini, 900)
    dire("relance :", x["statut"], await vues())
    assert x["statut"] == "done" and len(await vues()) == 1, x
    return w


async def essai(app: Any) -> None:
    with sqlite3.connect(BASE) as b:
        b.execute("pragma journal_mode=wal")  # deux processus écrivent
    w = await worker()
    try:
        c, esp = await ouvrir_espace(app)
        vm = {"espaceId": esp["id"], "nom": "web-01", "imageId": await image(c, esp)}
        vm |= {"vcpu": 1, "ramGo": 1, "diskGo": 10, "ipPubliqueDemandee": True}
        w = await interrompre(c, w, "/vms", vm, "web-01")
        base = {"espaceId": esp["id"], "nom": "essai", "moteur": "postgresql", "version": "16"}
        base |= {"palier": "s1", "tailleGo": 10, "pitr": False, "replicas": 0}
        w = await interrompre(c, w, "/bases", base, "db-")
        for chemin, nom in (("vms", "web-01"), ("bases", "essai")):
            liste = (await c.get(f"/{chemin}?parPage=200&espaceId={esp['id']}")).json()["donnees"]
            (x,) = [x for x in liste if x["nom"] == nom]
            assert x["statut"] == "running", x
            r = await c.delete(f"/{chemin}/{x['id']}", params={"confirmation": nom})
            assert r.status_code < 300, r.text

        async def parties() -> bool:
            noms = await asyncio.to_thread(machines)
            return not [n for n in noms if n.startswith(("web-01", "db-"))]

        await jusqu_a("les machines sont supprimées", parties, 180)
        await fermer_espace(c, esp)
        dire("OK : worker tué pendant une VM et une base, rien ne reste et la relance aboutit.")
    finally:
        w.terminate()
        await w.wait()


if __name__ == "__main__":
    asyncio.run(principal(essai))
