#!/usr/bin/env bash
# La console sur la machine du labo, branchée sur la pile de `pile.sh`, et parcourue par Chromium :
# les specs `playwright.labo.config.ts` du dépôt web. Root, Debian ou Ubuntu.
#   ./console.sh prepare            clone, construit et sert la console sur :3113 (avant les VM : ~3 Go)
#   ./console.sh parcours courriel:motdepasse [specs]   les écrans, avec un compte laissé par parcours.py
set -euo pipefail
export PATH="$HOME/.bun/bin:$PATH" NEXT_PUBLIC_API_URL="${API:-http://127.0.0.1:4000/v1}"
dossier=${CONSOLE:-/root/console}
if [ "$1" = prepare ]; then
  command -v unzip >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -yq unzip >/dev/null
  command -v bun >/dev/null || curl -fsSL https://bun.sh/install | bash >/dev/null
  [ -d "$dossier" ] || git clone -q --depth 1 -b "${BRANCHE:-claude/console-integration}" \
    https://github.com/syneliagroupe/synelia-cloud "$dossier"
  cd "$dossier/apps/web"
  bun install --frozen-lockfile
  bunx playwright install --with-deps chromium
  bun run build
  setsid bun run start -p 3113 >/var/log/console.log 2>&1 </dev/null &
  until curl -fs -o /dev/null http://127.0.0.1:3113/login; do sleep 1; done
  echo "Console : http://127.0.0.1:3113"
  exit
fi
cd "$dossier/apps/web"
CHROMIUM=$(find /root/.cache/ms-playwright -type f \( -name chrome -o -name chrome-headless-shell \) | head -1)
export CHROMIUM COMPTE_LABO="$2" SYNELIA_TEST_EMAIL=${2%%:*} SYNELIA_TEST_MDP=x
bunx playwright test -c tests/integration/playwright.labo.config.ts "${@:3}"
