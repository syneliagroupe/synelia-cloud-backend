"""Une ressource de chaque, pour chaque organisation de la démonstration.

Appelé par `synelia.graine` une fois les Espaces posés : aucun écran de la console ni du mobile
ne s'ouvre sur une liste vide, et les tests de bout en bout ont de quoi lire partout. Ce qu'un
socle n'offre pas (`espace.capacites`) n'est pas demandé. Tout passe par l'API publique : une
route qui refuserait sa propre demande fait échouer la graine, donc les tests.

Les domaines sont en `.example` (RFC 2606) : jamais ceux de quelqu'un."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
from synelia_kernel.dates import maintenant

from synelia.demo import DEVIS_A_ACCEPTER

Client = httpx.AsyncClient


@dataclass(frozen=True)
class Profil:
    """Ce qui distingue une organisation de démonstration d'une autre."""

    prefixe: str  # nomme les ressources : `kanga-donnees`
    domaine: str
    projet: str
    contact: str  # titulaire du domaine


async def poser(c: Client, chemin: str, corps: Any = None, methode: str = "POST") -> Any:
    """Appelle la route et attend le travail qu'elle ouvre, s'il y en a un."""
    from synelia.graine import attendre_travail

    r = await c.request(methode, chemin, json=corps)
    if r.is_error:
        raise RuntimeError(f"graine : {methode} {chemin} → {r.status_code} {r.text}")
    rendu = r.json() if r.content else None
    if isinstance(rendu, dict) and "taches" in rendu:
        await attendre_travail(c, rendu)
    return rendu


async def trouver(c: Client, chemin: str, **criteres: str) -> dict:
    """La ressource qu'un travail vient de créer : le contrat n'en rend pas l'identifiant."""
    r = await c.get(chemin, params={"parPage": 200})
    r.raise_for_status()
    corps = r.json()
    for x in corps["donnees"] if isinstance(corps, dict) else corps:
        if all(x.get(k) == v for k, v in criteres.items()):
            return x
    raise RuntimeError(f"graine : {criteres} introuvable dans {chemin}")


async def garnir(c: Client, p: Profil, code_espace: str, nom_vm: str) -> None:
    """Garnit l'organisation de `c`. Sans effet si elle l'est déjà."""
    projets = (await c.get("/projets?parPage=200")).json()["donnees"]
    if any(x["nom"] == p.projet for x in projets):
        return
    espace = await trouver(c, "/espaces", code=code_espace)
    vm = await trouver(c, "/vms", nom=nom_vm)
    await infrastructure(c, p, espace, vm)
    await applications(c, p, espace)
    await web_cloud(c, p, espace["site"])
    await services(c, p, espace["site"])
    await ia(c, p, espace)
    await compte(c, p, espace, vm)


