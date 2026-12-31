#!/bin/bash
# Exploite le moteur d'une base managée, dans sa VM. Le même fichier sert aux deux socles :
# posé par l'agent invité (Proxmox) ou par cloud-init (OpenStack), voir `installation.py`.
#
#   base.sh faire installer                 première installation (primaire)
#   base.sh faire repliquer <ip>            réplica de lecture, recopié depuis la primaire
#   base.sh faire restaurer <epoch>         dans un CLONE de la VM : revenir à cet instant
#   base.sh faire appliquer                 passer à `env.neuf` (version, PITR), sinon revenir
#   base.sh etat | battement | entretien    état sur une ligne ; le même sur la console ; ménage
#
# Aucune valeur n'est collée dans ce script : tout vient de `env`, écrit entre guillemets.
set -euo pipefail
export TZ=UTC LC_ALL=C
D=/opt/synelia-base
NOM=base-managee
FENETRE_J=14 # profondeur du PITR annoncée par le portail
# shellcheck disable=SC1091
. "$D/env"
export PGPASSWORD="$MDP" MYSQL_PWD="$MDP" REDISCLI_AUTH="$MDP"

mourir() {
  echo "$1" >"$D/echec"
  echo "ÉCHEC : $1" >&2
  exit 1
}

# Lance une fonction qui a le droit d'échouer et range son code dans CODE. Jamais dans un `if`
# ni un `||` : bash y ignore `set -e` jusqu'au fond des appels, et une étape manquée passerait
# pour un succès.
essayer() {
  set +e
  (
    set -e
    "$@"
  )
  CODE=$?
  set -e
}

image() {
  case $MOTEUR in
  postgresql) echo "postgres:$VERSION" ;;
  mongodb) echo "mongo:$VERSION" ;;
  *) echo "$MOTEUR:$VERSION" ;;
  esac
}

