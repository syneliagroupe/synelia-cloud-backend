"""Moteur des travaux de provisioning.

Un travail = une exécution de workflow ; une tâche = une étape du catalogue ; échec = la
tâche fautive nommée ; `relance` reprend **à l'étape échouée** ; `annulation` interrompt.

Un seul exécutant possède un travail `running` : lui seul écrit ses étapes et défait ce qu'il a
créé. L'annulation d'un travail en vol est donc une **demande** (`erreur` posée sur une ligne
encore `running`, colonne que l'exécutant n'écrit qu'à la fin) qu'il relève entre deux étapes.
Une compensation qui échoue laisse le travail `failed` avec `compensation_due` dans son
`contexte` : relance et annulation la rejouent avant toute autre chose.

Un exécutant qui meurt au milieu d'une étape n'a pas enregistré les serveurs qu'elle a créés. Ils
portent la marque `<travail>/<étape>` (`synelia_kernel.marque`) : ils sont retrouvés par elle et
supprimés avant que l'étape soit rejouée, ou d'office par le worker (`etape_interrompue` dans le
`contexte`).

Deux moteurs derrière la même façade :
- `MoteurLocal` (par défaut, Vercel/dev) : exécute les étapes dans le processus, en ligne
  avant de répondre `202` quand `travaux_en_ligne` est vrai (fonctions serverless), sinon
  en tâche de fond.
- `MoteurTemporal` (SYNELIA_TEMPORAL_ADRESSE) : ouvre l'exécution Temporal ; la projection
  `travaux` est mise à jour par les activités. Import paresseux (extra `temporal`).

Un module enregistre son exécuteur par type :

    @executeur("vm.create")
    class ExecuteurVmCreate(Executeur):
        async def etape(self, ctx, travail, index, nom): ...
        async def compenser(self, ctx, travail, index_echoue): ...
"""

from __future__ import annotations

import asyncio
import copy
import os
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from synelia_contract import workflows
from synelia_db import rls
from synelia_db.modeles import Ressource, Travail
from synelia_db.session import fabrique
from synelia_kernel import erreurs
from synelia_kernel.config import reglages
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id
from synelia_kernel.journal import journal
from synelia_kernel.marque import marquer

from synelia import otel
from synelia.deps.contexte import Contexte

log = journal("travaux")


async def _pousser(
    ctx: Contexte, travail: Travail, titre: str, lien: str = "/app/taches", **destinataires: Any
) -> None:
    """Push vers les appareils : le demandeur d'un travail échoué, les approbateurs d'un flux."""
    from synelia import push

    corps = (travail.erreur or {}).get("message") or travail.label
    donnees = {"travailId": travail.id, "type": travail.type, "lien": lien}
    await push.notifier(ctx.session, titre, corps, donnees, **destinataires)


def _enregistrer_metriques(travail: Travail) -> None:
    """Émission temps réel (OTel) en plus de la ligne `travaux` en base — no-op tant que
    `SYNELIA_OTEL_ENDPOINT` n'est pas configuré (cf. `synelia.otel`)."""
    otel.compteur_travaux.add(1, {"type": travail.type, "statut": travail.statut})
    if travail.duree_s is not None:
        otel.histogramme_duree_travaux.record(travail.duree_s, {"type": travail.type})


_EXECUTEURS: dict[str, type[Executeur]] = {}

# Sans progrès depuis ce délai, on considère que plus personne n'exécute un travail `running`
# (processus API tué, fonction serverless coupée) : l'annulation agit alors sans l'attendre.
DELAI_SANS_PROGRES = timedelta(minutes=30)


