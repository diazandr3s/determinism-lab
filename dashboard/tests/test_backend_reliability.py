"""Focused regression tests for backend readiness contracts."""

import argparse
import base64
import contextlib
import copy
import csv
import hashlib
import io
import json
import pathlib
import subprocess
import struct
import sys
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from pathlib import PureWindowsPath
from unittest import mock

SERVER_DIR = pathlib.Path(__file__).resolve().parents[1] / "server"
REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SERVER_DIR))
sys.path.insert(0, str(REPO_ROOT))

import bench  # noqa: E402
import collector  # noqa: E402
import control  # noqa: E402
from labctl import metrics_wire  # noqa: E402
import platform_profile as profile  # noqa: E402
import server  # noqa: E402
from labctl.api import DashboardClient  # noqa: E402
from labctl.errors import ValidationError  # noqa: E402
from labctl.registry import RegistryFileLock  # noqa: E402


def valid_record(frame=1):
    return (frame, 1_000_000, 1_100_000, 1_150_000, 1_250_000, 200_000, 0,
            1_050_000, 75_000)


def wrapped_bundle_members(archive):
    """Return the v2 archive root and its root-relative member names."""
    physical = archive.namelist()
    roots = {pathlib.PurePosixPath(name).parts[0] for name in physical}
    if len(roots) != 1:
        raise AssertionError(f"bundle does not have exactly one root: {roots!r}")
    root = roots.pop()
    logical = {
        pathlib.PurePosixPath(*pathlib.PurePosixPath(name).parts[1:]).as_posix()
        for name in physical
    }
    return root, logical


def read_bundle_member(archive, root, name):
    return archive.read(f"{root}/{name}")


def qualified_row(source="sim", samples=2000, load=False):
    """A complete fixed-N row with clean row-wide provenance for qualification tests."""
    spans = {
        "host_path": {"n": samples},
        "frame_prep_gpu": {"n": samples},
        "prep": {"n": samples},
        "compute": {"n": samples},
        "ai": {"n": samples} if load else {},
    }
    if source != "v4l2":
        spans["transport"] = {"n": samples}
    if source == "hsb":
        spans["readout"] = {"n": samples}
    image_id = "sha256:" + "c" * 64
    deployment_sha = "d" * 64
    git_revision = "a" * 40
    binary_sha = "b" * 64
    gpu_uuid = "GPU-11111111-2222-3333-4444-555555555555"
    engine_path = "/work/models/da3_DA3-BASE_dgpu.engine"
    engine_sha = "e" * 64
    return {
        "manifest_status": "verified",
        "requested_config": {"load": load},
        "spans": spans,
        "samples_target": samples,
        "readiness": {
            "status": "ready", "image_mode": "dgpu",
            "image_identity": {"image_id": image_id},
            "deployment_identity": {
                "content_manifest_sha256": deployment_sha,
                "git_revision": git_revision, "git_dirty": False,
            },
            "application_identities": {
                "single_process": binary_sha, "distributed": "f" * 64,
            },
            "engine_identities": {
                "DA3-BASE": {
                    "path": engine_path,
                    "engine_sha256": engine_sha,
                    "build": {
                        "engine_sha256": engine_sha,
                        "dependency_lock_sha256": hashlib.sha256(
                            (REPO_ROOT / "catalog" / "dependency-lock.json").read_bytes()
                        ).hexdigest(),
                    },
                },
            },
            "clock_lock_attestation": {
                "backend": "nvidia-smi", "profile": "rtx-pro-6000-v1",
                "nvsmi_index": 1, "gpu_uuid": gpu_uuid,
                "target_sm_mhz": 2325, "target_mem_mhz": 13365,
            },
        },
        "clocks": {
            "locked": True, "evidence_status": "verified",
            "attestation": {
                "backend": "nvidia-smi", "profile": "rtx-pro-6000-v1",
                "gpu_index": 1, "gpu_uuid": gpu_uuid,
                "target_sm_mhz": 2325, "target_mem_mhz": 13365,
            },
        },
        "graphics_expected": False,
        "graphics_enabled": False,
        "graphics_attestation": {
            "schema": bench.GRAPHICS_ATTESTATION_SCHEMA,
            "expected": False, "before": False, "after": False,
            "before_observed_at": 1.0,
            "capture_started_at": 1.2, "capture_ended_at": 1.8,
            "after_observed_at": 2.0,
            "before_source": "host_probe", "after_source": "host_probe",
            "status": "verified",
        },
        "sample_window": "post-settle-role-fixed-n",
        "ai_admission_drops": 0 if load else None,
        "ai_input_attempts": samples if load else None,
        "ai_admission_drop_pct": 0.0 if load else None,
        "ai_acceptance_pct": 100.0 if load else None,
        "effective_config": {
            "application_id": "critical-path",
            "topology": "single",
            "load": load,
            "effective_source": source,
            "transport": "sockets" if source == "hsb" else ("v4l2" if source == "v4l2" else "memory"),
            "git_dirty": False,
            "git_revision": git_revision,
            "image_id": image_id, "image_digest": image_id,
            "deployment_manifest_sha256": deployment_sha,
            "binary_sha256": binary_sha,
            "gpu_target": 2, "gpu_uuid": gpu_uuid,
            "ai_model": "DA3-BASE" if load else "",
            "engine_path": engine_path if load else "",
            "engine_sha256": engine_sha if load else "",
            "result_sync": True,
            "ptp_locked": source == "hsb",
            "ptp_offset_ns": 0,
            "cuda_mps_requested": False, "cuda_mps_active": False,
            "critical_sms": 0, "load_sms": 0,
        },
    }


class WireContractTest(unittest.TestCase):
    def test_v4_exact_round_trip_includes_tm_and_cuda_prep(self):
        raw = metrics_wire.RECORD.pack(*valid_record())
        self.assertEqual(len(raw), metrics_wire.RECORD_SIZE)
        record = metrics_wire.record_dict(metrics_wire.RECORD.unpack(raw))
        self.assertEqual(record["tm_ns"], 1_050_000)
        self.assertAlmostEqual(record["frame_prep_gpu_us"], 75.0)
        self.assertAlmostEqual(record["receiver_to_prep_enqueue_us"], 50.0)
        self.assertAlmostEqual(record["prep_enqueue_to_result_us"], 100.0)
        self.assertAlmostEqual(record["host_path_us"], 150.0)
        self.assertNotIn("e2e_us", record)
        self.assertNotIn("compute_us", record)

    def test_record_shape_and_semantics_are_strict(self):
        for record in ((1, 0, 5, 4, 6, 0, 0, 0), (1, 2, 3),
                       (1, 0, 5, 6, 4, 0, 0, 0)):
            with self.assertRaises(ValueError):
                metrics_wire.validate_record_tuple(record)

    def test_single_process_ai_uses_independent_capture_stream(self):
        host_id = 219
        collector.state[host_id] = collector.state.default_factory()
        collector.state[host_id].update({
            "run_file": "/work/results/run_test_host219.bin",
            "config": {"topology": "single", "load": True, "show_depth": False, "fps": 60},
        })
        self.addCleanup(collector.state.pop, host_id, None)
        with mock.patch.object(collector.HOSTS, "get",
                               return_value=("bench", "~/determinism-lab/results")), \
             mock.patch.object(collector, "read_run_files",
                               return_value={"critical": [], "ai": [], "errors": []}) as read:
            collector.read_current_run(host_id, samples=1000, timeout=5)
        self.assertEqual(read.call_args.args[2],
                         "~/determinism-lab/results/ai_host219.bin")
        self.assertEqual(read.call_args.kwargs["expected_records"], 1000)
        self.assertEqual(read.call_args.kwargs["expected_ai_records"], 1000)

        collector.state[host_id]["config"].update(load=False, show_depth=False)
        with mock.patch.object(collector.HOSTS, "get",
                               return_value=("bench", "~/determinism-lab/results")), \
             mock.patch.object(collector, "read_run_files",
                               return_value={"critical": [], "ai": [], "errors": []}) as read:
            collector.read_current_run(host_id, samples=1000, timeout=5)
        self.assertEqual(read.call_args.args[2], "")
        self.assertEqual(read.call_args.kwargs["expected_ai_records"], 0)

    def test_incoherent_source_split_is_preserved_for_metric_diagnostics(self):
        record = (1, 1_000_000, 1_100_000, 1_150_000, 1_250_000, 0, 0, 900_000)
        decoded = metrics_wire.record_dict(record)
        self.assertEqual(decoded["tm_ns"], 900_000)
        self.assertIn("negative_sensor_readout",
                      bench.timestamp_diagnostics(1_000_000, 1_100_000, 900_000))

    def test_ai_only_record_requires_explicit_role(self):
        record = (1, 0, 0, 0, 0, 12, 0, 0)
        with self.assertRaises(ValueError):
            metrics_wire.validate_record_tuple(record)
        self.assertEqual(metrics_wire.validate_record_tuple(record, allow_ai_only=True), record)

    def test_ai_role_sequence_requires_contiguous_samples_and_monotonic_drop_counter(self):
        good = [(0, 0, 0, 0, 0, 12, 4, 0), (1, 0, 0, 0, 0, 13, 7, 0)]
        self.assertEqual(metrics_wire.validate_ai_record_sequence(good), good)
        for records in (
            [good[0], (2, 0, 0, 0, 0, 13, 7, 0)],
            [good[0], (1, 0, 0, 0, 0, 13, 3, 0)],
            [(0, 0, 1, 2, 3, 13, 4, 0)],
        ):
            with self.subTest(records=records), self.assertRaises(ValueError):
                metrics_wire.validate_ai_record_sequence(records)

    def test_critical_sequence_allows_gaps_but_rejects_duplicates_and_regressions(self):
        critical = lambda frame: (*valid_record(frame)[:5], 0, *valid_record(frame)[6:])
        good = [critical(10), critical(12), critical(99)]
        self.assertEqual(metrics_wire.validate_critical_record_sequence(good), good)
        for frames in ((10, 10), (10, 9)):
            with self.subTest(frames=frames), self.assertRaisesRegex(
                    ValueError, "not strictly increasing"):
                metrics_wire.validate_critical_record_sequence(
                    [critical(frame) for frame in frames])

        encoded = base64.b64encode(b"".join(
            metrics_wire.RECORD.pack(*critical(frame)) for frame in (4, 4)
        )).decode()
        decoded, error = collector._decode_record_file(encoded, "critical")
        self.assertEqual(decoded, [])
        self.assertIn("not strictly increasing", error)
        inline = list(valid_record(5))
        inline[5] = 123
        with self.assertRaisesRegex(ValueError, "inline AI"):
            metrics_wire.validate_critical_record_sequence([tuple(inline)])


class PortablePipeTest(unittest.TestCase):
    def test_reader_thread_delivers_pipe_without_select(self):
        class Chunks:
            def __init__(self):
                self.parts = [b"abc", b"def", b""]

            def read(self, _size):
                return self.parts.pop(0)

        reader = collector.PipeReader(Chunks(), 3)
        self.assertEqual(reader.get(1), b"abc")
        self.assertEqual(reader.get(1), b"def")
        self.assertEqual(reader.get(1), b"")

    def test_windows_path_containment_uses_path_semantics(self):
        root = PureWindowsPath(r"C:\lab\dashboard\web")
        self.assertTrue(server._path_is_within(root, root / "js" / "core.js"))
        self.assertFalse(server._path_is_within(root, PureWindowsPath(r"C:\lab\dashboard\web-old\x.js")))


