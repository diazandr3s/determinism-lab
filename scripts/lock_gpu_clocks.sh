#!/usr/bin/env bash
# Apply and attest the reviewed Determinism Lab GPU clock profiles.
# DETERMINISM_LAB_OWNER=determinism-lab-v1
# Runtime-only locks are lost on driver reload/reboot; run_app.sh freshly restarts the service
# before every application launch. Unknown hardware and every failed command/readback are errors.
set -euo pipefail

STATE_DIR="${DETERMINISM_CLOCK_STATE_DIR:-/run/determinism-lab}"
STATE_FILE="$STATE_DIR/clock-lock-v1.tsv"
DEVFREQ_ROOT="${DETERMINISM_GPU_DEVFREQ_ROOT:-/sys/class/devfreq/gpu-gpc-0}"
BOOT_ID_FILE="${DETERMINISM_BOOT_ID_FILE:-/proc/sys/kernel/random/boot_id}"

for command_name in nvidia-smi base64 tr date install rm mktemp cat grep sed tee id sudo; do
  command -v "$command_name" >/dev/null 2>&1 || {
    echo "lock_gpu_clocks.sh: required command is missing: $command_name" >&2
    exit 2
  }
done

ROOT=()
if [ "$(id -u)" -ne 0 ]; then
  sudo -n true >/dev/null 2>&1 || {
    echo "lock_gpu_clocks.sh: noninteractive sudo is required" >&2
    exit 2
  }
  ROOT=(sudo -n)
fi
run_root() { "${ROOT[@]}" "$@"; }

boot_id=$(cat "$BOOT_ID_FILE")
[[ "$boot_id" =~ ^[0-9A-Fa-f-]{16,64}$ ]] || {
  echo "lock_gpu_clocks.sh: cannot establish a valid boot identity" >&2
  exit 2
}
applied_unix=$(date +%s)
[[ "$applied_unix" =~ ^[0-9]+$ ]] || exit 2

