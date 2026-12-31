"""Copies des bases de projet : ce que `modules/sauvegarde` demande quand un plan protège une base.

Un conteneur jetable de l'image de la base s'y connecte par le réseau du projet et écrit un
export dans un dossier à part : `/srv/synelia/sauvegardes` sur un hôte Docker, un volume dédié sur
Kubernetes. L'un et l'autre survivent à la suppression du service, pas à celle du projet.

ponytail: la copie reste sur l'hôte ou le cluster du projet ; l'envoyer au stockage objet quand
celui-ci aura une adresse joignable depuis les hôtes."""

from __future__ import annotations

import asyncio
import re
import shlex
from typing import Any

from synelia_contract import modeles as m
from synelia_fournisseurs import PiloteHote
from synelia_kernel import erreurs
from synelia_kernel.chiffrement import dechiffrer
from synelia_kernel.ids import nouvel_id
from synelia_openstack.k8s_workload import K8sWorkloadReel
from synelia_openstack.k8s_workload import obtenir as k8s
from synelia_openstack.ssh import SshReel

from synelia.deps.contexte import Contexte
from synelia.modules.projets import hote_pve
from synelia.modules.projets import service as s
from synelia.modules.projets.installation import PORTS, Recette

DOSSIER = f"{s.RACINE_DOCKER_VM_PROJET}/sauvegardes"
DUREE_MAX_S = 1700  # sous la limite d'un script sur l'hôte
MOTEURS = ("postgresql", "mysql", "mariadb", "mongodb")
_FAIT = "SYNELIA-FAIT"

# `exporter FICHIER` et `poser FICHIER`, avec les outils de l'image. `poser` part d'une base vide :
# ce qui a été créé depuis la copie ne doit pas y rester.
_POSTGRES = """
export PGHOST="$HOTE" PGPORT="$PORT" PGUSER="$UTILISATEUR" PGPASSWORD="$MDP"
exporter() { pg_dump -w -Fc -f "$1" -d "$BASE"; }
poser() {
  dropdb -w --if-exists --force --maintenance-db=template1 -- "$BASE" &&
  createdb -w --maintenance-db=template1 -T template0 -- "$BASE" &&
  pg_restore -w --exit-on-error -d "$BASE" "$1"
}
"""
# `--databases` : l'export recrée la base avec son jeu de caractères.
_MYSQL = """
export MYSQL_PWD="$MDP"
acces=(-h "$HOTE" -P "$PORT" -u root)
exporter() {
  DUMP "${acces[@]}" --single-transaction --routines --triggers --events --hex-blob OPTIONS \\
    --databases -- "$BASE" | gzip >"$1"
}
poser() {
  local nom=${BASE//\\`/\\`\\`}
  CLIENT "${acces[@]}" -e "DROP DATABASE IF EXISTS \\`$nom\\`" &&
  gunzip -c "$1" | CLIENT "${acces[@]}"
}
"""
_MONGO = """
acces=(--host "$HOTE" --port "$PORT" --username "$UTILISATEUR" --password "$MDP"
  --authenticationDatabase admin)
exporter() { mongodump "${acces[@]}" --quiet --gzip --archive="$1" --db "$BASE"; }
poser() {
  mongosh "${acces[@]}" --quiet --eval 'db.dropDatabase()' "$BASE" >/dev/null &&
  mongorestore "${acces[@]}" --quiet --gzip --archive="$1" --nsInclude "$BASE.*"
}
"""


def _mysql(dump: str, client: str, options: str = "") -> str:
    return _MYSQL.replace("DUMP", dump).replace("CLIENT", client).replace("OPTIONS", options)


_OUTILS = {
    "postgresql": _POSTGRES,
    # Sans cette option, l'import exige un serveur sans historique de transactions.
    "mysql": _mysql("mysqldump", "mysql", "--set-gtid-purged=OFF"),
    "mariadb": _mysql("mariadb-dump", "mariadb"),
    "mongodb": _MONGO,
}

