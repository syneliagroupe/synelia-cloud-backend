"""Ce qu'il faut pour qu'un modèle ou une base tourne vraiment : image, volumes, commande.

Les fiches de `modules/modeles` présentent le catalogue ; cette table l'installe. L'image d'un
modèle est choisie ici et pas par le client : volumes, variables et compte d'administration ne
valent que pour elle.

Un produit qui ouvre son assistant d'installation au premier visiteur donnerait l'application à
n'importe qui, son adresse étant publique. Chaque modèle reçoit donc un compte d'administration
dont le mot de passe se lit dans les identifiants du service."""

from __future__ import annotations

import json
import secrets as alea
from collections.abc import Callable
from dataclasses import asdict, dataclass
from urllib.parse import quote

from synelia_contract import modeles as m
from synelia_kernel import erreurs


@dataclass(frozen=True)
class Recette:
    """Gardée avec les secrets du service à sa création : une fiche d'avant n'en a pas, et
    changer cette table ne déplace pas les données de ce qui tourne déjà."""

    volumes: tuple[str, ...] = ()
    lancement: tuple[str, ...] = ()  # remplace l'entrée de l'image
    attente_s: int = 60  # délai laissé au port pour s'ouvrir
    gid: int | None = None  # groupe d'une image sans root : Kubernetes doit lui donner le volume

    def json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def lire(cls, brut: str | None) -> Recette:
        d = json.loads(brut or "{}")
        return cls(**{k: tuple(v) if isinstance(v, list) else v for k, v in d.items()})


@dataclass(frozen=True)
class Acces:
    """Ce qu'un modèle doit connaître de son installation."""

    email: str
    mot_de_passe: str
    port: int
    url: str | None = None  # inconnue sur Kubernetes, sans nom provisoire
    base_hote: str = ""
    base_mdp: str = ""


@dataclass(frozen=True)
class Modele:
    image: str | None  # aucune : le client apporte son dépôt ou son image
    variables: Callable[[Acces], dict[str, str]]
    recette: Recette = Recette()
    base: tuple[str, str] | None = None  # moteur, version
    compte: str | None = None  # identifiant de connexion ; « email » : celui du demandeur
    vm_dediee: bool = False


BASE_COMPAGNE = m.Ressources(cpu=0.5, ramMo=512, diskGo=10)
IDENT_BASE = "app"  # utilisateur et base d'une base compagne


def part_application(total: m.Ressources) -> m.Ressources:
    """Ce qui reste à l'application, sa base servie : le prix de la fiche couvre les deux."""
    b = BASE_COMPAGNE
    return m.Ressources(
        cpu=max(total.cpu - b.cpu, 0.5),
        ramMo=max(total.ramMo - b.ramMo, 512),
        diskGo=max(total.diskGo - b.diskGo, 5),
    )


def _bash(script: str) -> tuple[str, ...]:
    return ("bash", "-c", script)


def _wordpress(a: Acces) -> dict[str, str]:
    return {
        "WORDPRESS_DB_HOST": a.base_hote,
        "WORDPRESS_DB_USER": IDENT_BASE,
        "WORDPRESS_DB_PASSWORD": a.base_mdp,
        "WORDPRESS_DB_NAME": IDENT_BASE,
        # L'adresse suit le nom demandé : un domaine ajouté plus tard marche sans réglage. Seuls
        # les noms routés arrivent ici. L'image officielle lit le HTTPS dans `X-Forwarded-Proto`.
        "WORDPRESS_CONFIG_EXTRA": "$synelia = (empty($_SERVER['HTTPS']) ? 'http://' : 'https://')"
        " . ($_SERVER['HTTP_HOST'] ?? 'localhost');"
        " define('WP_HOME', $synelia); define('WP_SITEURL', $synelia);",
        "COMPTE_EMAIL": a.email,
        "COMPTE_MOT_DE_PASSE": a.mot_de_passe,
    }


# `apache2ctl -t` fait poser les fichiers par l'entrée officielle sans rien servir encore.
_LANCER_WORDPRESS = _bash(
    """docker-entrypoint.sh apache2ctl -t >/dev/null 2>&1
cat >/tmp/installer.php <<'PHP'
<?php
define('WP_INSTALLING', true);
require '/var/www/html/wp-load.php';
require ABSPATH . 'wp-admin/includes/upgrade.php';
if (!is_blog_installed()) {
    wp_install('Mon site', 'admin', getenv('COMPTE_EMAIL'), true, '', getenv('COMPTE_MOT_DE_PASSE'));
}
echo is_blog_installed() ? 'INSTALLE' : '';
PHP
su -s /bin/sh www-data -c 'php /tmp/installer.php' | grep -q INSTALLE || {
  echo "Installation de WordPress impossible." >&2; exit 1; }
exec docker-entrypoint.sh apache2-foreground"""
)


