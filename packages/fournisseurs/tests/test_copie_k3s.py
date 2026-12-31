"""La copie de la base k3s avant une montée de version, jouée pour de vrai dans un dossier :
k3s crée `db/etcd` (avec un fichier `name`) même quand il tourne sur SQLite."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

import pytest
from synelia_fournisseurs.proxmox import _COPIE


@pytest.mark.parametrize("etcd", [False, True])
def test_copie_selon_la_base(tmp_path: Path, etcd: bool) -> None:
    db = tmp_path / "k3s/server/db"
    (db / "etcd").mkdir(parents=True)
    (db / "etcd/name").write_text("essai-cp0")
    if etcd:
        (db / "etcd/member").mkdir()
    else:
        with sqlite3.connect(db / "state.db") as s:
            s.execute("create table kine (id integer)")
            s.execute("insert into kine values (7)")
    k3s = tmp_path / "bin/k3s"
    k3s.parent.mkdir()
    k3s.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/appels\n')
    k3s.chmod(0o755)
    script = _COPIE.format(version="v1.33.0").replace("/var/lib/rancher", str(tmp_path))
    env = {**os.environ, "PATH": f"{k3s.parent}:{os.environ['PATH']}"}
    subprocess.run(["sh", "-c", script], check=True, env=env)  # noqa: S603, S607

    appels = tmp_path / "appels"
    copie = tmp_path / "k3s-avant-v1.33.0.db"
    if etcd:
        assert "etcd-snapshot save" in appels.read_text() and not copie.exists()
    else:
        assert not appels.exists()
        assert sqlite3.connect(copie).execute("select id from kine").fetchall() == [(7,)]
