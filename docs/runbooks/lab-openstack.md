# Runbook — Lab OpenStack (ctrl1 / comp1 / comp2 / stor1)

| hôte  | IP             | rôle       |
|-------|----------------|------------|
| ctrl1 | 192.168.26.235 | contrôleur (+ CAPI/CAPO, k3s de management Magnum) |
| comp1 | 192.168.26.236 | calcul     |
| comp2 | 192.168.26.238 | calcul     |
| stor1 | 192.168.26.237 | stockage   |

Depuis dev01 : `env -u SSH_AUTH_SOCK ssh -o PubkeyAuthentication=no root@192.168.26.235` (mot de passe partagé,
hors dépôt). L'agent SSH de dev01 est mort : toujours `env -u SSH_AUTH_SOCK`. Symptôme si oublié : un échec
SSH absurde (`Connection to UNKNOWN port 65535 timed out`) au lieu d'un vrai refus/timeout — c'est l'agent
mort qui casse la négociation, pas un problème réseau réel.

Le physical host redémarre les VM libvirt du lab (arrêt nocturne ~21h UTC) : après chaque redémarrage,
vérifier Octavia (`o-hm0`/`octavia-interface`, bug de course au boot connu, cf. plus bas) et l'état des
VM hébergement Web Cloud / cluster Kubernetes (cf. §CAPI).

## Accéder à une VM du lab sans IP flottante

Les VM sans IP flottante (masters Magnum, nœuds sans routage externe) ne sont joignables que depuis le
même réseau L2 — pas depuis dev01. Trouver le namespace `qdhcp-<network_id>` du réseau Neutron concerné
(`ip netns list` sur ctrl1) puis `ip netns exec qdhcp-<id> ssh ...` (ou `ping`, `curl`) depuis ctrl1.

## Bug récurrent : `containerd` version du config.toml après mise à jour non surveillée

Une mise à jour de paquet régénère `/etc/containerd/config.toml` en `version = 4`, alors que le binaire
installé sur les VM du lab ne sait lire que jusqu'à la version 3 → `containerd.service`/`docker.service`
boot-loop indéfiniment au moindre redémarrage de VM. Symptôme : Docker inutilisable sur une VM
hébergement/Drive après un reboot, alors qu'elle l'était avant.
- Fix réactif : `sed -i 's/^version = 4/version = 3/' /etc/containerd/config.toml && systemctl reset-failed containerd docker && systemctl restart containerd docker`.
- Fix durable : un drop-in systemd (`DROP_IN_CONTAINERD` dans `web_hebergement/service.py`, réutilisé par
  `web_drive` et `projets`) baké dans le cloud-init de toute nouvelle VM, avec un `ExecStartPre` qui ré-applique
  le sed avant chaque démarrage de containerd — pas la peine de refixer à la main sur les VM créées après ce fix.

## Cluster Kubernetes (Magnum/CAPI) — où regarder quand `openstack coe cluster show` reste bloqué

Le statut Magnum (`CREATE_IN_PROGRESS`, etc.) reflète l'état du `Cluster` Cluster-API, pas forcément le vrai
état des VM. Les contrôleurs CAPI/CAPO tournent **sur ctrl1**, sous containerd/`crictl` (pas `docker ps`),
dans un cluster de management **k3s** local :
```
ssh ctrl1
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
kubectl get cluster,machines,kubeadmcontrolplane,openstackmachine -A
kubectl describe machine <nom> -n magnum-system   # conditions Ready/NodeHealthy/HealthCheckSucceeded
kubectl logs -n capi-kubeadm-control-plane-system deploy/capi-kubeadm-control-plane-controller-manager --tail=50
```
Si une `Machine` reste `Ready: False` avec `OpenstackMachine Ready: true` (le port Neutron et la VM Nova
existent), le nœud est monté côté infra mais son kubelet/API server ne répond pas — souvent un simple hang
post-reboot de la VM. Vérifier le boot réel sans réseau via la console série Nova
(`compute.get_server_console_output(server_id, length=60)`) avant de creuser plus loin ; un `reboot_server(id, 'HARD')`
suffit fréquemment à débloquer un nœud qui bootait proprement mais ne répondait plus (ping/SSH silencieux
alors que le port Neutron est `ACTIVE` — la VM elle-même était juste figée). CAPI reconcilie toutes les
~10 min : laisser le temps après un hard reboot avant de conclure à un problème plus profond.

### Cause racine du statut bloqué (2026-09-07) : le catalog Keystone pointait Neutron en interne

