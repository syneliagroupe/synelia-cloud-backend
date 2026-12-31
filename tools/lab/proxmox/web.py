"""Hébergement web, Drive et projets Docker de bout en bout sur ce Proxmox, par l'API en HTTP :
chaque étape vérifie ce qu'un visiteur obtient de l'entrée publique, pas seulement le statut du
travail. Lancé par `web.sh`, étape par étape ; l'état (identifiants) tient dans `etat.json`."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import httpx

BASE = Path(os.environ["BASE"])
ETAT = BASE / "etat.json"
etat: dict = json.loads(ETAT.read_text()) if ETAT.exists() else {}
DOMAINE = "essai-lab.ci"
c = httpx.Client(base_url="http://127.0.0.1:4000/v1", timeout=120)


def garder(**kw: object) -> None:
    etat.update(kw)
    ETAT.write_text(json.dumps(etat, indent=1))


def connexion() -> dict:
    corps = {"email": "admin@synelia.cloud", "motDePasse": "Synelia!2026"}
    r = c.post("/auth/connexion", json=corps)
    r.raise_for_status()
    c.headers["Authorization"] = f"Bearer {r.json()['accessToken']}"
    return r.json()


def appel(methode: str, chemin: str, **kw: object) -> httpx.Response:
    r = c.request(methode, chemin, **kw)
    if r.status_code == 401:  # le jeton vit 15 min, un travail peut durer plus
        connexion()
        r = c.request(methode, chemin, **kw)
    return r


def api(methode: str, chemin: str, **kw: object):
    r = appel(methode, chemin, **kw)
    assert r.status_code < 400, f"{methode} {chemin} → {r.status_code} {r.text[:600]}"
    corps = r.json() if r.content else {}
    if r.status_code != 202:
        return corps
    t0 = time.time()
    while corps["statut"] in ("queued", "running"):
        assert time.time() - t0 < 2400, corps
        time.sleep(2)
        corps = appel("GET", f"/travaux/{corps['id']}").json()
    print(f"  {methode} {chemin} : {corps['statut']} en {time.time() - t0:.0f} s", flush=True)
    assert corps["statut"] == "done", json.dumps(corps, ensure_ascii=False)[:1500]
    return corps


def liste(chemin: str) -> list[dict]:
    d = api("GET", chemin)
    return d if isinstance(d, list) else d["donnees"]


def visite(hote: str, attendu: str = "", chemin: str = "/", delai: float = 180) -> httpx.Response:
    """Ce que rend l'entrée publique pour ce nom : elle relit ses routes toutes les 5 s, et une
    application met quelques secondes à écouter."""
    fin, vu = time.time() + delai, None
    while time.time() < fin:
        try:
            vu = httpx.get(f"http://{etat['vip']}{chemin}", headers={"Host": hote}, timeout=30)
            if vu.status_code < 400 and attendu.lower() in vu.text.lower():
                print(f"  http://{hote}{chemin} : {vu.status_code}, « {attendu} » vu", flush=True)
                return vu
        except httpx.HTTPError as exc:
            vu = exc  # type: ignore[assignment]
        time.sleep(3)
    raise AssertionError(
        f"{hote}{chemin} : {getattr(vu, 'status_code', vu)} {getattr(vu, 'text', '')[:300]}"
    )


def absent(hote: str) -> None:
    """L'entrée relit ses routes toutes les 5 s : d'ici là, elle peut attendre un serveur disparu."""
    for _ in range(10):
        try:
            r = httpx.get(f"http://{etat['vip']}/", headers={"Host": hote}, timeout=5)
        except httpx.TimeoutException:
            continue
        if r.status_code == 404:
            print(f"  http://{hote} : plus servi", flush=True)
            return
        time.sleep(2)
    raise AssertionError(f"{hote} répond encore")


def heb() -> str:
    return f"/web/hebergements/{etat['heb']}"


# ── étapes ──
def socle() -> None:
    e = os.environ
    b = api(
        "POST",
        "/admin/backends",
        json={
            "code": "pve-lab",
            "type": "proxmox",
            "site": "GBM",
            "connexion": {
                "url": e["PVE_URL"],
                "jetonId": e["PVE_JETON_ID"],
                "jetonSecret": e["PVE_JETON_SECRET"],
                "noeud": e["PVE_NOEUD"],
                "stockage": e["PVE_STOCKAGE"],
                "stockageSauvegarde": e["PVE_STOCKAGE_SAUVEGARDE"],
                "pontPublic": e["PVE_PONT_PUBLIC"],
                "verifierTls": False,
            },
            "affectation": {"mode": "toutes"},
        },
    )
    api("POST", f"/admin/backends/{b['id']}/plages-ip", json={"cidr": e["PVE_PLAGE"]})
    api("POST", f"/admin/backends/{b['id']}/essais")
    org = connexion()["organisationActive"]
    garder(backend=b["id"], org=org)
    (BASE / "zone.env").write_text(
        f"SYNELIA_VPS_ZONE_BACKEND_ID={b['id']}\nSYNELIA_VPS_ZONE_ORG_ID={org}\n"
    )


def hebergement() -> None:
    titulaire = {"nom": "Labo", "email": "labo@example.com", "telephone": "+22500000000"}
    titulaire |= {"adresse": "x", "ville": "Abidjan", "pays": "CI"}
    if not any(d["nom"] == DOMAINE for d in liste("/web/domaines")):
        corps = {"nom": DOMAINE, "dureeAnnees": 1, "titulaire": titulaire}
        api("POST", "/web/domaines", json=corps)
    corps = {"palier": "starter", "site": "GBM", "domaine": DOMAINE}

    def en_ligne() -> dict | None:
        tous = [h for h in liste("/web/hebergements") if h.get("domaine") == DOMAINE]
        return next((h for h in tous if h["statut"] == "en_ligne"), None)

    if not en_ligne():
        api("POST", "/web/hebergements", json=corps)
    h = en_ligne()
    assert h
    garder(heb=h["id"], provisoire=h["domaineProvisoire"], vip=h["acces"]["hoteTransfert"])
    visite(h["domaineProvisoire"], "PHP 8.2")
    visite(DOMAINE, "")
    h = api("GET", heb())
    print("  charge :", h["serveur"].get("chargeCpuPct"), h["serveur"].get("ramUtiliseePct"))
    assert h["serveur"].get("ramUtiliseePct"), h["serveur"]


def php() -> None:
    api("PUT", heb() + "/php", json={"versionDefaut": "8.3"})
    visite(etat["provisoire"], "PHP 8.3")


def site(type_: str, nom: str, attendu: str, chemin: str = "/") -> None:
    hote = f"{nom}.{DOMAINE}"
    corps = {"hote": hote, "type": type_, "ssl": True}
    api("POST", "/web/sites", json={"hebergementId": etat["heb"], "site": corps})
    visite(hote, attendu, chemin, 300)


def statique() -> None:
    site("statique", "vitrine", "site statique")


def wordpress() -> None:
    site("wordpress", "blog", "wordpress", "/wp-admin/install.php")


def bases() -> None:
    for s in liste("/web/bases"):
        if s["hebergementId"] != etat["heb"] or s["moteur"] == "redis":
            continue
        u = {"nom": "appli", "motDePasse": "Essai-lab-1", "droits": "tous"}
        api("POST", f"/web/bases/{s['id']}/bases", json={"nom": "essai", "utilisateur": u})
        chemin = f"/web/bases/{s['id']}/bases/essai"
        api("POST", chemin + "/export", json={"format": "sql"})
        print("  base et export :", s["moteur"], flush=True)


def invite(script: str) -> str:
    """Un script dans la VM de l'hébergement, par l'agent, pour regarder ce que l'API ne rend pas."""
    nom = api("GET", heb())["serveur"]["nom"]
    vms_ = subprocess.run(["qm", "list"], capture_output=True, text=True, check=True).stdout  # noqa: S607
    vmid = next(x.split()[0] for x in vms_.splitlines() if x.split()[1] == nom)
    commande = ["qm", "guest", "exec", vmid, "--timeout", "60", "--", "bash", "-c"]
    r = subprocess.run(
        [*commande, "cd /srv/synelia && " + script], capture_output=True, text=True, check=True
    )  # noqa: S603
    d = json.loads(r.stdout)
    assert d.get("exitcode") == 0, d
    return d.get("out-data", "")


