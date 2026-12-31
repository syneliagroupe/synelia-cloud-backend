from __future__ import annotations

import asyncio
import time

from sqlalchemy import select
from synelia_contract import modeles as m
from synelia_db.modeles import Organisation, Ressource, Travail, Utilisateur
from synelia_fournisseurs import Gabarit, PiloteVm, SpecVm, StatutVm
from synelia_fournisseurs import vm as v_port
from synelia_fournisseurs.metriques import diagnostics_vers_valeurs as _diagnostics_vers_valeurs
from synelia_fournisseurs.openstack import VmOpenStack  # noqa: F401 — cible des patchs de test
from synelia_fournisseurs.simule import VmSimulee  # noqa: F401 — cible des patchs de test
from synelia_kernel import erreurs
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id
from synelia_openstack import fournisseur
from synelia_openstack.compute import ComputeOpenStack, ComputeSimule

from synelia.audit import journaliser
from synelia.cibles import pilote_espace
from synelia.demo import peupleur
from synelia.depot import Depot
from synelia.deps.contexte import Contexte
from synelia.modules.compte import cles_ssh
from synelia.travaux import Executeur, demarrer_travail, executeur
from synelia.travaux.moteur import travail_en_cours

depot = Depot("vm", m.Vm, champs_recherche=("nom", "os"))
instantane_depot = Depot(
    "vm_instantane", m.InstantaneVm, libelle="Instantané de machine", champ_nom="nom"
)


def amont() -> ComputeSimule:
    """Ancien accès Nova direct : ne sert plus qu'aux diagnostics et aux images Glance de
    `sauvegarde`. Tout le cycle de vie d'une VM passe par `pilote_vm()`."""
    return fournisseur(ComputeSimule, ComputeOpenStack)


async def pilote_vm(ctx: Contexte, espace_id: str | None = None):  # -> Asynchrone[PiloteVm]
    """Le pilote de VM du backend où l'Espace est placé (défaut : celui du processus).

    ponytail: la VM suit le placement *actuel* de son Espace ; épingler le backend dans ses
    secrets le jour où un Espace pourra changer de backend avec des VM dedans."""
    return await pilote_espace(ctx, espace_id, PiloteVm)


async def pilote_de_vm(ctx: Contexte, vm_id: str):
    vm = await depot.trouver(ctx, vm_id)
    return await pilote_vm(ctx, vm.espaceId if vm else None)


async def gabarit_pour(
    p, gabarit_id: str | None, vcpu: int, ram_go: int, disque_go: int
) -> Gabarit:
    """Le gabarit du catalogue du pilote, ou un gabarit libre aux dimensions de la VM :
    Proxmox dimensionne sans flavor, OpenStack exige un id (`gabarit_id`) qu'il retrouvera."""
    for g in await p.gabarits():
        if g.id == gabarit_id:
            return g
    return Gabarit(gabarit_id or "", gabarit_id or "", vcpu, ram_go, disque_go)


def _cles(entre: dict, cle_admin: dict) -> tuple[str, ...]:
    """Clés du compte + clé d'accès admin de la zone (même clé que `web_hebergement`/`projets`),
    jamais à la place : sans elle une VM créée sans clé, ou avec une clé perdue, devient
    définitivement injoignable."""
    return tuple(
        c for c in [*(entre.get("clesSshPubliques") or []), cle_admin.get("ssh_publique")] if c
    )


# Rien d'autre n'a jamais été posé sur une machine : tout écart à ce matériel, hors nombre de
# cartes réseau, est refusé plutôt qu'écrit sur la fiche.
MATERIEL_DEFAUT = m.MateielVirtuel(scsiControllers=1, nics=1, usb=False, secureBoot=False)
_LIBELLES_MATERIEL = {
    "scsiControllers": "contrôleurs SCSI",
    "usb": "redirection USB",
    "secureBoot": "Secure Boot",
    "videoMo": "mémoire vidéo",
    "vtpm": "vTPM",
}


def verifier_cartes(nics: int) -> None:
    if not 1 <= nics <= 8:
        raise erreurs.validation(
            "Nombre de cartes réseau hors limites.", champs={"nics": "De 1 à 8 cartes."}
        )


def verifier_materiel(voulu: m.MateielVirtuel) -> None:
    refuses = [
        libelle
        for champ, libelle in _LIBELLES_MATERIEL.items()
        if (getattr(voulu, champ) or 0) != (getattr(MATERIEL_DEFAUT, champ) or 0)
    ]
    if refuses:
        raise erreurs.non_porte(
            f"Réglage non disponible : {', '.join(refuses)}. Seul le nombre de cartes réseau "
            "se modifie."
        )
    verifier_cartes(voulu.nics)


# ── Adresses : celles que l'amont donne, ou aucune ───────────────────────
_ATTENTE_IP_S = 120.0  # un invité Proxmox met une minute à démarrer puis à répondre
_PAS_IP_S = 5.0


async def attendre_ips_privees(p, serveurs: list[str]) -> dict[str, str]:
    """Les adresses privées que l'amont connaît, serveur par serveur, dans un délai commun. Un
    serveur absent du résultat n'a pas encore d'adresse connue : la lecture de la fiche la
    complétera (`_ips_sinceres`), on n'en invente pas."""
    trouvees: dict[str, str] = {}
    fin = time.monotonic() + _ATTENTE_IP_S
    while True:
        for sid in serveurs:
            if sid not in trouvees and (ip := await p.ip_privee(sid)):
                trouvees[sid] = ip
        if len(trouvees) == len(set(serveurs)) or time.monotonic() >= fin:
            return trouvees
        await asyncio.sleep(_PAS_IP_S)