Le CCM (`openstack-cloud-controller-manager` v1.33.1, DaemonSet `kube-system` du cluster workload, config dans
le Secret `cloud-config`) s'authente bien sur le Keystone **public** (`auth-url=https://keystone.openstack-lab…`,
joignable du réseau tenant), puis résout les URLs des autres services **depuis le catalog du token**. Or dans ce
lab, l'entrée **public** de `network` (Neutron) pointait comme l'interne sur `http://192.168.26.234:9696` —
seul service dont l'URL publique n'avait pas été basculée sur les vhost HTTPS `*.openstack-lab.dev01.ovh.smile.ci`.
D'où : `dial tcp 192.168.26.234:9696: i/o timeout` dans les logs CCM → jamais de `providerID` sur les nœuds →
Machines CAPI jamais Ready → Magnum bloqué en `CREATE_IN_PROGRESS` — alors même que le cluster sert des
workloads réels sans problème (les nœuds sont Ready côté kubelet, l'API répond).

Fix (ré-appliqué et **vérifié** le 2026-09-07 13:11 UTC — la pose du matin n'avait pas pris : l'URL était
encore interne à 13:09) : `openstack endpoint set <id-endpoint-network-public> --url
https://neutron.openstack-lab.dev01.ovh.smile.ci`, puis redémarrer le CCM pour qu'il reprenne le catalog
(`kubectl --kubeconfig /tmp/wl.kubeconfig -n kube-system rollout restart ds/openstack-cloud-controller-manager`).
Preuve de reprise : la boucle `Update N nodes status` du CCM passe de ~1m00s (timeout) à ~0,4s. Ancienne URL de
repli : `http://192.168.26.234:9696`. Ne concerne que l'interface **public** (les services kolla internes
utilisent l'interface internal, inchangée). Leçon générale : après publication des vhost HTTPS publiques,
vérifier que **toutes** les entrées `public` du catalog ont suivi — `openstack endpoint list --interface public`
et chercher les `http://192.168.26.x` restants (re-vérifier aussi après chaque redémarrage du lab).

### Piège suivant (2026-09-07) : providerID absent des Nodes alors que le CCM appelle bien Neutron

Le redémarrage du CCM ne suffit pas si les nœuds sont **déjà enregistrés sans taint**
`node.cloudprovider.kubernetes.io/uninitialized` : dans le node controller du CCM, seul `syncNode` (chemin des
nœuds taintés, i.e. kubelet lancé avec `--cloud-provider=external`) pose `spec.providerID` ; la boucle
périodique des nœuds non taintés (`Update N nodes status`) ne met à jour que les adresses. Ici les
`KubeadmConfig` magnum n'ont pas de `kubeletExtraArgs` cloud-provider → pas de taint → le CCM ne peuplera
jamais le providerID de ces nœuds. Fix : patcher les Nodes à la main avec la valeur exacte des
`OpenStackMachine.spec.providerID` (mapping vérifié par port Neutron `--device-id` ↔ IP du nœud) :
`kubectl patch node <nom> --type=merge -p '{"spec":{"providerID":"openstack:///<uuid-vm>"}}'`
(réversible : patch à `null`). CAPI mappe alors Machine↔Node (`nodeRef`) en quelques secondes et les Machines
passent Ready. Le kubeconfig de `coe cluster config` sort avec `server: None` tant que Magnum ignore
l'api_address : lire le vrai endpoint dans `openstackcluster.status.controlPlaneEndpoint` (cluster de
management k3s de ctrl1) et patcher le champ `server`.

### Piège encore (2026-09-07) : LB Octavia kubeapi en provisioning ERROR mais ONLINE

Machines CAPI Ready ne suffit pas : le `OpenStackCluster` de CAPO attend `provisioning_status=ACTIVE` du LB
API (`k8s-clusterapi-cluster-<ns>-<cluster>-kubeapi`), sinon condition `APIEndpointReady=False` → Cluster
jamais `Available` → Magnum reste `CREATE_IN_PROGRESS` — même si l'API répond réellement derrière. Cause ici :
l'arrêt nocturne du lab a fait perdre les heartbeats, le health manager a déclenché un failover automatique de
l'amphora (03:02 UTC), le build de l'amphora de remplacement a timeout (`ComputeWaitTimeoutException`, 32 min)
→ amphora origine laissée `ERROR` en base alors qu'elle sert toujours le trafic (`operating_status=ONLINE`,
listener ACTIVE). Diag : `openstack loadbalancer show <id>` + `amphora list --loadbalancer <id>`. Fix appliqué :
bascule d'état en base sur ctrl1 (mariadb kolla, backup des lignes + commande de rollback dans
`/root/octavia-lb-8d5455f4-backup-20260907.txt`) : `load_balancer.provisioning_status=ACTIVE`,
`amphora.status=ALLOCATED` (état normal d'une amphora saine, cf. le LB vps-zone). Alternative plus lourde :
`openstack loadbalancer failover <id>` (rebuild complet de l'amphora, ~blip API de 1-3 min, à réserver aux cas
où l'amphora est réellement morte — le précédent failover ayant déjà échoué sur un timeout compute, préférer la
bascule d'état quand `operating_status=ONLINE`). Après chaque reboot du lab, vérifier ce LB.

État final (2026-09-07 ~13:45 UTC) : endpoint public Neutron = vhost HTTPS, providerID posés, Machines CAPI
Ready, LB ACTIVE/ONLINE → `openstack coe cluster show capi-fix-verify` = **CREATE_COMPLETE / HEALTHY**
(health_reason : 2 machines Ready=True, api ok), sans recréation ni reboot du cluster.

## Brancher le backend sur le lab

`SYNELIA_FOURNISSEUR=openstack`, `SYNELIA_OS_AUTH_URL=http://192.168.26.234:5000/v3`,
`SYNELIA_OS_APPLICATION_CREDENTIAL_ID/SECRET` (créer avec `openstack application credential create synelia`),
`uv sync --extra openstack`. Depuis un poste distant : tunnel SSH + `SYNELIA_OS_ENDPOINT_OVERRIDES='{"compute":"http://127.0.0.1:8774/v2.1"}'`.

**Magnum / multi-clusters (2026-09-28)** : les clients créent **autant de clusters qu'ils veulent**
via `POST /v1/kubernetes` (une ressource `ClusterK8s` → un cluster Magnum, `magnum_cluster_id`
en secret). Une AC Keystone ne peut pas appeler Magnum create (403 « nested application
credentials ») : le backend utilise `SYNELIA_MAGNUM_OS_USERNAME` / `SYNELIA_MAGNUM_OS_PASSWORD`
(compte `admin` Kolla). Kubeconfig admin par cluster : CSR Magnum si `/certificates` répond, sinon
repli SSH ctrl1 (`SYNELIA_CAPI_MANAGEMENT_SSH_*`, secret `{stack_id}-kubeconfig` dans
`magnum-system`). **`SYNELIA_PAAS_CLUSTER_ID`** reste **optionnel** et distinct : cible unique
du module `k8s_workload` (projets en cible `k8s`, observabilité PaaS), pas la liste des clusters
clients. Provisioning manuel : `tools/lab/provision-paas-cluster.sh` puis
`./tools/paas-bootstrap.sh` si ce cluster sert aussi de PaaS partagé.

Fichier lab `SYNELIA_PAAS_KUBECONFIG_PATH` (monté en `:ro` dans `docker-compose.override.yml`) :
doit être lisible par l'utilisateur `synelia` (uid 1001) du conteneur API/worker — ex.
`chmod 644 /run/synelia/paas.kubeconfig` sur l'hôte. Sans ça, le backend retombe sur Magnum
`/certificates` (souvent cassé sur ce lab) au lieu du kubeconfig bootstrap.

Depuis dev01 lui-même (pas besoin de tunnel) : `192.168.26.0/24` est directement routé — `ping`/`curl`/
`openstack` (CLI, `~/.config/synelia/admin-openrc.sh`) fonctionnent tels quels vers ctrl1 et les VIP
internes kolla (`192.168.26.234`), sans SSH ni tunnel.

## Déclarer un OpenStack de plus, sur le même site ou un autre

Un centre de données porte OpenStack, Proxmox VE ou les deux : un socle par plateforme, un Espace
sur un seul socle. Les variables `SYNELIA_OS_*` décrivent l'OpenStack **du processus**, celui de
`backend-abj` et de la zone web partagée. Tout autre OpenStack se déclare dans la console,
**Capacité & backends → Déclarer un socle**, sans redémarrage :

1. Sur cet OpenStack, en administrateur : `openstack application credential create synelia
   --unrestricted`. Sans `--unrestricted`, ni l'application credential de chaque Espace ni les
   clusters Magnum ne peuvent être créés.
2. Saisir l'adresse de Keystone (`https://…:5000/v3`), l'identifiant, le secret, la région.
   L'API et le worker doivent joindre les adresses **publiques** du catalogue Keystone.
3. **Tester** : relève hôtes et capacité (Nova), et éteint ce qui n'est pas installé (Octavia,
   Magnum, Cinder, réseau externe). À refaire après l'installation d'un service.
4. **Console des machines** : l'adresse ouverte est celle que Nova annonce. `novncproxy_base_url`
   doit donc être publique et en HTTPS. Pour l'OpenStack du processus, `SYNELIA_OS_CONSOLE_HOTE`
   remplace l'hôte (vide : adresse de Nova).
5. Lancer l'**essai de mise en service** (`POST /v1/admin/backends/{id}/essais`, résultat étape par
   étape en `GET`). Il crée de vraies ressources par les mêmes pilotes que les clients, vérifie
   chacune, puis supprime tout. Un service absent ne bloque pas ; un échec, si. Tant que l'essai
   n'est pas passé, aucun client ne voit le socle ; un administrateur peut l'ouvrir quand même en
   disant pourquoi (`POST …/ouverture`). Les socles déjà en service restent ouverts. Tout vit dans
   un Espace jetable `essai-…` : si l'essai est interrompu, le worker le vide, et réessaie toutes
   les 5 minutes tant qu'il en reste.
