"""Argument parsing and public command surface for ``python -m labctl``."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import signal
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any

from . import __version__
from .api import DashboardClient, validate_benchmark_registration
from .custom_app import prepare_custom_run
from .deploy import deployment_content_identity
from .errors import HostNotFound, LabctlError, ValidationError
from .registry import DeviceOperationLease, HostRegistry, device_operation_keys
from .request_schema import (
    BENCHMARK_DEFAULT_SAMPLES,
    BENCHMARK_WAIT_DEFAULT_POLL,
    BENCHMARK_WAIT_DEFAULT_TIMEOUT,
    application_contract,
    application_support_contract,
    canonicalize_run_request,
    validate_benchmark_label,
    validate_benchmark_wait,
    validate_run_request,
)
from .ssh import OpenSSH, SSHOptions
from .teardown import teardown_target
from .source_validation import (
    clear_lifecycle_physical_invalidation,
    current_validated_sources,
    derive_qualification_scope,
    invalidate_physical_validation,
    restore_lifecycle_physical_validation,
)
from .util import print_payload
from .v4l2 import DEFAULT_V4L2_MODE, recorded_capture_device
from .workflow import LabWorkflow, REGISTERED_TARGET_LEASE_TIMEOUT_SECONDS


def _repo_default() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[1]


def _add_apply(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--apply",
        action="store_true",
        help="perform target/local mutations (without this flag the command is a dry-run)",
    )


def _add_unmarked_takeover(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--approve-unmarked-takeover", action="store_true",
        help=("one-time approval to stop/remove colliding pre-ownership-marker application "
              "units or containers after the device owner verifies they belong to this lab"),
    )


def _add_clock_file_takeover(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--approve-clock-file-takeover", action="store_true",
        help=("one-time approval to replace an unmarked determinism-clocks.service or "
              "/usr/local/libexec/determinism-lab/lock_gpu_clocks.sh after the device owner "
              "verifies it belongs to this lab"),
    )


def _add_target_root_takeover(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--approve-target-root-takeover", action="store_true",
        help=("one-time approval to adopt a nonempty ~/determinism-lab directory that has no "
              "valid deployment-root ownership marker"),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="labctl",
        description="Cross-platform controller for the Holoscan Determinism Lab",
    )
    parser.add_argument("--version", action="version", version=f"labctl {__version__}")
    parser.add_argument("--repo", type=pathlib.Path, default=_repo_default())
    parser.add_argument("--registry", type=pathlib.Path)
    parser.add_argument("--dashboard-url", default="http://127.0.0.1:8000")
    parser.add_argument("--session-token", default=os.environ.get("DETERMINISM_LAB_SESSION_TOKEN"))
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--ssh-config", type=pathlib.Path)
    parser.add_argument("--identity", type=pathlib.Path)
    parser.add_argument("--port", type=int)
    parser.add_argument("--proxy-jump")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="check controller or target prerequisites")
    doctor_sub = doctor.add_subparsers(dest="doctor_scope", required=True)
    doctor_sub.add_parser("controller")
    target_doctor = doctor_sub.add_parser("target")
    target_doctor.add_argument("host")

    dashboard = sub.add_parser("dashboard", help="run the local, offline dashboard")
    dashboard.add_argument("--http-port", type=int, default=8000)
    dashboard.add_argument("--hosts", default="")

    hosts = sub.add_parser("host", help="manage the local host registry")
    host_sub = hosts.add_subparsers(dest="host_action", required=True)
    host_sub.add_parser("list")
    add = host_sub.add_parser("add")
    add.add_argument("alias")
    add.add_argument("--name", required=True)
    add.add_argument("--family", default="auto")
    add.add_argument(
        "--source", choices=("auto", "hsb", "v4l2", "usb", "synthetic"), default="auto",
        help="preferred input source (usb is a legacy alias for v4l2)",
    )
    _add_apply(add)
    remove = host_sub.add_parser("remove")
    remove.add_argument("host")
    _add_apply(remove)

    probe = sub.add_parser("probe", help="probe one requested source or use safe auto selection")
    probe.add_argument("host", help="registry ID/UUID/name/alias, or an SSH target")
    probe.add_argument(
        "--source", choices=("auto", "hsb", "v4l2", "synthetic"), default="auto",
        help="auto probes HSB then V4L2; an explicit source never falls back",
    )
    probe.add_argument(
        "--video-device", help="explicit /dev/videoN when more than one node enumerates modes")
    probe.add_argument("--video-format", help="exact V4L2 FOURCC to verify, e.g. MJPG")
    probe.add_argument("--video-width", type=int, help="exact V4L2 width to verify")
    probe.add_argument("--video-height", type=int, help="exact V4L2 height to verify")
    probe.add_argument("--video-fps", type=float, help="exact discrete V4L2 fps to verify")
    probe.add_argument("--record", action="store_true", help="record capability/source in registry")
    _add_apply(probe)

    deploy = sub.add_parser("deploy", help="stream the complete checksummed source manifest")
    deploy.add_argument("host")
    _add_target_root_takeover(deploy)
    _add_apply(deploy)

    image = sub.add_parser("build-image", help="build the target Hololink container image")
    image.add_argument("host")
    image.add_argument("--gpu-mode", choices=("igpu", "dgpu"), required=True)
    image.add_argument("--cuda-arch", help="target compute capability, e.g. 110, 120, or 121")
    image.add_argument("--allow-network", action="store_true")
    image.add_argument("--approve-image-replace", action="store_true")
    image.add_argument("--force", action="store_true")
    _add_unmarked_takeover(image)
    _add_apply(image)

    apps = sub.add_parser("build-apps", help="configure and build both application topologies")
    apps.add_argument("host")
    apps.add_argument("--jobs", type=int, default=6)
    apps.add_argument("--hololink", choices=("auto", "on", "off"), default="auto")
    apps.add_argument("--cuda-arch", help="explicit CMake CUDA architecture for an unknown host")
    _add_unmarked_takeover(apps)
    _add_apply(apps)

    engines = sub.add_parser("build-engines", help="build both approved DA3 TensorRT engines")
    engines.add_argument("host")
    engines.add_argument("--gpu-target", required=True)
    engines.add_argument("--allow-network", action="store_true")
    engines.add_argument("--force", action="store_true")
    _add_unmarked_takeover(engines)
    _add_apply(engines)

    smoke = sub.add_parser("smoke", help="test synthetic input in both topologies")
    smoke.add_argument("host")
    smoke.add_argument("--host-id", type=int)
    smoke.add_argument("--device-uuid", help="required when HOST is not registered")
    smoke.add_argument("--frames", type=int, default=180)
    smoke.add_argument("--load", action="store_true", help="also verify the DA3 AI path")
    smoke.add_argument("--image-id", help="immutable image ID for an unregistered target")
    smoke.add_argument("--deployment-manifest-sha256",
                       help="deployed CONTENT_MANIFEST_SHA256 for an unregistered target")
    smoke.add_argument("--engine", help="verified /work/models engine path for --load")
    smoke.add_argument("--engine-sha256", help="verified engine digest for --load")
    smoke.add_argument("--single-binary-sha256", help="just-built single-process executable digest")
    smoke.add_argument("--distributed-binary-sha256",
                       help="just-built distributed executable digest")
    smoke.add_argument("--greenctx-total-sms", type=int,
                       help="owner-reviewed total SMs for application-level K3 validation")
    smoke.add_argument("--greenctx-critical-sms", type=int,
                       help="critical-side SMs for application-level K3 validation")
    _add_unmarked_takeover(smoke)
    _add_apply(smoke)

    onboard = sub.add_parser("onboard", help="idempotently bring a registered device to readiness")
    onboard.add_argument("host")
    onboard.add_argument("--name", help="register this SSH target when it is not yet known")
    onboard.add_argument("--family", default="auto")
    onboard.add_argument(
        "--source", choices=("auto", "hsb", "v4l2", "synthetic"),
        help="requested source; default reuses saved intent or auto on a new target",
    )
    onboard.add_argument("--gpu-mode", choices=("auto", "igpu", "dgpu"), default="auto")
    onboard.add_argument("--gpu-target", help="engine filename architecture label")
    onboard.add_argument("--hololink", choices=("auto", "on", "off"), default="auto")
    onboard.add_argument("--cuda-arch", help="explicit CMake CUDA architecture for an unknown host")
    onboard.add_argument("--allow-network", action="store_true")
    onboard.add_argument("--approve-image-replace", action="store_true")
    clock_policy = onboard.add_mutually_exclusive_group()
    clock_policy.add_argument("--approve-sudo", action="store_true")
    clock_policy.add_argument("--allow-unlocked", action="store_true")
    onboard.add_argument("--rebuild-image", action="store_true")
    onboard.add_argument("--rebuild-engines", action="store_true")
    _add_unmarked_takeover(onboard)
    _add_clock_file_takeover(onboard)
    _add_target_root_takeover(onboard)
    _add_apply(onboard)

    repair = sub.add_parser(
        "repair", help="inspect and restore stale runtime dependencies on a registered target")
    repair.add_argument("host")
    repair.add_argument("--allow-network", action="store_true")
    repair.add_argument("--approve-image-replace", action="store_true")
    _add_unmarked_takeover(repair)
    _add_target_root_takeover(repair)
    _add_apply(repair)

    teardown = sub.add_parser("teardown", help="preview or remove lab-owned target resources")
    teardown.add_argument("host")
    teardown.add_argument("--remove-builds", action="store_true")
    teardown.add_argument("--remove-engines", action="store_true")
    teardown.add_argument("--remove-image", action="store_true")
    teardown.add_argument("--remove-clock-service", action="store_true")
    teardown.add_argument("--remove-deployment", action="store_true")
    teardown.add_argument("--approve-sudo", action="store_true")
    _add_apply(teardown)

    custom = sub.add_parser(
        "custom-app", help="run an approved observe-only custom application"
    )
    custom_sub = custom.add_subparsers(dest="custom_app_action", required=True)
    custom_run = custom_sub.add_parser(
        "run", help="run a finite app already built in a Git workspace on the target"
    )
    custom_run.add_argument("host", help="registered target name, alias, ID, or device UUID")
    custom_run.add_argument("--config", type=pathlib.Path, required=True)
    custom_run.add_argument(
        "--config-sha256", required=True,
        help="exact SHA-256 printed by scripts/run_instrumented_app.py prepare",
    )
    custom_run.add_argument(
        "--remote-workspace", required=True,
        help="Git workspace relative to the target user's home, for example apps/my-app",
    )
    custom_run.add_argument(
        "--executable", required=True,
        help="executable wrapper/binary relative to the remote workspace",
    )
    custom_run.add_argument(
        "--source", choices=("synthetic",), default="synthetic",
        help="phase-1 typed custom runs are synthetic-only",
    )
    custom_run.add_argument("--samples", type=int, default=300)
    custom_run.add_argument("--sample-start", type=int, default=0)
    custom_run.add_argument("--timeout", type=int, default=3600)
    custom_run.add_argument(
        "--approve-request-sha256",
        help="exact approval digest printed by the dry-run for these config/argv/target inputs",
    )
    _add_unmarked_takeover(custom_run)
    _add_apply(custom_run)
    custom_run.add_argument(
        "arguments", nargs="*",
        help="typed application argv after `--` (required when an item begins with '-')",
    )

    benchmark = sub.add_parser("benchmark", help="route benchmark actions to the local dashboard")
    benchmark_sub = benchmark.add_subparsers(dest="benchmark_action", required=True)
    register = benchmark_sub.add_parser("register")
    register.add_argument("host")
    config_group = register.add_mutually_exclusive_group(required=True)
    config_group.add_argument("--config", help="inline JSON object")
    config_group.add_argument("--config-file", type=pathlib.Path)
    register.add_argument("--label", default="")
    register.add_argument("--repeats", type=int, default=1, help="repeat count (1..20)")
    register.add_argument("--samples", type=int, default=BENCHMARK_DEFAULT_SAMPLES,
                          help="fixed sample count (100..50000)")
    register.add_argument(
        "--graphics-state", choices=("enabled", "disabled"),
        help="compatibility alias; must match config.graphical_desktop",
    )
    _add_apply(register)
    run = benchmark_sub.add_parser("run")
    run_selector = run.add_mutually_exclusive_group()
    run_selector.add_argument("--host")
    run_selector.add_argument("--experiment-id", type=int, action="append")
    _add_apply(run)
    status = benchmark_sub.add_parser(
        "status", help="read bounded asynchronous queue progress from the local dashboard"
    )
    status.add_argument("--host")
    wait = benchmark_sub.add_parser(
        "wait", help="wait for the asynchronous benchmark queue to become inactive"
    )
    wait.add_argument("--host")
    wait.add_argument(
        "--timeout", type=float, default=BENCHMARK_WAIT_DEFAULT_TIMEOUT,
        help="maximum wait in seconds (1..86400; default: 3600)",
    )
    wait.add_argument(
        "--poll", type=float, default=BENCHMARK_WAIT_DEFAULT_POLL,
        help="status poll interval in seconds (0.1..60; default: 2)",
    )
    graphics = benchmark_sub.add_parser(
        "graphics", help="explicit GDM recovery/maintenance outside a run"
    )
    graphics.add_argument("host")
    graphics_state = graphics.add_mutually_exclusive_group(required=True)
    graphics_state.add_argument(
        "--enable", dest="graphics_enabled", action="store_true",
        help="start the target display manager",
    )
    graphics_state.add_argument(
        "--disable", dest="graphics_enabled", action="store_false",
        help="stop the target display manager for a compute-only measurement",
    )
    _add_apply(graphics)
    validate_source = benchmark_sub.add_parser(
        "validate-source",
        help="validate one physical baseline experiment per topology into readiness",
    )
    validate_source.add_argument("host")
    validate_source.add_argument(
        "--source", choices=("hsb", "v4l2"),
        help="validate this detected source even when another source is currently selected",
    )
    validate_source.add_argument(
        "--experiment-id", type=int, action="append", required=True,
        help="repeat exactly twice: single-process and distributed experiment IDs",
    )
    _add_apply(validate_source)
    export = benchmark_sub.add_parser("export")
    export.add_argument("--host")
    export.add_argument("--output", type=pathlib.Path)
    return parser


def _resolve_or_target(registry: HostRegistry, value: str) -> tuple[str, dict[str, Any] | None]:
    try:
        host = registry.resolve(value)
    except HostNotFound:
        return value, None
    return str(host["alias"]), host


def _load_config(args: argparse.Namespace) -> dict[str, Any]:
    # json.loads detects UTF-8/16/32 BOMs on bytes. That keeps PowerShell 5.1 Out-File and modern
    # UTF-8 editors portable without accepting locale-dependent legacy encodings.
    raw = args.config if args.config is not None else args.config_file.read_bytes()
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValidationError(f"benchmark config is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ValidationError("benchmark config must be a JSON object")
    return value


def _validate_benchmark_config(
    repo: pathlib.Path, config: dict[str, Any], host: dict[str, Any]
) -> dict[str, Any]:
    """Validate the preview with the exact schema used by the dashboard apply path."""
    catalog_path = repo / "catalog/catalog.json"
    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        applications = catalog["applications"]
        application_topologies, legacy_application_ids = application_contract(
            applications, catalog["default_application_id"])
        application_support = application_support_contract(applications)
        ai_models = [
            model["id"]
            for workload in catalog["workloads"]
            if workload.get("kind") == "gpu-antagonist"
            for model in workload.get("models", [])
        ]
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise ValidationError(f"cannot validate benchmark config from {catalog_path}: {exc}") from exc
    normalized = canonicalize_run_request(config)
    error = validate_run_request(
        normalized,
        application_topologies=application_topologies,
        legacy_application_ids=legacy_application_ids,
        application_support=application_support,
        ai_models=ai_models,
        default_source=str(host.get("source") or "roce"),
    )
    if error:
        raise ValidationError(error)
    return normalized


def _restore_unchanged_physical_validation(
    readiness: dict[str, Any], action: str, pending_lifecycle: dict[str, Any],
) -> None:
    """Reactivate only pointers captured by this exact verified no-op attempt."""
    if pending_lifecycle.get("pending_action") != action:
        return
    snapshot = pending_lifecycle.get("pending_validation_restore") or {}
    expected_reason = (
        f"standalone {action} started; successful completion was not yet recorded"
    )
    if not isinstance(snapshot, dict) or snapshot.get("reason") != expected_reason:
        return
    restore_lifecycle_physical_validation(
        readiness, snapshot,
    )


def _record_lifecycle_readiness(
    registry: HostRegistry,
    workflow: LabWorkflow,
    host: dict[str, Any],
    action: str,
    result: dict[str, Any],
    *,
    load: bool = False,
) -> dict[str, Any]:
    """Compose successful standalone lifecycle commands into one current readiness graph."""
    device_uuid = str(host["device_uuid"])
    now = datetime.now(timezone.utc).isoformat()

    def stale_smoke(readiness: dict[str, Any], reason: str) -> None:
        readiness["smoke"] = {
            "single_process": "stale", "distributed": "stale", "load": "stale",
            "reason": reason,
        }
        readiness.pop("smoke_evidence", None)

    def stale_applications(readiness: dict[str, Any], reason: str) -> None:
        readiness["applications"] = {
            "single_process": "stale", "distributed": "stale", "reason": reason,
        }
        readiness["distributed_built"] = False
        readiness.pop("application_identities", None)

    def stale_engines(readiness: dict[str, Any], reason: str) -> None:
        readiness["engines"] = {
            "DA3-SMALL": "stale", "DA3-BASE": "stale", "reason": reason,
        }
        readiness.pop("engine_identities", None)
        readiness.pop("engine_paths", None)

    def mark_incomplete(readiness: dict[str, Any], reason: str) -> bool:
        readiness["status"] = "needs_setup"
        readiness["stale_reason"] = reason
        return False

    def mutate(readiness: dict[str, Any]) -> bool | None:
        lifecycle = dict(readiness.get("lifecycle") or {})
        pending_lifecycle = dict(lifecycle)
        pending_matches = lifecycle.get("pending_action") == action
        lifecycle.update({"last_action": action, "updated_at": now})
        if pending_matches:
            lifecycle.pop("pending_action", None)
            lifecycle.pop("pending_started_at", None)
            lifecycle.pop("pending_validation_restore", None)
        readiness["lifecycle"] = lifecycle

        def finish(value: bool | None) -> bool | None:
            if pending_matches:
                clear_lifecycle_physical_invalidation(
                    readiness,
                    pending_lifecycle.get("pending_validation_restore") or {},
                )
            return value

        family = str(host.get("family") or "unknown")
        if family in {"", "auto"}:
            family = "unknown"
        readiness["family"] = family
        readiness["platform_qualification"] = workflow.platform_qualification(family)

        if action == "deploy":
            readiness["deployment"] = "ready"
            readiness["deployment_identity"] = {
                key: result.get(key) for key in (
                    "manifest_sha256", "content_manifest_sha256", "git_revision", "git_dirty",
                )
            }
            stale_applications(readiness, "deployment changed")
            stale_smoke(readiness, "deployment changed")
            invalidate_physical_validation(readiness, "deployment changed")
            return finish(mark_incomplete(
                readiness, "applications and smoke must match the deployment",
            ))

        if action == "build-image":
            new_identity = dict(result.get("identity") or {})
            old_identity = dict(readiness.get("image_identity") or {})
            changed = result.get("status") == "built" or old_identity != new_identity
            readiness["image"] = "ready"
            readiness["image_identity"] = new_identity
            readiness["image_mode"] = result.get("gpu_mode") or new_identity.get("gpu_mode")
            readiness["cuda_arch"] = result.get("cuda_arch") or new_identity.get("cuda_arch")
            if changed:
                stale_applications(readiness, "container image changed")
                stale_engines(readiness, "container image changed")
                stale_smoke(readiness, "container image changed")
                invalidate_physical_validation(readiness, "container image changed")
                return finish(mark_incomplete(
                    readiness, "applications, engines, and smoke must match the image",
                ))
            _restore_unchanged_physical_validation(
                readiness, action, pending_lifecycle,
            )
            return finish(None)

        if action == "build-apps":
            readiness["applications"] = {
                "single_process": "ready", "distributed": "ready",
            }
            readiness["distributed_built"] = True
            readiness["application_identities"] = dict(result.get("identities") or {})
            readiness["have_hololink"] = bool(result.get("have_hololink"))
            readiness["cuda_arch"] = result.get("cuda_arch")
            stale_smoke(readiness, "application binaries changed")
            invalidate_physical_validation(readiness, "application binaries changed")
            return finish(mark_incomplete(
                readiness, "smoke must match the application binaries",
            ))

        if action == "build-engines":
            new_identities = dict(result.get("identities") or {})
            old_identities = dict(readiness.get("engine_identities") or {})
            changed = result.get("status") == "built" or old_identities != new_identities
            target = str(result.get("gpu_target") or "")
            readiness["engines"] = {"DA3-SMALL": "ready", "DA3-BASE": "ready"}
            readiness["engine_identities"] = new_identities
            readiness["engine_target"] = target
            readiness["engine_paths"] = {
                model: str((new_identities.get(model) or {}).get("path") or "")
                for model in ("DA3-SMALL", "DA3-BASE")
            }
            if changed:
                stale_smoke(readiness, "engine artifacts changed")
                invalidate_physical_validation(readiness, "engine artifacts changed")
                return finish(mark_incomplete(
                    readiness, "smoke must match the engine artifacts",
                ))
            _restore_unchanged_physical_validation(
                readiness, action, pending_lifecycle,
            )
            return finish(None)

        if action == "smoke":
            evidence = {
                str(item.get("topology")): dict(item.get("evidence") or {})
                for item in result.get("topologies", []) if isinstance(item, dict)
            }
            readiness["smoke"] = {
                "single_process": "ready" if "single_process" in evidence else "missing",
                "distributed": "ready" if "distributed" in evidence else "missing",
                "load": bool(load),
            }
            readiness["smoke_evidence"] = evidence
            source_evidence = dict(readiness.get("source_evidence") or {})
            source_evidence["synthetic"] = {"smoke_status": "ready"}
            readiness["source_evidence"] = source_evidence
            source_clean = bool(evidence) and all(
                item.get("git_dirty") is False for item in evidence.values()
            )
            readiness["source_clean"] = "ready" if source_clean else "dirty_experimental"
            deployment = readiness.get("deployment_identity") or {}
            image = readiness.get("image_identity") or {}
            apps = readiness.get("application_identities") or {}
            engines = readiness.get("engine_identities") or {}
            complete = (
                bool(deployment.get("content_manifest_sha256"))
                and bool(image.get("image_id"))
                and all(apps.get(key) for key in ("single_process", "distributed"))
                and all((engines.get(model) or {}).get("engine_sha256")
                        for model in ("DA3-SMALL", "DA3-BASE"))
                and set(evidence) == {"single_process", "distributed"}
                and bool(load)
                and readiness.get("source_probe") in {"completed", "ready"}
            )
            if not complete:
                return finish(mark_incomplete(
                    readiness,
                    "full load smoke and all current lifecycle identities are required",
                ))
            readiness.pop("stale_reason", None)
            readiness["qualification_scope"] = derive_qualification_scope(readiness)
            readiness["status"] = (
                "ready"
                if readiness.get("platform_qualification") == "qualified"
                and readiness.get("clock_lock") == "ready" and source_clean
                else "experimental"
            )
            return finish(True)

        raise AssertionError(action)

    return registry.mutate_readiness(device_uuid, mutate)


class _StopRequested(Exception):
    """A stop signal arrived while this process was supervising a foreground child."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


