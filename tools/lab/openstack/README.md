# Labo OpenStack jetable

Un vrai OpenStack (DevStack) sur trois VM iximiuz Labs, pour essayer les pilotes de
`packages/openstack` et `packages/fournisseurs/synelia_fournisseurs/openstack.py`, puis le portail.
Un contrôleur (`ctrl`, 172.16.0.10) avec Keystone, Nova, Neutron/OVN, Cinder, Glance, Octavia et
Designate, et deux calculs (`comp1`, `comp2`).

| Fichier | Rôle |
|---|---|
| `installer.sh` | DevStack, à lancer sur les trois nœuds en même temps ; le rôle vient du nom d'hôte |
| `configurer.sh` | sur `ctrl` : migration entre calculs, gabarits, types de volume, image Ubuntu ; écrit `/root/synelia-lab.env` |
| `reveil.sh` | posé en service : adresses, NAT et mode de virtualisation après un redémarrage |
| `essai.sh` | `test_lab_openstack.py` contre cet OpenStack ; accepte les arguments de pytest |
| `kubernetes.sh` | sur `ctrl` installé avec `MAGNUM=1` : k3s, Cluster API, pilote Magnum, deux versions proposées |
| `portail.sh declare socle` | l'essai de mise en service d'un socle neuf, étape par étape ; il ne laisse rien |
| `portail.sh` | l'application contre cet OpenStack ; `portail.sh api` la laisse sur :4000 |

## Démarrer

Playground `flexbox`, réseau 172.16.0.0/24, trois machines `ctrl` (second disque vierge pour
Cinder), `comp1` et `comp2` (`nestedVirt: true`). Puis en root, sur chaque nœud :

    git clone https://github.com/syneliagroupe/synelia-cloud-backend.git
    cd synelia-cloud-backend/tools/lab/openstack && ./installer.sh

et sur `ctrl` : `./configurer.sh && ./essai.sh && ./portail.sh`.

Tout ce qui dépasse 45 s se lance détaché : `setsid nohup … > journal 2>&1 < /dev/null &`.

`portail.sh` accepte `bases postgresql 16 17`, `reseau` et `reprise`, et `declare` devant n'importe
lequel pour passer par un OpenStack déclaré dans l'administration. Compter 13 minutes pour `bases`,
7 pour `reseau`. Deux essais à la fois au plus, et `reprise` seul : il compte les copies du socle.
Un essai arrêté en route se reprend sur sa base : `LABO_BASE=… ./portail.sh …`, chemin affiché au départ.
`interruption` tue le worker pendant une création et vérifie que rien ne reste.

## Deux OpenStack à la fois

Playground à deux machines nommées `solo1` et `solo2` (4 CPU, 8 Gio, `nestedVirt: true`) : chacune
porte un OpenStack entier, sans Octavia ni Designate, en huit minutes. `./installer.sh` puis
`./configurer.sh` sur les deux, et `./portail.sh deux` sur `solo1`. Un essai par machine à la fois.

## Kubernetes

Une machine `ctrl` et une `comp1` (4 CPU, 8 Gio chacune, second disque sur `ctrl`), installées avec
`MAGNUM=1 ./installer.sh` : Magnum prend la place de Designate. Puis sur `ctrl` :
`./configurer.sh && ./kubernetes.sh && ./portail.sh declare k8s_magnum`. Huit minutes pour le premier
cluster. Une montée de version met trois nœuds à la fois sur `comp1` : lui donner 10 Gio d'échange.

Deux écarts de DevStack 2026.2 que `kubernetes.sh` rattrape, sans équivalent sur un Kolla : Cinder n'y
est plus publié sous `volumev3`, et Magnum n'y tourne plus sous eventlet, dont le pilote dépend.

## Limites

Des calculs de 4 Gio : `reveil.sh` surévalue mémoire et disque pour que Nova y place un palier de
4 Gio, avec 6 Gio d'échange. C'est un réglage de labo, pas un exemple.

DevStack coupe les machines net avant un redimensionnement (`shutdown_timeout = 0`), là où Nova leur
laisse normalement 60 s. C'est gardé : les bases doivent s'en relever.
