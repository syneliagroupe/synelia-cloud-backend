"""Charges de travail Kubernetes (namespaces/déploiements) sur le cluster Magnum du PaaS.

Même motif `Simule`/`Reel` que partout ailleurs dans `synelia_openstack`. Le réel ne
construit un `kubernetes.client.ApiClient` qu'à la demande, à partir d'un kubeconfig
assemblé nous-mêmes — jamais de fichier kubeconfig persistant sur disque.

Cette version Magnum (driver `magnum_cluster_api`) n'expose PAS de route
`GET /clusters/{id}/config` (contrairement à ce qu'un commentaire précédent supposait par
analogie avec `openstack coe cluster config` : ce sous-commande construit en réalité le
kubeconfig côté client, elle n'appelle aucune route dédiée côté serveur — vérifié par
inspection du contrôleur Pecan de Magnum, seules `/certificates` et `/clusters/{id}`
existent). On reproduit donc la même mécanique que le client OpenStack officiel :
`GET /clusters/{id}` pour l'adresse de l'API, `GET /certificates/{id}` pour le certificat
de la CA, puis une CSR générée localement signée via `POST /certificates` pour obtenir un
certificat client (`O=system:masters`, autorisé admin par le CA Kubernetes de kubeadm).

Le cluster ciblé est désigné par la variable d'environnement `SYNELIA_PAAS_CLUSTER_ID`
(id du cluster côté Magnum), lue à chaque appel : ce module ne modélise volontairement
qu'un seul cluster PaaS pour cette itération.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Callable
from typing import Any

from synelia_kernel import erreurs

ENV_CLUSTER_ID = "SYNELIA_PAAS_CLUSTER_ID"
ENV_KUBECONFIG_PATH = "SYNELIA_PAAS_KUBECONFIG_PATH"
ENV_OBSERVABILITE_NAMESPACE = "SYNELIA_OBSERVABILITE_NAMESPACE"

_GROUPE_VMRULE = "operator.victoriametrics.com"
_VERSION_VMRULE = "v1beta1"
_PLURIEL_VMRULE = "vmrules"

# kubeconfig assemblé (CA + certificat client signé) mis en cache par cluster : chaque appel
# à `_kubeconfig` fait deux allers-retours vers Magnum (`GET`/`POST /certificates`) qui, sur ce
# lab, transitent par une RPC magnum-conductor + Barbican intermittente (cf. `_avec_reprises`).
# Un composant applique généralement plusieurs opérations (namespace, déploiement, service) à la
# suite : sans cache, chacune redemande un tout nouveau certificat client, ce qui multiplie
# inutilement l'exposition à cette lenteur. Le certificat signé reste valide plusieurs années
# côté Magnum, donc le cache vit pour la durée du processus (pas de TTL : un changement de
# cluster désigné en cours de vie du processus impose un redémarrage, comme pour les autres
# connexions mises en cache de `synelia_openstack.fabrique`).
_KUBECONFIG_CACHE: dict[str, dict[str, Any]] = {}


def _avec_reprises[T](appel: Callable[[], T], *, tentatives: int = 3) -> T:
    """Ré-essaie un appel Magnum sujet à des échecs 502/504 intermittents (RPC + Barbican).

    Observé sur ce lab : `GET`/`POST /certificates` (RPC magnum-api -> magnum-conductor,
    puis Barbican) échoue par intermittence après ~60s d'attente, y compris deux appels
    identiques consécutifs sans rien changer côté appelant — puis repasse en ~1s. Ce n'est
    pas propre à un chemin réseau particulier (constaté aussi bien en direct sur l'hôte que
    depuis le conteneur), donc pas quelque chose que cet appelant peut corriger autrement
    qu'en retentant.
    """
    derniere_exception: Exception | None = None
    for tentative in range(1, tentatives + 1):
        try:
            return appel()
        except Exception as exc:  # noqa: BLE001 — relayé si toutes les tentatives échouent
            derniere_exception = exc
            if tentative < tentatives:
                time.sleep(2)
    assert derniere_exception is not None
    raise derniere_exception


def _attendre_disparition(lire: Callable[[], Any], *, attente_s: float = 60.0) -> None:
    """Attend la disparition réelle d'une ressource K8s après un DELETE.

    Même raison que `ComputeOpenStack.supprimer_serveur`/`BlockStorageOpenStack.supprimer` :
    l'API Kubernetes accepte un DELETE avant même que la ressource ait fini de se terminer
    (finalizers, terminaison de pods...) — sans attendre sa disparition effective, l'appelant
    marquerait la suppression « ok » alors que la ressource (et sa charge) survit encore.
    """
    from kubernetes import client as k8s_client

    debut = time.monotonic()
    while time.monotonic() - debut < attente_s:
        try:
            lire()
        except k8s_client.exceptions.ApiException as exc:
            if exc.status == 404:
                return
            raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc
        time.sleep(2)
    raise erreurs.amont_indisponible(
        "kubernetes", "La ressource n'a pas disparu dans le délai imparti après suppression."
    )


# Étiquettes des pods d'où le collecteur de journaux tire les champs `org` et `ressource` que lit
# `victoria.extrait_logs` (docs/runbooks/journaux.md).
ETIQUETTE_ORG = "synelia.cloud/org"
ETIQUETTE_RESSOURCE = "synelia.cloud/ressource"


class K8sWorkloadSimule:
    """Aucun cluster réel : simule namespaces et déploiements, instantanément."""

    est_reel = False

    def creer_namespace(self, nom: str) -> None:
        return None

    def supprimer_namespace(self, nom: str) -> None:
        return None

    def appliquer_deployment(
        self,
        namespace: str,
        nom: str,
        image: str,
        *,
        replicas: int = 1,
        env: dict[str, str] | None = None,
        ports: list[int] | None = None,
        cpu: float | None = None,
        ram_mo: int | None = None,
        sonde_port: int | None = None,
        toujours_tirer: bool = False,
        volumes: list[str] | None = None,
        disque_go: int = 10,
        lancement: list[str] | None = None,
        gid: int | None = None,
        planification: str | None = None,
        etiquettes: dict[str, str] | None = None,
    ) -> None:
        return None

    def attendre_deployment(self, namespace: str, nom: str, attente_s: float = 300.0) -> str | None:
        return None

    def journaux(self, namespace: str, nom: str, lignes: int) -> str:
        return ""

    def etat_cron(self, namespace: str, nom: str) -> dict[str, Any]:
        return {"horaire": None, "debut": None, "fin": None, "code": None}

    def executer_cron(self, namespace: str, nom: str, attente_s: float) -> None:
        return None

    def executer_tache(
        self,
        namespace: str,
        nom: str,
        image: str,
        commande: list[str],
        env: dict[str, str],
        *,
        montage: str,
        disque_go: int,
        attente_s: float,
    ) -> str:
        return ""

    def supprimer_deployment(self, namespace: str, nom: str) -> None:
        return None

    def exposer_service(self, namespace: str, nom: str, port: int) -> str:
        return "192.0.2.10"

    def supprimer_regle_alerte(self, regle_id: str) -> None:
        return None


class K8sWorkloadReel(K8sWorkloadSimule):
    """`kubernetes-client` vers le cluster Magnum désigné par `SYNELIA_PAAS_CLUSTER_ID`."""

    est_reel = True

    def _cluster_id(self) -> str:
        cluster_id = os.environ.get(ENV_CLUSTER_ID)
        if not cluster_id:
            raise erreurs.amont_indisponible(
                "kubernetes", f"{ENV_CLUSTER_ID} non configuré : aucun cluster PaaS ciblé."
            )
        return cluster_id

    def _kubeconfig(self, cluster_id: str) -> dict[str, Any]:
        if cluster_id not in _KUBECONFIG_CACHE:
            path = os.environ.get(ENV_KUBECONFIG_PATH)
            if path and cluster_id == self._cluster_id():
                try:
                    import yaml

                    with open(path, encoding="utf-8") as f:
                        doc = yaml.safe_load(f)
                    if isinstance(doc, dict) and doc.get("kind") == "Config":
                        _KUBECONFIG_CACHE[cluster_id] = doc
                    else:
                        _KUBECONFIG_CACHE[cluster_id] = self._construire_kubeconfig(cluster_id)
                except OSError:
                    _KUBECONFIG_CACHE[cluster_id] = self._construire_kubeconfig(cluster_id)
            else:
                _KUBECONFIG_CACHE[cluster_id] = self._construire_kubeconfig(cluster_id)
        return _KUBECONFIG_CACHE[cluster_id]

    def _construire_kubeconfig(self, cluster_id: str) -> dict[str, Any]:
        import base64

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        from synelia_openstack.erreurs import traduire
        from synelia_openstack.fabrique import connexion_magnum

        # `/certificates` (RPC conductor + Barbican) : utiliser la même connexion que Magnum
        # (mot de passe admin si configuré, sinon l'AC plateforme).
        c = connexion_magnum()
        cim = c.container_infrastructure_management
        cluster = cim.get_cluster(cluster_id)
        stack_id = getattr(cluster, "stack_id", None)
        try:
            # Le certificat CA et la signature de CSR passent par une RPC magnum-api ->
            # magnum-conductor puis par Barbican : sur ce lab, ce chemin échoue par
            # intermittence (504/502 après ~60s, y compris en direct sur l'hôte, hors de tout
            # problème réseau côté appelant) — quelques tentatives suffisent presque toujours
            # à obtenir une réponse rapide.
            ca = _avec_reprises(lambda: cim.get_cluster_certificate(cluster_id))
            adresse_api = cluster.api_address or self._adresse_api_repli(c, cluster)

            cle = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            csr = (
                x509.CertificateSigningRequestBuilder()
                .subject_name(
                    x509.Name(
                        [
                            x509.NameAttribute(NameOID.COMMON_NAME, "synelia-paas"),
                            # Requis pour que kubeadm/le CA Kubernetes autorise ce certificat
                            # client en tant qu'admin (groupe RBAC `system:masters`).
                            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "system:masters"),
                        ]
                    )
                )
                .sign(cle, hashes.SHA256())
            )
            signe = _avec_reprises(
                lambda: cim.create_cluster_certificate(
                    cluster_uuid=cluster_id,
                    csr=csr.public_bytes(serialization.Encoding.PEM).decode(),
                )
            )
        except Exception as exc:  # noqa: BLE001 — repli CAPI ou `424`
            if stack_id:
                from synelia_openstack.capi_kubeconfig import kubeconfig_depuis_capi

                try:
                    return kubeconfig_depuis_capi(str(stack_id))
                except Exception:  # noqa: S110 — repli CAPI best-effort, l'erreur Magnum d'origine prime
                    pass
            raise traduire(exc, "cluster PaaS") from None
        cle_pem = cle.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()

        def b64(texte: str) -> str:
            return base64.b64encode(texte.encode()).decode()

        return {
            "apiVersion": "v1",
            "kind": "Config",
            "clusters": [
                {
                    "name": cluster_id,
                    "cluster": {
                        "server": adresse_api,
                        "certificate-authority-data": b64(ca.pem),
                    },
                }
            ],
            "users": [
                {
                    "name": "synelia-paas",
                    "user": {
                        "client-certificate-data": b64(signe.pem),
                        "client-key-data": b64(cle_pem),
                    },
                }
            ],
            "contexts": [
                {
                    "name": "defaut",
                    "context": {"cluster": cluster_id, "user": "synelia-paas"},
                }
            ],
            "current-context": "defaut",
        }

    def _adresse_api_repli(self, c: Any, cluster: Any) -> str:
        """`cluster.api_address` de secours : synchronisation Magnum incomplète pour ce cluster.

        Pour un cluster piloté par le driver `magnum_cluster_api` (CAPI), Magnum lui-même
        renseigne `api_address` via sa tâche périodique de synchronisation de statut — sur ce
        lab, cette tâche échoue pour des raisons indépendantes (webhook CAPI/verrou), si bien
        que le champ reste `None` même quand le cluster Kubernetes sous-jacent est parfaitement
        opérationnel. On retrouve la même adresse en interrogeant nous-mêmes le load-balancer
        Octavia du kube-apiserver (nommé par convention CAPI) et sa flottante éventuelle —
        exactement ce que Magnum aurait fini par renseigner.
        """
        nom_lb = f"k8s-clusterapi-cluster-magnum-system-{cluster.stack_id}-kubeapi"
        lb = next((x for x in c.load_balancer.load_balancers() if x.name == nom_lb), None)
        if lb is None:
            raise erreurs.amont_indisponible(
                "kubernetes",
                f"Adresse de l'API introuvable : ni `api_address` Magnum ni load-balancer "
                f"« {nom_lb} ».",
            )
        flottante = next(
            (ip.floating_ip_address for ip in c.network.ips(port_id=lb.vip_port_id)), None
        )
        return f"https://{flottante or lb.vip_address}:6443"

    def _api_client(self) -> Any:
        from kubernetes import client as k8s_client
        from kubernetes import config as k8s_config

        kubeconfig = self._kubeconfig(self._cluster_id())
        configuration = k8s_client.Configuration()
        k8s_config.load_kube_config_from_dict(
            kubeconfig, client_configuration=configuration, persist_config=False
        )
        return k8s_client.ApiClient(configuration)

    def creer_namespace(self, nom: str) -> None:
        from kubernetes import client as k8s_client

        api = k8s_client.CoreV1Api(self._api_client())
        try:
            api.create_namespace(k8s_client.V1Namespace(metadata=k8s_client.V1ObjectMeta(name=nom)))
        except k8s_client.exceptions.ApiException as exc:
            if exc.status != 409:  # déjà présent : idempotent
                raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc

    def supprimer_namespace(self, nom: str) -> None:
        from kubernetes import client as k8s_client

        api = k8s_client.CoreV1Api(self._api_client())
        try:
            api.delete_namespace(nom)
        except k8s_client.exceptions.ApiException as exc:
            if exc.status != 404:
                raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc
            return  # déjà absent avant même la vérification : succès
        # Un namespace passe par `Terminating` (finalizers, purge des objets qu'il contient)
        # avant de disparaître réellement : attendre ici évite de rapporter un succès prématuré.
        _attendre_disparition(lambda: api.read_namespace(nom), attente_s=120.0)

    def appliquer_deployment(
        self,
        namespace: str,
        nom: str,
        image: str,
        *,
        replicas: int = 1,
        env: dict[str, str] | None = None,
        ports: list[int] | None = None,
        cpu: float | None = None,
        ram_mo: int | None = None,
        sonde_port: int | None = None,
        toujours_tirer: bool = False,
        volumes: list[str] | None = None,
        disque_go: int = 10,
        lancement: list[str] | None = None,
        gid: int | None = None,
        planification: str | None = None,
        etiquettes: dict[str, str] | None = None,
    ) -> None:
        from kubernetes import client as k8s_client

        api_client = self._api_client()
        ports = ports or [8080]
        ressources = None
        if cpu or ram_mo:
            limites = {
                **({"cpu": str(cpu)} if cpu else {}),
                **({"memory": f"{ram_mo}Mi"} if ram_mo else {}),
            }
            # Plafond = ressources du service ; réservation = 10 % du CPU et 50 % de la RAM
            # (Burstable) : un cluster PaaS partagé ne tient pas des réservations pleines, un
            # nginx à 1 vCPU restait `Pending` (Insufficient cpu) sur le worker du lab.
            reservations = {
                **({"cpu": f"{max(int(cpu * 100), 50)}m"} if cpu else {}),
                **({"memory": f"{ram_mo // 2}Mi"} if ram_mo else {}),
            }
            ressources = k8s_client.V1ResourceRequirements(requests=reservations, limits=limites)
        montages = {f"{nom}-v{i}": chemin for i, chemin in enumerate(volumes or [])}
        self._assurer_volumes(
            namespace, nom, list(montages), disque_go // max(len(montages), 1) or 1
        )
        conteneur = k8s_client.V1Container(
            name=nom,
            command=lancement or None,
            # `sub_path` : la racine d'un volume neuf porte un `lost+found` que PostgreSQL et MySQL
            # refusent.
            volume_mounts=[
                k8s_client.V1VolumeMount(name=f"v{i}", mount_path=c, sub_path="donnees")
                for i, c in enumerate(montages.values())
            ]
            or None,
            image=image,
            image_pull_policy="Always" if toujours_tirer else None,
            env=[k8s_client.V1EnvVar(name=k, value=v) for k, v in (env or {}).items()],
            ports=[k8s_client.V1ContainerPort(container_port=p) for p in ports],
            resources=ressources,
            readiness_probe=k8s_client.V1Probe(
                tcp_socket=k8s_client.V1TCPSocketAction(port=sonde_port), period_seconds=5
            )
            if sonde_port
            else None,
        )
        gabarit = k8s_client.V1PodTemplateSpec(
            metadata=k8s_client.V1ObjectMeta(labels={**(etiquettes or {}), "app": nom}),
            spec=k8s_client.V1PodSpec(
                containers=[conteneur],
                restart_policy="Never" if planification else None,
                security_context=k8s_client.V1PodSecurityContext(fs_group=gid) if gid else None,
                volumes=[
                    k8s_client.V1Volume(
                        name=f"v{i}",
                        persistent_volume_claim=k8s_client.V1PersistentVolumeClaimVolumeSource(
                            claim_name=pvc
                        ),
                    )
                    for i, pvc in enumerate(montages)
                ]
                or None,
            ),
        )
        if planification:
            self._appliquer_cronjob(namespace, nom, gabarit, planification, replicas == 0)
            return
        self._retirer_cronjob(namespace, nom)  # d'un service qui était une tâche planifiée
        spec = k8s_client.V1DeploymentSpec(
            replicas=replicas,
            selector=k8s_client.V1LabelSelector(match_labels={"app": nom}),
            template=gabarit,
            # Un volume ne se monte que sur un nœud à la fois, et deux moteurs ne partagent pas
            # leurs fichiers : l'ancien pod part avant le nouveau.
            strategy=k8s_client.V1DeploymentStrategy(type="Recreate") if montages else None,
        )
        deployment = k8s_client.V1Deployment(
            metadata=k8s_client.V1ObjectMeta(name=nom, namespace=namespace), spec=spec
        )
        apps = k8s_client.AppsV1Api(api_client)
        try:
            apps.create_namespaced_deployment(namespace, deployment)
        except k8s_client.exceptions.ApiException as exc:
            if exc.status == 409:
                apps.replace_namespaced_deployment(nom, namespace, deployment)
            else:
                raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc

        service = k8s_client.V1Service(
            metadata=k8s_client.V1ObjectMeta(name=nom, namespace=namespace),
            spec=k8s_client.V1ServiceSpec(
                selector={"app": nom},
                type="ClusterIP",
                ports=[
                    k8s_client.V1ServicePort(port=p, target_port=p, name=f"port-{p}") for p in ports
                ],
            ),
        )
        core = k8s_client.CoreV1Api(api_client)
        try:
            core.create_namespaced_service(namespace, service)
        except k8s_client.exceptions.ApiException as exc:
            if exc.status == 409:
                core.replace_namespaced_service(nom, namespace, service)
            else:
                raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc

    def _appliquer_cronjob(
        self, namespace: str, nom: str, gabarit: Any, horaire: str, suspendue: bool
    ) -> None:
        """`Forbid` : une exécution qui dure ne se fait pas doubler. Pas de reprise : la commande
        du client n'est pas forcément rejouable, la prochaine échéance s'en charge."""
        from kubernetes import client as k8s_client

        # D'avant : un Deployment, qui relançait la commande en boucle.
        apps = k8s_client.AppsV1Api(self._api_client())
        try:
            apps.delete_namespaced_deployment(nom, namespace)
        except k8s_client.exceptions.ApiException as exc:
            if exc.status != 404:
                raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc
        corps = k8s_client.V1CronJob(
            metadata=k8s_client.V1ObjectMeta(name=nom, namespace=namespace),
            spec=k8s_client.V1CronJobSpec(
                schedule=horaire,
                time_zone="Etc/UTC",
                suspend=suspendue,
                concurrency_policy="Forbid",
                job_template=k8s_client.V1JobTemplateSpec(
                    metadata=k8s_client.V1ObjectMeta(labels={"app": nom}),
                    spec=k8s_client.V1JobSpec(backoff_limit=0, template=gabarit),
                ),
            ),
        )
        lots = k8s_client.BatchV1Api(self._api_client())
        try:
            lots.create_namespaced_cron_job(namespace, corps)
        except k8s_client.exceptions.ApiException as exc:
            if exc.status != 409:
                raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc
            lots.replace_namespaced_cron_job(nom, namespace, corps)

    def _retirer_cronjob(self, namespace: str, nom: str) -> None:
        from kubernetes import client as k8s_client

        lots = k8s_client.BatchV1Api(self._api_client())
        try:
            lots.delete_namespaced_cron_job(nom, namespace, propagation_policy="Background")
            # Celles lancées à la main n'appartiennent pas au CronJob.
            lots.delete_collection_namespaced_job(
                namespace, label_selector=f"app={nom}", propagation_policy="Background"
            )
        except k8s_client.exceptions.ApiException as exc:
            if exc.status != 404:
                raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc

    def etat_cron(self, namespace: str, nom: str) -> dict[str, Any]:
        """L'horaire en vigueur et la dernière exécution ; tout à `None` sans CronJob."""
        from kubernetes import client as k8s_client

        lots = k8s_client.BatchV1Api(self._api_client())
        etat: dict[str, Any] = super().etat_cron(namespace, nom)
        try:
            cj = lots.read_namespaced_cron_job(nom, namespace)
            jobs = lots.list_namespaced_job(namespace, label_selector=f"app={nom}").items
        except k8s_client.exceptions.ApiException as exc:
            if exc.status == 404:
                return etat
            raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc
        if not cj.spec.suspend:
            etat["horaire"] = cj.spec.schedule
        demarres = [j for j in jobs if j.status.start_time]
        if demarres:
            j = max(demarres, key=lambda j: j.status.start_time)
            etat["debut"] = j.status.start_time
            for c in j.status.conditions or []:
                if c.status == "True" and c.type in {"Complete", "Failed"}:
                    etat |= {"fin": c.last_transition_time, "code": int(c.type == "Failed")}
        return etat

    def executer_cron(self, namespace: str, nom: str, attente_s: float) -> None:
        """Une exécution de plus, hors horaire. Encore en cours au bout du délai, elle continue."""
        from kubernetes import client as k8s_client

        lots = k8s_client.BatchV1Api(self._api_client())
        try:
            gabarit = lots.read_namespaced_cron_job(nom, namespace).spec.job_template
            job = lots.create_namespaced_job(
                namespace,
                k8s_client.V1Job(
                    metadata=k8s_client.V1ObjectMeta(
                        name=f"{nom}-{int(time.time())}", labels={"app": nom}
                    ),
                    spec=k8s_client.V1JobSpec(
                        backoff_limit=0,
                        template=gabarit.spec.template,
                        ttl_seconds_after_finished=7 * 86400,
                    ),
                ),
            )
            fin = time.monotonic() + attente_s
            while time.monotonic() < fin:
                time.sleep(3)
                st = lots.read_namespaced_job(job.metadata.name, namespace).status
                if st.succeeded:
                    return
                if st.failed:
                    break
            else:
                return
        except k8s_client.exceptions.ApiException as exc:
            raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc
        lignes = self.journaux(namespace, nom, 5)
        raise erreurs.amont_indisponible("kubernetes", f"La commande a échoué : {lignes[-300:]}")

    def executer_tache(
        self,
        namespace: str,
        nom: str,
        image: str,
        commande: list[str],
        env: dict[str, str],
        *,
        montage: str,
        disque_go: int,
        attente_s: float,
    ) -> str:
        """Un Job d'une seule passe, avec le volume `nom` (créé au besoin, jamais supprimé ici)
        monté sur `montage`. Rend les dernières lignes du pod ; échec ou délai dépassé : `424`."""
        from kubernetes import client as k8s_client

        self._assurer_volumes(namespace, nom, [nom], disque_go)
        lots = k8s_client.BatchV1Api(self._api_client())
        job = f"{nom}-{uuid.uuid4().hex[:8]}"
        etiquettes = {"app": job}
        gabarit = k8s_client.V1PodTemplateSpec(
            metadata=k8s_client.V1ObjectMeta(labels=etiquettes),
            spec=k8s_client.V1PodSpec(
                restart_policy="Never",
                containers=[
                    k8s_client.V1Container(
                        name="tache",
                        image=image,
                        command=commande,
                        env=[k8s_client.V1EnvVar(name=k, value=v) for k, v in env.items()],
                        volume_mounts=[k8s_client.V1VolumeMount(name="v", mount_path=montage)],
                    )
                ],
                volumes=[
                    k8s_client.V1Volume(
                        name="v",
                        persistent_volume_claim=k8s_client.V1PersistentVolumeClaimVolumeSource(
                            claim_name=nom
                        ),
                    )
                ],
            ),
        )
        try:
            lots.create_namespaced_job(
                namespace,
                k8s_client.V1Job(
                    metadata=k8s_client.V1ObjectMeta(name=job, labels=etiquettes),
                    spec=k8s_client.V1JobSpec(
                        backoff_limit=0,
                        active_deadline_seconds=int(attente_s),
                        ttl_seconds_after_finished=86400,
                        template=gabarit,
                    ),
                ),
            )
            fin = time.monotonic() + attente_s + 30  # le cluster arrête le Job avant nous
            while time.monotonic() < fin:
                st = lots.read_namespaced_job(job, namespace).status
                if st.succeeded:
                    return self.journaux(namespace, job, 20)
                if st.failed or any(
                    c.type == "Failed" and c.status == "True" for c in st.conditions or []
                ):
                    break
                time.sleep(3)
        except k8s_client.exceptions.ApiException as exc:
            raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc
        lignes = self.journaux(namespace, job, 5)[-300:]
        raise erreurs.amont_indisponible(
            "kubernetes", f"La tâche a échoué : {lignes or 'délai dépassé, aucun journal.'}"
        )

    def _assurer_volumes(self, namespace: str, nom: str, pvcs: list[str], taille_go: int) -> None:
        """Dans la classe de stockage par défaut du cluster. Déjà là, un volume est gardé."""
        from kubernetes import client as k8s_client

        core = k8s_client.CoreV1Api(self._api_client())
        for pvc in pvcs:
            corps = k8s_client.V1PersistentVolumeClaim(
                metadata=k8s_client.V1ObjectMeta(
                    name=pvc, namespace=namespace, labels={"app": nom}
                ),
                spec=k8s_client.V1PersistentVolumeClaimSpec(
                    access_modes=["ReadWriteOnce"],
                    resources=k8s_client.V1VolumeResourceRequirements(
                        requests={"storage": f"{taille_go}Gi"}
                    ),
                ),
            )
            try:
                core.create_namespaced_persistent_volume_claim(namespace, corps)
            except k8s_client.exceptions.ApiException as exc:
                if exc.status != 409:
                    raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc

    def attendre_deployment(self, namespace: str, nom: str, attente_s: float = 300.0) -> str | None:
        """Attend que la dernière version du Deployment soit prête (celle d'avant sert encore
        jusque-là) ; rend l'image résolue par le nœud (`depot@sha256:…`). Au-delà du délai :
        `424` avec la raison du pod (`ImagePullBackOff`, `CrashLoopBackOff`…)."""
        from kubernetes import client as k8s_client

        api_client = self._api_client()
        apps, core = k8s_client.AppsV1Api(api_client), k8s_client.CoreV1Api(api_client)
        fin = time.monotonic() + attente_s
        while True:
            d = apps.read_namespaced_deployment(nom, namespace)
            st, voulu = d.status, d.spec.replicas or 0
            pods = core.list_namespaced_pod(namespace, label_selector=f"app={nom}").items
            pods.sort(key=lambda p: p.metadata.creation_timestamp, reverse=True)
            etats = (pods[0].status.container_statuses or []) if pods else []
            if (
                (st.observed_generation or 0) >= d.metadata.generation
                and (st.updated_replicas or 0) >= voulu
                and (st.available_replicas or 0) >= voulu
                and (st.replicas or 0) == (st.updated_replicas or 0)
            ):
                resolue = etats[0].image_id if etats else ""
                return resolue if "@sha256:" in (resolue or "") else None
            attente = etats[0].state.waiting if etats and etats[0].state else None
            if attente and attente.reason in {"InvalidImageName", "ErrImageNeverPull"}:
                fin = 0  # ne se résoudra pas en attendant
            if time.monotonic() > fin:
                raison = (
                    f"{attente.reason} : {attente.message or ''}" if attente else "pod non prêt"
                )
                raise erreurs.amont_indisponible(
                    "kubernetes", f"Le déploiement n'est pas devenu disponible ({raison[:300]})."
                )
            time.sleep(3)

    def journaux(self, namespace: str, nom: str, lignes: int) -> str:
        """Dernières lignes, datées, du pod le plus récent ; vide tant qu'il n'a pas démarré."""
        from kubernetes import client as k8s_client

        core = k8s_client.CoreV1Api(self._api_client())
        try:
            pods = core.list_namespaced_pod(namespace, label_selector=f"app={nom}").items
            if not pods:
                return ""
            pod = max(pods, key=lambda p: p.metadata.creation_timestamp)
            # Les octets bruts : le client rend sinon leur écriture Python (« b'…\\n' »), d'une
            # seule ligne que personne ne sait dater.
            reponse = core.read_namespaced_pod_log(
                pod.metadata.name,
                namespace,
                tail_lines=lignes,
                timestamps=True,
                _preload_content=False,
            )
            return reponse.data.decode(errors="replace")
        except k8s_client.exceptions.ApiException as exc:
            if exc.status in {400, 404}:  # conteneur en attente de démarrage, pod parti
                return ""
            raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc

    def supprimer_deployment(self, namespace: str, nom: str) -> None:
        from kubernetes import client as k8s_client

        self._retirer_cronjob(namespace, nom)
        api_client = self._api_client()
        apps = k8s_client.AppsV1Api(api_client)
        core = k8s_client.CoreV1Api(api_client)
        try:
            apps.delete_namespaced_deployment(nom, namespace)
        except k8s_client.exceptions.ApiException as exc:
            if exc.status != 404:
                raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc
        else:
            # Le Deployment accepte le DELETE avant que ses ReplicaSets/pods aient fini de
            # se terminer — sans attendre sa disparition, l'appelant marquerait « ok » alors
            # que les pods (donc la charge facturée) tournent encore.
            _attendre_disparition(
                lambda: apps.read_namespaced_deployment(nom, namespace), attente_s=90.0
            )
        # `<nom>-ext` : Service LoadBalancer de `exposer_service` (OCCM supprime le LB Octavia
        # et l'IP flottante à sa suppression, d'où l'attente plus longue).
        for svc, attente in ((nom, 30.0), (f"{nom}-ext", 180.0)):
            try:
                core.delete_namespaced_service(svc, namespace)
            except k8s_client.exceptions.ApiException as exc:
                if exc.status != 404:
                    raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc
            else:
                _attendre_disparition(
                    lambda svc=svc: core.read_namespaced_service(svc, namespace),
                    attente_s=attente,
                )
        try:
            core.delete_collection_namespaced_persistent_volume_claim(
                namespace, label_selector=f"app={nom}"
            )
        except k8s_client.exceptions.ApiException as exc:
            raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc

    def exposer_service(self, namespace: str, nom: str, port: int) -> str:
        """Service LoadBalancer + IP flottante (OCCM) devant le Deployment `nom` ; renvoie l'IP
        publique du lab (joignable depuis dev01, où Apache fait le reverse proxy). Idempotent."""
        from kubernetes import client as k8s_client

        from synelia_openstack.fabrique import connexion_magnum

        externe = next(connexion_magnum().network.networks(is_router_external=True))
        ext = f"{nom}-ext"
        service = k8s_client.V1Service(
            metadata=k8s_client.V1ObjectMeta(
                name=ext,
                namespace=namespace,
                annotations={"loadbalancer.openstack.org/floating-network-id": externe.id},
            ),
            spec=k8s_client.V1ServiceSpec(
                type="LoadBalancer",
                selector={"app": nom},
                ports=[k8s_client.V1ServicePort(port=80, target_port=port, name="http")],
            ),
        )
        core = k8s_client.CoreV1Api(self._api_client())
        try:
            core.create_namespaced_service(namespace, service)
        except k8s_client.exceptions.ApiException as exc:
            if exc.status != 409:
                raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc
        debut = time.monotonic()
        while time.monotonic() - debut < 300:
            ingress = core.read_namespaced_service(ext, namespace).status.load_balancer.ingress
            if ingress and ingress[0].ip:
                return ingress[0].ip
            time.sleep(5)
        raise erreurs.amont_indisponible(
            "kubernetes", f"Le load balancer de `{ext}` n'a pas reçu d'IP publique en 5 min."
        )

    def _nom_vmrule(self, regle_id: str) -> str:
        import re

        slug = re.sub(r"[^a-z0-9-]", "-", regle_id.lower()).strip("-") or "regle"
        return f"synelia-regle-{slug}"[:253]

    def supprimer_regle_alerte(self, regle_id: str) -> None:
        from kubernetes import client as k8s_client

        namespace = os.environ.get(ENV_OBSERVABILITE_NAMESPACE, "observability")
        custom = k8s_client.CustomObjectsApi(self._api_client())
        try:
            custom.delete_namespaced_custom_object(
                _GROUPE_VMRULE,
                _VERSION_VMRULE,
                namespace,
                _PLURIEL_VMRULE,
                self._nom_vmrule(regle_id),
            )
        except k8s_client.exceptions.ApiException as exc:
            if exc.status != 404:
                raise erreurs.amont_indisponible("kubernetes", str(exc)) from exc


