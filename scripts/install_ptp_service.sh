#!/usr/bin/env bash
# Install persistent PTP units for the HSB link. Run on the devkit only after nic_setup.sh.
#   IFACE=<nic> BRIDGE_IP=192.168.0.2 bash scripts/install_ptp_service.sh
#
# PTP bounds source/host clock alignment; it does not establish the receiver event represented by
# t1 and therefore does not promote t1-t0 to physical latency. Every HSB row still carries its own
# lock/offset and source-event qualification.
set -euo pipefail

BRIDGE_IP="${BRIDGE_IP:-${CAM_IP:-${HSB_IP:-}}}"
IFACE="${IFACE:-${1:-}}"
ALLOW_MANAGEMENT_IFACE="${ALLOW_MANAGEMENT_IFACE:-0}"
NET_CLASS_ROOT="${DETERMINISM_NET_CLASS_ROOT:-/sys/class/net}"
PTP4L_BIN="${DETERMINISM_PTP4L_BIN:-/usr/sbin/ptp4l}"
PHC2SYS_BIN="${DETERMINISM_PHC2SYS_BIN:-/usr/sbin/phc2sys}"
OWNER_MARKER=determinism-lab-v1
APPROVE_UNMARKED_TAKEOVER="${APPROVE_UNMARKED_TAKEOVER:-0}"
INSTALL_LOCK=/var/lib/determinism-lab/locks/ptp-installer.lock
RECOVERY_ROOT=/var/lib/determinism-lab/recovery

if [ -z "$IFACE" ] || [ -z "$BRIDGE_IP" ]; then
  echo "install_ptp_service.sh: IFACE and BRIDGE_IP are both required." >&2
  echo "Use the dedicated HSB link and the bridge address from the reviewed cabling record." >&2
  exit 2
fi

# Finish every preflight before writing configuration or units, so predictable setup failures do
# not leave a partially installed service generation.
for command_name in ip awk ethtool systemctl journalctl sudo tee mkdir grep tr sleep \
                    install mktemp cp rm mv cat readlink stat dirname flock chmod chown env cmp rmdir; do
  command -v "$command_name" >/dev/null 2>&1 || {
    echo "install_ptp_service.sh: required command is missing: $command_name" >&2
    exit 2
  }
done
case "$APPROVE_UNMARKED_TAKEOVER" in 0|1) ;; *)
  echo "install_ptp_service.sh: APPROVE_UNMARKED_TAKEOVER must be 0 or 1" >&2; exit 2 ;;
esac
sudo -n true >/dev/null 2>&1 || {
  echo "install_ptp_service.sh: noninteractive sudo is required." >&2
  exit 2
}

validate_existing_root_chain() {
  local path="$1" current=/ component owner_mode mode
  local -a components
  IFS=/ read -r -a components <<< "${path#/}"
  for component in "${components[@]}"; do
    [ -n "$component" ] || continue
    current="${current%/}/$component"
    sudo -n test ! -L "$current" || return 1
    sudo -n test -e "$current" || break
    owner_mode=$(sudo -n stat -Lc '%u:%a' "$current" 2>/dev/null || true)
    mode="${owner_mode#*:}"
    [ "${owner_mode%%:*}" = 0 ] && [[ "$mode" =~ ^[0-7]*[0145][0145]$ ]] || return 1
  done
}

[[ "$IFACE" =~ ^[A-Za-z0-9_.:-]+$ ]] && [ -d "$NET_CLASS_ROOT/$IFACE" ] || {
  echo "install_ptp_service.sh: interface does not exist or has an invalid name: $IFACE" >&2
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
valid_ipv4 "$BRIDGE_IP" || {
  echo "install_ptp_service.sh: BRIDGE_IP must be a plain IPv4 address, got $BRIDGE_IP" >&2
  exit 2
}
case "$ALLOW_MANAGEMENT_IFACE" in 0|1) ;; *)
  echo "install_ptp_service.sh: ALLOW_MANAGEMENT_IFACE must be 0 or 1" >&2; exit 2 ;;
