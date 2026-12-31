"""Les machines du labo vues du socle, sans passer par le portail : liste, commande dans un invité
par l'agent, copies stockées. `qm` sur l'hôte Proxmox ; sur `ctrl`, Nova et `virsh` par SSH (l'image
posée par `configurer.sh` porte l'agent invité)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import time
from typing import Any

from portail import PROXMOX, image, travail

DEBUT = time.monotonic()
_STOCKAGE = os.environ.get("PVE_STOCKAGE_SAUVEGARDE", "local")
DEPOT = "/var/lib/vz/dump" if _STOCKAGE == "local" else f"/mnt/pve/{_STOCKAGE}/dump"


def sh(*args: str, entree: str | None = None) -> str:
    r = subprocess.run(args, capture_output=True, text=True, input=entree)  # noqa: S603
    assert r.returncode == 0, f"{args} : {r.stderr}"
    return r.stdout


def _nova(acces: str = "OS_LABO") -> Any:
    import openstack

    e = os.environ
    return openstack.connect(
        load_yaml_config=False,
        load_envvars=False,
        auth_type="v3applicationcredential",
        auth_url=e[f"{acces}_URL"],
        application_credential_id=e[f"{acces}_ID"],
        application_credential_secret=e[f"{acces}_SECRET"],
    )


def machines(acces: str = "OS_LABO") -> dict[str, str]:
    """Nom → identifiant sur le socle."""
    if PROXMOX:
        return {x[1]: x[0] for x in map(str.split, sh("qm", "list").splitlines()[1:])}
    return {s.name: s.id for s in _nova(acces).compute.servers(all_projects=True)}


def dans(machine: str, commande: str) -> str:
    """Sortie de `commande`, jouée par root dans l'invité."""
    if PROXMOX:
        r = json.loads(
            sh("qm", "guest", "exec", machine, "--timeout", "60", "--", "bash", "-c", commande)
        )
        return (r.get("out-data", "") + r.get("err-data", "")).strip()
    s = _nova().compute.get_server(machine)  # relu : un redimensionnement change d'hôte

    def agent(execute: str, arguments: dict[str, Any]) -> dict[str, Any]:
        corps = json.dumps({"execute": execute, "arguments": arguments})
        virsh = f'virsh qemu-agent-command {s.instance_name} "$(cat)"'
        ssh = ("ssh", "-o", "StrictHostKeyChecking=no", f"root@{s.compute_host}", virsh)
        return json.loads(sh(*ssh, entree=corps))["return"]

    args = {"path": "/bin/bash", "arg": ["-c", commande], "capture-output": True}
    pid = agent("guest-exec", args)["pid"]
    fin = time.monotonic() + 60
    while not (r := agent("guest-exec-status", {"pid": pid}))["exited"]:
        assert time.monotonic() < fin, f"{s.name} : « {commande} » dure plus de 60 s"
        time.sleep(1)
    sorties = (base64.b64decode(r.get(k, "")).decode() for k in ("out-data", "err-data"))
    return "".join(sorties).strip()


def archives() -> list[str]:
    """Les copies de machines gardées par le socle."""
    if PROXMOX:
        suffixes = (".zst", ".vma", ".gz", ".lzo")
        return [x for x in sh("ls", DEPOT).split() if x.endswith(suffixes)]
    images = _nova().image.images()
    return [i.id for i in images if (i.properties or {}).get("image_type") == "snapshot"]


async def dans_nom(nom: str, commande: str) -> str:
    """Dans la machine dont le nom commence par `nom`."""
    trouvees = await asyncio.to_thread(machines)
    return await asyncio.to_thread(
        dans, next(i for n, i in trouvees.items() if n.startswith(nom)), commande
    )


def dire(quoi: str, *details: object) -> None:
    print(f"[{time.monotonic() - DEBUT:5.0f} s] {quoi}", *details, flush=True)


async def jusqu_a(quoi: str, condition: Any, delai_s: int = 60) -> Any:
    fin = time.monotonic() + delai_s
    while True:
        if vu := await condition():
            return vu
        assert time.monotonic() < fin, f"{quoi} : toujours pas après {delai_s} s"
        await asyncio.sleep(2)


async def machine(c: Any, esp: dict, nom: str) -> dict:
    corps = {"espaceId": esp["id"], "nom": nom, "imageId": await image(c, esp)}
    await travail(c, await c.post("/vms", json={**corps, "vcpu": 1, "ramGo": 1, "diskGo": 10}))
    vms = (await c.get(f"/vms?parPage=200&espaceId={esp['id']}")).json()["donnees"]
    x = next(v for v in vms if v["nom"] == nom)

    async def adressee() -> dict | None:
        v = (await c.get(f"/vms/{x['id']}")).json()
        return v if v["ips"] else None

    x = await jusqu_a(f"adresse de {nom}", adressee, 120)

    async def agent() -> bool:
        try:
            return bool(await dans_nom(nom, "echo oui"))
        except AssertionError:
            return False

    await jusqu_a(f"l'agent de {nom} répond", agent, 180)
    await dans_nom(
        nom,
        f"mkdir -p /srv/w && echo {nom} >/srv/w/index.html && "
        "systemd-run --unit=web python3 -m http.server 80 -d /srv/w",
    )
    return {"id": x["id"], "ip": x["ips"][0]["adresse"], "nom": nom}
