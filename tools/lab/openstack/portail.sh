#!/usr/bin/env bash
# L'application contre cet OpenStack, depuis `ctrl` : Espace → VM → suppression par l'API.
# `./portail.sh bases postgresql 16 17` : base managée, réplica, restauration, palier.
# `./portail.sh reprise` : sauvegarde planifiée, exercice de reprise, restauration, expiration.
# `./portail.sh reseau` : adresses, load balancer, VPN et IPsec, vérifiés par du vrai trafic.
# `./portail.sh declare [bases …|reprise|reseau]` : le même essai, OpenStack déclaré dans
# l'administration au lieu de l'environnement de l'API.
# `./portail.sh declare socle` : l'essai de mise en service seul, étape par étape.
# `./portail.sh interruption` : worker tué pendant une création, puis relancé.
# `./portail.sh deux` : sur `solo1`, les deux OpenStack déclarés ensemble.
# `./portail.sh declare k8s_magnum` : après `kubernetes.sh`, un cluster par Magnum.
# `LABO_ENV=…/autre.env` vise un autre OpenStack que celui de la machine.
# `./portail.sh api` lance l'API sur :4000 au lieu de l'essai (admin@synelia.cloud / Synelia!2026).
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
set -a; . "${LABO_ENV:-/root/synelia-lab.env}"; set +a
cd "$(dirname "$0")/../../.."
uv sync -q --extra openstack
base=${LABO_BASE:-$(mktemp -d)}
echo "Base : $base (LABO_BASE=$base pour reprendre un essai arrêté)"
export SYNELIA_ENV=test SYNELIA_TEMPORAL_ADRESSE=
export SYNELIA_DATABASE_URL="sqlite+aiosqlite:///$base/api.sqlite3"
export OS_LABO_URL=$SYNELIA_OS_AUTH_URL OS_LABO_ID=$SYNELIA_OS_APPLICATION_CREDENTIAL_ID
export OS_LABO_SECRET=$SYNELIA_OS_APPLICATION_CREDENTIAL_SECRET
if [ "${1:-}" = deux ]; then
  autre=$(ssh -o StrictHostKeyChecking=accept-new solo2 cat /root/synelia-lab.env)
  lire() { sed -n "s/^SYNELIA_OS_$1=//p" <<< "$autre"; }
  OS_LABO2_URL=$(lire AUTH_URL) OS_LABO2_ID=$(lire APPLICATION_CREDENTIAL_ID)
  OS_LABO2_SECRET=$(lire APPLICATION_CREDENTIAL_SECRET)
  export OS_LABO2_URL OS_LABO2_ID OS_LABO2_SECRET
  set -- declare deux
fi
if [ "${1:-}" = declare ]; then
  shift
  unset "${!SYNELIA_OS_@}"
  export OS_LABO_DECLARE=1 SYNELIA_FOURNISSEUR=simule SYNELIA_SIMULER_SOCLES=0
fi
[ "${1:-}" = api ] && exec uv run --no-sync synelia api --hote 0.0.0.0 --port 4000
case "${1:-}" in bases | reprise | reseau | deux | interruption | k8s_magnum | socle)
  exec uv run --no-sync python -u "tools/lab/proxmox/$1.py" "${@:2}" ;;
esac
exec uv run --no-sync python -u tools/lab/proxmox/portail.py
