#!/usr/bin/env bash
# Serialize one complete target mutation across controllers, agents and direct invocations.
set -Eeuo pipefail
umask 077

[ "$#" -gt 0 ] || { echo "usage: with_target_lock.sh command [args...]" >&2; exit 2; }
lock_timeout="${DETERMINISM_TARGET_LOCK_TIMEOUT:-10}"
[[ "$lock_timeout" =~ ^[0-9]+$ ]] && ((10#$lock_timeout >= 1 && 10#$lock_timeout <= 3600)) || {
  echo "with_target_lock.sh: DETERMINISM_TARGET_LOCK_TIMEOUT must be 1..3600 seconds" >&2
  exit 2
}
for tool in flock stat id chmod; do
  command -v "$tool" >/dev/null 2>&1 || {
    echo "with_target_lock.sh: required command is missing: $tool" >&2
    exit 2
  }
done

target="$HOME/determinism-lab"
resolved_home=$(cd -P -- "$HOME" && pwd)
[ ! -L "$target" ] && [ -d "$target" ] || {
  echo "with_target_lock.sh: deployment root is missing or symlinked: $target" >&2
  exit 2
}
resolved_target=$(cd -P -- "$target" && pwd)
[ "$resolved_target" = "$resolved_home/determinism-lab" ] || {
  echo "with_target_lock.sh: deployment root escapes the canonical target home" >&2
  exit 2
}
owner_mode=$(stat -Lc '%u:%a' "$target" 2>/dev/null || true)
mode="${owner_mode#*:}"
[ "${owner_mode%%:*}" = "$(id -u)" ] && [[ "$mode" =~ ^[0-7]*[0145][0145]$ ]] || {
  echo "with_target_lock.sh: unsafe deployment-root ownership or mode ($owner_mode)" >&2
  exit 2
}

lock="$target/.labctl-operation.lock"
[ ! -L "$lock" ] || { echo "with_target_lock.sh: refusing symlink lock" >&2; exit 2; }
if [ ! -e "$lock" ]; then
  (set -o noclobber; : > "$lock") 2>/dev/null || true
  chmod 0600 "$lock" 2>/dev/null || true
fi
[ -f "$lock" ] && [ ! -L "$lock" ] \
  && [ "$(stat -Lc '%u:%a' "$lock" 2>/dev/null || true)" = "$(id -u):600" ] || {
    echo "with_target_lock.sh: lock is not a user-owned 0600 regular file" >&2
    exit 2
  }
identity=$(stat -c '%d:%i' "$lock")
exec 9<>"$lock"
[ "$(stat -Lc '%d:%i' /proc/$$/fd/9 2>/dev/null || true)" = "$identity" ] || {
  echo "with_target_lock.sh: lock inode changed while opening it" >&2
  exit 2
}
flock -w "$lock_timeout" 9 || {
  echo "with_target_lock.sh: another operation owns the target lifecycle lock" >&2
  exit 73
}
[ "$(stat -c '%d:%i' "$lock" 2>/dev/null || true)" = "$identity" ] || {
  echo "with_target_lock.sh: lock pathname changed while acquiring it" >&2
  exit 2
}
printf 'pid=%s command=%s\n' "$$" "${1##*/}" >&9
export DETERMINISM_LIFECYCLE_LOCK_FD=9
# Bash redirects stdin from /dev/null for an asynchronous command when job control is off unless
# the command has an explicit stdin redirection.  Custom-app configs are streamed over SSH, so
# preserving fd 0 here is part of the lock adapter's contract, not an implementation detail.
"$@" <&0 &
child_pid=$!
forward_signal() {
  kill -TERM "$child_pid" 2>/dev/null || true
}
trap forward_signal HUP INT TERM
set +e
while :; do
  wait "$child_pid"
  child_rc=$?
  kill -0 "$child_pid" 2>/dev/null || break
done
set -e
trap - HUP INT TERM
exit "$child_rc"
