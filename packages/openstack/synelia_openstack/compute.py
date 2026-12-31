"""Nova + Glance : gabarits, images, serveurs."""

from __future__ import annotations

import re
from typing import Any

from synelia_kernel.ids import nouvel_id
from synelia_kernel.marque import marque_courante, porte

GABARITS = [
    {
        "id": "s1.small",
        "nom": "S1 Small",
        "vcpu": 1,
        "ramGo": 2,
        "diskGo": 20,
        "famille": "economique",
        "sitesDisponibles": ["ABJ", "GBM"],
    },
    {
        "id": "g1.medium",
        "nom": "G1 Medium",
        "vcpu": 2,
        "ramGo": 4,
        "diskGo": 40,
        "famille": "generique",
        "sitesDisponibles": ["ABJ", "GBM"],
    },
    {
        "id": "g1.large",
        "nom": "G1 Large",
        "vcpu": 4,
        "ramGo": 8,
        "diskGo": 80,
        "famille": "generique",
        "sitesDisponibles": ["ABJ", "GBM"],
    },
    {
        "id": "g1.xlarge",
        "nom": "G1 XLarge",
        "vcpu": 8,
        "ramGo": 16,
        "diskGo": 160,
        "famille": "generique",
        "sitesDisponibles": ["ABJ"],
    },
    {
        "id": "c1.large",
        "nom": "C1 Calcul",
        "vcpu": 8,
        "ramGo": 8,
        "diskGo": 80,
        "famille": "calcul",
        "sitesDisponibles": ["ABJ"],
    },
    {
        "id": "m1.large",
        "nom": "M1 Mémoire",
        "vcpu": 4,
        "ramGo": 32,
        "diskGo": 80,
        "famille": "memoire",
        "sitesDisponibles": ["ABJ"],
    },
    {
        "id": "gpu1.a10",
        "nom": "GPU A10",
        "vcpu": 8,
        "ramGo": 32,
        "diskGo": 200,
        "famille": "gpu",
        "sitesDisponibles": ["ABJ"],
    },
]
IMAGES = [
    {
        "id": "ubuntu-24.04",
        "nom": "Ubuntu Server",
        "famille": "linux",
        "version": "24.04 LTS",
        "architecture": "x86_64",
        "tailleGo": 3,
        "sitesDisponibles": ["ABJ", "GBM"],
        "logicielsPreinstallables": ["docker", "nginx", "postgresql"],
    },
    {
        "id": "debian-12",
        "nom": "Debian",
        "famille": "linux",
        "version": "12",
        "architecture": "x86_64",
        "tailleGo": 2,
        "sitesDisponibles": ["ABJ", "GBM"],
    },
    {
        "id": "rocky-9",
        "nom": "Rocky Linux",
        "famille": "linux",
        "version": "9",
        "architecture": "x86_64",
        "tailleGo": 2,
        "sitesDisponibles": ["ABJ", "GBM"],
    },
    {
        "id": "alma-9",
        "nom": "AlmaLinux",
        "famille": "linux",
        "version": "9",
        "architecture": "x86_64",
        "tailleGo": 2,
        "sitesDisponibles": ["ABJ"],
    },
    {
        "id": "windows-2022",
        "nom": "Windows Server",
        "famille": "windows",
        "version": "2022",
        "architecture": "x86_64",
        "tailleGo": 12,
        "licencePayante": True,
        "coutLicenceMensuel": 25000,
        "sitesDisponibles": ["ABJ"],
    },
    {
        "id": "freebsd-14",
        "nom": "FreeBSD",
        "famille": "bsd",
        "version": "14",
        "architecture": "x86_64",
        "tailleGo": 2,
        "sitesDisponibles": ["ABJ"],
    },
]


