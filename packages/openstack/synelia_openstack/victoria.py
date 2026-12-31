"""VictoriaMetrics / VictoriaLogs : observabilité (journaux, métriques, liens de sortie).

Paire `VictoriaSimule` / `VictoriaReel`. En simulation, on renvoie des séries vides et un
lien prêt à l'emploi ; le réel n'est appelé que si l'URL VictoriaMetrics/VictoriaLogs/Grafana
correspondante est configurée — sinon on retombe silencieusement sur le comportement simulé
(même motif que `synelia.modules.ia_agents` pour LiteLLM : une intégration optionnelle absente
ne doit jamais faire échouer l'écran, elle le dégrade)."""

from __future__ import annotations

import json
import math
import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx

ENV_METRICS_URL = "SYNELIA_VICTORIAMETRICS_URL"
ENV_LOGS_URL = "SYNELIA_VICTORIALOGS_URL"
ENV_GRAFANA_URL = "SYNELIA_GRAFANA_URL"

LIGNES_MAX = 20  # l'extrait du portail ; une ligne de plus dit qu'il en reste
_NIVEAUX = {"ERR": "ERROR", "CRI": "ERROR", "FAT": "ERROR", "WAR": "WARN", "DEB": "DEBUG"}

# Largeur de fenêtre et pas d'échantillonnage par format `SparkChart` — CLAUDE.md du
# frontend borne l'observabilité à ces trois fenêtres, on n'en sert pas d'autres.
_FENETRES: dict[str, tuple[int, int]] = {
    "24h": (24 * 3600, 3600),
    "7j": (7 * 86400, 86400),
    "30j": (30 * 86400, 86400),
}


class VictoriaSimule:
    def lien_logs(self, recherche: str | None = None) -> str:
        base = os.environ.get(ENV_LOGS_URL) or "https://victorialogs.synelia.cloud"
        # `recherche` est un texte libre côté utilisateur (peut contenir `&`, `#`, espaces…) :
        # non échappé, il tronquait ou corrompait silencieusement le lien de sortie généré
        # (vérifié en direct : `?recherche=error & disk#1 100%` produisait un lien
        # `?query=error & disk#1 100%` — `#` coupe l'URL en fragment, `&` ajoute un faux
        # paramètre, le reste de la recherche de l'utilisateur disparaît).
        q = f"?{urlencode({'query': recherche})}" if recherche else ""
        return f"{base}/select/logsql/ui{q}"

    def lien_grafana(self) -> str | None:
        return None

    def lien_centreon(self) -> str | None:
        return None

    def extrait_logs(
        self,
        org_id: str,
        ressource_id: str | None = None,
        niveau: str | None = None,
        depuis: str | None = None,
        recherche: str | None = None,
    ) -> list[dict[str, Any]]:
        return []

    def serie(self, promql: str, fenetre: str) -> list[dict[str, Any]]:
        """Points `{"ts": iso, "valeur": float}` sur la fenêtre — [] hors intégration réelle."""
        return []

    def valeur(self, promql: str) -> float:
        """Dernière valeur instantanée d'une requête PromQL — `0.0` hors intégration réelle."""
        return 0.0

    def ecrit(self) -> bool:
        """Vrai quand un relevé déposé ici sera conservé."""
        return False

    def ecrire(self, lignes: list[str]) -> None:
        """Dépose des mesures au format d'exposition Prometheus."""
        return None


class VictoriaReel(VictoriaSimule):
    def ecrit(self) -> bool:
        return bool(os.environ.get(ENV_METRICS_URL))

    def ecrire(self, lignes: list[str]) -> None:
        url = os.environ.get(ENV_METRICS_URL)
        if url and lignes:
            r = httpx.post(
                f"{url}/api/v1/import/prometheus", content="\n".join(lignes) + "\n", timeout=10
            )
            r.raise_for_status()

    def lien_grafana(self) -> str | None:
        return os.environ.get(ENV_GRAFANA_URL)

    def extrait_logs(
        self,
        org_id: str,
        ressource_id: str | None = None,
        niveau: str | None = None,
        depuis: str | None = None,
        recherche: str | None = None,
    ) -> list[dict[str, Any]]:
        url = os.environ.get(ENV_LOGS_URL)
        if not url:
            return super().extrait_logs(org_id, ressource_id, niveau, depuis, recherche)
        # Le filtre d'organisation passe par `extra_filters` : VictoriaLogs l'applique à la
        # requête entière, sous-requêtes comprises. Le texte cherché n'est qu'une chaîne.
        portee = {"org": org_id, **({"ressource": ressource_id} if ressource_id else {})}
        requete = f"i({json.dumps(recherche, ensure_ascii=False)}*)" if recherche else "*"
        if niveau:
            requete += f" level:i({json.dumps(niveau)}*)"
        debut = depuis or (datetime.now(UTC) - timedelta(days=1)).isoformat()
        r = httpx.post(
            f"{url}/select/logsql/query",
            data={
                "query": f"{requete} | sort by (_time) desc limit {LIGNES_MAX + 1}",
                "extra_filters": json.dumps(portee),
                "start": debut,
                "limit": str(LIGNES_MAX + 1),
            },
            timeout=5,
        )
        r.raise_for_status()
        return [_ligne_log(json.loads(x)) for x in r.text.splitlines() if x.strip()]

    def serie(self, promql: str, fenetre: str) -> list[dict[str, Any]]:
        url = os.environ.get(ENV_METRICS_URL)
        if not url:
            return []
        duree_s, pas_s = _FENETRES.get(fenetre, _FENETRES["24h"])
        fin = time.time()
        try:
            r = httpx.get(
                f"{url}/api/v1/query_range",
                params={"query": promql, "start": fin - duree_s, "end": fin, "step": pas_s},
                timeout=5,
            )
            r.raise_for_status()
        except httpx.HTTPError:
            return []
        resultats = r.json().get("data", {}).get("result", [])
        if not resultats:
            return []
        return [
            {
                "ts": datetime.fromtimestamp(float(ts), tz=UTC),
                "valeur": _nombre(valeur),
            }
            for ts, valeur in resultats[0].get("values", [])
        ]

    def valeur(self, promql: str) -> float:
        url = os.environ.get(ENV_METRICS_URL)
        if not url:
            return 0.0
        try:
            r = httpx.get(f"{url}/api/v1/query", params={"query": promql}, timeout=5)
            r.raise_for_status()
        except httpx.HTTPError:
            return 0.0
        resultats = r.json().get("data", {}).get("result", [])
        if not resultats:
            return 0.0
        try:
            return _nombre(resultats[0]["value"][1])
        except (KeyError, IndexError):
            return 0.0


def _nombre(valeur: Any) -> float:
    try:
        n = float(valeur)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if math.isnan(n) else n  # VictoriaMetrics renvoie parfois "NaN" en texte


def _ligne_log(brut: dict[str, Any]) -> dict[str, Any]:
    """Une ligne VictoriaLogs dans la forme du contrat (`LigneLog`)."""
    return {
        "ts": brut.get("_time"),
        "niveau": _NIVEAUX.get(str(brut.get("level") or "")[:3].upper(), "INFO"),
        "source": str(brut.get("source") or brut.get("ressource") or ""),
        "message": str(brut.get("_msg") or ""),
    }