class PauseHumaine(Exception):
    """Une étape lève ceci pour mettre le travail en pause — pas un échec, une attente réelle
    d'une décision humaine (validation d'un flux d'orchestration, par exemple). `_executer` la
    traite à part : le travail reste `running`, la tâche courante ne passe ni `ok` ni `failed`,
    et rien n'avance tant que `reprendre_apres_pause` n'est pas appelé."""

    def __init__(self, message: str, donnees: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.donnees = donnees or {}


class EchecNonConsigne(Exception):
    """Une étape a échoué et sa session de base avec elle : l'échec reste à écrire ailleurs.
    Porte le `contexte` du travail en mémoire — les identifiants amont que l'annulation de la
    transaction efface, et sans lesquels rien ne pourrait être défait."""

    def __init__(self, message: str, contexte: dict[str, Any]) -> None:
        super().__init__(message)
        self.message = message
        self.contexte = contexte


class Executeur:
    """Par défaut : simulation — chaque étape réussit après `simulation_duree_etape_ms`."""

    compensable: bool = False
    # Une étape crée des serveurs dont elle n'enregistre l'identifiant qu'à sa fin. Une étape qui
    # valide elle-même cet identifiant en route ne doit pas le poser : on supprimerait un serveur
    # connu (`projets.hote_pve.assurer_hote` nettoie derrière lui).
    cree_serveurs: bool = False
    # Rejouer une étape interrompue ne double ni n'abîme rien : le worker la reprend seul au boot.
    reprise_sure: bool = False

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        ms = reglages().simulation_duree_etape_ms
        if ms:
            await asyncio.sleep(ms / 1000)
        return None

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        """Appelé une fois toutes les étapes réussies (ex. : passer la ressource à `running`)."""
        return None


def executeur(type_travail: str) -> Callable[[type[Executeur]], type[Executeur]]:
    def _enregistrer(cls: type[Executeur]) -> type[Executeur]:
        _EXECUTEURS[type_travail] = cls
        return cls

    return _enregistrer


def executeur_pour(type_travail: str) -> Executeur:
    return _EXECUTEURS.get(type_travail, Executeur)()


ETAPES_GENERIQUES = [
    {"nom": "Valider la demande", "dureeS": 3},
    {"nom": "Appliquer l'opération", "dureeS": 20},
    {"nom": "Vérifier et journaliser", "dureeS": 5},
]


def _taches(etapes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "ordre": i + 1,
            "nom": e["nom"],
            "statut": "pending",
            "dureeS": int(e.get("dureeS", 0)),
            "message": e.get("message"),
        }
        for i, e in enumerate(etapes)
    ]


def annulation_demandee(t: Travail) -> bool:
    """`motif` (même nul) n'existe que dans une demande d'annulation : l'`erreur` d'un essai
    précédent, restée sur un travail remis en file, n'en est pas une."""
    return t.statut == "running" and "motif" in (t.erreur or {})


def point_de_reprise(travail: Travail) -> int:
    """Première étape non réussie : 0 pour un travail neuf, l'étape remise `pending` par une
    relance, celle restée `running` après une pause. Toutes réussies : il ne reste que
    `terminer()` à rejouer, surtout pas les étapes."""
    taches = travail.taches or []
    return next((i for i, t in enumerate(taches) if t["statut"] != "ok"), len(taches))


def vers_contrat(t: Travail) -> dict[str, Any]:
    if annulation_demandee(t):
        taches = [
            {**x, "message": t.erreur["message"]} if x["statut"] == "running" else x
            for x in t.taches or []
        ]
    else:
        taches = t.taches or []
    return {
        "id": t.id,
        "orgId": t.org_id or "",
        "type": t.type,
        "label": t.label,
        **({"cibleId": t.cible_id} if t.cible_id else {}),
        "statut": t.statut,
        "taches": [{k: v for k, v in tache.items() if v is not None} for tache in taches],
        # Un travail interrompu par l'arrêt du worker n'a pas de requête à citer : le sien fait foi.
        "erreur": {"correlationId": t.id, **t.erreur}
        if t.erreur and not annulation_demandee(t)
        else None,
        "startedAt": t.started_at,
        "dureeS": t.duree_s,
    }


def _en_ligne() -> bool:
    if os.environ.get("SYNELIA_TRAVAUX_EN_LIGNE"):
        return os.environ["SYNELIA_TRAVAUX_EN_LIGNE"].lower() in {"1", "true", "oui"}
    return bool(os.environ.get("VERCEL")) or reglages().env == "test"