# L'export est écrit sous un autre nom puis renommé : un fichier en place est complet.
_COPIER = """
libre=$(df -Pk . | tail -n1 | { read -r _ _ _ l _; echo "$l"; })
[ "$libre" -gt 2097152 ] || { echo "Moins de 2 Go libres pour les copies." >&2; exit 1; }
trap 'rm -f "$F.encours"' EXIT
exporter "$F.encours" && [ -s "$F.encours" ] && mv "$F.encours" "$F" &&
sha256sum "$F" >"$F.sha256" || exit 1
stat -c 'TAILLE %s' "$F"
"""
_VERIFIER = """
if sha256sum -c "$F.sha256" >/dev/null 2>&1; then echo PRESENTE; fi
"""
# L'état d'avant est remis si la copie ne passe pas : sans lui, un échec laisserait la base vide.
_RESTAURER = """
sha256sum -c "$F.sha256" >/dev/null 2>&1 || { echo "Copie absente ou abîmée." >&2; exit 1; }
exporter "$F.avant" ||
  { rm -f "$F.avant"; echo "Export de l'état actuel impossible, rien n'a changé." >&2; exit 1; }
if ! poser "$F"; then
  if poser "$F.avant"; then
    rm -f "$F.avant"; echo "La base a retrouvé son état d'avant." >&2
  else
    echo "L'état d'avant est gardé dans $F.avant." >&2
  fi
  exit 1
fi
rm -f "$F.avant"
"""
_SUPPRIMER = """
rm -f "$F" "$F.sha256" "$F.avant"
"""


def script(moteur: str | None, geste: str) -> str:
    return (
        f"set -u -o pipefail\numask 077\ncd /copies\n{_OUTILS[moteur or '']}{geste}echo {_FAIT}\n"
    )


def pourquoi_pas(service: m.ServiceProjet) -> str | None:
    """Pourquoi ce service n'a pas de copie possible ; `None` s'il en a une."""
    if service.type != "base":
        return "Seule une base de données de projet se sauvegarde, pas un autre service."
    if service.moteur not in MOTEURS:
        return f"Pas de sauvegarde pour {service.moteur or 'ce moteur'} : " + (
            "PostgreSQL, MySQL, MariaDB et MongoDB seulement."
        )
    return None


async def _ligne(ctx: Contexte, depot: Any, ident: str) -> tuple[Any, dict[str, str], bool]:
    """(fiche, secrets, encore là) : les copies survivent au service."""
    r = await depot.ligne(ctx, ident, inclure_supprimes=True)
    if r is None:
        raise erreurs.introuvable(depot.libelle, ident)
    secrets = {k: dechiffrer(v) for k, v in (r.secrets or {}).items()}
    return depot.modele.model_validate(r.donnees), secrets, r.supprime_le is None


def _acces(service: m.ServiceProjet, projet: m.Projet, secrets: dict[str, str]) -> dict[str, str]:
    return {
        "HOTE": s.hote_interne(service, projet),
        "PORT": str(PORTS[service.moteur or ""]),
        # Les mêmes replis que `env_base`, qui a créé le compte.
        "UTILISATEUR": secrets.get("utilisateur") or s.utilisateur_base(service.nom),
        "MDP": secrets.get("motDePasse", ""),
        "BASE": secrets.get("base") or service.nom,
    }


def _commande(service: m.ServiceProjet, geste: str) -> list[str]:
    """`timeout` dans le conteneur : dehors, il n'arrêterait que le client Docker."""
    return ["timeout", "-k", "10", str(DUREE_MAX_S), "bash", "-c", script(service.moteur, geste)]


def script_hote(
    service: m.ServiceProjet, reseau: str, image: str, env: dict[str, str], geste: str
) -> str:
    """À passer en root sur l'hôte Docker du projet."""
    if geste in (_VERIFIER, _SUPPRIMER):
        reseau = "none"  # celui d'un projet supprimé n'existe plus
    variables = " ".join(f"-e {shlex.quote(f'{k}={v}')}" for k, v in env.items())
    dossier = f"{DOSSIER}/{service.id}"
    entree, *suite = _commande(service, geste)
    return (
        f"mkdir -p -m 700 {DOSSIER} {dossier} || exit 1\n"
        "journal=$(mktemp)\n"
        f"docker run --rm --user 0 --network {reseau} {variables} -v {dossier}:/copies "
        f'--entrypoint {entree} {shlex.quote(image)} {shlex.join(suite)} 2>"$journal"\n'
        # Seule la fin du message d'erreur remonte : le reste noierait la cause.
        'code=$?; [ $code = 0 ] || tail -c 280 "$journal" >&2; rm -f "$journal"; exit $code'
    )


