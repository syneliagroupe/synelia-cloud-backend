"""Règles sauvegarde (Web Cloud) : dépôt, exécuteurs, donnée de démo."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from synelia_contract import modeles as m
from synelia_db.modeles import Ressource, Travail
from synelia_kernel import erreurs
from synelia_kernel.chiffrement import dechiffrer
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id

from synelia.demo import peupleur
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.sauvegarde.service import heure_minute, prevenir_echec
from synelia.travaux import Executeur, executeur

depot = Depot(
    "web_sauvegarde",
    m.SauvegardeWeb,
    libelle="Sauvegarde",
    champ_nom="nomServi",
    champ_statut="actif",
    champs_recherche=("nomServi", "serveur", "hebergementId"),
)


async def assurer_plan_pour_hebergement(
    ctx: Contexte, hebergement_id: str, nom_servi: str, serveur: str, site: str = "ABJ"
) -> m.SauvegardeWeb:
    """Crée le plan de sauvegarde d'un hébergement s'il n'existe pas encore — un
    hébergement (VPS + domaine) est protégé par défaut, sans endpoint de création
    dédié (l'interface « Backup » n'offre que lecture/configuration/exécution).

    Sans ceci, une organisation cliente réelle n'avait **jamais** de sauvegarde :
    seule l'organisation de démo en recevait une, via le peupleur — constaté en
    passant la suite en compte client (`client_org`), où `GET /v1/web/backup`
    répondait une liste vide à un client pourtant propriétaire d'un hébergement."""
    existants = await depot.tous(ctx, filtre=lambda s: s.hebergementId == hebergement_id)
    if existants:
        return existants[0]
    plan = m.SauvegardeWeb(
        id=nouvel_id(),
        hebergementId=hebergement_id,
        serveur=serveur,
        nomServi=nom_servi,
        actif=True,
        frequence="quotidienne",
        heure="02:30",
        retentionJours=14,
        destination="backup.s3.synelia.cloud",
        site=site if site in ("ABJ", "GBM") else "ABJ",  # type: ignore[arg-type]
        immuable=False,
        perimetre=m.Perimetre(fichiers=True, bases=True, configuration=True, messagerie=False),
        executions=[],
        espaceOccupeGo=0.0,
        dernierTestRestauration=None,
    )
    return await depot.creer(ctx, plan)


ETAPES_EXECUTION = [
    {"nom": "Copier le serveur entier", "dureeS": 300},
    {"nom": "Contrôler la présence de la copie", "dureeS": 10},
]
ETAPES_RESTAURATION = [
    {"nom": "Vérifier le point de restauration", "dureeS": 10},
    {"nom": "Restaurer le serveur entier", "dureeS": 340},
]
ETAPES_TEST_RESTAURATION = [
    {"nom": "Contrôler que la dernière copie existe et est utilisable", "dureeS": 10},
]

# Jours de semaine (lundi = 0) où chaque fréquence s'exécute.
JOURS = {"quotidienne": range(7), "bihebdomadaire": (2, 6), "hebdomadaire": (6,)}


def derniere_echeance(s: m.SauvegardeWeb, quand: datetime) -> datetime:
    try:
        h, mn = heure_minute(s.heure)
    except ValueError:  # enregistrée avant que l'heure ne soit contrôlée
        h, mn = 2, 30
    d = quand.replace(hour=h, minute=mn, second=0, microsecond=0)
    while d > quand or d.weekday() not in JOURS[s.frequence]:
        d -= timedelta(days=1)
    return d


def taille_go(e: m.ExecutionSauvegarde) -> float:
    try:
        return float(e.taille.split()[0]) if e.statut == "ok" else 0.0
    except ValueError:  # « non mesurée »
        return 0.0


async def enregistrer_executions(
    ctx: Contexte,
    s: m.SauvegardeWeb,
    executions: list[m.ExecutionSauvegarde],
    org_id: str | None = None,
) -> None:
    """La plus récente d'abord : c'est la première que la console présente comme la dernière."""
    triees = sorted(executions, key=lambda e: e.ts, reverse=True)
    await depot.modifier(
        ctx,
        s.id,
        {
            "executions": [e.model_dump(mode="json") for e in triees],
            "espaceOccupeGo": round(sum(map(taille_go, triees)), 1),
        },
        org_id=org_id,
    )


