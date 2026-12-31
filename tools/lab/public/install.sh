#!/usr/bin/env bash
# Copie publique de Synelia Cloud sur une VM iximiuz (Ubuntu/Debian, root).
# usage : install.sh https://<url-publique>     Données de démo, plateformes simulées.
set -euo pipefail
url="${1%/}"
mkdir -p /etc/synelia /srv/synelia /run/synelia
[ -f /etc/synelia/env ] || (umask 077; cat > /etc/synelia/env <<E
MDP_DEMO=Lab-$(openssl rand -hex 6)
SYNELIA_SECRET=$(openssl rand -hex 32)
E
)
sed -i '/^URL=/d' /etc/synelia/env; echo "URL=$url" >> /etc/synelia/env

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq && apt-get install -y -qq nginx git curl unzip jq openssl >/dev/null
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin sh
command -v node >/dev/null || { curl -fsSL https://deb.nodesource.com/setup_22.x | bash - >/dev/null; apt-get install -y -qq nodejs >/dev/null; }

cd /srv/synelia
[ -d api ] || git clone -q -b master https://github.com/syneliagroupe/synelia-cloud-backend api

# Les mots de passe de la graine sont publics (dépôt) : l'API n'est joignable de
# l'extérieur (fichier « pret ») qu'une fois ces mots de passe remplacés.
cat > /usr/local/bin/synelia-api <<'E'
#!/usr/bin/env bash
set -euo pipefail
rm -f /run/synelia/pret
/srv/synelia/api/tools/e2e/api.sh & pid=$!
trap 'kill $pid 2>/dev/null' TERM INT EXIT
a=http://127.0.0.1:4000/v1
until curl -s -o /dev/null $a/openapi.json; do kill -0 $pid; sleep 1; done
while read -r email mdp; do
  jeton=$(jq -n --arg e "$email" --arg m "$mdp" '{email:$e,motDePasse:$m}' |
    curl -fsS $a/auth/connexion -H 'content-type: application/json' -d @- | jq -er .accessToken)
  jq -n --arg a "$mdp" --arg n "$MDP_DEMO" '{actuel:$a,nouveau:$n}' |
    curl -fsS -X PUT $a/moi/mot-de-passe -H "authorization: Bearer $jeton" -H 'content-type: application/json' -d @- >/dev/null
done <<C
admin@synelia.cloud Synelia!2026
kanga@demo.synelia.cloud Demo!2026
lagune@demo.synelia.cloud Demo!2026
C
touch /run/synelia/pret
wait $pid
E

# Suit `master` du backend. Un changement d'API remet les données de démo à zéro.
cat > /usr/local/bin/synelia-maj <<'E'
#!/usr/bin/env bash
set -euo pipefail
exec 9>/run/synelia/maj.lock; flock -n 9 || exit 0
. /etc/synelia/env
cd /srv/synelia/api
git fetch -q origin master
if [ "$(git rev-parse origin/master)" != "$(cat /srv/synelia/api.sha 2>/dev/null)" ]; then
  git reset -q --hard origin/master
  uv sync --frozen
  rm -f /run/synelia/pret; systemctl restart synelia-api
  for _ in $(seq 180); do [ -f /run/synelia/pret ] && break; sleep 1; done
  [ -f /run/synelia/pret ]
  git rev-parse HEAD > /srv/synelia/api.sha
fi
E

# La console vient d'un dépôt privé : elle est construite ailleurs et déposée ici en
# archive (`empaqueter-web.sh`), sans jeton d'accès sur cette machine publique.
cat > /usr/local/bin/synelia-web-poser <<'E'
#!/usr/bin/env bash
# usage : synelia-web-poser <archive.tgz> <sha256>
set -euo pipefail
echo "$2  $1" | sha256sum -c --quiet
d=/srv/synelia/web-$(date +%s)
mkdir "$d"
tar -xzf "$1" -C "$d" --no-same-owner
ln -sfn "$d" /srv/synelia/web-actif
systemctl restart synelia-web
cp "$d/COMMIT" /srv/synelia/web.sha
rm -f "$1"
ls -dt /srv/synelia/web-[0-9]* | tail -n +3 | xargs -r rm -rf
E
chmod +x /usr/local/bin/synelia-*

cat > /etc/systemd/system/synelia-api.service <<E
[Unit]
After=network-online.target
[Service]
EnvironmentFile=/etc/synelia/env
Environment=SYNELIA_URL_PUBLIQUE=$url SYNELIA_URL_FRONTEND=$url
RuntimeDirectory=synelia
RuntimeDirectoryPreserve=yes
ExecStart=/usr/local/bin/synelia-api
Restart=on-failure
RestartSec=5
[Install]
WantedBy=multi-user.target
E
cat > /etc/systemd/system/synelia-web.service <<E
[Service]
WorkingDirectory=/srv/synelia/web-actif
Environment=PORT=3000 HOSTNAME=127.0.0.1 NODE_ENV=production
ExecStart=/usr/bin/env node server.js
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
E
cat > /etc/systemd/system/synelia-maj.service <<E
[Service]
Type=oneshot
TimeoutStartSec=30min
Environment=HOME=/root
ExecStart=/usr/local/bin/synelia-maj
E
cat > /etc/systemd/system/synelia-maj.timer <<E
[Timer]
OnUnitInactiveSec=30min
OnBootSec=2min
[Install]
WantedBy=timers.target
E
cat > /etc/nginx/sites-available/default <<'E'
limit_req_zone $server_name zone=connexion:1m rate=2r/s;
server {
  listen 8080;
  client_max_body_size 50m;
  proxy_set_header Host $http_host;
  proxy_set_header X-Forwarded-Proto https;
  proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
  proxy_http_version 1.1;
  proxy_read_timeout 300s;
  proxy_buffering off;
  add_header X-Robots-Tag noindex always;
  location /v1/interne/ { return 404; }
  location = /v1/auth/connexion {
    if (!-f /run/synelia/pret) { return 503; }
    limit_req zone=connexion burst=20 nodelay;
    proxy_pass http://127.0.0.1:4000;
  }
  location /v1/ {
    if (!-f /run/synelia/pret) { return 503; }
    proxy_pass http://127.0.0.1:4000;
  }
  location / { proxy_pass http://127.0.0.1:3000; }
}
E
nginx -t && systemctl restart nginx
systemctl daemon-reload
systemctl enable -q synelia-api synelia-web nginx
systemctl start synelia-maj
systemctl enable -q --now synelia-maj.timer
echo INSTALLE
