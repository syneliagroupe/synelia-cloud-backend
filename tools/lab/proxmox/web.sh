#!/usr/bin/env bash
# Web Cloud et projets Docker sur ce Proxmox. `web.sh prepare`, puis `web.sh <étape…>` (les
# fonctions de `web.py`), `web.sh relancer` après une correction du code. BASE garde l'état.
set -euo pipefail
export PATH="$(cd "$(dirname "$0")" && pwd)/bin:$HOME/.local/bin:$PATH"  # bin/qm : toute la grappe
export BASE=${BASE:-/root/web-lab}
mkdir -p "$BASE"
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
cd "$(dirname "$0")/../../.."
set -a
. "${LABO_ENV:-/root/synelia-lab.env}"
PVE_PLAGE=${PVE_PLAGE:-203.0.113.0/24}
PVE_VIP=${PVE_VIP:-203.0.113.2}
SYNELIA_ENV=test SYNELIA_FOURNISSEUR=simule SYNELIA_SIMULER_SOCLES=0 SYNELIA_TEMPORAL_ADRESSE=
# Postgres comme en production : SQLite se verrouille dès qu'un travail long tourne en fond.
SYNELIA_DATABASE_URL=${SYNELIA_DATABASE_URL:-postgresql+asyncpg://labo:labo@127.0.0.1/labo}
SYNELIA_TRAVAUX_EN_LIGNE=0  # en fond, comme en production : un travail dure des minutes
SYNELIA_URL_PUBLIQUE=${SYNELIA_URL_PUBLIQUE:-http://203.0.113.1:4000}
SYNELIA_VPS_ZONE_ESPACE_ID=zone-web-lab
SYNELIA_SERVICES_OUVERTS='["wordpress","prestashop","analytics-web","drive-pro"]'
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
    # L'hôte partagé des projets demande 8 Gio : sans échange, le noyau tue sa VM sur ce labo.
    [ -e /swapfile ] || { fallocate -l 8G /swapfile && chmod 600 /swapfile &&
      mkswap /swapfile >/dev/null && swapon /swapfile; }
    if [[ $SYNELIA_DATABASE_URL == *labo@127.0.0.1/labo ]]; then
      command -v psql >/dev/null || apt-get install -y -q postgresql >/dev/null
      systemctl start postgresql@17-main || systemctl start postgresql
      for _ in $(seq 30); do runuser -u postgres -- pg_isready -q && break; sleep 1; done
      runuser -u postgres -- psql -qc "CREATE ROLE labo LOGIN PASSWORD 'labo'" || true
      runuser -u postgres -- createdb -O labo labo || true
    fi
    relancer
    uv run python -u tools/lab/proxmox/web.py socle
    set -a; . "$BASE/zone.env"; set +a
    relancer   # le démarrage provisionne la zone sur le backend déclaré
    ;;
  *) exec uv run python -u tools/lab/proxmox/web.py "$@" ;;
esac
