"""Tâches planifiées d'un hébergement : un script par tâche sur son serveur, lancé par le `cron` de
l'hôte. Il joue la commande dans le conteneur du site, seul endroit où PHP et les fichiers sont,
et note ce qui s'est passé : c'est ce que la liste rend."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from synelia_contract import modeles as m
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant

from synelia import cron
from synelia.deps.contexte import Contexte
from synelia.modules.web_hebergement import service

RACINE = f"{service._RACINE_DOCKER}/taches"  # noqa: SLF001
DELAI_LECTURE_S = 10


def _fichier_cron(tache_id: str) -> str:
    return f"/etc/cron.d/synelia-{tache_id}"


def script(t: m.TachePlanifieeWeb) -> str:
    """`flock` : une exécution qui dure ne se fait pas doubler. L'utilisateur du serveur web :
    root laisserait des fichiers que le site ne pourrait plus réécrire."""
    f = f"{RACINE}/{t.id}"
    dossier, conteneur = service._RACINE_DOCKER, "site"  # noqa: SLF001
    if t.siteId:
        dossier = f"{service._RACINE_SITES}/{t.siteId}"  # noqa: SLF001
        conteneur = f"app-{service._slug_site(t.siteId)}"  # noqa: SLF001
    return f"""#!/bin/sh
exec 9>{f}.verrou
flock -n 9 || exit 0
debut=$(date +%s)
cd {dossier} && docker compose exec -T -u www-data {conteneur} sh -c "$(cat {f}.commande)" \\
  >{f}.journal 2>&1 </dev/null
code=$?
echo "$debut $(date +%s) $code" >{f}.etat
"""


async def poser(ctx: Contexte, t: m.TachePlanifieeWeb) -> None:
    """Idempotent. Une tâche inactive garde son script, pour l'exécution à la main."""
    vps = await service.acces_vps(ctx, t.hebergementId)
    if not vps.reel:
        return
    f = f"{RACINE}/{t.id}"
    await vps.ecrire({f"{f}.sh": script(t), f"{f}.commande": t.commande})
    fichier = _fichier_cron(t.id)
    if not t.actif:
        await vps.executer(f"rm -f {fichier}")
        return
    await vps.executer(
        "{ command -v cron >/dev/null || "
        "{ apt-get update -qq && apt-get install -y -qq cron; } >/dev/null; } && "
        f"printf 'PATH=/usr/local/bin:/usr/bin:/bin\\n%s\\n' "
        f"'{cron.normaliser(t.expression)} root sh {f}.sh' >{fichier}"
    )


async def retirer(ctx: Contexte, t: m.TachePlanifieeWeb) -> None:
    vps = await service.acces_vps(ctx, t.hebergementId)
    if vps.reel:
        await vps.executer(f"rm -f {_fichier_cron(t.id)} {RACINE}/{t.id}.*")


async def executer(ctx: Contexte, t: m.TachePlanifieeWeb) -> m.TachePlanifieeWeb:
    """Le même script que `cron`, posé au besoin : une tâche d'avant n'en a pas."""
    vps = await service.acces_vps(ctx, t.hebergementId)
    if not vps.reel:
        return t.model_copy(update={"derniereExecution": maintenant(), "statut": "ok", "dureeS": 1})
    await poser(ctx, t)
    await vps.executer(f"sh {RACINE}/{t.id}.sh")
    return (await _relire(vps, [t]))[0]


async def _relire(vps: Any, taches: list[m.TachePlanifieeWeb]) -> list[m.TachePlanifieeWeb]:
    sortie = await vps.executer(
        f'cd {RACINE} 2>/dev/null && for f in *.etat; do echo "$f $(cat "$f")"; done; true'
    )
    etats = {x[0].removesuffix(".etat"): x[1:] for x in map(str.split, sortie.splitlines()) if x}
    return [
        t.model_copy(
            update={
                "derniereExecution": datetime.fromtimestamp(int(e[0]), UTC),
                "dureeS": int(e[1]) - int(e[0]),
                "statut": "ok" if e[2] == "0" else "echec",
            }
        )
        if len(e := etats.get(t.id, [])) == 3
        else t
        for t in taches
    ]


async def lister(
    ctx: Contexte, hebergement_id: str, taches: list[m.TachePlanifieeWeb]
) -> list[m.TachePlanifieeWeb]:
    """Serveur injoignable : la liste reste lisible, avec le dernier état connu."""
    if taches:
        with suppress(erreurs.AppError, TimeoutError, OSError):
            vps = await service.acces_vps(ctx, hebergement_id)
            if vps.reel:
                taches = await asyncio.wait_for(_relire(vps, taches), DELAI_LECTURE_S)
    return [datee(t) for t in taches]


def datee(t: m.TachePlanifieeWeb) -> m.TachePlanifieeWeb:
    """Avec sa prochaine échéance ; une tâche d'avant peut porter une expression illisible."""
    with suppress(erreurs.AppError):
        if quand := cron.prochaine(t.expression, maintenant()):
            return t.model_copy(update={"prochaine": quand})
    return t
