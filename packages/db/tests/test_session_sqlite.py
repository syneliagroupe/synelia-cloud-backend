"""Un point de sauvegarde SQLite n'échoue pas quand une autre connexion écrit entre-temps."""

from __future__ import annotations

import asyncio

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine
from synelia_db.session import _ecriture_avant_savepoint


async def test_savepoint_attend_l_autre_ecriture(tmp_path):
    eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.sqlite3")
    event.listen(eng.sync_engine, "savepoint", _ecriture_avant_savepoint)

    async def ecrire() -> None:
        async with eng.begin() as autre:
            await autre.execute(text("INSERT INTO t VALUES (1)"))

    async with eng.begin() as conn:
        await conn.execute(text("PRAGMA journal_mode=WAL"))
        await conn.execute(text("CREATE TABLE t (x INTEGER)"))
    async with eng.connect() as conn:
        async with conn.begin_nested():
            await conn.execute(text("SELECT * FROM t"))
            concurrent = asyncio.create_task(ecrire())
            await asyncio.sleep(0.2)
            await conn.execute(text("INSERT INTO t VALUES (2)"))
        await conn.commit()
        await concurrent
        assert (await conn.execute(text("SELECT count(*) FROM t"))).scalar() == 2
    await eng.dispose()
