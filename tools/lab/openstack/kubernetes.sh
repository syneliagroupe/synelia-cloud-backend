#!/usr/bin/env bash
# Kubernetes managé sur un labo installé avec MAGNUM=1, à lancer en root sur `ctrl` après
# `configurer.sh` : grappe de gestion k3s, Cluster API, pilote magnum-cluster-api, deux modèles.
# Mêmes versions que dev01 (docs/runbooks/lab-openstack.md). Rejouable.
set -euo pipefail
cd /root
pilote=${PILOTE:-0.38.2}
set +u; . /opt/stack/devstack/openrc admin admin >/dev/null; set -u

command -v k3s >/dev/null || curl -sfL https://get.k3s.io |
  INSTALL_K3S_VERSION=v1.31.5+k3s1 sh -s - --disable traefik,servicelb,metrics-server --write-kubeconfig-mode 600
command -v helm >/dev/null || curl -fsSL https://get.helm.sh/helm-v3.19.0-linux-amd64.tar.gz |
  tar -xz -C /usr/local/bin --strip-components 1 linux-amd64/helm
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
until kubectl get nodes 2>/dev/null | grep -q ' Ready'; do sleep 3; done
kubectl label node --all openstack-control-plane=enabled --overwrite
if ! kubectl get ns capo-system >/dev/null 2>&1; then
  # Fourni sans cert-manager : `clusterctl init` le pose lui-même.
  curl -fsSL -o capo.sh "https://raw.githubusercontent.com/vexxhost/magnum-cluster-api/v$pilote/hack/setup-capo.sh"
  bash capo.sh
fi

install -d -o stack -g stack /opt/stack/.kube
install -m 600 -o stack -g stack $KUBECONFIG /opt/stack/.kube/config
# Depuis un dossier que `stack` peut lire : pip suit les paquets éditables de DevStack.
cd /opt/stack
sudo -u stack /opt/stack/data/venv/bin/pip install -q "magnum-cluster-api==$pilote"
# Le pilote passe par eventlet, que le Magnum de DevStack 2026.2 n'utilise plus (fils natifs) : un
# appel sur plusieurs ne revenait jamais, dont la montée de version.
sed -i 's/tpool\.Proxy(/(/' /opt/stack/data/venv/lib/python3*/site-packages/magnum_cluster_api/{driver,monitor}.py
crudini --set /etc/magnum/magnum.conf cluster_template kubernetes_allowed_network_drivers calico,cilium
crudini --set /etc/magnum/magnum.conf cluster_template kubernetes_default_network_driver calico
crudini --set /etc/magnum/magnum.conf nova_client api_version 2.15
crudini --set /etc/magnum/magnum.conf certificates cert_manager_type x509keypair
crudini --set /etc/magnum/magnum.conf trust cluster_user_trust True
systemctl kill -s KILL devstack@magnum-cond # son arrêt propre ne se termine jamais
systemctl restart devstack@magnum-api devstack@magnum-cond

# Le pilote de volumes des clusters cherche encore Cinder sous `volumev3`, absent de DevStack 2026.2.
openstack service show volumev3 >/dev/null 2>&1 || {
  url=$(openstack endpoint list --service block-storage --interface public -f value -c URL)
  openstack service create --name cinderv3 volumev3 >/dev/null
  openstack endpoint create --region RegionOne volumev3 public "$url" >/dev/null
}

cd /root
openstack flavor show g1.k8s >/dev/null 2>&1 ||
  openstack flavor create g1.k8s --vcpus 2 --ram 3072 --disk 20 >/dev/null
until openstack coe cluster template list >/dev/null 2>&1; do sleep 5; done
for v in v1.33.12 v1.34.8; do
  image=ubuntu-24.04-kube-$v
  openstack image show $image >/dev/null 2>&1 || {
    curl -fsSL -o k.img "https://github.com/vexxhost/capo-image-elements/releases/download/2026.05-7/ubuntu-24.04-$v.qcow2"
    openstack image create $image --public --disk-format qcow2 --container-format bare \
      --property os_distro=ubuntu --file k.img >/dev/null
    rm k.img
  }
  openstack coe cluster template show k8s-$v >/dev/null 2>&1 ||
    openstack coe cluster template create k8s-$v --public --image $image \
      --external-network public --dns-nameserver 8.8.8.8 --master-lb-enabled \
      --master-flavor g1.k8s --flavor g1.k8s --network-driver calico \
      --docker-storage-driver overlay2 --coe kubernetes --label kube_tag=$v
done
echo "Kubernetes prêt."
