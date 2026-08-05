#!/usr/bin/env bash
# Re-apply the Determinism Lab GPU clock locks. These are RUNTIME-ONLY (lost on reboot),
# so run this on each host after boot. Rationale + exact values: docs/findings/gpu_clock_locks.md.
# Idempotent; safe to re-run. Detects which GPUs are present per host.
set -u
applied=0

# --- Discrete / SBSA GPUs via nvidia-smi (T7000 RTX PRO 6000 dGPU, Spark GB10) ---
if command -v nvidia-smi >/dev/null 2>&1; then
  while IFS=, read -r idx name; do
    idx=$(echo "$idx" | tr -d ' '); name=$(echo "$name" | sed 's/^ *//')
    case "$name" in
      *"RTX PRO 6000"*)
        sudo nvidia-smi -i "$idx" -pm 1  >/dev/null 2>&1
        sudo nvidia-smi -i "$idx" -lgc 2325  >/dev/null 2>&1
        sudo nvidia-smi -i "$idx" -lmc 13365 >/dev/null 2>&1
        echo "dGPU RTX PRO 6000 (idx $idx): SM 2325 / MEM 13365 / persistence"; applied=1 ;;
      *GB10*)
        sudo nvidia-smi -i "$idx" -pm 1 >/dev/null 2>&1
        sudo nvidia-smi -i "$idx" -lgc 2400 >/dev/null 2>&1
        echo "GB10 (idx $idx): SM 2400 / persistence (holds ~2340 under load)"; applied=1 ;;
    esac
  done < <(nvidia-smi --query-gpu=index,name --format=csv,noheader 2>/dev/null)
fi

# --- Thor integrated GPU via devfreq (T7000 iGPU, Mini) ---
GPC=/sys/class/devfreq/gpu-gpc-0
if [ -e "$GPC/max_freq" ]; then
  echo 1242000000 | sudo tee "$GPC/max_freq" >/dev/null 2>&1
  echo 1242000000 | sudo tee "$GPC/min_freq" >/dev/null 2>&1
  echo "Thor iGPU gpu-gpc-0: SM min=max=1242MHz (now $(cat "$GPC/min_freq"))"
  # EMC (bwmgr) is not pinnable on the FUSA Mini (Permission denied even as root); leave it.
  applied=1
fi

[ "$applied" = 1 ] || echo "no known Determinism-Lab GPUs matched on $(hostname)"
