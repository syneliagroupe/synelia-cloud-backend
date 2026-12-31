"""Sauvegardes et reprise sur le socle du labo, par l'API : un plan exécuté par l'horloge, une machine
restaurée depuis sa copie, un exercice de reprise, puis l'expiration des copies.
`portail.sh reprise`, en root sur l'hôte Proxmox ou sur `ctrl`."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from invites import archives, dire, jusqu_a, machine, machines
from invites import dans_nom as dans
from portail import SITE, fermer_espace, ouvrir_espace, principal, travail
from synelia import planification
from synelia.travaux import local
from synelia_db.session import fabrique
from synelia_kernel.dates import depuis_iso, maintenant


async def passer(quand: Any) -> None:
    """Une passe de l'horloge à cette date, puis le worker jusqu'à file vide."""
    await planification.passer(quand)
    while True:
        async with fabrique()() as s:
            ids = await local.reclamer(s, 50)
        if not ids:
            return
        for i in ids:
            await local.executer_un(i)


async def points(c: Any) -> list[dict]:
    return (await c.get("/sauvegarde/points?parPage=200")).json()["donnees"]


async def exercer(c: Any, plan: dict) -> dict:
    avant = machines()
    await travail(c, await c.post(f"/pra/{plan['id']}/bascule", json={"type": "test"}))
    assert machines() == avant, "une machine d'essai reste"
    lu = (await c.get(f"/pra/{plan['id']}")).json()
    dire("exercice :", lu["statut"], lu["exercices"][0])
    return lu


async def essai(app: Any) -> None:
    await passer(maintenant())  # la toute première passe ne pose qu'un point de départ
    deja = archives()
    c, esp = await ouvrir_espace(app)
    # Pas « web-01 » : la graine en a déjà une, et un plan de reprise désigne ses machines par nom.
    vm = await machine(c, esp, "lab-01")
    await dans("lab-01", "echo avant >/srv/w/etat && sync")

    corps = {
        "nom": "nuit",
        "scope": {"type": "espace", "valeur": esp["id"]},
        "frequence": "quotidien",
        "mode": "complete",
        "retentionJours": 7,
        "immutable": False,
        "destinations": [{"type": "local"}],
        "chiffrement": {"mode": "synelia"},
    }
    r = await c.post("/sauvegarde/plans", json=corps)
    plan = await travail(c, r)
    echeance = depuis_iso(plan["prochaineExecution"])
    await passer(echeance + timedelta(minutes=5))
    [p1] = await points(c)
    dire("copie planifiée :", p1, archives())
    assert p1["resourceId"] == vm["id"] and len(archives()) == len(deja) + 1

    pra = {
        "nom": "reprise",
        "siteSource": SITE,
        "siteRepli": "ABJ" if SITE == "GBM" else "GBM",
        "rpoCibleMin": 1440,
        "rtoCibleMin": 60,
        "groupes": [{"ordre": 1, "nom": "Web", "ressources": ["lab-01"], "dependances": []}],
        "replication": {"mode": "planifie", "retardS": 300},
    }
    lu = await exercer(c, await travail(c, await c.post("/pra", json=pra)))
    assert lu["statut"] == "operationnel" and lu["exercices"][0]["succes"] is True
    pra["nom"] = "reprise-fausse"
    pra["groupes"][0]["ressources"] = ["lab-01", "absente"]
    lu = await exercer(c, await travail(c, await c.post("/pra", json=pra)))
    assert lu["statut"] == "degrade" and lu["exercices"][0]["succes"] is False
    assert await dans("lab-01", "cat /srv/w/etat") == "avant"

    await dans("lab-01", "echo apres >/srv/w/etat && sync")
    corps_r = {"pointId": p1["id"], "cible": "origine", "granularite": "complete"}
    await travail(c, await c.post("/sauvegarde/restaurations", json=corps_r))

    async def repond() -> bool:
        try:
            return bool(await dans("lab-01", "echo oui"))
        except AssertionError:
            return False

    await jusqu_a("la machine restaurée répond", repond, 240)
    etat = await dans("lab-01", "cat /srv/w/etat")
    dire("après restauration, le fichier contient :", etat)
    assert etat == "avant"

    await passer(echeance + timedelta(days=1, minutes=5))
    assert len(await points(c)) == 2
    # À J+9 tout est échu. La dernière copie est gardée, et la passe en ajoute une.
    await passer((maintenant() + timedelta(days=9)).replace(hour=5, minute=5))
    restants = await points(c)
    dire("copies après expiration :", len(restants), archives())
    assert restants and p1["id"] not in [p["id"] for p in restants]
    assert len(archives()) == len(deja) + len(restants)

    for p in restants:
        await travail(
            c, await c.delete(f"/sauvegarde/points/{p['id']}", params={"confirmation": "lab-01"})
        )
    dire("archives à la fin :", archives())
    await travail(c, await c.delete(f"/vms/{vm['id']}", params={"confirmation": "lab-01"}))
    await fermer_espace(c, esp)
    dire("terminé :", machines())


if __name__ == "__main__":
    asyncio.run(principal(essai))
