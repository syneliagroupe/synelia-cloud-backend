"""Ce que mesure chaque ressource d'une organisation : une cible, ses séries, son dernier relevé.

Une ressource est toujours lue dans l'organisation de l'appelant, puis interrogée par son
identifiant : aucune requête ne porte sur la plateforme entière."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db.modeles import Ressource
from synelia_fournisseurs import PiloteMetriques, SpecMesure
from synelia_fournisseurs.metriques import FENETRES, Points
from synelia_kernel import erreurs
from synelia_kernel.chiffrement import dechiffrer
from synelia_kernel.dates import maintenant
from synelia_kernel.journal import journal
from synelia_openstack import fournisseur
from synelia_openstack.compute import GABARITS
from synelia_openstack.victoria import VictoriaReel, VictoriaSimule

from synelia.cibles import pilote_espace_si
from synelia.deps.contexte import Contexte

log = journal("mesures")

# type de ressource -> (métrique, unité) servies, dans l'ordre d'affichage.
SERIES: dict[str, tuple[tuple[str, str], ...]] = {
    "vm": (("cpu", "%"), ("ram", "%"), ("disque", "Go"), ("reseau_entrant", "Mo/s")),
    "base_managee": (("cpu", "%"), ("ram", "Go"), ("disque", "Go"), ("connexions", "conn")),
    "load_balancer": (
        ("rps", "req/s"),
        ("latence_p95", "ms"),
        ("erreurs_5xx", "err/min"),
        ("connexions", "conn"),
        ("reseau_entrant", "Mo/s"),
    ),
    "projet_service": (("cpu", "%"), ("ram", "Mo"), ("reseau_entrant", "Mo/s")),
}
_SERIE_VICTORIA = "synelia_ressource"
_SIMULTANES = 8


@dataclass
class Mesurable:
    id: str
    type: str
    nom: str
    spec: SpecMesure
    pilote: Any = None  # Asynchrone[PiloteMetriques], ou `None` : socle sans mesure
    capacites: dict[str, float] = field(default_factory=dict)  # en Go, pour `ram` et `disque`
    promql: dict[str, str] = field(default_factory=dict)  # conteneurs du cluster PaaS

    @property
    def portee(self) -> set[str]:
        """Les métriques que ce socle sait vraiment mesurer pour cette ressource."""
        mesurees = set(self.promql)
        if self.pilote is not None:
            mesurees |= self.pilote.portees.get(self.spec.genre, frozenset())
        return mesurees & {k for k, _ in SERIES[self.type]}

    def convertir(self, metrique: str, valeur: float, unite: str) -> float:
        """Les pilotes parlent en % ; le contrat affiche certaines jauges en Go ou en Mo."""
        if unite == "Go" and metrique in self.capacites:
            return valeur / 100 * self.capacites[metrique]
        if unite == "Mo" and metrique in self.capacites:
            return valeur / 100 * self.capacites[metrique] * 1024
        return valeur


def victoria() -> VictoriaSimule:
    return fournisseur(VictoriaSimule, VictoriaReel)


async def lignes(ctx: Contexte, *criteres: Any) -> list[Ressource]:
    q = select(Ressource).where(
        Ressource.org_id == ctx.org_id,
        Ressource.type.in_(SERIES),
        Ressource.supprime_le.is_(None),
        *criteres,
    )
    return list((await ctx.session.execute(q.order_by(Ressource.nom))).scalars().all())


async def mesurable(
    ctx: Contexte, r: Ressource, pilotes: dict[str, Any] | None = None
) -> Mesurable:
    """`pilotes` : mémoire par Espace, pour ne pas relire son placement à chaque ressource."""
    pilotes = {} if pilotes is None else pilotes
    d = r.donnees
    espace_id = d.get("espaceId")
    promql: dict[str, str] = {}
    if r.type == "vm":
        spec = SpecMesure("vm", _secret(r, "serveur_id"), d["vcpu"], d["statut"] == "running")
        capacites = {"ram": d["ramGo"], "disque": d["diskGo"]}
    elif r.type == "base_managee":
        from synelia.modules.bases.service import _GABARIT_SIMULE_PAR_PALIER

        nom = _GABARIT_SIMULE_PAR_PALIER.get(d["palier"], "g1.medium")
        g = next(g for g in GABARITS if g["id"] == nom)
        spec = SpecMesure("vm", _secret(r, "serveur_id"), g["vcpu"])
        capacites = {"ram": g["ramGo"], "disque": d["tailleGo"]}
    elif r.type == "load_balancer":
        spec = SpecMesure("lb", _secret(r, "octavia_lb_id", "lb_vm_id"))
        capacites = {}
    else:
        from synelia.modules.projets import service as projets

        service = projets.depot_service._vers_modele(r)  # noqa: SLF001
        projet = await projets.depot_projet.obtenir(ctx, service.projetId)
        espace_id = projet.espaceId
        spec = SpecMesure("service", r.id, actif=service.statut not in ("stopped", "failed"))
        capacites = {"ram": service.ressources.ramMo / 1024}
        if projet.cible == "k8s" and os.environ.get("SYNELIA_VICTORIAMETRICS_URL"):
            promql = _promql_conteneur(
                projets.namespace_projet(projet),
                projets.nom_k8s_service(service),
                service.ressources,
            )
    if espace_id not in pilotes:
        pilotes[espace_id] = await pilote_espace_si(ctx, espace_id, PiloteMetriques)
    p = pilotes[espace_id]
    if p is not None and not p.est_reel:
        promql = {}
    return Mesurable(r.id, r.type, r.nom or r.id, spec, p, capacites, promql)


async def mesurables(ctx: Contexte, rs: list[Ressource]) -> list[Mesurable]:
    """Une ligne incomplète ou un backend mal déclaré n'écarte que ses propres ressources."""
    pilotes: dict[str, Any] = {}
    res = []
    for r in rs:
        try:
            res.append(await mesurable(ctx, r, pilotes))
        except Exception:  # noqa: BLE001
            log.warning("mesures.ressource_illisible", ressource=r.id, exc_info=True)
    return res