ip_locale() { ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p'; }

# ── clients, dans le conteneur ───────────────────────────────────────────
pg() {
  docker exec -i -e PGPASSWORD "$NOM" psql -X -q -v ON_ERROR_STOP=1 -h 127.0.0.1 \
    -U "$UTILISATEUR" -d postgres -tA "$@"
}
my() { # my <conteneur> args…
  local c=$1
  shift
  # shellcheck disable=SC2016
  docker exec -i -e MYSQL_PWD "$c" bash -c \
    'exec "$(command -v mariadb || command -v mysql)" -h127.0.0.1 -uroot "$@"' _ "$@"
}
mg() { # mg <hôte> <javascript>
  docker exec -i "$NOM" mongosh --quiet --host "$1" --port "$PORT" -u "$UTILISATEUR" -p "$MDP" \
    --authenticationDatabase admin --eval "$2"
}

# ── le conteneur ─────────────────────────────────────────────────────────
# Réglages d'appel : PUBLIER=0 (sans port ouvert), RELANCE=no, ARCHIVER=0, BASE_INITIALE.
lancer() {
  local img o=() c=() utilisateur=mysql p
  img=$(image)
  mkdir -p "$D/donnees" "$D/archive/wal" "$D/archive/bases" "$D/init"
  case $MOTEUR in
  postgresql)
    utilisateur=postgres
    # shellcheck disable=SC2016
    echo 'echo "host replication all all scram-sha-256" >>"$PGDATA/pg_hba.conf"' >"$D/init/replication.sh"
    # PGDATA hors de l'emplacement par défaut : celui-ci a changé avec l'image 18.
    o=(-e PGDATA=/donnees/pgdata -e POSTGRES_USER="$UTILISATEUR" -e POSTGRES_PASSWORD="$MDP"
      -e POSTGRES_DB="${BASE_INITIALE:-$BASE}" -v "$D/donnees:/donnees" -v "$D/archive:/archive"
      -v "$D/init:/docker-entrypoint-initdb.d:ro")
    c=(postgres -c wal_level=replica -c max_wal_senders=10 -c wal_keep_size=1GB)
    if [ "$PITR" = 1 ] && [ "${ARCHIVER:-1}" = 1 ]; then
      c+=(-c archive_mode=on -c archive_timeout=60 -c
        "archive_command=gzip <%p >/archive/wal/.%f.tmp && sync /archive/wal/.%f.tmp && mv /archive/wal/.%f.tmp /archive/wal/%f.gz")
    fi
    ;;
  mysql | mariadb)
    p=${MOTEUR^^}
    o=(-e "${p}_ROOT_PASSWORD=$MDP" -e "${p}_USER=$UTILISATEUR" -e "${p}_PASSWORD=$MDP"
      -e "${p}_DATABASE=$BASE" -e MARIADB_AUTO_UPGRADE=1 -v "$D/donnees:/var/lib/mysql"
      -v "$D/archive:/archive")
    # Une VM coupée net peut laisser un journal de relais abîmé : le réplica le jette et reprend
    # auprès de la primaire, qui n'a rien confirmé sans l'écrire dans le sien.
    c=(--server-id="$SERVEUR_ID" --log-bin=binlog --sync-binlog=1
      --relay-log=relais --relay-log-recovery=ON
      --binlog-expire-logs-seconds=$(((PITR == 1 ? FENETRE_J + 8 : 2) * 86400)))
    [ "$MOTEUR" = mariadb ] || c+=(--gtid-mode=ON --enforce-gtid-consistency=ON)
    [ "$ROLE" = primaire ] || c+=(--read-only=1)
    ;;
  mongodb)
    utilisateur=mongodb
    printf %s "$MDP" | sha256sum | cut -c1-64 >"$D/cle"
    chmod 400 "$D/cle"
    o=(-v "$D/donnees:/data/db" -v "$D/cle:/cle")
    # Un réplica naît vide : ses comptes viennent de la primaire.
    [ "$ROLE" = replica ] || o+=(-e MONGO_INITDB_ROOT_USERNAME="$UTILISATEUR"
      -e MONGO_INITDB_ROOT_PASSWORD="$MDP" -e MONGO_INITDB_DATABASE="$BASE")
    c=(mongod --replSet synelia --keyFile /cle --bind_ip_all)
    ;;
  redis)
    utilisateur=redis
    o=(-v "$D/donnees:/data")
    c=(redis-server --appendonly yes --requirepass "$MDP")
    [ "$ROLE" = primaire ] || c+=(--replicaof "$PRIMAIRE" "$PORT" --masterauth "$MDP")
    ;;
  esac
  local cibles=(/archive)
  [ "$MOTEUR" != mongodb ] || cibles+=(/cle)
  docker run --rm --user root --entrypoint chown -v "$D/archive:/archive" \
    $([ "$MOTEUR" != mongodb ] || echo "-v $D/cle:/cle") "$img" -R "$utilisateur" "${cibles[@]}"
  [ "${PUBLIER:-1}" = 0 ] || o+=(-p "$PORT:$PORT")
  docker rm -f "$NOM" >/dev/null 2>&1 || true
  docker run -d --restart "${RELANCE:-unless-stopped}" --name "$NOM" "${o[@]}" "$img" "${c[@]}" >/dev/null
}

arreter() {
  docker stop -t 300 "$NOM" >/dev/null 2>&1 || true
  docker rm -f "$NOM" >/dev/null 2>&1 || true
}

# Le moteur répond, avec les identifiants remis au client, dans son rôle.
repond() {
  local s
  case $MOTEUR in
  postgresql)
    if [ "$ROLE" = replica ]; then
      [ "$(pg -c "select status from pg_stat_wal_receiver")" = streaming ]
    else
      [ "$(pg -c 'select pg_is_in_recovery()')" = f ]
    fi
    ;;
  mysql | mariadb)
    if [ "$ROLE" = replica ]; then
      s=$(my "$NOM" -e 'SHOW REPLICA STATUS\G')
      [ "$(grep -cE '(Slave|Replica)_(IO|SQL)_Running: Yes' <<<"$s")" = 2 ]
    else
      my "$NOM" -e 'SELECT 1' >/dev/null
    fi
    ;;
  mongodb)
    s=$([ "$ROLE" = replica ] && echo secondary || echo isWritablePrimary)
    [ "$(mg "$(ip_locale)" "db.hello().$s")" = true ]
    ;;
  redis)
    s=$(docker exec -e REDISCLI_AUTH "$NOM" redis-cli info replication | tr -d '\r')
    if [ "$ROLE" = replica ]; then
      grep -q '^master_link_status:up' <<<"$s" && grep -q '^master_sync_in_progress:0' <<<"$s"
    else
      grep -q '^role:master' <<<"$s"
    fi
    ;;
  esac
} 2>/dev/null

