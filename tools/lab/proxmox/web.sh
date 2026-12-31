#!/usr/bin/env bash
# Web Cloud et projets Docker sur ce Proxmox. `web.sh prepare`, puis `web.sh <étape…>` (les
# fonctions de `web.py`), `web.sh relancer` après une correction du code. BASE garde l'état.
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
export BASE=${BASE:-/root/web-lab}
mkdir -p "$BASE"
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
cd "$(dirname "$0")/../../.."
set -a
. "${LABO_ENV:-/root/synelia-lab.env}"
PVE_PLAGE=${PVE_PLAGE:-203.0.113.0/24}
PVE_VIP=${PVE_VIP:-203.0.113.2}
SYNELIA_ENV=test SYNELIA_FOURNISSEUR=simule SYNELIA_SIMULER_SOCLES=0 SYNELIA_TEMPORAL_ADRESSE=
SYNELIA_DATABASE_URL=${SYNELIA_DATABASE_URL:-sqlite+aiosqlite:///$BASE/api.sqlite3}
SYNELIA_TRAVAUX_EN_LIGNE=0  # en fond, comme en production : un travail dure des minutes
SYNELIA_URL_PUBLIQUE=${SYNELIA_URL_PUBLIQUE:-http://203.0.113.1:4000}
SYNELIA_VPS_ZONE_ESPACE_ID=zone-web-lab
[ -f "$BASE/zone.env" ] && . "$BASE/zone.env"
set +a

relancer() {
  [ -f "$BASE/api.pid" ] && kill "$(cat "$BASE/api.pid")" 2>/dev/null && sleep 3
  setsid nohup ${API:-uv run synelia api} >>"$BASE/api.log" 2>&1 </dev/null &
  echo $! >"$BASE/api.pid"
  for _ in $(seq 60); do
    curl -sS -o /dev/null http://127.0.0.1:4000/ 2>/dev/null && return
    sleep 1
  done
  tail -20 "$BASE/api.log"; return 1
}

case "$1" in
  relancer) relancer ;;
  prepare)
    relancer
    uv run python -u tools/lab/proxmox/web.py socle
    set -a; . "$BASE/zone.env"; set +a
    relancer   # le démarrage provisionne la zone sur le backend déclaré
    ;;
  *) exec uv run python -u tools/lab/proxmox/web.py "$@" ;;
esac
