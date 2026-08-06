#!/usr/bin/env bash
# Configure the dedicated HSB-facing NIC on a devkit.
# Safe remote form after `labctl deploy`:
#   ssh <host> 'IFACE=<nic> BRIDGE_IP=192.168.0.2 bash ~/determinism-lab/scripts/nic_setup.sh'
# HOST_IP defaults to 192.168.0.101/24. BRIDGE_IP is the bridge address registered for this host.
set -euo pipefail

IFACE="${IFACE:-${1:-}}"
HOST_IP="${HOST_IP:-192.168.0.101/24}"
# CAM_IP and HSB_IP remain compatibility aliases, but one canonical name prevents NIC/PTP drift.
BRIDGE_IP="${BRIDGE_IP:-${CAM_IP:-${HSB_IP:-}}}"
ALLOW_MANAGEMENT_IFACE="${ALLOW_MANAGEMENT_IFACE:-0}"
APPROVE_UNMARKED_TAKEOVER="${APPROVE_UNMARKED_TAKEOVER:-0}"
NET_CLASS_ROOT="${DETERMINISM_NET_CLASS_ROOT:-/sys/class/net}"

if [ -z "$IFACE" ] || [ -z "$BRIDGE_IP" ]; then
  echo "usage: IFACE=<dedicated sensor-bridge NIC> BRIDGE_IP=<bridge IPv4> $0" >&2
  echo "Both values are required and must come from the reviewed device/cabling record." >&2
  exit 2
fi

for command_name in ip nmcli ethtool ping sudo grep awk hostname tr; do
  command -v "$command_name" >/dev/null 2>&1 || {
    echo "nic_setup.sh: required command is missing: $command_name" >&2
    exit 2
  }
done
sudo -n true >/dev/null 2>&1 || {
  echo "nic_setup.sh: noninteractive sudo is required; ask the device owner to authorize it." >&2
  exit 2
}

