"""Métrologie : usage horaire → consommation journalière → montant FCFA.

Couvre les ressources réellement provisionnées côté OpenStack cette session : les VM d'un
Espace Cloud (`vm`), les volumes Cinder qui leur sont attachés (`volume` — stockage distinct du
disque racine des VM, jamais compté ailleurs), les Load Balancers Octavia (`load_balancer` —
tarif plat, pas d'usage horaire mesurable), les VM d'hébergement Web Cloud (`web_hebergement`)
et de projet dédié, hors du dépôt `vm`, les Drive au siège souscrit et les messageries à la boîte.
Domaines et certificats se paient à l'année, hors métrologie : `achats.py`.

Relevé mais pas facturé, faute d'un prix arrêté (`nonFacture`) : le trafic sortant. Les quantités
sont gardées pour pouvoir les chiffrer le jour où le prix existe."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db import rls
from synelia_db.modeles import Organisation, Ressource, Travail
from synelia_kernel.dates import depuis_iso
from synelia_kernel.journal import journal

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.travaux import Executeur, executeur

log = journal("metrologie")

# Grille unique (FCFA HT / mois) : gabarits VM du catalogue, projets, simulateur, métrologie et
# facture en dérivent : le catalogue annonce ce que la facture demande.
PRIX = {
    "vcpu_mois": 6500,
    "ram_go_mois": 1400,
    "stockage_go_mois": 5.4,
    "ip_publique_mois": 3500,
    "lb_mois": 18000,
    "k8s_controle_mois": 18000,
    "k8s_controle_ha_mois": 62000,
}

# Stockage bloc par classe (FCFA / Go / mois) ; NVMe est le tarif de référence `stockage_go_mois`.
PRIX_CLASSE_GO = {"nvme": 5.4, "ssd": 3.2, "hdd": 1.1, "archive": 0.32}

# Tarif provisoire des bases managées, en multiple du prix d'une VM de même taille : 1 = le même
# prix, 1.3 = 30 % de plus, 0 = offertes. Facture, consommation et estimation en découlent.
COEF_BASE = 1.0

# Facturés au prix affiché à la commande ; `False` offre le produit dès la prochaine facture (la
# messagerie, elle, dès le relevé suivant). Le stockage objet n'y est pas : la commande n'affiche
# aucun prix.
PRODUITS_FACTURES = {"messagerie": True, "domaine": True, "certificat": True}


def mensuel(vcpu: float, ram_go: float, disque_go: float = 0) -> int:
    """Prix mensuel HT d'une enveloppe de calcul : l'unique formule vCPU + RAM + disque."""
    return round(
        vcpu * PRIX["vcpu_mois"]
        + ram_go * PRIX["ram_go_mois"]
        + disque_go * PRIX["stockage_go_mois"]
    )


def prix_gabarit(g: dict[str, Any]) -> int:
    return mensuel(g["vcpu"], g["ramGo"], g["diskGo"])


def _poste(
    espace: str | None,
    site: str | None,
    application: str | None,
    *,
    vcpu: float = 0,
    ram: float = 0,
    go: float = 0,
    reseau: int = 0,
    forfait: int = 0,
    prix_go: float | None = None,
) -> dict[str, Any]:
    return {
        "espace": espace,
        "site": site,
        "application": application,
        "vcpu": vcpu,
        "ram": ram,
        "go": go,
        "Calcul": mensuel(vcpu, ram) + forfait,
        "Stockage": round(go * prix_go) if prix_go is not None else mensuel(0, 0, go),
        "Réseau": reseau,
    }


def poste_base(
    palier: str, go: float, instances: int = 1, *, espace: str | None = None, nom: str | None = None
) -> dict[str, Any]:
    """Une base managée et ses réplicas : autant de VM à la taille du palier."""
    from synelia.modules.bases.service import PALIERS, exiger_palier

    exiger_palier(palier)
    vcpu, ram = PALIERS[palier]
    p = _poste(espace, None, nom, vcpu=vcpu, ram=ram, go=go)
    for k in ("vcpu", "ram", "go"):
        p[k] *= instances
    for k in ("Calcul", "Stockage"):
        p[k] = round(p[k] * instances * COEF_BASE)
    return p


async def postes(ctx: Contexte, espace_id: str | None = None) -> list[dict[str, Any]]:
    """Coût mensuel de tout ce qui tourne, par poste (espace, site, application) et par famille
    (Calcul / Stockage / Réseau) : l'unique source de la consommation et de la ventilation."""
    # Imports tardifs : `projets.router` importe cette grille.
    from synelia.modules.kubernetes.service import depot_cluster, depot_pool, taille_pool
    from synelia.modules.projets.service import depot_projet, depot_service, machine_projet

    def dans(eid: str | None) -> bool:
        return espace_id is None or eid == espace_id

    res: list[dict[str, Any]] = []
    for v in await Depot("vm", m.Vm).tous(
        ctx, filtre=lambda v: dans(v.espaceId) and v.statut != "error"
    ):
        ips = sum(1 for ip in v.ips if ip.type == "publique")
        res.append(
            _poste(
                v.espaceId,
                v.site,
                v.applicationNom or v.applicationId,
                vcpu=v.vcpu,
                ram=v.ramGo,
                go=v.diskGo,
                reseau=ips * PRIX["ip_publique_mois"],
            )
        )
    for vol in await Depot("volume", m.Volume).tous(ctx, filtre=lambda x: dans(x.espaceId)):
        res.append(
            _poste(
                vol.espaceId,
                None,
                None,
                go=vol.tailleGo,
                prix_go=PRIX_CLASSE_GO.get(vol.classe, PRIX["stockage_go_mois"]),
            )
        )
    for lb in await Depot("load_balancer", m.LoadBalancer).tous(
        ctx, filtre=lambda x: dans(x.espaceId)
    ):
        res.append(_poste(lb.espaceId, None, None, reseau=PRIX["lb_mois"]))

    # En service seulement : une base sans adresse n'a pas encore de VM.
    for r in await Depot("base_managee", m.BaseManagee).lignes(ctx):
        b = m.BaseManagee.model_validate(r.donnees)
        if not (dans(b.espaceId) and b.host):
            continue
        palier = b.palier
        if "gestion" not in (r.secrets or {}):
            # Base d'avant `gabarit_pour_palier` exact : s1 et s2 partageaient une machine, tous
            # les autres une seconde. Même machine, même prix : celui du plus petit des deux lots.
            palier = "s1" if palier in ("s1", "s2") else "m1"
        res.append(poste_base(palier, b.tailleGo, 1 + b.replicas, espace=b.espaceId, nom=b.nom))

    for c in await depot_cluster.tous(
        ctx, filtre=lambda c: dans(c.espaceId) and c.statut != "provisioning"
    ):
        cp = PRIX["k8s_controle_ha_mois" if c.controlPlane.mode == "ha" else "k8s_controle_mois"]
        res.append(_poste(c.espaceId, None, c.nom, forfait=cp))
        for pool in await depot_pool.tous(ctx, parent_id=c.id):
            vcpu, ram, disque = taille_pool(pool.flavor) or (2, 4, None)
            n = pool.nodes
            res.append(
                _poste(
                    c.espaceId,
                    None,
                    c.nom,
                    vcpu=n * vcpu,
                    ram=n * ram,
                    go=n * (pool.diskGo or disque or 40),
                )
            )

    # Web Cloud : pas de VM dans un Espace Cloud.
    if espace_id is None:
        for h in await Depot("web_hebergement", m.Hebergement).tous(ctx):
            res.append(
                _poste(
                    None,
                    None,
                    "Web Cloud",
                    vcpu=h.serveur.vcpu,
                    ram=h.serveur.ramGo,
                    go=h.serveur.diskGo,
                )
            )
        # Au siège, comme à la commande : le Drive tourne sur le VPS du client, compté ci-dessus.
        for d in await Depot("web_drive", m.Drive).tous(ctx, filtre=lambda d: d.actif):
            res.append(_poste(None, None, "Web Cloud", forfait=d.prixSiege * d.sieges.souscrits))
        if PRODUITS_FACTURES["messagerie"]:
            for b in await Depot("web_messagerie", m.Messagerie).tous(
                ctx, filtre=lambda b: b.actif
            ):
                res.append(_poste(None, None, "Web Cloud", forfait=b.prixSiege * len(b.boites)))
    # Services PaaS : ils tournent dans le cluster partagé, mais se facturent à l'Espace du projet.
    # Sur une VM dédiée, la machine se paie dès sa création et ses services n'ajoutent rien.
    projets = {p.id: p for p in await depot_projet.tous(ctx)}
    for p in projets.values():
        if dans(p.espaceId) and (machine := await machine_projet(ctx, p)):
            vcpu, ram, disque = machine
            res.append(_poste(p.espaceId, None, p.nom, vcpu=vcpu, ram=ram, go=disque))
    for s in await depot_service.tous(ctx, filtre=lambda s: s.statut in ("running", "degraded")):
        p = projets.get(s.projetId)
        if p is None or p.cible == "vm" or not dans(p.espaceId):
            continue
        res.append(
            _poste(
                p.espaceId,
                None,
                p.nom,
                vcpu=s.ressources.cpu,
                ram=s.ressources.ramMo / 1024,
                go=s.ressources.diskGo,
            )
        )
    return res