async def _attribuer_ip_publique(ctx: Contexte, vm: m.Vm, travail: Travail) -> str:
    """Réserve une IP publique et l'attache à la VM ; rend l'adresse. Rejouable : l'IP déjà
    réservée par un essai précédent de ce travail est reprise, pas doublée."""
    from synelia.modules.reseau import service as reseau

    ip_id = travail.contexte.get("ip_publique_id")
    if not ip_id:
        # Inscrite et validée au retour : l'attachement peut durer (redémarrage sur Proxmox)
        # sans qu'une autre réservation tire la même adresse.
        ip, _ = await reseau.reserver_ip(ctx, vm.espaceId)
        ip_id = ip.id
        await reseau.depot_ip.definir_secrets(ctx, ip_id, {"reservee_avec_vm": vm.id})
        travail.contexte = {**travail.contexte, "ip_publique_id": ip_id}
        await journaliser(
            ctx, action="ip.reservation", cible_type="ip_publique", cible_id=ip_id, cible=ip.adresse
        )
        await ctx.session.commit()
    await reseau.associer_ip_amont(ctx, ip_id, vm.id, "vm")
    ip = await reseau.depot_ip.modifier(ctx, ip_id, {"attachedTo": vm.id, "attachedLabel": vm.nom})
    return ip.adresse


async def _rendre_ips_publiques(ctx: Contexte, vm_id: str, ip_id: str | None = None) -> None:
    """Après la disparition du serveur : l'IP réservée avec la VM est libérée avec elle, celle
    que le client a réservée à part lui reste, détachée."""
    from synelia.modules.reseau import service as reseau

    for ip in await reseau.depot_ip.tous(
        ctx, filtre=lambda i: i.attachedTo == vm_id or i.id == ip_id
    ):
        secrets = await reseau.depot_ip.secrets(ctx, ip.id)
        if secrets.get("reservee_avec_vm") == vm_id:
            await reseau.rendre_ip(ctx, ip.id)
            await journaliser(
                ctx,
                action="ip.liberation",
                cible_type="ip_publique",
                cible_id=ip.id,
                cible=ip.adresse,
            )
        else:
            await reseau.depot_ip.remplacer(
                ctx, ip.id, ip.model_copy(update={"attachedTo": None, "attachedLabel": None})
            )


async def _ips_sinceres(ctx: Contexte, vm: m.Vm, p, sid: str) -> m.Vm:
    """Complète l'adresse privée que l'amont ne connaissait pas à la création, et retire une
    adresse publique qui ne correspond à aucune IP attachée à la VM (fiches d'avant la
    réservation réelle : l'adresse y était calculée, et facturée)."""
    ips = list(vm.ips)
    if any(i.type == "publique" for i in ips):
        from synelia.modules.reseau.service import depot_ip

        reelles = {
            i.adresse for i in await depot_ip.tous(ctx, filtre=lambda i: i.attachedTo == vm.id)
        }
        ips = [i for i in ips if i.type != "publique" or i.adresse in reelles]
    if vm.statut == "running" and not any(i.type == "privee" for i in ips):
        try:
            privee = await p.ip_privee(sid)
        except Exception:  # noqa: BLE001 — amont muet cette fois : la fiche reste lisible
            privee = None
        if privee and privee not in {i.adresse for i in ips}:
            ips.insert(0, m.Ip(adresse=privee, type="privee"))
    if ips == vm.ips:
        return vm
    return await depot.modifier(ctx, vm.id, {"ips": [i.model_dump() for i in ips]})


def noms_lot(nom: str, quantite: int | None) -> list[str]:
    return [f"{nom}{i}" for i in range(1, quantite + 1)] if (quantite or 1) > 1 else [nom]


async def exiger_plan(ctx: Contexte, plan_id: str | None) -> None:
    """Un `backupPlanId` inconnu afficherait une machine protégée que rien ne sauvegarde.
    Dépôt déclaré ici : `sauvegarde.service` importe déjà ce module."""
    if plan_id and await Depot("plan_sauvegarde", m.PlanSauvegarde).trouver(ctx, plan_id) is None:
        raise erreurs.validation(
            "Plan de sauvegarde inconnu.", champs={"backupPlanId": "Identifiant inexistant."}
        )


async def serveur_id(ctx: Contexte, vm_id: str, travail: Travail | None = None) -> str:
    """Identifiant Nova du serveur : dans les secrets de la VM (posé à la création), sinon le contexte du travail."""
    if travail and travail.contexte.get("serveur_id"):
        return str(travail.contexte["serveur_id"])
    try:
        sec = await depot.secrets(ctx, vm_id)
    except Exception:  # noqa: BLE001
        sec = {}
    return str(sec.get("serveur_id") or vm_id)


async def _groupes_securite_neutron(ctx: Contexte, groupes_locaux: list[str] | None) -> list[str]:
    """`groupesSecurite` (contrat `VmLotCreation`/`VmCreation`) donne des id locaux (dépôt
    `groupe_securite`) : Nova attend l'id Neutron réel, posé dans les secrets du groupe par
    `creer_groupe_amont` (`reseau/service.py`), pas l'id local. Un groupe introuvable ou sans
    secret réel (encore en cours de provisioning, ou id périmé) est ignoré plutôt que de faire
    échouer toute la création de VM pour une sélection annexe."""
    if not groupes_locaux:
        return []
    from synelia.modules.reseau.service import depot_groupe

    ids: list[str] = []
    for gid in groupes_locaux:
        try:
            secrets = await depot_groupe.secrets(ctx, gid)
        except Exception:  # noqa: BLE001, S112 — groupe introuvable/périmé, ignoré pas fatal
            continue
        neutron_id = secrets.get("groupe_id")
        if neutron_id:
            ids.append(str(neutron_id))
    return ids


async def _noter_groupes(ctx: Contexte, entree: dict, vm_id: str) -> None:
    """La machine naît dans ses groupes : leurs fiches doivent le savoir, sans quoi un groupe
    encore posé se laisserait supprimer."""
    from synelia.modules.reseau.service import depot_groupe, noter_attachements

    for gid in entree.get("groupesSecurite") or []:
        if await depot_groupe.trouver(ctx, gid):
            await noter_attachements(ctx, gid, {vm_id})


