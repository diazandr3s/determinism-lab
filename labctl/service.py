"""Shared application services used by the CLI and dashboard transports."""

from __future__ import annotations

import re
import shlex
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

from .errors import ValidationError
from .util import validate_ssh_target


_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_SOURCE_NAMES = {"roce": "hsb", "v4l2": "v4l2", "sim": "synthetic"}


def runtime_integrity_command(readiness: Any) -> str:
    """Build one bounded, read-only target check from registered immutable identities.

    The CLI repair planner and dashboard launcher use this exact command.  Keeping it here avoids
    the dangerous outcome where Start accepts a target that the repair command would reject (or
    vice versa).  Every interpolated value is first constrained to a digest/path chosen by this
    repository; no remote or browser text is executed.
    """
    data = readiness if isinstance(readiness, dict) else {}
    deployment = data.get("deployment_identity") or {}
    image = data.get("image_identity") or {}
    applications = data.get("application_identities") or {}
    engines = data.get("engine_identities") or {}

    expected_content = str(deployment.get("content_manifest_sha256") or "")
    expected_image = str(image.get("image_id") or "")
    expected_single = str(applications.get("single_process") or "")
    expected_distributed = str(applications.get("distributed") or "")
    expected_engines = {
        model: (
            str((engines.get(model) or {}).get("path") or ""),
            str((engines.get(model) or {}).get("engine_sha256") or ""),
        )
        for model in ("DA3-SMALL", "DA3-BASE")
    }
    if not _SHA256_RE.fullmatch(expected_content):
        raise ValidationError("registered deployment identity is incomplete")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", expected_image):
        raise ValidationError("registered image identity is incomplete")
    if not all(_SHA256_RE.fullmatch(value)
               for value in (expected_single, expected_distributed)):
        raise ValidationError("registered application identities are incomplete")
    for model, (path, digest) in expected_engines.items():
        if (not re.fullmatch(r"/work/models/[A-Za-z0-9_.+\-]{1,160}", path)
                or not _SHA256_RE.fullmatch(digest)):
            raise ValidationError(f"registered {model} engine identity is incomplete")

    def file_check(label: str, path: str, digest: str, *, executable: bool = False) -> list[str]:
        test = "-x" if executable else "-f"
        if not re.fullmatch(r"\$root/[A-Za-z0-9_./+\-]{1,240}", path):
            raise ValidationError("runtime integrity path is outside the managed target root")
        qdigest = shlex.quote(digest)
        return [
            f"if [ -L \"{path}\" ] || [ ! {test} \"{path}\" ]; then",
            f"  echo labctl_runtime_{label}=missing",
            f"elif [ \"$(sha256sum \"{path}\" | awk '{{print $1}}')\" != {qdigest} ]; then",
            f"  echo labctl_runtime_{label}=mismatch",
            "else",
            f"  echo labctl_runtime_{label}=ready",
            "fi",
        ]

    lines = [
        "set -u",
        'root="$HOME/determinism-lab"',
        "if [ -L \"$root\" ] || [ ! -d \"$root\" ]; then",
        "  echo labctl_runtime_deployment=missing",
        "elif [ ! -f \"$root/.labctl-source-provenance\" ] || "
        "[ -L \"$root/.labctl-source-provenance\" ]; then",
        "  echo labctl_runtime_deployment=missing",
        f"elif ! grep -Fx {shlex.quote('CONTENT_MANIFEST_SHA256=' + expected_content)} "
        "\"$root/.labctl-source-provenance\" >/dev/null 2>&1; then",
        "  echo labctl_runtime_deployment=mismatch",
        "elif ! (cd \"$root\" && sha256sum -c .labctl-manifest.sha256 >/dev/null 2>&1); then",
        "  echo labctl_runtime_deployment=mismatch",
        "else",
        "  computed_content=$(cd \"$root\" && awk -F '  ' 'NR == FNR { modes[$2] = $1; next } "
        "($2 in modes) { print modes[$2] \"  \" $1 \"  \" $2 }' .labctl-modes "
        ".labctl-manifest.sha256 | sha256sum | awk '{print $1}')",
        f"  if [ \"$computed_content\" != {shlex.quote(expected_content)} ]; then",
        "    echo labctl_runtime_deployment=mismatch",
        "  else",
        "    echo labctl_runtime_deployment=ready",
        "  fi",
        "fi",
        "observed_image=$(docker image inspect --format '{{.Id}}' hololink-demo:2.7.0 "
        "2>/dev/null || true)",
        "if [ -z \"$observed_image\" ]; then",
        "  echo labctl_runtime_image=missing",
        f"elif [ \"$observed_image\" != {shlex.quote(expected_image)} ]; then",
        "  echo labctl_runtime_image=mismatch",
        "else",
        "  echo labctl_runtime_image=ready",
        "fi",
    ]
    lines.extend(file_check(
        "application_single", "$root/build/apps/critical_path/critical_path",
        expected_single, executable=True))
    lines.extend(file_check(
        "application_distributed",
        "$root/build/apps/critical_path_distributed/critical_path_distributed",
        expected_distributed, executable=True))
    for model, label in (("DA3-SMALL", "engine_small"), ("DA3-BASE", "engine_base")):
        path, digest = expected_engines[model]
        # Engine paths are container-visible /work paths; the target stores the same basename.
        target_path = "$root/models/" + path.rsplit("/", 1)[-1]
        lines.extend(file_check(label, target_path, digest))
    return "\n".join(lines)


def parse_runtime_integrity(output: str) -> dict[str, Any]:
    components = (
        "deployment", "image", "application_single", "application_distributed",
        "engine_small", "engine_base",
    )
    found: dict[str, str] = {}
    for line in str(output or "").splitlines():
        match = re.fullmatch(
            r"labctl_runtime_(deployment|image|application_single|application_distributed|engine_small|engine_base)=(ready|missing|mismatch)",
            line.strip(),
        )
        if match:
            found[match.group(1)] = match.group(2)
    if set(found) != set(components):
        raise ValidationError("target runtime integrity check returned incomplete evidence")
    issues = [
        {"component": component, "status": found[component]}
        for component in components if found[component] != "ready"
    ]
    return {
        "schema": "determinism-lab/runtime-integrity/v1",
        "ok": not issues,
        "components": found,
        "issues": issues,
    }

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
