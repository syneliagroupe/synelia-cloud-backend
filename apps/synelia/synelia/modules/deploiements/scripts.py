"""Scripts `sh` du déploiement, lancés en root sur l'hôte Docker du projet. Chacun écrit sur sa
sortie des lignes `@cle valeur` que le service relit, et sur l'erreur la fin du journal utile."""

from __future__ import annotations

import shlex

from synelia_contract import modeles as m

from synelia.modules.projets.service import RACINE_DOCKER_VM_PROJET as RACINE

# Épinglée par empreinte : des étiquettes de cette image ont été compromises en mars 2026
# (GHSA-69fq-xp46-6x23). Elle ne reçoit qu'une archive en lecture seule, jamais la prise Docker.
TRIVY = (
    "aquasec/trivy:0.76.2@sha256:8f6bb947dbc528902e11f2f5be52f7b519f6a39d5d148f41166f2040499768fb"
)
_GABARIT_TRIVY = (
    "{{range .}}{{range .Vulnerabilities}}{{.Severity}}|{{.VulnerabilityID}}|{{.PkgName}}|"
    '{{.InstalledVersion}}|{{.FixedVersion}}|{{.Title}}{{"\\n"}}{{end}}{{end}}'
)
_SEVERITES = {"CRITICAL": "eleve", "HIGH": "moyen", "MEDIUM": "faible"}
_FINDINGS_MAX = 50


def recuperer(image: str) -> str:
    """Tire l'image et donne son empreinte. Une image construite ici n'a pas de registre : elle
    doit déjà être sur l'hôte."""
    q = shlex.quote(image)
    if image.startswith("localhost/"):
        return (
            f"docker image inspect {q} >/dev/null 2>&1 || {{ echo "
            "\"Cette version n'est plus sur l'hôte : relancez un déploiement.\" >&2; exit 1; }\n"
        )
    return f"""docker pull -q {q} >/dev/null || exit 1
docker image inspect -f '{{{{range .RepoDigests}}}}{{{{printf "@empreinte %s\\n" .}}}}{{{{end}}}}' {q}
"""


def construire(url: str, ref: str | None, image: str, args: dict[str, str]) -> str:
    """Un seul commit récupéré, puis `docker build` du `Dockerfile` à la racine."""
    dossier = f"{RACINE}/construction-{image.rpartition(':')[2]}"
    options = " ".join(f"--build-arg {shlex.quote(f'{k}={v}')}" for k, v in args.items())
    return f"""export GIT_TERMINAL_PROMPT=0
D={dossier}; J=$D.log
trap 'rm -rf "$D" "$J"' EXIT
echec() {{ echo "$1" >&2; tail -n 12 "$J" | cut -c1-200 >&2; exit 1; }}
command -v git >/dev/null || (apt-get update -q; DEBIAN_FRONTEND=noninteractive apt-get install -y -q git) >"$J" 2>&1
mkdir -p "$D" && cd "$D" && git init -q || exit 1
timeout 300 git fetch -q --depth 1 {shlex.quote(url)} {shlex.quote(ref or "HEAD")} >"$J" 2>&1 || echec "Dépôt, branche ou commit introuvable (seuls les dépôts publics sont lus)."
git checkout -q FETCH_HEAD >"$J" 2>&1 || echec "Extraction du dépôt impossible."
[ -f Dockerfile ] || echec "Aucun fichier Dockerfile à la racine du dépôt."
timeout 1500 docker build -t {shlex.quote(image)} {options} . >"$J" 2>&1 || echec "La construction a échoué."
git log -1 --format='@commit %H%n@message %s'
tail -n 15 "$J" | cut -c1-300
"""


def analyser(image: str) -> str:
    """Trivy sur une archive de l'image ; au plus 500 lignes, les critiques d'abord. Le verrou :
    le cache de Trivy n'admet qu'un lecteur à la fois."""
    return f"""T=$(mktemp -d {RACINE}/analyse-XXXXXX) || exit 1
trap 'rm -rf "$T"' EXIT
mkdir -p {RACINE}/trivy
docker save -o "$T/image.tar" {shlex.quote(image)} || exit 1
flock -w 900 {RACINE}/trivy/verrou docker run --rm -v "$T:/analyse:ro" -v {RACINE}/trivy:/root/.cache/trivy {TRIVY} image --quiet --input /analyse/image.tar --scanners vuln --severity CRITICAL,HIGH,MEDIUM --timeout 10m --skip-version-check --format template --template {shlex.quote(_GABARIT_TRIVY)} >"$T/sortie" || exit 1
sort -u "$T/sortie" | grep . | head -n 500
echo "@analyse ok"
"""


def valeurs(sortie: str, cle: str) -> list[str]:
    prefixe = f"@{cle} "
    return [x.removeprefix(prefixe).strip() for x in sortie.splitlines() if x.startswith(prefixe)]


def epingler(ref: str, empreintes: list[str]) -> str:
    """`nginx:1.27` → `nginx@sha256:…` : l'étiquette peut changer de contenu, pas un retour
    arrière. On prend l'empreinte du dépôt demandé, pas celle d'un autre au même contenu."""

    def depot(x: str) -> str:
        x = x.partition("@")[0]
        tete, _, queue = x.rpartition("/")
        x = (f"{tete}/" if tete else "") + queue.partition(":")[0]
        return x.removeprefix("docker.io/").removeprefix("library/")

    return next((e for e in empreintes if depot(e) == depot(ref)), ref)


def lire_analyse(sortie: str) -> tuple[list[m.Finding], str, int] | None:
    """(constats, résumé, critiques corrigeables), ou `None` si Trivy n'a pas tourné (socle
    simulé) : ne jamais annoncer une analyse qui n'a pas eu lieu."""
    if "@analyse ok" not in sortie:
        return None
    vus = [x.split("|", 5) for x in sortie.splitlines() if x.count("|") >= 5]
    vus = [x for x in vus if x[0] in _SEVERITES]
    n = {s: sum(x[0] == s for x in vus) for s in _SEVERITES}
    constats = [
        m.Finding(
            severite=_SEVERITES[severite],  # type: ignore[arg-type]
            titre=f"{cve} · {paquet} {version}",
            detail=titre or cve,
            correctif=m.Correctif1(libelle=f"Passer à {corrige}", action="mettre_a_jour")
            if corrige
            else None,
        )
        for severite, cve, paquet, version, corrige, titre in vus[:_FINDINGS_MAX]
    ]
    resume = (
        f"{n['CRITICAL']} critique(s) · {n['HIGH']} élevée(s) · {n['MEDIUM']} moyenne(s)"
        if vus
        else "Aucune vulnérabilité moyenne ou plus grave"
    )
    return constats, resume, sum(x[0] == "CRITICAL" and bool(x[4]) for x in vus)