def _mode_worker() -> bool:
    """Vrai quand ce processus API délègue l'exécution des travaux à `synelia worker`
    (`travaux/local.py`) plutôt que de les exécuter lui-même (`create_task`) — dev01 seulement,
    voir `docker-compose.dev01.yml`. Lu à l'appel (pas mis en cache) pour que les tests puissent
    le basculer par `monkeypatch.setenv`, comme `_en_ligne()`."""
    return os.environ.get("SYNELIA_TRAVAUX_WORKER", "").lower() in {"1", "true", "oui"}


# Au-delà, le travail est tenu pour mort : il ne retient plus sa ressource.
DELAI_FIGE = timedelta(hours=6)


async def travail_en_cours(ctx: Contexte, *ids: str) -> Travail | None:
    """Le travail en file ou en cours qui agit sur l'une de ces ressources : sa cible, ou la
    machine qu'un travail de volume attache ou détache."""
    q = select(Travail).where(
        Travail.statut.in_(("queued", "running")), Travail.modifie_le > maintenant() - DELAI_FIGE
    )
    for t in (await ctx.session.execute(q)).scalars():
        if not _ressources(t).isdisjoint(ids):
            return t
    return None


def _ressources(t: Travail) -> set[str]:
    ids = {t.cible_id}
    if t.cible_type == "volume":
        ids |= {(t.contexte or {}).get("vm_id"), (t.entree or {}).get("attacherA")}
    return {i for i in ids if i}


async def _exiger_ressource_libre(ctx: Contexte, travail: Travail) -> None:
    """Une opération à la fois sur une machine, un volume ou un Espace : supprimer une machine
    qui se crée, ou l'arrêter pendant qu'on la redimensionne, laisse le socle et la fiche en
    désaccord. Un Espace porte plusieurs lots de machines à la fois : seules sa création et sa
    suppression sont exclusives. Le verrou, tenu jusqu'au commit, fait passer deux demandes
    simultanées l'une après l'autre."""
    exclusif = travail.cible_type in ("vm", "volume") or travail.type.startswith("espace.")
    if not exclusif:
        return
    ids = sorted(_ressources(travail))
    await ctx.session.execute(select(Ressource.id).where(Ressource.id.in_(ids)).with_for_update())
    if (autre := await travail_en_cours(ctx, *ids)) is not None:
        raise erreurs.conflit(
            f"Une opération est déjà en cours : « {autre.label} ». Attendez sa fin ou annulez-la.",
            "operation_en_cours",
        )


async def demarrer_travail(
    ctx: Contexte,
    type_travail: str,
    cible: str,
    *,
    cible_type: str | None = None,
    cible_id: str | None = None,
    entree: dict[str, Any] | None = None,
    etapes: list[dict[str, Any]] | None = None,
    contexte: dict[str, Any] | None = None,
    org_id: str | None = None,
    plateforme: bool = False,
) -> dict[str, Any]:
    """Ouvre le travail, l'exécute (en ligne ou en fond) et renvoie le `TravailProvisioning` du
    contrat. `plateforme` : il n'appartient à aucune organisation, pas même à celle où
    l'administrateur est connecté, dont les membres le verraient."""
    defs = etapes or workflows.etapes(type_travail) or ETAPES_GENERIQUES
    travail = Travail(
        id=nouvel_id(),
        org_id=None if plateforme else org_id or ctx.org_id_ou_none,
        type=type_travail,
        label=workflows.libelle(type_travail, cible),
        statut="queued",
        taches=_taches(defs),
        started_at=maintenant(),
        cible_type=cible_type,
        cible_id=cible_id,
        entree=entree or {},
        contexte=contexte or {},
        demande_par=ctx.utilisateur_id,
        correlation_id=ctx.correlation_id,
    )
    await _exiger_ressource_libre(ctx, travail)
    ctx.session.add(travail)
    await ctx.session.flush()

    if _en_ligne():
        await _executer_en_ligne(ctx, travail)
    elif reglages().temporal_adresse:
        from synelia.travaux import temporal  # import paresseux

        await temporal.lancer(travail)
        return vers_contrat(travail)
    elif _mode_worker():
        # `synelia worker` (travaux/local.py) rejoue ce travail hors requête HTTP : il a besoin
        # du même acteur que `create_task` aujourd'hui pour que les lignes d'audit écrites par
        # les exécuteurs portent l'e-mail de l'utilisateur, pas un principal générique
        # « worker ». Aucun secret dans ce qui est sérialisé (pas de jeton, pas de mot de
        # passe). `vers_contrat` n'expose pas `contexte` — le principal reste interne.
        p = ctx.principal
        if p is not None:
            travail.contexte = {
                **travail.contexte,
                "principal": {
                    "utilisateur_id": p.utilisateur_id,
                    "email": p.email,
                    "nom": p.nom,
                    "org_id": p.org_id,
                    "role": p.role,
                    "equipe": p.equipe,
                    "role_equipe": p.role_equipe,
                },
            }
        travail.statut = "queued"
        await ctx.session.commit()
    else:
        await ctx.session.commit()
        asyncio.get_running_loop().create_task(_executer_detache(travail.id, ctx))
    return vers_contrat(travail)


