"""Marque posée sur chaque serveur dès sa création amont : qui l'a demandé.

L'identifiant d'un serveur n'est enregistré qu'à la fin de l'étape qui le crée. Si le processus
meurt avant, la marque est le seul lien entre ce serveur et son travail : elle part donc dans la
requête de création elle-même, jamais dans un second appel. Forme : `<travail>/<étape>`."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

# Lue par les pilotes ; `asyncio.to_thread` recopie le contexte dans le thread.
marque_courante: ContextVar[str | None] = ContextVar("marque_courante", default=None)


@contextmanager
def marquer(marque: str) -> Iterator[None]:
    jeton = marque_courante.set(marque)
    try:
        yield
    finally:
        marque_courante.reset(jeton)


def porte(valeur: str | None, marque: str) -> bool:
    """`<travail>` désigne toutes ses étapes, `<travail>/<étape>` une seule."""
    v = (valeur or "").strip()
    return v == marque or v.startswith(f"{marque}/")