esac
route_iface=$(ip -o route get "$BRIDGE_IP" 2>/dev/null \
  | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')
[ "$route_iface" = "$IFACE" ] || {
  echo "install_ptp_service.sh: route to $BRIDGE_IP uses ${route_iface:-none}, not $IFACE" >&2
  exit 2
}
# Installing ptp4l/phc2sys on the SSH or default-route interface can disrupt the management clock
# and connectivity. Require a dedicated link unless a device owner makes the override explicit.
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
  echo "install_ptp_service.sh: refusing management interface $IFACE before service installation." >&2
  echo "Use the dedicated HSB link. A device owner may set ALLOW_MANAGEMENT_IFACE=1 explicitly." >&2
  exit 2
fi
timestamp_caps=$(ethtool -T "$IFACE" 2>/dev/null) || {
  echo "install_ptp_service.sh: cannot query hardware timestamp support on $IFACE" >&2
  exit 2
}
printf '%s\n' "$timestamp_caps" | grep -Eq 'PTP Hardware Clock:[[:space:]]*[0-9]+' || {
  echo "install_ptp_service.sh: $IFACE has no usable PTP hardware clock" >&2
  exit 2
}
for capability in hardware-transmit hardware-receive hardware-raw-clock; do
  printf '%s\n' "$timestamp_caps" | grep -Fq "$capability" || {
    echo "install_ptp_service.sh: $IFACE lacks timestamp capability $capability" >&2
    exit 2
  }
done

# Custom daemon paths become ExecStart in a root service. Validate the canonical executable and
# every parent directory so a root-owned file cannot be swapped through a user-writable parent.
for variable in PTP4L_BIN PHC2SYS_BIN; do
  binary="${!variable}"
  canonical=$(readlink -f "$binary" 2>/dev/null || true)
  [ -n "$canonical" ] && [[ "$canonical" =~ ^/[A-Za-z0-9_./+-]+$ ]] \
    && [ -f "$canonical" ] && [ -x "$canonical" ] || {
    echo "install_ptp_service.sh: required linuxptp binary is missing: $binary" >&2
    exit 2
  }
  path_to_check="$canonical"
  while :; do
    owner_mode=$(stat -Lc '%u:%a' "$path_to_check" 2>/dev/null) || {
      echo "install_ptp_service.sh: cannot establish ownership of $path_to_check" >&2
      exit 2
    }
    mode="${owner_mode#*:}"
    if [ "${owner_mode%%:*}" != 0 ] || ! [[ "$mode" =~ ^[0-7]*[0145][0145]$ ]]; then
      echo "install_ptp_service.sh: refusing writable/non-root path component: $path_to_check" >&2
      exit 2
    fi
    [ "$path_to_check" = / ] && break
    path_to_check=$(dirname "$path_to_check")
  done
  printf -v "$variable" '%s' "$canonical"
done

# One root-owned lock serializes the complete three-file/service transaction across every
# interface, controller and agent. The privileged re-exec repeats all hardware preflights while
# holding the lock, closing the check/use gap between concurrent installers. Predictable hardware
# and binary failures above remain strictly read-only.
if [ "${DETERMINISM_PTP_INSTALL_LOCKED:-0}" != 1 ]; then
  validate_existing_root_chain "$(dirname "$INSTALL_LOCK")" || {
    echo "install_ptp_service.sh: unsafe installer lock directory chain" >&2
    exit 2
  }
  sudo -n install -d -o root -g root -m 0700 "$(dirname "$INSTALL_LOCK")"
  validate_existing_root_chain "$(dirname "$INSTALL_LOCK")" || exit 2
  sudo -n test ! -L "$INSTALL_LOCK" || {
    echo "install_ptp_service.sh: refusing symlink installer lock" >&2; exit 2;
  }
  if ! sudo -n test -e "$INSTALL_LOCK"; then
    printf '' | sudo -n tee "$INSTALL_LOCK" >/dev/null
    sudo -n chown root:root "$INSTALL_LOCK"
    sudo -n chmod 0600 "$INSTALL_LOCK"
  fi
  sudo -n test -f "$INSTALL_LOCK" && ! sudo -n test -L "$INSTALL_LOCK" \
    && [ "$(sudo -n stat -Lc '%u:%g:%a' "$INSTALL_LOCK" 2>/dev/null || true)" = 0:0:600 ] || {
      echo "install_ptp_service.sh: unsafe installer lock $INSTALL_LOCK" >&2
      exit 2
    }
  exec sudo -n flock -w 10 "$INSTALL_LOCK" env \
    DETERMINISM_PTP_INSTALL_LOCKED=1 \
    IFACE="$IFACE" BRIDGE_IP="$BRIDGE_IP" \
    ALLOW_MANAGEMENT_IFACE="$ALLOW_MANAGEMENT_IFACE" \
    NET_CLASS_ROOT="$NET_CLASS_ROOT" \
    DETERMINISM_NET_CLASS_ROOT="$NET_CLASS_ROOT" \
    DETERMINISM_PTP4L_BIN="$PTP4L_BIN" DETERMINISM_PHC2SYS_BIN="$PHC2SYS_BIN" \
    APPROVE_UNMARKED_TAKEOVER="$APPROVE_UNMARKED_TAKEOVER" \
    SSH_CONNECTION="${SSH_CONNECTION:-}" \
    bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/install_ptp_service.sh" "$@"
fi
[ "$EUID" -eq 0 ] || {
  echo "install_ptp_service.sh: locked transaction must run as root" >&2
  exit 2
}
echo "sensor bridge at $BRIDGE_IP is routed through PTP-capable $IFACE"

CONF=/etc/linuxptp/hsb-ptp.conf
UNIT_PTP=/etc/systemd/system/hsb-ptp4l.service
UNIT_PHC=/etc/systemd/system/hsb-phc2sys.service

validate_root_chain() {
  local path="$1" current=/ component owner_mode mode
  local -a components
  IFS=/ read -r -a components <<< "${path#/}"
  for component in "${components[@]}"; do
    [ -n "$component" ] || continue
    current="${current%/}/$component"
    sudo -n test ! -L "$current" || {
      echo "install_ptp_service.sh: refusing symlink in privileged path: $current" >&2
      return 1
    }
    sudo -n test -e "$current" || break
    owner_mode=$(sudo -n stat -Lc '%u:%a' "$current" 2>/dev/null || true)
    mode="${owner_mode#*:}"
    [ "${owner_mode%%:*}" = 0 ] && [[ "$mode" =~ ^[0-7]*[0145][0145]$ ]] || {
      echo "install_ptp_service.sh: unsafe privileged path component: $current ($owner_mode)" >&2
      return 1
    }
  done
}
validate_root_chain /etc/systemd/system
validate_root_chain /etc/linuxptp
validate_root_chain "$RECOVERY_ROOT"
if sudo -n test -e "$RECOVERY_ROOT"; then
  [ "$(sudo -n stat -Lc '%u:%g:%a' "$RECOVERY_ROOT" 2>/dev/null || true)" = 0:0:700 ] || {
    echo "install_ptp_service.sh: recovery root must be root:root 0700" >&2; exit 2;
  }
else
  sudo -n install -d -o root -g root -m 0700 "$RECOVERY_ROOT"
fi
validate_root_chain "$RECOVERY_ROOT"
local_tmp=
root_tx=
committed=0
transaction_started=0
restore_failed=0
had_conf=0; had_ptp_unit=0; had_phc_unit=0; created_linuxptp=0
old_ptp_enabled=$(systemctl is-enabled hsb-ptp4l.service 2>/dev/null || true)
old_phc_enabled=$(systemctl is-enabled hsb-phc2sys.service 2>/dev/null || true)
old_ptp_active=$(systemctl is-active hsb-ptp4l.service 2>/dev/null || true)
old_phc_active=$(systemctl is-active hsb-phc2sys.service 2>/dev/null || true)

for state in "$old_ptp_enabled" "$old_phc_enabled"; do
  case "$state" in
    enabled|enabled-runtime|disabled|not-found) ;;
    *) echo "install_ptp_service.sh: unstable/unknown prior enablement: $state" >&2; exit 2 ;;
  esac
