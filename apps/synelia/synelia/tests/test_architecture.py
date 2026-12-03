"""Garde-fous d'architecture : les règles de `docs/GUIDE-MODULE.md` vérifiées par le build.

Cliquet : `TOLERES` fige les écarts existants, fichier par fichier. Un écart nouveau fait
échouer le test ; un écart corrigé aussi, tant que `TOLERES` n'est pas abaissé — la liste
ne peut que décroître. Aucune nouvelle entrée sans le dire en revue.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

MODULES = Path(__file__).resolve().parents[1] / "modules"

# Un routeur fait du HTTP : ni SQL, ni amont.
_INTERDITS_ROUTEUR = ("sqlalchemy", "synelia_db", "synelia_openstack")
# Un module ne parle jamais au SDK ni à la fabrique de connexions.
_INTERDITS_MODULE = ("openstack", "synelia_openstack.fabrique")
_SUFFIXES_PILOTE = ("OpenStack", "Reel", "Simule")


def _importe(noeud: ast.AST) -> list[str]:
    if isinstance(noeud, ast.Import):
        return [a.name for a in noeud.names]
    if isinstance(noeud, ast.ImportFrom) and noeud.module:
        return [noeud.module, *(f"{noeud.module}.{a.name}" for a in noeud.names)]
    return []


def _sous(nom: str, prefixes: tuple[str, ...]) -> bool:
    return any(nom == p or nom.startswith(p + ".") for p in prefixes)


def _nom(expr: ast.AST) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return ""


def _appel_amont(expr: ast.AST) -> bool:
    """`amont().x(...)` / `amont_cinder().x(...)` : un appel synchrone à l'amont.

    ponytail: repère les fabriques nommées `amont*` seulement ; un helper qui appelle
    l'amont sous un autre nom (`web_heb.image_ubuntu()`) échappe au test. Disparaît avec
    les pilotes asynchrones (phase 2), qui rendent l'erreur impossible à écrire."""
    return (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and isinstance(expr.func.value, ast.Call)
        and _nom(expr.func.value.func).startswith("amont")
    )


def _bloquants(fonction: ast.AsyncFunctionDef) -> int:
    """Appels amont exécutés sur la boucle : ceux d'une coroutine, hors lambda et hors
    fonction synchrone imbriquée (qui, elles, partent dans `asyncio.to_thread`)."""
    n, pile = 0, list(ast.iter_child_nodes(fonction))
    while pile:
        x = pile.pop()
        if isinstance(x, ast.Lambda | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        n += _appel_amont(x)
        pile.extend(ast.iter_child_nodes(x))
    return n


def ecarts() -> Counter[tuple[str, str]]:
    trouve: Counter[tuple[str, str]] = Counter()
    for f in sorted(MODULES.rglob("*.py")):
        if "tests" in f.parts:
            continue
        rel = f.relative_to(MODULES).as_posix()
        arbre = ast.parse(f.read_text(encoding="utf-8"))
        routeur = f.name.startswith("router")
        for x in ast.walk(arbre):
            noms = _importe(x)
            if routeur and any(_sous(n, _INTERDITS_ROUTEUR) for n in noms):
                trouve["routeur-importe-sql-ou-amont", rel] += 1
            if any(_sous(n, _INTERDITS_MODULE) for n in noms):
                trouve["module-importe-sdk", rel] += 1
            if (
                isinstance(x, ast.Call)
                and _nom(x.func) == "isinstance"
                and len(x.args) == 2
                and any(
                    _nom(t).endswith(_SUFFIXES_PILOTE)
                    for t in (x.args[1].elts if isinstance(x.args[1], ast.Tuple) else [x.args[1]])
                )
            ):
                trouve["isinstance-sur-pilote", rel] += 1
            if (
                isinstance(x, ast.Compare)
                and any(_nom(e) == "fournisseur" for e in [x.left, *x.comparators])
                and any(
                    isinstance(e, ast.Constant) and e.value == "openstack"
                    for e in [x.left, *x.comparators]
                )
            ):
                trouve["test-fournisseur-openstack", rel] += 1
            if isinstance(x, ast.AsyncFunctionDef) and (n := _bloquants(x)):
                trouve["amont-bloquant-dans-coroutine", rel] += n
    return trouve


# Écarts constatés au 2026-12-03 (master 87a6a46), à faire disparaître : phases 2 à 4 de
# la revue de structure. Abaisser un compte dès qu'un écart est corrigé.
TOLERES: dict[tuple[str, str], int] = {
    ("isinstance-sur-pilote", "bases/router.py"): 1,
    ("isinstance-sur-pilote", "espaces/openvpn.py"): 1,
    ("isinstance-sur-pilote", "kubernetes/service.py"): 2,
    ("isinstance-sur-pilote", "projets/service.py"): 4,
    ("isinstance-sur-pilote", "reseau/service.py"): 2,
    ("isinstance-sur-pilote", "web_drive/service.py"): 2,
    ("isinstance-sur-pilote", "web_hebergement/router_hebergements.py"): 1,
    ("isinstance-sur-pilote", "web_hebergement/service.py"): 12,
    ("module-importe-sdk", "espaces/service.py"): 4,
    ("routeur-importe-sql-ou-amont", "admin/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "admin_catalogue/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "admin_jetons/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "audit/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "auth/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "bases/router.py"): 1,
    ("routeur-importe-sql-ou-amont", "catalogue/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "compte/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "facturation/router.py"): 1,
    ("routeur-importe-sql-ou-amont", "ia_agents/router.py"): 1,
    ("routeur-importe-sql-ou-amont", "membres/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "organisations/router.py"): 3,
    ("routeur-importe-sql-ou-amont", "public/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "reseau/router.py"): 3,
    ("routeur-importe-sql-ou-amont", "securite/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "services_manages/router.py"): 1,
    ("routeur-importe-sql-ou-amont", "tableau_de_bord/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "transverses/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "travaux/router.py"): 2,
    ("routeur-importe-sql-ou-amont", "vms/router.py"): 3,
    ("routeur-importe-sql-ou-amont", "web_hebergement/router_hebergements.py"): 1,
    ("test-fournisseur-openstack", "espaces/openvpn.py"): 4,
    ("test-fournisseur-openstack", "espaces/service.py"): 5,
}


def test_architecture() -> None:
    constate = ecarts()
    nouveaux = {k: v for k, v in constate.items() if v > TOLERES.get(k, 0)}
    corriges = {k: v for k, v in TOLERES.items() if constate.get(k, 0) < v}
    assert not nouveaux, f"Écarts nouveaux (règles de docs/GUIDE-MODULE.md) : {nouveaux}"
    assert not corriges, (
        f"Écarts corrigés : abaissez TOLERES à {dict(constate)} pour {list(corriges)}"
    )
