#!/usr/bin/env bash
# Rôle Proxmox du portail. C'est aussi ce qu'il faut poser sur un socle client.
# Sur une grappe, `GRAPPE=1 ./role.sh` ajoute la migration, la réplication et la haute
# disponibilité (que Proxmox range sous `Sys.Console`).
set -euo pipefail
PRIVS="VM.Allocate VM.Audit VM.Backup VM.Clone VM.Config.CDROM VM.Config.CPU VM.Config.Cloudinit \
VM.Config.Disk VM.Config.HWType VM.Config.Memory VM.Config.Network VM.Config.Options \
VM.GuestAgent.Audit VM.GuestAgent.FileRead VM.GuestAgent.FileWrite VM.GuestAgent.Unrestricted VM.PowerMgmt \
VM.Snapshot VM.Snapshot.Rollback \
Datastore.AllocateSpace Datastore.Allocate Datastore.Audit \
Pool.Allocate Pool.Audit SDN.Allocate SDN.Audit SDN.Use Sys.Audit Sys.Modify \
Group.Allocate User.Modify Permissions.Modify"
[ -z "${GRAPPE:-}" ] || PRIVS="$PRIVS VM.Migrate VM.Replicate Sys.Console"
pveum role add SyneliaPortail --privs "$PRIVS" 2>/dev/null ||
  pveum role modify SyneliaPortail --privs "$PRIVS"