done
for state in "$old_ptp_active" "$old_phc_active"; do
  case "$state" in active|inactive|unknown) ;;
    *) echo "install_ptp_service.sh: a prior PTP service is not stable ($state); retry later" >&2; exit 2 ;;
  esac
done
for pair in "$old_ptp_enabled:$old_ptp_active" "$old_phc_enabled:$old_phc_active"; do
  enabled_state=${pair%%:*}; active_state=${pair#*:}
  if [ "$active_state" = active ] && [[ "$enabled_state" != enabled* ]]; then
    echo "install_ptp_service.sh: refusing active but non-enabled prior service" >&2; exit 2
  fi
  if [ "$active_state" = unknown ] && [ "$enabled_state" != not-found ]; then
    echo "install_ptp_service.sh: inconsistent prior service state" >&2; exit 2
  fi
done
[ "$old_phc_active" != active ] || [ "$old_ptp_active" = active ] || {
  echo "install_ptp_service.sh: refusing active PHC consumer without active PTP producer" >&2
  exit 2
}

restore_enablement() {
  local service="$1" state="$2"
  sudo -n systemctl unmask "$service" >/dev/null 2>&1 || restore_failed=1
  case "$state" in
    enabled) sudo -n systemctl enable "$service" >/dev/null 2>&1 || restore_failed=1 ;;
    enabled-runtime) sudo -n systemctl enable --runtime "$service" >/dev/null 2>&1 || restore_failed=1 ;;
  esac
}

