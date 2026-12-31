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
| `portail.sh` | l'application contre cet OpenStack ; `portail.sh api` la laisse sur :4000 |

## Démarrer

Playground `flexbox`, réseau 172.16.0.0/24, trois machines `ctrl` (second disque vierge pour
Cinder), `comp1` et `comp2` (`nestedVirt: true`). Puis en root, sur chaque nœud :

    git clone https://github.com/syneliagroupe/synelia-cloud-backend.git
    cd synelia-cloud-backend/tools/lab/openstack && ./installer.sh

et sur `ctrl` : `./configurer.sh && ./essai.sh && ./portail.sh`.

Tout ce qui dépasse 45 s se lance détaché : `setsid nohup … > journal 2>&1 < /dev/null &`.
