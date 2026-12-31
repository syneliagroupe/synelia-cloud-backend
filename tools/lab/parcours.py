"""Le produit parcouru comme un client, par HTTP, contre une pile complète (`pile.sh`) : inscription,
Espace, machines, réseau, volumes, copies, base managée, stockage objet, membres, support ; puis les
gestes maladroits (doubles clics, ordres inattendus, voisin trop curieux) ; puis tout supprimer.

    uv run --no-sync python tools/lab/parcours.py [--socle openstack|proxmox|aucun]
        [--clients 1] [--etapes vms,reseau,…] [--base postgresql:16] [--garder] [--vider]

Le socle se déclare dans l'administration, depuis /root/synelia-lab.env (OpenStack) ou les variables
`PVE_*` (Proxmox). Une étape qui échoue est notée et la suite continue : la sortie liste les écarts,
le code de retour en est le nombre. `--garder` s'arrête avant la suppression, `--vider` la reprend."""

from __future__ import annotations

import argparse
import asyncio
import email
import json
import os
import re
import sys
import time
import traceback
from contextlib import asynccontextmanager
from email.policy import default
from pathlib import Path
from typing import Any

import httpx

ETAT = Path(os.environ.get("PILE_ETAT", "/var/lib/synelia-pile"))
MDP = "Labo-parcours-2026!"
DEBUT = time.monotonic()
ECARTS: list[str] = []
CLE_SSH = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8g labo"
a = argparse.ArgumentParser()
a.add_argument("--url", default="http://127.0.0.1:4000/v1")
a.add_argument("--socle", default="openstack", choices=("openstack", "proxmox", "aucun"))
a.add_argument("--site", default="")
a.add_argument("--clients", type=int, default=1)
a.add_argument("--etapes", default="")
a.add_argument("--base", default="postgresql:16")
a.add_argument("--marque", default="labo")
a.add_argument("--garder", action="store_true")
a.add_argument("--vider", action="store_true")
ARGS = a.parse_args()


def dire(qui: str, quoi: str, *details: object) -> None:
    print(f"[{time.monotonic() - DEBUT:5.0f} s] {qui:8} {quoi}", *details, flush=True)


def ecart(qui: str, quoi: str) -> None:
    ECARTS.append(f"{qui} : {quoi}")
    dire(qui, "ÉCART", quoi)


def courriel(adresse: str, motif: str) -> str:
    """Ce que `motif` capture dans le dernier message reçu par `adresse`."""
    for f in sorted((ETAT / "courriels").glob("*.eml"), reverse=True):
        msg = email.message_from_bytes(f.read_bytes(), policy=default)
        texte = msg.get_body(("plain",)).get_content()  # type: ignore[union-attr]
        if adresse in str(msg["To"]) and (vu := re.search(motif, texte)):
            return vu[1]
    raise AssertionError(f"aucun courriel pour {adresse}")


class Compte:
    def __init__(self, nom: str) -> None:
        self.nom = nom
        self.c = httpx.AsyncClient(base_url=ARGS.url, timeout=120, trust_env=False)
        self.jeton_frais = 0.0
        self.rafraichir = ""
        self.fenetre = asyncio.Lock()

    def ouvrir(self, session: dict) -> None:
        self.c.headers["Authorization"] = f"Bearer {session['accessToken']}"
        self.rafraichir, self.jeton_frais = session["refreshToken"], time.monotonic()

    async def connecter(self, adresse: str, mdp: str) -> None:
        r = await self.c.post("/auth/connexion", json={"email": adresse, "motDePasse": mdp})
        assert r.status_code == 200, r.text
        self.ouvrir(r.json())

    async def appel(self, methode: str, chemin: str, corps: Any = None, **params: Any) -> Any:
        async with self.fenetre:
            if self.rafraichir and time.monotonic() - self.jeton_frais > 600:
                r = await self.c.post("/auth/rafraichir", json={"refreshToken": self.rafraichir})
                assert r.status_code == 200, f"rafraîchissement : {r.text}"
                self.ouvrir(r.json())
        r = await self.c.request(methode, chemin, json=corps, params=params or None)
        if r.status_code >= 500 or r.status_code == 424:
            ecart(self.nom, f"{methode} {chemin} → {r.status_code} {r.text[:300]}")
        return r

    async def lire(self, chemin: str) -> Any:
        r = await self.appel("GET", chemin)
        assert r.status_code == 200, f"GET {chemin} → {r.status_code} {r.text[:300]}"
        return r.json()

    async def liste(self, chemin: str) -> list[dict]:
        x = await self.lire(chemin + ("&" if "?" in chemin else "?") + "parPage=200")
        return x["donnees"] if isinstance(x, dict) else x

    async def suivre(self, travail: dict, delai: int = 1500) -> dict:
        fin = time.monotonic() + delai
        while True:
            t = await self.lire(f"/travaux/{travail['id']}")
            if t["statut"] not in ("queued", "running"):
                return t
            assert time.monotonic() < fin, f"{t['label']} : pas fini après {delai} s"
            await asyncio.sleep(2)

    async def faire(self, methode: str, chemin: str, corps: Any = None, **params: Any) -> Any:
        """L'appel réussit, et le travail qu'il ouvre aussi."""
        r = await self.appel(methode, chemin, corps, **params)
        assert r.status_code < 400, f"{methode} {chemin} → {r.status_code} {r.text[:400]}"
        x = r.json() if r.content else None
        if isinstance(x, dict) and "taches" in x:
            t = await self.suivre(x)
            assert t["statut"] == "done", f"{t['label']} → {t['statut']} {t.get('erreur')}"
        return x

    async def refuse(self, methode: str, chemin: str, corps: Any = None, *, quoi: str = "", **p):
        """La demande est refusée proprement ; acceptée, le travail est suivi pour ne rien laisser."""
        r = await self.appel(methode, chemin, corps, **p)
        if r.status_code < 400:
            x = r.json() if r.content else None
            suite = ""
            if isinstance(x, dict) and "taches" in x:
                t = await self.suivre(x)
                suite = f", travail {t['statut']} {t.get('erreur') or ''}"
            ecart(self.nom, f"{quoi} : accepté ({r.status_code}{suite})")
        elif r.status_code < 500:
            dire(self.nom, f"refus attendu, {quoi} :", r.status_code, r.json()["erreur"]["message"])
        return r


