# Mise en service

Ordre : **OpenStack sur un labo, dev01, console web, application mobile**. Chaque étape attend que
la précédente soit vérifiée : la console a besoin des routes du nouveau backend, l'application
aussi. Rien de ce qui suit n'est encore déployé (état du 31 décembre 2026).

Trois choses restent **éteintes** à la fin : la facturation automatique, les quatre services
managés et les certificats payants. Voir [Ce qui reste éteint](#ce-qui-reste-éteint).

## 1. OpenStack sur un labo

Proxmox VE a été essayé pour de vrai. Les pilotes OpenStack l'ont été le 31 décembre 2026 sur un
[OpenStack jetable](../../tools/lab/openstack/README.md) (DevStack 2026.2, trois nœuds) : la colonne
« Labo jetable » dit ce qui y a réussi. Avant dev01, rejouer sur un OpenStack comme le sien (Kolla)
au moins les lignes « pas essayé ».

**Préparer**

- Une API à part, sur une base neuve, branchée sur un projet OpenStack de test :
  [Brancher le backend sur le lab](lab-openstack.md#brancher-le-backend-sur-le-lab).
- Les six gabarits publics des bases managées :
  [liste et commande](lab-openstack.md#gabarits-nova-des-bases-managées). Un palier sans gabarit
  exact est refusé (`422`).
- Plusieurs processus par API OpenStack (Nova, Glance, Neutron, Cinder, Keystone) : avec un seul,
  l'envoi d'un instantané bloque tout le reste plus de 45 s.
- Des calculs aux processeurs compatibles : sinon Nova refuse la migration à chaud, et le portail
  répond `424`.
- Sur un calcul, de quoi loger le plus gros gabarit vendu : un redimensionnement sans hôte assez
  grand est refusé (`424`), la machine reste comme avant.
- `shutdown_timeout` de Nova à 60 s au moins (sa valeur par défaut) : redimensionner arrête d'abord
  la machine, et une base a besoin de ce temps pour se fermer.
- `SYNELIA_ENV=production` et `SYNELIA_SEED_DEMO=false`, comme sur dev01. Jamais
  `SYNELIA_GRAINE_DEMO` ni `SYNELIA_SIMULER_SOCLES`.

**Essayer, dans cet ordre**

| Essai | Réussi quand | Labo jetable |
|---|---|---|
| Créer un Espace | projet, réseau et passerelle existent dans OpenStack | oui |
| VM avec IP publique et deux cartes réseau | l'adresse affichée est celle de Neutron et répond | oui |
| Redimensionner, retirer une carte, faire un instantané, restaurer | Nova et la fiche disent la même chose | oui |
| Volume : créer, attacher, détacher | visible dans la VM | oui |
| Base managée, puis changement de palier | le gabarit Nova change, la base répond | PostgreSQL 16, MySQL 8.0, MariaDB 10.11, MongoDB 7.0 et Redis 7.2 : réplica, palier, disque agrandi ; retour à un instant donné pour les trois premiers |
| Load balancer avec poids et contrôle de santé | le trafic suit les poids | oui |
| Tunnel IPsec | l'état affiché est celui de la passerelle de l'Espace (strongSwan, pas Neutron) et le trafic passe | oui, entre deux Espaces |
| Cluster Kubernetes | les nœuds sont `Ready`, le kubeconfig fonctionne | oui, à un serveur de contrôle : application publiée, volume, nœud ajouté puis retiré, 1.33.12 → 1.34.8, suppression. Pas essayé : trois serveurs de contrôle, modules |
| Plan de sauvegarde échu, puis test de reprise | la copie apparaît seule en 5 minutes ; la machine temporaire démarre, puis disparaît | oui : copie, exercice, restauration |
| Hébergement web, WordPress, Drive | le site répond, la copie se restaure | pas essayé |
| Arrêter le worker pendant une création, le relancer | le travail finit en échec, aucun serveur ne reste, la relance aboutit | oui, sur une VM et une base |
| Deux OpenStack déclarés ensemble | chaque Espace vit sur le sien, supprimer l'un ne touche pas l'autre | oui |
| Supprimer l'Espace | plus aucune ressource dans le projet | oui |

**Revenir en arrière** : supprimer les Espaces depuis le portail, puis vérifier le projet avec
`openstack server list`, `volume list`, `floating ip list`, `loadbalancer list` et
`coe cluster list`. Un cluster, un load balancer ou une IP créés dans une étape interrompue ne sont
pas nettoyés tout seuls.

## 2. dev01

### Réglages

À poser dans le fichier d'environnement que lit la pile, pour `api` **et** `worker`. Une variable
absente de `docker-compose.dev01.yml` n'atteint pas le conteneur.

| Variable | Valeur | Sans elle |
|---|---|---|
| `FORWARDED_ALLOW_IPS` | adresse du proxy inverse vue par l'API | les limites et restrictions par adresse portent sur le proxy, pas sur le client |
| `SYNELIA_URL_PUBLIQUE` | adresse HTTPS de l'API | les hôtes de projets et l'entrée web ne joignent pas le portail |
| `SYNELIA_MINIO_URL_HOTES` | stockage objet, joignable depuis les VM et clusters de projets | les copies des bases de projet restent à côté de la base |
| `SYNELIA_VICTORIALOGS_URL` | VictoriaLogs, collecteur posé selon [journaux.md](journaux.md) | la recherche de journaux répond `424` |
| `SYNELIA_VICTORIAMETRICS_URL` | VictoriaMetrics | pas d'historique de mesures |
| `SYNELIA_ACME_URL` | répertoire d'**essai** d'abord, voir [certificats-web.md](certificats-web.md) | la commande d'un certificat répond `424` |
| `SYNELIA_COURRIEL_SPF`, `SYNELIA_COURRIEL_DKIM_SELECTEUR` | ce que la plateforme publie vraiment | les clients voient « À corriger » ou « Absent » |
| `SYNELIA_SMTP_ADMIN_*` | compte d'envoi | ni invitation, ni alerte, ni relance |
| `SYNELIA_ACCES_TEMPORAIRE_REQUIS` | `true` (défaut) | à `false`, l'équipe entre chez un client sans ouvrir d'accès |
| `SYNELIA_MINIO_REPLICATION_*` | seulement s'il existe un [second site](lab-openstack.md#stockage-objet--réplication-vers-un-second-site) | la réplication est refusée (`422`) |
| `SYNELIA_VPS_ZONE_BACKEND_ID` | seulement pour une **nouvelle** zone web, voir [zone-web-proxmox.md](zone-web-proxmox.md) | la zone existante ne bouge pas |
| `SYNELIA_FACTURATION_AUTO` | vide | |
| `SYNELIA_SERVICES_OUVERTS` | vide | |

`PAYSTACK_SECRET_KEY` a un effet nouveau : dès qu'elle est posée, un client doit avoir prépayé le
premier mois TTC pour créer un Espace (`402 avance_requise`). L'équipe Synelia n'est pas concernée.

### Préparer

1. **DNS.** Publier l'enregistrement SPF nommé par `SYNELIA_COURRIEL_SPF`, avec l'adresse qui
   envoie vraiment, et activer la signature DKIM sous le sélecteur choisi.
2. **Domaines du relais.** Le relais SMTP n'accepte que les domaines d'expédition déclarés. Prévenir
   les clients et compléter leur liste.
3. **Place pour les sauvegardes.** Dans les dix minutes qui suivent le démarrage, tous les plans et
   hébergements web en retard sont copiés, quatre à la fois. À 5 h UTC, les copies dont l'expiration
   affichée est passée sont **supprimées**, sauf les copies immuables et la dernière d'un plan
   existant. Compter la place, et prolonger avant le déploiement ce qui doit rester.
4. **Clés d'API.** Une clé à portée limitée a besoin de `org.dashboard.view` pour les lectures
   communes. Trouver celles qui ne l'ont pas, puis prévenir leur propriétaire ou compléter la portée :

   ```sql
   SELECT id, org_id, nom FROM cles_api
   WHERE revoquee_le IS NULL AND jsonb_array_length(portee::jsonb) > 0
     AND NOT portee::jsonb @> '["org.dashboard.view"]';
   ```
5. **Rôles limités à un Espace.** Un rôle vaut maintenant pour toute l'organisation ; un membre qui
   n'en a qu'un limité passe en lecture seule. Leur redonner un rôle après accord du client :

   ```sql
   SELECT org_id, utilisateur_id, role, scope_type FROM memberships WHERE scope_type <> 'org';
   ```
6. **Aucun travail en cours.** Un Espace dont la création traverse la mise à jour peut sauter une
   étape. Attendre que cette requête ne rende rien :

   ```sql
   SELECT id, type, statut, started_at FROM travaux WHERE statut IN ('queued', 'running');
   ```
7. **Rôle Postgres.** `api`, `worker` et `relais-smtp` se connectent avec le rôle applicatif
   restreint, `synelia_app`. En production ils refusent de démarrer avec un autre ; ailleurs, le
   journal de démarrage porte `postgres.role_non_restreint`. Une base neuve reçoit ce rôle toute
   seule. Sur une base existante, choisir `SYNELIA_APP_DB_PASSWORD` (lettres et chiffres, il entre
   dans une URL), le poser dans le fichier d'environnement, puis jouer le script une fois `api`,
   `worker` et `relais-smtp` arrêtés, juste après la copie de la base :

   ```bash
   $C up -d postgres                                  # reprend la variable et le script
   $C exec -T postgres sh /docker-entrypoint-initdb.d/role-applicatif.sh
   ```

   Il se rejoue sans risque, y compris pour changer le mot de passe. Sur une base neuve, le rejouer
   après le premier démarrage : il confie le journal d'audit au propriétaire de la base. L'essayer d'abord sur le labo.

Ces requêtes se lancent avec le propriétaire de la base, sinon l'isolation par ligne en cache
une partie.

### Déployer

L'image doit être **reconstruite** : elle embarque maintenant `helm` et de nouvelles dépendances.
Redémarrer des conteneurs dont les sources sont montées ne suffit pas.

```bash
C="docker compose -f docker-compose.dev01.yml --env-file <fichier d'environnement>"

git rev-parse HEAD                                   # à noter : la version pour revenir
docker tag synelia-backend-dev01-api    synelia-backend-dev01-api:precedente
docker tag synelia-backend-dev01-worker synelia-backend-dev01-worker:precedente

$C stop worker api                                   # plus aucune écriture
$C exec -T postgres pg_dump -U synelia -Fc synelia > avant-mise-en-service.dump
pg_restore --list avant-mise-en-service.dump | head  # la copie se lit

git checkout master && git pull
$C up -d postgres                                    # puis le script du rôle Postgres, point 7
$C up -d --build api worker
docker compose -f docker-compose.relais-smtp.dev01.yml --env-file <fichier d'environnement> up -d --build
```

Avec `docker-compose.yml` et son `override`, la séquence est la même : pas de `-f` ni
`--env-file`, réglages dans `.env`, et des images nommées d'après le dossier (`docker compose images`).

Il n'y a pas de migration : aucune table n'a changé depuis le 20 novembre 2026, et le démarrage crée
les tables manquantes. Pour une base plus ancienne, `schema_diff.py` ci-dessous dit ce qui manque.

### Vérifier

| Contrôle | Attendu |
|---|---|
| `GET /healthz` | `statut: ok`, `env: production` |
| `$C exec api python tools/schema_diff.py` | sortie 0, aucun écart |
| `$C exec worker synelia planification` | les deux tâches de facturation « désactivée », les six autres avec leur dernière échéance |
| `$C logs worker` pendant dix minutes | les sauvegardes et alertes passent toutes les 5 minutes, sans échec répété |
| `/admin/sante` dans la console | chaque intégration posée répond |
| Se connecter depuis deux réseaux | deux adresses différentes dans les sessions du compte |
| Ouvrir un client depuis l'administration | refusé sans accès temporaire ; avec, une ligne au journal du client et un courriel |
| Créer un Espace et une VM, puis les supprimer | comme à l'étape 1 |
| Envoyer un message par le relais | accepté depuis un domaine déclaré, refusé (`550`) sinon |
| Lancer une copie de base de projet | elle est dans le stockage objet, pas sur l'hôte |

**À faire ensuite**

- Prévenir les organisations qui imposent le second facteur : un membre qui n'en a pas le crée à sa
  prochaine connexion.
- Réenregistrer les réglages des buckets existants, pour que versioning et verrouillage soient posés
  sur le stockage.
- Redéployer les services des projets, pour que leurs journaux portent le nom du client. Une base
  sans volume n'est pas touchée.
- Donner 1 Go de mémoire à une base MySQL de projet créée avec 512 Mo avant un gros import.
- Relancer un test de reprise avant d'en montrer le résultat à un client : les durées des anciens
  tests n'étaient pas mesurées.
- Quand un certificat d'essai a fait tout le parcours, passer `SYNELIA_ACME_URL` au répertoire réel.

### Revenir en arrière

Du plus petit geste au plus grand :

1. **Un comportement** : `SYNELIA_ACCES_TEMPORAIRE_REQUIS=false`, ou vider `SYNELIA_ACME_URL` ou
   `SYNELIA_SERVICES_OUVERTS`, puis `$C up -d api worker`.
2. **Les tâches planifiées** : `$C stop worker`. L'API répond encore, mais aucune création n'avance.
3. **La version**, sur la même base :

   ```bash
   $C stop worker api                 # attendre d'abord qu'aucun travail ne soit en cours
   docker tag synelia-backend-dev01-api:precedente    synelia-backend-dev01-api
   docker tag synelia-backend-dev01-worker:precedente synelia-backend-dev01-worker
   git checkout <version notée>       # le fichier compose, et les sources si elles sont montées
   $C up -d --no-build api worker
   ```

   La version du 20 novembre lit sans erreur une base remplie par la nouvelle : 715 lectures avec
   trois comptes, sur SQLite et l'amont simulé. Les écritures n'ont pas été essayées, ni la version
   exacte qui tourne sur dev01 si elle est différente. Remettre aussi l'ancienne console si elle a
   été remplacée.
4. **La base** : restaurer la copie perd tout ce qui a été fait depuis, et laisse dans OpenStack ou
   Proxmox des ressources que le portail ne connaît plus. En dernier recours seulement.

Une copie de sauvegarde supprimée à 5 h UTC ne revient dans aucun de ces cas. Pour garder la nuit de
décision, arrêter le worker avant 5 h.

## 3. Console web

Le travail est sur `claude/console-integration` du dépôt `synelia-cloud`. Le fusionner dans `main`
**met en production** : la décision revient au responsable du produit.

**D'abord sur dev01**, avec le backend de l'étape 2. `NEXT_PUBLIC_API_URL` est figée à la
construction : sans elle, la console affiche des données de démonstration.

```bash
bun run typecheck && bun run lint && bun run test
bun run test:e2e && bun run test:parcours            # contre le backend simulé
git rev-parse HEAD                                   # la version pour revenir
git checkout claude/console-integration && git pull
set -a && . ./.env.local && set +a
docker compose --profile prod up -d --build front-prod
```

**Vérifier** : se connecter comme client puis comme équipe Synelia, ouvrir une fiche de VM, une base,
un projet, une facture et l'administration ; aucun nom du jeu de démonstration n'apparaît.

**Puis en production**, une fois l'adresse de l'API de production choisie :

1. Poser dans Vercel `NEXT_PUBLIC_API_URL`, `NEXT_PUBLIC_WEB_DNS_ENTREE_A` et
   `NEXT_PUBLIC_WEB_DNS_ENTREE_WILDCARD_CNAME` pour l'environnement de production.
2. Vérifier que `SYNELIA_CORS_ORIGINES` de l'API contient l'adresse de la console.
3. Relire ce que la vitrine promet avec le responsable du produit : options, prix, certifications.
4. Fusionner dans `main`, puis contrôler qu'un déploiement est bien parti : il dépend de GitHub
   Actions et du quota quotidien de Vercel.

**Revenir en arrière** : sur dev01, reprendre la version notée et reconstruire. Sur Vercel, promouvoir
le déploiement précédent, puis annuler la fusion dans `main` pour que le prochain push ne la remette
pas en ligne.

La démo publique est à part : redéployer sa console **en même temps** que son API, car la nouvelle
graine remplit des écrans que l'ancienne console n'affiche pas correctement.

## 4. Application mobile

La PR 8 du dépôt `synelia-cloud-mobile` attend dev01, dont elle utilise les nouvelles routes. La
fusionner dans `master` lance une construction EAS de profil `preview`, branchée sur dev01.

1. Fusionner, puis contrôler sur EAS que la construction est partie.
2. L'installer sur un **vrai téléphone** : aucun essai n'y a encore été fait. Connexion avec second
   facteur, liste des ressources, arrêt d'une VM, approbation, facture, notification.
   `.maestro/smoke.yaml` rejoue le parcours de base.
3. Pour les magasins, il manque les adresses de production dans `eas.json`, le fichier
   `google-services.json` (secret EAS `GOOGLE_SERVICES_JSON`), les certificats Android et Apple
   (`eas credentials`) et le compte Apple. Le README du dépôt donne les commandes.

**Revenir en arrière** : réinstaller la construction précédente. Il n'y a pas de mise à jour à
distance : un téléphone garde sa version tant qu'on n'en installe pas une autre. Ne pas revenir à un
backend plus ancien en laissant la nouvelle application en service.

## Ce qui reste éteint

| Fonction | Avant d'allumer | Allumer | Éteindre |
|---|---|---|---|
| Factures et relances automatiques | facture électronique certifiée (FNE), mentions légales de l'émetteur, prix des bases confirmé (`COEF_BASE` dans `metrologie.py`), proratisation du premier mois tranchée | `synelia planification --le <date>` et relire chaque montant, puis `SYNELIA_FACTURATION_AUTO=true` | `false` ; une facture déjà envoyée le reste |
| WordPress, PrestaShop, Matomo, Drive | étape 1 réussie, un vrai domaine et un vrai certificat | `SYNELIA_SERVICES_OUVERTS='["wordpress"]'`, un service à la fois (`prestashop`, `analytics-web`, `drive-pro`) | retirer le nom : plus de commande, l'existant continue |
| Certificats `dv` et `wildcard` | compte chez une autorité commerciale | `SYNELIA_ACME_COMMERCIAL_URL`, `_EAB_KID`, `_EAB_HMAC` | les vider : la commande répond `424` |

Le cycle de facturation passe le 1er du mois à 2 h UTC et facture le mois précédent. Allumé en cours
de mois, il attend le 1er suivant. Pour que les premières factures partent le 1er février, l'allumer
après le 1er janvier à 2 h.
