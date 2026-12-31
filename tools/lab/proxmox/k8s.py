"""Un cluster Kubernetes de bout en bout sur ce Proxmox, par l'API : création, taille, forme et
nombre de pools, modules, refus, montée de version, suppression. Chaque étape se vérifie depuis
l'hôte avec le kubeconfig que l'API remet au client, pas au seul statut du travail.

`portail.sh k8s` : un serveur et ses pools (~8 Gio). `portail.sh k8s ha` : trois serveurs etcd.
`portail.sh k8s modules` : pose puis retire chaque module proposé, l'un après l'autre."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from portail import fermer_espace, ouvrir_espace, principal
from synelia_fournisseurs import Gabarit, proxmox

MODE = (sys.argv[1:] or ["simple"])[0]
HA = MODE == "ha"
if HA:  # trois serveurs de 4 Go ne tiennent pas dans le labo ; les clients gardent 4 Go
    proxmox._GABARIT_CP = Gabarit("k8s-cp", "k8s-cp", 2, 2, 20)
# Module → namespace où ses déploiements doivent tourner.
MODULES = {
    "traefik": "traefik",
    "ingress-nginx": "ingress-nginx",
    "cert-manager": "cert-manager",
    "argocd": "argocd",
    "monitoring": "monitoring",
}
DEPART, CIBLE = "1.32.2", "1.33.0"
BASE = Path(tempfile.mkdtemp())
KUBECTL = BASE / "kubectl"
PETIT, GRAND = "1 vCPU · 2 Go", "2 vCPU · 2 Go"


def hote(*args: str, entree: str | None = None) -> str:
    r = subprocess.run(args, capture_output=True, text=True, input=entree)  # noqa: S603
    assert r.returncode == 0, f"{' '.join(args)} → {r.stderr[-800:]}"
    return r.stdout


def k(*args: str, entree: str | None = None) -> str:
    return hote(str(KUBECTL), f"--kubeconfig={BASE}/kc", *args, entree=entree)


def noeuds() -> dict[str, dict]:
    """Nom → nœud des nœuds prêts, tels que Kubernetes les voit."""
    return {
        n["metadata"]["name"]: n
        for n in json.loads(k("get", "nodes", "-o", "json"))["items"]
        if any(x["type"] == "Ready" and x["status"] == "True" for x in n["status"]["conditions"])
    }


def versions() -> set[str]:
    return {n["status"]["nodeInfo"]["kubeletVersion"] for n in noeuds().values()}


def vms() -> set[str]:
    return {x.split()[1] for x in hote("qm", "list").splitlines()[1:]}


async def essai(app: Any) -> None:
    url = f"https://dl.k8s.io/release/v{CIBLE}/bin/linux/amd64/kubectl"
    hote("curl", "-sfL", "-o", str(KUBECTL), url)
    KUBECTL.chmod(0o755)
    avant = vms()
    c, esp = await ouvrir_espace(app)
    debut = time.monotonic()

    def dire(quoi: str, *details: object) -> None:
        print(f"[{time.monotonic() - debut:5.0f} s] {quoi}", *details, flush=True)

    async def appel(methode: str, chemin: str, **kw: Any) -> Any:
        r = await c.request(methode, chemin, **kw)
        if r.status_code == 401:  # le jeton vit 15 min, l'essai dure plus
            corps = {"email": "admin@synelia.cloud", "motDePasse": "Synelia!2026"}
            jeton = (await c.post("/auth/connexion", json=corps)).json()["accessToken"]
            c.headers["Authorization"] = f"Bearer {jeton}"
            r = await c.request(methode, chemin, **kw)
        return r

    async def faire(methode: str, chemin: str, attendu: str = "done", **kw: Any) -> dict:
        r = await appel(methode, chemin, **kw)
        assert r.status_code == 202, f"{methode} {chemin} → {r.status_code} {r.text}"
        t, t0 = r.json(), time.monotonic()
        while t["statut"] in ("queued", "running"):
            assert time.monotonic() - t0 < 2400, t
            await asyncio.sleep(3)
            t = (await appel("GET", f"/travaux/{t['id']}")).json()
        dire(f"{methode} {chemin} : {t['statut']} en {time.monotonic() - t0:.0f} s")
        assert t["statut"] == attendu, json.dumps(t, ensure_ascii=False)
        return t

    async def cluster() -> dict:
        d = (await appel("GET", "/kubernetes?parPage=200")).json()["donnees"]
        return next(x for x in d if x["nom"] == "Essai")

    def pool(nom: str, nodes: int, flavor: str = PETIT, **kw: Any) -> dict:
        corps = {"nom": nom, "nodes": nodes, "flavor": flavor, "diskGo": 20, "type": "standard"}
        return {**corps, **kw}

    corps = {
        "espaceId": esp["id"],
        "nom": "Essai",
        "version": DEPART,
        "site": "GBM",
        "controlPlane": {"mode": "ha" if HA else "single"},
        "pools": [] if HA else [pool("Web", 1)],
        "modules": ["cert-manager"] if MODE == "simple" else [],
    }
    serveurs = 3 if HA else 1
    t = await faire("POST", "/kubernetes", json=corps)
    dire("étapes :", [(e["nom"], e.get("detail") or e.get("message")) for e in t["taches"]])
    cl = await cluster()
    fiche = f"/kubernetes/{cl['id']}"
    assert cl["statut"] == "running" and cl["version"] == DEPART, cl
    kc = (await appel("GET", fiche + "/kubeconfig")).json()["contenu"]
    (BASE / "kc").write_text(kc)
    (BASE / "kc").chmod(0o600)
    dire("nœuds :", sorted(noeuds()), versions())
    assert len(noeuds()) == serveurs + len(corps["pools"]) and versions() == {f"v{DEPART}+k3s1"}

    async def terminer() -> None:
        await faire("DELETE", fiche, params={"confirmation": "Essai"})
        await fermer_espace(c, esp)
        dire("reste sur l'hôte :", vms() - avant)
        assert vms() == avant
        print("OK : cluster Kubernetes éprouvé puis supprimé par le portail, mode", MODE)

    if MODE == "modules":
        for module, espace in MODULES.items():
            await faire("PUT", fiche + "/modules", json={"modules": [module]})
            k(
                "-n",
                espace,
                "wait",
                "deploy",
                "--all",
                "--for=condition=Available",
                "--timeout=600s",
            )
            dire(module, ":", k("-n", espace, "get", "deploy", "-o", "name").split())
            await faire("PUT", fiche + "/modules", json={"modules": []})
            reste = k("-n", espace, "get", "deploy", "-o", "name")
            assert not reste, reste
        return await terminer()

    # Une application qui doit survivre à tout ce qui suit.
    k("create", "deployment", "temoin", "--image=mirror.gcr.io/library/nginx:alpine")
    k("scale", "deployment/temoin", "--replicas=2")
    k("rollout", "status", "deployment/temoin", "--timeout=300s")

    if not HA:
        assert cl["modules"] == ["cert-manager"], cl
        assert "cert-manager" in k("-n", "cert-manager", "get", "deploy", "-o", "name")

        premiers = set(noeuds())
        await faire("PATCH", fiche + "/pools/Web", json=pool("Web", 2))
        assert len(noeuds()) == 3 and premiers < set(noeuds())
        await faire("PATCH", fiche + "/pools/Web", json=pool("Web", 1))
        assert len(noeuds()) == 2

        await faire("PATCH", fiche + "/pools/Web", json=pool("Web", 1, GRAND))
        (web,) = [n for x, n in noeuds().items() if "-web-" in x]
        dire("nœud agrandi :", web["status"]["capacity"])
        assert web["status"]["capacity"]["cpu"] == "2" and len(noeuds()) == 2

        calcul = pool("Calcul", 1, labels=["usage=calcul"], taints=["usage=calcul:NoSchedule"])
        await faire("POST", fiche + "/pools", json=calcul)
        (n,) = [n for x, n in noeuds().items() if "-calcul-" in x]
        dire("pool ajouté :", n["metadata"]["labels"].get("usage"), n["spec"].get("taints"))
        assert n["metadata"]["labels"]["usage"] == "calcul"
        assert any(x["key"] == "usage" and x["effect"] == "NoSchedule" for x in n["spec"]["taints"])
        await faire("DELETE", fiche + "/pools/Calcul", params={"confirmation": "Calcul"})
        assert len(noeuds()) == 2 and [p["nom"] for p in (await cluster())["pools"]] == ["Web"]

        # Un volume local : retirer son nœud le détruirait, le portail doit refuser.
        k("apply", "-f", "-", entree=VOLUME.replace("NOEUD", web["metadata"]["name"]))
        k("wait", "--for=condition=Ready", "pod/donnees", "--timeout=300s")
        t = await faire("DELETE", fiche + "/pools/Web", "failed", params={"confirmation": "Web"})
        dire("volume local :", t.get("erreur"))
        assert len(noeuds()) == 2 and (await cluster())["statut"] == "running"
        assert "fichier-gardé" in k("exec", "donnees", "--", "cat", "/d/f")

        await faire("PUT", fiche + "/modules", json={"modules": ["traefik"]})
        assert "traefik" in k("-n", "traefik", "get", "deploy", "-o", "name")
        assert "cert-manager" not in k("-n", "cert-manager", "get", "deploy", "-o", "name")

    r = await appel("POST", fiche + "/mise-a-jour", json={"version": "1.34.0"})
    assert r.status_code == 422, r.text
    t = await faire("POST", fiche + "/mise-a-jour", "failed", json={"version": "1.33.99"})
    dire("version inexistante :", t.get("erreur"))
    cl = await cluster()
    assert cl["version"] == DEPART and cl["statut"] == "running", cl

    r = await appel("POST", fiche + "/mise-a-jour", json={"version": CIBLE})
    assert r.status_code == 202, r.text
    double = await appel("PUT", fiche + "/modules", json={"modules": []})
    assert double.status_code == 409, double.text
    while (await cluster())["statut"] == "updating":
        await asyncio.sleep(5)
    cl = await cluster()
    dire("montée de version :", cl["statut"], cl["version"], versions())
    assert cl["version"] == CIBLE and cl["statut"] == "running"
    assert versions() == {f"v{CIBLE}+k3s1"} and len(noeuds()) == serveurs + len(cl["pools"])
    k("rollout", "status", "deployment/temoin", "--timeout=300s")
    if not HA:
        assert "fichier-gardé" in k("exec", "donnees", "--", "cat", "/d/f")
        assert "traefik" in k("-n", "traefik", "get", "deploy", "-o", "name")

    m = (await appel("GET", fiche + "/metriques")).json()
    dire("mesures :", [(n["id"], n.get("cpu"), n.get("ram")) for n in m["noeuds"]])
    assert len(m["noeuds"]) == len(noeuds()) and any(n.get("ram") for n in m["noeuds"])

    await terminer()


VOLUME = """
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: donnees}
spec: {accessModes: [ReadWriteOnce], resources: {requests: {storage: 1Gi}}}
---
apiVersion: v1
kind: Pod
metadata: {name: donnees}
spec:
  nodeSelector: {kubernetes.io/hostname: NOEUD}
  containers:
    - name: c
      image: mirror.gcr.io/library/busybox
      command: [sh, -c, "echo fichier-gardé > /d/f; sleep 1000000"]
      volumeMounts: [{name: v, mountPath: /d}]
  volumes: [{name: v, persistentVolumeClaim: {claimName: donnees}}]
"""

if __name__ == "__main__":
    asyncio.run(principal(essai))
