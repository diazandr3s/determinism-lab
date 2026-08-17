#!/usr/bin/env bash
# Build a selected engine set under the target-wide lock and roll back the set as one unit.
set -Eeuo pipefail
umask 077

root="$HOME/determinism-lab"
image_id="${DETERMINISM_BUILD_IMAGE_ID:-}"
gpu_target="${GPU_TARGET:-}"
models_csv="${MODELS:-}"
expected_content="${EXPECTED_CONTENT_MANIFEST_SHA256:-}"
expected_small_state="${EXPECTED_SMALL_STATE_SHA256:-}"
expected_base_state="${EXPECTED_BASE_STATE_SHA256:-}"
verify_only="${VERIFY_ONLY:-0}"
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "build_engines: immutable image ID required" >&2; exit 2; }
[[ "$gpu_target" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$ ]] || { echo "build_engines: invalid GPU target" >&2; exit 2; }
[[ "$expected_content" =~ ^[0-9a-f]{64}$ ]] || { echo "build_engines: reviewed content identity required" >&2; exit 2; }
[[ "$expected_small_state" =~ ^[0-9a-f]{64}$ ]] \
  && [[ "$expected_base_state" =~ ^[0-9a-f]{64}$ ]] \
  || { echo "build_engines: exact pre-lock engine states are required" >&2; exit 2; }
case "$verify_only" in 0|1) ;; *) echo "build_engines: VERIFY_ONLY must be 0 or 1" >&2; exit 2 ;; esac
for tool in docker sha256sum awk grep mktemp mv rm stat id flock mkdir base64 sort date df cat tr; do
  command -v "$tool" >/dev/null 2>&1 || { echo "build_engines: missing $tool" >&2; exit 2; }
done
[ "${DETERMINISM_LIFECYCLE_LOCK_FD:-}" = 9 ] \
  && [ "$(stat -Lc '%d:%i' /proc/$$/fd/9 2>/dev/null || true)" = \
       "$(stat -Lc '%d:%i' "$root/.labctl-operation.lock" 2>/dev/null || true)" ] \
  && flock -n 9 || { echo "build_engines: target operation lock is not held" >&2; exit 73; }

requested_models=()
if [ "$verify_only" = 0 ]; then
  IFS=, read -r -a requested_models <<< "$models_csv"
  [ "${#requested_models[@]}" -ge 1 ] \
    || { echo "build_engines: no models selected" >&2; exit 2; }
elif [ -n "$models_csv" ]; then
  echo "build_engines: VERIFY_ONLY does not accept a model build set" >&2; exit 2
fi
seen_small=0
seen_base=0
for model in "${requested_models[@]}"; do
  case "$model" in
    DA3-SMALL)
      [ "$seen_small" = 0 ] || { echo "build_engines: duplicate model $model" >&2; exit 2; }
      seen_small=1 ;;
    DA3-BASE)
      [ "$seen_base" = 0 ] || { echo "build_engines: duplicate model $model" >&2; exit 2; }
      seen_base=1 ;;
    *) echo "build_engines: unsupported model $model" >&2; exit 2 ;;
  esac
done

