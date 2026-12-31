"""Installe chaque modèle d'application et chaque base sur le Docker de cette machine, avec les
piles que le portail pose sur ses hôtes, puis s'y connecte avec le compte annoncé. Le conteneur est
ensuite recréé : les données doivent être encore là.

    uv run python tools/lab/modeles.py [odoo mysql …]     # tout, par défaut

Demande Docker et bash. GitLab a besoin de 8 Go de mémoire libre. Avec `SYNELIA_MINIO_URL`,
`SYNELIA_MINIO_URL_HOTES` et le compte racine d'un MinIO ou d'un RustFS joignable des conteneurs, les
copies des bases font aussi l'aller-retour par le stockage objet."""

from __future__ import annotations

import asyncio
import base64
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from synelia.modules.modeles.service import FICHES
from synelia.modules.projets import copies_base as cb
from synelia.modules.projets import installation as inst
from synelia.modules.projets import service as s
from synelia_contract import modeles as m
from synelia_kernel.dates import maintenant
from synelia_kernel.erreurs import AppError
from synelia_openstack.minio import MinioReel

HOTE, EMAIL, MDP = "essai.example.com", "admin@example.com", "Essai-9f3K2pQxA1"
TEMOIN = "synelia-temoin"


def sh(script: str) -> str:
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout)[-1500:])
    return r.stdout.strip()


def service(ident: str, type_: str, port: int, res: m.Ressources, moteur=None, version=None):
    return m.ServiceProjet(
        id=ident,
        projetId="p",
        nom=ident,
        type=type_,
        environnement="production",
        statut="building",
        ressources=res,
        emplacement=m.Emplacement1(site="ABJ", backend="proxmox"),
        derniereMaj=maintenant(),
        coutMensuel=0,
        portConteneur=port,
        moteur=moteur,
        version=version,
    )


class Pile:
    """Un conteneur posé par la pile Compose du portail."""

    def __init__(self, sv: m.ServiceProjet, image: str, env: dict[str, str], recette: inst.Recette):
        self.nom, self.recette = s.nom_conteneur_service_vm(sv.id), recette
        self.dossier = Path(tempfile.mkdtemp(prefix="modele-"))
        self.verif = s.script_verification(self.nom, sv.portConteneur, recette.attente_s)
        compose, _ = s.construire_service_stack_vm(
            sv, image, env, sv.portConteneur or 0, HOTE, recette=recette
        )
        (self.dossier / "docker-compose.yml").write_text(compose)

    def lancer(self) -> float:
        debut = time.monotonic()
        sh(f"cd {self.dossier} && docker compose up -d --force-recreate")
        sh(self.verif)
        return time.monotonic() - debut

    def exec(self, commande: str) -> str:
        return sh(f"docker exec -i {self.nom} {commande}")

    def retirer(self) -> None:
        sh(f"cd {self.dossier} && docker compose down -v")

    def http(self, chemin: str, corps=None, basique=None, **en_tetes: str) -> tuple[int, str]:
        gabarit = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
        ip = sh(f"docker inspect -f '{gabarit}' {self.nom}")
        port = self.port
        en_tetes = {"Host": HOTE, "X-Forwarded-Proto": "https", **en_tetes}
        if basique:
            en_tetes["Authorization"] = "Basic " + base64.b64encode(basique.encode()).decode()
        if isinstance(corps, dict):
            corps, en_tetes["Content-Type"] = json.dumps(corps), "application/json"
        req = urllib.request.Request(  # noqa: S310
            f"http://{ip}:{port}{chemin}", corps.encode() if corps else None, en_tetes
        )
        try:
            with _SANS_SUITE.open(req, timeout=60) as r:
                return r.status, r.read().decode(errors="replace") + str(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors="replace") + str(e.headers)

    port = 0


class _Arret(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_SANS_SUITE = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Arret)


def formulaire(**champs: str) -> str:
    return urllib.parse.urlencode(champs)


# Chacun : la connexion avec le compte annoncé, puis la preuve attendue dans la réponse.
def _odoo(p: Pile):
    params = {"db": inst.IDENT_BASE, "login": EMAIL, "password": MDP}
    code, corps = p.http("/web/session/authenticate", {"jsonrpc": "2.0", "params": params})
    return code == 200 and '"uid": 2' in corps