rollback_ptp() {
  local rc=$?
  set +e
  if [ "$committed" -ne 1 ] && [ "$transaction_started" -eq 1 ]; then
    echo "install_ptp_service.sh: restoring the previous PTP service generation" >&2
    # Stop consumers before producers, and disable the staged generation while its unit files
    # still exist. Only then restore the exact prior file objects and service state.
    sudo -n systemctl stop hsb-phc2sys.service >/dev/null 2>&1 || restore_failed=1
    sudo -n systemctl stop hsb-ptp4l.service >/dev/null 2>&1 || restore_failed=1
    sudo -n systemctl disable hsb-ptp4l.service hsb-phc2sys.service \
      >/dev/null 2>&1 || restore_failed=1
    for row in \
      "$had_conf:$root_tx/old.conf:$CONF" \
      "$had_ptp_unit:$root_tx/old.ptp:$UNIT_PTP" \
      "$had_phc_unit:$root_tx/old.phc:$UNIT_PHC"; do
      IFS=: read -r had source destination <<< "$row"
      if [ "$had" -eq 1 ]; then
        sudo -n rm -rf "$destination" || restore_failed=1
        sudo -n cp -a "$source" "$destination" || restore_failed=1
      else
        sudo -n rm -rf "$destination" || restore_failed=1
      fi
    done
    if [ "$created_linuxptp" -eq 1 ]; then
      sudo -n rmdir /etc/linuxptp || restore_failed=1
    fi
    sudo -n systemctl daemon-reload >/dev/null 2>&1 || restore_failed=1
    restore_enablement hsb-ptp4l.service "$old_ptp_enabled"
    restore_enablement hsb-phc2sys.service "$old_phc_enabled"
    case "$old_ptp_active" in active) sudo -n systemctl start hsb-ptp4l.service >/dev/null 2>&1 || restore_failed=1 ;;
      *) sudo -n systemctl stop hsb-ptp4l.service >/dev/null 2>&1 || restore_failed=1 ;; esac
    case "$old_phc_active" in active) sudo -n systemctl start hsb-phc2sys.service >/dev/null 2>&1 || restore_failed=1 ;;
      *) sudo -n systemctl stop hsb-phc2sys.service >/dev/null 2>&1 || restore_failed=1 ;; esac
    [ "$(systemctl is-enabled hsb-ptp4l.service 2>/dev/null || true)" = "$old_ptp_enabled" ] || restore_failed=1
    [ "$(systemctl is-enabled hsb-phc2sys.service 2>/dev/null || true)" = "$old_phc_enabled" ] || restore_failed=1
    [ "$(systemctl is-active hsb-ptp4l.service 2>/dev/null || true)" = "$old_ptp_active" ] || restore_failed=1
    [ "$(systemctl is-active hsb-phc2sys.service 2>/dev/null || true)" = "$old_phc_active" ] || restore_failed=1
    if [ "$old_ptp_active" = active ] || [ "$old_phc_active" = active ]; then
      restored_ptp_pid=$(systemctl show hsb-ptp4l.service -p MainPID --value 2>/dev/null || true)
      restored_phc_pid=$(systemctl show hsb-phc2sys.service -p MainPID --value 2>/dev/null || true)
      restored_ptp_start=$(systemctl show hsb-ptp4l.service -p ExecMainStartTimestampMonotonic --value 2>/dev/null || true)
      restored_phc_start=$(systemctl show hsb-phc2sys.service -p ExecMainStartTimestampMonotonic --value 2>/dev/null || true)
      restored_ptp_restarts=$(systemctl show hsb-ptp4l.service -p NRestarts --value 2>/dev/null || true)
      restored_phc_restarts=$(systemctl show hsb-phc2sys.service -p NRestarts --value 2>/dev/null || true)
      sleep 6
      if [ "$old_ptp_active" = active ]; then
        [ "$(systemctl show hsb-ptp4l.service -p MainPID --value 2>/dev/null || true)" = "$restored_ptp_pid" ] \
          && [ "$(systemctl show hsb-ptp4l.service -p ExecMainStartTimestampMonotonic --value 2>/dev/null || true)" = "$restored_ptp_start" ] \
          && [ "$(systemctl show hsb-ptp4l.service -p NRestarts --value 2>/dev/null || true)" = "$restored_ptp_restarts" ] \
          || restore_failed=1
      fi
      if [ "$old_phc_active" = active ]; then
        [ "$(systemctl show hsb-phc2sys.service -p MainPID --value 2>/dev/null || true)" = "$restored_phc_pid" ] \
          && [ "$(systemctl show hsb-phc2sys.service -p ExecMainStartTimestampMonotonic --value 2>/dev/null || true)" = "$restored_phc_start" ] \
          && [ "$(systemctl show hsb-phc2sys.service -p NRestarts --value 2>/dev/null || true)" = "$restored_phc_restarts" ] \
          || restore_failed=1
      fi
    fi
  fi
  if [ "$restore_failed" -eq 0 ] && [ -n "$root_tx" ]; then
    sudo -n rm -rf "$root_tx" >/dev/null 2>&1 || restore_failed=1
  fi
  [ -z "$local_tmp" ] || rm -rf "$local_tmp" || restore_failed=1
  if [ "$restore_failed" -ne 0 ]; then
    echo "install_ptp_service.sh: ERROR: rollback failed; quarantine these PTP units until manually inspected" >&2
    echo "install_ptp_service.sh: prior root-owned files retained at $root_tx" >&2
    [ "$rc" -ne 0 ] || rc=1
  fi
  exit "$rc"
}
trap rollback_ptp EXIT
local_tmp=$(mktemp -d)
root_tx=$(sudo -n mktemp -d "$RECOVERY_ROOT/ptp.XXXXXXXXXXXX")