async def infrastructure(c: Client, p: Profil, espace: dict, vm: dict) -> None:
    eid, site, offre = espace["id"], espace["site"], set(espace["capacites"])
    n = p.prefixe

    await poser(c, "/reseaux", {"nom": f"{n}-donnees", "cidr": "10.60.1.0/24", "espaceId": eid})
    await poser(
        c,
        "/groupes-securite",
        {
            "espaceId": eid,
            "nom": f"{n}-web",
            "description": "HTTP et HTTPS depuis Internet",
            "rules": [
                {
                    "id": f"{n}-{port}",
                    "direction": "in",
                    "protocole": "tcp",
                    "ports": port,
                    "cible": "0.0.0.0/0",
                }
                for port in ("80", "443")
            ],
        },
    )
    if "ip_dediee" in offre:
        ip = await poser(c, "/ips", {"espaceId": eid, "site": site})
        await poser(c, f"/ips/{ip['id']}/attachement", {"cibleId": vm["id"]}, "PUT")
    if "instantane" in offre:
        await poser(c, f"/vms/{vm['id']}/instantanes", {"nom": "avant-mise-a-jour"})
    if "volume_detache" in offre:
        await poser(
            c,
            "/volumes",
            {
                "espaceId": eid,
                "nom": f"{n}-donnees",
                "tailleGo": 100,
                "classe": "ssd",
                "attacherA": vm["id"],
            },
        )
        await poser(
            c,
            "/volumes",
            {"espaceId": eid, "nom": f"{n}-archives", "tailleGo": 200, "classe": "hdd"},
        )
    bucket = await poser(
        c,
        "/buckets",
        {
            "espaceId": eid,
            "nom": f"{n}-documents",
            "region": "ABJ",  # le seul site où le stockage objet existe
            "classe": "chaud",
            "versioning": True,
        },
    )
    await poser(
        c,
        "/cles-s3",
        {"nom": f"{n}-applications", "buckets": [bucket["nom"]], "droits": "lecture_ecriture"},
    )
    if "lb" in offre:
        await poser(
            c,
            "/load-balancers",
            {
                "espaceId": eid,
                "nom": f"{n}-frontal",
                "layer": "l7",
                "exposure": "public" if "ip_dediee" in offre else "interne",
                "algo": "round_robin",
                "listeners": [{"protocole": "http", "port": 80}],
                "cibles": [{"targetId": vm["id"], "poids": 1}],
                "healthCheck": {"protocole": "http", "chemin": "/", "codeAttendu": 200},
            },
        )
    if "k8s" in offre:
        await poser(
            c,
            "/kubernetes",
            {
                "espaceId": eid,
                "nom": f"{n}-k8s",
                "version": "1.33.0",
                "site": site,
                "controlPlane": {"mode": "single"},
                "pools": [
                    {"nom": "general", "nodes": 2, "flavor": "g1.medium", "type": "standard"}
                ],
            },
        )
    await poser(
        c,
        "/bases",
        {
            "espaceId": eid,
            "nom": f"{n}-pg",
            "moteur": "postgresql",
            "version": "16",
            "palier": "s1",
            "tailleGo": 20,
        },
    )
    await poser(
        c,
        "/sauvegarde/plans",
        {
            "nom": f"{n}-quotidien",
            # Seul un plan qui vise une machine s'exécute vraiment (`sauvegarde.service`).
            "scope": {"type": "ressource", "valeur": vm["id"]},
            "frequence": "quotidien",
            "mode": "incrementale_complete_hebdo",
            "retentionJours": 30,
            "immutable": True,
            "destinations": [{"type": "local"}, {"type": "autre_site"}],
        },
    )
    plan = await trouver(c, "/sauvegarde/plans", nom=f"{n}-quotidien")
    await poser(c, f"/sauvegarde/plans/{plan['id']}/execution")
    point = await trouver(c, "/sauvegarde/points", planId=plan["id"])
    await poser(
        c,
        "/sauvegarde/restaurations",
        {
            "pointId": point["id"],
            "cible": "origine",
            "granularite": "complete",
            "confirmation": point["resourceNom"],
        },
    )
    await poser(
        c,
        "/pra",
        {
            "nom": f"{n}-continuite",
            "siteSource": site,
            "siteRepli": "GBM" if site == "ABJ" else "ABJ",
            "rpoCibleMin": 60,
            "rtoCibleMin": 240,
            "groupes": [{"ordre": 1, "nom": "Applicatif", "ressources": [vm["id"]]}],
        },
    )
    await poser(
        c,
        "/observabilite/alertes",
        {
            "cible": vm["nom"],
            "metrique": "cpu",
            "seuil": "> 80 % pendant 10 min",
            "canaux": ["email"],
        },
    )


async def applications(c: Client, p: Profil, espace: dict) -> None:
    await poser(
        c,
        "/projets",
        {
            "nom": p.projet,
            "description": "Application de démonstration",
            "espaceId": espace["id"],
            "environnements": ["production", "recette"],
        },
    )
    projet = await trouver(c, "/projets", nom=p.projet)
    pid = projet["id"]
    base = {"environnement": "production"}
    await poser(
        c,
        f"/projets/{pid}/services",
        {
            **base,
            "nom": "web",
            "type": "application",
            "source": {"type": "image", "ref": "nginx:1.29"},
            "portConteneur": 80,
        },
    )
    await poser(
        c,
        f"/projets/{pid}/services",
        {**base, "nom": "base", "type": "base", "moteur": "postgresql", "version": "16"},
    )
    await poser(
        c,
        f"/projets/{pid}/variables",
        {
            "variables": [
                {"cle": "LANGUE", "valeur": "fr", "portee": "runtime"},
                {"cle": "CLE_API", "valeur": "demo", "secret": True, "portee": "runtime"},
            ]
        },
        "PUT",
    )
    # Créer le service l'a déjà déployé une fois, dans l'environnement qui lui appartient.
    service = await trouver(c, f"/projets/{pid}/services", nom="web")
    premier = await trouver(c, "/deploiements", appId=service["id"])
    await poser(
        c,
        "/deploiements",
        {"envId": premier["envId"], "image": "nginx:1.29.1", "message": "Mise à jour"},
    )
    await poser(
        c, "/domaines-applicatifs", {"hote": f"app.{p.domaine}", "serviceId": service["id"]}
    )


