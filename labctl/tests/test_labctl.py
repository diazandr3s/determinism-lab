from __future__ import annotations

import contextlib
import base64
import email.message
import hashlib
import io
import json
import os
import pathlib
import platform
import shlex
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
import uuid
import warnings
import zipfile
from unittest import mock

import tools.sync_skills as sync_skills
import tools.check_docs as check_docs
from labctl import metrics_wire
from labctl.api import DashboardClient, _DashboardHTTPError, _result_bundle_layout
from labctl.cli import _record_lifecycle_readiness, build_parser, main
from labctl.deploy import REMOTE_EXTRACT_COMMAND, build_archive, deployment_files
from labctl.evidence import validate_smoke_evidence
from labctl.errors import ApprovalRequired, LabctlError, RemoteError, ValidationError
from labctl.registry import (
    DeviceOperationLease,
    HostRegistry,
    RegistryFileLock,
    device_operation_keys,
)
from labctl.ssh import CompletedRemote, OpenSSH, SSHOptions
from labctl.source_validation import synthetic_smoke_ready
from labctl.util import validate_ssh_target
from labctl.v4l2 import parse_v4l2_modes
from labctl.workflow import LabWorkflow, _leased_target_operation


REPO = pathlib.Path(__file__).resolve().parents[2]


def v4l2_probe_stdout(*, device="/dev/video2", devices=None, rates=(30.0,),
                      candidates=None, successes=None, failures=0,
                      include_fingerprints=True):
    devices = (device,) if devices is None else tuple(devices)
    candidates = len(devices) if candidates is None else candidates
    successes = len(devices) if successes is None else successes
    intervals = "".join(
        f"\t\tInterval: Discrete {1 / rate:.3f}s ({rate:.3f} fps)\n"
        for rate in rates
    )
    payload = "".join(
        (f"FINGERPRINT {current} "
         f"{hashlib.sha256(('endpoint:' + current).encode()).hexdigest()}\n"
         if include_fingerprints else "")
        +
        f"FMTS {current}\n"
        "\t[0]: 'MJPG' (Motion-JPEG, compressed)\n"
        "\t\tSize: Discrete 1920x1080\n"
        f"{intervals}"
        "ENDFMTS\n"
        for current in devices
    ).encode()
    return (
        "labctl_usb_status=detected\n"
        f"labctl_usb_candidates={candidates}\n"
        f"labctl_usb_successes={successes}\n"
        f"labctl_usb_failures={failures}\n"
        f"labctl_usb_formats_bytes={len(payload)}\n"
        f"labctl_usb_formats_sha256={hashlib.sha256(payload).hexdigest()}\n"
        f"labctl_usb_formats_b64={base64.b64encode(payload).decode()}\n"
    )


def v4l2_probe_evidence(*, device="/dev/video4", requested_device="/dev/video0",
                        fps=30.0, supported=True, requested_device_origin="default"):
    return {
        "status": "detected",
        "device": device,
        "requested_device": requested_device,
        "requested_device_origin": requested_device_origin,
        "device_reconciled": device != requested_device,
        "enumerated_devices": [device],
        "capture_devices": [device],
        "configured_mode": {
            "device": device, "fourcc": "MJPG", "width": 1920,
            "height": 1080, "fps": fps,
        },
        "configured_mode_supported": supported,
        "modes": [{
            "fourcc": "MJPG", "width": 1920, "height": 1080,
            "fps": fps if supported else (60.0 if fps != 60.0 else 30.0),
        }],
        "enumeration_bytes": 128,
        "enumeration_sha256": "7" * 64,
        "enumeration_complete": True,
        "endpoint_fingerprint_sha256": "6" * 64,
    }


def gpu_inventory_stdout(gpus):
    """Answer the controller's `nvidia-smi --query-gpu=index,uuid,name` inventory query."""
    return "".join(f"labctl_gpu_row={index}, {gpu_uuid}, {name}\n"
                   for index, gpu_uuid, name in gpus)


class FakeSSH:
    # One discrete GPU by default: that is the host where the launcher must NOT be handed a UUID,
    # so it is also the case every existing expectation was written against.
    SINGLE_GPU = ((0, "GPU-11111111-1111-1111-1111-111111111111", "NVIDIA RTX"),)

    def __init__(self, *, hsb=False, usb=False, image=False, hsb_json=None,
                 nvidia_runtime=True, v4l2_ctl=True,
                 usb_devices=("/dev/video2",), v4l2_rates=(30.0,), gpus=SINGLE_GPU):
        self.gpus = tuple(gpus)
        self.options = SSHOptions()
        self.hsb = hsb
        self.usb = usb
        self.image = image
        self.hsb_json = hsb_json
        self.nvidia_runtime = nvidia_runtime
        self.v4l2_ctl = v4l2_ctl
        self.usb_devices = tuple(usb_devices)
        self.v4l2_rates = tuple(v4l2_rates)
        self.calls = []

    def run(self, target, command, **kwargs):
        self.calls.append((target, command, kwargs))
        if "labctl_step=system" in command:
            image = "present" if self.image else "missing"
            return CompletedRemote(0, (
                "labctl_kernel=6.8.0-rt\n"
                "labctl_python=Python 3.12.7\n"
                "labctl_tool_docker=yes\nlabctl_tool_tar=yes\n"
                "labctl_tool_sha256sum=yes\nlabctl_tool_base64=yes\nlabctl_tool_git=yes\n"
                "labctl_tool_bash=yes\nlabctl_tool_timeout=yes\n"
                "labctl_tool_find=yes\nlabctl_tool_stat=yes\n"
                "labctl_tool_flock=yes\nlabctl_tool_cmp=yes\n"
                "labctl_tool_du=yes\nlabctl_tool_df=yes\n"
                "labctl_tool_install=yes\nlabctl_tool_mktemp=yes\n"
                "labctl_tool_mv=yes\nlabctl_tool_rm=yes\n"
                "labctl_tool_grep=yes\nlabctl_tool_awk=yes\n"
                "labctl_tool_sed=yes\nlabctl_tool_sort=yes\n"
                "labctl_tool_date=yes\nlabctl_tool_id=yes\n"
                "labctl_tool_dirname=yes\n"
                "labctl_tool_tee=yes\nlabctl_tool_mkdir=yes\nlabctl_tool_tr=yes\n"
                "labctl_tool_sleep=yes\nlabctl_tool_cp=yes\nlabctl_tool_cat=yes\n"
                "labctl_tool_readlink=yes\nlabctl_tool_chmod=yes\nlabctl_tool_chown=yes\n"
                "labctl_tool_env=yes\nlabctl_tool_rmdir=yes\nlabctl_tool_head=yes\n"
                "labctl_tool_tail=yes\nlabctl_tool_cut=yes\nlabctl_tool_seq=yes\n"
                "labctl_tool_paste=yes\nlabctl_tool_wc=yes\n"
                f"labctl_tool_v4l2-ctl={'yes' if self.v4l2_ctl else 'no'}\n"
                "labctl_tool_sudo=yes\nlabctl_tool_ip=yes\nlabctl_tool_nmcli=yes\n"
                "labctl_tool_ethtool=yes\nlabctl_tool_ping=yes\n"
                "labctl_tool_ptp4l=yes\nlabctl_tool_phc2sys=yes\n"
                "labctl_tool_systemctl=yes\nlabctl_tool_systemd-run=yes\n"
                "labctl_tool_journalctl=yes\n"
                "labctl_sudo_noninteractive=yes\n"
                "labctl_systemd_run_no_expand=yes\n"
                "labctl_tool_nvidia-smi=yes\nlabctl_docker_access=yes\n"
                f"labctl_nvidia_runtime={'yes' if self.nvidia_runtime else 'no'}\n"
                f"labctl_image={image}\nlabctl_gpu_names=NVIDIA RTX\n"
                "labctl_rdma=yes\nlabctl_ptp_active=yes\nlabctl_clock_service=yes\n"
                "labctl_target_fingerprint_sha256=" + "9" * 64 + "\n"
            ), "")
        if ".labctl-root-owner" in command:
            return CompletedRemote(0, "labctl_target_root_state=absent\n", "")
        if "labctl_step=hsb" in command:
            if self.hsb_json is not None:
                return CompletedRemote(0, (
                    "labctl_hsb_status=detected\n"
                    f"labctl_hsb_json={self.hsb_json}\n"
                ), "")
            if self.hsb:
                return CompletedRemote(0, (
                    'labctl_hsb_status=detected\n'
                    'labctl_hsb_json={"ip":"192.168.0.2","sensor_number":0}\n'
                ), "")
            return CompletedRemote(0, "labctl_hsb_status=not_detected\n", "")
        if "labctl_step=usb" in command:
            if not self.v4l2_ctl:
                return CompletedRemote(
                    0,
                    "labctl_usb_status=probe_unavailable\n"
                    "labctl_usb_reason=v4l2-ctl_missing\n",
                    "",
                )
            if self.usb:
                return CompletedRemote(0, v4l2_probe_stdout(
                    devices=self.usb_devices, rates=self.v4l2_rates), "")
            return CompletedRemote(0, "labctl_usb_status=not_detected\n", "")
        if command.startswith("docker image inspect"):
            return CompletedRemote(0 if self.image else 1, "", "")
        if "labctl_gpu_row=" in command:
            return CompletedRemote(0, gpu_inventory_stdout(self.gpus), "")
        return CompletedRemote(0, "", "")

    def stream_file(self, target, command, source, **kwargs):
        self.calls.append((target, command, kwargs))
        self.streamed = source.read()
        return CompletedRemote(0, "all files: OK\n", "")


def make_deploy_repo(root: pathlib.Path) -> None:
    files = {
        "src/CMakeLists.txt": "project(test)\n",
        "src/main.cpp": "int main() {}\n",
        "scripts/run_app.sh": "#!/bin/sh\n",
        "scripts/with_target_lock.sh": "#!/bin/sh\n",
        "scripts/build_apps_transactional.sh": "#!/bin/sh\n",
        "scripts/build_engines_transactional.sh": "#!/bin/sh\n",
        "scripts/build_engine_da3.sh": "#!/bin/sh\n",
        "scripts/smoke_test.py": "print('ok')\n",
        "scripts/run_instrumented_app.py": "#!/usr/bin/env python3\nprint('runner')\n",
        "labctl/__init__.py": "__version__ = 'test'\n",
        "labctl/custom_app.py": "# custom application contract\n",
        "labctl/host_span.py": "# host span\n",
        "labctl/host_span_artifact.py": "# host span artifact\n",
        "labctl/instrumentation_plan.py": "# instrumentation plan\n",
        "external/operators/ucxx_send_receive/CMakeLists.txt": "# operator\n",
        "external/hololink/docker/build.sh": "#!/bin/sh\n",
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def git(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args], text=True, capture_output=True, check=False
    )


def initialise_git(root: pathlib.Path) -> None:
    for args in (
        ("init", "-q"),
        ("config", "user.email", "labctl-tests@example.invalid"),
        ("config", "user.name", "Labctl Tests"),
        ("config", "commit.gpgsign", "false"),
        ("add", "."),
        ("commit", "-qm", "fixture"),
    ):
        result = git(root, *args)
        if result.returncode:
            raise RuntimeError(result.stderr)


def valid_sidecar(
    device_uuid: str,
    *,
    host_id: int = 1,
    distributed: bool = False,
    load: bool = False,
    frames: int = 30,
    image_id: str = "sha256:" + "c" * 64,
    deployment_hash: str = "d" * 64,
    engine_path: str = "/work/models/da3_DA3-BASE_dgpu.engine",
    engine_sha: str = "e" * 64,
) -> dict:
    return {
        "schema_version": 1,
        "wire_version": metrics_wire.VERSION,
        "run_id": "run_fixture",
        "run_uuid": str(uuid.uuid4()),
        "start_unix_s": 1_700_000_000,
        "start_unix_ns": 1_700_000_000_000_000_000,
        "host_id": host_id,
        "device_uuid": device_uuid,
        "application_id": "critical-path-distributed" if distributed else "critical-path",
        "topology": "distributed" if distributed else "single",
        "distributed": distributed,
        "requested_source": "sim",
        "effective_source": "sim",
        "source": 4,
        "gpu_target": 2,
        "transport": "sim",
        "sim_transport": "memory",
        "video_format": "",
        "manifest_complete": True,
        "result_sync": True,
        "width": 640,
        "height": 480,
        "camera_mode": 0,
        "show_camera": False,
        "show_depth": False,
        "kernel": "roi",
        "bodies": 65536,
        "ai_input_size": 714,
        "sim_chunk": 0,
        "dynamic_input_dims": True,
        "scheduler": "busypoll",
        "workers": 3,
        "knobs": 1 if load else 0,
        "knobs_requested": "",
        "knobs_effective": 1 if load else 0,
        "critical_sms": 0,
        "load_sms": 0,
        "cuda_mps_requested": False,
        "cuda_mps_active": False,
        "pattern_enabled": False,
        "pattern": 11,
        "exposure": -1,
        "analog_gain": -1,
        "digital_gain": -1,
        "ptp_locked": False,
        "ptp_warm_start": False,
        "ptp_offset_ns": 0,
        "timestamp_contract": "determinism-lab/timestamps/v1",
        "t0_clock": "host_realtime_projected",
        "t0_semantics": "scheduled_frame_time",
        "tm_clock": "host_realtime_projected",
        "tm_semantics": "producer_payload_complete",
        "t1_clock": "host_realtime",
        "t1_semantics": "post_receiver_observation",
        "host_duration_clock": "host_monotonic",
        "tf_t2_encoding": "t1_plus_monotonic_delta",
        "ai_duration_clock": "host_monotonic",
        "load": load,
        "frame_limit": frames,
        "fps": 60,
        "deadline_ms": 1000 / 60,
        "binary_sha256": "b" * 64,
        "image_id": image_id,
        "image_digest": image_id,
        "git_revision": "a" * 40,
        "git_dirty": False,
        "gpu_uuid": "GPU-11111111-2222-3333-4444-555555555555",
        "gpu_name": "Fixture Measurement GPU",
        "cuda_driver_version": 13000,
        "kernel_release": "6.8.0-fixture",
        "deployment_manifest_sha256": deployment_hash,
        "engine_path": engine_path if load else "",
        "engine_sha256": engine_sha if load else "",
        "ai_model": "DA3-BASE" if load else "",
    }


def encoded_records(count: int, *, ai_only: bool = False, with_ai: bool = False,
                    ai_drops: list[int] | None = None) -> str:
    record = metrics_wire.RECORD
    payload = bytearray()
    for frame in range(count):
        if ai_only:
            aux = ai_drops[frame] if ai_drops is not None else 0
            values = (frame, 0, 0, 0, 0, 1000 + frame, aux, 0, 0)
        else:
            values = (frame, 100 + frame, 200 + frame, 250 + frame,
                      300 + frame, (1000 + frame) if with_ai else 0, 0, 150 + frame, 25)
        payload.extend(record.pack(*values))
    return base64.b64encode(payload).decode()


def encoded_sidecar(value: object) -> str:
    return base64.b64encode(json.dumps(value).encode()).decode()


class TargetValidationTests(unittest.TestCase):
    def test_accepts_alias_user_host_and_ipv6(self):
        for target in ("t7000", "user@device.example", "user@[2001:db8::1]"):
            self.assertEqual(validate_ssh_target(target), target)

    def test_rejects_options_spaces_and_shell(self):
        for target in ("-oProxyCommand=bad", "host name", "host;id", "$(id)", ""):
            with self.assertRaises(ValidationError):
                validate_ssh_target(target)

    def test_ssh_argv_preserves_openssh_features(self):
        options = SSHOptions(
            config_file=pathlib.Path("cfg"), identity_file=pathlib.Path("key"),
            port=2222, proxy_jump="bastion",
        )
        argv = options.argv("device", "uname -a")
        self.assertIn("BatchMode=yes", argv)
        self.assertEqual(argv[-2:], ["device", "uname -a"])
        self.assertIn("-J", argv)
        self.assertIn("bastion", argv)