class ManifestAndDeadlineTest(unittest.TestCase):
    def setUp(self):
        self.old_registry = profile.REGISTRY_PATH
        profile.REGISTRY_PATH = pathlib.Path(tempfile.mkdtemp()) / "registry.json"
        self.device_uuid = str(uuid.uuid4())
        self.target_fingerprint = "9" * 64
        profile.save_registry([profile.HostEntry(
            1, "Device", "fixture", "dgx-spark", "sim", setup_complete=True,
            device_uuid=self.device_uuid,
            target_fingerprint_sha256=self.target_fingerprint)])

    def tearDown(self):
        profile.REGISTRY_PATH = self.old_registry

    def test_pending_runtime_attestation_is_not_announced_as_live(self):
        pending = {
            "scheduling_requested": {"schema": "determinism-lab/scheduling/v1"},
            "runtime_attestation_status": "pending",
        }
        self.assertFalse(collector.sidecar_ready_for_announce(pending))
        for status in ("verified", "diagnostic", "mismatch"):
            terminal = dict(pending, runtime_attestation_status=status)
            self.assertTrue(collector.sidecar_ready_for_announce(terminal), status)
        # Old applications and runs with no scheduling request do not have a two-phase sidecar.
        self.assertTrue(collector.sidecar_ready_for_announce({}))
        self.assertTrue(collector.sidecar_ready_for_announce({
            "runtime_attestation_status": "pending",
        }))

    @staticmethod
    def _clock_probe_output(*, marker_uuid=None, marker_index=1, applied=1_700_000_000,
                            backend="nvidia-smi", profile_id="rtx-pro-6000-v1",
                            target_sm=2325, target_mem=13365, gpu_index=1,
                            gpu_uuid="GPU-11111111-2222-3333-4444-555555555555",
                            gpu_name="NVIDIA RTX PRO 6000 Blackwell", sm=300,
                            devfreq="none"):
        boot = "11111111-2222-3333-4444-555555555555"
        marker_uuid = marker_uuid or gpu_uuid
        encoded_name = base64.b64encode(gpu_name.encode()).decode()
        memory = "-" if target_mem is None else str(target_mem)
        evidence = "\t".join((
            "v1", boot, backend, str(marker_index), marker_uuid, encoded_name,
            profile_id, str(target_sm), memory, str(applied),
        ))
        return "\n".join((
            "inactive",
            f"{gpu_index}, {gpu_uuid}, {gpu_name}, 0, 20, 100, {sm}, 5000",
            f"devfreq:{devfreq}",
            "clocklock:active",
            f"bootid:{boot}",
            "clocknow:1700000100",
            f"clockevidence:{evidence}",
            "mps:off", "rt:no", "dist:yes", "",
        ))

    def test_clock_lock_requires_current_selected_gpu_attestation(self):
        valid = self._clock_probe_output()
        with mock.patch.object(collector.subprocess, "run",
                               return_value=mock.Mock(stdout=valid)):
            _graphics, gpu = collector.host_probe(
                "device", 1, self.target_fingerprint)
        self.assertTrue(gpu["_clocks"]["locked"])
        self.assertEqual(gpu["_clocks"]["evidence_status"], "verified")
        self.assertEqual(gpu["_clocks"]["attestation"]["profile"],
                         "rtx-pro-6000-v1")
        self.assertEqual(gpu["_clocks"]["attestation"]["gpu_uuid"],
                         "GPU-11111111-2222-3333-4444-555555555555")
        self.assertEqual(gpu["_clocks"]["attestation"]["target_sm_mhz"], 2325)

        cases = {
            "wrong UUID": self._clock_probe_output(
                marker_uuid="GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
            "wrong index": self._clock_probe_output(marker_index=0),
            "stale": self._clock_probe_output(applied=1_699_900_000),
            "wrong profile": valid.replace("rtx-pro-6000-v1", "unreviewed-v1"),
            "wrong boot": valid.replace(
                "clockevidence:v1\t11111111-2222-3333-4444-555555555555",
                "clockevidence:v1\t99999999-2222-3333-4444-555555555555",
            ),
            "inactive service": valid.replace("clocklock:active", "clocklock:inactive"),
            "no evidence": "\n".join(
                line for line in valid.splitlines() if not line.startswith("clockevidence:")),
            "malformed base64": valid.replace(
                base64.b64encode(b"NVIDIA RTX PRO 6000 Blackwell").decode(), "%%%"),
        }
        for label, output in cases.items():
            with self.subTest(label=label), mock.patch.object(
                    collector.subprocess, "run", return_value=mock.Mock(stdout=output)):
                _graphics, gpu = collector.host_probe(
                    "device", 1, self.target_fingerprint)
                self.assertFalse(gpu["_clocks"]["locked"])

        # A valid attestation for one GPU must never qualify a different selected GPU.
        with mock.patch.object(collector.subprocess, "run",
                               return_value=mock.Mock(stdout=valid)):
            _graphics, gpu = collector.host_probe(
                "device", 0, self.target_fingerprint)
        self.assertFalse(gpu["_clocks"]["locked"])

    def test_devfreq_lock_requires_exact_readback_and_bound_attestation(self):
        output = self._clock_probe_output(
            gpu_index=0, marker_index=0, backend="devfreq", profile_id="thor-1242-v1",
            target_sm=1242, target_mem=None, sm="N/A", devfreq="1242000000:1242000000",
        )
        with mock.patch.object(collector.subprocess, "run",
                               return_value=mock.Mock(stdout=output)):
            _graphics, gpu = collector.host_probe(
                "device", 0, self.target_fingerprint)
        self.assertTrue(gpu["_clocks"]["locked"])
        self.assertEqual(gpu["_clocks"]["sm_mhz"], 1242)

        mismatch = output.replace("devfreq:1242000000:1242000000",
                                  "devfreq:1000000000:1242000000")
        with mock.patch.object(collector.subprocess, "run",
                               return_value=mock.Mock(stdout=mismatch)):
            _graphics, gpu = collector.host_probe(
                "device", 0, self.target_fingerprint)
        self.assertFalse(gpu["_clocks"]["locked"])

    def manifest(self):
        run_id = "run_123_host1"
        return {
            "schema_version": 1, "manifest_complete": True,
            "wire_version": metrics_wire.VERSION,
            "run_id": run_id, "run_uuid": str(uuid.uuid4()), "device_uuid": self.device_uuid,
            "start_unix_s": 1_700_000_000, "start_unix_ns": 1_700_000_000_000_000_000,
            "host_id": 1, "application_id": "critical-path", "topology": "single",
            "source": 4, "gpu_target": 1, "knobs": 0,
            "effective_source": "sim", "requested_source": "sim",
            "transport": "sim", "sim_transport": "memory", "fps": 30.0,
            "deadline_ms": 1000 / 30, "knobs_effective": 0, "load": False,
            "show_camera": False, "show_depth": False,
            "camera_mode": 0, "frame_limit": 0, "kernel": "roi", "bodies": 65536,
            "ai_input_size": 714, "distributed": False, "width": 1920, "height": 1080,
            "sim_chunk": 0, "pattern_enabled": False, "pattern": 0,
            "exposure": -1, "analog_gain": -1, "digital_gain": -1,
            "video_format": "", "cuda_mps_requested": False, "cuda_mps_active": False,
            "critical_sms": 0, "load_sms": 0,
            "dynamic_input_dims": True, "result_sync": True,
            "scheduler": "busypoll", "workers": 3, "knobs_requested": "",
            "image_id": "sha256:" + "a" * 64,
            "image_digest": "sha256:" + "a" * 64,
            "git_revision": "b" * 40, "git_dirty": False,
            "binary_sha256": "c" * 64, "deployment_manifest_sha256": "d" * 64,
            "gpu_uuid": "GPU-00000000-0000-0000-0000-000000000001",
            "gpu_name": "Fixture GPU", "cuda_driver_version": 12080,
            "kernel_release": "6.8.0-fixture",
            "ptp_locked": False, "ptp_warm_start": False, "ptp_offset_ns": 0,
            "ai_model": "",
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
        }

    def test_verified_manifest_binds_filename_and_device_uuid(self):
        cfg = self.manifest()
        status, error, normalized = collector.validate_sidecar(
            cfg, 1, "/tmp/run_123_host1.bin")
        self.assertEqual((status, error), ("verified", ""))
        self.assertEqual(normalized["device_uuid"], self.device_uuid)
        cfg["device_uuid"] = str(uuid.uuid4())
        self.assertEqual(collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[0], "invalid")
        cfg = self.manifest()
        cfg["host_id"] = 0
        self.assertEqual(collector.validate_sidecar(cfg, 0, "/tmp/run_123_host0.bin")[0], "invalid")
        cfg["host_id"] = True
        self.assertEqual(collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[0], "invalid")

    def test_effective_mps_green_context_and_video_axes_are_fail_closed(self):
        cfg = self.manifest()
        cfg["cuda_mps_requested"] = True
        self.assertEqual(collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[0],
                         "invalid")

        cfg = self.manifest()
        cfg["knobs"] = cfg["knobs_effective"] = metrics_wire.KNOB_BITS["k3"]
        self.assertEqual(collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[0],
                         "invalid")
        cfg.update(critical_sms=47, load_sms=94)
        self.assertEqual(collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[:2],
                         ("verified", ""))

        cfg = self.manifest()
        cfg["video_format"] = "MJPG"
        self.assertEqual(collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[0],
                         "invalid")

        # The sidecar remains additive v1: an older V4L2 artifact without the newer endpoint
        # binding is viewable but unverified. A present malformed value is corrupt, while the
        # current lowercase digest is verified.
        cfg = self.manifest()
        cfg.update(
            source=0, effective_source="v4l2", requested_source="v4l2",
            transport="v4l2", sim_transport="", video_format="MJPG",
            t0_clock="absent", t0_semantics="absent",
            tm_clock="absent", tm_semantics="absent",
        )
        self.assertEqual(
            collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[0], "legacy")
        cfg["v4l2_endpoint_fingerprint_sha256"] = ""
        self.assertEqual(
            collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[0], "invalid")
        cfg["v4l2_endpoint_fingerprint_sha256"] = "f" * 64
        self.assertEqual(
            collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[:2],
            ("verified", ""))

        cfg = self.manifest()
        cfg.pop("cuda_mps_active")
        self.assertEqual(collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[0],
                         "legacy")

    def test_old_provenance_remains_displayable_but_unverified(self):
        cfg = self.manifest()
        cfg.pop("deployment_manifest_sha256")
        status, error, _normalized = collector.validate_sidecar(
            cfg, 1, "/tmp/run_123_host1.bin")
        self.assertEqual(status, "legacy")
        self.assertIn("not comparison-grade", error)

    def test_timestamp_contract_is_source_specific_and_missing_is_legacy(self):
        cfg = self.manifest()
        cfg["t0_clock"] = "fpga_ptp"
        status, error, _ = collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")
        self.assertEqual(status, "invalid")
        self.assertIn("timestamp contract conflicts", error)

        cfg = self.manifest()
        cfg.pop("timestamp_contract")
        status, error, _ = collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")
        self.assertEqual(status, "legacy")
        self.assertIn("timestamp_contract", error)

    def test_hsb_ptp_state_is_metric_evidence_not_row_wide_provenance(self):
        cfg = self.manifest()
        cfg.update(
            source=3, effective_source="hsb", requested_source="roce", transport="roce",
            sim_transport="", ptp_locked=False, ptp_warm_start=False, ptp_offset_ns=50_000,
            t0_clock="fpga_ptp", t0_semantics="hsb_frame_timestamp",
            tm_clock="fpga_ptp", tm_semantics="hsb_payload_timestamp",
        )
        status, error, _ = collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")
        self.assertEqual((status, error), ("verified", ""))

    def test_wire_source_transport_and_deadline_contracts_are_exact(self):
        cfg = self.manifest()
        cfg.update(
            source=2, effective_source="hsb", requested_source="roce", transport="roce",
            sim_transport="", ptp_locked=True, ptp_warm_start=True, ptp_offset_ns=0,
            t0_clock="fpga_ptp", t0_semantics="hsb_frame_timestamp",
            tm_clock="fpga_ptp", tm_semantics="hsb_payload_timestamp",
        )
        status, error, _ = collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")
        self.assertEqual(status, "invalid")
        self.assertIn("wire source", error)

        for fps, deadline in ((float("nan"), 10), (30, float("inf")), (30, 25), (True, 1)):
            with self.subTest(fps=fps, deadline=deadline):
                cfg = self.manifest()
                cfg.update(fps=fps, deadline_ms=deadline)
                self.assertEqual(
                    collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[0],
                    "invalid",
                )

        cfg = self.manifest()
        cfg["kernel"] = "off"
        self.assertEqual(
            collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[:2],
            ("verified", ""),
        )
        cfg["scheduler"] = "simple"
        self.assertEqual(
            collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[:2],
            ("verified", ""),
        )

    def test_sidecar_accepts_released_and_current_scheduler_identities_only(self):
        for scheduler in ("busypoll", "simple", "event_based", "greedy"):
            with self.subTest(scheduler=scheduler):
                cfg = self.manifest()
                cfg["scheduler"] = scheduler
                self.assertEqual(
                    collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")[:2],
                    ("verified", ""),
                )

        cfg = self.manifest()
        cfg["scheduler"] = "unreviewed-scheduler"
        status, error, _ = collector.validate_sidecar(
            cfg, 1, "/tmp/run_123_host1.bin")
        self.assertEqual(status, "invalid")
        self.assertEqual(error, "effective scheduler is unknown")

    def test_ai_model_identity_is_exact_and_missing_field_is_legacy(self):
        cfg = self.manifest()
        cfg.pop("ai_model")
        status, error, _ = collector.validate_sidecar(cfg, 1, "/tmp/run_123_host1.bin")
        self.assertEqual(status, "legacy")
        self.assertIn("ai_model is missing", error)

        cfg = self.manifest()
        cfg.update(load=True, knobs_effective=metrics_wire.KNOB_BITS["load"],
                   ai_model="DA3-SMALL", engine_path="/work/models/small.engine",
                   engine_sha256="e" * 64)
        self.assertEqual(collector.validate_sidecar(
            cfg, 1, "/tmp/run_123_host1.bin")[:2], ("verified", ""))
        cfg["ai_model"] = "DA3-UNREVIEWED"
        self.assertEqual(collector.validate_sidecar(
            cfg, 1, "/tmp/run_123_host1.bin")[0], "invalid")

        cfg = self.manifest()
        cfg["ai_model"] = "DA3-BASE"
        self.assertEqual(collector.validate_sidecar(
            cfg, 1, "/tmp/run_123_host1.bin")[0], "invalid")

    def test_deadline_comes_from_effective_fps(self):
        state = {"effective_config": self.manifest()}
        self.assertAlmostEqual(bench.run_fps(state), 30.0)
        self.assertAlmostEqual(bench.run_budget_ms(state), 1000 / 30)
        cap = bench.Capture("r", 1, budget_ms=bench.run_budget_ms(state))
        cap.feed(1, None, 20.0, 10.0, None, None, time.time())
        self.assertEqual(cap.result()["deadline_miss_pct"], 0.0)

    def test_capture_timeout_scales_with_accepted_sample_count_and_fps(self):
        self.assertGreater(bench.capture_timeout_seconds(10_000, 60), 10_000 / 60)
        self.assertGreater(bench.capture_timeout_seconds(2_000, 1), 2_000)
        self.assertEqual(bench.capture_timeout_seconds(0, 60), bench.CAPTURE_TIMEOUT)

    def test_request_effective_mismatch_is_visible(self):
        state = {"manifest_status": "verified", "effective_config": self.manifest()}
        errors = bench.effective_mismatches(
            {"source": "sim", "sim_transport": "udp", "sim_fps": 60,
             "application_id": "critical-path", "load": False}, state)
        self.assertTrue(any("FPS" in error for error in errors), errors)

    def test_structured_scheduling_requires_matching_live_attestation(self):
        from labctl.scheduling import default_scheduling

        scheduling = default_scheduling()
        request = {
            "application_id": "critical-path", "source": "sim", "load": False,
            "scheduling": scheduling,
        }
        manifest = self.manifest()
        manifest.update(scheduling_requested=scheduling,
                        scheduling_effective=scheduling,
                        runtime_attestation_status="verified")
        state = {"manifest_status": "verified", "effective_config": manifest}
        self.assertEqual(bench.effective_mismatches(request, state), [])

        for changes, label in (
            ({"runtime_attestation_status": "mismatch"}, "runtime scheduling attestation"),
            ({"scheduling_effective": None}, "runtime scheduling effective state"),
        ):
            changed = dict(manifest, **changes)
            errors = bench.effective_mismatches(
                request, {"manifest_status": "verified", "effective_config": changed})
            self.assertTrue(any(label in error for error in errors), errors)

        diagnostic = default_scheduling()
        diagnostic["branch_flow"]["ai"] = {"mode": "keep_latest", "capacity": 1}
        diagnostic_request = dict(request, scheduling=diagnostic)
        diagnostic_manifest = dict(
            manifest,
            scheduling_requested=diagnostic,
            scheduling_effective=None,
            runtime_attestation_status="diagnostic",
            runtime_attestation_differences=[
                "ai branch-flow runtime counters are not yet observable"],
        )
        self.assertEqual(bench.effective_mismatches(
            diagnostic_request,
            {"manifest_status": "verified", "effective_config": diagnostic_manifest}), [])
        diagnostic_manifest["runtime_attestation_differences"] = [
            "critical role policy/priority/affinity was not observed"]
        self.assertTrue(bench.effective_mismatches(
            diagnostic_request,
            {"manifest_status": "verified", "effective_config": diagnostic_manifest}))

    def test_run_request_schema_rejects_unknown_types_alias_conflicts_and_native_gain_holes(self):
        for request, wanted in (
            ({"application_id": "critical-path", "source": "sim", "sim_fsp": 17},
             "unknown run request field"),
            ({"load": 1}, "load must be a boolean"),
            ({"bodies": True}, "bodies must be an integer"),
            ({"source": "v4l2", "video_format": 123}, "video_format must be a string"),
            ({"knobs": "k3", "greenctx": False}, "greenctx conflicts"),
            ({"show_depth": True, "depth": False}, "depth conflicts"),
            ({"source": "roce", "hsb_digital_gain": 3}, "must be one of"),
            ({"source": "roce", "exposure": 0}, "exposure must be -1"),
            ({"source": "roce", "digital_gain": 2, "hsb_digital_gain": 4},
             "digital_gain conflicts"),
        ):
            with self.subTest(request=request):
                self.assertIn(wanted, control.validate_run_request(request, None))

        canonical = {"application_id": "critical-path", "source": "sim", "knobs": "k1,k3",
                     "rtos": True, "greenctx": True, "pin": False,
                     "show_camera": True, "cam": True, "show_depth": False, "depth": False}
        self.assertEqual(control.validate_run_request(canonical, None), "")

    def test_every_material_requested_axis_is_compared_to_effective_evidence(self):
        manifest = self.manifest()
        manifest.update(cuda_mps_requested=False, cuda_mps_active=False,
                        critical_sms=0, load_sms=0, video_format="")
        request = {
            "application_id": "critical-path", "source": "sim", "sim_transport": "memory",
            "sim_width": 1920, "sim_height": 1080, "sim_bytes": 1920 * 1080 * 4,
            "sim_fps": 30, "sim_chunk": 0, "kernel": "roi", "load": False,
            "show_camera": False, "show_depth": False, "knobs": "", "mps": False,
        }
        state = {"manifest_status": "verified", "effective_config": manifest}
        self.assertEqual(bench.effective_mismatches(request, state), [])
        cases = [
            ({"sim_width": 1280}, "synthetic width"),
            ({"sim_bytes": 0, "sim_height": 720}, "synthetic height"),
            ({"sim_bytes": 1024}, "synthetic achieved height"),
            ({"mps": True}, "CUDA MPS"),
        ]
        for changes, label in cases:
            changed = dict(request, **changes)
            with self.subTest(changes=changes):
                self.assertTrue(any(label in error
                                    for error in bench.effective_mismatches(changed, state)))

        k3_manifest = dict(manifest, knobs_effective=metrics_wire.KNOB_BITS["k3"], knobs=8,
                           critical_sms=99, load_sms=42)
        k3_request = dict(request, knobs="k3", critical_sms=99)
        self.assertEqual(bench.effective_mismatches(
            k3_request, {"manifest_status": "verified", "effective_config": k3_manifest}), [])
        k3_manifest["critical_sms"] = 98
        self.assertTrue(any("critical Green Context" in error for error in
                            bench.effective_mismatches(
                                k3_request, {"manifest_status": "verified",
                                             "effective_config": k3_manifest})))

        hsb = dict(manifest, effective_source="hsb", transport="roce",
                   exposure=200, analog_gain=12, digital_gain=4)
        hsb_request = dict(request, source="roce", transport="roce", exposure=200,
                           analog_gain=12, hsb_digital_gain=4)
        for field, value, label in (("exposure", 201, "exposure"),
                                    ("analog_gain", 13, "analog gain"),
                                    ("hsb_digital_gain", 8, "digital gain")):
            changed = dict(hsb_request)
            changed[field] = value
            self.assertTrue(any(label in error for error in bench.effective_mismatches(
                changed, {"manifest_status": "verified", "effective_config": hsb})))

        v4l2 = dict(manifest, effective_source="v4l2", transport="v4l2",
                    width=640, height=480, fps=30.0, video_format="MJPG")
        v4l2_request = dict(request, source="v4l2", video_width=640, video_height=480,
                            video_fps=30, video_format="YUYV")
        self.assertTrue(any("video format" in error for error in bench.effective_mismatches(
            v4l2_request, {"manifest_status": "verified", "effective_config": v4l2})))

        tcp = dict(manifest, effective_source="sim", sim_transport="tcp",
                   width=64, height=64, sim_chunk=64 * 64 * 4)
        tcp_request = dict(request, source="sim", sim_transport="tcp",
                           sim_width=64, sim_height=64, sim_bytes=0, sim_chunk=0)
        self.assertFalse(any("synthetic chunk" in error for error in
                             bench.effective_mismatches(
                                 tcp_request,
                                 {"manifest_status": "verified", "effective_config": tcp})))


class IdentityPersistenceBundleTest(unittest.TestCase):
    def test_benchmark_status_is_bounded_host_scoped_and_target_free(self):
        def forbidden(*_args, **_kwargs):
            raise AssertionError("status must not invoke a target or identity hook")

        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(
            forbidden, forbidden, store, host_name=forbidden, host_identity=forbidden,
            sensitive_values=forbidden,
        )
        lab.queue = {
            1: [
                {"repeats": 3, "config": {"unbounded-secret": "do-not-return"}},
                {"repeats": 2, "config": {}},
            ],
            2: [{"repeats": 4, "config": {}}],
        }
        lab.results = [
            {"host_id": 1, "qualification": "comparison-grade", "large": "x" * 100_000},
            {"host_id": 1, "qualification": "invalid", "aborted": "failed"},
            {"host_id": 2, "qualification": "experimental"},
        ]
        lab.run = {
            "active": True, "host_id": 2, "total": 9, "phase": "capturing",
            "point": "p" * 2_000, "repeat": 1, "captured": 17, "target": 2_000,
            "started_at": 123.5, "message": "m" * 2_000,
            "batch": [{"host_id": 1}, {"host_id": 1}, {"host_id": 2}],
        }

        status = lab.status_snapshot(1)
        self.assertTrue(status["active"])
        self.assertEqual(status["host_id"], 1)
        self.assertEqual(status["queue"], {"experiments": 2, "planned_points": 5})
        self.assertEqual(status["results"]["total"], 2)
        self.assertEqual(status["results"]["comparison-grade"], 1)
        self.assertEqual(status["results"]["invalid"], 1)
        self.assertEqual(status["results"]["aborted"], 0)
        self.assertEqual(status["results"]["failed"], 1)
        self.assertEqual(status["run"]["completed_points"], 3)
        self.assertEqual(status["run"]["scope_completed_points"], 2)
        self.assertEqual(len(status["run"]["point"]), bench.STATUS_POINT_MAX_CHARS)
        self.assertEqual(len(status["run"]["message"]), bench.STATUS_MESSAGE_MAX_CHARS)
        encoded = json.dumps(status)
        self.assertNotIn("unbounded-secret", encoded)
        self.assertNotIn("x" * 1_000, encoded)

        lab.run = None
        idle = lab.status_snapshot()
        self.assertFalse(idle["active"])
        self.assertEqual((idle["phase"], idle["run"]), ("idle", None))

    def test_empty_store_is_created_lazily_on_first_mutation(self):
        root = pathlib.Path(tempfile.mkdtemp())
        store = root / "not-created-yet"
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store)
        self.assertFalse(store.exists())
        lab.register(1, {"source": "sim"}, samples=100)
        self.assertTrue((store / "state.json").is_file())

    def test_recycled_host_slot_does_not_inherit_queue_or_results(self):
        store = pathlib.Path(tempfile.mkdtemp())
        current = {"uuid": str(uuid.uuid4()), "name": "Old"}
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store,
                          host_identity=lambda _hid: {"device_uuid": current["uuid"],
                                                      "name": current["name"]})
        experiment = lab.register(1, {"source": "sim"}, samples=100)
        lab.results.append({"host_id": 1, "device_uuid": current["uuid"],
                            "host_name": "Old", "experiment_id": experiment["id"],
                            "label": "old", "spans": {}, "config": {}})
        lab._save()
        current.update(uuid=str(uuid.uuid4()), name="Replacement")
        self.assertEqual(lab.snapshot(1)["queue"], [])
        self.assertEqual(lab.snapshot(1)["results"], [])

    def test_bundle_is_redacted_checksummed_and_contains_schema(self):
        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store,
                          sensitive_values=lambda: ["secret-host"])
        lab.results.append({"host_id": 1, "device_uuid": "device", "host_name": "Box",
                            "label": "secret-host at 10.22.33.44", "config": {}, "spans": {},
                            "provenance": {"alias": "secret-host", "image_id": "sha256:abc"}})
        dirty_row = qualified_row()
        dirty_row.update({
            "host_id": 1, "device_uuid": "dirty-device", "host_name": "Box",
            "label": "dirty deployment", "config": {},
        })
        dirty_row["effective_config"]["git_dirty"] = True
        lab.results.append(dirty_row)
        payload = lab.result_bundle()
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            root, names = wrapped_bundle_members(archive)
            self.assertTrue({"manifest.json", "summary.json", "summary.csv",
                             "metric_schema.json", "catalog/catalog.json",
                             "catalog/dependency-lock.json", "README.txt",
                             "SHA256SUMS"}.issubset(names))
            self.assertNotIn("verify_checksums.py", names)
            manifest = json.loads(read_bundle_member(archive, root, "manifest.json"))
            self.assertEqual(manifest["schema"], "determinism-lab/result-bundle/v4")
            self.assertEqual(manifest["archive_root"], root)
            summary = json.loads(read_bundle_member(archive, root, "summary.json"))
            dirty = next(row for row in summary if row["label"] == "dirty deployment")
            self.assertEqual(dirty["qualification"], "experimental")
            self.assertTrue(any("Git state" in reason
                                for reason in dirty["qualification_reasons"]))
            self.assertEqual(manifest["qualification_policy_version"],
                             bench.QUALIFICATION_POLICY_VERSION)
            self.assertIn("metric_qualifications", dirty)
            self.assertEqual(dirty["metric_qualifications"]["critical_compute"]["status"],
                             "experimental")
            csv_text = read_bundle_member(archive, root, "summary.csv").decode()
            self.assertIn("compute_qualification", csv_text.splitlines()[0])
            self.assertIn("transport_qualification_reasons", csv_text.splitlines()[0])
            self.assertIn("ai_admission_drop_pct", csv_text.splitlines()[0])
            self.assertIn("graphics_capture_started_at", csv_text.splitlines()[0])
            self.assertIn("graphics_after_source", csv_text.splitlines()[0])
            schema = json.loads(read_bundle_member(archive, root, "metric_schema.json"))
            self.assertIn("ai_admission_drops", schema["quality_fields"])
            self.assertEqual(schema["wire_version"], metrics_wire.VERSION)
            self.assertEqual(schema["record_size"], metrics_wire.RECORD_SIZE)
            self.assertEqual(schema["record_fields"][-1], "frame_prep_gpu_ns")
            readme = read_bundle_member(archive, root, "README.txt").decode()
            self.assertIn("Do not execute code from a result bundle", readme)
            self.assertIn("scripts/bundle_tail_report.py", readme)
            self.assertIn("always an experimental cross-clock", readme)
            self.assertIn("2000 samples", readme)
            self.assertIn("Original\n  byte-for-byte device .build.json files", readme)
            lock_bytes = read_bundle_member(archive, root, "catalog/dependency-lock.json")
            expected_lock = (REPO_ROOT / "catalog" / "dependency-lock.json").read_bytes()
            self.assertEqual(lock_bytes, expected_lock)
            lock_sha = hashlib.sha256(lock_bytes).hexdigest()
            self.assertEqual(manifest["catalog_snapshot_sha256"][
                "catalog/dependency-lock.json"], lock_sha)
            self.assertEqual(dirty["readiness"]["engine_identities"]["DA3-BASE"]["build"][
                "dependency_lock_sha256"], lock_sha)
            engine_metadata = manifest["engine_build_metadata"]
            self.assertFalse(engine_metadata["original_device_files_included"])
            self.assertTrue(engine_metadata["validated_onboarding_snapshots_included"])
            self.assertIn("readiness.engine_identities", engine_metadata["snapshot_location"])
            self.assertIn("no target I/O", engine_metadata["note"])
            for name in ("summary.json", "summary.csv"):
                text = read_bundle_member(archive, root, name).decode()
                self.assertNotIn("secret-host", text)
                self.assertNotIn("10.22.33.44", text)
                self.assertIn("[redacted-", text)
            sums = read_bundle_member(archive, root, "SHA256SUMS").decode().splitlines()
            self.assertTrue(any(line.endswith("  summary.json") for line in sums))
            self.assertFalse(any(f"  {root}/" in line for line in sums))
            for line in sums:
                digest, name = line.split("  ", 1)
                self.assertEqual(
                    digest, hashlib.sha256(read_bundle_member(archive, root, name)).hexdigest()
                )

    def test_bundle_truthfully_reports_absent_onboarding_engine_snapshots(self):
        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store)
        lab.results.append({"host_id": 1, "device_uuid": "device", "host_name": "Box",
                            "label": "legacy", "config": {}, "spans": {}})
        with zipfile.ZipFile(io.BytesIO(lab.result_bundle())) as archive:
            root, _ = wrapped_bundle_members(archive)
            manifest = json.loads(read_bundle_member(archive, root, "manifest.json"))
        metadata = manifest["engine_build_metadata"]
        self.assertFalse(metadata["original_device_files_included"])
        self.assertFalse(metadata["validated_onboarding_snapshots_included"])

    def test_bundle_extracts_into_one_directory_without_executable_members(self):
        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store)
        with tempfile.TemporaryDirectory() as raw:
            destination = pathlib.Path(raw)
            with zipfile.ZipFile(io.BytesIO(lab.result_bundle())) as archive:
                archive.extractall(destination)
            children = list(destination.iterdir())
            self.assertEqual(len(children), 1)
            self.assertTrue(children[0].is_dir())
            self.assertFalse(any(
                path.suffix in {".py", ".ps1", ".bat", ".cmd", ".sh", ".exe"}
                for path in children[0].rglob("*") if path.is_file()
            ))

    def test_bundle_members_share_one_atomic_result_snapshot(self):
        """A clear/append racing ZIP construction cannot mix result generations."""
        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store,
                          host_name=lambda _hid: "Bench")
        for index in range(2):
            lab.results.append({
                "host_id": 1, "device_uuid": "device", "host_name": "Bench",
                "label": f"point-{index}", "config": {}, "spans": {},
            })

        original_csv = lab.csv

        def race_after_snapshot(host_id=None, *, rows=None):
            # result_bundle must pass its already-closed generation.  Mutating the live list at
            # this exact seam models both capture append and clear without timing-dependent tests.
            self.assertIsNotNone(rows)
            with lab._lock:
                lab.results[:] = [{
                    "host_id": 1, "device_uuid": "new", "host_name": "Bench",
                    "label": "new-generation", "config": {}, "spans": {},
                }]
            return original_csv(host_id, rows=rows)

        with mock.patch.object(lab, "csv", side_effect=race_after_snapshot):
            payload = lab.result_bundle()
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            root, _ = wrapped_bundle_members(archive)
            summary = json.loads(read_bundle_member(archive, root, "summary.json"))
            csv_rows = list(csv.DictReader(io.StringIO(
                read_bundle_member(archive, root, "summary.csv").decode()
            )))
            manifest = json.loads(read_bundle_member(archive, root, "manifest.json"))
        self.assertEqual([row["label"] for row in summary], ["point-0", "point-1"])
        self.assertEqual([row["label"] for row in csv_rows], ["point-0", "point-1"])
        self.assertEqual(manifest["result_count"], 2)

    def test_bundle_raw_bytes_share_the_closed_snapshot_even_if_source_is_deleted(self):
        """Clearing raw files after the lock closes cannot create a torn export."""
        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store)
        raw_files = lab._persist_raw("race", {"critical": [valid_record()]})
        raw_path = lab.dir / raw_files[0]
        expected = raw_path.read_bytes()
        lab.results.append({
            "host_id": 1, "device_uuid": "device", "host_name": "Bench",
            "label": "raw-generation", "config": {}, "spans": {},
            "raw_files": raw_files,
        })
        original_export = lab._export_rows_from_snapshot

        def delete_after_raw_snapshot(snapshot):
            raw_path.unlink()
            return original_export(snapshot)

        with mock.patch.object(
                lab, "_export_rows_from_snapshot", side_effect=delete_after_raw_snapshot):
            payload = lab.result_bundle()
        self.assertFalse(raw_path.exists())
        DashboardClient._verify_bundle(payload)
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            root, names = wrapped_bundle_members(archive)
            logical_name = "raw/" + pathlib.Path(raw_files[0]).name
            self.assertIn(logical_name, names)
            self.assertEqual(read_bundle_member(archive, root, logical_name), expected)

    def test_bundle_enforces_early_raw_and_final_aggregate_size_bounds(self):
        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store)
        raw_dir = lab.dir / "raw"
        raw_dir.mkdir(parents=True)
        (raw_dir / "a.bin").write_bytes(b"a" * 50)
        (raw_dir / "b.bin").write_bytes(b"b" * 50)
        lab.results.append({
            "host_id": 1, "device_uuid": "device", "host_name": "Bench",
            "label": "bounded", "config": {}, "spans": {},
            "raw_files": ["raw/a.bin", "raw/b.bin"],
        })
        with mock.patch.object(bench, "MAX_BUNDLE_UNCOMPRESSED_BYTES", 100), \
                mock.patch.object(bench, "RESULT_BUNDLE_METADATA_RESERVE_BYTES", 20), \
                mock.patch.object(bench, "MAX_BUNDLE_RAW_FILE_BYTES", 100), \
                self.assertRaisesRegex(ValueError, "insufficient room"):
            lab.result_bundle()

        lab.results[0]["raw_files"] = []
        with mock.patch.object(bench, "MAX_BUNDLE_UNCOMPRESSED_BYTES", 100), \
                self.assertRaisesRegex(ValueError, "uncompressed limit"):
            lab.result_bundle()

    def test_state_write_failure_rolls_back_in_memory_mutation_and_fails_loud(self):
        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store)
        before_queue = copy.deepcopy(lab.queue)
        before_next = lab._next_id
        real_atomic = bench._atomic_write

        def fail_state(path, payload):
            if pathlib.Path(path).name == "state.json":
                raise OSError("fixture disk full")
            return real_atomic(path, payload)

        with mock.patch.object(bench, "_atomic_write", side_effect=fail_state), \
                self.assertRaisesRegex(OSError, "disk full"):
            lab.register(1, {"source": "sim"})
        self.assertEqual(lab.queue, before_queue)
        self.assertEqual(lab._next_id, before_next)

    def test_raw_evidence_write_is_all_or_nothing_and_fails_loud(self):
        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store)
        record = (1, 2, 3, 4, 5, 6, 7, 8, 9)
        real_atomic = bench._atomic_write
        raw_writes = 0

        def fail_second_role(path, payload):
            nonlocal raw_writes
            if pathlib.Path(path).parent.name == "raw":
                raw_writes += 1
                if raw_writes == 2:
                    raise OSError("fixture raw disk full")
            return real_atomic(path, payload)

        with mock.patch.object(bench, "_atomic_write", side_effect=fail_second_role), \
                self.assertRaisesRegex(OSError, "raw disk full"):
            lab._persist_raw("run-fixture", {"critical": [record], "ai": [record]})
        raw_dir = store / "raw"
        self.assertEqual(list(raw_dir.iterdir()) if raw_dir.exists() else [], [])
        self.assertEqual(lab.results, [])

    def test_corrupt_current_state_recovers_from_backup_but_never_silently_empties(self):
        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store)
        exp = lab.register(1, {"source": "sim"})
        (store / "state.json.bak").write_bytes((store / "state.json").read_bytes())
        (store / "state.json").write_text("{broken", encoding="utf-8")
        recovered = bench.Bench(lambda *_: None, lambda _hid: {}, store)
        self.assertEqual(recovered.queue[1][0]["id"], exp["id"])

        (store / "state.json").write_text("{broken", encoding="utf-8")
        (store / "state.json.bak").write_text("{also-broken", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "refusing to replace"):
            bench.Bench(lambda *_: None, lambda _hid: {}, store)

    def test_structurally_corrupt_current_state_recovers_from_backup(self):
        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store)
        exp = lab.register(1, {"source": "sim"})
        good = (store / "state.json").read_bytes()
        (store / "state.json.bak").write_bytes(good)
        current = json.loads(good)
        current["results"] = [1]
        (store / "state.json").write_text(json.dumps(current), encoding="utf-8")
        recovered = bench.Bench(lambda *_: None, lambda _hid: {}, store)
        self.assertEqual(recovered.queue[1][0]["id"], exp["id"])

    def test_csv_neutralizes_spreadsheet_formulas_without_changing_json(self):
        store = pathlib.Path(tempfile.mkdtemp())
        lab = bench.Bench(lambda *_: None, lambda _hid: {}, store,
                          host_name=lambda _hid: "@field-box")
        lab.results.append({
            "host_id": 1, "device_uuid": "device", "host_name": "@field-box",
            "label": "=1+1", "config": {"note": "  +cmd"}, "spans": {},
        })
        parsed = next(csv.DictReader(io.StringIO(lab.csv())))
        self.assertEqual(parsed["host"], "'@field-box")
        self.assertEqual(parsed["label"], "'=1+1")
        self.assertEqual(parsed["cfg_note"], "'  +cmd")
        self.assertEqual(parsed["outcome"], "complete")
        with zipfile.ZipFile(io.BytesIO(lab.result_bundle())) as archive:
            root, _ = wrapped_bundle_members(archive)
            summary = json.loads(read_bundle_member(archive, root, "summary.json"))
        self.assertEqual(summary[0]["label"], "=1+1")
        self.assertEqual(summary[0]["host_name"], "@field-box")
        self.assertEqual(summary[0]["outcome"], "complete")


