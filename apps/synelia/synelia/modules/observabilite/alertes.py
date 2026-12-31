"""Règles d'alerte : lire une règle saisie en clair, l'évaluer toutes les cinq minutes, prévenir.

Une règle porte sur les ressources de son organisation. Active, elle doit pouvoir se déclencher :
une métrique inconnue ou un canal sans fournisseur se refuse à la création, sinon le client se
croit surveillé alors qu'il ne l'est pas."""

from __future__ import annotations

import asyncio
import dataclasses
import ipaddress
import json
import random
import re
import socket
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx
from pydantic import AwareDatetime, BaseModel
from sqlalchemy import delete, select
from synelia_contract import modeles as m
from synelia_contract.rbac import roles_requis
from synelia_db import rls
from synelia_db.modeles import Membership, Organisation, Ressource, Travail, Utilisateur
from synelia_db.session import fabrique
from synelia_kernel import courriel, erreurs
from synelia_kernel.config import reglages
from synelia_kernel.dates import depuis_iso, iso, maintenant
from synelia_kernel.ids import nouvel_id
from synelia_kernel.journal import journal

from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.observabilite import mesures
from synelia.modules.observabilite.mesures import Mesurable
from synelia.travaux import Executeur, executeur

log = journal("alertes")

depot = Depot(
    "regle_alerte", m.RegleAlerte, libelle="Règle d'alerte", champs_recherche=("cible", "metrique")
)
depot_evenement = Depot(
    "evenement_supervision",
    m.EvenementSupervision,
    champ_nom="ressource",
    champ_statut="gravite",
)

DUREE_DEFAUT = timedelta(minutes=5)
BUDGET_S = 240  # une passe finit avant la suivante
BUDGET_ORG_S = 60  # et une organisation ne prend pas le tour des autres
RETENTION_EVENEMENTS = timedelta(days=30)


# ── lecture d'une règle ──────────────────────────────────────────────────────

# mot reconnu -> métrique ; le premier qui correspond l'emporte.
_METRIQUES = (
    (r"5xx|erreurs?\b", "erreurs_5xx"),
    (r"latence|temps de reponse", "latence_p95"),
    (r"connexions?\b", "connexions"),
    (r"requetes?\b|\brps\b", "rps"),
    (r"reseau|trafic|bande passante", "reseau_entrant"),
    (r"\bcpu\b|processeur", "cpu"),
    (r"memoire|\bram\b", "ram"),
    (r"disque|stockage", "disque"),
)
_CAPACITE = {
    "": ("%", 1),
    "%": ("%", 1),
    "mo": ("Go", 1 / 1024),
    "go": ("Go", 1),
    "to": ("Go", 1024),
}
# métrique -> unité saisie -> (unité de comparaison, facteur)
_UNITES: dict[str, dict[str, tuple[str, float]]] = {
    "cpu": {"": ("%", 1), "%": ("%", 1)},
    "ram": _CAPACITE,
    "disque": _CAPACITE,
    "latence_p95": {"": ("ms", 1), "ms": ("ms", 1), "s": ("ms", 1000)},
    "reseau_entrant": {
        "": ("Mo/s", 1),
        "ko/s": ("Mo/s", 1 / 1000),
        "mo/s": ("Mo/s", 1),
        "kb/s": ("Mo/s", 1 / 8000),
        "mb/s": ("Mo/s", 1 / 8),
        "mbit/s": ("Mo/s", 1 / 8),
        "gb/s": ("Mo/s", 125),
        "gbit/s": ("Mo/s", 125),
    },
    "erreurs_5xx": {"": ("/min", 1), "/min": ("/min", 1), "err/min": ("/min", 1), "%": ("%", 1)},
    "connexions": {"": ("", 1), "conn": ("", 1), "connexions": ("", 1)},
    "rps": {"": ("req/s", 1), "req/s": ("req/s", 1), "rps": ("req/s", 1)},
}
_COMPARER = {
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
}
_DUREE = r"(\d{1,4})\s*(min|minutes?|h|heures?)"


