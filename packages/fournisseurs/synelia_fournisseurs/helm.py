"""Charts posés par le binaire `helm` de l'image, pour un cluster dont l'API est joignable du
portail (Magnum). Sur Proxmox, c'est le contrôleur Helm de k3s qui s'en charge."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from synelia_kernel import erreurs

from synelia_fournisseurs.kubernetes import Chart


def appliquer(kubeconfig: str, voulus: Mapping[str, Chart], retires: Mapping[str, Chart]) -> None:
    # Kubeconfig admin et caches dans un dossier privé, effacé à la sortie.
    with tempfile.TemporaryDirectory(prefix="synelia-helm-") as d:
        acces = Path(d, "kubeconfig")
        acces.touch(0o600)
        acces.write_text(kubeconfig)
        env = {
            **os.environ,
            "KUBECONFIG": str(acces),
            "HELM_CACHE_HOME": f"{d}/cache",
            "HELM_CONFIG_HOME": f"{d}/config",
            "HELM_DATA_HOME": f"{d}/data",
        }

        def helm(*args: str, entree: str | None = None) -> None:
            try:
                r = subprocess.run(
                    ["helm", *args],
                    input=entree,
                    capture_output=True,
                    text=True,
                    env=env,
                    check=False,
                    timeout=900,
                )
            except FileNotFoundError:
                raise erreurs.amont_indisponible("helm", "Binaire `helm` absent.") from None
            except subprocess.TimeoutExpired:
                raise erreurs.amont_indisponible("helm", f"`helm {args[0]}` sans fin.") from None
            if r.returncode:
                raise erreurs.amont_indisponible("helm", r.stderr.strip()[-500:])

        for nom, c in retires.items():
            helm("uninstall", nom, "-n", c.espace, "--ignore-not-found", "--wait")
        for nom, c in voulus.items():
            helm(
                *("upgrade", "--install", nom, c.chart, "--repo", c.depot),
                *("--version", c.version, "-n", c.espace, "--create-namespace"),
                *("--wait", "--timeout", "10m", "-f", "-"),
                entree=json.dumps(c.valeurs),
            )