grep -Fxq "CONTENT_MANIFEST_SHA256=$expected_content" "$root/.labctl-source-provenance" || exit 2
(cd "$root" && sha256sum -c .labctl-manifest.sha256 >/dev/null) || exit 2
computed_content=$(awk -F '  ' '
    NR == FNR { modes[$2] = $1; next }
    ($2 in modes) { print modes[$2] "  " $1 "  " $2 }
  ' "$root/.labctl-modes" "$root/.labctl-manifest.sha256" | sha256sum | awk '{print $1}')
[ "$computed_content" = "$expected_content" ] || {
  echo "build_engines: deployed content identity was relabeled or modified" >&2; exit 2;
}
live_image_id=$(docker image inspect --format '{{.Id}}' hololink-demo:2.7.0 2>/dev/null || true)
[ "$live_image_id" = "$image_id" ] || {
  echo "build_engines: live image tag changed while waiting for the target lock; retry" >&2
  exit 75
}

# The controller's inspection is advisory until this exact state is re-established under fd9.
# Bind both engine/metadata pairs, including missing, partial, non-regular and symlink states. This
# prevents a waiter from replacing artifacts another controller committed while it held the lock.
models_dir="$root/models"
engine_state() {
  local path="$1" artifact
  {
    for artifact in "$path" "$path.build.json"; do
      if [ -L "$artifact" ]; then printf 'L\n'
      elif [ -f "$artifact" ]; then
        printf 'F:%s\n' "$(sha256sum "$artifact" | awk '{print $1}')"
      elif [ -e "$artifact" ]; then printf 'O\n'
      else printf 'A\n'; fi
    done
  } | sha256sum | awk '{print $1}'
}
actual_small_state=$(engine_state "$models_dir/da3_DA3-SMALL_${gpu_target}.engine")
actual_base_state=$(engine_state "$models_dir/da3_DA3-BASE_${gpu_target}.engine")
if [ "$actual_small_state" != "$expected_small_state" ] \
    || [ "$actual_base_state" != "$expected_base_state" ]; then
  echo "build_engines: engine state changed while waiting for the target lock; retry" >&2
  exit 75
fi
if [ "$verify_only" = 1 ]; then
  echo labctl_engine_state_verified=yes
  exit 0
fi

safe_user_dir() {
  local path="$1" owner_mode mode
  [ ! -L "$path" ] && [ -d "$path" ] || return 1
  owner_mode=$(stat -Lc '%u:%a' "$path" 2>/dev/null || true)
  mode="${owner_mode#*:}"
  [ "${owner_mode%%:*}" = "$(id -u)" ] && [[ "$mode" =~ ^[0-7]*[0145][0145]$ ]]
}
if [ ! -e "$models_dir" ]; then mkdir -m 0700 "$models_dir"; fi
safe_user_dir "$models_dir" || {
  echo "build_engines: models directory must be target-user-owned and non-writable by group/world" >&2
  exit 2
}
backup_parent="$root/.labctl-backups"
backup_root="$backup_parent/engines"
for directory in "$backup_parent" "$backup_root"; do
  if [ ! -e "$directory" ]; then mkdir -m 0700 "$directory"; fi
  safe_user_dir "$directory" || {
    echo "build_engines: unsafe backup directory $directory" >&2; exit 2;
  }
done
# Measure the filesystem that actually receives the engines. The models store is preserved across
# deployments and may be mounted from a different filesystem than the deployment root, so the
# root's free space can say nothing about where these artifacts land.
filesystem_of() { df -Pk "$1" | awk 'END {print $6}'; }
require_free_space() {
  local path="$1" required_kib="$2" purpose="$3" free_kib
  free_kib=$(df -Pk "$path" | awk 'END {print $4}')
  [[ "$free_kib" =~ ^[0-9]+$ ]] && [ "$free_kib" -ge "$required_kib" ] && return 0
  awk -v required="$required_kib" -v free="${free_kib:-0}" -v path="$path" \
      -v mount="$(filesystem_of "$path")" -v purpose="$purpose" 'BEGIN {
    printf "build_engines: %s needs %.1f GiB free at %s (filesystem %s); %.1f GiB is available\n",
      purpose, required / 1048576, path, mount, free / 1048576 > "/dev/stderr"
  }'
  return 1
}
require_free_space "$models_dir" 8388608 "the transactional engine build" || exit 2
# The backup phase moves the current engines aside. Across filesystems that move is a copy, so the
# backup filesystem must have room for them as well.
if [ "$(filesystem_of "$models_dir")" != "$(filesystem_of "$backup_root")" ]; then
  backup_kib=0
  for model in "${requested_models[@]}"; do
    engine_path="$models_dir/da3_${model}_${gpu_target}.engine"
    for artifact in "$engine_path" "$engine_path.build.json"; do
      [ -f "$artifact" ] && [ ! -L "$artifact" ] || continue
      backup_kib=$(( backup_kib + ($(stat -Lc '%s' "$artifact") + 1023) / 1024 ))
    done
  done
  [ "$backup_kib" -eq 0 ] \
    || require_free_space "$backup_root" "$backup_kib" "the backup of the current engines" \
    || exit 2
fi

stamp=$(date -u +%Y%m%dT%H%M%SZ)
backup=$(mktemp -d "$backup_root/$stamp.XXXXXXXXXXXX")
printf 'schema=determinism-lab/engine-backup/v1\n' > "$backup/.labctl-owner"
publish_started=0
committed=0

