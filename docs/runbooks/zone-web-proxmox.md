# Zone web (hébergement, sites, Drive) sur Proxmox VE

Les serveurs d'hébergement web ne vivent pas dans l'Espace du client mais dans la zone web de la
plateforme (`SYNELIA_VPS_ZONE_ESPACE_ID`). C'est donc le backend de **cette zone** qui décide où
ils naissent. Le relais SMTP est un processus de la plateforme (`synelia relais-smtp`) : il sert
tous les clients, quel que soit leur socle, et n'a rien à installer ici.

État : joué contre des pilotes simulés (`tests/test_zone_web_proxmox.py`) et contre un Proxmox VE 9
réel, dans le labo (`tools/lab/proxmox/web.sh`, 31 décembre 2026). Reste à voir sur un vrai site :
un certificat Let's Encrypt et un visiteur venu d'Internet, que le labo ne permet pas.

## Mettre la zone sur Proxmox

1. Déclarer le backend Proxmox dans l'administration, avec son pont public, un gabarit Linux
   (agent invité actif) et un stockage de sauvegarde, puis une plage d'IP publiques.
2. Poser `SYNELIA_VPS_ZONE_ORG_ID` et `SYNELIA_VPS_ZONE_BACKEND_ID=<id du backend>`, puis
   `uv run synelia seed zone-vps`. Sans backend de cet id, rien n'est créé (journal
   `zone_vps.backend_inconnu`). Une zone qui existe déjà ne déménage pas : prendre un nouvel
   `SYNELIA_VPS_ZONE_ESPACE_ID`.
3. Commander un premier hébergement : l'entrée Traefik de la zone naît avec lui et prend une IP
   publique de la plage (secret `paas_vip` de la zone).
4. DNS : faire pointer sur cette IP le joker des noms provisoires et
   `SYNELIA_DOMAINE_DNS_ENTREE_A`.

L'entrée doit joindre le portail (`SYNELIA_URL_PUBLIQUE`) : elle y relit ses routes et les
certificats commandés, **clés privées comprises**. Cette adresse doit donc être en HTTPS. Les VM
doivent joindre Internet (Docker et ses images).

Le gabarit peut être une Debian 13 ou une Ubuntu. Compter 4 minutes pour le premier hébergement :
l'entrée, le clone, Docker et cinq moteurs de bases. Au repos, un hébergement avec un WordPress
occupe environ 1,2 Gio.

## Ce qui diffère d'OpenStack

| Sujet | Proxmox |
|---|---|
| Pilotage du serveur | agent invité QEMU, ni SSH ni cloud-init libre |
| Entrée publique | Traefik de la zone : HTTP, HTTPS (Let's Encrypt), un port TCP par SFTP |
| Certificat commandé | servi par le portail à l'entrée, qui le relit seule (voir `certificats-web.md`) |
| SFTP | ports 49000 à 51999 de l'entrée, ouverts par lots de 20 ; un lot neuf redémarre l'entrée |
| SSH direct | refusé (`422`) : pas d'IP publique par serveur |
| Sauvegarde | `vzdump` de la VM, au lieu d'une image Glance |
| VM absente à la lecture | hébergement marqué suspendu, jamais supprimé |

Une entrée créée avant la prise en charge du web n'a ni HTTPS ni SFTP : la recréer, ou laisser
le premier accès SFTP l'y ajouter.