attendre() { # attendre <secondes> [commande]
  local fin=$((SECONDS + $1)) essais
  shift
  [ $# -gt 0 ] || set -- repond
  until "$@"; do
    # Un moteur qui retombe à chaque démarrage ne répondra pas : inutile d'aller au bout.
    essais=$(docker inspect -f '{{.RestartCount}}' "$NOM" 2>/dev/null) || essais=0
    { [ $SECONDS -lt $fin ] && [ "$essais" -lt 6 ]; } ||
      mourir "Le moteur ne répond pas : $(docker logs --tail 3 "$NOM" 2>&1 | tr '\n' ' ' | tail -c 250)"
    sleep 2
  done
}

# ── installation ─────────────────────────────────────────────────────────
unite() { # unite <nom> <commande> <calendrier>
  printf '[Unit]\nDescription=Synelia base managee : %s\n[Service]\nType=oneshot\nExecStart=/bin/bash %s/base.sh %s\n' \
    "$1" "$D" "$2" >"/etc/systemd/system/synelia-base-$1.service"
  printf '[Timer]\nOnCalendar=%s\nPersistent=true\nAccuracySec=1s\n[Install]\nWantedBy=timers.target\n' \
    "$3" >"/etc/systemd/system/synelia-base-$1.timer"
  systemctl daemon-reload
  systemctl enable --now "synelia-base-$1.timer" >/dev/null 2>&1
}

preparer() {
  [ "$CONSOLE" = 0 ] || unite battement battement '*:*:00'
  # Les verrous d'apt et la configuration du premier démarrage passent d'abord.
  ! command -v cloud-init >/dev/null || timeout 600 cloud-init status --wait >/dev/null 2>&1 || true
  if ! command -v docker >/dev/null; then
    { apt-get -o DPkg::Lock::Timeout=600 update -q &&
      DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -q docker.io; } ||
      mourir "Docker n'a pas pu être installé dans la VM."
  fi
  systemctl enable --now docker
  attendre 300 docker info >/dev/null 2>&1
  tirer
}

tirer() {
  local i
  docker image inspect "$(image)" >/dev/null 2>&1 && return
  for i in 1 2 3; do
    docker pull -q "$(image)" && return
    sleep $((i * 5))
  done
  mourir "L'image $(image) n'a pas pu être téléchargée."
}

installer() {
  lancer
  if [ "$MOTEUR" = mongodb ]; then
    # Un jeu de réplicas à un membre : un réplica pourra s'y joindre sans redémarrage.
    attendre 300 initier_mongo
  fi
  attendre 600
  proteger
}

initier_mongo() {
  mg "$(ip_locale)" "try { rs.status().ok } catch (e) {
    rs.initiate({_id: 'synelia', members: [{_id: 0, host: '$(ip_locale):$PORT'}]}).ok }" >/dev/null 2>&1
}

proteger() {
  unite entretien entretien daily
  [ "$PITR" = 0 ] || sauver
}

