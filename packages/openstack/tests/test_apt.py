"""L'installation d'une passerelle attend le verrou d'apt, tenu au premier démarrage."""

import subprocess

from synelia_openstack.openvpn_cloudinit import APT_MAJ, script_installation


def test_apt_attend_le_verrou_des_listes(tmp_path):
    (tmp_path / "apt-get").write_text(
        f'#!/bin/sh\necho x >>{tmp_path}/essais\n[ "$(wc -l <{tmp_path}/essais)" -ge 3 ]\n'
    )
    (tmp_path / "sleep").write_text("#!/bin/sh\n")
    for f in ("apt-get", "sleep"):
        (tmp_path / f).chmod(0o755)
    r = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", f"set -euo pipefail\nPATH={tmp_path}:$PATH\n{APT_MAJ}\necho suite"],
        capture_output=True,
        text=True,
    )
    assert r.stdout == "suite\n", r.stderr
    assert (tmp_path / "essais").read_text().count("x") == 3
    assert APT_MAJ in script_installation("10.0.0.0/24")