def _odoo(a: Acces) -> dict[str, str]:
    return {
        "PGHOST": a.base_hote,
        "PGUSER": IDENT_BASE,
        "PGPASSWORD": a.base_mdp,
        "ODOO_MASTER_PASSWORD": alea.token_urlsafe(24),
        "COMPTE_EMAIL": a.email,
        "COMPTE_MOT_DE_PASSE": a.mot_de_passe,
    }


# Odoo naît avec admin/admin : le mot de passe est changé avant que le port ne s'ouvre. Le témoin
# est posé après ; une installation interrompue recommence.
_LANCER_ODOO = _bash(
    f"""set -e
umask 077
cat >/tmp/odoo.conf <<CONF
[options]
addons_path = /mnt/extra-addons
data_dir = /var/lib/odoo
http_interface = 0.0.0.0
db_host = $PGHOST
db_port = 5432
db_user = $PGUSER
db_password = $PGPASSWORD
db_name = {IDENT_BASE}
list_db = False
admin_passwd = $ODOO_MASTER_PASSWORD
proxy_mode = True
CONF
if [ ! -e /var/lib/odoo/.installe ]; then
  odoo -c /tmp/odoo.conf -i base --without-demo=all --stop-after-init
  odoo shell -c /tmp/odoo.conf --no-http <<'PY'
import os
env.ref('base.user_admin').write({{'login': os.environ['COMPTE_EMAIL'], 'password': os.environ['COMPTE_MOT_DE_PASSE']}})
env.cr.commit()
open('/var/lib/odoo/.installe', 'w').close()
PY
  [ -e /var/lib/odoo/.installe ]
fi
exec odoo -c /tmp/odoo.conf"""
)


def _n8n(a: Acces) -> dict[str, str]:
    return {
        **({"WEBHOOK_URL": f"{a.url}/", "N8N_EDITOR_BASE_URL": a.url} if a.url else {}),
        "N8N_ENCRYPTION_KEY": alea.token_hex(24),
        "N8N_PROXY_HOPS": "1",
        "N8N_LISTEN_ADDRESS": "0.0.0.0",  # « :: » par défaut : absent d'un hôte sans IPv6
        "N8N_DIAGNOSTICS_ENABLED": "false",
        "N8N_INSTANCE_OWNER_MANAGED_BY_ENV": "true",
        "N8N_INSTANCE_OWNER_EMAIL": a.email,
        "N8N_INSTANCE_OWNER_FIRST_NAME": "Admin",
        "N8N_INSTANCE_OWNER_LAST_NAME": "Admin",
        "COMPTE_MOT_DE_PASSE": a.mot_de_passe,
    }


# n8n n'accepte le mot de passe du propriétaire que haché par bcrypt : il en porte la bibliothèque.
_LANCER_N8N = (
    "tini",
    "--",
    "sh",
    "-c",
    """export N8N_INSTANCE_OWNER_PASSWORD_HASH="$(node -e '
const b = require("/usr/local/lib/node_modules/n8n/node_modules/bcryptjs");
process.stdout.write(b.hashSync(process.env.COMPTE_MOT_DE_PASSE, 10));')"
[ -n "$N8N_INSTANCE_OWNER_PASSWORD_HASH" ] || exit 1
exec /docker-entrypoint.sh""",
)


def _metabase(a: Acces) -> dict[str, str]:
    return {
        **({"MB_SITE_URL": a.url} if a.url else {}),
        "MB_DB_TYPE": "postgres",
        "MB_DB_HOST": a.base_hote,
        "MB_DB_PORT": "5432",
        "MB_DB_DBNAME": IDENT_BASE,
        "MB_DB_USER": IDENT_BASE,
        "MB_DB_PASS": a.base_mdp,
        "COMPTE_EMAIL": a.email,
        "COMPTE_MOT_DE_PASSE": a.mot_de_passe,
    }


# Metabase n'a pas de compte initial par variable : on remplit son formulaire dès qu'il répond.
_LANCER_METABASE = _bash(
    """(
api=http://localhost:3000/api
until p=$(curl -fs $api/session/properties); do sleep 1; done
case "$p" in *'"has-user-setup":true'*) exit 0;; esac
jeton=$(printf %s "$p" | sed -n 's/.*"setup-token":"\\([^"]*\\)".*/\\1/p')
curl -fsS -o /dev/null -H 'Content-Type: application/json' $api/setup -d @- <<CORPS
{"token":"$jeton","user":{"first_name":"Admin","last_name":"Admin","email":"$COMPTE_EMAIL","password":"$COMPTE_MOT_DE_PASSE"},"prefs":{"site_name":"Metabase","allow_tracking":false}}
CORPS
) &
exec /app/run_metabase.sh"""
)