class Client(Compte):
    """Une organisation cliente et ce qu'elle possède."""

    def __init__(self, n: int, socle: dict | None) -> None:
        super().__init__(f"client{n}")
        self.n, self.socle = n, socle
        self.adresse = f"{ARGS.marque}{n}@client.example"
        self.esp: dict = {}

    @asynccontextmanager
    async def etape(self, nom: str):
        debut = time.monotonic()
        try:
            yield
            dire(self.nom, f"✓ {nom}", f"({time.monotonic() - debut:.0f} s)")
        except Exception as exc:  # noqa: BLE001
            ou = traceback.extract_tb(exc.__traceback__)[-2:]
            ecart(
                self.nom,
                f"{nom} : {str(exc)[:500] or type(exc).__name__} (l. {[f.lineno for f in ou]})",
            )

    async def trouver(self, chemin: str, **criteres: Any) -> dict:
        vus = await self.liste(chemin)
        for x in vus:
            if all(x.get(k) == v for k, v in criteres.items()):
                return x
        raise AssertionError(f"{criteres} absent de {chemin}")

    def offre(self, *fonctions: str) -> bool:
        return set(fonctions) <= set(self.esp.get("capacites") or [])

    # ── parcours ──

    async def inscription(self) -> None:
        org = {"nom": f"Labo {ARGS.marque} {self.n}", "pays": "CI", "secteur": "Commerce"}
        corps = {"email": self.adresse, "nom": f"Client {self.n}", "motDePasse": MDP}
        await self.faire(
            "POST", "/auth/inscription", {**corps, "organisation": org, "accepteConditions": True}
        )
        r = await self.appel("POST", "/auth/connexion", {"email": self.adresse, "motDePasse": MDP})
        assert r.status_code == 403, f"connexion avant vérification → {r.status_code}"
        code = courriel(self.adresse, r"vérification : (\d{6})")
        self.ouvrir(
            await self.faire(
                "POST", "/auth/verification-email", {"email": self.adresse, "code": code}
            )
        )
        await self.faire("POST", "/moi/cles-ssh", {"nom": "poste", "publique": CLE_SSH})

    async def espace(self) -> None:
        offres = [o for o in await self.liste("/public/offres") if o["categorie"] == "espace_cloud"]
        socles = await self.liste("/catalogue/socles")
        dire(
            self.nom, "socles proposés :", [(s.get("code"), s.get("type"), s["id"]) for s in socles]
        )
        if self.socle:
            assert self.socle["id"] in [s["id"] for s in socles], (
                "le socle déclaré n'est pas proposé"
            )
        site = ARGS.site or (self.socle or socles[0])["site"]
        ident = (self.socle or socles[0])["id"]
        plage = await self.lire(f"/espaces/plage-libre?backendId={ident}&site={site}")
        corps = {
            "code": f"{ARGS.marque}-{self.n}",
            "offerId": offres[0]["id"],
            "site": site,
            "cidr": plage["cidr"],
            "quota": {"vcpu": 40, "ramGo": 80, "stockageTo": 1},
            "backendId": ident,
        }
        r = await self.appel("POST", "/espaces", corps)
        assert r.status_code == 202, r.text
        # Double clic, puis une machine demandée avant que l'Espace n'existe vraiment.
        await self.refuse("POST", "/espaces", corps, quoi="second Espace du même code")
        self.esp = await self.trouver("/espaces", code=corps["code"])
        assert self.esp["statut"] == "provisioning", self.esp["statut"]
        await self.refuse(
            "POST",
            "/reseaux",
            {"nom": "trop-tot", "cidr": "10.63.0.0/24", "espaceId": self.esp["id"]},
            quoi="réseau dans un Espace en création",
        )
        t = await self.suivre(r.json())
        assert t["statut"] == "done", t.get("erreur")
        self.esp = await self.lire(f"/espaces/{self.esp['id']}")
        dire(self.nom, "Espace :", self.esp["statut"], self.esp["cidr"], self.esp.get("capacites"))
        assert self.esp["statut"] == "active"

    async def gabarits(self) -> tuple[str, dict]:
        images = await self.liste(f"/catalogue/images?espaceId={self.esp['id']}")
        image = os.environ.get("PVE_MODELE_LINUX") or next(
            (i["id"] for i in images if "ubuntu" in i["nom"].lower()), None
        )
        assert image, f"aucune image Ubuntu : {[i['nom'] for i in images]}"
        g = await self.liste(f"/catalogue/gabarits?espaceId={self.esp['id']}")
        petits = sorted(g, key=lambda x: (x["ramGo"], x["diskGo"]))
        # Proxmox prend toute taille ; OpenStack, seulement celles de ses gabarits.
        tailles = [{k: x[k] for k in ("vcpu", "ramGo", "diskGo")} for x in petits]
        if self.offre("taille_libre"):
            tailles = [{"vcpu": 1, "ramGo": r, "diskGo": 10} for r in (1, 2, 3)]
        self.petit = tailles[0]
        self.moyen, self.grand, *_ = (t for t in tailles[1:] if t["diskGo"] >= self.petit["diskGo"])
        return image, {x["nom"]: x for x in petits}

    async def machine(self, nom: str, **plus: Any) -> dict:
        image, _ = await self.gabarits()
        corps = {"espaceId": self.esp["id"], "nom": nom, "imageId": image}
        await self.faire("POST", "/vms", {**corps, **self.petit, **plus})
        vm = await self.trouver("/vms", nom=nom, espaceId=self.esp["id"])
        assert vm["statut"] == "running", vm["statut"]
        return vm

    async def vms(self) -> None:
        e = self.esp["id"]
        image, g = await self.gabarits()
        dire(self.nom, "gabarits :", list(g))
        vm = await self.machine(
            "web-01", cloudInit="#cloud-config\nhostname: web-01\n", tags=["web"]
        )
        assert vm["ips"], "machine sans adresse"
        corps = {"nom": "api", "quantite": 2, "imageId": image, **self.petit}
        await self.faire("POST", "/vms/lot", {"espaceId": e, "machines": [corps]})
        noms = sorted(v["nom"] for v in await self.liste(f"/vms?espaceId={e}"))
        assert len(noms) == 3, noms
        for action, attendu in (
            ("arret", "stopped"),
            ("demarrage", "running"),
            ("redemarrage", "running"),
        ):
            await self.faire("POST", f"/vms/{vm['id']}/{action}")
            lu = (await self.lire(f"/vms/{vm['id']}"))["statut"]
            assert lu == attendu, f"après {action} : {lu}"
        await self.faire("POST", f"/vms/{vm['id']}/redimensionnement", self.moyen)
        lu = await self.lire(f"/vms/{vm['id']}")
        assert (lu["ramGo"], lu["statut"]) == (self.moyen["ramGo"], "running"), lu
        for fonction, methode, chemin in (
            ("vm.console", "POST", "console"),
            ("vm.journaux", "GET", "journaux"),
        ):
            if self.offre(fonction):
                await self.faire(methode, f"/vms/{vm['id']}/{chemin}")
        await self.faire("GET", f"/vms/{vm['id']}/metriques")
        u = await self.lire(f"/espaces/{e}")
        vrai = 2 * self.petit["ramGo"] + self.moyen["ramGo"]
        assert u["usage"]["ramGo"] == vrai, f"usage affiché : {u['usage']}, attendu {vrai} Go"

    async def instantanes(self) -> None:
        vm = await self.trouver("/vms", nom="web-01")
        await self.faire("POST", f"/vms/{vm['id']}/instantanes", {"nom": "avant"})
        (s,) = await self.liste(f"/vms/{vm['id']}/instantanes")
        await self.faire("POST", f"/vms/{vm['id']}/instantanes/{s['id']}", confirmation="avant")
        assert (await self.lire(f"/vms/{vm['id']}"))["statut"] == "running"
        await self.faire("DELETE", f"/vms/{vm['id']}/instantanes/{s['id']}")
        # Celui-ci reste : il doit partir avec la machine.
        await self.faire("POST", f"/vms/{vm['id']}/instantanes", {"nom": "oublie"})

    async def reseau(self) -> None:
        e, vm = self.esp["id"], await self.trouver("/vms", nom="web-01")
        await self.faire(
            "POST", "/reseaux", {"nom": "donnees", "cidr": "10.61.0.0/24", "espaceId": e}
        )
        await self.refuse(
            "POST",
            "/reseaux",
            {"nom": "bis", "cidr": self.esp["cidr"], "espaceId": e},
            quoi="réseau qui recouvre celui de l'Espace",
        )
        r = await self.trouver("/reseaux", nom="donnees")
        sur_reseau = await self.machine("data-01", reseauId=r["id"])
        if ARGS.socle != "aucun":  # le socle simulé ne connaît qu'un réseau
            assert sur_reseau["ips"][0]["adresse"].startswith("10.61.0."), sur_reseau["ips"]
            await self.refuse(
                "DELETE", f"/reseaux/{r['id']}", quoi="réseau occupé", confirmation="donnees"
            )
        regle = {
            "id": "http",
            "direction": "in",
            "protocole": "tcp",
            "ports": "80",
            "cible": "0.0.0.0/0",
        }
        await self.faire(
            "POST", "/groupes-securite", {"espaceId": e, "nom": "web", "rules": [regle]}
        )
        g = await self.trouver("/groupes-securite", nom="web")
        await self.faire("PUT", f"/groupes-securite/{g['id']}/attachements", {"cibles": [vm["id"]]})
        await self.faire(
            "POST", f"/groupes-securite/{g['id']}/regles", {**regle, "id": "https", "ports": "443"}
        )
        await self.faire(
            "PUT",
            f"/groupes-securite/{g['id']}/regles/https",
            {**regle, "id": "https", "ports": "8443"},
        )
        await self.faire("DELETE", f"/groupes-securite/{g['id']}/regles/http")
        await self.refuse(
            "POST",
            f"/groupes-securite/{g['id']}/regles",
            {**regle, "id": "faux", "ports": "70000"},
            quoi="port 70000",
        )
        # Un groupe qui n'ouvre sa base qu'aux machines du groupe « web ».
        depuis = {**regle, "id": "sql", "ports": "5432", "cible": g["id"]}
        corps = {"espaceId": e, "nom": "donnees", "rules": [depuis]}
        await self.faire("POST", "/groupes-securite", corps)
        d = await self.trouver("/groupes-securite", nom="donnees")
        await self.faire(
            "PUT", f"/groupes-securite/{d['id']}/attachements", {"cibles": [sur_reseau["id"]]}
        )
        if self.offre("ip_dediee"):
            ip = await self.faire("POST", "/ips", {"espaceId": e, "site": self.esp["site"]})
            await self.faire("PUT", f"/ips/{ip['id']}/attachement", {"cibleId": vm["id"]})
            await self.faire("DELETE", f"/ips/{ip['id']}/attachement")
            await self.faire("PUT", f"/ips/{ip['id']}/attachement", {"cibleId": vm["id"]})
            lu = await self.lire(f"/vms/{vm['id']}")
            assert ip["adresse"] in [i["adresse"] for i in lu["ips"]], lu["ips"]

    async def volumes(self) -> None:
        if not self.offre("volume_detache"):
            return await self.volume_de_machine()
        e, vm = self.esp["id"], await self.trouver("/vms", nom="web-01")
        corps = {"espaceId": e, "tailleGo": 1, "classe": "ssd"}
        await self.faire("POST", "/volumes", {**corps, "nom": "disque", "attacherA": vm["id"]})
        v = await self.trouver("/volumes", nom="disque")
        await self.refuse(
            "DELETE", f"/volumes/{v['id']}", quoi="volume attaché", confirmation="disque"
        )
        await self.refuse(
            "POST", f"/volumes/{v['id']}/extension", {"tailleGo": 1}, quoi="volume non agrandi"
        )
        await self.faire("POST", f"/volumes/{v['id']}/extension", {"tailleGo": 2})
        await self.faire("DELETE", f"/volumes/{v['id']}/attachement")
        autre = await self.trouver("/vms", nom="data-01") if not ARGS.etapes else vm
        await self.faire("PUT", f"/volumes/{v['id']}/attachement", {"vmId": autre["id"]})
        lu = await self.lire(f"/volumes/{v['id']}")
        assert (lu["tailleGo"], lu.get("attachedTo")) == (2, autre["id"]), lu
        await self.faire("POST", "/volumes", {**corps, "nom": "libre"})

    async def volume_de_machine(self) -> None:
        """Proxmox : un volume est un disque de sa machine, qu'on agrandit et supprime sur place."""
        vm = await self.trouver("/vms", nom="web-01")
        corps = {"espaceId": self.esp["id"], "tailleGo": 1, "classe": "ssd", "nom": "disque"}
        await self.refuse("POST", "/volumes", corps, quoi="volume sans machine")
        await self.faire("POST", "/volumes", {**corps, "attacherA": vm["id"]})
        v = await self.trouver("/volumes", nom="disque")
        await self.faire("POST", f"/volumes/{v['id']}/extension", {"tailleGo": 2})
        assert (await self.lire(f"/volumes/{v['id']}"))["tailleGo"] == 2
        await self.refuse(
            "DELETE", f"/vms/{vm['id']}", quoi="machine avec volume", confirmation="web-01"
        )

    async def repartiteur(self) -> None:
        if not self.offre("lb"):
            return
        vms = [v for v in await self.liste("/vms") if v["nom"].startswith("api")]
        corps = {
            "espaceId": self.esp["id"],
            "nom": "frontal",
            "layer": "l7",
            "exposure": "public",
            "listeners": [{"protocole": "HTTP", "port": 80}],
            "healthCheck": {"protocole": "http", "chemin": "/", "intervalleS": 5},
            "cibles": [{"targetId": v["id"], "poids": 1} for v in vms],
        }
        await self.faire("POST", "/load-balancers", corps)
        lb = await self.trouver("/load-balancers", nom="frontal")
        await self.faire("PUT", f"/load-balancers/{lb['id']}/pool", {"cibles": corps["cibles"][:1]})
        # Une machine supprimée quitte le pool.
        await self.faire("DELETE", f"/vms/{vms[0]['id']}", confirmation=vms[0]["nom"])
        lu = await self.lire(f"/load-balancers/{lb['id']}")
        if any(x.get("targetId") == vms[0]["id"] for x in lu["pool"]):
            ecart(self.nom, "la machine supprimée reste dans le pool du répartiteur")
        await self.lire(f"/load-balancers/{lb['id']}/metriques")

    async def vpn(self) -> None:
        t = next((t for t in await self.liste("/vpn") if t["espaceId"] == self.esp["id"]), None)
        if t is None:
            return dire(self.nom, "pas de passerelle VPN")
        dire(self.nom, "passerelle :", t["type"], t["statut"])
        r = await self.faire(
            "POST", f"/vpn/{t['id']}/profils", {"nom": "alice", "utilisateur": self.adresse}
        )
        assert "BEGIN" in r["configuration"], "profil VPN sans certificat"
        await self.faire("DELETE", f"/vpn/{t['id']}/profils/alice")
        await self.refuse("GET", f"/vpn/{t['id']}/profils/alice", quoi="profil révoqué relu")

    async def base(self) -> None:
        moteur, version = ARGS.base.split(":")
        corps = {
            "espaceId": self.esp["id"],
            "nom": "commandes",
            "moteur": moteur,
            "version": version,
        }
        await self.faire("POST", "/bases", {**corps, "palier": "s1", "tailleGo": 10, "replicas": 0})
        b = await self.trouver("/bases", nom="commandes")
        assert b["statut"] == "running", b["statut"]
        ident = await self.lire(f"/bases/{b['id']}/identifiants")
        assert ident["host"] and ident["utilisateur"], ident
        await self.lire(f"/bases/{b['id']}/metriques")
        await self.refuse(
            "POST", "/bases", {**corps, "palier": "s1", "tailleGo": 10}, quoi="base du même nom"
        )

    async def copies(self) -> None:
        vm = await self.trouver("/vms", nom="web-01")
        corps = {
            "nom": "nuit",
            "scope": {"type": "ressource", "valeur": vm["id"]},
            "frequence": "quotidien",
            "mode": "complete",
            "retentionJours": 7,
            "immutable": False,
            "destinations": [{"type": "local"}],
            "chiffrement": {"mode": "synelia"},
        }
        await self.faire("POST", "/sauvegarde/plans", corps)
        plan = await self.trouver("/sauvegarde/plans", nom="nuit")
        await self.faire("POST", f"/sauvegarde/plans/{plan['id']}/execution")
        p = await self.trouver("/sauvegarde/points", planId=plan["id"])
        await self.faire("POST", f"/sauvegarde/points/{p['id']}/verification")
        corps = {"pointId": p["id"], "granularite": "complete"}
        await self.faire(
            "POST",
            "/sauvegarde/restaurations",
            {**corps, "cible": "origine", "nomCible": "web-01", "confirmation": "web-01"},
        )
        vm = await self.lire(f"/vms/{vm['id']}")
        assert vm["statut"] == "running" and vm["ips"], vm

    async def objets(self) -> None:
        nom = f"{ARGS.marque}-{self.n}-documents"
        corps = {
            "espaceId": self.esp["id"],
            "nom": nom,
            "region": "ABJ",
            "classe": "chaud",
            "versioning": True,
        }
        b = await self.faire("POST", "/buckets", corps)
        await self.faire(
            "POST", "/cles-s3", {"nom": "appli", "buckets": [nom], "droits": "lecture_ecriture"}
        )
        await self.lire(f"/buckets/{b['id']}/usage")

    async def equipe(self) -> None:
        invite = f"lecteur-{ARGS.marque}{self.n}@client.example"
        await self.faire(
            "POST", "/invitations", {"email": invite, "role": "read_only", "scopeType": "org"}
        )
        jeton = courriel(invite, r"/invitation/(\S+)")
        lecteur = Compte(self.nom + "-l")
        lecteur.ouvrir(
            await lecteur.faire(
                "POST", f"/auth/invitations/{jeton}", {"nom": "Lecteur", "motDePasse": MDP}
            )
        )
        assert await lecteur.liste("/espaces"), "le lecteur ne voit pas l'Espace"
        vm = await self.trouver("/vms", nom="web-01")
        await lecteur.refuse("POST", f"/vms/{vm['id']}/arret", quoi="arrêt par un lecteur")
        await lecteur.refuse(
            "DELETE",
            f"/espaces/{self.esp['id']}",
            quoi="suppression par un lecteur",
            confirmation=self.esp["code"],
        )
        await lecteur.refuse(
            "POST",
            "/invitations",
            {"email": "x@client.example", "role": "org_admin", "scopeType": "org"},
            quoi="invitation par un lecteur",
        )
        m = next(x for x in await self.liste("/membres") if x["utilisateur"]["email"] == invite)
        await self.faire("DELETE", f"/membres/{m['id']}", confirmation=invite)
        r = await lecteur.appel("GET", "/espaces")
        assert r.status_code in (401, 403), f"membre retiré, encore {r.status_code}"

    async def support(self) -> None:
        vm = await self.trouver("/vms", nom="web-01")
        t = await self.faire(
            "POST",
            "/support/tickets",
            {
                "sujet": "Agrandir le disque",
                "gravite": "question",
                "contenu": "Possible ?",
                "ressourcesLiees": [vm["id"]],
            },
        )
        await self.faire("POST", f"/support/tickets/{t['id']}/messages", {"contenu": "Merci"})
        await self.faire(
            "POST",
            "/observabilite/alertes",
            {
                "cible": vm["nom"],
                "metrique": "cpu",
                "seuil": "> 80 % pendant 10 min",
                "canaux": ["email"],
            },
        )

    async def lectures(self) -> None:
        """Chaque liste de l'API répond, sans erreur interne."""
        rs = await asyncio.gather(*(self.appel("GET", c) for c in CHEMINS))
        for r, chemin in zip(rs, CHEMINS, strict=True):
            if (
                r.status_code >= 400
                and r.status_code not in (400, 403, 422, 424)
                and r.status_code < 500
            ):
                ecart(self.nom, f"GET {chemin} → {r.status_code} {r.text[:200]}")

    # ── gestes maladroits ──

    async def maladresses(self) -> None:
        e, vm = self.esp["id"], await self.trouver("/vms", nom="web-01")
        image, g = await self.gabarits()
        await self.refuse(
            "DELETE", f"/espaces/{e}", quoi="Espace encore plein", confirmation=self.esp["code"]
        )
        await self.refuse("DELETE", f"/vms/{vm['id']}", quoi="suppression sans confirmation")
        gros = max(g.values(), key=lambda x: x["ramGo"])
        corps = {"espaceId": e, "imageId": image}
        espace = await self.lire(f"/espaces/{e}")
        if espace["usage"]["ramGo"] + gros["ramGo"] * 20 > espace["quota"]["ramGo"]:
            lot = {
                "nom": "trop",
                "quantite": 20,
                "imageId": image,
                "vcpu": gros["vcpu"],
                "ramGo": gros["ramGo"],
                "diskGo": gros["diskGo"],
            }
            await self.refuse(
                "POST", "/vms/lot", {"espaceId": e, "machines": [lot]}, quoi="lot au-delà du quota"
            )
        quota = {**espace["quota"], "ramGo": espace["usage"]["ramGo"]}
        await self.faire("PUT", f"/espaces/{e}/quota", quota)
        await self.refuse(
            "POST",
            "/vms",
            {**corps, "nom": "gab", "gabarit": gros["id"]},
            quoi="gabarit au-delà du quota",
        )
        await self.faire("PUT", f"/espaces/{e}/quota", espace["quota"])

        # Deux ordres en même temps sur la même machine : un seul passe, et l'état final est vrai.
        async def ensemble(*demandes: tuple) -> list[int]:
            rs = await asyncio.gather(*(self.appel(*d) for d in demandes))
            for r in rs:
                if r.status_code == 202:
                    t = await self.suivre(r.json())
                    dire(
                        self.nom,
                        "  en même temps :",
                        t["label"],
                        t["statut"],
                        (t.get("erreur") or {}).get("message", ""),
                    )
            return [r.status_code for r in rs]

        codes = await ensemble(
            ("POST", f"/vms/{vm['id']}/arret"), ("POST", f"/vms/{vm['id']}/redemarrage")
        )
        if codes.count(202) > 1:
            ecart(self.nom, f"arrêt et redémarrage acceptés ensemble {codes}")
        if (await self.lire(f"/vms/{vm['id']}"))["statut"] != "running":
            await self.faire("POST", f"/vms/{vm['id']}/demarrage")
        await self.faire("POST", f"/vms/{vm['id']}/arret")
        await self.faire("POST", f"/vms/{vm['id']}/redimensionnement", self.grand)
        lu = await self.lire(f"/vms/{vm['id']}")
        if lu["statut"] != "stopped":
            ecart(self.nom, f"machine arrêtée puis redimensionnée : affichée {lu['statut']}")
        # Supprimée pendant sa création.
        r = await self.appel("POST", "/vms", {**corps, "nom": "pressee", **self.petit})
        assert r.status_code == 202, r.text
        v = await self.trouver("/vms", nom="pressee")
        d = await self.appel("DELETE", f"/vms/{v['id']}", confirmation="pressee")
        t = await self.suivre(r.json())
        if d.status_code == 202:
            t2 = await self.suivre(d.json())
            dire(
                self.nom,
                "supprimée pendant sa création :",
                t["statut"],
                t2["statut"],
                t2.get("erreur"),
            )
        if any(x["nom"] == "pressee" for x in await self.liste("/vms")):
            await self.faire("DELETE", f"/vms/{v['id']}", confirmation="pressee")
        # Annulée pendant sa création.
        r = await self.appel("POST", "/vms", {**corps, "nom": "annulee", **self.petit})
        await asyncio.sleep(3)
        await self.appel("POST", f"/travaux/{r.json()['id']}/annulation")
        t = await self.suivre(r.json())
        dire(self.nom, "création annulée :", t["statut"])
        for x in await self.liste("/vms"):
            if x["nom"] == "annulee":
                dire(self.nom, "  il reste une fiche :", x["statut"])
                await self.faire("DELETE", f"/vms/{x['id']}", confirmation="annulee")

    async def curieux(self, voisin: Client) -> None:
        """Rien du voisin n'est lisible ni modifiable par son identifiant."""
        for chemin in (
            "espaces",
            "vms",
            "volumes",
            "reseaux",
            "groupes-securite",
            "ips",
            "bases",
            "load-balancers",
            "vpn",
            "buckets",
            "sauvegarde/plans",
            "support/tickets",
            "travaux",
        ):
            siens = {x["id"] for x in await voisin.liste(f"/{chemin}")}
            miens = {x["id"] for x in await self.liste(f"/{chemin}")}
            if siens & miens:
                ecart(self.nom, f"voit dans /{chemin} ce qui est à {voisin.nom}")
            for i in list(siens)[:1]:
                r = await self.appel("GET", f"/{chemin}/{i}")
                if r.status_code < 400:
                    ecart(self.nom, f"lit /{chemin}/… de {voisin.nom}")
        image, _ = await self.gabarits()
        for quoi, chemin, corps in (
            ("machine chez le voisin", "/vms", {"nom": "x", "imageId": image, **self.petit}),
            ("réseau chez le voisin", "/reseaux", {"nom": "x", "cidr": "10.62.0.0/24"}),
            ("volume chez le voisin", "/volumes", {"nom": "x", "tailleGo": 1, "classe": "ssd"}),
        ):
            await self.refuse("POST", chemin, {**corps, "espaceId": voisin.esp["id"]}, quoi=quoi)

    # ── fin ──

    async def tout_supprimer(self) -> None:
        e = self.esp["id"]
        # L'instantané « oublie » et l'IP restent attachés exprès : la machine les emporte ou les rend.
        # Les volumes avant les machines : une machine ne part pas avec un volume attaché.
        ordre = (
            ("load-balancers", "nom"),
            ("sauvegarde/plans", "nom"),
            ("bases", "nom"),
            ("volumes", "nom"),
            ("vms", "nom"),
            ("ips", "adresse"),
            ("groupes-securite", "nom"),
            ("reseaux", "nom"),
        )
        for chemin, cle in ordre:
            for x in await self.liste(f"/{chemin}"):
                if x.get("espaceId") not in (None, e) or x.get("systeme") or x.get("principal"):
                    continue
                if chemin == "volumes" and x.get("attachedTo"):
                    await self.faire("DELETE", f"/volumes/{x['id']}/attachement")
                r = await self.appel("DELETE", f"/{chemin}/{x['id']}", confirmation=x[cle])
                if r.status_code >= 400:
                    dire(
                        self.nom,
                        f"/{chemin} {x[cle]} non supprimé :",
                        r.status_code,
                        r.json()["erreur"]["message"],
                    )
                elif r.status_code == 202:
                    t = await self.suivre(r.json())
                    if t["statut"] != "done":
                        ecart(
                            self.nom,
                            f"suppression {chemin} {x[cle]} → {t['statut']} {t.get('erreur')}",
                        )
        for p in await self.liste("/sauvegarde/points"):
            await self.faire(
                "DELETE", f"/sauvegarde/points/{p['id']}", confirmation=p["resourceNom"]
            )
        for k in await self.liste("/cles-s3"):
            await self.faire("DELETE", f"/cles-s3/{k['id']}", confirmation=k["nom"])
        for b in await self.liste("/buckets"):
            await self.faire("DELETE", f"/buckets/{b['id']}", confirmation=b["nom"])
        await self.faire("DELETE", f"/espaces/{e}", confirmation=self.esp["code"])
        for chemin in (
            "espaces",
            "vms",
            "volumes",
            "ips",
            "bases",
            "load-balancers",
            "reseaux",
            "groupes-securite",
            "vpn",
        ):
            if reste := [
                x.get("nom") or x.get("code") or x["id"] for x in await self.liste(f"/{chemin}")
            ]:
                ecart(self.nom, f"après suppression de l'Espace, /{chemin} montre encore {reste}")