TYPE_RELEVE = "releve_usage"
TYPE_TRAFIC = "releve_trafic"
TYPE_COMPTEURS = "compteurs_trafic"
FAMILLES = ("Calcul", "Stockage", "Réseau")
AXES = ("espace", "site", "application")
_MESURES = ("vcpu", "ram", "go", *FAMILLES)
BUDGET_TRAFIC_S = 240  # lire les compteurs ne retient pas le worker plus longtemps
BUDGET_TRAFIC_ORG_S = 60


def _cumul(
    lignes: Iterable[dict[str, Any]], cles: Sequence[str], mesures: Sequence[str]
) -> list[dict[str, Any]]:
    """Une ligne par combinaison de `cles`, `mesures` additionnées."""
    res: dict[tuple[Any, ...], dict[str, Any]] = {}
    for ligne in lignes:
        cle = tuple(ligne[k] for k in cles)
        r = res.setdefault(
            cle, {**dict(zip(cles, cle, strict=True)), **dict.fromkeys(mesures, 0.0)}
        )
        for k in mesures:
            r[k] += ligne[k]
    return list(res.values())


def _somme(lignes: Iterable[dict[str, Any]]) -> dict[str, float]:
    return next(iter(_cumul(lignes, (), _MESURES)), dict.fromkeys(_MESURES, 0.0))


