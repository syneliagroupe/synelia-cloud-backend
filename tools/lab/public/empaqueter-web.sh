#!/usr/bin/env bash
# Construit la console (à lancer dans apps/web de synelia-cloud) et l'emballe pour
# `synelia-web-poser`. usage : empaqueter-web.sh https://<url-publique> <archive.tgz>
set -euo pipefail
bun install --frozen-lockfile
NEXT_PUBLIC_API_URL="${1%/}/v1" bun run build
d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
cp -a .next/standalone/. "$d"; cp -a .next/static "$d/.next/static"; cp -a public "$d/public"
git rev-parse HEAD > "$d/COMMIT"
tar -C "$d" -czf "$2" .
sha256sum "$2"
