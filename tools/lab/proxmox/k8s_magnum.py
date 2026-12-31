"""Un cluster Kubernetes de bout en bout sur l'OpenStack du labo (Magnum), par l'API : création,
application, load balancer, nœud en plus puis en moins, montée de version, suppression. Vérifié avec
le kubeconfig que l'API remet au client."""

from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from invites import dire, jusqu_a, machines
from portail import SITE, fermer_espace, ouvrir_espace, principal

DEPART, CIBLE = "1.33.12", "1.34.8"
KC = Path(tempfile.mkdtemp()) / "kc"


def k(*args: str) -> str:
    r = subprocess.run(  # noqa: S603
        ["kubectl", f"--kubeconfig={KC}", *args],  # noqa: S607
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"{args} → {r.stderr[-800:]}"
    return r.stdout


def noeuds() -> dict[str, str]:
    """Nom → version des nœuds prêts, tels que Kubernetes les voit."""
    return {
        n["metadata"]["name"]: n["status"]["nodeInfo"]["kubeletVersion"]
        for n in json.loads(k("get", "nodes", "-o", "json"))["items"]
        if any(x["type"] == "Ready" and x["status"] == "True" for x in n["status"]["conditions"])
    }


async def essai(app: Any) -> None:
    c, esp = await ouvrir_espace(app)

    async def appel(methode: str, chemin: str, **kw: Any) -> Any:
        r = await c.request(methode, chemin, **kw)
        if r.status_code == 401:  # le jeton vit 15 min, l'essai dure plus
            corps = {"email": "admin@synelia.cloud", "motDePasse": "Synelia!2026"}
            jeton = (await c.post("/auth/connexion", json=corps)).json()["accessToken"]
            c.headers["Authorization"] = f"Bearer {jeton}"
            r = await c.request(methode, chemin, **kw)
        return r

    async def faire(methode: str, chemin: str, **kw: Any) -> None:
        r = await appel(methode, chemin, **kw)
        assert r.status_code == 202, f"{methode} {chemin} → {r.status_code} {r.text}"
        t = r.json()
        while t["statut"] in ("queued", "running"):
            await asyncio.sleep(5)
            t = (await appel("GET", f"/travaux/{t['id']}")).json()
        dire(f"{methode} {chemin} :", t["statut"], [x.get("message") for x in t["taches"]])
        assert t["statut"] == "done", json.dumps(t, ensure_ascii=False)

    def pool(n: int) -> dict:
        taille = {"flavor": "2 vCPU · 3 Go", "diskGo": 20, "type": "standard"}
        return {"nom": "Web", "nodes": n, **taille}

    async def prets(n: int, version: str) -> None:
        async def vus() -> bool:
            return list(noeuds().values()) == [f"v{version}"] * n

        await jusqu_a(f"{n} nœuds prêts en {version}", vus, 900)
        dire("nœuds :", noeuds())

    corps = {
        "espaceId": esp["id"],
        "nom": "Essai",
        "version": DEPART,
        "site": SITE,
        "controlPlane": {"mode": "single"},
        "pools": [pool(1)],
        "modules": [],
    }

    async def cluster() -> dict:
        d = (await appel("GET", "/kubernetes?parPage=200")).json()["donnees"]
        return next((x for x in d if x["nom"] == "Essai"), {})

    if not await cluster():
        await faire("POST", "/kubernetes", json=corps)

    async def en_service() -> bool:
        return (await cluster())["statut"] == "running"

    await jusqu_a("le cluster est en service", en_service, 1500)
    fiche = f"/kubernetes/{(await cluster())['id']}"
    r = await appel("GET", fiche + "/kubeconfig")
    assert r.status_code == 200, r.text
    KC.write_text(r.json()["contenu"])
    KC.chmod(0o600)
    await prets(2, DEPART)

    k("create", "deployment", "temoin", "--image=mirror.gcr.io/library/nginx:alpine")
    k("rollout", "status", "deployment/temoin", "--timeout=300s")
    k("expose", "deployment/temoin", "--type=LoadBalancer", "--port=80")

    async def adresse() -> str:
        return k("get", "svc", "temoin", "-o", "jsonpath={.status.loadBalancer.ingress[0].ip}")

    ip = await jusqu_a("le service a une adresse publique", adresse, 420)

    async def servi() -> bool:
        r = subprocess.run(  # noqa: ASYNC221, S603
            ["curl", "-s", "-m", "4", f"http://{ip}/"],  # noqa: S607
            capture_output=True,
            text=True,
        )
        return "Welcome to nginx" in r.stdout

    await jusqu_a("nginx répond par le load balancer", servi, 180)
    dire("service publié :", ip)
    k("delete", "svc", "temoin")

    pvc = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": "donnees"},
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": "1Gi"}},
        },
    }
    fichier = KC.with_name("pvc.json")
    fichier.write_text(json.dumps(pvc))
    k("apply", "-f", str(fichier))

    async def lie() -> bool:
        return k("get", "pvc", "donnees", "-o", "jsonpath={.status.phase}") == "Bound"

    await jusqu_a("un volume Cinder répond à la demande du cluster", lie, 300)
    k("delete", "pvc", "donnees")

    async def rendu() -> bool:
        return not json.loads(k("get", "pv", "-o", "json"))["items"]

    await jusqu_a("le volume est rendu", rendu, 180)
    dire("volume créé puis rendu par le cluster")

    await faire("PATCH", fiche + "/pools/Web", json=pool(2))
    await prets(3, DEPART)
    await faire("PATCH", fiche + "/pools/Web", json=pool(1))
    await prets(2, DEPART)

    await faire("POST", fiche + "/mise-a-jour", json={"version": CIBLE})
    await prets(2, CIBLE)
    assert (await cluster())["version"] == CIBLE
    k("rollout", "status", "deployment/temoin", "--timeout=300s")

    await faire("DELETE", fiche, params={"confirmation": "Essai"})

    async def parti() -> bool:
        return not [m for m in machines() if not m.startswith(("vpn-", "amphora"))]

    await jusqu_a("plus aucun nœud dans Nova", parti, 600)
    await fermer_espace(c, esp)
    dire("OK : cluster Kubernetes éprouvé puis supprimé par le portail.")


if __name__ == "__main__":
    asyncio.run(principal(essai))