_DELTA_DIAGNOSTICS_S = 0.6


async def diagnostics_instantanes_pour_serveur(sid: str, vcpu: int) -> dict[str, float] | None:
    """CPU/RAM/réseau instantanés pour un serveur Nova `ACTIVE`, via deux relevés
    `GET /servers/{id}/diagnostics`. Réutilisé par Web Cloud (VM d'hébergement) et Kubernetes."""
    avant = await asyncio.to_thread(amont().diagnostics, sid)
    if avant is None:
        return None
    await asyncio.sleep(_DELTA_DIAGNOSTICS_S)
    apres = await asyncio.to_thread(amont().diagnostics, sid)
    if apres is None:
        return None
    return _diagnostics_vers_valeurs(avant, apres, _DELTA_DIAGNOSTICS_S, vcpu)


# États contrôlés à la lecture : une VM dans l'un de ces statuts **doit** avoir un serveur Nova
# derrière elle, qui peut avoir disparu depuis le dernier relevé — elle vaut la peine d'être
# vérifiée en direct (cf. `reconcilier_statut`). `creating` en est exclu volontairement : entre la
# création de la ligne et l'étape 1 du travail, le serveur Nova n'existe pas encore (le secret
# `serveur_id` non plus) — une relecture dans cette fenêtre croirait à un orphelin. `migrating`
# est porté par son travail. `error` y figure : c'est le statut des lignes déjà marquées
# (réconciliation précédente, compensation d'un travail tombé) — on les reconfirme à chaque
# lecture, un serveur Nova de nouveau connu (`ERROR`) n'étant jamais supprimé, un orphelin
# confirmé l'étant (décision propriétaire, cf. `_traiter_orphelin`).
STATUTS_STABLES = {"running", "stopped"}
STATUTS_A_CONTROLER = STATUTS_STABLES | {"error"}


def _mapper_statut(statut_amont: StatutVm) -> str | None:
    """Statut sincère à écrire quand l'amont Nova contredit la ligne, `None` sinon (on ne touche
    alors pas la ressource).

    Le contrôle est volontairement restreint aux états **cassés** — `absente` (Nova ne connaît
    plus le serveur : supprimé hors bande, ex. nettoyage manuel du lab ; la VM et ses disques
    n'existent plus, `error` est le seul statut sincère du contrat, `stopped` ferait croire à une
    machine simplement arrêtée, redémarrable) et `ERROR` — pas à une synchronisation complète :
    les transitions vivantes (ACTIVE/SHUTOFF/BUILDING…) sont déjà portées par les propres travaux
    de l'application à chaque mutation (`vm.create`, `vm.power.*`, `vm.resize`), et l'amont
    simulé, lui, ne retient aucun état (son `action("arret")` est un no-op, `statut_serveur`
    répond toujours `ACTIVE`) — une relecture qui y traduirait `ACTIVE` en `running` annulerait
    l'arrêt que le travail vient de poser (cassé au premier essai dans la suite de tests).
    `SHUTOFF` en particulier n'est **pas** un orphelin : les invités du lab s'éteignent la nuit
    et sont redémarrés."""
    if statut_amont in (StatutVm.absente, StatutVm.erreur):
        return "error"
    return None


async def reconcilier_statut(ctx: Contexte, vm: m.Vm) -> m.Vm:
    """Relit l'existence et l'état réel du serveur côté Nova et rend la ligne sincère si le
    serveur a disparu ou est mort depuis le dernier relevé, avant de la renvoyer.

    La ligne en base peut survivre à son infra réelle : une VM Nova supprimée hors bande (nettoyage
    manuel du lab, travail tombé en échec sans compensation) continue de s'afficher `running` dans
    les listes et les tableaux de bord, et c'est seulement au premier usage (SSH, console…) que
    l'écart se voit — cf. l'hébergement `verif-final.example.com`, resté `en_ligne` des heures
    après la disparition de sa VM. Même motif « reconcile-on-read » que `web_hebergement` et
    `kubernetes` (cf. `docs/GUIDE-MODULE.md`, invariant « Réconcilier à la lecture ») : sur toute
    lecture d'une VM en statut contrôlé, relit le statut réel Nova et persiste l'écart s'il est
    cassé (cf. `_mapper_statut_nova`), avant de renvoyer la ressource.

    Orphelin confirmé (Nova ignore le serveur référencé — purgé ou soft-delete `DELETED` pas
    encore purgé — alors que la ligne a passé la fenêtre de grâce de la création — statuts
    contrôlés seulement) : décision propriétaire, la ligne est **supprimée** par le même chemin
    métier que DELETE /vms/{id} (exécuteur `vm.delete`, cf. `_traiter_orphelin`), pas seulement
    marquée `error`."""
    if vm.statut not in STATUTS_A_CONTROLER:
        return vm
    try:
        secrets = await depot.secrets(ctx, vm.id)
    except Exception:  # noqa: BLE001
        return vm
    sid = secrets.get("serveur_id")
    # Sans `serveur_id` (ligne de démo, VM antérieure au câblage Nova), la VM n'a jamais
    # référencé d'infrastructure réelle identifiable : `serveur_id()` retomberait sur l'id
    # applicatif, que Nova ne connaît pas — un contrôle là-dessus marquerait en erreur des
    # lignes qui ne sont pas orphelines. On n'affirme « absente » qu'à propos d'un serveur
    # qu'on sait avoir existé.
    if not sid:
        return vm
    try:
        p = await pilote_vm(ctx, vm.espaceId)
        statut_amont = await p.statut(sid)
    except Exception:  # noqa: BLE001
        # Une panne/latence Keystone-Nova transitoire (`ServiceUnavailable`…) ne doit pas faire
        # échouer toute une liste de VMs pour un incident ponctuel d'amont — même esprit que le
        # `except` juste au-dessus sur `depot.secrets` : on renvoie la ligne telle quelle plutôt
        # que de laisser l'exception remonter nue (elle traverserait alors `CORSMiddleware` sans
        # en-têtes CORS, un client web la verrait comme un blocage CORS plutôt qu'un vrai 5xx).
        return vm
    casse = statut_amont in (StatutVm.absente, StatutVm.erreur)
    if casse and (t := await travail_en_cours(ctx, vm.id)) and t.type != "vm.delete":
        return vm  # une restauration ou une migration retire la machine un instant
    if statut_amont == StatutVm.absente:
        # `ABSENTE` : Nova ignore le serveur (purgé) ; `DELETED` : ligne soft-delete encore
        # visible de Nova (purge asynchrone) — dans les deux cas l'objet n'existe plus
        # réellement (pas d'hyperviseur, pas d'IP) : c'est un orphelin confirmé.
        return await _traiter_orphelin(ctx, vm)
    nouveau = _mapper_statut(statut_amont)
    if nouveau and nouveau != vm.statut:
        return await depot.definir_statut(ctx, vm.id, nouveau)
    return await _ips_sinceres(ctx, vm, p, sid)