class _Copies:
    """Copies du serveur d'un hébergement, chez le socle qui le porte (Proxmox ou Nova)."""

    def __init__(self, pve: Any, serveur: str) -> None:
        self.pve, self.serveur = pve, serveur

    @classmethod
    async def de(cls, ctx: Contexte, hebergement_id: str) -> _Copies:
        from synelia.modules.web_hebergement import vps_pve
        from synelia.modules.web_hebergement.service import depot as depot_hebergements

        # Hébergement supprimé compris : ses copies lui survivent jusqu'à leur expiration.
        r = await depot_hebergements.ligne(ctx, hebergement_id, inclure_supprimes=True)
        secrets = {k: dechiffrer(v) for k, v in ((r.secrets if r else None) or {}).items()}
        pve = await vps_pve.pilote_vm(ctx) if vps_pve.ici(secrets) else None
        return cls(pve, secrets.get("serveur_id") or "")

    async def _nova(self, geste: str, *args: Any) -> Any:
        from synelia.modules.web_hebergement.service import amont

        # openstacksdk est synchrone : hors de la boucle, sinon l'API entière attendrait.
        return await asyncio.to_thread(getattr(amont(), geste), *args)

    async def creer(self, nom: str) -> str:
        if not self.serveur:
            raise erreurs.conflit(
                "Cet hébergement n'a pas de serveur : rien à sauvegarder.",
                code="sauvegarde_sans_ressource_reelle",
            )
        if self.pve:
            return await self.pve.sauvegarder(self.serveur, nom)
        return await self._nova("instantane", self.serveur, nom)

    async def presente(self, ref: str) -> bool:
        if self.pve:
            return await self.pve.instantane_utilisable(self.serveur, ref)
        return await self._nova("statut_image", ref) == "active"

    async def taille(self, ref: str) -> float | None:
        if self.pve:
            return await self.pve.taille_instantane(self.serveur, ref)
        return await self._nova("taille_image", ref)

    async def restaurer(self, ref: str) -> None:
        if self.pve:
            await self.pve.restaurer(self.serveur, ref)
        else:
            await self._nova("restaurer", self.serveur, ref)

    async def supprimer(self, ref: str) -> None:
        """Lève si le socle refuse ; une copie déjà absente est un succès."""
        try:
            if self.pve:
                await self.pve.supprimer_instantane(self.serveur, ref)
            else:
                await self._nova("supprimer_image", ref)
        except erreurs.AppError as exc:
            if exc.statut != 404:
                raise


@executeur("web.backup.run")
class ExecuteurSauvegardeRun(Executeur):
    """L'exécution n'est inscrite « ok » qu'une fois la copie retrouvée chez le socle ; sinon elle
    l'est « echec », sans taille ni copie."""

    compensable = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        s = await depot.obtenir(ctx, travail.cible_id or "")
        copies = await _Copies.de(ctx, s.hebergementId)
        if index == 0:
            ref = await copies.creer(f"backup-{s.nomServi}-{nouvel_id()[-8:]}")
            travail.contexte = {**travail.contexte, "image_id": ref}
            await ctx.session.commit()
            return f"Copie {ref} créée."
        if index == 1:
            ref = travail.contexte["image_id"]
            if not await copies.presente(ref):
                raise erreurs.conflit(
                    f"La copie {ref} est introuvable sur le socle.", code="copie_introuvable"
                )
            travail.contexte = {**travail.contexte, "taille_go": await copies.taille(ref)}
            return "Copie retrouvée sur le socle."
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        s = await depot.obtenir(ctx, travail.cible_id or "")
        taille = travail.contexte.get("taille_go")
        await self._inscrire(
            ctx,
            s,
            travail,
            statut="ok",
            taille=f"{taille} Go" if taille else "non mesurée",
            contenu=["Serveur entier"],
            message=f"Copie {travail.contexte['image_id']}",
        )
        await depot.definir_secrets(
            ctx, s.id, {f"image_{travail.id}": travail.contexte["image_id"]}
        )

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        s = await depot.trouver(ctx, travail.cible_id or "")
        if s is None:
            return
        if not any(e.id == travail.id for e in s.executions):  # nettoyage rejoué
            message = (travail.erreur or {}).get("message")
            await self._inscrire(
                ctx, s, travail, statut="echec", taille="0 Go", contenu=[], message=message
            )
            await prevenir_echec(ctx, travail, f"/app/web/backup/{s.id}")
        if ref := travail.contexte.get("image_id"):
            await (await _Copies.de(ctx, s.hebergementId)).supprimer(ref)
            travail.contexte = {k: v for k, v in travail.contexte.items() if k != "image_id"}

    async def _inscrire(
        self, ctx: Contexte, s: m.SauvegardeWeb, travail: Travail, **champs: Any
    ) -> None:
        fin = maintenant()
        execution = m.ExecutionSauvegarde(
            id=travail.id,
            ts=fin,
            dureeMin=max(1, round((fin - travail.started_at).total_seconds() / 60)),
            immuableJusqua=fin + timedelta(days=s.retentionJours)
            if s.immuable and champs["statut"] == "ok"
            else None,
            **champs,
        )
        await enregistrer_executions(
            ctx, s, [execution, *(e for e in s.executions if e.id != travail.id)]
        )