6. **Affecter** le socle aux organisations. Tailles et images proposées sont celles de ce socle.

Ne passe pas par un OpenStack déclaré ainsi : hébergement web, projets et cluster PaaS partagés,
DNS (Designate). `SYNELIA_MAGNUM_OS_*`, `SYNELIA_OPENVPN_IMAGE_ID/FLAVOR_ID` et
`SYNELIA_OS_ENDPOINT_OVERRIDES` ne valent que pour l'OpenStack du processus.

Une connexion saisie autrefois sur `backend-abj` était ignorée : elle sert désormais. La relire,
et la tester, avant de déployer cette version.

## Gabarits Nova des bases managées

Un palier de base se crée sur un gabarit **public** qui a exactement ses vCPU et sa RAM, au plus
petit disque qui contient la base. S'il n'existe pas, la demande est refusée (`422`) et la réponse
cite les paliers disponibles. Gabarits à avoir pour vendre les six :

| Palier | vCPU | RAM |
|---|---|---|
| s1 | 1 | 2 Go |
| s2 | 2 | 4 Go |
| m1 | 2 | 8 Go |
| m2 | 4 | 16 Go |
| l1 | 8 | 32 Go |
| xl1 | 16 | 64 Go |

`openstack flavor create --public --vcpus 2 --ram 8192 --disk 100 db.m1`. Le disque du gabarit est
la limite de taille de la base sur ce socle : donner le même aux six, Nova refusant de passer à un
gabarit au disque plus petit.

## Console noVNC des VM (`GET /vms/{id}/console`) — vhost public `console.synelia.dev01.ovh.smile.ci`

`ComputeOpenStack.console()` (`packages/openstack/synelia_openstack/compute.py`) appelait Nova
`create_console(..., console_type="novnc")`, qui renvoie l'URL du **novnc-proxy interne** du lab —
confirmé (deux VM différentes, même host:port, seul le `token` change) :
`http://192.168.26.234:6080/vnc_lite.html?path=%3Ftoken%3D<uuid>` (VIP kolla, une seule instance
`nova-novncproxy` sert toutes les VM ; jamais atteignable depuis Internet, y compris depuis un client
mobile réel). Le correctif ne réécrit **que** le schéma/host/port vers un vhost public dev01, jamais le
chemin ni le `token` (jeton de session Nova, casse si altéré).

**Vhost Apache** (fichiers hors dépôt git, sur dev01 uniquement — `/etc/httpd/conf.d/`) :
- `console.synelia.dev01.ovh.smile.ci.conf` (port 80, redirection HTTPS + bypass ACME comme les autres
  vhosts `*.synelia.dev01.ovh.smile.ci`).
