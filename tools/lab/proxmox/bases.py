"""Une base managée de bout en bout sur le socle du labo, par l'API : création, réplica, restauration à un
instant, redimensionnement, montée de version, version impossible, suppression. Chaque étape se
vérifie dans le moteur lui-même, d'une VM à l'autre : le statut du portail ne suffit pas.

`portail.sh bases <moteur> <version> <version suivante>`. Sur OpenStack, une base en service ne
change que de palier : la suite est refusée. MongoDB et Redis n'ont
pas de restauration à un instant ; MongoDB ne change pas de version majeure (`7.0.14 7.0`)."""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import UTC, datetime
from typing import Any

from invites import dans, machines
from portail import PROXMOX, fermer_espace, ouvrir_espace, principal, travail

MOTEUR, VERSION, SUIVANTE = sys.argv[1:4]
NOM = "essai-base"
PITR = MOTEUR in ("postgresql", "mysql", "mariadb")
# Les requêtes de l'essai, là où le moteur ne parle pas SQL.
SANS_SQL = {
    "mongodb": {
        "inserer": "db.t.insertMany([{}].map(i => ({{_id: i}}))).acknowledged",
        "lire": 'db.t.find().sort({_id: 1}).toArray().map(x => x._id).join(" ")',
        "version": "db.version()",
    },
    "redis": {"inserer": "sadd t {}", "lire": "smembers t", "version": "info server"},
}