def _secret(r: Ressource, *cles: str) -> str:
    """L'identifiant amont posé à la création ; l'id du portail pour une ligne qui n'en a pas."""
    for cle in cles:
        if (r.secrets or {}).get(cle):
            return dechiffrer(r.secrets[cle])
    return r.id


def _promql_conteneur(namespace: str, nom: str, res: m.Ressources) -> dict[str, str]:
    pods = f'namespace="{namespace}",pod=~"{nom}-.*"'
    q = {
        "reseau_entrant": f"sum(rate(container_network_receive_bytes_total{{{pods}}}[5m])) / 1e6",
    }
    if res.cpu:
        q["cpu"] = (
            f'100 * sum(rate(container_cpu_usage_seconds_total{{{pods},container!=""}}[5m]))'
            f" / {res.cpu}"
        )
    if res.ramMo:
        q["ram"] = (
            f'100 * sum(container_memory_working_set_bytes{{{pods},container!=""}})'
            f" / {res.ramMo * 1024 * 1024}"
        )
    return q


async def releve(c: Mesurable) -> dict[str, float]:
    """Les valeurs du moment ; une métrique que le socle n'a pas rendue est absente."""
    if c.promql:
        noms = sorted(c.promql)
        series = await asyncio.gather(
            *(asyncio.to_thread(victoria().serie, c.promql[k], "24h") for k in noms)
        )
        return {k: s[-1]["valeur"] for k, s in zip(noms, series, strict=True) if s}
    return await c.pilote.releve(c.spec) if c.pilote is not None else {}


