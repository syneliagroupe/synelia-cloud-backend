"""Copies des bases de projet : ce que `modules/sauvegarde` demande quand un plan protège une base.

Un conteneur jetable de l'image de la base s'y connecte par le réseau du projet et écrit un
export dans un dossier à part : `/srv/synelia/sauvegardes` sur un hôte Docker, un volume dédié sur
Kubernetes. L'un et l'autre survivent à la suppression du service, pas à celle du projet.

Quand la plateforme a un stockage objet joignable de là-bas (`SYNELIA_MINIO_URL_HOTES`), la copie y
part ensuite, dans le bucket de sauvegardes du client, et quitte l'hôte. Elle est chiffrée avant de
partir, avec une clé propre à cette copie que seuls les secrets du point gardent. L'hôte ne reçoit
que des adresses signées, valables deux heures pour cette copie : jamais un compte."""

from __future__ import annotations

import asyncio
import os
import re
import secrets as alea
import shlex
from typing import Any

from synelia_contract import modeles as m
from synelia_fournisseurs import PiloteHote
from synelia_kernel import erreurs
from synelia_kernel.chiffrement import chiffrer, dechiffrer
from synelia_kernel.ids import nouvel_id
from synelia_openstack.k8s_workload import obtenir as k8s
from synelia_openstack.minio import ENV_URL_HOTES, choisir_minio

from synelia.deps.contexte import Contexte
from synelia.modules.projets import hote_pve
from synelia.modules.projets import service as s
from synelia.modules.projets.installation import PORTS, Recette

DOSSIER = f"{s.RACINE_DOCKER_VM_PROJET}/sauvegardes"
DUREE_MAX_S = 1700  # sous la limite d'un script sur l'hôte
MOTEURS = ("postgresql", "mysql", "mariadb", "mongodb")
_FAIT = "SYNELIA-FAIT"
IMAGE_TRANSFERT = "buildpack-deps:trixie-curl"  # bash, curl et openssl
TRANCHE = 4 * 1024**3  # un dépôt S3 en une requête s'arrête à 5 Go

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
echo "SHA $(cut -c1-64 "$F.sha256")"
"""
_VERIFIER = """
if sha256sum -c "$F.sha256" >/dev/null 2>&1; then echo PRESENTE; fi
"""
# L'état d'avant est remis si la copie ne passe pas : sans lui, un échec laisserait la base vide.
_RESTAURER = """
sha256sum -c "$F.sha256" >/dev/null 2>&1 || { echo "Copie absente ou abîmée." >&2; exit 1; }
exporter "$F.avant" ||
  { rm -f "$F.avant"; echo "Export de l'état actuel impossible, rien n'a changé." >&2; exit 1; }
# Un serveur tué pendant l'import met un moment à redémarrer.
remettre() {
  local i
  for i in 1 2 3 4 5 6 7 8; do poser "$F.avant" && return; sleep 15; done
  return 1
}
if ! poser "$F"; then
  if remettre; then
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