def construire_kubeconfig(cluster_id: str) -> dict[str, Any]:
    """Kubeconfig admin pour un cluster Magnum arbitraire — pas seulement celui désigné par
    `SYNELIA_PAAS_CLUSTER_ID` : réutilisé par le module `kubernetes` pour exposer un vrai
    `GET /kubernetes/{id}/kubeconfig` sur un cluster provisionné par un client, avec la même
    mécanique (CSR signée par Magnum) que celle du cluster PaaS interne."""
    reel = K8sWorkloadReel()
    # Pas `_cluster_id()` : il lève quand la plateforme n'a pas de cluster PaaS, et le client
    # n'obtenait alors ni le kubeconfig ni les modules de son propre cluster.
    if cluster_id == os.environ.get(ENV_CLUSTER_ID):
        return reel._kubeconfig(cluster_id)  # noqa: SLF001 — fichier lab / cache PaaS
    return reel._construire_kubeconfig(cluster_id)  # noqa: SLF001


_SIMULE = K8sWorkloadSimule()


def obtenir() -> K8sWorkloadSimule:
    """Choisit `K8sWorkloadReel` seulement si `SYNELIA_PAAS_CLUSTER_ID` est configuré.

    Contrairement aux amonts purement OpenStack (Magnum, Nova…), ce choix ne dépend
    **pas** du mode `fournisseur` global : sans cette variable, le PaaS reste en
    simulation même quand le reste de la plateforme tourne en réel — pour ne pas
    faire échouer la création de projets/composants tant qu'aucun cluster PaaS
    n'a été désigné.
    """
    if not os.environ.get(ENV_CLUSTER_ID):
        return _SIMULE
    from synelia_openstack.fabrique import fournisseur

    return fournisseur(K8sWorkloadSimule, K8sWorkloadReel)
