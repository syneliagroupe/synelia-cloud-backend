"""Une base managée de bout en bout sur ce Proxmox, par l'API : création, réplica, restauration à un
instant, redimensionnement, montée de version, version impossible, suppression. Chaque étape se
vérifie dans le moteur lui-même, en SQL, d'une VM à l'autre : le statut du portail ne suffit pas.

`portail.sh bases <postgresql|mysql|mariadb> <version> <version suivante>`, sur l'hôte Proxmox."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from typing import Any

from portail import fermer_espace, ouvrir_espace, principal, travail

MOTEUR, VERSION, SUIVANTE = sys.argv[1:4]
NOM = "essai-base"


def hote(*args: str) -> str:
    return subprocess.run(args, capture_output=True, text=True, check=True).stdout  # noqa: S603


def vms() -> dict[str, str]:
    """Nom → VMID des VM de bases."""
    lignes = [x.split() for x in hote("qm", "list").splitlines()[1:]]
    return {x[1]: x[0] for x in lignes if x[1].startswith("db-")}


def dans(vmid: str, commande: str) -> str:
    r = json.loads(
        hote("qm", "guest", "exec", vmid, "--timeout", "60", "--", "bash", "-c", commande)
    )
    return (r.get("out-data", "") + r.get("err-data", "")).strip()


async def essai(app: Any) -> None:
    c, esp = await ouvrir_espace(app)
    debut = time.monotonic()

    def dire(quoi: str, *details: object) -> None:
        print(f"[{time.monotonic() - debut:5.0f} s] {quoi}", *details, flush=True)

    async def base(nom: str = NOM) -> dict:
        d = (await c.get("/bases?parPage=200")).json()["donnees"]
        return next(b for b in d if b["nom"] == nom)

    async def modifier(**changements: Any) -> dict:
        b = await base()
        corps = {k: b[k] for k in ("espaceId", "nom", "moteur", "version", "palier")}
        r = await c.patch(f"/bases/{b['id']}", json={**corps, **changements})
        assert r.status_code == 200, r.text
        while True:
            ts = (await c.get("/travaux?parPage=100")).json()["donnees"]
            t = max((t for t in ts if t["type"] == "base.update"), key=lambda t: t["id"])
            if t["statut"] not in ("queued", "running"):
                return t
            await asyncio.sleep(3)

    corps = {
        "espaceId": esp["id"],
        "nom": NOM,
        "moteur": MOTEUR,
        "version": VERSION,
        "palier": "s1",
        "tailleGo": 10,
        "pitr": True,
        "replicas": 1,
    }
    await travail(c, await c.post("/bases", json=corps))
    b = await base()
    dire("créée avec un réplica :", {k: b[k] for k in ("statut", "host", "replicas", "version")})
    assert b["statut"] == "running" and b["replicas"] == 1
    ident = (await c.get(f"/bases/{b['id']}/identifiants")).json()
    prefixe = f"db-{b['id'][:8]}"
    primaire = vms()[prefixe]
    replica = next(v for n, v in vms().items() if n.startswith(prefixe + "-rl-"))

    def sql(vmid: str, adresse: str, requete: str, *, clair: bool = True) -> str:
        """`requete`, avec les identifiants remis au client, depuis `vmid` vers `adresse`."""
        mdp = "$(. /opt/synelia-base/env; echo $MDP)"
        if MOTEUR == "postgresql":
            cmd = f"psql -h {adresse} -U {ident['utilisateur']} -d {ident['base']} -tA -c"
            env = "PGPASSWORD"
        else:
            client = "mariadb" if MOTEUR == "mariadb" else "mysql"
            cmd = f"{client} -h{adresse} -u{ident['utilisateur']} {ident['base']} -N -e"
            env = "MYSQL_PWD"
        s = dans(vmid, f"docker exec -e {env}={mdp} base-managee {cmd} '{requete}'")
        lignes = [x for x in s.splitlines() if "WARNING" not in x]
        return " ".join(lignes) if clair else s

    def adresse(vmid: str) -> str:
        return dans(vmid, "ip -4 route get 1.1.1.1 | sed -n 's/.* src \\([0-9.]*\\).*/\\1/p'")

    ip, ip_r = b["host"], adresse(replica)
    sql(primaire, ip, "create table t(id int primary key)")
    sql(primaire, ip, "insert into t values (1),(2)")
    await asyncio.sleep(3)
    lu = sql(primaire, ip_r, "select id from t order by id")
    refus = sql(primaire, ip_r, "insert into t values (99)")
    dire("le réplica rend", lu, "; écriture :", refus[:120])
    assert lu == "1 2" and "read-only" in refus

    instant = int(dans(primaire, "date +%s"))
    await asyncio.sleep(3)
    sql(primaire, ip, "insert into t values (3)")
    sql(primaire, ip, "drop table t")
    corps = {
        "instant": datetime.fromtimestamp(instant, UTC).isoformat(),
        "nomCible": "essai-restauree",
    }
    await travail(c, await c.post(f"/bases/{b['id']}/restauration", json=corps))
    r = await base("essai-restauree")
    copie = vms()[f"db-{r['id'][:8]}"]
    lu = sql(copie, r["host"], "select id from t order by id")
    dire("restaurée avant la suppression de la table :", lu, r["statut"])
    assert lu == "1 2" and r["host"] != ip and r["statut"] == "running"
    assert "exist" in sql(primaire, ip, "select count(*) from t")  # l'originale n'a pas bougé
    await travail(c, await c.delete(f"/bases/{r['id']}", params={"confirmation": r["nom"]}))

    sql(primaire, ip, "create table t(id int primary key)")
    sql(primaire, ip, "insert into t values (1),(2),(3)")
    t = await modifier(palier="s2", tailleGo=13)
    b = await base()
    vu = dans(
        primaire, "nproc; free -m | sed -n 2p | tr -s ' ' | cut -d' ' -f2; df -BG / | tail -1"
    )
    dire("redimensionnée :", t["statut"], b["palier"], b["tailleGo"], vu.split())
    assert t["statut"] == "done" and b["palier"] == "s2" and b["statut"] == "running", t
    assert vu.split()[0] == "2" and int(vu.split()[1]) > 3000 and int(vu.split()[3][:-1]) >= 12
    assert sql(primaire, ip, "select count(*) from t") == "3"

    t = await modifier(version=SUIVANTE)
    b = await base()
    versions = [sql(primaire, a, "select version()") for a in (ip, ip_r)]
    dire("montée de version :", t["statut"], b["version"], versions)
    assert t["statut"] == "done" and all(SUIVANTE in v for v in versions), t
    sql(primaire, ip, "insert into t values (4)")
    await asyncio.sleep(3)
    assert sql(primaire, ip_r, "select count(*) from t") == "4"

    t = await modifier(version="99")
    b = await base()
    dire("version impossible :", t["statut"], (t.get("erreur") or {}).get("message"))
    assert t["statut"] == "rolled_back" and b["statut"] == "running" and b["version"] == SUIVANTE
    assert sql(primaire, ip, "select count(*) from t") == "4"

    await travail(c, await c.delete(f"/bases/{b['id']}", params={"confirmation": NOM}))
    assert not vms(), vms()
    await fermer_espace(c, esp)
    dire(f"OK : {MOTEUR} {VERSION} créée, répliquée, restaurée, agrandie, passée en {SUIVANTE}.")


asyncio.run(principal(essai))