def _contexte_sur(ctx: Contexte, session: AsyncSession) -> Contexte:
    return Contexte(
        request=ctx.request,
        session=session,
        reglages=ctx.reglages,
        correlation_id=ctx.correlation_id,
        principal=ctx.principal,
    )


async def _executer_detache(travail_id: str, ctx_origine: Contexte) -> None:
    await executer_hors_requete(travail_id, lambda session, _t: _contexte_sur(ctx_origine, session))


async def executer_hors_requete(
    travail_id: str, contexte_de: Callable[[AsyncSession, Travail], Contexte]
) -> str:
    """Exécute un travail dans sa propre session (tâche de fond, worker Local, Temporal) depuis
    `point_de_reprise`, et rend son statut. Une erreur qui échappe au traitement des étapes
    (base injoignable, bug) est consignée sur le travail au lieu de le laisser `running`."""
    try:
        async with fabrique()() as session:
            travail = await session.get(Travail, travail_id)
            if travail is None:
                return "introuvable"
            # La lecture ci-dessus a déjà ouvert la transaction, avant qu'on connaisse
            # l'organisation : il faut poser la RLS sur elle ET pour les suivantes (`rls.poser`).
            rls.org_id_transaction.set(travail.org_id or "")
            await rls.poser(session, travail.org_id)
            await _executer(contexte_de(session, travail), travail)
            await session.commit()
            return travail.statut
    except Exception as exc:  # noqa: BLE001
        log.error("travail.erreur_inattendue", travail=travail_id, exc_info=True)
        return await _consigner_erreur_inattendue(travail_id, contexte_de, exc)


async def _executer_en_ligne(ctx: Contexte, travail: Travail) -> None:
    travail_id = travail.id  # illisible une fois la session annulée
    try:
        await _executer(ctx, travail)
    except Exception as exc:  # noqa: BLE001
        log.error("travail.erreur_inattendue", travail=travail_id, exc_info=True)
        await ctx.session.rollback()
        await _consigner_erreur_inattendue(
            travail_id, lambda session, _t: _contexte_sur(ctx, session), exc, insister=False
        )
        await ctx.session.refresh(travail)


async def _consigner_erreur_inattendue(
    travail_id: str,
    contexte_de: Callable[[AsyncSession, Travail], Contexte],
    exc: Exception,
    *,
    insister: bool = True,
) -> str:
    """Marque le travail `failed` puis défait ce qu'il a créé, dans une session neuve : celle de
    l'exécution est inutilisable. La cause étant souvent la base elle-même, on insiste jusqu'à
    pouvoir écrire."""
    connu = exc.contexte if isinstance(exc, EchecNonConsigne) else {}
    message = (
        exc.message
        if isinstance(exc, erreurs.AppError | EchecNonConsigne)
        else f"Erreur inattendue ({type(exc).__name__})"
    )
    delai = 1
    while True:
        try:
            async with fabrique()() as session:
                travail = await session.get(Travail, travail_id, with_for_update=True)
                if travail is None:
                    return "introuvable"
                if travail.statut not in {"queued", "running"}:
                    return travail.statut
                jeton = rls.org_id_transaction.set(travail.org_id or "")
                try:
                    await rls.poser(session, travail.org_id)
                    travail.contexte = {**travail.contexte, **connu}
                    index = point_de_reprise(travail)
                    await _echouer(
                        contexte_de(session, travail), travail, index, message, travail.started_at
                    )
                finally:
                    rls.org_id_transaction.reset(jeton)
                return travail.statut
        except Exception:  # noqa: BLE001
            log.error("travail.consignation_echouee", travail=travail_id, exc_info=True)
            if not insister:
                raise
            await asyncio.sleep(delai)
            delai = min(delai * 2, 60)