def _gitlab(a: Acces) -> dict[str, str]:
    # Le TLS se termine à l'entrée. Moins de processus que par défaut : une petite équipe.
    reglages = [
        f"external_url '{a.url}'",
        "nginx['listen_port'] = 80",
        "nginx['listen_https'] = false",
        "letsencrypt['enable'] = false",
        "puma['worker_processes'] = 2",
        "sidekiq['concurrency'] = 10",
        "prometheus_monitoring['enable'] = false",
        "gitlab_rails['gitlab_signup_enabled'] = false",
    ]
    return {
        "GITLAB_OMNIBUS_CONFIG": "; ".join(reglages),
        "GITLAB_ROOT_PASSWORD": a.mot_de_passe,
    }


def _nextcloud(a: Acces) -> dict[str, str]:
    return {
        "POSTGRES_HOST": a.base_hote,
        "POSTGRES_USER": IDENT_BASE,
        "POSTGRES_PASSWORD": a.base_mdp,
        "POSTGRES_DB": IDENT_BASE,
        "NEXTCLOUD_ADMIN_USER": "admin",
        "NEXTCLOUD_ADMIN_PASSWORD": a.mot_de_passe,
        "NEXTCLOUD_TRUSTED_DOMAINS": "*",  # seuls les noms routés arrivent ici
        "OVERWRITEPROTOCOL": "https",
        "TRUSTED_PROXIES": "10.0.0.0/8 172.16.0.0/12 192.168.0.0/16",
    }


def _grafana(a: Acces) -> dict[str, str]:
    return {
        **({"GF_SERVER_ROOT_URL": a.url} if a.url else {}),
        "GF_SECURITY_ADMIN_PASSWORD": a.mot_de_passe,
        "GF_ANALYTICS_REPORTING_ENABLED": "false",
    }


def _vaultwarden(a: Acces) -> dict[str, str]:
    return {
        **({"DOMAIN": a.url} if a.url else {}),
        "ADMIN_TOKEN": a.mot_de_passe,
        "SIGNUPS_ALLOWED": "false",
    }


# Port d'écoute d'usage de chaque moteur : même table que l'écran `nouveau-service` de la console.
PORTS: dict[str, int] = {
    "postgresql": 5432,
    "mysql": 3306,
    "mariadb": 3306,
    "mongodb": 27017,
    "redis": 6379,
    "clickhouse": 9000,
}


def _cadre(moteur: str | None) -> Callable[[Acces], dict[str, str]]:
    """Un cadre applicatif : le code vient du client, la plateforme lui donne port et base."""

    def variables(a: Acces) -> dict[str, str]:
        env = {"PORT": str(a.port), "HOSTNAME": "0.0.0.0"}  # noqa: S104 — dans le conteneur
        if not moteur:
            return env
        port = PORTS[moteur]
        return env | {
            "DATABASE_URL": uri_base(moteur, IDENT_BASE, a.base_mdp, a.base_hote, port, IDENT_BASE),
            "DB_CONNECTION": {"postgresql": "pgsql"}.get(moteur, moteur),  # vocabulaire de Laravel
            "DB_HOST": a.base_hote,
            "DB_PORT": str(port),
            "DB_DATABASE": IDENT_BASE,
            "DB_USERNAME": IDENT_BASE,
            "DB_PASSWORD": a.base_mdp,
        }

    return variables


_POSTGRES = ("postgresql", "17")

