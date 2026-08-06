#!/usr/bin/env bash
# Install a root-owned clock-lock executable and its systemd unit transactionally.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_LOCK="$SCRIPT_DIR/lock_gpu_clocks.sh"
LIBEXEC_DIR=/usr/local/libexec/determinism-lab
INSTALLED_LOCK="$LIBEXEC_DIR/lock_gpu_clocks.sh"
UNIT=/etc/systemd/system/determinism-clocks.service
SERVICE=determinism-clocks.service
OWNER_MARKER=determinism-lab-v1
APPROVE_UNMARKED_TAKEOVER="${APPROVE_UNMARKED_TAKEOVER:-0}"
INSTALL_LOCK=/var/lib/determinism-lab/locks/clock-installer.lock
RECOVERY_ROOT=/var/lib/determinism-lab/recovery

case "$APPROVE_UNMARKED_TAKEOVER" in
  0|1) ;;
  *) echo "APPROVE_UNMARKED_TAKEOVER must be exactly 0 or 1" >&2; exit 2 ;;
esac

[ -f "$SOURCE_LOCK" ] || { echo "error: $SOURCE_LOCK not found" >&2; exit 1; }
for tool in sudo install sha256sum stat mktemp systemctl grep awk cp rm mv flock \
            readlink dirname date cmp tee chown chmod env cat rmdir; do
  command -v "$tool" >/dev/null 2>&1 || {
    echo "install_clock_lock_service.sh: required command is missing: $tool" >&2
    exit 2
  }