@dataclass(frozen=True)
class Condition:
    metrique: str
    operateur: str
    seuil: float
    unite: str
    duree: timedelta = DUREE_DEFAUT
    heures: tuple[int, int] | None = None  # minutes du jour ; `None` : à toute heure
    ouvres: bool = False  # du lundi au vendredi seulement

    def mesure(self, c: Mesurable, valeurs: dict[str, float]) -> float | None:
        """La valeur dans l'unité du seuil ; `None` quand le socle ne l'a pas rendue."""
        x = valeurs.get(self.metrique)
        if x is None:
            return None
        if self.metrique == "erreurs_5xx" and self.unite == "%":
            rps = valeurs.get("rps")
            return None if rps is None else (100 * x / 60 / rps if rps else 0.0)
        return c.convertir(self.metrique, x, self.unite)

    def depassee(self, valeur: float) -> bool:
        return _COMPARER[self.operateur](valeur, self.seuil)

    def dans_plage(self, quand: datetime) -> bool:
        """En UTC, qui est l'heure d'Abidjan."""
        if self.ouvres and quand.weekday() >= 5:
            return False
        if self.heures is None:
            return True
        debut, fin = self.heures
        t = quand.hour * 60 + quand.minute
        return debut <= t < fin if debut < fin else t >= debut or t < fin


def _plat(texte: str) -> str:
    sans_accent = unicodedata.normalize("NFKD", texte.replace("’", "'").replace("œ", "oe"))
    return " ".join("".join(c for c in sans_accent if not unicodedata.combining(c)).lower().split())


def _duree(nombre: str, unite: str) -> timedelta:
    return timedelta(minutes=int(nombre) * (60 if unite.startswith("h") else 1))


def lire(metrique: str, seuil: str, plage: str | None) -> Condition:
    """`422` nommant le champ quand la règle ne se laisse pas comprendre sans deviner."""
    nom = next((v for k, v in _METRIQUES if re.search(k, _plat(metrique))), None)
    if nom is None:
        raise _refus(
            "metrique",
            "Métrique inconnue. Mesures disponibles : CPU, mémoire, disque, réseau, requêtes, "
            "latence, erreurs 5xx, connexions.",
        )
    s = _plat(seuil).replace("≥", ">=").replace("≤", "<=")
    r = re.fullmatch(rf"(>=|<=|>|<)?\s*(\d+(?:[.,]\d+)?)\s*([a-z%/]*)(?:\s+pendant\s+{_DUREE})?", s)
    if r is None or r[3] not in _UNITES[nom]:
        unites = ", ".join(u for u in _UNITES[nom] if u) or "aucune"
        raise _refus(
            "seuil",
            f"Seuil illisible. Écrivez par exemple « > 85 % pendant 10 min » (unités : {unites}).",
        )
    unite, facteur = _UNITES[nom][r[3]]
    duree = _duree(r[4], r[5]) if r[4] else None
    c = Condition(nom, r[1] or ">", float(r[2].replace(",", ".")) * facteur, unite)

    p = _plat(plage or "24/7")
    if re.fullmatch(r"24\s*(h\s*)?/\s*(24|7)(\s*h)?([\s,-]*7\s*(j\s*)?/\s*7(\s*j)?)?", p):
        pass
    elif d := re.fullmatch(_DUREE, p):
        duree = duree or _duree(d[1], d[2])
    elif p == "heures ouvrees":
        c = dataclasses.replace(c, heures=(8 * 60, 18 * 60), ouvres=True)
    elif (h := re.fullmatch(r"(\d{1,2})[:h](\d{2})?\s*-\s*(\d{1,2})[:h](\d{2})?", p)) and all(
        int(x) < 24 for x in (h[1], h[3])
    ):
        debut, fin = int(h[1]) * 60 + int(h[2] or 0), int(h[3]) * 60 + int(h[4] or 0)
        c = dataclasses.replace(c, heures=(debut, fin) if debut != fin else None)
    else:
        raise _refus(
            "plage",
            "Plage illisible. Écrivez une durée (« 15 min »), « 24/7 », « 08:00-20:00 » ou "
            "« Heures ouvrées ».",
        )
    return dataclasses.replace(c, duree=duree or DUREE_DEFAUT)


