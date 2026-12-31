"""Fichiers remis à l'utilisateur : dépôt et relecture dans le stockage objet, téléchargement."""

from __future__ import annotations

import asyncio
from urllib.parse import quote

from fastapi import Response
from synelia_openstack.minio import choisir_minio


async def deposer(bucket: str, cle: str, contenu: bytes, content_type: str) -> None:
    await asyncio.to_thread(choisir_minio().deposer_objet, bucket, cle, contenu, content_type)


async def lire(bucket: str, cle: str) -> bytes | None:
    return await asyncio.to_thread(choisir_minio().recuperer_objet, bucket, cle)


def telechargement(contenu: bytes, nom: str, content_type: str) -> Response:
    """Toujours en pièce jointe et sans devinette de type : un fichier déposé par un tiers ne
    doit jamais s'exécuter dans l'origine de l'API."""
    return Response(
        content=contenu,
        media_type=content_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(nom, safe='')}",
            "X-Content-Type-Options": "nosniff",
        },
    )
