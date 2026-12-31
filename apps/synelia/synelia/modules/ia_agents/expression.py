"""Étape « code » d'un flux : une expression de transformation de données, écrite avec la
syntaxe de Python mais limitée à une liste fermée de constructions.

Tout ce qui n'est pas listé est refusé : ni attribut lu, ni import, ni fonction définie. Les
seules méthodes appelables sont celles de `_METHODES`, et les opérations qui fabriquent de gros
objets à partir de petits (`"a" * 10**9`) n'acceptent que des nombres."""

from __future__ import annotations

import ast
from typing import Any

LONGUEUR_MAX = 2000
_TAILLE_MAX = 1_000_000

_FONCTIONS: dict[str, Any] = {
    f.__name__: f
    for f in (str, int, float, bool, len, abs, round, min, max, sum, sorted, list, dict)
}
_METHODES = {
    *("upper", "lower", "title", "capitalize", "strip", "lstrip", "rstrip", "split", "splitlines"),
    *("join", "replace", "startswith", "endswith", "find", "count", "isdigit", "isalpha"),
    *("get", "keys", "values", "items", "index"),
}
_NOEUDS = (
    *(ast.Expression, ast.Constant, ast.Name, ast.Load, ast.Store, ast.Call, ast.keyword),
    *(ast.Attribute, ast.Subscript, ast.Slice, ast.List, ast.Tuple, ast.Dict, ast.Set),
    *(ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub, ast.UAdd, ast.IfExp),
    *(ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod),
    *(ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE),
    *(ast.In, ast.NotIn, ast.Is, ast.IsNot),
    *(ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.comprehension),
    *(ast.JoinedStr, ast.FormattedValue),
)


def _nombres(a: Any, b: Any) -> None:
    if not isinstance(a, int | float) or not isinstance(b, int | float):
        raise ValueError("« * » et « % » n'acceptent que des nombres")


def _mult(a: Any, b: Any) -> Any:
    _nombres(a, b)
    return a * b


def _modulo(a: Any, b: Any) -> Any:
    _nombres(a, b)
    return a % b


def _remplacer(texte: Any, ancien: str, nouveau: str) -> str:
    if (len(texte) + 1) * (len(nouveau) + 1) > _TAILLE_MAX:
        raise ValueError("texte trop long pour « replace »")
    return str(texte).replace(ancien, nouveau)


_GARDES = {"_mult": _mult, "_modulo": _modulo, "_remplacer": _remplacer}


class _Reecrire(ast.NodeTransformer):
    """Passe les opérations à garder par leur version bornée."""

    def visit_BinOp(self, n: ast.BinOp) -> ast.AST:
        self.generic_visit(n)
        nom = {ast.Mult: "_mult", ast.Mod: "_modulo"}.get(type(n.op))
        return self._appel(nom, [n.left, n.right]) if nom else n

    def visit_Call(self, n: ast.Call) -> ast.AST:
        self.generic_visit(n)
        if isinstance(n.func, ast.Attribute) and n.func.attr == "replace":
            return self._appel("_remplacer", [n.func.value, *n.args])
        return n

    @staticmethod
    def _appel(nom: str, args: list[ast.expr]) -> ast.Call:
        return ast.Call(ast.Name(nom, ast.Load()), args, [])


def _verifier(arbre: ast.Expression) -> None:
    appelees = {id(n.func) for n in ast.walk(arbre) if isinstance(n, ast.Call)}
    boucles = 0
    for n in ast.walk(arbre):
        if not isinstance(n, _NOEUDS):
            raise ValueError(f"construction non autorisée ({type(n).__name__})")
        if isinstance(n, ast.Name) and n.id.startswith("_"):
            raise ValueError(f"nom non autorisé ({n.id})")
        if isinstance(n, ast.Attribute) and (id(n) not in appelees or n.attr not in _METHODES):
            raise ValueError(f"attribut non autorisé ({n.attr})")
        if isinstance(n, ast.FormattedValue) and n.format_spec is not None:
            raise ValueError("format non autorisé dans une chaîne")
        boucles += isinstance(n, ast.comprehension)
    if boucles > 2:
        raise ValueError("deux parcours au plus")


def evaluer(code: str, variables: dict[str, Any], entree: Any) -> Any:
    """Le résultat de l'expression ; `ValueError` ou l'erreur d'exécution sinon."""
    if len(code) > LONGUEUR_MAX:
        raise ValueError(f"{LONGUEUR_MAX} caractères au plus")
    arbre = ast.parse(code.strip(), mode="eval")
    _verifier(arbre)
    arbre = ast.fix_missing_locations(_Reecrire().visit(arbre))
    espace = {"__builtins__": {}, **_FONCTIONS, **_GARDES, "variables": variables, "entree": entree}
    return eval(compile(arbre, "<etape-code>", "eval"), espace)  # noqa: S307 — arbre vérifié
