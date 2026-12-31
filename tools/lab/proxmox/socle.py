"""L'essai de mise en service, seul, sur le socle du labo : déclaré, essayé, vidé. Lancé par
`portail.sh socle` (Proxmox) ou `portail.sh declare socle` (OpenStack)."""

from __future__ import annotations

import asyncio
import os
from typing import Any

from portail import PROXMOX, client, declarer_openstack, declarer_proxmox, principal


async def essai(app: Any) -> None:
    os.environ["ESSAI_SOCLE"] = "1"
    c = await client(app, "admin@synelia.cloud", "Synelia!2026")
    await (declarer_proxmox if PROXMOX else declarer_openstack)(c)


if __name__ == "__main__":
    asyncio.run(principal(essai))