async def relever_tous(
    cibles: list[Mesurable], lire: Callable[[Mesurable], Awaitable[Any]] | None = None
) -> dict[str, Any]:
    """Un socle muet prive de mesure ses ressources, pas celles des autres."""
    jetons = asyncio.Semaphore(_SIMULTANES)

    async def un(c: Mesurable) -> Any:
        async with jetons:
            try:
                return await (lire or releve)(c)
            except Exception:  # noqa: BLE001
                return {}

    return dict(
        zip([c.id for c in cibles], await asyncio.gather(*(un(c) for c in cibles)), strict=True)
    )


async def octets_sortants(cibles: list[Mesurable]) -> dict[str, int]:
    """Compteur cumulé d'octets envoyés, pour les ressources dont le socle a répondu."""

    async def lire(c: Mesurable) -> int | None:
        return await c.pilote.octets_sortants(c.spec) if c.pilote is not None else None

    return {k: n for k, n in (await relever_tous(cibles, lire)).items() if isinstance(n, int)}


async def historique(c: Mesurable, fenetre: str) -> dict[str, Points]:
    h = await c.pilote.historique(c.spec, fenetre) if c.pilote is not None else {}
    # Proxmox garde l'historique de la VM, pas celui des requêtes que Traefik y sert.
    manque = c.portee - set(h)
    if h and not manque:
        return h
    if victoria().ecrit():
        requetes = c.promql or {
            k: f'avg_over_time({_SERIE_VICTORIA}{{ressource="{c.id}",metrique="{k}"}}'
            f"[{FENETRES[fenetre][1]}s])"
            for k in manque
        }
        series = await asyncio.gather(
            *(asyncio.to_thread(victoria().serie, q, fenetre) for q in requetes.values())
        )
        h |= {
            k: [(p["ts"].timestamp(), p["valeur"]) for p in s]
            for k, s in zip(requetes, series, strict=True)
            if s
        }
        if not (c.portee | set(c.promql)) - set(h):
            return h
    # Aucun historique : le point du moment vaut mieux qu'une courbe inventée.
    t = maintenant().timestamp()
    return {k: [(t, v)] for k, v in (await releve(c)).items()} | h


async def series(c: Mesurable, fenetre: str | None) -> list[m.Serie]:
    """Toutes les séries du type, sans point quand le socle ne mesure pas la métrique."""
    fen: Any = fenetre if fenetre in FENETRES else "24h"
    h = await historique(c, fen)
    return [
        m.Serie(
            metrique=k,
            unite=unite,
            fenetre=fen,
            points=[
                m.PointSerie(
                    ts=datetime.fromtimestamp(t, tz=UTC), valeur=round(c.convertir(k, x, unite), 2)
                )
                for t, x in h.get(k, [])
            ],
        )
        for k, unite in SERIES[c.type]
    ]


async def series_ressource(
    ctx: Contexte, ressource_id: str, fenetre: str | None, type_: str | None = None
) -> list[m.Serie]:
    trouvees = await lignes(ctx, Ressource.id == ressource_id)
    if not trouvees or (type_ and trouvees[0].type != type_):
        raise erreurs.introuvable("Ressource", ressource_id)
    return await series(await mesurable(ctx, trouvees[0]), fenetre)


async def releve_ressource(ctx: Contexte, ressource_id: str) -> dict[str, float]:
    """Les valeurs du moment, `{}` si le socle ne répond pas : une fiche s'affiche sans elles."""
    c = await mesurable(ctx, (await lignes(ctx, Ressource.id == ressource_id))[0])
    return (await relever_tous([c]))[c.id]


async def conserver(org_id: str, releves: dict[str, dict[str, float]]) -> None:
    """Dépose les relevés dans VictoriaMetrics : l'historique des socles qui n'en ont pas."""
    texte = [
        f'{_SERIE_VICTORIA}{{org="{org_id}",ressource="{rid}",metrique="{k}"}} {v}'
        for rid, valeurs in releves.items()
        for k, v in valeurs.items()
    ]
    await asyncio.to_thread(victoria().ecrire, texte)
