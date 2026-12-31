from datetime import datetime

import pytest
from synelia_kernel.erreurs import AppError

from synelia import cron

JEUDI = datetime(2026, 12, 31, 16, 20, 30)


@pytest.mark.parametrize(
    ("expression", "attendu"),
    [
        ("* * * * *", datetime(2026, 12, 31, 16, 21)),
        ("20 16 * * *", datetime(2027, 1, 1, 16, 20)),
        ("*/15 * * * *", datetime(2026, 12, 31, 16, 30)),
        ("0 2 * * 1-5", datetime(2027, 1, 1, 2, 0)),
        ("0 2 * * 7", datetime(2027, 1, 3, 2, 0)),
        ("0 2 * * 0", datetime(2027, 1, 3, 2, 0)),
        ("0 0 29 2 *", datetime(2028, 2, 29)),
        # Les deux champs de jour restreints : l'un ou l'autre, comme `cron`.
        ("0 0 15 * 6", datetime(2027, 1, 2)),
        ("0 8-18/5,23 * * *", datetime(2026, 12, 31, 18, 0)),
    ],
)
def test_prochaine(expression, attendu):
    assert cron.prochaine(cron.normaliser(expression), JEUDI) == attendu


@pytest.mark.parametrize(
    "expression",
    [
        "",
        "@daily",
        "0 2 * *",
        "60 * * * *",
        "0 0 0 * *",
        "5-1 * * * *",
        "*/0 * * * *",
        "5/10 * * * *",
        "0 0 30 2 *",
        "0 2 * * * root rm",
        "0 2 * * lun",
        "0 2 * * *;",
        "²  * * * *",
    ],
)
def test_expression_refusee(expression):
    """Une ligne de `/etc/cron.d` est lue par root : rien d'autre que cinq champs n'y entre."""
    with pytest.raises(AppError) as exc:
        cron.normaliser(expression)
    assert exc.value.statut == 422