CHEMINS: list[str] = []


def acces() -> dict[str, str]:
    """Les accès du socle : l'environnement, complété par ceux que le labo OpenStack a écrits."""
    f = Path("/root/synelia-lab.env")
    lignes = f.read_text().split() if ARGS.socle == "openstack" and f.exists() else []
    return {**os.environ, **dict(x.split("=", 1) for x in lignes)}


async def declarer(admin: Compte) -> dict | None:
    if ARGS.socle == "aucun":
        return None
    e = acces()
    if ARGS.socle == "openstack":
        connexion = {
            "url": e["SYNELIA_OS_AUTH_URL"],
            "jetonId": e["SYNELIA_OS_APPLICATION_CREDENTIAL_ID"],
            "jetonSecret": e["SYNELIA_OS_APPLICATION_CREDENTIAL_SECRET"],
            "region": "RegionOne",
        }
    else:
        connexion = {
            "url": e["PVE_URL"].removesuffix("/api2/json"),
            "jetonId": e["PVE_JETON_ID"],
            "jetonSecret": e["PVE_JETON_SECRET"],
            "noeud": e["PVE_NOEUD"],
            "stockage": e["PVE_STOCKAGE"],
            "stockageSauvegarde": e["PVE_STOCKAGE_SAUVEGARDE"],
            "pontPublic": e["PVE_PONT_PUBLIC"],
            "verifierTls": False,
        }
    code = f"{ARGS.socle}-labo"
    socle = next((b for b in await admin.liste("/admin/backends") if b["code"] == code), None)
    if socle is None:
        faux = {**connexion, "jetonSecret": "faux"}
        corps = {
            "code": code,
            "type": ARGS.socle,
            "site": ARGS.site or ("ABJ" if ARGS.socle == "openstack" else "GBM"),
            "connexion": faux,
            "affectation": {"mode": "toutes"},
        }
        socle = await admin.faire("POST", "/admin/backends", corps)
        t = await admin.faire("POST", f"/admin/backends/{socle['id']}/test")
        if t["ok"]:
            ecart("admin", "un secret faux passe le test de connexion")
        await admin.faire("PATCH", f"/admin/backends/{socle['id']}", {"connexion": connexion})
        if ARGS.socle == "proxmox":
            await admin.faire(
                "POST", f"/admin/backends/{socle['id']}/plages-ip", {"cidr": "203.0.113.0/24"}
            )
    t = await admin.faire("POST", f"/admin/backends/{socle['id']}/test")
    dire("admin", "test de connexion :", t)
    assert t["ok"], t
    if not await admin.liste(f"/admin/backends/{socle['id']}/essais"):
        # Invisible des clients tant que l'essai complet du socle n'a pas réussi.
        try:
            await admin.faire("POST", f"/admin/backends/{socle['id']}/essais")
        except AssertionError as exc:
            ecart("admin", f"essai du socle : {exc}")
        essai = (await admin.liste(f"/admin/backends/{socle['id']}/essais"))[0]
        dire("admin", "essai du socle :", json.dumps(essai, ensure_ascii=False, indent=1))
        if essai.get("resteANettoyer"):
            ecart("admin", "l'essai du socle laisse quelque chose")
        if essai["statut"] != "reussi":
            ecart("admin", f"essai du socle {essai['statut']} : {essai.get('message')}")
            dire("admin", "ouverture forcée")
            corps = {"motif": "labo : la suite du parcours", "confirmation": socle["code"]}
            await admin.appel("POST", f"/admin/backends/{socle['id']}/ouverture", corps)
    socle = await admin.lire(f"/admin/backends/{socle['id']}")
    dire("admin", "socle :", {k: socle.get(k) for k in ("statut", "capacites", "capacite")})
    return socle