ETAPES_SUPPRESSION = [
    {"nom": "Arrêter la machine", "dureeS": 18},
    {"nom": "Supprimer les disques", "dureeS": 12},
    {"nom": "Libérer les adresses IP", "dureeS": 6},
]


def _suppression_automatique_interdite(vm: m.Vm) -> bool:
    """Garde-fou de la décision propriétaire : l'espace partagé `vps-zone` (plateforme, org NULL
    — réseau, load balancer et VM PaaS de la plateforme) n'est jamais la cible d'une suppression
    automatique. Une indisponibilité ponctuelle d'amont ne doit jamais pouvoir coûter une
    infrastructure de plateforme : ces lignes restent marquées, jamais détruites."""
    from synelia.modules.espaces.service import ESPACE_ZONE_VPS_ID

    return vm.espaceId == ESPACE_ZONE_VPS_ID


async def exiger_sans_volume(ctx: Contexte, vm: m.Vm) -> None:
    """Un volume attaché a sa vie propre : on ne le perd pas en supprimant la machine. Sur
    Proxmox, un volume détaché reste un disque de sa machine et disparaîtrait avec elle."""
    from synelia.modules.stockage.service import volumes_de_la_vm

    if noms := [v.nom for v in await volumes_de_la_vm(ctx, vm)]:
        raise erreurs.conflit(
            f"Cette machine porte encore des volumes : {', '.join(noms)}. Détachez-les, ou "
            "supprimez-les si le volume ne peut pas exister sans sa machine.",
            "volumes_attaches",
        )


async def _suppression_en_cours(ctx: Contexte, cible_id: str, type_travail: str) -> bool:
    """Un travail de suppression est-il déjà en vol pour cette ressource (DELETE utilisateur,
    réconciliation d'une lecture concurrente) ? Le statut posé avant le lancement (commit au
    moment de `demarrer_travail`) couvre les lectures séquentielles ; ce contrôle couvre les
    lectures concurrentes — sans lui, deux GET simultanés lanceraient deux `vm.delete`."""
    q = select(Travail).where(
        Travail.cible_id == cible_id,
        Travail.type == type_travail,
        Travail.statut.in_(("queued", "running")),
    )
    return (await ctx.session.execute(q)).scalars().first() is not None


async def _traiter_orphelin(ctx: Contexte, vm: m.Vm) -> m.Vm:
    """Orphelin confirmé (Nova ignore le serveur référencé, fenêtre de grâce de la création
    passée) : décision propriétaire, on le **supprime** réellement — même chemin métier que
    DELETE /vms/{id} (exécuteur `vm.delete` et sa compensation habituelle), pas un simple
    marquage. Garde-fous : ligne de l'espace partagé `vps-zone`, ou suppression déjà en vol
    (DELETE utilisateur, lecture concurrente) → on se borne au marquage sincère `error`."""
    if _suppression_automatique_interdite(vm) or await _suppression_en_cours(
        ctx, vm.id, "vm.delete"
    ):
        return vm if vm.statut == "error" else await depot.definir_statut(ctx, vm.id, "error")
    return await _supprimer_orphelin(ctx, vm)


async def _supprimer_orphelin(ctx: Contexte, vm: m.Vm) -> m.Vm:
    """Suppression réelle d'une VM orpheline confirmée, par le chemin métier du DELETE : la
    ligne est d'abord marquée `error` (sincère immédiatement — et une lecture concurrente ne
    redéclenchera pas, le travail de suppression étant déjà en vol), puis le travail `vm.delete`
    détruit le serveur amont restant s'il en reste un (Nova répond NotFound à un serveur déjà
    disparu — succès, pas échec) et retire la ligne. Si le travail échoue, la ligne reste
    `error` : sincère, requalifiable à la main."""
    marque = await depot.definir_statut(ctx, vm.id, "error")
    await journaliser(
        ctx,
        action="vm.suppression_orpheline",
        cible_type="vm",
        cible_id=vm.id,
        cible=vm.nom,
        details={"origine": "reconciliation_orphelin"},
    )
    await demarrer_travail(
        ctx,
        "vm.delete",
        vm.nom,
        cible_type="vm",
        cible_id=vm.id,
        etapes=ETAPES_SUPPRESSION,
        contexte={"origine": "reconciliation_orphelin"},
    )
    return marque