# ── réplica ──────────────────────────────────────────────────────────────
repliquer() {
  PRIMAIRE=$1
  sed -i '/^PRIMAIRE=/d' "$D/env"
  echo "PRIMAIRE=$PRIMAIRE" >>"$D/env"
  arreter
  rm -rf "$D/donnees"
  mkdir -p "$D/donnees"
  case $MOTEUR in
  postgresql)
    docker run --rm --user root -v "$D/donnees:/donnees" --entrypoint chown "$(image)" postgres /donnees
    docker run --rm --user postgres -e PGPASSWORD -v "$D/donnees:/donnees" --entrypoint pg_basebackup \
      "$(image)" -h "$PRIMAIRE" -p "$PORT" -U "$UTILISATEUR" -D /donnees/pgdata -R -X stream -c fast ||
      mourir "La copie depuis la primaire a échoué."
    lancer
    ;;
  mysql | mariadb)
    lancer
    attendre 600 my "$NOM" -e 'SELECT 1' >/dev/null 2>&1
    vider_gtid
    # shellcheck disable=SC2016
    docker exec -e MYSQL_PWD "$NOM" bash -c 'set -o pipefail
      if command -v mariadb-dump >/dev/null; then
        mariadb-dump -h "$1" -P "$2" -uroot --all-databases --single-transaction --routines \
          --events --flush-privileges --master-data=1 --gtid | mariadb -h127.0.0.1 -uroot
      else
        mysqldump -h "$1" -P "$2" -uroot --all-databases --single-transaction --routines \
          --events --flush-privileges --source-data=1 --get-server-public-key | mysql -h127.0.0.1 -uroot
      fi' _ "$PRIMAIRE" "$PORT" || mourir "La copie depuis la primaire a échoué."
    suivre "$NOM" "$PRIMAIRE" "$PORT" gtid
    my "$NOM" -e 'START REPLICA'
    ;;
  mongodb)
    lancer
    attendre 300 docker exec "$NOM" mongosh --quiet --eval 'db.hello().ok' >/dev/null 2>&1
    # Sans voix ni priorité : la perte du réplica ne fait jamais tomber la primaire.
    mg "$PRIMAIRE" "const h = '$(ip_locale):$PORT';
      if (!rs.conf().members.some(m => m.host === h)) rs.add({host: h, priority: 0, votes: 0})" ||
      mourir "La primaire a refusé le réplica."
    ;;
  redis) lancer ;;
  esac
  attendre 3600
}

vider_gtid() {
  my "$NOM" -e 'RESET BINARY LOGS AND GTIDS' 2>/dev/null || my "$NOM" -e 'RESET MASTER'
}

# Essais toutes les 10 s (60 par défaut) et sans fin : MySQL 8.4 abandonne au dixième, et un
# réplica resterait figé après une primaire éteinte dix minutes.
suivre() { # suivre <conteneur> <hôte> <port> gtid | <fichier> <position>
  local fin
  if [ "$MOTEUR" = mariadb ]; then
    [ "$4" = gtid ] && fin='MASTER_USE_GTID=slave_pos' ||
      fin="MASTER_USE_GTID=no, MASTER_LOG_FILE='$4', MASTER_LOG_POS=$5"
    my "$1" -e "CHANGE MASTER TO MASTER_HOST='$2', MASTER_PORT=$3, MASTER_USER='root',
      MASTER_PASSWORD='$MDP', MASTER_CONNECT_RETRY=10, $fin"
  else
    [ "$4" = gtid ] && fin='SOURCE_AUTO_POSITION=1' ||
      fin="SOURCE_AUTO_POSITION=0, SOURCE_LOG_FILE='$4', SOURCE_LOG_POS=$5"
    my "$1" -e "CHANGE REPLICATION SOURCE TO SOURCE_HOST='$2', SOURCE_PORT=$3, SOURCE_USER='root',
      SOURCE_PASSWORD='$MDP', GET_SOURCE_PUBLIC_KEY=1,
      SOURCE_CONNECT_RETRY=10, SOURCE_RETRY_COUNT=0, $fin"
  fi
}