- `console.synelia.dev01.ovh.smile.ci-le-ssl.conf` (port 443) : `ProxyPass`/`ProxyPassReverse` classiques
  vers `http://192.168.26.234:6080/`, **plus** le motif websocket déjà utilisé pour n8n/argocd sur ce
  host (`mod_proxy_wstunnel`, déjà chargé — vérifié via `httpd -M`) :
  ```
  RewriteEngine On
  RewriteCond %{HTTP:Upgrade} =websocket [NC]
  RewriteRule /(.*) ws://192.168.26.234:6080/$1 [P,L]
  RewriteCond %{HTTP:Upgrade} !=websocket [NC]
  RewriteRule /(.*) http://192.168.26.234:6080/$1 [P,L]
  ```
  Sans ce motif, la page noVNC se charge mais la connexion websocket (le flux vidéo réel) échoue —
  vérifié en direct via un handshake `Upgrade: websocket` brut (réponse `101 Switching Protocols`,
  `server: WebSockify Python/3.12.14`) à travers ce vhost HTTPS, depuis dev01 (donc depuis l'extérieur
  du réseau du lab — le même point de vue qu'un client mobile réel).
- Certificat Let's Encrypt obtenu normalement (`certbot certonly --webroot -w /var/www/html -d
  console.synelia.dev01.ovh.smile.ci --key-type ecdsa`), DNS déjà wildcard sur `*.dev01.ovh.smile.ci`
  (aucun enregistrement DNS à ajouter).
- **Recharger Apache** : `sudo systemctl reload httpd` échoue sur dev01 (bug de namespace systemd déjà
  documenté dans [[dev01-backend-hosting]]) — utiliser `sudo kill -USR1 $(cat /run/httpd/httpd.pid)`.
  Vérifié après coup : `api.`/`app.`/`grafana.synelia.dev01.ovh.smile.ci` toujours fonctionnels.

**Vérification bout en bout réalisée le 2026-09-07** : `ComputeOpenStack().console(<id Nova réel>)` appelé
en direct dans le conteneur redéployé (contre `vm-projet-7a33a865dc46`, VM ACTIVE réelle du lab) renvoie
`https://console.synelia.dev01.ovh.smile.ci/vnc_lite.html?path=%3Ftoken%3D<token réel>` ; cette URL exacte
a été rechargée en HTTP (200, page noVNC) et en websocket (`101 Switching Protocols`) depuis dev01. Note :
la création d'une VM neuve via l'API réelle (`POST /v1/espaces` puis `POST /v1/vms`) pour ce test a
échoué sur `No valid host was found` — capacité du lab déjà épuisée (`vcpus_used=17/10`,
`disk_available_least=-3` sur `openstack hypervisor stats show`), confirmé indépendamment du code avec un
`openstack server create` brut ; pas un bug introduit par ce changement. L'espace/VM de test et le serveur
Nova orphelin de ce test ont été nettoyés (`DELETE /v1/vms/{id}` puis `/v1/espaces/{id}`, `openstack server
delete`).

## Zone VPS partagée (web_hebergement / projets cible `vm`)

L'Espace Cloud `vps-zone` (réseau privé + load balancer Octavia public partagés, id
`SYNELIA_VPS_ZONE_ESPACE_ID`) n'est plus un bootstrap manuel one-shot : `synelia.amorcage.amorcer()`
appelle `espaces.service.semer_zone_vps` à chaque démarrage, indépendamment de `SYNELIA_SEED_DEMO` —
idempotent, elle ne recrée rien tant que la ligne existe. Elle bascule aussi la ligne sur la
convention « plateforme » (`org_id NULL`, jamais visible depuis `/espaces` côté client — voir
`/admin/espaces` pour la retrouver côté équipe Synelia) si elle porte encore l'`org_id` client du
bootstrap historique. Si la ligne est absente (nouvel environnement), elle est provisionnée pour de
vrai avec le même exécuteur que la création normale d'un Espace (`ExecuteurEspaceCreate`) — à une
exception près : le load balancer Octavia public partagé (`lb_id` dans les secrets de l'Espace)
n'est pas créé par cet exécuteur et doit encore être posé à la main (`openstack loadbalancer create`
+ `depot_plateforme.definir_secrets(ctx, espace_id, {"lb_id": ...})`) avant le premier hébergement —
c'est ce qui a été fait manuellement pour créer `vps-zone` sur ce lab. Depuis 2026-09-19, l'amorçage
peut aussi poser `lb_id` / `lb_listener_id` via `SYNELIA_VPS_ZONE_LB_ID` et
`SYNELIA_VPS_ZONE_LB_LISTENER_ID` (cf. `.env.example`).

**Seed opérateur (environnement neuf ou lab reconstruit)** — une commande pour créer le pool
Web Cloud partagé (ligne `vps-zone`, projet/réseau, LB Octavia, clé SSH), idempotent :

```bash
cd synelia-cloud-backend
# .env : SYNELIA_FOURNISSEUR=openstack, SYNELIA_VPS_ZONE_ORG_ID=<org admin>, credentials plateforme
uv run synelia seed zone-vps
```

La commande affiche les `SYNELIA_VPS_ZONE_*` à recopier dans `.env`. Sur Octavia capricieux,
arrêter `octavia_worker` / `octavia_housekeeping` sur ctrl1 (`192.168.26.235`) le temps de la
création du LB, puis reprendre les workers (cf. § Octavia ci-dessous).

### Tout NOUVEAU load balancer passe en `ERROR` (Kubernetes, hébergement, LB client) — quota SG du projet `service`