for service in hsb-ptp4l.service hsb-phc2sys.service; do
  dropins=$(systemctl show "$service" -p DropInPaths --value 2>/dev/null || true)
  [ -z "$dropins" ] || {
    echo "install_ptp_service.sh: refusing unreviewed systemd drop-ins for $service: $dropins" >&2
    exit 2
  }
done
for row in "$UNIT_PTP:$old_ptp_enabled" "$UNIT_PHC:$old_phc_enabled"; do
  unit_path=${row%%:*}; prior_enabled=${row#*:}
  if sudo -n test -e "$unit_path" \
      && sudo -n grep -Fq "DETERMINISM_LAB_OWNER=$OWNER_MARKER" "$unit_path"; then
    grep -Fxq 'WantedBy=multi-user.target' "$unit_path" \
      && ! grep -Eq '^(Alias|Also|RequiredBy|UpheldBy)=' "$unit_path" || {
        echo "install_ptp_service.sh: marked prior unit has nonstandard enablement topology" >&2
        exit 2
      }
  elif [ "$prior_enabled" = enabled ] || [ "$prior_enabled" = enabled-runtime ]; then
    echo "install_ptp_service.sh: refusing enabled unmarked PTP service; disable/review first" >&2
    exit 2
  fi
done

for row in "$CONF:# DETERMINISM_LAB_OWNER=$OWNER_MARKER" \
           "$UNIT_PTP:Environment=DETERMINISM_LAB_OWNER=$OWNER_MARKER" \
           "$UNIT_PHC:Environment=DETERMINISM_LAB_OWNER=$OWNER_MARKER"; do
  destination="${row%%:*}"
  marker="${row#*:}"
  if { sudo -n test -e "$destination" || sudo -n test -L "$destination"; } \
      && ! sudo -n grep -Fq "$marker" "$destination"; then
    if [ "$APPROVE_UNMARKED_TAKEOVER" != 1 ]; then
      echo "install_ptp_service.sh: refusing to overwrite unmarked path $destination" >&2
      echo "After device-owner review, repeat once with APPROVE_UNMARKED_TAKEOVER=1." >&2
      exit 2
    fi
    echo "install_ptp_service.sh: explicit takeover approved for $destination" >&2
  fi
done

for row in "$CONF:old.conf:had_conf" "$UNIT_PTP:old.ptp:had_ptp_unit" \
           "$UNIT_PHC:old.phc:had_phc_unit"; do
  IFS=: read -r source backup flag <<< "$row"
  if sudo -n test -e "$source" || sudo -n test -L "$source"; then
    sudo -n cp -a "$source" "$root_tx/$backup"
    printf -v "$flag" '%s' 1
  fi
done
transaction_started=1

if sudo -n test -e /etc/linuxptp; then
  [ "$(sudo -n stat -Lc '%u:%g:%a' /etc/linuxptp 2>/dev/null || true)" = 0:0:755 ] || {
    echo "install_ptp_service.sh: /etc/linuxptp must be root:root 0755" >&2; exit 2;
  }
else
  sudo -n install -d -o root -g root -m 0755 /etc/linuxptp
  created_linuxptp=1
fi

cat > "$local_tmp/hsb-ptp.conf" <<'CONFEOF'
# DETERMINISM_LAB_OWNER=determinism-lab-v1
# NVIDIA Holoscan sensor bridge: PTP over L2 at a 1/2 second interval.
[global]
logSyncInterval -1
logMinDelayReqInterval -1
network_transport L2
CONFEOF

cat > "$local_tmp/hsb-ptp4l.service" <<UNITEOF
[Unit]
Description=PTP grandmaster toward the Holoscan sensor bridge (${IFACE})
Wants=network.target
After=network.target

[Service]
Type=simple
Environment=DETERMINISM_LAB_OWNER=determinism-lab-v1
ExecStart=${PTP4L_BIN} -i ${IFACE} -f ${CONF}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNITEOF

cat > "$local_tmp/hsb-phc2sys.service" <<UNITEOF
[Unit]
Description=Discipline the ${IFACE} PHC from CLOCK_REALTIME
Wants=hsb-ptp4l.service
After=hsb-ptp4l.service

[Service]
Type=simple
Environment=DETERMINISM_LAB_OWNER=determinism-lab-v1
ExecStart=${PHC2SYS_BIN} -c ${IFACE} -s CLOCK_REALTIME -O 0 -S 0.0001
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNITEOF

for row in "$local_tmp/hsb-ptp.conf:$CONF" \
           "$local_tmp/hsb-ptp4l.service:$UNIT_PTP" \
           "$local_tmp/hsb-phc2sys.service:$UNIT_PHC"; do
  IFS=: read -r source destination <<< "$row"
  sudo -n install -o root -g root -m 0644 "$source" "$destination.tmp.$$"
  sudo -n mv -f "$destination.tmp.$$" "$destination"
  sudo -n cmp -s "$source" "$destination" || {
    echo "install_ptp_service.sh: installed bytes differ for $destination" >&2; exit 1;
  }
done
sudo -n systemctl daemon-reload
old_ptp_start=$(systemctl show hsb-ptp4l.service -p ExecMainStartTimestampMonotonic \
  --value 2>/dev/null || true)
old_phc_start=$(systemctl show hsb-phc2sys.service -p ExecMainStartTimestampMonotonic \
  --value 2>/dev/null || true)
# Stop the consumer first, then its PTP producer. A failed stop is fatal: merely observing an
# already-running old process after `enable --now` is not proof the staged generation ran.
sudo -n systemctl stop hsb-phc2sys.service
sudo -n systemctl stop hsb-ptp4l.service
sudo -n systemctl reset-failed hsb-ptp4l.service hsb-phc2sys.service 2>/dev/null || true
sudo -n systemctl enable hsb-ptp4l.service hsb-phc2sys.service
sudo -n systemctl restart hsb-ptp4l.service
systemctl is-active --quiet hsb-ptp4l.service
sudo -n systemctl restart hsb-phc2sys.service
systemctl is-active --quiet hsb-phc2sys.service

initial_ptp_pid=$(systemctl show hsb-ptp4l.service -p MainPID --value)
initial_phc_pid=$(systemctl show hsb-phc2sys.service -p MainPID --value)
initial_ptp_start=$(systemctl show hsb-ptp4l.service -p ExecMainStartTimestampMonotonic --value)
initial_phc_start=$(systemctl show hsb-phc2sys.service -p ExecMainStartTimestampMonotonic --value)
initial_ptp_restarts=$(systemctl show hsb-ptp4l.service -p NRestarts --value)
initial_phc_restarts=$(systemctl show hsb-phc2sys.service -p NRestarts --value)
[[ "$initial_ptp_pid" =~ ^[1-9][0-9]*$ && "$initial_phc_pid" =~ ^[1-9][0-9]*$ \
   && "$initial_ptp_start" =~ ^[1-9][0-9]*$ && "$initial_phc_start" =~ ^[1-9][0-9]*$ \
   && "$initial_ptp_restarts" = 0 && "$initial_phc_restarts" = 0 ]] || {
  echo "install_ptp_service.sh: PTP process generation was not stable after restart" >&2; exit 1;
}

sleep 8
echo "--- state ---"
systemctl is-enabled hsb-ptp4l hsb-phc2sys || true
if systemctl is-active --quiet hsb-ptp4l \
   && systemctl is-active --quiet hsb-phc2sys; then
  echo "hsb-ptp4l and hsb-phc2sys are active"
else
  echo "install_ptp_service.sh: one or both PTP services are inactive" >&2
  exit 1
fi
new_ptp_start=$(systemctl show hsb-ptp4l.service -p ExecMainStartTimestampMonotonic --value)
new_phc_start=$(systemctl show hsb-phc2sys.service -p ExecMainStartTimestampMonotonic --value)
[[ "$new_ptp_start" =~ ^[1-9][0-9]*$ && "$new_phc_start" =~ ^[1-9][0-9]*$ ]] || {
  echo "install_ptp_service.sh: systemd did not report new PTP process generations" >&2; exit 1;
}
[ -z "$old_ptp_start" ] || [ "$old_ptp_start" = 0 ] || [ "$new_ptp_start" != "$old_ptp_start" ] || {
  echo "install_ptp_service.sh: ptp4l process generation did not change" >&2; exit 1;
}
[ -z "$old_phc_start" ] || [ "$old_phc_start" = 0 ] || [ "$new_phc_start" != "$old_phc_start" ] || {
  echo "install_ptp_service.sh: phc2sys process generation did not change" >&2; exit 1;
}
[ "$(systemctl show hsb-ptp4l.service -p MainPID --value)" = "$initial_ptp_pid" ] \
  && [ "$(systemctl show hsb-phc2sys.service -p MainPID --value)" = "$initial_phc_pid" ] \
  && [ "$new_ptp_start" = "$initial_ptp_start" ] \
  && [ "$new_phc_start" = "$initial_phc_start" ] \
  && [ "$(systemctl show hsb-ptp4l.service -p NRestarts --value)" = 0 ] \
  && [ "$(systemctl show hsb-phc2sys.service -p NRestarts --value)" = 0 ] || {
    echo "install_ptp_service.sh: a PTP service restarted during the stability window" >&2
    exit 1
  }
for service in hsb-ptp4l.service hsb-phc2sys.service; do
  [ "$(systemctl show "$service" -p FragmentPath --value)" = "/etc/systemd/system/$service" ] || {
    echo "install_ptp_service.sh: $service is not using the installed unit" >&2; exit 1;
  }
  systemctl show "$service" -p Environment --value \
    | grep -Fq "DETERMINISM_LAB_OWNER=$OWNER_MARKER" || {
      echo "install_ptp_service.sh: $service ownership environment is missing" >&2; exit 1;
    }
  [ -z "$(systemctl show "$service" -p DropInPaths --value 2>/dev/null || true)" ] || {
    echo "install_ptp_service.sh: unexpected drop-in appeared for $service" >&2; exit 1;
  }
done
mapfile -d '' -t ptp_argv < "/proc/$initial_ptp_pid/cmdline"
mapfile -d '' -t phc_argv < "/proc/$initial_phc_pid/cmdline"
[ "${#ptp_argv[@]}" -eq 5 ] \
  && [ "${ptp_argv[0]}" = "$PTP4L_BIN" ] && [ "${ptp_argv[1]}" = -i ] \
  && [ "${ptp_argv[2]}" = "$IFACE" ] && [ "${ptp_argv[3]}" = -f ] \
  && [ "${ptp_argv[4]}" = "$CONF" ] \
  && [ "${#phc_argv[@]}" -eq 9 ] \
  && [ "${phc_argv[0]}" = "$PHC2SYS_BIN" ] && [ "${phc_argv[1]}" = -c ] \
  && [ "${phc_argv[2]}" = "$IFACE" ] && [ "${phc_argv[3]}" = -s ] \
  && [ "${phc_argv[4]}" = CLOCK_REALTIME ] && [ "${phc_argv[5]}" = -O ] \
  && [ "${phc_argv[6]}" = 0 ] && [ "${phc_argv[7]}" = -S ] \
  && [ "${phc_argv[8]}" = 0.0001 ] || {
    echo "install_ptp_service.sh: active daemon argv does not exactly match the reviewed units" >&2
    exit 1
  }
echo "--- phc2sys diagnostics (want 's2' and a small offset) ---"
sudo -n journalctl -u hsb-phc2sys -n 10 --no-pager -o cat || true
committed=1
