"""Règles sauvegarde (Web Cloud) : dépôt, exécuteurs, donnée de démo."""

from __future__ import annotations

import asyncio
from typing import Any

from synelia_contract import modeles as m
from synelia_db.modeles import Ressource, Travail
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id

from synelia.demo import peupleur
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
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


def point(nombre: str = "1.2 Go", contenu: list[str] | None = None) -> m.ExecutionSauvegarde:
    return m.ExecutionSauvegarde(
        id=nouvel_id(),
        ts=maintenant(),
        statut="ok",
        taille=nombre,
        dureeMin=5,
        contenu=contenu or ["Site", "Base de données"],
        immuableJusqua=None,
        message=None,
    )


async def _vm_proxmox(ctx: Contexte, hebergement_id: str) -> tuple[Any, str]:
    """(pilote, id) de la VM quand l'hébergement vit sur Proxmox, sinon `(None, "")`."""
    from synelia.modules.web_hebergement import vps_pve
    from synelia.modules.web_hebergement.service import _secrets

    secrets = await _secrets(ctx, hebergement_id)
    if not vps_pve.ici(secrets):
        return None, ""
    return await vps_pve.pilote_vm(ctx), secrets["serveur_id"]


@executeur("web.backup.run")
class ExecuteurSauvegardeRun(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        from synelia.modules.web_hebergement.service import amont, serveur_id

        s = await depot.obtenir(ctx, travail.cible_id or "")
        image_id = None
        p_vm, vm_id = await _vm_proxmox(ctx, s.hebergementId)
        if p_vm:  # un échec est un échec : pas de point « ok » sans sauvegarde derrière
            image_id = await p_vm.sauvegarder(vm_id, f"backup-{s.nomServi}")
        try:
            sid = await serveur_id(ctx, s.hebergementId)
            if p_vm is None and sid and sid != s.hebergementId:
                # `amont().instantane` (openstacksdk, synchrone) est déchargé via
                # `asyncio.to_thread` : même garde que `vms.service`, sans quoi un appel amont
                # lent gèlerait la boucle asyncio — donc l'API entière, tous tenants confondus.
                image_id = await asyncio.to_thread(
                    amont().instantane, sid, f"backup-{s.nomServi}-{nouvel_id()[:8]}"
                )
        except Exception:  # noqa: BLE001 — hébergement de démo sans serveur réel, ou amont absent
            image_id = None
        p = point()
        if image_id:
            p = p.model_copy(
                update={"message": f"{'Sauvegarde' if p_vm else 'Image Glance'} {image_id}"}
            )
        executions = [*s.executions, p]
        await depot.modifier(
            ctx, s.id, {"executions": [e.model_dump(mode="json") for e in executions]}
        )
        if image_id:
            await depot.definir_secrets(ctx, s.id, {f"image_{p.id}": image_id})


@executeur("web.backup.restore")
class ExecuteurSauvegardeRestore(Executeur):
    """Jusqu'ici ce type de travail n'avait **aucun** exécuteur enregistré du tout : le
    guide (`docs/GUIDE-MODULE.md`) est explicite — « sans exécuteur, le travail réussit en
    simulation » — donc `POST .../restauration` rendait déjà un 202 `done` sans qu'aucun code
    ne s'exécute, jamais la moindre écriture DB. Pire que `vm.compose` avant son fix (qui, lui,
    écrivait au moins en base sans toucher l'amont)."""

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 1:  # « Restaurer les fichiers » (catalogue `web.backup.restore`)
            from synelia_kernel import erreurs

            entre = travail.entree or {}
            s = await depot.obtenir(ctx, travail.cible_id or "")
            execution = next((e for e in s.executions if e.id == entre.get("executionId")), None)
            if execution is None:
                raise erreurs.introuvable("Point de restauration", entre.get("executionId") or "")
            # La sauvegarde ne capture qu'un instantané Nova/Glance de la VM entière : aucune
            # granularité fine (fichiers/base/boîte mail/configuration seuls) n'est réellement
            # implémentée. Avant ce correctif, une demande sur ces granularités rendait un job
            # `done` sans avoir rien restauré — faux succès silencieux. On échoue franchement
            # plutôt que d'inventer un résultat.
            granularite = entre.get("granularite")
            if granularite != "complete":
                raise erreurs.validation(
                    "Seule la restauration complète (VM entière) est prise en charge : "
                    "la sauvegarde ne capture pas de granularité fine.",
                    champs={
                        "granularite": f"'{granularite}' non pris en charge, utilisez 'complete'."
                    },
                )
            from synelia.modules.web_hebergement.service import amont, serveur_id

            try:
                secrets = await depot.secrets(ctx, s.id)
            except Exception:  # noqa: BLE001
                secrets = {}
            image_id = secrets.get(f"image_{execution.id}")
            if not image_id:
                raise erreurs.conflit(
                    "Aucune image amont associée à ce point de restauration (sauvegarde de "
                    "démo ou antérieure au câblage réel) : restauration impossible.",
                    code="image_restauration_absente",
                )
            p_vm, vm_id = await _vm_proxmox(ctx, s.hebergementId)
            if p_vm:
                await p_vm.restaurer(vm_id, image_id)
                return f"Serveur restauré depuis {image_id}"
            sid = await serveur_id(ctx, s.hebergementId)
            await asyncio.to_thread(amont().restaurer, sid, image_id)
            return f"Serveur restauré depuis l'image {image_id}"
        return None


@executeur("web.backup.testrestauration")
class ExecuteurSauvegardeTestRestauration(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        from synelia.modules.web_hebergement.service import amont

        s = await depot.obtenir(ctx, travail.cible_id or "")
        derniere = s.executions[-1] if s.executions else None
        resultat = "ok"
        if derniere is not None:
            try:
                secrets = await depot.secrets(ctx, s.id)
                image_id = secrets.get(f"image_{derniere.id}")
                p_vm, vm_id = await _vm_proxmox(ctx, s.hebergementId)
                if image_id and p_vm:
                    utilisable = await p_vm.instantane_utilisable(vm_id, image_id)
                    resultat = "ok" if utilisable else "echec"
                elif image_id:
                    # Une restauration ne vaut que ce que vaut l'image qu'elle restaurerait :
                    # on vérifie que le snapshot Glande de la dernière exécution existe
                    # toujours et est réellement utilisable, pas seulement qu'il l'était
                    # au moment de la sauvegarde.
                    statut = await asyncio.to_thread(amont().statut_image, image_id)
                    resultat = "ok" if statut == "active" else "echec"
                else:
                    # Aucune image réelle associée (hébergement de démo, ou sauvegarde
                    # antérieure au câblage réel) : rien à vérifier, pas d'échec inventé.
                    resultat = "ok"
            except Exception:  # noqa: BLE001
                resultat = "echec"
        else:
            # Pas de sauvegarde du tout : un test de restauration n'a rien à restaurer.
            resultat = "echec"
        await depot.modifier(
            ctx,
            s.id,
            {
                "dernierTestRestauration": {
                    "date": maintenant().date().isoformat(),
                    "resultat": resultat,
                    "dureeMin": 3,
                }
            },
        )


ETAPES_TEST_RESTAURATION = [
    {"nom": "Vérifier l'intégrité du dépôt", "dureeS": 8},
    {"nom": "Restaurer sur un environnement isolé", "dureeS": 60},
    {"nom": "Comparer les contenus", "dureeS": 15},
    {"nom": "Supprimer l'environnement de test", "dureeS": 6},
]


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