MODELES: dict[str, Modele] = {
    "wordpress": Modele(
        "wordpress:7.2-apache",
        _wordpress,
        Recette(("/var/www/html",), _LANCER_WORDPRESS, 240),
        ("mariadb", "11.8"),
        "admin",
    ),
    "odoo": Modele(
        "odoo:20.0",
        _odoo,
        Recette(("/var/lib/odoo", "/mnt/extra-addons"), _LANCER_ODOO, 900, 101),
        _POSTGRES,
        "email",
    ),
    "n8n": Modele(
        "n8nio/n8n:3.7.9",
        _n8n,
        Recette(("/home/node/.n8n",), _LANCER_N8N, 180, 1000),
        None,
        "email",
    ),
    "metabase": Modele(
        "metabase/metabase:v0.66.x",
        _metabase,
        Recette((), _LANCER_METABASE, 600),
        _POSTGRES,
        "email",
    ),
    "gitlab": Modele(
        "gitlab/gitlab-ce:19.7.0-ce.0",
        _gitlab,
        Recette(("/etc/gitlab", "/var/opt/gitlab"), (), 1500),
        None,
        "root",
        vm_dediee=True,
    ),
    "nextcloud": Modele(
        "nextcloud:35-apache",
        _nextcloud,
        Recette(("/var/www/html",), (), 420),
        _POSTGRES,
        "admin",
    ),
    "grafana": Modele(
        "grafana/grafana:13.4",
        _grafana,
        Recette(("/var/lib/grafana",), (), 180, 472),
        None,
        "admin",
    ),
    "vaultwarden": Modele(
        "vaultwarden/server:1.38.0", _vaultwarden, Recette(("/data",)), None, "admin"
    ),
    "nextjs": Modele(None, _cadre(None)),
    "django": Modele(None, _cadre("postgresql"), base=_POSTGRES),
    "laravel": Modele(None, _cadre("mysql"), base=("mysql", "8.4")),
}

_SENSIBLE = ("PASS", "KEY", "TOKEN", "DATABASE_URL")


def variables_modele(modele: Modele, acces: Acces) -> list[m.VariableEnvironnement]:
    return [
        m.VariableEnvironnement(
            cle=k, valeur=v, secret=any(x in k for x in _SENSIBLE), scope="runtime"
        )
        for k, v in modele.variables(acces).items()
    ]


# ─────────────── Bases ───────────────

# Sans version demandée : jamais « latest », dont un changement majeur rendrait les données
# illisibles au prochain démarrage.
VERSIONS: dict[str, str] = {
    "postgresql": "17",
    "mysql": "8.4",
    "mariadb": "11.8",
    "mongodb": "8",
    "redis": "8",
    "clickhouse": "26.12",
}

_DONNEES: dict[str, str] = {
    "postgresql": "/var/lib/postgresql/data",
    "mysql": "/var/lib/mysql",
    "mariadb": "/var/lib/mysql",
    "mongodb": "/data/db",
    "redis": "/data",
    "clickhouse": "/var/lib/clickhouse",
}


def _majeure(version: str | None) -> int | None:
    tete = (version or "").split(".")[0].split("-")[0]
    return int(tete) if tete.isdigit() else None


def recette_base(moteur: str, version: str, mot_de_passe: str) -> Recette:
    chemin = _DONNEES[moteur]
    if moteur == "postgresql" and (_majeure(version) or 99) >= 18:
        chemin = "/var/lib/postgresql"  # l'image a déplacé son volume en version 18
    lancement: tuple[str, ...] = ()
    if moteur == "redis":  # l'image n'a pas de variable pour le mot de passe
        serveur = ("docker-entrypoint.sh", "redis-server", "--appendonly", "yes")
        lancement = (*serveur, "--requirepass", mot_de_passe)
    if moteur == "mysql":
        # Ses mesures internes prennent 200 Mo : dans une base de 512 Mo, le premier import un peu
        # gros faisait tuer le serveur par le noyau.
        lancement = ("docker-entrypoint.sh", "mysqld", "--performance-schema=OFF")
    return Recette((chemin,), lancement, 240)


def verifier_changement_base(
    service: m.ServiceProjet, moteur: str | None, version: str | None
) -> None:
    """Un autre moteur ou une autre version majeure ne sait pas lire les fichiers en place : la
    base ne redémarrerait pas."""
    if service.type != "base" or not service.moteur:
        return
    if moteur and moteur != service.moteur:
        raise erreurs.conflit(
            "Le moteur d'une base ne se change pas : créez-en une autre et transférez les données.",
            code="moteur_fige",
        )
    if version and version != service.version and _majeure(version) != _majeure(service.version):
        raise erreurs.conflit(
            f"Passer de la version {service.version or 'actuelle'} à {version} demande de "
            "transférer les données : créez une base dans la nouvelle version.",
            code="version_majeure",
        )


def uri_base(moteur: str, utilisateur: str, mdp: str, hote: str, port: int, base: str) -> str:
    if moteur == "redis":
        return f"redis://default:{quote(mdp, safe='')}@{hote}:{port}/0"
    suite = "?authSource=admin" if moteur == "mongodb" else ""
    acces = f"{quote(utilisateur, safe='')}:{quote(mdp, safe='')}"
    return f"{moteur}://{acces}@{hote}:{port}/{quote(base, safe='')}{suite}"
