"""Règles relais SMTP (Web Cloud) : relais par org, clés, webhooks, exécuteur."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence

from sqlalchemy import func, select
from synelia_contract import modeles as m
from synelia_db.modeles import Ressource, Travail
from synelia_db.rls import sans_org
from synelia_kernel import erreurs
from synelia_kernel.ids import jeton_opaque
from synelia_openstack import courriel_dns, relais_smtp

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.travaux import Executeur, executeur

depot = Depot(
    "smtp_relais",
    m.RelaisSmtp,
    libelle="Relais SMTP",
    champ_nom="identifiant",
    champ_statut="actif",
)
depot_cle = Depot(
    "smtp_cle",
    m.CleSmtp,
    libelle="Clé SMTP",
    champ_nom="nom",
    champ_statut="statut",
    champs_recherche=("nom", "identifiant"),
)
depot_message = Depot(
    "smtp_message",
    m.MessageSmtp,
    libelle="Message SMTP",
    champ_nom="id",
    champ_statut="statut",
    champs_recherche=("de", "vers", "sujet"),
)
depot_webhook = Depot(
    "smtp_webhook", m.WebhookSmtp, libelle="Webhook SMTP", champ_nom="url", champ_statut="actif"
)

HOTE = "smtp.synelia.cloud"
PORTS = [587]

# Les écrans relisent le relais souvent : le DNS n'est réinterrogé qu'après ce délai.
RELECTURE_DNS_S = 60
_relus: dict[tuple[str, ...], tuple[float, m.Authentification1]] = {}
_DMARC = ("", "p=none", "p=quarantine", "p=reject")  # du plus faible au plus strict


async def exiger_domaines(ctx: Contexte, domaines: Sequence[str] | None) -> list[str] | None:
    """Les domaines au nom desquels l'organisation enverra, en minuscules. Un nom géré ici pour
    une autre organisation, ou l'un de ses sous-domaines, est refusé."""
    from synelia.modules.web_domaines.service import exiger_nom_valide

    if domaines is None:
        return None
    noms = [exiger_nom_valide(d.strip()) for d in domaines]
    parents = {
        n.split(".", i)[-1] for n in noms for i in range(n.count("."))
    }  # a.b.ci : a.b.ci, b.ci
    async with sans_org(ctx.session):
        q = select(Ressource.id).where(
            Ressource.type == "web_domaine",
            func.lower(Ressource.nom).in_(parents),
            Ressource.org_id != ctx.org_id,
            Ressource.supprime_le.is_(None),
        )
        ailleurs = (await ctx.session.execute(q.limit(1))).first()
    if ailleurs is not None:
        message = "Un de ces domaines n'appartient pas à votre organisation."
        raise erreurs.validation(message, {"domainesAutorises": message})
    return noms


def amont() -> relais_smtp.RelaisSmtpSimule:
    return relais_smtp.choisir_relais_smtp()


async def authentification(relais: m.RelaisSmtp) -> m.Authentification1:
    """SPF, DKIM et DMARC tels que le DNS les publie, pour l'ensemble des domaines expéditeurs :
    un état n'est bon que s'il l'est pour chacun. Une panne du DNS laisse le dernier état connu."""
    if not relais.domainesAutorises:
        return m.Authentification1(spf="absent", dkim="absent", dmarc="")
    cle = tuple(sorted(relais.domainesAutorises))
    lu_le, etat = _relus.get(cle, (0.0, None))
    if etat is None or time.monotonic() - lu_le > RELECTURE_DNS_S:
        try:
            etats = await asyncio.gather(
                *(asyncio.to_thread(amont().verifier_domaine, d) for d in cle)
            )
        except courriel_dns.DNSException:
            etat = etat or relais.authentification
        else:
            etat = m.Authentification1(
                spf=max((e["spf"] for e in etats), key=("valide", "invalide", "absent").index),
                dkim=max((e["dkim"] for e in etats), key=("valide", "absent").index),
                dmarc=min(
                    (e["dmarc"] for e in etats),
                    key=lambda p: _DMARC.index(p) if p in _DMARC else 0,
                ),
                selecteurDkim=courriel_dns.selecteur_dkim(),
            )
        _relus.pop(cle, None)
        _relus[cle] = (time.monotonic(), etat)
        if len(_relus) > 1000:
            _relus.pop(next(iter(_relus)))
    return etat


@executeur("smtp.activate")
class ExecuteurSmtpActivate(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        # L'identifiant et le secret posés ici sont la vraie backing du relais : le process
        # `synelia relais-smtp` (apps/synelia/synelia/relais_smtp.py) lit ces mêmes lignes
        # `smtp_relais` (identifiant + secret chiffré `mot_de_passe`) pour authentifier les
        # connexions SMTP réelles et appliquer le quota — aucune valeur simulée en aval.
        relais = await depot.obtenir(ctx, travail.cible_id or "")
        identifiant = f"smtp@{travail.org_id or ctx.org_id_ou_none or 'org'}"
        await depot.modifier(
            ctx,
            relais.id,
            {
                "actif": True,
                "hote": HOTE,
                "ports": PORTS,
                "identifiant": identifiant,
                "authentification": (await authentification(relais)).model_dump(mode="json"),
                "quota": {**relais.quota.model_dump(), "utiliseJour": 0},
            },
        )
        await depot.definir_secrets(ctx, relais.id, {"mot_de_passe": jeton_opaque(18)})


ETAPES_ACTIVATION = [
    {"nom": "Provisionner le relais d'envoi", "dureeS": 30},
    {"nom": "Relire SPF, DKIM et DMARC dans le DNS", "dureeS": 15},
    {"nom": "Lever le mode d'essai", "dureeS": 5},
]