# ── sauvegardes de base (PITR) ───────────────────────────────────────────
# ponytail: sur le disque de la VM, donc contre une erreur de manipulation, pas contre la
# perte de la VM ; les déposer sur le stockage objet quand il sera joignable des Espaces.
sauver() {
  local t=$D/archive/bases/.encours
  rm -rf "$t"
  mkdir -p "$t"
  touch "$t/debut"
  case $MOTEUR in
  postgresql)
    chown -R --reference="$D/archive" "$t"
    docker exec -u postgres -e PGPASSWORD "$NOM" pg_basebackup -h 127.0.0.1 -U "$UTILISATEUR" \
      -D /archive/bases/.encours/pg -Ft -z -X none -c fast
    ;;
  mysql | mariadb)
    # shellcheck disable=SC2016
    docker exec -e MYSQL_PWD "$NOM" bash -c 'set -o pipefail
      o="--all-databases --single-transaction --routines --events --flush-privileges --flush-logs"
      if command -v mariadb-dump >/dev/null; then
        mariadb-dump -h127.0.0.1 -uroot $o --master-data=2
      else
        mysqldump -h127.0.0.1 -uroot $o --source-data=2
      fi | gzip' >"$t/dump.sql.gz"
    ;;
  esac || mourir "La sauvegarde de base a échoué."
  sync
  # Datée de sa fin : tout instant postérieur se rejoue depuis elle.
  mv "$t" "$D/archive/bases/$(date +%s)"
}

bases() { find "$D/archive/bases" -mindepth 1 -maxdepth 1 -name '[0-9]*' -printf '%f\n' 2>/dev/null | sort -n; }

entretien() {
  exec 9>"$D/verrou"
  flock -n 9 || return 0
  [ "$PITR" = 1 ] && [ "$ROLE" = primaire ] && [ ! -e "$D/en_cours" ] || return 0
  local derniere b limite
  derniere=$(bases | tail -1)
  [ $((${derniere:-0} + 7 * 86400)) -gt "$(date +%s)" ] || sauver
  # On garde la dernière sauvegarde antérieure à la fenêtre : c'est elle qui en couvre le début.
  limite=$(($(date +%s) - FENETRE_J * 86400))
  while [ "$(bases | wc -l)" -gt 1 ]; do
    b=$(bases | sed -n 2p)
    # Disque plein aux quatre cinquièmes : la fenêtre se raccourcit plutôt que d'arrêter la base.
    [ "$b" -le "$limite" ] ||
      [ "$(df --output=pcent "$D" | tail -1 | tr -dc 0-9)" -ge 80 ] || break
    rm -rf "$D/archive/bases/$(bases | head -1)"
  done
  b=$(bases | head -1)
  find "$D/archive/wal" -name '*.gz' ! -name '*.history.gz' ! -newer "$D/archive/bases/$b/debut" -delete
}

# ── restauration à un instant, dans un clone de la VM ────────────────────
restaurer() {
  local instant=$1 b x
  # Le clone démarre avec les données de l'origine : la reprise après coupure d'abord.
  attendre 900 origine_prete
  for x in $(bases); do [ "$x" -gt "$instant" ] || b=$x; done
  [ -n "${b:-}" ] || mourir "Aucune sauvegarde n'est antérieure à cet instant : la première date du $(date -d "@$(bases | head -1)" '+%F %T') GMT."
  b=$D/archive/bases/$b
  arreter
  rm -rf "$D/avant"
  mv "$D/donnees" "$D/avant"
  case $MOTEUR in
  postgresql) restaurer_pg "$b" "$instant" ;;
  mysql | mariadb) restaurer_my "$b" "$instant" ;;
  *) mourir "Restauration à un instant non portée pour $MOTEUR." ;;
  esac
  rm -rf "$D/avant" "$D/archive"
  arreter
  lancer
  attendre 600
  proteger
}

origine_prete() {
  case $MOTEUR in
  postgresql) pg -c 'select 1' ;;
  *) my "$NOM" -e 'SELECT 1' ;;
  esac >/dev/null 2>&1
}