def vms() -> dict[str, str]:
    """Nom → identifiant des VM de bases."""
    return {n: i for n, i in machines().items() if n.startswith("db-")}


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
        "pitr": PITR,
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

    def sql(vmid: str, adresse: str, requete: str) -> str:
        """`requete`, avec les identifiants remis au client, depuis `vmid` vers `adresse`."""
        mdp = "$(. /opt/synelia-base/env; echo $MDP)"
        u, bd = ident["utilisateur"], ident["base"]
        env, cmd = {
            "postgresql": ("PGPASSWORD", f"psql -h {adresse} -U {u} -d {bd} -tA -c '{requete}'"),
            "mysql": ("MYSQL_PWD", f"mysql -h{adresse} -u{u} {bd} -N -e '{requete}'"),
            "mariadb": ("MYSQL_PWD", f"mariadb -h{adresse} -u{u} {bd} -N -e '{requete}'"),
            "mongodb": (
                "RIEN",
                f'mongosh --quiet "mongodb://{u}:{mdp}@{adresse}/{bd}?authSource=admin'
                f"&directConnection=true\" --eval '{requete}'",
            ),
            "redis": ("REDISCLI_AUTH", f"redis-cli -h {adresse} {requete}"),
        }[MOTEUR]
        s = dans(vmid, f"docker exec -e {env}={mdp} base-managee {cmd}")
        return " ".join(x for x in s.splitlines() if "WARNING" not in x)

    def inserer(vmid: str, adresse: str, *valeurs: int) -> str:
        if MOTEUR in SANS_SQL:
            liste = (" " if MOTEUR == "redis" else ",").join(map(str, valeurs))
            return sql(vmid, adresse, SANS_SQL[MOTEUR]["inserer"].format(liste))
        return sql(vmid, adresse, f"insert into t values ({'),('.join(map(str, valeurs))})")

    def lire(vmid: str, adresse: str) -> str:
        requete = SANS_SQL.get(MOTEUR, {}).get("lire", "select id from t order by id")
        return sql(vmid, adresse, requete)

    def adresse(vmid: str) -> str:
        return dans(vmid, "ip -4 route get 1.1.1.1 | sed -n 's/.* src \\([0-9.]*\\).*/\\1/p'")

    ip, ip_r = b["host"], adresse(replica)
    if PITR:
        sql(primaire, ip, "create table t(id int primary key)")
    inserer(primaire, ip, 1, 2)
    await asyncio.sleep(3)
    lu = lire(primaire, ip_r)
    refus = inserer(primaire, ip_r, 99)
    dire("le réplica rend", lu, "; écriture :", refus[:120])
    assert lu == "1 2" and any(x in refus.lower() for x in ("read-only", "readonly", "not primary"))

    if PITR:
        instant = int(dans(primaire, "date +%s"))
        await asyncio.sleep(3)
        inserer(primaire, ip, 3)
        sql(primaire, ip, "drop table t")
        corps = {
            "instant": datetime.fromtimestamp(instant, UTC).isoformat(),
            "nomCible": "essai-restauree",
        }
        await travail(c, await c.post(f"/bases/{b['id']}/restauration", json=corps))
        r = await base("essai-restauree")
        copie = vms()[f"db-{r['id'][:8]}"]
        lu = lire(copie, r["host"])
        dire("restaurée avant la suppression de la table :", lu, r["statut"])
        assert lu == "1 2" and r["host"] != ip and r["statut"] == "running"
        assert "exist" in sql(primaire, ip, "select count(*) from t")  # l'originale n'a pas bougé
        await travail(c, await c.delete(f"/bases/{r['id']}", params={"confirmation": r["nom"]}))

        sql(primaire, ip, "create table t(id int primary key)")
        inserer(primaire, ip, 1, 2)
    inserer(primaire, ip, 3)
    t = await modifier(palier="s2", **({"tailleGo": 13} if PROXMOX else {}))
    b = await base()
    vu = dans(
        primaire, "nproc; free -m | sed -n 2p | tr -s ' ' | cut -d' ' -f2; df -BG / | tail -1"
    )
    dire("redimensionnée :", t["statut"], b["palier"], b["tailleGo"], vu.split())
    assert t["statut"] == "done" and b["palier"] == "s2" and b["statut"] == "running", t
    assert vu.split()[0] == "2" and int(vu.split()[1]) > 3000
    assert not PROXMOX or int(vu.split()[3][:-1]) >= 12
    assert lire(primaire, ip) == "1 2 3"

    if not PROXMOX:  # disque seul : un autre gabarit, aux mêmes vCPU et mémoire
        t = await modifier(tailleGo=25)
        b, df = await base(), dans(primaire, "df -BG --output=size / | tail -1")
        dire("disque agrandi :", t["statut"], b["tailleGo"], df)
        assert t["statut"] == "done" and b["tailleGo"] == 25 and int(df.strip(" G")) >= 25, t
        assert lire(primaire, ip) == "1 2 3"

    if PROXMOX:
        t = await modifier(version=SUIVANTE)
        b = await base()
        requete = SANS_SQL.get(MOTEUR, {}).get("version", "select version()")
        versions = [sql(primaire, a, requete) for a in (ip, ip_r)]
        dire("montée de version :", t["statut"], b["version"], versions)
        assert t["statut"] == "done" and all(SUIVANTE in v for v in versions), t
        inserer(primaire, ip, 4)
        await asyncio.sleep(3)
        assert lire(primaire, ip_r) == "1 2 3 4"

        # MongoDB refuse d'avance une autre version majeure : une image absente de la même.
        t = await modifier(version="7.0.99" if MOTEUR == "mongodb" else "99")
        b = await base()
        dire("version impossible :", t["statut"], (t.get("erreur") or {}).get("message"))
        assert (
            t["statut"] == "rolled_back" and b["statut"] == "running" and b["version"] == SUIVANTE
        )
        assert lire(primaire, ip) == "1 2 3 4"
    else:
        corps = {k: b[k] for k in ("espaceId", "nom", "moteur", "palier")}
        r = await c.patch(f"/bases/{b['id']}", json={**corps, "version": SUIVANTE})
        dire("montée de version :", r.status_code, r.json()["erreur"]["message"])
        assert r.status_code == 422

    await travail(c, await c.delete(f"/bases/{b['id']}", params={"confirmation": NOM}))
    assert not vms(), vms()
    await fermer_espace(c, esp)
    dire(f"OK : {MOTEUR} {VERSION}.")


asyncio.run(principal(essai))
