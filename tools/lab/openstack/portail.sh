#!/usr/bin/env bash
# L'application contre cet OpenStack, depuis `ctrl` : Espace → VM → suppression par l'API.
# `./portail.sh bases postgresql 16 17` : base managée, réplica, restauration, palier.
# `./portail.sh reprise` : sauvegarde planifiée, exercice de reprise, restauration, expiration.
# `./portail.sh reseau` : adresses, load balancer, VPN et IPsec, vérifiés par du vrai trafic.
# `./portail.sh declare [bases …|reprise|reseau]` : le même essai, OpenStack déclaré dans
# l'administration au lieu de l'environnement de l'API.
# `./portail.sh api` lance l'API sur :4000 au lieu de l'essai (admin@synelia.cloud / Synelia!2026).
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
set -a; . /root/synelia-lab.env; set +a
cd "$(dirname "$0")/../../.."
uv sync -q --extra openstack
base=$(mktemp -d)
export SYNELIA_ENV=test SYNELIA_TEMPORAL_ADRESSE=
export SYNELIA_DATABASE_URL="sqlite+aiosqlite:///$base/api.sqlite3"
export OS_LABO_URL=$SYNELIA_OS_AUTH_URL OS_LABO_ID=$SYNELIA_OS_APPLICATION_CREDENTIAL_ID
export OS_LABO_SECRET=$SYNELIA_OS_APPLICATION_CREDENTIAL_SECRET
if [ "${1:-}" = declare ]; then
  shift
  unset "${!SYNELIA_OS_@}"
  export OS_LABO_DECLARE=1 SYNELIA_FOURNISSEUR=simule SYNELIA_SIMULER_SOCLES=0
fi
[ "${1:-}" = api ] && exec uv run --no-sync synelia api --hote 0.0.0.0 --port 4000
case "${1:-}" in bases | reprise | reseau)
  exec uv run --no-sync python -u "tools/lab/proxmox/$1.py" "${@:2}" ;;
esac
exec uv run --no-sync python -u tools/lab/proxmox/portail.py