restaurer_pg() {
  local f cible
  # Les journaux pas encore archivés sont dans le clone : ils couvrent les dernières secondes.
  for f in "$D"/avant/pgdata/pg_wal/????????????????????????; do
    [ -e "$D/archive/wal/$(basename "$f").gz" ] || gzip <"$f" >"$D/archive/wal/$(basename "$f").gz"
  done
  chown -R --reference="$D/avant/pgdata" "$D/archive"
  cible=$(date -d "@$2" '+%F %T+00')
  essayer rejouer_pg "$1" "$cible"
  if [ $CODE != 0 ]; then
    # Aucune écriture après l'instant demandé : la fin des journaux EST l'état à cet instant.
    docker logs "$NOM" 2>&1 | grep 'recovery ended before configured recovery target' ||
      mourir "Le rejeu des journaux a échoué : $(docker logs --tail 3 "$NOM" 2>&1 | tr '\n' ' ' | tail -c 250)"
    essayer rejouer_pg "$1" ''
    [ $CODE = 0 ] || mourir "Le rejeu des journaux a échoué."
  fi
  pg -c 'ALTER SYSTEM RESET restore_command' -c 'ALTER SYSTEM RESET recovery_target_time' \
    -c 'ALTER SYSTEM RESET recovery_target_action'
}

rejouer_pg() { # rejouer_pg <sauvegarde> <instant ou vide>
  local p=$D/donnees/pgdata
  docker rm -f "$NOM" >/dev/null 2>&1 || true
  rm -rf "$D/donnees"
  mkdir -p "$p"
  tar xzf "$1/pg/base.tar.gz" -C "$p" --numeric-owner
  {
    echo "restore_command = 'gunzip </archive/wal/%f.gz >%p'"
    [ -z "$2" ] || printf "recovery_target_time = '%s'\nrecovery_target_action = 'promote'\n" "$2"
  } >>"$p/postgresql.auto.conf"
  touch "$p/recovery.signal"
  chown -R --reference="$D/avant/pgdata" "$D/donnees"
  chmod 700 "$p"
  PUBLIER=0 RELANCE=no ARCHIVER=0 lancer
  while [ "$(docker inspect -f '{{.State.Running}}' "$NOM")" = true ]; do
    [ "$(pg -c 'select pg_is_in_recovery()' 2>/dev/null)" != f ] || return 0
    sleep 2
  done
  return 1
}

