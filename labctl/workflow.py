"""Idempotent controller and target workflows used by humans and repository agents."""

from __future__ import annotations

import base64
import datetime as dt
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

from .deploy import REMOTE_EXTRACT_COMMAND, build_archive, deployment_content_identity
from .evidence import validate_smoke_evidence, wire_record_contract
from .errors import ApprovalRequired, LabctlError, RemoteError, ValidationError
from .platform_catalog import (
    platform_build_profile as catalog_build_profile,
    platform_descriptors,
    platform_qualification as catalog_platform_qualification,
)
from .registry import HostRegistry
from .ssh import OpenSSH
from .util import atomic_write_json, load_json, validate_slug, validate_ssh_target


IMAGE = "hololink-demo:2.7.0"
TARGET_ROOT = "$HOME/determinism-lab"
_IMAGE_LABEL_PREFIX = "io.determinism-lab"
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")


def _parse_key_values(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw in text.splitlines():
        key, sep, value = raw.partition("=")
        if sep and key.startswith("labctl_"):
            result[key.removeprefix("labctl_")] = value.strip()
    return result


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
            "python_3_11": sys.version_info >= (3, 11),
            "git": shutil.which("git") is not None,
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
                None
                if checks["hololink_submodule"] and checks["hololink_revision"]
                and checks["hololink_lfs"] and checks["platform_catalog"]
                else ("git submodule update --init --recursive; then run `git lfs pull` in "
                      "external/hololink and verify catalog/catalog.json plus "
                      "catalog/dependency-lock.json")
            ),
        }

    def doctor_target(self, target: str) -> dict[str, Any]:
        target = validate_ssh_target(target)
        command = r'''set +e
echo labctl_step=system
printf 'labctl_uname='; uname -srmo 2>/dev/null | tr '\n' ' '; echo
printf 'labctl_kernel='; uname -r 2>/dev/null
printf 'labctl_product='; { cat /sys/devices/virtual/dmi/id/product_name 2>/dev/null || cat /proc/device-tree/model 2>/dev/null; } | tr '\000\n' '  '; echo
printf 'labctl_compatible='; cat /proc/device-tree/compatible 2>/dev/null | tr '\000\n' '  '; echo
printf 'labctl_python='; { python3 --version 2>&1 || true; } | tr '\n' ' '; echo
for x in docker tar sha256sum base64 bash timeout find stat git nvidia-smi v4l2-ctl; do
  command -v "$x" >/dev/null 2>&1 && echo "labctl_tool_${x}=yes" || echo "labctl_tool_${x}=no"
done
printf 'labctl_docker_access='; docker info >/dev/null 2>&1 && echo yes || echo no
printf 'labctl_nvidia_runtime='; docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -q '"nvidia"' && echo yes || echo no
printf 'labctl_image='; docker image inspect hololink-demo:2.7.0 >/dev/null 2>&1 && echo present || echo missing
printf 'labctl_gpu_names='; nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | paste -sd '|' -; echo
printf 'labctl_rdma='; { test -d /sys/class/infiniband && test -n "$(ls -A /sys/class/infiniband 2>/dev/null)"; } && echo yes || echo no
printf 'labctl_ptp_active='; systemctl is-active --quiet hsb-phc2sys.service 2>/dev/null && echo yes || echo no
printf 'labctl_clock_service='; systemctl is-active --quiet determinism-clocks.service 2>/dev/null && echo yes || echo no
'''
        result = self.ssh.run(target, command, timeout=45)
        facts = _parse_key_values(result.stdout)
        # Git is useful diagnostic information but not a target prerequisite: deployment streams
        # a complete source tree, and networked engine clones happen inside the build container.
        required = (
            "docker", "tar", "sha256sum", "base64", "bash", "timeout", "find", "stat",
            "nvidia-smi",
        )
        checks = {name: facts.get(f"tool_{name}") == "yes" for name in required}
        checks["docker_access"] = facts.get("docker_access") == "yes"
        checks["nvidia_runtime"] = facts.get("nvidia_runtime") == "yes"
        source_prerequisites = {
            "v4l2": {
                "ready": facts.get("tool_v4l2-ctl") == "yes",
                "required_tool": "v4l2-ctl",
                "note": "required to prove a video node can enumerate capture formats",
            }
        }
        return {
            "schema": "determinism-lab/doctor/v1",
            "scope": "target",
            "target": target,
            "facts": facts,
            "checks": checks,
            "source_prerequisites": source_prerequisites,
            "ok": all(checks.values()),
            "note": (
                "labctl never installs drivers, Docker, NVIDIA Container Toolkit, or OS packages "
                "automatically"
            ),
        }

    def probe(self, target: str) -> dict[str, Any]:
        """Probe HSB first and USB second on every invocation; synthetic is the honest fallback."""
        target = validate_ssh_target(target)
        system = self.doctor_target(target)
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
            "echo labctl_step=hsb; "
            f"if ! docker image inspect {IMAGE} >/dev/null 2>&1; then "
            "echo labctl_hsb_status=image_missing; exit 0; fi; "
            "out=$(timeout 25 docker run --rm --net host "
            f"{IMAGE} python3 -c {shlex.quote(hsb_program)} 2>/dev/null | tail -1); "
            "if [ -n \"$out\" ] && [ \"$out\" != \"{}\" ]; then "
            "echo labctl_hsb_status=detected; echo \"labctl_hsb_json=$out\"; "
            "else echo labctl_hsb_status=not_detected; fi"
        )
        hsb_result = self.ssh.run(target, hsb_command, timeout=40, check=False)
        hsb_fields = _parse_key_values(hsb_result.stdout)
        reported_hsb_status = hsb_fields.get("hsb_status", "probe_failed")
        hsb: dict[str, Any] = {
            "status": reported_hsb_status
            if reported_hsb_status in {"not_detected", "image_missing"}
            else "probe_failed"
        }
        if hsb_fields.get("hsb_json"):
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

        usb_command = r'''echo labctl_step=usb
if ! command -v v4l2-ctl >/dev/null 2>&1; then
  echo labctl_usb_status=probe_unavailable
  echo labctl_usb_reason=v4l2-ctl_missing
  exit 0
fi
found=
for dev in /dev/video*; do
  [ -c "$dev" ] || continue
  v4l2-ctl -d "$dev" --list-formats-ext >/dev/null 2>&1 || continue
  found="$dev"; break
done
if [ -n "$found" ]; then
  echo labctl_usb_status=detected
  echo "labctl_usb_device=$found"
else
  echo labctl_usb_status=not_detected
fi
'''
        usb_result = self.ssh.run(target, usb_command, timeout=30, check=False)
        usb_fields = _parse_key_values(usb_result.stdout)
        usb = {
            "status": usb_fields.get("usb_status", "probe_failed"),
            "device": usb_fields.get("usb_device"),
            "reason": usb_fields.get("usb_reason"),
        }
        if hsb.get("status") == "detected" and hsb.get("ip"):
            selected = "hsb"
        elif usb.get("status") == "detected":
            selected = "v4l2"
        else:
            selected = "synthetic"
        facts = system["facts"]
        capabilities = {
            "sources": [
                item
                for item, available in (
                    ("hsb", selected == "hsb"),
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
            "system": facts,
            "hsb": hsb,
            "usb": usb,
            "selected_source": selected,
            "capabilities": capabilities,
        }

    def deploy(self, target: str, *, apply: bool) -> dict[str, Any]:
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
                result = self.ssh.stream_file(target, REMOTE_EXTRACT_COMMAND, stream, timeout=1200)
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

    def _inspect_image(self, target: str) -> dict[str, Any]:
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
        result = self.ssh.run(target, "\n".join(lines), check=False, timeout=30)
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
    ) -> dict[str, Any]:
        target = validate_ssh_target(target)
        if gpu_mode not in {"igpu", "dgpu"}:
            raise ValidationError("gpu mode must be igpu or dgpu")
        if not re.fullmatch(r"[0-9]{2,3}", cuda_arch):
            raise ValidationError("image CUDA architecture must be digits such as 110, 120, or 121")
        expected = self._build_inputs()
        identity = self._inspect_image(target)
        exists = bool(identity.get("present"))
        provenance_errors = self._image_provenance_errors(identity, expected, gpu_mode, cuda_arch)
        if exists and not provenance_errors and not force:
            return {
                "target": target, "image": IMAGE, "status": "already_verified",
                "identity": identity, "applied": False,
            }
        if not apply:
            return {
                "target": target, "image": IMAGE, "gpu_mode": gpu_mode,
                "cuda_arch": cuda_arch,
                "status": "provenance_invalid" if exists and provenance_errors else "dry_run",
                "provenance_errors": provenance_errors if exists else [],
                "would_replace": exists, "remediation": (
                    "repeat with --force --approve-image-replace --allow-network --apply"
                    if exists and provenance_errors else None
                ), "applied": False,
            }
        if exists and provenance_errors and not force:
            raise ValidationError(
                "existing image tag is not the requested verified build: "
                + "; ".join(provenance_errors)
                + "; repeat with --force --approve-image-replace --allow-network"
            )
        if not allow_network:
            raise ApprovalRequired("image builds may download dependencies; repeat with --allow-network")
        if exists and not approve_replace:
            raise ApprovalRequired(
                "the image tag already exists; repeat with --approve-image-replace (a backup tag is made)"
            )
        backup = ""
        if exists:
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = f"hololink-demo:2.7.0-backup-{stamp}"
        prefix = f"docker tag {IMAGE} {backup}; " if backup else ""
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        base = f"hololink-demo:2.7.0-labctl-base-{stamp}"
        candidate = f"hololink-demo:2.7.0-labctl-candidate-{stamp}"
        label_lines = [
            f'LABEL {_IMAGE_LABEL_PREFIX}.image-schema="v1"',
            f'LABEL {_IMAGE_LABEL_PREFIX}.source-revision="{expected["source_revision"]}"',
            f'LABEL {_IMAGE_LABEL_PREFIX}.gpu-mode="{gpu_mode}"',
            f'LABEL {_IMAGE_LABEL_PREFIX}.cuda-arch="{cuda_arch}"',
            f'LABEL {_IMAGE_LABEL_PREFIX}.hololink-tree-sha256="{expected["hololink_tree_sha256"]}"',
        ]
        dockerfile = "\n".join([f"FROM {base}", *label_lines, ""])
        restore = (
            "restore_image() { rc=$?; trap - EXIT; "
            f"docker image rm {shlex.quote(base)} {shlex.quote(candidate)} >/dev/null 2>&1 || true; "
            "if [ \"$rc\" -ne 0 ]; then "
            + (f"docker tag {shlex.quote(backup)} {shlex.quote(IMAGE)} >/dev/null; " if backup
               else f"docker image rm {shlex.quote(IMAGE)} >/dev/null 2>&1 || true; ")
            + "fi; exit \"$rc\"; }; trap restore_image EXIT; "
        )
        command = (
            "set -eu; bash \"$HOME/determinism-lab/scripts/run_app.sh\" stop; "
            + prefix + restore
            + f"grep -Fx {shlex.quote('CONTENT_MANIFEST_SHA256=' + expected['content_manifest_sha256'])} "
            + '"$HOME/determinism-lab/.labctl-source-provenance" >/dev/null; '
            + 'cd "$HOME/determinism-lab"; sha256sum -c .labctl-manifest.sha256 >/dev/null; '
            + "cd \"$HOME/determinism-lab/external/hololink\"; "
            + ("CUDA_VISIBLE_DEVICES=0 " if cuda_arch in {"120", "121"}
               else "env -u CUDA_VISIBLE_DEVICES ")
            + f"bash docker/build.sh --{gpu_mode}; "
            + f"docker tag {shlex.quote(IMAGE)} {shlex.quote(base)}; "
            + f"printf %s {shlex.quote(dockerfile)} | docker build --network=none "
            + f"-t {shlex.quote(candidate)} -; "
            + f"test \"$(docker image inspect --format '{{{{with .Config.Labels}}}}{{{{index . \"{_IMAGE_LABEL_PREFIX}.image-schema\"}}}}{{{{end}}}}' {shlex.quote(candidate)})\" = v1; "
            + f"test \"$(docker image inspect --format '{{{{with .Config.Labels}}}}{{{{index . \"{_IMAGE_LABEL_PREFIX}.source-revision\"}}}}{{{{end}}}}' {shlex.quote(candidate)})\" = {shlex.quote(expected['source_revision'])}; "
            + f"test \"$(docker image inspect --format '{{{{with .Config.Labels}}}}{{{{index . \"{_IMAGE_LABEL_PREFIX}.gpu-mode\"}}}}{{{{end}}}}' {shlex.quote(candidate)})\" = {shlex.quote(gpu_mode)}; "
            + f"test \"$(docker image inspect --format '{{{{with .Config.Labels}}}}{{{{index . \"{_IMAGE_LABEL_PREFIX}.cuda-arch\"}}}}{{{{end}}}}' {shlex.quote(candidate)})\" = {shlex.quote(cuda_arch)}; "
            + f"test \"$(docker image inspect --format '{{{{with .Config.Labels}}}}{{{{index . \"{_IMAGE_LABEL_PREFIX}.hololink-tree-sha256\"}}}}{{{{end}}}}' {shlex.quote(candidate)})\" = {shlex.quote(expected['hololink_tree_sha256'])}; "
            + f"docker tag {shlex.quote(candidate)} {shlex.quote(IMAGE)}"
        )
        result = self.ssh.run(target, command, timeout=7200)
        built_identity = self._inspect_image(target)
        built_errors = self._image_provenance_errors(
            built_identity, expected, gpu_mode, cuda_arch
        )
        if built_errors:
            raise RemoteError("built image failed provenance verification: " + "; ".join(built_errors))
        return {
            "target": target,
            "image": IMAGE,
            "gpu_mode": gpu_mode,
            "cuda_arch": cuda_arch,
            "backup": backup or None,
            "status": "built",
            "applied": True,
            "identity": built_identity,
            "output_tail": result.stdout.strip().splitlines()[-20:],
        }

    def build_apps(
        self,
        target: str,
        *,
        apply: bool,
        have_hololink: bool,
        cuda_arch: str,
        jobs: int = 6,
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
        image_identity = self._inspect_image(target)
        image_errors = self._image_provenance_errors(
            image_identity, inputs, cuda_arch=cuda_arch
        )
        if image_errors:
            raise ValidationError(
                "application build requires a verified labctl image: "
                + "; ".join(image_errors) + "; run `labctl build-image` first"
            )
        image_id = str(image_identity["image_id"])
        cmake = (
            "cmake -S /work/src -B /work/build "
            f"-DHAVE_HOLOLINK={'ON' if have_hololink else 'OFF'} "
            f"-DCMAKE_CUDA_ARCHITECTURES={cuda_arch}"
        )
        command = (
            "set -eu; "
            "bash \"$HOME/determinism-lab/scripts/run_app.sh\" stop; "
            "mkdir -p \"$HOME/determinism-lab/build\"; "
            "docker run --rm --gpus all --runtime=nvidia -e CUDA_VISIBLE_DEVICES=0 "
            "-v \"$HOME/determinism-lab:/work\" -w /work/build "
            f"{shlex.quote(image_id)} sh -lc {shlex.quote(cmake + f' && cmake --build /work/build -j {jobs}')}; "
            "test -x \"$HOME/determinism-lab/build/apps/critical_path/critical_path\"; "
            "test -x \"$HOME/determinism-lab/build/apps/critical_path_distributed/critical_path_distributed\"; "
            "sha256sum \"$HOME/determinism-lab/build/apps/critical_path/critical_path\" "
            "| sed 's/^/labctl_app_single_sha256=/' | sed 's/  .*//'; "
            "sha256sum \"$HOME/determinism-lab/build/apps/critical_path_distributed/critical_path_distributed\" "
            "| sed 's/^/labctl_app_distributed_sha256=/' | sed 's/  .*//'"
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
            "output_tail": result.stdout.strip().splitlines()[-30:],
        }

    def build_engines(
        self,
        target: str,
        *,
        apply: bool,
        allow_network: bool,
        gpu_target: str,
        force: bool = False,
    ) -> dict[str, Any]:
        target = validate_ssh_target(target)
        validate_slug(gpu_target, label="GPU target")
        inputs = self._build_inputs()
        image_identity = self._inspect_image(target)
        image_errors = self._image_provenance_errors(image_identity, inputs)
        if image_errors:
            raise ValidationError(
                "engine build requires a verified labctl image: " + "; ".join(image_errors)
                + "; run `labctl build-image` first"
            )
        image_id = str(image_identity["image_id"])
        keys = {"DA3-SMALL": "small", "DA3-BASE": "base"}
        command_parts = ["set +e"]
        for model, key in keys.items():
            path = f'$HOME/determinism-lab/models/da3_{model}_{gpu_target}.engine'
            command_parts.extend([
                f'if [ -s "{path}" ] && [ -s "{path}.build.json" ]; then',
                f"echo labctl_engine_{key}_status=present",
                f'sha256sum "{path}" | sed "s/^/labctl_engine_{key}_sha256=/" | sed "s/  .*//"',
                f'printf "labctl_engine_{key}_metadata_b64="; '
                f'head -c 65536 "{path}.build.json" | base64 | tr -d "\\n"; echo',
                "else",
                f"echo labctl_engine_{key}_status=missing",
                "fi",
            ])
        inspected = self.ssh.run(target, "\n".join(command_parts), check=False, timeout=60)
        fields = _parse_key_values(inspected.stdout)
        identities: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        missing: list[str] = []
        for model, key in keys.items():
            if fields.get(f"engine_{key}_status") != "present":
                missing.append(model)
                continue
            try:
                metadata = json.loads(base64.b64decode(
                    fields.get(f"engine_{key}_metadata_b64", ""), validate=True
                ))
            except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                errors.append(f"{model} metadata is unreadable: {exc}")
                continue
            actual_sha = fields.get(f"engine_{key}_sha256", "")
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
                errors.append(model + ": " + "; ".join(model_errors))
            else:
                identities[model] = {
                    "path": f"/work/models/da3_{model}_{gpu_target}.engine",
                    "engine_sha256": actual_sha,
                    "build": metadata,
                }

        if len(identities) == 2 and not force:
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
        if not allow_network:
            raise ApprovalRequired("engine builds download model/exporter inputs; repeat with --allow-network")
        models_to_build = list(keys) if force else missing
        backup = None
        backup_prefix = ""
        backup_suffix = ""
        if force:
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = f"$HOME/determinism-lab/.labctl-backups/engines/{stamp}-{gpu_target}"
            backup_prefix = (
                f'backup="{backup}"; mkdir -p "$backup"; '
                'restore_engines() { rc=$?; if [ "$rc" -ne 0 ]; then '
                f'for model in DA3-SMALL DA3-BASE; do path="$HOME/determinism-lab/models/da3_${{model}}_{gpu_target}.engine"; '
                'rm -f -- "$path" "$path.build.json"; '
                'test ! -e "$backup/${path##*/}" || mv -- "$backup/${path##*/}" "$path"; '
                'test ! -e "$backup/${path##*/}.build.json" || mv -- "$backup/${path##*/}.build.json" "$path.build.json"; '
                'done; fi; exit "$rc"; }; trap restore_engines EXIT; '
                f'for model in DA3-SMALL DA3-BASE; do path="$HOME/determinism-lab/models/da3_${{model}}_{gpu_target}.engine"; '
                'test ! -e "$path" || mv -- "$path" "$backup/${path##*/}"; '
                'test ! -e "$path.build.json" || mv -- "$path.build.json" "$backup/${path##*/}.build.json"; done; '
            )
            backup_suffix = "; trap - EXIT"
        command = (
            "set -eu; bash \"$HOME/determinism-lab/scripts/run_app.sh\" stop; "
            + backup_prefix + "docker run --rm --gpus all --runtime=nvidia "
            "-e CUDA_VISIBLE_DEVICES=0 -v \"$HOME/determinism-lab:/work\" "
            f"-e DETERMINISM_BUILD_IMAGE_ID={shlex.quote(image_id)} "
            f"{shlex.quote(image_id)} bash /work/scripts/build_engine_da3.sh "
            f"--gpu-target {shlex.quote(gpu_target)} --models {shlex.quote(','.join(models_to_build))}"
            + backup_suffix
        )
        result = self.ssh.run(target, command, timeout=10800)
        # Re-enter through the same verifier. Network and mutation are disabled, so this cannot
        # recursively rebuild; it either returns both immutable identities or fails closed.
        verified = self.build_engines(
            target, apply=False, allow_network=False, gpu_target=gpu_target, force=False
        )
        if verified.get("status") != "already_verified":
            raise RemoteError(
                "engine build completed but immutable provenance verification failed: "
                + "; ".join(verified.get("errors") or [str(verified.get("status"))])
            )
        return {
            "target": target, "gpu_target": gpu_target, "status": "built", "applied": True,
            "models_built": models_to_build, "backup": backup,
            "identities": verified["identities"], "image_id": image_id,
            "output_tail": result.stdout.strip().splitlines()[-40:],
        }

    def configure_clocks(self, target: str, *, apply: bool, approve_sudo: bool) -> dict[str, Any]:
        if not apply:
            return {"target": target, "status": "dry_run", "requires": "--approve-sudo",
                    "applied": False}
        if not approve_sudo:
            raise ApprovalRequired("clock setup writes a systemd unit; repeat with --approve-sudo")
        command = (
            "set -eu; bash \"$HOME/determinism-lab/scripts/install_clock_lock_service.sh\"; "
            "sudo systemctl start determinism-clocks.service; "
            "systemctl is-active --quiet determinism-clocks.service"
        )
        self.ssh.run(validate_ssh_target(target), command, timeout=180)
        return {"target": target, "clock_service": "active", "applied": True}

    def smoke(
        self,
        target: str,
        *,
        host_id: int,
        device_uuid: str,
        apply: bool,
        frames: int = 180,
        load: bool = False,
        image_id: str | None = None,
        deployment_manifest_sha256: str | None = None,
        engine_path: str | None = None,
        engine_sha256: str | None = None,
        binary_identities: dict[str, str] | None = None,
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
        if not 30 <= frames <= 5000:
            raise ValidationError("smoke frames must be between 30 and 5000")
        if not apply:
            return {"target": target, "source": "synthetic", "frames": frames,
                    "device_uuid": canonical_uuid, "load": load,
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
        _wire_version, record_size = wire_record_contract(self.repo)
        expected_bytes = frames * record_size
        minimum_ai_bytes = min(30, frames) * record_size
        results = []
        for distributed in (False, True):
            topology = "distributed" if distributed else "single_process"
            marker = f"/tmp/determinism-lab-smoke-{uuid.uuid4().hex}"
            env = (
                f"SOURCE=sim HOST_ID={host_id} DEVICE_UUID={canonical_uuid} "
                f"FRAMES={frames} SIM_TRANSPORT=memory "
                f"SIM_WIDTH=640 SIM_HEIGHT=480 SIM_FPS=60 SMOKE_RETAIN_UNITS=1 "
                f"DISTRIBUTED={'1' if distributed else ''}"
                + (f" ENGINE={shlex.quote(str(engine_path))} AI_MODEL=DA3-BASE" if load else "")
            )
            start = (
                f"set -eu; touch {marker}; {env} "
                "bash \"$HOME/determinism-lab/scripts/run_app.sh\" start"
                + (" --load" if load else "")
            )
            stop = "bash \"$HOME/determinism-lab/scripts/run_app.sh\" stop"
            print(f"smoke: starting {topology} synthetic path on {target}", flush=True)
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
                    "state=$(sudo systemctl show -p ActiveState --value \"$unit\" 2>/dev/null || true); ",
                    "[ \"$state\" = inactive ] || done_units=0; done; ",
                    "[ -n \"$found\" ] && [ \"$(stat -c %s \"$found\")\" -ge \"$expected\" ] ",
                    "&& [ -s \"${found%.bin}.json\" ] && [ \"$done_units\" -eq 1 ] && break; ",
                    "sleep 2; done; test -n \"$found\"; ",
                    "sidecar=\"${found%.bin}.json\"; ",
                    "test \"$(stat -c %s \"$sidecar\")\" -le 65536; ",
                    "for unit in $units; do ",
                    "test \"$(sudo systemctl show -p ActiveState --value \"$unit\")\" = inactive; ",
                    "test \"$(sudo systemctl show -p Result --value \"$unit\")\" = success; ",
                    "test \"$(sudo systemctl show -p ExecMainStatus --value \"$unit\")\" = 0; done; ",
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
                check = "".join(check_parts)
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
                )
                results.append({
                    "topology": topology, "ok": True,
                    "file": fields.get("smoke_file"), "evidence": evidence,
                })
            finally:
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
                try:
                    marker_cleanup = self.ssh.run(
                        target, f"rm -f {marker}", timeout=30, check=False)
                    if marker_cleanup.returncode:
                        detail = (marker_cleanup.stderr or marker_cleanup.stdout).strip()[-2000:]
                        marker_error = (
                            f"smoke marker cleanup on {target} exited {marker_cleanup.returncode}"
                            + (f": {detail}" if detail else "")
                        )
                        cleanup_error = "; ".join(filter(None, (cleanup_error, marker_error)))
                except Exception as exc:
                    marker_error = f"smoke marker cleanup on {target} failed: {exc}"
                    cleanup_error = "; ".join(filter(None, (cleanup_error, marker_error)))
                if cleanup_error:
                    active_error = sys.exc_info()[1]
                    if active_error is not None:
                        active_error.add_note(cleanup_error)
                    else:
                        raise RemoteError(cleanup_error)
        return {"target": target, "source": "synthetic", "load": load,
                "topologies": results,
                "ok": all(result["ok"] for result in results), "applied": True}

    def readiness_path(self, device_uuid: str) -> pathlib.Path:
        validate_slug(device_uuid, label="device UUID")
        return self.repo / "results/readiness" / f"{device_uuid}.json"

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
    ) -> dict[str, Any]:
        if not apply:
            return {
                "schema": "determinism-lab/onboard-plan/v1",
                "device_uuid": host.get("device_uuid"),
                "host_id": host.get("host_id"),
                "target": host.get("alias"),
                "steps": [
                    "controller doctor", "target doctor", "checksummed deploy", "container image",
                    "HSB then USB probe", "build both applications", "build both DA3 engines",
                    "clock qualification", "synthetic smoke: single-process", "synthetic smoke: distributed",
                ],
                "approvals": ["--apply", "--allow-network",
                              "--approve-sudo or --allow-unlocked"],
                "applied": False,
            }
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
            controller = self.doctor_controller()
            record("controller_doctor", controller)
            if not controller["ok"]:
                raise LabctlError("controller doctor failed; see readiness report")
            target_doctor = self.doctor_target(target)
            record("target_doctor", target_doctor)
            if not target_doctor["ok"]:
                raise LabctlError("target prerequisites are missing; labctl will not install them")
            family = str(host.get("family") or "")
            defaults = self.platform_build_profile(family)
            if defaults is None:
                recognised = self._recognise_family(target_doctor.get("facts") or {})
                if recognised:
                    family = recognised
                    defaults = self.platform_build_profile(family)
                    self.registry.update(str(host["device_uuid"]), family=family)
            if family in {"", "auto"}:
                family = "unknown"
                self.registry.update(str(host["device_uuid"]), family=family)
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
            validate_slug(resolved_target, label="GPU target")
            if resolved_mode not in {"igpu", "dgpu"}:
                raise ValidationError("resolved GPU mode must be igpu or dgpu")
            if not re.fullmatch(r"[0-9]{2,3}", resolved_arch):
                raise ValidationError("resolved CUDA architecture is invalid")
            deployment_result = self.deploy(target, apply=True)
            record("deploy", deployment_result)
            image_result = self.build_image(
                target, apply=True, allow_network=allow_network,
                approve_replace=approve_image_replace, gpu_mode=resolved_mode,
                cuda_arch=resolved_arch,
                force=rebuild_image,
            )
            record("image", image_result)
            probe = self.probe(target)
            record("probe", probe)
            self.registry.set_probe(str(host["device_uuid"]), probe)
            applications_result = self.build_apps(
                target, apply=True, have_hololink=bool(resolved_hololink),
                cuda_arch=resolved_arch,
            )
            record("applications", applications_result)
            engines_result = self.build_engines(
                target, apply=True, allow_network=allow_network,
                gpu_target=resolved_target, force=rebuild_engines,
            )
            record("engines", engines_result)
            if approve_sudo:
                record("clocks", self.configure_clocks(target, apply=True, approve_sudo=True))
            else:
                record("clocks", {"status": "unlocked_accepted", "qualified": False})
            smoke_result = self.smoke(
                target, host_id=int(host["host_id"]),
                device_uuid=str(host["device_uuid"]), apply=True, load=True,
                image_id=str((image_result.get("identity") or {}).get("image_id") or ""),
                deployment_manifest_sha256=str(
                    deployment_result.get("content_manifest_sha256") or ""
                ),
                engine_path=str(engines_result["identities"]["DA3-BASE"]["path"]),
                engine_sha256=str(
                    engines_result["identities"]["DA3-BASE"]["engine_sha256"]
                ),
                binary_identities=dict(applications_result["identities"]),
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
            report["qualification"] = {
                "synthetic": True,
                "physical_source": probe["selected_source"] != "synthetic",
                "ptp": ptp_qualification,
                "clocks": approve_sudo,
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
                if platform_qualification == "qualified" and approve_sudo and source_clean
                else "experimental"
            )
            report["completed_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            atomic_write_json(path, report)
            readiness = dict(
                self.registry.resolve(str(host["device_uuid"])).get("readiness") or {}
            )
            readiness.update({
                "status": report["status"],
                "connectivity": "ready",
                "prerequisites": "ready",
                "source_probe": "ready",
                "selected_source": probe["selected_source"],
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
                "clock_lock": "ready" if approve_sudo else "unlocked_accepted",
                "ptp": ptp_qualification,
                "rt_kernel": bool(probe["capabilities"].get("rt_kernel")),
                "smoke": {"single_process": "ready", "distributed": "ready", "load": True},
                "smoke_evidence": {
                    item["topology"]: item.get("evidence") for item in smoke_result["topologies"]
                },
                "report": str(path.relative_to(self.repo)),
            })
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
