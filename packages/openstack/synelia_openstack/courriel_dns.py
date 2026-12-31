"""SPF, DKIM et DMARC d'un domaine expéditeur, relus dans le DNS public."""

from __future__ import annotations

import os
from typing import Any

from dns.exception import DNSException  # noqa: F401 — réexportée

# Résolveur `ip[:port]` ; défaut : celui du système.
ENV_RESOLVEUR = "SYNELIA_ACME_RESOLVEUR"
# Ce que l'enregistrement SPF du client doit inclure, et le nom sous lequel sa clé DKIM se publie.
ENV_SPF = "SYNELIA_COURRIEL_SPF"
ENV_SELECTEUR = "SYNELIA_COURRIEL_DKIM_SELECTEUR"


def spf_attendu() -> str:
    return os.environ.get(ENV_SPF) or "spf.synelia.cloud"


def selecteur_dkim() -> str:
    return os.environ.get(ENV_SELECTEUR) or "synelia"


def txt(nom: str, delai_s: float = 10) -> list[str]:
    """Les TXT publiés sous ce nom ; `[]` s'il n'y en a pas. Une panne du DNS lève
    `DNSException` : elle ne dit pas que l'enregistrement manque."""
    import dns.resolver

    if adresse := os.environ.get(ENV_RESOLVEUR):
        resolveur = dns.resolver.Resolver(configure=False)
        ip, _, port = adresse.partition(":")
        resolveur.nameservers, resolveur.port = [ip], int(port or 53)
    else:
        resolveur = dns.resolver.Resolver()
    try:
        reponses = resolveur.resolve(nom, "TXT", lifetime=delai_s)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    return [b"".join(r.strings).decode(errors="replace") for r in reponses]


def _balises(texte: str) -> dict[str, str]:
    """`v=DMARC1; p=none` → `{"v": "DMARC1", "p": "none"}`."""
    paires = (p.partition("=") for p in texte.split(";") if "=" in p)
    return {cle.strip().lower(): valeur.strip() for cle, _, valeur in paires}


def _spf(domaine: str) -> list[list[str]]:
    """Les enregistrements SPF du nom, chacun découpé en termes."""
    termes = (t.lower().split() for t in txt(domaine, 3))
    return [t for t in termes if t and t[0] == "v=spf1"]


def _etat_spf(domaine: str) -> str:
    trouves = _spf(domaine)
    if not trouves:
        return "absent"
    # Deux enregistrements SPF : les destinataires les ignorent tous les deux (RFC 7208, 4.5).
    if len(trouves) > 1:
        return "invalide"
    a_lire, vus = [trouves[0]], {domaine}
    while a_lire and len(vus) <= 10:  # dix recherches au plus, comme le destinataire
        for terme in a_lire.pop():
            cle, _, cible = terme.lstrip("+").replace("redirect=", "include:").partition(":")
            if cle != "include" or cible in vus:
                continue
            if cible == spf_attendu():
                return "valide"
            vus.add(cible)
            a_lire += _spf(cible)
    return "invalide"


def verifier(domaine: str) -> dict[str, Any]:
    """État des trois enregistrements : `dmarc` porte la politique publiée (`p=none`…) ou `""`."""
    cles = [_balises(t) for t in txt(f"{selecteur_dkim()}._domainkey.{domaine}", 3)]
    # Un sous-domaine sans DMARC suit celui de son domaine (RFC 7489, 6.6.3).
    parents = [domaine.split(".", i)[-1] for i in range(domaine.count("."))]
    dmarc = ""
    for nom in parents:
        politiques = [
            b["p"].lower()
            for b in map(_balises, txt(f"_dmarc.{nom}", 3))
            if b.get("v") == "DMARC1" and b.get("p")
        ]
        if politiques:
            dmarc = f"p={politiques[0]}" if len(politiques) == 1 else ""
            break
    return {
        "spf": _etat_spf(domaine),
        "dkim": "valide" if any(c.get("p") for c in cles) else "absent",  # `p=` vide : révoquée
        "dmarc": dmarc,
    }


def a_publier(domaine: str) -> list[dict[str, str]]:
    return [
        {"type": "TXT", "nom": f"_dmarc.{domaine}", "valeur": "v=DMARC1; p=none"},
        {"type": "TXT", "nom": domaine, "valeur": f"v=spf1 include:{spf_attendu()} ~all"},
    ]