async def web_cloud(c: Client, p: Profil, site: str) -> None:
    d = p.domaine
    await poser(
        c,
        "/web/domaines",
        {
            "nom": d,
            "dureeAnnees": 1,
            "renouvellementAuto": True,
            "titulaire": {
                "nom": p.contact,
                "email": f"contact@{d}",
                "telephone": "+2252700000000",
                "adresse": "Plateau",
                "ville": "Abidjan",
                "pays": "CI",
            },
        },
    )
    zone = await poser(c, "/web/dns", {"domaine": d})
    await poser(
        c,
        f"/web/dns/{zone['id']}/enregistrements",
        {"type": "A", "nom": "www", "valeur": "192.0.2.10", "ttl": 3600},
    )
    await poser(c, "/web/hebergements", {"palier": "pro", "site": site, "domaine": d})
    hebergement = (await c.get("/web/hebergements")).json()["donnees"][0]
    await poser(
        c,
        "/web/sites",
        {
            "hebergementId": hebergement["id"],
            "site": {"hote": f"www.{d}", "type": "wordpress", "creerBase": True, "ssl": True},
        },
    )
    await poser(
        c,
        f"/web/hebergements/{hebergement['id']}/taches",
        {"libelle": "Purge du cache", "expression": "0 4 * * *", "commande": "wp cache flush"},
    )
    await poser(
        c,
        f"/web/hebergements/{hebergement['id']}/comptes-fichiers",
        {"utilisateur": "agence", "protocoles": ["sftp"], "racine": "/www"},
    )
    await poser(c, "/web/ssl", {"hote": d, "type": "letsencrypt", "validationDomaine": "dns"})
    await poser(c, "/web/emails", {"domaine": d, "palier": "starter", "boites": 1})
    messagerie = await trouver(c, "/web/emails", domaine=d)
    await poser(
        c,
        f"/web/emails/{messagerie['id']}/boites",
        {"adresse": f"accueil@{d}", "nom": "Accueil", "quotaGo": 5},
    )
    await poser(c, "/web/drive", {"domaine": d, "palier": "starter", "sieges": 5})
    await poser(c, "/web/smtp", {"domainesAutorises": [d], "quotaJour": 1000})
    await poser(c, "/web/smtp/cles", {"nom": f"{p.prefixe}-facturation", "domainesAutorises": [d]})
    await poser(
        c,
        "/web/smtp/webhooks",
        {"url": f"https://app.{d}/webhooks/smtp", "evenements": ["rebond", "plainte"]},
    )


async def services(c: Client, p: Profil, site: str) -> None:
    await poser(
        c,
        "/services",
        {
            "catalogSlug": "visio",
            "nom": f"Visio {p.prefixe}",
            "mode": "mutualise",
            "site": site,
            "palier": "starter",
            "domaine": f"visio.{p.domaine}",
        },
    )


async def ia(c: Client, p: Profil, espace: dict) -> None:
    n, eid = p.prefixe, espace["id"]
    agent = await poser(
        c,
        "/ia/agents",
        {
            "nom": f"Accueil {n}",
            "consigne": "Réponds aux questions courantes, en français, en deux phrases.",
            "espaceId": eid,
            "modele": "z-ai/glm-5.3-flash",
        },
    )
    base = await poser(
        c,
        "/ia/connaissances",
        {
            "nom": f"Procédures {n}",
            "espaceId": eid,
            "source": {"type": "web", "libelle": f"https://www.{p.domaine}/aide"},
        },
    )
    await poser(
        c,
        f"/ia/connaissances/{base['id']}/documents",
        {"nom": "horaires.txt", "texte": "L'accueil est ouvert de 8 h à 18 h, du lundi au samedi."},
    )
    mesures = {"executions24h": 0, "latenceMs": 0, "coutPourMille": 0, "tauxErreurPct": 0}
    await poser(
        c,
        "/ia/flux",
        {
            "nom": f"Demandes {n}",
            "description": "L'agent d'accueil répond à chaque message entrant",
            "espaceId": eid,
            "declencheur": {"type": "message", "libelle": "Message reçu", "detail": "Widget web"},
            "etapes": [
                {
                    "id": "accueil",
                    "type": "agent",
                    "nom": "Répondre",
                    "source": "agent",
                    "detail": agent["nom"],
                    "agentId": agent["id"],
                    **mesures,
                }
            ],
        },
    )
    await poser(c, "/ia/cles", {"nom": f"{n}-site", "espaceId": eid})


