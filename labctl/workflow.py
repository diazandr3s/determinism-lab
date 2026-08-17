"""Idempotent controller and target workflows used by humans and repository agents."""

from __future__ import annotations

import base64
import datetime as dt
import functools
import hashlib
import ipaddress
import json
import pathlib
import platform
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any

from .custom_app import (
    PreparedCustomRun,
    bind_target_app_identity,
    validate_runner_response,
    verify_prepared_request,
)
from .deploy import REMOTE_EXTRACT_COMMAND, build_archive, deployment_content_identity
from .evidence import validate_smoke_evidence, wire_record_contract
from .errors import ApprovalRequired, HostNotFound, LabctlError, RemoteError, ValidationError
from .platform_catalog import (
    platform_build_profile as catalog_build_profile,
    platform_clock_profile as catalog_clock_profile,
    platform_descriptors,
    platform_qualification as catalog_platform_qualification,
)
from .registry import DeviceOperationLease, HostRegistry, device_operation_keys
from .ssh import CompletedRemote, OpenSSH
from .source_validation import (
    begin_lifecycle_physical_invalidation,
    clear_lifecycle_physical_invalidation,
    current_validated_sources,
)
from .service import parse_runtime_integrity, runtime_integrity_command
from .util import atomic_write_json, load_json, validate_slug, validate_ssh_target
from .v4l2 import (
    DEFAULT_V4L2_MODE,
    MAX_V4L2_DEVICES,
    MAX_V4L2_ENUMERATION_BYTES,
    MAX_V4L2_MODES,
    V4L2_ENDPOINT_FINGERPRINT_SHELL,
    choose_capture_device,
    mode_dicts,
    parse_endpoint_fingerprints,
    parse_v4l2_modes_by_node,
    recorded_capture_device,
    supports_mode,
    validate_mode_request,
)


IMAGE = "hololink-demo:2.7.0"
TARGET_ROOT = "$HOME/determinism-lab"
_IMAGE_LABEL_PREFIX = "io.determinism-lab"
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
_GPU_UUID_RE = re.compile(r"GPU-[A-Za-z0-9-]{8,128}")
# An integrated GPU is reached through CDI, whose runtime rejects a UUID device id outright, so it
# can never be the pinned device even when it is the measurement device.
_INTEGRATED_GPU_RE = re.compile(r"Thor|GB10")


def _measurement_gpu_index(clock_profile: Any) -> int:
    """Return the reviewed nvidia-smi index of a platform's measurement GPU.

    A platform without a reviewed clock profile has no reviewed index either, and 0 is the only
    defensible fallback: it is the sole device on a single-GPU host and the first device everywhere
    else. It is a starting point for an experimental target, not a claim about that hardware.
    """
    if isinstance(clock_profile, dict):
        index = clock_profile.get("nvsmi_index")
        if isinstance(index, int) and not isinstance(index, bool) and 0 <= index <= 15:
            return index
    return 0


def _target_guard(expected: str | None) -> str:
    """Return a same-command hardware identity guard for registered target operations."""
    if expected in (None, ""):
        return ""
    value = str(expected)
    if not _SHA256_RE.fullmatch(value):
        raise ValidationError("target fingerprint must be 64 lowercase hex")
    return (
        "machine_id=$({ cat /etc/machine-id 2>/dev/null || true; } "
        "| tr -d '[:space:]'); "
        "product_uuid=$({ cat /sys/class/dmi/id/product_uuid 2>/dev/null || true; } "
        "| tr -d '[:space:]'); "
        "actual=$(printf 'machine-id=%s\\nproduct-uuid=%s\\n' \"$machine_id\" "
        "\"$product_uuid\" | sha256sum | cut -d' ' -f1); "
        f"[ -n \"$machine_id\" ] && [ \"$actual\" = \"{value}\" ] || "
        "{ echo 'target fingerprint mismatch; refusing remote operation' >&2; exit 42; }; "
    )


def _target_content_guard(expected: str) -> str:
    """Recompute the deployment identity instead of trusting a relabeled envelope."""
    if not _SHA256_RE.fullmatch(str(expected)):
        raise ValidationError("content manifest identity must be 64 lowercase hex")
    return (
        'cd "$HOME/determinism-lab"; '
        'sha256sum -c .labctl-manifest.sha256 >/dev/null; '
        "computed_content=$(awk -F '  ' 'NR == FNR { modes[$2] = $1; next } "
        "($2 in modes) { print modes[$2] \"  \" $1 \"  \" $2 }' "
        ".labctl-modes .labctl-manifest.sha256 | sha256sum | awk '{print $1}'); "
        f'[ "$computed_content" = {shlex.quote(expected)} ] || '
        "{ echo 'deployed content identity mismatch' >&2; exit 42; }; "
    )


_CUSTOM_APP_SYMLINK_COMPONENT_GUARD = r'''reject_symlink_components() {
  local current="$1"
  local remaining="$2"
  local label="$3"
  local component
  while :; do
    component="${remaining%%/*}"
    current="$current/$component"
    if [ -L "$current" ]; then
      printf '%s\n' "$label path contains a symlink component" >&2
      return 2
    fi
    [ "$remaining" = "$component" ] && break
    remaining="${remaining#*/}"
  done
}
require_owned_safe_directory() {
  local directory="$1"
  local label="$2"
  local directory_mode
  [ -d "$directory" ] && [ ! -L "$directory" ] || {
    printf '%s\n' "$label must be a non-symlink directory" >&2
    return 2
  }
  [ "$(stat -Lc '%u' "$directory" 2>/dev/null || true)" = "$(id -u)" ] || {
    printf '%s\n' "$label is not owned by the target user" >&2
    return 2
  }
  directory_mode=$(stat -Lc '%a' "$directory" 2>/dev/null || true)
  [[ "$directory_mode" =~ ^[0-7]+$ ]] \
    && (( (8#$directory_mode & 0022) == 0 )) || {
    printf '%s\n' "$label must not be group/world writable" >&2
    return 2
  }
}
require_owned_safe_directory_path() {
  local current="$1"
  local remaining="$2"
  local label="$3"
  local component
  while :; do
    component="${remaining%%/*}"
    current="$current/$component"
    require_owned_safe_directory "$current" "$label directory component" || return $?
    [ "$remaining" = "$component" ] && break
    remaining="${remaining#*/}"
  done
}
require_owned_safe_parent_path() {
  local current="$1"
  local remaining="$2"
  local label="$3"
  local component
  while [ "$remaining" != "${remaining#*/}" ]; do
    component="${remaining%%/*}"
    current="$current/$component"
    require_owned_safe_directory "$current" "$label parent directory" || return $?
    remaining="${remaining#*/}"
  done
}
'''

_CUSTOM_APP_CONFIG_CLEANUP_TRAPS = r'''cleanup_incoming_config() {
  if [ -n "${incoming:-}" ]; then
    rm -f -- "$incoming"
  fi
}
handle_config_signal() {
  local status="$1"
  trap - EXIT HUP INT TERM
  cleanup_incoming_config || true
  exit "$status"
}
trap cleanup_incoming_config EXIT
trap 'handle_config_signal 129' HUP
trap 'handle_config_signal 130' INT
trap 'handle_config_signal 143' TERM
'''

_CUSTOM_APP_CONFIG_CLEANUP_BEFORE_EXEC = r'''cleanup_incoming_config
incoming=
trap - EXIT
'''


