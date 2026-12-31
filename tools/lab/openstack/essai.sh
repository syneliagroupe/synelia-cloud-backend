#!/usr/bin/env bash
# Joue les pilotes contre cet OpenStack, depuis `ctrl`. Arguments : ceux de pytest.
# Usage : ./essai.sh [-k volume]
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
set -a; . /root/synelia-lab.env; set +a
export LABO_OPENSTACK=172.16.0.10
cd "$(dirname "$0")/../../.."
uv sync -q --extra openstack
exec uv run --no-sync pytest -v --tb=short packages/fournisseurs/tests/test_lab_openstack.py "$@"