CLIENTS = {
    "mariadb": "mariadb -uappli -pEssai-lab-1 essai -Ne",
    "mysql": "mysql -uappli -pEssai-lab-1 essai -Ne",
    "postgresql": "psql -U postgres -d essai -Atc",
}


def imports() -> None:
    """Une ligne exportée, effacée, puis réimportée. L'identifiant de l'archive est rendu dans
    l'étape du travail."""
    for s in liste("/web/bases"):
        moteur = s["moteur"]
        if s["hebergementId"] != etat["heb"] or moteur == "redis":
            continue
        chemin = f"/web/bases/{s['id']}/bases/essai"
        service = moteur.replace("postgresql", "postgres")
        sql = f"docker compose exec -T bases-{service} {CLIENTS.get(moteur)} "
        if moteur in CLIENTS:
            invite(sql + "'CREATE TABLE IF NOT EXISTS t (n INT); INSERT INTO t VALUES (42)'")
        t = api("POST", chemin + "/export", json={"format": "sql"})
        detail = json.dumps(t, ensure_ascii=False)
        archive = detail.split("Archive déposée : ")[1].split('"')[0]
        if moteur in CLIENTS:
            invite(sql + "'DELETE FROM t'")
        api(
            "POST",
            chemin + "/import",
            json={"archiveId": archive},
            params={"confirmation": "essai"},
        )
        if moteur in CLIENTS:
            assert "42" in invite(sql + "'SELECT n FROM t'"), moteur
        print("  import :", moteur, flush=True)


