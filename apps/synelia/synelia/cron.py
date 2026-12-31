"""Expressions cron à cinq champs : `minute heure jour mois jour-de-semaine`, en UTC, qui est
aussi l'heure d'Abidjan.

L'expression finit dans `/etc/cron.d`, lue par root : seuls des chiffres et `* , - /` passent,
et les plages sont vérifiées, car `cron` ignore en silence une ligne qu'il ne comprend pas."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from synelia_kernel import erreurs

# Dimanche s'écrit 0 ou 7.
_CHAMPS = (
    ("minute", 0, 59),
    ("heure", 0, 23),
    ("jour du mois", 1, 31),
    ("mois", 1, 12),
    ("jour de la semaine", 0, 7),
)
_ELEMENT = re.compile(r"(\*|(\d{1,2})(?:-(\d{1,2}))?)(?:/(\d{1,2}))?", re.ASCII)


def _valeurs(texte: str, libelle: str, mini: int, maxi: int) -> set[int]:
    res: set[int] = set()
    for element in texte.split(","):
        lu = _ELEMENT.fullmatch(element)
        tout, de, a, pas = lu.groups() if lu else ("", None, None, None)
        debut = int(de) if de else mini
        # `5/10` n'a pas le même sens partout (`cron` de Debian le refuse) : une plage est exigée.
        fin = int(a) if a else debut if de else maxi
        if (
            not tout
            or not mini <= debut <= fin <= maxi
            or pas in {"0", "00"}
            or (pas and de and not a)
        ):
            raise erreurs.validation(
                f"Expression cron invalide : « {texte} » n'est pas un champ {libelle} "
                f"({mini} à {maxi}).",
                champs={"cron.expression": "invalide"},
            )
        res |= set(range(debut, fin + 1, int(pas or 1)))
    return res


def _lire(expression: str) -> list[set[int]]:
    champs = expression.split()
    if len(champs) != 5:
        raise erreurs.validation(
            "Une expression cron compte cinq champs : minute, heure, jour, mois, jour de semaine.",
            champs={"cron.expression": "invalide"},
        )
    return [_valeurs(c, *d) for c, d in zip(champs, _CHAMPS, strict=True)]


def normaliser(expression: str) -> str:
    """L'expression vérifiée, sur une ligne ; `422` sinon."""
    _lire(expression)
    if prochaine(expression, datetime(2024, 1, 1)) is None:  # noqa: DTZ001
        raise erreurs.validation(
            "Cette expression cron ne tombe jamais.", champs={"cron.expression": "invalide"}
        )
    return " ".join(expression.split())


def prochaine(expression: str, depuis: datetime) -> datetime | None:
    """Première échéance strictement après `depuis` ; `None` pour un 30 février."""
    minutes, heures, jours, mois, semaine = _lire(expression)
    semaine = {j % 7 for j in semaine}
    # Règle de `cron` : si les deux champs de jour sont restreints, l'un ou l'autre suffit.
    _, _, champ_jour, _, champ_semaine = expression.split()
    ou = not champ_jour.startswith("*") and not champ_semaine.startswith("*")
    premier = depuis.replace(second=0, microsecond=0) + timedelta(minutes=1)
    # Huit ans : l'écart le plus long entre deux 29 février.
    for n in range(366 * 8):
        j = premier + timedelta(days=n)
        du_mois, de_semaine = j.day in jours, j.isoweekday() % 7 in semaine
        if j.month not in mois or not ((du_mois or de_semaine) if ou else (du_mois and de_semaine)):
            continue
        for h in sorted(heures):
            for mn in sorted(minutes):
                e = j.replace(hour=h, minute=mn)
                if e >= premier:
                    return e
    return None