class QuietCaptureIntegrityTest(unittest.TestCase):
    @staticmethod
    def critical(frame, t1, ai=0, tf=True):
        split = t1 + 100 if tf else 0
        return (frame, 0, t1, split, t1 + 300, ai, 0, 0, 150)

    def test_remote_quiet_reader_uses_post_snapshot_n_and_ai_n_plus_one(self):
        critical = [self.critical(0, 11_000_000_000),
                    self.critical(1, 12_000_000_000)]
        ai = [(0, 0, 0, 0, 0, 100, 5, 0, 0),
              (1, 0, 0, 0, 0, 200, 7, 0, 0),
              (2, 0, 0, 0, 0, 300, 9, 0, 0)]
        encode = lambda records: base64.b64encode(
            b"".join(metrics_wire.RECORD.pack(*record) for record in records)).decode()
        response = (f"DLWINDOW:1\nDLCRIT:{encode(critical)}\nDLAIPREFIX:1\n"
                    f"DLAI:{encode(ai)}\nDLEND\n")
        completed = mock.Mock(returncode=0)
        completed.communicate.return_value = (response, "")
        with mock.patch.object(collector.subprocess, "Popen", return_value=completed) as popen:
            result = collector.read_run_files(
                "fixture", "~/results/run.bin", "~/results/ai.bin",
                expected_records=2, expected_ai_records=2, timeout=1000,
                target_fingerprint_sha256="9" * 64)
        command = popen.call_args.args[0][-1]
        self.assertIn("critical_need=$((critical_base + 144))", command)
        self.assertIn("ai_need=$((ai_base + 216))", command)
        self.assertIn("ai_start=$ai_base", command)
        self.assertIn("+ 1000", command)
        self.assertNotIn("ai_base -", command)
        self.assertEqual(result["capture_window"], "post-baseline-fixed-n")
        self.assertEqual(result["ai_prefix_records"], 1)
        self.assertEqual(result["critical"], critical)
        self.assertEqual(result["ai"], ai)

    def test_remote_quiet_reader_is_promptly_cancellable(self):
        cancel = threading.Event()
        cancel.set()

        class Hanging:
            returncode = None
            terminated = False

            def communicate(self, timeout=None):
                if not self.terminated:
                    raise subprocess.TimeoutExpired("ssh", timeout)
                self.returncode = -15
                return "", ""

            def terminate(self):
                self.terminated = True

            def kill(self):
                self.terminated = True

        process = Hanging()
        with mock.patch.object(collector.subprocess, "Popen", return_value=process):
            result = collector.read_run_files(
                "fixture", "~/results/run.bin", expected_records=1,
                timeout=100_000, cancel_event=cancel,
                target_fingerprint_sha256="9" * 64)
        self.assertTrue(process.terminated)
        self.assertIn("cancelled", result["errors"][0])

    def test_requested_ai_is_a_required_fixed_n_sample_set(self):
        records = [self.critical(0, 1_000_000_000),
                   self.critical(1, 12_000_000_000),
                   self.critical(2, 13_000_000_000)]
        cap = bench.Capture("run", 2, require_ai=True)
        bench.Bench._fill_from_records(cap, {"critical": records, "ai": [], "errors": []},
                                       2, finish_short=False)
        self.assertEqual(len(cap.data["compute"]), 2)
        self.assertFalse(cap.done)
        self.assertTrue(cap.result()["short"])
        self.assertEqual(cap.result()["ai_coverage_pct"], 0.0)

        # First post-snapshot AI record is an excluded cumulative-counter baseline; the following
        # two are the exact fixed-N latency set. Four inputs were rejected between baseline and
        # final acceptance, so 2/6 attempts were accepted.
        ai = [(0, 0, 0, 0, 0, 100, 5, 0),
              (1, 0, 0, 0, 0, 200, 7, 0),
              (2, 0, 0, 0, 0, 300, 9, 0)]
        complete = bench.Capture("run", 2, require_ai=True)
        bench.Bench._fill_from_records(
            complete, {"critical": records, "ai": ai, "errors": [],
                       "capture_window": "post-baseline-fixed-n", "ai_prefix_records": 1}, 2,
            finish_short=False)
        self.assertTrue(complete.done)
        result = complete.result()
        self.assertEqual(result["ai_coverage_pct"], 100.0)
        self.assertEqual(result["ai_admission_drops"], 4)
        self.assertEqual(result["ai_input_attempts"], 6)
        self.assertEqual(result["ai_admission_drop_pct"], 66.67)
        self.assertEqual(result["ai_acceptance_pct"], 33.33)
        self.assertEqual(result["ai_admission_window"], "first-accepted-post-snapshot")
        self.assertEqual(result["ai_evidence_prefix_records"], 1)
        self.assertEqual(complete.data["ai"], [0.0002, 0.0003])

    def test_ai_drop_counter_regression_and_missing_boundary_fail_closed(self):
        critical = [self.critical(0, 11_000_000_000)]
        regressed = [(0, 0, 0, 0, 0, 100, 5, 0),
                     (1, 0, 0, 0, 0, 200, 4, 0)]
        cap = bench.Capture("run", 1, require_ai=True)
        bench.Bench._fill_from_records(
            cap, {"critical": critical, "ai": regressed, "errors": [],
                  "capture_window": "post-baseline-fixed-n", "ai_prefix_records": 1}, 1,
            finish_short=False)
        self.assertIn("regressed", cap.aborted)

        no_boundary = bench.Capture("run", 1, require_ai=True)
        bench.Bench._fill_from_records(
            no_boundary, {"critical": critical,
                          "ai": [(0, 0, 0, 0, 0, 100, 0, 0)], "errors": []}, 1,
            finish_short=False)
        self.assertIn("capture-boundary", no_boundary.aborted)

    def test_missing_tf_uses_whole_host_span_once(self):
        records = [self.critical(0, 1_000_000_000),
                   self.critical(1, 12_000_000_000, tf=False)]
        cap = bench.Capture("run", 1)
        bench.Bench._fill_from_records(cap, records, 1, finish_short=False)
        self.assertEqual(cap.data["compute"], [0.0003])
        self.assertEqual(len(cap.data["compute"]), 1, "quiet records must not be nested/replayed")

    def test_viewer_activation_remains_unknown_without_native_evidence(self):
        view = collector.activation_view({
            "config": {"manifest_complete": True, "load": True,
                       "show_camera": True, "show_depth": True},
            "activation_evidence": {"critical": "ready", "ai": "ready",
                                    "camera_viewer": "ready", "depth_viewer": "ready"},
        })
        self.assertEqual(view["roles"]["critical"], "ready")
        self.assertEqual(view["roles"]["ai"], "ready")
        self.assertEqual(view["roles"]["camera_viewer"], "unknown")
        self.assertEqual(view["roles"]["depth_viewer"], "unknown")
        self.assertEqual(view["status"], "unknown")
        row = qualified_row()
        row["requested_config"] = {"show_camera": True}
        row["activation"] = view
        qualification, reasons = bench.qualify_result(row)
        self.assertEqual(qualification, "invalid")
        self.assertTrue(any("camera viewer activation is unknown" in reason for reason in reasons))

    def test_qualification_distinguishes_comparison_experimental_and_invalid(self):
        row = qualified_row(load=True)
        self.assertEqual(bench.qualify_result(row), ("comparison-grade", []))
        row["effective_config"]["git_dirty"] = True
        qualification, reasons = bench.qualify_result(row)
        self.assertEqual(qualification, "experimental")
        self.assertTrue(any("Git state" in reason for reason in reasons))
        row["effective_config"]["git_dirty"] = False
        row["clocks"] = {"locked": False}
        self.assertEqual(bench.qualify_result(row)[0], "experimental")
        row["short"] = True
        self.assertEqual(bench.qualify_result(row)[0], "invalid")

    def test_no_result_sync_invalidates_every_metric_in_the_row(self):
        row = qualified_row(load=True)
        row["effective_config"]["result_sync"] = False
        qualifications = bench.qualify_metrics(row)
        expected = {metric_id for metric_id, value in qualifications.items()
                    if value["status"] != "unavailable"}
        self.assertTrue(expected)
        self.assertTrue(all(qualifications[metric_id]["status"] == "invalid"
                            for metric_id in expected))
        self.assertTrue(all(any("synchronization" in reason
                                for reason in qualifications[metric_id]["reasons"])
                            for metric_id in expected))
        qualification, reasons = bench.qualify_result(row)
        self.assertEqual(qualification, "invalid")
        self.assertTrue(any("synchronization" in reason for reason in reasons))

    def test_frame_gaps_invalidate_complete_survivor_sample_sets(self):
        row = qualified_row(load=True)
        self.assertEqual(row["spans"]["compute"]["n"], row["samples_target"])
        row["gaps"] = 7
        qualifications = bench.qualify_metrics(row)
        expected = [value for value in qualifications.values()
                    if value["status"] != "unavailable"]
        self.assertTrue(expected)
        self.assertTrue(all(value["status"] == "invalid" for value in expected))
        qualification, reasons = bench.qualify_result(row)
        self.assertEqual(qualification, "invalid")
        self.assertTrue(any("selection-biased" in reason for reason in reasons))

    def test_live_capture_and_stale_artifact_identities_are_never_comparison_grade(self):
        row = qualified_row(load=True)
        row["sample_window"] = "live-first-accepted"
        self.assertEqual(bench.qualify_result(row)[0], "invalid")

        mutations = (
            ("image_id", "sha256:" + "0" * 64),
            ("deployment_manifest_sha256", "0" * 64),
            ("binary_sha256", "0" * 64),
            ("engine_sha256", "0" * 64),
            ("gpu_uuid", "GPU-00000000-0000-0000-0000-000000000000"),
        )
        for field, value in mutations:
            with self.subTest(field=field):
                stale = qualified_row(load=True)
                stale["effective_config"][field] = value
                if field == "image_id":
                    stale["effective_config"]["image_digest"] = value
                self.assertEqual(bench.qualify_result(stale)[0], "invalid")

    def test_clock_contract_accepts_index_zero_and_nullable_memory_but_rejects_drift(self):
        row = qualified_row()
        current = row["readiness"]["clock_lock_attestation"]
        captured = row["clocks"]["attestation"]
        current.update({
            "backend": "devfreq", "profile": "thor-1242-v1", "nvsmi_index": 0,
            "target_sm_mhz": 1242, "target_mem_mhz": None,
        })
        captured.update({
            "backend": "devfreq", "profile": "thor-1242-v1", "gpu_index": 0,
            "target_sm_mhz": 1242, "target_mem_mhz": None,
        })
        self.assertEqual(bench.qualify_result(row), ("comparison-grade", []))

        for field, value in (
            ("gpu_uuid", "GPU-00000000-0000-0000-0000-000000000000"),
            ("nvsmi_index", 1),
            ("target_sm_mhz", 999),
            ("profile", "different-profile"),
        ):
            with self.subTest(field=field):
                changed = copy.deepcopy(row)
                changed["readiness"]["clock_lock_attestation"][field] = value
                qualification, reasons = bench.qualify_result(changed)
                self.assertEqual(qualification, "invalid")
                self.assertTrue(any("GPU" in reason or "clock-lock" in reason
                                    for reason in reasons), reasons)

    def test_distributed_ai_is_topology_local_and_not_cross_topology_comparison_grade(self):
        row = qualified_row(load=True)
        row["requested_config"].update(
            application_id="critical-path-distributed", distributed=True)
        row["effective_config"].update(
            application_id="critical-path-distributed", topology="distributed",
            binary_sha256="f" * 64)
        qualifications = bench.qualify_metrics(row)
        self.assertEqual(qualifications["critical_host_path"]["status"],
                         "comparison-grade")
        self.assertEqual(qualifications["ai_workload"]["status"], "experimental")
        self.assertTrue(any("UCXX" in reason and "must not be compared" in reason
                            for reason in qualifications["ai_workload"]["reasons"]))
        self.assertEqual(bench.qualify_result(row)[0], "experimental")

    def test_application_metric_subset_is_enforced_during_result_qualification(self):
        row = qualified_row(load=True)
        row["effective_config"]["application_id"] = "restricted-app"
        descriptor = {
            "id": "restricted-app", "topology": "single-process",
            "metric_ids": [metric_id for metric_id in bench.METRIC_BY_ID
                           if metric_id != "ai_workload"],
        }
        with mock.patch.object(bench.descriptor_catalog, "application_descriptor",
                               return_value=descriptor):
            qualifications = bench.qualify_metrics(row)
            overall = bench.qualify_result(row)[0]
        self.assertEqual(qualifications["ai_workload"]["status"], "invalid")
        self.assertTrue(any("does not emit" in reason
                            for reason in qualifications["ai_workload"]["reasons"]))
        self.assertEqual(overall, "invalid")

    def test_nearest_rank_and_p99_sample_floor_are_unambiguous(self):
        summary = bench.summarize([1, 2, 3, 4])
        self.assertEqual(summary["p50"], 2)
        self.assertEqual(summary["p90"], 4)

        exploratory = qualified_row(samples=100)
        quals = bench.qualify_metrics(exploratory)
        self.assertEqual(quals["critical_compute"]["status"], "experimental")
        self.assertTrue(any("at least 1000" in reason
                            for reason in quals["critical_compute"]["reasons"]))
        self.assertEqual(bench.qualify_result(exploratory)[0], "experimental")
        self.assertEqual(bench.qualify_result(qualified_row(samples=1000))[0],
                         "comparison-grade")
        self.assertEqual(bench.qualify_result(qualified_row(samples=2000))[0],
                         "comparison-grade")

    def test_hsb_cross_clock_is_always_experimental_without_tainting_host_metrics(self):
        row = qualified_row(source="hsb")
        quals = bench.qualify_metrics(row)
        self.assertEqual(quals["photon_to_memory"]["status"], "experimental")
        self.assertTrue(any("does not" in reason and "promote" in reason
                            for reason in quals["photon_to_memory"]["reasons"]))
        self.assertEqual(quals["sensor_readout"]["status"], "comparison-grade")
        self.assertEqual(quals["critical_host_path"]["status"], "comparison-grade")
        self.assertEqual(quals["frame_preparation"]["status"], "experimental")
        self.assertEqual(quals["critical_compute"]["status"], "experimental")
        self.assertEqual(bench.qualify_result(row)[0], "experimental")

        # PTP unlock adds source-metric evidence but must not downgrade independent host spans.
        row["effective_config"].update(ptp_locked=False, ptp_offset_ns=50_000)
        quals = bench.qualify_metrics(row)
        self.assertEqual(quals["photon_to_memory"]["status"], "experimental")
        self.assertEqual(quals["critical_host_path"]["status"], "comparison-grade")
        self.assertEqual(quals["sensor_readout"]["status"], "comparison-grade")

        # CoE currently puts t1 after CSI conversion, unlike sockets/RoCE. Both spans that begin
        # at t1 are transport-experimental; same-clock readout and the downstream component retain
        # their independent qualifications.
        row = qualified_row(source="hsb")
        row["effective_config"]["transport"] = "coe"
        quals = bench.qualify_metrics(row)
        self.assertEqual(quals["frame_preparation"]["status"], "experimental")
        self.assertTrue(any("boundary" in reason
                            for reason in quals["frame_preparation"]["reasons"]))
        self.assertEqual(quals["critical_host_path"]["status"], "experimental")
        self.assertTrue(any("must not be compared" in reason
                            for reason in quals["critical_host_path"]["reasons"]))
        self.assertEqual(quals["sensor_readout"]["status"], "comparison-grade")
        self.assertEqual(quals["critical_compute"]["status"], "experimental")
        self.assertEqual(bench.qualify_result(row)[0], "experimental")

    def test_sensor_readout_is_hsb_only_and_incoherent_split_is_not_latency(self):
        self.assertEqual(
            bench.qualify_metrics(qualified_row(source="sim"))["sensor_readout"]["status"],
            "unavailable")
        self.assertEqual(
            bench.qualify_metrics(qualified_row(source="v4l2"))["sensor_readout"]["status"],
            "unavailable")

        records = [
            (0, 1_000_000_000, 1_100_000_000, 1_150_000_000, 1_250_000_000, 0, 0,
             1_050_000_000, 125_000),
            (1, 12_000_000_000, 12_100_000_000, 12_150_000_000, 12_250_000_000, 0, 0,
             12_200_000_000, 125_000),
        ]
        cap = bench.Capture("run", 1, effective_source="hsb")
        bench.Bench._fill_from_records(cap, records, 1, finish_short=False)
        result = cap.result()
        self.assertEqual(result["spans"]["readout"]["n"], 1)
        self.assertEqual(result["metric_diagnostics"]["photon_to_memory"][
            "cross_clock_metadata_after_receiver"], 1)
        row = qualified_row(source="hsb", samples=1)
        row.update(result)
        row["sample_window"] = "post-settle-role-fixed-n"
        quals = bench.qualify_metrics(row)
        self.assertEqual(quals["photon_to_memory"]["status"], "experimental")
        self.assertNotEqual(quals["sensor_readout"]["status"], "invalid")
        self.assertFalse(any("cross_clock_metadata_after_receiver" in reason
                             for reason in quals["photon_to_memory"]["reasons"]))
        self.assertEqual(bench.qualify_result(row)[0], "experimental")

        # t0/tm are FPGA-clock values while t1 is a host-clock value. Either cross-domain sign
        # is useful evidence, but neither is a structural ordering assertion for HSB.
        diagnostics = bench.timestamp_diagnostics(
            14_000_000_000, 13_000_000_000, 14_100_000_000, "hsb")
        self.assertIn("cross_clock_source_after_receiver", diagnostics)
        self.assertIn("cross_clock_metadata_after_receiver", diagnostics)
        self.assertNotIn("negative_source_to_memory", diagnostics)
        self.assertNotIn("negative_post_receiver_segment", diagnostics)

        negative_readout = [records[0], (
            2, 13_000_000_000, 13_100_000_000, 13_150_000_000, 13_250_000_000, 0, 0,
            12_900_000_000, 125_000,
        )]
        cap = bench.Capture("run-negative", 1, effective_source="hsb")
        bench.Bench._fill_from_records(cap, negative_readout, 1, finish_short=False)
        result = cap.result()
        self.assertEqual(result["metric_diagnostics"]["sensor_readout"][
            "negative_sensor_readout"], 1)
        self.assertEqual(result["metric_diagnostics"]["photon_to_memory"][
            "negative_sensor_readout"], 1)
        row = qualified_row(source="hsb", samples=1)
        row.update(result)
        quals = bench.qualify_metrics(row)
        self.assertEqual(quals["sensor_readout"]["status"], "invalid")
        self.assertEqual(quals["photon_to_memory"]["status"], "invalid")


