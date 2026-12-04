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


def client(email: str, mot_de_passe: str) -> httpx.Client:
    c = httpx.Client(base_url=API, timeout=60)
    r = c.post("/auth/connexion", json={"email": email, "motDePasse": mot_de_passe})
    r.raise_for_status()
    c.headers["Authorization"] = f"Bearer {r.json()['accessToken']}"
    return c


def espace_avec_vm(
    c: httpx.Client, offre: dict, code: str, site: str, cidr: str, backend_id: str, vm: str
) -> None:
    """Crée l'Espace `code` sur le socle donné et une VM dedans, sauf s'il existe déjà."""
    if any(e["code"] == code for e in c.get("/espaces?parPage=200").json()["donnees"]):
        return
    travail = c.post(
        "/espaces",
        json={
            "code": code,
            "offerId": offre["id"],
            "site": site,
            "cidr": cidr,
            "quota": {"vcpu": 16, "ramGo": 32, "stockageTo": 2},
            "backendId": backend_id,
        },
    )
    travail.raise_for_status()
    attendre_travail(c, travail.json())
    e = next(e for e in c.get("/espaces?parPage=200").json()["donnees"] if e["code"] == code)
    travail = c.post(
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
    attendre_travail(c, travail.json())


def main() -> None:
    c = client("admin@synelia.cloud", "Synelia!2026")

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

    offre = next(
        o
        for o in c.get("/admin/catalogue/offres?parPage=50").json()["donnees"]
        if o["statut"] == "publiee" and o["categorie"] == "espace_cloud"
    )
    espace_avec_vm(c, offre, "demo-pve", "GBM", "10.20.0.0/24", pve["id"], "pve-web-01")

    # Un client par socle (comptes posés par `synelia.demo.clients_de_demo`) : chaque socle
    # n'est ouvert qu'à l'organisation Synelia et à son client.
    kanga = client("kanga@demo.synelia.cloud", "Demo!2026")
    lagune = client("lagune@demo.synelia.cloud", "Demo!2026")
    synelia = c.get("/moi").json()["utilisateur"]["orgId"]
    openstack = next(b for b in socles if b["type"] == "openstack")
    for socle, cl in ((openstack, kanga), (pve, lagune)):
        org = cl.get("/moi").json()["utilisateur"]["orgId"]
        c.put(
            f"/admin/backends/{socle['id']}/affectation",
            json={"mode": "choisies", "orgIds": [synelia, org]},
        ).raise_for_status()
    espace_avec_vm(
        kanga, offre, "kanga-prod", "ABJ", "10.30.0.0/24", openstack["id"], "kanga-erp-01"
    )
    espace_avec_vm(lagune, offre, "lagune-dpi", "GBM", "10.40.0.0/24", pve["id"], "lagune-dpi-01")
    print(
        "graine : socles OpenStack et Proxmox imités, un client sur chacun, Espaces et VM en place"
    )


if __name__ == "__main__":
    main()