class ComputeSimule:
    est_reel = False

    def gabarits(self) -> list[dict[str, Any]]:
        return GABARITS

    def images(self) -> list[dict[str, Any]]:
        return IMAGES

    def creer_serveur(self, **kw: Any) -> dict[str, Any]:
        return {
            "id": f"srv-{nouvel_id()[:8]}",
            "statut": "ACTIVE",
            "ip_privee": f"10.{hash(kw.get('nom', '')) % 250}.0.{hash(kw.get('image_id', '')) % 250 + 2}",
        }

    def assurer_keypair(
        self, nom: str, cle_publique: str, identifiants: dict[str, Any] | None = None
    ) -> str:
        return nom

    def action(self, serveur_id: str, action: str) -> None:
        return None

    def supprimer_serveur(self, serveur_id: str) -> None:
        return None

    def redimensionner(self, serveur_id: str, gabarit_id: str) -> None:
        return None

    def migrer(self, serveur_id: str) -> str:
        return "hote-simule-2"

    def instantane(
        self, serveur_id: str, nom: str, identifiants: dict[str, Any] | None = None
    ) -> str:
        return f"img-{nouvel_id()[:8]}"

    def restaurer(self, serveur_id: str, image_id: str) -> None:
        return None

    def statut_image(self, image_id: str, identifiants: dict[str, Any] | None = None) -> str:
        return "active"

    def taille_image(self, image_id: str) -> float | None:
        return 4.0

    def supprimer_image(self, image_id: str, identifiants: dict[str, Any] | None = None) -> None:
        return None

    def statut_serveur(self, serveur_id: str, identifiants: dict[str, Any] | None = None) -> str:
        return "ACTIVE"

    def ip_privee_serveur(
        self, serveur_id: str, identifiants: dict[str, Any] | None = None
    ) -> str | None:
        return f"10.0.0.{hash(serveur_id) % 250 + 2}"

    def console(self, serveur_id: str) -> str:
        return f"https://console.synelia.cloud/novnc/{serveur_id}?token={nouvel_id()}"

    def journaux(self, serveur_id: str, lignes: int = 20) -> list[str]:
        return [f"[cloud-init] ligne {i} — démarrage nominal" for i in range(1, lignes + 1)]

    def diagnostics(self, serveur_id: str) -> dict[str, Any] | None:
        return None

    def capacite_plateforme(self) -> dict[str, Any] | None:
        """Capacité agrégée réelle du parc d'hyperviseurs Nova — `None` en simulation :
        rien à interroger, l'appelant garde alors ses valeurs de secours."""
        return None


# Nova refuse (409) une action `stop`/`start` quand le serveur est déjà dans l'état visé
# (`InstanceInvalidState`, message « Cannot '<verbe>' instance ... while it is in vm_state
# <etat> ») — cf. `_deja_dans_etat_cible`. Pas d'entrée pour `redemarrage` : un reboot n'a pas
# d'« état déjà atteint » analogue (un 409 dessus signale un vrai conflit, ex. une autre
# opération en cours), donc rien à absorber.
# Deux vocabulaires distincts côté Nova pour le même état : `vm_state` (interne, utilisé dans le
# texte du message d'erreur — « stopped »/« active ») et `status` (façade API, exposé par
# `Server.status` — « SHUTOFF »/« ACTIVE », le même que celui déjà attendu par `wait_for_server`
# plus bas). Les deux tables ci-dessous font chacune la correspondance dans son vocabulaire ;
# la confirmation en direct (`get_server(...).status`) doit être comparée à la bonne.
_VM_STATE_MESSAGE_CIBLE = {"arret": "stopped", "demarrage": "active"}
_STATUT_API_CIBLE = {"arret": "SHUTOFF", "demarrage": "ACTIVE"}