def _gitlab(p: Pile):
    """Le formulaire du site : l'octroi par mot de passe n'existe plus dans GitLab 19."""
    _, page = p.http("/users/sign_in")
    jeton = re.search(r'name="authenticity_token" value="([^"]+)"', page)
    if not jeton:
        return False
    champs = {
        "authenticity_token": html.unescape(jeton[1]),
        "user[login]": "root",
        "user[password]": MDP,
    }
    temoins = "; ".join(re.findall(r"(?im)^set-cookie: ([^;]+)", page))
    code, corps = p.http("/users/sign_in", formulaire(**champs), Cookie=temoins)
    return code == 302 and "/users/sign_in" not in corps


CONNEXIONS = {
    "wordpress": lambda p: (
        (r := p.http("/wp-login.php", formulaire(log="admin", pwd=MDP)))[0] == 302
        and "wordpress_logged_in" in r[1]
        and f"https://{HOTE}/wp-admin/" in r[1]
    ),
    "odoo": _odoo,
    "n8n": lambda p: (
        p.http("/rest/login", {"emailOrLdapLoginId": EMAIL, "password": MDP})[0] == 200
    ),
    "metabase": lambda p: p.http("/api/session", {"username": EMAIL, "password": MDP})[0] == 200,
    "gitlab": _gitlab,
    "nextcloud": lambda p: (
        "<id>admin</id>"
        in p.http("/ocs/v1.php/cloud/user", basique=f"admin:{MDP}", **{"OCS-APIRequest": "true"})[1]
    ),
    "grafana": lambda p: p.http("/api/user", basique=f"admin:{MDP}")[0] == 200,
    "vaultwarden": lambda p: "VW_ADMIN" in p.http("/admin", formulaire(token=MDP))[1],
}


def attendre(slug: str, pile: Pile, delai_s: int = 90) -> None:
    fin = time.monotonic() + delai_s
    while not CONNEXIONS[slug](pile):
        if time.monotonic() > fin:
            raise RuntimeError(f"connexion refusée : {pile.http('/')[0]}")
        time.sleep(3)


def base(moteur: str, version: str, ident: str = "essai") -> tuple[Pile, m.ServiceProjet]:
    sv = service(
        f"{moteur}-{ident}", "base", inst.PORTS[moteur], inst.BASE_COMPAGNE, moteur, version
    )
    env = s.env_base(sv, {"motDePasse": MDP, "utilisateur": "app", "base": "app"})
    return Pile(sv, s.image_service(sv) or "", env, inst.recette_base(moteur, version, MDP)), sv


SQL = {
    "postgresql": f"psql -h 127.0.0.1 postgresql://app:{MDP}@127.0.0.1/app -tc",
    "mysql": f"mysql -h127.0.0.1 -uapp -p{MDP} app -Ne",
    "mariadb": f"mariadb -h127.0.0.1 -uapp -p{MDP} app -Ne",
    "clickhouse": f"clickhouse-client -u app --password {MDP} -d app -q",
}


VIDER = {
    "postgresql": f"{SQL['postgresql']} 'drop table t; create table apres (v int)'",
    "mysql": f"{SQL['mysql']} 'drop table t; create table apres (v int)'",
    "mariadb": f"{SQL['mariadb']} 'drop table t; create table apres (v int)'",
    "mongodb": f"mongosh --quiet 'mongodb://app:{MDP}@127.0.0.1/app?authSource=admin' "
    "--eval 'db.t.drop(); db.apres.insertOne({v: 1})'",
}
TABLES = {
    "postgresql": f"{SQL['postgresql']} '\\dt'",
    "mysql": f"{SQL['mysql']} 'show tables'",
    "mariadb": f"{SQL['mariadb']} 'show tables'",
    "mongodb": f"mongosh --quiet 'mongodb://app:{MDP}@127.0.0.1/app?authSource=admin' "
    "--eval 'db.getCollectionNames()'",
}