class AgentAdapterTests(unittest.TestCase):
    def test_sync_preserves_unknown_skills_and_prunes_only_owned_stale_adapter(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            canonical = root / ".agents/skills"
            adapters = root / ".claude/skills"
            (canonical / "example").mkdir(parents=True)
            (canonical / "example/SKILL.md").write_text(
                "---\nname: example\ndescription: Example workflow.\n---\n\n# Example\n",
                encoding="utf-8",
            )
            personal = adapters / "personal/SKILL.md"
            personal.parent.mkdir(parents=True)
            personal.write_text("personal and not generated\n", encoding="utf-8")
            stale = adapters / "old/SKILL.md"
            stale.parent.mkdir(parents=True)
            stale.write_text(sync_skills.adapter_text("old", "Old."), encoding="utf-8")
            with mock.patch.multiple(
                    sync_skills, ROOT=root, CANONICAL=canonical, ADAPTERS=adapters):
                self.assertEqual(sync_skills.main([]), 0)
                self.assertTrue(personal.is_file())
                self.assertTrue(stale.is_file())
                self.assertEqual(sync_skills.main(["--prune"]), 0)
                self.assertTrue(personal.is_file())
                self.assertFalse(stale.exists())


class DocumentationLinkTests(unittest.TestCase):
    def test_normalized_and_duplicate_heading_anchors(self):
        anchors = check_docs.heading_anchors(
            "# Setup!\n# Setup!\nC++ API\n-------\n```text\n# Not a heading\n```\n"
        )
        self.assertEqual(anchors, {"setup", "setup-1", "c-api"})

    def test_fragment_validation_accepts_real_suffix_and_rejects_missing_heading(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            target = root / "target.md"
            source = root / "source.md"
            target.write_text("# Setup\n# Setup\n## C++ API\n", encoding="utf-8")
            source.write_text("source\n", encoding="utf-8")
            self.assertIsNone(check_docs.local_link_error(
                source, "target.md#setup-1", root=root
            ))
            self.assertIsNone(check_docs.local_link_error(
                source, "target.md#c-api", root=root
            ))
            self.assertIn("dead local heading", check_docs.local_link_error(
                source, "target.md#setup-2", root=root
            ))


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = HostRegistry(pathlib.Path(self.tmp.name) / "registry.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_uses_uuid_safe_synthetic_placeholder_and_preserves_unknown_fields(self):
        first = self.registry.add(alias="t7000", name="Thor", family="igx-thor-t7000")
        self.assertEqual(first["source"], "sim")
        self.assertTrue(first["device_uuid"])
        self.registry.update(str(first["device_uuid"]), future_field={"v": 1})
        saved = self.registry.list()[0]
        self.assertEqual(saved["future_field"], {"v": 1})
        self.assertTrue(self.registry.path.with_name("registry.json.bak").is_file())

    def test_removed_wire_id_can_recur_but_uuid_cannot(self):
        first = self.registry.add(alias="a", name="A")
        self.registry.remove(str(first["device_uuid"]))
        second = self.registry.add(alias="b", name="B")
        self.assertEqual(first["host_id"], second["host_id"])
        self.assertNotEqual(first["device_uuid"], second["device_uuid"])

    def test_duplicate_alias_and_ambiguous_name_are_rejected(self):
        self.registry.add(alias="a", name="same")
        with self.assertRaises(ValidationError):
            self.registry.add(alias="a", name="other")
        self.registry.add(alias="b", name="same")
        with self.assertRaises(ValidationError):
            self.registry.resolve("same")

    def test_host_names_reject_controls_invalid_unicode_and_unbounded_values(self):
        for name, message in (
            ("line\nbreak", "control characters"),
            ("\ud800", "valid UTF-8"),
            ("x" * 61, "between 1 and 60"),
        ):
            with self.subTest(name=repr(name)), self.assertRaisesRegex(ValidationError, message):
                self.registry.add(alias="device", name=name)

    def test_probe_update_selects_runtime_source(self):
        host = self.registry.add(alias="a", name="A")
        updated = self.registry.set_probe(str(host["device_uuid"]), {
            "selected_source": "v4l2",
            "probed_at": "now",
            "capabilities": {"sources": ["v4l2", "synthetic"]},
            "hsb": {"status": "not_detected"},
            "usb": v4l2_probe_evidence(),
        })
        self.assertEqual(updated["source"], "v4l2")
        self.assertEqual(updated["video_device"], "/dev/video4")
        self.assertEqual(updated["video_format"], "MJPG")
        self.assertEqual(updated["video_width"], 1920)
        self.assertEqual(updated["video_height"], 1080)
        self.assertEqual(updated["video_fps"], 30.0)
        self.assertEqual(updated["video_endpoint_fingerprint_sha256"], "6" * 64)
        self.assertEqual(updated["readiness"]["source_probe"], "completed")
        self.assertEqual(
            updated["readiness"]["source_evidence"]["v4l2"]["smoke_status"],
            "not_tested",
        )
        self.assertTrue(
            updated["readiness"]["source_evidence"]["v4l2"]
            ["configured_mode_supported"]
        )
        self.assertEqual(
            updated["readiness"]["source_evidence"]["v4l2"]["modes"][0]["fps"],
            30.0,
        )

    def test_probe_update_rejects_an_unenumerated_selected_v4l2_rate(self):
        host = self.registry.add(alias="a", name="A")
        probe = {
            "selected_source": "v4l2",
            "probed_at": "now",
            "capabilities": {"sources": ["v4l2", "synthetic"]},
            "hsb": {"status": "not_detected"},
            "usb": v4l2_probe_evidence(supported=False),
        }
        with self.assertRaisesRegex(ValidationError, "does not enumerate the exact"):
            self.registry.set_probe(str(host["device_uuid"]), probe)
        saved = self.registry.resolve(str(host["device_uuid"]))
        self.assertNotEqual(saved["readiness"].get("source_probe"), "completed")

    def test_probe_update_rejects_a_silently_reconciled_explicit_video_node(self):
        host = self.registry.add(alias="a", name="A")
        probe = {
            "selected_source": "v4l2",
            "probed_at": "now",
            "capabilities": {"sources": ["v4l2", "synthetic"]},
            "hsb": {"status": "not_detected"},
            "usb": v4l2_probe_evidence(
                device="/dev/video4", requested_device="/dev/video9",
                requested_device_origin="explicit",
            ),
        }
        with self.assertRaisesRegex(ValidationError, "mode/device evidence is inconsistent"):
            self.registry.set_probe(str(host["device_uuid"]), probe)

    def test_exact_probe_record_preserves_synthetic_smoke_and_stales_changed_physical_evidence(self):
        host = self.registry.add(alias="a", name="A")

        def probe_for(fps):
            return {
                "selected_source": "v4l2", "probed_at": "now",
                "capabilities": {"sources": ["v4l2", "synthetic"]},
                "hsb": {"status": "not_detected"},
                "usb": v4l2_probe_evidence(
                    device="/dev/video4", requested_device="/dev/video4", fps=fps,
                ),
            }

        self.registry.set_probe(str(host["device_uuid"]), probe_for(30.0))

        def seed(readiness):
            readiness.update({
                "status": "ready",
                "smoke": {"single_process": "ready", "distributed": "ready", "load": True},
                "qualification_scope": "physical_and_synthetic",
                "validated_sources": ["synthetic", "v4l2"],
            })
            readiness["source_evidence"]["synthetic"] = {"smoke_status": "ready"}
            readiness["source_evidence"]["v4l2"]["validation"] = {
                "status": "ready", "evidence_sha256": "8" * 64,
            }
            return True

        self.registry.mutate_readiness(str(host["device_uuid"]), seed)
        unchanged = self.registry.set_probe(
            str(host["device_uuid"]), probe_for(30.0))["readiness"]
        self.assertTrue(synthetic_smoke_ready(unchanged))
        self.assertEqual(
            unchanged["source_evidence"]["v4l2"]["validation"]["status"], "ready")
        self.assertEqual(unchanged["qualification_scope"], "physical_and_synthetic")

        changed = self.registry.set_probe(
            str(host["device_uuid"]), probe_for(60.0))["readiness"]
        self.assertTrue(synthetic_smoke_ready(changed))
        self.assertEqual(changed["status"], "ready")
        self.assertEqual(
            changed["source_evidence"]["v4l2"]["validation"]["status"], "stale")
        self.assertIn(
            "configured mode changed",
            changed["source_evidence"]["v4l2"]["validation"]["stale_reason"],
        )
        self.assertEqual(changed["qualification_scope"], "synthetic_only")
        self.assertEqual(changed["validated_sources"], ["synthetic"])

    def test_explicit_source_probe_preserves_unprobed_physical_validation(self):
        host = self.registry.add(alias="a", name="A")
        initial = {
            "requested_source": "auto",
            "selected_source": "hsb",
            "probed_at": "first",
            "capabilities": {"sources": ["hsb", "v4l2", "synthetic"]},
            "hsb": {
                "status": "detected", "ip": "192.0.2.10", "sensor_number": 0,
            },
            "usb": v4l2_probe_evidence(
                device="/dev/video4", requested_device="/dev/video4",
                requested_device_origin="saved",
            ),
        }
        self.registry.set_probe(str(host["device_uuid"]), initial)

        def seed(readiness):
            readiness.update({
                "status": "ready",
                "smoke": {
                    "single_process": "ready", "distributed": "ready", "load": True,
                },
            })
            readiness["source_evidence"]["synthetic"] = {"smoke_status": "ready"}
            for source, marker in (("hsb", "a"), ("v4l2", "b")):
                readiness["source_evidence"][source]["validation"] = {
                    "status": "ready", "evidence_sha256": marker * 64,
                }
            return True

        self.registry.mutate_readiness(str(host["device_uuid"]), seed)
        prior_hsb = dict(self.registry.resolve("a")["readiness"]["source_evidence"]["hsb"])
        updated = self.registry.set_probe(str(host["device_uuid"]), {
            "requested_source": "v4l2",
            "selected_source": "v4l2",
            "probed_at": "second",
            "capabilities": {"sources": ["v4l2", "synthetic"]},
            "hsb": {"status": "not_probed_by_request"},
            "usb": v4l2_probe_evidence(
                device="/dev/video4", requested_device="/dev/video4", fps=60.0,
                requested_device_origin="saved",
            ),
        })
        readiness = updated["readiness"]
        self.assertEqual(readiness["source_evidence"]["hsb"], prior_hsb)
        self.assertEqual(
            readiness["source_evidence"]["v4l2"]["validation"]["status"], "stale",
        )
        self.assertEqual(readiness["validated_sources"], ["synthetic", "hsb"])
        self.assertEqual(updated["source_preference"], "v4l2")

        preserved = self.registry.set_probe(str(host["device_uuid"]), {
            "requested_source": "synthetic",
            "selected_source": "synthetic",
            "probed_at": "third",
            "capabilities": {"sources": ["synthetic"]},
            "hsb": {"status": "not_probed_by_request"},
            "usb": {"status": "not_probed_by_request"},
        })
        self.assertEqual(
            preserved["readiness"]["source_evidence"]["hsb"], prior_hsb,
        )
        self.assertEqual(preserved["readiness"]["validated_sources"], ["synthetic", "hsb"])
        self.assertEqual(preserved["source_preference"], "synthetic")
        self.assertEqual(preserved["source"], "sim")

    def test_probe_update_rejects_failed_or_inconsistent_fallback(self):
        host = self.registry.add(alias="a", name="A")
        failures = (
            {
                "selected_source": "synthetic",
                "hsb": {"status": "probe_failed"},
                "usb": {"status": "not_detected"},
            },
            {
                "selected_source": "synthetic",
                "hsb": {"status": "not_detected"},
                "usb": {"status": "detected", "device": "/dev/video4"},
            },
            {
                "selected_source": "hsb",
                "hsb": {"status": "detected"},
                "usb": {"status": "not_detected"},
            },
        )
        for probe in failures:
            with self.subTest(probe=probe), self.assertRaises(ValidationError):
                self.registry.set_probe(str(host["device_uuid"]), probe)
        saved = self.registry.resolve(str(host["device_uuid"]))
        self.assertNotEqual(saved["readiness"].get("source_probe"), "completed")

    def test_legacy_row_is_migrated_once_and_persisted(self):
        self.registry.path.write_text(json.dumps([{
            "host_id": 7, "name": "Legacy", "alias": "old", "source": "usb",
            "future": {"kept": True},
        }]))
        host = self.registry.list()[0]
        self.assertEqual(host["source"], "v4l2")
        self.assertEqual(host["source_preference"], "auto")
        self.assertTrue(host["setup_complete"])
        self.assertTrue(host["device_uuid"])
        self.assertEqual(host["future"], {"kept": True})
        self.assertEqual(json.loads(self.registry.path.read_text())[0]["device_uuid"],
                         host["device_uuid"])

    def test_duplicate_or_invalid_wire_and_device_ids_fail_closed(self):
        device = str(uuid.uuid4())
        cases = [
            [{"host_id": 0, "name": "A", "alias": "a", "device_uuid": device}],
            [
                {"host_id": 1, "name": "A", "alias": "a", "device_uuid": device},
                {"host_id": 1, "name": "B", "alias": "b", "device_uuid": str(uuid.uuid4())},
            ],
            [
                {"host_id": 1, "name": "A", "alias": "a", "device_uuid": device},
                {"host_id": 2, "name": "B", "alias": "b", "device_uuid": device},
            ],
        ]
        for value in cases:
            with self.subTest(value=value):
                self.registry.path.write_text(json.dumps(value))
                with self.assertRaises(ValidationError):
                    self.registry.list()

    def test_registry_lock_refuses_a_live_writer_and_releases_automatically(self):
        lock_path = self.registry.path.with_name("registry.json.lock")
        registry = HostRegistry(self.registry.path, lock_timeout=0.03,
                                lock_poll_interval=0.005)
        with RegistryFileLock(self.registry.path, timeout=0.1):
            with self.assertRaisesRegex(ValidationError, "timed out waiting"):
                registry.list()
        self.assertTrue(lock_path.exists())
        self.assertEqual(registry.list(), [])

    def test_resolved_alias_and_ip_cannot_register_one_device_twice(self):
        addresses = {"bench-alias": "192.0.2.10", "192.0.2.10": "192.0.2.10"}
        resolver = addresses.__getitem__
        self.registry.add(alias="bench-alias", name="Bench", resolve_address=resolver)
        with self.assertRaisesRegex(ValidationError, "already registered"):
            self.registry.add(alias="192.0.2.10", name="Duplicate",
                              resolve_address=resolver)

    def test_probe_rejects_invalid_sensor_metadata(self):
        host = self.registry.add(alias="a", name="A")
        for sensor in (True, "0", -1, 8):
            with self.subTest(sensor=sensor), self.assertRaises(ValidationError):
                self.registry.set_probe(str(host["device_uuid"]), {
                    "selected_source": "hsb", "capabilities": {},
                    "hsb": {"status": "detected", "ip": "192.0.2.1",
                            "sensor_number": sensor},
                    "usb": {"status": "not_detected"},
                })


class DeploymentTests(unittest.TestCase):
    def test_complete_manifest_and_checksum_archive(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            self.assertGreaterEqual(summary.file_count, 7)
            with tarfile.open(summary.path, "r:gz") as archive:
                names = archive.getnames()
                self.assertIn("external/hololink/docker/build.sh", names)
                self.assertIn("external/operators/ucxx_send_receive/CMakeLists.txt", names)
                self.assertIn(".labctl-manifest.sha256", names)
                self.assertIn(".labctl-root-owner", names)
                self.assertIn(".labctl-source-provenance", names)
                self.assertIn(".labctl-modes", names)
                manifest = archive.extractfile(".labctl-manifest.sha256").read().decode()
                self.assertIn("src/CMakeLists.txt", manifest)
                self.assertIn(".labctl-source-provenance", manifest)
                deployment = json.loads(archive.extractfile(".labctl-deployment.json").read())
                self.assertEqual(deployment["schema"], "determinism-lab/deployment/v3")
                self.assertEqual(deployment["content_manifest_sha256"],
                                 summary.content_manifest_sha256)

    def test_missing_submodule_fails_before_remote_mutation(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            (root / "src").mkdir()
            with self.assertRaises(ValidationError) as raised:
                deployment_files(root)
            self.assertIn("submodule", str(raised.exception))

    def test_deploy_dry_run_never_calls_ssh(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            registry = HostRegistry(root / "registry.json")
            fake = FakeSSH()
            result = LabWorkflow(root, fake, registry).deploy("device", apply=False)
            self.assertEqual(result["status"], "dry_run")
            self.assertEqual(fake.calls, [])

    def test_deploy_apply_streams_archive_and_verifies(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            initialise_git(root)
            fake = FakeSSH()
            result = LabWorkflow(root, fake, HostRegistry(root / "registry.json")).deploy(
                "device", apply=True
            )
            self.assertTrue(result["applied"])
            self.assertTrue(fake.streamed.startswith(b"\x1f\x8b"))
            self.assertNotIn("APPROVE_TARGET_ROOT_TAKEOVER=1", fake.calls[-1][1])

            approved = FakeSSH()
            LabWorkflow(root, approved, HostRegistry(root / "other-registry.json")).deploy(
                "device", apply=True, approve_target_root_takeover=True,
            )
            self.assertIn(
                "APPROVE_TARGET_ROOT_TAKEOVER=1", approved.calls[-1][1],
            )

    def test_deploy_apply_rejects_unverifiable_source_provenance(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            workflow = LabWorkflow(root, FakeSSH(), HostRegistry(root / "registry.json"))
            with self.assertRaisesRegex(ValidationError, "requires a Git checkout"):
                workflow.deploy("device", apply=True)
            self.assertEqual(workflow.ssh.calls, [])

    @unittest.skipUnless(hasattr(os, "symlink"), "platform cannot create symlinks")
    def test_symlink_is_rejected_instead_of_shipped_unverified(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            try:
                os.symlink("main.cpp", root / "src/linked.cpp")
            except OSError as exc:
                self.skipTest(str(exc))
            with self.assertRaisesRegex(ValidationError, "symlink"):
                deployment_files(root)

    def test_windows_shell_checkout_is_normalized_and_executable(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            (root / "scripts/run_app.sh").write_bytes(b"#!/bin/sh\r\necho bad\r\n")
            (root / "scripts/run_app.sh").chmod(0o644)
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            with tarfile.open(summary.path, "r:gz") as archive:
                member = archive.getmember("scripts/run_app.sh")
                self.assertEqual(member.mode, 0o755)
                self.assertEqual(archive.extractfile(member).read(), b"#!/bin/sh\necho bad\n")
                modes = archive.extractfile(".labctl-modes").read().decode()
                self.assertIn("0755  scripts/run_app.sh", modes)

    def test_text_checkout_line_endings_do_not_change_deployment_identity(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            dockerfile = root / "external/hololink/docker/Dockerfile.demo"
            dockerfile.write_text("FROM scratch\nRUN true\n", encoding="utf-8")
            (root / "src/blob.png").write_bytes(b"binary\r\n\x00payload")
            first = build_archive(root)
            self.addCleanup(first.path.unlink, missing_ok=True)
            for rel in ("src/CMakeLists.txt", "src/main.cpp", "scripts/smoke_test.py",
                        "scripts/run_app.sh", "external/hololink/docker/Dockerfile.demo"):
                path = root / rel
                path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
            second = build_archive(root)
            self.addCleanup(second.path.unlink, missing_ok=True)
            self.assertEqual(first.content_manifest_sha256, second.content_manifest_sha256)
            with tarfile.open(second.path, "r:gz") as archive:
                self.assertNotIn(b"\r\n", archive.extractfile("src/main.cpp").read())
                self.assertNotIn(
                    b"\r\n",
                    archive.extractfile("external/hololink/docker/Dockerfile.demo").read())
                self.assertEqual(
                    archive.extractfile("src/blob.png").read(), b"binary\r\n\x00payload")

    def test_git_index_restores_executable_python_and_extensionless_shebang_modes(self):
        if not __import__("shutil").which("git"):
            self.skipTest("git unavailable")
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            python_entry = root / "scripts/smoke_test.py"
            python_entry.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
            extensionless = root / "scripts/lab-helper"
            extensionless.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            python_entry.chmod(0o755)
            extensionless.chmod(0o755)
            initialise_git(root)
            # Simulate a Windows worktree that cannot represent the indexed executable bit.
            python_entry.chmod(0o644)
            extensionless.chmod(0o644)
            python_entry.write_bytes(python_entry.read_bytes().replace(b"\n", b"\r\n"))
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            with tarfile.open(summary.path, "r:gz") as archive:
                for rel in ("scripts/smoke_test.py", "scripts/lab-helper"):
                    self.assertEqual(archive.getmember(rel).mode, 0o755)
                    self.assertNotIn(b"\r\n", archive.extractfile(rel).read())

    def test_archive_provenance_uses_the_launchers_strict_dirty_encoding(self):
        if not __import__("shutil").which("git"):
            self.skipTest("git unavailable")
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            initialise_git(root)
            for expected in (b"GIT_DIRTY=0\n", b"GIT_DIRTY=1\n"):
                summary = build_archive(root)
                self.addCleanup(summary.path.unlink, missing_ok=True)
                with tarfile.open(summary.path, "r:gz") as archive:
                    provenance = archive.extractfile(".labctl-source-provenance").read()
                self.assertIn(expected, provenance)
                self.assertNotIn(b"GIT_DIRTY=false", provenance)
                self.assertNotIn(b"GIT_DIRTY=true", provenance)
                # This is the exact closed vocabulary consumed by scripts/run_app.sh.
                value = next(line.split(b"=", 1)[1] for line in provenance.splitlines()
                             if line.startswith(b"GIT_DIRTY="))
                self.assertIn(value, (b"0", b"1"))
                (root / "src/main.cpp").write_text("int changed() {}\n", encoding="utf-8")

    def test_untracked_deployed_file_marks_git_dirty(self):
        if not __import__("shutil").which("git"):
            self.skipTest("git unavailable")
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            initialise_git(root)
            (root / "scripts/untracked.sh").write_text("#!/bin/sh\n")
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            self.assertTrue(summary.git_dirty)

    def test_dirty_nested_hololink_checkout_marks_git_dirty(self):
        if not __import__("shutil").which("git"):
            self.skipTest("git unavailable")
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            nested = root / "external/hololink"
            initialise_git(nested)
            initialise_git(root)
            (nested / "docker/build.sh").write_text("#!/bin/sh\necho modified\n")
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            self.assertTrue(summary.git_dirty)

    def test_clean_nested_checkout_at_wrong_gitlink_commit_marks_git_dirty(self):
        if not __import__("shutil").which("git"):
            self.skipTest("git unavailable")
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            nested = root / "external/hololink"
            initialise_git(nested)
            initialise_git(root)
            (nested / "docker/build.sh").write_text(
                "#!/bin/sh\necho newer\n", encoding="utf-8")
            for args in (("add", "."), ("commit", "-qm", "new nested commit")):
                result = git(nested, *args)
                self.assertEqual(result.returncode, 0, result.stderr)
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            self.assertTrue(summary.git_dirty)

    def test_remote_contract_stages_replaces_managed_roots_and_preserves_state(self):
        self.assertIn(".labctl-stage.", REMOTE_EXTRACT_COMMAND)
        self.assertIn(".labctl-generations", REMOTE_EXTRACT_COMMAND)
        self.assertIn("sha256sum -c", REMOTE_EXTRACT_COMMAND)
        if platform.system() != "Linux":
            return
        with tempfile.TemporaryDirectory() as raw:
            base = pathlib.Path(raw)
            controller = base / "controller"
            controller.mkdir()
            make_deploy_repo(controller)
            (controller / "src/new.cpp").write_text("new\n")
            summary = build_archive(controller)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            home = base / "home"
            target = home / "determinism-lab"
            (target / "src").mkdir(parents=True)
            (target / "src/stale.cpp").write_text("stale\n")
            for name in ("build", "models", "results"):
                (target / name).mkdir()
                (target / name / "keep").write_text(name)
            result = subprocess.run(
                ["bash", "-c", REMOTE_EXTRACT_COMMAND], input=summary.path.read_bytes(),
                capture_output=True,
                env={**os.environ, "HOME": str(home),
                     "APPROVE_TARGET_ROOT_TAKEOVER": "1"},
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertFalse((target / "src/stale.cpp").exists())
            self.assertTrue((target / "src/new.cpp").is_file())
            for name in ("build", "models", "results"):
                self.assertEqual((target / name / "keep").read_text(), name)
            self.assertTrue(list((target / ".labctl-generations").glob("*/src/stale.cpp")))
            for name in (
                ".labctl-root-owner", ".labctl-source-provenance",
                ".labctl-deployment.json", ".labctl-modes", ".labctl-manifest.sha256",
            ):
                self.assertEqual(target.joinpath(name).stat().st_mode & 0o777, 0o644)

            # The installed marker must make the exact second deployment a safe no-op without
            # retaining the one-time takeover approval.
            second = subprocess.run(
                ["bash", "-c", REMOTE_EXTRACT_COMMAND], input=summary.path.read_bytes(),
                capture_output=True, env={**os.environ, "HOME": str(home)}, check=False,
            )
            self.assertEqual(second.returncode, 0, second.stderr.decode())
            self.assertIn(b"labctl_deployment_generation=unchanged", second.stdout)

    def test_failed_staged_transfer_does_not_touch_current_generation(self):
        if platform.system() != "Linux":
            return
        with tempfile.TemporaryDirectory() as raw:
            home = pathlib.Path(raw)
            current = home / "determinism-lab/src/current.cpp"
            current.parent.mkdir(parents=True)
            current.write_text("current\n")
            result = subprocess.run(
                ["bash", "-c", REMOTE_EXTRACT_COMMAND], input=b"truncated",
                capture_output=True,
                env={**os.environ, "HOME": str(home),
                     "APPROVE_TARGET_ROOT_TAKEOVER": "1"},
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(current.read_text(), "current\n")
            self.assertFalse((home / "determinism-lab/.labctl-generations").exists())
            self.assertFalse((home / "determinism-lab/.labctl-operation.lock").exists())

    def test_failed_first_transfer_leaves_absent_or_empty_root_retryable(self):
        if platform.system() != "Linux":
            return
        with tempfile.TemporaryDirectory() as raw:
            base = pathlib.Path(raw)
            controller = base / "controller"
            controller.mkdir()
            make_deploy_repo(controller)
            summary = build_archive(controller)
            self.addCleanup(summary.path.unlink, missing_ok=True)

            for root_existed in (False, True):
                with self.subTest(root_existed=root_existed):
                    home = base / ("existing-home" if root_existed else "absent-home")
                    home.mkdir()
                    target = home / "determinism-lab"
                    if root_existed:
                        target.mkdir()

                    failed = subprocess.run(
                        ["bash", "-c", REMOTE_EXTRACT_COMMAND], input=b"truncated",
                        capture_output=True, env={**os.environ, "HOME": str(home)},
                        check=False,
                    )
                    self.assertNotEqual(failed.returncode, 0)
                    if root_existed:
                        self.assertTrue(target.is_dir())
                        self.assertEqual(list(target.iterdir()), [])
                    else:
                        self.assertFalse(target.exists())

                    retry = subprocess.run(
                        ["bash", "-c", REMOTE_EXTRACT_COMMAND],
                        input=summary.path.read_bytes(), capture_output=True,
                        env={**os.environ, "HOME": str(home)}, check=False,
                    )
                    self.assertEqual(retry.returncode, 0, retry.stderr.decode())
                    self.assertTrue((target / ".labctl-root-owner").is_file())

    def test_failed_stage_creation_cleans_bootstrap_and_allows_retry(self):
        if platform.system() != "Linux":
            return
        with tempfile.TemporaryDirectory() as raw:
            base = pathlib.Path(raw)
            controller = base / "controller"
            controller.mkdir()
            make_deploy_repo(controller)
            summary = build_archive(controller)
            self.addCleanup(summary.path.unlink, missing_ok=True)

            home = base / "home"
            home.mkdir()
            target = home / "determinism-lab"
            shadow_bin = base / "shadow-bin"
            shadow_bin.mkdir()
            failing_mktemp = shadow_bin / "mktemp"
            failing_mktemp.write_text("#!/bin/sh\nexit 88\n", encoding="utf-8")
            failing_mktemp.chmod(0o755)
            failed = subprocess.run(
                ["bash", "-c", REMOTE_EXTRACT_COMMAND],
                input=summary.path.read_bytes(), capture_output=True,
                env={**os.environ, "HOME": str(home),
                     "PATH": str(shadow_bin) + os.pathsep + os.environ["PATH"]},
                check=False,
            )
            self.assertEqual(failed.returncode, 88, failed.stderr.decode())
            self.assertFalse(target.exists())

            retry = subprocess.run(
                ["bash", "-c", REMOTE_EXTRACT_COMMAND],
                input=summary.path.read_bytes(), capture_output=True,
                env={**os.environ, "HOME": str(home)}, check=False,
            )
            self.assertEqual(retry.returncode, 0, retry.stderr.decode())
            self.assertTrue((target / ".labctl-root-owner").is_file())

    def test_deploy_rejects_root_marker_with_unterminated_suffix(self):
        if platform.system() != "Linux":
            return
        with tempfile.TemporaryDirectory() as raw:
            base = pathlib.Path(raw)
            controller = base / "controller"
            controller.mkdir()
            make_deploy_repo(controller)
            summary = build_archive(controller)
            self.addCleanup(summary.path.unlink, missing_ok=True)

            home = base / "home"
            target = home / "determinism-lab"
            target.mkdir(parents=True)
            marker = target / ".labctl-root-owner"
            marker.write_bytes(
                b"schema=determinism-lab/deployment-root/v1\nforeign-without-newline"
            )
            marker.chmod(0o644)
            sentinel = target / "keep.txt"
            sentinel.write_text("user data\n", encoding="utf-8")

            result = subprocess.run(
                ["bash", "-c", REMOTE_EXTRACT_COMMAND],
                input=summary.path.read_bytes(), capture_output=True,
                env={**os.environ, "HOME": str(home)}, check=False,
            )
            self.assertEqual(result.returncode, 72, result.stderr.decode())
            self.assertIn(b"marker is malformed or unsafe", result.stderr)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "user data\n")
            self.assertEqual(
                marker.read_bytes(),
                b"schema=determinism-lab/deployment-root/v1\nforeign-without-newline",
            )


class WorkflowTests(unittest.TestCase):
    def workflow(self, fake):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        return LabWorkflow(root, fake, HostRegistry(root / "registry.json"))

    def repository_workflow(self, fake):
        registry_dir = tempfile.TemporaryDirectory()
        self.addCleanup(registry_dir.cleanup)
        return LabWorkflow(
            REPO,
            fake,
            HostRegistry(pathlib.Path(registry_dir.name) / "registry.json"),
        )

    def test_registered_operation_waits_through_one_dashboard_poll(self):
        workflow = self.workflow(FakeSSH())
        host = workflow.registry.add(alias="device", name="Device")
        acquired = threading.Event()

        class WaitingWorkflow(LabWorkflow):
            @_leased_target_operation
            def bounded_read(self, target):
                return target

        waiting = WaitingWorkflow(workflow.repo, workflow.ssh, workflow.registry)

        def hold_like_dashboard_poll():
            with DeviceOperationLease(
                    workflow.registry.path, device_operation_keys(host), timeout=0.25):
                acquired.set()
                time.sleep(0.4)

        holder = threading.Thread(target=hold_like_dashboard_poll)
        holder.start()
        self.assertTrue(acquired.wait(1.0))
        started = time.monotonic()
        self.assertEqual(waiting.bounded_read("device"), "device")
        elapsed = time.monotonic() - started
        holder.join(1.0)
        self.assertFalse(holder.is_alive())
        self.assertGreaterEqual(elapsed, 0.25)

    def test_repair_preflight_reuses_current_runtime_and_preserves_results(self):
        workflow = self.repository_workflow(FakeSSH())
        host = workflow.registry.add(
            alias="device", name="Device", family="dgx-spark", source="synthetic")
        inputs = workflow._build_inputs()
        readiness = {
            "deployment_identity": {
                "content_manifest_sha256": inputs["content_manifest_sha256"]},
            "image_identity": {"image_id": "sha256:" + "a" * 64},
            "application_identities": {
                "single_process": "b" * 64, "distributed": "c" * 64},
            "engine_identities": {
                model: {
                    "path": f"/work/models/da3_{model}_gb10.engine",
                    "engine_sha256": "d" * 64,
                }
                for model in ("DA3-SMALL", "DA3-BASE")
            },
        }
        host = workflow.registry.update(
            str(host["device_uuid"]), readiness=readiness,
            target_fingerprint_sha256="f" * 64)
        integrity = {
            "ok": True,
            "components": {
                component: "ready" for component in (
                    "deployment", "image", "application_single",
                    "application_distributed", "engine_small", "engine_base")
            },
            "issues": [],
        }
        with mock.patch.object(workflow, "doctor_controller", return_value={"ok": True}), \
                mock.patch.object(workflow, "doctor_target", return_value={"ok": True}), \
                mock.patch.object(workflow, "inspect_runtime_integrity", return_value=integrity), \
                mock.patch.object(workflow, "_inspect_image", return_value={
                    "present": True, "image_id": readiness["image_identity"]["image_id"],
                    "schema": "v1", "source_revision": inputs["source_revision"],
                    "gpu_mode": "igpu", "cuda_arch": "121",
                    "hololink_tree_sha256": inputs["hololink_tree_sha256"],
                }):
            plan = workflow.repair_preflight(host)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["decisions"], {
            "deployment": "reuse", "image": "reuse", "applications": "reuse",
            "engines": "reuse", "smoke": "run",
        })
        self.assertEqual(plan["preserves"], [
            "benchmark results", "exported bundles", "runtime logs"])
        self.assertFalse(plan["requires_network"])

    def test_unknown_platform_repair_uses_recorded_explicit_build_contract(self):
        workflow = self.repository_workflow(FakeSSH())
        profile = workflow.repair_build_profile("unknown", {
            "image_mode": "dgpu", "engine_target": "customer-gpu",
            "have_hololink": False, "cuda_arch": "120",
        })
        self.assertEqual(profile["engine_target"], "customer-gpu")
        with self.assertRaisesRegex(ValidationError, "recorded engine target"):
            workflow.repair_build_profile("unknown", {
                "image_mode": "dgpu", "engine_target": "bad target",
                "have_hololink": False, "cuda_arch": "120",
            })

    def test_controller_doctor_owns_the_git_lfs_prerequisite(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            expected_revision = "a" * 40
            (root / "catalog").mkdir(parents=True)
            (root / "catalog/dependency-lock.json").write_text(json.dumps({
                "container": {"source_revision": expected_revision},
            }), encoding="utf-8")
            for relative in (
                "dashboard/server/server.py",
                "dashboard/web/index.html",
                "src/CMakeLists.txt",
                "external/hololink/docker/build.sh",
                "external/operators/ucxx_send_receive/CMakeLists.txt",
            ):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture\n", encoding="utf-8")
            workflow = LabWorkflow(
                root,
                FakeSSH(),
                HostRegistry(root / "registry.json"),
            )

            def executable(name):
                return None if name == "git-lfs" else f"/fixture/{name}"

            revision = subprocess.CompletedProcess(
                [], 0, stdout=expected_revision + "\n", stderr="",
            )
            with mock.patch("labctl.workflow.platform_descriptors", return_value=[]), \
                    mock.patch("labctl.workflow.platform.platform", return_value="fixture"), \
                    mock.patch("labctl.workflow.subprocess.run", return_value=revision), \
                    mock.patch("labctl.workflow.shutil.which", side_effect=executable):
                result = workflow.doctor_controller()

            self.assertFalse(result["checks"]["git_lfs"])
            self.assertFalse(result["ok"])
            self.assertIn("Install Git LFS", result["remediation"])

    def test_probe_always_runs_hsb_before_usb_and_prefers_hsb(self):
        fake = FakeSSH(hsb=True, usb=True, image=True)
        result = self.workflow(fake).probe("device")
        self.assertEqual(result["selected_source"], "hsb")
        commands = [call[1] for call in fake.calls]
        self.assertLess(
            next(i for i, value in enumerate(commands) if "labctl_step=hsb" in value),
            next(i for i, value in enumerate(commands) if "labctl_step=usb" in value),
        )

    def test_probe_prefers_usb_then_synthetic(self):
        usb = self.workflow(FakeSSH(usb=True)).probe("device")
        self.assertEqual(usb["selected_source"], "v4l2")
        synthetic = self.workflow(FakeSSH()).probe("device")
        self.assertEqual(synthetic["selected_source"], "synthetic")

    def test_explicit_probe_modes_do_not_touch_unrequested_sources(self):
        synthetic_ssh = FakeSSH(hsb=True, usb=True, image=True)
        synthetic = self.workflow(synthetic_ssh).probe(
            "device", requested_source="synthetic",
        )
        self.assertEqual(synthetic["selected_source"], "synthetic")
        self.assertEqual(synthetic["hsb"]["status"], "not_probed_by_request")
        self.assertEqual(synthetic["usb"]["status"], "not_probed_by_request")
        synthetic_commands = [command for _target, command, _kwargs in synthetic_ssh.calls]
        self.assertEqual(len(synthetic_commands), 1)
        self.assertFalse(any("labctl_step=hsb" in value for value in synthetic_commands))
        self.assertFalse(any("labctl_step=usb" in value for value in synthetic_commands))

        hsb_ssh = FakeSSH(hsb=True, usb=True, image=True)
        hsb = self.workflow(hsb_ssh).probe("device", requested_source="hsb")
        self.assertEqual(hsb["selected_source"], "hsb")
        self.assertEqual(hsb["usb"]["status"], "not_probed_by_request")
        hsb_commands = [command for _target, command, _kwargs in hsb_ssh.calls]
        self.assertTrue(any("labctl_step=hsb" in value for value in hsb_commands))
        self.assertFalse(any("labctl_step=usb" in value for value in hsb_commands))

        v4l2_ssh = FakeSSH(hsb=True, usb=True, image=True)
        v4l2 = self.workflow(v4l2_ssh).probe("device", requested_source="v4l2")
        self.assertEqual(v4l2["selected_source"], "v4l2")
        self.assertEqual(v4l2["hsb"]["status"], "not_probed_by_request")
        v4l2_commands = [command for _target, command, _kwargs in v4l2_ssh.calls]
        self.assertEqual(len(v4l2_commands), 2)
        self.assertTrue(any("labctl_step=usb" in value for value in v4l2_commands))
        self.assertFalse(any("labctl_step=hsb" in value for value in v4l2_commands))

    def test_explicit_physical_probe_fails_closed_without_cross_source_fallback(self):
        hsb_ssh = FakeSSH(hsb=False, usb=True)
        with self.assertRaisesRegex(LabctlError, "requested HSB source"):
            self.workflow(hsb_ssh).probe("device", requested_source="hsb")
        self.assertFalse(any(
            "labctl_step=usb" in command for _target, command, _kwargs in hsb_ssh.calls
        ))

        v4l2_ssh = FakeSSH(hsb=True, usb=False)
        with self.assertRaisesRegex(LabctlError, "requested V4L2 source"):
            self.workflow(v4l2_ssh).probe("device", requested_source="v4l2")
        self.assertFalse(any(
            "labctl_step=hsb" in command for _target, command, _kwargs in v4l2_ssh.calls
        ))

    def test_v4l2_probe_binds_selected_node_endpoint_fingerprint(self):
        result = self.workflow(FakeSSH(usb=True)).probe(
            "device", requested_source="v4l2",
        )
        self.assertEqual(
            result["usb"]["endpoint_fingerprint_sha256"],
            hashlib.sha256(b"endpoint:/dev/video2").hexdigest(),
        )

        class MissingFingerprint(FakeSSH):
            def run(self, target, command, **kwargs):
                if "labctl_step=usb" in command:
                    self.calls.append((target, command, kwargs))
                    return CompletedRemote(
                        0, v4l2_probe_stdout(include_fingerprints=False), "",
                    )
                return super().run(target, command, **kwargs)

        with self.assertRaisesRegex(LabctlError, "requested V4L2 source"):
            self.workflow(MissingFingerprint(usb=True)).probe(
                "device", requested_source="v4l2",
            )

    def test_probe_returns_complete_bounded_exact_v4l2_mode_evidence(self):
        result = self.workflow(FakeSSH(usb=True)).probe("device")
        usb = result["usb"]
        self.assertEqual(usb["status"], "detected")
        self.assertEqual(usb["device"], "/dev/video2")
        self.assertEqual(usb["requested_device"], "/dev/video0")
        self.assertEqual(usb["requested_device_origin"], "default")
        self.assertTrue(usb["device_reconciled"])
        self.assertEqual(usb["enumerated_devices"], ["/dev/video2"])
        self.assertEqual(usb["capture_devices"], ["/dev/video2"])
        self.assertEqual(usb["configured_mode"], {
            "device": "/dev/video2", "fourcc": "MJPG", "width": 1920,
            "height": 1080, "fps": 30.0,
        })
        self.assertTrue(usb["configured_mode_supported"])
        self.assertEqual(usb["modes"], [{
            "fourcc": "MJPG", "width": 1920, "height": 1080, "fps": 30.0,
        }])
        self.assertTrue(usb["enumeration_complete"])
        self.assertRegex(usb["enumeration_sha256"], r"^[0-9a-f]{64}$")

    def test_probe_requires_the_exact_enumerated_discrete_v4l2_rate(self):
        workflow = self.workflow(FakeSSH(usb=True, v4l2_rates=(60.0,)))
        thirty = workflow.probe("device", video_fps=30.0)
        self.assertFalse(thirty["usb"]["configured_mode_supported"])
        sixty = workflow.probe("device", video_fps=60.0)
        self.assertTrue(sixty["usb"]["configured_mode_supported"])
        self.assertEqual(sixty["usb"]["configured_mode"]["fps"], 60.0)

    def test_probe_refuses_to_guess_between_multiple_capture_nodes(self):
        # The conventional /dev/video0 default is not saved/verified intent and therefore cannot
        # silently choose one camera when another capture-capable node exists.
        fake = FakeSSH(usb=True, usb_devices=("/dev/video0", "/dev/video2"))
        ambiguous = self.workflow(fake).probe("device")
        self.assertEqual(ambiguous["usb"]["status"], "ambiguous_capture_nodes")
        self.assertEqual(
            ambiguous["usb"]["capture_devices"], ["/dev/video0", "/dev/video2"])
        self.assertEqual(ambiguous["selected_source"], "synthetic")

        unavailable = self.workflow(FakeSSH(
            usb=True, usb_devices=("/dev/video2",),
        )).probe("device", video_device="/dev/video9")
        self.assertEqual(
            unavailable["usb"]["status"], "configured_capture_node_unavailable")
        self.assertEqual(unavailable["usb"]["requested_device_origin"], "explicit")
        self.assertEqual(unavailable["selected_source"], "synthetic")

        selected = self.workflow(FakeSSH(
            usb=True, usb_devices=("/dev/video2", "/dev/video4"),
        )).probe("device", video_device="/dev/video4")
        self.assertEqual(selected["usb"]["status"], "detected")
        self.assertEqual(selected["usb"]["device"], "/dev/video4")
        self.assertEqual(selected["usb"]["requested_device_origin"], "explicit")

        saved = self.workflow(FakeSSH(
            usb=True, usb_devices=("/dev/video2", "/dev/video4"),
        )).probe(
            "device", video_device="/dev/video2", video_device_origin="saved")
        self.assertEqual(saved["usb"]["device"], "/dev/video2")
        self.assertEqual(saved["usb"]["requested_device_origin"], "saved")

    def test_probe_rejects_partial_video_node_enumeration_as_incomplete(self):
        class PartialEnumeration(FakeSSH):
            def run(self, target, command, **kwargs):
                if "labctl_step=usb" in command:
                    self.calls.append((target, command, kwargs))
                    return CompletedRemote(
                        0,
                        "labctl_usb_status=probe_failed\n"
                        "labctl_usb_reason=format_enumeration_incomplete\n"
                        "labctl_usb_candidates=2\n"
                        "labctl_usb_successes=1\n"
                        "labctl_usb_failures=1\n",
                        "",
                    )
                return super().run(target, command, **kwargs)

        fake = PartialEnumeration(usb=True)
        result = self.workflow(fake).probe("device")
        self.assertEqual(result["usb"]["status"], "probe_failed")
        self.assertEqual(result["usb"]["reason"], "format_enumeration_incomplete")
        self.assertEqual(result["selected_source"], "synthetic")
        # The remote half must also refuse mixed success/failure before emitting a detected
        # envelope.
        command = next(value for _target, value, _kwargs in fake.calls
                       if "labctl_step=usb" in value)
        self.assertIn('if [ "$failures" -gt 0 ]', command)
        self.assertIn("format_enumeration_incomplete", command)

        class ContradictoryEnvelope(FakeSSH):
            def run(self, target, command, **kwargs):
                if "labctl_step=usb" in command:
                    self.calls.append((target, command, kwargs))
                    return CompletedRemote(0, v4l2_probe_stdout(
                        devices=("/dev/video2",), candidates=2, successes=1,
                        failures=1,
                    ), "")
                return super().run(target, command, **kwargs)

        contradictory = self.workflow(ContradictoryEnvelope(usb=True)).probe("device")
        self.assertEqual(contradictory["usb"]["status"], "invalid_probe_response")
        self.assertEqual(contradictory["selected_source"], "synthetic")

    def test_v4l2_parser_accepts_only_literal_discrete_size_and_interval(self):
        self.assertEqual(parse_v4l2_modes(
            "[0]: 'MJPG'\n"
            "  Size: Stepwise 640x480 - 1920x1080 with step 2/2\n"
            "    Interval: Discrete 0.033s (30.000 fps)\n"
            "  Size: Discrete 1920x1080\n"
            "    Interval: Stepwise 0.017s - 1.000s (30.000 fps)\n"
        ), [])

    def test_probe_never_selects_video_node_without_format_enumerator(self):
        fake = FakeSSH(usb=True, v4l2_ctl=False)
        result = self.workflow(fake).probe("device")
        self.assertEqual(result["usb"]["status"], "probe_unavailable")
        self.assertEqual(result["usb"]["reason"], "v4l2-ctl_missing")
        self.assertEqual(result["selected_source"], "synthetic")
        usb_command = next(
            command for _target, command, _kwargs in fake.calls
            if "labctl_step=usb" in command
        )
        self.assertIn("if ! command -v v4l2-ctl", usb_command)
        self.assertNotIn("if command -v v4l2-ctl", usb_command)

    def test_probe_distinguishes_enumerator_failure_from_absent_hardware(self):
        class FailedEnumerator(FakeSSH):
            def run(self, target, command, **kwargs):
                if "labctl_step=hsb" in command:
                    self.calls.append((target, command, kwargs))
                    return CompletedRemote(
                        0,
                        "labctl_hsb_status=probe_failed\n"
                        "labctl_hsb_reason=enumerator_exit_124\n",
                        "",
                    )
                return super().run(target, command, **kwargs)

        fake = FailedEnumerator()
        result = self.workflow(fake).probe("device")
        self.assertEqual(result["hsb"]["status"], "probe_failed")
        self.assertEqual(result["hsb"]["reason"], "enumerator_exit_124")
        command = next(value for _target, value, _kwargs in fake.calls
                       if "labctl_step=hsb" in value)
        self.assertIn("rc=$?", command)
        self.assertNotIn("2>/dev/null | tail", command)

    def test_probe_ignores_partial_success_output_when_remote_transport_fails(self):
        class BrokenTransport(FakeSSH):
            def run(self, target, command, **kwargs):
                if "labctl_step=hsb" in command:
                    self.calls.append((target, command, kwargs))
                    return CompletedRemote(
                        255,
                        "labctl_hsb_status=detected\n"
                        'labctl_hsb_json={"ip":"192.168.0.2","sensor_number":0}\n',
                        "connection lost",
                    )
                if "labctl_step=usb" in command:
                    self.calls.append((target, command, kwargs))
                    return CompletedRemote(
                        23,
                        "labctl_usb_status=detected\nlabctl_usb_device=/dev/video2\n",
                        "shell failed",
                    )
                return super().run(target, command, **kwargs)

        result = self.workflow(BrokenTransport()).probe("device")
        self.assertEqual(result["hsb"], {"status": "probe_failed", "reason": "remote_exit_255"})
        self.assertEqual(result["usb"]["status"], "probe_failed")
        self.assertEqual(result["usb"]["reason"], "remote_exit_23")
        self.assertIsNone(result["usb"]["device"])
        self.assertEqual(result["selected_source"], "synthetic")

    def test_probe_rejects_contradictory_or_partial_source_evidence(self):
        class Contradictory(FakeSSH):
            def run(self, target, command, **kwargs):
                if "labctl_step=hsb" in command:
                    self.calls.append((target, command, kwargs))
                    return CompletedRemote(
                        0,
                        "labctl_hsb_status=not_detected\n"
                        'labctl_hsb_json={"ip":"192.168.0.2","sensor_number":0}\n',
                        "",
                    )
                if "labctl_step=usb" in command:
                    self.calls.append((target, command, kwargs))
                    return CompletedRemote(0, "labctl_usb_status=detected\n", "")
                return super().run(target, command, **kwargs)

        result = self.workflow(Contradictory()).probe("device")
        self.assertEqual(result["hsb"]["status"], "invalid_probe_response")
        self.assertEqual(result["usb"]["status"], "invalid_probe_response")
        self.assertIsNone(result["usb"]["device"])
        self.assertEqual(result["selected_source"], "synthetic")

    def test_probe_rejects_null_malformed_and_out_of_range_hsb_metadata(self):
        values = (
            '{"ip":null,"sensor_number":0}',
            '{"ip":"not-an-ip","sensor_number":0}',
            '{"ip":"192.0.2.3","sensor_number":true}',
            '{"ip":"192.0.2.3","sensor_number":8}',
            '[]',
        )
        for payload in values:
            with self.subTest(payload=payload):
                result = self.workflow(FakeSSH(hsb_json=payload)).probe("device")
                self.assertEqual(result["selected_source"], "synthetic")
                self.assertEqual(result["hsb"]["status"], "invalid_probe_response")

    def test_target_doctor_requires_nvidia_container_runtime(self):
        result = self.workflow(FakeSSH(nvidia_runtime=False)).doctor_target("device")
        self.assertFalse(result["ok"])
        self.assertFalse(result["checks"]["nvidia_runtime"])

    def test_target_doctor_requires_bash_timeout_find_and_stat(self):
        class MissingTimeout(FakeSSH):
            def run(self, target, command, **kwargs):
                result = super().run(target, command, **kwargs)
                result.stdout = result.stdout.replace("labctl_tool_timeout=yes",
                                                      "labctl_tool_timeout=no")
                return result
        result = self.workflow(MissingTimeout()).doctor_target("device")
        self.assertFalse(result["ok"])
        self.assertFalse(result["checks"]["timeout"])

    def test_target_doctor_requires_noninteractive_sudo_and_systemd_lifecycle(self):
        for field in (
            "sudo_noninteractive",
            "tool_systemctl",
            "tool_systemd-run",
        ):
            class MissingLifecycle(FakeSSH):
                def run(self, target, command, **kwargs):
                    result = super().run(target, command, **kwargs)
                    result.stdout = result.stdout.replace(
                        f"labctl_{field}=yes", f"labctl_{field}=no")
                    return result
            with self.subTest(field=field):
                result = self.workflow(MissingLifecycle()).doctor_target("device")
                self.assertFalse(result["ok"])

    def test_target_doctor_reports_expand_environment_without_requiring_it(self):
        # --expand-environment=no arrived in systemd 254; the launcher stays correct on older
        # service managers, so the capability is observed rather than required.
        class OldSystemd(FakeSSH):
            def run(self, target, command, **kwargs):
                result = super().run(target, command, **kwargs)
                result.stdout = result.stdout.replace(
                    "labctl_systemd_run_no_expand=yes", "labctl_systemd_run_no_expand=no")
                return result
        result = self.workflow(OldSystemd()).doctor_target("device")
        self.assertTrue(result["ok"])
        self.assertNotIn("systemd_run_no_expand", result["checks"])
        self.assertEqual(result["facts"]["systemd_run_no_expand"], "no")

    def test_target_doctor_reports_v4l2_as_source_specific(self):
        result = self.workflow(FakeSSH(v4l2_ctl=False)).doctor_target("device")
        self.assertTrue(result["ok"])
        self.assertFalse(result["source_prerequisites"]["v4l2"]["ready"])

    def test_target_doctor_reports_custom_app_python_and_git_separately(self):
        result = self.workflow(FakeSSH()).doctor_target("device")
        self.assertTrue(result["custom_app_prerequisites"]["ready"])

        class OldPython(FakeSSH):
            def run(self, target, command, **kwargs):
                response = super().run(target, command, **kwargs)
                response.stdout = response.stdout.replace(
                    "labctl_python=Python 3.12.7", "labctl_python=Python 3.10.14"
                )
                return response

        old = self.workflow(OldPython()).doctor_target("device")
        self.assertTrue(old["ok"])
        self.assertFalse(old["custom_app_prerequisites"]["ready"])
        self.assertFalse(old["custom_app_prerequisites"]["python_3_11_through_3_14"])

    def test_mutating_workflows_are_dry_run_by_default(self):
        fake = FakeSSH()
        workflow = self.workflow(fake)
        apps = workflow.build_apps(
            "device", apply=False, have_hololink=True, cuda_arch="120"
        )
        smoke = workflow.smoke(
            "device", host_id=1, device_uuid=str(uuid.uuid4()), apply=False
        )
        green = workflow.smoke(
            "device", host_id=1, device_uuid=str(uuid.uuid4()), apply=False,
            load=True, greenctx_total_sms=48, greenctx_critical_sms=16,
        )
        self.assertEqual(apps["status"], "dry_run")
        self.assertEqual(smoke["topologies"], ["single_process", "distributed"])
        self.assertEqual(green["greenctx_split"], [16, 32])
        self.assertEqual(fake.calls, [])

    def test_green_context_smoke_requires_one_complete_explicit_pair(self):
        workflow = self.workflow(FakeSSH())
        common = {"target": "device", "host_id": 1,
                  "device_uuid": str(uuid.uuid4()), "apply": False}
        with self.assertRaisesRegex(ValidationError, "requires both"):
            workflow.smoke(**common, greenctx_total_sms=48)
        with self.assertRaisesRegex(ValidationError, "critical < total"):
            workflow.smoke(**common, greenctx_total_sms=48, greenctx_critical_sms=48)

    def test_clock_configuration_binds_selected_profile_on_mixed_gpu_host(self):
        class ClockSSH(FakeSSH):
            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                if "install_clock_lock_service.sh" in command:
                    thor_name = base64.b64encode(b"NVIDIA Thor iGPU").decode()
                    rtx_name = base64.b64encode(b"NVIDIA RTX PRO 6000 Blackwell").decode()
                    rows = (
                        "v1\t11111111-2222-3333-4444-555555555555\tdevfreq\t0\t"
                        f"GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\t{thor_name}\t"
                        "thor-1242-v1\t1242\t-\t1700000000",
                        "v1\t11111111-2222-3333-4444-555555555555\tnvidia-smi\t1\t"
                        f"GPU-11111111-2222-3333-4444-555555555555\t{rtx_name}\t"
                        "rtx-pro-6000-v1\t2325\t13365\t1700000000",
                    )
                    return CompletedRemote(
                        0,
                        "labctl_clock_lock_verified=yes\n" + "".join(
                            f"labctl_clock_evidence={row}\n" for row in rows
                        ),
                        "",
                    )
                return super().run(target, command, **kwargs)

        workflow = self.workflow(ClockSSH())
        expected = {
            "backend": "nvidia-smi", "profile": "rtx-pro-6000-v1",
            "nvsmi_index": 1, "target_sm_mhz": 2325, "target_mem_mhz": 13365,
        }
        result = workflow.configure_clocks(
            "device", apply=True, approve_sudo=True, expected_profile=expected,
            expected_content_manifest_sha256="9" * 64,
        )
        self.assertTrue(result["verified"])
        self.assertEqual(result["selected_attestation"]["nvsmi_index"], 1)
        self.assertIn(
            "APPROVE_UNMARKED_TAKEOVER=0",
            next(command for _target, command, _kwargs in workflow.ssh.calls
                 if "install_clock_lock_service.sh" in command),
        )
        workflow.configure_clocks(
            "device", apply=True, approve_sudo=True,
            approve_clock_file_takeover=True, expected_profile=expected,
            expected_content_manifest_sha256="9" * 64,
        )
        self.assertIn(
            "APPROVE_UNMARKED_TAKEOVER=1",
            [command for _target, command, _kwargs in workflow.ssh.calls
             if "install_clock_lock_service.sh" in command][-1],
        )
        wrong = dict(expected, nvsmi_index=0)
        with self.assertRaisesRegex(RemoteError, "selected measurement GPU profile"):
            workflow.configure_clocks(
                "device", apply=True, approve_sudo=True, expected_profile=wrong,
                expected_content_manifest_sha256="9" * 64,
            )

    def test_applied_smoke_requires_exact_complete_evidence_and_unit_success(self):
        class SmokeSSH(FakeSSH):
            def __init__(self):
                super().__init__()
                self.distributed = False

            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                if "run_app.sh\" start" in command:
                    self.distributed = "DISTRIBUTED=1" in command
                    return CompletedRemote(0, "", "")
                if "labctl_smoke_critical_b64=" in command:
                    sidecar = valid_sidecar(
                        device,
                        distributed=self.distributed,
                        load=True,
                        frames=frames,
                        image_id=image_id,
                        deployment_hash=manifest_sha,
                        engine_path=engine_path,
                        engine_sha=engine_sha,
                    )
                    sidecar["run_id"] = "run"
                    sidecar["binary_sha256"] = identities[
                        "distributed" if self.distributed else "single_process"
                    ]
                    return CompletedRemote(
                        0,
                        "\n".join((
                            "labctl_smoke_file=/tmp/run.bin",
                            f"labctl_smoke_critical_b64={encoded_records(frames)}",
                            f"labctl_smoke_sidecar_b64={encoded_sidecar(sidecar)}",
                            # AI admission is intentionally soft real-time: the release gate
                            # needs a bounded valid sample, not a fabricated one-to-one stream.
                            f"labctl_smoke_ai_b64={encoded_records(30, ai_only=True)}",
                        )) + "\n",
                        "",
                    )
                if "labctl_gpu_row=" in command:
                    return CompletedRemote(0, gpu_inventory_stdout(self.gpus), "")
                return CompletedRemote(0, "", "")

        device = str(uuid.uuid4())
        frames = 37
        image_id = "sha256:" + "c" * 64
        manifest_sha = "d" * 64
        engine_path = "/work/models/da3_DA3-BASE_dgpu.engine"
        engine_sha = "e" * 64
        identities = {"single_process": "a" * 64, "distributed": "b" * 64}
        fake = SmokeSSH()
        with tempfile.TemporaryDirectory() as raw:
            workflow = LabWorkflow(
                REPO, fake, HostRegistry(pathlib.Path(raw) / "registry.json")
            )
            result = workflow.smoke(
                "device",
                host_id=1,
                device_uuid=device,
                apply=True,
                frames=frames,
                load=True,
                image_id=image_id,
                deployment_manifest_sha256=manifest_sha,
                engine_path=engine_path,
                engine_sha256=engine_sha,
                binary_identities=identities,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(
            [item["evidence"]["records"] for item in result["topologies"]],
            [frames, frames],
        )
        checks = [command for _target, command, _kwargs in fake.calls
                  if "labctl_smoke_critical_b64=" in command]
        self.assertEqual(len(checks), 2)
        starts = [command for _target, command, _kwargs in fake.calls
                  if "run_app.sh\" start" in command]
        self.assertEqual(len(starts), 2)
        for start in starts:
            for assignment in (
                "SOURCE=sim", "IMAGE=sha256:" + "c" * 64, "GPU=0",
                "SIM_TRANSPORT=memory", "SIM_WIDTH=640", "SIM_HEIGHT=480",
                "SIM_BYTES=''", "SIM_CHUNK=8192", "MPS=0", "DGPU_UUID=''", "KNOBS=''",
                "KERNEL=roi", "BODIES=65536", "AI_SIZE=714", "TRANSPORT=''",
                "PTP_MONITOR=''", "LATENCY_PROBE=''", "STATIC_ENGINE=''",
                "CRITICAL_CORE=''", "LOAD_CORE=''", "CRITICAL_SMS=''", "LOAD_SMS=''",
                "SOURCE_PROVENANCE_FILE=''", "GIT_REVISION=''", "GIT_DIRTY=''",
            ):
                self.assertIn(assignment, start)
        for command in checks:
            self.assertIn("SMOKE_RETAIN_UNITS=1", next(
                start for _target, start, _kwargs in fake.calls
                if "run_app.sh\" start" in start
                and (("DISTRIBUTED=1" in start) == ("dist-critical" in command))
            ))
            self.assertIn(f"expected={frames * metrics_wire.RECORD_SIZE}", command)
            self.assertIn('stat -c %s "$found")" -eq "$expected"', command)
            self.assertIn('show -p ActiveState --value "$unit"', command)
            self.assertIn('show -p Result --value "$unit"', command)
            self.assertIn('show -p ExecMainStatus --value "$unit"', command)
            self.assertIn(f"-ge {30 * metrics_wire.RECORD_SIZE}", command)
            self.assertIn('base64 "$found"', command)
            self.assertNotIn("tail -c", command)

    def test_applied_smoke_surfaces_post_run_stop_failure(self):
        class CleanupFailureSSH(FakeSSH):
            def __init__(self):
                super().__init__()
                self.stop_calls = 0

            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                if 'run_app.sh" stop' in command:
                    self.stop_calls += 1
                    if self.stop_calls == 2:
                        return CompletedRemote(
                            19, "", "managed container critical-path remains"
                        )
                    return CompletedRemote(0, "", "")
                if 'run_app.sh" start' in command:
                    return CompletedRemote(0, "", "")
                if "labctl_smoke_critical_b64=" in command:
                    sidecar = valid_sidecar(device, frames=frames)
                    sidecar["run_id"] = "run"
                    sidecar["binary_sha256"] = identities["single_process"]
                    return CompletedRemote(
                        0,
                        "\n".join((
                            "labctl_smoke_file=/tmp/run.bin",
                            f"labctl_smoke_critical_b64={encoded_records(frames)}",
                            f"labctl_smoke_sidecar_b64={encoded_sidecar(sidecar)}",
                        )) + "\n",
                        "",
                    )
                if "labctl_gpu_row=" in command:
                    return CompletedRemote(0, gpu_inventory_stdout(self.gpus), "")
                return CompletedRemote(0, "", "")

        device = str(uuid.uuid4())
        frames = 30
        identities = {"single_process": "a" * 64, "distributed": "b" * 64}
        fake = CleanupFailureSSH()
        workflow = self.repository_workflow(fake)

        with self.assertRaisesRegex(
            RemoteError,
            "post-smoke application cleanup on device exited 19: "
            "managed container critical-path remains",
        ):
            workflow.smoke(
                "device",
                host_id=1,
                device_uuid=device,
                apply=True,
                frames=frames,
                image_id="sha256:" + "c" * 64,
                deployment_manifest_sha256="d" * 64,
                binary_identities=identities,
            )

        self.assertEqual(fake.stop_calls, 2)
        self.assertTrue(any('run_app.sh" stop' in command and "SMOKE_MARKER=" in command
                            for _target, command, _kwargs in fake.calls))

    def test_applied_smoke_preserves_evidence_failure_when_cleanup_also_fails(self):
        class EvidenceAndCleanupFailureSSH(FakeSSH):
            def __init__(self):
                super().__init__()
                self.stop_calls = 0

            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                if 'run_app.sh" stop' in command:
                    self.stop_calls += 1
                    if self.stop_calls == 2:
                        return CompletedRemote(23, "", "managed unit remains active")
                    return CompletedRemote(0, "", "")
                if 'run_app.sh" start' in command:
                    return CompletedRemote(0, "", "")
                if "labctl_smoke_critical_b64=" in command:
                    # Exercise the real evidence validator: an empty critical stream is the
                    # primary failure and must not be replaced by the later cleanup error.
                    return CompletedRemote(
                        0,
                        "labctl_smoke_file=/tmp/run.bin\n"
                        "labctl_smoke_critical_b64=\n"
                        "labctl_smoke_sidecar_b64=\n",
                        "",
                    )
                if "labctl_gpu_row=" in command:
                    return CompletedRemote(0, gpu_inventory_stdout(self.gpus), "")
                return CompletedRemote(0, "", "")

        device = str(uuid.uuid4())
        identities = {"single_process": "a" * 64, "distributed": "b" * 64}
        fake = EvidenceAndCleanupFailureSSH()
        workflow = self.repository_workflow(fake)

        with self.assertRaisesRegex(
            ValidationError, "critical smoke payload has 0 bytes"
        ) as caught:
            workflow.smoke(
                "device",
                host_id=1,
                device_uuid=device,
                apply=True,
                frames=30,
                image_id="sha256:" + "c" * 64,
                deployment_manifest_sha256="d" * 64,
                binary_identities=identities,
            )

        notes = getattr(caught.exception, "__notes__", [])
        self.assertTrue(any(
            "post-smoke application cleanup on device exited 23: "
            "managed unit remains active" in note
            for note in notes
        ), notes)
        self.assertEqual(fake.stop_calls, 2)
        self.assertTrue(any('run_app.sh" stop' in command and "SMOKE_MARKER=" in command
                            for _target, command, _kwargs in fake.calls))

    def test_applied_smoke_pins_the_reviewed_measurement_gpu_on_a_multi_gpu_host(self):
        class MultiGpuSmokeSSH(FakeSSH):
            def __init__(self):
                super().__init__(gpus=(
                    (0, "GPU-aaaaaaaa-0000-0000-0000-000000000000", "NVIDIA RTX PRO 6000"),
                    (1, "GPU-bbbbbbbb-1111-1111-1111-111111111111", "NVIDIA RTX PRO 6000"),
                ))
                self.distributed = False

            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                if 'run_app.sh" start' in command:
                    self.distributed = "DISTRIBUTED=1" in command
                    return CompletedRemote(0, "", "")
                if "labctl_smoke_critical_b64=" in command:
                    sidecar = valid_sidecar(
                        device, distributed=self.distributed, frames=frames)
                    sidecar["run_id"] = "run"
                    sidecar["binary_sha256"] = identities[
                        "distributed" if self.distributed else "single_process"
                    ]
                    return CompletedRemote(0, "\n".join((
                        "labctl_smoke_file=/tmp/run.bin",
                        f"labctl_smoke_critical_b64={encoded_records(frames)}",
                        f"labctl_smoke_sidecar_b64={encoded_sidecar(sidecar)}",
                    )) + "\n", "")
                if "labctl_gpu_row=" in command:
                    return CompletedRemote(0, gpu_inventory_stdout(self.gpus), "")
                return CompletedRemote(0, "", "")

        device = str(uuid.uuid4())
        frames = 30
        identities = {"single_process": "a" * 64, "distributed": "b" * 64}
        fake = MultiGpuSmokeSSH()
        workflow = self.repository_workflow(fake)
        result = workflow.smoke(
            "device", host_id=1, device_uuid=device, apply=True, frames=frames,
            nvsmi_index=1, image_id="sha256:" + "c" * 64,
            deployment_manifest_sha256="d" * 64, binary_identities=identities,
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["measurement_gpu_uuid"],
                         "GPU-bbbbbbbb-1111-1111-1111-111111111111")
        starts = [command for _target, command, _kwargs in fake.calls
                  if 'run_app.sh" start' in command]
        self.assertEqual(len(starts), 2)
        for start in starts:
            self.assertIn("DGPU_UUID=GPU-bbbbbbbb-1111-1111-1111-111111111111", start)

    def test_applied_smoke_sends_no_gpu_pin_to_a_single_gpu_host(self):
        # An integrated single-GPU host resolves its device through CDI, which rejects a UUID
        # device id outright, so the launcher must be left to select all devices there.
        fake = FakeSSH()
        workflow = self.repository_workflow(fake)
        self.assertEqual(
            workflow._resolve_measurement_gpu_pin("device", nvsmi_index=0), "")

    def test_smoke_gpu_pin_refuses_a_measurement_index_absent_from_the_inventory(self):
        fake = FakeSSH(gpus=(
            (0, "GPU-aaaaaaaa-0000-0000-0000-000000000000", "NVIDIA RTX PRO 6000"),
            (1, "GPU-bbbbbbbb-1111-1111-1111-111111111111", "NVIDIA RTX PRO 6000"),
        ))
        workflow = self.repository_workflow(fake)
        with self.assertRaisesRegex(RemoteError, "index 3 is not present"):
            workflow._resolve_measurement_gpu_pin("device", nvsmi_index=3)

    def test_smoke_gpu_pin_refuses_to_disagree_with_the_clock_attestation(self):
        # Clocks are qualified on one device. Pinning another would measure a GPU whose clock
        # state was never attested, which is a stop rather than a warning.
        fake = FakeSSH(gpus=(
            (0, "GPU-aaaaaaaa-0000-0000-0000-000000000000", "NVIDIA RTX PRO 6000"),
            (1, "GPU-bbbbbbbb-1111-1111-1111-111111111111", "NVIDIA RTX PRO 6000"),
        ))
        workflow = self.repository_workflow(fake)
        with self.assertRaisesRegex(RemoteError, "clock attestation was recorded on"):
            workflow._resolve_measurement_gpu_pin(
                "device", nvsmi_index=1,
                expected_uuid="GPU-aaaaaaaa-0000-0000-0000-000000000000")

    def test_smoke_gpu_pin_refuses_an_integrated_measurement_gpu(self):
        fake = FakeSSH(gpus=(
            (0, "GPU-aaaaaaaa-0000-0000-0000-000000000000", "NVIDIA Thor"),
            (1, "GPU-bbbbbbbb-1111-1111-1111-111111111111", "NVIDIA RTX PRO 6000"),
        ))
        workflow = self.repository_workflow(fake)
        with self.assertRaisesRegex(RemoteError, "integrated"):
            workflow._resolve_measurement_gpu_pin("device", nvsmi_index=0)

    def test_onboard_preflight_is_live_read_only_and_reports_source_plan(self):
        class PreflightWorkflow(LabWorkflow):
            def __init__(self, *args, root_state="absent", **kwargs):
                super().__init__(*args, **kwargs)
                self.root_state = root_state
                self.preflight_calls = []

            def doctor_controller(self):
                self.preflight_calls.append("controller")
                return {"ok": True, "scope": "controller"}

            def doctor_target(self, _target, **_kwargs):
                self.preflight_calls.append("target")
                return {
                    "ok": True,
                    "scope": "target",
                    "facts": {
                        "product": "NVIDIA IGX Thor Developer Kit Mini",
                        "target_fingerprint_sha256": "9" * 64,
                    },
                    "source_prerequisites": {
                        "hsb": {"ready": True, "missing_tools": []},
                        "v4l2": {"ready": True, "required_tool": "v4l2-ctl"},
                    },
                }

            def inspect_target_root(self, _target, **_kwargs):
                self.preflight_calls.append("target_root")
                return {"target_dir": "~/determinism-lab", "state": self.root_state}

            def platform_build_profile(self, _family):
                return {
                    "gpu_mode": "igpu", "engine_target": "igpu",
                    "hololink": True, "cuda_arch": "110",
                }

            def platform_qualification(self, _family):
                return "qualified"

            def platform_clock_profile(self, _family):
                return {"profile": "fixture"}

        with tempfile.TemporaryDirectory() as raw:
            registry = HostRegistry(pathlib.Path(raw) / "registry.json")
            host = registry.add(
                alias="device", name="Device", family="igx-thor-t5000",
            )
            workflow = PreflightWorkflow(REPO, FakeSSH(), registry)
            plan = workflow.onboard_preflight(
                host, requested_source="v4l2", allow_network=False,
                approve_image_replace=False, approve_sudo=False, allow_unlocked=True,
                gpu_mode="auto", gpu_target="auto", hololink_mode="auto",
                cuda_arch=None, rebuild_image=False, rebuild_engines=False,
            )
            self.assertEqual(plan["schema"], "determinism-lab/onboard-plan/v2")
            self.assertEqual(workflow.preflight_calls, ["controller", "target", "target_root"])
            self.assertTrue(plan["ok"])
            self.assertTrue(plan["ready_to_apply"])
            self.assertEqual(plan["source_plan"]["requested"], "v4l2")
            self.assertEqual(
                plan["source_plan"]["prerequisites"]["required_tool"], "v4l2-ctl",
            )
            self.assertIn("--apply", plan["required_approvals"])
            self.assertNotIn("register target", plan["planned_mutations"])
            self.assertEqual(registry.resolve("device")["readiness"], {})

            workflow.root_state = "unmarked_nonempty"
            blocked = workflow.onboard_preflight(
                host, requested_source="synthetic", allow_network=False,
                approve_image_replace=False, approve_sudo=False, allow_unlocked=True,
                gpu_mode="auto", gpu_target="auto", hololink_mode="auto",
                cuda_arch=None, rebuild_image=False, rebuild_engines=False,
            )
            self.assertTrue(any(
                "approve-target-root-takeover" in blocker
                for blocker in blocked["blockers"]
            ))
            approved = workflow.onboard_preflight(
                host, requested_source="synthetic", allow_network=False,
                approve_image_replace=False, approve_sudo=False, allow_unlocked=True,
                gpu_mode="auto", gpu_target="auto", hololink_mode="auto",
                cuda_arch=None, rebuild_image=False, rebuild_engines=False,
                approve_target_root_takeover=True,
            )
            self.assertTrue(approved["ready_to_apply"])

            workflow.root_state = "unsafe_marker_invalid"
            unsafe = workflow.onboard_preflight(
                host, requested_source="synthetic", allow_network=False,
                approve_image_replace=False, approve_sudo=False, allow_unlocked=True,
                gpu_mode="auto", gpu_target="auto", hololink_mode="auto",
                cuda_arch=None, rebuild_image=False, rebuild_engines=False,
                approve_target_root_takeover=True,
            )
            self.assertFalse(unsafe["ready_to_apply"])
            self.assertTrue(any(
                "unsafe_marker_invalid" in blocker for blocker in unsafe["blockers"]
            ))

    def test_onboard_preflight_failure_leaves_registry_readiness_unchanged(self):
        fake = FakeSSH()
        workflow = self.workflow(fake)
        host = workflow.registry.add(alias="device", name="Device", family="igx-thor-t5000")
        with self.assertRaisesRegex(Exception, "controller doctor failed"):
            workflow.onboard(
                host, apply=True, allow_network=False, approve_image_replace=False,
                approve_sudo=False, allow_unlocked=True, gpu_mode="igpu", gpu_target="igpu",
                hololink_mode="on", cuda_arch="110",
                rebuild_image=False, rebuild_engines=False,
            )
        saved = workflow.registry.resolve(str(host["device_uuid"]))
        self.assertFalse(saved["setup_complete"])
        self.assertEqual(saved["readiness"], {})

    def test_onboard_rejected_probe_never_becomes_source_ready(self):
        class ProbeFailureWorkflow(LabWorkflow):
            def platform_build_profile(self, _family):
                return {"gpu_mode": "igpu", "engine_target": "igpu",
                        "hololink": True, "cuda_arch": "110"}

            def platform_qualification(self, _family):
                return "qualified"

            def platform_clock_profile(self, _family):
                return None

            def doctor_controller(self):
                return {"ok": True}

            def doctor_target(self, _target, **_kwargs):
                return {"ok": True, "facts": {
                    "product": "NVIDIA IGX Thor Developer Kit Mini",
                    "target_fingerprint_sha256": "9" * 64,
                }}

            def deploy(self, _target, *, apply, **_kwargs):
                return {"status": "deployed", "applied": apply,
                        "content_manifest_sha256": "d" * 64}

            def build_image(self, _target, **_kwargs):
                return {"status": "built", "applied": True,
                        "identity": {"image_id": "sha256:" + "c" * 64}}

            def probe(self, _target, **_kwargs):
                return {
                    "selected_source": "synthetic", "probed_at": "now",
                    "hsb": {"status": "probe_failed", "reason": "remote_exit_255"},
                    "usb": {"status": "not_detected"},
                    "capabilities": {"rt_kernel": False},
                }

            def build_apps(self, *_args, **_kwargs):
                raise AssertionError("build must not follow a rejected probe")

        base = self.workflow(FakeSSH())
        workflow = ProbeFailureWorkflow(base.repo, base.ssh, base.registry)
        host = workflow.registry.add(
            alias="device", name="Device", family="igx-thor-t5000"
        )
        with self.assertRaisesRegex(LabctlError, "refusing an unproven fallback"):
            workflow.onboard(
                host, apply=True, allow_network=True, approve_image_replace=False,
                approve_sudo=False, allow_unlocked=True, gpu_mode="auto",
                gpu_target="auto", hololink_mode="auto", cuda_arch=None,
                rebuild_image=False, rebuild_engines=False,
            )
        saved = workflow.registry.resolve(str(host["device_uuid"]))
        self.assertFalse(saved["setup_complete"])
        self.assertNotEqual(saved["readiness"].get("source_probe"), "ready")
        self.assertEqual(saved["readiness"]["steps"]["probe"], "failed")

    def test_onboard_success_records_component_readiness(self):
        class SuccessfulWorkflow(LabWorkflow):
            def platform_build_profile(self, family):
                return {
                    "gpu_mode": "igpu", "engine_target": "igpu",
                    "hololink": True, "cuda_arch": "110",
                } if family == "igx-thor-t5000" else None

            def platform_qualification(self, family):
                return "qualified" if family == "igx-thor-t5000" else "experimental"

            def platform_clock_profile(self, family):
                return {
                    "profile_id": "thor-1242-v1", "backend": "devfreq", "gpu_index": 0,
                    "target_sm_mhz": 1242, "target_mem_mhz": None,
                } if family == "igx-thor-t5000" else None

            def doctor_controller(self):
                return {"ok": True}

            def doctor_target(self, target, **_kwargs):
                return {"ok": True, "facts": {
                    "product": "NVIDIA IGX Thor Developer Kit Mini",
                    "target_fingerprint_sha256": (
                        "8" * 64 if target == "hsb-device" else "9" * 64
                    ),
                }}

            @_leased_target_operation
            def deploy(self, target, *, apply, **_kwargs):
                return {"status": "deployed", "applied": True}

            @_leased_target_operation
            def build_image(self, target, **kwargs):
                return {"status": "built", "applied": True,
                        "identity": {"image_id": "sha256:" + "c" * 64}}

            def probe(self, target, **_kwargs):
                selected = getattr(self, "probe_source", "synthetic")
                return {
                    "selected_source": selected,
                    "probed_at": "now",
                    "hsb": {
                        "status": "detected" if selected == "hsb" else "not_detected",
                        **({"ip": "192.168.0.2", "sensor_number": 0}
                           if selected == "hsb" else {}),
                    },
                    "usb": {
                        "status": "detected" if selected == "v4l2" else "not_detected",
                        **({"device": "/dev/video2"} if selected == "v4l2" else {}),
                    },
                    "capabilities": {
                        "ptp_active": getattr(self, "probe_ptp_active", False),
                        "rt_kernel": False,
                    },
                }

            @_leased_target_operation
            def build_apps(self, target, **kwargs):
                return {"status": "built", "applied": True, "identities": {
                    "single_process": "a" * 64, "distributed": "b" * 64,
                }}

            @_leased_target_operation
            def build_engines(self, target, **kwargs):
                return {"status": "built", "applied": True, "identities": {
                    model: {"path": f"/work/models/da3_{model}_igpu.engine",
                            "engine_sha256": ("d" if model == "DA3-SMALL" else "e") * 64}
                    for model in ("DA3-SMALL", "DA3-BASE")
                }}

            @_leased_target_operation
            def smoke(self, target, **kwargs):
                return {"ok": True, "applied": True, "topologies": [
                    {"topology": "single_process", "evidence": {"git_dirty": False}},
                    {"topology": "distributed", "evidence": {"git_dirty": False}},
                ]}

            def configure_clocks(self, target, **kwargs):
                return {"status": "applied", "applied": True, "verified": True,
                        "evidence": ["fixture-clock-evidence"]}

        base = self.workflow(FakeSSH())
        workflow = SuccessfulWorkflow(base.repo, base.ssh, base.registry)
        host = workflow.registry.add(alias="device", name="Device", family="igx-thor-t5000")
        workflow.onboard(
            host, apply=True, allow_network=True, approve_image_replace=False,
            approve_sudo=False, allow_unlocked=True, gpu_mode="igpu", gpu_target="igpu",
            hololink_mode="on", cuda_arch="110",
            rebuild_image=False, rebuild_engines=False,
        )
        saved = workflow.registry.resolve(str(host["device_uuid"]))
        self.assertTrue(saved["setup_complete"])
        self.assertEqual(saved["readiness"]["status"], "experimental")
        self.assertEqual(saved["readiness"]["applications"]["distributed"], "ready")
        self.assertEqual(saved["readiness"]["smoke"]["single_process"], "ready")
        self.assertEqual(saved["readiness"]["engine_target"], "igpu")
        self.assertEqual(
            saved["readiness"]["engine_paths"]["DA3-BASE"],
            "/work/models/da3_DA3-BASE_igpu.engine",
        )
        self.assertEqual(saved["readiness"]["validated_sources"], ["synthetic"])
        self.assertEqual(saved["readiness"]["lifecycle"]["last_action"], "onboard")
        self.assertNotIn("pending_action", saved["readiness"]["lifecycle"])
        self.assertNotIn("pending_validation_restore", saved["readiness"]["lifecycle"])

        # HSB PTP is qualified per result row.  It must not make an otherwise qualified platform
        # permanently unpromotable merely because onboarding uses a synthetic safety smoke.
        workflow.probe_source = "hsb"
        workflow.probe_ptp_active = True
        hsb_host = workflow.registry.add(
            alias="hsb-device", name="HSB Device", family="igx-thor-t5000"
        )
        workflow.onboard(
            hsb_host, apply=True, allow_network=True, approve_image_replace=False,
            approve_sudo=True, allow_unlocked=False, gpu_mode="igpu", gpu_target="igpu",
            hololink_mode="on", cuda_arch="110",
            rebuild_image=False, rebuild_engines=False,
        )
        hsb_saved = workflow.registry.resolve(str(hsb_host["device_uuid"]))
        self.assertEqual(hsb_saved["readiness"]["status"], "ready")
        self.assertEqual(hsb_saved["readiness"]["qualification_scope"], "synthetic_only")
        self.assertEqual(
            hsb_saved["readiness"]["source_evidence"]["hsb"]["smoke_status"],
            "not_tested",
        )
        self.assertEqual(
            hsb_saved["readiness"]["source_evidence"]["hsb"]["validation"]["status"],
            "not_tested",
        )
        self.assertEqual(
            hsb_saved["readiness"]["source_evidence"]["v4l2"]["validation"]["status"],
            "unavailable",
        )
        self.assertEqual(hsb_saved["readiness"]["validated_sources"], ["synthetic"])
        self.assertNotIn("pending_action", hsb_saved["readiness"]["lifecycle"])
        self.assertNotIn(
            "pending_validation_restore", hsb_saved["readiness"]["lifecycle"],
        )
        self.assertEqual(hsb_saved["readiness"]["family"], "igx-thor-t5000")
        self.assertEqual(hsb_saved["readiness"]["platform_qualification"], "qualified")
        self.assertEqual(
            hsb_saved["readiness"]["ptp"]["status"], "run_verification_required"
        )
        self.assertFalse(hsb_saved["readiness"]["ptp"]["qualified"])


class BuildProfileTests(unittest.TestCase):
    def test_known_family_profiles_and_unknown_override(self):
        expected = {
            "igx-thor-t7000": {
                "gpu_mode": "dgpu", "engine_target": "dgpu",
                "hololink": True, "cuda_arch": "120",
            },
            "igx-thor-t5000": {
                "gpu_mode": "igpu", "engine_target": "igpu",
                "hololink": True, "cuda_arch": "110",
            },
            "dgx-spark": {
                "gpu_mode": "igpu", "engine_target": "gb10",
                "hololink": False, "cuda_arch": "121",
            },
        }
        with tempfile.TemporaryDirectory() as raw:
            workflow = LabWorkflow(REPO, FakeSSH(), HostRegistry(pathlib.Path(raw) / "registry.json"))
            for family, profile in expected.items():
                with self.subTest(family=family):
                    self.assertEqual(workflow.platform_build_profile(family), profile)
                    self.assertEqual(
                        workflow.application_build_options(family, "auto", None),
                        (profile["hololink"], profile["cuda_arch"]),
                    )
                    self.assertEqual(
                        workflow.image_cuda_arch(family, None), profile["cuda_arch"]
                    )
            with self.assertRaises(ValidationError):
                workflow.application_build_options("", "auto", None)
            self.assertEqual(
                workflow.application_build_options("", "off", "125"), (False, "125")
            )
            with self.assertRaises(ValidationError):
                workflow.application_build_options("", "off", "121;$(id)")

    def test_active_ptp_service_is_not_clock_lock_evidence(self):
        qualification = LabWorkflow._ptp_qualification({
            "selected_source": "hsb", "capabilities": {"ptp_active": True},
        })
        self.assertFalse(qualification["qualified"])
        self.assertEqual(qualification["status"], "run_verification_required")

    def test_build_command_contains_explicit_feature_and_architecture(self):
        class BuildSSH(FakeSSH):
            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                return CompletedRemote(0, (
                    "labctl_app_single_sha256=" + "a" * 64 + "\n"
                    "labctl_app_distributed_sha256=" + "b" * 64 + "\n"
                ), "")

        class Workflow(LabWorkflow):
            def _build_inputs(self):
                return {
                    "source_revision": "1" * 40,
                    "hololink_tree_sha256": "2" * 64,
                    "content_manifest_sha256": "3" * 64,
                }

            def _inspect_image(self, target, **_kwargs):
                return {
                    "present": True, "schema": "v1", "source_revision": "1" * 40,
                    "hololink_tree_sha256": "2" * 64, "gpu_mode": "igpu",
                    "cuda_arch": "121", "image_id": "sha256:" + "c" * 64,
                }

        with tempfile.TemporaryDirectory() as raw:
            ssh = BuildSSH()
            workflow = Workflow(pathlib.Path(raw), ssh,
                                HostRegistry(pathlib.Path(raw) / "registry.json"))
            result = workflow.build_apps(
                "spark", apply=True, have_hololink=False, cuda_arch="121"
            )
            command = ssh.calls[-1][1]
            self.assertIn("HAVE_HOLOLINK=0", command)
            self.assertIn("CUDA_ARCH=121", command)
            self.assertIn("sha256:" + "c" * 64, command)
            self.assertIn("with_target_lock.sh", command)
            self.assertIn("build_apps_transactional.sh", command)
            self.assertIn("EXPECTED_CONTENT_MANIFEST_SHA256=" + "3" * 64, command)
            self.assertEqual(result["identities"]["distributed"], "b" * 64)

    def test_image_rebuild_command_restores_backup_and_selects_t7000_dgpu(self):
        class BuildSSH(FakeSSH):
            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                return CompletedRemote(0, (
                    "labctl_image_status=built\n"
                    "labctl_image_backup=hololink-demo:2.7.0-backup-lock-scoped\n"
                    "labctl_image_id=sha256:" + "c" * 64 + "\n"
                    "labctl_image_schema=v1\n"
                    "labctl_image_source_revision=" + "1" * 40 + "\n"
                    "labctl_image_gpu_mode=dgpu\n"
                    "labctl_image_cuda_arch=120\n"
                    "labctl_image_hololink_tree_sha256=" + "2" * 64 + "\n"
                ), "")

        class Workflow(LabWorkflow):
            def _build_inputs(self):
                return {
                    "source_revision": "1" * 40,
                    "hololink_tree_sha256": "2" * 64,
                    "content_manifest_sha256": "3" * 64,
                }

            def _inspect_image(self, target, **_kwargs):
                raise AssertionError("applied builds must not inspect outside the target lock")

        with tempfile.TemporaryDirectory() as raw:
            ssh = BuildSSH()
            workflow = Workflow(pathlib.Path(raw), ssh,
                                HostRegistry(pathlib.Path(raw) / "registry.json"))
            result = workflow.build_image(
                "t7000", apply=True, allow_network=True, approve_replace=True,
                gpu_mode="dgpu", cuda_arch="120", force=True,
            )
            command = ssh.calls[-1][1]
            self.assertIn("with_target_lock.sh", command)
            self.assertLess(command.index("with_target_lock.sh"), command.index("inspect_current"))
            inner = shlex.split(command)[-1]
            syntax = subprocess.run(
                ["bash", "-n", "-c", inner], capture_output=True, text=True, check=False
            )
            self.assertEqual(syntax.returncode, 0, syntax.stderr)
            first_guard = inner.index("grep -Fx CONTENT_MANIFEST_SHA256=")
            backup_mutation = inner.index(
                'if [ "$image_present" -eq 1 ]; then\n  docker tag "$IMAGE"'
            )
            stop = 'bash "$HOME/determinism-lab/scripts/run_app.sh" stop'
            self.assertLess(first_guard, backup_mutation)
            self.assertLess(first_guard, inner.index(stop))

            # Execute the exact generated critical section against a stale deployment.  Docker
            # inspection is read-only and may occur, but neither backup tagging nor application
            # shutdown may be reached before the content guard succeeds.
            shell_root = pathlib.Path(raw) / "stale-target"
            target_repo = shell_root / "determinism-lab"
            fake_bin = shell_root / "fake-bin"
            (target_repo / "scripts").mkdir(parents=True)
            fake_bin.mkdir()
            (target_repo / ".labctl-source-provenance").write_text(
                "CONTENT_MANIFEST_SHA256=" + "3" * 64 + "\n", encoding="utf-8"
            )
            (target_repo / ".labctl-manifest.sha256").write_text(
                "0" * 64 + "  stale.txt\n", encoding="utf-8"
            )
            (target_repo / ".labctl-modes").write_text(
                "0644  stale.txt\n", encoding="utf-8"
            )
            (target_repo / "stale.txt").write_text("stale\n", encoding="utf-8")
            docker_log = shell_root / "docker.log"
            stop_log = shell_root / "stop.log"
            fake_docker = fake_bin / "docker"
            fake_docker.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$*\" >>\"$IMAGE_TEST_DOCKER_LOG\"\n"
                "if [ \"$1\" = image ] && [ \"$2\" = inspect ]; then exit 1; fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            fake_docker.chmod(0o755)
            fake_run_app = target_repo / "scripts/run_app.sh"
            fake_run_app.write_text(
                "#!/bin/sh\nprintf 'stop\\n' >>\"$IMAGE_TEST_STOP_LOG\"\n",
                encoding="utf-8",
            )
            fake_run_app.chmod(0o755)
            environment = os.environ.copy()
            environment.update({
                "HOME": str(shell_root),
                "PATH": str(fake_bin) + os.pathsep + environment["PATH"],
                "IMAGE_TEST_DOCKER_LOG": str(docker_log),
                "IMAGE_TEST_STOP_LOG": str(stop_log),
            })
            stale = subprocess.run(
                ["bash", "-c", inner], capture_output=True, text=True,
                check=False, env=environment,
            )
            self.assertNotEqual(stale.returncode, 0)
            self.assertEqual(docker_log.read_text(encoding="utf-8").splitlines(), [
                "image inspect hololink-demo:2.7.0"
            ])
            self.assertFalse(stop_log.exists())
            self.assertIn("APPROVE_REPLACE=1", command)
            self.assertIn("FORCE=1", command)
            self.assertIn("restore_image", command)
            self.assertIn("trap restore_image EXIT", command)
            self.assertIn("labctl-candidate", command)
            self.assertIn("CUDA_VISIBLE_DEVICES=0 bash docker/build.sh --dgpu", command)
            self.assertIn(stop, command)
            self.assertLess(command.index(stop), command.index("docker/build.sh"))
            self.assertNotIn(stop + " || true", command)
            self.assertFalse(ssh.calls[-1][2]["check"])
            self.assertEqual(result["identity"]["image_id"], "sha256:" + "c" * 64)
            self.assertEqual(
                result["backup"], "hololink-demo:2.7.0-backup-lock-scoped"
            )

    def test_image_apply_reuses_lock_scoped_identity_without_build_approvals(self):
        class LockedIdentitySSH(FakeSSH):
            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                return CompletedRemote(0, (
                    "labctl_image_status=already_verified\n"
                    "labctl_image_id=sha256:" + "c" * 64 + "\n"
                    "labctl_image_schema=v1\n"
                    "labctl_image_source_revision=" + "1" * 40 + "\n"
                    "labctl_image_gpu_mode=dgpu\n"
                    "labctl_image_cuda_arch=120\n"
                    "labctl_image_hololink_tree_sha256=" + "2" * 64 + "\n"
                ), "")

        class Workflow(LabWorkflow):
            def _build_inputs(self):
                return {
                    "source_revision": "1" * 40,
                    "hololink_tree_sha256": "2" * 64,
                    "content_manifest_sha256": "3" * 64,
                }

            def _inspect_image(self, target, **_kwargs):
                raise AssertionError("applied builds must use the lock-scoped inspection")

        with tempfile.TemporaryDirectory() as raw:
            ssh = LockedIdentitySSH()
            workflow = Workflow(pathlib.Path(raw), ssh,
                                HostRegistry(pathlib.Path(raw) / "registry.json"))
            result = workflow.build_image(
                "t7000", apply=True, allow_network=False, approve_replace=False,
                gpu_mode="dgpu", cuda_arch="120",
            )
            self.assertEqual(result["status"], "already_verified")
            self.assertFalse(result["applied"])
            self.assertEqual(result["identity"]["image_id"], "sha256:" + "c" * 64)
            command = ssh.calls[-1][1]
            self.assertIn("ALLOW_NETWORK=0", command)
            self.assertIn("APPROVE_REPLACE=0", command)

    def test_image_apply_maps_lock_scoped_race_authorization_failures(self):
        class RaceSSH(FakeSSH):
            response = CompletedRemote(81, "", "labctl_image_error=provenance_invalid\n")

            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                return self.response

        class Workflow(LabWorkflow):
            def _build_inputs(self):
                return {
                    "source_revision": "1" * 40,
                    "hololink_tree_sha256": "2" * 64,
                    "content_manifest_sha256": "3" * 64,
                }

            def _inspect_image(self, target, **_kwargs):
                raise AssertionError("applied builds must use the lock-scoped inspection")

        with tempfile.TemporaryDirectory() as raw:
            ssh = RaceSSH()
            workflow = Workflow(pathlib.Path(raw), ssh,
                                HostRegistry(pathlib.Path(raw) / "registry.json"))
            with self.assertRaisesRegex(ValidationError, "existing image tag"):
                workflow.build_image(
                    "t7000", apply=True, allow_network=True, approve_replace=True,
                    gpu_mode="dgpu", cuda_arch="120", force=False,
                )
            ssh.response = CompletedRemote(
                82, "", "labctl_image_error=network_approval_required\n"
            )
            with self.assertRaisesRegex(ApprovalRequired, "allow-network"):
                workflow.build_image(
                    "t7000", apply=True, allow_network=False, approve_replace=False,
                    gpu_mode="dgpu", cuda_arch="120", force=False,
                )

    def test_fresh_auto_onboarding_recognises_and_persists_t7000(self):
        class Workflow(LabWorkflow):
            def platform_build_profile(self, family):
                return {
                    "gpu_mode": "dgpu", "engine_target": "dgpu",
                    "hololink": True, "cuda_arch": "120",
                } if family == "igx-thor-t7000" else None

            def platform_qualification(self, family):
                return "qualified" if family == "igx-thor-t7000" else "experimental"

            def platform_clock_profile(self, _family):
                return None

            def doctor_controller(self): return {"ok": True}
            def doctor_target(self, target, **_kwargs):
                return {"ok": True, "facts": {
                    "product": "NVIDIA IGX Thor Developer Kit",
                    "compatible": "nvidia,p3740-0002",
                    "target_fingerprint_sha256": "9" * 64,
                }}
            def deploy(self, target, **kwargs):
                return {"content_manifest_sha256": "d" * 64, "git_dirty": False}
            def build_image(self, target, **kwargs):
                self.image_args = kwargs
                return {"identity": {"image_id": "sha256:" + "c" * 64}}
            def probe(self, target, **_kwargs):
                return {"selected_source": "synthetic", "probed_at": "now",
                        "hsb": {"status": "not_detected"},
                        "usb": {"status": "not_detected"},
                        "capabilities": {"ptp_active": False, "rt_kernel": False}}
            def build_apps(self, target, **kwargs):
                self.app_args = kwargs
                return {"identities": {"single_process": "a" * 64,
                                       "distributed": "b" * 64}}
            def build_engines(self, target, **kwargs):
                return {"identities": {
                    model: {"path": f"/work/models/da3_{model}_dgpu.engine",
                            "engine_sha256": "e" * 64}
                    for model in ("DA3-SMALL", "DA3-BASE")}}
            def smoke(self, target, **kwargs):
                return {"topologies": [
                    {"topology": "single_process", "evidence": {"git_dirty": False}},
                    {"topology": "distributed", "evidence": {"git_dirty": False}},
                ], "ok": True}

        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            registry = HostRegistry(root / "registry.json")
            host = registry.add(alias="new-device", name="New")
            workflow = Workflow(root, FakeSSH(), registry)
            workflow.onboard(
                host, apply=True, allow_network=True, approve_image_replace=False,
                approve_sudo=False, allow_unlocked=True, gpu_mode="auto", gpu_target="auto",
                hololink_mode="auto", cuda_arch=None,
                rebuild_image=False, rebuild_engines=False,
            )
            saved = registry.resolve(str(host["device_uuid"]))
            self.assertEqual(saved["family"], "igx-thor-t7000")
            self.assertEqual(workflow.image_args["gpu_mode"], "dgpu")
            self.assertEqual(workflow.image_args["cuda_arch"], "120")
            self.assertTrue(workflow.app_args["have_hololink"])
            self.assertEqual(workflow.app_args["cuda_arch"], "120")


class EngineProvenanceTests(unittest.TestCase):
    def metadata(self, model: str, profile=None) -> dict:
        return {
            "schema": "determinism-lab/engine-build/v1",
            "engine": f"da3_{model}_dgpu.engine",
            "engine_sha256": ("a" if model == "DA3-SMALL" else "b") * 64,
            "gpu_target": "dgpu", "model": model,
            "source_revision": "3" * 40, "exporter_revision": "3" * 40,
            "graph_surgeon_revision": "4" * 40,
            "model_repository": f"repo/{model}",
            "model_revision": ("5" if model == "DA3-SMALL" else "6") * 40,
            "dependency_lock_sha256": "7" * 64,
            "constraints_sha256": "8" * 64,
            "image_id": "sha256:" + "c" * 64,
            "onnx_version": "1.19.1",
            "onnxruntime_version": "1.24.4",
            "onnx_ir_version": 12,
            "onnx_opset_imports": [{"domain": "", "version": 17}],
            "cuda_visible_devices": "0",
            "profile": profile or {"minimum": 294, "optimum": 714, "maximum": 1400},
        }

    def workflow(self, metadata):
        class SSH(FakeSSH):
            def run(inner, target, command, **kwargs):
                inner.calls.append((target, command, kwargs))
                lines = ["labctl_engine_state_verified=yes"]
                for model, key in (("DA3-SMALL", "small"), ("DA3-BASE", "base")):
                    value = metadata[model]
                    lines.extend([
                        f"labctl_engine_{key}_state_sha256=" + ("d" if key == "small" else "e") * 64,
                        f"labctl_engine_{key}_status=present",
                        f"labctl_engine_{key}_sha256={value['engine_sha256']}",
                        f"labctl_engine_{key}_metadata_b64="
                        + base64.b64encode(json.dumps(value).encode()).decode(),
                    ])
                return CompletedRemote(0, "\n".join(lines) + "\n", "")

        class Workflow(LabWorkflow):
            def _build_inputs(self):
                return {
                    "source_revision": "1" * 40, "hololink_tree_sha256": "2" * 64,
                    "exporter_revision": "3" * 40,
                    "graph_surgeon_revision": "4" * 40,
                    "model_repositories": {m: f"repo/{m}" for m in metadata},
                    "model_revisions": {"DA3-SMALL": "5" * 40, "DA3-BASE": "6" * 40},
                    "dependency_lock_sha256": "7" * 64,
                    "constraints_sha256": "8" * 64,
                    "content_manifest_sha256": "9" * 64,
                }
            def _inspect_image(self, target, **_kwargs):
                return {"present": True, "schema": "v1", "source_revision": "1" * 40,
                        "hololink_tree_sha256": "2" * 64, "gpu_mode": "dgpu",
                        "cuda_arch": "120", "image_id": "sha256:" + "c" * 64}

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = pathlib.Path(temp.name)
        return Workflow(root, SSH(), HostRegistry(root / "registry.json"))

    def test_exact_engine_provenance_is_reused_and_identity_returned(self):
        metadata = {model: self.metadata(model) for model in ("DA3-SMALL", "DA3-BASE")}
        result = self.workflow(metadata).build_engines(
            "device", apply=False, allow_network=False, gpu_target="dgpu"
        )
        self.assertEqual(result["status"], "already_verified")
        self.assertEqual(result["identities"]["DA3-BASE"]["engine_sha256"], "b" * 64)

    def test_applied_engine_reuse_is_rechecked_under_target_lock(self):
        metadata = {model: self.metadata(model) for model in ("DA3-SMALL", "DA3-BASE")}
        workflow = self.workflow(metadata)
        result = workflow.build_engines(
            "device", apply=True, allow_network=False, gpu_target="dgpu"
        )
        self.assertEqual(result["status"], "already_verified")
        command = [command for _target, command, _kwargs in workflow.ssh.calls
                   if "build_engines_transactional.sh" in command][-1]
        self.assertIn("with_target_lock.sh", command)
        self.assertIn("VERIFY_ONLY=1", command)
        self.assertIn("EXPECTED_SMALL_STATE_SHA256=" + "d" * 64, command)
        self.assertIn("EXPECTED_BASE_STATE_SHA256=" + "e" * 64, command)

    def test_custom_or_stale_profile_is_not_reused(self):
        metadata = {model: self.metadata(model) for model in ("DA3-SMALL", "DA3-BASE")}
        metadata["DA3-BASE"]["profile"] = {"minimum": 14, "optimum": 14, "maximum": 14}
        result = self.workflow(metadata).build_engines(
            "device", apply=False, allow_network=False, gpu_target="dgpu"
        )
        self.assertEqual(result["status"], "provenance_invalid")
        self.assertIn("field-approved", " ".join(result["errors"]))

    def test_engine_built_on_wrong_visible_device_is_not_reused(self):
        metadata = {model: self.metadata(model) for model in ("DA3-SMALL", "DA3-BASE")}
        metadata["DA3-BASE"]["cuda_visible_devices"] = "1"
        result = self.workflow(metadata).build_engines(
            "device", apply=False, allow_network=False, gpu_target="dgpu"
        )
        self.assertEqual(result["status"], "provenance_invalid")
        self.assertIn("cuda_visible_devices", " ".join(result["errors"]))

    def test_engine_build_requires_verified_stop_before_gpu_mutation(self):
        metadata = {model: self.metadata(model) for model in ("DA3-SMALL", "DA3-BASE")}
        workflow = self.workflow(metadata)
        result = workflow.build_engines(
            "device", apply=True, allow_network=True, gpu_target="dgpu", force=True
        )
        self.assertEqual(result["status"], "built")
        commands = [command for _target, command, _kwargs in workflow.ssh.calls
                    if "build_engines_transactional.sh" in command]
        self.assertEqual(len(commands), 1)
        command = commands[0]
        self.assertIn("with_target_lock.sh", command)
        self.assertIn("EXPECTED_CONTENT_MANIFEST_SHA256=" + "9" * 64, command)
        self.assertIn("VERIFY_ONLY=0", command)


class SmokeEvidenceTests(unittest.TestCase):
    def validate(self, sidecar, *, records=None, ai=None, frames=30, **overrides):
        device_uuid = overrides.pop("device_uuid", sidecar.get("device_uuid", str(uuid.uuid4())))
        load = overrides.pop("load", bool(sidecar.get("load")))
        return validate_smoke_evidence(
            REPO,
            critical_b64=records or encoded_records(frames),
            sidecar_b64=encoded_sidecar(sidecar),
            ai_b64=(ai if ai is not None else
                    (encoded_records(frames, ai_only=True) if load else None)),
            device_uuid=device_uuid,
            host_id=overrides.pop("host_id", 1),
            distributed=overrides.pop("distributed", bool(sidecar.get("distributed"))),
            load=load,
            expected_frames=frames,
            expected_image_id=overrides.pop("expected_image_id", "sha256:" + "c" * 64),
            expected_deployment_manifest_sha256=overrides.pop(
                "expected_deployment_manifest_sha256", "d" * 64
            ),
            expected_binary_sha256=overrides.pop("expected_binary_sha256", "b" * 64),
            expected_engine_path=overrides.pop("expected_engine_path", None),
            expected_engine_sha256=overrides.pop("expected_engine_sha256", None),
            expected_run_id=overrides.pop("expected_run_id", sidecar.get("run_id")),
            **overrides,
        )

    def test_valid_fixed_n_single_process_evidence(self):
        device = str(uuid.uuid4())
        result = self.validate(valid_sidecar(device), device_uuid=device)
        self.assertEqual(result["records"], 30)
        self.assertFalse(result["git_dirty"])

    def test_load_smoke_reports_and_validates_observed_ai_admission_drops(self):
        device = str(uuid.uuid4())
        sidecar = valid_sidecar(device, load=True, frames=40)
        drops = [i // 3 for i in range(30)]
        result = self.validate(
            sidecar, device_uuid=device, load=True, frames=40,
            ai=encoded_records(30, ai_only=True, ai_drops=drops),
            expected_engine_path=sidecar["engine_path"],
            expected_engine_sha256=sidecar["engine_sha256"],
        )
        self.assertEqual(result["ai_admission_drops_observed"], 9)
        self.assertEqual(result["ai_input_attempts_observed"], 39)

        regressed = list(drops)
        regressed[20] = 0
        with self.assertRaisesRegex(ValidationError, "regressed"):
            self.validate(
                sidecar, device_uuid=device, load=True, frames=40,
                ai=encoded_records(30, ai_only=True, ai_drops=regressed),
                expected_engine_path=sidecar["engine_path"],
                expected_engine_sha256=sidecar["engine_sha256"],
            )

        with self.assertRaisesRegex(ValidationError, "at most 40"):
            self.validate(
                sidecar, device_uuid=device, load=True, frames=40,
                ai=encoded_records(41, ai_only=True),
                expected_engine_path=sidecar["engine_path"],
                expected_engine_sha256=sidecar["engine_sha256"],
            )

        excessive_drops = list(range(30))
        with self.assertRaisesRegex(ValidationError, "input attempts.*at most 40"):
            self.validate(
                sidecar, device_uuid=device, load=True, frames=40,
                ai=encoded_records(30, ai_only=True, ai_drops=excessive_drops),
                expected_engine_path=sidecar["engine_path"],
                expected_engine_sha256=sidecar["engine_sha256"],
            )

    def test_smoke_requires_synchronized_result_endpoint(self):
        device = str(uuid.uuid4())
        for value in (False, None, 1):
            sidecar = valid_sidecar(device)
            if value is None:
                sidecar.pop("result_sync")
            else:
                sidecar["result_sync"] = value
            with self.subTest(value=value), self.assertRaisesRegex(
                    ValidationError, "result_sync"):
                self.validate(sidecar, device_uuid=device)

    def test_smoke_requires_complete_current_sidecar_provenance(self):
        device = str(uuid.uuid4())
        for field in (
            "run_id", "start_unix_s", "start_unix_ns", "source", "gpu_target",
            "timestamp_contract", "t0_clock", "t0_semantics", "tm_clock", "tm_semantics",
            "t1_clock", "t1_semantics", "host_duration_clock", "tf_t2_encoding",
            "ai_duration_clock", "pattern", "gpu_uuid", "gpu_name",
            "cuda_driver_version", "kernel_release", "ai_model",
        ):
            sidecar = valid_sidecar(device)
            sidecar.pop(field)
            with self.subTest(field=field), self.assertRaises(ValidationError):
                self.validate(sidecar, device_uuid=device)

    def test_garbage_records_and_empty_sidecar_fail_closed(self):
        device = str(uuid.uuid4())
        with self.assertRaises(ValidationError):
            self.validate(valid_sidecar(device), device_uuid=device,
                          records=base64.b64encode(b"garbage").decode())
        with self.assertRaises(ValidationError):
            self.validate({}, device_uuid=device, records=encoded_records(30))

    def test_identity_hash_and_engine_mismatches_are_rejected(self):
        device = str(uuid.uuid4())
        sidecar = valid_sidecar(device, distributed=True, load=True)
        ai = encoded_records(30, ai_only=True)
        common = {
            "device_uuid": device, "distributed": True, "load": True, "ai": ai,
            "expected_engine_path": sidecar["engine_path"],
            "expected_engine_sha256": sidecar["engine_sha256"],
        }
        self.validate(sidecar, **common)
        for key, value in (
            ("device_uuid", str(uuid.uuid4())),
            ("image_id", "sha256:" + "f" * 64),
            ("deployment_manifest_sha256", "f" * 64),
            ("engine_sha256", "f" * 64),
        ):
            changed = dict(sidecar)
            changed[key] = value
            if key == "image_id":
                changed["image_digest"] = value
            with self.subTest(key=key), self.assertRaises(ValidationError):
                self.validate(changed, **common)

    def test_short_run_wrong_types_git_revision_and_uuid_version_are_rejected(self):
        device = str(uuid.uuid4())
        base = valid_sidecar(device, frames=40)
        with self.assertRaises(ValidationError):
            self.validate(base, device_uuid=device, frames=40, records=encoded_records(30))
        for key, value in (
            ("manifest_complete", 1),
            ("host_id", True),
            ("git_revision", "a" * 64),
            ("run_uuid", str(uuid.uuid1())),
            ("git_dirty", 0),
            ("fps", "60"),
            ("deadline_ms", float("nan")),
            ("deadline_ms", True),
        ):
            changed = dict(base)
            changed[key] = value
            with self.subTest(key=key), self.assertRaises(ValidationError):
                self.validate(changed, device_uuid=device, frames=40,
                              host_id=True if key == "host_id" else 1)

    def test_synthetic_frame_gaps_and_wrong_ai_model_are_rejected(self):
        device = str(uuid.uuid4())
        raw = base64.b64decode(encoded_records(30))
        record = struct.Struct(metrics_wire.RECORD.format)
        values = list(record.unpack_from(raw, 10 * record.size))
        values[0] += 1
        changed = bytearray(raw)
        record.pack_into(changed, 10 * record.size, *values)
        with self.assertRaisesRegex(ValidationError, "contiguous"):
            self.validate(valid_sidecar(device), device_uuid=device,
                          records=base64.b64encode(changed).decode())
        load = valid_sidecar(device, load=True)
        load["ai_model"] = "DA3-SMALL"
        with self.assertRaisesRegex(ValidationError, "DA3-BASE"):
            self.validate(
                load, device_uuid=device, load=True,
                expected_engine_path=load["engine_path"],
                expected_engine_sha256=load["engine_sha256"],
            )

    def test_smoke_host_id_boundaries(self):
        with tempfile.TemporaryDirectory() as raw:
            workflow = LabWorkflow(pathlib.Path(raw), FakeSSH(),
                                   HostRegistry(pathlib.Path(raw) / "registry.json"))
            device = str(uuid.uuid4())
            for value in (0, 256, -1, True):
                with self.subTest(value=value), self.assertRaises(ValidationError):
                    workflow.smoke("device", host_id=value, device_uuid=device, apply=False)
            self.assertEqual(workflow.smoke(
                "device", host_id=255, device_uuid=device, apply=False
            )["status"], "dry_run")


class LegacyClient(DashboardClient):
    def __init__(self, payload):
        super().__init__("http://127.0.0.1:8000")
        self.payload = payload

    def request(self, method, path, payload=None, **kwargs):
        if method == "POST":
            raise _DashboardHTTPError("legacy route missing", 405)
        if "bundle" in path:
            return b"legacy csv", "text/csv"
        return json.dumps(self.payload).encode(), "application/json"


class DashboardClientTests(unittest.TestCase):
    @staticmethod
    def benchmark_status_payload(active=False, phase=None):
        phase = phase or ("capturing" if active else "idle")
        run = None
        if phase != "idle":
            run = {
                "active": active, "phase": phase, "current_host_id": 1,
                "point": "baseline", "repeat": 1, "total_points": 3,
                "completed_points": 1, "scope_completed_points": 1,
                "captured": 500, "target": 2_000, "started_at": 123.0,
                "message": "",
            }
        return {
            "ok": True, "schema": "determinism-lab/benchmark-status/v1",
            "host_id": None, "active": active, "phase": phase, "run": run,
            "graphics": None,
            "queue": {"experiments": 1, "planned_points": 3},
            "results": {
                "total": 1, "comparison-grade": 1, "experimental": 0,
                "invalid": 0, "unknown": 0, "aborted": 0,
                "legacy_unverified": 0,
            },
        }

    def test_benchmark_status_is_typed_bounded_get_with_optional_host(self):
        client = DashboardClient("http://127.0.0.1:8000")
        payload = self.benchmark_status_payload()
        payload["host_id"] = 7
        payload["graphics"] = {
            "enabled": False, "observed_at": 123.0,
            "source": "host_probe", "fresh": True,
        }
        with mock.patch.object(
                client, "request", return_value=(json.dumps(payload).encode(), "application/json")
        ) as request:
            self.assertEqual(client.benchmark_status(7), payload)
        request.assert_called_once_with(
            "GET", "/api/benchmark/status?host_id=7", max_bytes=64 * 1024
        )

        with mock.patch.object(client, "request") as request:
            for host_id in (0, 256, True, "1"):
                with self.subTest(host_id=host_id), self.assertRaises(LabctlError):
                    client.benchmark_status(host_id)
            request.assert_not_called()

        malformed = self.benchmark_status_payload()
        malformed["active"] = "yes"
        with self.assertRaisesRegex(LabctlError, "active field"):
            client._validate_status_payload(malformed, None)

    def test_benchmark_wait_completes_and_terminal_failures_are_nonzero(self):
        client = DashboardClient("http://127.0.0.1:8000")
        active = self.benchmark_status_payload(active=True)
        done = self.benchmark_status_payload(active=False, phase="done")
        with mock.patch.object(client, "benchmark_status", side_effect=[active, done]) as status, \
                mock.patch("labctl.api.time.sleep") as sleep:
            self.assertEqual(client.benchmark_wait(timeout=10, poll=0.25), done)
        self.assertEqual(status.call_count, 2)
        sleep.assert_called_once_with(0.25)

        failed = self.benchmark_status_payload(active=False, phase="failed")
        failed["run"]["message"] = "driver error"
        with mock.patch.object(client, "benchmark_status", return_value=failed), \
                self.assertRaisesRegex(LabctlError, "failed phase: driver error"):
            client.benchmark_wait(timeout=10, poll=1)

    def test_benchmark_wait_timeout_and_numeric_bounds_fail_clearly(self):
        client = DashboardClient("http://127.0.0.1:8000")
        active = self.benchmark_status_payload(active=True)
        with mock.patch.object(client, "benchmark_status", return_value=active), \
                mock.patch("labctl.api.time.monotonic", side_effect=[10.0, 11.0]), \
                self.assertRaisesRegex(
                    LabctlError,
                    r"timed out after 1 seconds; phase=capturing, point=baseline, progress=500/2000",
                ):
            client.benchmark_wait(timeout=1, poll=0.1)

        with mock.patch.object(client, "benchmark_status") as status:
            for timeout, poll, message in (
                (0, 1, "timeout"), (86_401, 1, "timeout"),
                (float("nan"), 1, "timeout"), (10, 0, "poll"),
                (10, 61, "poll"), (10, float("inf"), "poll"),
                (True, 1, "timeout"),
            ):
                with self.subTest(timeout=timeout, poll=poll), \
                        self.assertRaisesRegex(LabctlError, message):
                    client.benchmark_wait(timeout=timeout, poll=poll)
            status.assert_not_called()

    def test_graphics_control_is_typed_before_reaching_dashboard(self):
        client = DashboardClient("http://127.0.0.1:8000")
        with mock.patch.object(client, "post_json", return_value={"ok": True}) as post:
            self.assertEqual(client.benchmark_graphics(7, False), {"ok": True})
        post.assert_called_once_with(
            "/control", {"action": "graphics", "host_id": 7, "enabled": False}
        )
        with mock.patch.object(client, "post_json") as post:
            for host_id, enabled in ((0, False), (256, False), (True, False), (1, "false")):
                with self.subTest(host_id=host_id, enabled=enabled), \
                        self.assertRaises(LabctlError):
                    client.benchmark_graphics(host_id, enabled)
            post.assert_not_called()

    @staticmethod
    def bundle(entries):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            iterable = entries.items() if isinstance(entries, dict) else entries
            for name, data in iterable:
                archive.writestr(name, data)
        return output.getvalue()

    @classmethod
    def valid_bundle(cls, schema, root=""):
        manifest_value = {"schema": schema}
        if root:
            manifest_value["archive_root"] = root
        files = {
            "manifest.json": json.dumps(manifest_value).encode(),
            "summary.json": b"[]\n",
        }
        files["SHA256SUMS"] = "".join(
            f"{hashlib.sha256(data).hexdigest()}  {name}\n"
            for name, data in sorted(files.items())
        ).encode()
        prefix = f"{root}/" if root else ""
        return cls.bundle({prefix + name: data for name, data in files.items()})

    def test_legacy_export_becomes_explicitly_unverified_bundle(self):
        with tempfile.TemporaryDirectory() as raw:
            destination = pathlib.Path(raw) / "bundle.zip"
            LegacyClient([{"p99": 3.0}]).export_bundle(destination)
            with zipfile.ZipFile(destination) as archive:
                roots = {pathlib.PurePosixPath(name).parts[0]
                         for name in archive.namelist()}
                self.assertEqual(len(roots), 1)
                root = roots.pop()
                manifest = json.loads(archive.read(f"{root}/manifest.json"))
                self.assertEqual(manifest["schema"], "determinism-lab/result-bundle/v2")
                self.assertEqual(manifest["archive_root"], root)
                self.assertEqual(manifest["verification"], "legacy_unverified")
                self.assertIn(f"{root}/SHA256SUMS", archive.namelist())

    def test_primary_session_token_meta_and_header(self):
        class Response:
            status = 200

            def __init__(self, body, content_type="text/html"):
                self.body = body
                self.headers = email.message.Message()
                self.headers["Content-Type"] = content_type

            def read(self, _limit=None):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        requests = []

        def open_fake(request, timeout=None):
            requests.append(request)
            if request.full_url.endswith("/api/session"):
                return Response(b"{}", "application/json")
            if request.get_method() == "GET":
                return Response(b'<meta name="determinism-token" content="secret">')
            return Response(b'{"ok":true}', "application/json")

        client = DashboardClient("http://127.0.0.1:8000")
        with mock.patch("urllib.request.urlopen", side_effect=open_fake):
            client.post_json("/benchmark", {"action": "stop"})
        post = requests[-1]
        self.assertEqual(post.get_header("X-determinism-token"), "secret")

    def test_v4l2_is_canonical_probe_output(self):
        fake = FakeSSH(usb=True)
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            workflow = LabWorkflow(root, fake, HostRegistry(root / "registry.json"))
            self.assertEqual(workflow.probe("device")["selected_source"], "v4l2")

    def test_dashboard_url_is_strictly_loopback_origin(self):
        for url in (
            "https://example.com:8000", "http://user@127.0.0.1:8000",
            "https://127.0.0.1:8000",
            "http://127.0.0.1:8000/path", "http://127.0.0.1:99999",
            "http://localhost:8000/#token",
        ):
            with self.subTest(url=url), self.assertRaises(LabctlError):
                DashboardClient(url, token="secret")
        for url in ("http://localhost:8000", "http://127.0.0.1"):
            DashboardClient(url)
        with self.assertRaises(LabctlError):
            DashboardClient("http://[::1]:8000")

    def test_host_and_experiment_selection_is_never_silently_widened(self):
        client = DashboardClient("http://127.0.0.1:8000")
        with self.assertRaisesRegex(LabctlError, "either --host or --experiment-id"):
            client.benchmark_run(1, [7])

    def test_physical_source_validation_requires_one_exact_topology_pair(self):
        client = DashboardClient("http://127.0.0.1:8000")
        with mock.patch.object(client, "post_json", return_value={"ok": True}) as post:
            client.benchmark_validate_source(7, [41, 42], apply=False)
        post.assert_called_once_with("/benchmark", {
            "action": "validate_source", "host_id": 7,
            "exp_ids": [41, 42], "apply": False,
        })
        for host_id, ids, apply in (
            (0, [41, 42], True), (7, [41], True), (7, [41, 41], True),
            (7, [41, -2], True), (7, [41, 42], "yes"),
        ):
            with self.subTest(host_id=host_id, ids=ids, apply=apply), \
                    mock.patch.object(client, "post_json") as post, \
                    self.assertRaisesRegex(LabctlError, "two distinct experiment IDs"):
                client.benchmark_validate_source(host_id, ids, apply=apply)
            post.assert_not_called()

    def test_invalid_benchmark_registration_counts_never_reach_the_dashboard(self):
        client = DashboardClient("http://127.0.0.1:8000")
        cases = (
            (0, 2000, "repeats must be an integer between 1 and 20"),
            (21, 2000, "repeats must be an integer between 1 and 20"),
            (True, 2000, "repeats must be an integer between 1 and 20"),
            (3, 99, "samples must be an integer between 100 and 50000"),
            (3, 50001, "samples must be an integer between 100 and 50000"),
        )
        with mock.patch.object(client, "post_json") as post:
            for repeats, samples, message in cases:
                with self.subTest(repeats=repeats, samples=samples), \
                        self.assertRaisesRegex(LabctlError, message):
                    client.benchmark_register(1, {}, "", repeats, samples)
            post.assert_not_called()

    def test_invalid_benchmark_labels_never_reach_the_dashboard(self):
        client = DashboardClient("http://127.0.0.1:8000")
        cases = (
            (7, "label must be a string"),
            ("line\nbreak", "control characters"),
            ("x" * 121, "at most 120"),
            ("\ud800", "valid UTF-8"),
        )
        with mock.patch.object(client, "post_json") as post:
            for label, message in cases:
                with self.subTest(label=repr(label)), self.assertRaisesRegex(LabctlError, message):
                    client.benchmark_register(1, {}, label, 1, 2000)
            post.assert_not_called()

    def test_benchmark_registration_carries_only_typed_graphics_expectation(self):
        client = DashboardClient("http://127.0.0.1:8000")
        with mock.patch.object(client, "post_json", return_value={"ok": True}) as post:
            client.benchmark_register(7, {"source": "sim"}, "headless", 4, 10_000, False)
        post.assert_called_once_with("/benchmark", {
            "action": "register", "host_id": 7, "config": {"source": "sim"},
            "label": "headless", "repeats": 4, "samples": 10_000,
            "graphics_expected": False,
        })
        with mock.patch.object(client, "post_json") as post, \
                self.assertRaisesRegex(LabctlError, "graphics_expected"):
            client.benchmark_register(7, {}, "", 1, 2000, "false")
        post.assert_not_called()

    def test_bundle_verifier_accepts_flat_v1_and_wrapped_v2(self):
        v1 = self.valid_bundle("determinism-lab/result-bundle/v1")
        DashboardClient._verify_bundle(v1)
        with zipfile.ZipFile(io.BytesIO(v1)) as archive:
            self.assertEqual(_result_bundle_layout(archive.infolist())[0], "")

        root = "determinism-lab-result-bundle-20260806T120000Z"
        v2 = self.valid_bundle(
            "determinism-lab/result-bundle/v2",
            root,
        )
        DashboardClient._verify_bundle(v2)
        with zipfile.ZipFile(io.BytesIO(v2)) as archive:
            resolved_root, members = _result_bundle_layout(archive.infolist())
        self.assertEqual(resolved_root, root)
        self.assertEqual(set(members), {"manifest.json", "summary.json", "SHA256SUMS"})

    def test_bundle_verifier_rejects_missing_mismatch_and_path_traversal(self):
        manifest = b'{"schema":"determinism-lab/result-bundle/v1"}'
        with self.assertRaises(LabctlError):
            DashboardClient._verify_bundle(self.bundle({"manifest.json": manifest}))
        mismatch = self.bundle({
            "manifest.json": manifest,
            "SHA256SUMS": b"0" * 64 + b"  manifest.json\n",
        })
        with self.assertRaisesRegex(LabctlError, "mismatch"):
            DashboardClient._verify_bundle(mismatch)
        traversal_payload = b"bad"
        traversal = self.bundle({
            "manifest.json": manifest,
            "../secret": traversal_payload,
            "SHA256SUMS": (
                f"{hashlib.sha256(manifest).hexdigest()}  manifest.json\n"
                f"{hashlib.sha256(traversal_payload).hexdigest()}  ../secret\n"
            ).encode(),
        })
        with self.assertRaisesRegex(LabctlError, "unsafe path"):
            DashboardClient._verify_bundle(traversal)

        backslash = self.bundle({
            "manifest.json": manifest,
            "bad\\path": b"bad",
            "SHA256SUMS": f"{hashlib.sha256(manifest).hexdigest()}  manifest.json\n".encode(),
        })
        with self.assertRaisesRegex(LabctlError, "unsafe path"):
            DashboardClient._verify_bundle(backslash)

    def test_bundle_verifier_rejects_duplicate_mixed_and_multi_root_layouts(self):
        manifest = b'{"schema":"determinism-lab/result-bundle/v1"}'
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            duplicate = self.bundle([
                ("manifest.json", manifest),
                ("manifest.json", manifest),
                ("SHA256SUMS", b""),
            ])
        with self.assertRaisesRegex(LabctlError, "duplicate paths"):
            DashboardClient._verify_bundle(duplicate)

        mixed = self.bundle({
            "manifest.json": manifest,
            "wrapped/manifest.json": manifest,
            "SHA256SUMS": b"",
        })
        with self.assertRaisesRegex(LabctlError, "mixes flat and wrapped"):
            DashboardClient._verify_bundle(mixed)

        root = "determinism-lab-result-bundle-20260806T120000Z"
        valid_v2 = {
            f"{root}/manifest.json": json.dumps({
                "schema": "determinism-lab/result-bundle/v2", "archive_root": root,
            }).encode(),
            f"{root}/SHA256SUMS": b"",
        }
        with self.assertRaisesRegex(LabctlError, "one top-level directory"):
            DashboardClient._verify_bundle(self.bundle({**valid_v2, "outside.txt": b"bad"}))
        with self.assertRaisesRegex(LabctlError, "one top-level directory"):
            DashboardClient._verify_bundle(self.bundle({
                **valid_v2, "another-root/summary.json": b"[]",
            }))

    def test_bundle_verifier_rejects_schema_layout_mismatches(self):
        root = "determinism-lab-result-bundle-20260806T120000Z"
        with self.assertRaisesRegex(LabctlError, "v1 must use the flat"):
            DashboardClient._verify_bundle(self.valid_bundle(
                "determinism-lab/result-bundle/v1", root
            ))
        with self.assertRaisesRegex(LabctlError, "v2/v3 must use exactly one"):
            DashboardClient._verify_bundle(self.valid_bundle(
                "determinism-lab/result-bundle/v2"
            ))
        wrong_manifest = json.dumps({
            "schema": "determinism-lab/result-bundle/v2",
            "archive_root": "different-bundle-root",
        }).encode()
        wrong_sums = (
            f"{hashlib.sha256(wrong_manifest).hexdigest()}  manifest.json\n"
        ).encode()
        wrong_declared_root = self.bundle({
            f"{root}/manifest.json": wrong_manifest,
            f"{root}/SHA256SUMS": wrong_sums,
        })
        with self.assertRaisesRegex(LabctlError, "archive_root"):
            DashboardClient._verify_bundle(wrong_declared_root)

    def test_invalid_download_does_not_replace_existing_bundle(self):
        class BrokenClient(DashboardClient):
            def request(self, method, path, payload=None, **kwargs):
                return b"PK\x03\x04broken", "application/zip"

        with tempfile.TemporaryDirectory() as raw:
            destination = pathlib.Path(raw) / "bundle.zip"
            destination.write_bytes(b"keep")
            with self.assertRaises(LabctlError):
                BrokenClient("http://127.0.0.1:8000").export_bundle(destination)
            self.assertEqual(destination.read_bytes(), b"keep")

    def test_primary_bundle_export_uses_export_specific_timeout(self):
        class RecordingClient(DashboardClient):
            def __init__(self, body):
                super().__init__("http://127.0.0.1:8000", token="secret", timeout=15)
                self.body = body
                self.calls = []

            def request(self, method, path, payload=None, **kwargs):
                self.calls.append((method, path, payload, kwargs))
                return self.body, "application/zip"

        root = "determinism-lab-result-bundle-20260812T120000Z"
        client = RecordingClient(self.valid_bundle(
            "determinism-lab/result-bundle/v2", root
        ))
        with tempfile.TemporaryDirectory() as raw:
            destination = pathlib.Path(raw) / "bundle.zip"
            self.assertEqual(client.export_bundle(destination), destination)
        self.assertEqual(client.calls[0][3]["timeout"], 120)
        self.assertEqual(client.calls[0][3]["max_bytes"], 300 * 1024 * 1024)


class CliTests(unittest.TestCase):
    @staticmethod
    def _seed_physical_lifecycle_readiness(registry, host):
        image_identity = {
            "image_id": "sha256:" + "c" * 64,
            "gpu_mode": "dgpu", "cuda_arch": "120",
        }

        def seed(readiness):
            readiness.update({
                "status": "ready",
                "selected_source": "hsb",
                "qualification_scope": "physical_and_synthetic",
                "validated_sources": ["synthetic", "hsb"],
                "source_evidence": {
                    "hsb": {"detection_status": "detected", "validation": {
                        "status": "ready", "evidence_path": "fixture.json",
                    }},
                    "synthetic": {"smoke_status": "ready"},
                },
                "smoke": {
                    "single_process": "ready", "distributed": "ready", "load": True,
                },
                "image_identity": image_identity,
                "image_mode": "dgpu",
            })
            return True

        registry.mutate_readiness(str(host["device_uuid"]), seed)
        return image_identity

    def test_repair_cli_commits_current_identities_and_stales_physical_validation(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            registry = HostRegistry(registry_path)
            host = registry.add(
                alias="device", name="Device", family="dgx-spark", source="v4l2")
            self._seed_physical_lifecycle_readiness(registry, host)
            image = {
                "image_id": "sha256:" + "a" * 64,
                "gpu_mode": "igpu", "cuda_arch": "121",
            }
            applications = {"single_process": "b" * 64, "distributed": "c" * 64}
            engines = {
                model: {
                    "path": f"/work/models/da3_{model}_gb10.engine",
                    "engine_sha256": "d" * 64,
                }
                for model in ("DA3-SMALL", "DA3-BASE")
            }
            result = {
                "applied": True, "status": "repaired",
                "decisions": {
                    "deployment": "reuse", "image": "rebuild",
                    "applications": "rebuild", "engines": "rebuild", "smoke": "run",
                },
                "build_profile": {
                    "gpu_mode": "igpu", "engine_target": "gb10",
                    "hololink": False, "cuda_arch": "121",
                },
                "pending_validation_restore": {},
                "steps": {
                    "image": {"identity": image},
                    "applications": {"identities": applications},
                    "engines": {"identities": engines},
                    "smoke": {"topologies": [
                        {"topology": "single_process", "evidence": {"git_dirty": False}},
                        {"topology": "distributed", "evidence": {"git_dirty": False}},
                    ]},
                },
            }
            common = ["--json", "--repo", str(REPO), "--registry", str(registry_path)]
            with mock.patch.object(LabWorkflow, "repair", return_value=result), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(common + [
                    "repair", "device", "--allow-network", "--apply"]), 0)
            readiness = registry.resolve(str(host["device_uuid"]))["readiness"]
            self.assertEqual(readiness["image_identity"], image)
            self.assertEqual(readiness["engine_paths"]["DA3-BASE"],
                             engines["DA3-BASE"]["path"])
            self.assertEqual(
                readiness["source_evidence"]["hsb"]["validation"]["status"], "stale")
            self.assertEqual(readiness["qualification_scope"], "synthetic_only")
            self.assertEqual(readiness["lifecycle"]["last_action"], "repair")
            self.assertNotIn("pending_action", readiness["lifecycle"])

    def test_applied_lifecycle_preinvalidates_before_target_work_and_survives_crash(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            registry = HostRegistry(root / "registry.json")
            host = registry.add(
                alias="device", name="Device", family="igx-thor-t7000")
            self._seed_physical_lifecycle_readiness(registry, host)
            observed = {}

            class CrashingWorkflow(LabWorkflow):
                @_leased_target_operation
                def build_image(self, target, *, apply):
                    observed.update(self.registry.resolve(target)["readiness"])
                    raise RuntimeError("simulated target-side crash")

            workflow = CrashingWorkflow(REPO, FakeSSH(), registry)
            with self.assertRaisesRegex(RuntimeError, "target-side crash"):
                workflow.build_image("device", apply=True)
            self.assertEqual(
                observed["source_evidence"]["hsb"]["validation"]["status"], "stale")
            self.assertEqual(observed["lifecycle"]["pending_action"], "build-image")
            persisted = registry.resolve("device")["readiness"]
            self.assertEqual(
                persisted["source_evidence"]["hsb"]["validation"]["status"], "stale")
            self.assertEqual(persisted["qualification_scope"], "synthetic_only")
            self.assertEqual(persisted["validated_sources"], ["synthetic"])
            self.assertEqual(persisted["lifecycle"]["pending_action"], "build-image")

    def test_verified_noop_lifecycle_restores_only_its_pending_validation(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            registry = HostRegistry(root / "registry.json")
            host = registry.add(
                alias="device", name="Device", family="igx-thor-t7000")
            image_identity = self._seed_physical_lifecycle_readiness(registry, host)
            observed = {}

            class NoopWorkflow(LabWorkflow):
                @_leased_target_operation
                def build_image(self, target, *, apply):
                    observed.update(self.registry.resolve(target)["readiness"])
                    return {
                        "status": "already_verified", "identity": image_identity,
                        "gpu_mode": "dgpu", "cuda_arch": "120",
                    }

            workflow = NoopWorkflow(REPO, FakeSSH(), registry)
            result = workflow.build_image("device", apply=True)
            self.assertEqual(
                observed["source_evidence"]["hsb"]["validation"]["status"], "stale")
            pending_host = registry.resolve("device")
            updated = _record_lifecycle_readiness(
                registry, workflow, pending_host, "build-image", result)
            readiness = updated["readiness"]
            self.assertEqual(
                readiness["source_evidence"]["hsb"]["validation"]["status"], "ready")
            self.assertEqual(readiness["qualification_scope"], "physical_and_synthetic")
            self.assertEqual(readiness["validated_sources"], ["synthetic", "hsb"])
            self.assertNotIn("pending_action", readiness["lifecycle"])

    def test_lifecycle_preinvalidation_preserves_an_already_stale_pointer(self):
        with tempfile.TemporaryDirectory() as raw:
            registry = HostRegistry(pathlib.Path(raw) / "registry.json")
            host = registry.add(
                alias="device", name="Device", family="igx-thor-t7000")
            image_identity = self._seed_physical_lifecycle_readiness(registry, host)
            prior_validation = {
                "status": "stale",
                "evidence_path": "fixture.json",
                "stale_reason": "prior GPU identity drift",
            }

            def make_stale(readiness):
                readiness["source_evidence"]["hsb"]["validation"] = dict(
                    prior_validation
                )
                readiness["qualification_scope"] = "synthetic_only"
                readiness["validated_sources"] = ["synthetic"]
                return None

            registry.mutate_readiness(str(host["device_uuid"]), make_stale)
            observed = {}

            class NoopWorkflow(LabWorkflow):
                @_leased_target_operation
                def build_image(self, target, *, apply):
                    observed.update(self.registry.resolve(target)["readiness"])
                    return {
                        "status": "already_verified", "identity": image_identity,
                        "gpu_mode": "dgpu", "cuda_arch": "120",
                    }

            workflow = NoopWorkflow(REPO, FakeSSH(), registry)
            result = workflow.build_image("device", apply=True)
            self.assertEqual(
                observed["source_evidence"]["hsb"]["validation"], prior_validation,
            )
            self.assertEqual(
                observed["lifecycle"]["pending_validation_restore"]["validations"],
                {},
            )
            updated = _record_lifecycle_readiness(
                registry, workflow, registry.resolve("device"), "build-image", result,
            )
            readiness = updated["readiness"]
            self.assertEqual(
                readiness["source_evidence"]["hsb"]["validation"], prior_validation,
            )
            self.assertEqual(readiness["qualification_scope"], "synthetic_only")
            self.assertEqual(readiness["validated_sources"], ["synthetic"])

    def test_noop_lifecycle_does_not_restore_a_pointer_changed_after_snapshot(self):
        with tempfile.TemporaryDirectory() as raw:
            registry = HostRegistry(pathlib.Path(raw) / "registry.json")
            host = registry.add(
                alias="device", name="Device", family="igx-thor-t7000")
            image_identity = self._seed_physical_lifecycle_readiness(registry, host)

            class NoopWorkflow(LabWorkflow):
                @_leased_target_operation
                def build_image(self, target, *, apply):
                    return {
                        "status": "already_verified", "identity": image_identity,
                        "gpu_mode": "dgpu", "cuda_arch": "120",
                    }

            workflow = NoopWorkflow(REPO, FakeSSH(), registry)
            result = workflow.build_image("device", apply=True)

            def alter_pointer(readiness):
                readiness["source_evidence"]["hsb"]["validation"][
                    "evidence_path"
                ] = "different.json"
                return None

            registry.mutate_readiness(str(host["device_uuid"]), alter_pointer)
            updated = _record_lifecycle_readiness(
                registry, workflow, registry.resolve("device"), "build-image", result,
            )
            validation = updated["readiness"]["source_evidence"]["hsb"]["validation"]
            self.assertEqual(validation["status"], "stale")
            self.assertEqual(validation["evidence_path"], "different.json")
            self.assertNotIn("pending_lifecycle_token", validation)

    def test_verified_noop_engine_build_restores_its_exact_ready_pointer(self):
        with tempfile.TemporaryDirectory() as raw:
            registry = HostRegistry(pathlib.Path(raw) / "registry.json")
            host = registry.add(
                alias="device", name="Device", family="igx-thor-t7000")
            self._seed_physical_lifecycle_readiness(registry, host)
            identities = {
                model: {
                    "path": f"/work/models/{model}.engine",
                    "engine_sha256": marker * 64,
                }
                for model, marker in (("DA3-SMALL", "d"), ("DA3-BASE", "e"))
            }

            def seed_engines(readiness):
                readiness["engine_identities"] = identities
                return None

            registry.mutate_readiness(str(host["device_uuid"]), seed_engines)

            class NoopWorkflow(LabWorkflow):
                @_leased_target_operation
                def build_engines(self, target, *, apply):
                    return {
                        "status": "already_verified",
                        "identities": identities,
                        "gpu_target": "dgpu",
                    }

            workflow = NoopWorkflow(REPO, FakeSSH(), registry)
            result = workflow.build_engines("device", apply=True)
            updated = _record_lifecycle_readiness(
                registry, workflow, registry.resolve("device"), "build-engines", result,
            )
            readiness = updated["readiness"]
            self.assertEqual(
                readiness["source_evidence"]["hsb"]["validation"]["status"],
                "ready",
            )
            self.assertEqual(readiness["qualification_scope"], "physical_and_synthetic")
            self.assertEqual(readiness["validated_sources"], ["synthetic", "hsb"])
            self.assertNotIn("pending_action", readiness["lifecycle"])

    def test_noop_restore_keeps_selected_synthetic_validation_unique(self):
        with tempfile.TemporaryDirectory() as raw:
            registry = HostRegistry(pathlib.Path(raw) / "registry.json")
            host = registry.add(
                alias="device", name="Device", family="igx-thor-t7000")
            image_identity = self._seed_physical_lifecycle_readiness(registry, host)

            def select_synthetic(readiness):
                readiness["selected_source"] = "synthetic"
                readiness["qualification_scope"] = "synthetic"
                readiness["validated_sources"] = ["synthetic"]
                return None

            registry.mutate_readiness(str(host["device_uuid"]), select_synthetic)

            class NoopWorkflow(LabWorkflow):
                @_leased_target_operation
                def build_image(self, target, *, apply):
                    return {
                        "status": "already_verified", "identity": image_identity,
                        "gpu_mode": "dgpu", "cuda_arch": "120",
                    }

            workflow = NoopWorkflow(REPO, FakeSSH(), registry)
            result = workflow.build_image("device", apply=True)
            updated = _record_lifecycle_readiness(
                registry, workflow, registry.resolve("device"), "build-image", result,
            )
            readiness = updated["readiness"]
            self.assertEqual(
                readiness["source_evidence"]["hsb"]["validation"]["status"],
                "ready",
            )
            self.assertEqual(readiness["qualification_scope"], "synthetic")
            self.assertEqual(readiness["validated_sources"], ["synthetic", "hsb"])

    def test_benchmark_status_and_wait_resolve_only_local_host_scope(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            host = HostRegistry(registry_path).add(alias="device", name="Device")
            common = ["--json", "--registry", str(registry_path), "benchmark"]
            status_result = {"ok": True, "active": True, "phase": "capturing"}
            with mock.patch.object(
                    DashboardClient, "benchmark_status", return_value=status_result
            ) as status, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main([*common, "status", "--host", "device"]), 0)
            status.assert_called_once_with(int(host["host_id"]))

            done = {"ok": True, "active": False, "phase": "done"}
            with mock.patch.object(
                    DashboardClient, "benchmark_wait", return_value=done
            ) as wait, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main([
                    *common, "wait", "--host", "device", "--timeout", "90", "--poll", "0.5",
                ]), 0)
            wait.assert_called_once_with(
                int(host["host_id"]), timeout=90.0, poll=0.5
            )

    def test_benchmark_wait_cli_bounds_and_timeout_are_nonzero(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            HostRegistry(registry_path).add(alias="device", name="Device")
            base = ["--registry", str(registry_path), "benchmark", "wait"]
            with mock.patch.object(DashboardClient, "benchmark_wait") as wait:
                for flag, value, message in (
                    ("--timeout", "0", "timeout"),
                    ("--timeout", "86401", "timeout"),
                    ("--timeout", "nan", "timeout"),
                    ("--poll", "0", "poll"),
                    ("--poll", "61", "poll"),
                    ("--poll", "inf", "poll"),
                ):
                    stderr = io.StringIO()
                    with self.subTest(flag=flag, value=value), \
                            contextlib.redirect_stderr(stderr):
                        self.assertEqual(main([*base, flag, value]), 2)
                    self.assertIn(message, stderr.getvalue())
                wait.assert_not_called()

            stderr = io.StringIO()
            with mock.patch.object(
                    DashboardClient, "benchmark_wait",
                    side_effect=LabctlError("benchmark wait timed out after 1 seconds"),
            ), contextlib.redirect_stderr(stderr):
                self.assertEqual(main([
                    *base, "--host", "device", "--timeout", "1",
                ]), 2)
            self.assertIn("timed out", stderr.getvalue())

    def test_benchmark_graphics_preview_and_apply_use_same_typed_state(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            host = HostRegistry(registry_path).add(alias="device", name="Device")
            common = [
                "--json", "--registry", str(registry_path),
                "benchmark", "graphics", "device", "--disable",
            ]
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(main(common), 0)
            preview = json.loads(stdout.getvalue())
            self.assertEqual(preview["host_id"], int(host["host_id"]))
            self.assertFalse(preview["graphics_enabled"])
            self.assertFalse(preview["applied"])

            with mock.patch.object(
                    DashboardClient, "benchmark_graphics", return_value={"ok": True}
            ) as graphics, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main([*common, "--apply"]), 0)
            graphics.assert_called_once_with(int(host["host_id"]), False)

    def test_deployment_lifecycle_invalidates_physical_source_validation(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            registry = HostRegistry(root / "registry.json")
            host = registry.add(
                alias="device", name="Device", family="igx-thor-t7000")
            registry.set_probe(str(host["device_uuid"]), {
                "selected_source": "hsb", "probed_at": "now",
                "capabilities": {"rt_kernel": True},
                "hsb": {"status": "detected", "ip": "192.0.2.1", "sensor_number": 0},
                "usb": {"status": "not_detected"},
            })

            def seed(readiness):
                readiness.update({
                    "status": "ready", "clock_lock": "ready", "source_clean": "ready",
                    "smoke": {"single_process": "ready", "distributed": "ready", "load": True},
                    "qualification_scope": "physical_and_synthetic",
                })
                evidence = readiness["source_evidence"]["hsb"]
                evidence["validation"] = {
                    "status": "ready", "evidence_path": "private.json",
                }
                readiness["source_evidence"]["synthetic"] = {"smoke_status": "ready"}
                return True

            registry.mutate_readiness(str(host["device_uuid"]), seed)
            current = registry.resolve(str(host["device_uuid"]))
            workflow = LabWorkflow(REPO, FakeSSH(), registry)
            updated = _record_lifecycle_readiness(
                registry, workflow, current, "deploy", {
                    "manifest_sha256": "a" * 64,
                    "content_manifest_sha256": "b" * 64,
                    "git_revision": "c" * 40,
                    "git_dirty": False,
                })
            readiness = updated["readiness"]
            self.assertEqual(readiness["qualification_scope"], "none")
            self.assertEqual(
                readiness["source_evidence"]["hsb"]["validation"]["status"], "stale")
            self.assertIn(
                "deployment changed",
                readiness["source_evidence"]["hsb"]["validation"]["stale_reason"])

    def test_benchmark_run_selectors_are_mutually_exclusive_before_preview_or_apply(self):
        for apply in (False, True):
            with self.subTest(apply=apply):
                argv = ["benchmark", "run", "--host", "device",
                        "--experiment-id", "7"]
                if apply:
                    argv.append("--apply")
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                    main(argv)
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("--host", stderr.getvalue())
                self.assertIn("--experiment-id", stderr.getvalue())

    def test_validate_source_previews_and_applies_through_the_same_server_validator(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            host = HostRegistry(registry_path).add(alias="device", name="Device")
            common = [
                "--json", "--registry", str(registry_path),
                "benchmark", "validate-source", "device",
                "--experiment-id", "41", "--experiment-id", "42",
            ]
            for apply in (False, True):
                argv = [*common, "--apply"] if apply else common
                with mock.patch.object(
                    DashboardClient, "benchmark_validate_source",
                    return_value={"ok": True, "applied": apply},
                ) as validate, contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(main(argv), 0)
                validate.assert_called_once_with(
                    int(host["host_id"]), [41, 42], apply=apply)

            for ids in (("41",), ("41", "41"), ("41", "-2")):
                argv = [
                    "--registry", str(registry_path),
                    "benchmark", "validate-source", "device",
                ]
                for value in ids:
                    argv.extend(("--experiment-id", value))
                with mock.patch.object(DashboardClient, "benchmark_validate_source") as validate, \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(main(argv), 2)
                validate.assert_not_called()

    def test_benchmark_registration_bounds_match_in_preview_and_apply(self):
        cases = (
            ("--repeats", "0", "repeats must be an integer between 1 and 20"),
            ("--repeats", "21", "repeats must be an integer between 1 and 20"),
            ("--samples", "99", "samples must be an integer between 100 and 50000"),
            ("--samples", "50001", "samples must be an integer between 100 and 50000"),
        )
        for flag, value, message in cases:
            for apply in (False, True):
                with self.subTest(flag=flag, value=value, apply=apply):
                    argv = ["benchmark", "register", "device", "--config", "{}",
                            flag, value]
                    if apply:
                        argv.append("--apply")
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        rc = main(argv)
                    self.assertEqual(rc, 2)
                    self.assertIn(message, stderr.getvalue())

    def test_benchmark_label_contract_matches_in_preview_and_apply(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            HostRegistry(registry_path).add(alias="device", name="Device")
            for label, message in (
                ("line\nbreak", "control characters"),
                ("x" * 121, "at most 120"),
                ("\ud800", "valid UTF-8"),
            ):
                for apply in (False, True):
                    argv = ["--registry", str(registry_path), "benchmark", "register", "device",
                            "--config", "{}", "--label", label]
                    if apply:
                        argv.append("--apply")
                    stderr = io.StringIO()
                    with self.subTest(label=repr(label), apply=apply), \
                            contextlib.redirect_stderr(stderr):
                        self.assertEqual(main(argv), 2)
                    self.assertIn(message, stderr.getvalue())

    def test_benchmark_registration_preview_matches_submitted_counts(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            host = HostRegistry(registry_path).add(alias="device", name="Device")
            common = [
                "--json", "--registry", str(registry_path), "benchmark", "register", "device",
                "--config", '{"source":"sim"}', "--label", "boundary",
                "--repeats", "20", "--samples", "50000",
            ]
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(main(common), 0)
            preview = json.loads(stdout.getvalue())
            self.assertEqual(
                (preview["repeats"], preview["samples"], preview["label"]),
                (20, 50000, "boundary"),
            )

            with (
                mock.patch.object(
                    DashboardClient, "benchmark_register", return_value={"ok": True}
                ) as register,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(main([*common, "--apply"]), 0)
            register.assert_called_once_with(
                int(host["host_id"]), {"source": "sim"}, "boundary", 20, 50000, True
            )

            disabled_common = list(common)
            disabled_common[disabled_common.index("--config") + 1] = (
                '{"source":"sim","graphical_desktop":false}'
            )
            with mock.patch.object(
                    DashboardClient, "benchmark_register", return_value={"ok": True}
            ) as register, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    main([*disabled_common, "--graphics-state", "disabled", "--apply"]), 0
                )
            register.assert_called_once_with(
                int(host["host_id"]),
                {"source": "sim", "graphical_desktop": False},
                "boundary",
                20,
                50000,
                False,
            )

    def test_benchmark_config_schema_matches_in_preview_and_apply(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            HostRegistry(registry_path).add(alias="device", name="Device")
            common = [
                "--repo", str(REPO), "--registry", str(registry_path),
                "benchmark", "register", "device", "--config", '{"sim_fsp":60}',
            ]
            with mock.patch.object(DashboardClient, "benchmark_register") as register:
                for apply in (False, True):
                    stderr = io.StringIO()
                    argv = [*common, "--apply"] if apply else common
                    with self.subTest(apply=apply), contextlib.redirect_stderr(stderr):
                        self.assertEqual(main(argv), 2)
                    self.assertIn("unknown run request field(s): sim_fsp", stderr.getvalue())
            register.assert_not_called()

    def test_benchmark_config_file_accepts_windows_bom_encodings(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            registry_path = root / "registry.json"
            HostRegistry(registry_path).add(alias="device", name="Device")
            for name, payload in (
                ("utf8-bom.json", b"\xef\xbb\xbf{\"source\":\"sim\"}"),
                ("utf16.json", '{"source":"sim"}'.encode("utf-16")),
            ):
                path = root / name
                path.write_bytes(payload)
                with self.subTest(name=name), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(main([
                        "--repo", str(REPO), "--registry", str(registry_path),
                        "benchmark", "register", "device", "--config-file", str(path),
                    ]), 0)

    def test_dashboard_forwards_registry_and_every_openssh_option(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            registry = root / "custom registry.json"
            config = root / "ssh config"
            identity = root / "identity key"
            completed = mock.Mock(returncode=0)
            with mock.patch("labctl.cli.subprocess.run", return_value=completed) as run:
                rc = main([
                    "--repo", str(REPO), "--registry", str(registry),
                    "--ssh-config", str(config), "--identity", str(identity),
                    "--port", "2222", "--proxy-jump", "jump-host",
                    "dashboard", "--http-port", "8123", "--hosts", "1,2",
                ])
            self.assertEqual(rc, 0)
            command = run.call_args.args[0]
            self.assertEqual(command[:2], [__import__("sys").executable,
                                           str(REPO / "dashboard/server/server.py")])
            expected = {
                "--registry": str(registry.resolve()),
                "--ssh-config": str(config.resolve()),
                "--identity": str(identity.resolve()),
                "--ssh-port": "2222",
                "--proxy-jump": "jump-host",
                "--http-port": "8123",
                "--hosts": "1,2",
            }
            for flag, value in expected.items():
                self.assertEqual(command[command.index(flag) + 1], value)
            self.assertEqual(
                run.call_args.kwargs["env"]["DETERMINISM_LAB_REGISTRY"],
                str(registry.resolve()),
            )

    def test_dashboard_ctrl_c_exits_cleanly_without_a_traceback(self):
        stderr = io.StringIO()
        with mock.patch("labctl.cli.subprocess.run", side_effect=KeyboardInterrupt), \
                contextlib.redirect_stderr(stderr):
            rc = main(["--repo", str(REPO), "dashboard", "--http-port", "8123"])
        self.assertEqual(rc, 130)
        self.assertEqual(stderr.getvalue(), "labctl: interrupted\n")

    def test_host_add_dry_run_does_not_create_registry(self):
        with tempfile.TemporaryDirectory() as raw:
            registry = pathlib.Path(raw) / "registry.json"
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc = main(["--registry", str(registry), "host", "add", "device",
                           "--name", "Device"])
            self.assertEqual(rc, 0)
            self.assertFalse(registry.exists())
            self.assertIn("dry_run", output.getvalue())

    def test_host_add_apply_creates_uuid(self):
        with tempfile.TemporaryDirectory() as raw:
            registry = pathlib.Path(raw) / "registry.json"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = main(["--registry", str(registry), "host", "add", "device",
                           "--name", "Device", "--apply"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(registry.read_text())[0]["device_uuid"])

    def test_onboard_clock_policy_flags_are_mutually_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args([
                "onboard", "device", "--approve-sudo", "--allow-unlocked",
            ])

    def test_unregistered_onboard_preflights_before_registry_mutation(self):
        target_doctor = {
            "ok": True,
            "facts": {
                "product": "Unrecognised fixture",
                "target_fingerprint_sha256": "9" * 64,
            },
            "source_prerequisites": {},
        }
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            common = [
                "--json", "--registry", str(registry_path), "onboard", "new-device",
                "--name", "New Device", "--source", "synthetic",
                "--gpu-mode", "igpu", "--gpu-target", "fixture-gpu",
                "--hololink", "off", "--cuda-arch", "121",
            ]
            with mock.patch.object(
                    LabWorkflow, "doctor_controller", return_value={"ok": True}), \
                    mock.patch.object(
                        LabWorkflow, "doctor_target", return_value=target_doctor), \
                    mock.patch.object(
                        LabWorkflow, "inspect_target_root",
                        return_value={"target_dir": "~/determinism-lab", "state": "absent"}), \
                    mock.patch.object(
                        LabWorkflow, "platform_build_profile", return_value=None), \
                    mock.patch.object(
                        LabWorkflow, "platform_qualification", return_value="experimental"), \
                    mock.patch.object(
                        LabWorkflow, "platform_clock_profile", return_value=None), \
                    mock.patch.object(LabWorkflow, "deploy") as deploy:
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(main([*common, "--allow-unlocked"]), 0)
                plan = json.loads(output.getvalue())
                self.assertEqual(plan["schema"], "determinism-lab/onboard-plan/v2")
                self.assertEqual(plan["registration"]["status"], "would_register")
                self.assertIn("register target", plan["planned_mutations"])
                self.assertFalse(registry_path.exists())

                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    self.assertEqual(main([*common, "--approve-sudo", "--apply"]), 2)
                self.assertIn("no clock profile", stderr.getvalue())
                self.assertIn("allow-unlocked", stderr.getvalue())
                self.assertFalse(registry_path.exists())
                deploy.assert_not_called()

    def test_probe_cli_checks_and_records_one_explicit_v4l2_mode(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            registry = HostRegistry(registry_path)
            host = registry.add(alias="device", name="Device")
            probe_result = {
                "schema": "determinism-lab/capability-probe/v1",
                "selected_source": "v4l2", "probed_at": "now",
                "capabilities": {"sources": ["v4l2", "synthetic"]},
                "hsb": {"status": "not_detected"},
                "usb": v4l2_probe_evidence(
                    device="/dev/video4", requested_device="/dev/video4", fps=60.0,
                    requested_device_origin="explicit",
                ),
            }
            argv = [
                "--registry", str(registry_path), "probe", "device",
                "--video-device", "/dev/video4", "--video-format", "MJPG",
                "--video-width", "1920", "--video-height", "1080",
                "--video-fps", "60", "--record", "--apply",
            ]
            with mock.patch.object(
                    LabWorkflow, "probe", return_value=probe_result) as probe, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(argv), 0)
            probe.assert_called_once_with(
                "device", target_fingerprint_sha256=None,
                requested_source="auto",
                video_device="/dev/video4", video_format="MJPG",
                video_width=1920, video_height=1080, video_fps=60.0,
                video_device_origin="explicit",
            )
            saved = registry.resolve(str(host["device_uuid"]))
            self.assertEqual(saved["video_device"], "/dev/video4")
            self.assertEqual(saved["video_fps"], 60.0)
            self.assertTrue(
                saved["readiness"]["source_evidence"]["v4l2"]
                ["configured_mode_supported"]
            )

    def test_probe_cli_rejects_a_partial_v4l2_mode_contract_before_ssh(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            HostRegistry(registry_path).add(alias="device", name="Device")
            stderr = io.StringIO()
            with mock.patch.object(LabWorkflow, "probe") as probe, \
                    contextlib.redirect_stderr(stderr):
                self.assertEqual(main([
                    "--registry", str(registry_path), "probe", "device",
                    "--video-format", "MJPG",
                ]), 2)
            probe.assert_not_called()
            self.assertIn("must be supplied together", stderr.getvalue())

    def test_corrupt_registry_never_falls_through_to_raw_ssh_target(self):
        with tempfile.TemporaryDirectory() as raw:
            registry = pathlib.Path(raw) / "registry.json"
            registry.write_text("{broken")
            with mock.patch("labctl.ssh.OpenSSH.run") as remote, \
                    contextlib.redirect_stderr(io.StringIO()):
                rc = main(["--registry", str(registry), "probe", "device"])
            self.assertEqual(rc, 2)
            remote.assert_not_called()

    def test_explicit_zero_smoke_host_id_is_not_replaced_by_registry_id(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            registry = HostRegistry(registry_path)
            registry.add(alias="device", name="Device")
            with contextlib.redirect_stderr(io.StringIO()):
                rc = main(["--registry", str(registry_path), "smoke", "device",
                           "--host-id", "0"])
            self.assertEqual(rc, 2)

    def test_standalone_lifecycle_composes_current_identities_for_load_smoke(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            registry = HostRegistry(registry_path)
            host = registry.add(
                alias="device", name="Device", family="igx-thor-t5000"
            )
            host = registry.update(
                str(host["device_uuid"]), target_fingerprint_sha256="9" * 64
            )
            registry.set_probe(str(host["device_uuid"]), {
                "selected_source": "synthetic", "probed_at": "now",
                "capabilities": {"rt_kernel": False},
                "hsb": {"status": "not_detected"},
                "usb": {"status": "not_detected"},
            })

            def seed(readiness):
                readiness["clock_lock"] = "ready"
                return False

            registry.mutate_readiness(str(host["device_uuid"]), seed)
            deployment = {
                "status": "deployed", "applied": True,
                "manifest_sha256": "a" * 64,
                "content_manifest_sha256": "d" * 64,
                "git_revision": "1" * 40, "git_dirty": False,
            }
            image_identity = {
                "image_id": "sha256:" + "c" * 64,
                "gpu_mode": "igpu", "cuda_arch": "110",
            }
            applications = {"single_process": "2" * 64, "distributed": "3" * 64}
            engines = {
                model: {
                    "path": f"/work/models/da3_{model}_igpu.engine",
                    "engine_sha256": ("4" if model == "DA3-SMALL" else "5") * 64,
                }
                for model in ("DA3-SMALL", "DA3-BASE")
            }
            smoke_arguments = {}

            def smoke(_workflow, _target, **kwargs):
                smoke_arguments.update(kwargs)
                return {"ok": True, "applied": True, "topologies": [
                    {"topology": "single_process", "evidence": {"git_dirty": False}},
                    {"topology": "distributed", "evidence": {"git_dirty": False}},
                ]}

            common = ["--repo", str(REPO), "--registry", str(registry_path)]
            with mock.patch.object(LabWorkflow, "deploy", return_value=deployment), \
                    mock.patch.object(LabWorkflow, "build_image", return_value={
                        "status": "built", "applied": True, "gpu_mode": "igpu",
                        "cuda_arch": "110", "identity": image_identity,
                    }), \
                    mock.patch.object(LabWorkflow, "build_apps", return_value={
                        "status": "built", "applied": True, "have_hololink": True,
                        "cuda_arch": "110", "identities": applications,
                    }), \
                    mock.patch.object(LabWorkflow, "build_engines", return_value={
                        "status": "built", "applied": True, "gpu_target": "igpu",
                        "identities": engines,
                    }), \
                    mock.patch.object(LabWorkflow, "smoke", autospec=True, side_effect=smoke), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(common + ["deploy", "device", "--apply"]), 0)
                after_deploy = registry.resolve(str(host["device_uuid"]))["readiness"]
                self.assertEqual(after_deploy["applications"]["single_process"], "stale")
                self.assertNotIn("application_identities", after_deploy)
                self.assertEqual(main(common + [
                    "build-image", "device", "--gpu-mode", "igpu", "--apply",
                    "--allow-network",
                ]), 0)
                after_image = registry.resolve(str(host["device_uuid"]))["readiness"]
                self.assertEqual(after_image["engines"]["DA3-BASE"], "stale")
                self.assertNotIn("engine_identities", after_image)
                self.assertEqual(main(common + ["build-apps", "device", "--apply"]), 0)
                after_apps = registry.resolve(str(host["device_uuid"]))["readiness"]
                self.assertEqual(after_apps["application_identities"], applications)
                self.assertEqual(after_apps["smoke"]["single_process"], "stale")
                self.assertEqual(main(common + [
                    "build-engines", "device", "--gpu-target", "igpu", "--apply",
                    "--allow-network",
                ]), 0)
                after_engines = registry.resolve(str(host["device_uuid"]))["readiness"]
                self.assertEqual(after_engines["engine_identities"], engines)
                self.assertEqual(after_engines["smoke"]["distributed"], "stale")
                self.assertEqual(main(common + ["smoke", "device", "--load", "--apply"]), 0)

            self.assertEqual(smoke_arguments["image_id"], image_identity["image_id"])
            self.assertEqual(
                smoke_arguments["deployment_manifest_sha256"],
                deployment["content_manifest_sha256"],
            )
            self.assertEqual(smoke_arguments["binary_identities"], applications)
            self.assertEqual(
                smoke_arguments["engine_sha256"], engines["DA3-BASE"]["engine_sha256"]
            )
            saved = registry.resolve(str(host["device_uuid"]))
            self.assertTrue(saved["setup_complete"])
            self.assertEqual(saved["readiness"]["status"], "ready")
            self.assertEqual(saved["readiness"]["smoke"]["load"], True)
            self.assertEqual(
                set(saved["readiness"]["smoke_evidence"]),
                {"single_process", "distributed"},
            )


if __name__ == "__main__":
    unittest.main()
