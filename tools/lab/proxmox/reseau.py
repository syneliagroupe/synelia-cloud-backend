"""Le réseau d'un Espace sur ce Proxmox, par l'API et vérifié par du trafic : adresses réservées
en même temps, load balancer (poids, règles, mesures), accès VPN et révocation, tunnel IPsec entre
deux Espaces. `portail.sh reseau`, en root sur l'hôte Proxmox (qui joue aussi le client)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from collections import Counter
from typing import Any

import uvicorn

# Le répartiteur relit sa configuration sur le portail : il lui faut une adresse joignable.
IP_HOTE = os.environ["PVE_URL"].split("//")[1].split(":")[0]
os.environ["SYNELIA_URL_PUBLIQUE"] = f"http://{IP_HOTE}:4000"

from portail import fermer_espace, ouvrir_espace, principal, travail  # noqa: E402

DEBUT = time.monotonic()
CLE = "cle-de-labo-sans-valeur"


def dire(quoi: str, *details: object) -> None:
    print(f"[{time.monotonic() - DEBUT:5.0f} s] {quoi}", *details, flush=True)


def _sh(commande: str) -> str:
    r = subprocess.run(["bash", "-c", commande], capture_output=True, text=True)  # noqa: S603, S607
    return (r.stdout + r.stderr).strip()


async def sh(commande: str) -> str:
    return await asyncio.to_thread(_sh, commande)


async def dans(nom: str, commande: str) -> str:
    """Dans la VM dont le nom commence par `nom`, par l'agent invité."""
    vmid = (await sh(f"qm list 2>/dev/null | awk '$2 ~ /^{nom}/ {{print $1}}' | tail -1")).strip()
    r = await asyncio.to_thread(
        subprocess.run,
        ["qm", "guest", "exec", vmid, "--timeout", "60", "--", "bash", "-c", commande],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"{nom} ({vmid}) : {r.stderr}"
    x = json.loads(r.stdout)
    return (x.get("out-data", "") + x.get("err-data", "")).strip()


async def jusqu_a(quoi: str, condition: Any, delai_s: int = 60) -> Any:
    fin = time.monotonic() + delai_s
    while True:
        if vu := await condition():
            return vu
        assert time.monotonic() < fin, f"{quoi} : toujours pas après {delai_s} s"
        await asyncio.sleep(2)


async def machine(c: Any, esp: dict, nom: str) -> dict:
    corps = {"espaceId": esp["id"], "nom": nom, "imageId": os.environ["PVE_MODELE_LINUX"]}
    await travail(c, await c.post("/vms", json={**corps, "vcpu": 1, "ramGo": 1, "diskGo": 10}))
    vms = (await c.get(f"/vms?parPage=200&espaceId={esp['id']}")).json()["donnees"]
    x = next(v for v in vms if v["nom"] == nom)

    async def adressee() -> dict | None:
        v = (await c.get(f"/vms/{x['id']}")).json()
        return v if v["ips"] else None

    x = await jusqu_a(f"adresse de {nom}", adressee, 120)
    await dans(
        nom,
        f"mkdir -p /srv/w && echo {nom} >/srv/w/index.html && "
        "systemd-run --unit=web python3 -m http.server 80 -d /srv/w",
    )
    return {"id": x["id"], "ip": x["ips"][0]["adresse"], "nom": nom}


async def adresses(c: Any, esp: dict) -> None:
    corps = {"espaceId": esp["id"], "site": "GBM"}
    rs = await asyncio.gather(*(c.post("/ips", json=corps) for _ in range(5)))
    recues = [r.json().get("adresse") for r in rs]
    dire("cinq réservations simultanées :", recues)
    assert all(r.status_code == 201 for r in rs) and len(set(recues)) == 5
    for r in rs:
        x = r.json()
        rendu = await c.delete(f"/ips/{x['id']}", params={"confirmation": x["adresse"]})
        assert rendu.status_code == 204, rendu.text


async def load_balancer(c: Any, esp: dict, a: dict, b: dict) -> None:
    corps = {"espaceId": esp["id"], "nom": "lb-labo", "layer": "l7", "exposure": "public"}
    cibles = [{"targetId": a["id"], "poids": 3}, {"targetId": b["id"], "poids": 1}]
    r = await c.post(
        "/load-balancers",
        json={
            **corps,
            "listeners": [{"protocole": "HTTP", "port": 80}],
            "healthCheck": {"protocole": "http", "chemin": "/", "intervalleS": 3},
            "cibles": cibles,
        },
    )
    await travail(c, r)
    lb = (await c.get("/load-balancers")).json()["donnees"][0]
    url, vip = f"/load-balancers/{lb['id']}", lb["vip"]

    async def lire(chemin: str = "/", options: str = "") -> str:
        return await sh(f"curl -s -m 5 -w ' %{{http_code}}' {options} http://{vip}{chemin}")

    async def sert() -> bool:
        return (await lire()).endswith("200")

    await jusqu_a("le load balancer répond", sert)
    await asyncio.sleep(6)
    vu = Counter([(await lire()).split()[0] for _ in range(20)])
    dire(f"load balancer {vip}, poids 3 et 1 :", dict(vu))
    assert vu == {a["nom"]: 15, b["nom"]: 5}

    regles = [
        {"chemin": "/admin/*", "cible": "refus-403"},
        {"entete": "X-Canary: oui", "cible": b["nom"]},
    ]
    r = await c.put(f"{url}/regles-l7", json={"regles": regles})
    assert r.status_code == 200, r.text

    async def refuse() -> bool:
        return (await lire("/admin/x")).endswith("403")

    await jusqu_a("la règle de refus s'applique", refuse, 20)
    canari = {(await lire("/", "-H 'X-Canary: oui'")).split()[0] for _ in range(6)}
    dire("règles : /admin/x → 403 ; X-Canary →", canari)
    assert canari == {b["nom"]}

    await c.get(f"{url}/metriques")
    await asyncio.sleep(6)
    for _ in range(30):
        await lire()
    s = {x["metrique"]: x["points"] for x in (await c.get(f"{url}/metriques")).json()["series"]}
    dire("mesures :", {k: p[-1]["valeur"] if p else None for k, p in s.items()})
    assert s["rps"][-1]["valeur"] > 1 and s["latence_p95"]
    dire("fiche :", (await c.get(url)).json()["metriques"])

    # Un écouteur de plus : Traefik redémarre avec lui.
    ecouteurs = [{"protocole": "http", "port": 80}, {"protocole": "http", "port": 8080}]
    r = await c.patch(url, json={**corps, "listeners": ecouteurs})
    assert r.status_code == 200, r.text

    async def second() -> bool:
        return (
            await sh(f"curl -s -m 5 -o /dev/null -w '%{{http_code}}' http://{vip}:8080/")
        ) == "200"

    await jusqu_a("le second écouteur répond", second)
    dire("second écouteur sur 8080 ouvert")
    await travail(c, await c.delete(url, params={"confirmation": "lb-labo"}))


async def acces_vpn(c: Any, esp: dict, web: dict) -> None:
    t = next(t for t in (await c.get("/vpn")).json()["donnees"] if t["espaceId"] == esp["id"])
    dire("passerelle :", t["type"], t["statut"])
    assert t["statut"] == "up"
    await sh("command -v openvpn || (apt-get update -q; apt-get install -y -q openvpn)")
    await sh(
        "ip netns add poste; ip link add poste0 type veth peer name poste1; "
        "ip link set poste0 master vmbr1 up; ip link set poste1 netns poste; "
        "ip -n poste addr add 203.0.113.250/24 dev poste1; ip -n poste link set poste1 up; "
        "ip -n poste link set lo up; mkdir -p /run/vpn-labo; chmod 700 /run/vpn-labo"
    )
    for nom in ("alice", "bob"):
        corps = {"nom": nom, "utilisateur": f"{nom}@exemple.ci"}
        r = await c.post(f"/vpn/{t['id']}/profils", json=corps)
        assert r.status_code == 201, r.text
        with open(f"/run/vpn-labo/{nom}.ovpn", "w") as f:  # noqa: ASYNC230
            f.write(r.json()["configuration"])

    async def connecter(nom: str) -> str:
        await sh(
            "ip netns pids poste | xargs -r kill; sleep 2; "
            f"ip netns exec poste openvpn --config /run/vpn-labo/{nom}.ovpn --daemon "
            f"--log /run/vpn-labo/{nom}.log --connect-timeout 5"
        )
        for _ in range(8):
            page = await sh(f"ip netns exec poste curl -s -m 3 http://{web['ip']}/")
            if page == web["nom"]:
                return page
            await asyncio.sleep(1)
        return ""

    for nom in ("alice", "bob"):
        assert await connecter(nom) == web["nom"], await sh(f"tail -20 /run/vpn-labo/{nom}.log")
    dire("alice et bob joignent", web["nom"], "par le VPN")
    r = await c.delete(f"/vpn/{t['id']}/profils/alice")
    assert r.status_code == 204, r.text
    assert await connecter("alice") == "" and await connecter("bob") == web["nom"]
    dire("alice révoquée : refusée ; bob passe toujours")
    await sh("ip netns pids poste | xargs -r kill; ip netns del poste")


async def site_a_site(c: Any, esp: dict, web: dict) -> None:
    modele = {k: esp[k] for k in ("offerId", "site", "backendId") if k in esp}
    corps = {
        **modele,
        "code": "lab-site",
        "cidr": "10.80.0.0/24",
        "quota": {"vcpu": 4, "ramGo": 8, "stockageTo": 1},
    }
    await travail(c, await c.post("/espaces", json=corps))
    espaces = (await c.get("/espaces?parPage=200")).json()["donnees"]
    autre = next(x for x in espaces if x["code"] == "lab-site")
    ips = (await c.get("/ips?parPage=200")).json()["donnees"]
    pub = {i["espaceId"]: i["adresse"] for i in ips}
    ids = {}
    for ici, la in ((esp, autre), (autre, esp)):
        r = await c.post(
            "/vpn",
            json={
                "espaceId": ici["id"],
                "nom": f"vers-{la['code']}",
                "type": "ipsec",
                "passerelleDistante": pub[la["id"]],
                "reseauxAnnonces": [la["cidr"]],
                "secretPartage": CLE,
            },
        )
        assert r.status_code == 201, r.text
        ids[ici["code"]] = r.json()["id"]
        dire(f"tunnel {ici['code']} → {la['code']} :", r.json()["statut"])

    async def montes() -> bool:
        etats = [(await c.get(f"/vpn/{i}")).json()["statut"] for i in ids.values()]
        return etats == ["up", "up"]

    await jusqu_a("les deux bouts sont montés", montes, 90)
    vpn = "vpn-lab-site"
    prive = await dans(vpn, "ip -4 -o addr | sed -n 's/.* \\(10.80.0.[0-9]*\\)\\/.*/\\1/p'")
    page = await dans(vpn, f"curl -s -m 5 --interface {prive} http://{web['ip']}/")
    xfrm = await dans(
        vpn, "ip xfrm state | grep -c 'proto esp'; ip -s xfrm state | grep bytes | head -2"
    )
    dire(f"depuis le site ({prive}) →", page, "; ESP du noyau :", xfrm.split("\n"))
    assert page == web["nom"]
    r = await c.post(f"/vpn/{ids['lab-pve']}/renegociation")
    assert r.status_code == 200, r.text
    await jusqu_a("remonté après renégociation", montes, 60)
    r = await c.delete(f"/vpn/{ids['lab-pve']}", params={"confirmation": "vers-lab-site"})
    assert r.status_code == 204, r.text
    assert not await dans(vpn, f"curl -s -m 5 --interface {prive} http://{web['ip']}/")
    dire("tunnel supprimé : le site ne passe plus")
    r = await c.delete(f"/vpn/{ids['lab-site']}", params={"confirmation": "vers-lab-pve"})
    assert r.status_code == 204, r.text
    await travail(c, await c.delete(f"/espaces/{autre['id']}", params={"confirmation": "lab-site"}))


async def essai(app: Any) -> None:
    serveur = uvicorn.Server(
        uvicorn.Config(app, host="0.0.0.0", port=4000, lifespan="off", log_level="warning")  # noqa: S104
    )
    ecoute = asyncio.create_task(serveur.serve())
    c, esp = await ouvrir_espace(app)
    dire("Espace et passerelle prêts")
    await adresses(c, esp)
    a, b = await machine(c, esp, "web-01"), await machine(c, esp, "web-02")
    dire("machines :", a["ip"], b["ip"])
    await load_balancer(c, esp, a, b)
    await travail(c, await c.delete(f"/vms/{b['id']}", params={"confirmation": "web-02"}))

    # Le pare-feu des machines refuse tout en entrée : on ouvre le port à l'Espace.
    regle = {"id": "web", "direction": "in", "protocole": "tcp", "ports": "80"}
    corps = {"espaceId": esp["id"], "nom": "web", "rules": [{**regle, "cible": "10.79.0.0/24"}]}
    g = (await c.post("/groupes-securite", json=corps)).json()
    r = await c.put(f"/groupes-securite/{g['id']}/attachements", json={"cibles": [a["id"]]})
    assert r.status_code == 200, r.text
    await acces_vpn(c, esp, a)
    await site_a_site(c, esp, a)

    await c.put(f"/groupes-securite/{g['id']}/attachements", json={"cibles": []})
    await c.delete(f"/groupes-securite/{g['id']}", params={"confirmation": "web"})
    await travail(c, await c.delete(f"/vms/{a['id']}", params={"confirmation": "web-01"}))
    await fermer_espace(c, esp)
    assert not (await c.get("/ips")).json()["donnees"]
    dire("OK : adresses, load balancer, VPN et IPsec vérifiés sur ce Proxmox.")
    serveur.should_exit = True
    await ecoute


if __name__ == "__main__":
    asyncio.run(principal(essai))