def _refus(champ: str, message: str) -> erreurs.AppError:
    return erreurs.validation(message, {champ: message})


async def cibles(ctx: Contexte, cible: str) -> list[Ressource]:
    """Une ressource par nom ou identifiant, les VM d'un Espace, ou celles d'une étiquette."""
    lignes = await mesures.lignes(ctx)
    if t := re.fullmatch(r"\s*(?:[ée]tiquette|tag)\s*[: ]\s*(.+?)\s*", cible, re.IGNORECASE):
        return [r for r in lignes if r.type == "vm" and t[1] in (r.donnees.get("tags") or [])]
    cible = cible.strip()
    if trouvees := [r for r in lignes if cible in (r.id, r.nom)]:
        return trouvees
    espaces = await Depot("espace", m.EspaceCloud, champ_nom="code").tous(
        ctx, filtre=lambda e: cible in (e.id, e.code)
    )
    ids = {e.id for e in espaces}
    return [r for r in lignes if r.type == "vm" and r.donnees.get("espaceId") in ids]


async def valider(ctx: Contexte, regle: m.RegleAlerte, url_webhook: str | None) -> None:
    """Une règle active doit pouvoir se déclencher et prévenir quelqu'un."""
    cond = lire(regle.metrique, regle.seuil, regle.plage)
    if not regle.canaux:
        raise _refus("canaux", "Choisissez au moins un canal : courriel ou webhook.")
    if sans_fournisseur := [c for c in regle.canaux if c in ("sms", "whatsapp")]:
        raise erreurs.non_porte(
            f"Canal indisponible : {', '.join(sans_fournisseur)}. Aucun fournisseur n'est "
            "raccordé ; utilisez le courriel ou un webhook."
        )
    if "webhook" in regle.canaux:
        if not url_webhook:
            raise _refus("urlWebhook", "Indiquez l'adresse du webhook.")
        await _adresse(url_webhook)
    lignes = await cibles(ctx, regle.cible)
    if not lignes:
        raise _refus(
            "cible",
            "Cible introuvable. Indiquez le nom d'une ressource, le code d'un Espace ou "
            "« étiquette <nom> ».",
        )
    pilotes: dict[str, Any] = {}
    for r in lignes:
        portee = (await mesures.mesurable(ctx, r, pilotes)).portee
        if cond.metrique in portee and (
            cond.metrique != "erreurs_5xx" or cond.unite != "%" or "rps" in portee
        ):
            return
    raise _refus("metrique", f"Cette mesure n'est pas disponible pour « {regle.cible} ».")


# ── envoi ────────────────────────────────────────────────────────────────────


async def _adresse(url: str) -> tuple[httpx.URL, str]:
    """L'URL et l'adresse publique à joindre. Se connecter à l'adresse vérifiée, et non au nom,
    empêche qu'une seconde résolution mène ailleurs."""
    message = "L'adresse du webhook doit être une URL https publique."
    try:
        u = httpx.URL(url)
        port = u.port or 443
    except httpx.InvalidURL as exc:
        raise _refus("urlWebhook", message) from exc
    if u.scheme != "https" or not u.host or u.userinfo:
        raise _refus("urlWebhook", message)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            u.raw_host.decode(), port, family=socket.AF_INET, type=socket.SOCK_STREAM
        )
    except (OSError, UnicodeError) as exc:
        raise _refus("urlWebhook", "Le nom d'hôte du webhook ne se résout pas.") from exc
    ips = [ipaddress.ip_address(i[4][0]) for i in infos]
    if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
        raise _refus("urlWebhook", message)
    return u, str(ips[0])


