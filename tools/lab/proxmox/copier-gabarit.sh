#!/usr/bin/env bash
# Copie un gabarit sur un autre nœud de la grappe. Le portail reconnaît la copie à son étiquette
# `copie-de-<VMID>`, ne l'affiche pas en double, et y clone les VM de ce nœud.
# À jouer en root sur le nœud du gabarit. Usage : copier-gabarit.sh VMID NŒUD [STOCKAGE]
set -euo pipefail
VMID=$1 NOEUD=$2 STOCKAGE=${3:-}
NEUF=$(pvesh get /cluster/nextid)
NOM=$(qm config "$VMID" | awk '/^name:/{print $2}')
qm clone "$VMID" "$NEUF" --full 1 --name "$NOM" ${STOCKAGE:+--storage "$STOCKAGE"}
qm set "$NEUF" --tags "copie-de-$VMID"
qm migrate "$NEUF" "$NOEUD"
pvesh create "/nodes/$NOEUD/qemu/$NEUF/template"
echo "Gabarit $VMID copié sur $NOEUD : $NEUF"