def _parse_key_values(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw in text.splitlines():
        key, sep, value = raw.partition("=")
        if sep and key.startswith("labctl_"):
            result[key.removeprefix("labctl_")] = value.strip()
    return result


REGISTERED_TARGET_LEASE_TIMEOUT_SECONDS = 10.0


def _leased_target_operation(function):
    """Serialize one complete registered target workflow with dashboard benchmark runs."""
    @functools.wraps(function)
    def wrapped(self, target, *args, **kwargs):
        composite_operation = kwargs.pop("_composite_operation", False)
        if type(composite_operation) is not bool:
            raise ValidationError("composite operation marker must be boolean")
        validated = validate_ssh_target(target)
        try:
            host = self.registry.resolve(validated)
            keys = device_operation_keys(host)
            expected_uuid = str(host["device_uuid"])
        except HostNotFound:
            # An unregistered target cannot be part of a dashboard benchmark. It still receives a
            # stable alias-scoped lease so two standalone labctl processes do not collide.
            keys = ["unregistered-target:" + validated.casefold()]
            expected_uuid = None
        # A running dashboard holds this same lease around short SSH polls. Those reads commonly
        # exceed the old 250 ms timeout, which made an otherwise idle device look permanently
        # reserved whenever `labctl probe` raced the live monitor. Wait through one bounded poll
        # window; an active benchmark still holds the lease for the whole queue and fails closed.
        with DeviceOperationLease(
                self.registry.path, keys,
                timeout=REGISTERED_TARGET_LEASE_TIMEOUT_SECONDS):
            if expected_uuid is not None:
                try:
                    current = self.registry.resolve(validated)
                except HostNotFound as exc:
                    raise ValidationError(
                        "registered target changed while waiting for its operation lease"
                    ) from exc
                if str(current.get("device_uuid")) != expected_uuid:
                    raise ValidationError(
                        "registered target changed physical identity while waiting for its "
                        "operation lease"
                    )
                if (not composite_operation and kwargs.get("apply") is True
                        and function.__name__ in {
                        "deploy", "build_image", "build_apps", "build_engines", "smoke"}):
                    action = function.__name__.replace("_", "-")
                    started_at = dt.datetime.now(dt.timezone.utc).isoformat()
                    pending_token = uuid.uuid4().hex

                    def mark_started(readiness):
                        lifecycle = dict(readiness.get("lifecycle") or {})
                        pending_reason = (
                            f"standalone {action} started; successful completion was not yet "
                            "recorded"
                        )
                        lifecycle.update({
                            "pending_action": action,
                            "pending_started_at": started_at,
                            "pending_validation_restore": (
                                begin_lifecycle_physical_invalidation(
                                    readiness, pending_reason, pending_token,
                                )
                            ),
                        })
                        readiness["lifecycle"] = lifecycle
                        return None

                    # Re-enters the same owner-token operation lease, so the fail-closed registry
                    # mutation and the first target write are one serialized operation. A crash at
                    # any later instruction leaves physical evidence stale rather than misleading.
                    self.registry.mutate_readiness(expected_uuid, mark_started)
            return function(self, validated, *args, **kwargs)
    return wrapped


def _leased_onboarding(function):
    @functools.wraps(function)
    def wrapped(self, host, *args, **kwargs):
        expected_uuid = str(host.get("device_uuid") or "")
        with DeviceOperationLease(
                self.registry.path, device_operation_keys(host),
                timeout=REGISTERED_TARGET_LEASE_TIMEOUT_SECONDS):
            try:
                current = self.registry.resolve(expected_uuid)
            except HostNotFound as exc:
                raise ValidationError(
                    "onboarding target was removed while waiting for its operation lease"
                ) from exc
            if str(current.get("device_uuid")) != expected_uuid:
                raise ValidationError("onboarding target changed physical identity")
            return function(self, host, *args, **kwargs)
    return wrapped


@dataclass
class LabWorkflow:
    repo: pathlib.Path
    ssh: OpenSSH
    registry: HostRegistry

    def doctor_controller(self) -> dict[str, Any]:
        lock = load_json(self.repo / "catalog/dependency-lock.json", {})
        expected_hololink = str((lock.get("container") or {}).get("source_revision") or "")
        try:
            revision_result = subprocess.run(
                ["git", "-C", str(self.repo / "external/hololink"), "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=10, check=False,
            )
            actual_hololink = revision_result.stdout.strip() if revision_result.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            actual_hololink = ""
        unresolved_lfs: list[str] = []
        catalog_error = ""
        try:
            platform_descriptors(self.repo)
        except ValidationError as exc:
            catalog_error = str(exc)
        hololink_root = self.repo / "external/hololink"
        if hololink_root.is_dir():
            for path in hololink_root.rglob("*"):
                if not path.is_file() or ".git" in path.parts:
                    continue
                try:
                    with path.open("rb") as stream:
                        if stream.read(128).startswith(b"version https://git-lfs.github.com/spec/v1"):
                            unresolved_lfs.append(str(path.relative_to(self.repo)))
                except OSError:
                    unresolved_lfs.append(str(path.relative_to(self.repo)))
        checks = {
            # Key retained for report compatibility; supported means the release-tested range.
            "python_3_11": (3, 11) <= sys.version_info < (3, 15),
            "git": shutil.which("git") is not None,
            "git_lfs": shutil.which("git-lfs") is not None,
            "ssh": shutil.which(self.ssh.options.executable) is not None,
            "dashboard": (self.repo / "dashboard/server/server.py").is_file(),
            "web_ui": (self.repo / "dashboard/web/index.html").is_file(),
            "source": (self.repo / "src/CMakeLists.txt").is_file(),
            "hololink_submodule": (self.repo / "external/hololink/docker/build.sh").is_file(),
            "hololink_revision": bool(expected_hololink) and actual_hololink == expected_hololink,
            "hololink_lfs": not unresolved_lfs,
            "operators": (
                self.repo / "external/operators/ucxx_send_receive/CMakeLists.txt"
            ).is_file(),
            "platform_catalog": not catalog_error,
        }
        return {
            "schema": "determinism-lab/doctor/v1",
            "scope": "controller",
            "platform": platform.platform(),
            "python": platform.python_version(),
            "repo": str(self.repo),
            "checks": checks,
            "hololink": {
                "expected_revision": expected_hololink,
                "actual_revision": actual_hololink,
                "unresolved_lfs": unresolved_lfs[:20],
            },
            "catalog_error": catalog_error or None,
            "ok": all(checks.values()),
            "remediation": (
                "Install Git LFS through the controller's approved provisioning process"
                if not checks["git_lfs"]
                else (
                    None
                    if checks["hololink_submodule"] and checks["hololink_revision"]
                    and checks["hololink_lfs"] and checks["platform_catalog"]
                    else ("git submodule update --init --recursive; then run "
                          "`git -C external/hololink lfs pull` and verify "
                          "catalog/catalog.json plus catalog/dependency-lock.json")
                )
            ),
        }

    @_leased_target_operation
    def doctor_target(self, target: str,
                      target_fingerprint_sha256: str | None = None) -> dict[str, Any]:
        target = validate_ssh_target(target)
        command = _target_guard(target_fingerprint_sha256) + r'''set +e
echo labctl_step=system
printf 'labctl_uname='; uname -srmo 2>/dev/null | tr '\n' ' '; echo
printf 'labctl_kernel='; uname -r 2>/dev/null
printf 'labctl_product='; { cat /sys/devices/virtual/dmi/id/product_name 2>/dev/null || cat /proc/device-tree/model 2>/dev/null; } | tr '\000\n' '  '; echo
printf 'labctl_compatible='; cat /proc/device-tree/compatible 2>/dev/null | tr '\000\n' '  '; echo
machine_id=$({ cat /etc/machine-id 2>/dev/null || true; } | tr -d '[:space:]')
product_uuid=$({ cat /sys/class/dmi/id/product_uuid 2>/dev/null || true; } | tr -d '[:space:]')
printf 'labctl_target_fingerprint_sha256='
if [ -n "$machine_id" ]; then
  printf 'machine-id=%s\nproduct-uuid=%s\n' "$machine_id" "$product_uuid" \
    | sha256sum | { read -r fingerprint rest; printf '%s\n' "$fingerprint"; }
else
  echo
fi
printf 'labctl_python='; { python3 --version 2>&1 || true; } | tr '\n' ' '; echo
for x in docker tar sha256sum base64 bash timeout find stat flock cmp du df install mktemp \
         mv rm grep awk sed sort date id dirname tee mkdir tr sleep cp cat readlink chmod chown \
         env rmdir head tail cut seq paste wc git nvidia-smi v4l2-ctl sudo ip nmcli ethtool ping \
         ptp4l phc2sys systemctl systemd-run journalctl; do
  command -v "$x" >/dev/null 2>&1 && echo "labctl_tool_${x}=yes" || echo "labctl_tool_${x}=no"
done
printf 'labctl_sudo_noninteractive='; sudo -n true >/dev/null 2>&1 && echo yes || echo no
printf 'labctl_systemd_run_no_expand='; systemd-run --help 2>/dev/null \
  | grep -q -- '--expand-environment=BOOL' && echo yes || echo no
printf 'labctl_docker_access='; docker info >/dev/null 2>&1 && echo yes || echo no
printf 'labctl_nvidia_runtime='; docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -q '"nvidia"' && echo yes || echo no
printf 'labctl_image='; docker image inspect hololink-demo:2.7.0 >/dev/null 2>&1 && echo present || echo missing
printf 'labctl_gpu_names='; nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | paste -sd '|' -; echo
printf 'labctl_rdma='; { test -d /sys/class/infiniband && test -n "$(ls -A /sys/class/infiniband 2>/dev/null)"; } && echo yes || echo no
printf 'labctl_ptp4l_active='; systemctl is-active --quiet hsb-ptp4l.service 2>/dev/null && echo yes || echo no
printf 'labctl_phc2sys_active='; systemctl is-active --quiet hsb-phc2sys.service 2>/dev/null && echo yes || echo no
printf 'labctl_ptp_active='; systemctl is-active --quiet hsb-ptp4l.service 2>/dev/null && systemctl is-active --quiet hsb-phc2sys.service 2>/dev/null && echo yes || echo no
printf 'labctl_clock_service='; systemctl is-active --quiet determinism-clocks.service 2>/dev/null && echo yes || echo no
'''
        result = self.ssh.run(target, command, timeout=45)
        facts = _parse_key_values(result.stdout)
        # Git and Python are not reference-application prerequisites: deployment streams a complete
        # source tree and builds in the pinned container. They are explicit custom-app prerequisites
        # because phase 1 binds an owner-managed target checkout through the Python evidence runner.
        required = (
            "docker", "tar", "sha256sum", "base64", "bash", "timeout", "find", "stat",
            "flock", "cmp", "du", "df", "install", "mktemp", "mv", "rm", "grep",
            "awk", "sed", "sort", "date", "id", "dirname", "tee", "mkdir", "tr",
            "sleep", "cp", "cat", "readlink", "chmod", "chown", "env", "rmdir",
            "head", "tail", "cut", "seq", "paste", "wc", "nvidia-smi", "systemctl",
            "systemd-run",
        )
        checks = {name: facts.get(f"tool_{name}") == "yes" for name in required}
        checks["docker_access"] = facts.get("docker_access") == "yes"
        checks["nvidia_runtime"] = facts.get("nvidia_runtime") == "yes"
        checks["sudo_noninteractive"] = facts.get("sudo_noninteractive") == "yes"
        # --expand-environment=no (systemd 254+) is preferred but not required: the launcher keeps
        # its managed-waiter command line correct on older service managers too, so this stays an
        # observed capability rather than a prerequisite.
        checks["target_identity"] = bool(_SHA256_RE.fullmatch(
            str(facts.get("target_fingerprint_sha256") or "")
        ))
        hsb_tools = ("ip", "nmcli", "ethtool", "ping", "ptp4l", "phc2sys",
                     "systemctl", "journalctl")
        hsb_missing = [name for name in hsb_tools if facts.get(f"tool_{name}") != "yes"]
        source_prerequisites = {
            "hsb": {
                "ready": not hsb_missing and checks["sudo_noninteractive"],
                "missing_tools": hsb_missing,
                "ptp_services_active": facts.get("ptp_active") == "yes",
                "note": "NIC/PTP setup additionally requires a dedicated, timestamp-capable link",
            },
            "v4l2": {
                "ready": facts.get("tool_v4l2-ctl") == "yes",
                "required_tool": "v4l2-ctl",
                "note": "required to prove a video node can enumerate capture formats",
            }
        }
        python_match = re.search(
            r"\bPython\s+([0-9]+)\.([0-9]+)(?:\.[0-9]+)?\b",
            str(facts.get("python") or ""),
        )
        python_supported = bool(
            python_match
            and (3, 11) <= (int(python_match.group(1)), int(python_match.group(2))) < (3, 15)
        )
        custom_app_prerequisites = {
            "ready": python_supported and facts.get("tool_git") == "yes",
            "python_3_11_through_3_14": python_supported,
            "git": facts.get("tool_git") == "yes",
            "contract": (
                "application is already built in a user-owned, non-group/world-writable Git "
                "workspace below the target home"
            ),
        }
        return {
            "schema": "determinism-lab/doctor/v1",
            "scope": "target",
            "target": target,
            "facts": facts,
            "checks": checks,
            "source_prerequisites": source_prerequisites,
            "custom_app_prerequisites": custom_app_prerequisites,
            "ok": all(checks.values()),
            "note": (
                "labctl never installs drivers, Docker, NVIDIA Container Toolkit, or OS packages "
                "automatically"
            ),
        }

    def _inspect_custom_app_identity(
        self, target: str, prepared: PreparedCustomRun,
    ) -> dict[str, Any]:
        """Bind one eligible target workspace/executable without running application content."""
        request = prepared.request
        workspace = request["remote_workspace"]
        executable = request["executable"]
        runtime_guard = ""
        if request["runtime_kind"] == "managed-hololink-container":
            image_id = request["runtime_image_id"]
            runtime_guard = (
                "observed_image=$(docker image inspect --format '{{.Id}}' "
                f"{shlex.quote(image_id)} 2>/dev/null || true); "
                f"[ \"$observed_image\" = {shlex.quote(image_id)} ] || {{ "
                "echo 'approved runtime image is unavailable or changed' >&2; exit 2; }; "
            )
        inner = f'''set -Eeuo pipefail
umask 077
root="$HOME/determinism-lab"
{_CUSTOM_APP_SYMLINK_COMPONENT_GUARD}workspace_relative={shlex.quote(workspace)}
resolved_home=$(cd -P -- "$HOME" && pwd)
require_owned_safe_directory "$resolved_home" "target home"
reject_symlink_components "$resolved_home" "$workspace_relative" "custom workspace"
require_owned_safe_directory_path "$resolved_home" "$workspace_relative" "custom workspace"
workspace="$resolved_home/$workspace_relative"
[ -d "$workspace" ] && [ ! -L "$workspace" ] || {{
  echo "custom workspace is missing or symlinked" >&2; exit 2;
}}
resolved_workspace=$(cd -P -- "$workspace" && pwd)
[ "$resolved_workspace" = "$workspace" ] || {{
  echo "custom workspace path is not canonical" >&2; exit 2;
}}
workspace="$resolved_workspace"
case "$workspace" in "$resolved_home"/*) ;; *)
  echo "custom workspace escapes the target home" >&2; exit 2;;
esac
[ "$(stat -Lc '%u' "$workspace" 2>/dev/null || true)" = "$(id -u)" ] || {{
  echo "custom workspace is not owned by the target user" >&2; exit 2;
}}
workspace_mode=$(stat -Lc '%a' "$workspace" 2>/dev/null || true)
[[ "$workspace_mode" =~ ^[0-7]+$ ]] && (( (8#$workspace_mode & 0022) == 0 )) || {{
  echo "custom workspace must not be group/world writable" >&2; exit 2;
}}
command -v python3 >/dev/null 2>&1 && command -v git >/dev/null 2>&1 || {{
  echo "custom runs require target Python 3.11-3.14 and Git" >&2; exit 2;
}}
python3 -c 'import sys; raise SystemExit(0 if (3, 11) <= sys.version_info < (3, 15) else 2)' || {{
  echo "custom runs require target Python 3.11-3.14" >&2; exit 2;
}}
git -C "$workspace" rev-parse --verify 'HEAD^{{commit}}' >/dev/null 2>&1 || {{
  echo "custom workspace must be a Git checkout with a commit" >&2; exit 2;
}}
executable_relative={shlex.quote(executable)}
reject_symlink_components "$workspace" "$executable_relative" "custom executable"
require_owned_safe_parent_path "$workspace" "$executable_relative" "custom executable"
executable="$workspace/$executable_relative"
[ -f "$executable" ] && [ -x "$executable" ] && [ ! -L "$executable" ] || {{
  echo "custom executable must be a non-symlink executable file" >&2; exit 2;
}}
resolved_executable=$(readlink -f -- "$executable")
[ "$resolved_executable" = "$executable" ] || {{
  echo "custom executable path is not canonical" >&2; exit 2;
}}
case "$resolved_executable" in "$workspace"/*) ;; *)
  echo "custom executable escapes its workspace" >&2; exit 2;;
esac
[ "$(stat -Lc '%u' "$resolved_executable" 2>/dev/null || true)" = "$(id -u)" ] || {{
  echo "custom executable is not owned by the target user" >&2; exit 2;
}}
executable_mode=$(stat -Lc '%a' "$resolved_executable" 2>/dev/null || true)
[[ "$executable_mode" =~ ^[0-7]+$ ]] && (( (8#$executable_mode & 0022) == 0 )) || {{
  echo "custom executable must not be group/world writable" >&2; exit 2;
}}
{runtime_guard}
exec python3 "$root/scripts/run_instrumented_app.py" inspect \
  --workspace "$workspace" --executable "$resolved_executable"
'''
        command = (
            _target_guard(request["target_fingerprint_sha256"])
            + _target_content_guard(request["deployment_content_manifest_sha256"])
            + "exec bash -c " + shlex.quote(inner)
        )
        result = self.ssh.run(
            target, command, timeout=90, check=False, max_output_bytes=256 * 1024,
        )
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        response = None
        if result.returncode == 0 and len(lines) == 1:
            def unique_pairs(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError(f"duplicate JSON key {key!r}")
                    value[key] = item
                return value
            try:
                response = json.loads(lines[0], object_pairs_hook=unique_pairs)
            except (json.JSONDecodeError, ValueError, RecursionError):
                response = None
        expected = {
            "ok", "action", "source_revision", "source_dirty", "source_state_sha256",
            "executable_sha256",
        }
        if (not isinstance(response, dict) or set(response) != expected
                or response.get("ok") is not True or response.get("action") != "inspect"):
            detail = (result.stderr or result.stdout).strip()[-2000:]
            raise RemoteError(
                f"custom application inspection failed on {target} (exit {result.returncode})"
                + (f": {detail}" if detail else "")
            )
        return {key: response[key] for key in expected - {"ok", "action"}}

    @_leased_target_operation
    def run_custom_app(
        self, target: str, *, prepared: PreparedCustomRun, apply: bool,
        approve_request_sha256: str | None = None,
        approve_unmarked_takeover: bool = False,
    ) -> dict[str, Any]:
        """Run one closed custom argv through the deployed, evidence-producing target helper."""
        verify_prepared_request(prepared, require_target_identity=False)
        prepared = bind_target_app_identity(
            prepared, self._inspect_custom_app_identity(target, prepared),
        )
        verify_prepared_request(prepared)
        request = prepared.request
        if target != request["target"]:
            raise ValidationError("custom application target changed after request preparation")
        if approve_unmarked_takeover is not request["approve_unmarked_takeover"]:
            raise ValidationError(
                "custom application takeover choice changed after request preparation"
            )
        preview = prepared.preview()
        if not apply:
            return preview
        if approve_request_sha256 != prepared.request_sha256:
            raise ApprovalRequired(
                "custom application apply requires the exact --approve-request-sha256 "
                "printed by a matching dry-run of the unchanged target app"
            )

        workspace = request["remote_workspace"]
        executable = request["executable"]
        arguments = " ".join(shlex.quote(value) for value in request["arguments"])
        runner_arguments = (
            " -- " + arguments if arguments else ""
        )
        runtime_guard = ""
        runtime_option = ""
        if request["runtime_kind"] == "managed-hololink-container":
            image_id = request["runtime_image_id"]
            runtime_guard = (
                "observed_image=$(docker image inspect --format '{{.Id}}' "
                f"{shlex.quote(image_id)} 2>/dev/null || true)\n"
                f"[ \"$observed_image\" = {shlex.quote(image_id)} ] || {{\n"
                "  echo \"approved runtime image is unavailable or changed\" >&2; exit 2;\n"
                "}\n"
            )
            runtime_option = " --runtime-image-id " + shlex.quote(image_id)
        config_name = request["config_sha256"] + ".json"
        content_guard = _target_content_guard(
            request["deployment_content_manifest_sha256"]
        )
        inner = f'''set -Eeuo pipefail
umask 077
root="$HOME/determinism-lab"
{content_guard}
{_CUSTOM_APP_SYMLINK_COMPONENT_GUARD}workspace_relative={shlex.quote(workspace)}
resolved_home=$(cd -P -- "$HOME" && pwd)
require_owned_safe_directory "$resolved_home" "target home"
reject_symlink_components "$resolved_home" "$workspace_relative" "custom workspace"
require_owned_safe_directory_path "$resolved_home" "$workspace_relative" "custom workspace"
workspace="$resolved_home/$workspace_relative"
[ -d "$workspace" ] && [ ! -L "$workspace" ] || {{
  echo "custom workspace is missing or symlinked" >&2; exit 2;
}}
resolved_workspace=$(cd -P -- "$workspace" && pwd)
[ "$resolved_workspace" = "$workspace" ] || {{
  echo "custom workspace path is not canonical" >&2; exit 2;
}}
workspace="$resolved_workspace"
case "$workspace" in "$resolved_home"/*) ;; *)
  echo "custom workspace escapes the target home" >&2; exit 2;;
esac
[ "$(stat -Lc '%u' "$workspace" 2>/dev/null || true)" = "$(id -u)" ] || {{
  echo "custom workspace is not owned by the target user" >&2; exit 2;
}}
workspace_mode=$(stat -Lc '%a' "$workspace" 2>/dev/null || true)
[[ "$workspace_mode" =~ ^[0-7]+$ ]] && (( (8#$workspace_mode & 0022) == 0 )) || {{
  echo "custom workspace must not be group/world writable" >&2; exit 2;
}}
command -v python3 >/dev/null 2>&1 && command -v git >/dev/null 2>&1 || {{
  echo "custom runs require target Python 3.11-3.14 and Git" >&2; exit 2;
}}
python3 -c 'import sys; raise SystemExit(0 if (3, 11) <= sys.version_info < (3, 15) else 2)' || {{
  echo "custom runs require target Python 3.11-3.14" >&2; exit 2;
}}
git -C "$workspace" rev-parse --verify 'HEAD^{{commit}}' >/dev/null 2>&1 || {{
  echo "custom workspace must be a Git checkout with a commit" >&2; exit 2;
}}
executable_relative={shlex.quote(executable)}
reject_symlink_components "$workspace" "$executable_relative" "custom executable"
require_owned_safe_parent_path "$workspace" "$executable_relative" "custom executable"
executable="$workspace/$executable_relative"
[ -f "$executable" ] && [ -x "$executable" ] && [ ! -L "$executable" ] || {{
  echo "custom executable must be a non-symlink executable file" >&2; exit 2;
}}
resolved_executable=$(readlink -f -- "$executable")
[ "$resolved_executable" = "$executable" ] || {{
  echo "custom executable path is not canonical" >&2; exit 2;
}}
case "$resolved_executable" in "$workspace"/*) ;; *)
  echo "custom executable escapes its workspace" >&2; exit 2;;
esac
[ "$(stat -Lc '%u' "$resolved_executable" 2>/dev/null || true)" = "$(id -u)" ] || {{
  echo "custom executable is not owned by the target user" >&2; exit 2;
}}
executable_mode=$(stat -Lc '%a' "$resolved_executable" 2>/dev/null || true)
[[ "$executable_mode" =~ ^[0-7]+$ ]] && (( (8#$executable_mode & 0022) == 0 )) || {{
  echo "custom executable must not be group/world writable" >&2; exit 2;
}}
{runtime_guard}python3 "$root/scripts/run_instrumented_app.py" inspect \
  --workspace "$workspace" \
  --executable "$resolved_executable" \
  --expected-source-revision {shlex.quote(request['source_revision'])} \
  --expected-source-dirty {'dirty' if request['source_dirty'] else 'clean'} \
  --expected-source-state-sha256 {shlex.quote(request['source_state_sha256'])} \
  --expected-executable-sha256 {shlex.quote(request['executable_sha256'])} >/dev/null
config_dir="$root/host-span-configs"
results_dir="$root/results"
for directory in "$config_dir" "$results_dir"; do
  [ ! -L "$directory" ] || {{
    echo "custom config/results directory is a symlink" >&2; exit 2;
  }}
  if [ ! -e "$directory" ]; then
    mkdir -m 0700 -- "$directory" || {{
      echo "custom config/results directory creation failed" >&2; exit 2;
    }}
  fi
done
[ ! -L "$config_dir" ] && [ ! -L "$results_dir" ] \
  && [ "$(stat -Lc '%u:%a' "$config_dir")" = "$(id -u):700" ] \
  && [ "$(stat -Lc '%u:%a' "$results_dir")" = "$(id -u):700" ] || {{
  echo "custom config/results directories have unsafe ownership or mode" >&2; exit 2;
}}
incoming=
{_CUSTOM_APP_CONFIG_CLEANUP_TRAPS}
incoming=$(mktemp "$config_dir/.incoming.XXXXXX")
cat > "$incoming"
[ "$(stat -c '%s' "$incoming")" -ge 1 ] \
  && [ "$(stat -c '%s' "$incoming")" -le 262144 ] || {{
  echo "custom run config has an invalid size" >&2; exit 2;
}}
actual_config=$(sha256sum "$incoming" | cut -d' ' -f1)
[ "$actual_config" = {shlex.quote(request['config_sha256'])} ] || {{
  echo "custom run config transfer digest mismatch" >&2; exit 2;
}}
config="$config_dir"/{shlex.quote(config_name)}
if [ -e "$config" ]; then
  [ -f "$config" ] && [ ! -L "$config" ] \
    && [ "$(stat -Lc '%u:%a' "$config")" = "$(id -u):600" ] \
    && [ "$(sha256sum "$config" | cut -d' ' -f1)" = "$actual_config" ] || {{
    echo "existing custom run config is unsafe or has different bytes" >&2; exit 2;
  }}
else
  chmod 0600 "$incoming"
  mv -n -- "$incoming" "$config"
  [ -f "$config" ] && [ ! -L "$config" ] \
    && [ "$(stat -Lc '%u:%a' "$config")" = "$(id -u):600" ] \
    && [ "$(sha256sum "$config" | cut -d' ' -f1)" = "$actual_config" ] || {{
    echo "custom run config publication failed" >&2; exit 2;
  }}
fi
{_CUSTOM_APP_CONFIG_CLEANUP_BEFORE_EXEC}
APPROVE_UNMARKED_TAKEOVER={'1' if request['approve_unmarked_takeover'] else '0'} \
  bash "$root/scripts/run_app.sh" stop >/dev/null
export PYTHONPATH="$root${{PYTHONPATH:+:$PYTHONPATH}}"
exec python3 "$root/scripts/run_instrumented_app.py" run \
  --workspace "$workspace" \
  --config "$config" \
  --config-sha256 {shlex.quote(request['config_sha256'])} \
  --executable "$resolved_executable" \
  --results-dir "$results_dir" \
  --host-id {request['host_id']} \
  --device-uuid {shlex.quote(request['device_uuid'])} \
  --source {shlex.quote(request['effective_source'])} \
  --samples {request['expected_samples']} \
  --sample-start {request['sample_start']} \
  --timeout {request['timeout']} \
  --expected-source-revision {shlex.quote(request['source_revision'])} \
  --expected-source-dirty {'dirty' if request['source_dirty'] else 'clean'} \
  --expected-source-state-sha256 {shlex.quote(request['source_state_sha256'])} \
  --expected-executable-sha256 {shlex.quote(request['executable_sha256'])} \
  --approval-request-sha256 {shlex.quote(prepared.request_sha256)} \
  --source-binding-sha256 {shlex.quote(request['source_binding_sha256'])} \
  --runtime-kind {shlex.quote(request['runtime_kind'])}{runtime_option}{runner_arguments}
'''
        command = (
            _target_guard(request["target_fingerprint_sha256"])
            + "exec bash \"$HOME/determinism-lab/scripts/with_target_lock.sh\" "
            + "bash -c " + shlex.quote(inner)
        )
        result = self.ssh.run(
            target, command, timeout=int(request["timeout"]) + 90,
            input_bytes=prepared.config_bytes, check=False, max_output_bytes=256 * 1024,
        )
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        response: Any = None
        if lines and len(lines[-1].encode("utf-8")) <= 64 * 1024:
            def unique_pairs(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError(f"duplicate JSON key {key!r}")
                    value[key] = item
                return value
            try:
                response = json.loads(lines[-1], object_pairs_hook=unique_pairs)
            except (json.JSONDecodeError, ValueError, RecursionError):
                response = None
        if result.returncode not in {0, 3} or not isinstance(response, dict):
            detail = (result.stderr or result.stdout).strip()[-2000:]
            raise RemoteError(
                f"custom application run failed on {target} (exit {result.returncode})"
                + (f": {detail}" if detail else "")
            )
        try:
            response = validate_runner_response(response, prepared)
        except ValidationError as exc:
            raise RemoteError(str(exc)) from exc
        if ((result.returncode == 0) is not response["ok"]):
            raise RemoteError(
                "custom application runner exit code contradicts its validated outcome"
            )
        response.update({
            "status": "completed" if response["ok"] else "invalid",
            "request_sha256": prepared.request_sha256,
            "config_sha256": request["config_sha256"],
            "source_state": "bound_in_sidecar",
            "applied": True,
        })
        return response

    @_leased_target_operation
    def probe(self, target: str,
              target_fingerprint_sha256: str | None = None, *,
              requested_source: str = "auto",
              video_device: str | None = None,
              video_format: str | None = None,
              video_width: int | None = None,
              video_height: int | None = None,
              video_fps: float | None = None,
              video_device_origin: str | None = None) -> dict[str, Any]:
        """Probe only the requested input path, with fail-closed explicit selection."""
        target = validate_ssh_target(target)
        if requested_source not in {"auto", "hsb", "v4l2", "synthetic"}:
            raise ValidationError(
                "requested source must be auto, hsb, v4l2, or synthetic"
            )
        device_origin = (
            video_device_origin
            if video_device_origin is not None
            else ("explicit" if video_device is not None else "default")
        )
        if device_origin not in {"default", "saved", "explicit"}:
            raise ValidationError(
                "V4L2 device origin must be default, saved, or explicit")
        expected_mode = validate_mode_request({
            "device": (DEFAULT_V4L2_MODE["device"]
                       if video_device is None else video_device),
            "fourcc": (DEFAULT_V4L2_MODE["fourcc"]
                       if video_format is None else video_format),
            "width": (DEFAULT_V4L2_MODE["width"]
                      if video_width is None else video_width),
            "height": (DEFAULT_V4L2_MODE["height"]
                       if video_height is None else video_height),
            "fps": DEFAULT_V4L2_MODE["fps"] if video_fps is None else video_fps,
        })
        guard = _target_guard(target_fingerprint_sha256)
        system = self.doctor_target(
            target, target_fingerprint_sha256=target_fingerprint_sha256)

        def result_payload(hsb: dict[str, Any], usb: dict[str, Any], selected: str) -> dict[str, Any]:
            facts = system["facts"]
            capabilities = {
                "sources": [
                    item
                    for item, available in (
                        ("hsb", hsb.get("status") == "detected"),
                        ("v4l2", usb.get("status") == "detected"),
                        ("synthetic", True),
                    )
                    if available
                ],
                "rdma": facts.get("rdma") == "yes",
                "rt_kernel": "rt" in facts.get("kernel", "").lower(),
                "ptp_active": facts.get("ptp_active") == "yes",
                "clock_service": facts.get("clock_service") == "yes",
                "image": facts.get("image") == "present",
            }
            return {
                "schema": "determinism-lab/capability-probe/v1",
                "target": target,
                "probed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "requested_source": requested_source,
                "system": facts,
                "hsb": hsb,
                "usb": usb,
                "selected_source": selected,
                "capabilities": capabilities,
            }

        skipped = {"status": "not_probed_by_request", "reason": "source_not_requested"}
        if requested_source == "synthetic":
            return result_payload(dict(skipped), dict(skipped), "synthetic")

        if requested_source == "v4l2":
            image_id = ""
            hsb_result = CompletedRemote(
                0, "labctl_hsb_status=not_probed_by_request\n", ""
            )
        else:
            image_identity = self._inspect_image(
                target, target_fingerprint_sha256=target_fingerprint_sha256)
            image_id = str(image_identity.get("image_id") or "")
            hsb_result = None
        hsb_program = """import ipaddress, json
import hololink as hl
seen = []
callback = lambda metadata: (seen.append(dict(metadata)) or False)
hl.Enumerator('').enumerated(callback, hl.Timeout(8))
device = seen[0] if seen else {}
peer = device.get('peer_ip')
sensor = device.get('sensor_number')
try:
    address = ipaddress.ip_address(peer) if isinstance(peer, str) else None
    valid_sensor = sensor is None or (isinstance(sensor, int) and not isinstance(sensor, bool)
                                      and 0 <= sensor <= 7)
    valid = address is not None and address.version == 4 and valid_sensor
except ValueError:
    valid = False
print(json.dumps({'ip': str(address), 'sensor_number': sensor} if valid else {}))
"""
        hsb_command = (
            guard + "set +e; echo labctl_step=hsb; "
            f"if ! docker image inspect {shlex.quote(image_id)} >/dev/null 2>&1; then "
            "echo labctl_hsb_status=image_missing; exit 0; fi; "
            "tmp=$(mktemp); "
            "timeout 25 docker run --pull=never --rm --net host "
            f"{shlex.quote(image_id)} python3 -c {shlex.quote(hsb_program)} >\"$tmp\" 2>&1; rc=$?; "
            "out=$(tail -n 1 \"$tmp\"); rm -f \"$tmp\"; "
            "if [ \"$rc\" -ne 0 ]; then echo labctl_hsb_status=probe_failed; "
            "echo \"labctl_hsb_reason=enumerator_exit_$rc\"; exit 0; fi; "
            "if [ -n \"$out\" ] && [ \"$out\" != \"{}\" ]; then "
            "echo labctl_hsb_status=detected; echo \"labctl_hsb_json=$out\"; "
            "else echo labctl_hsb_status=not_detected; fi"
        )
        if hsb_result is None:
            hsb_result = self.ssh.run(target, hsb_command, timeout=40, check=False)
        hsb_fields = _parse_key_values(hsb_result.stdout)
        reported_hsb_status = hsb_fields.get("hsb_status", "probe_failed")
        if hsb_result.returncode != 0:
            hsb: dict[str, Any] = {
                "status": "probe_failed", "reason": f"remote_exit_{hsb_result.returncode}"
            }
        else:
            hsb = {
                "status": reported_hsb_status
                if reported_hsb_status in {
                    "not_detected", "image_missing", "probe_failed", "not_probed_by_request",
                }
                else "probe_failed",
                "reason": hsb_fields.get("hsb_reason"),
            }
        if (hsb_result.returncode == 0 and reported_hsb_status == "detected"
                and hsb_fields.get("hsb_json")):
            try:
                decoded = json.loads(hsb_fields["hsb_json"])
                if not isinstance(decoded, dict):
                    raise ValueError("probe response is not an object")
                address = ipaddress.ip_address(str(decoded.get("ip", "")))
                if address.version != 4:
                    raise ValueError("HSB peer is not IPv4")
                sensor_number = decoded.get("sensor_number")
                if sensor_number is not None and (
                    isinstance(sensor_number, bool) or not isinstance(sensor_number, int)
                    or not 0 <= sensor_number <= 7
                ):
                    raise ValueError("HSB sensor number is outside 0..7")
                hsb.update(decoded)
                hsb["ip"] = str(address)
                hsb["status"] = "detected"
            except (json.JSONDecodeError, ValueError):
                hsb["status"] = "invalid_probe_response"
        elif hsb_result.returncode == 0 and (
                reported_hsb_status == "detected" or hsb_fields.get("hsb_json")):
            # A status and payload that contradict one another is not absence evidence.
            hsb["status"] = "invalid_probe_response"
            hsb["reason"] = "contradictory_or_missing_hsb_payload"

        if requested_source == "hsb":
            if hsb.get("status") != "detected" or not hsb.get("ip"):
                raise LabctlError(
                    f"requested HSB source is {hsb.get('status')}; explicit selection never "
                    "falls back"
                )
            return result_payload(hsb, dict(skipped), "hsb")

        usb_command = V4L2_ENDPOINT_FINGERPRINT_SHELL + r'''
echo labctl_step=usb
if ! command -v v4l2-ctl >/dev/null 2>&1; then
  echo labctl_usb_status=probe_unavailable
  echo labctl_usb_reason=v4l2-ctl_missing
  exit 0
fi
payload=$(mktemp)
trap 'rm -f "$payload" "${tmp:-}"' EXIT
candidates=0
failures=0
successes=0
for dev in /dev/video*; do
  [ -c "$dev" ] || continue
  candidates=$((candidates + 1))
  tmp=$(mktemp)
  if v4l2-ctl -d "$dev" --list-formats-ext >"$tmp" 2>/dev/null; then
    fingerprint=$(v4l2_endpoint_fingerprint "$dev") || {
      failures=$((failures + 1))
      rm -f "$tmp"
      tmp=
      continue
    }
    printf 'FINGERPRINT %s %s\n' "$dev" "$fingerprint" >>"$payload"
    printf 'FMTS %s\n' "$dev" >>"$payload"
    cat "$tmp" >>"$payload"
    printf '\nENDFMTS\n' >>"$payload"
    successes=$((successes + 1))
  else
    failures=$((failures + 1))
  fi
  rm -f "$tmp"
  tmp=
done
if [ "$successes" -gt 0 ]; then
  if [ "$failures" -gt 0 ]; then
    echo labctl_usb_status=probe_failed
    echo labctl_usb_reason=format_enumeration_incomplete
    echo "labctl_usb_candidates=$candidates"
    echo "labctl_usb_successes=$successes"
    echo "labctl_usb_failures=$failures"
    exit 0
  fi
  if [ "$successes" -gt __DEVICE_LIMIT__ ]; then
    echo labctl_usb_status=probe_failed
    echo labctl_usb_reason=too_many_video_nodes
    exit 0
  fi
  bytes=$(wc -c <"$payload" | tr -d '[:space:]')
  if [ -z "$bytes" ] || [ "$bytes" -le 0 ] || [ "$bytes" -gt __FORMAT_LIMIT__ ]; then
    echo labctl_usb_status=probe_failed
    echo labctl_usb_reason=format_enumeration_too_large_or_empty
    exit 0
  fi
  echo labctl_usb_status=detected
  echo "labctl_usb_candidates=$candidates"
  echo "labctl_usb_successes=$successes"
  echo "labctl_usb_failures=$failures"
  echo "labctl_usb_formats_bytes=$bytes"
  digest=$(sha256sum "$payload" | cut -d' ' -f1)
  encoded=$(base64 <"$payload" | tr -d '\n')
  echo "labctl_usb_formats_sha256=$digest"
  echo "labctl_usb_formats_b64=$encoded"
elif [ "$candidates" -gt 0 ] && [ "$failures" -eq "$candidates" ]; then
  echo labctl_usb_status=probe_failed
  echo labctl_usb_reason=format_enumeration_failed
else
  echo labctl_usb_status=not_detected
fi
'''
        usb_command = usb_command.replace(
            "__FORMAT_LIMIT__", str(MAX_V4L2_ENUMERATION_BYTES)).replace(
                "__DEVICE_LIMIT__", str(MAX_V4L2_DEVICES))
        usb_result = self.ssh.run(target, guard + usb_command, timeout=30, check=False)
        usb_fields = _parse_key_values(usb_result.stdout)
        reported_usb_status = usb_fields.get("usb_status", "probe_failed")
        usb = {
            "status": (
                reported_usb_status
                if usb_result.returncode == 0 and reported_usb_status in {
                    "detected", "not_detected", "probe_unavailable", "probe_failed"
                }
                else "probe_failed"
            ),
            "device": None,
            "reason": (
                f"remote_exit_{usb_result.returncode}"
                if usb_result.returncode != 0 else usb_fields.get("usb_reason")
            ),
        }
        if usb_result.returncode == 0 and reported_usb_status == "detected":
            try:
                encoded = usb_fields.get("usb_formats_b64")
                claimed_bytes = int(usb_fields.get("usb_formats_bytes", ""))
                claimed_sha256 = usb_fields.get("usb_formats_sha256", "")
                claimed_candidates = int(usb_fields.get("usb_candidates", ""))
                claimed_successes = int(usb_fields.get("usb_successes", ""))
                claimed_failures = int(usb_fields.get("usb_failures", ""))
                if (not isinstance(encoded, str)
                        or len(encoded) > ((MAX_V4L2_ENUMERATION_BYTES + 2) // 3) * 4 + 4
                        or not 1 <= claimed_bytes <= MAX_V4L2_ENUMERATION_BYTES
                        or not _SHA256_RE.fullmatch(claimed_sha256)
                        or not 1 <= claimed_candidates <= MAX_V4L2_DEVICES
                        or not 1 <= claimed_successes <= claimed_candidates
                        or claimed_failures != 0
                        or claimed_successes + claimed_failures != claimed_candidates):
                    raise ValueError("malformed enumeration envelope")
                enumeration = base64.b64decode(encoded, validate=True)
                if (len(enumeration) != claimed_bytes
                        or hashlib.sha256(enumeration).hexdigest() != claimed_sha256):
                    raise ValueError("enumeration envelope identity mismatch")
                enumeration_text = enumeration.decode("utf-8")
                modes_by_node = parse_v4l2_modes_by_node(enumeration_text)
                endpoint_fingerprints = parse_endpoint_fingerprints(enumeration_text)
                enumerated_devices = sorted(modes_by_node)
                if (len(enumerated_devices) != claimed_successes
                        or len(enumerated_devices) != len(set(enumerated_devices))
                        or set(endpoint_fingerprints) != set(enumerated_devices)):
                    raise ValueError("enumerated node count conflicts with envelope")
                capture_devices = sorted(
                    device for device, modes in modes_by_node.items() if modes)
                capture = choose_capture_device(
                    modes_by_node,
                    (str(expected_mode["device"])
                     if device_origin in {"saved", "explicit"} else None),
                    strict_preferred=device_origin == "explicit",
                )
                if not capture:
                    if (device_origin == "explicit"
                            and expected_mode["device"] not in capture_devices):
                        usb.update(
                            status="configured_capture_node_unavailable",
                            reason="explicit_video_device_did_not_enumerate_capture_modes",
                            requested_device=expected_mode["device"],
                            requested_device_origin=device_origin,
                            enumerated_devices=enumerated_devices,
                            capture_devices=capture_devices,
                        )
                    elif len(capture_devices) > 1:
                        usb.update(
                            status="ambiguous_capture_nodes",
                            reason="multiple_capture_nodes_require_explicit_video_device",
                            requested_device=expected_mode["device"],
                            requested_device_origin=device_origin,
                            enumerated_devices=enumerated_devices,
                            capture_devices=capture_devices,
                        )
                    else:
                        raise ValueError("no discrete capture modes were parsed")
                else:
                    selected_modes = modes_by_node[capture]
                    if len(selected_modes) > MAX_V4L2_MODES:
                        raise ValueError("enumerated mode count exceeds the bounded contract")
                    configured_mode = {**expected_mode, "device": capture}
                    usb.update({
                        "status": "detected",
                        "device": capture,
                        "requested_device": expected_mode["device"],
                        "requested_device_origin": device_origin,
                        "device_reconciled": capture != expected_mode["device"],
                        "enumerated_devices": enumerated_devices,
                        "capture_devices": capture_devices,
                        "configured_mode": configured_mode,
                        "endpoint_fingerprint_sha256": endpoint_fingerprints[capture],
                        "configured_mode_supported": supports_mode(
                            selected_modes, configured_mode),
                        "modes": mode_dicts(selected_modes),
                        "enumeration_bytes": claimed_bytes,
                        "enumeration_sha256": claimed_sha256,
                        "enumeration_complete": True,
                        "reason": None,
                    })
            except (UnicodeDecodeError, ValueError, TypeError):
                usb.update(
                    status="invalid_probe_response", device=None,
                    reason="malformed_or_unbounded_v4l2_mode_evidence",
                )
        elif usb_result.returncode == 0 and usb_fields.get("usb_formats_b64") is not None:
            usb.update(
                status="invalid_probe_response", device=None,
                reason="contradictory_v4l2_mode_evidence",
            )
        if requested_source == "v4l2":
            if (usb.get("status") != "detected"
                    or usb.get("configured_mode_supported") is not True):
                detail = usb.get("reason") or (
                    "configured_mode_not_supported"
                    if usb.get("status") == "detected" else usb.get("status")
                )
                raise LabctlError(
                    f"requested V4L2 source is unavailable ({detail}); explicit selection "
                    "never falls back"
                )
            return result_payload(dict(skipped), usb, "v4l2")
        if hsb.get("status") == "detected" and hsb.get("ip"):
            selected = "hsb"
        elif usb.get("status") == "detected":
            selected = "v4l2"
        else:
            selected = "synthetic"
        return result_payload(hsb, usb, selected)

    @_leased_target_operation
    def inspect_target_root(
        self, target: str, *, target_fingerprint_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Classify the fixed deployment root without revealing its directory contents."""
        command = _target_guard(target_fingerprint_sha256) + r'''set +e
target="$HOME/determinism-lab"
if test -L "$target"; then
  echo labctl_target_root_state=unsafe_symlink
elif ! test -e "$target"; then
  echo labctl_target_root_state=absent
elif ! test -d "$target"; then
  echo labctl_target_root_state=unsafe_not_directory
elif test -L "$target/.labctl-root-owner"; then
  echo labctl_target_root_state=unsafe_marker_symlink
elif test -f "$target/.labctl-root-owner" \
  && test "$(stat -c '%u:%a' "$target/.labctl-root-owner" 2>/dev/null)" = "$(id -u):644" \
  && grep -Fxq 'schema=determinism-lab/deployment-root/v1' "$target/.labctl-root-owner" \
  && test "$(wc -l < "$target/.labctl-root-owner" | tr -d '[:space:]')" = 1; then
  echo labctl_target_root_state=managed
elif test -e "$target/.labctl-root-owner"; then
  echo labctl_target_root_state=unsafe_marker_invalid
elif find "$target" -mindepth 1 -maxdepth 1 -print -quit | grep -q .; then
  echo labctl_target_root_state=unmarked_nonempty
else
  echo labctl_target_root_state=unmarked_empty
fi
'''
        result = self.ssh.run(validate_ssh_target(target), command, timeout=20, check=False)
        fields = _parse_key_values(result.stdout)
        state = fields.get("target_root_state")
        allowed = {
            "absent", "managed", "unmarked_empty", "unmarked_nonempty",
            "unsafe_symlink", "unsafe_not_directory", "unsafe_marker_symlink",
            "unsafe_marker_invalid",
        }
        if result.returncode != 0 or state not in allowed:
            return {
                "target_dir": "~/determinism-lab", "state": "probe_failed",
                "reason": f"remote_exit_{result.returncode}" if result.returncode else
                "missing_or_invalid_inventory_response",
            }
        return {"target_dir": "~/determinism-lab", "state": state}

    @_leased_target_operation
    def deploy(self, target: str, *, apply: bool,
               approve_target_root_takeover: bool = False,
               target_fingerprint_sha256: str | None = None) -> dict[str, Any]:
        target = validate_ssh_target(target)
        summary = build_archive(self.repo)
        payload = {
            "target": target,
            "target_dir": "~/determinism-lab",
            "file_count": summary.file_count,
            "content_bytes": summary.byte_count,
            "manifest_sha256": summary.manifest_sha256,
            "content_manifest_sha256": summary.content_manifest_sha256,
            "git_revision": summary.git_revision,
            "git_dirty": summary.git_dirty,
            "applied": False,
        }
        try:
            if not apply:
                payload["status"] = "dry_run"
                return payload
            if (summary.git_dirty is None
                    or not re.fullmatch(r"[0-9a-f]{40}", summary.git_revision)):
                raise ValidationError(
                    "applied deployment requires a Git checkout with verifiable revision and "
                    "dirty state; clone the repository instead of deploying an unpacked archive"
                )
            with summary.path.open("rb") as stream:
                takeover = (
                    "APPROVE_TARGET_ROOT_TAKEOVER=1 "
                    if approve_target_root_takeover else ""
                )
                result = self.ssh.stream_file(
                    target, _target_guard(target_fingerprint_sha256)
                    + takeover + REMOTE_EXTRACT_COMMAND,
                    stream, timeout=1200)
            payload["applied"] = True
            payload["verification"] = result.stdout.strip().splitlines()[-1:] or ["ok"]
            return payload
        finally:
            summary.path.unlink(missing_ok=True)

    @staticmethod
    def _recognise_family(facts: dict[str, Any]) -> str | None:
        compatible = str(facts.get("compatible", "")).lower()
        product = str(facts.get("product", "")).lower()
        gpus = str(facts.get("gpu_names", "")).lower()
        if "p4071-0008" in compatible or "nvidia igx thor developer kit mini" in product:
            return "igx-thor-t5000"
        if "p3740-0002" in compatible or (
            "nvidia igx thor developer kit" in product and "mini" not in product
        ):
            return "igx-thor-t7000"
        if any(token in product for token in ("nvidia_dgx_spark", "dgx spark", "p4242")):
            return "dgx-spark"
        if "gb10" in gpus:
            return "dgx-spark"
        return None

    def platform_build_profile(self, family: str) -> dict[str, Any] | None:
        return catalog_build_profile(self.repo, family)

    def repair_build_profile(
        self, family: str, readiness: dict[str, Any]
    ) -> dict[str, Any]:
        """Resolve an existing device's reviewed or explicitly recorded build contract."""
        defaults = self.platform_build_profile(family)
        if defaults is not None:
            return dict(defaults)
        recorded = {
            "gpu_mode": readiness.get("image_mode"),
            "engine_target": readiness.get("engine_target"),
            "hololink": readiness.get("have_hololink"),
            "cuda_arch": readiness.get("cuda_arch"),
        }
        if recorded["gpu_mode"] not in {"igpu", "dgpu"}:
            raise ValidationError(
                "experimental platform readiness has no valid recorded image mode; "
                "re-run onboarding with explicit platform options")
        try:
            validate_slug(str(recorded["engine_target"] or ""), label="GPU target")
        except ValidationError as exc:
            raise ValidationError(
                "experimental platform readiness has no valid recorded engine target; "
                "re-run onboarding with explicit platform options") from exc
        if type(recorded["hololink"]) is not bool:
            raise ValidationError(
                "experimental platform readiness has no recorded Hololink build mode; "
                "re-run onboarding with explicit platform options")
        if not re.fullmatch(r"[0-9]{2,3}", str(recorded["cuda_arch"] or "")):
            raise ValidationError(
                "experimental platform readiness has no valid recorded CUDA architecture; "
                "re-run onboarding with explicit platform options")
        return recorded

    def platform_clock_profile(self, family: str) -> dict[str, Any] | None:
        return catalog_clock_profile(self.repo, family)

    def measurement_gpu_index(self, family: str) -> int:
        """Return the nvidia-smi index of this platform family's measurement GPU."""
        return _measurement_gpu_index(self.platform_clock_profile(family))

    def application_build_options(
        self, family: str, hololink_mode: str, cuda_arch: str | None
    ) -> tuple[bool, str]:
        defaults = self.platform_build_profile(family)
        if hololink_mode == "auto":
            if defaults is None:
                raise ValidationError(
                    "unknown or unregistered platform: pass --hololink on|off explicitly"
                )
            have_hololink = bool(defaults["hololink"])
        else:
            have_hololink = hololink_mode == "on"
        resolved_arch = cuda_arch or (str(defaults["cuda_arch"]) if defaults else "")
        if not re.fullmatch(r"[0-9]{2,3}", resolved_arch):
            raise ValidationError(
                "unknown or unregistered platform: pass --cuda-arch explicitly"
            )
        return have_hololink, resolved_arch

    def image_cuda_arch(self, family: str, explicit: str | None) -> str:
        defaults = self.platform_build_profile(family)
        value = explicit or (str(defaults["cuda_arch"]) if defaults else "")
        if not re.fullmatch(r"[0-9]{2,3}", value):
            raise ValidationError(
                "unknown or unregistered platform: pass --cuda-arch explicitly"
            )
        return value

    @staticmethod
    def _ptp_qualification(probe: dict[str, Any]) -> dict[str, Any]:
        """Describe metric-level PTP readiness without gating operational onboarding.

        A service probe is prerequisite evidence only.  The immutable sidecar and records from
        each physical HSB run capture clock evidence without promoting unresolved receiver-event
        semantics to a comparison-grade metric.
        """
        if probe.get("selected_source") != "hsb":
            return {
                "status": "not_required_for_selected_source",
                "qualified": None,
                "reason": "the selected source has no HSB cross-clock metric",
            }
        if (probe.get("capabilities") or {}).get("ptp_active"):
            return {
                "status": "run_verification_required",
                "qualified": False,
                "reason": (
                    "PTP service is active and every HSB result must still record lock/offset; "
                    "PTP does not resolve receiver-event semantics, so source-timestamp to "
                    "memory remains experimental"
                ),
            }
        return {
            "status": "service_inactive",
            "qualified": False,
            "reason": (
                "PTP service was not active; host-clock and same-FPGA-clock sensor-readout "
                "metrics remain separate, while source-timestamp to memory is experimental"
            ),
        }

    def platform_qualification(self, family: str) -> str:
        return catalog_platform_qualification(self.repo, family)

    def _resolve_onboarding_profile(
        self,
        host: dict[str, Any],
        facts: dict[str, Any],
        *,
        gpu_mode: str,
        gpu_target: str,
        hololink_mode: str,
        cuda_arch: str | None,
    ) -> dict[str, Any]:
        """Resolve one build/clock profile from live facts without mutating the registry."""
        family = str(host.get("family") or "")
        defaults = self.platform_build_profile(family)
        recognised = self._recognise_family(facts)
        if defaults is not None:
            if recognised is None:
                raise ValidationError(
                    f"live target facts do not corroborate configured platform {family!r}"
                )
            if recognised != family:
                raise ValidationError(
                    f"configured platform {family!r} conflicts with live target recognition "
                    f"{recognised!r}; register the physical device correctly"
                )
        elif recognised:
            family = recognised
            defaults = self.platform_build_profile(family)
        if family in {"", "auto"}:
            family = "unknown"

        resolved_mode = gpu_mode if gpu_mode != "auto" else (
            str(defaults["gpu_mode"]) if defaults else ""
        )
        resolved_target = gpu_target if gpu_target != "auto" else (
            str(defaults["engine_target"]) if defaults else ""
        )
        if hololink_mode == "auto":
            resolved_hololink = defaults.get("hololink") if defaults else None
        else:
            resolved_hololink = hololink_mode == "on"
        resolved_arch = cuda_arch or (str(defaults["cuda_arch"]) if defaults else "")
        if defaults is not None:
            expected_profile = {
                "gpu_mode": str(defaults["gpu_mode"]),
                "gpu_target": str(defaults["engine_target"]),
                "hololink": bool(defaults["hololink"]),
                "cuda_arch": str(defaults["cuda_arch"]),
            }
            resolved_profile = {
                "gpu_mode": resolved_mode,
                "gpu_target": resolved_target,
                "hololink": resolved_hololink,
                "cuda_arch": resolved_arch,
            }
            if resolved_profile != expected_profile:
                raise ValidationError(
                    f"catalogued platform {family!r} requires reviewed build profile "
                    f"{expected_profile!r}; requested {resolved_profile!r}"
                )
        missing_overrides = [
            name for name, value in (
                ("--gpu-mode", resolved_mode), ("--gpu-target", resolved_target),
                ("--hololink", resolved_hololink), ("--cuda-arch", resolved_arch),
            ) if value in {None, ""}
        ]
        if missing_overrides:
            raise ValidationError(
                "platform was not recognised safely; repeat onboarding with explicit "
                + ", ".join(missing_overrides)
            )
        validate_slug(str(resolved_target), label="GPU target")
        if resolved_mode not in {"igpu", "dgpu"}:
            raise ValidationError("resolved GPU mode must be igpu or dgpu")
        if not re.fullmatch(r"[0-9]{2,3}", str(resolved_arch)):
            raise ValidationError("resolved CUDA architecture is invalid")
        return {
            "configured_family": str(host.get("family") or "auto"),
            "recognised_family": recognised,
            "family": family,
            "known_platform": defaults is not None,
            "platform_qualification": self.platform_qualification(family),
            "gpu_mode": resolved_mode,
            "gpu_target": resolved_target,
            "hololink": bool(resolved_hololink),
            "cuda_arch": str(resolved_arch),
            "clock_profile": self.platform_clock_profile(family),
        }

    def onboard_preflight(
        self,
        host: dict[str, Any],
        *,
        requested_source: str,
        allow_network: bool,
        approve_image_replace: bool,
        approve_sudo: bool,
        allow_unlocked: bool,
        gpu_mode: str,
        gpu_target: str,
        hololink_mode: str,
        cuda_arch: str | None,
        rebuild_image: bool,
        rebuild_engines: bool,
        approve_unmarked_takeover: bool = False,
        approve_clock_file_takeover: bool = False,
        approve_target_root_takeover: bool = False,
    ) -> dict[str, Any]:
        """Build a live, read-only onboarding plan before any registry or target mutation."""
        if requested_source not in {"auto", "hsb", "v4l2", "synthetic"}:
            raise ValidationError(
                "requested source must be auto, hsb, v4l2, or synthetic"
            )
        target = validate_ssh_target(str(host.get("alias") or ""))
        blockers: list[str] = []
        controller = self.doctor_controller()
        if controller.get("ok") is not True:
            blockers.append("controller doctor failed")
        bound_fingerprint = str(host.get("target_fingerprint_sha256") or "") or None
        target_doctor = self.doctor_target(
            target, target_fingerprint_sha256=bound_fingerprint)
        if target_doctor.get("ok") is not True:
            failed = sorted(
                name for name, passed in (target_doctor.get("checks") or {}).items()
                if passed is not True
            )
            blockers.append(
                "target doctor failed" + (": " + ", ".join(failed) if failed else "")
            )
        observed_fingerprint = str(
            (target_doctor.get("facts") or {}).get("target_fingerprint_sha256") or ""
        )
        if not _SHA256_RE.fullmatch(observed_fingerprint):
            blockers.append("target doctor did not return a valid physical fingerprint")
        elif bound_fingerprint and observed_fingerprint != bound_fingerprint:
            blockers.append(
                "SSH target fingerprint does not match this registered device"
            )
        target_root = self.inspect_target_root(
            target, target_fingerprint_sha256=bound_fingerprint)
        target_root_state = target_root.get("state")
        if target_root_state in {
                "unsafe_symlink", "unsafe_not_directory", "unsafe_marker_symlink",
                "unsafe_marker_invalid",
                "probe_failed"}:
            blockers.append(f"target deployment root is unsafe: {target_root_state}")
        elif (target_root_state == "unmarked_nonempty"
              and not approve_target_root_takeover):
            blockers.append(
                "nonempty unmarked ~/determinism-lab requires "
                "--approve-target-root-takeover after owner review"
            )

        profile = None
        try:
            profile = self._resolve_onboarding_profile(
                host, dict(target_doctor.get("facts") or {}),
                gpu_mode=gpu_mode, gpu_target=gpu_target,
                hololink_mode=hololink_mode, cuda_arch=cuda_arch,
            )
        except (LabctlError, ValueError) as exc:
            blockers.append(str(exc))

        source_prerequisites = dict(target_doctor.get("source_prerequisites") or {})
        if requested_source in {"hsb", "v4l2"}:
            source_state = source_prerequisites.get(requested_source)
            if not isinstance(source_state, dict) or source_state.get("ready") is not True:
                source_state = source_state if isinstance(source_state, dict) else {}
                missing = source_state.get("missing_tools") or source_state.get("required_tool")
                detail = ": " + (
                    ", ".join(missing) if isinstance(missing, list) else str(missing)
                ) if missing else ": prerequisite state was not reported"
                blockers.append(
                    f"requested {requested_source} prerequisites are not ready{detail}"
                )

        if approve_sudo and allow_unlocked:
            blockers.append("choose only one clock policy: --approve-sudo or --allow-unlocked")
        if profile is not None and approve_sudo and not isinstance(
                profile.get("clock_profile"), dict):
            blockers.append(
                "this unreviewed platform has no clock profile; use --allow-unlocked "
                "instead of --approve-sudo"
            )

        required_approvals = ["--apply"]
        if not approve_sudo and not allow_unlocked:
            required_approvals.append(
                "--approve-sudo"
                if profile is not None and isinstance(profile.get("clock_profile"), dict)
                else "--allow-unlocked"
            )
        conditional_approvals = []
        if not allow_network:
            conditional_approvals.append(
                "--allow-network if the pinned image or engine inputs are not already cached"
            )
        if not approve_image_replace:
            conditional_approvals.append(
                "--approve-image-replace only if a conflicting image tag is found"
            )
        if not approve_unmarked_takeover:
            conditional_approvals.append(
                "--approve-unmarked-takeover only for owner-verified legacy workloads"
            )
        if not approve_clock_file_takeover:
            conditional_approvals.append(
                "--approve-clock-file-takeover only for owner-verified legacy clock files"
            )
        if (target_root_state == "unmarked_nonempty"
                and not approve_target_root_takeover):
            conditional_approvals.append(
                "--approve-target-root-takeover for this owner-reviewed existing directory"
            )

        source_steps = {
            "auto": ["probe HSB", "probe V4L2", "use synthetic only if neither is detected"],
            "hsb": ["probe HSB only", "stop if HSB is not detected"],
            "v4l2": ["probe V4L2 only", "stop if the exact camera mode is unavailable"],
            "synthetic": ["select synthetic", "do not probe physical inputs"],
        }[requested_source]
        observed_fingerprint = observed_fingerprint or None
        planned_mutations = [
            "deploy managed source generation",
            "build or verify image/applications/engines",
            "configure reviewed clocks or record unlocked operation",
            "run finite synthetic smoke",
        ]
        if not host.get("device_uuid"):
            planned_mutations.insert(0, "register target")
        return {
            "schema": "determinism-lab/onboard-plan/v2",
            "device_uuid": host.get("device_uuid"),
            "host_id": host.get("host_id"),
            "target": target,
            "requested_source": requested_source,
            "controller_doctor": controller,
            "target_doctor": target_doctor,
            "target_root": target_root,
            "observed_target_fingerprint_sha256": observed_fingerprint,
            "resolved_profile": profile,
            "source_plan": {
                "requested": requested_source,
                "steps": source_steps,
                "prerequisites": source_prerequisites.get(requested_source)
                if requested_source in {"hsb", "v4l2"} else None,
            },
            "steps": [
                "checksummed deploy", "container image", *source_steps,
                "build both applications", "build both DA3 engines",
                "clock qualification", "synthetic load smoke in both topologies",
            ],
            "planned_mutations": planned_mutations,
            "requested_rebuilds": {
                "image": bool(rebuild_image), "engines": bool(rebuild_engines),
            },
            "required_approvals": required_approvals,
            "conditional_approvals": conditional_approvals,
            "blockers": blockers,
            "ok": not blockers,
            "ready_to_apply": (
                not blockers and (approve_sudo or allow_unlocked)
            ),
            "applied": False,
        }

    def _build_inputs(self) -> dict[str, Any]:
        lock_path = self.repo / "catalog/dependency-lock.json"
        constraints_path = self.repo / "scripts/engine-python-constraints.txt"
        lock = load_json(lock_path, None)
        if not isinstance(lock, dict):
            raise ValidationError(f"dependency lock is missing or invalid: {lock_path}")
        try:
            source_revision = str(lock["container"]["source_revision"])
            exporter_revision = str(lock["repositories"]["depth_anything_v3_onnx"]["revision"])
            graph_surgeon_revision = str(lock["repositories"]["holoscan_sdk"]["revision"])
            model_revisions = {
                model: str(lock["models"][model]["revision"])
                for model in ("DA3-SMALL", "DA3-BASE")
            }
            model_repositories = {
                model: str(lock["models"][model]["repository"])
                for model in ("DA3-SMALL", "DA3-BASE")
            }
        except (KeyError, TypeError) as exc:
            raise ValidationError(f"dependency lock is missing an approved DA3 input: {exc}") from exc
        hololink_root = self.repo / "external/hololink"
        try:
            revision = subprocess.run(
                ["git", "-C", str(hololink_root), "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=10, check=False,
            )
            status = subprocess.run(
                [
                    "git", "-C", str(hololink_root), "status", "--porcelain",
                    "--untracked-files=normal", "--ignore-submodules=all",
                ],
                capture_output=True, text=True, timeout=30, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValidationError(f"cannot verify pinned Hololink source: {exc}") from exc
        actual_revision = revision.stdout.strip() if revision.returncode == 0 else ""
        if actual_revision != source_revision:
            raise ValidationError(
                f"Hololink checkout is {actual_revision or 'unreadable'}, but dependency lock pins "
                f"{source_revision}; run `git submodule update --init --recursive`"
            )
        if status.returncode != 0:
            raise ValidationError("cannot determine whether the Hololink checkout is clean")
        if status.stdout.strip():
            raise ValidationError(
                "Hololink checkout has modified or untracked files; commit and update the lock, "
                "or restore the pinned source before building a labeled image"
            )
        if not constraints_path.is_file():
            raise ValidationError(f"engine constraints file is missing: {constraints_path}")
        repo = self.repo.resolve()
        files, checksum_lines, _total, content_hash = deployment_content_identity(repo)
        hololink_lines = [
            line for path, line in zip(files, checksum_lines)
            if path.relative_to(repo).as_posix().startswith("external/hololink/")
        ]
        if not hololink_lines:
            raise ValidationError("the deployed Hololink source tree is empty")
        hololink_hash = hashlib.sha256(("\n".join(hololink_lines) + "\n").encode()).hexdigest()
        return {
            "lock": lock,
            "source_revision": source_revision,
            "exporter_revision": exporter_revision,
            "graph_surgeon_revision": graph_surgeon_revision,
            "model_revisions": model_revisions,
            "model_repositories": model_repositories,
            "dependency_lock_sha256": hashlib.sha256(lock_path.read_bytes()).hexdigest(),
            "constraints_sha256": hashlib.sha256(constraints_path.read_bytes()).hexdigest(),
            "content_manifest_sha256": content_hash,
            "hololink_tree_sha256": hololink_hash,
        }

    def _inspect_image(self, target: str,
                       target_fingerprint_sha256: str | None = None) -> dict[str, Any]:
        labels = {
            "schema": f"{_IMAGE_LABEL_PREFIX}.image-schema",
            "source_revision": f"{_IMAGE_LABEL_PREFIX}.source-revision",
            "gpu_mode": f"{_IMAGE_LABEL_PREFIX}.gpu-mode",
            "cuda_arch": f"{_IMAGE_LABEL_PREFIX}.cuda-arch",
            "hololink_tree_sha256": f"{_IMAGE_LABEL_PREFIX}.hololink-tree-sha256",
        }
        lines = [
            f"if docker image inspect {shlex.quote(IMAGE)} >/dev/null 2>&1; then",
            "echo labctl_image_status=present",
            f"docker image inspect --format 'labctl_image_id={{{{.Id}}}}' {shlex.quote(IMAGE)}",
        ]
        for key, label in labels.items():
            lines.append(
                "docker image inspect --format "
                + shlex.quote(f'labctl_image_{key}={{{{with .Config.Labels}}}}{{{{index . "{label}"}}}}{{{{end}}}}')
                + " " + shlex.quote(IMAGE)
            )
        lines.extend(["else", "echo labctl_image_status=missing", "fi"])
        result = self.ssh.run(
            target, _target_guard(target_fingerprint_sha256) + "\n".join(lines),
            check=False, timeout=30)
        fields = _parse_key_values(result.stdout)
        if fields.get("image_status") != "present":
            return {"present": False}
        return {
            "present": True,
            "image": IMAGE,
            "image_id": fields.get("image_id", ""),
            "schema": fields.get("image_schema", ""),
            "source_revision": fields.get("image_source_revision", ""),
            "gpu_mode": fields.get("image_gpu_mode", ""),
            "cuda_arch": fields.get("image_cuda_arch", ""),
            "hololink_tree_sha256": fields.get("image_hololink_tree_sha256", ""),
        }

    def inspect_runtime_integrity(
        self,
        target: str,
        readiness: dict[str, Any],
        *,
        target_fingerprint_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Verify the currently registered runtime artifacts without changing the target."""
        target = validate_ssh_target(target)
        try:
            command = runtime_integrity_command(readiness)
        except ValidationError as exc:
            return {
                "schema": "determinism-lab/runtime-integrity/v1",
                "target": target, "ok": False, "components": {},
                "issues": [{"component": "readiness", "status": "incomplete"}],
                "error": str(exc),
            }
        result = self.ssh.run(
            target, _target_guard(target_fingerprint_sha256) + command,
            timeout=120, check=False,
        )
        if result.returncode:
            detail = (result.stderr or result.stdout or "runtime integrity check failed").strip()
            raise RemoteError(
                f"runtime integrity check on {target} exited {result.returncode}: "
                + detail[-2000:]
            )
        parsed = parse_runtime_integrity(result.stdout)
        parsed["target"] = target
        return parsed

    def repair_preflight(self, host: dict[str, Any]) -> dict[str, Any]:
        """Create a read-only, dependency-aware repair plan for an onboarded device."""
        target = validate_ssh_target(str(host.get("alias") or ""))
        readiness = dict(host.get("readiness") or {})
        fingerprint = str(host.get("target_fingerprint_sha256") or "") or None
        controller = self.doctor_controller()
        target_doctor = self.doctor_target(
            target, target_fingerprint_sha256=fingerprint)
        blockers = []
        if controller.get("ok") is not True:
            blockers.append("controller doctor failed")
        if target_doctor.get("ok") is not True:
            blockers.append("target doctor failed")
        integrity = self.inspect_runtime_integrity(
            target, readiness, target_fingerprint_sha256=fingerprint)
        components = dict(integrity.get("components") or {})
        current_inputs = self._build_inputs()
        registered_content = str(
            (readiness.get("deployment_identity") or {}).get("content_manifest_sha256") or "")
        deployment_current = (
            components.get("deployment") == "ready"
            and registered_content == current_inputs["content_manifest_sha256"]
        )
        family = str(host.get("family") or "")
        try:
            defaults = self.repair_build_profile(family, readiness)
        except ValidationError as exc:
            defaults = None
            blockers.append(str(exc))
        image_inspection = self._inspect_image(
            target, target_fingerprint_sha256=fingerprint)
        image_errors = (
            self._image_provenance_errors(
                image_inspection, current_inputs,
                str(defaults["gpu_mode"]) if defaults else None,
                str(defaults["cuda_arch"]) if defaults else None,
            )
            if deployment_current else ["deployment differs from the current checkout"]
        )
        image_current = (
            deployment_current and components.get("image") == "ready" and not image_errors
        )
        apps_current = all(components.get(key) == "ready" for key in (
            "application_single", "application_distributed"))
        engines_current = all(components.get(key) == "ready" for key in (
            "engine_small", "engine_base"))
        apps_current = apps_current and image_current
        engines_current = engines_current and image_current
        actions = []
        if not deployment_current:
            actions.append("deploy current managed source generation")
        if not image_current or not deployment_current:
            actions.append("build the managed container image")
        if not apps_current or not image_current or not deployment_current:
            actions.append("build both reference application topologies")
        if not engines_current or not image_current or not deployment_current:
            actions.append("verify or rebuild both DA3 engines")
        actions.append("run loaded synthetic smoke in both topologies")
        image_replace_required = bool(image_inspection.get("present") and not image_current)
        return {
            "schema": "determinism-lab/repair-plan/v1",
            "target": target,
            "device_uuid": host.get("device_uuid"),
            "host_id": host.get("host_id"),
            "controller_doctor": controller,
            "target_doctor": target_doctor,
            "runtime_integrity": integrity,
            "current_content_manifest_sha256": current_inputs["content_manifest_sha256"],
            "image_inspection": image_inspection,
            "image_provenance_errors": image_errors,
            "decisions": {
                "deployment": "reuse" if deployment_current else "deploy",
                "image": "reuse" if image_current else "rebuild",
                "applications": "reuse" if apps_current else "rebuild",
                "engines": "reuse" if engines_current else "rebuild",
                "smoke": "run",
            },
            "actions": actions,
            "preserves": ["benchmark results", "exported bundles", "runtime logs"],
            "requires_network": not image_current or not engines_current,
            "required_approvals": ["--apply"] + (
                ["--allow-network"] if not image_current or not engines_current else []
            ) + (["--approve-image-replace"] if image_replace_required else []),
            "image_replace_required": image_replace_required,
            "blockers": blockers,
            "ok": not blockers,
            "applied": False,
        }

    @_leased_onboarding
    def repair(
        self,
        host: dict[str, Any],
        *,
        apply: bool,
        allow_network: bool,
        approve_image_replace: bool = False,
        approve_unmarked_takeover: bool = False,
        approve_target_root_takeover: bool = False,
    ) -> dict[str, Any]:
        """Restore an onboarded runtime from the first stale dependency, preserving results."""
        plan = self.repair_preflight(host)
        if not apply:
            return plan
        if plan["blockers"]:
            raise ValidationError("repair preflight failed: " + "; ".join(plan["blockers"]))
        if plan["requires_network"] and not allow_network:
            raise ApprovalRequired(
                "repair may download the managed image or engine inputs; repeat with --allow-network"
            )
        if plan.get("image_replace_required") and not approve_image_replace:
            raise ApprovalRequired(
                "repair must replace a stale managed image tag; repeat with "
                "--approve-image-replace (a backup tag is made)"
            )
        target = str(plan["target"])
        fingerprint = str(host.get("target_fingerprint_sha256") or "") or None
        family = str(host.get("family") or "")
        defaults = self.repair_build_profile(
            family, dict(host.get("readiness") or {}))
        gpu_mode = str(defaults["gpu_mode"])
        gpu_target = str(defaults["engine_target"])
        have_hololink = bool(defaults["hololink"])
        cuda_arch = str(defaults["cuda_arch"])
        decisions = dict(plan.get("decisions") or {})
        steps: dict[str, Any] = {}

        # Fail closed across the entire composite operation. If the controller or target dies
        # after the first mutation, physical evidence is already stale instead of continuing to
        # claim that it describes the repaired runtime.
        pending_token = uuid.uuid4().hex
        pending_reason = (
            "runtime repair started; successful completion was not yet recorded"
        )
        pending_snapshot: dict[str, Any] = {}

        def mark_repair_started(readiness_state):
            nonlocal pending_snapshot
            pending_snapshot = begin_lifecycle_physical_invalidation(
                readiness_state, pending_reason, pending_token)
            lifecycle = dict(readiness_state.get("lifecycle") or {})
            lifecycle.update({
                "pending_action": "repair",
                "pending_started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "pending_validation_restore": pending_snapshot,
            })
            readiness_state["lifecycle"] = lifecycle
            readiness_state["status"] = "repair_required"
            readiness_state["stale_reason"] = pending_reason
            return False

        self.registry.mutate_readiness(str(host["device_uuid"]), mark_repair_started)

        if decisions.get("deployment") == "deploy":
            steps["deploy"] = self.deploy(
                target, apply=True,
                approve_target_root_takeover=approve_target_root_takeover,
                target_fingerprint_sha256=fingerprint,
                _composite_operation=True)

        image_needed = decisions.get("image") == "rebuild"
        if image_needed:
            steps["image"] = self.build_image(
                target, apply=True, allow_network=allow_network,
                approve_replace=approve_image_replace, gpu_mode=gpu_mode,
                cuda_arch=cuda_arch, force=True,
                approve_unmarked_takeover=approve_unmarked_takeover,
                target_fingerprint_sha256=fingerprint,
                _composite_operation=True)
        else:
            steps["image"] = {"status": "already_verified", "applied": False,
                              "identity": dict((host.get("readiness") or {}).get(
                                  "image_identity") or {})}
        image_identity = dict(steps["image"].get("identity") or {})
        image_id = str(image_identity.get("image_id") or "")

        apps_needed = decisions.get("applications") == "rebuild"
        if apps_needed:
            steps["applications"] = self.build_apps(
                target, apply=True, have_hololink=have_hololink,
                cuda_arch=cuda_arch,
                approve_unmarked_takeover=approve_unmarked_takeover,
                target_fingerprint_sha256=fingerprint,
                _composite_operation=True)
        else:
            steps["applications"] = {
                "status": "already_verified", "applied": False,
                "identities": dict((host.get("readiness") or {}).get(
                    "application_identities") or {}),
            }

        engines_needed = decisions.get("engines") == "rebuild"
        steps["engines"] = self.build_engines(
            target, apply=True, allow_network=allow_network,
            gpu_target=gpu_target, force=engines_needed,
            approve_unmarked_takeover=approve_unmarked_takeover,
            target_fingerprint_sha256=fingerprint,
            _composite_operation=True)
        readiness = dict(host.get("readiness") or {})
        engine_identities = dict(steps["engines"].get("identities") or {})
        app_identities = dict(steps["applications"].get("identities") or {})
        deployment_identity = dict(readiness.get("deployment_identity") or {})
        if "deploy" in steps:
            deployment_identity = {
                key: steps["deploy"].get(key) for key in (
                    "manifest_sha256", "content_manifest_sha256", "git_revision", "git_dirty")
            }
        base_engine = engine_identities.get("DA3-BASE") or {}
        steps["smoke"] = self.smoke(
            target, host_id=int(host["host_id"]), device_uuid=str(host["device_uuid"]),
            apply=True, load=True, image_id=image_id,
            deployment_manifest_sha256=str(
                deployment_identity.get("content_manifest_sha256") or ""),
            engine_path=str(base_engine.get("path") or ""),
            engine_sha256=str(base_engine.get("engine_sha256") or ""),
            binary_identities=app_identities,
            clock_attestation=dict(readiness.get("clock_lock_attestation") or {}),
            approve_unmarked_takeover=approve_unmarked_takeover,
            target_fingerprint_sha256=fingerprint,
            _composite_operation=True)
        return {
            **plan, "status": "repaired", "steps": steps, "applied": True,
            "pending_validation_restore": pending_snapshot,
            "build_profile": {
                "gpu_mode": gpu_mode, "engine_target": gpu_target,
                "hololink": have_hololink, "cuda_arch": cuda_arch,
            },
        }

    @staticmethod
    def _image_provenance_errors(
        identity: dict[str, Any], expected: dict[str, Any], gpu_mode: str | None = None,
        cuda_arch: str | None = None,
    ) -> list[str]:
        if not identity.get("present"):
            return ["image is missing"]
        wanted = {
            "schema": "v1",
            "source_revision": expected["source_revision"],
            "hololink_tree_sha256": expected["hololink_tree_sha256"],
        }
        if gpu_mode is not None:
            wanted["gpu_mode"] = gpu_mode
        if cuda_arch is not None:
            wanted["cuda_arch"] = cuda_arch
        errors = [
            f"{key} is {identity.get(key)!r}, expected {value!r}"
            for key, value in wanted.items() if identity.get(key) != value
        ]
        if not _IMAGE_ID_RE.fullmatch(str(identity.get("image_id", ""))):
            errors.append("image_id is not an immutable sha256 identity")
        if identity.get("gpu_mode") not in {"igpu", "dgpu"}:
            errors.append("gpu_mode label is missing or invalid")
        if not re.fullmatch(r"[0-9]{2,3}", str(identity.get("cuda_arch", ""))):
            errors.append("cuda_arch label is missing or invalid")
        return errors

    @_leased_target_operation
    def build_image(
        self,
        target: str,
        *,
        apply: bool,
        allow_network: bool,
        approve_replace: bool,
        gpu_mode: str,
        cuda_arch: str,
        force: bool = False,
        approve_unmarked_takeover: bool = False,
        target_fingerprint_sha256: str | None = None,
    ) -> dict[str, Any]:
        target = validate_ssh_target(target)
        if gpu_mode not in {"igpu", "dgpu"}:
            raise ValidationError("gpu mode must be igpu or dgpu")
        if not re.fullmatch(r"[0-9]{2,3}", cuda_arch):
            raise ValidationError("image CUDA architecture must be digits such as 110, 120, or 121")
        expected = self._build_inputs()
        if not apply:
            identity = self._inspect_image(
                target, target_fingerprint_sha256=target_fingerprint_sha256)
            exists = bool(identity.get("present"))
            provenance_errors = self._image_provenance_errors(
                identity, expected, gpu_mode, cuda_arch
            )
            return {
                "target": target, "image": IMAGE, "gpu_mode": gpu_mode,
                "cuda_arch": cuda_arch,
                "status": (
                    "provenance_invalid" if exists and provenance_errors
                    else "already_verified" if exists
                    else "dry_run"
                ),
                "provenance_errors": provenance_errors if exists else [],
                "would_replace": exists, "remediation": (
                    "repeat with --force --approve-image-replace --allow-network --apply"
                    if exists and provenance_errors else None
                ), "applied": False,
            }

        # All authoritative image state checks for an applied operation happen under the target
        # lock.  A controller-side check here creates a TOCTOU window when two independent
        # controllers operate on the same target.  Dry-run inspection above is intentionally only
        # advisory.
        generation = (
            dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            + "-" + uuid.uuid4().hex[:12]
        )
        backup_candidate = f"hololink-demo:2.7.0-backup-{generation}"
        base = f"hololink-demo:2.7.0-labctl-base-{generation}"
        candidate = f"hololink-demo:2.7.0-labctl-candidate-{generation}"
        label_lines = [
            f'LABEL {_IMAGE_LABEL_PREFIX}.image-schema="v1"',
            f'LABEL {_IMAGE_LABEL_PREFIX}.source-revision="{expected["source_revision"]}"',
            f'LABEL {_IMAGE_LABEL_PREFIX}.gpu-mode="{gpu_mode}"',
            f'LABEL {_IMAGE_LABEL_PREFIX}.cuda-arch="{cuda_arch}"',
            f'LABEL {_IMAGE_LABEL_PREFIX}.hololink-tree-sha256="{expected["hololink_tree_sha256"]}"',
        ]
        dockerfile = "\n".join([f"FROM {base}", *label_lines, ""])

        def label_template(label: str) -> str:
            return f'{{{{with .Config.Labels}}}}{{{{index . "{label}"}}}}{{{{end}}}}'

        image = shlex.quote(IMAGE)
        inspect_lines = [
            "inspect_current() {",
            f"  if docker image inspect {image} >/dev/null 2>&1; then",
            "    image_present=1",
            f"    current_id=$(docker image inspect --format '{{{{.Id}}}}' {image})",
        ]
        for variable, label in (
            ("current_schema", f"{_IMAGE_LABEL_PREFIX}.image-schema"),
            ("current_source_revision", f"{_IMAGE_LABEL_PREFIX}.source-revision"),
            ("current_gpu_mode", f"{_IMAGE_LABEL_PREFIX}.gpu-mode"),
            ("current_cuda_arch", f"{_IMAGE_LABEL_PREFIX}.cuda-arch"),
            ("current_hololink_tree_sha256", f"{_IMAGE_LABEL_PREFIX}.hololink-tree-sha256"),
        ):
            inspect_lines.append(
                f"    {variable}=$(docker image inspect --format "
                f"{shlex.quote(label_template(label))} {image})"
            )
        inspect_lines.extend([
            "  else",
            "    image_present=0",
            "    current_id=",
            "    current_schema=",
            "    current_source_revision=",
            "    current_gpu_mode=",
            "    current_cuda_arch=",
            "    current_hololink_tree_sha256=",
            "  fi",
            "}",
        ])
        inner_lines = [
            "set -eu",
            f"IMAGE={image}",
            f"BACKUP_CANDIDATE={shlex.quote(backup_candidate)}",
            f"BASE={shlex.quote(base)}",
            f"CANDIDATE={shlex.quote(candidate)}",
            f"ALLOW_NETWORK={'1' if allow_network else '0'}",
            f"APPROVE_REPLACE={'1' if approve_replace else '0'}",
            f"FORCE={'1' if force else '0'}",
            *inspect_lines,
            "identity_matches() {",
            "  [ \"$image_present\" -eq 1 ] &&",
            "  [ \"$current_schema\" = v1 ] &&",
            f"  [ \"$current_source_revision\" = {shlex.quote(expected['source_revision'])} ] &&",
            f"  [ \"$current_gpu_mode\" = {shlex.quote(gpu_mode)} ] &&",
            f"  [ \"$current_cuda_arch\" = {shlex.quote(cuda_arch)} ] &&",
            "  [ \"$current_hololink_tree_sha256\" = "
            f"{shlex.quote(expected['hololink_tree_sha256'])} ] &&",
            "  [[ \"$current_id\" =~ ^sha256:[0-9a-f]{64}$ ]]",
            "}",
            "emit_identity() {",
            "  printf 'labctl_image_id=%s\\n' \"$current_id\"",
            "  printf 'labctl_image_schema=%s\\n' \"$current_schema\"",
            "  printf 'labctl_image_source_revision=%s\\n' \"$current_source_revision\"",
            "  printf 'labctl_image_gpu_mode=%s\\n' \"$current_gpu_mode\"",
            "  printf 'labctl_image_cuda_arch=%s\\n' \"$current_cuda_arch\"",
            "  printf 'labctl_image_hololink_tree_sha256=%s\\n' "
            "\"$current_hololink_tree_sha256\"",
            "}",
            "inspect_current",
            "if identity_matches && [ \"$FORCE\" -eq 0 ]; then",
            "  printf 'labctl_image_status=already_verified\\n'",
            "  emit_identity",
            "  exit 0",
            "fi",
            "if [ \"$image_present\" -eq 1 ] && [ \"$FORCE\" -ne 1 ]; then",
            "  printf 'labctl_image_error=provenance_invalid\\n' >&2",
            "  exit 81",
            "fi",
            "if [ \"$ALLOW_NETWORK\" -ne 1 ]; then",
            "  printf 'labctl_image_error=network_approval_required\\n' >&2",
            "  exit 82",
            "fi",
            "if [ \"$image_present\" -eq 1 ] && [ \"$APPROVE_REPLACE\" -ne 1 ]; then",
            "  printf 'labctl_image_error=replace_approval_required\\n' >&2",
            "  exit 83",
            "fi",
            f"grep -Fx {shlex.quote('CONTENT_MANIFEST_SHA256=' + expected['content_manifest_sha256'])} "
            '"$HOME/determinism-lab/.labctl-source-provenance" >/dev/null',
            _target_content_guard(expected["content_manifest_sha256"]),
            "actual_backup=",
            "if [ \"$image_present\" -eq 1 ]; then",
            "  docker tag \"$IMAGE\" \"$BACKUP_CANDIDATE\"",
            "  actual_backup=$BACKUP_CANDIDATE",
            "fi",
            "restore_image() {",
            "  rc=$?",
            "  trap - EXIT",
            "  docker image rm \"$BASE\" \"$CANDIDATE\" >/dev/null 2>&1 || true",
            "  if [ \"$rc\" -ne 0 ]; then",
            "    if [ -n \"$actual_backup\" ]; then",
            "      docker tag \"$actual_backup\" \"$IMAGE\" >/dev/null || {",
            "        printf 'image rollback failed; backup remains at %s\\n' "
            "\"$actual_backup\" >&2",
            "        exit 90",
            "      }",
            "    else",
            "      docker image rm \"$IMAGE\" >/dev/null 2>&1 || true",
            "    fi",
            "  fi",
            "  exit \"$rc\"",
            "}",
            "trap restore_image EXIT",
            f"APPROVE_UNMARKED_TAKEOVER={'1' if approve_unmarked_takeover else '0'} "
            'bash "$HOME/determinism-lab/scripts/run_app.sh" stop',
            'cd "$HOME/determinism-lab/external/hololink"',
            (("CUDA_VISIBLE_DEVICES=0 " if cuda_arch in {"120", "121"}
              else "env -u CUDA_VISIBLE_DEVICES ")
             + f"bash docker/build.sh --{gpu_mode}"),
            'docker tag "$IMAGE" "$BASE"',
            f"printf %s {shlex.quote(dockerfile)} | docker build --network=none "
            '-t "$CANDIDATE" -',
            f"grep -Fx {shlex.quote('CONTENT_MANIFEST_SHA256=' + expected['content_manifest_sha256'])} "
            '"$HOME/determinism-lab/.labctl-source-provenance" >/dev/null',
            _target_content_guard(expected["content_manifest_sha256"]),
            'docker tag "$CANDIDATE" "$IMAGE"',
            "inspect_current",
            "if ! identity_matches; then",
            "  printf 'labctl_image_error=post_build_provenance_invalid\\n' >&2",
            "  exit 84",
            "fi",
            'docker image rm "$BASE" "$CANDIDATE" >/dev/null 2>&1 || true',
            "trap - EXIT",
            "printf 'labctl_image_status=built\\n'",
            "printf 'labctl_image_backup=%s\\n' \"$actual_backup\"",
            "emit_identity",
        ]
        inner = "\n".join(inner_lines)
        command = (
            _target_guard(target_fingerprint_sha256)
            + "exec bash \"$HOME/determinism-lab/scripts/with_target_lock.sh\" "
            + "bash -c " + shlex.quote(inner)
        )
        result = self.ssh.run(target, command, timeout=7200, check=False)
        fields = _parse_key_values(result.stdout + "\n" + result.stderr)
        error = fields.get("image_error", "")
        if result.returncode:
            if result.returncode == 81 and error == "provenance_invalid":
                raise ValidationError(
                    "existing image tag is not the requested verified build; repeat with "
                    "--force --approve-image-replace --allow-network"
                )
            if result.returncode == 82 and error == "network_approval_required":
                raise ApprovalRequired(
                    "image builds may download dependencies; repeat with --allow-network"
                )
            if result.returncode == 83 and error == "replace_approval_required":
                raise ApprovalRequired(
                    "the image tag already exists; repeat with --approve-image-replace "
                    "(a backup tag is made)"
                )
            detail = (result.stderr or result.stdout).strip()[-2000:]
            raise RemoteError(
                f"remote image build on {target} exited {result.returncode}"
                + (f": {detail}" if detail else "")
            )
        status = fields.get("image_status", "")
        if status not in {"already_verified", "built"}:
            raise RemoteError("remote image operation did not return a completion status")
        built_identity = {
            "present": True,
            "image": IMAGE,
            "image_id": fields.get("image_id", ""),
            "schema": fields.get("image_schema", ""),
            "source_revision": fields.get("image_source_revision", ""),
            "gpu_mode": fields.get("image_gpu_mode", ""),
            "cuda_arch": fields.get("image_cuda_arch", ""),
            "hololink_tree_sha256": fields.get("image_hololink_tree_sha256", ""),
        }
        built_errors = self._image_provenance_errors(
            built_identity, expected, gpu_mode, cuda_arch
        )
        if built_errors:
            raise RemoteError(
                "lock-scoped image identity failed provenance verification: "
                + "; ".join(built_errors)
            )
        if status == "already_verified":
            return {
                "target": target,
                "image": IMAGE,
                "status": status,
                "applied": False,
                "identity": built_identity,
                "output_tail": result.stdout.strip().splitlines()[-20:],
            }
        return {
            "target": target,
            "image": IMAGE,
            "gpu_mode": gpu_mode,
            "cuda_arch": cuda_arch,
            "backup": fields.get("image_backup") or None,
            "status": status,
            "applied": True,
            "identity": built_identity,
            "output_tail": result.stdout.strip().splitlines()[-20:],
        }

    @_leased_target_operation
    def build_apps(
        self,
        target: str,
        *,
        apply: bool,
        have_hololink: bool,
        cuda_arch: str,
        jobs: int = 6,
        approve_unmarked_takeover: bool = False,
        target_fingerprint_sha256: str | None = None,
    ) -> dict[str, Any]:
        target = validate_ssh_target(target)
        if not 1 <= jobs <= 64:
            raise ValidationError("jobs must be between 1 and 64")
        if not re.fullmatch(r"[0-9]{2,3}", cuda_arch):
            raise ValidationError("CUDA architecture must be digits such as 110, 120, or 121")
        if not apply:
            return {"target": target, "status": "dry_run", "jobs": jobs,
                    "have_hololink": have_hololink, "cuda_arch": cuda_arch,
                    "actions": ["stop application", "configure CMake", "build both topologies"],
                    "applied": False}
        inputs = self._build_inputs()
        image_identity = self._inspect_image(
            target, target_fingerprint_sha256=target_fingerprint_sha256)
        image_errors = self._image_provenance_errors(
            image_identity, inputs, cuda_arch=cuda_arch
        )
        if image_errors:
            raise ValidationError(
                "application build requires a verified labctl image: "
                + "; ".join(image_errors) + "; run `labctl build-image` first"
            )
        image_id = str(image_identity["image_id"])
        inner = (
            f"DETERMINISM_BUILD_IMAGE_ID={shlex.quote(image_id)} "
            f"EXPECTED_CONTENT_MANIFEST_SHA256={shlex.quote(inputs['content_manifest_sha256'])} "
            f"HAVE_HOLOLINK={'1' if have_hololink else '0'} "
            f"CUDA_ARCH={shlex.quote(cuda_arch)} JOBS={jobs} "
            f"APPROVE_UNMARKED_TAKEOVER={'1' if approve_unmarked_takeover else '0'} "
            'bash "$HOME/determinism-lab/scripts/build_apps_transactional.sh"'
        )
        command = (
            _target_guard(target_fingerprint_sha256)
            + "set -eu; exec bash \"$HOME/determinism-lab/scripts/with_target_lock.sh\" "
            + "bash -c " + shlex.quote(inner)
        )
        result = self.ssh.run(target, command, timeout=3600)
        fields = _parse_key_values(result.stdout)
        identities = {
            "single_process": fields.get("app_single_sha256", ""),
            "distributed": fields.get("app_distributed_sha256", ""),
        }
        if not all(_SHA256_RE.fullmatch(value) for value in identities.values()):
            raise RemoteError("application build completed but executable SHA-256 verification failed")
        return {
            "target": target, "status": "built", "applied": True,
            "have_hololink": have_hololink, "cuda_arch": cuda_arch,
            "image_id": image_id, "identities": identities,
            "backup": fields.get("app_backup") or None,
            "output_tail": result.stdout.strip().splitlines()[-30:],
        }

    @_leased_target_operation
    def build_engines(
        self,
        target: str,
        *,
        apply: bool,
        allow_network: bool,
        gpu_target: str,
        force: bool = False,
        approve_unmarked_takeover: bool = False,
        target_fingerprint_sha256: str | None = None,
    ) -> dict[str, Any]:
        target = validate_ssh_target(target)
        validate_slug(gpu_target, label="GPU target")
        inputs = self._build_inputs()
        image_identity = self._inspect_image(
            target, target_fingerprint_sha256=target_fingerprint_sha256)
        image_errors = self._image_provenance_errors(image_identity, inputs)
        if image_errors:
            raise ValidationError(
                "engine build requires a verified labctl image: " + "; ".join(image_errors)
                + "; run `labctl build-image` first"
            )
        image_id = str(image_identity["image_id"])
        keys = {"DA3-SMALL": "small", "DA3-BASE": "base"}
        command_parts = [
            "set +e",
            "engine_state() {",
            "  engine_state_path=$1",
            "  { for engine_state_artifact in \"$engine_state_path\" \"$engine_state_path.build.json\"; do",
            "      if [ -L \"$engine_state_artifact\" ]; then printf 'L\\n';",
            "      elif [ -f \"$engine_state_artifact\" ]; then",
            "        printf 'F:%s\\n' \"$(sha256sum \"$engine_state_artifact\" | awk '{print $1}')\";",
            "      elif [ -e \"$engine_state_artifact\" ]; then printf 'O\\n';",
            "      else printf 'A\\n'; fi;",
            "    done; } | sha256sum | awk '{print $1}'",
            "}",
        ]
        for model, key in keys.items():
            path = f'$HOME/determinism-lab/models/da3_{model}_{gpu_target}.engine'
            command_parts.extend([
                f'printf "labctl_engine_{key}_state_sha256="; engine_state "{path}"',
                f'if [ -f "{path}" ] && [ ! -L "{path}" ] && [ -s "{path}" ] '
                f'&& [ -f "{path}.build.json" ] && [ ! -L "{path}.build.json" ] '
                f'&& [ -s "{path}.build.json" ]; then',
                f"echo labctl_engine_{key}_status=present",
                f'sha256sum "{path}" | sed "s/^/labctl_engine_{key}_sha256=/" | sed "s/  .*//"',
                f'printf "labctl_engine_{key}_metadata_b64="; '
                f'head -c 65536 "{path}.build.json" | base64 | tr -d "\\n"; echo',
                "else",
                f"echo labctl_engine_{key}_status=missing",
                "fi",
            ])
        inspected = self.ssh.run(
            target, _target_guard(target_fingerprint_sha256) + "\n".join(command_parts),
            check=False, timeout=60)
        fields = _parse_key_values(inspected.stdout)
        if inspected.returncode:
            raise RemoteError(
                f"engine inspection on {target} exited {inspected.returncode}"
            )
        state_hashes = {
            model: fields.get(f"engine_{key}_state_sha256", "")
            for model, key in keys.items()
        }
        if not all(_SHA256_RE.fullmatch(value) for value in state_hashes.values()):
            raise RemoteError("engine inspection did not return complete filesystem state")
        def decode_engine_fields(candidate: dict[str, str]) -> tuple[
                dict[str, dict[str, Any]], list[str], list[str]]:
            decoded: dict[str, dict[str, Any]] = {}
            decode_errors: list[str] = []
            absent: list[str] = []
            for model, key in keys.items():
                if candidate.get(f"engine_{key}_status") != "present":
                    absent.append(model)
                    continue
                try:
                    metadata = json.loads(base64.b64decode(
                        candidate.get(f"engine_{key}_metadata_b64", ""), validate=True
                    ))
                except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                    decode_errors.append(f"{model} metadata is unreadable: {exc}")
                    continue
                actual_sha = candidate.get(f"engine_{key}_sha256", "")
                expected_values = {
                    "schema": "determinism-lab/engine-build/v1",
                    "engine": f"da3_{model}_{gpu_target}.engine",
                    "engine_sha256": actual_sha,
                    "gpu_target": gpu_target,
                    "model": model,
                    "source_revision": inputs["exporter_revision"],
                    "exporter_revision": inputs["exporter_revision"],
                    "graph_surgeon_revision": inputs["graph_surgeon_revision"],
                    "model_repository": inputs["model_repositories"][model],
                    "model_revision": inputs["model_revisions"][model],
                    "dependency_lock_sha256": inputs["dependency_lock_sha256"],
                    "constraints_sha256": inputs["constraints_sha256"],
                    "image_id": image_id,
                    "onnx_version": "1.19.1",
                    "onnxruntime_version": "1.24.4",
                    "onnx_ir_version": 12,
                    "onnx_opset_imports": [{"domain": "", "version": 17}],
                    "cuda_visible_devices": "0",
                }
                model_errors = [
                    f"{field}={metadata.get(field)!r}, expected {value!r}"
                    for field, value in expected_values.items() if metadata.get(field) != value
                ]
                if not _SHA256_RE.fullmatch(str(actual_sha)):
                    model_errors.append("actual engine SHA-256 is invalid")
                profile = metadata.get("profile")
                approved_profile = {"minimum": 294, "optimum": 714, "maximum": 1400}
                if profile != approved_profile:
                    model_errors.append(
                        f"profile={profile!r}, expected field-approved {approved_profile!r}"
                    )
                if model_errors:
                    decode_errors.append(model + ": " + "; ".join(model_errors))
                else:
                    decoded[model] = {
                        "path": f"/work/models/da3_{model}_{gpu_target}.engine",
                        "engine_sha256": actual_sha,
                        "build": metadata,
                    }
            return decoded, decode_errors, absent

        identities, errors, missing = decode_engine_fields(fields)

        all_verified = len(identities) == 2 and not errors and not missing
        if all_verified and not force and not apply:
            return {
                "target": target, "gpu_target": gpu_target,
                "status": "already_verified", "identities": identities,
                "image_id": image_id, "applied": False,
            }
        if errors and not force:
            detail = "; ".join(errors)
            if apply:
                raise ValidationError(
                    "existing engine provenance is invalid: " + detail
                    + "; repeat with --force --allow-network to rebuild recoverably"
                )
            return {
                "target": target, "gpu_target": gpu_target,
                "status": "provenance_invalid", "errors": errors,
                "remediation": "repeat with --force --allow-network --apply",
                "applied": False,
            }
        if not apply:
            return {"target": target, "gpu_target": gpu_target, "status": "dry_run",
                    "models": list(keys) if force else missing, "verified": identities,
                    "applied": False}
        verify_only = all_verified and not force
        if not verify_only and not allow_network:
            raise ApprovalRequired("engine builds download model/exporter inputs; repeat with --allow-network")
        models_to_build = [] if verify_only else (list(keys) if force else missing)
        models_csv = ",".join(models_to_build)
        inner = (
            f"DETERMINISM_BUILD_IMAGE_ID={shlex.quote(image_id)} "
            f"EXPECTED_CONTENT_MANIFEST_SHA256={shlex.quote(inputs['content_manifest_sha256'])} "
            f"EXPECTED_SMALL_STATE_SHA256={shlex.quote(state_hashes['DA3-SMALL'])} "
            f"EXPECTED_BASE_STATE_SHA256={shlex.quote(state_hashes['DA3-BASE'])} "
            f"VERIFY_ONLY={'1' if verify_only else '0'} "
            f"GPU_TARGET={shlex.quote(gpu_target)} MODELS={shlex.quote(models_csv)} "
            f"APPROVE_UNMARKED_TAKEOVER={'1' if approve_unmarked_takeover else '0'} "
            'bash "$HOME/determinism-lab/scripts/build_engines_transactional.sh"'
        )
        command = (
            _target_guard(target_fingerprint_sha256)
            + "set -eu; exec bash \"$HOME/determinism-lab/scripts/with_target_lock.sh\" "
            + "bash -c " + shlex.quote(inner)
        )
        result = self.ssh.run(target, command, timeout=10800)
        build_fields = _parse_key_values(result.stdout)
        if verify_only:
            if build_fields.get("engine_state_verified") != "yes":
                raise RemoteError("lock-scoped engine verification returned no completion marker")
            return {
                "target": target, "gpu_target": gpu_target,
                "status": "already_verified", "identities": identities,
                "image_id": image_id, "applied": False,
                "output_tail": result.stdout.strip().splitlines()[-20:],
            }

        # The helper emits both final engine/metadata pairs before releasing the target lock. It
        # already ran the same complete semantic verifier inside the immutable image; decode the
        # emitted generation here instead of racing a second post-lock target inspection.
        final_fields = dict(fields)
        final_fields.update(build_fields)
        final_identities, final_errors, final_missing = decode_engine_fields(final_fields)
        if final_errors or final_missing or len(final_identities) != 2:
            raise RemoteError(
                "engine build completed but immutable provenance verification failed: "
                + "; ".join(final_errors or [
                    "missing final identities: " + ", ".join(final_missing)
                ])
            )
        return {
            "target": target, "gpu_target": gpu_target, "status": "built", "applied": True,
            "models_built": models_to_build,
            "backup": build_fields.get("engine_backup") or None,
            "identities": final_identities, "image_id": image_id,
            "output_tail": result.stdout.strip().splitlines()[-40:],
        }

    @_leased_target_operation
    def configure_clocks(
        self, target: str, *, apply: bool, approve_sudo: bool,
        approve_clock_file_takeover: bool = False,
        expected_profile: dict[str, Any] | None = None,
        expected_content_manifest_sha256: str | None = None,
        target_fingerprint_sha256: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(expected_profile, dict):
            raise ValidationError(
                "clock qualification requires a reviewed catalog clock profile; "
                "use --allow-unlocked for an unreviewed platform"
            )
        if not apply:
            return {"target": target, "status": "dry_run", "requires": "--approve-sudo",
                    "expected_profile": dict(expected_profile),
                    "applied": False}
        if not approve_sudo:
            raise ApprovalRequired("clock setup writes a systemd unit; repeat with --approve-sudo")
        if not _SHA256_RE.fullmatch(str(expected_content_manifest_sha256 or "")):
            raise ValidationError("clock setup requires the deployed content manifest identity")
        inner = (
            "set -eu; "
            + _target_content_guard(str(expected_content_manifest_sha256))
            + f"APPROVE_UNMARKED_TAKEOVER={'1' if approve_clock_file_takeover else '0'} "
            + "bash \"$HOME/determinism-lab/scripts/install_clock_lock_service.sh\"; "
            "systemctl is-active --quiet determinism-clocks.service; "
            "test \"$(systemctl show determinism-clocks.service -p ExecMainStatus --value)\" = 0; "
            "test -s /run/determinism-lab/clock-lock-v1.tsv; "
            "echo labctl_clock_lock_verified=yes; "
            "sed 's/^/labctl_clock_evidence=/' /run/determinism-lab/clock-lock-v1.tsv"
        )
        command = (
            _target_guard(target_fingerprint_sha256)
            + "exec bash \"$HOME/determinism-lab/scripts/with_target_lock.sh\" "
            + "bash -c " + shlex.quote(inner)
        )
        result = self.ssh.run(validate_ssh_target(target), command, timeout=180)
        fields = _parse_key_values(result.stdout)
        verified = fields.get("clock_lock_verified") == "yes"
        if not verified:
            raise RemoteError("clock service returned without verified lock evidence")
        evidence = [line.split("=", 1)[1] for line in result.stdout.splitlines()
                    if line.startswith("labctl_clock_evidence=")]
        if not evidence:
            raise RemoteError("clock service produced no GPU-bound evidence")
        matches: list[dict[str, Any]] = []
        for row in evidence:
            fields = row.split("\t")
            if len(fields) != 10 or fields[0] != "v1":
                continue
            (_version, boot_id, backend, index, gpu_uuid, name_b64, profile,
             target_sm, target_mem, applied_unix) = fields
            try:
                decoded_name = base64.b64decode(name_b64, validate=True).decode("utf-8")
                parsed = {
                    "boot_id": boot_id, "backend": backend, "nvsmi_index": int(index),
                    "gpu_uuid": gpu_uuid, "gpu_name": decoded_name, "profile": profile,
                    "target_sm_mhz": int(target_sm),
                    "target_mem_mhz": None if target_mem == "-" else int(target_mem),
                    "applied_unix_s": int(applied_unix),
                }
            except (ValueError, UnicodeDecodeError, base64.binascii.Error):
                continue
            if (not re.fullmatch(r"[0-9A-Fa-f-]{16,64}", parsed["boot_id"])
                    or not _GPU_UUID_RE.fullmatch(parsed["gpu_uuid"])
                    or not parsed["gpu_name"] or len(parsed["gpu_name"]) > 256):
                continue
            if all(parsed[key] == expected_profile[key] for key in (
                "backend", "profile", "nvsmi_index", "target_sm_mhz", "target_mem_mhz"
            )):
                matches.append(parsed)
        if len(matches) != 1:
            raise RemoteError(
                "clock service evidence did not bind exactly one row to the selected "
                f"measurement GPU profile {expected_profile!r}"
            )
        return {"target": target, "clock_service": "active", "verified": True,
                "evidence": evidence, "selected_attestation": matches[0], "applied": True}

    def _resolve_measurement_gpu_pin(
        self,
        target: str,
        *,
        nvsmi_index: int,
        expected_uuid: str = "",
        target_fingerprint_sha256: str | None = None,
    ) -> str:
        """Return the GPU UUID the launcher must pin here, or "" when it must not pin at all.

        Which device a run measures is controller policy, and on a multi-GPU host the launcher
        cannot recover it: two discrete GPUs leave the distributed roles with no unique candidate,
        so it refuses to guess and waits for a UUID this side has validated. The policy is already
        reviewed -- `nvsmi_index` is the platform's measurement device -- but it is an nvidia-smi
        ordinal, and nvidia-smi and CUDA number the same GPUs differently, so the ordinal is
        resolved against the live inventory rather than handed over as an index.

        A single-GPU host must receive no UUID: its GPU may be integrated, and an integrated part
        is reached through CDI, whose runtime rejects a UUID device id outright. That is why the
        launcher takes `--gpus all` there, and why "" is a resolution rather than a failure.
        """
        target = validate_ssh_target(target)
        if (isinstance(nvsmi_index, bool) or not isinstance(nvsmi_index, int)
                or not 0 <= nvsmi_index <= 15):
            raise ValidationError(
                "measurement GPU index must be an integer from 0 through 15")
        if expected_uuid and not _GPU_UUID_RE.fullmatch(str(expected_uuid)):
            raise ValidationError("expected measurement GPU UUID is malformed")
        result = self.ssh.run(
            target,
            _target_guard(target_fingerprint_sha256)
            + "nvidia-smi --query-gpu=index,uuid,name --format=csv,noheader "
            "| sed 's/^/labctl_gpu_row=/'",
            timeout=30,
        )
        inventory = []
        for line in result.stdout.splitlines():
            key, _, value = line.partition("=")
            if key.strip() != "labctl_gpu_row":
                continue
            index, _, rest = value.partition(",")
            gpu_uuid, _, gpu_name = rest.partition(",")
            index, gpu_uuid, gpu_name = index.strip(), gpu_uuid.strip(), gpu_name.strip()[:64]
            if index.isdigit() and _GPU_UUID_RE.fullmatch(gpu_uuid) and gpu_name:
                inventory.append((int(index), gpu_uuid, gpu_name))
        if not inventory:
            raise RemoteError(
                "could not read a live GPU inventory from the target; run "
                "'nvidia-smi --query-gpu=index,uuid,name --format=csv,noheader' there"
            )
        if len(inventory) == 1:
            return ""
        visible = "; ".join(f"{index}: {name} ({gpu_uuid})"
                            for index, gpu_uuid, name in sorted(inventory))
        selected = next((row for row in inventory if row[0] == nvsmi_index), None)
        if selected is None:
            raise RemoteError(
                f"measurement GPU index {nvsmi_index} is not present in the target's live "
                f"inventory [{visible}]"
            )
        _index, gpu_uuid, gpu_name = selected
        if _INTEGRATED_GPU_RE.search(gpu_name):
            raise RemoteError(
                f"measurement GPU index {nvsmi_index} names the integrated {gpu_name}, which "
                "the container runtime cannot select by UUID; review this platform's profile"
            )
        # Clocks are qualified on one specific device. Pinning a different one would measure a GPU
        # whose clock state was never attested, so a disagreement is a stop rather than a warning.
        if expected_uuid and gpu_uuid != expected_uuid:
            raise RemoteError(
                f"measurement GPU index {nvsmi_index} resolves to {gpu_uuid}, but the clock "
                f"attestation was recorded on {expected_uuid}"
            )
        return gpu_uuid

    @_leased_target_operation
    def smoke(
        self,
        target: str,
        *,
        host_id: int,
        device_uuid: str,
        apply: bool,
        nvsmi_index: int = 0,
        frames: int = 180,
        load: bool = False,
        image_id: str | None = None,
        deployment_manifest_sha256: str | None = None,
        engine_path: str | None = None,
        engine_sha256: str | None = None,
        binary_identities: dict[str, str] | None = None,
        clock_attestation: dict[str, Any] | None = None,
        greenctx_total_sms: int | None = None,
        greenctx_critical_sms: int | None = None,
        approve_unmarked_takeover: bool = False,
        target_fingerprint_sha256: str | None = None,
    ) -> dict[str, Any]:
        target = validate_ssh_target(target)
        if isinstance(host_id, bool) or not isinstance(host_id, int) or not 1 <= host_id <= 255:
            raise ValidationError("smoke host ID must be an integer from 1 through 255")
        try:
            canonical_uuid = str(uuid.UUID(device_uuid))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError("smoke requires a canonical device UUID") from exc
        if canonical_uuid != device_uuid.lower():
            raise ValidationError("smoke device UUID must be canonical")
        if target_fingerprint_sha256 is not None and not _SHA256_RE.fullmatch(
                str(target_fingerprint_sha256)):
            raise ValidationError("smoke target fingerprint must be 64 lowercase hex")
        if not 30 <= frames <= 5000:
            raise ValidationError("smoke frames must be between 30 and 5000")
        if (greenctx_total_sms is None) != (greenctx_critical_sms is None):
            raise ValidationError(
                "Green Context smoke requires both total and critical SM counts")
        greenctx_split = None
        if greenctx_total_sms is not None:
            if (isinstance(greenctx_total_sms, bool) or not isinstance(greenctx_total_sms, int)
                    or not 2 <= greenctx_total_sms <= 10000
                    or isinstance(greenctx_critical_sms, bool)
                    or not isinstance(greenctx_critical_sms, int)
                    or not 1 <= greenctx_critical_sms < greenctx_total_sms):
                raise ValidationError(
                    "Green Context counts must be integers with 1 <= critical < total <= 10000")
            greenctx_split = (greenctx_critical_sms,
                              greenctx_total_sms - greenctx_critical_sms)
        if not apply:
            return {"target": target, "source": "synthetic", "frames": frames,
                    "device_uuid": canonical_uuid, "load": load,
                    "greenctx_split": list(greenctx_split) if greenctx_split else None,
                    "topologies": ["single_process", "distributed"], "status": "dry_run",
                    "applied": False}
        if not _IMAGE_ID_RE.fullmatch(str(image_id or "")):
            raise ValidationError("smoke requires the verified image ID for this deployment")
        if not _SHA256_RE.fullmatch(str(deployment_manifest_sha256 or "")):
            raise ValidationError("smoke requires this deployment's content manifest SHA-256")
        if load and (
            not isinstance(engine_path, str) or not engine_path.startswith("/work/models/")
            or not _SHA256_RE.fullmatch(str(engine_sha256 or ""))
        ):
            raise ValidationError("load smoke requires a verified /work/models engine identity")
        binary_identities = dict(binary_identities or {})
        for topology in ("single_process", "distributed"):
            if not _SHA256_RE.fullmatch(str(binary_identities.get(topology, ""))):
                raise ValidationError(
                    f"smoke requires the just-built {topology} executable SHA-256"
                )
        clock_attestation = dict(clock_attestation or {})
        clock_environment = {
            "EXPECTED_CLOCK_BACKEND": str(clock_attestation.get("backend") or ""),
            "EXPECTED_CLOCK_INDEX": str(clock_attestation.get("nvsmi_index") if
                                        clock_attestation.get("nvsmi_index") is not None else ""),
            "EXPECTED_CLOCK_UUID": str(clock_attestation.get("gpu_uuid") or ""),
            "EXPECTED_CLOCK_PROFILE": str(clock_attestation.get("profile") or ""),
            "EXPECTED_CLOCK_SM_MHZ": str(clock_attestation.get("target_sm_mhz") if
                                         clock_attestation.get("target_sm_mhz") is not None else ""),
            "EXPECTED_CLOCK_MEM_MHZ": str(clock_attestation.get("target_mem_mhz") if
                                          clock_attestation.get("target_mem_mhz") is not None else "-"),
        }
        # The distributed topology is part of mandatory readiness, and on a multi-GPU host it does
        # not launch without a validated device UUID. Resolve it once, from the attested clock
        # index when clocks are locked and from this platform's reviewed measurement index
        # otherwise, so both smoke topologies address the same GPU.
        attested_index = clock_attestation.get("nvsmi_index")
        measurement_gpu_uuid = self._resolve_measurement_gpu_pin(
            target,
            nvsmi_index=(attested_index if isinstance(attested_index, int)
                         and not isinstance(attested_index, bool) else nvsmi_index),
            expected_uuid=str(clock_attestation.get("gpu_uuid") or ""),
            target_fingerprint_sha256=target_fingerprint_sha256,
        )
        _wire_version, record_size = wire_record_contract(self.repo)
        expected_bytes = frames * record_size
        minimum_ai_bytes = min(30, frames) * record_size
        results = []
        for distributed in (False, True):
            topology = "distributed" if distributed else "single_process"
            marker = f"/tmp/determinism-lab-smoke-{uuid.uuid4().hex}"
            # Build a clean-room launcher environment. Target login shells are allowed to carry
            # interactive experiment defaults, so every launcher-owned graph/timing control is
            # explicitly set or cleared for this mandatory standard smoke.
            standard_environment = {
                "SOURCE": "sim", "HOST_ID": str(host_id), "DEVICE_UUID": canonical_uuid,
                "TARGET_FINGERPRINT_SHA256": str(target_fingerprint_sha256 or ""),
                "APPROVE_UNMARKED_TAKEOVER": (
                    "1" if approve_unmarked_takeover else "0"
                ),
                "SMOKE_MARKER": marker,
                "FRAMES": str(frames), "IMAGE": str(image_id), "GPU": "0",
                "APPLICATION_ID": (
                    "critical-path-distributed" if distributed else "critical-path"
                ),
                "EXPECTED_IMAGE_ID": str(image_id),
                "EXPECTED_BINARY_SHA256": str(binary_identities[topology]),
                "EXPECTED_CONTENT_MANIFEST_SHA256": str(deployment_manifest_sha256),
                "EXPECTED_ENGINE_SHA256": str(engine_sha256 or ""),
                "EXPECTED_GIT_REVISION": "", "EXPECTED_GIT_DIRTY": "",
                "SIM_TRANSPORT": "memory", "SIM_WIDTH": "640", "SIM_HEIGHT": "480",
                "SIM_BYTES": "", "SIM_FPS": "60", "SIM_PORT": "55200",
                "SIM_CHUNK": "8192", "SMOKE_RETAIN_UNITS": "1",
                "DISTRIBUTED": "1" if distributed else "", "UCXX_PORT": "13337",
                "MPS": "0", "MPS_GPU_UUID": "",
                "DGPU_UUID": measurement_gpu_uuid,
                "PATTERN": "off", "HOLOLINK_IP": "", "EXPANDER": "",
                "EXPOSURE": "", "ANALOG_GAIN": "", "DIGITAL_GAIN": "",
                "VIDEO_DEVICE": "/dev/video0", "VIDEO_WIDTH": "1920",
                "VIDEO_HEIGHT": "1080", "VIDEO_FORMAT": "MJPG", "VIDEO_FPS": "30",
                "STATIC_ENGINE": "", "STATIC_ENGINE_SIZE": "", "AI_SIZE": "714",
                "KERNEL": "roi", "BODIES": "65536",
                "KNOBS": "k3" if greenctx_split else "",
                "CRITICAL_CORE": "", "LOAD_CORE": "", "DISPATCHER_CORE": "",
                "CRITICAL_SMS": str(greenctx_split[0]) if greenctx_split else "",
                "LOAD_SMS": str(greenctx_split[1]) if greenctx_split else "",
                "GRAPHICAL_DESKTOP": "1", "TRANSPORT": "",
                "PTP_MONITOR": "", "LATENCY_PROBE": "", "SKIP_RESET": "",
                "VIZ_DISPLAY": "", "VIZ_XAUTH": "", "APP_LOG": "",
                "SOURCE_PROVENANCE_FILE": "", "GIT_REVISION": "", "GIT_DIRTY": "",
                "CONTENT_MANIFEST_SHA256": "", "ENGINE": "", "AI_MODEL": "",
                **clock_environment,
            }
            if load:
                standard_environment.update(
                    ENGINE=str(engine_path), AI_MODEL="DA3-BASE"
                )
            env = " ".join(
                f"{key}={shlex.quote(value)}" for key, value in standard_environment.items()
            )
            start = (
                f"set -eu; {env} "
                "bash \"$HOME/determinism-lab/scripts/run_app.sh\" start"
                + (" --load" if load else "")
            )
            stop = f"{env} bash \"$HOME/determinism-lab/scripts/run_app.sh\" stop"
            print(f"smoke: starting {topology} synthetic path on {target}",
                  file=sys.stderr, flush=True)
            try:
                # A smoke run never starts on top of residual managed state. run_app.sh verifies
                # its own postcondition, so a failed/unverifiable stop must block launch.
                self.ssh.run(target, stop, timeout=120)
                self.ssh.run(target, start, timeout=180)
                units = "dist-critical dist-ai" if distributed and load else (
                    "dist-critical" if distributed else "critical-path"
                )
                check_parts = [
                    f"set -eu; found=''; units='{units}'; expected={expected_bytes}; ",
                    "for n in $(seq 1 90); do ",
                    f"found=$(find \"$HOME/determinism-lab/results\" -type f -name 'run_*_host{host_id}.bin' ",
                    f"-newer {marker} -size +0c -printf '%T@ %p\\n' 2>/dev/null ",
                    "| sort -nr | head -1 | cut -d' ' -f2-); ",
                    "done_units=1; for unit in $units; do ",
                    "state=$(sudo -n systemctl show -p ActiveState --value \"$unit\" 2>/dev/null || true); ",
                    "[ \"$state\" = inactive ] || done_units=0; done; ",
                    "[ -n \"$found\" ] && [ \"$(stat -c %s \"$found\")\" -ge \"$expected\" ] ",
                    "&& [ -s \"${found%.bin}.json\" ] && [ \"$done_units\" -eq 1 ] && break; ",
                    "sleep 2; done; test -n \"$found\"; ",
                    "sidecar=\"${found%.bin}.json\"; ",
                    "test \"$(stat -c %s \"$sidecar\")\" -le 65536; ",
                    "for unit in $units; do ",
                    "test \"$(sudo -n systemctl show -p ActiveState --value \"$unit\")\" = inactive; ",
                    "test \"$(sudo -n systemctl show -p Result --value \"$unit\")\" = success; ",
                    "test \"$(sudo -n systemctl show -p ExecMainStatus --value \"$unit\")\" = 0; done; ",
                    "test \"$(stat -c %s \"$found\")\" -eq \"$expected\"; ",
                ]
                if load:
                    check_parts.extend([
                        f"ai=\"$HOME/determinism-lab/results/ai_host{host_id}.bin\"; ",
                        f"test \"$(stat -c %s \"$ai\" 2>/dev/null || echo 0)\" "
                        f"-ge {minimum_ai_bytes}; ",
                    ])
                check_parts.extend([
                    "printf 'labctl_smoke_file=%s\\n' \"$found\"; ",
                    "printf 'labctl_smoke_critical_b64='; base64 \"$found\" ",
                    "| tr -d '\\n'; echo; ",
                    "printf 'labctl_smoke_sidecar_b64='; base64 \"$sidecar\" ",
                    "| tr -d '\\n'; echo; ",
                ])
                if load:
                    check_parts.extend([
                        "printf 'labctl_smoke_ai_b64='; base64 \"$ai\" ",
                        "| tr -d '\\n'; echo; ",
                    ])
                check = _target_guard(target_fingerprint_sha256) + "".join(check_parts)
                completed = self.ssh.run(target, check, timeout=150)
                fields = _parse_key_values(completed.stdout)
                evidence = validate_smoke_evidence(
                    self.repo,
                    critical_b64=fields.get("smoke_critical_b64", ""),
                    sidecar_b64=fields.get("smoke_sidecar_b64", ""),
                    ai_b64=fields.get("smoke_ai_b64") or None,
                    device_uuid=canonical_uuid,
                    host_id=host_id,
                    distributed=distributed,
                    load=load,
                    expected_frames=frames,
                    expected_image_id=str(image_id),
                    expected_deployment_manifest_sha256=str(deployment_manifest_sha256),
                    expected_binary_sha256=binary_identities[topology],
                    expected_engine_path=engine_path,
                    expected_engine_sha256=engine_sha256,
                    expected_run_id=pathlib.PurePosixPath(
                        fields.get("smoke_file", "")
                    ).stem,
                    expected_greenctx_split=greenctx_split,
                )
                results.append({
                    "topology": topology, "ok": True,
                    "file": fields.get("smoke_file"), "evidence": evidence,
                })
            finally:
                primary_error = sys.exc_info()[1]
                cleanup_error = ""
                try:
                    cleanup = self.ssh.run(target, stop, timeout=120, check=False)
                    if cleanup.returncode:
                        detail = (cleanup.stderr or cleanup.stdout).strip()[-2000:]
                        cleanup_error = (
                            f"post-smoke application cleanup on {target} exited "
                            f"{cleanup.returncode}" + (f": {detail}" if detail else "")
                        )
                except Exception as exc:  # preserve a primary smoke error while surfacing cleanup
                    cleanup_error = f"post-smoke application cleanup on {target} failed: {exc}"
                if cleanup_error:
                    if primary_error is not None:
                        primary_error.add_note(cleanup_error)
                    else:
                        raise RemoteError(cleanup_error)
        return {"target": target, "source": "synthetic", "load": load,
                "greenctx_split": list(greenctx_split) if greenctx_split else None,
                "measurement_gpu_uuid": measurement_gpu_uuid,
                "topologies": results,
                "ok": all(result["ok"] for result in results), "applied": True}

    def readiness_path(self, device_uuid: str) -> pathlib.Path:
        validate_slug(device_uuid, label="device UUID")
        return self.repo / "results/readiness" / f"{device_uuid}.json"

    @_leased_onboarding
    def onboard(
        self,
        host: dict[str, Any],
        *,
        apply: bool,
        allow_network: bool,
        approve_image_replace: bool,
        approve_sudo: bool,
        allow_unlocked: bool,
        gpu_mode: str,
        gpu_target: str,
        hololink_mode: str,
        cuda_arch: str | None,
        rebuild_image: bool,
        rebuild_engines: bool,
        requested_source: str = "auto",
        approve_unmarked_takeover: bool = False,
        approve_clock_file_takeover: bool = False,
        approve_target_root_takeover: bool = False,
    ) -> dict[str, Any]:
        plan = self.onboard_preflight(
            host,
            requested_source=requested_source,
            allow_network=allow_network,
            approve_image_replace=approve_image_replace,
            approve_sudo=approve_sudo,
            allow_unlocked=allow_unlocked,
            gpu_mode=gpu_mode,
            gpu_target=gpu_target,
            hololink_mode=hololink_mode,
            cuda_arch=cuda_arch,
            rebuild_image=rebuild_image,
            rebuild_engines=rebuild_engines,
            approve_unmarked_takeover=approve_unmarked_takeover,
            approve_clock_file_takeover=approve_clock_file_takeover,
            approve_target_root_takeover=approve_target_root_takeover,
        )
        if not apply:
            return plan
        if plan["blockers"]:
            raise ValidationError("onboarding preflight failed: " + "; ".join(plan["blockers"]))
        if not approve_sudo and not allow_unlocked:
            raise ApprovalRequired("choose --approve-sudo or explicitly accept --allow-unlocked")
        target = validate_ssh_target(str(host["alias"]))
        report: dict[str, Any] = {
            "schema": "determinism-lab/readiness/v1",
            "device_uuid": host["device_uuid"],
            "host_id": host["host_id"],
            "target": target,
            "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "steps": {},
            "status": "in_progress",
        }
        path = self.readiness_path(str(host["device_uuid"]))

        initial = dict((self.registry.resolve(str(host["device_uuid"])).get("readiness") or {}))
        initial.update({
            "status": "in_progress",
            "report": str(path.relative_to(self.repo)),
            "last_step": None,
        })
        self.registry.update(str(host["device_uuid"]), readiness=initial)

        def record(name: str, value: Any) -> None:
            report["steps"][name] = value
            atomic_write_json(path, report)
            current_host = self.registry.resolve(str(host["device_uuid"]))
            readiness = dict(current_host.get("readiness") or {})
            steps = dict(readiness.get("steps") or {})
            if isinstance(value, dict) and value.get("ok") is False:
                step_status = "failed"
            elif isinstance(value, dict) and value.get("status") in {
                "failed", "unlocked_accepted",
            }:
                step_status = str(value["status"])
            else:
                step_status = "ready"
            steps[name] = step_status
            readiness.update({
                "status": "in_progress",
                "last_step": name,
                "steps": steps,
                "report": str(path.relative_to(self.repo)),
            })
            self.registry.update(str(host["device_uuid"]), readiness=readiness)

        try:
            controller = plan["controller_doctor"]
            record("controller_doctor", controller)
            target_doctor = plan["target_doctor"]
            record("target_doctor", target_doctor)
            observed_fingerprint = str(
                (target_doctor.get("facts") or {}).get("target_fingerprint_sha256") or ""
            )
            if not _SHA256_RE.fullmatch(observed_fingerprint):
                raise ValidationError("target doctor did not return a valid physical fingerprint")
            current_host = self.registry.resolve(str(host["device_uuid"]))
            expected_fingerprint = str(current_host.get("target_fingerprint_sha256") or "")
            if expected_fingerprint and expected_fingerprint != observed_fingerprint:
                raise ValidationError(
                    "SSH target fingerprint does not match this registered device; refusing to "
                    "deploy or mutate it. Restore the original alias or remove and register the "
                    "replacement as a new device."
                )
            if not expected_fingerprint:
                self.registry.update(
                    str(host["device_uuid"]),
                    target_fingerprint_sha256=observed_fingerprint,
                )
            resolved_profile = dict(plan["resolved_profile"] or {})
            family = str(resolved_profile["family"])
            resolved_mode = str(resolved_profile["gpu_mode"])
            resolved_target = str(resolved_profile["gpu_target"])
            resolved_hololink = bool(resolved_profile["hololink"])
            resolved_arch = str(resolved_profile["cuda_arch"])
            if str(host.get("family") or "") != family:
                self.registry.update(str(host["device_uuid"]), family=family)
            deployment_result = self.deploy(
                target, apply=True,
                approve_target_root_takeover=approve_target_root_takeover,
                target_fingerprint_sha256=observed_fingerprint)
            record("deploy", deployment_result)
            image_result = self.build_image(
                target, apply=True, allow_network=allow_network,
                approve_replace=approve_image_replace, gpu_mode=resolved_mode,
                cuda_arch=resolved_arch,
                force=rebuild_image,
                approve_unmarked_takeover=approve_unmarked_takeover,
                target_fingerprint_sha256=observed_fingerprint,
            )
            record("image", image_result)
            probe = self.probe(
                target, target_fingerprint_sha256=observed_fingerprint,
                requested_source=requested_source,
                video_device=str(host.get("video_device") or DEFAULT_V4L2_MODE["device"]),
                video_format=str(host.get("video_format") or DEFAULT_V4L2_MODE["fourcc"]),
                video_width=host.get("video_width", DEFAULT_V4L2_MODE["width"]),
                video_height=host.get("video_height", DEFAULT_V4L2_MODE["height"]),
                video_fps=host.get("video_fps", DEFAULT_V4L2_MODE["fps"]),
                video_device_origin=(
                    "saved" if recorded_capture_device(
                        host.get("video_device"), host.get("readiness")) else "default"),
            )
            try:
                self.registry.set_probe(str(host["device_uuid"]), probe)
            except (LabctlError, ValueError):
                record("probe", {**probe, "status": "failed"})
                raise
            record("probe", probe)
            applications_result = self.build_apps(
                target, apply=True, have_hololink=bool(resolved_hololink),
                cuda_arch=resolved_arch,
                approve_unmarked_takeover=approve_unmarked_takeover,
                target_fingerprint_sha256=observed_fingerprint,
            )
            record("applications", applications_result)
            engines_result = self.build_engines(
                target, apply=True, allow_network=allow_network,
                gpu_target=resolved_target, force=rebuild_engines,
                approve_unmarked_takeover=approve_unmarked_takeover,
                target_fingerprint_sha256=observed_fingerprint,
            )
            record("engines", engines_result)
            if approve_sudo:
                clock_result = self.configure_clocks(
                    target, apply=True, approve_sudo=True,
                    approve_clock_file_takeover=approve_clock_file_takeover,
                    expected_profile=resolved_profile.get("clock_profile"),
                    expected_content_manifest_sha256=str(
                        deployment_result.get("content_manifest_sha256") or ""
                    ),
                    target_fingerprint_sha256=observed_fingerprint,
                )
            else:
                clock_result = {"status": "unlocked_accepted", "qualified": False,
                                "verified": False}
            record("clocks", clock_result)
            clocks_verified = clock_result.get("verified") is True
            smoke_result = self.smoke(
                target, host_id=int(host["host_id"]),
                device_uuid=str(host["device_uuid"]), apply=True, load=True,
                nvsmi_index=_measurement_gpu_index(resolved_profile.get("clock_profile")),
                image_id=str((image_result.get("identity") or {}).get("image_id") or ""),
                deployment_manifest_sha256=str(
                    deployment_result.get("content_manifest_sha256") or ""
                ),
                engine_path=str(engines_result["identities"]["DA3-BASE"]["path"]),
                engine_sha256=str(
                    engines_result["identities"]["DA3-BASE"]["engine_sha256"]
                ),
                binary_identities=dict(applications_result["identities"]),
                clock_attestation=dict(clock_result.get("selected_attestation") or {}),
                approve_unmarked_takeover=approve_unmarked_takeover,
                target_fingerprint_sha256=observed_fingerprint,
            )
            record("smoke", smoke_result)
            # Operational/platform readiness and metric qualification are deliberately separate.
            # A running service is prerequisite evidence, not proof of the HSB FPGA/host offset;
            # each physical row must prove that from its own immutable sidecar.
            ptp_qualification = self._ptp_qualification(probe)
            platform_qualification = self.platform_qualification(family)
            source_clean = not any(
                bool((item.get("evidence") or {}).get("git_dirty"))
                for item in smoke_result["topologies"]
            )
            physical_source_detected = probe["selected_source"] != "synthetic"
            physical_source_smoke_status = (
                "not_tested" if physical_source_detected else "not_applicable"
            )
            report["qualification"] = {
                "synthetic_smoke_status": "ready",
                "physical_source_detected": physical_source_detected,
                "physical_source_smoke_status": physical_source_smoke_status,
                "physical_source_validation_status": (
                    "not_tested" if physical_source_detected else "not_applicable"
                ),
                "qualified_scope": (
                    "synthetic_only" if physical_source_detected else "synthetic"
                ),
                "ptp": ptp_qualification,
                "clocks": clocks_verified,
                "image_mode": resolved_mode,
                "engine_target": resolved_target,
                "family": family or "unreviewed",
                "platform_qualification": platform_qualification,
                "have_hololink": bool(resolved_hololink),
                "cuda_arch": resolved_arch,
                "source_clean": source_clean,
            }
            report["status"] = (
                "ready"
                if platform_qualification == "qualified" and clocks_verified and source_clean
                else "experimental"
            )
            report["completed_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            atomic_write_json(path, report)
            readiness = dict(
                self.registry.resolve(str(host["device_uuid"])).get("readiness") or {}
            )
            lifecycle = dict(readiness.get("lifecycle") or {})
            clear_lifecycle_physical_invalidation(
                readiness, lifecycle.get("pending_validation_restore") or {},
            )
            lifecycle.update({
                "last_action": "onboard",
                "updated_at": report["completed_at"],
            })
            lifecycle.pop("pending_action", None)
            lifecycle.pop("pending_started_at", None)
            lifecycle.pop("pending_validation_restore", None)
            source_evidence = dict(readiness.get("source_evidence") or {})
            source_evidence["synthetic"] = {"smoke_status": "ready"}
            readiness.update({
                "status": report["status"],
                "connectivity": "ready",
                "prerequisites": "ready",
                "source_probe": "completed",
                "selected_source": probe["selected_source"],
                "source_evidence": source_evidence,
                "qualification_scope": report["qualification"]["qualified_scope"],
                "lifecycle": lifecycle,
                "image": "ready",
                "image_identity": image_result.get("identity"),
                "deployment_identity": {
                    key: deployment_result.get(key) for key in (
                        "manifest_sha256", "content_manifest_sha256",
                        "git_revision", "git_dirty",
                    )
                },
                "applications": {"single_process": "ready", "distributed": "ready"},
                "application_identities": applications_result.get("identities"),
                "distributed_built": True,
                "engines": {"DA3-SMALL": "ready", "DA3-BASE": "ready"},
                "engine_identities": engines_result.get("identities"),
                "engine_target": resolved_target,
                "engine_paths": {
                    model: f"/work/models/da3_{model}_{resolved_target}.engine"
                    for model in ("DA3-SMALL", "DA3-BASE")
                },
                "image_mode": resolved_mode,
                "family": family,
                "platform_qualification": platform_qualification,
                "have_hololink": bool(resolved_hololink),
                "cuda_arch": resolved_arch,
                "source_clean": "ready" if source_clean else "dirty_experimental",
                "clock_lock": "ready" if clocks_verified else "unlocked_accepted",
                "clock_lock_evidence": clock_result.get("evidence") or [],
                "clock_lock_attestation": clock_result.get("selected_attestation"),
                "ptp": ptp_qualification,
                "rt_kernel": bool(probe["capabilities"].get("rt_kernel")),
                "smoke": {"single_process": "ready", "distributed": "ready", "load": True},
                "smoke_evidence": {
                    item["topology"]: item.get("evidence") for item in smoke_result["topologies"]
                },
                "report": str(path.relative_to(self.repo)),
            })
            readiness["validated_sources"] = current_validated_sources(readiness)
            readiness.pop("error", None)
            readiness.pop("failed_step", None)
            self.registry.update(
                str(host["device_uuid"]),
                readiness=readiness,
                setup_complete=True,
            )
            return report
        except Exception as exc:
            report["status"] = "failed"
            report["error"] = str(exc)
            report["completed_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            atomic_write_json(path, report)
            current_host = self.registry.resolve(str(host["device_uuid"]))
            readiness = dict(current_host.get("readiness") or {})
            readiness.update({
                "status": "failed",
                "error": str(exc)[:1000],
                "failed_step": readiness.get("last_step"),
                "report": str(path.relative_to(self.repo)),
            })
            self.registry.update(str(host["device_uuid"]), readiness=readiness)
            raise
