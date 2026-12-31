#!/usr/bin/env bash
# Joue les pilotes contre ce Proxmox, depuis le labo même. Arguments : ceux de pytest.
# Usage : ./essai.sh [-k volume]
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
set -a; . /root/synelia-lab.env; set +a
cd "$(dirname "$0")/../../.."
exec uv run pytest -v --tb=short packages/fournisseurs/tests/test_lab_proxmox.py "$@"