done
sudo -n true >/dev/null 2>&1 || {
  echo "noninteractive sudo is required for the lab-managed service" >&2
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

# Serialize the whole privileged transaction across controllers, agents and manual invocations.
# The lock is root-owned and persistent; flock releases it automatically on every process exit.
if [ "${DETERMINISM_CLOCK_INSTALL_LOCKED:-0}" != 1 ]; then
  validate_existing_root_chain "$(dirname "$INSTALL_LOCK")" || {
    echo "install_clock_lock_service.sh: unsafe installer lock directory chain" >&2
    exit 2
  }
  sudo -n install -d -o root -g root -m 0700 "$(dirname "$INSTALL_LOCK")"
  validate_existing_root_chain "$(dirname "$INSTALL_LOCK")" || exit 2
  sudo -n test ! -L "$INSTALL_LOCK" || {
    echo "install_clock_lock_service.sh: refusing symlink installer lock" >&2; exit 2;
  }
  if ! sudo -n test -e "$INSTALL_LOCK"; then
    printf '' | sudo -n tee "$INSTALL_LOCK" >/dev/null
    sudo -n chown root:root "$INSTALL_LOCK"
    sudo -n chmod 0600 "$INSTALL_LOCK"
  fi
  sudo -n test -f "$INSTALL_LOCK" && ! sudo -n test -L "$INSTALL_LOCK" \
    && [ "$(sudo -n stat -Lc '%u:%g:%a' "$INSTALL_LOCK" 2>/dev/null || true)" = 0:0:600 ] || {
      echo "install_clock_lock_service.sh: unsafe installer lock $INSTALL_LOCK" >&2
      exit 2
    }
  exec sudo -n flock -w 10 "$INSTALL_LOCK" env \
    DETERMINISM_CLOCK_INSTALL_LOCKED=1 \
    APPROVE_UNMARKED_TAKEOVER="$APPROVE_UNMARKED_TAKEOVER" \
    bash "$SCRIPT_DIR/install_clock_lock_service.sh" "$@"
fi
[ "$EUID" -eq 0 ] || {
  echo "install_clock_lock_service.sh: locked transaction must run as root" >&2
  exit 2
}

validate_root_chain() {
  local path="$1" current=/ component owner_mode mode
  local -a components
  [[ "$path" = /* ]] || return 1
  IFS=/ read -r -a components <<< "${path#/}"
  for component in "${components[@]}"; do
    [ -n "$component" ] || continue
    current="${current%/}/$component"
    sudo -n test ! -L "$current" || {
      echo "install_clock_lock_service.sh: refusing symlink in privileged path: $current" >&2
      return 1
    }
    sudo -n test -e "$current" || break
    owner_mode=$(sudo -n stat -Lc '%u:%a' "$current" 2>/dev/null || true)
    mode="${owner_mode#*:}"
    [ "${owner_mode%%:*}" = 0 ] && [[ "$mode" =~ ^[0-7]*[0145][0145]$ ]] || {
      echo "install_clock_lock_service.sh: unsafe privileged path component: $current ($owner_mode)" >&2
      return 1
    }
  done
}
validate_root_chain "$LIBEXEC_DIR"
validate_root_chain "$(dirname "$UNIT")"
validate_root_chain "$RECOVERY_ROOT"
if sudo -n test -e "$RECOVERY_ROOT"; then
  [ "$(sudo -n stat -Lc '%u:%g:%a' "$RECOVERY_ROOT" 2>/dev/null || true)" = 0:0:700 ] || {
    echo "install_clock_lock_service.sh: recovery root must be root:root 0700" >&2; exit 2;
  }
else
  sudo -n install -d -o root -g root -m 0700 "$RECOVERY_ROOT"
fi
validate_root_chain "$RECOVERY_ROOT"

local_tmp=
root_tx=
old_enabled=$(systemctl is-enabled "$SERVICE" 2>/dev/null || true)
old_active=$(systemctl is-active "$SERVICE" 2>/dev/null || true)
had_unit=0
had_lock=0
created_libexec=0
committed=0
restore_failed=0
transaction_started=0

case "$old_enabled" in
  enabled|enabled-runtime|disabled|not-found) ;;
  *) echo "install_clock_lock_service.sh: unstable/unknown prior enablement: $old_enabled" >&2; exit 2 ;;
esac
case "$old_active" in
  active|inactive|unknown) ;;
  *) echo "install_clock_lock_service.sh: prior service is transitioning ($old_active); retry later" >&2; exit 2 ;;
esac
if [ "$old_active" = active ] && [[ "$old_enabled" != enabled* ]]; then
  echo "install_clock_lock_service.sh: refusing active but non-enabled prior service" >&2
  exit 2
fi
if [ "$old_active" = unknown ] && [ "$old_enabled" != not-found ]; then
  echo "install_clock_lock_service.sh: inconsistent prior service state" >&2
  exit 2
fi

restore_step() {
  "$@" || restore_failed=1
}

cleanup() {
  local rc=$?
  set +e
  if [ "$committed" -ne 1 ] && [ "$transaction_started" -eq 1 ]; then
    echo "install_clock_lock_service.sh: restoring the previous service generation" >&2
    # Quiesce and disable the staged generation while its unit still exists.
    restore_step sudo -n systemctl stop "$SERVICE"
    restore_step sudo -n systemctl disable "$SERVICE"
    if [ "$had_unit" -eq 1 ]; then
      restore_step sudo -n rm -rf "$UNIT"
      restore_step sudo -n cp -a "$root_tx/old.unit" "$UNIT"
    else
      restore_step sudo -n rm -rf "$UNIT"
    fi
    if [ "$had_lock" -eq 1 ]; then
      restore_step sudo -n rm -rf "$INSTALLED_LOCK"
      restore_step sudo -n cp -a "$root_tx/old.lock" "$INSTALLED_LOCK"
    else
      restore_step sudo -n rm -rf "$INSTALLED_LOCK"
    fi
    if [ "$created_libexec" -eq 1 ]; then
      restore_step sudo -n rmdir "$LIBEXEC_DIR"
    fi
    restore_step sudo -n systemctl daemon-reload
    restore_step sudo -n systemctl unmask "$SERVICE"
    case "$old_enabled" in
      enabled) restore_step sudo -n systemctl enable "$SERVICE" ;;
      enabled-runtime) restore_step sudo -n systemctl enable --runtime "$SERVICE" ;;
    esac
    case "$old_active" in active) restore_step sudo -n systemctl start "$SERVICE" ;;
      *) restore_step sudo -n systemctl stop "$SERVICE" ;;
    esac
    restored_enabled=$(systemctl is-enabled "$SERVICE" 2>/dev/null || true)
    restored_active=$(systemctl is-active "$SERVICE" 2>/dev/null || true)
    [ "$restored_enabled" = "$old_enabled" ] || restore_failed=1
    [ "$restored_active" = "$old_active" ] || restore_failed=1
  fi
  if [ "$restore_failed" -eq 0 ] && [ -n "$root_tx" ]; then
    restore_step sudo -n rm -rf "$root_tx"
  fi
  [ -z "$local_tmp" ] || restore_step rm -rf "$local_tmp"
  if [ "$restore_failed" -ne 0 ]; then
    echo "install_clock_lock_service.sh: ERROR: rollback verification failed; inspect $UNIT and $INSTALLED_LOCK before retrying" >&2
    echo "install_clock_lock_service.sh: prior root-owned files retained at $root_tx" >&2
    [ "$rc" -ne 0 ] || rc=1
  fi
  exit "$rc"
}
trap cleanup EXIT
local_tmp=$(mktemp -d)
root_tx=$(sudo -n mktemp -d "$RECOVERY_ROOT/clock.XXXXXXXXXXXX")

# Existing paths may belong to another administrator.  A familiar filename is not ownership.
# Pre-marker Determinism Lab installations require one invocation-scoped device-owner approval;
# the newly written generation is marked, so later upgrades are unambiguous.
dropins=$(systemctl show "$SERVICE" -p DropInPaths --value 2>/dev/null || true)
[ -z "$dropins" ] || {
  echo "install_clock_lock_service.sh: refusing unreviewed systemd drop-ins: $dropins" >&2
  exit 2
}
if sudo -n test -e "$UNIT" && sudo -n grep -Fq "DETERMINISM_LAB_OWNER=$OWNER_MARKER" "$UNIT"; then
  grep -Fxq 'WantedBy=multi-user.target' "$UNIT" \
    && ! grep -Eq '^(Alias|Also|RequiredBy|UpheldBy)=' "$UNIT" || {
      echo "install_clock_lock_service.sh: marked prior unit has nonstandard enablement topology" >&2
      exit 2
    }
elif [ "$old_enabled" = enabled ] || [ "$old_enabled" = enabled-runtime ]; then
  echo "install_clock_lock_service.sh: refusing enabled unmarked service; disable and review it first" >&2
  exit 2
fi
for destination in "$UNIT" "$INSTALLED_LOCK"; do
  if { sudo -n test -e "$destination" || sudo -n test -L "$destination"; } \
      && ! sudo -n grep -Fq "DETERMINISM_LAB_OWNER=$OWNER_MARKER" "$destination"; then
    if [ "$APPROVE_UNMARKED_TAKEOVER" != 1 ]; then
      echo "install_clock_lock_service.sh: refusing to overwrite unmarked path $destination" >&2
      echo "After device-owner review, repeat once with APPROVE_UNMARKED_TAKEOVER=1." >&2
      exit 2
    fi
    echo "install_clock_lock_service.sh: explicit takeover approved for $destination" >&2
  fi
done

if sudo -n test -e "$UNIT" || sudo -n test -L "$UNIT"; then
  sudo -n cp -a "$UNIT" "$root_tx/old.unit"
  had_unit=1
fi
if sudo -n test -e "$INSTALLED_LOCK" || sudo -n test -L "$INSTALLED_LOCK"; then
  sudo -n cp -a "$INSTALLED_LOCK" "$root_tx/old.lock"
  had_lock=1
fi
transaction_started=1

cat > "$local_tmp/service" <<EOF
[Unit]
Description=Determinism Lab - lock GPU SM/mem clocks for deterministic latency
After=multi-user.target
Wants=multi-user.target

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=DETERMINISM_LAB_OWNER=$OWNER_MARKER
ExecStartPre=/bin/sleep 5
ExecStart=$INSTALLED_LOCK

[Install]
WantedBy=multi-user.target
EOF

# Stage beside each destination and rename atomically. The enabled root service never executes a
# field user's writable checkout: it executes only this verified root-owned copy.
if sudo -n test -e "$LIBEXEC_DIR"; then
  [ "$(sudo -n stat -Lc '%u:%g:%a' "$LIBEXEC_DIR" 2>/dev/null || true)" = 0:0:755 ] || {
    echo "install_clock_lock_service.sh: libexec directory must be root:root 0755" >&2; exit 2;
  }
else
  sudo -n install -d -o root -g root -m 0755 "$LIBEXEC_DIR"
  created_libexec=1
fi
sudo -n install -o root -g root -m 0755 "$SOURCE_LOCK" "$INSTALLED_LOCK.tmp.$$"
expected_hash=$(sha256sum "$SOURCE_LOCK" | awk '{print $1}')
installed_hash=$(sudo -n sha256sum "$INSTALLED_LOCK.tmp.$$" | awk '{print $1}')
[ "$installed_hash" = "$expected_hash" ] || {
  echo "installed clock-lock executable hash does not match source" >&2
  exit 1
}
[ "$(sudo -n stat -Lc '%u:%g:%a' "$INSTALLED_LOCK.tmp.$$")" = "0:0:755" ] || {
  echo "installed clock-lock executable is not root:root 0755" >&2
  exit 1
}
sudo -n mv -f "$INSTALLED_LOCK.tmp.$$" "$INSTALLED_LOCK"

sudo -n install -o root -g root -m 0644 "$local_tmp/service" "$UNIT.tmp.$$"
sudo -n mv -f "$UNIT.tmp.$$" "$UNIT"
sudo -n cmp -s "$local_tmp/service" "$UNIT" || {
  echo "installed clock unit bytes do not match the staged unit" >&2; exit 1;
}
sudo -n systemctl daemon-reload
sudo -n systemctl enable "$SERVICE"

unit_exec=$(sudo -n systemctl show "$SERVICE" -p ExecStart --value)
case "$unit_exec" in *"$INSTALLED_LOCK"*) ;; *)
  echo "installed service does not reference the root-owned executable" >&2; exit 1 ;;
esac
[ "$(sudo -n stat -Lc '%u:%g:%a' "$INSTALLED_LOCK")" = "0:0:755" ] || exit 1
[ "$(sudo -n sha256sum "$INSTALLED_LOCK" | awk '{print $1}')" = "$expected_hash" ] || exit 1
[ -z "$(systemctl show "$SERVICE" -p DropInPaths --value 2>/dev/null || true)" ] || exit 1
[ "$(systemctl show "$SERVICE" -p FragmentPath --value 2>/dev/null || true)" = "$UNIT" ] || exit 1
[ "$(systemctl show "$SERVICE" -p Environment --value 2>/dev/null || true)" = \
  "DETERMINISM_LAB_OWNER=$OWNER_MARKER" ] || exit 1

# Apply and attest this generation before committing the file transaction. A broken executable or
# unsupported clock profile restores the prior unit/executable and prior service state.
clock_restart_started=$(date +%s)
sudo -n systemctl restart "$SERVICE"
systemctl is-active --quiet "$SERVICE"
[ "$(systemctl show "$SERVICE" -p ExecMainStatus --value)" = 0 ] || exit 1
clock_evidence=/run/determinism-lab/clock-lock-v1.tsv
current_boot=$(cat /proc/sys/kernel/random/boot_id)
[ -s "$clock_evidence" ] \
  && [ "$(sudo -n stat -Lc '%u:%g:%a' "$clock_evidence" 2>/dev/null || true)" = 0:0:644 ] \
  && awk -F '\t' -v boot="$current_boot" -v since="$clock_restart_started" '
       $1 == "v1" && $2 == boot && $10 ~ /^[0-9]+$/ && $10 >= since { valid += 1 }
       END { exit(valid > 0 ? 0 : 1) }
     ' "$clock_evidence" || {
  echo "clock service produced no verified GPU-bound evidence" >&2; exit 1;
}

committed=1
echo "installed + enabled + applied: $SERVICE -> $INSTALLED_LOCK"
echo "check:              systemctl status $SERVICE --no-pager"
