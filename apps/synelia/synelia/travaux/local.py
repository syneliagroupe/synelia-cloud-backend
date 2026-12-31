"""Worker Local des travaux : poll de la table `travaux`, un seul réplica.

Remplace le `create_task` en processus API (`moteur._executer_detache`) sur dev01
(`SYNELIA_TRAVAUX_WORKER=true`, cf. `docker-compose.dev01.yml`) : un job en vol ne se perd plus
à chaque redéploiement de l'API, il continue dans ce processus séparé.

Un seul réplica : `reprendre_orphelins` suppose qu'un travail `running` sans `attente` dans son
`contexte` n'appartient à personne d'autre — passer à plusieurs réplicas exigerait un bail/
heartbeat par travail, pas fait ici (disproportionné pour ce lab)."""

from __future__ import annotations

import asyncio
import contextlib
import signal
from typing import Any

from sqlalchemy import String, cast, select, update
from synelia_db import rls
from synelia_db.modeles import Travail
from synelia_db.session import fabrique, fermer, initialiser_schema
from synelia_kernel.dates import maintenant
from synelia_kernel.journal import journal

from synelia.travaux import moteur, worker_ctx

log = journal("travaux.local")


async def reprendre_orphelins(session: Any) -> int:
    """Au boot : un travail resté `running` **sans** `attente` dans son contexte a été
    interrompu par un redémarrage du worker précédent — il n'y a qu'un réplica, donc s'il
    redémarre, rien n'exécute plus ce travail. Ne pas le relancer automatiquement (un `vm.resize`
    à moitié fait n'est pas idempotent), sauf si son exécuteur le dit sûr (`reprise_sure`) et au
    plus deux fois : il est peut-être ce qui tue le worker. `contexte` est une colonne JSON (pas JSONB,
    voir `packages/db/synelia_db/modeles/travaux.py`) : le filtre `attente` se fait en Python,
    quelques lignes au plus."""
    lignes = (
        (await session.execute(select(Travail).where(Travail.statut == "running"))).scalars().all()
    )
    n = 0
    for travail in lignes:
        if (travail.contexte or {}).get("attente"):
            continue
        taches = [dict(t) for t in travail.taches or []]
        ex = moteur.executeur_pour(travail.type)
        if ex.reprise_sure and (travail.essai or 0) < 3 and not moteur.annulation_demandee(travail):  # noqa: PLR2004
            for t in taches:
                if t.get("statut") == "running":
                    t["statut"] = "pending"
            travail.taches = taches
            travail.statut = "queued"
            n += 1
            continue
        for t in taches:
            if t.get("statut") == "running":
                t["statut"] = "failed"
                t["message"] = "Interrompu par un redémarrage du worker"
        travail.taches = taches
        index = moteur.point_de_reprise(travail)
        if ex.cree_serveurs:  # `terminer` compte pour une étape de plus
            travail.contexte = {**travail.contexte, "etape_interrompue": index}
        if moteur.annulation_demandee(travail):
            travail.contexte = {**travail.contexte, "compensation_due": True}
        travail.statut = "failed"
        travail.erreur = {
            "message": "Interrompu par un redémarrage du worker",
            "suggestion": "Relancez : la reprise repart de l'étape échouée",
        }
        travail.termine_le = maintenant()
        n += 1
    if n:
        await session.commit()
    return n


async def purger_interrompus() -> int:
    """Supprime les serveurs créés par une étape que la mort du worker a interrompue, sans
    attendre que quelqu'un relance ou annule. Rend le nombre de travaux encore à purger : un
    socle injoignable laisse la marque dans `contexte`, le prochain passage réessaie."""
    async with fabrique()() as session:
        ids = (
            await session.scalars(
                select(Travail.id).where(
                    Travail.statut == "failed",
                    cast(Travail.contexte, String).contains("etape_interrompue"),
                )
            )
        ).all()
    restants = 0
    for id_ in ids:
        try:
            async with fabrique()() as session:
                # Verrou : une relance simultanée attend la fin de la purge.
                travail = await session.get(Travail, id_, with_for_update=True)
                if travail is None or travail.statut != "failed":
                    continue
                jeton = rls.org_id_transaction.set(travail.org_id or "")
                try:
                    await rls.poser(session, travail.org_id)
                    ctx = worker_ctx.contexte_travail(session, travail)
                    await moteur.purger_etape_interrompue(ctx, travail)
                    await session.commit()
                finally:
                    rls.org_id_transaction.reset(jeton)
        except Exception:  # noqa: BLE001
            log.error("travaux.purge_echouee", travail=id_, exc_info=True)
            restants += 1
    return restants


