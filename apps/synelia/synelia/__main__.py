"""CLI : `synelia api|worker|planification|contrat|amorcer|seed`."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import typer

cli = typer.Typer(help="Synelia Cloud — backend", no_args_is_help=True)
contrat = typer.Typer(help="Contrat OpenAPI : synchronisation et couverture")
cli.add_typer(contrat, name="contrat")
seed = typer.Typer(help="Amorçage ciblé (pool Web Cloud partagé, etc.)")
cli.add_typer(seed, name="seed")

RACINE = Path(__file__).resolve().parents[3]


@cli.command()
def api(
    hote: str = "0.0.0.0",
    port: int = int(os.environ.get("PORT", "4000")),
    rechargement: bool = False,
    travailleurs: int = int(os.environ.get("SYNELIA_API_WORKERS", "1")),
) -> None:
    """Sert l'API (uvicorn). `SYNELIA_API_WORKERS` (défaut 1) : au-delà de 1, chaque worker
    uvicorn a son propre pool SQLAlchemy, seau de limitation de débit (`deps/limitation.py`) et
    quota IA en mémoire (`modules/ia_agents/cles.py`) — voir étape 1.7 de
    docs/PLAN-ARCHITECTURE-SUITE.md. Après (c) du plan (le worker des travaux séparé) : avant,
    plusieurs workers auraient multiplié les jobs orphelins à chaque redéploiement."""
    import uvicorn

    if rechargement and travailleurs > 1:
        raise typer.BadParameter(
            "--rechargement et plusieurs travailleurs sont incompatibles (uvicorn)."
        )
    uvicorn.run(
        "synelia.asgi:app",
        host=hote,
        port=port,
        reload=rechargement,
        factory=False,
        workers=travailleurs,
    )


@cli.command()
def worker() -> None:
    """Worker des travaux : Temporal si `SYNELIA_TEMPORAL_ADRESSE`, sinon moteur Local (poll de
    `travaux`, cf. `synelia.travaux.local`) — dev01 (`docker-compose.dev01.yml`, service
    `worker`). Même façade CLI, deux moteurs : le module `synelia.travaux.moteur` le promet déjà
    (`MoteurLocal`/`MoteurTemporal`)."""
    from synelia_kernel.config import reglages

    if reglages().temporal_adresse:

        async def _run_temporal() -> None:
            from temporalio.client import Client
            from temporalio.worker import Worker

            from synelia.app import routeurs_modules
            from synelia.planification import horloge
            from synelia.travaux import temporal

            routeurs_modules()  # importe les modules → enregistre les exécuteurs
            r = reglages()
            client = await Client.connect(
                r.temporal_adresse or "localhost:7233", namespace=r.temporal_espace
            )
            wfs, acts = temporal.definitions()
            w = Worker(client, task_queue=temporal.FILE, workflows=wfs, activities=acts)
            typer.echo(f"worker sur {temporal.FILE} ({r.temporal_adresse})")
            tache_horloge = asyncio.create_task(horloge(asyncio.Event()))
            try:
                await w.run()
            finally:
                tache_horloge.cancel()

        asyncio.run(_run_temporal())
        return

    from synelia.travaux import local

    asyncio.run(local.demarrer())


@cli.command("relais-smtp")
def relais_smtp() -> None:
    """Relais SMTP réel (module web_smtp) : AUTH + quota + relais vers l'amont sur le port 587."""
    from synelia.relais_smtp import demarrer

    demarrer()


@cli.command()
def planification(le: str = "") -> None:
    """Aperçu des tâches planifiées, sans rien écrire ni envoyer : prochaines échéances, factures
    et relances que l'horloge de `synelia worker` produirait. `--le 2027-01-01` pour une autre date."""
    from synelia_kernel.dates import depuis_iso, maintenant

    from synelia.app import routeurs_modules
    from synelia.planification import apercu

    routeurs_modules()
    for ligne in asyncio.run(apercu(depuis_iso(le) if le else maintenant())):
        typer.echo(ligne)


@cli.command()
def amorcer() -> None:
    """Crée les tables manquantes et les données d'amorçage."""

    async def _run() -> None:
        from synelia_db.session import initialiser_schema

        from synelia import amorcage

        await initialiser_schema()
        await amorcage.amorcer()

    asyncio.run(_run())
    typer.echo("amorçage terminé")


@seed.command("zone-vps")
def seed_zone_vps() -> None:
    """Pool Web Cloud partagé : espace `vps-zone`, réseau OpenStack, LB Octavia, clé SSH zone.

    Prérequis : `SYNELIA_FOURNISSEUR=openstack`, credentials plateforme, `SYNELIA_VPS_ZONE_ORG_ID`
    (org admin existante). Optionnel : `SYNELIA_VPS_ZONE_ESPACE_ID` (sinon id stable par défaut).
    Sur lab Octavia instable, arrêter `octavia_worker`/`octavia_housekeeping` le temps du seed LB
    (cf. docs/runbooks/lab-openstack.md)."""

    async def _run() -> None:
        from synelia_db.session import fabrique, initialiser_schema

        from synelia.modules.espaces.service import semer_zone_vps_hebergement

        await initialiser_schema()
        async with fabrique()() as session:
            info = await semer_zone_vps_hebergement(session)
            await session.commit()
        return info

    info = asyncio.run(_run())
    typer.echo("zone VPS partagée (seed) terminée")
    if info.get("lb_id"):
        typer.echo("Ajoutez ou vérifiez dans .env :")
        typer.echo(f"  SYNELIA_VPS_ZONE_ESPACE_ID={info.get('espace_id', '')}")
        typer.echo(f"  SYNELIA_VPS_ZONE_LB_ID={info.get('lb_id', '')}")
        if info.get("lb_listener_id"):
            typer.echo(f"  SYNELIA_VPS_ZONE_LB_LISTENER_ID={info.get('lb_listener_id')}")


@contrat.command("sync")
def contrat_sync(frontend: str = "../synelia-cloud") -> None:
    """Copie openapi.json, RBAC, workflows, configurations depuis le frontend ; régénère les modèles."""
    subprocess.run(
        [sys.executable, str(RACINE / "tools" / "contrat_sync.py"), frontend], check=True
    )


@contrat.command("diff")
def contrat_diff(strict: bool = False) -> None:
    """Couverture : opérations du contrat présentes dans l'application."""
    from tools_diff import executer  # type: ignore[import-not-found]

    raise SystemExit(executer(strict))


@cli.command("capacites")
def capacites() -> None:
    """Affiche le registre des capacités amont (registre_capacites.REGISTRE)."""
    from synelia_openstack.registre_capacites import REGISTRE

    # ANSI minimal — vert reel, jaune simule, cyan persiste, rouge maquette
    couleurs = {
        "reel": "\x1b[32m",
        "simule": "\x1b[33m",
        "persiste": "\x1b[36m",
        "maquette": "\x1b[31m",
    }
    reset = "\x1b[0m"
    typer.echo(f"{'id':<26} {'etat':<9} {'gate':<28} {'detail'}")
    typer.echo("-" * 90)
    for c in REGISTRE:
        col = couleurs.get(c.etat, "")
        gate = c.env_gate or "—"
        typer.echo(f"{c.id:<26} {col}{c.etat:<9}{reset} {gate:<28} {c.detail or ''}")


def main() -> None:
    sys.path.insert(0, str(RACINE / "tools"))
    cli()


if __name__ == "__main__":
    main()