@executeur("vm.create")
class ExecuteurVmCreate(Executeur):
    compensable = True
    cree_serveurs = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 1:
            vm = await depot.obtenir(ctx, travail.cible_id or "")
            entre = travail.entree or {}
            from synelia.modules.reseau.service import reseau_amont
            from synelia.modules.web_hebergement.service import assurer_cle_ssh_zone

            groupes_neutron = await _groupes_securite_neutron(ctx, entre.get("groupesSecurite"))
            # Clé d'accès admin (même clé de zone que `web_hebergement`/`projets`) ajoutée à
            # celle(s) de l'utilisateur, jamais à la place : sans ça une VM créée sans clé ou
            # avec une clé perdue par l'utilisateur devient définitivement injoignable.
            cle_admin = await assurer_cle_ssh_zone(ctx)
            # `creer_serveur` (comme les autres appels `amont()` de ce fichier) est un appel
            # openstacksdk synchrone/bloquant : exécuté tel quel dans la coroutine, il bloquerait
            # toute la boucle asyncio — donc toute l'API, pour tous les tenants — jusqu'à sa fin
            # (constaté en direct via `vm.resize`, qui pouvait ainsi geler l'API entière plusieurs
            # minutes). On le décharge donc systématiquement dans un thread.
            p = await pilote_vm(ctx, vm.espaceId)
            srv = await p.creer(
                SpecVm(
                    nom=vm.nom,
                    image_id=entre.get("imageId") or "",
                    # `vm.flavor` (posé par `_specs()` à la création) est le gabarit résolu, y
                    # compris quand la requête ne donnait que vcpu/ramGo/diskGo : sans lui Nova
                    # aurait reçu un `flavorRef` nul.
                    gabarit=await gabarit_pour(p, vm.flavor, vm.vcpu, vm.ramGo, vm.diskGo),
                    reseau_id=await reseau_amont(ctx, vm.espaceId, entre.get("reseauId")),
                    cles_ssh_publiques=_cles(entre, cle_admin),
                    cloud_init=entre.get("cloudInit"),
                    cle_ssh=entre.get("cleSsh"),
                    groupes_securite=tuple(groupes_neutron),
                    etiquettes={"org": ctx.org_id_ou_none or "", "espace": vm.espaceId},
                )
            )
            c = dict(travail.contexte)
            c["serveur_id"] = srv.id
            await depot.definir_secrets(ctx, vm.id, {"serveur_id": srv.id})
            await _noter_groupes(ctx, entre, vm.id)
            c["ip_privee"] = srv.ip_privee
            travail.contexte = c
            return f"Serveur amont {srv.id} créé"
        if index == 3:  # « Attacher les cartes réseau »
            return await self._reseau(ctx, travail)
        return None

    async def _reseau(self, ctx: Contexte, travail: Travail) -> str | None:
        vm = await depot.obtenir(ctx, travail.cible_id or "")
        entre = travail.entree or {}
        sid = await serveur_id(ctx, vm.id, travail)
        p = await pilote_vm(ctx, vm.espaceId)
        # L'adresse privée d'abord : sur Proxmox la suite redémarre l'invité, qui doit donc
        # avoir fini de démarrer.
        if not travail.contexte.get("ip_privee"):
            ip = (await attendre_ips_privees(p, [sid])).get(sid)
            travail.contexte = {**travail.contexte, "ip_privee": ip}
        nics = (entre.get("hardware") or {}).get("nics") or 1
        if nics > 1:
            await p.cartes_reseau(sid, nics)
            await depot.modifier(
                ctx,
                vm.id,
                {"hardware": MATERIEL_DEFAUT.model_copy(update={"nics": nics}).model_dump()},
            )
        if not entre.get("ipPubliqueDemandee"):
            return None
        if nics > 1:  # l'invité vient peut-être de redémarrer, et l'IP publique le redemande
            await attendre_ips_privees(p, [sid])
        adresse = await _attribuer_ip_publique(ctx, vm, travail)
        travail.contexte = {**travail.contexte, "ip_publique": adresse}
        return f"IP publique {adresse} attachée"

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        ips = [
            m.Ip(adresse=travail.contexte[cle], type=type_)
            for cle, type_ in (("ip_privee", "privee"), ("ip_publique", "publique"))
            if travail.contexte.get(cle)
        ]
        await depot.modifier(
            ctx, travail.cible_id or "", {"statut": "running", "ips": [i.model_dump() for i in ips]}
        )

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        from synelia.modules.reseau.service import oublier_machine

        vm_id = travail.cible_id or ""
        await depot.definir_statut(ctx, vm_id, "error")
        sid = await serveur_id(ctx, vm_id, travail)
        if sid and sid != vm_id:
            await (await pilote_de_vm(ctx, vm_id)).supprimer(sid)
        await _rendre_ips_publiques(ctx, vm_id, travail.contexte.get("ip_publique_id"))
        await oublier_machine(ctx, await depot.obtenir(ctx, vm_id))
        # La fiche ne référence plus rien : sans cela la relecture prendrait la VM pour une
        # orpheline et la supprimerait, et la relance reprendrait un serveur détruit.
        await depot.definir_secrets(ctx, vm_id, {"serveur_id": ""})
        await depot.modifier(ctx, vm_id, {"ips": [], "hardware": MATERIEL_DEFAUT.model_dump()})
        oublies = {"serveur_id", "ip_privee", "ip_publique", "ip_publique_id"}
        travail.contexte = {k: v for k, v in travail.contexte.items() if k not in oublies}