restaurer_my() {
  local depart fichier pos arret s fin
  # shellcheck disable=SC2016
  depart=$(zcat "$1/dump.sql.gz" 2>/dev/null | grep -m1 -oE "(MASTER|SOURCE)_LOG_FILE='[^']+', (MASTER|SOURCE)_LOG_POS=[0-9]+" || true)
  fichier=$(sed "s/.*FILE='\([^']*\)'.*/\1/" <<<"$depart")
  pos=${depart##*=}
  [ -n "$fichier" ] || mourir "Sauvegarde de base illisible."
  arret=$(python3 - "$D/avant" "$fichier" "$2" <<'PY'
# Où s'arrêter : le début de la première transaction validée après l'instant demandé.
# Lit les seuls en-têtes d'événements (19 octets, communs à MySQL et MariaDB).
import glob, os, struct, sys
dossier, premier, instant = sys.argv[1], sys.argv[2], int(sys.argv[3])
for f in sorted(x for x in glob.glob(dossier + "/binlog.[0-9]*") if not x.endswith(".idx")):
    nom = os.path.basename(f)
    if nom < premier:
        continue
    taille, pos, transaction = os.path.getsize(f), 4, None
    with open(f, "rb") as h:
        while pos + 19 <= taille:
            h.seek(pos)
            quand, type_, _, longueur = struct.unpack("<IBII", h.read(13))
            if longueur < 19 or pos + longueur > taille:
                break  # fin de fichier coupée net : le serveur l'ignore aussi
            if type_ in (33, 34, 42, 162):  # GTID, GTID anonyme, GTID balisé, GTID MariaDB
                transaction = pos
            # Arrêt, rotation, en-têtes, point de contrôle : hors de toute transaction. Datés
            # d'après l'instant, ils feraient écarter la dernière, validée avant lui.
            elif type_ in (3, 4, 15, 35, 161, 163, 164):
                transaction = None
            if transaction and quand > instant:
                print(nom, transaction)
                sys.exit()
            pos += longueur
    fin = (nom, pos)
print(*fin)
PY
)
  docker network create synelia-base >/dev/null 2>&1 || true
  docker rm -f base-avant >/dev/null 2>&1 || true
  local gtid=()
  [ "$MOTEUR" = mariadb ] || gtid=(--gtid-mode=ON --enforce-gtid-consistency=ON)
  docker run -d --name base-avant --network synelia-base -v "$D/avant:/var/lib/mysql" "$(image)" \
    --server-id=4294967294 --log-bin=binlog "${gtid[@]}" --binlog-expire-logs-seconds=0 >/dev/null
  PUBLIER=0 lancer
  docker network connect synelia-base "$NOM"
  attendre 600 my base-avant -e 'SELECT 1' >/dev/null 2>&1
  attendre 600 my "$NOM" -e 'SELECT 1' >/dev/null 2>&1
  vider_gtid
  zcat "$1/dump.sql.gz" | my "$NOM" || mourir "Le chargement de la sauvegarde a échoué."
  # shellcheck disable=SC2086
  if [ "$arret" != "$fichier $pos" ]; then
    # Le nouveau moteur suit l'ancien, comme un réplica, et s'arrête à l'instant demandé.
    suivre "$NOM" base-avant 3306 "$fichier" "$pos"
    s=$([ "$MOTEUR" = mariadb ] && echo MASTER || echo SOURCE)
    my "$NOM" -e "START REPLICA UNTIL ${s}_LOG_FILE='${arret% *}', ${s}_LOG_POS=${arret#* }"
    fin=$((SECONDS + 7200))
    while s=$(my "$NOM" -e 'SHOW REPLICA STATUS\G') && grep -qE '(Slave|Replica)_SQL_Running: Yes' <<<"$s"; do
      ! grep -qE 'Last_IO_Errno: [1-9]' <<<"$s" && [ $SECONDS -lt $fin ] || break
      sleep 1
    done
    ! grep -qE '(Last_(IO|SQL)_Errno: [1-9]|SQL_Running: Yes)' <<<"$s" ||
      mourir "Le rejeu des journaux a échoué : $(grep -E 'Last_(IO|SQL)_Error: .' <<<"$s" | tr '\n' ' ' | tail -c 250)"
    my "$NOM" -e 'STOP REPLICA; RESET REPLICA ALL'
  fi
  docker rm -f base-avant >/dev/null
  docker network disconnect synelia-base "$NOM"
}

# ── version, PITR ────────────────────────────────────────────────────────
# `env.neuf` devient `env` si le moteur répond avec lui ; sinon données et réglages reviennent.
appliquer() {
  local ancienne=$VERSION neuve besoin libre
  cp -p "$D/env" "$D/env.ancien"
  # shellcheck disable=SC1091
  . "$D/env.neuf"
  neuve=$VERSION
  tirer
  if [ "$VERSION" != "$ancienne" ]; then
    besoin=$(du -sk "$D/donnees" | cut -f1)
    libre=$(df --output=avail -k "$D" | tail -1)
    [ "$libre" -gt $((besoin * 12 / 10)) ] ||
      mourir "Espace disque insuffisant pour garder une copie avant la montée de version : agrandissez la base d'abord."
  fi
  rm -rf "$D/avant" "$D/montee"
  essayer monter "$ancienne"
  if [ $CODE = 0 ]; then
    mv "$D/env.neuf" "$D/env"
    rm -f "$D/env.ancien"
    rm -rf "$D/avant" "$D/montee"
    # D'une version majeure à l'autre, les sauvegardes de base ne se rejouent plus.
    if [ "$MAJEURE" = 1 ] || [ "$PITR" = 0 ]; then rm -rf "$D"/archive/*/*; fi
    [ "$PITR" = 0 ] || [ -n "$(bases)" ] || sauver
    return
  fi
  # shellcheck disable=SC1091
  . "$D/env.ancien"
  arreter
  if [ -d "$D/avant" ]; then
    rm -rf "$D/donnees"
    mv "$D/avant" "$D/donnees"
  fi
  lancer
  attendre 600
  mourir "Le moteur n'a pas démarré en version $neuve ; la version $ancienne est rétablie, sans perte."
}

monter() {
  local b
  if [ "$1" = "$VERSION" ]; then
    arreter
  elif [ "$MOTEUR" = postgresql ] && [ "$MAJEURE" = 1 ]; then
    # PostgreSQL ne lit pas les fichiers d'une autre version majeure : export puis import,
    # port fermé pour qu'aucune écriture ne se perde entre les deux.
    mkdir -p "$D/montee"
    arreter
    VERSION=$1 PUBLIER=0 ARCHIVER=0 lancer
    attendre 600
    outil() { docker run --rm -i --network "container:$NOM" -e PGPASSWORD -v "$D/montee:/montee" --entrypoint "$1" "$(image)" -h 127.0.0.1 -U "$UTILISATEUR" "${@:2}"; }
    outil pg_dumpall --globals-only | grep -vx "CREATE ROLE $UTILISATEUR;" >"$D/montee/roles.sql"
    pg -c "select oid from pg_database where not datistemplate order by oid" >"$D/montee/liste"
    while read -r b; do
      outil pg_dump -Fc -f "/montee/$b.dump" "$(pg -c "select 'dbname=''' || replace(replace(datname, '\\', '\\\\'), '''', '\\''') || '''' from pg_database where oid=$b" </dev/null)" </dev/null
    done <"$D/montee/liste"
    pg -c "select oid from pg_database where datname='postgres'" >"$D/montee/defaut"
    arreter
    mv "$D/donnees" "$D/avant"
    BASE_INITIALE=postgres PUBLIER=0 ARCHIVER=0 lancer
    attendre 600
    pg <"$D/montee/roles.sql"
    while read -r b; do
      if [ "$b" = "$(cat "$D/montee/defaut")" ]; then
        outil pg_restore --exit-on-error -d postgres "/montee/$b.dump" </dev/null
      else
        outil pg_restore --exit-on-error -C -d postgres "/montee/$b.dump" </dev/null
      fi
    done <"$D/montee/liste"
    docker exec -u postgres -e PGPASSWORD "$NOM" vacuumdb -h 127.0.0.1 -U "$UTILISATEUR" --all --analyze-only -q
    arreter
  else
    arreter
    cp -a --reflink=auto "$D/donnees" "$D/avant"
  fi
  lancer
  attendre 600
}

# ── état ─────────────────────────────────────────────────────────────────
etat() {
  local e=ok service=ko raison=
  ! repond || service=ok
  if [ -e "$D/en_cours" ]; then
    e=attente
  elif [ -e "$D/echec" ]; then
    e=echec raison=$(tr '\n' ' ' <"$D/echec" | cut -c1-400)
  elif [ $service = ko ]; then
    e=panne
  fi
  echo "SYNELIA-BASE ts=$(date +%s) op=$OP etat=$e service=$service depuis=$(bases | head -1) raison=$raison"
}

operation() {
  preparer
  "$@"
}

faire() {
  touch "$D/en_cours"
  rm -f "$D/echec"
  essayer operation "$@" >>"$D/journal.log" 2>&1
  # `appliquer` part de l'ancien `env` : l'opération annoncée doit être la nouvelle.
  if [ -e "$D/env.neuf" ]; then
    sed -i "/^OP=/d" "$D/env"
    grep '^OP=' "$D/env.neuf" >>"$D/env"
    rm -f "$D/env.neuf" "$D/env.ancien"
  fi
  [ $CODE = 0 ] || [ -e "$D/echec" ] ||
    echo "Opération interrompue : $(grep -vE "^$|^Run 'docker" "$D/journal.log" | tail -n 1 | cut -c1-250)" >"$D/echec"
  rm -f "$D/en_cours"
  return $CODE
}

case ${1:-} in
faire | entretien | etat) "$@" ;;
battement) etat >/dev/console ;;
*)
  sed -n '5,9p' "$0" >&2
  exit 2
  ;;
esac