Symptôme (2026-09-30) : les LB existants restent `ACTIVE`, mais chaque création (kubeapi d'un cluster
Magnum, LB client, LB d'hébergement) finit `ERROR`/`OFFLINE`. Dans
`/var/log/kolla/octavia/octavia-worker.log` sur ctrl1 : `ConflictException: 409 … Quota exceeded for
resources: ['security_group']` (`update_vip_sg`). Octavia crée un groupe de sécurité `lb-<id>` par LB
dans le projet `service`, dont le quota Neutron par défaut est **10**, et les `lb-*` de LB détruits en
`ERROR` n'étaient jamais purgés.

Correctif appliqué : quota `security_groups=100` / `security_group_rules=1000` sur le projet `service`
(`connexion_magnum().network.update_quota(<id projet service>, …)`), puis suppression des `lb-*` sans LB
vivant ni port. Vérifié : un LB neuf passe `ACTIVE/ONLINE` en ~45 s. À surveiller :
`GET /v2.0/quotas/<service>/details` → `security_groups.used`.

## Domaine applicatif public (projet k8s → nom `demo-*` → dev01) — 2026-09-30

Chaîne vérifiée de bout en bout par le portail (fiche du service → onglet Domaines → « Brancher mon
domaine ») : le DNS du domaine pointe sur dev01 (`domaine_dns_entree_a`, A ou CNAME), le job
`domaine_routage.appliquer` (`projets/service.py`) fait : (1) vérif DNS, (2) `K8sWorkloadReel.exposer_service`
→ Service `svc-<id>-ext` de type LoadBalancer (OCCM crée LB Octavia + IP flottante, ~1-2 min), (3) vhost
Apache `/etc/httpd/conf.d/app-domaine-<hote>.conf` proxifiant vers l'IP flottante (`projets/entree_dev01.py`),
(4) `certbot --webroot` + vhost `-le-ssl` + redirection 308 HTTP→HTTPS. Suppression du domaine, du service ou
du projet : vhost, certificat, Service `-ext` (donc LB + FIP) retirés.

Prérequis côté hôte/compose (le code est cuit dans l'image) :
- `docker-compose.override.yml` monte `./apps` et `./packages` (ro) sur `api`/`worker` → `docker restart`
  suffit pour charger un changement de code ; sinon `docker compose up -d api worker`.
- Clé SSH d'entrée : `/root/.ssh/synelia_edge` (propriétaire uid 1001, 0600), publique dans
  `authorized_keys` de root@dev01, montée en `/run/dev01/id_rsa`. Kubeconfig PaaS monté en
  `/run/synelia/paas.kubeconfig`.
- Un Pod doit pouvoir se planifier : les services PaaS posent des `requests` réduits (cpu ≈ limit/10,
  mémoire limit/2), sinon « Insufficient cpu » sur le worker de 2 vCPU.
- Dans le wizard projet en mode API, aucun cluster dédié n'est créé : le projet est un namespace du cluster PaaS.
- `demo-28d14e3a.com` a déjà un wildcard vers le LB d'hébergement : utiliser un autre `demo-*` (ex. `demo-0619db8a.com`).

### Octavia `vps-zone-lb` bloqué en `PENDING_UPDATE` / pools 409 immutable

Symptôme : `hebergement.creer` échoue à l'étape pool L7 avec « Load Balancer … is immutable ».
Cause fréquente : pools `ERROR` / `PENDING_CREATE` laissés par des pytest infra + worker Octavia qui
repasse le LB en `PENDING_UPDATE`.

Sur **ctrl1** (`ssh root@192.168.26.235` depuis dev01/vm-admin — réseau `192.168.26.0/24`, pas le mgmt `192.168.121.0/24`), après sauvegarde si besoin :

```bash
docker stop octavia_worker octavia_housekeeping
OCTPW=$(grep ^octavia_database_password: /etc/kolla/passwords.yml | awk '{print $2}')
LB=fd03a60f-ded4-4fbf-8555-589b1212b591   # vps-zone-lb sur ce lab
docker exec mariadb mariadb -uoctavia -p"$OCTPW" octavia -e "
  DELETE FROM l7rule WHERE l7policy_id IN (SELECT id FROM l7policy WHERE listener_id IN (SELECT id FROM listener WHERE load_balancer_id='$LB'));
  DELETE FROM l7policy WHERE listener_id IN (SELECT id FROM listener WHERE load_balancer_id='$LB');
  DELETE FROM member WHERE pool_id IN (SELECT id FROM pool WHERE load_balancer_id='$LB');
  DELETE FROM pool WHERE load_balancer_id='$LB';
  UPDATE amphora SET status='ALLOCATED' WHERE load_balancer_id='$LB';
  UPDATE load_balancer SET provisioning_status='ACTIVE' WHERE id='$LB';"
docker restart octavia_api
# Vérifier : curl Octavia API → provisioning_status ACTIVE, POST pool → 201
# Pour une batterie pytest Web Cloud : laisser worker/housekeeping arrêtés le temps des tests, puis docker start octavia_worker octavia_housekeeping
```

**Vérifier qu'un site répond (curl Octavia)** — hostname provisionné
`h-<8 premiers caractères de l'id hébergement>.cloud.dev01.ovh.smile.ci` (pas le domaine
`.test.ci` tant qu'il n'est pas routé). Depuis vm-admin :

```bash
cd synelia-cloud-backend
# mot de passe ctrl1 : runbook § accès SSH (hors dépôt)
./scripts/lab/verify-web-octavia.sh h-01a0ca40.cloud.dev01.ovh.smile.ci
```

**Domaine client (`demo-*.com`, DNS A → `198.244.179.212`)** : Octavia connaît le vrai
`Host()` (ex. `demo-28d14e3a.com`), mais Apache sur dev01 ne proxyait que
`*.cloud.dev01.ovh.smile.ci` (`/etc/httpd/conf.d/vps-wildcard.conf` → FIP Octavia, souvent
`192.168.20.224`). Sans vhost dédié, le trafic public tombe sur le vhost SSL par défaut → **503**.
Depuis vm-admin :

```bash
DEMO_DOMAIN=demo-28d14e3a.com VPS_ZONE_LB_FIP=192.168.20.224 \
  ./scripts/dev01/install-vps-web-entree-domaine.sh
```

(`provision-demo-web-stack.py` appelle ce script en fin de parcours sauf `SKIP_DEV01_APACHE=1`.)

**Membre de pool injoignable (503 / ERROR / timeout vers la VM)** : le groupe de sécurité du
serveur d'hébergement n'autorise souvent que le SSH (22). Ouvrir le **80/TCP** sur la VM :
`NetworkOpenStack.assurer_regle_port(serveur_id, 80)` (désormais fait à l'étape Nova de
`hebergement.creer`). Test direct depuis le namespace DHCP du réseau `vps-zone` :

```bash
ip netns exec qdhcp-3f2feb5e-43ff-4b1f-9147-8fda08afbc0e \
  curl -H 'Host: h-XXXXXXXX.cloud.dev01.ovh.smile.ci' http://10.90.x.x/
```

**Création LB Octavia `No valid host was found`** (amphore) : vérifier l'espace disque des
hyperviseurs (`openstack hypervisor stats show`) — sur ce lab un `free_disk_gb: 0` sur comp1
bloque toute nouvelle amphore. Libérer des volumes/instances, puis recréer le LB
(`scripts/lab/repair-vps-zone-octavia.py`).

Contrôles OpenStack si curl échoue : FIP `192.168.20.231` **associé** au `vip_port_id` du LB
`6bcc4ab4-…` ; pool `pool-<8chars>` avec membre **ACTIVE** (pas `ERROR` / `NO_MONITOR`) ;
connectivité tenant depuis `ip netns exec qdhcp-<vps-zone-net-id> …` (réseau
`3f2feb5e-43ff-4b1f-9147-8fda08afbc0e` sur ce lab).

Routeurs `vps-zone-net-rtr` orphelins (pool IP externe épuisé) : script `/tmp/clean-vps-routers.sh` sur
ctrl1 (enlever ports d'interface, unset gateway, delete) — voir aussi nettoyage historique dans `DEMO-TODO.md`.

## Magnum CAPI remis en service (2026-09-18)

Driver `magnum-cluster-api 0.38.2` (magnum `22.0.1.dev11`, api+conductor),
management k3s `v1.31.5` sur ctrl1 (CAPI/CAPO/ORC Running). `openstack coe
cluster create` vérifié de bout en bout : template → LB Octavia ACTIVE →
VMs → `CREATE_COMPLETE / HEALTHY`, puis cluster de test supprimé (lab
nettoyé : 0 VM/LB/volume/FIP résiduels).

- Template public `k8s-capi` (`4f72b71f-...`) : image
  `ubuntu-24.04-v1.33.12`, master `k8s.master`, worker `k8s.worker-mini`
  (2/4096/10 — le `k8s.worker` 20 Go ne schedule plus sur comp1 plein),
  `network_driver=calico`, `external_network_id=external-net`,
  `dns_nameserver=192.168.121.1` (vérifié joignable+résolvant depuis
  tenant-net ; `1.1.1.1` bloqué, `8.8.8.8` OK aussi),
  `labels={kube_tag: v1.33.12}`, `master_lb_enabled=true`.
  Attention : `network_driver=cilium` est REJETÉ à la création (400) —
  `allowed_network_drivers` du lab = `flannel,calico` (supporté inclut
  cilium, autorisé non). Changer `flavor_id` d'un template référencé par
  un cluster → 400 ; supprimer le cluster d'abord.
- `o-hm0` : après recréation manuelle son MAC (`e6:f9:...`) ne matchait
  plus le port Neutron (`fa:16:3e:47:61:bf`) pinné dans les flows
  anti-spoofing br-int → ARP FAILED vers les amphora. Fix :
  `ip link set o-hm0 address fa:16:3e:47:61:bf`. Persistant via
  `/etc/systemd/system/octavia-interface.service` (`ExecStartPre` pose
  déjà la bonne MAC, service `enabled`) — ne pas recréer o-hm0 à la main
  sans fixer la MAC.
- Endpoints **public** Keystone/Neutron/Nova/Cinder rebasculés sur les
  vhosts `https://{keystone,neutron,nova,cinder}.openstack-lab.dev01.ovh.smile.ci`
  (étaient retombés sur `http://192.168.26.234`, injoignables depuis les
  VM tenants → CCM crashloop). Ne pas les remettre sur les IP internes.
- Piège CCM (OCCM v1.33.1) : le cloud-config généré par le driver pointe
  `auth-url=http://192.168.26.234:5000` (injoignable tenant) ET sans `/v3`
  la discovery suit le `href` http:// du version-doc Keystone (derrière
  proxy TLS) → POST http → 301 → GET → 401. Contournement par cluster :
  patcher le Secret workload `kube-system/cloud-config`
  (`auth-url=https://keystone.openstack-lab.dev01.ovh.smile.ci/v3` —
  le `/v3` explicite saute la discovery) + `rollout restart
  ds/openstack-cloud-controller-manager`. Vérifié : taints retirés,
  providerID/adresses posés, Machines Ready, `coe cluster show` HEALTHY.
- Diag utile : `kubectl get secret kube-<stack>-kubeconfig -n magnum-system`
  donne le kubeconfig workload ; `ip netns exec qdhcp-<net> curl
  https://<vip>:6443/healthz` prouve le LB ; console série Nova via
  `compute.get_server_console_output` ; logs CCM injoignables tant que les
  Nodes n'ont pas d'addresses (`kubectl patch node ... --subresource=status`
  pour débloquer).
- Capacité : seul comp1 est up (comp2 éteint, pas de route). Avant un
  `coe cluster create`, vérifier `os-hypervisors/statistics`
  (`free_disk_gb` ≥ flavor master + worker + 5 amphora) et les claims
  placement par consumer pour trouver le squatteur.

## Stack PaaS du cluster Kubernetes (Zot + opérateurs) — 2026-09-18

Procédure ordonnée complète : [[paas-bootstrap]] (`docs/runbooks/paas-bootstrap.md`)
+ script `tools/paas-bootstrap.sh`. Pièges vérifiés en direct :

- **Endpoints publics incomplets** : seuls keystone/neutron/nova/cinder avaient été
  basculés sur les vhosts. `octavia`, `placement` et `glance` pointaient encore sur
  `192.168.26.x` → le CCM du cluster (qui lit le catalogue **public**) ne pouvait pas
  créer de LB (`dial tcp 192.168.26.234:9876: i/o timeout`). Les 3 sont maintenant
  basculés. Après tout redémarrage du lab, revérifier
  `openstack endpoint list --interface public | grep 192.168.26` (doit être vide).
- **`octavia_provider`** : le driver `magnum-cluster-api` défaut à `amphorav2`
  (`utils.py`, lu dans les **labels du cluster**), provider absent de cet Octavia →
  400 `Provider 'amphorav2' is not enabled`. Ce lab n'a que `amphora`. Le backend
  (`packages/openstack/synelia_openstack/magnum.py`) passe désormais
  `octavia_provider=amphora` à la création (surchargeable par
  `SYNELIA_PAAS_OCTAVIA_PROVIDER`). Un cluster créé avant ce correctif doit être
  corrigé à la main : secret workload `kube-system/cloud-config` →
  `lb-provider=amphora` + `rollout restart ds/openstack-cloud-controller-manager`.
- **Registre Zot** : `oci://ghcr.io/project-zot/helm-charts/zot`, VIP Octavia
  (adresse stable), PVC sur `block-ssd` (volume Cinder réel). En HTTP → il faut
  `certs.d/<vip>:5000/hosts.toml` **et** `config_path = '/etc/containerd/certs.d'`
  sous `[plugins.'io.containerd.cri.v1.images'.registry]` (containerd 2.x ne lit
  `certs.d` que si `config_path` est posé, sinon HTTPS only), puis redémarrer
  containerd. Pousser sans redémarrer le Docker de ctrl1 : `crane copy … --insecure`.
- **Capacité** : le cluster 1 master + 1 worker sature vite (`Insufficient cpu` pour
  le dernier opérateur). Retirer le taint control-plane du master, ou ajouter un
  worker si la capacité compute du lab le permet (`os-hypervisors/statistics`).
- **Opérateurs** : CNPG, MariaDB, Redis (OT-container-kit), ECK, MongoDB Community.
  ECK/MongoDB posent leurs CRDs via un chart séparé → conflit d'ownership Helm,
  réattribuer les annotations `meta.helm.sh/release-*` avant d'installer l'opérateur.
  MongoDB Community exige `watchNamespace="*"` pour réconcilier hors de son namespace.
- **stakater/application** (déploiement d'apps) : défauts `runAsNonRoot: true` +
  `readOnlyRootFilesystem: true` (cassent nginx/nixpacks → désactiver), ports en
  listes, `env` en map. Build GitHub : `nixpacks build` → push Zot (`railpack` = alternative).

## État réel vs simulé de l'univers Infrastructure

Voir [[infra-universe-real-vs-simulated]] (mémoire de session) pour le détail à jour — au 2026-09-07,
VM/Espaces/Buckets/Kubernetes/Load-balancers/Réseau/Volumes/Bases sont tous réellement provisionnés sur ce
lab (Sauvegardes/PRA échouent honnêtement, Karbor n'étant pas déployé). Deux points ouverts non corrigés :
un plantage de l'API partagée sous charge concurrente réelle (suspecté : appel SDK OpenStack synchrone
bloquant la boucle asyncio), et des enregistrements `web_hebergement` orphelins en base dont la VM Nova
réelle a été supprimée sans nettoyage côté DB.

## Webmail public Zimbra (`POST /v1/web/emails/{id}/ouverture`) — vhost `webmail.cloud.dev01.ovh.smile.ci`

`ZimbraReel.ouvrir_webmail()` (`packages/openstack/synelia_openstack/zimbra.py`) fait un
`DelegateAuthRequest` SOAP (SSO preauth, jeton 60 s) et rend un lien `/service/preauth?authtoken=…`.
Avant ce correctif, ce lien pointait `https://zimbra:7071` (console admin interne, injoignable hors
lab) — il pointe désormais l'hôte public `SYNELIA_WEBMAIL_URL`, repli
`https://webmail.cloud.dev01.ovh.smile.ci` (`HOTE_WEBMAIL_PUBLIC_DEFAUT`, jamais `zimbra:7071` —
verrouillé par `test_webmail_publique_jamais_interne`).

**Vhost Apache** (fichiers hors dépôt git, sur dev01 uniquement — `/etc/httpd/conf.d/`, même
motif que `console.synelia.dev01.ovh.smile.ci` § ci-dessus ; le mailboxd tourne dans Docker sur
dev01, `127.0.0.1:8443 → 443`, cf. `zimbra/docker-compose.yml`) :
- `webmail.cloud.dev01.ovh.smile.ci.conf` (port 80, redirection HTTPS + bypass ACME, copier le
  motif des autres vhosts `*.dev01.ovh.smile.ci`).
- `webmail.cloud.dev01.ovh.smile.ci-le-ssl.conf` (port 443) :
  ```
  <VirtualHost *:443>
    ServerName webmail.cloud.dev01.ovh.smile.ci
    SSLEngine on
    SSLCertificateFile /etc/letsencrypt/live/webmail.cloud.dev01.ovh.smile.ci/fullchain.pem
    SSLCertificateKeyFile /etc/letsencrypt/live/webmail.cloud.dev01.ovh.smile.ci/privkey.pem
    SSLProxyEngine on
    SSLProxyVerify none
    SSLProxyCheckPeerName off
    SSLProxyCheckPeerCN off
    ProxyPreserveHost On
    ProxyTimeout 300
    RewriteEngine On
    RewriteCond %{HTTP:Upgrade} =websocket [NC]
    RewriteRule /(.*) wss://127.0.0.1:8443/$1 [P,L]
    RewriteCond %{HTTP:Upgrade} !=websocket [NC]
    RewriteRule /(.*) https://127.0.0.1:8443/$1 [P,L]
    ProxyPassReverse / https://127.0.0.1:8443/
    ProxyPassReverse / https://mail.zimbra.synelia.internal/
  </VirtualHost>
  ```
  (`SSLProxyVerify none` : le mailboxd présente son certificat auto-signé interne ; le périmètre
  TLS public reste le certificat Let's Encrypt du vhost.)
- Certificat (`*.dev01.ovh.smile.ci` déjà en wildcard, aucun DNS à ajouter) :
  `certbot certonly --webroot -w /var/www/html -d webmail.cloud.dev01.ovh.smile.ci --key-type ecdsa`
- Recharger Apache : `sudo kill -USR1 $(cat /run/httpd/httpd.pid)` (`systemctl reload httpd`
  échoue sur dev01, cf. § console).

**Pièges (lab 2026-10-01)** : (1) nommer les fichiers `aa-webmail.cloud.dev01.ovh.smile.ci*.conf` — `vps-wildcard.conf`
(`ServerAlias *.cloud.dev01…`) se charge avant `webmail*` et capte sinon l'hôte (ACME 404 / 503) ; (2) Zimbra n'écoute que
sur `127.0.0.1:8443` de vm-admin et firewalld refuse dev01 : publier via Docker, sans toucher à firewalld —
`docker run -d --restart=always --name webmail-fwd --network synelia-cloud-backend_default -p 192.168.26.240:8443:8443 alpine/socat TCP-LISTEN:8443,fork,reuseaddr TCP:zimbra-all:443`,
et le vhost proxie vers `https://192.168.26.240:8443`.

**Vérification** : `curl -ksI https://webmail.cloud.dev01.ovh.smile.ci/ | head -3` doit répondre
depuis Internet (login Zimbra), puis `POST /v1/web/emails/{id}/ouverture` doit rendre un lien
`https://webmail.cloud.dev01.ovh.smile.ci/service/preauth?authtoken=…` qui connecte sans mot de
passe (jeton 60 s, `expire` dans la réponse).

## Comptes FTP/SFTP d'un hébergement (`POST /web/hebergements/{id}/comptes-fichiers`)

Les accès fichiers sont provisionnés par **conteneurs Docker sur le VPS** de l'hébergement
(projet Compose dédié `/srv/synelia/fichiers`, même logique que les moteurs de bases et les
sites) — deux services :
- `sftp` : `atmoz/sftp`, port `2222`, chaque compte **chrooté dans son dossier** (montage
  hôte → `/home/<utilisateur>`, jamais l'arborescence entière du VPS) ;
- `ftp` : `delfer/alpine-ftp-server`, port `21` (+ passif `21000-21010`), comptes via `USERS`.

`web_hebergement.service.appliquer_comptes_fichiers()` régénère `users.conf`/`docker-compose.yml`
depuis la base après chaque création/modification/suppression de compte, les **écrit par SFTP**
(`ecrire_fichier` — aucun mot de passe en ligne de commande distante), puis lance
`docker compose up -d` (idempotent). En simulation : no-op ; en réel sans SSH/IP : échec franc
424, jamais un compte annoncé « actif » sans serveur.

**À valider en lab** (non prouvable depuis le poste de test, le VPS n'est pas routable) :
`ssh <vps> 'docker compose -f /srv/synelia/fichiers/docker-compose.yml ps'` (deux conteneurs
`running`) puis un vrai login `sftp -P 2222 <utilisateur>@<ip>` / `ftp <ip>`.
Images et formats d'env retenus d'après leur documentation publique — à confirmer au premier
déploiement réel (un `docker logs` tranche).

## Bases du VPS (hébergement Web) : 5 moteurs + export/import réels

Chaque hébergement reçoit **cinq** moteurs partagés en conteneurs Docker (cloud-init
`construire_cloud_init` / `_compose_bases`), sans ports publiés (joignables seulement depuis
le réseau Docker `synelia` de la VM, donc par les sites) :
`bases-mariadb` (`mariadb:11`), `bases-mysql` (`mysql:8`), `bases-postgres` (`postgres:16`),
`bases-mongodb` (`mongo:7`, root via `MONGO_INITDB_ROOT_*`), `bases-redis` (`redis:7`).
Un `ServeurBases` est exposé par moteur (l'interface « Databases » les liste tous).

**CRUD réel** (via SSH dans le conteneur, `executer_sql_bases` → `commande_bases`) :
- SQL (mariadb/mysql/postgresql) : `CREATE/DROP DATABASE`, `CREATE USER`/`GRANT`/`ALTER`/`DROP`,
  rotation root (`ALTER USER`).
- MongoDB : ordres **mongosh** (`db.getSiblingDB(...).createCollection/dropDatabase/createUser/
  updateUser/dropUser`, `mongorestore`/`mongodump`) — mêmes endpoints, dialecte JS.
- Redis : pas de bases nommées → 422 franc sur base/utilisateur ; seule la rotation
  `requirepass` s'applique (`CONFIG SET` + `REWRITE`).

**Export/import réels** (`base.export`/`base.import`) : dump produit dans le conteneur
(`mariadb-dump`/`mysqldump`/`pg_dump`/`mongodump`), encodé base64 sur le canal SSH, décodé
côté backend puis déposé dans MinIO (bucket `synelia-sauvegardes-bases`, clé
`bases/<hebergement>/<base>-<horodatage>.<ext>` = `archiveId`). L'import relit l'archive de
MinIO, l'écrit en base64 sur le VPS (SFTP) puis restaure (`mariadb`/`mysql`/`psql`/`mongorestore`).
Archive absente : 404 ; Redis : 422. En simulation, un contenu factice est réellement
déposé/relu dans le stockage objet en mémoire (le flux export→import reste testable sans infra).

**À valider en lab** (VPS non routable depuis le poste de test) : créer une base, y écrire une
ligne via `docker compose exec`, exporter, supprimer la base, importer l'archive, vérifier la
ligne restaurée — pour chacun des 4 moteurs concernés.

## Dépannage de démo (2026-10-01)

- **Load balancer Octavia bloqué** (`PENDING_UPDATE`/`ERROR`, jobs d'hébergement ou de projet qui
  n'avancent plus) : `CTRL1_ROOT_PASSWORD=… scripts/fix-octavia-lb.sh`, puis relancer le job.
- **Domaine par défaut des environnements/aperçus** : `SYNELIA_DOMAINE_APPS_DEFAUT` (défaut
  `synelia.app`). Le poser sur un domaine demo* dont la zone OVH pointe vers dev01.
- **Création d'hébergement Web** : vérifiée de bout en bout (fiche d'un domaine → « Attacher un
  hébergement » → job `hebergement.creer` `done`). Un échec « validation error for ServeurBases »
  signale un contrat `moteur` plus étroit que les cinq moteurs posés par cloud-init.
- **Supprimer un Espace Cloud** exige qu'il soit vide (`409 espace_non_vide`).
- **Tout le réseau flottant `192.168.20.0/24` injoignable depuis dev01 (503 public, `ping 192.168.20.9`
  KO, API qui ne joint plus le cluster PaaS)** : sur l'hyperviseur dev01, le vNIC externe de ctrl1
  (`virsh domiflist openstack-lab_ctrl1` → source `smile320`, ex. `vnet992`) peut n'être plus
  rattaché au pont. `bridge link | grep vnet992` vide → `ip link set vnet992 master smile320`,
  attendre ~30 s (STP listening → forwarding).

## Stockage objet : réplication vers un second site

Versioning et verrouillage (WORM, mode conformité) n'ont besoin d'aucun réglage. La réplication
d'un bucket demande une seconde instance RustFS, joignable depuis la première ; sans elle, l'API
répond `422 non_porte`. À poser sur `api` **et** `worker` :

| Variable | Rôle |
|---|---|
| `SYNELIA_MINIO_REPLICATION_URL` | Adresse S3 du second site, vue depuis l'API et la première instance |
| `SYNELIA_MINIO_REPLICATION_USER` / `_PASSWORD` | Compte administrateur de cette instance |
| `SYNELIA_MINIO_REPLICATION_SITE` | Site servi, `GBM` par défaut |

RustFS refuse une cible en boucle locale (`127.0.0.1`). MinIO verrouille un bucket à sa création
seulement, et la réplication n'y est pas prise en charge (l'image n'embarque que `rc`). Ni l'un ni
l'autre n'écrit de journaux d'accès par bucket : l'API les refuse. Les tests contre un vrai serveur
sont dans `packages/openstack/tests/test_minio_rustfs_cli.py`, en-tête « Réglages d'un bucket ».
