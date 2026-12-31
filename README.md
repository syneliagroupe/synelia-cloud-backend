# synelia-cloud-backend

> **Ce dépôt ne reçoit plus de changements.** Le développement continue dans `syneliagroupe/synelia-cloud`, dossier `apps/api`.

Backend Python de [synelia-cloud](https://github.com/jvkassi/synelia-cloud), le portail Next.js de
Synelia Cloud. Il sert **le contrat `openapi.json` du portail** (514 opérations, 364 chemins, 218 schémas)
sans Blesta, sur l'OpenStack de Synelia — variante Python du plan directeur
([`docs/PLAN-DIRECTEUR-PYTHON.md`](docs/PLAN-DIRECTEUR-PYTHON.md)).

## Démarrer

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh          # uv + Python 3.13
uv sync
uv run synelia api --rechargement                         # http://localhost:4000/v1 · docs : /v1/docs
uv run pytest -q                                          # tests
uv run python tools/contrat_diff.py                       # couverture du contrat (servie ⊇ contrat)
```

Compte d'amorçage : `admin@synelia.cloud` / `Synelia!2026` (variables `SYNELIA_SEED_*`). Sans
`SYNELIA_DATABASE_URL`, SQLite local ; avec Postgres 18 (`docker compose up -d postgres`), RLS par organisation.

```bash
docker compose up -d            # postgres 18, valkey 8, temporal + ui (8233), mailpit (8025), api (4000), worker
```

### Sans infrastructure : démo et tests de bout en bout

```bash
uv sync && tools/e2e/api.sh     # http://127.0.0.1:4000/v1, base neuve à chaque lancement
```

Amont entièrement simulé, socles OpenStack et Proxmox imités (`SYNELIA_SIMULER_SOCLES=1`),
paiement Paystack simulé sans clé, et tout appel sortant bloqué par un proxy mort. La graine
(`synelia/graine.py`, `SYNELIA_GRAINE_DEMO=1`) ajoute à l'amorçage un socle Proxmox, ouvre
le socle OpenStack au client `kanga@demo.synelia.cloud` et le socle Proxmox au client
`lagune@demo.synelia.cloud` (mot de passe `Demo!2026`), et crée l'Espace et une VM de chacun.
Elle pose ensuite, pour les trois organisations, une ressource de chaque collection
(`synelia/graine_ressources.py`) ; `test_demo_publique.py` refuse une liste vide.
Côté portail, `bun run demo` et `bun run test:e2e` le lancent eux-mêmes.

La même pile sert la démo publique sur Vercel (`vercel.json`, `api/index.py`) : base Postgres
Neon, `SYNELIA_GRAINE_DEMO=1`, et une tâche planifiée qui remet tout à zéro chaque nuit
(`/v1/interne/demo/reinitialiser`, active seulement quand `CRON_SECRET` et `SYNELIA_GRAINE_DEMO` sont posés).

## Architecture (résumé)

- `apps/synelia` — l'application, deux rôles : `synelia api | worker` (le worker porte aussi l'horloge des tâches planifiées, `synelia.planification` ; `synelia planification` en donne l'aperçu). Un module par domaine du
  contrat dans `synelia/modules/` (routeur découvert automatiquement), dépendances `deps/` (contexte, RBAC,
  pagination, confirmation), moteur des travaux `travaux/` (local en ligne ou Temporal).
- `packages/contract` — `openapi.json` copié du frontend, `modeles.py` **généré** (datamodel-codegen),
  `operations.py` (index), `rbac.json` (38 actions × 10 rôles), `workflows.json` (41 travaux).
  Re-synchroniser : `uv run tools/contrat_sync.py ../synelia-cloud`.
- `packages/db` — SQLAlchemy 2 asyncio ; tables identité/audit/travaux dédiées, `ressources` typée par le
  contrat pour le reste ([ADR 0001](docs/ADR/0001-persistance-depot-typee.md)).
- `packages/openstack` — paires `Simule` / `OpenStack` (openstacksdk) par domaine ; connecteurs amont.
- `packages/kernel` — erreurs du contrat, configuration, UUID v7, argent (FCFA entiers), chiffrement, journal.

## Déploiement

- **Vercel** (préversions par branche, API seule, amont simulé) : `api/index.py` + `vercel.json` ;
  voir [`docs/runbooks/deploiement-vercel-github.md`](docs/runbooks/deploiement-vercel-github.md) et
  [ADR 0002](docs/ADR/0002-vercel-et-travaux-en-ligne.md).
- **Docker / Dokploy / Kubernetes** (production, près du lab) : `Dockerfile` unique, `docker-compose.yml`.
- **Mise en service** (ordre, réglages, contrôles, retour arrière) :
  [`docs/runbooks/mise-en-service.md`](docs/runbooks/mise-en-service.md).
- **CI** : `.github/workflows/ci.yml` (ruff, pytest, couverture du contrat, image) ; `vercel.yml` (déploiement
  par Actions si l'intégration Git native n'est pas utilisée).

## État réel (2026-09-07)

Tout l'univers Infrastructure provisionne de vraies ressources OpenStack (`SYNELIA_FOURNISSEUR=openstack`) :
VM/Espaces/Kubernetes/LB/Réseau/Volumes/Bases/Buckets, Web Cloud (DNS Designate, SSL, hébergements réels avec
Docker+Traefik, messagerie Zimbra, relais SMTP réel) et le PaaS (`projets` cible `k8s` sur Magnum, cible `vm`
sur une VM dédiée). La facturation produit de vraies factures et les notifie par email. Restent simulés par
décision : `services_manages` (sauf WordPress, PrestaShop, Matomo et Drive, installés sur l'hébergement web du
domaine quand `SYNELIA_SERVICES_OUVERTS` les nomme ; tout le reste est refusé hors démo simulée), le registrar de domaines (pas de partenaire TLD), et
le pipeline `/applications`+`/deploiements`. Le worker lance les plans de
sauvegarde et les sauvegardes web à leur échéance (toutes les 5 min) et supprime chaque nuit à 5 h les copies
dont la rétention est passée ; la dernière copie d'une ressource reste tant que son plan existe.
Détails et historique : [`docs/runbooks/lab-openstack.md`](docs/runbooks/lab-openstack.md).

## Écrire un module

[`docs/GUIDE-MODULE.md`](docs/GUIDE-MODULE.md). Module de référence : `modules/espaces/`. Sa section
« Invariants durs » est obligatoire : `asyncio.to_thread` sur tout appel SDK synchrone (sinon gel de l'API
pour tous les tenants), statuts écrits limités aux Literals du contrat, réconciliation à la lecture.
