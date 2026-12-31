"""Boîte aux lettres du labo : accepte tout sur 127.0.0.1:587 et range chaque message dans le dossier
donné. Rien ne sort de la machine."""

import asyncio
import sys
import time
from pathlib import Path

DOSSIER = Path(sys.argv[1])


async def servir(lire: asyncio.StreamReader, ecrire: asyncio.StreamWriter) -> None:
    ecrire.write(b"220 labo\r\n")
    while ligne := await lire.readline():
        mot = ligne[:4].upper()
        if mot == b"DATA":
            ecrire.write(b"354 allez\r\n")
            corps = b""
            while (x := await lire.readline()) not in (b".\r\n", b""):
                corps += x
            (DOSSIER / f"{time.time_ns()}.eml").write_bytes(corps)
        ecrire.write(b"221 fin\r\n" if mot == b"QUIT" else b"250 ok\r\n")
        await ecrire.drain()
        if mot == b"QUIT":
            break
    ecrire.close()


async def principal() -> None:
    async with await asyncio.start_server(servir, "127.0.0.1", 587) as s:
        await s.serve_forever()


asyncio.run(principal())