async def _ligne(ctx: Contexte, org_id: str, type_: str, nom: str) -> Ressource:
    """La ligne de relevé `nom` de l'organisation, verrouillée ; créée vide au besoin."""
    id_ = str(uuid5(NAMESPACE_URL, f"synelia:{type_}:{org_id}:{nom}"))
    r = await ctx.session.get(Ressource, id_, with_for_update=True, populate_existing=True)
    if r is None:
        r = Ressource(id=id_, org_id=org_id, type=type_, nom=nom, donnees={})
        ctx.session.add(r)
    return r


@executeur("metrologie.releve")
class ExecuteurReleve(Executeur):
    """Relevé horaire : une ligne par organisation et par jour, qui cumule les heures relevées.
    Sans lui, un mois se facture sur le parc présent le jour du calcul."""

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        from synelia.modules.organisations.service import contexte_pour

        quand = depuis_iso(travail.contexte["echeance"])
        echecs = 0
        async with rls.sans_org(ctx.session):
            org_ids = list((await ctx.session.execute(select(Organisation.id))).scalars().all())
            for org_id in org_ids:
                try:
                    async with ctx.session.begin_nested():
                        await self._relever(ctx, contexte_pour(ctx, org_id), org_id, quand)
                except Exception:  # noqa: BLE001 — une organisation illisible ne prive pas les autres
                    log.error("metrologie.releve_echoue", org=org_id, exc_info=True)
                    echecs += 1
                await ctx.session.commit()
            # Après l'usage, qui ne dépend d'aucun socle. Un trafic non lu n'est pas un échec : les
            # compteurs sont cumulés, le passage suivant le rattrape.
            fin = time.monotonic() + BUDGET_TRAFIC_S
            random.shuffle(org_ids)  # si le temps manque, ce ne sont pas toujours les mêmes
            for org_id in org_ids:
                if time.monotonic() > fin:
                    log.warning("metrologie.trafic_ecourte")
                    break
                try:
                    async with ctx.session.begin_nested():
                        await self._relever_trafic(ctx, contexte_pour(ctx, org_id), org_id, quand)
                except Exception:  # noqa: BLE001
                    log.warning("metrologie.trafic_non_lu", org=org_id, exc_info=True)
                await ctx.session.commit()
        if echecs:
            raise RuntimeError(f"{echecs} organisation(s) non relevée(s)")

    async def _relever(
        self, ctx: Contexte, ctx_org: Contexte, org_id: str, quand: datetime
    ) -> None:
        r = await _ligne(ctx, org_id, TYPE_RELEVE, quand.date().isoformat())
        heures = r.donnees.get("heures", [])
        if quand.hour in heures:
            return
        r.donnees = {
            "heures": [*heures, quand.hour],
            "postes": _cumul(
                [*r.donnees.get("postes", []), *await postes(ctx_org)], AXES, _MESURES
            ),
        }

    async def _relever_trafic(
        self, ctx: Contexte, ctx_org: Contexte, org_id: str, quand: datetime
    ) -> None:
        """Octets envoyés par les VM depuis le passage précédent, trafic privé compris : aucun des
        deux socles ne distingue ce qui part vers Internet.

        ponytail: ce qu'une VM envoie avant son premier relevé, ou entre le dernier et son
        extinction, n'est pas compté ; compter à la passerelle si ce trafic se facture un jour."""
        from synelia.modules.observabilite import mesures

        vms = await mesures.lignes(ctx_org, Ressource.type == "vm")
        if not vms:
            return
        compteurs = await _ligne(ctx, org_id, TYPE_COMPTEURS, "vm")
        lus = await asyncio.wait_for(
            mesures.octets_sortants(await mesures.mesurables(ctx_org, vms)), BUDGET_TRAFIC_ORG_S
        )
        avant = compteurs.donnees
        compteurs.donnees = {
            v.id: n for v in vms if (n := lus.get(v.id, avant.get(v.id))) is not None
        }
        if not lus.keys() & avant.keys():
            return
        # L'heure écoulée, pas celle qui commence : le relevé de minuit appartient à la veille.
        jour = (quand - timedelta(hours=1)).date().isoformat()
        r = await _ligne(ctx, org_id, TYPE_TRAFIC, jour)
        espaces = dict(r.donnees)
        for v in vms:
            if v.id in lus and v.id in avant:
                # Un compteur qui recule repart de zéro : la VM a redémarré.
                n = lus[v.id] - avant[v.id] if lus[v.id] >= avant[v.id] else lus[v.id]
                espaces[v.donnees["espaceId"]] = espaces.get(v.donnees["espaceId"], 0) + n
        r.donnees = espaces