async def _appeler_webhook(url: str, charge: dict[str, Any]) -> None:
    u, ip = await _adresse(url)
    async with (
        # Ni redirection ni proxy : l'un comme l'autre contournerait l'adresse vérifiée.
        httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client,
        client.stream(
            "POST",
            u.copy_with(host=ip),
            json=charge,
            headers={"Host": u.netloc.decode()},
            extensions={"sni_hostname": u.raw_host.decode()},
        ) as r,
    ):
        if not r.is_success:
            raise RuntimeError(f"réponse {r.status_code}")


async def _membres(ctx: Contexte, *criteres: Any) -> set[str]:
    q = (
        select(Utilisateur.email)
        .join(Membership, Membership.utilisateur_id == Utilisateur.id)
        .where(
            Membership.org_id == ctx.org_id,
            Membership.statut == "actif",
            Utilisateur.statut == "actif",
            *criteres,
        )
    )
    return set((await ctx.session.execute(q)).scalars().all())


async def secrets_de(
    ctx: Contexte, destinataires: list[str] | None, url_webhook: str | None
) -> dict[str, str]:
    """À qui écrire : rangé chiffré, le contrat ne le rend pas. Un champ absent ne change rien."""
    res = {}
    if destinataires is not None:
        voulus = {d.strip().lower() for d in destinataires}
        connus = {e.lower() for e in await _membres(ctx)}
        if inconnus := voulus - connus:
            raise _refus(
                "destinataires",
                "Seuls les membres actifs de l'organisation reçoivent ses alertes : "
                f"{', '.join(sorted(inconnus))}.",
            )
        res["destinataires"] = json.dumps(sorted(voulus))
    if url_webhook is not None:
        res["url_webhook"] = url_webhook
    return res


async def _destinataires(ctx: Contexte, secrets: dict[str, str]) -> list[str]:
    choisis = set(json.loads(secrets.get("destinataires") or "[]"))
    if not choisis:
        return sorted(
            await _membres(
                ctx,
                Membership.scope_type == "org",
                Membership.role.in_(roles_requis("network.manage")),
            )
        )
    # Relu à chaque envoi : qui a quitté l'organisation ne reçoit plus rien.
    return sorted(e for e in await _membres(ctx) if e.lower() in choisis)