tmp=$(mktemp)
committed=0
mutated_indices=()
prior_persistence=()
devfreq_mutated=0
prior_devfreq_min=""
prior_devfreq_max=""
rollback() {
  local rc=$? i index rollback_failed=0 current_min current_max
  set +e
  if [ "$committed" -ne 1 ]; then
    # Restore a safe pre-lock state after any partial application. NVIDIA does not expose a
    # portable query for arbitrary prior lock ranges, so rollback resets clocks to driver
    # defaults and restores the exact prior persistence-mode bit.
    for ((i=${#mutated_indices[@]} - 1; i >= 0; i -= 1)); do
      index="${mutated_indices[$i]}"
      run_root nvidia-smi -i "$index" -rgc >/dev/null 2>&1 || rollback_failed=1
      run_root nvidia-smi -i "$index" -rmc >/dev/null 2>&1 || rollback_failed=1
      [ "${prior_persistence[$i]}" = Enabled ] \
        || run_root nvidia-smi -i "$index" -pm 0 >/dev/null 2>&1 || rollback_failed=1
    done
    if [ "$devfreq_mutated" -eq 1 ]; then
      current_min=$(cat "$DEVFREQ_ROOT/min_freq" 2>/dev/null || true)
      current_max=$(cat "$DEVFREQ_ROOT/max_freq" 2>/dev/null || true)
      # Respect the kernel's min<=max write constraint while expanding away from min=max.
      if [[ "$current_min" =~ ^[0-9]+$ && "$current_max" =~ ^[0-9]+$ ]] \
          && [ "$prior_devfreq_max" -lt "$current_min" ]; then
        printf '%s\n' "$prior_devfreq_min" | run_root tee "$DEVFREQ_ROOT/min_freq" >/dev/null \
          || rollback_failed=1
        printf '%s\n' "$prior_devfreq_max" | run_root tee "$DEVFREQ_ROOT/max_freq" >/dev/null \
          || rollback_failed=1
      else
        printf '%s\n' "$prior_devfreq_max" | run_root tee "$DEVFREQ_ROOT/max_freq" >/dev/null \
          || rollback_failed=1
        printf '%s\n' "$prior_devfreq_min" | run_root tee "$DEVFREQ_ROOT/min_freq" >/dev/null \
          || rollback_failed=1
      fi
      [ "$(cat "$DEVFREQ_ROOT/min_freq" 2>/dev/null)" = "$prior_devfreq_min" ] \
        && [ "$(cat "$DEVFREQ_ROOT/max_freq" 2>/dev/null)" = "$prior_devfreq_max" ] \
        || rollback_failed=1
    fi
    run_root rm -f -- "$STATE_FILE" >/dev/null 2>&1 || rollback_failed=1
    if [ "$rollback_failed" -ne 0 ]; then
      echo "lock_gpu_clocks.sh: ERROR: one or more clock rollback steps failed; quarantine this target until manually inspected" >&2
      [ "$rc" -ne 0 ] || rc=1
    fi
  fi
  rm -f -- "$tmp"
  exit "$rc"
}
trap rollback EXIT
# Remove stale success evidence before the first mutation. A later failure must leave no marker
# that a service-only probe could mistake for this generation.
run_root rm -f -- "$STATE_FILE"

inventory=$(nvidia-smi \
  --query-gpu=index,uuid,name,clocks.current.sm --format=csv,noheader,nounits)
[ -n "$inventory" ] || {
  echo "lock_gpu_clocks.sh: nvidia-smi returned no GPUs" >&2
  exit 1
}

matched=0
while IFS=, read -r raw_index raw_uuid raw_name raw_sm; do
  index="${raw_index//[[:space:]]/}"
  uuid="${raw_uuid//[[:space:]]/}"
  name=$(printf '%s' "$raw_name" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
  sm_now=$(printf '%s' "$raw_sm" | tr -d ' ')
  [[ "$index" =~ ^[0-9]+$ && "$uuid" =~ ^GPU-[0-9A-Fa-f-]+$ && -n "$name" ]] || {
    echo "lock_gpu_clocks.sh: malformed nvidia-smi identity row" >&2
    exit 1
  }
  profile="" target_sm="" target_mem="-"
  case "$name" in
    *"RTX PRO 6000"*)
      profile="rtx-pro-6000-v1"; target_sm=2325; target_mem=13365
      previous_pm=$(nvidia-smi -i "$index" --query-gpu=persistence_mode \
        --format=csv,noheader,nounits | tr -d '[:space:]')
      [ "$previous_pm" = Enabled ] || [ "$previous_pm" = Disabled ] || {
        echo "lock_gpu_clocks.sh: cannot snapshot persistence mode for GPU $index" >&2
        exit 1
      }
      mutated_indices+=("$index"); prior_persistence+=("$previous_pm")
      run_root nvidia-smi -i "$index" -pm 1 >/dev/null
      run_root nvidia-smi -i "$index" -lgc "$target_sm" >/dev/null
      run_root nvidia-smi -i "$index" -lmc "$target_mem" >/dev/null
      ;;
    *GB10*)
      profile="gb10-v1"; target_sm=2400
      previous_pm=$(nvidia-smi -i "$index" --query-gpu=persistence_mode \
        --format=csv,noheader,nounits | tr -d '[:space:]')
      [ "$previous_pm" = Enabled ] || [ "$previous_pm" = Disabled ] || {
        echo "lock_gpu_clocks.sh: cannot snapshot persistence mode for GPU $index" >&2
        exit 1
      }
      mutated_indices+=("$index"); prior_persistence+=("$previous_pm")
      run_root nvidia-smi -i "$index" -pm 1 >/dev/null
      run_root nvidia-smi -i "$index" -lgc "$target_sm" >/dev/null
      ;;
  esac
  if [ -n "$profile" ]; then
    persistence=$(nvidia-smi -i "$index" --query-gpu=persistence_mode \
      --format=csv,noheader,nounits | tr -d '[:space:]')
    [ "$persistence" = Enabled ] || {
      echo "lock_gpu_clocks.sh: persistence readback failed for GPU $index ($name)" >&2
      exit 1
    }
    identity=$(nvidia-smi -i "$index" --query-gpu=index,uuid,name \
      --format=csv,noheader,nounits)
    printf '%s\n' "$identity" | grep -Fq "$uuid" || {
      echo "lock_gpu_clocks.sh: GPU identity changed during clock application" >&2
      exit 1
    }
    name_b64=$(printf '%s' "$name" | base64 | tr -d '\n')
    printf 'v1\t%s\tnvidia-smi\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
      "$boot_id" "$index" "$uuid" "$name_b64" "$profile" "$target_sm" "$target_mem" \
      "$applied_unix" >> "$tmp"
    echo "$name (index $index): requested SM $target_sm / MEM $target_mem / persistence"
    matched=$((matched + 1))
  fi
done <<< "$inventory"

if [ -e "$DEVFREQ_ROOT/max_freq" ] || [ -e "$DEVFREQ_ROOT/min_freq" ]; then
  [ -e "$DEVFREQ_ROOT/max_freq" ] && [ -e "$DEVFREQ_ROOT/min_freq" ] || {
    echo "lock_gpu_clocks.sh: incomplete devfreq min/max interface at $DEVFREQ_ROOT" >&2
    exit 1
  }
  target_hz=1242000000
  prior_devfreq_min=$(cat "$DEVFREQ_ROOT/min_freq")
  prior_devfreq_max=$(cat "$DEVFREQ_ROOT/max_freq")
  [[ "$prior_devfreq_min" =~ ^[0-9]+$ && "$prior_devfreq_max" =~ ^[0-9]+$ ]] || {
    echo "lock_gpu_clocks.sh: cannot snapshot prior devfreq bounds" >&2
    exit 1
  }
  devfreq_mutated=1
  printf '%s\n' "$target_hz" | run_root tee "$DEVFREQ_ROOT/max_freq" >/dev/null
  printf '%s\n' "$target_hz" | run_root tee "$DEVFREQ_ROOT/min_freq" >/dev/null
  min_read=$(cat "$DEVFREQ_ROOT/min_freq")
  max_read=$(cat "$DEVFREQ_ROOT/max_freq")
  [ "$min_read" = "$target_hz" ] && [ "$max_read" = "$target_hz" ] || {
    echo "lock_gpu_clocks.sh: devfreq exact min=max readback failed" >&2
    exit 1
  }

  candidate_count=0 candidate_index="" candidate_uuid="" candidate_name=""
  while IFS=, read -r raw_index raw_uuid raw_name raw_sm; do
    index="${raw_index//[[:space:]]/}"
    uuid="${raw_uuid//[[:space:]]/}"
    name=$(printf '%s' "$raw_name" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
    sm_now=$(printf '%s' "$raw_sm" | tr -d ' ')
    if [ "$sm_now" = "[N/A]" ] || [ "$sm_now" = "N/A" ] \
       || { [[ "$sm_now" =~ ^[0-9]+$ ]] && [ "$sm_now" -ge 1241 ] && [ "$sm_now" -le 1243 ]; }; then
      candidate_count=$((candidate_count + 1))
      candidate_index="$index"; candidate_uuid="$uuid"; candidate_name="$name"
    fi
  done <<< "$(nvidia-smi --query-gpu=index,uuid,name,clocks.current.sm \
    --format=csv,noheader,nounits)"
  [ "$candidate_count" -eq 1 ] || {
    echo "lock_gpu_clocks.sh: cannot bind devfreq evidence to exactly one GPU identity" >&2
    exit 1
  }
  name_b64=$(printf '%s' "$candidate_name" | base64 | tr -d '\n')
  printf 'v1\t%s\tdevfreq\t%s\t%s\t%s\tthor-1242-v1\t1242\t-\t%s\n' \
    "$boot_id" "$candidate_index" "$candidate_uuid" "$name_b64" "$applied_unix" >> "$tmp"
  echo "$candidate_name (index $candidate_index): devfreq exact min=max 1242 MHz"
  matched=$((matched + 1))
fi

[ "$matched" -gt 0 ] || {
  echo "lock_gpu_clocks.sh: no reviewed Determinism Lab GPU clock profile matched" >&2
  exit 1
}
run_root install -d -o root -g root -m 0755 "$STATE_DIR"
run_root install -o root -g root -m 0644 "$tmp" "$STATE_FILE"
committed=1
echo "labctl_clock_lock_verified=yes"
echo "labctl_clock_lock_evidence=$STATE_FILE"
