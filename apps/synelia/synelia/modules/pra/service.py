"""PRA : plans de reprise, bascules, retours, exercices."""

from __future__ import annotations

import copy
import math
import time
from typing import Any

from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id

from synelia.cibles import supprimer_serveurs_marques
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.sauvegarde.service import copie_du_point, copie_presente, points
from synelia.modules.vms.service import depot as depot_vms
from synelia.modules.vms.service import pilote_vm, serveur_id
from synelia.travaux import Executeur, executeur

depot = Depot("plan_pra", m.PlanPra, libelle="Plan de reprise", champs_recherche=("nom",))
exercices = Depot("pra_exercice", m.ExercicePra, libelle="Exercice PRA", champs_recherche=("type",))


def controles_replication(replication: m.Replication3 | None) -> None:
    """Le socle ne porte que la réplication planifiée ; le continu est refusé franchement."""
    if replication and replication.mode == "continu":
        raise erreurs.non_porte("réplication continue indisponible sur le socle de repli actuel.")


def plan_vers_modele(corps: m.PlanPraCreation, ctx: Contexte) -> m.PlanPra:
    controles_replication(corps.replication)
    replication = corps.replication or m.Replication3(mode="planifie", retardS=300)
    groupes = [
        m.Groupe(
            ordre=g.ordre,
            nom=g.nom,
            ressources=g.ressources,
            dependances=g.dependances or [],
            # `ipRepli` (correspondance ressource -> IP sur le site de repli) reste `None` :
            # `ExecuteurBascule`/`ExecuteurRetour` ne créent aucune ressource amont sur le site de
            # repli (aucun appel `amont()`, la bascule ne fait qu'écrire le statut du plan) — il
            # n'existe donc aucune IP réelle à rapporter ici tant qu'un vrai réseau/mapping IP de
            # site de repli n'est pas construit.
            ipRepli=None,
        )
        for g in corps.groupes
    ]
    return m.PlanPra(
        id=nouvel_id(),
        orgId=ctx.org_id,
        nom=corps.nom,
        siteSource=corps.siteSource,
        siteRepli=corps.siteRepli,
        rpoCibleMin=corps.rpoCibleMin,
        # Aucune réplication réelle n'est mesurée : un RPO « constaté » dérivé du retard
        # déclaré (300 s par défaut) serait inventé — « jamais mesuré » tant qu'un exercice
        # n'en produit pas un.
        rpoConstateMin=None,
        rtoCibleMin=corps.rtoCibleMin,
        rtoConstateMin=None,
        groupes=groupes,
        replication=m.Replication2(
            mode=replication.mode or "planifie", retardS=replication.retardS or 0
        ),
        exercices=[],
        statut="jamais_teste",
    )


def groupes_a_exercer(plan: m.PlanPra, choisis: list[str] | None) -> list[m.Groupe]:
    inconnus = set(choisis or []) - {g.nom for g in plan.groupes}
    if inconnus:
        raise erreurs.validation(
            f"Groupe absent de ce plan : {', '.join(sorted(inconnus))}.",
            champs={"groupes": "inconnu"},
        )
    groupes = [g for g in plan.groupes if not choisis or g.nom in choisis]
    return sorted(groupes, key=lambda g: g.ordre)


def etapes_exercice(plan: m.PlanPra, choisis: list[str] | None) -> list[dict[str, Any]]:
    return [
        {"nom": "Retrouver la dernière copie de chaque machine", "dureeS": 10},
        *(
            {
                "nom": f"Démarrer les copies du groupe {g.ordre} — {g.nom}",
                "dureeS": 180 * max(1, len(g.ressources)),
            }
            for g in groupes_a_exercer(plan, choisis)
        ),
        {"nom": "Vérifier qu'aucune machine de test ne reste", "dureeS": 15},
    ]


