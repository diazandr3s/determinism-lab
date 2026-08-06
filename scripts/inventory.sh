#!/usr/bin/env bash
# Stage 0 inventory: collect hardware/software facts from each devkit over SSH.
# Usage: ./inventory.sh <host> [host ...]
# Output: results/inventory/host-<sanitized-host>.txt — a first look before onboarding.
#
# It writes under results/ rather than beside this script because the dumps carry management IPs
# and a devkit serial, and results/ is the gitignored place for anything a run produced.
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=results/inventory
mkdir -p "$OUT"

# Hosts are ARGUMENTS. They used to default to the three machines this was written on, which
# published their ssh aliases and, on anyone else's laptop, silently probed hosts that do not
# exist and reported them all unreachable.
if [ $# -eq 0 ]; then
  echo "usage: $0 <host> [host ...]        (ssh aliases or addresses)" >&2
  echo "the same names you registered in the dashboard's Settings drawer" >&2
  exit 1
fi
HOSTS=("$@")

REMOTE_SCRIPT='
echo "== identity =="; hostname; id
echo "== os =="; cat /etc/os-release 2>/dev/null | head -4; cat /etc/nv_tegra_release 2>/dev/null
echo "== kernel (RT check: expect PREEMPT_RT / -rt suffix) =="; uname -a
echo "== gpu/driver =="; nvidia-smi --query-gpu=name,driver_version --format=csv,noheader 2>/dev/null || nvidia-smi -L 2>/dev/null || echo "nvidia-smi unavailable"
echo "== cuda =="; nvcc --version 2>/dev/null | tail -1; ls /usr/local/ | grep -i cuda
echo "== network interfaces + drivers =="
for i in $(ls /sys/class/net | grep -v lo); do
  drv=$(ethtool -i "$i" 2>/dev/null | awk "/^driver:/{print \$2}")
  state=$(cat /sys/class/net/$i/operstate 2>/dev/null)
  speed=$(cat /sys/class/net/$i/speed 2>/dev/null || echo "?")
  echo "  $i driver=${drv:-?} state=$state speed=${speed}Mb/s"
done
echo "== infiniband devices (ConnectX) =="; ls /sys/class/infiniband 2>/dev/null || echo "none"
echo "== docker =="; docker --version 2>/dev/null; docker info 2>/dev/null | grep -i "default runtime"
echo "== nvidia container toolkit =="; nvidia-ctk --version 2>/dev/null | head -1 || echo "not installed"
echo "== linuxptp =="; which ptp4l phc2sys 2>/dev/null || echo "not installed"
echo "== sudo check =="; sudo -n true 2>/dev/null && echo "passwordless sudo OK" || echo "passwordless sudo NOT configured"
echo "== disk =="; df -h / | tail -1
echo "== usb cameras =="; ls /dev/video* 2>/dev/null || echo "none"
'

for h in "${HOSTS[@]}"; do
  case "$h" in
    ""|-*|*[!A-Za-z0-9._:@%+\[\]-]*)
      echo "invalid SSH target: $h" >&2
      continue
      ;;
  esac
  safe_name=$(printf '%s' "$h" | tr -c 'A-Za-z0-9._-' '_')
  output="$OUT/host-${safe_name}.txt"
  echo "--- inventorying $h ---"
  if ssh -o BatchMode=yes -o ConnectTimeout=8 "$h" "$REMOTE_SCRIPT" > "$output" 2>&1; then
    echo "    wrote $output"
  else
    echo "    FAILED (ssh key auth set up?)" | tee -a "$output"
  fi
done