class RegistryLockAndExperimentalProfileTest(unittest.TestCase):
    def setUp(self):
        self.old_registry = profile.REGISTRY_PATH
        profile.REGISTRY_PATH = pathlib.Path(tempfile.mkdtemp()) / "registry.json"

    def tearDown(self):
        profile.REGISTRY_PATH = self.old_registry

    def test_lock_is_bounded_and_never_stolen(self):
        lock_path = profile.REGISTRY_PATH.with_name(profile.REGISTRY_PATH.name + ".lock")
        with profile.registry_file_lock(timeout=0.1, retry=0.01):
            metadata = json.loads(lock_path.read_text(encoding="utf-8"))
            self.assertEqual(metadata["pid"], __import__("os").getpid())
            self.assertIsInstance(metadata["acquired_at"], float)
            with self.assertRaisesRegex(ValidationError, "timed out waiting"):
                with profile.registry_file_lock(timeout=0.03, retry=0.01):
                    pass
            with self.assertRaisesRegex(ValidationError, "timed out waiting"):
                with RegistryFileLock(profile.REGISTRY_PATH, timeout=0.03,
                                      poll_interval=0.01):
                    pass
            self.assertTrue(lock_path.exists(), "a waiter must not steal the owner's lock")
        self.assertTrue(lock_path.exists(), "advisory lock artifacts persist safely after unlock")

        with RegistryFileLock(profile.REGISTRY_PATH, timeout=0.1, poll_interval=0.01):
            metadata = json.loads(lock_path.read_text(encoding="utf-8"))
            self.assertIsInstance(metadata["acquired_at"], float)
            with self.assertRaisesRegex(ValidationError, "timed out waiting"):
                with profile.registry_file_lock(timeout=0.03, retry=0.01):
                    pass
            self.assertTrue(lock_path.exists(), "dashboard waiter must not steal labctl's lock")
        self.assertTrue(lock_path.exists())

    def test_unknown_profile_uses_onboarded_engine_target(self):
        entry = profile.HostEntry(1, "Experimental", "fixture", "", "sim",
                                  readiness={"engine_target": "future-gpu"})
        resolved = profile._resolve(entry)
        self.assertFalse(resolved.known_family)
        self.assertEqual(resolved.engines["DA3-BASE"],
                         "/work/models/da3_DA3-BASE_future-gpu.engine")

    def test_unknown_engine_target_uses_same_eighty_character_bound_as_labctl(self):
        accepted = "g" * 80
        entry = profile.HostEntry(1, "Experimental", "fixture", "", "sim",
                                  readiness={"engine_target": accepted})
        self.assertIn("DA3-BASE", profile._resolve(entry).engines)
        entry.readiness["engine_target"] = accepted + "x"
        self.assertEqual(profile._resolve(entry).engines, {})

    def test_malformed_registry_row_fails_closed_without_partial_rewrite(self):
        payload = '[{"host_id": 1}, "damaged-row"]\n'
        profile.REGISTRY_PATH.write_text(payload, encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, r"row 0.*restore the \.bak"):
            profile.load_registry()
        self.assertEqual(profile.REGISTRY_PATH.read_text(encoding="utf-8"), payload)

    def test_registry_shell_values_fail_before_any_remote_command(self):
        entry = profile.HostEntry(1, "Unsafe", "fixture", "dgx-spark", "sim")
        value = entry.__dict__.copy()
        value["results_dir"] = "~/results; touch /tmp/injected"
        profile.REGISTRY_PATH.write_text(json.dumps([value]), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "results_dir.*shell-safe"):
            profile.load_registry()

    def test_persisted_registry_names_reject_controls_and_invalid_unicode(self):
        for name, message in (("line\nbreak", "control characters"),
                              ("\ud800", "valid UTF-8")):
            entry = profile.HostEntry(1, name, "fixture", "dgx-spark", "sim")
            profile.REGISTRY_PATH.write_text(json.dumps([entry.__dict__]), encoding="utf-8")
            with self.subTest(name=repr(name)), self.assertRaisesRegex(RuntimeError, message):
                profile.load_registry()