def essayer_copie(pile: Pile, sv: m.ServiceProjet, lire: str) -> None:
    """Copie, dégâts, restauration ; puis une copie illisible, qui ne doit rien changer."""
    projet = m.Projet.model_construct(id="p", cible="vm")
    secrets = {"motDePasse": MDP, "utilisateur": "app", "base": "app"}
    dossier = f"{cb.DOSSIER}/{sv.id}"

    def geste(quoi: str, fichier: str = "a.copie") -> str:
        env = {"F": fichier, **cb._acces(sv, projet, secrets)}
        sortie = sh(cb.script_hote(sv, "synelia", s.image_service(sv) or "", env, quoi))
        assert cb._FAIT in sortie
        return sortie

    try:
        assert "TAILLE " in geste(cb._COPIER) and "PRESENTE" in geste(cb._VERIFIER)
        pile.exec(VIDER[sv.moteur])
        geste(cb._RESTAURER)
        assert TEMOIN in pile.exec(lire), "restauration sans les données"
        assert "apres" not in pile.exec(TABLES[sv.moteur]), "la base n'a pas été vidée"

        sh(f"cd {dossier} && echo abc >b.copie && sha256sum b.copie >b.copie.sha256")
        try:
            geste(cb._RESTAURER, "b.copie")
        except RuntimeError as exc:
            assert "retrouvé son état" in str(exc), exc
        else:
            raise AssertionError("copie illisible acceptée")
        assert TEMOIN in pile.exec(lire), "état d'avant perdu"
        sh(f"echo x >>{dossier}/a.copie")
        assert "PRESENTE" not in geste(cb._VERIFIER)
        geste(cb._SUPPRIMER)
        assert not sh(f"ls {dossier} | grep a.copie || true")
    finally:
        sh(f"rm -rf {dossier}")


async def essayer_objet(pile: Pile, sv: m.ServiceProjet, lire: str) -> None:
    """Aller-retour par un vrai stockage objet, en tranches de 4 Mo, puis une copie modifiée là-bas."""
    sv.statut = "running"
    projet = m.Projet.model_construct(id="p", cible="vm")
    secrets = {"motDePasse": MDP, "utilisateur": "app", "base": "app"}
    ctx, s3 = SimpleNamespace(org_id="Org_1"), MinioReel()
    dossier, bucket = f"{cb.DOSSIER}/{sv.id}", "sauvegardes-org-1"

    async def hote(_ctx, _projet, script: str) -> str:
        return sh(script)

    depot_service = SimpleNamespace(secrets=AsyncMock(return_value=secrets))
    with (
        patch.object(cb, "TRANCHE", 4 * 1024**2),
        patch.object(cb, "_ligne", AsyncMock(side_effect=[(sv, secrets, True)] * 2)),
        patch.object(cb.hote_pve, "pilote_zone", AsyncMock(return_value=None)),
        patch.object(s, "depot_projet", SimpleNamespace(obtenir=AsyncMock(return_value=projet))),
        patch.object(s, "depot_service", depot_service),
        patch.object(s, "image_courante", AsyncMock(return_value=s.image_service(sv))),
        patch.object(s, "executer_sur_hote", hote),
    ):
        s3.supprimer_objets(bucket, f"{sv.id}/")  # restes d'un essai interrompu
        dump = await cb.envoyer(ctx, sv, await cb.copier(ctx, sv))
        tailles = s3.tailles_objets(bucket, f"{sv.id}/")
        assert len(tailles) >= 3 and sum(tailles.values()) == dump["octets"], tailles
        assert not sh(f"ls {dossier}"), "la copie est restée sur l'hôte"
        assert await cb.presente(ctx, sv.id, dump)
        cle = min(tailles)
        contenu = s3.recuperer_objet(bucket, cle) or b""
        assert TEMOIN.encode() not in contenu and contenu[:5] not in (b"PGDMP", b"\x1f\x8b\x08")

        pile.exec(VIDER[sv.moteur])
        await cb.restaurer(ctx, sv.id, dump)
        assert TEMOIN in pile.exec(lire), "restauration sans les données"
        assert not sh(f"ls {dossier}"), "la copie rapatriée est restée sur l'hôte"

        s3.deposer_objet(bucket, cle, contenu[:-1] + b"?", "application/octet-stream")
        try:
            await cb.restaurer(ctx, sv.id, dump)
        except (RuntimeError, AppError) as exc:
            assert "abîmée" in str(exc), exc
        else:
            raise AssertionError("copie modifiée acceptée")
        assert TEMOIN in pile.exec(lire), "la base a changé"
        await cb.supprimer(ctx, sv.id, dump)
        assert not s3.tailles_objets(bucket, f"{sv.id}/")
        assert not await cb.presente(ctx, sv.id, dump)