def redis() -> None:
    """Les sites joignent Redis par le réseau de la VM."""
    php_ = 'php -r \'$s=fsockopen("bases-redis",6379);fwrite($s,"PING\\r\\n");echo fgets($s);\''
    rendu = invite(f"docker compose exec -T site {php_}")
    print("  redis répond au site :", rendu.strip())
    assert "NOAUTH" in rendu or "PONG" in rendu, rendu


def sftp() -> None:
    h = api("GET", heb())
    corps = {
        "utilisateur": "labo",
        "motDePasse": "Essai-lab-1",
        "protocoles": ["sftp"],
        "racine": "/",
    }
    api("POST", heb() + "/comptes-fichiers", json=corps)
    a = h["acces"]
    import paramiko

    for _ in range(20):
        try:
            t = paramiko.Transport((a["hoteTransfert"], a["portSftp"]))
            t.connect(username="labo", password="Essai-lab-1")  # noqa: S106
            break
        except Exception as exc:  # noqa: BLE001 — conteneur qui démarre
            derniere = exc
            time.sleep(3)
    else:
        raise AssertionError(derniere)
    f = paramiko.SFTPClient.from_transport(t)
    assert f is not None
    print("  sftp :", f.listdir("."), f.listdir("www"), flush=True)
    with f.open("www/essai.txt", "w") as d:
        d.write("depuis le sftp")
    visite(etat["provisoire"], "depuis le sftp", "/essai.txt")


def drive() -> None:
    api("POST", "/web/drive", json={"domaine": DOMAINE, "palier": "starter", "sieges": 1})
    d = next(d for d in liste("/web/drive") if d["domaine"] == DOMAINE)
    garder(drive=d["id"], drive_hote=d["hote"])
    visite(d["hote"], '"installed":true', "/status.php", 420)


