"""Graine de démonstration multi-socle, posée par l'API publique une fois le serveur levé.

L'amorçage livre déjà l'organisation, l'Espace `demo-abj` (OpenStack imité) et ses deux VM.
Ceci ajoute un socle Proxmox imité (`SYNELIA_SIMULER_SOCLES=1`), un Espace dessus et une VM :
la démo montre ainsi les deux jeux de fonctions — et ce qu'un Espace Proxmox n'offre pas.
Idempotent : un socle ou un Espace déjà là n'est pas recréé. Lancé par `api.sh`."""

from __future__ import annotations

import os
import sys
import time

import httpx

API = os.environ.get("SYNELIA_E2E_API", "http://127.0.0.1:4000/v1")


def attendre_travail(c: httpx.Client, travail: dict) -> None:
    for _ in range(240):
        t = c.get(f"/travaux/{travail['id']}").json()
        if t["statut"] not in ("queued", "running"):
            if t["statut"] != "done":
                sys.exit(f"graine : {t['label']} → {t['statut']} {t.get('erreur')}")
            return
        time.sleep(0.5)
    sys.exit(f"graine : {travail['label']} n'a pas abouti")


def main() -> None:
    c = httpx.Client(base_url=API, timeout=30)
    jeton = c.post(
        "/auth/connexion", json={"email": "admin@synelia.cloud", "motDePasse": "Synelia!2026"}
    ).json()["accessToken"]
    c.headers["Authorization"] = f"Bearer {jeton}"

    socles = c.get("/admin/backends").json()["donnees"]
    pve = next((b for b in socles if b["type"] == "proxmox"), None)
    if pve is None:
        r = c.post(
            "/admin/backends",
            json={
                "code": "pve-bassam",
                "type": "proxmox",
                "site": "GBM",
                # Jamais contacté : `SYNELIA_SIMULER_SOCLES` le fait tourner sur le simulé.
                "connexion": {
                    "url": "https://pve.simule.invalid:8006",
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
        pve = r.json()

    espaces = c.get("/espaces?parPage=200").json()["donnees"]
    if not any(e["code"] == "demo-pve" for e in espaces):
        offre = next(
            o
            for o in c.get("/admin/catalogue/offres?parPage=50").json()["donnees"]
            if o["statut"] == "publiee" and o["categorie"] == "espace_cloud"
        )
        travail = c.post(
            "/espaces",
            json={
                "code": "demo-pve",
                "offerId": offre["id"],
                "site": "GBM",
                "cidr": "10.20.0.0/24",
                "quota": {"vcpu": 16, "ramGo": 32, "stockageTo": 2},
                "backendId": pve["id"],
            },
        )
        travail.raise_for_status()
        attendre_travail(c, travail.json())
        espaces = c.get("/espaces?parPage=200").json()["donnees"]
        e = next(e for e in espaces if e["code"] == "demo-pve")
        travail = c.post(
            "/vms",
            json={
                "espaceId": e["id"],
                "nom": "pve-web-01",
                "imageId": "ubuntu-24.04",
                "vcpu": 2,
                "ramGo": 4,
                "diskGo": 40,
            },
        )
        travail.raise_for_status()
        attendre_travail(c, travail.json())
    print("graine : socle Proxmox imité, Espace demo-pve et sa VM en place")


if __name__ == "__main__":
    main()