def _run_supervised(command: list[str], *, cwd: pathlib.Path, env: dict[str, str],
                    grace_seconds: float = 15.0) -> int:
    """Run a foreground child and never leave it behind when this process is asked to stop.

    Python's default SIGTERM disposition ends only this wrapper, so a service manager, script, or
    agent that stops `labctl dashboard` would otherwise leave the server holding the HTTP port,
    its SSH readers, and the single-dashboard lease, which makes the next start fail for a
    dashboard nobody can see. Ctrl-C hides that because the terminal signals the whole foreground
    process group rather than this process alone.
    """
    def request_stop(signum: int, _frame: Any) -> None:
        raise _StopRequested(signum)

    # Install the handlers before spawning, so a stop that arrives during startup cannot end this
    # process by its default disposition and leave the new child behind.
    installed: dict[int, Any] = {}
    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        with contextlib.suppress(OSError, ValueError):
            installed[signum] = signal.signal(signum, request_stop)
    child: subprocess.Popen[bytes] | None = None
    try:
        child = subprocess.Popen(command, cwd=cwd, env=env)
        return child.wait()
    except (_StopRequested, KeyboardInterrupt) as stop:
        # Ask the child to shut down, then insist. Report the conventional signalled status so a
        # supervisor sees the same outcome it would from a single process.
        if child is not None:
            child.terminate()
            try:
                child.wait(timeout=grace_seconds)
            except (subprocess.TimeoutExpired, _StopRequested, KeyboardInterrupt):
                child.kill()
                child.wait()
        if isinstance(stop, KeyboardInterrupt):
            raise
        return 128 + stop.signum
    finally:
        for signum, handler in installed.items():
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signum, handler)
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo = args.repo.resolve()
    registry_path = (args.registry or repo / "dashboard/registry.json").resolve()
    registry = HostRegistry(registry_path)
    ssh = OpenSSH(SSHOptions(
        config_file=args.ssh_config,
        identity_file=args.identity,
        port=args.port,
        proxy_jump=args.proxy_jump,
    ))
    workflow = LabWorkflow(repo, ssh, registry)

    def resolved_hostname(target: str) -> str:
        return ssh.resolved_config(target).get("hostname", target)

    try:
        result: Any
        if args.command == "benchmark" and args.benchmark_action == "register":
            args.repeats, args.samples = validate_benchmark_registration(
                args.repeats, args.samples)
            args.label = validate_benchmark_label(args.label)
        if args.command == "benchmark" and args.benchmark_action == "wait":
            args.timeout, args.poll = validate_benchmark_wait(args.timeout, args.poll)
        if args.command == "doctor":
            if args.doctor_scope == "controller":
                result = workflow.doctor_controller()
            else:
                target, host = _resolve_or_target(registry, args.host)
                result = workflow.doctor_target(
                    target,
                    target_fingerprint_sha256=(
                        str((host or {}).get("target_fingerprint_sha256") or "") or None
                    ),
                )
            print_payload(result, as_json=args.json)
            return 0 if result["ok"] else 1

        if args.command == "dashboard":
            server = repo / "dashboard/server/server.py"
            command = [
                sys.executable, str(server), "--http-port", str(args.http_port),
                "--registry", str(registry_path),
            ]
            if args.hosts:
                command.extend(["--hosts", args.hosts])
            if args.ssh_config is not None:
                command.extend(["--ssh-config", str(args.ssh_config.resolve())])
            if args.identity is not None:
                command.extend(["--identity", str(args.identity.resolve())])
            if args.port is not None:
                command.extend(["--ssh-port", str(args.port)])
            if args.proxy_jump is not None:
                command.extend(["--proxy-jump", args.proxy_jump])
            # platform_profile is imported before server.main() constructs BENCH. Seed the same
            # resolved registry into that import-time phase as well as the explicit server arg so
            # legacy result/queue identity migration can never consult the default registry.
            dashboard_env = os.environ.copy()
            # The test bypass disables Host/Origin/token checks. Never let a developer shell's
            # environment silently carry that bypass into the public dashboard command.
            dashboard_env.pop("DETERMINISM_LAB_TEST_MODE", None)
            dashboard_env["DETERMINISM_LAB_REGISTRY"] = str(registry_path)
            return _run_supervised(command, cwd=server.parent, env=dashboard_env)

        if args.command == "host":
            if args.host_action == "list":
                result = registry.list()
            elif args.host_action == "add":
                if args.apply:
                    result = registry.add(alias=args.alias, name=args.name, family=args.family,
                                          source=args.source,
                                          resolve_address=resolved_hostname)
                else:
                    result = registry.preview_add(
                        alias=args.alias, name=args.name, family=args.family, source=args.source)
            else:
                existing = registry.resolve(args.host)
                result = registry.remove(args.host) if args.apply else {
                    "status": "dry_run", "would_remove": existing, "applied": False}
            print_payload(result, as_json=args.json)
            return 0

        if args.command == "probe":
            target, host = _resolve_or_target(registry, args.host)
            explicit_mode = (
                args.video_format, args.video_width, args.video_height, args.video_fps,
            )
            if any(value is not None for value in explicit_mode) \
                    and not all(value is not None for value in explicit_mode):
                raise ValidationError(
                    "--video-format, --video-width, --video-height, and --video-fps "
                    "must be supplied together"
                )
            video = {
                "device": str((host or {}).get("video_device")
                              or DEFAULT_V4L2_MODE["device"]),
                "fourcc": str((host or {}).get("video_format")
                              or DEFAULT_V4L2_MODE["fourcc"]),
                "width": (host or {}).get("video_width", DEFAULT_V4L2_MODE["width"]),
                "height": (host or {}).get("video_height", DEFAULT_V4L2_MODE["height"]),
                "fps": (host or {}).get("video_fps", DEFAULT_V4L2_MODE["fps"]),
            }
            device_origin = (
                "explicit" if args.video_device is not None
                else "saved" if recorded_capture_device(
                    (host or {}).get("video_device"), (host or {}).get("readiness"))
                else "default"
            )
            if args.video_device is not None:
                video["device"] = args.video_device
            if all(value is not None for value in explicit_mode):
                video.update({
                    "fourcc": args.video_format,
                    "width": args.video_width,
                    "height": args.video_height,
                    "fps": args.video_fps,
                })
            result = workflow.probe(
                target,
                target_fingerprint_sha256=(
                    str((host or {}).get("target_fingerprint_sha256") or "") or None
                ),
                requested_source=args.source,
                video_device=video["device"], video_format=video["fourcc"],
                video_width=video["width"], video_height=video["height"],
                video_fps=video["fps"],
                video_device_origin=device_origin,
            )
            if args.record:
                if host is None:
                    raise ValidationError("--record requires a registered host")
                if not args.apply:
                    result["record"] = "dry_run"
                else:
                    result["registry"] = registry.set_probe(str(host["device_uuid"]), result)
            print_payload(result, as_json=args.json)
            return 0

        if args.command in {"deploy", "build-image", "build-apps", "build-engines", "smoke"}:
            target, host = _resolve_or_target(registry, args.host)
            if args.apply and host is None:
                raise ValidationError(
                    "applied target lifecycle commands require a registered host; run "
                    "`labctl host add ... --apply` and onboard it first"
                )
            fingerprint = str((host or {}).get("target_fingerprint_sha256") or "") or None
            if args.apply and fingerprint is None:
                raise ValidationError(
                    "registered device has no bound target fingerprint; run `labctl onboard`"
                )
            operation_lease = (
                DeviceOperationLease(registry.path, device_operation_keys(host), timeout=0.25)
                if args.apply and host is not None else contextlib.nullcontext()
            )
            # Hold one outer lease through both the target mutation and its readiness commit. The
            # workflow's inner lease is deliberately reentrant for this owner. No second process
            # can publish a newer pending operation between those two halves.
            with operation_lease:
                if args.command == "deploy":
                    result = workflow.deploy(
                        target, apply=args.apply,
                        approve_target_root_takeover=args.approve_target_root_takeover,
                        target_fingerprint_sha256=fingerprint)
                elif args.command == "build-image":
                    result = workflow.build_image(
                        target, apply=args.apply, allow_network=args.allow_network,
                        approve_replace=args.approve_image_replace, gpu_mode=args.gpu_mode,
                        cuda_arch=workflow.image_cuda_arch(
                            str((host or {}).get("family", "")), args.cuda_arch
                        ),
                        force=args.force,
                        approve_unmarked_takeover=args.approve_unmarked_takeover,
                        target_fingerprint_sha256=fingerprint,
                    )
                elif args.command == "build-apps":
                    have_hololink, cuda_arch = workflow.application_build_options(
                        str((host or {}).get("family", "")), args.hololink, args.cuda_arch
                    )
                    result = workflow.build_apps(
                        target, apply=args.apply, jobs=args.jobs,
                        have_hololink=have_hololink, cuda_arch=cuda_arch,
                        approve_unmarked_takeover=args.approve_unmarked_takeover,
                        target_fingerprint_sha256=fingerprint,
                    )
                elif args.command == "build-engines":
                    result = workflow.build_engines(
                        target, apply=args.apply, allow_network=args.allow_network,
                        gpu_target=args.gpu_target, force=args.force,
                        approve_unmarked_takeover=args.approve_unmarked_takeover,
                        target_fingerprint_sha256=fingerprint,
                    )
                else:
                    host_id = (args.host_id if args.host_id is not None
                               else (int(host["host_id"]) if host else None))
                    if host_id is None:
                        raise ValidationError("smoke needs a registered host or --host-id")
                    device_uuid = args.device_uuid or (
                        str(host["device_uuid"]) if host else None
                    )
                    if device_uuid is None:
                        raise ValidationError(
                            "smoke on an unregistered target also needs --device-uuid"
                        )
                    readiness = dict((host or {}).get("readiness") or {})
                    image_id = args.image_id or str(
                        (readiness.get("image_identity") or {}).get("image_id") or ""
                    )
                    deployment_hash = args.deployment_manifest_sha256 or str(
                        (readiness.get("deployment_identity") or {}).get(
                            "content_manifest_sha256"
                        ) or ""
                    )
                    default_engine = (
                        (readiness.get("engine_identities") or {}).get("DA3-BASE") or {}
                    )
                    default_binaries = readiness.get("application_identities") or {}
                    result = workflow.smoke(
                        target, host_id=host_id, apply=args.apply,
                        device_uuid=device_uuid, frames=args.frames,
                        approve_unmarked_takeover=args.approve_unmarked_takeover,
                        target_fingerprint_sha256=(
                            str((host or {}).get("target_fingerprint_sha256") or "") or None
                        ),
                        load=args.load, image_id=image_id,
                        deployment_manifest_sha256=deployment_hash,
                        engine_path=args.engine or default_engine.get("path"),
                        engine_sha256=(args.engine_sha256
                                       or default_engine.get("engine_sha256")),
                        binary_identities={
                            "single_process": (args.single_binary_sha256
                                               or default_binaries.get("single_process")),
                            "distributed": (args.distributed_binary_sha256
                                            or default_binaries.get("distributed")),
                        },
                        clock_attestation=(readiness.get("clock_lock_attestation") or {}),
                        greenctx_total_sms=args.greenctx_total_sms,
                        greenctx_critical_sms=args.greenctx_critical_sms,
                    )
                if host is not None and args.apply:
                    updated = _record_lifecycle_readiness(
                        registry, workflow, host, args.command, result,
                        load=bool(getattr(args, "load", False)),
                    )
                    result["registered_readiness"] = {
                        "device_uuid": updated["device_uuid"],
                        "status": (updated.get("readiness") or {}).get("status"),
                        "last_action": (
                            (updated.get("readiness") or {}).get("lifecycle") or {}
                        ).get("last_action"),
                    }
            print_payload(result, as_json=args.json)
            return 0

        if args.command == "repair":
            host = registry.resolve(args.host)
            with DeviceOperationLease(
                    registry.path, device_operation_keys(host),
                    timeout=REGISTERED_TARGET_LEASE_TIMEOUT_SECONDS):
                result = workflow.repair(
                    host, apply=args.apply, allow_network=args.allow_network,
                    approve_image_replace=args.approve_image_replace,
                    approve_unmarked_takeover=args.approve_unmarked_takeover,
                    approve_target_root_takeover=args.approve_target_root_takeover,
                )
                if args.apply:
                    steps = result["steps"]
                    device_uuid = str(host["device_uuid"])
                    now = datetime.now(timezone.utc).isoformat()

                    def repaired(readiness):
                        decisions = dict(result.get("decisions") or {})
                        runtime_changed = any(
                            decisions.get(component) != "reuse"
                            for component in ("deployment", "image", "applications", "engines")
                        )
                        deployment = steps.get("deploy")
                        if deployment:
                            readiness["deployment"] = "ready"
                            readiness["deployment_identity"] = {
                                key: deployment.get(key) for key in (
                                    "manifest_sha256", "content_manifest_sha256",
                                    "git_revision", "git_dirty")
                            }
                        readiness["image"] = "ready"
                        readiness["image_identity"] = dict(
                            (steps.get("image") or {}).get("identity") or {})
                        build_profile = dict(result.get("build_profile") or {})
                        readiness["image_mode"] = build_profile.get("gpu_mode")
                        readiness["engine_target"] = build_profile.get("engine_target")
                        readiness["have_hololink"] = build_profile.get("hololink")
                        readiness["cuda_arch"] = build_profile.get("cuda_arch")
                        readiness["applications"] = {
                            "single_process": "ready", "distributed": "ready"}
                        readiness["application_identities"] = dict(
                            (steps.get("applications") or {}).get("identities") or {})
                        readiness["distributed_built"] = True
                        readiness["engines"] = {
                            "DA3-SMALL": "ready", "DA3-BASE": "ready"}
                        readiness["engine_identities"] = dict(
                            (steps.get("engines") or {}).get("identities") or {})
                        readiness["engine_paths"] = {
                            model: str((readiness["engine_identities"].get(model) or {}).get(
                                "path") or "")
                            for model in ("DA3-SMALL", "DA3-BASE")
                        }
                        evidence = {
                            str(item.get("topology")): dict(item.get("evidence") or {})
                            for item in (steps.get("smoke") or {}).get("topologies", [])
                            if isinstance(item, dict)
                        }
                        readiness["smoke"] = {
                            "single_process": "ready", "distributed": "ready", "load": True}
                        readiness["smoke_evidence"] = evidence
                        source_evidence = dict(readiness.get("source_evidence") or {})
                        source_evidence["synthetic"] = {"smoke_status": "ready"}
                        readiness["source_evidence"] = source_evidence
                        readiness["source_clean"] = (
                            "ready" if evidence and all(
                                item.get("git_dirty") is False for item in evidence.values())
                            else "dirty_experimental")
                        if runtime_changed:
                            invalidate_physical_validation(
                                readiness,
                                "runtime artifacts were restored; rerun physical-source "
                                "qualification before comparison",
                            )
                        else:
                            restore_lifecycle_physical_validation(
                                readiness,
                                result.get("pending_validation_restore") or {},
                            )
                        clear_lifecycle_physical_invalidation(
                            readiness,
                            result.get("pending_validation_restore") or {},
                        )
                        readiness["qualification_scope"] = derive_qualification_scope(readiness)
                        readiness["validated_sources"] = current_validated_sources(readiness)
                        readiness["status"] = (
                            "ready" if readiness.get("platform_qualification") == "qualified"
                            and readiness.get("clock_lock") == "ready"
                            and readiness["source_clean"] == "ready" else "experimental")
                        lifecycle = dict(readiness.get("lifecycle") or {})
                        lifecycle.update({"last_action": "repair", "updated_at": now})
                        lifecycle.pop("pending_action", None)
                        lifecycle.pop("pending_started_at", None)
                        lifecycle.pop("pending_validation_restore", None)
                        readiness["lifecycle"] = lifecycle
                        readiness.pop("runtime_integrity", None)
                        readiness.pop("repair_prompt", None)
                        readiness.pop("stale_reason", None)
                        readiness.pop("error", None)
                        return True

                    updated = registry.mutate_readiness(device_uuid, repaired)
                    result["registered_readiness"] = {
                        "device_uuid": device_uuid,
                        "status": (updated.get("readiness") or {}).get("status"),
                        "last_action": "repair",
                    }
            print_payload(result, as_json=args.json)
            return 0

        if args.command == "onboard":
            requested_source = args.source
            try:
                host = registry.resolve(args.host)
            except HostNotFound:
                if not args.name:
                    raise ValidationError(
                        "host is not registered; pass --name to register it during onboarding"
                    )
                requested_source = requested_source or "auto"
                prospective = registry.preview_add(
                    alias=args.host, name=args.name, family=args.family,
                    source=requested_source,
                )
                host = {
                    **prospective,
                    "alias": prospective["alias"],
                    "name": prospective["name"],
                    "readiness": {},
                }
                preflight = workflow.onboard_preflight(
                    host,
                    requested_source=requested_source,
                    allow_network=args.allow_network,
                    approve_image_replace=args.approve_image_replace,
                    approve_sudo=args.approve_sudo,
                    allow_unlocked=args.allow_unlocked,
                    gpu_mode=args.gpu_mode,
                    gpu_target=args.gpu_target or "auto",
                    hololink_mode=args.hololink,
                    cuda_arch=args.cuda_arch,
                    rebuild_image=args.rebuild_image,
                    rebuild_engines=args.rebuild_engines,
                    approve_unmarked_takeover=args.approve_unmarked_takeover,
                    approve_clock_file_takeover=args.approve_clock_file_takeover,
                    approve_target_root_takeover=args.approve_target_root_takeover,
                )
                preflight["registration"] = {
                    "status": "would_register", "alias": args.host,
                    "name": args.name, "family": prospective.get("family"),
                    "source_preference": requested_source,
                }
                if not args.apply:
                    result = preflight
                    print_payload(result, as_json=args.json)
                    return 0
                if preflight["blockers"]:
                    raise ValidationError(
                        "onboarding preflight failed: " + "; ".join(preflight["blockers"])
                    )
                if not args.approve_sudo and not args.allow_unlocked:
                    raise ApprovalRequired(
                        "choose --approve-sudo or explicitly accept --allow-unlocked"
                    )
                host = registry.add(
                    alias=args.host, name=args.name, family=args.family,
                    source=requested_source,
                    resolve_address=resolved_hostname,
                )
            requested_source = requested_source or str(
                host.get("source_preference") or "auto"
            )
            result = workflow.onboard(
                host,
                apply=args.apply,
                allow_network=args.allow_network,
                approve_image_replace=args.approve_image_replace,
                approve_sudo=args.approve_sudo,
                allow_unlocked=args.allow_unlocked,
                requested_source=requested_source,
                gpu_mode=args.gpu_mode,
                gpu_target=args.gpu_target or "auto",
                hololink_mode=args.hololink,
                cuda_arch=args.cuda_arch,
                rebuild_image=args.rebuild_image,
                rebuild_engines=args.rebuild_engines,
                approve_unmarked_takeover=args.approve_unmarked_takeover,
                approve_clock_file_takeover=args.approve_clock_file_takeover,
                approve_target_root_takeover=args.approve_target_root_takeover,
            )
            print_payload(result, as_json=args.json)
            return 0

        if args.command == "teardown":
            host = registry.resolve(args.host)
            with DeviceOperationLease(
                    registry.path, device_operation_keys(host), timeout=0.25):
                result = teardown_target(
                    ssh, str(host["alias"]), host, apply=args.apply,
                    remove_builds=args.remove_builds,
                    remove_engines=args.remove_engines,
                    remove_image=args.remove_image,
                    remove_clock_service=args.remove_clock_service,
                    remove_deployment=args.remove_deployment,
                    approve_sudo=args.approve_sudo,
                )
            print_payload(result, as_json=args.json)
            return 0

        if args.command == "custom-app":
            if args.custom_app_action != "run":
                raise AssertionError(args.custom_app_action)
            host = registry.resolve(args.host)
            target = str(host["alias"])
            source = args.source
            forwarded = list(args.arguments)
            if forwarded[:1] == ["--"]:
                forwarded = forwarded[1:]
            _files, _checksums, _total, local_content = deployment_content_identity(repo)
            prepared = prepare_custom_run(
                repo=repo,
                target=target,
                host=host,
                config_path=args.config,
                expected_config_sha256=args.config_sha256,
                remote_workspace=args.remote_workspace,
                executable=args.executable,
                source=source,
                samples=args.samples,
                sample_start=args.sample_start,
                timeout=args.timeout,
                arguments=forwarded,
                local_content_manifest_sha256=local_content,
                approve_unmarked_takeover=args.approve_unmarked_takeover,
            )
            result = workflow.run_custom_app(
                target,
                prepared=prepared,
                apply=args.apply,
                approve_request_sha256=args.approve_request_sha256,
                approve_unmarked_takeover=args.approve_unmarked_takeover,
            )
            print_payload(result, as_json=args.json)
            return 0 if result.get("ok", True) else 1

        if args.command == "benchmark":
            client = DashboardClient(args.dashboard_url, args.session_token)
            if args.benchmark_action == "register":
                host = registry.resolve(args.host)
                config = _validate_benchmark_config(repo, _load_config(args), host)
                requested_desktop = bool(config.get("graphical_desktop", True))
                graphics_expected = (requested_desktop if args.graphics_state is None
                                     else args.graphics_state == "enabled")
                if graphics_expected != requested_desktop:
                    raise ValidationError(
                        "--graphics-state must match config.graphical_desktop")
                if not args.apply:
                    result = {"status": "dry_run", "host_id": host["host_id"],
                              "config": config, "label": args.label,
                              "repeats": args.repeats, "samples": args.samples,
                              "graphics_expected": graphics_expected,
                              "applied": False}
                else:
                    result = client.benchmark_register(
                        int(host["host_id"]), config, args.label,
                        args.repeats, args.samples, graphics_expected,
                    )
            elif args.benchmark_action == "run":
                host_id = None
                if args.host:
                    host_id = int(registry.resolve(args.host)["host_id"])
                if not args.apply:
                    result = {"status": "dry_run", "host_id": host_id,
                              "experiment_ids": args.experiment_id, "applied": False}
                else:
                    result = client.benchmark_run(host_id, args.experiment_id)
            elif args.benchmark_action in {"status", "wait"}:
                host_id = None
                if args.host:
                    host_id = int(registry.resolve(args.host)["host_id"])
                if args.benchmark_action == "status":
                    result = client.benchmark_status(host_id)
                else:
                    result = client.benchmark_wait(
                        host_id, timeout=args.timeout, poll=args.poll
                    )
            elif args.benchmark_action == "graphics":
                host = registry.resolve(args.host)
                if not args.apply:
                    result = {
                        "status": "dry_run",
                        "host_id": int(host["host_id"]),
                        "graphics_enabled": args.graphics_enabled,
                        "warning": (
                            "this stops or starts the target display manager; keep application "
                            "viewers off when graphics is disabled"
                        ),
                        "applied": False,
                    }
                else:
                    result = client.benchmark_graphics(
                        int(host["host_id"]), args.graphics_enabled
                    )
            elif args.benchmark_action == "validate-source":
                host = registry.resolve(args.host)
                experiment_ids = list(args.experiment_id or [])
                if (len(experiment_ids) != 2 or len(set(experiment_ids)) != 2
                        or any(value <= 0 for value in experiment_ids)):
                    raise ValidationError(
                        "repeat --experiment-id exactly twice with two distinct positive IDs")
                validate_kwargs: dict[str, object] = {"apply": bool(args.apply)}
                if args.source is not None:
                    validate_kwargs["source"] = args.source
                result = client.benchmark_validate_source(
                    int(host["host_id"]), experiment_ids, **validate_kwargs)
            elif args.benchmark_action == "export":
                host_id = None if not args.host else int(registry.resolve(args.host)["host_id"])
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                destination = args.output or repo / "results/exports" / f"result-bundle-{stamp}.zip"
                result = {"bundle": str(client.export_bundle(destination, host_id))}
            else:
                raise AssertionError(args.benchmark_action)
            print_payload(result, as_json=args.json)
            return 0
        raise AssertionError(args.command)
    except KeyboardInterrupt:
        # Ctrl-C is the normal way to stop the foreground dashboard and long target operations.
        # The child shares the console process group and receives the same interrupt; suppress the
        # controller traceback while preserving the conventional interrupted exit status.
        print("labctl: interrupted", file=sys.stderr)
        return 130
    except (LabctlError, OSError, ValueError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        else:
            print(f"labctl: {exc}", file=sys.stderr)
        return 2