# De quoi remplir plusieurs tranches : du texte que la compression ne réduit pas.
REMPLIR = {
    "postgresql": f'{SQL["postgresql"]} "create table gros as select md5(random()::text) v '
    'from generate_series(1, 700000)"',
    "mysql": f"{SQL['mysql']} 'create table gros as with recursive n(i) as (select 1 union all "
    "select i+1 from n where i<1000) select sha2(rand(),512) v from n a, n b limit 250000'",
    "mariadb": f"{SQL['mariadb']} 'create table gros as select sha2(rand(),512) v "
    "from seq_1_to_250000'",
    "mongodb": f"mongosh --quiet 'mongodb://app:{MDP}@127.0.0.1/app?authSource=admin' --eval "
    '\'const c = require("crypto"); for (let i = 0; i < 12; i++) '
    "db.gros.insertOne({v: c.randomBytes(1000000)})'",
}


def essayer_base(moteur: str) -> str:
    pile, sv = base(moteur, inst.VERSIONS[moteur])
    try:
        duree = pile.lancer()
        if moteur == "redis":
            assert "NOAUTH" in pile.exec("redis-cli get t")
            ecrire, lire = (f"redis-cli -a {MDP} set t {TEMOIN}", f"redis-cli -a {MDP} get t")
        elif moteur == "mongodb":
            uri = f"mongodb://app:{MDP}@127.0.0.1/app?authSource=admin"
            js = f"mongosh --quiet '{uri}' --eval"
            ecrire, lire = f"{js} 'db.t.insertOne({{v:\"{TEMOIN}\"}})'", f"{js} 'db.t.findOne().v'"
        else:
            cle = " engine=MergeTree order by v" if moteur == "clickhouse" else ""
            suite = f"{SQL[moteur]} \"insert into t values ('{TEMOIN}')\""
            pile.exec(f'{SQL[moteur]} "create table t (v varchar(40)){cle}"')
            ecrire, lire = suite, f'{SQL[moteur]} "select v from t"'
        pile.exec(ecrire)
        pile.lancer()
        assert TEMOIN in pile.exec(lire), "données perdues à la recréation"
        if moteur in cb.MOTEURS:
            essayer_copie(pile, sv, lire)
            if os.environ.get("SYNELIA_MINIO_URL_HOTES"):
                pile.exec(REMPLIR[moteur])
                asyncio.run(essayer_objet(pile, sv, lire))
        return f"{duree:.0f} s"
    finally:
        pile.retirer()


def essayer_modele(slug: str) -> str:
    modele = inst.MODELES[slug]
    fiche = next(f for f in FICHES if f.slug == slug)
    ressources = inst.part_application(fiche.ressources) if modele.base else fiche.ressources
    pb = sb = pile = None
    try:
        if modele.base:
            pb, sb = base(*modele.base, slug)
            pb.lancer()
        sv = service(f"{slug}-essai", "application", fiche.ports[0].conteneur, ressources)
        acces = inst.Acces(
            EMAIL,
            MDP,
            fiche.ports[0].conteneur,
            f"https://{HOTE}",
            s.nom_conteneur_service_vm(sb.id) if sb else "",
            MDP,
        )
        variables = inst.variables_modele(modele, acces)
        env = {v.cle: v.valeur or "" for v in variables}
        pile = Pile(sv, modele.image or "", env, modele.recette)
        pile.port = fiche.ports[0].conteneur
        duree = pile.lancer()
        attendre(slug, pile)
        gabarit = "docker stats --no-stream --format '{{.MemUsage}}' "
        memoire = re.split(r" / ", sh(gabarit + pile.nom))[0]
        for i, c in enumerate(modele.recette.volumes):
            pile.exec(f"sh -c 'echo {i} > {c}/{TEMOIN}'")
        if pb:
            pb.lancer()
        reprise = pile.lancer()
        attendre(slug, pile)
        for i, c in enumerate(modele.recette.volumes):
            assert pile.exec(f"cat {c}/{TEMOIN}") == str(i), f"{c} perdu"
        return f"{duree:.0f} s, repris en {reprise:.0f} s, {memoire}"
    finally:
        for p in (pile, pb):
            if p:
                p.retirer()


def main() -> int:
    sh("docker network inspect synelia >/dev/null 2>&1 || docker network create synelia")
    tous = [*inst.PORTS, *(k for k, v in inst.MODELES.items() if v.image)]
    echecs = 0
    for nom in sys.argv[1:] or tous:
        try:
            print(
                f"✓ {nom} : {(essayer_base if nom in inst.PORTS else essayer_modele)(nom)}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001 — un échec n'empêche pas les suivants
            echecs += 1
            print(f"✗ {nom} : {exc}", flush=True)
    return int(echecs > 0)


if __name__ == "__main__":
    raise SystemExit(main())