# Une ligne d'`ADRESSES` par tranche. Le compteur AES part du numéro de la tranche : deux tranches ne
# partagent jamais leur masque. `$1` = numéro de tranche.
_CHIFFRE = """
chiffre() { openssl enc -aes-256-ctr "${@:2}" -K "$CLE" -iv "$(printf '%016x%016x' "$1" 0)"; }
"""
_ENVOYER = f"""{_CHIFFRE}
total=$(stat -c %s "$F") || exit 1
n=0
while read -r adresse; do
  reste=$((total - n * TRANCHE))
  taille=$((reste < TRANCHE ? reste : TRANCHE))
  essai=1
  until dd if="$F" bs=4M skip=$((n * TRANCHE / 4194304)) count=$((TRANCHE / 4194304)) status=none |
    chiffre "$n" | curl -fsS --connect-timeout 20 -o /dev/null -T - -H "Content-Length: $taille" \\
      -H "Transfer-Encoding:" -H "Expect:" "$adresse"
  do
    [ $essai -lt 3 ] || {{ echo "Envoi au stockage objet impossible." >&2; exit 1; }}
    essai=$((essai + 1)); sleep 5
  done
  n=$((n + 1))
done <<<"$ADRESSES"
rm -f "$F" "$F.sha256"
"""
# L'empreinte vient de nos secrets, pas du stockage : une copie modifiée là-bas ne se restaure pas.
_RECUPERER = f"""{_CHIFFRE}
libre=$(df -Pk . | tail -n1 | {{ read -r _ _ _ l _; echo "$l"; }})
[ "$libre" -gt $((TAILLE / 1024 + 2097152)) ] ||
  {{ echo "Pas assez de place pour rapatrier la copie." >&2; exit 1; }}
trap 'rm -f "$F.recu"' EXIT
: >"$F.recu"
n=0
while read -r adresse; do
  curl -fsS --connect-timeout 20 "$adresse" | chiffre "$n" -d >>"$F.recu" ||
    {{ echo "Lecture du stockage objet impossible." >&2; exit 1; }}
  n=$((n + 1))
done <<<"$ADRESSES"
echo "$SHA  $F.recu" | sha256sum -c >/dev/null 2>&1 ||
  {{ echo "La copie du stockage objet est abîmée, rien n'a changé." >&2; exit 1; }}
mv "$F.recu" "$F" && sha256sum "$F" >"$F.sha256" || exit 1
"""
_TRANSFERTS = (_ENVOYER, _RECUPERER)


def script(moteur: str | None, geste: str) -> str:
    outils = "" if geste in _TRANSFERTS else _OUTILS[moteur or ""]
    return f"set -u -o pipefail\numask 077\ncd /copies\n{outils}{geste}echo {_FAIT}\n"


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
    if geste in _TRANSFERTS:
        reseau, image = "bridge", IMAGE_TRANSFERT  # Internet, et aucun service de client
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
    transfert: dict[str, str] | None = None,
) -> str:
    env = {"F": fichier, **(transfert or _acces(service, projet, secrets))}
    if projet.cible in s.CIBLES_DOCKER:
        pve = await hote_pve.pilote_zone(ctx, PiloteHote)
        reseau = hote_pve.reseau_projet(projet) if pve else "synelia"
        sortie = await s.executer_sur_hote(
            ctx, projet, script_hote(service, reseau, image, env, geste)
        )
        simule = not pve and not s.amont_ssh().est_reel
    else:
        sortie = await asyncio.to_thread(
            k8s().executer_tache,
            s.namespace_projet(projet),
            f"{s.nom_k8s_service(service)}-copies",
            IMAGE_TRANSFERT if transfert else image,
            _commande(service, geste),
            env,
            montage="/copies",
            disque_go=max(10, 2 * service.ressources.diskGo),
            attente_s=DUREE_MAX_S + 60,
        )
        simule = not k8s().est_reel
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
    # Les derniers : avant eux, la sortie peut citer des noms choisis par le client.
    tailles = re.findall(r"\bTAILLE (\d{1,15})$", sortie, re.M)
    shas = re.findall(r"\bSHA ([0-9a-f]{64})$", sortie, re.M)
    return {
        "fichier": fichier,
        "image": image,
        "octets": int(tailles[-1]) if tailles else 0,
        "sha": shas[-1] if shas else "",
    }


# ── stockage objet ───────────────────────────────────────────────────────────
def stockage_objet() -> bool:
    """Les copies quittent-elles l'hébergement du projet ?"""
    return bool(os.environ.get(ENV_URL_HOTES))


def _lieu(org_id: str, service_id: str, dump: dict[str, Any]) -> tuple[str, str]:
    """(bucket, préfixe) : un bucket par client, qu'aucune clé S3 de client n'ouvre (les leurs ne
    portent que sur `<organisation>-…`)."""
    return f"sauvegardes-{org_id.lower().replace('_', '-')}", f"{service_id}/{dump['fichier']}."