cleanup() {
  rc=$? restore_failed=0
  trap - EXIT HUP INT TERM
  set +e
  if [ "$committed" != 1 ]; then
    if [ "$publish_started" = 1 ]; then
      for model in "${requested_models[@]}"; do
        path="$models_dir/da3_${model}_${gpu_target}.engine"
        rm -f -- "$path" "$path.build.json" || restore_failed=1
      done
    fi
    for model in "${requested_models[@]}"; do
      name="da3_${model}_${gpu_target}.engine"
      path="$models_dir/$name"
      if [ -e "$backup/$name" ]; then mv -- "$backup/$name" "$path" || restore_failed=1; fi
      if [ -e "$backup/$name.build.json" ]; then
        mv -- "$backup/$name.build.json" "$path.build.json" || restore_failed=1
      fi
      if [ -e "$backup/$name.prior.sha256" ]; then
        expected=$(cat "$backup/$name.prior.sha256")
        [ "$(sha256sum "$path" 2>/dev/null | awk '{print $1}')" = "$expected" ] || restore_failed=1
      fi
    done
    [ "$restore_failed" != 0 ] || rm -rf -- "$backup" || restore_failed=1
  fi
  if [ "$restore_failed" != 0 ]; then
    echo "build_engines: ERROR: rollback failed; quarantine $models_dir and inspect $backup" >&2
    rc=76
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' HUP INT TERM

# Finish the backup phase before permitting cleanup to delete any active output. A failed move
# restores only entries that actually reached this private generation.
APPROVE_UNMARKED_TAKEOVER="${APPROVE_UNMARKED_TAKEOVER:-0}" \
  bash "$root/scripts/run_app.sh" stop
for model in "${requested_models[@]}"; do
  name="da3_${model}_${gpu_target}.engine"
  path="$models_dir/$name"
  for artifact in "$path" "$path.build.json"; do
    if [ -e "$artifact" ] || [ -L "$artifact" ]; then
      [ -f "$artifact" ] && [ ! -L "$artifact" ] || {
        echo "build_engines: refusing non-regular/symlink engine artifact $artifact" >&2; exit 2;
      }
    fi
  done
  if [ -e "$path" ]; then sha256sum "$path" | awk '{print $1}' > "$backup/$name.prior.sha256"; fi
  [ ! -e "$path" ] || mv -- "$path" "$backup/$name"
  [ ! -e "$path.build.json" ] || mv -- "$path.build.json" "$backup/$name.build.json"
done
publish_started=1

docker run --rm --gpus all --runtime=nvidia -e CUDA_VISIBLE_DEVICES=0 \
  -e DETERMINISM_BUILD_IMAGE_ID="$image_id" \
  -v "$root:/work:ro" -v "$models_dir:/work/models" \
  "$image_id" bash /work/scripts/build_engine_da3.sh \
  --gpu-target "$gpu_target" --models "$models_csv"

(cd "$root" && sha256sum -c .labctl-manifest.sha256 >/dev/null) || {
  echo "build_engines: source identity changed during build" >&2; exit 2;
}

# Verify the complete semantic metadata contract inside the immutable build image before commit.
docker run --rm -v "$root:/work:ro" "$image_id" python3 - \
  "$gpu_target" "$models_csv" "$image_id" <<'PY'
import hashlib, json, pathlib, sys
gpu_target, models_csv, image_id = sys.argv[1:]
root = pathlib.Path('/work')
lock_raw = (root / 'catalog/dependency-lock.json').read_bytes()
lock = json.loads(lock_raw)
constraints = (root / 'scripts/engine-python-constraints.txt').read_bytes()
for model in models_csv.split(','):
    engine = root / 'models' / f'da3_{model}_{gpu_target}.engine'
    metadata_path = pathlib.Path(str(engine) + '.build.json')
    metadata = json.loads(metadata_path.read_text(encoding='utf-8'))
    digest = hashlib.sha256(engine.read_bytes()).hexdigest()
    expected = {
        'schema': 'determinism-lab/engine-build/v1',
        'engine': engine.name,
        'engine_sha256': digest,
        'gpu_target': gpu_target,
        'model': model,
        'source_revision': lock['repositories']['depth_anything_v3_onnx']['revision'],
        'exporter_revision': lock['repositories']['depth_anything_v3_onnx']['revision'],
        'graph_surgeon_revision': lock['repositories']['holoscan_sdk']['revision'],
        'model_repository': lock['models'][model]['repository'],
        'model_revision': lock['models'][model]['revision'],
        'dependency_lock_sha256': hashlib.sha256(lock_raw).hexdigest(),
        'constraints_sha256': hashlib.sha256(constraints).hexdigest(),
        'image_id': image_id,
        'onnx_version': '1.19.1',
        'onnxruntime_version': '1.24.4',
        'onnx_ir_version': 12,
        'onnx_opset_imports': [{'domain': '', 'version': 17}],
        'cuda_visible_devices': '0',
        'profile': {'minimum': 294, 'optimum': 714, 'maximum': 1400},
    }
    bad = [key for key, value in expected.items() if metadata.get(key) != value]
    if not engine.is_file() or not engine.stat().st_size or bad:
        raise SystemExit(f'invalid engine metadata for {model}: {bad}')
PY

for model in DA3-SMALL DA3-BASE; do
  name="da3_${model}_${gpu_target}.engine"
  path="$models_dir/$name"
  case "$model" in DA3-SMALL) key=small ;; DA3-BASE) key=base ;; esac
  printf 'labctl_engine_%s_status=present\n' "$key"
  printf 'labctl_engine_%s_sha256=%s\n' \
    "$key" \
    "$(sha256sum "$path" | awk '{print $1}')"
  printf 'labctl_engine_%s_metadata_b64=' \
    "$key"
  base64 < "$path.build.json" | tr -d '\n'; echo
done
committed=1

# Retain this rollback generation plus only the newest earlier owned generation.
owned=()
for candidate in "$backup_root"/*; do
  [ -d "$candidate" ] && [ ! -L "$candidate" ] || continue
  grep -Fxq 'schema=determinism-lab/engine-backup/v1' "$candidate/.labctl-owner" 2>/dev/null \
    || continue
  [ "$candidate" = "$backup" ] || owned+=("${candidate##*/}")
done
if [ "${#owned[@]}" -gt 1 ]; then
  mapfile -t owned < <(printf '%s\n' "${owned[@]}" | sort)
  for ((i=0; i<${#owned[@]}-1; i+=1)); do
    candidate="$backup_root/${owned[$i]}"
    [ -d "$candidate" ] && [ ! -L "$candidate" ] \
      && grep -Fxq 'schema=determinism-lab/engine-backup/v1' "$candidate/.labctl-owner" \
      && rm -rf -- "$candidate"
  done
fi
printf 'labctl_engine_backup=%s\n' "$backup"