@executeur("web.backup.restore")
class ExecuteurSauvegardeRestore(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        s = await depot.obtenir(ctx, travail.cible_id or "")
        execution_id = travail.entree["executionId"]
        if not any(e.id == execution_id for e in s.executions):
            raise erreurs.introuvable("Point de restauration", execution_id)
        ref = (await depot.secrets(ctx, s.id)).get(f"image_{execution_id}")
        if not ref:
            raise erreurs.conflit(
                "Cette exécution n'a laissé aucune copie : restauration impossible.",
                code="image_restauration_absente",
            )
        copies = await _Copies.de(ctx, s.hebergementId)
        if index == 0:
            if not await copies.presente(ref):
                raise erreurs.conflit(
                    f"La copie {ref} est introuvable sur le socle.", code="copie_introuvable"
                )
            return "Copie retrouvée et utilisable."
        if index == 1:
            await copies.restaurer(ref)
            return f"Serveur restauré depuis {ref}"
        return None


@executeur("web.backup.testrestauration")
class ExecuteurSauvegardeTestRestauration(Executeur):
    """Contrôle que la dernière copie existe et est utilisable. Ne la remonte pas ailleurs : ce
    n'est pas un exercice de reprise, et le message du travail le dit."""

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index != 0:
            return None
        s = await depot.obtenir(ctx, travail.cible_id or "")
        secrets = await depot.secrets(ctx, s.id)
        copiees = [e for e in s.executions if f"image_{e.id}" in secrets]
        utilisable = False
        if copiees:
            derniere = max(copiees, key=lambda e: e.ts)
            copies = await _Copies.de(ctx, s.hebergementId)
            utilisable = await copies.presente(secrets[f"image_{derniere.id}"])
        duree = (maintenant() - travail.started_at).total_seconds() / 60
        await depot.modifier(
            ctx,
            s.id,
            {
                "dernierTestRestauration": {
                    "date": maintenant().date().isoformat(),
                    "resultat": "ok" if utilisable else "echec",
                    "dureeMin": max(1, round(duree)),
                }
            },
        )
        if not utilisable:
            return "Aucune copie utilisable : lancez une sauvegarde."
        return "Copie présente et utilisable. Elle n'a pas été remontée sur un autre serveur."


async def supprimer_execution(
    ctx: Contexte, s: m.SauvegardeWeb, execution_id: str, org_id: str | None = None
) -> None:
    """La copie chez le socle d'abord : si le socle refuse, l'exécution reste listée."""
    cle = f"image_{execution_id}"
    ref = (await depot.secrets(ctx, s.id, org_id=org_id)).get(cle)
    if ref:
        await (await _Copies.de(ctx, s.hebergementId)).supprimer(ref)
    r = await depot.ligne(ctx, s.id, org_id=org_id)
    if r is None:
        return
    # Une sauvegarde a pu s'inscrire pendant la suppression amont : relire, verrouillé.
    await ctx.session.refresh(r, with_for_update=True)
    r.secrets = {k: v for k, v in (r.secrets or {}).items() if k != cle}
    frais = m.SauvegardeWeb.model_validate(r.donnees)
    await enregistrer_executions(
        ctx, frais, [e for e in frais.executions if e.id != execution_id], org_id
    )


@peupleur
async def demo(session, org, admin) -> None:  # type: ignore[no-untyped-def]
    sd = m.SauvegardeWeb(
        id=nouvel_id(),
        hebergementId="hebergement-demo",
        serveur="srv-web-01",
        nomServi=org.nom,
        actif=True,
        frequence="quotidienne",
        heure="02:30",
        retentionJours=14,
        destination="backup.s3.synelia.cloud",
        site="ABJ",
        immuable=False,
        perimetre=m.Perimetre(fichiers=True, bases=True, configuration=True, messagerie=False),
        executions=[],
        espaceOccupeGo=0.0,
        dernierTestRestauration=None,
    )
    session.add(
        Ressource(
            id=sd.id,
            org_id=org.id,
            type="web_sauvegarde",
            nom=sd.nomServi,
            statut=str(sd.actif),
            donnees=sd.model_dump(mode="json"),
        )
    )
