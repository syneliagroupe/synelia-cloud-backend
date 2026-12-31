#!/usr/bin/env bash
# Joue `portail.py` : API réelle, socle Proxmox réel ; OpenStack reste simulé.
# `./portail.sh api` lance l'API sur :4000 au lieu de l'essai (admin@synelia.cloud / Synelia!2026).
# `./portail.sh socle` : l'essai de mise en service seul, étape par étape.
# `./portail.sh k8s [ha|modules]` : un cluster Kubernetes, de la création à la suppression.
# `./portail.sh bases postgresql 16 17` : bases managées, de la création à la montée de version.
# `./portail.sh reprise` : sauvegarde planifiée, exercice de reprise, restauration, expiration.
# `./portail.sh reseau` : adresses, load balancer, VPN et IPsec, vérifiés par du vrai trafic.
set -euo pipefail
export PATH="$(cd "$(dirname "$0")" && pwd)/bin:$HOME/.local/bin:$PATH"  # bin/qm : toute la grappe
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
set -a; . /root/synelia-lab.env; set +a
cd "$(dirname "$0")/../../.."
base=$(mktemp -d)
export SYNELIA_ENV=test SYNELIA_FOURNISSEUR=simule SYNELIA_SIMULER_SOCLES=0 SYNELIA_TEMPORAL_ADRESSE=
export SYNELIA_DATABASE_URL="sqlite+aiosqlite:///$base/api.sqlite3"
[ "${1:-}" = api ] && exec uv run synelia api --hote 0.0.0.0 --port 4000
# En fond, comme en production : l'essai vérifie le refus d'une opération pendant une autre.
[ "${1:-}" = k8s ] && SYNELIA_TRAVAUX_EN_LIGNE=0 exec uv run python -u tools/lab/proxmox/k8s.py "${@:2}"
[ "${1:-}" = bases ] && exec uv run python -u tools/lab/proxmox/bases.py "${@:2}"
[ "${1:-}" = reprise ] && exec uv run python -u tools/lab/proxmox/reprise.py
[ "${1:-}" = socle ] && exec uv run python -u tools/lab/proxmox/socle.py
[ "${1:-}" = reseau ] && exec uv run python -u tools/lab/proxmox/reseau.py
exec uv run python -u tools/lab/proxmox/portail.py