@executeur("vm.compose")
class ExecuteurVmCompose(Executeur):
    """Déploie plusieurs serveurs en une passe (`/vms/lot`, écran de composition) — un vrai
    serveur Nova par machine du plan (`amont().creer_serveur`, gabarit déjà résolu par le
    routeur dans `entree["gabarits"]`), pas une simple insertion en base : la même classe de
    bug (« faux succès ») que `vm.create`/`vm.resize` avant leurs fixes respectifs."""

    compensable = True
    cree_serveurs = True

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 0:
            entre = travail.entree or {}
            espace_id = entre.get("espaceId")
            from synelia.modules.reseau.service import reseau_amont
            from synelia.modules.web_hebergement.service import assurer_cle_ssh_zone

            reseau_id = (
                await reseau_amont(ctx, espace_id, entre.get("reseauId")) if espace_id else None
            )
            gabarits = entre.get("gabarits") or {}
            groupes_neutron = await _groupes_securite_neutron(ctx, entre.get("groupesSecurite"))
            cle_admin = await assurer_cle_ssh_zone(ctx)
            p = await pilote_vm(ctx, espace_id)
            serveurs: list[dict] = []
            for mac in entre.get("machines") or []:
                for machine_nom in noms_lot(mac["nom"], mac.get("quantite")):
                    gabarit = await gabarit_pour(
                        p, gabarits.get(mac["nom"]), mac["vcpu"], mac["ramGo"], mac["diskGo"]
                    )
                    srv = await p.creer(
                        SpecVm(
                            nom=machine_nom,
                            image_id=mac["imageId"],
                            gabarit=gabarit,
                            reseau_id=reseau_id,
                            cles_ssh_publiques=_cles(entre, cle_admin),
                            cloud_init=entre.get("cloudInit"),
                            cle_ssh=entre.get("cleSsh"),
                            groupes_securite=tuple(groupes_neutron),
                            etiquettes={"org": ctx.org_id_ou_none or "", "espace": espace_id or ""},
                        )
                    )
                    serveurs.append(
                        {
                            "nom": machine_nom,
                            "serveur_id": srv.id,
                            "image_id": mac["imageId"],
                            "vcpu": mac["vcpu"],
                            "ramGo": mac["ramGo"],
                            "diskGo": mac["diskGo"],
                            "nics": mac.get("nics") or 1,
                            "ip_privee": srv.ip_privee,
                            "backupPlanId": mac.get("backupPlanId") or None,
                            "tags": [mac["role"]] if mac.get("role") else None,
                        }
                    )
                    # À chaque serveur : si le suivant échoue, `compenser` détruit celui-ci.
                    travail.contexte = {**travail.contexte, "serveurs": list(serveurs)}
            ips = await attendre_ips_privees(
                p, [s["serveur_id"] for s in serveurs if not s["ip_privee"]]
            )
            for srv in serveurs:
                if srv["nics"] > 1:
                    await p.cartes_reseau(srv["serveur_id"], srv["nics"])
            travail.contexte = {
                **travail.contexte,
                "serveurs": [
                    {**s, "ip_privee": s["ip_privee"] or ips.get(s["serveur_id"])} for s in serveurs
                ],
            }
            return f"{len(serveurs)} serveurs amont créés"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        entre = travail.entree or {}
        espace_id = entre.get("espaceId")
        from synelia.modules.espaces.service import depot as depot_espaces

        site = (await depot_espaces.obtenir(ctx, espace_id)).site
        p = await pilote_vm(ctx, espace_id)
        noms_images = {i.id: i.nom for i in await p.images()}
        for srv in travail.contexte.get("serveurs") or []:
            vm = m.Vm(
                id=nouvel_id(),
                espaceId=espace_id,
                nom=srv["nom"],
                os=noms_images.get(srv["image_id"], srv["image_id"]),
                vcpu=srv["vcpu"],
                ramGo=srv["ramGo"],
                diskGo=srv["diskGo"],
                ips=[m.Ip(adresse=srv["ip_privee"], type="privee")] if srv["ip_privee"] else [],
                statut="running",
                hardware=MATERIEL_DEFAUT.model_copy(update={"nics": srv["nics"]}),
                site=site,
                backupPlanId=srv.get("backupPlanId"),
                tags=srv.get("tags"),
            )
            await depot.creer(ctx, vm, parent_id=espace_id)
            await depot.definir_secrets(ctx, vm.id, {"serveur_id": srv["serveur_id"]})
            await _noter_groupes(ctx, entre, vm.id)

    async def compenser(self, ctx: Contexte, travail: Travail, index_echoue: int) -> None:
        p = await pilote_vm(ctx, (travail.entree or {}).get("espaceId"))
        restants, derniere = [], None
        for srv in travail.contexte.get("serveurs") or []:
            try:
                await p.supprimer(srv["serveur_id"])
            except Exception as exc:  # noqa: BLE001 — une machine du lot ne bloque pas les autres
                restants.append(srv)
                derniere = exc
        travail.contexte = {**travail.contexte, "serveurs": restants}
        if derniere is not None:
            raise derniere


@executeur("vm.power.start")
@executeur("vm.power.stop")
@executeur("vm.power.reboot")
class ExecuteurVmPower(Executeur):
    _ACTION = {
        "vm.power.start": "demarrage",
        "vm.power.stop": "arret",
        "vm.power.reboot": "redemarrage",
    }
    _STATUT = {
        "vm.power.stop": "stopped",
        "vm.power.start": "running",
        "vm.power.reboot": "running",
    }

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 0:
            vm = await depot.obtenir(ctx, travail.cible_id or "")
            sid = await serveur_id(ctx, vm.id, travail)
            await (await pilote_vm(ctx, vm.espaceId)).action(sid, self._ACTION[travail.type])
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        await depot.definir_statut(ctx, travail.cible_id or "", self._STATUT[travail.type])


@executeur("vm.resize")
class ExecuteurVmResize(Executeur):
    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 1:
            entre = travail.entree or {}
            vm = await depot.obtenir(ctx, travail.cible_id or "")
            p = await pilote_vm(ctx, vm.espaceId)
            gabarit = next(
                (
                    g
                    for g in await p.gabarits()
                    if g.vcpu == entre.get("vcpu")
                    and g.ram_go == entre.get("ramGo")
                    and g.disque_go == entre.get("diskGo")
                ),
                None,
            )
            if gabarit is None and v_port.TAILLE_LIBRE in p.capacites:
                gabarit = await gabarit_pour(
                    p, None, entre["vcpu"], entre["ramGo"], entre["diskGo"]
                )
            if gabarit:
                # Sans cet appel, le redimensionnement ne touchait que la fiche DB : la VM Nova
                # gardait son ancien gabarit (constaté en direct — `openstack server show`
                # inchangé après un `POST .../redimensionnement` pourtant rendu « done »).
                # `redimensionner` attend Nova jusqu'à `VERIFY_RESIZE` (jusqu'à 600 s, appel
                # openstacksdk synchrone) : sans `to_thread`, un redimensionnement lent gèle toute
                # la boucle asyncio — donc l'API entière, tous tenants confondus — pendant toute
                # l'attente (constaté en direct : plus aucune requête, même publique, ne répondait
                # pendant l'appel).
                sid = await serveur_id(ctx, vm.id, travail)
                await p.redimensionner(sid, gabarit)
                return f"Redimensionné vers le gabarit {gabarit.id}"
            # Le routeur valide le triplet contre le catalogue avant de démarrer le travail ;
            # si on arrive ici avec un triplet sans gabarit (entrée directe du travail, ou
            # catalogue modifié entre-temps), échouer franchement plutôt que sauter l'appel
            # amont et rendre `done` avec la seule fiche DB mise à jour.
            raise erreurs.validation(
                "Aucun gabarit du catalogue ne correspond à ce vcpu/ramGo/diskGo.",
                champs={"gabarit": "Indiquez un gabarit existant du catalogue."},
            )
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        entre = travail.entree or {}
        patch = {k: entre[k] for k in ("vcpu", "ramGo", "diskGo") if entre.get(k) is not None}
        if patch:
            await depot.modifier(ctx, travail.cible_id or "", patch)