async def purge_des_interrompus(arret: asyncio.Event) -> None:
    """Tâche compagne de `boucle` : au boot, puis toutes les 5 min. Un boot en crée de nouveaux,
    un essai de socle dont le nettoyage a échoué aussi."""
    while not arret.is_set():
        try:
            await purger_interrompus()
        except Exception:  # noqa: BLE001
            log.error("travaux.purge_echouee", exc_info=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(arret.wait(), timeout=300)


async def reclamer(session: Any, n: int) -> list[str]:
    """Réclamation atomique de `n` travaux `queued` au plus, sans `SKIP LOCKED` (le plus ancien
    d'abord) : chaque id est basculé `running` par un `UPDATE ... WHERE statut='queued'`
    conditionnel — un seul worker peut gagner cette course, même si deux réclament en même
    temps. SQLite la supporte aussi (utilisé par les tests)."""
    ids = (
        (
            await session.execute(
                select(Travail.id)
                .where(Travail.statut == "queued")
                .order_by(Travail.started_at)
                .limit(n)
            )
        )
        .scalars()
        .all()
    )
    reclames: list[str] = []
    for id_ in ids:
        resultat = await session.execute(
            update(Travail)
            .where(Travail.id == id_, Travail.statut == "queued")
            .values(statut="running")
            .returning(Travail.id)
        )
        if resultat.first() is not None:
            reclames.append(id_)
    if reclames:
        await session.commit()
    else:
        await session.rollback()
    return reclames


async def executer_un(travail_id: str) -> None:
    """Exécute un travail déjà réclamé (`statut='running'`), dans sa propre session — le worker
    peut réclamer plusieurs travaux en parallèle (`boucle`), chacun avec sa connexion."""
    await worker_ctx.executer_depuis_worker(travail_id)


async def boucle(arret: asyncio.Event, concurrence: int = 8, intervalle_s: float = 1.0) -> None:
    semaphore = asyncio.Semaphore(concurrence)
    en_cours: set[asyncio.Task[None]] = set()

    async def _avec_semaphore(travail_id: str) -> None:
        async with semaphore:
            await executer_un(travail_id)

    while not arret.is_set():
        en_cours = {t for t in en_cours if not t.done()}
        slots_libres = concurrence - len(en_cours)
        if slots_libres > 0:
            try:
                async with fabrique()() as session:
                    ids = await reclamer(session, slots_libres)
            except Exception:  # noqa: BLE001
                # Base injoignable un instant : sortir d'ici tuerait les travaux en vol.
                log.error("travaux.reclamation_echouee", exc_info=True)
                ids = []
            for travail_id in ids:
                en_cours.add(asyncio.create_task(_avec_semaphore(travail_id)))
        try:
            await asyncio.wait_for(arret.wait(), timeout=intervalle_s)
        except TimeoutError:
            pass
    # Arrêt demandé (SIGTERM/SIGINT) : cesse de réclamer, laisse jusqu'à 55 s aux travaux en
    # vol pour finir — `stop_grace_period: 60s` côté compose (docker-compose.dev01.yml). Ceux
    # qui n'ont pas fini sont tués avec le processus ; `reprendre_orphelins` les marquera
    # `failed` au prochain boot (comportement documenté, préférable à la perte silencieuse
    # d'aujourd'hui).
    if en_cours:
        await asyncio.wait(en_cours, timeout=55)


async def ancrage_quotidien(arret: asyncio.Event) -> None:
    """Tâche compagne de `boucle` : ancrage quotidien du journal d'audit (`synelia.audit.ancrer`,
    §3 de `docs/PLAN-ARCHITECTURE-SUITE.md`) — une fois au boot du worker, puis toutes les 24 h.
    Best-effort de bout en bout : une exception ici (Postgres, SMTP…) est journalisée mais
    n'arrête jamais le worker — le poll des travaux (`boucle`) continue indépendamment."""
    from synelia.audit import ancrer

    while not arret.is_set():
        try:
            async with fabrique()() as session:
                await ancrer(session)
        except Exception:  # noqa: BLE001
            log.error("audit.ancrage_echoue", exc_info=True)
        try:
            await asyncio.wait_for(arret.wait(), timeout=24 * 3600)
        except TimeoutError:
            pass


async def demarrer() -> None:
    """Point d'entrée : `synelia worker` sans `SYNELIA_TEMPORAL_ADRESSE` (voir `__main__.py`)."""
    from synelia.app import routeurs_modules
    from synelia.planification import horloge

    routeurs_modules()  # importe les modules → enregistre les exécuteurs (_EXECUTEURS)
    await initialiser_schema()  # sûr : verrou pg_advisory_xact_lock (session.py, étape 1.1)
    async with fabrique()() as session:
        n = await reprendre_orphelins(session)
    log.info("worker.demarre")
    log.info("travaux.orphelins", n=n)

    arret = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, arret.set)

    compagnes = [
        asyncio.create_task(ancrage_quotidien(arret)),
        asyncio.create_task(horloge(arret)),
        asyncio.create_task(purge_des_interrompus(arret)),
    ]
    try:
        await boucle(arret)
    finally:
        for tache in compagnes:
            tache.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await tache
    await fermer()
