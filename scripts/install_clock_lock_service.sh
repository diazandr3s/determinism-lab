#!/usr/bin/env bash
# Install a systemd unit that re-applies the Determinism Lab GPU clock locks at every boot.
# The locks (scripts/lock_gpu_clocks.sh) are RUNTIME-ONLY and lost on reboot; this makes them
# survive a power cycle so the demo is deterministic without a manual re-apply. See
# docs/findings/gpu_clock_locks.md for the rationale + exact values.
#
# Run ONCE per host (idempotent):  bash scripts/install_clock_lock_service.sh
# Uninstall:                        sudo systemctl disable --now determinism-clocks.service \
#                                     && sudo rm /etc/systemd/system/determinism-clocks.service
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOCK="$SCRIPT_DIR/lock_gpu_clocks.sh"
UNIT=/etc/systemd/system/determinism-clocks.service

if [ ! -f "$LOCK" ]; then
  echo "error: $LOCK not found" >&2
  exit 1
fi

# The lock script is self-contained (detects RTX PRO 6000 / GB10 via nvidia-smi and the Thor
# iGPU via devfreq) and uses sudo internally; run by systemd as root, that sudo is a no-op.
# ExecStartPre sleep covers cold boot, where nvidia-smi / devfreq nodes settle a moment late.
sudo tee "$UNIT" >/dev/null <<EOF
[Unit]
Description=Determinism Lab - lock GPU SM/mem clocks for deterministic latency
Documentation=file://$SCRIPT_DIR/../docs/findings/gpu_clock_locks.md
After=multi-user.target
Wants=multi-user.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStartPre=/bin/sleep 5
ExecStart=/usr/bin/env bash $LOCK

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable determinism-clocks.service

echo "installed + enabled: determinism-clocks.service -> $LOCK"
echo "apply now (without waiting for a reboot):  sudo systemctl start determinism-clocks.service"
echo "check what it did:                          systemctl status determinism-clocks.service --no-pager"