class ComputeOpenStack(ComputeSimule):
    est_reel = True

    def _c(self):  # type: ignore[no-untyped-def]
        from synelia_openstack.fabrique import connexion

        return connexion()

    def gabarits(self) -> list[dict[str, Any]]:
        out = []
        for f in self._c().compute.flavors():
            if not f.is_public:
                # Gabarits privés (ex. l'amphora Octavia) : pas accessibles depuis le
                # projet tenant, Nova rejette la création de serveur avec ce flavor.
                continue
            extra = f.extra_specs or {}
            out.append(
                {
                    "id": f.id,
                    "nom": f.name,
                    "vcpu": f.vcpus,
                    "ramGo": max(1, f.ram // 1024),
                    "diskGo": f.disk,
                    "famille": extra.get("synelia:famille", "generique"),
                }
            )
        return out

    def images(self) -> list[dict[str, Any]]:
        out = []
        for i in self._c().image.images(visibility="public"):
            if "amphora" in (i.tags or []):
                # Image d'appliance interne d'Octavia (load balancer), pas un OS pour un
                # client : Glance la publie en `visibility=public` (convention amont), mais
                # elle est taguée `amphora` — même angle mort que le gabarit `is_public` déjà
                # filtré ci-dessus pour la même raison (constaté en direct : elle apparaissait
                # dans le catalogue images à côté d'ubuntu-24.04).
                continue
            if "-kube-" in (i.name or ""):
                # Image de nœud Magnum/Cluster API : publique elle aussi, et prise à tort pour
                # l'Ubuntu d'une passerelle VPN sur un vrai OpenStack.
                continue
            out.append(
                {
                    "id": i.id,
                    "nom": i.name,
                    "famille": "windows"
                    if "windows" in (i.os_distro or i.name).lower()
                    else "linux",
                    "version": i.os_version or "",
                    "architecture": i.architecture or "x86_64",
                    "tailleGo": max(1, (i.size or 0) // 2**30),
                }
            )
        return out

    def _connexion_pour(self, identifiants: dict[str, Any] | None):  # type: ignore[no-untyped-def]
        ident = identifiants or {}
        if ident.get("application_credential_id"):
            from synelia_openstack.fabrique import connexion_avec

            return connexion_avec(
                ident["application_credential_id"], ident["application_credential_secret"]
            )
        return self._c()

    def creer_serveur(self, **kw: Any) -> dict[str, Any]:
        c = self._connexion_pour(kw.get("identifiants"))
        params: dict[str, Any] = {
            "name": kw["nom"],
            "image_id": kw["image_id"],
            "flavor_id": kw["gabarit_id"],
            "networks": [{"uuid": kw["reseau_id"]}] if kw.get("reseau_id") else "auto",
            "metadata": {
                "synelia_org": str(kw.get("org_id") or ""),
                "synelia_espace": str(kw.get("espace_id") or ""),
            },
        }
        if marque := marque_courante.get():
            params["metadata"]["synelia_travail"] = marque
        if kw.get("cle_ssh"):
            params["key_name"] = kw["cle_ssh"]
        if kw.get("cloud_init"):
            # Nova exige que `user_data` soit du Base64 côté client (openstacksdk ne l'encode
            # pas lui-même, contrairement au CLI `openstack server create --user-data`) : sans
            # cet encodage la valeur est silencieusement perdue (aucune erreur, mais l'instance
            # démarre sans cloud-init).
            import base64

            params["user_data"] = base64.b64encode(kw["cloud_init"].encode()).decode()
        if kw.get("groupes_securite"):
            # Par identifiant : deux groupes d'un projet peuvent porter le même nom, et Nova
            # refuse alors la création. Un groupe supprimé entre-temps ne la fait pas échouer.
            ids = [
                grp.id
                for gid in kw["groupes_securite"]
                if (grp := c.network.find_security_group(gid, ignore_missing=True))
            ]
            if ids:
                params["security_groups"] = [{"name": i} for i in ids]
        s = c.compute.create_server(**params)
        try:
            s = c.compute.wait_for_server(s, wait=600)
        except Exception as exc:
            from synelia_openstack.erreurs import traduire

            # Nova a accepté la création mais le build a échoué avant que l'appelant ait pu
            # persister `serveur_id` (ex. `NoValidHost` : mis en ERROR immédiatement, jamais
            # schedulé) — sans nettoyage ici, cette instance reste orpheline pour toujours,
            # introuvable par la suite puisqu'aucun identifiant n'a été enregistré côté
            # application pour la retrouver. On la supprime nous-mêmes, avec la même
            # connexion que celle qui l'a créée (le bon projet OpenStack, ex. Espace Cloud
            # scellé par application credential), avant de relayer l'erreur d'origine.
            detail = str(exc)
            try:
                failed = c.compute.get_server(s.id)
                fault = getattr(failed, "fault", None) or {}
                if isinstance(fault, dict) and fault.get("message"):
                    detail = f"{detail} — {fault['message']}"
            except Exception:  # noqa: BLE001, S110 — détail de diagnostic best-effort, pas bloquant
                pass
            try:
                c.compute.delete_server(s.id, ignore_missing=True)
                c.compute.wait_for_delete(c.compute.get_server(s.id), wait=120)
            except Exception:  # noqa: BLE001, S110 — best effort, l'erreur d'origine prime
                pass
            from synelia_kernel import erreurs as _e

            if isinstance(exc, _e.AppError):
                raise
            raise traduire(Exception(detail), "Machine virtuelle") from None
        ip = next(
            (
                a["addr"]
                for nets in (s.addresses or {}).values()
                for a in nets
                if a.get("version") == 4
            ),
            None,
        )
        return {"id": s.id, "statut": s.status, "ip_privee": ip}

    def assurer_keypair(
        self, nom: str, cle_publique: str, identifiants: dict[str, Any] | None = None
    ) -> str:
        """Importe la clé publique donnée comme keypair Nova `nom`, si elle n'existe pas déjà
        (idempotent : appelé à chaque création d'hébergement, une seule fois réellement créé
        côté Nova). On importe une clé déjà générée par nous — jamais celle générée par Nova
        elle-même (qui ne renvoie la clé privée qu'une fois, à la création). Le keypair Nova
        est scellé à un projet/utilisateur : il doit être créé avec la **même** connexion
        (`identifiants` — l'application credential de la zone VPS) que celle qui créera le
        serveur, sinon Nova répond `Invalid key_name provided` (keypair invisible depuis le
        projet du serveur, alors qu'il existe bien ailleurs — vu en direct sur le lab)."""
        c = self._connexion_pour(identifiants)
        existante = c.compute.find_keypair(nom, ignore_missing=True)
        if existante is None:
            c.compute.create_keypair(name=nom, public_key=cle_publique)
        return nom

    def _deja_dans_etat_cible(self, exc: Exception, action: str, c, serveur_id: str) -> bool:  # type: ignore[no-untyped-def]
        """Un `stop`/`start` peut échouer 409 alors que le serveur est déjà dans l'état visé —
        dérive DB/Nova (coupure lab avec redémarrage des invités, arrêt fait hors plateforme,
        travail antérieur retombé sans mettre à jour le statut…) constatée en direct (`vm.power.
        stop` sur une VM déjà `SHUTOFF` : 409 `Cannot 'stop' instance ... while it is in
        vm_state stopped`). Ce n'est un succès de fait que si (a) c'est bien ce conflit précis
        (message Nova `InstanceInvalidState` mentionnant l'état visé par CETTE action, pas un
        409 générique — une vraie collision, ex. une autre opération en cours, garde un message
        différent et continue de remonter), et (b) une relecture Nova fraîche confirme l'état
        réel — on ne se fie pas qu'au texte du message, dont le format peut varier selon la
        version Nova."""
        vm_state_cible = _VM_STATE_MESSAGE_CIBLE.get(action)
        if vm_state_cible is None or type(exc).__name__ != "ConflictException":
            return False
        if not re.search(rf"while it is in vm_state {vm_state_cible}\b", str(exc), re.IGNORECASE):
            return False
        srv = c.compute.get_server(serveur_id)
        return str(srv.status).upper() == _STATUT_API_CIBLE[action]

    def action(self, serveur_id: str, action: str) -> None:
        from synelia_openstack.erreurs import traduire

        c = self._c()
        try:
            if action == "arret":
                c.compute.stop_server(serveur_id)
                c.compute.wait_for_server(
                    c.compute.get_server(serveur_id), status="SHUTOFF", wait=300
                )
            elif action == "demarrage":
                c.compute.start_server(serveur_id)
                c.compute.wait_for_server(
                    c.compute.get_server(serveur_id), status="ACTIVE", wait=300
                )
            elif action == "redemarrage":
                c.compute.reboot_server(serveur_id, "SOFT")
                c.compute.wait_for_server(
                    c.compute.get_server(serveur_id), status="ACTIVE", wait=300
                )
            else:
                msg = f"Action inconnue : {action}."
                raise ValueError(msg)
        except Exception as exc:
            from synelia_kernel import erreurs as _e

            if isinstance(exc, _e.AppError):
                raise
            if self._deja_dans_etat_cible(exc, action, c, serveur_id):
                # Déjà dans l'état visé côté Nova : succès de fait, pas un échec à remonter
                # (même motif que `supprimer_serveur` — `NotFound` = déjà supprimé = succès).
                return
            raise traduire(exc, "Machine virtuelle") from None

    def supprimer_serveur(self, serveur_id: str) -> None:
        # `delete_server(ignore_missing=True)` seul ne confirme que l'acceptation de la
        # requête par Nova, pas la disparition réelle de l'instance : un serveur déjà en
        # ERROR (jamais schedulé, hyperviseur injoignable, etc.) peut accepter le DELETE
        # sans jamais être réellement supprimé — l'appelant marquerait alors la suppression
        # « ok » alors que la VM (et sa facturation) survit. On attend donc explicitement
        # sa disparition avant de rendre la main.
        from synelia_openstack.erreurs import traduire

        c = self._c()
        try:
            c.compute.delete_server(serveur_id, ignore_missing=True)
            c.compute.wait_for_delete(c.compute.get_server(serveur_id), wait=120)
        except Exception as exc:
            from synelia_kernel import erreurs as _e

            if isinstance(exc, _e.AppError):
                raise
            if "NotFound" in type(exc).__name__:
                # Couvre `ResourceNotFound` (helpers `find_*`) et `NotFoundException` (`get_*`
                # direct, ex. lors d'une reprise de travail qui rejoue cette étape après un
                # premier passage déjà réussi — la VM n'existe alors plus du tout, ce qui est
                # justement le succès recherché, pas un échec).
                return
            raise traduire(exc, "Machine virtuelle") from None

    def supprimer_marques(self, marque: str, projet_id: str | None = None) -> None:
        """Supprime les serveurs et les images nés sous cette marque (`synelia_kernel.marque`). Nova ne filtre
        pas sur les métadonnées : on relit celles du projet, ou de tous s'il est inconnu."""
        from synelia_openstack.erreurs import traduire

        try:
            c = self._c()
            # Le projet de la plateforme aussi : `essayer_image` y crée ses serveurs.
            filtres = (
                [{"project_id": p} for p in dict.fromkeys((projet_id, c.current_project_id))]
                if projet_id
                else [{}]
            )
            serveurs = [s for f in filtres for s in c.compute.servers(all_projects=True, **f)]
        except Exception as exc:
            raise traduire(exc, "Machine virtuelle") from None
        for s in serveurs:
            if porte((s.metadata or {}).get("synelia_travail"), marque):
                self.supprimer_serveur(s.id)
        for i in list(c.image.images()):
            if porte((i.properties or {}).get("synelia_travail"), marque):
                c.image.delete_image(i.id, ignore_missing=True)

    def redimensionner(self, serveur_id: str, gabarit_id: str) -> None:
        """Nova accepte la demande avant de chercher un hôte ; faute de place, la machine revient à
        son état de départ sans autre signe."""
        import time

        from synelia_kernel import erreurs

        from synelia_openstack.erreurs import traduire

        c = self._c()

        def quitter(statut: str, delai_s: int) -> str:
            fin = time.monotonic() + delai_s
            while (vu := str(c.compute.get_server(serveur_id).status)) == statut:
                if time.monotonic() > fin:
                    break
                time.sleep(2)
            return vu

        try:
            c.compute.resize_server(serveur_id, gabarit_id)
            vu = quitter("RESIZE", 1800)
            if vu == "VERIFY_RESIZE":
                c.compute.confirm_server_resize(serveur_id)
                quitter("VERIFY_RESIZE", 120)
                return
        except Exception as exc:
            raise traduire(exc, "Machine virtuelle") from None
        raise erreurs.amont_indisponible(
            "nova",
            "Le redimensionnement n'a pas abouti : aucun hôte n'a la place pour cette taille. "
            f"La machine garde la sienne (état {vu}).",
        )

    def migrer(self, serveur_id: str) -> str:
        """Migration à chaud ; rend l'hôte d'arrivée, choisi par l'ordonnanceur de Nova. Nova
        accepte la demande avant de la vérifier, et la machine reste `ACTIVE` si elle échoue :
        seul l'état de la migration dit si le déplacement a eu lieu."""
        import time

        from synelia_kernel import erreurs

        from synelia_openstack.erreurs import traduire

        c = self._c()

        def migrations() -> list[Any]:
            return list(c.compute.migrations(server_id=serveur_id, migration_type="live-migration"))

        try:
            if len(list(c.compute.hypervisors())) < 2:
                raise erreurs.amont_indisponible(
                    "nova", "Aucun autre hôte n'est disponible pour une migration à chaud."
                )
            deja = {m.id for m in migrations()}
            c.compute.live_migrate_server(serveur_id, block_migration="auto")
            fin = time.monotonic() + 600
            while time.monotonic() < fin:
                m = next((m for m in migrations() if m.id not in deja), None)
                if m and m.status == "completed":
                    return str(m.dest_compute)
                # Sans hôte valide, Nova peut rendre la machine sans ouvrir de migration.
                if m and m.status in ("error", "failed", "cancelled"):
                    break
                time.sleep(2)
        except Exception as exc:
            if isinstance(exc, erreurs.AppError):
                raise
            raise traduire(exc, "Machine virtuelle") from None
        raise erreurs.amont_indisponible(
            "nova", "La migration à chaud n'a pas abouti : la machine reste sur son hôte."
        )

    def instantane(
        self, serveur_id: str, nom: str, identifiants: dict[str, Any] | None = None
    ) -> str:
        """L'image appartient au projet de la connexion : avec les `identifiants` de l'Espace,
        un serveur du même Espace peut en naître."""
        import time

        from keystoneauth1.exceptions import RetriableConnectionFailure
        from openstack.exceptions import NotFoundException
        from synelia_kernel import erreurs

        c = self._connexion_pour(identifiants)
        image_id = c.compute.get_server(serveur_id).create_image(
            # Toujours posée : l'image hérite sinon des propriétés de celle du serveur.
            c.compute,
            nom,
            metadata={"synelia_travail": marque_courante.get() or ""},
        )
        fin = time.monotonic() + 3600
        statut = "queued"
        while statut in ("queued", "saving", "importing") and time.monotonic() < fin:
            time.sleep(3)
            try:
                statut = c.image.get_image(image_id).status
            except RetriableConnectionFailure:
                # Glance occupé à recevoir l'image peut tarder à répondre : la copie continue.
                continue
            except NotFoundException:  # Nova retire l'image quand la capture échoue
                statut = "absente"
        if statut != "active":
            c.image.delete_image(image_id, ignore_missing=True)
            raise erreurs.amont_indisponible(
                "glance", f"L'instantané n'a pas abouti (image « {statut} »)."
            )
        return image_id

    def taille_image_go(self, image_id: str) -> float:
        """Taille réelle de l'image dans Glance, en Go."""
        return round((self._c().image.get_image(image_id).size or 0) / 2**30, 2)

    def cartes_reseau(self, serveur_id: str, nombre: int) -> None:
        """Porte le serveur à `nombre` interfaces sur son réseau privé. Les nouvelles prennent
        les groupes de sécurité de la carte principale (Nova poserait le groupe `default`).
        Jamais retirées : la carte principale et celle qui porte une IP publique."""
        from synelia_kernel import erreurs

        from synelia_openstack.erreurs import traduire

        c = self._c()
        try:
            cartes = list(c.compute.server_interfaces(serveur_id))
            if not cartes:
                raise erreurs.amont_indisponible("nova", "La machine n'a aucune carte réseau.")
            # L'ordre de `os-interface` n'est pas celui de l'attachement ; `addresses` l'est.
            ip = self.ip_privee_serveur(serveur_id)
            principale = next(
                (k for k in cartes if any(f["ip_address"] == ip for f in k.fixed_ips or [])),
                cartes[0],
            )
            if nombre > len(cartes):
                for _ in range(nombre - len(cartes)):
                    c.compute.create_server_interface(serveur_id, net_id=principale.net_id)
                groupes = c.network.get_port(principale.port_id).security_group_ids
                for port in list(c.network.ports(device_id=serveur_id)):
                    if port.id != principale.port_id:
                        c.network.update_port(port.id, security_group_ids=groupes)
            elif nombre < len(cartes):
                libres = [
                    k.port_id
                    for k in cartes
                    if k is not principale and not list(c.network.ips(port_id=k.port_id))
                ]
                retirees = set(libres[: len(cartes) - nombre])
                if len(retirees) < len(cartes) - nombre:
                    raise erreurs.conflit(
                        "Une carte porte une IP publique : détachez-la avant.", "carte_occupee"
                    )
                for port_id in retirees:
                    c.compute.delete_server_interface(port_id, server=serveur_id)
                self._attendre_retrait(c, serveur_id, retirees)
        except erreurs.AppError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise traduire(exc, "Machine virtuelle") from None

    def _attendre_retrait(self, c, serveur_id: str, ports: set[str], delai_s: float = 120) -> None:  # type: ignore[no-untyped-def]
        """Nova accepte le retrait (202) puis l'exécute : on ne l'annonce qu'une fois fait."""
        import time

        from synelia_kernel import erreurs

        fin = time.monotonic() + delai_s
        while ports & {k.port_id for k in c.compute.server_interfaces(serveur_id)}:
            if time.monotonic() > fin:
                raise erreurs.amont_indisponible("nova", "Retrait de carte réseau non terminé.")
            time.sleep(2)

    def restaurer(self, serveur_id: str, image_id: str) -> None:
        """Restaure `serveur_id` depuis l'instantané Glance `image_id` (`rebuild_server`) —
        remplace le disque du serveur en place, sans en recréer un nouveau (IP, volumes de
        données et association réseau inchangés)."""
        from synelia_openstack.erreurs import traduire

        c = self._c()
        try:
            # Nova rend éteinte une machine qui l'était : attendre `ACTIVE` n'aboutirait pas.
            eteinte = str(c.compute.get_server(serveur_id).status).upper() == "SHUTOFF"
            c.compute.rebuild_server(serveur_id, image_id)
            c.compute.wait_for_server(
                c.compute.get_server(serveur_id),
                status="SHUTOFF" if eteinte else "ACTIVE",
                wait=600,
            )
        except Exception as exc:
            from synelia_kernel import erreurs as _e

            if isinstance(exc, _e.AppError):
                raise
            raise traduire(exc, "Machine virtuelle") from None

    def statut_image(self, image_id: str, identifiants: dict[str, Any] | None = None) -> str:
        """Statut Glance réel de l'image : `active` seulement si le snapshot est réellement
        restaurable — `queued`/`saving` (encore en cours), `killed`/`deleted` (perdue),
        `absente` si Glance ne la connaît plus du tout (purge de rétention, suppression)."""
        c = self._connexion_pour(identifiants)
        img = c.image.find_image(image_id, ignore_missing=True)
        return str(img.status) if img else "absente"

    def taille_image(self, image_id: str) -> float | None:
        """Taille Glance en Go ; `None` quand Glance n'en donne pas (serveur démarré sur volume :
        son image ne fait que pointer vers des instantanés Cinder)."""
        img = self._c().image.find_image(image_id, ignore_missing=True)
        return round(img.size / 1e9, 1) if img and img.size else None

    def essayer_image(self, serveur_id: str, image_id: str) -> bool:
        """Démarre `image_id` dans un serveur temporaire sans réseau, au gabarit de
        `serveur_id`, puis le supprime. Vrai si la console atteint une invite de connexion ;
        faux si le serveur tourne sans qu'elle en montre une (Windows, console muette).

        En admin, comme l'instantané lui-même : ni le quota ni la liste de serveurs de l'Espace
        n'en portent la trace."""
        import time

        from synelia_openstack.erreurs import traduire

        c = self._c()
        essai = None
        try:
            f = c.compute.get_server(serveur_id).flavor
            # Nova ≥ 2.47 décrit le gabarit sans son id, mais avec son nom.
            nom = getattr(f, "original_name", None) or f.id
            essai = c.compute.create_server(
                name=f"essai-reprise-{serveur_id[:8]}",
                image_id=image_id,
                flavor_id=c.compute.find_flavor(nom, ignore_missing=False).id,
                networks="none",
                metadata={"synelia_travail": marque_courante.get() or ""},
            )
            c.compute.wait_for_server(essai, wait=600)
            fin = time.monotonic() + 600  # cloud-init sans réseau attend longtemps
            vivante = False
            while not vivante and time.monotonic() < fin:
                vivante = any("login:" in ligne for ligne in self.journaux(essai.id, 50))
                if not vivante:
                    time.sleep(10)
        except Exception as exc:
            from synelia_kernel import erreurs as _e

            if essai is not None:
                try:
                    self.supprimer_serveur(essai.id)
                except Exception:  # noqa: BLE001, S110 — l'erreur d'origine prime ; l'appelant purge
                    pass
            if isinstance(exc, _e.AppError):
                raise
            raise traduire(exc, "Machine virtuelle") from None
        self.supprimer_serveur(essai.id)
        return vivante

    def supprimer_image(self, image_id: str, identifiants: dict[str, Any] | None = None) -> None:
        """Supprime réellement l'image Glance d'un instantané — sans cet appel, `DELETE
        .../instantanes/{id}` ne retirait que la ligne DB (constaté en direct : l'image Glance
        d'un snapshot supprimé depuis l'interface restait `active`, capacité jamais rendue au
        cluster). `ignore_missing=True` : une image déjà purgée (politique de rétention Glance,
        ou double-suppression après une reprise de travail) est déjà le résultat recherché, pas
        un échec."""
        self._connexion_pour(identifiants).image.delete_image(image_id, ignore_missing=True)

    def statut_serveur(self, serveur_id: str, identifiants: dict[str, Any] | None = None) -> str:
        """Statut Nova réel du serveur — `absente` si Nova ne le connaît plus du tout (supprimé
        hors bande, ex. nettoyage manuel du lab) : permet d'échouer vite et clairement plutôt
        que de tenter un SSH sur une IP dont la VM n'existe plus (`Connection timed out`, ~20 s,
        avant de comprendre que la VM a disparu — vécu en direct sur un hébergement orphelin)."""
        c = self._connexion_pour(identifiants)
        srv = c.compute.find_server(serveur_id, ignore_missing=True)
        return str(srv.status) if srv else "absente"

    def ip_privee_serveur(
        self, serveur_id: str, identifiants: dict[str, Any] | None = None
    ) -> str | None:
        c = self._connexion_pour(identifiants)
        srv = c.compute.find_server(serveur_id, ignore_missing=True)
        if not srv:
            return None
        return next(
            (
                a["addr"]
                for nets in (srv.addresses or {}).values()
                for a in nets
                if a.get("version") == 4
            ),
            None,
        )

    def console(self, serveur_id: str) -> str:
        """L'adresse noVNC donnée par Nova. Celle de l'OpenStack du processus n'est joignable que
        de son réseau : on y met l'hôte public (`os_console_hote`), jamais autre chose, le `token`
        cassant s'il est altéré. Un OpenStack déclaré publie la sienne (`novncproxy_base_url`)."""
        from urllib.parse import urlsplit, urlunsplit

        from synelia_kernel.config import reglages

        from synelia_openstack.fabrique import cible_visee

        brute = self._c().compute.create_console(serveur_id, console_type="novnc")["url"]
        hote = reglages().os_console_hote if cible_visee() is None else ""
        if not hote:
            return brute
        return urlunsplit(urlsplit(brute)._replace(scheme="https", netloc=hote))

    def journaux(self, serveur_id: str, lignes: int = 20) -> list[str]:
        from synelia_openstack.erreurs import traduire

        try:
            sortie = self._c().compute.get_server_console_output(serveur_id, length=lignes)
        except Exception as exc:
            from synelia_kernel import erreurs as _e

            if isinstance(exc, _e.AppError):
                raise
            raise traduire(exc, "Machine virtuelle") from None
        return ((sortie or {}).get("output") or "").splitlines()

    def diagnostics(self, serveur_id: str) -> dict[str, Any] | None:
        """Diagnostics bruts de l'hyperviseur (`GET /servers/{id}/diagnostics`) : compteurs
        cumulés de temps CPU, mémoire et E/S disque/réseau directement depuis libvirt/QEMU —
        pas la forme structurée (`>= microversion 2.48`), le pilote libvirt de ce lab répond
        toujours l'ancien dict à plat (`cpuN_time`, `memory-*`, `vdX_read`/`write`,
        `<tap>_rx`/`tx`), vérifié en direct. `None` si le serveur n'est pas actif (Nova répond
        409 hors `ACTIVE`) ou a disparu (404) : pas une exception qui casserait la tuile pour
        une VM éteinte, la même politique que `statut_serveur`."""
        try:
            r = self._c().compute.get(f"/servers/{serveur_id}/diagnostics")
            r.raise_for_status()
        except Exception:  # noqa: BLE001 — VM éteinte/absente : dégradé, pas une panne
            return None
        return dict(r.json())

    def capacite_plateforme(self) -> dict[str, Any] | None:
        """Capacité agrégée réelle du parc d'hyperviseurs Nova (`/os-hypervisors/statistics`) :
        depuis la microversion 2.88 le détail par hyperviseur ne renvoie plus vcpus/mémoire
        (remplacés par l'API Placement), mais l'agrégat de statistiques reste exposé et donne
        la vraie capacité du lab (jamais les capacités figées d'un jeu de données de départ)."""
        r = self._c().compute.get("/os-hypervisors/statistics")
        r.raise_for_status()
        s = r.json()["hypervisor_statistics"]
        return {
            "hosts": int(s["count"]),
            "vcpu": int(s["vcpus"]),
            "ramGo": max(1, round(s["memory_mb"] / 1024)),
            "stockageTo": round(s["local_gb"] / 1024, 3),
        }