def services() -> None:
    """Les services managés qui s'installent vraiment, commandés un par un puis résiliés. Demande
    SYNELIA_SERVICES_OUVERTS (posé par `web.sh`). Un hôte ne se vend qu'une fois : le blog et le
    drive des étapes précédentes laissent la place."""
    for x in liste("/web/sites"):
        if x["hote"] == f"blog.{DOMAINE}":
            api("DELETE", f"/web/sites/{x['id']}", params={"confirmation": x["hote"]})
    if any(d["domaine"] == DOMAINE for d in liste("/web/drive")):
        supprimer_drive()
    for slug, chemin, attendu in (
        ("wordpress", "/wp-admin/install.php", "wordpress"),
        ("analytics-web", "/", "matomo"),
        ("prestashop", "/", "prestashop"),
        ("drive-pro", "/status.php", '"installed":true'),
    ):
        fiche = api("GET", f"/catalogue/services/{slug}")
        corps = {"catalogSlug": slug, "nom": slug, "mode": fiche["modes"][0], "site": "GBM"}
        corps |= {"palier": fiche["paliers"][0]["code"], "domaine": DOMAINE}
        api("POST", "/services", json=corps)
        sv = next(x for x in liste("/services") if x["nom"] == slug)
        assert sv["statut"] == "operationnel", sv
        visite(sv["domaine"], attendu, chemin)
        if slug == "prestashop":
            connexion_prestashop(sv)
        api("DELETE", f"/services/{sv['id']}", params={"confirmation": slug})
        absent(sv["domaine"])


def connexion_prestashop(sv: dict) -> None:
    """Le compte annoncé ouvre l'administration : une installation interrompue laisse la vitrine
    debout, sans aucun compte."""
    ident = api("GET", f"/services/{sv['id']}/identifiants-admin")
    dossier = ident["url"].rstrip("/").rsplit("/", 1)[1]
    with httpx.Client(
        base_url=f"https://{etat['vip']}",
        headers={"Host": sv["domaine"]},
        verify=False,  # noqa: S501 — pas d'ACME dans le labo
        timeout=60,
    ) as nav:
        r = nav.post(
            f"/{dossier}/index.php?controller=AdminLogin",
            data={
                "ajax": 1,
                "controller": "AdminLogin",
                "submitLogin": 1,
                "email": ident["utilisateur"],
                "passwd": ident["motDePasse"],
            },
        )
    assert r.status_code == 200 and r.json().get("hasErrors") is False, (
        r.status_code,
        r.text[:600],
    )
    print("  prestashop : compte annoncé connecté", flush=True)


def sauvegarde() -> None:
    plan = next(p for p in liste(f"/web/backup?hebergementId={etat['heb']}"))
    p = f"/web/backup/{plan['id']}"
    api("POST", p + "/execution")
    api("POST", p + "/test-restauration")
    execution = api("GET", p)["executions"][-1]["id"]
    api("POST", p + "/restauration", json={"executionId": execution, "granularite": "complete"})
    visite(etat["provisoire"], "PHP", delai=300)


def redemarrage() -> None:
    api("POST", heb() + "/redemarrage", json={"services": ["web"]})
    visite(etat["provisoire"], "PHP", delai=300)


def palier() -> None:
    api("PATCH", heb(), json={"palier": "pro", "site": "GBM"})
    visite(etat["provisoire"], "PHP", delai=300)


def projet(cible: str) -> None:
    esp = liste("/espaces")[0]["id"]
    zone = api("GET", "/zone-applicative")
    assert cible in zone["ciblesDisponibles"], zone
    nom = f"lab-{cible.replace('_', '-')}"
    p = next((x for x in liste("/projets") if x["nom"] == nom), None)
    p = p or api("POST", "/projets", json={"nom": nom, "espaceId": esp, "cible": cible})
    v = {"cle": "WHOAMI_NAME", "valeur": f"projet {cible}", "portee": "runtime"}
    v |= {"environnements": ["production"], "secret": False}
    api("PUT", f"/projets/{p['id']}/variables", json={"variables": [v]})
    s = f"/projets/{p['id']}/services"
    corps = {"type": "application", "environnement": "production", "portConteneur": 80}
    source = {"type": "image", "ref": "traefik/whoami:v1.11"}
    pg = {"nom": "pg", "type": "base", "environnement": "production"}
    deja = {x["nom"] for x in liste(s)}  # reprise après une étape interrompue
    if "web" not in deja:
        api("POST", s, json={**corps, "nom": "web", "source": source})
    if "pg" not in deja:
        api("POST", s, json={**pg, "moteur": "postgresql", "version": "17"})
    web = next(x for x in liste(s) if x["nom"] == "web")
    assert {x["statut"] for x in liste(s)} == {"running"}, liste(s)
    from synelia.modules.projets.service import domaine_service_vm

    hote = domaine_service_vm(web["id"])
    if "vip" not in etat:
        garder(vip=os.environ["PVE_VIP"])
    visite(hote, f"Name: projet {cible}")
    j = api("GET", f"{s}/{web['id']}/journaux")
    print("  journaux :", str(j)[:200], flush=True)
    api("POST", f"{s}/{web['id']}/arret")
    r = httpx.get(f"http://{etat['vip']}/", headers={"Host": hote}, timeout=30)
    assert r.status_code >= 500, r.status_code
    api("POST", f"{s}/{web['id']}/demarrage")
    visite(hote, "Name:")
    garder(**{f"projet_{cible}": [p["id"], p["nom"], hote]})