[[ "$IFACE" =~ ^[A-Za-z0-9_.:-]+$ ]] || {
  echo "nic_setup.sh: invalid interface name: $IFACE" >&2
  exit 2
}
[ -d "$NET_CLASS_ROOT/$IFACE" ] || {
  echo "nic_setup.sh: interface does not exist: $IFACE" >&2
  exit 2
}
valid_ipv4() {
  local value="$1" octet
  local -a parts
  IFS=. read -r -a parts <<< "$value"
  [ "${#parts[@]}" -eq 4 ] || return 1
  for octet in "${parts[@]}"; do
    [[ "$octet" =~ ^[0-9]{1,3}$ ]] && [ "$((10#$octet))" -le 255 ] || return 1
  done
}
host_address="${HOST_IP%/*}"
host_prefix="${HOST_IP#*/}"
valid_ipv4 "$host_address" && [[ "$HOST_IP" == */* ]] && [[ "$host_prefix" =~ ^[0-9]+$ ]] \
  && [ "$((10#$host_prefix))" -le 32 ] || {
  echo "nic_setup.sh: HOST_IP must be IPv4 CIDR, got $HOST_IP" >&2; exit 2;
}
valid_ipv4 "$BRIDGE_IP" || {
  echo "nic_setup.sh: BRIDGE_IP must be a plain IPv4 address, got $BRIDGE_IP" >&2; exit 2;
}
[ "$host_address" != "$BRIDGE_IP" ] || {
  echo "nic_setup.sh: HOST_IP and BRIDGE_IP must identify different endpoints" >&2; exit 2;
}
case "$ALLOW_MANAGEMENT_IFACE" in 0|1) ;; *)
  echo "nic_setup.sh: ALLOW_MANAGEMENT_IFACE must be 0 or 1" >&2; exit 2 ;;
esac
case "$APPROVE_UNMARKED_TAKEOVER" in 0|1) ;; *)
  echo "nic_setup.sh: APPROVE_UNMARKED_TAKEOVER must be 0 or 1" >&2; exit 2 ;;
esac

# Bringing up a NetworkManager profile can drop the SSH path. Refuse any default-route or current
# SSH management interface before the first mutation. Override only with device-owner approval.
default_ifaces=" $(ip -o route show default 2>/dev/null | awk '{print $5}' | tr '\n' ' ')"
ssh_connection="${SSH_CONNECTION:-}"
ssh_peer="${ssh_connection%% *}"
ssh_iface=""
if [ -n "$ssh_peer" ] && [ "$ssh_peer" != "$ssh_connection" ]; then
  ssh_iface=$(ip -o route get "$ssh_peer" 2>/dev/null \
    | awk '{for (i=1; i<=NF; i++) if ($i=="dev") {print $(i+1); exit}}')
fi
management_iface=0
case "$default_ifaces" in *" $IFACE "*) management_iface=1 ;; esac
[ -n "$ssh_iface" ] && [ "$IFACE" = "$ssh_iface" ] && management_iface=1
if [ "$ALLOW_MANAGEMENT_IFACE" != 1 ] && [ "$management_iface" = 1 ]; then
  echo "nic_setup.sh: refusing management interface $IFACE before NetworkManager mutation." >&2
  echo "Use the dedicated HSB link. A device owner may set ALLOW_MANAGEMENT_IFACE=1 explicitly." >&2
  exit 2
fi

CON="hololink-$IFACE"
BACKUP_CON="determinism-lab-rollback-${IFACE//[^A-Za-z0-9_.-]/_}-$$"
CON_OWNER="determinism-lab-v1:$IFACE"
had_connection=0
was_active=0
committed=0
mutation_started=0
backup_ready=0
rollback_failed=0

rollback_connection() {
  local rc=$?
  set +e
  if [ "$committed" -ne 1 ] && [ "$mutation_started" -eq 1 ]; then
    echo "nic_setup.sh: restoring the pre-change NetworkManager state" >&2
    sudo -n nmcli con down "$CON" >/dev/null 2>&1 || true
    sudo -n nmcli con delete "$CON" >/dev/null 2>&1 || rollback_failed=1
    if [ "$had_connection" -eq 1 ] && [ "$backup_ready" -eq 1 ]; then
      sudo -n nmcli con clone "$BACKUP_CON" "$CON" >/dev/null 2>&1 || rollback_failed=1
      if [ "$was_active" -eq 1 ]; then
        sudo -n nmcli con up "$CON" >/dev/null 2>&1 || rollback_failed=1
      fi
    fi
  fi
  if [ "$backup_ready" -eq 1 ] && { [ "$committed" -eq 1 ] || [ "$rollback_failed" -eq 0 ]; }; then
    sudo -n nmcli con delete "$BACKUP_CON" >/dev/null 2>&1 || rollback_failed=1
  fi
  if [ "$rollback_failed" -ne 0 ]; then
    echo "nic_setup.sh: ERROR: NetworkManager rollback failed; inspect $CON before retrying" >&2
    [ "$backup_ready" -eq 0 ] \
      || echo "nic_setup.sh: recovery clone retained as $BACKUP_CON" >&2
    [ "$rc" -ne 0 ] || rc=1
  fi
  exit "$rc"
}
trap rollback_connection EXIT

if nmcli -t -f NAME con show | grep -Fqx "$CON"; then
  had_connection=1
  bound_iface=$(nmcli -g connection.interface-name con show "$CON")
  [ -z "$bound_iface" ] || [ "$bound_iface" = "$IFACE" ] || {
    echo "nic_setup.sh: connection $CON belongs to $bound_iface, not $IFACE" >&2
    exit 2
  }
  stable_id=$(nmcli -g connection.stable-id con show "$CON")
  if [ "$stable_id" != "$CON_OWNER" ] && [ "$APPROVE_UNMARKED_TAKEOVER" != 1 ]; then
    echo "nic_setup.sh: refusing to modify unmarked NetworkManager connection $CON" >&2
    echo "After device-owner review, repeat once with APPROVE_UNMARKED_TAKEOVER=1." >&2
    exit 2
  fi
  [ "$stable_id" = "$CON_OWNER" ] \
    || echo "nic_setup.sh: explicit takeover approved for connection $CON" >&2
  if nmcli -t -f NAME con show --active | grep -Fqx "$CON"; then
    was_active=1
  fi
  # Install the trap before cloning. If the clone itself fails, mutation_started remains zero and
  # the original profile is left untouched.
  sudo -n nmcli con clone "$CON" "$BACKUP_CON" >/dev/null
  backup_ready=1
  mutation_started=1
else
  mutation_started=1
  sudo -n nmcli con add con-name "$CON" ifname "$IFACE" type ethernet ip4 "$HOST_IP"
fi
sudo -n nmcli con modify "$CON" connection.stable-id "$CON_OWNER"
sudo -n nmcli con modify "$CON" ipv4.method manual ipv4.addresses "$HOST_IP"
# Replace the managed route rather than appending duplicates/stale bridge addresses on reruns.
sudo -n nmcli con modify "$CON" ipv4.routes "$BRIDGE_IP/32"
sudo -n nmcli con modify "$CON" 802-3-ethernet.mtu 4096
# Ring tuning is an optimization and is not supported by every NIC; all required mutations above
# and all reachability postconditions below remain fail-closed.
sudo -n nmcli con modify "$CON" ethtool.ring-rx 4096 \
  || echo "WARN: ring-rx 4096 not supported on $IFACE" >&2
sudo -n nmcli con up "$CON"

host_label="${HOSTNAME:-$(hostname)}"
echo "--- $host_label: $IFACE configured ---"
ip -o -4 addr show dev "$IFACE" | grep -Fq " $HOST_IP " || {
  echo "nic_setup.sh: exact address $HOST_IP was not observed on $IFACE" >&2; exit 1;
}
route_readback=$(ip -o route get "$BRIDGE_IP")
printf '%s\n' "$route_readback" | grep -Fq "dev $IFACE" \
  && printf '%s\n' "$route_readback" | grep -Fq "src $host_address" || {
  echo "nic_setup.sh: route readback does not bind $BRIDGE_IP to $IFACE from $host_address" >&2
  exit 1
}
ip -o link show dev "$IFACE" | grep -Eq ' mtu 4096([[:space:]]|$)' || {
  echo "nic_setup.sh: MTU 4096 was not observed on $IFACE" >&2; exit 1;
}
ethtool -g "$IFACE" 2>/dev/null | grep -A4 "Current hardware" || true
if ping -c 3 -W 2 "$BRIDGE_IP"; then
  echo "HSB camera $BRIDGE_IP REACHABLE"
else
  echo "nic_setup.sh: HSB camera $BRIDGE_IP is not reachable; check link/camera power." >&2
  exit 1
fi
committed=1
