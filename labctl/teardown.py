"""Conservative, ownership-checked cleanup for an onboarded measurement target."""

from __future__ import annotations

import shlex
from typing import Any

from .errors import ValidationError


def teardown_target(ssh, target: str, host: dict[str, Any], *, apply: bool,
                    remove_builds: bool, remove_engines: bool, remove_image: bool,
                    remove_clock_service: bool, remove_deployment: bool,
                    approve_sudo: bool) -> dict[str, Any]:
    marker_check = (
        'test ! -L "$HOME/determinism-lab"; '
        'test -f "$HOME/determinism-lab/.labctl-root-owner"; '
        'test "$(stat -c %u:%a "$HOME/determinism-lab/.labctl-root-owner")" = '
        '"$(id -u):644"; '
        'grep -Fxq "schema=determinism-lab/deployment-root/v1" '
        '"$HOME/determinism-lab/.labctl-root-owner"; '
        'test "$(wc -l < "$HOME/determinism-lab/.labctl-root-owner" | '
        'tr -d "[:space:]")" = 1'
    )
    image_id = str((((host.get("readiness") or {}).get("image_identity") or {})
                    .get("image_id") or ""))
    if remove_image and not image_id.startswith("sha256:"):
        raise ValidationError("readiness has no immutable lab image ID to remove safely")
    fingerprint = str(host.get("target_fingerprint_sha256") or "")
    if not fingerprint:
        raise ValidationError("target has no onboarding fingerprint; refusing teardown")

    inventory = ssh.run(target, "set -eu; " + marker_check + "; " +
        "printf 'root_bytes='; du -sb \"$HOME/determinism-lab\" | cut -f1; " +
        "printf 'results_bytes='; du -sb \"$HOME/determinism-lab/results\" 2>/dev/null "
        "| cut -f1 || echo 0; " +
        "printf 'build_bytes='; du -sb \"$HOME/determinism-lab/build\" 2>/dev/null "
        "| cut -f1 || echo 0; " +
        "printf 'model_bytes='; du -sb \"$HOME/determinism-lab/models\" 2>/dev/null "
        "| cut -f1 || echo 0; " +
        "printf 'clock_service='; systemctl is-enabled determinism-clocks.service "
        "2>/dev/null || echo absent; " +
        ("printf 'image='; docker image inspect --format '{{.Id}}' " +
         shlex.quote(image_id) + " 2>/dev/null || echo absent" if image_id else
         "printf 'image=unrecorded\\n'"), timeout=30, max_output_bytes=64 * 1024)

    actions = ["stop lab-owned application units, containers, and MPS"]
    if remove_builds: actions.append("remove target build artifacts")
    if remove_engines: actions.append("remove generated model engines")
    if remove_image: actions.append(f"remove immutable image {image_id}")
    if remove_clock_service: actions.append("reset GPU locks and remove the owned clock service")
    if remove_deployment:
        actions.append("preserve results outside the deployment root, then remove that root")
    result = {
        "schema": "determinism-lab/teardown-plan/v1", "target": target,
        "device_uuid": host.get("device_uuid"), "inventory": inventory.stdout.strip(),
        "actions": actions, "preserves": ["controller result bundles", "target results"],
        "applied": False,
    }
    if not apply:
        return result
    if remove_clock_service and not approve_sudo:
        raise ValidationError("clock-service teardown requires --approve-sudo")

    stop = (
        "TARGET_FINGERPRINT_SHA256=" + shlex.quote(fingerprint) +
        " APPROVE_UNMARKED_TAKEOVER=0 bash \"$HOME/determinism-lab/scripts/run_app.sh\" stop"
    )
    commands = ["set -eu", marker_check, stop]
    if remove_clock_service:
        commands.append(r'''
unit=/etc/systemd/system/determinism-clocks.service
helper=/usr/local/libexec/determinism-lab/lock_gpu_clocks.sh
test -f "$unit"; test ! -L "$unit"; test -f "$helper"; test ! -L "$helper"
test "$(stat -Lc '%u:%g:%a' "$unit")" = '0:0:644'
test "$(stat -Lc '%u:%g:%a' "$helper")" = '0:0:755'
grep -Fq 'DETERMINISM_LAB_OWNER=determinism-lab-v1' "$unit"
grep -Fxq 'ExecStart=/usr/local/libexec/determinism-lab/lock_gpu_clocks.sh' "$unit"
test "$(grep -c '^ExecStart=' "$unit")" = 1
if grep -q $'\tdevfreq\t' /run/determinism-lab/clock-lock-v1.tsv 2>/dev/null; then
  echo 'cannot restore pre-onboarding devfreq bounds from v1 evidence; clock service retained' >&2
  exit 3
fi
sudo -n systemctl disable --now determinism-clocks.service
if test -f /run/determinism-lab/clock-lock-v1.tsv; then
  current_boot=$(cat /proc/sys/kernel/random/boot_id)
  while IFS=$'\t' read -r version boot backend index uuid rest; do
    test "$backend" = nvidia-smi || continue
    test "$version" = v1; test "$boot" = "$current_boot"
    [[ "$index" =~ ^[0-9]+$ ]]; [[ "$uuid" =~ ^GPU-[A-Za-z0-9-]+$ ]]
    actual_uuid=$(nvidia-smi -i "$index" --query-gpu=uuid --format=csv,noheader,nounits |
      tr -d '[:space:]')
    test "$actual_uuid" = "$uuid"
    sudo -n nvidia-smi -i "$index" -rgc >/dev/null
    sudo -n nvidia-smi -i "$index" -rmc >/dev/null
  done < /run/determinism-lab/clock-lock-v1.tsv
fi
sudo -n rm -f -- "$unit" "$helper" /run/determinism-lab/clock-lock-v1.tsv
sudo -n systemctl daemon-reload
test "$(systemctl is-enabled determinism-clocks.service 2>/dev/null || true)" = not-found
''')
    if remove_builds:
        commands.append('test ! -L "$HOME/determinism-lab/build"; '
                        'if test -d "$HOME/determinism-lab/build"; then '
                        'find "$HOME/determinism-lab/build" -mindepth 1 -delete; rmdir '
                        '"$HOME/determinism-lab/build"; fi')
    if remove_engines:
        commands.append('test ! -L "$HOME/determinism-lab/models"; '
                        'if test -d "$HOME/determinism-lab/models"; then '
                        'find "$HOME/determinism-lab/models" -mindepth 1 -delete; rmdir '
                        '"$HOME/determinism-lab/models"; fi')
    if remove_image:
        commands.append("docker image inspect " + shlex.quote(image_id) +
                        " >/dev/null; docker image rm " + shlex.quote(image_id))
    if remove_deployment:
        commands.append(r'''
stamp=$(date -u +%Y%m%dT%H%M%SZ)
archive="$HOME/determinism-lab-preserved-results-$stamp"
test ! -e "$archive"; mkdir -m 700 "$archive"
if test -d "$HOME/determinism-lab/results"; then
  test ! -L "$HOME/determinism-lab/results"
  mv "$HOME/determinism-lab/results" "$archive/results"
fi
find "$HOME/determinism-lab" -xdev -depth -delete
test ! -e "$HOME/determinism-lab"
printf 'preserved_results=%s\n' "$archive"
''')
    response = ssh.run(target, "\n".join(commands), timeout=180,
                       max_output_bytes=256 * 1024)
    result.update(applied=True, output=response.stdout.strip())
    return result
