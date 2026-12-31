# Certificats web

`/web/ssl` commande de vrais certificats à une autorité ACME, les pose sur l'entrée web et les
renouvelle. Les noms sans certificat commandé gardent celui que l'entrée obtient seule
(Let's Encrypt, par Traefik ou Certbot).

## Mettre en service

| Variable | Rôle |
|---|---|
| `SYNELIA_ACME_URL` | répertoire ACME des certificats gratuits (`letsencrypt`) |
| `SYNELIA_ACME_COMMERCIAL_URL`, `_EAB_KID`, `_EAB_HMAC` | autorité et compte des offres `dv` et `wildcard` |
| `SYNELIA_ACME_RESOLVEUR` | résolveur `ip[:port]` qui regarde les TXT avant de solliciter l'autorité |

Sans l'adresse d'une autorité, une plateforme réelle répond `424` : rien n'est dit « actif » sans
certificat. Commencer par l'autorité d'essai de Let's Encrypt
(`https://acme-staging-v02.api.letsencrypt.org/directory`) : ses quotas pardonnent.

La clé du compte ACME se dérive de la clé maîtresse : rien à sauvegarder, mais changer la clé
maîtresse change de compte. `ov` et `ev` demandent un contrôle humain, donc sont refusés.

## Déroulé (commande et renouvellement)

1. **Commande et preuve.** DNS : zone OVH si le domaine a été acheté ici, sinon zone Designate
   du client, sinon c'est à lui de poser le TXT. HTTP : seulement pour un nom que ses
   hébergements servent ; un joker exige le DNS.
2. **Validation.** Chez un client qui gère sa zone, le travail s'arrête en nommant le TXT
   attendu. `POST /web/ssl/{id}/validation` redonne la même valeur, puis reprend le travail dès
   que l'enregistrement est visible.
3. **Émission.** La clé naît ici et reste chiffrée dans les secrets de la fiche.
4. **Pose.** Proxmox : l'entrée Traefik relit le certificat au portail. dev01 : fichiers dans
   `/etc/pki/tls/synelia/<hôte>/`, puis rechargement d'Apache.

Un renouvellement qui échoue laisse l'ancien certificat servir. Chaque nuit à 3 h UTC, les
certificats en renouvellement automatique à moins de 30 jours de leur fin sont renouvelés. Si le
client gère sa zone, il doit poser le nouveau TXT à chaque fois.

## Tester sans autorité publique

`web_ssl/tests/test_acme_pebble.py` joue tout le parcours contre Pebble, l'autorité de test de
Let's Encrypt, et un vrai Traefik. Il est sauté si les binaires manquent ; son en-tête dit comment
les installer.

L'entrée dev01 et l'API OVH ne sont testées que contre des doublures.
