"""Shared application services used by the CLI and dashboard transports."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

from .errors import ValidationError
from .util import validate_ssh_target


_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_SOURCE_NAMES = {"roce": "hsb", "v4l2": "v4l2", "sim": "synthetic"}

# This is deliberately smaller than target doctor. Settings needs identity and platform facts to
# register a device safely; onboarding owns the complete prerequisite inspection.
DEVICE_IDENTITY_COMMAND = r'''set -u
machine_id=$({ cat /etc/machine-id 2>/dev/null || true; } | tr -d '[:space:]')
product_uuid=$({ cat /sys/class/dmi/id/product_uuid 2>/dev/null || true; } | tr -d '[:space:]')
printf 'compatible=%s\n' "$(cat /proc/device-tree/compatible 2>/dev/null | tr '\000' ',')"
printf 'product=%s\n' "$(cat /sys/class/dmi/id/product_name 2>/dev/null || true)"
printf 'model=%s\n' "$(cat /proc/device-tree/model 2>/dev/null | tr -d '\000')"
printf 'gpus=%s\n' "$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | paste -sd'|' -)"
printf 'target_fingerprint_sha256='
printf 'machine-id=%s\nproduct-uuid=%s\n' "$machine_id" "$product_uuid" | sha256sum | cut -d' ' -f1
test -n "$machine_id"
'''


class DeviceService:
    """Own the read-only identity probe and onboarding guidance shared by UI adapters."""

    @staticmethod
    def probe(
        target: str,
        ssh_argv: Callable[..., Sequence[str]],
        *,
        timeout: float = 20,
    ) -> dict[str, Any]:
        try:
            target = validate_ssh_target(target)
            command = [
                *ssh_argv(target, "-o", "BatchMode=yes", "-o", "ConnectTimeout=6"),
                DEVICE_IDENTITY_COMMAND,
            ]
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=timeout, check=False,
            )
        except (OSError, subprocess.SubprocessError, ValueError, ValidationError) as exc:
            return {
                "ok": False,
                "reachable": False,
                "facts": {},
                "error": f"{type(exc).__name__}: {exc}",
            }

        facts: dict[str, str] = {}
        for line in result.stdout.splitlines():
            key, separator, value = line.partition("=")
            if separator and key in {
                "compatible", "product", "model", "gpus", "target_fingerprint_sha256",
            }:
                facts[key] = value.strip()[:512]
        fingerprint = facts.get("target_fingerprint_sha256", "")
        if result.returncode or not _SHA256_RE.fullmatch(fingerprint):
            detail = (result.stderr or result.stdout or "SSH identity probe failed").strip()
            return {
                "ok": False,
                "reachable": result.returncode == 0,
                "facts": facts,
                "error": detail[-2000:],
            }
        return {
            "ok": True,
            "reachable": True,
            "facts": facts,
            "target_fingerprint_sha256": fingerprint,
        }

    @staticmethod
    def onboarding_state(readiness: Any) -> str:
        if isinstance(readiness, dict) and readiness.get("status") == "ready":
            return "ready"
        return "onboarding_required"

    @staticmethod
    def guidance(target: str, name: str, source: str) -> dict[str, str]:
        target = validate_ssh_target(target)
        display_name = str(name).strip() or target
        source_name = _SOURCE_NAMES.get(source, source)
        return {
            "agent_prompt": (
                f'Onboard my device at {target} as "{display_name}" using {source_name}. '
                "Inspect it first and ask for any approval you need."
            ),
            "manual_command": (
                "<python> -m labctl --json onboard "
                f'{target} --name "{display_name}" --source {source_name}'
            ),
        }
