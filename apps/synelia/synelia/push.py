"""Notifications push Expo vers les appareils enregistrés (`/moi/appareils`).

Jamais bloquant : l'envoi part en tâche de fond, un échec se journalise et ne fait jamais
échouer l'action qui l'a déclenché.
ponytail: une tâche asyncio par envoi, perdue si le processus s'arrête ; une file (Temporal)
quand une notification manquée comptera.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

import httpx
from sqlalchemy import select
from synelia_contract.rbac import roles_requis
from synelia_db.modeles import Membership, Utilisateur
from synelia_kernel.journal import journal

log = journal("push")
EXPO = "https://exp.host/--/api/v2/push/send"
_en_vol: set[asyncio.Task] = set()


async def jetons(
    session: Any,
    *,
    utilisateur_ids: Iterable[str | None] = (),
    org_id: str | None = None,
    action: str | None = None,
) -> list[str]:
    """Les jetons des utilisateurs nommés, ou des membres de l'organisation qui ont `action`."""
    q = select(Utilisateur)
    if org_id:
        q = q.join(Membership, Membership.utilisateur_id == Utilisateur.id).where(
            Membership.org_id == org_id,
            Membership.scope_type == "org",
            Membership.statut == "actif",
        )
        if action:
            q = q.where(Membership.role.in_(roles_requis(action)))
    else:
        ids = [i for i in utilisateur_ids if i]
        if not ids:
            return []
        q = q.where(Utilisateur.id.in_(ids))
    utilisateurs = (await session.execute(q)).scalars().unique().all()
    return sorted(
        {a["jeton"] for u in utilisateurs for a in (u.preferences or {}).get("appareils") or []}
    )


async def _poster(messages: list[dict[str, Any]]) -> None:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            for i in range(0, len(messages), 100):  # limite d'Expo par requête
                r = await client.post(EXPO, json=messages[i : i + 100])
                if r.status_code >= 400:
                    log.warning("push.refuse", statut=r.status_code, corps=r.text[:300])
    except Exception as exc:  # noqa: BLE001
        log.warning("push.echec", erreur=str(exc))


def envoyer(jetons_: list[str], titre: str, corps: str, donnees: dict | None = None) -> None:
    if not jetons_:
        return
    messages = [
        {"to": j, "title": titre, "body": corps[:180], "data": donnees or {}, "sound": "default"}
        for j in jetons_
    ]
    t = asyncio.get_running_loop().create_task(_poster(messages))
    _en_vol.add(t)
    t.add_done_callback(_en_vol.discard)


async def notifier(
    session: Any, titre: str, corps: str, donnees: dict | None = None, **destinataires: Any
) -> None:
    try:
        envoyer(await jetons(session, **destinataires), titre, corps, donnees)
    except Exception as exc:  # noqa: BLE001
        log.warning("push.echec", erreur=str(exc))
