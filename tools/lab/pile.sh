#!/usr/bin/env bash
# Le produit comme en production, sur la machine du labo (root) : Postgres avec le rôle restreint,
# API à plusieurs processus, worker à part, boîte aux lettres locale pour lire les codes envoyés,
# aucune donnée de démonstration, base neuve à chaque lancement.
# `./pile.sh` démarre ; `./pile.sh garder` redémarre sur la même base ; `./pile.sh arret` arrête.
# Les réglages du socle viennent de l'environnement ou de /root/synelia-lab.env ; sans eux, le socle
# se déclare dans l'administration. `MINIO=0` se passe du stockage objet.
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
cd "$(dirname "$0")/../.."
etat=${PILE_ETAT:-/var/lib/synelia-pile}
mkdir -p "$etat/courriels"

arreter() {
  for p in api worker courriels minio; do
    [ -f "$etat/$p.pid" ] || continue
    pkill -TERM -g "$(cat "$etat/$p.pid")" 2>/dev/null || true
    rm -f "$etat/$p.pid"
  done
  sleep 2
}
arreter
[ "${1:-}" = arret ] && exit 0

command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
uv sync -q --extra openstack
command -v pg_ctlcluster >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -yq postgresql >/dev/null
pg_isready -q || service postgresql start
until pg_isready -q; do sleep 1; done
if [ "${1:-}" != garder ]; then
  rm -f "$etat"/courriels/* "$etat"/*.log
  runuser -u postgres -- psql -q -c 'DROP DATABASE IF EXISTS synelia WITH (FORCE)' -c 'CREATE DATABASE synelia'
fi
runuser -u postgres -- env POSTGRES_USER=postgres POSTGRES_DB=synelia SYNELIA_APP_DB_PASSWORD=labo \
  sh < tools/postgres/role-applicatif.sh >/dev/null

set -a
if [ "${PILE_SOCLE:-declare}" = env ]; then . /root/synelia-lab.env; fi
SYNELIA_ENV=${SYNELIA_ENV:-production}
SYNELIA_DATABASE_URL=postgresql+asyncpg://synelia_app:labo@127.0.0.1:5432/synelia
SYNELIA_SECRET=secret-de-labo-sans-valeur-0123456789abcdef
SYNELIA_SEED_DEMO=false SYNELIA_TRAVAUX_EN_LIGNE=false SYNELIA_TRAVAUX_WORKER=true
SYNELIA_API_WORKERS=${SYNELIA_API_WORKERS:-2}
SYNELIA_SMTP_ADMIN_HOTE=127.0.0.1 SYNELIA_SMTP_ADMIN_UTILISATEUR=labo@synelia.test
SYNELIA_URL_PUBLIQUE=${SYNELIA_URL_PUBLIQUE:-http://$(hostname -I | cut -d' ' -f1):4000}
if [ "${MINIO:-1}" = 1 ]; then
  SYNELIA_MINIO_URL=http://127.0.0.1:9000 SYNELIA_MINIO_ROOT_USER=labo SYNELIA_MINIO_ROOT_PASSWORD=labo-labo
fi
set +a

lancer() { # nom, commande…
  local nom=$1; shift
  setsid "$@" > "$etat/$nom.log" 2>&1 < /dev/null &
  echo $! > "$etat/$nom.pid"
}
lancer courriels python3 tools/lab/courriels.py "$etat/courriels"
if [ "${MINIO:-1}" = 1 ]; then
  # RustFS et son client, les mêmes que l'image de l'API : MinIO ne distribue plus ni binaires ni
  # images. Pris dans leurs images sans installer Docker, dont le pare-feu couperait le réseau du socle.
  if [ ! -x /usr/local/bin/rustfs ]; then
    command -v skopeo >/dev/null || { apt-get update -q; DEBIAN_FRONTEND=noninteractive apt-get install -yq skopeo; } >/dev/null
    for b in rustfs rc; do
      t=$(mktemp -d)
      skopeo copy -q --override-arch amd64 --override-os linux "docker://docker.io/rustfs/$b:latest" "dir:$t"
      for c in "$t"/*; do
        f=$(tar -tzf "$c" 2>/dev/null | grep -E "^(\./)?usr/(local/)?bin/$b$|^$b$" | head -1) || true
        [ -z "$f" ] || tar -xzOf "$c" "$f" > "/usr/local/bin/$b"
      done
      chmod +x "/usr/local/bin/$b"
      rm -r "$t"
    done
    ln -sf rc /usr/local/bin/mc
  fi
  mkdir -p "$etat/objets"
  RUSTFS_ACCESS_KEY=labo RUSTFS_SECRET_KEY=labo-labo RUSTFS_ADDRESS=:9000 lancer minio rustfs "$etat/objets"
fi
uv run --no-sync synelia amorcer
lancer api uv run --no-sync synelia api --hote 0.0.0.0 --port 4000
lancer worker uv run --no-sync synelia worker
for _ in $(seq 60); do
  curl -fs --noproxy "*" -o /dev/null http://127.0.0.1:4000/v1/public/offres && { echo "Prêt : http://127.0.0.1:4000/v1"; exit 0; }
  sleep 1
done
tail -20 "$etat/api.log"
exit 1