async def _releves(ctx: Contexte, type_: str, debut: date, fin: date) -> dict[str, dict[str, Any]]:
    """Les relevés de chaque jour de [debut, fin[."""
    q = select(Ressource).where(
        Ressource.type == type_,
        Ressource.org_id == ctx.org_id,
        Ressource.nom >= debut.isoformat(),
        Ressource.nom < fin.isoformat(),
    )
    return {r.nom or "": r.donnees for r in (await ctx.session.execute(q)).scalars()}


async def consommation(
    ctx: Contexte, periode: str, espace_id: str | None = None, *, depuis: date | None = None
) -> dict[str, Any]:
    """Usage jour par jour. Chaque jour vaut la moyenne de ses relevés ; à défaut le dernier jour
    relevé du mois, et sans aucun relevé antérieur le parc présent. `depuis` : rien avant."""
    annee, mois = (int(x) for x in periode.split("-")[:2])
    debut = date(annee, mois, 1)
    fin = (debut.replace(day=28) + timedelta(days=4)).replace(day=1)
    jours_mois = (fin - debut).days
    aujourdhui = date.today()
    if espace_id is not None:
        espace = await Depot("espace", m.EspaceCloud).obtenir(ctx, espace_id)
        depuis = espace.createdAt.date()

    def du_perimetre(lignes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [x for x in lignes if espace_id is None or x["espace"] == espace_id]

    usage = _cumul(await postes(ctx, espace_id), AXES, _MESURES)
    releves = await _releves(ctx, TYPE_RELEVE, debut, fin)
    trafic = await _releves(ctx, TYPE_TRAFIC, debut, fin)
    cumul: list[dict[str, Any]] = []

    jours = []
    j = debut
    while j < fin and j <= aujourdhui:
        if r := releves.get(j.isoformat()):
            n = len(r["heures"])
            usage = [{**p, **{k: p[k] / n for k in _MESURES}} for p in du_perimetre(r["postes"])]
        # Pas encore créé ce jour-là : pas de fabrication d'usage.
        du_jour = [] if depuis is not None and j < depuis else usage
        cumul = _cumul([*cumul, *du_jour], AXES, _MESURES)
        u = _somme(du_jour)
        octets = trafic.get(j.isoformat())
        jours.append(
            {
                "date": j,
                "vcpuHeures": round(u["vcpu"] * 24, 1),
                "ramGoHeures": round(u["ram"] * 24, 1),
                "stockageToJour": round(u["go"] / 1024, 3),
                # Absent plutôt que zéro quand rien n'a été mesuré.
                "egressGo": None
                if octets is None
                else round(
                    sum(v for e, v in octets.items() if espace_id is None or e == espace_id) / 1e9,
                    3,
                ),
                "montant": round(sum(u[f] for f in FAMILLES) / jours_mois),
            }
        )
        j += timedelta(days=1)
    total = sum(x["montant"] for x in jours)
    nb = max(1, len(jours))
    prevision = int(total / nb * jours_mois)
    mesures = [x["egressGo"] for x in jours if x["egressGo"] is not None]
    return {
        "periode": periode,
        "jours": jours,
        "postes": cumul,
        "nonFacture": {"traficSortantGo": round(sum(mesures), 3) if mesures else None},
        "total": total,
        "prevision": prevision,
        "totalMoisPrecedent": 0,
    }


async def ventilation(ctx: Contexte, axe: str, periode: str) -> dict[str, float]:
    """Montant du mois entier (`prevision`) réparti par libellé, au prorata de l'usage relevé."""
    cons = await consommation(ctx, periode)
    # Espaces supprimés compris : ce qu'ils ont consommé dans le mois garde son nom.
    espaces = await Depot("espace", m.EspaceCloud).lignes(ctx, inclure_supprimes=True)
    codes = {e.id: e.donnees.get("code") for e in espaces}
    parts: dict[str, float] = {}
    for p in cons["postes"]:
        if axe == "famille":
            montants = {f: p[f] for f in FAMILLES}
        else:
            nom = (
                p[axe]
                if axe in ("application", "site")
                else codes.get(p["espace"]) or p["espace"] or p["application"]
            )
            montants = {nom or "Général": sum(p[f] for f in FAMILLES)}
        for label, v in montants.items():
            parts[label] = parts.get(label, 0) + v
    base = sum(parts.values())
    return {k: cons["prevision"] * v / base if base else 0 for k, v in parts.items()}