@executeur("vm.migrate")
class ExecuteurVmMigrate(Executeur):
    """Jusqu'ici `terminer()` ne posait que le statut `running` : aucun override d'`etape()`,
    donc simulation par défaut de `Executeur` (docs/GUIDE-MODULE.md — « sans exécuteur [réel],
    le travail réussit en simulation ») — un `POST .../migration` rendait déjà les 4 étapes du
    catalogue (`Choisir un hôte compatible`, `Transférer la mémoire vive`, `Basculer
    l'exécution`, `Libérer l'hôte source`) « ok » en quelques secondes sans qu'aucun code ne
    touche Nova ni ne vérifie qu'un second hôte compute existe (cf. mémoire
    `vm-migrate-fake-success-bug`, même motif que `vm-snapshot-restore-fake-success-bug`).
    Migre maintenant réellement via `Compute.migrer()` (`live_migrate_server`), qui échoue
    franchement si le lab n'a qu'un seul hyperviseur plutôt que de fabriquer un succès."""

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 1:  # « Transférer la mémoire vive »
            vm = await depot.obtenir(ctx, travail.cible_id or "")
            sid = await serveur_id(ctx, vm.id, travail)
            p = await pilote_vm(ctx, vm.espaceId)
            p.exiger(v_port.MIGRER, "Migration à chaud")
            hote = await p.migrer(sid)
            return f"Migré vers l'hôte {hote}"
        return None


@executeur("vm.snapshot")
class ExecuteurVmSnapshot(Executeur):
    """`amont().instantane()` crée un vrai instantané Glance et renvoie son id réel — jusqu'ici
    jeté au sol : `InstantaneVm` (contrat) n'a pas de champ pour un id amont, donc rien ne
    permettait à `vm.restore` de savoir quelle image restaurer (cf. mémoire
    `vm-snapshot-restore-fake-success-bug`). Persisté ici en secret (`image_id`), même motif
    que `serveur_id` sur la VM elle-même et `image_{p.id}` sur `web_backup`."""

    cree_serveurs = True  # une image, purgée par la même marque

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        vm = await depot.obtenir(ctx, travail.cible_id or "")
        entre = travail.entree or {}
        nom = entre.get("nom") or "snapshot"
        sid = await serveur_id(ctx, vm.id, travail)
        p = await pilote_vm(ctx, vm.espaceId)
        p.exiger(v_port.INSTANTANE, "Instantané de machine")
        image_id = await p.instantane(sid, nom, memoire=bool(entre.get("avecMemoire")))
        try:
            taille_go, avec_memoire = await p.details_instantane(sid, image_id)
        except Exception:
            await p.supprimer_instantane(sid, image_id)  # sans fiche, personne ne le retrouverait
            raise
        inst = m.InstantaneVm(
            id=nouvel_id(),
            vmId=vm.id,
            nom=nom,
            cree=maintenant(),
            tailleGo=taille_go,
            avecMemoire=avec_memoire,
            description=entre.get("description"),
        )
        await instantane_depot.creer(ctx, inst, parent_id=vm.id, secrets={"image_id": image_id})


@executeur("vm.hardware")
class ExecuteurVmHardware(Executeur):
    """La fiche ne change qu'une fois l'amont passé : un refus la laisse telle quelle."""

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index != 0:
            return None
        vm = await depot.obtenir(ctx, travail.cible_id or "")
        nics = (travail.entree or {})["nics"]
        await (await pilote_vm(ctx, vm.espaceId)).cartes_reseau(
            await serveur_id(ctx, vm.id, travail), nics
        )
        return f"{nics} carte(s) réseau"

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        nics = (travail.entree or {})["nics"]
        materiel = MATERIEL_DEFAUT.model_copy(update={"nics": nics})
        await depot.modifier(ctx, travail.cible_id or "", {"hardware": materiel.model_dump()})