async def compte(c: Client, p: Profil, espace: dict, vm: dict) -> None:
    d = p.domaine
    await poser(
        c,
        "/facturation/moyens-paiement",
        {"type": "orange_money", "libelle": "Orange Money", "numero": "0700000000", "defaut": True},
    )
    await poser(
        c, "/invitations", {"email": f"compta@{d}", "role": "billing_manager", "scopeType": "org"}
    )
    await poser(
        c, "/securite/cles-api", {"nom": f"{p.prefixe}-supervision", "portee": ["vm.power"]}
    )
    await poser(
        c,
        "/support/tickets",
        {
            "sujet": f"Augmenter le disque de {vm['nom']}",
            "gravite": "question",
            "contenu": "Peut-on passer à 80 Go sans arrêter la machine ?",
            "ressourcesLiees": [vm["id"]],
        },
    )
    await poser(
        c,
        "/conformite/rapports",
        {"referentiel": "3-2-1", "periode": f"{maintenant():%Y-%m}"},
    )
    # Deux devis attendent l'organisation (`synelia.demo.papiers`) : en accepter un ouvre la
    # souscription.
    devis = await trouver(c, "/facturation/devis", objet=DEVIS_A_ACCEPTER)
    await poser(c, f"/facturation/devis/{devis['id']}/acceptation")
    await poser(c, "/moi/cles-ssh", {"nom": "poste-de-travail", "publique": CLE_SSH})


async def plateforme(c: Client, source: str, cible: str) -> None:
    """Le côté exploitant : ce que seul un compte de l'équipe Synelia voit."""
    if (await c.get("/admin/statut/incidents")).json()["donnees"]:
        return
    dimanche = (maintenant() + timedelta(days=7)).replace(hour=2, minute=0, second=0, microsecond=0)
    fenetre = f"{dimanche:%d/%m/%Y} 02:00-04:00"
    await poser(
        c,
        "/admin/statut/incidents",
        {
            "titre": "Maintenance du stockage objet",
            "gravite": "maintenance",
            "services": ["Stockage objet"],
            "sites": ["ABJ"],
            "message": f"Fenêtre prévue le {fenetre}, sans coupure attendue.",
        },
    )
    await poser(
        c,
        "/public/contact",
        {
            "nom": "Mariam Touré",
            "email": "contact@entreprise.example",
            "organisation": "Entreprise Exemple",
            "sujet": "commercial",
            "message": "Nous cherchons à héberger notre ERP à Abidjan.",
        },
    )
    await poser(
        c,
        "/admin/marketplace/campagnes",
        {
            "nom": "Nextcloud 31",
            "catalogSlug": "drive-pro",
            "versionCible": "31",
            "fenetre": fenetre,
            "strategie": "par_vagues",
        },
    )
    await poser(
        c,
        "/admin/migration/campagnes",
        {
            "nom": "Abidjan vers Grand-Bassam",
            "backendSource": source,
            "backendCible": cible,
            "fenetre": fenetre,
            "notifierClients": True,
        },
    )
    await poser(
        c,
        "/admin/conformite/fenetres-patching",
        {
            "libelle": "Correctifs mensuels des hyperviseurs",
            "perimetre": "Hyperviseurs ABJ",
            "debut": dimanche.isoformat(),
            "dureeMin": 120,
            "recurrence": "mensuelle",
            "impactClient": "Aucun : les machines migrent à chaud.",
        },
    )


# Clé publique d'exemple : sa clé privée n'a pas été conservée.
CLE_SSH = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8g demo"
