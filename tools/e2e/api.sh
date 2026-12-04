#!/usr/bin/env bash
# API sans infrastructure, pour la démo et les tests de bout en bout : amont entièrement
# simulé, socles OpenStack et Proxmox imités, base SQLite neuve à chaque lancement (la
# relancer remet la démo à zéro), aucun appel sortant possible.
# Lancé par `bun run demo` et `bun run test:e2e` du frontend ; utilisable seul :
#   tools/e2e/api.sh            # http://127.0.0.1:4000/v1, admin@synelia.cloud / Synelia!2026
set -euo pipefail
cd "$(dirname "$0")/../.."

base="${SYNELIA_E2E_DOSSIER:-${TMPDIR:-/tmp}/synelia-e2e}"
mkdir -p "$base"
rm -f "$base"/api.sqlite3*

export SYNELIA_ENV=test
export SYNELIA_FOURNISSEUR=simule
# Chaque socle déclaré tourne sur le simulé avec les fonctions de son vrai type.
export SYNELIA_SIMULER_SOCLES=1
export SYNELIA_DATABASE_URL="sqlite+aiosqlite:///$base/api.sqlite3"
export SYNELIA_TEMPORAL_ADRESSE=
# Des étapes visibles (`running`) plutôt qu'un travail déjà `done` à sa création.
export SYNELIA_SIMULATION_DUREE_ETAPE_MS="${SYNELIA_SIMULATION_DUREE_ETAPE_MS:-300}"
# Un appel réel oublié (OpenStack, Proxmox, LiteLLM, Paystack…) échoue au lieu d'atteindre le
# laboratoire : httpx, requests et openstacksdk lisent tous ces variables.
export HTTPS_PROXY=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9
export https_proxy=$HTTPS_PROXY http_proxy=$HTTP_PROXY
export NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost

export SYNELIA_E2E_API="http://127.0.0.1:${PORT:-4000}/v1"
uv run --frozen --no-sync synelia api --hote 127.0.0.1 --port "${PORT:-4000}" &
api=$!
trap 'kill $api 2>/dev/null' EXIT INT TERM
until curl -sf "$SYNELIA_E2E_API/docs" >/dev/null; do
  kill -0 $api 2>/dev/null || exit 1
  sleep 0.5
done
uv run --frozen --no-sync python tools/e2e/graine.py
wait $api