async def purger_etape_interrompue(ctx: Contexte, travail: Travail) -> None:
    from synelia.cibles import purger_travail

    index = travail.contexte.get("etape_interrompue")
    if index is None:
        return
    await purger_travail(ctx, travail, f"{travail.id}/{index}")
    travail.contexte = {k: v for k, v in travail.contexte.items() if k != "etape_interrompue"}


async def _compenser(ctx: Contexte, travail: Travail, index: int) -> bool:
    """Défait ce que le travail a créé. Faux si l'amont a refusé : la dette reste inscrite dans
    `contexte`, pour que la prochaine relance ou annulation la solde."""
    ex = executeur_pour(travail.type)
    if not ex.compensable:
        return True
    try:
        if ex.cree_serveurs:
            # D'abord : un réseau ou un pool ne se supprime pas tant qu'un serveur y reste.
            from synelia.cibles import purger_travail

            await purger_travail(ctx, travail, travail.id)
        await ex.compenser(ctx, travail, index)
    except Exception as exc:  # noqa: BLE001
        log.error("travail.compensation_echouee", travail=travail.id, erreur=str(exc))
        travail.contexte = {**travail.contexte, "compensation_due": True}
        return False
    soldees = {"compensation_due", "etape_interrompue"}
    travail.contexte = {k: v for k, v in travail.contexte.items() if k not in soldees}
    return True


async def _echouer(
    ctx: Contexte, travail: Travail, index: int, message: str, debut: datetime
) -> None:
    """Échec de l'étape `index` (`len(taches)` : la finalisation), puis compensation."""
    contexte = travail.contexte
    try:
        await _consigner_echec(ctx, travail, index, message, debut)
    except Exception as exc:
        raise EchecNonConsigne(message, contexte) from exc


async def _consigner_echec(
    ctx: Contexte, travail: Travail, index: int, message: str, debut: datetime
) -> None:
    taches = [dict(t) for t in travail.taches]
    if index < len(taches):
        taches[index]["statut"] = "failed"
        taches[index]["message"] = message
        cause = f"Étape {index + 1} « {taches[index]['nom']} » : {message}"
    else:
        cause = f"Finalisation « {travail.label} » : {message}"
    compensable = executeur_pour(travail.type).compensable
    travail.taches = taches
    travail.statut = "failed"
    travail.erreur = {
        "message": cause,
        "correlationId": ctx.correlation_id,
        "suggestion": "Corrigez la cause puis relancez : la reprise repart de l'étape échouée.",
    }
    travail.termine_le = maintenant()
    travail.duree_s = int((travail.termine_le - debut).total_seconds())
    if compensable:
        # Inscrite avant d'agir : si le processus meurt pendant la compensation, la dette est là.
        travail.contexte = {**travail.contexte, "compensation_due": True}
        await ctx.session.commit()
        if await _compenser(ctx, travail, index):
            travail.statut = "rolled_back"
    await ctx.session.commit()
    _enregistrer_metriques(travail)
    await _pousser(ctx, travail, f"Échec : {travail.label}", utilisateur_ids=[travail.demande_par])


async def _finir_annulation(ctx: Contexte, travail: Travail, motif: str | None) -> None:
    taches = [dict(t) for t in travail.taches]
    for t in taches:
        if t["statut"] in {"pending", "running"}:
            t["statut"] = "failed"
            t["message"] = motif or "Annulé à la demande de l'utilisateur."
    travail.taches = taches
    index = next((i for i, t in enumerate(taches) if t["statut"] == "failed"), len(taches))
    if await _compenser(ctx, travail, index):
        travail.statut = "rolled_back"
        travail.erreur = {
            "message": motif or "Travail annulé.",
            "correlationId": ctx.correlation_id,
            "suggestion": "Relancez l'opération depuis l'écran d'origine si nécessaire.",
        }
    else:
        travail.statut = "failed"
        travail.erreur = {
            "message": "Annulation incomplète : des ressources n'ont pas pu être libérées.",
            "correlationId": ctx.correlation_id,
            "suggestion": "Annulez de nouveau : le nettoyage sera retenté.",
        }
    travail.termine_le = maintenant()
    await ctx.session.flush()
    _enregistrer_metriques(travail)