async def _lancer(
    ctx: Contexte,
    service: m.ServiceProjet,
    projet: m.Projet,
    secrets: dict[str, str],
    image: str,
    geste: str,
    fichier: str,
) -> str:
    env = {"F": fichier, **_acces(service, projet, secrets)}
    if projet.cible in s.CIBLES_DOCKER:
        pve = await hote_pve.pilote_zone(ctx, PiloteHote)
        reseau = hote_pve.reseau_projet(projet) if pve else "synelia"
        sortie = await s.executer_sur_hote(
            ctx, projet, script_hote(service, reseau, image, env, geste)
        )
        simule = not pve and not isinstance(s.amont_ssh(), SshReel)
    else:
        sortie = await asyncio.to_thread(
            k8s().executer_tache,
            s.namespace_projet(projet),
            f"{s.nom_k8s_service(service)}-copies",
            image,
            _commande(service, geste),
            env,
            montage="/copies",
            disque_go=max(10, 2 * service.ressources.diskGo),
            attente_s=DUREE_MAX_S + 60,
        )
        simule = not isinstance(k8s(), K8sWorkloadReel)
    if _FAIT not in sortie and not simule:
        raise erreurs.amont_indisponible(
            "projet (sauvegarde)", "L'hôte du projet n'a pas exécuté l'opération."
        )
    return sortie


async def copier(ctx: Contexte, service: m.ServiceProjet) -> dict[str, Any]:
    """Prend une copie ; rend de quoi la retrouver, et sa taille en Go."""
    if service.statut != "running":
        raise erreurs.conflit(
            f"La base {service.nom} n'est pas en service : rien à copier.", code="service_arrete"
        )
    projet = await s.depot_projet.obtenir(ctx, service.projetId)
    secrets = await s.depot_service.secrets(ctx, service.id)
    image = await s.image_courante(ctx, service)
    if not image:
        raise erreurs.conflit(f"La base {service.nom} n'a pas d'image.", code="service_arrete")
    fichier = f"{nouvel_id()}.copie"
    sortie = await _lancer(ctx, service, projet, secrets, image, _COPIER, fichier)
    trouve = re.search(r"TAILLE (\d+)", sortie)
    octets = int(trouve[1]) if trouve else 0
    return {"fichier": fichier, "image": image, "taille_go": octets / 1024**3}


async def presente(ctx: Contexte, service_id: str, dump: dict[str, str]) -> bool:
    service, secrets, _ = await _ligne(ctx, s.depot_service, service_id)
    projet, _, vivant = await _ligne(ctx, s.depot_projet, service.projetId)
    if not vivant:
        return False
    sortie = await _lancer(ctx, service, projet, secrets, dump["image"], _VERIFIER, dump["fichier"])
    return "PRESENTE" in sortie or _FAIT not in sortie  # muet : en simulation seulement


async def restaurer(ctx: Contexte, service_id: str, dump: dict[str, str]) -> None:
    service, secrets, vivant = await _ligne(ctx, s.depot_service, service_id)
    if not vivant:
        raise erreurs.conflit(
            f"La base {service.nom} n'existe plus : la restauration se fait dans la base d'origine.",
            code="ressource_absente",
        )
    if service.statut != "running":
        raise erreurs.conflit(
            f"La base {service.nom} n'est pas en service : démarrez-la d'abord.",
            code="service_arrete",
        )
    projet = await s.depot_projet.obtenir(ctx, service.projetId)
    if projet.cible not in s.CIBLES_DOCKER and not Recette.lire(secrets.get("recette")).volumes:
        raise erreurs.conflit(
            f"La base {service.nom} n'a pas de volume : la restauration serait perdue à son "
            "prochain redémarrage. Créez une nouvelle base.",
            code="base_sans_volume",
        )
    image = await s.image_courante(ctx, service) or dump["image"]
    await _lancer(ctx, service, projet, secrets, image, _RESTAURER, dump["fichier"])


async def supprimer(ctx: Contexte, service_id: str, dump: dict[str, str]) -> None:
    service, secrets, _ = await _ligne(ctx, s.depot_service, service_id)
    projet, _, vivant = await _ligne(ctx, s.depot_projet, service.projetId)
    if not vivant and projet.cible != "vm_partagee":
        return  # parties avec la VM ou le namespace du projet
    await _lancer(ctx, service, projet, secrets, dump["image"], _SUPPRIMER, dump["fichier"])