def projet_dedie() -> None:
    projet("vm")


def projet_partage() -> None:
    projet("vm_partagee")


def cron_projet() -> None:
    """Une tâche chaque minute sur le projet dédié : lancée par l'hôte, puis à la main."""
    s = f"/projets/{etat['projet_vm'][0]}/services"
    if "horloge" not in {x["nom"] for x in liste(s)}:
        corps = {"nom": "horloge", "type": "cron", "environnement": "production"}
        corps |= {"source": {"type": "image", "ref": "alpine:3.23"}}  # type: ignore[dict-item]
        corps |= {"cron": {"expression": "* * * * *", "commande": "echo top; exit 0"}}  # type: ignore[dict-item]
        api("POST", s, json=corps)
    sid = next(x["id"] for x in liste(s) if x["nom"] == "horloge")
    fin = time.time() + 130
    while not (d := api("GET", f"{s}/{sid}")["cron"]).get("derniereExecution"):
        assert time.time() < fin, d
        time.sleep(5)
    print("  par l'horaire :", d, flush=True)
    api("POST", f"{s}/{sid}/execution")
    assert api("GET", f"{s}/{sid}")["cron"]["statut"] == "ok"
    api("DELETE", f"{s}/{sid}", params={"confirmation": "horloge"})


def copie(base: dict, dans: Callable[[str], str]) -> None:
    """Une base de projet copiée, abîmée, restaurée, puis sa copie supprimée. `dans` lance un
    script dans le conteneur de la base."""
    sql = 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc '
    dans(sql + "'CREATE TABLE IF NOT EXISTS t (n INT); INSERT INTO t VALUES (42)'")
    plan = {"nom": f"copie-{base['id'][-12:]}", "scope": {"type": "service", "valeur": base["id"]}}
    plan |= {"frequence": "quotidien", "mode": "complete", "retentionJours": 7}
    plan |= {"destinations": [{"type": "local"}]}
    plan = api("POST", "/sauvegarde/plans", json=plan)
    api("POST", f"/sauvegarde/plans/{plan['id']}/execution")
    point = next(x for x in liste("/sauvegarde/points") if x["resourceId"] == base["id"])
    dans(sql + "'DROP TABLE t'")
    corps = {"pointId": point["id"], "cible": "origine", "granularite": "complete"}
    api("POST", "/sauvegarde/restaurations", json=corps)
    assert "42" in dans(sql + "'SELECT n FROM t'")
    api("DELETE", f"/sauvegarde/points/{point['id']}", params={"confirmation": base["nom"]})
    print("  base copiée, abîmée, restaurée", flush=True)


def copie_base() -> None:
    """La base du projet dédié, sur son hôte Docker ; la copie doit quitter l'hôte à la fin."""
    pid = etat["projet_vm"][0]
    pg = next(x for x in liste(f"/projets/{pid}/services") if x["nom"] == "pg")
    vms_ = subprocess.run(["qm", "list"], capture_output=True, text=True, check=True).stdout  # noqa: S607
    vmid = next(x.split()[0] for x in vms_.splitlines() if x.split()[1] == f"vm-projet-{pid[-12:]}")

    def hote(script: str) -> str:
        commande = ["qm", "guest", "exec", vmid, "--timeout", "60", "--", "bash", "-c", script]
        r = subprocess.run(commande, capture_output=True, text=True, check=True)  # noqa: S603
        d = json.loads(r.stdout)
        assert d.get("exitcode") == 0, d
        return d.get("out-data", "")

    copie(pg, lambda x: hote(f"docker exec svc-{pg['id'][-12:]} sh -c {shlex.quote(x)}"))
    reste = hote(f"ls /srv/synelia/sauvegardes/{pg['id']} 2>/dev/null || true").strip()
    assert not reste, reste