async def _transferer(
    ctx: Contexte, service: m.ServiceProjet, projet: m.Projet, dump: dict[str, Any], geste: str
) -> None:
    bucket, prefixe = _lieu(ctx.org_id, service.id, dump)
    s3 = choisir_minio()
    methode = "PUT" if geste == _ENVOYER else "GET"
    adresses = [
        await asyncio.to_thread(s3.adresse_signee, methode, bucket, f"{prefixe}{n:04}")
        for n in range(max(1, -(-dump["octets"] // TRANCHE)))
    ]
    transfert = {
        "ADRESSES": "\n".join(adresses),
        "CLE": dechiffrer(dump["cle"]),
        "SHA": dump["sha"],
        "TAILLE": str(dump["octets"]),
        "TRANCHE": str(TRANCHE),
    }
    await _lancer(ctx, service, projet, {}, dump["image"], geste, dump["fichier"], transfert)


async def envoyer(ctx: Contexte, service: m.ServiceProjet, dump: dict[str, Any]) -> dict[str, Any]:
    """Envoie la copie au stockage objet ; rend de quoi l'y retrouver. Après un échec, elle est
    toujours sur l'hôte."""
    projet = await s.depot_projet.obtenir(ctx, service.projetId)
    bucket, prefixe = _lieu(ctx.org_id, service.id, dump)
    envoye = {**dump, "objet": True, "cle": chiffrer(alea.token_hex(32))}
    s3 = choisir_minio()
    await asyncio.to_thread(s3.creer_bucket, bucket)
    try:
        await _transferer(ctx, service, projet, envoye, _ENVOYER)
    except Exception:
        await asyncio.to_thread(s3.supprimer_objets, bucket, prefixe)
        raise
    return envoye


async def presente(ctx: Contexte, service_id: str, dump: dict[str, Any]) -> bool:
    if dump.get("objet"):
        s3 = choisir_minio()
        tailles = await asyncio.to_thread(s3.tailles_objets, *_lieu(ctx.org_id, service_id, dump))
        return not s3.est_reel or (bool(tailles) and sum(tailles.values()) == dump["octets"])
    service, secrets, _ = await _ligne(ctx, s.depot_service, service_id)
    projet, _, vivant = await _ligne(ctx, s.depot_projet, service.projetId)
    if not vivant:
        return False
    sortie = await _lancer(ctx, service, projet, secrets, dump["image"], _VERIFIER, dump["fichier"])
    return "PRESENTE" in sortie or _FAIT not in sortie  # muet : en simulation seulement


async def restaurer(ctx: Contexte, service_id: str, dump: dict[str, Any]) -> None:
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
    if dump.get("objet"):
        if not stockage_objet():
            raise erreurs.conflit(
                "La copie est dans le stockage objet, que cette plateforme n'ouvre plus à "
                "l'hébergement des projets.",
                code="stockage_objet_injoignable",
            )
        await _transferer(ctx, service, projet, dump, _RECUPERER)
    await _lancer(ctx, service, projet, secrets, image, _RESTAURER, dump["fichier"])
    if dump.get("objet"):
        await _lancer(ctx, service, projet, secrets, image, _SUPPRIMER, dump["fichier"])


async def supprimer(ctx: Contexte, service_id: str, dump: dict[str, Any]) -> None:
    if dump.get("objet") or stockage_objet():  # un envoi interrompu a pu y laisser des tranches
        await asyncio.to_thread(
            choisir_minio().supprimer_objets, *_lieu(ctx.org_id, service_id, dump)
        )
    if dump.get("objet"):
        return
    service, secrets, _ = await _ligne(ctx, s.depot_service, service_id)
    projet, _, vivant = await _ligne(ctx, s.depot_projet, service.projetId)
    if not vivant and projet.cible != "vm_partagee":
        return  # parties avec la VM ou le namespace du projet
    await _lancer(ctx, service, projet, secrets, dump["image"], _SUPPRIMER, dump["fichier"])
