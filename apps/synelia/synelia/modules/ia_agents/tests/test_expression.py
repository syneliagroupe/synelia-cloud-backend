"""Étape « code » : ce qui s'évalue, ce qui est refusé."""

import pytest

from synelia.modules.ia_agents.expression import evaluer

VARIABLES = {"prix": 1200, "noms": ["awa", "koffi"], "client": {"ville": "Abidjan"}}


@pytest.mark.parametrize(
    ("code", "attendu"),
    [
        ("str(variables.get('prix')) + ' F'", "1200 F"),
        ("variables['prix'] * 1.18 // 1", 1416),
        ("variables['prix'] % 7", 3),
        ("[n.upper() for n in variables['noms'] if len(n) > 3]", ["KOFFI"]),
        ("', '.join(sorted(variables['noms'], reverse=True))", "koffi, awa"),
        ("f\"{variables['client']['ville']} : {entree}\"", "Abidjan : bonjour"),
        ("entree.replace('jour', 'soir')", "bonsoir"),
        ("{'ok': entree is not None and 'bon' in entree}", {"ok": True}),
        ("entree[:3] if entree else None", "bon"),
    ],
)
def test_transformations(code, attendu):
    assert evaluer(code, VARIABLES, "bonjour") == attendu


@pytest.mark.parametrize(
    "code",
    [
        "().__class__",
        "().__class__.__base__.__subclasses__()",
        "str.__mro__",
        "variables.get.__self__",
        "'{0.__class__}'.format(entree)",
        "__builtins__",
        "_mult(2, 3)",
        "__import__('os')",
        "open('/etc/passwd')",
        "(lambda: 1)()",
        "[x := 1, x]",
        "'a' * 1000000000",
        "[0] * 1000000000",
        "'%1000000000d' % 1",
        "f'{1:1000000000}'",
        "10 ** 10",
        "('a' * 1)",
        "[1 for a in entree for b in entree for c in entree]",
        "variables.clear()",
        "import os",
        "1 +" + " 1 +" * 1000 + " 1",
    ],
)
def test_refuse(code):
    with pytest.raises((ValueError, SyntaxError, NameError)):
        evaluer(code, dict(VARIABLES), "bonjour")