async def _doit_s_arreter(ctx: Contexte, travail: Travail) -> bool:
    """Relit l'état réel de la ligne (l'annulation vient d'un autre processus), verrouillée
    jusqu'au prochain commit pour qu'aucune demande ne se glisse entre la lecture et la suite.
    Vrai si l'exécution doit cesser ; le travail est alors déjà défait."""
    statut, erreur, essai = (
        await ctx.session.execute(
            select(Travail.statut, Travail.erreur, Travail.essai)
            .where(Travail.id == travail.id)
            .with_for_update()
        )
    ).one()
    if essai != travail.essai:
        # Annulé d'office puis relancé pendant une étape interminable : la ligne appartient à
        # une autre exécution, n'y plus toucher.
        log.error("travail.execution_perimee", travail=travail.id, essai=travail.essai)
        await ctx.session.rollback()
        await ctx.session.refresh(travail)
        return True
    if statut == "running" and "motif" not in (erreur or {}):
        return False
    await _finir_annulation(ctx, travail, (erreur or {}).get("motif"))
    await ctx.session.commit()
    return True


async def _executer(ctx: Contexte, travail: Travail) -> None:
    ex = executeur_pour(travail.type)
    statut = (
        await ctx.session.execute(
            select(Travail.statut).where(Travail.id == travail.id).with_for_update()
        )
    ).scalar_one()
    if statut not in {"queued", "running"}:
        return  # annulé avant d'avoir commencé
    depuis = point_de_reprise(travail)
    taches = [dict(t) for t in travail.taches]
    travail.statut = "running"
    travail.essai = (travail.essai or 0) + 1
    debut = maintenant()
    if ex.cree_serveurs and depuis < len(taches) and taches[depuis]["statut"] == "running":
        # Exécutant mort en pleine étape et travail repris sans passer par `relancer` (Temporal).
        travail.contexte = {**travail.contexte, "etape_interrompue": depuis}
        await purger_etape_interrompue(ctx, travail)
    await ctx.session.flush()
    for i in range(depuis, len(taches)):
        if await _doit_s_arreter(ctx, travail):
            return
        taches[i]["statut"] = "running"
        travail.taches = copy.deepcopy(taches)
        # `commit`, pas `flush` : ce travail tourne dans sa propre transaction/session
        # (`_executer_detache`) qui ne se termine qu'à la toute fin de `_executer` — sans
        # commit intermédiaire, un `GET /travaux/{id}` sur une autre connexion (tout appelant
        # HTTP normal) ne voit RIEN bouger tant que le travail entier n'est pas fini : un
        # redimensionnement ou une création de cluster de plusieurs minutes affiche « queued »
        # figé de bout en bout, sans la progression étape par étape pourtant promise par
        # l'écran (constaté en direct via `vm.resize`). `expire_on_commit=False` sur la
        # session (`synelia_db.session.fabrique`) rend ce commit sûr : les attributs déjà
        # chargés sur `travail`/`ctx` restent lisibles ensuite sans requête implicite.
        await ctx.session.commit()
        try:
            with marquer(f"{travail.id}/{i}"):
                message = await ex.etape(ctx, travail, i, taches[i]["nom"])
        except PauseHumaine as pause:
            # Ni un succès ni un échec : le travail reste `running`, la tâche courante affiche
            # le message d'attente, et `attente` (interne, absent du contrat `TravailProvisioning`)
            # porte de quoi reprendre exactement là où l'exécution s'est arrêtée.
            if await _doit_s_arreter(ctx, travail):
                return
            taches[i]["message"] = pause.message
            travail.taches = copy.deepcopy(taches)
            travail.contexte = {**travail.contexte, "attente": {"etapeIndex": i, **pause.donnees}}
            await ctx.session.commit()
            if pause.donnees.get("sansPush"):  # attente d'un tiers : personne n'a à agir
                return
            if travail.type == "ia.flux.executer":
                approbateurs = {
                    "org_id": travail.org_id,
                    "action": "ia.flow.write",
                    "lien": f"/app/ia/orchestration/{travail.cible_id}",
                }
            else:
                approbateurs = {"utilisateur_ids": [travail.demande_par]}
            await _pousser(ctx, travail, f"Validation demandée : {travail.label}", **approbateurs)
            return
        except Exception as exc:  # noqa: BLE001
            message = (
                exc.message if isinstance(exc, erreurs.AppError) else str(exc) or type(exc).__name__
            )
            log.warning(
                "travail.etape_echouee",
                travail=travail.id,
                type=travail.type,
                etape=i + 1,
                erreur=message,
            )
            await _echouer(ctx, travail, i, message, debut)
            return
        taches[i]["statut"] = "ok"
        if message:
            taches[i]["message"] = message
        travail.taches = copy.deepcopy(taches)
        await (
            ctx.session.commit()
        )  # même motif que ci-dessus : rend l'étape « ok » visible tout de suite.
    if await _doit_s_arreter(ctx, travail):
        return
    # Relâche le verrou : `terminer()` peut durer. Une annulation demandée pendant qu'il
    # s'exécute arrive trop tard, le travail finira `done`.
    await ctx.session.commit()
    try:
        if ex.compensable:
            # Ce que `terminer()` a commencé à écrire en base part avec son échec : la
            # compensation ne défait que l'amont créé par les étapes.
            async with ctx.session.begin_nested():
                await ex.terminer(ctx, travail)
        else:
            with marquer(f"{travail.id}/{len(taches)}"):
                await ex.terminer(ctx, travail)
    except Exception as exc:  # noqa: BLE001
        # Toutes les étapes affichées (progression UI à durée fixe) ont réussi, mais
        # `terminer()` est l'endroit où l'effet réel a lieu (ex. appliquer un déploiement K8s,
        # supprimer un namespace) : une erreur ici ne doit jamais être avalée en un simple log
        # pendant que le travail se déclare quand même « done » — l'appelant croirait l'opération
        # effectuée alors qu'elle a échoué. Même traitement que l'échec d'une étape.
        message = (
            exc.message if isinstance(exc, erreurs.AppError) else str(exc) or type(exc).__name__
        )
        if ex.compensable:
            await ctx.session.refresh(travail)  # expiré par l'annulation du point de sauvegarde
        log.error("travail.terminaison_echouee", travail=travail.id, erreur=message)
        await _echouer(ctx, travail, len(taches), message, travail.started_at)
        return
    await ctx.session.flush()
    await ctx.session.refresh(travail, ["erreur"])  # une demande d'annulation arrivée trop tard
    travail.statut = "done"
    travail.erreur = None
    travail.termine_le = maintenant()
    travail.duree_s = int((travail.termine_le - travail.started_at).total_seconds())
    await ctx.session.flush()
    _enregistrer_metriques(travail)