@executeur("vm.restore")
class ExecuteurVmRestore(Executeur):
    """Jusqu'ici `terminer()` ne posait que le statut `running` : aucun override d'`etape()`,
    donc simulation par défaut de `Executeur` (docs/GUIDE-MODULE.md — « sans exécuteur [réel],
    le travail réussit en simulation ») — un `POST .../instantanes/{id}` rendait déjà 202
    `done` sans qu'aucun code ne touche le serveur amont (cf. mémoire
    `vm-snapshot-restore-fake-success-bug`). Restaure maintenant réellement depuis l'image
    Glance capturée par `vm.snapshot` (`Compute.restaurer()` = `rebuild_server`, partagé avec
    `web.backup.restore`)."""

    async def etape(self, ctx: Contexte, travail: Travail, index: int, nom: str) -> str | None:
        if index == 1:  # « Restaurer les volumes »
            entre = travail.entree or {}
            vm = await depot.obtenir(ctx, travail.cible_id or "")
            inst = await instantane_depot.obtenir(ctx, entre.get("instantaneId") or "")
            try:
                secrets = await instantane_depot.secrets(ctx, inst.id)
            except Exception:  # noqa: BLE001
                secrets = {}
            image_id = secrets.get("image_id")
            if not image_id:
                # Instantané antérieur à ce fix (créé avant que `image_id` soit persisté, ou
                # démo) : aucune image réelle à restaurer — échec explicite plutôt qu'un `done`
                # qui ne restaurerait rien (même garde-fou que `ExecuteurSauvegardeRestore`,
                # mais ici sans issue silencieuse : une VM n'a pas de granularité qui justifie
                # un no-op honnête, il n'y a qu'un instantané entier ou rien).
                raise erreurs.conflit(
                    "Cet instantané n'a pas d'image capturée : recréez-en un pour pouvoir le "
                    "restaurer.",
                    code="instantane_sans_image",
                )
            sid = await serveur_id(ctx, vm.id, travail)
            await (await pilote_vm(ctx, vm.espaceId)).restaurer(sid, image_id)
            return f"Serveur restauré depuis l'image {image_id}"
        return None

    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        vm = await depot.obtenir(ctx, travail.cible_id or "")
        p = await pilote_vm(ctx, vm.espaceId)
        # Nova laisse éteinte une machine qui l'était.
        eteinte = await p.statut(await serveur_id(ctx, vm.id, travail)) == StatutVm.arretee
        await depot.definir_statut(ctx, vm.id, "stopped" if eteinte else "running")


@executeur("vm.delete")
class ExecuteurVmDelete(Executeur):
    async def terminer(self, ctx: Contexte, travail: Travail) -> None:
        sid = await serveur_id(ctx, travail.cible_id or "", travail)
        if sid and sid != (travail.cible_id or ""):
            p = await pilote_de_vm(ctx, travail.cible_id or "")
            # Sur OpenStack, un instantané est une image à part, qui survivrait à sa machine.
            for i in await instantane_depot.tous(ctx, parent_id=travail.cible_id):
                secrets = await instantane_depot.secrets(ctx, i.id)
                if image_id := secrets.get("image_id"):
                    await p.supprimer_instantane(sid, image_id)
                await instantane_depot.supprimer(ctx, i.id, logique=False)
            await p.supprimer(sid)
        await _rendre_ips_publiques(ctx, travail.cible_id or "")
        from synelia.modules.reseau.service import oublier_machine

        # Machine disparue hors du portail : ses volumes ne doivent pas rester attachés à rien.
        from synelia.modules.stockage.service import liberer_volumes

        await liberer_volumes(ctx, travail.cible_id or "")
        await oublier_machine(ctx, await depot.obtenir(ctx, travail.cible_id or ""))
        await depot.supprimer(ctx, travail.cible_id or "", logique=True)


@peupleur
async def demo(session, org: Organisation, admin: Utilisateur) -> None:
    espace_abj = m.EspaceCloud(
        id="espace-demo-abj",
        orgId=org.id,
        code="demo-abj",
        offerId="offre-espace-pro",
        offreNom="Espace Pro",
        site="ABJ",
        cidr="10.20.0.0/16",
        quota=m.Quota(vcpu=64, ramGo=128, stockageTo=4),
        usage=m.Quota(vcpu=0, ramGo=0, stockageTo=0),
        projets=1,
        statut="active",
        createdAt=maintenant(),
        dnsInterne="dns.synelia.cloud",
    )
    session.add(
        Ressource(
            id=espace_abj.id,
            org_id=org.id,
            type="espace",
            nom=espace_abj.code,
            statut=espace_abj.statut,
            donnees=espace_abj.model_dump(mode="json"),
        )
    )
    vms = [
        m.Vm(
            id="vm-demo-web",
            espaceId=espace_abj.id,
            nom="web-01",
            os="ubuntu-24.04",
            vcpu=2,
            ramGo=4,
            diskGo=40,
            ips=[m.Ip(adresse="10.20.1.10", type="privee")],
            statut="running",
            hardware=m.MateielVirtuel(scsiControllers=1, nics=1, usb=False, secureBoot=False),
            site="ABJ",
        ),
        m.Vm(
            id="vm-demo-db",
            espaceId=espace_abj.id,
            nom="db-01",
            os="debian-12",
            vcpu=1,
            ramGo=2,
            diskGo=20,
            ips=[m.Ip(adresse="10.20.1.11", type="privee")],
            statut="running",
            hardware=m.MateielVirtuel(scsiControllers=1, nics=1, usb=False, secureBoot=False),
            site="ABJ",
        ),
    ]
    for vm in vms:
        session.add(
            Ressource(
                id=vm.id,
                org_id=org.id,
                type="vm",
                nom=vm.nom,
                statut=vm.statut,
                parent_id=espace_abj.id,
                donnees=vm.model_dump(mode="json"),
            )
        )
    # Branche OpenStack réel (projet + réseau + AC) si le lab tourne en fournisseur openstack :
    # le peupleur UI n'appelle pas `espace.create`, donc sans ceci `reseau_id`/`projet_id` restent
    # vides et les chemins Real Neutron/Nova voient `tenant_id=None`.
    from synelia_kernel.journal import journal as _journal

    from synelia.modules.espaces.service import assurer_secrets_openstack_espace

    await session.flush()
    try:
        await assurer_secrets_openstack_espace(session, espace_abj.id)
    except Exception as exc:  # noqa: BLE001
        _journal("vms").warning("demo_espace.openstack_echoue", erreur=str(exc))


async def cles_ssh_compte(ctx: Contexte, injecter: bool | None) -> list[str]:
    """Clés publiques du compte créateur, sauf refus explicite (`injecterClesCompte: false`)."""
    uid = ctx.principal.utilisateur_id if ctx.principal else None
    if injecter is False or not uid:
        return []
    u = await ctx.session.get(Utilisateur, uid)
    return [c["publique"] for c in cles_ssh.lister(u.preferences if u else None)]