@executeur("dr.failover.test")
class ExecuteurBasculeTest(Executeur):
    """Restaure vraiment la dernière copie de chaque machine du plan, dans une machine
    temporaire sans réseau, l'une après l'autre et dans l'ordre des groupes. La production
    n'est ni arrêtée ni modifiée.

    Tout se passe sur le socle d'origine, puisqu'aucune copie n'est envoyée ailleurs :
    l'exercice prouve que les copies redémarrent, pas qu'on survivrait à la perte du site.

    ponytail: une machine à la fois, pour ne demander au socle que la place d'une seule ; en
    mener plusieurs de front le jour où un plan prend trop longtemps."""

    compensable = True  # un serveur de test qui reste est purgé par sa marque
    cree_serveurs = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        plan = await depot.obtenir(ctx, travail.cible_id or "")
        groupes = groupes_a_exercer(plan, (travail.entree or {}).get("groupes"))
        if index == 0:
            return await self._inventorier(ctx, travail, groupes)
        if index > len(groupes):
            for espace_id in {
                e["espace"] for e in travail.contexte["essais"] if e["resultat"] == "echec"
            }:
                await supprimer_serveurs_marques(ctx, espace_id, travail.id)
            return None
        reussies = 0
        essais = [e for e in travail.contexte["essais"] if e["groupe"] == index - 1]
        for essai in essais:
            if "resultat" not in essai:  # sinon : reprise après un arrêt du worker
                await self._essayer(ctx, travail, essai)
            reussies += essai["resultat"] == "ok"
        return f"{reussies} machine(s) sur {len(essais)} redémarrée(s) depuis leur copie."

    async def _inventorier(self, ctx: Contexte, travail: Travail, groupes: list[m.Groupe]) -> str:
        vms = await depot_vms.tous(ctx)
        derniers: dict[str, m.PointRestauration] = {}
        for p in await points.tous(ctx):
            if p.resourceId not in derniers or p.date > derniers[p.resourceId].date:
                derniers[p.resourceId] = p
        essais: list[dict[str, Any]] = []
        incidents: list[str] = []
        sans_copie = False
        ages: list[float] = []
        for i, g in enumerate(groupes):
            for ressource in g.ressources:
                trouvees = [v for v in vms if ressource in (v.id, v.nom)]
                if not trouvees:
                    incidents.append(f"{ressource} : aucune machine de ce nom, rien à exercer.")
                for vm in trouvees:
                    point = derniers.get(vm.id)
                    if point is None:
                        sans_copie = True
                        incidents.append(f"{vm.nom} : aucune copie, elle ne pourrait pas repartir.")
                        continue
                    ages.append((maintenant() - point.date).total_seconds())
                    essais.append(
                        {
                            "groupe": i,
                            "vm": vm.id,
                            "nom": vm.nom,
                            "espace": vm.espaceId,
                            "point": point.id,
                        }
                    )
        if not essais and not sans_copie:
            raise erreurs.conflit(
                "Aucune ressource de ce plan ne correspond à une machine de l'organisation : "
                "il n'y a rien à exercer.",
                code="pra_sans_machine",
            )
        travail.contexte = {
            **travail.contexte,
            "essais": essais,
            "incidents": incidents,
            "complet": not incidents,
            "espacesEssai": sorted({e["espace"] for e in essais}),
            # Ce qu'on perdrait maintenant : l'âge de la plus vieille des dernières copies.
            "rpoMin": None if sans_copie or not ages else math.ceil(max(ages) / 60),
        }
        return f"{len(essais)} copie(s) à essayer."

    async def _essayer(self, ctx: Contexte, travail: Travail, essai: dict[str, Any]) -> None:
        incidents = list(travail.contexte["incidents"])
        debut = time.monotonic()
        try:
            copie = await copie_du_point(ctx, await points.obtenir(ctx, essai["point"]))
            if not copie["image_id"]:
                raise erreurs.conflit("sa copie ne contient que des volumes, pas la machine.")
            if not await copie_presente(ctx, copie):
                raise erreurs.conflit("sa copie est introuvable sur le socle.")
            pilote = await pilote_vm(ctx, essai["espace"])
            sid = await serveur_id(ctx, essai["vm"])
            await ctx.session.commit()  # l'essai dure des minutes : ne pas tenir la transaction
            vivante = await pilote.essayer_copie(sid, copie["image_id"])
            essai["resultat"] = "ok" if vivante else "muette"
            if not vivante:
                incidents.append(
                    f"{essai['nom']} : la copie démarre, mais rien ne confirme que son système "
                    "répond (agent invité ou console série absents). À vérifier à la main."
                )
            if copie["snapshot_ids"]:
                incidents.append(
                    f"{essai['nom']} : {len(copie['snapshot_ids'])} volume(s) de données dont la "
                    "copie est présente ; l'exercice ne les remonte pas."
                )
        except Exception as exc:  # noqa: BLE001 — une machine en échec ne prive pas les autres
            essai["resultat"] = "echec"
            cause = exc.message if isinstance(exc, erreurs.AppError) else str(exc)
            incidents.append(f"{essai['nom']} : {cause}")
        essai["dureeS"] = round(time.monotonic() - debut)
        cle = (essai["groupe"], essai["vm"])
        essais = [essai if (e["groupe"], e["vm"]) == cle else e for e in travail.contexte["essais"]]
        travail.contexte = {
            **travail.contexte,
            "essais": copy.deepcopy(essais),
            "incidents": incidents,
        }
        await ctx.session.commit()

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        plan = await depot.obtenir(ctx, travail.cible_id or "")
        c = travail.contexte
        succes = c["complet"] and all(e["resultat"] == "ok" for e in c["essais"])
        rto = max(1, math.ceil(sum(e["dureeS"] for e in c["essais"]) / 60))
        duree = (maintenant() - travail.started_at).total_seconds()
        exercice = m.ExercicePra(
            date=maintenant(),
            type="test",
            dureeMin=max(1, math.ceil(duree / 60)),
            rtoConstateMin=rto,
            succes=succes,
            # Pas de générateur de rapport : chaîne vide, le front n'affiche alors aucun lien.
            rapportUrl="",
            incidents=c["incidents"] or None,
        )
        await exercices.creer(ctx, exercice, parent_id=plan.id)
        constats: dict[str, Any] = {}
        if not succes:
            constats["statut"] = "degrade"
        elif not travail.entree.get("groupes"):  # un exercice partiel ne prouve pas le plan
            constats = {"statut": "operationnel", "rtoConstateMin": rto}
            constats["rpoConstateMin"] = c["rpoMin"]
        if constats:
            await depot.modifier(ctx, plan.id, constats)