async def envoyer(
    ctx: Contexte, regle: m.RegleAlerte, titre: str, phrase: str, charge: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """Rend les canaux réellement servis, et pourquoi les autres ne l'ont pas été."""
    titre = " ".join(titre.split())  # un saut de ligne est interdit dans un sujet
    if reglages().simuler_socles:  # la démo n'écrit à personne
        return [c for c in regle.canaux if c in ("email", "webhook")], []
    secrets = await depot.secrets(ctx, regle.id)
    envoyes, echecs = [], []
    if "email" in regle.canaux:
        try:
            if not courriel.configure():
                raise RuntimeError("l'envoi de courriels n'est pas configuré")
            adresses = await _destinataires(ctx, secrets)
            if not adresses:
                raise RuntimeError("aucun destinataire actif")
            partis = await asyncio.gather(
                *(
                    courriel.envoyer(
                        a,
                        titre,
                        titre,
                        [phrase, f"Règle : {regle.metrique} {regle.seuil} sur {regle.cible}."],
                        bouton_texte="Ouvrir la supervision",
                        bouton_url=f"{reglages().url_frontend}/app/observabilite",
                    )
                    for a in adresses
                ),
                return_exceptions=True,
            )
            if erreurs_ := [e for e in partis if isinstance(e, Exception)]:
                log.warning("alertes.courriel_echoue", regle=regle.id, erreur=str(erreurs_[0]))
            if len(erreurs_) == len(partis):
                raise RuntimeError("le serveur de courriels a refusé l'envoi")
            envoyes.append("email")
        except Exception as exc:  # noqa: BLE001 — un canal en panne ne prive pas de l'autre
            echecs.append(f"email : {exc}")
    if "webhook" in regle.canaux:
        try:
            await _appeler_webhook(
                secrets.get("url_webhook") or "",
                {
                    **charge,
                    "date": iso(maintenant()),
                    "regle": regle.model_dump(
                        mode="json", include={"id", "cible", "metrique", "seuil"}
                    ),
                    "message": phrase,
                },
            )
            envoyes.append("webhook")
        except (httpx.HTTPError, erreurs.AppError, RuntimeError) as exc:
            motif = "injoignable" if isinstance(exc, httpx.HTTPError) else str(exc)
            echecs.append(f"webhook : {motif}")
    if echecs:
        log.warning("alertes.envoi_incomplet", regle=regle.id, echecs=echecs)
    return envoyes, echecs


async def tester(ctx: Contexte, regle: m.RegleAlerte) -> list[str]:
    envoyes, echecs = await envoyer(
        ctx,
        regle,
        f"Test de l'alerte « {regle.metrique} »",
        "Ceci est un essai demandé depuis la console : aucun seuil n'est dépassé.",
        {"evenement": "test"},
    )
    if not envoyes:
        raise erreurs.amont_indisponible(
            "notifications", f"Rien n'a été envoyé. {' ; '.join(echecs) or 'Aucun canal servi.'}"
        )
    return envoyes


# ── évaluation ───────────────────────────────────────────────────────────────


class EtatAlerte(BaseModel):
    """Un dépassement en cours, par règle et par ressource ; la ligne disparaît au retour."""

    id: str
    depuis: AwareDatetime
    signalee: bool = False  # l'événement est écrit
    notifiee: bool = False  # au moins un canal a été servi


depot_etat = Depot("alerte_etat", EtatAlerte)


async def _evenement(ctx: Contexte, c: Mesurable, gravite: Any, message: str) -> None:
    await depot_evenement.creer(
        ctx,
        m.EvenementSupervision(
            id=nouvel_id(), ts=maintenant(), gravite=gravite, ressource=c.nom, message=message
        ),
        parent_id=c.id,
    )


def _nombre(x: float, unite: str) -> str:
    return f"{round(x, 1):g} {unite}".strip().replace(".", ",")


async def _juger(  # noqa: PLR0913
    ctx: Contexte,
    regle: m.RegleAlerte,
    cond: Condition,
    c: Mesurable,
    valeurs: dict[str, float],
    quand: datetime,
) -> None:
    valeur = cond.mesure(c, valeurs)
    if valeur is None:  # pas de mesure : ni panne ni retour à la normale
        return
    id_ = str(uuid5(NAMESPACE_URL, f"synelia:alerte:{regle.id}:{c.id}"))
    etat = await depot_etat.trouver(ctx, id_)
    lue = f"{regle.metrique} : {_nombre(valeur, cond.unite)} sur {c.nom}"
    charge = {
        "ressource": {"id": c.id, "nom": c.nom, "type": c.type},
        "valeur": round(valeur, 2),
        "unite": cond.unite,
    }
    if not cond.depassee(valeur):
        if etat is None:
            return
        await depot_etat.supprimer(ctx, id_)
        if etat.signalee:
            await _evenement(ctx, c, "info", f"Retour à la normale. {lue}.")
        # Écrit avant l'envoi : un arrêt entre les deux perd un message, il n'en double aucun.
        await ctx.session.commit()
        if etat.notifiee:
            await envoyer(
                ctx,
                regle,
                f"Retour à la normale : {c.nom}",
                f"{lue}.",
                {"evenement": "alerte.resolue", **charge},
            )
        return
    if etat is None:
        etat = EtatAlerte(id=id_, depuis=quand)
        await depot_etat.creer(ctx, etat, parent_id=regle.id)
        await ctx.session.commit()
    if etat.notifiee or quand - etat.depuis < cond.duree or not cond.dans_plage(quand):
        return
    phrase = f"{lue} (seuil {regle.seuil}, dépassé depuis {etat.depuis:%d/%m/%Y à %H:%M} UTC)."
    if not etat.signalee:
        await _evenement(ctx, c, "majeure", phrase)
    # Même ordre ici ; si aucun canal ne répond, la passe suivante réessaie.
    await depot_etat.remplacer(
        ctx, id_, etat.model_copy(update={"signalee": True, "notifiee": True})
    )
    await ctx.session.commit()
    envoyes, _ = await envoyer(
        ctx, regle, f"Alerte : {c.nom}", phrase, {"evenement": "alerte.declenchee", **charge}
    )
    if not envoyes:
        await depot_etat.modifier(ctx, id_, {"notifiee": False})
        await ctx.session.commit()


async def evaluer(ctx: Contexte, quand: datetime) -> None:
    """Une passe sur l'organisation de `ctx` : relever, conserver, juger."""
    fin = time.monotonic() + BUDGET_ORG_S
    historique = mesures.victoria().ecrit()
    a_juger = []
    for regle in await depot.tous(ctx, filtre=lambda r: r.actif):
        try:
            cond = lire(regle.metrique, regle.seuil, regle.plage)
        except erreurs.AppError:  # écrite avant que les règles ne soient vérifiées
            log.warning("alertes.regle_illisible", regle=regle.id)
            continue
        a_juger.append((regle, cond, await cibles(ctx, regle.cible)))
    lignes = (
        await mesures.lignes(ctx)
        if historique
        else list({r.id: r for _, _, rs in a_juger for r in rs}.values())
    )
    connus = {c.id: c for c in await mesures.mesurables(ctx, lignes) if c.portee}
    await ctx.session.commit()  # pas de transaction ouverte pendant que les socles répondent
    releves = await mesures.relever_tous(list(connus.values()))
    if historique:
        # Proxmox garde déjà le sien, et les conteneurs du cluster sont lus dans VictoriaMetrics.
        neufs = {
            i: v
            for i, v in releves.items()
            if not connus[i].promql
            and connus[i].pilote.est_reel
            and connus[i].pilote.type != "proxmox"
        }
        try:
            await mesures.conserver(ctx.org_id, neufs)
        except httpx.HTTPError as exc:
            log.warning("alertes.historique_non_ecrit", erreur=str(exc))
    for regle, cond, rs in a_juger:
        for r in rs:
            if time.monotonic() > fin:
                log.warning("alertes.passe_ecourtee", org=ctx.org_id)
                return
            if r.id in connus:
                await _juger(ctx, regle, cond, connus[r.id], releves[r.id], quand)


@executeur("supervision.alertes")
class ExecuteurAlertes(Executeur):
    """Toutes les cinq minutes, chaque organisation à son tour. Ne signale pas d'échec quand l'une
    d'elles échoue : la passe suivante est plus utile qu'une reprise de celle-ci."""

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        from synelia.modules.organisations.service import contexte_pour

        quand = depuis_iso(travail.contexte["echeance"])
        fin = time.monotonic() + BUDGET_S
        async with rls.sans_org(ctx.session):
            q = select(Organisation.id).where(Organisation.statut == "active")
            orgs = list((await ctx.session.execute(q)).scalars().all())
            await ctx.session.execute(
                delete(Ressource).where(
                    Ressource.type == depot_evenement.type,
                    Ressource.cree_le < quand - RETENTION_EVENEMENTS,
                )
            )
            await ctx.session.commit()
        random.shuffle(orgs)  # si le temps manque, ce ne sont pas toujours les mêmes
        for org_id in orgs:
            if time.monotonic() > fin:
                log.warning("alertes.passe_ecourtee", restantes=len(orgs) - orgs.index(org_id))
                return
            # Une session par organisation : la RLS s'applique, et un échec ne touche qu'elle.
            jeton = rls.org_id_transaction.set(org_id)
            try:
                async with fabrique()() as session:
                    vue = dataclasses.replace(contexte_pour(ctx, org_id), session=session)
                    await evaluer(vue, quand)
                    await session.commit()
            except Exception:  # noqa: BLE001
                log.error("alertes.organisation_echouee", org=org_id, exc_info=True)
            finally:
                rls.org_id_transaction.reset(jeton)
