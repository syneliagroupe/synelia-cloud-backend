#!/usr/bin/env bash
# Cible `k8s` des projets sur ce labo : un k3s d'un nœud dans une VM à part, puis l'API relancée
# avec le vrai pilote Kubernetes. Après `web.sh prepare` ; ensuite `web.sh projet_k8s`.
set -euo pipefail
ici=$(cd "$(dirname "$0")" && pwd)
export BASE=${BASE:-/root/web-lab}
VMID=${VMID:-900}
# Le réseau de la zone Web : il sort sur Internet et l'hôte y est.
pont=$(ip -br a | awk '$3 == "10.90.0.1/22" {print $1; exit}')
ip=10.90.3.200
if ! qm status "$VMID" 2>/dev/null; then
  qm clone 9000 "$VMID" --name k3s
  qm set "$VMID" --memory 3072 --cores 2 --net0 "virtio,bridge=$pont" --nameserver 1.1.1.1 \
    --ipconfig0 "ip=$ip/22,gw=10.90.0.1" --sshkeys /root/.ssh/id_ed25519.pub --ciuser labo
  qm resize "$VMID" scsi0 20G
  qm start "$VMID"
fi
dans() { ssh -o StrictHostKeyChecking=no -o ConnectTimeout=5 "labo@$ip" "$@"; }
until dans true; do sleep 3; done
dans 'command -v k3s >/dev/null || curl -sfL https://get.k3s.io |
  sudo INSTALL_K3S_EXEC="--disable traefik,servicelb,metrics-server" sh -'
dans sudo cat /etc/rancher/k3s/k3s.yaml | sed "s/127.0.0.1/$ip/" >"$BASE/k3s.yaml"
# Le binaire de k3s est aussi kubectl, dès qu'il en porte le nom.
[ -x /usr/local/bin/kubectl ] || { dans cat /usr/local/bin/k3s >/usr/local/bin/kubectl &&
  chmod +x /usr/local/bin/kubectl; }
cat >"$BASE/api_k8s.py" <<'P'
import sys

from synelia_openstack import k8s_workload

# Le mode simulé du labo simulerait aussi Kubernetes : ici, lui seul est réel.
k8s_workload.obtenir = lambda: k8s_workload.K8sWorkloadReel()
sys.argv = ["synelia", "api"]
from synelia.__main__ import main

main()
P
export SYNELIA_PAAS_CLUSTER_ID=labo SYNELIA_PAAS_KUBECONFIG_PATH=$BASE/k3s.yaml
API="uv run python $BASE/api_k8s.py" "$ici/web.sh" relancer
echo "OK k3s"