async def relancer(ctx: Contexte, travail: Travail) -> Travail:
    # Verrou : deux relances simultanées ouvriraient deux exécutions du même travail.
    await ctx.session.refresh(travail, with_for_update=True)
    if travail.statut not in {"failed", "rolled_back"}:
        raise erreurs.conflit(
            "Seul un travail en échec peut être relancé.", code="travail_non_relancable"
        )
    await _exiger_ressource_libre(ctx, travail)
    taches = [dict(t) for t in travail.taches]
    # Si `compenser()` a réellement défait les étapes précédentes (ex. supprimé la VM créée à
    # l'étape 1), reprendre à l'étape échouée rejouerait les suivantes contre une ressource
    # déjà détruite, menant à un job `done` mensonger (constaté en direct : un hébergement
    # `en_ligne` pour un serveur Nova qui n'existait plus) : on repart de zéro. Sinon rien n'a
    # été défait : reprendre à l'étape échouée évite de créer une seconde fois.
    depuis = point_de_reprise(travail)
    if executeur_pour(travail.type).compensable:
        if travail.contexte.get("compensation_due"):
            if not await _compenser(ctx, travail, depuis):
                raise erreurs.amont_indisponible(
                    "nettoyage",
                    "Les ressources de l'essai précédent n'ont pas pu être libérées : "
                    "relancer maintenant les créerait en double. Réessayez plus tard.",
                )
            depuis = 0
        elif travail.statut == "rolled_back":
            depuis = 0
    try:
        await purger_etape_interrompue(ctx, travail)
    except Exception as exc:
        log.error("travail.purge_echouee", travail=travail.id, erreur=str(exc))
        raise erreurs.amont_indisponible(
            "nettoyage",
            "Un serveur créé avant l'interruption n'a pas pu être supprimé : relancer maintenant "
            "le créerait en double. Réessayez plus tard.",
        ) from None
    for t in taches[depuis:]:
        t["statut"] = "pending"
        t.pop("message", None)
    travail.taches = copy.deepcopy(taches)
    travail.erreur = None
    travail.statut = "queued"
    await ctx.session.flush()
    await _lancer_reprise(ctx, travail)
    return travail