class InputAndCatalogTest(unittest.TestCase):
    def test_empty_bundle_download_has_a_human_error(self):
        class Fake:
            def _json(self, payload, code=200):
                return code, payload

        empty = mock.Mock()
        empty.export_rows.return_value = []
        old_bench = server.BENCH
        server.BENCH = empty
        try:
            code, payload = server.Handler._serve_export(Fake(), {"fmt": "bundle"})
        finally:
            server.BENCH = old_bench
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"], "There are no benchmark results to download yet.")
        empty.result_bundle.assert_not_called()

    def test_full_log_download_requires_stopped_app_and_returns_exact_bytes(self):
        class Fake:
            def __init__(self):
                self.code = None
                self.headers = {}
                self.wfile = io.BytesIO()

            def _json(self, payload, code=200):
                return code, payload

            def send_response(self, code):
                self.code = code

            def send_header(self, key, value):
                self.headers[key] = value

            def end_headers(self):
                pass

        @contextlib.contextmanager
        def leased(_host_ids):
            yield {1: mock.Mock()}

        old_hosts = server.HOSTS
        server.HOSTS = {1: ("fixture", "~/results")}
        with collector._lock:
            collector.state[1]["last_launch_log_token"] = "c" * 32
            collector.state[1]["dashboard_launch_active"] = True
            collector.state[1]["last_launch_command"] = (
                "SOURCE=v4l2 bash run_app.sh start --show-camera")
            collector.state[1]["last_launch_error"] = None
            collector.state[1]["last_launch_diagnostic_error"] = None
        try:
            with mock.patch.object(server, "_benchmark_active", return_value=False), \
                    mock.patch.object(server, "_device_operation_lease", side_effect=leased), \
                    mock.patch.object(collector, "host_view", return_value={"status": "not-live"}), \
                    mock.patch.object(collector, "collect_runtime_log",
                                      side_effect=AssertionError):
                code, payload = server.Handler._download_log(Fake(), 1)
                self.assertEqual(code, 409)
                self.assertIn("Stop the live run", payload["error"])

            response = Fake()
            exact = b"line one\nline two\x00\n"
            with collector._lock:
                collector.state[1]["dashboard_launch_active"] = False
            with mock.patch.object(server, "_benchmark_active", return_value=False), \
                    mock.patch.object(server, "_device_operation_lease", side_effect=leased), \
                    mock.patch.object(collector, "host_view", return_value={"status": "not-live"}), \
                    mock.patch.object(collector, "collect_runtime_log",
                                      return_value={"ok": True, "data": exact}):
                server.Handler._download_log(response, 1)
            self.assertEqual(response.code, 200)
            self.assertEqual(response.wfile.getvalue(), exact)
            self.assertIn("attachment", response.headers["Content-Disposition"])

            failed = Fake()
            with collector._lock:
                collector.state[1]["last_launch_error"] = None
                collector.state[1]["last_launch_diagnostic_error"] = (
                    "run_app.sh: viewer Xauthority preflight failed")
            with mock.patch.object(server, "_benchmark_active", return_value=False), \
                    mock.patch.object(server, "_device_operation_lease", side_effect=leased), \
                    mock.patch.object(collector, "host_view", return_value={"status": "not-live"}), \
                    mock.patch.object(collector, "collect_runtime_log", return_value={
                        "ok": False, "error": "runtime log is missing"}):
                server.Handler._download_log(failed, 1)
            diagnostic = failed.wfile.getvalue().decode("utf-8")
            self.assertEqual(failed.code, 200)
            self.assertIn("no application runtime log was created", diagnostic)
            self.assertIn("viewer Xauthority preflight failed", diagnostic)
            self.assertIn("SOURCE=v4l2 bash run_app.sh start --show-camera", diagnostic)
            self.assertIn("-launch-", failed.headers["Content-Disposition"])
        finally:
            server.HOSTS = old_hosts
            with collector._lock:
                collector.state[1]["last_launch_log_token"] = None
                collector.state[1]["dashboard_launch_active"] = False
                collector.state[1]["last_launch_command"] = None
                collector.state[1]["last_launch_error"] = None
                collector.state[1]["last_launch_diagnostic_error"] = None

    def test_post_queue_runtime_log_reader_is_exact_bounded_and_identity_guarded(self):
        target = mock.Mock(
            alias="fixture", results_dir="~/custom-results",
            target_fingerprint_sha256="a" * 64,
        )
        response = subprocess.CompletedProcess(["ssh"], 0, b"all log bytes\n", b"")
        with mock.patch.object(profile, "profiles", return_value={1: target}), \
                mock.patch.object(collector, "_bounded_command", return_value=response) as run:
            outcome = collector.collect_runtime_log(1, "b" * 32)
        self.assertEqual(outcome, {"ok": True, "data": b"all log bytes\n"})
        argv = run.call_args.args[0]
        self.assertIn("~/custom-results/logs/run-" + "b" * 32 + ".log", argv[-1])
        self.assertIn('target fingerprint mismatch', argv[-1])
        self.assertIn('"' + "a" * 64 + '"', argv[-1])
        self.assertEqual(run.call_args.kwargs["stdout_limit"], bench.MAX_RUNTIME_LOG_BYTES)
        with mock.patch.object(collector, "_bounded_command", side_effect=AssertionError):
            bad = collector.collect_runtime_log(1, "../not-a-token")
        self.assertFalse(bad["ok"])

    def test_manual_log_response_includes_exact_last_application_command(self):
        class Fake:
            def _json(self, payload, code=200):
                return code, payload

        @contextlib.contextmanager
        def leased(_host_ids):
            target = mock.Mock(alias="fixture", target_fingerprint_sha256="a" * 64)
            yield {1: target}

        old_hosts = server.HOSTS
        server.HOSTS = {1: ("fixture", "~/determinism-lab/results")}
        command = "SOURCE=sim CRITICAL_SMS=32 LOAD_SMS=16 bash /lab/run_app.sh start"
        with collector._lock:
            collector.state[1]["last_launch_command"] = command
            collector.state[1]["last_launch_error"] = None
            collector.state[1]["last_launch_diagnostic_error"] = None
        try:
            with mock.patch.object(server, "_benchmark_active", return_value=False), \
                    mock.patch.object(server, "_device_operation_lease", side_effect=leased), \
                    mock.patch.object(control, "ssh_logs", return_value="device output"):
                code, payload = server.Handler._logs(Fake(), 1, {"lines": 200})
        finally:
            server.HOSTS = old_hosts
            with collector._lock:
                collector.state[1]["last_launch_command"] = None
        self.assertEqual(code, 200)
        self.assertEqual(payload["command"], command)
        self.assertEqual(payload["text"], "device output")

        server.HOSTS = {1: ("fixture", "~/determinism-lab/results")}
        with collector._lock:
            collector.state[1]["last_launch_command"] = command
            collector.state[1]["last_launch_error"] = None
            collector.state[1]["last_launch_diagnostic_error"] = "viewer preflight failed"
        try:
            with mock.patch.object(server, "_benchmark_active", return_value=False), \
                    mock.patch.object(server, "_device_operation_lease", side_effect=leased), \
                    mock.patch.object(control, "ssh_logs", return_value="(empty)"):
                code, payload = server.Handler._logs(Fake(), 1, {"lines": 200})
        finally:
            server.HOSTS = old_hosts
            with collector._lock:
                collector.state[1]["last_launch_command"] = None
                collector.state[1]["last_launch_error"] = None
                collector.state[1]["last_launch_diagnostic_error"] = None
        self.assertEqual(code, 200)
        self.assertIn("no application runtime log was created", payload["text"])
        self.assertIn("viewer preflight failed", payload["text"])

    def test_benchmark_status_get_is_loopback_bounded_and_never_remote(self):
        calls = []

        class FakeBench:
            def status_snapshot(self, host_id):
                calls.append(host_id)
                return {
                    "host_id": host_id, "active": False, "phase": "idle", "run": None,
                    "queue": {"experiments": 1, "planned_points": 3},
                    "results": {
                        "total": 0, "comparison-grade": 0, "experimental": 0,
                        "invalid": 0, "unknown": 0, "aborted": 0,
                        "legacy_unverified": 0,
                    },
                }

        class Fake:
            path = "/api/benchmark/status?host_id=1"
            headers = {"Host": f"127.0.0.1:{server.HTTP_PORT}"}
            _serve_benchmark_status = server.Handler._serve_benchmark_status

            def _json(self, payload, code=200):
                return code, payload

            def send_error(self, code):
                return code, {}

        old_bench, old_hosts, old_test = server.BENCH, server.HOSTS, server.TEST_MODE
        server.BENCH, server.HOSTS, server.TEST_MODE = FakeBench(), {1: ("fixture", "")}, False
        try:
            with mock.patch.object(control, "ssh_logs", side_effect=AssertionError), \
                    mock.patch.object(server.subprocess, "run", side_effect=AssertionError):
                code, payload = server.Handler.do_GET(Fake())
        finally:
            server.BENCH, server.HOSTS, server.TEST_MODE = old_bench, old_hosts, old_test
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], "determinism-lab/benchmark-status/v1")
        self.assertEqual(calls, [1])

    def test_benchmark_status_query_is_strict_and_unknown_hosts_fail_closed(self):
        class Fake:
            def _json(self, payload, code=200):
                return code, payload

        old_bench, old_hosts = server.BENCH, server.HOSTS
        server.BENCH, server.HOSTS = mock.Mock(), {1: ("fixture", "")}
        try:
            for query, message in (
                ("host_id=1&host_id=2", "at most once"),
                ("host_id=", "integer from 1"),
                ("host_id=0", "integer from 1"),
                ("host_id=256", "integer from 1"),
                ("host_id=2", "unknown host 2"),
                ("extra=1", "unknown benchmark status query"),
                ("malformed", "invalid benchmark status query"),
            ):
                with self.subTest(query=query):
                    code, payload = server.Handler._serve_benchmark_status(Fake(), query)
                    self.assertEqual(code, 400)
                    self.assertIn(message, payload["error"])
            server.BENCH.status_snapshot.assert_not_called()
        finally:
            server.BENCH, server.HOSTS = old_bench, old_hosts

    def test_bundle_export_excludes_concurrent_result_clear(self):
        acquired = []

        class Fake:
            path = "/benchmark/export"

            def _serve_export(self, _body):
                def contender():
                    held = server._HOST_MUTATION_LEASE.acquire(timeout=0.05)
                    acquired.append(held)
                    if held:
                        server._HOST_MUTATION_LEASE.release()

                thread = threading.Thread(target=contender)
                thread.start()
                thread.join(timeout=1)
                return "exported"

        self.assertEqual(server.Handler._dispatch_post(Fake(), {}), "exported")
        self.assertEqual(acquired, [False])

    def test_benchmark_store_rebind_accepts_idle_none_run(self):
        previous = collector.BENCH
        replacement = mock.Mock(run=None)
        collector.BENCH = mock.Mock(run=None)
        try:
            with mock.patch.object(collector, "_new_bench", return_value=replacement):
                self.assertIs(collector.configure_benchmark_store(), replacement)
                self.assertIs(collector.BENCH, replacement)
        finally:
            collector.BENCH = previous

    def test_dashboard_uses_one_configured_openssh_argv_for_every_target_path(self):
        old_base = list(control._SSH_BASE)
        try:
            control.configure_ssh(
                config_file=pathlib.Path("config with spaces"),
                identity_file=pathlib.Path("identity with spaces"),
                port=2222,
                proxy_jump="jump-host",
            )
            argv = control.ssh_argv(
                "user@[2001:db8::1]", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"
            )
            self.assertEqual(argv[0], "ssh")
            self.assertEqual(argv[-1], "user@[2001:db8::1]")
            for pair in (("-F", "config with spaces"), ("-i", "identity with spaces"),
                         ("-p", "2222"), ("-J", "jump-host")):
                index = argv.index(pair[0])
                self.assertEqual(argv[index:index + 2], list(pair))
            for module_path in (SERVER_DIR / "collector.py", SERVER_DIR / "server.py"):
                self.assertNotRegex(
                    module_path.read_text(encoding="utf-8"), r'\[\s*["\']ssh["\']',
                    f"{module_path.name} bypasses the shared OpenSSH argv builder",
                )
        finally:
            control._SSH_BASE = old_base
            control._addr_cache.clear()

    def test_ssh_targets_reject_option_and_shell_shapes(self):
        for bad in ("-Fbad", "host name", "host;touch/tmp/x", ""):
            with self.assertRaises(ValueError):
                control.validate_ssh_target(bad)
        self.assertEqual(control.validate_ssh_target("user@bench-a"), "user@bench-a")
        self.assertEqual(
            control.validate_ssh_target("user@[2001:db8::1]"), "user@[2001:db8::1]"
        )

    def test_dashboard_registry_accepts_the_same_bracketed_ipv6_target_as_labctl(self):
        old_registry = profile.REGISTRY_PATH
        try:
            with tempfile.TemporaryDirectory() as raw:
                profile.REGISTRY_PATH = pathlib.Path(raw) / "registry.json"
                entry = profile.HostEntry(
                    1, "IPv6 target", "user@[2001:db8::1]", "", "sim",
                    device_uuid=str(uuid.uuid4()),
                )
                profile.REGISTRY_PATH.write_text(
                    json.dumps([entry.__dict__]), encoding="utf-8"
                )
                loaded = profile.load_registry()
                self.assertEqual(loaded[0].alias, "user@[2001:db8::1]")
        finally:
            profile.REGISTRY_PATH = old_registry

    def test_application_adapter_is_typed_and_unknown_ids_fail(self):
        adapter = control.resolve_application({"application_id": "critical-path-distributed"})
        self.assertEqual((adapter.runner_adapter, adapter.distributed),
                         ("systemd-container-roles", True))
        with self.assertRaises(ValueError):
            control.resolve_application({"application_id": "made-up"})
        with self.assertRaises(ValueError):
            control.resolve_application({"application_id": "critical-path", "distributed": True})

    def test_observe_only_adapter_cannot_stop_reference_units(self):
        host_id = 253
        old_registry = profile.REGISTRY_PATH
        try:
            profile.REGISTRY_PATH = pathlib.Path(tempfile.mkdtemp()) / "registry.json"
            profile.save_registry([profile.HostEntry(
                host_id, "Observer", "observer", "dgx-spark", "sim",
                setup_complete=True, target_fingerprint_sha256="9" * 64,
            )])
            adapter = control.ApplicationAdapter(
                "custom-observer", "host-span-artifact", False, launchable=False)
            with mock.patch.object(control, "resolve_application", return_value=adapter), \
                    mock.patch.object(control.subprocess, "Popen") as popen:
                result = control.launch(
                    host_id, "stop", {"application_id": "custom-observer"},
                    {host_id: ("observer", "~/determinism-lab/results")},
                    {host_id: {"starting_requested_at": 0}}, threading.Lock())
            self.assertFalse(result["ok"])
            self.assertIn("observe-only", result["error"])
            popen.assert_not_called()
        finally:
            profile.REGISTRY_PATH = old_registry

    def test_launch_preflight_reports_missing_image_as_repair_not_runtime_log(self):
        host_id = 252
        old_registry = profile.REGISTRY_PATH
        try:
            profile.REGISTRY_PATH = pathlib.Path(tempfile.mkdtemp()) / "registry.json"
            readiness = {
                "status": "ready",
                "deployment_identity": {"content_manifest_sha256": "a" * 64},
                "image_identity": {"image_id": "sha256:" + "b" * 64},
                "application_identities": {
                    "single_process": "c" * 64, "distributed": "d" * 64},
                "engine_identities": {
                    model: {
                        "path": f"/work/models/da3_{model}_gb10.engine",
                        "engine_sha256": "e" * 64,
                    }
                    for model in profile.AI_MODELS
                },
            }
            profile.save_registry([profile.HostEntry(
                host_id, "Missing Image", "missing-image", "dgx-spark", "sim",
                setup_complete=True, readiness=readiness,
                target_fingerprint_sha256="9" * 64,
            )])
            state = {host_id: {}}
            with mock.patch.object(control, "inspect_runtime_integrity", return_value={
                    "ok": False,
                    "components": {"image": "missing"},
                    "issues": [{"component": "image", "status": "missing"}],
                    }), mock.patch.object(control.subprocess, "Popen") as popen:
                result = control.launch(
                    host_id, "start", {},
                    {host_id: ("missing-image", "~/determinism-lab/results")},
                    state, threading.Lock())
            self.assertFalse(result["ok"])
            self.assertTrue(result["repair_required"])
            self.assertIn("application was not launched", result["error"])
            self.assertNotIn("log", result["error"].lower())
            self.assertIn("Repair and requalify", result["repair_prompt"])
            popen.assert_not_called()
        finally:
            profile.REGISTRY_PATH = old_registry

    def test_catalog_load_validates_references(self):
        loaded = server.load_catalog()
        self.assertIn("catalog", loaded)
        self.assertEqual(loaded["catalog"]["schema_version"], 1)
        self.assertEqual(loaded["artifacts"]["dependency_lock"]["schema_version"], 1)
        self.assertNotIn("catalog", loaded["catalog"], "canonical catalog must not be nested twice")

    def test_host_settings_require_integral_json_numbers(self):
        self.assertEqual(server._validated_host_updates({"video_width": 1920}),
                         {"video_width": 1920})
        for value in (True, False, 30.0, "30", None):
            with self.assertRaisesRegex(ValueError, "integer JSON number"):
                server._validated_host_updates({"video_width": value})

    def test_fractional_source_fps_is_a_finite_number_end_to_end(self):
        self.assertEqual(server._validated_host_updates({"video_fps": 29.97}),
                         {"video_fps": 29.97})
        self.assertEqual(server._validated_host_updates({"sim_fps": 59.94}),
                         {"sim_fps": 59.94})
        for value in (True, "29.97", float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "finite JSON number"):
                server._validated_host_updates({"video_fps": value})
        self.assertEqual(control.validate_run_request(
            {"source": "v4l2", "video_fps": 29.97}, None), "")

    def test_host_settings_require_string_json_values_without_coercion(self):
        valid = {"name": "Bench A", "family": "unknown", "alias": "bench-a",
                 "source": "v4l2", "hsb_ip": "", "video_device": "/dev/video2",
                 "video_format": "MJPG"}
        self.assertEqual(server._validated_host_updates(valid), {
            "name": "Bench A", "family": "", "alias": "bench-a",
            "source": "v4l2", "hsb_ip": None, "video_device": "/dev/video2",
            "video_format": "MJPG",
        })
        for key in valid:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, f"{key} must be a string"):
                server._validated_host_updates({key: 123})

    def test_hosts_cli_filter_reports_operator_errors(self):
        self.assertEqual(server._parse_hosts_arg("1, 2,255"), [1, 2, 255])
        for value in ("one", "1,,2", "0", "256", "1,1"):
            with self.assertRaises(argparse.ArgumentTypeError, msg=value):
                server._parse_hosts_arg(value)

    def test_http_port_reports_operator_errors(self):
        self.assertEqual(server._parse_port_arg("8000"), 8000)
        for value in ("nope", "0", "65536", -1):
            with self.assertRaises(argparse.ArgumentTypeError, msg=value):
                server._parse_port_arg(value)

    def test_post_requires_origin_and_session_token(self):
        class Fake:
            path = "/control"
            headers = {"Origin": "https://evil.invalid", "Content-Length": "2",
                       "Host": f"localhost:{server.HTTP_PORT}"}
            rfile = io.BytesIO(b"{}")

            def _json(self, payload, code=200):
                return code, payload

            _dispatch_post = server.Handler._dispatch_post

        old = server.TEST_MODE
        server.TEST_MODE = False
        try:
            code, payload = server.Handler.do_POST(Fake())
        finally:
            server.TEST_MODE = old
        self.assertEqual(code, 403)
        self.assertFalse(payload["ok"])

    def test_every_route_rejects_non_loopback_or_malformed_host_authority(self):
        class Fake:
            def __init__(self, host):
                self.headers = {"Host": host}
                self.path = "/"

            def _json(self, payload, code=200):
                return code, payload

        old = server.TEST_MODE
        server.TEST_MODE = False
        try:
            for authority in (
                "attacker.example:8000", "attacker.example@127.0.0.1:8000",
                "127.0.0.1", "localhost:1", "[::1]@attacker:8000", "",
            ):
                with self.subTest(authority=authority):
                    code, payload = server.Handler.do_GET(Fake(authority))
                    self.assertEqual(code, 403)
                    self.assertIn("Host", payload["error"])
            self.assertTrue(server._valid_http_host(f"localhost:{server.HTTP_PORT}"))
            self.assertTrue(server._valid_http_host(f"127.0.0.1:{server.HTTP_PORT}"))
            self.assertFalse(server._valid_http_host(f"[::1]:{server.HTTP_PORT}"))
        finally:
            server.TEST_MODE = old

    def test_control_requires_explicit_host_id_even_in_test_mode(self):
        raw = json.dumps({"action": "stop"}).encode()

        class Fake:
            path = "/control"
            headers = {"Content-Length": str(len(raw))}
            rfile = io.BytesIO(raw)

            def _json(self, payload, code=200):
                return code, payload

            _dispatch_post = server.Handler._dispatch_post

            _dispatch_post = server.Handler._dispatch_post
            _control = server.Handler._control

            _dispatch_post = server.Handler._dispatch_post
            _control = server.Handler._control

        old = server.TEST_MODE
        server.TEST_MODE = True
        try:
            code, payload = server.Handler.do_POST(Fake())
        finally:
            server.TEST_MODE = old
        self.assertEqual(code, 400)
        self.assertIn("host_id is required", payload["error"])

    def test_active_benchmark_holds_server_side_host_mutation_lease(self):
        def request(path, body):
            raw = json.dumps(body).encode()

            class Fake:
                headers = {"Content-Length": str(len(raw))}
                rfile = io.BytesIO(raw)

                def _json(self, payload, code=200):
                    return code, payload

                _dispatch_post = server.Handler._dispatch_post

            fake = Fake()
            fake.path = path
            return server.Handler.do_POST(fake)

        old_test_mode = server.TEST_MODE
        server.TEST_MODE = True
        active = mock.Mock(run={"active": True})
        try:
            with mock.patch.object(server, "BENCH", active):
                for path, body in (
                    ("/control", {"host_id": 1, "action": "start"}),
                    ("/control", {"host_id": 1, "action": "restart"}),
                    ("/control", {"host_id": 1, "action": "stop"}),
                    ("/control", {"host_id": 1, "action": "graphics", "enabled": False}),
                    ("/hosts", {"op": "probe", "alias": "bench"}),
                ):
                    with self.subTest(path=path, body=body):
                        code, payload = request(path, body)
                        self.assertEqual(code, 409)
                        self.assertIn("benchmark", payload["error"])
        finally:
            server.TEST_MODE = old_test_mode

    def test_existing_host_updates_pause_local_probe_workers_before_device_lease(self):
        events = []

        @contextlib.contextmanager
        def maintenance(host_id):
            events.append(("quiet", host_id))
            yield

        class Fake:
            path = "/hosts"

            def _json(self, payload, code=200):
                return code, payload

            def _hosts(self, body, lease_owner=None):
                events.append(("hosts", body["host_id"], lease_owner))
                return self._json({"ok": True})

        profile = mock.Mock(device_uuid="device-1")
        with mock.patch.object(server, "BENCH", mock.Mock(run=None)), \
                mock.patch.object(server.platform_profile, "profiles", return_value={1: profile}), \
                mock.patch.object(server, "_host_maintenance", side_effect=maintenance), \
                mock.patch.object(server.collector, "_dashboard_lease_owner",
                                  return_value="dashboard-owner"):
            code, payload = server.Handler._dispatch_post(
                Fake(), {"op": "update", "host_id": 1, "source": "sim"})

        self.assertEqual((code, payload), (200, {"ok": True}))
        self.assertEqual(events, [
            ("quiet", 1), ("hosts", 1, "dashboard-owner"),
        ])

    def test_active_benchmark_rejects_destructive_queue_and_result_mutations(self):
        class Fake:
            def _json(self, payload, code=200):
                return code, payload

        old_bench = server.BENCH
        server.BENCH = mock.Mock(run={"active": True})
        try:
            for action in (
                "register", "update_exp", "unregister", "clear_queue", "clear_results",
                "clear_queue_all", "clear_results_all",
            ):
                with self.subTest(action=action):
                    code, payload = server.Handler._benchmark(
                        Fake(), None if action in {"clear_queue_all", "clear_results_all"} else 1,
                        {"action": action},
                    )
                    self.assertEqual(code, 409)
                    self.assertIn("immutable", payload["error"])
        finally:
            server.BENCH = old_bench

    def test_benchmark_start_and_manual_mutation_acceptance_are_atomic(self):
        manual_entered = threading.Event()
        release_manual = threading.Event()
        benchmark_started = threading.Event()

        class AtomicBench:
            run = None

            def start(self, _host_ids, _exp_ids=None):
                self.run = {"active": True}
                benchmark_started.set()
                return True, ""

        class Fake:
            def __init__(self, path):
                self.path = path

            def _json(self, payload, code=200):
                return code, payload

            _dispatch_post = server.Handler._dispatch_post
            _control = server.Handler._control

            def _control(self, _host_id, _action, _body):
                manual_entered.set()
                self.assert_released = release_manual.wait(2)
                return self._json({"ok": True})

            def _benchmark(self, host_id, body):
                return server.Handler._benchmark(self, host_id, body)

        manual = Fake("/control")
        starter = Fake("/benchmark")
        old_bench, old_hosts = server.BENCH, server.HOSTS
        server.BENCH, server.HOSTS = AtomicBench(), {1: ("device", "~/results")}
        try:
            with mock.patch.object(
                    server, "_device_operation_lease",
                    side_effect=lambda _ids: contextlib.nullcontext()):
                manual_thread = threading.Thread(
                    target=server.Handler._dispatch_post,
                    args=(manual, {"host_id": 1, "action": "stop"}))
                start_thread = threading.Thread(
                    target=server.Handler._dispatch_post,
                    args=(starter, {"action": "run_all"}))
                manual_thread.start()
                self.assertTrue(manual_entered.wait(1))
                start_thread.start()
                self.assertFalse(benchmark_started.wait(0.1),
                                 "benchmark start crossed an accepted manual mutation")
                release_manual.set()
                manual_thread.join(2)
                start_thread.join(2)
            self.assertFalse(manual_thread.is_alive())
            self.assertFalse(start_thread.is_alive())
            self.assertTrue(getattr(manual, "assert_released", False))
            self.assertTrue(benchmark_started.is_set())
        finally:
            release_manual.set()
            server.BENCH, server.HOSTS = old_bench, old_hosts

    def test_stop_ignores_irrelevant_staged_configuration(self):
        raw = json.dumps({
            "host_id": 1, "action": "stop", "source": "sim", "transport": "sockets",
            "sim_fsp": 17,
        }).encode()

        class Fake:
            path = "/control"
            headers = {"Content-Length": str(len(raw))}
            rfile = io.BytesIO(raw)

            def _json(self, payload, code=200):
                return code, payload

            _dispatch_post = server.Handler._dispatch_post
            _control = server.Handler._control

        old_test_mode = server.TEST_MODE
        server.TEST_MODE = True
        try:
            with mock.patch.object(server, "HOSTS", {1: ("bench", "~/results")}), \
                    mock.patch.object(server, "_device_operation_lease",
                                      side_effect=lambda _ids: contextlib.nullcontext()), \
                    mock.patch.object(server, "launch", return_value={"ok": True}) as launch:
                code, payload = server.Handler.do_POST(Fake())
        finally:
            server.TEST_MODE = old_test_mode
        self.assertEqual((code, payload.get("ok")), (200, True))
        launch.assert_called_once_with(1, "stop", {})

    def test_host_id_zero_boolean_and_string_are_rejected(self):
        old = server.TEST_MODE
        server.TEST_MODE = True
        try:
            for value in (0, True, "1", 256):
                raw = json.dumps({"action": "stop", "host_id": value}).encode()

                class Fake:
                    path = "/control"
                    headers = {"Content-Length": str(len(raw))}
                    rfile = io.BytesIO(raw)

                    def _json(self, payload, code=200):
                        return code, payload

                    _dispatch_post = server.Handler._dispatch_post

                code, payload = server.Handler.do_POST(Fake())
                self.assertEqual(code, 400, value)
                self.assertIn("between 1 and 255", payload["error"])
        finally:
            server.TEST_MODE = old

    def test_sse_disconnect_is_portable_but_serialization_errors_remain_visible(self):
        class Disconnected:
            class Writer:
                def write(self, _payload):
                    raise ConnectionAbortedError("browser closed")

                def flush(self):
                    pass

            wfile = Writer()

            def send_response(self, _code):
                pass

            def send_header(self, _key, _value):
                pass

            def end_headers(self):
                pass

        old_snapshot = server.snapshot
        try:
            server.snapshot = lambda: {}
            server.Handler._serve_stream(Disconnected())
            server.snapshot = lambda: {"not_json": object()}
            with self.assertRaises(TypeError):
                server.Handler._serve_stream(Disconnected())
        finally:
            server.snapshot = old_snapshot