def projet_k8s() -> None:
    """La cible `k8s` sur le k3s de `k3s.sh` : n8n garde son compte au redémarrage, une
    tâche planifiée s'exécute, une base se copie et se restaure."""
    from kubernetes import client, config

    config.load_kube_config(str(BASE / "k3s.yaml"))
    esp = liste("/espaces")[0]["id"]
    p = next((x for x in liste("/projets") if x["nom"] == "lab-k8s"), None)
    p = p or api("POST", "/projets", json={"nom": "lab-k8s", "espaceId": esp, "cible": "k8s"})
    ns, s = f"projet-{p['id']}", f"/projets/{p['id']}/services"

    def dans(service: str, script: str) -> str:
        r = subprocess.run(  # noqa: S603
            ["kubectl", "exec", "-n", ns, f"deploy/svc-{service}", "--", "sh", "-c", script],  # noqa: S607
            env={**os.environ, "KUBECONFIG": str(BASE / "k3s.yaml")},
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.returncode == 0, r.stderr
        return r.stdout

    deja = {x["nom"] for x in liste(s)}
    if "n8n" not in deja:
        corps = {"nom": "n8n", "type": "application", "environnement": "production"}
        api("POST", s, json={**corps, "modeleSlug": "n8n"})
    if "horloge" not in deja:
        corps = {"nom": "horloge", "type": "cron", "environnement": "production"}
        corps |= {"source": {"type": "image", "ref": "alpine:3.23"}}  # type: ignore[dict-item]
        corps |= {"cron": {"expression": "* * * * *", "commande": "echo top; exit 0"}}  # type: ignore[dict-item]
        api("POST", s, json=corps)
    if "pg" not in deja:
        corps = {"nom": "pg", "type": "base", "environnement": "production"}
        api("POST", s, json={**corps, "moteur": "postgresql", "version": "17"})
    assert {x["statut"] for x in liste(s)} == {"running"}, liste(s)
    n8n = next(x for x in liste(s) if x["nom"] == "n8n")
    pg = next(x for x in liste(s) if x["type"] == "base")
    horloge = next(x for x in liste(s) if x["nom"] == "horloge")
    ident = api("GET", f"{s}/{n8n['id']}/identifiants")

    def connecter() -> None:
        corps = {"emailOrLdapLoginId": ident["utilisateur"], "password": ident["motDePasse"]}
        requete = "wget -qO- --header 'Content-Type: application/json' --post-data '"
        requete += json.dumps(corps) + "' http://127.0.0.1:5678/rest/login"
        fin = time.time() + 120
        while True:
            try:
                assert ident["utilisateur"] in dans(n8n["id"], requete)
                break
            except AssertionError:
                if time.time() > fin:
                    raise
                time.sleep(4)
        print("  n8n : compte annoncé connecté", flush=True)

    connecter()
    for x in (n8n, pg):
        api("POST", f"{s}/{x['id']}/arret")
    for x in (pg, n8n):
        api("POST", f"{s}/{x['id']}/demarrage")
    connecter()
    lignes = api("GET", f"{s}/{n8n['id']}/journaux")["lignes"]
    assert lignes, "journaux vides"
    print("  journaux :", lignes[-1], flush=True)

    fin = time.time() + 130
    while not (d := api("GET", f"{s}/{horloge['id']}")["cron"]).get("derniereExecution"):
        assert time.time() < fin, d
        time.sleep(5)
    api("POST", f"{s}/{horloge['id']}/execution")
    print("  tâche :", api("GET", f"{s}/{horloge['id']}")["cron"], flush=True)

    copie(pg, lambda script: dans(pg["id"], script))
    _vider("lab-k8s")
    noms = [n.metadata.name for n in client.CoreV1Api().list_namespace().items]
    assert ns not in noms, noms


def tache() -> None:
    """Une tâche de l'hébergement, dans le conteneur du site."""
    corps = {"libelle": "essai", "expression": "* * * * *", "commande": "php -r 'exit(0);'"}
    url = heb() + "/taches"
    tid = api("POST", url, json=corps)["id"]
    fin = time.time() + 130
    while not (d := next(x for x in liste(url) if x["id"] == tid)).get("derniereExecution"):
        assert time.time() < fin, d
        time.sleep(5)
    assert d["statut"] == "ok", d
    api("PATCH", f"{url}/{tid}", json={**corps, "commande": "php -r 'exit(3);'"})
    api("POST", f"{url}/{tid}/execution")
    d = next(x for x in liste(url) if x["id"] == tid)
    assert d["statut"] == "echec", d
    api("DELETE", f"{url}/{tid}")


def _vider(nom: str) -> None:
    """Supprime un projet et ses services ; rien s'il n'existe pas (reprise d'une étape coupée)."""
    for p in [x for x in liste("/projets") if x["nom"] == nom]:
        s = f"/projets/{p['id']}/services"
        for x in liste(s):
            api("DELETE", f"{s}/{x['id']}", params={"confirmation": x["nom"]})
        api("DELETE", f"/projets/{p['id']}", params={"confirmation": nom})


def modele() -> None:
    """Un modèle dans un projet à lui : servi, connecté, gardé au redémarrage."""
    from synelia.modules.projets.service import domaine_service_vm

    _vider("lab-modele")
    esp = liste("/espaces")[0]["id"]
    p = api("POST", "/projets", json={"nom": "lab-modele", "espaceId": esp, "cible": "vm"})
    s = f"/projets/{p['id']}/services"
    corps = {"nom": "n8n", "type": "application", "environnement": "production"}
    api("POST", s, json={**corps, "modeleSlug": "n8n"})
    assert {x["statut"] for x in liste(s)} == {"running"}, liste(s)
    sv = next(x for x in liste(s) if x["nom"] == "n8n")
    ident = api("GET", f"{s}/{sv['id']}/identifiants")
    hote = domaine_service_vm(sv["id"])

    def connecter() -> None:
        r = httpx.post(
            f"http://{etat['vip']}/rest/login",
            headers={"Host": hote},
            json={
                "emailOrLdapLoginId": ident["utilisateur"],
                "password": ident["motDePasse"],
            },
            timeout=30,
        )
        assert r.status_code == 200, r.text[:300]
        print("  compte annoncé : connecté", flush=True)

    visite(hote, "n8n")
    connecter()
    api("POST", f"{s}/{sv['id']}/arret")
    api("POST", f"{s}/{sv['id']}/demarrage")
    visite(hote, "n8n")
    connecter()
    _vider("lab-modele")


def _supprimer_projet(cible: str) -> None:
    pid, nom, hote = etat[f"projet_{cible}"]
    for s in liste(f"/projets/{pid}/services"):
        api("DELETE", f"/projets/{pid}/services/{s['id']}", params={"confirmation": s["nom"]})
    absent(hote)
    api("DELETE", f"/projets/{pid}", params={"confirmation": nom})


def supprimer_projets() -> None:
    for cible in ("vm", "vm_partagee"):
        if f"projet_{cible}" in etat:
            _supprimer_projet(cible)


def supprimer_drive() -> None:
    api("DELETE", f"/web/drive/{etat['drive']}", params={"confirmation": DOMAINE})
    absent(etat["drive_hote"])


def supprimer_hebergement() -> None:
    api("DELETE", heb(), params={"confirmation": etat["provisoire"]})
    absent(etat["provisoire"])


def vms() -> None:
    """Ce qui tourne vraiment sur le nœud, vu du nœud."""
    print(subprocess.run(["qm", "list"], capture_output=True, text=True, check=False).stdout)  # noqa: S607


connexion()
for nom in sys.argv[1:]:
    print(f"── {nom}", flush=True)
    globals()[nom]()
    print(f"OK {nom}", flush=True)
