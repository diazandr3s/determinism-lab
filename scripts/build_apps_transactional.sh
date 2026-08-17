#!/usr/bin/env bash
# Build both applications in isolation and transactionally publish one verified build tree.
set -Eeuo pipefail
umask 077

IMAGE_ID="${DETERMINISM_BUILD_IMAGE_ID:-}"
EXPECTED_CONTENT="${EXPECTED_CONTENT_MANIFEST_SHA256:-}"
HAVE_HOLOLINK="${HAVE_HOLOLINK:-}"
CUDA_ARCH="${CUDA_ARCH:-}"
JOBS="${JOBS:-}"
APPROVE_UNMARKED_TAKEOVER="${APPROVE_UNMARKED_TAKEOVER:-0}"
case "$HAVE_HOLOLINK" in 0|1) ;; *) echo "build_apps: HAVE_HOLOLINK must be 0 or 1" >&2; exit 2 ;; esac
case "$APPROVE_UNMARKED_TAKEOVER" in 0|1) ;; *) exit 2 ;; esac
[[ "$IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "build_apps: immutable image ID required" >&2; exit 2; }
[[ "$EXPECTED_CONTENT" =~ ^[0-9a-f]{64}$ ]] || { echo "build_apps: reviewed content identity required" >&2; exit 2; }
[[ "$CUDA_ARCH" =~ ^[0-9]{2,3}$ ]] || { echo "build_apps: invalid CUDA architecture" >&2; exit 2; }
[[ "$JOBS" =~ ^[0-9]+$ ]] && ((10#$JOBS >= 1 && 10#$JOBS <= 64)) || {
  echo "build_apps: JOBS must be 1..64" >&2; exit 2;
}
for tool in docker sha256sum awk grep mktemp mv rm stat id flock mkdir df sort date; do
  command -v "$tool" >/dev/null 2>&1 || { echo "build_apps: missing $tool" >&2; exit 2; }
done

root="$HOME/determinism-lab"
[ "${DETERMINISM_LIFECYCLE_LOCK_FD:-}" = 9 ] \
  && [ "$(stat -Lc '%d:%i' /proc/$$/fd/9 2>/dev/null || true)" = \
       "$(stat -Lc '%d:%i' "$root/.labctl-operation.lock" 2>/dev/null || true)" ] \
  && flock -n 9 || {
    echo "build_apps: target operation lock is not held" >&2; exit 73;
  }
grep -Fxq "CONTENT_MANIFEST_SHA256=$EXPECTED_CONTENT" "$root/.labctl-source-provenance" \
  || { echo "build_apps: deployed source identity differs from controller" >&2; exit 2; }
(cd "$root" && sha256sum -c .labctl-manifest.sha256 >/dev/null) || {
  echo "build_apps: deployed files fail checksum verification" >&2; exit 2;
}
computed_content=$(awk -F '  ' '
    NR == FNR { modes[$2] = $1; next }
    ($2 in modes) { print modes[$2] "  " $1 "  " $2 }
  ' "$root/.labctl-modes" "$root/.labctl-manifest.sha256" | sha256sum | awk '{print $1}')
[ "$computed_content" = "$EXPECTED_CONTENT" ] || {
  echo "build_apps: deployed content manifest was relabeled or modified" >&2; exit 2;
}
live_image_id=$(docker image inspect --format '{{.Id}}' hololink-demo:2.7.0 2>/dev/null || true)
[ "$live_image_id" = "$IMAGE_ID" ] || {
  echo "build_apps: live image tag changed while waiting for the target lock; retry" >&2
  exit 75
}

safe_user_dir() {
  local path="$1" owner_mode mode
  [ ! -L "$path" ] && [ -d "$path" ] || return 1
  owner_mode=$(stat -Lc '%u:%a' "$path" 2>/dev/null || true)
  mode="${owner_mode#*:}"
  [ "${owner_mode%%:*}" = "$(id -u)" ] && [[ "$mode" =~ ^[0-7]*[0145][0145]$ ]]
}
backup_parent="$root/.labctl-backups"
backup_root="$backup_parent/apps"
for directory in "$backup_parent" "$backup_root"; do
  [ -e "$directory" ] || mkdir -m 0700 "$directory"
  safe_user_dir "$directory" || {
    echo "build_apps: unsafe backup directory $directory" >&2; exit 2;
  }
done
free_kib=$(df -Pk "$root" | awk 'END {print $4}')
[[ "$free_kib" =~ ^[0-9]+$ ]] && [ "$free_kib" -ge 8388608 ] || {
  # Name the filesystem and what it has, so this is diagnosable without reproducing the df by hand.
  awk -v free="${free_kib:-0}" -v path="$root" \
      -v mount="$(df -Pk "$root" | awk 'END {print $6}')" 'BEGIN {
    printf "build_apps: the transactional application build needs 8.0 GiB free at %s "\
           "(filesystem %s); %.1f GiB is available\n", path, mount, free / 1048576 > "/dev/stderr"
  }'
  exit 2
}
candidate=$(mktemp -d "$root/.labctl-build.XXXXXXXXXXXX")
stamp=$(date -u +%Y%m%dT%H%M%SZ)
backup=$(mktemp -d "$backup_root/$stamp.XXXXXXXXXXXX")
printf 'schema=determinism-lab/app-build-backup/v1\n' > "$backup/.labctl-owner"
transaction_started=0
committed=0
had_build=0
publish_attempted=0
old_single=
old_distributed=

cleanup() {
  rc=$? restore_failed=0
  trap - EXIT HUP INT TERM
  set +e
  if [ "$transaction_started" = 1 ] && [ "$committed" != 1 ]; then
    if [ "$publish_attempted" = 1 ] && { [ -e "$root/build" ] || [ -L "$root/build" ]; }; then
      rm -rf -- "$root/build" || restore_failed=1
    fi
    if [ -e "$backup/build" ] || [ -L "$backup/build" ]; then
      mv -- "$backup/build" "$root/build" || restore_failed=1
      if [ -n "$old_single" ]; then
        [ "$(sha256sum "$root/build/apps/critical_path/critical_path" 2>/dev/null | awk '{print $1}')" = "$old_single" ] \
          || restore_failed=1
      fi
      if [ -n "$old_distributed" ]; then
        [ "$(sha256sum "$root/build/apps/critical_path_distributed/critical_path_distributed" 2>/dev/null | awk '{print $1}')" = "$old_distributed" ] \
          || restore_failed=1
      fi
    fi
  fi
  [ -z "${candidate:-}" ] || [ ! -e "$candidate" ] || rm -rf -- "$candidate" || restore_failed=1
  if [ "$restore_failed" = 0 ] && [ "$committed" != 1 ]; then
    rm -rf -- "$backup" || restore_failed=1
  fi
  if [ "$restore_failed" != 0 ]; then
    echo "build_apps: ERROR: rollback failed; quarantine $root/build and inspect $backup" >&2
    rc=76
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' HUP INT TERM

# Stop under the inherited operation lock. run_app validates and reuses the same descriptor.
APPROVE_UNMARKED_TAKEOVER="$APPROVE_UNMARKED_TAKEOVER" \
  bash "$root/scripts/run_app.sh" stop

candidate_name=${candidate##*/}
cmake_hololink=OFF
[ "$HAVE_HOLOLINK" = 1 ] && cmake_hololink=ON
# Keep the writable build mount outside the read-only source mount. On a fresh deployment
# /work/build does not exist, and runc cannot create that nested mountpoint through /work:ro.
docker run --rm --gpus all --runtime=nvidia -e CUDA_VISIBLE_DEVICES=0 \
  --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$root:/work:ro" -v "$candidate:/build" -w /build \
  "$IMAGE_ID" sh -lc \
  "cmake -S /work/src -B /build -DHAVE_HOLOLINK=$cmake_hololink -DCMAKE_CUDA_ARCHITECTURES=$CUDA_ARCH && cmake --build /build -j $JOBS"

# A build container receives reviewed source read-only. Recheck it anyway before publication so
# mount/runtime surprises cannot silently relabel a binary with an earlier source identity.
(cd "$root" && sha256sum -c .labctl-manifest.sha256 >/dev/null) || {
  echo "build_apps: source identity changed during build" >&2; exit 2;
}

single="$candidate/apps/critical_path/critical_path"
distributed="$candidate/apps/critical_path_distributed/critical_path_distributed"
test -x "$single" && test -x "$distributed" || {
  echo "build_apps: candidate is missing one or both executables" >&2; exit 1;
}
single_sha=$(sha256sum "$single" | awk '{print $1}')
distributed_sha=$(sha256sum "$distributed" | awk '{print $1}')
[[ "$single_sha" =~ ^[0-9a-f]{64}$ && "$distributed_sha" =~ ^[0-9a-f]{64}$ ]] || exit 1

if [ -e "$root/build" ] || [ -L "$root/build" ]; then
  [ ! -L "$root/build" ] && [ -d "$root/build" ] || {
    echo "build_apps: refusing non-directory/symlink active build" >&2; exit 2;
  }
  old_single=$(sha256sum "$root/build/apps/critical_path/critical_path" 2>/dev/null | awk '{print $1}' || true)
  old_distributed=$(sha256sum "$root/build/apps/critical_path_distributed/critical_path_distributed" 2>/dev/null | awk '{print $1}' || true)
fi
transaction_started=1
if [ -e "$root/build" ] || [ -L "$root/build" ]; then
  mv -- "$root/build" "$backup/build"
  had_build=1
fi
publish_attempted=1
mv -- "$candidate" "$root/build"
candidate=
[ "$(sha256sum "$root/build/apps/critical_path/critical_path" | awk '{print $1}')" = "$single_sha" ] \
  && [ "$(sha256sum "$root/build/apps/critical_path_distributed/critical_path_distributed" | awk '{print $1}')" = "$distributed_sha" ] || exit 1
docker run --rm --gpus all --runtime=nvidia -e CUDA_VISIBLE_DEVICES=0 \
  -v "$root:/work:ro" "$IMAGE_ID" sh -lc \
  'set -eu; for binary in /work/build/apps/critical_path/critical_path /work/build/apps/critical_path_distributed/critical_path_distributed; do output=$(ldd "$binary"); printf "%s\n" "$output"; ! printf "%s\n" "$output" | grep -F "not found"; done'
committed=1

# Keep this rollback generation plus only the newest earlier owned generation.
owned=()
for prior in "$backup_root"/*; do
  [ -d "$prior" ] && [ ! -L "$prior" ] || continue
  grep -Fxq 'schema=determinism-lab/app-build-backup/v1' "$prior/.labctl-owner" 2>/dev/null \
    || continue
  [ "$prior" = "$backup" ] || owned+=("${prior##*/}")
done
if [ "${#owned[@]}" -gt 1 ]; then
  mapfile -t owned < <(printf '%s\n' "${owned[@]}" | sort)
  for ((i=0; i<${#owned[@]}-1; i+=1)); do
    prior="$backup_root/${owned[$i]}"
    if [ -d "$prior" ] && [ ! -L "$prior" ] \
        && grep -Fxq 'schema=determinism-lab/app-build-backup/v1' "$prior/.labctl-owner"; then
      rm -rf -- "$prior" || echo "build_apps: warning: could not prune $prior" >&2
    fi
  done
fi
printf 'labctl_app_single_sha256=%s\n' "$single_sha"
printf 'labctl_app_distributed_sha256=%s\n' "$distributed_sha"
printf 'labctl_app_backup=%s\n' "$backup"
