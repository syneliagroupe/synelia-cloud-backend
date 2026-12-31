from types import SimpleNamespace

import pytest
from synelia_db import rls


class _Connexion:
    def __init__(self, contourne: bool) -> None:
        self.contourne = contourne

    async def execute(self, _requete):
        return SimpleNamespace(scalar_one=lambda: self.contourne)


@pytest.mark.parametrize(
    ("env", "demo", "active", "contourne", "refuse"),
    [
        ("production", False, True, False, False),
        ("production", False, True, True, True),
        ("production", False, False, False, True),
        ("production", True, True, True, False),
        ("local", False, True, True, False),
    ],
)
async def test_role_controle_au_demarrage(monkeypatch, env, demo, active, contourne, refuse):
    r = SimpleNamespace(env=env, graine_demo=demo, rls_active=active)
    monkeypatch.setattr(rls, "reglages", lambda: r)
    if refuse:
        with pytest.raises(RuntimeError, match="synelia_app"):
            await rls.verifier_role(_Connexion(contourne))
    else:
        await rls.verifier_role(_Connexion(contourne))
