"""Fabrique FastAPI : middlewares, routeurs des modules, cycle de vie."""

from __future__ import annotations

import hmac
import importlib
import os
import pkgutil
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, FastAPI, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, ORJSONResponse
from synelia_kernel import erreurs
from synelia_kernel.config import reglages
from synelia_kernel.dates import iso
from synelia_kernel.journal import configurer, journal

from synelia import erreurs_http, modules, otel
from synelia.deps.correlation import CorrelationMiddleware

log = journal("app")

_SCALAR = """<!doctype html><html><head><meta charset="utf-8"><title>Synelia Cloud — API</title></head>
<body><script id="api-reference" data-url="{url}"></script>
<script src="https://cdn.jsdelivr.net/npm/@scalar/api-reference"></script></body></html>"""


def routeurs_modules() -> list[APIRouter]:
    """Découvre `synelia.modules.<x>.router` : un module s'ajoute sans toucher à ce fichier."""
    routeurs: list[APIRouter] = []
    for info in sorted(pkgutil.iter_modules(modules.__path__), key=lambda i: i.name):
        mod = importlib.import_module(f"{modules.__name__}.{info.name}")
        candidats = [getattr(mod, "router", None), *(getattr(mod, "routers", []) or [])]
        for r in candidats:
            if isinstance(r, APIRouter) and not any(r is x for x in routeurs):
                routeurs.append(r)
    return routeurs


def creer_app() -> FastAPI:
    r = reglages()
    configurer(json=r.env != "local")

    @asynccontextmanager
    async def _vie(app: FastAPI):
        from synelia_db.session import fermer, initialiser_schema

        from synelia import amorcage

        await initialiser_schema()
        if await amorcage.amorcer() and r.graine_demo:
            from synelia import graine

            await graine.semer(app)
        log.info(
            "api.demarree",
            env=r.env,
            base="sqlite" if r.est_sqlite else "postgres",
            fournisseur=r.fournisseur,
        )
        yield
        await fermer()

    app = FastAPI(
        title=r.nom,
        version=r.version,
        description="Backend de Synelia Cloud — contrat `openapi.json` du portail, servi sur OpenStack.",
        default_response_class=ORJSONResponse,
        openapi_url=f"{r.prefixe_api}/openapi.json",
        docs_url=None,
        redoc_url=None,
        lifespan=_vie,
        servers=[{"url": r.url_publique + r.prefixe_api}],
    )
    erreurs_http.installer(app)  # avant CORS et corrélation : voir `ErreursInternes`
    app.add_middleware(
        CORSMiddleware,
        allow_origins=r.cors_origines,
        allow_credentials=r.cors_origines != ["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Correlation-Id"],
    )
    app.add_middleware(CorrelationMiddleware)
    otel.configurer(app, version=r.version, env=r.env)

    v1 = APIRouter(prefix=r.prefixe_api)
    for routeur in routeurs_modules():
        v1.include_router(routeur)
    app.include_router(v1)

    @app.get("/healthz", include_in_schema=False)
    @app.get(f"{r.prefixe_api}/healthz", include_in_schema=False)
    async def healthz() -> dict[str, Any]:
        return {"statut": "ok", "version": r.version, "env": r.env, "date": iso()}

    @app.get("/", include_in_schema=False)
    async def racine() -> dict[str, Any]:
        return {
            "nom": r.nom,
            "version": r.version,
            "contrat": f"{r.prefixe_api}/openapi.json",
            "docs": f"{r.prefixe_api}/docs",
        }

    # Démo publique (Vercel) : la tâche planifiée de `vercel.json` présente `CRON_SECRET`.
    # `CRON_SECRET` est le nom standard de Vercel et `vercel.json` sert aussi la production :
    # sans `SYNELIA_GRAINE_DEMO`, cette route, qui vide la base, n'existe pas.
    secret_cron = os.environ.get("CRON_SECRET")
    if secret_cron and r.graine_demo:

        @app.get(f"{r.prefixe_api}/interne/demo/reinitialiser", include_in_schema=False)
        async def reinitialiser_demo(authorization: str = Header("")) -> dict[str, Any]:
            if not hmac.compare_digest(authorization, f"Bearer {secret_cron}"):
                raise erreurs.non_authentifie("Réservé à la tâche planifiée de la démo.")
            from synelia import graine

            await graine.reinitialiser(app)
            return {"statut": "ok", "date": iso()}

    if r.docs_actives:

        @app.get(f"{r.prefixe_api}/docs", include_in_schema=False)
        async def docs() -> HTMLResponse:
            return HTMLResponse(_SCALAR.format(url=f"{r.prefixe_api}/openapi.json"))

    return app