async def parcourir(c: Client) -> None:
    for nom in ("inscription", "espace"):
        avant = len(ECARTS)
        async with c.etape(nom):
            await getattr(c, nom)()
            avant = -1
        if avant >= 0:  # sans compte ni Espace, la suite n'a pas de sens
            return
    for nom in (
        "vms",
        "instantanes",
        "reseau",
        "volumes",
        "repartiteur",
        "vpn",
        "base",
        "copies",
        "objets",
        "equipe",
        "support",
        "lectures",
        "maladresses",
    ):
        choix = [x for x in ARGS.etapes.split(",") if x]
        if not choix or nom in choix:
            async with c.etape(nom):
                await getattr(c, nom)()


async def principal() -> int:
    from synelia.app import creer_app

    chemins = creer_app().openapi()["paths"]
    CHEMINS.extend(
        k.removeprefix("/v1")
        for k, v in chemins.items()
        if "get" in v
        and "{" not in k
        and not k.startswith(("/v1/interne", "/v1/admin"))
        # Vides tant qu'on n'a ni dépôt relié ni bac à sable : 424 et 404 sont leur réponse.
        and k not in ("/v1/depots/branches", "/v1/docs/bac-a-sable")
    )
    admin = Compte("admin")
    await admin.connecter("admin@synelia.cloud", "Synelia!2026")
    socle = await declarer(admin)
    clients = [Client(n + 1, socle) for n in range(ARGS.clients)]
    if ARGS.vider:
        for c in clients:
            await c.connecter(c.adresse, MDP)
            c.esp = await c.trouver("/espaces", code=f"{ARGS.marque}-{c.n}")
    else:
        await asyncio.gather(*(parcourir(c) for c in clients))
        for i, c in enumerate(clients[1:]):
            async with c.etape("curieux"):
                await c.curieux(clients[i])
        for r in [
            k.removeprefix("/v1")
            for k, v in chemins.items()
            if "get" in v and "{" not in k and k.startswith("/v1/admin")
        ]:
            x = await admin.appel("GET", r)
            if 400 <= x.status_code < 500 and x.status_code not in (400, 422, 424):
                ecart("admin", f"GET {r} → {x.status_code} {x.text[:200]}")
    if not ARGS.garder:

        async def fin(c: Client) -> None:
            async with c.etape("tout_supprimer"):
                await c.tout_supprimer()

        await asyncio.gather(*(fin(c) for c in clients if c.esp))
    print(f"\n{len(ECARTS)} écart(s)")
    for x in ECARTS:
        print(" -", x)
    (ETAT / "ecarts.json").write_text(json.dumps(ECARTS, ensure_ascii=False, indent=1))
    return len(ECARTS)


if __name__ == "__main__":
    sys.exit(min(asyncio.run(principal()), 99))