class HostApiLifecycleTest(unittest.TestCase):
    class Fake:
        def _json(self, payload, code=200):
            return code, payload

    def setUp(self):
        self.old_registry = profile.REGISTRY_PATH
        self.old_resolve = control.resolve_address
        self.old_probe = control.ssh_probe
        self.old_ensure = collector.ensure_watched
        profile.REGISTRY_PATH = pathlib.Path(tempfile.mkdtemp()) / "registry.json"
        self.started = []
        collector.ensure_watched = lambda host_id: self.started.append(host_id) or True
        control.ssh_probe = lambda _alias: (0, {
            "product": "NVIDIA DGX Spark",
            "gpus": "NVIDIA GB10",
            "target_fingerprint_sha256": "8" * 64,
        })

    def tearDown(self):
        profile.REGISTRY_PATH = self.old_registry
        control.resolve_address = self.old_resolve
        control.ssh_probe = self.old_probe
        collector.ensure_watched = self.old_ensure

    def call(self, body):
        return server.Handler._hosts(self.Fake(), body)

    def test_alias_update_rejects_duplicate_physical_address_and_restarts_reader(self):
        profile.save_registry([
            profile.HostEntry(1, "One", "one", "dgx-spark", "sim"),
            profile.HostEntry(2, "Two", "two", "dgx-spark", "sim"),
        ])
        addresses = {"one": "192.0.2.1", "two": "192.0.2.2",
                     "two-other-name": "192.0.2.2", "one-new": "192.0.2.9"}
        control.resolve_address = lambda alias: addresses.get(alias, alias)
        code, payload = self.call({"op": "update", "host_id": 1,
                                   "alias": "two-other-name"})
        self.assertEqual(code, 400)
        self.assertFalse(payload["ok"])
        self.assertEqual(profile.PROFILES[1].alias, "one")
        self.assertEqual(self.started, [])

        code, payload = self.call({"op": "update", "host_id": 1, "alias": "one-new"})
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(profile.PROFILES[1].alias, "one-new")
        self.assertEqual(self.started, [1])

    def test_full_wire_id_space_and_empty_names_are_explicit_errors(self):
        control.resolve_address = lambda alias: alias
        profile.save_registry([
            profile.HostEntry(host_id, f"Host {host_id}", f"fixture-{host_id}",
                              "dgx-spark", "sim")
            for host_id in range(1, 256)
        ])
        code, payload = self.call({"op": "add", "alias": "fresh", "name": "Fresh",
                                   "family": "dgx-spark", "source": "sim"})
        self.assertEqual(code, 409)
        self.assertIn("no free host IDs", payload["error"])
        self.assertEqual(len(profile.load_registry()), 255)

        code, payload = self.call({"op": "update", "host_id": 1, "name": "   "})
        self.assertEqual(code, 400)
        self.assertIn("name must be", payload["error"])

    def test_add_requires_reachable_bound_target_and_returns_onboarding_guidance(self):
        control.resolve_address = lambda alias: alias
        control.ssh_probe = lambda _alias: (1, {"error": "permission denied"})
        code, payload = self.call({"op": "add", "alias": "new-box", "name": "New Box",
                                   "family": "dgx-spark", "source": "sim"})
        self.assertEqual(code, 502)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["onboarding_state"], "unreachable")
        self.assertEqual(profile.load_registry(), [])

        control.ssh_probe = lambda _alias: (0, {
            "product": "NVIDIA DGX Spark",
            "gpus": "NVIDIA GB10",
            "target_fingerprint_sha256": "7" * 64,
        })
        code, payload = self.call({"op": "add", "alias": "new-box", "name": "New Box",
                                   "family": "auto", "source": "sim"})
        self.assertEqual((code, payload["ok"]), (200, True))
        self.assertTrue(payload["reachable"])
        self.assertEqual(payload["onboarding_state"], "onboarding_required")
        self.assertIn("Onboard my device at new-box", payload["next"]["agent_prompt"])
        self.assertIn("labctl --json onboard new-box", payload["next"]["manual_command"])
        self.assertEqual(profile.load_registry()[0].target_fingerprint_sha256, "7" * 64)

    def test_add_rejects_family_that_conflicts_with_recognised_device(self):
        control.resolve_address = lambda alias: alias
        control.ssh_probe = lambda _alias: (0, {
            "product": "NVIDIA DGX Spark",
            "gpus": "NVIDIA GB10",
            "target_fingerprint_sha256": "6" * 64,
        })
        code, payload = self.call({"op": "add", "alias": "new-box", "name": "New Box",
                                   "family": "igx-thor-t7000", "source": "sim"})
        self.assertEqual(code, 409)
        self.assertEqual(payload["onboarding_state"], "identity_mismatch")
        self.assertEqual(profile.load_registry(), [])

    def test_identity_updates_invalidate_readiness_but_run_dials_and_rename_preserve_it(self):
        ready = {
            "status": "ready", "image_identity": {"image_id": "sha256:" + "a" * 64},
            "source_probe": "completed", "selected_source": "synthetic",
            "source_evidence": {"synthetic": {"smoke_status": "ready"}},
            "application_data": "ready", "last_valid_run": {"run_id": "old"},
        }
        profile.save_registry([
            profile.HostEntry(1, "One", "one", "dgx-spark", "sim",
                              setup_complete=True, readiness=ready),
        ])
        control.resolve_address = lambda alias: alias

        code, payload = self.call({"op": "update", "host_id": 1, "name": "Renamed"})
        self.assertEqual((code, payload["ok"]), (200, True))
        entry = profile.load_registry()[0]
        self.assertTrue(entry.setup_complete)
        self.assertEqual(entry.readiness, ready)

        code, payload = self.call({"op": "update", "host_id": 1, "sim_fps": 30.0})
        self.assertEqual((code, payload["ok"]), (200, True))
        entry = profile.load_registry()[0]
        self.assertTrue(entry.setup_complete)
        self.assertEqual(entry.readiness, ready)

        entry.setup_complete = True
        entry.readiness = ready
        profile.save_registry([entry])
        code, payload = self.call({"op": "update", "host_id": 1, "alias": "one-new"})
        self.assertEqual((code, payload["ok"]), (200, True))
        entry = profile.load_registry()[0]
        self.assertFalse(entry.setup_complete)
        self.assertEqual(entry.readiness["status"], "not_started")
        self.assertNotIn("image_identity", entry.readiness)

    def test_source_selection_and_peripheral_changes_preserve_independent_readiness(self):
        dual = {
            "status": "ready",
            "smoke": {"single_process": "ready", "distributed": "ready", "load": True},
            "selected_source": "hsb",
            "source_evidence": {
                "selected": "hsb",
                "synthetic": {"smoke_status": "ready"},
                "hsb": {
                    "detection_status": "detected", "bridge_address": "192.0.2.10",
                    "camera_port": 0, "smoke_status": "ready",
                    "validation": {"status": "ready", "evidence_sha256": "a" * 64},
                },
                "v4l2": {
                    "detection_status": "detected", "smoke_status": "ready",
                    "endpoint_fingerprint_sha256": "b" * 64,
                    "configured_mode": {"device": "/dev/video0", "fourcc": "MJPG",
                                        "width": 1920, "height": 1080, "fps": 30.0},
                    "configured_mode_supported": True,
                    "validation": {"status": "ready", "evidence_sha256": "c" * 64},
                },
            },
            "qualification_scope": "physical_and_synthetic",
            "validated_sources": ["synthetic", "hsb", "v4l2"],
        }

        selected = profile.HostEntry(
            1, "One", "one", "dgx-spark", "v4l2", setup_complete=True,
            readiness=copy.deepcopy(dual), source_preference="v4l2",
        )
        server._invalidate_readiness_for_host_updates(
            selected, {"source", "source_preference"})
        self.assertTrue(selected.setup_complete)
        self.assertEqual(selected.readiness["selected_source"], "v4l2")
        self.assertEqual(selected.readiness["validated_sources"],
                         ["synthetic", "hsb", "v4l2"])
        self.assertEqual(
            selected.readiness["source_evidence"]["hsb"]["validation"]["status"],
            "ready")

        changed_v4l2 = profile.HostEntry(
            1, "One", "one", "dgx-spark", "roce", setup_complete=True,
            readiness=copy.deepcopy(dual), video_endpoint_fingerprint_sha256="b" * 64,
        )
        server._invalidate_readiness_for_host_updates(changed_v4l2, {"video_format"})
        self.assertTrue(changed_v4l2.setup_complete)
        self.assertEqual(changed_v4l2.readiness["validated_sources"],
                         ["synthetic", "hsb"])
        self.assertEqual(
            changed_v4l2.readiness["source_evidence"]["hsb"]["validation"]["status"],
            "ready")
        self.assertEqual(
            changed_v4l2.readiness["source_evidence"]["v4l2"]["detection_status"],
            "needs_probe")
        self.assertIsNone(changed_v4l2.video_endpoint_fingerprint_sha256)

        changed_hsb = profile.HostEntry(
            1, "One", "one", "dgx-spark", "roce", setup_complete=True,
            readiness=copy.deepcopy(dual),
        )
        server._invalidate_readiness_for_host_updates(changed_hsb, {"hsb_ip"})
        self.assertEqual(changed_hsb.readiness["validated_sources"],
                         ["synthetic", "v4l2"])
        self.assertEqual(
            changed_hsb.readiness["source_evidence"]["v4l2"]["validation"]["status"],
            "ready")
        self.assertEqual(
            changed_hsb.readiness["source_evidence"]["hsb"]["detection_status"],
            "needs_probe")

        mixed = profile.HostEntry(
            1, "One", "one", "dgx-spark", "v4l2", setup_complete=True,
            readiness=copy.deepcopy(dual), source_preference="v4l2",
            video_endpoint_fingerprint_sha256="b" * 64,
        )
        server._invalidate_readiness_for_host_updates(
            mixed, {"source", "source_preference", "video_format"})
        self.assertTrue(mixed.setup_complete)
        self.assertEqual(mixed.readiness["selected_source"], "v4l2")
        self.assertEqual(mixed.readiness["source_evidence"]["selected"], "v4l2")
        self.assertEqual(mixed.readiness["validated_sources"], ["synthetic", "hsb"])
        self.assertEqual(
            mixed.readiness["source_evidence"]["hsb"]["validation"]["status"],
            "ready")
        self.assertEqual(
            mixed.readiness["source_evidence"]["v4l2"]["detection_status"],
            "needs_probe")
        self.assertIsNone(mixed.video_endpoint_fingerprint_sha256)


if __name__ == "__main__":
    unittest.main(verbosity=2)