@executeur("dr.failover.real")
class ExecuteurBasculeReelle(Executeur):
    """Avant ce correctif : identique à l'exercice de test — aucun appel `amont()`, le plan
    passait `operationnel` et l'exercice `succes: True` sans qu'aucune ressource n'ait jamais
    été créée sur le site de repli. Une vraie bascule exigerait de provisionner le site de
    repli (VM, réseau, DNS) et de réellement y router le trafic — aucun de ces éléments
    n'existe sur ce socle. Plutôt que de continuer à mentir sur un « succès », on échoue
    franchement : mieux vaut un opérateur qui sait que le PRA n'est pas prêt qu'un qui le
    croit opérationnel un jour d'incident réel."""

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        raise erreurs.non_porte(
            "Bascule PRA réelle non prise en charge sur ce socle : aucun site de repli "
            "n'est provisionné (pas de VM, réseau ni bascule DNS réels). Utilisez "
            "l'exercice « test » pour valider la procédure, ou traitez la bascule "
            "manuellement en attendant l'implémentation réelle."
        )


@executeur("dr.failover.retour")
class ExecuteurRetour(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        raise erreurs.non_porte(
            "Retour arrière sans objet : aucune bascule réelle n'est possible sur ce socle, qui "
            "n'a pas de site de repli."
        )