async def _lancer_reprise(ctx: Contexte, travail: Travail) -> None:
    if _en_ligne():
        await _executer_en_ligne(ctx, travail)
        return
    await ctx.session.commit()  # l'exécutant lit la ligne depuis une autre connexion
    if reglages().temporal_adresse:
        from synelia.travaux import temporal

        await temporal.relancer(travail)
    elif not _mode_worker():
        asyncio.get_running_loop().create_task(_executer_detache(travail.id, ctx))


async def reprendre_apres_pause(ctx: Contexte, travail: Travail, depuis: int) -> Travail:
    """Ré-entre dans l'étape `depuis` après une `PauseHumaine` — contrairement à `relancer`, le
    travail n'est pas en échec : il est resté `running`, et sa tâche courante aussi, ce qui en
    fait le `point_de_reprise`. L'appelant (le domaine, pas le moteur) a déjà écrit la décision
    quelque part que l'étape saura relire pour ne pas se repauser."""
    # La présence de `attente` signifie « en pause » : elle disparaît dès que l'humain a tranché.
    # Réassignation d'un nouveau dict : une colonne JSON mutée en place n'est pas détectée.
    travail.contexte = {k: v for k, v in travail.contexte.items() if k != "attente"}
    if _mode_worker() and not _en_ligne():
        travail.statut = "queued"  # seuls les travaux `queued` sont réclamés par le worker
    await _lancer_reprise(ctx, travail)
    return travail


async def annuler(ctx: Contexte, travail: Travail, *, motif: str | None = None) -> Travail:
    """`motif` : raison métier précise à afficher (ex. suppression de la ressource référencée
    pendant que ce travail était en cours/en pause) — par défaut le message générique
    d'annulation utilisateur, inchangé pour l'appel existant (`POST /travaux/{id}/annulation`).

    Un travail en cours d'exécution reste `running` au retour : son exécutant s'arrêtera à la fin
    de l'étape en cours et défera ce qu'il a créé. Le défaire d'ici, pendant qu'il crée encore,
    laisserait des ressources derrière lui. Tout autre état n'a pas d'exécutant : on défait ici."""
    await ctx.session.refresh(travail, with_for_update=True)
    if travail.statut in {"done", "rolled_back"}:
        raise erreurs.conflit("Ce travail est déjà terminé.", code="travail_termine")
    en_vol = (
        travail.statut == "running"
        and not travail.contexte.get("attente")
        and maintenant() - travail.modifie_le < DELAI_SANS_PROGRES
    )
    if en_vol and annulation_demandee(travail):
        return travail
    demande = {
        "message": "Annulation demandée : arrêt à la fin de l'étape en cours.",
        "motif": motif,
    }
    if en_vol:
        travail.erreur = demande
        await ctx.session.flush()
        return travail
    if executeur_pour(travail.type).compensable:
        # La compensation peut durer : prendre possession du travail et relâcher le verrou, sur
        # lequel le worker qui réclame les travaux `queued` resterait bloqué.
        travail.contexte = {k: v for k, v in travail.contexte.items() if k != "attente"}
        travail.statut = "running"
        travail.erreur = demande
        await ctx.session.commit()
    await _finir_annulation(ctx, travail, motif)
    return travail
