"""Physical-source readiness promotion is explicit, raw-backed, and metric-honest."""

import copy
import hashlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
import uuid
import zipfile
from unittest import mock

SERVER_DIR = pathlib.Path(__file__).resolve().parents[1] / "server"
REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SERVER_DIR))
sys.path.insert(0, str(REPO_ROOT))

import bench  # noqa: E402
import platform_profile  # noqa: E402
from labctl.api import DashboardClient  # noqa: E402


IMAGE_ID = "sha256:" + "c" * 64
DEPLOYMENT_SHA = "d" * 64
GIT_REVISION = "a" * 40
SINGLE_BINARY = "b" * 64
DISTRIBUTED_BINARY = "f" * 64
GPU_UUID = "GPU-11111111-2222-3333-4444-555555555555"


def ready(source="hsb"):
    return {
        "status": "ready",
        "selected_source": source,
        "source_probe": "completed",
        "platform_qualification": "qualified",
        "family": "igx-thor-t7000",
        "source_evidence": {
            "selected": source,
            source: {
                "detection_status": "detected",
                "smoke_status": "not_tested",
                "validation": {"status": "not_tested"},
            },
            "synthetic": {"smoke_status": "ready"},
        },
        "qualification_scope": "synthetic_only",
        "deployment_identity": {
            "content_manifest_sha256": DEPLOYMENT_SHA,
            "git_revision": GIT_REVISION,
            "git_dirty": False,
        },
        "image_identity": {"image_id": IMAGE_ID},
        "image_mode": "dgpu",
        "application_identities": {
            "single_process": SINGLE_BINARY,
            "distributed": DISTRIBUTED_BINARY,
        },
        "engine_identities": {
            "DA3-SMALL": {"engine_sha256": "1" * 64},
            "DA3-BASE": {"engine_sha256": "2" * 64},
        },
        "clock_lock": "ready",
        "clock_lock_attestation": {
            "backend": "nvidia-smi", "profile": "rtx-pro-6000-v1",
            "nvsmi_index": 1, "gpu_uuid": GPU_UUID,
            "target_sm_mhz": 2325, "target_mem_mhz": 13365,
        },
        "source_clean": "ready",
        "smoke": {"single_process": "ready", "distributed": "ready", "load": True},
    }


def config(application_id, source="hsb"):
    common = {
        "application_id": application_id,
        "source": "roce" if source == "hsb" else "v4l2",
        "kernel": "roi",
        "load": False,
        "show_camera": False,
        "show_depth": False,
        "knobs": "",
        "mps": False,
    }
    if source == "hsb":
        common.update(transport="roce", hsb_digital_gain=4,
                      exposure=-1, analog_gain=-1)
    else:
        common.update(video_format="MJPG", video_width=1920,
                      video_height=1080, video_fps=30.0)
    return common


def add_rows(lab, experiment, topology, readiness, *, graphics_enabled=True, source="hsb"):
    binary = SINGLE_BINARY if topology == "single" else DISTRIBUTED_BINARY
    for repeat in range(1, experiment["repeats"] + 1):
        run_id = f"physical-{topology}-{repeat}"
        records = []
        for frame in range(experiment["samples"]):
            anchor = 10_000_000_000 + frame * (16_666_667 if source == "hsb" else 33_333_333)
            t0 = anchor if source == "hsb" else 0
            tm = t0 + 15_000_000 if source == "hsb" else 0
            t1 = anchor + 16_000_000 if source == "hsb" else anchor
            records.append((frame, t0, t1, t1 + 400_000, t1 + 900_000, 0, 0, tm,
                            350_000))
        cap = bench.Capture(
            run_id, experiment["samples"],
            budget_ms=16.67 if source == "hsb" else 33.33,
            require_ai=False, effective_source=source,
        )
        cap.fps = 60.0
        lab._fill_from_records(cap, {
            "critical": records, "ai": [],
            "capture_window": "post-baseline-fixed-n", "ai_prefix_records": 0,
        }, experiment["samples"], finish_short=True)
        effective = {
            "application_id": experiment["config"]["application_id"],
            "topology": topology,
            "effective_source": source,
            "transport": "roce" if source == "hsb" else "v4l2",
            "width": 1920, "height": 1080, "fps": 60.0 if source == "hsb" else 30.0,
            "kernel": "roi", "load": False,
            "show_camera": False, "show_depth": False,
            "cuda_mps_requested": False, "cuda_mps_active": False,
            "knobs_effective": 0, "critical_sms": 0, "load_sms": 0,
            "gpu_target": 2, "gpu_uuid": GPU_UUID, "result_sync": True,
            "git_dirty": False, "git_revision": GIT_REVISION,
            "image_id": IMAGE_ID, "image_digest": IMAGE_ID,
            "deployment_manifest_sha256": DEPLOYMENT_SHA,
            "binary_sha256": binary,
            "ptp_locked": source == "hsb", "ptp_offset_ns": repeat - 2,
            "runtime_attestation_status": "verified",
            "runtime_attestation_differences": [],
            "scheduling_effective": {"schema": "determinism-lab/scheduling/v1"},
            "runtime_threads": [{"pid": 1000 + repeat, "tid": 2000 + repeat,
                                  "policy": "other", "cpu_set": [0, 1]}],
            "os_scheduling_evidence": {
                "process_allowed_cpus": {str(1000 + repeat): [0, 1]},
                "preempt_rt": True,
            },
        }
        if source == "hsb":
            effective.update(digital_gain=4, exposure=-1, analog_gain=-1)
        else:
            effective["video_format"] = "MJPG"
        row = {
            "host_id": 1,
            "device_uuid": lab._identity(1)["device_uuid"],
            "host_name": "Fixture",
            "experiment_id": experiment["id"],
            "label": experiment["label"],
            "repeat": repeat,
            "repeats": experiment["repeats"],
            "run_id": run_id,
            "at": f"2026-08-06 12:00:0{repeat}",
            "config": copy.deepcopy(experiment["config"]),
            "requested_config": copy.deepcopy(experiment["config"]),
            "effective_config": effective,
            "manifest_status": "verified",
            "manifest_error": None,
            "clocks": {
                "locked": True, "evidence_status": "verified",
                "attestation": {
                    "backend": "nvidia-smi", "profile": "rtx-pro-6000-v1",
                    "gpu_index": 1, "gpu_uuid": GPU_UUID,
                    "target_sm_mhz": 2325, "target_mem_mhz": 13365,
                },
            },
            "source": "roce" if source == "hsb" else "v4l2", "gpu": "dgpu",
            "graphics_expected": graphics_enabled,
            "graphics_enabled": graphics_enabled,
            "graphics_attestation": {
                "schema": bench.GRAPHICS_ATTESTATION_SCHEMA,
                "expected": graphics_enabled,
                "before": graphics_enabled,
                "after": graphics_enabled,
                "before_observed_at": 1_722_427_200.0 + repeat,
                "capture_started_at": 1_722_427_200.1 + repeat,
                "capture_ended_at": 1_722_427_200.3 + repeat,
                "after_observed_at": 1_722_427_200.5 + repeat,
                "before_source": "host_probe",
                "after_source": "host_probe",
                "status": "verified",
            },
            "provenance": {}, "readiness": copy.deepcopy(readiness), "activation": {},
            "fps": 60.0 if source == "hsb" else 30.0,
            "raw_files": lab._persist_raw(run_id, {"critical": records}),
        }
        row.update(cap.result())
        row["metric_qualifications"] = bench.qualify_metrics(row)
        row["qualification"], row["qualification_reasons"] = bench.qualify_result(row)
        row["qualification_policy_version"] = bench.QUALIFICATION_POLICY_VERSION
        lab.results.append(row)


class PhysicalSourceValidationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.temp.name)
        self.device_uuid = str(uuid.uuid4())
        self.readiness = ready()
        self.lab = bench.Bench(
            lambda *_: None, lambda _hid: {}, self.root / "benchmarks",
            host_identity=lambda _hid: {
                "device_uuid": self.device_uuid, "name": "Fixture",
            },
        )
        self.single = self.lab.register(
            1, config("critical-path"), "hsb single", repeats=3, samples=2000,
            graphics_expected=True)
        self.distributed = self.lab.register(
            1, config("critical-path-distributed"), "hsb distributed",
            repeats=3, samples=2000, graphics_expected=True)
        add_rows(self.lab, self.single, "single", self.readiness, graphics_enabled=True)
        add_rows(self.lab, self.distributed, "distributed", self.readiness,
                 graphics_enabled=True)

    def tearDown(self):
        self.temp.cleanup()

    def validate(self):
        return self.lab.validate_physical_source(
            1, [self.single["id"], self.distributed["id"]], self.readiness)

    def test_hsb_path_promotes_without_promoting_cross_clock_metric(self):
        evidence = self.validate()
        self.assertEqual(evidence["source"], "hsb")
        self.assertEqual(set(evidence["coverage"]), {"single_process", "distributed"})
        self.assertEqual(len(evidence["rows"]), 6)
        self.assertTrue(evidence["graphics_enabled"])
        self.assertEqual(evidence["metric_scope"]["sensor_readout"], "comparison-grade")
        self.assertEqual(evidence["metric_scope"]["photon_to_memory"], "experimental")
        self.assertEqual(evidence["rows"][0]["clocks"]["evidence_status"], "verified")
        self.assertTrue(evidence["rows"][0]["ptp"]["locked"])
        self.assertEqual(evidence["rows"][0]["provenance"], {})
        self.assertEqual(evidence["rows"][0]["manifest_status"], "verified")
        self.assertEqual(evidence["rows"][0]["capture_summary"]["samples_target"], 2000)
        self.assertIn("seconds", evidence["rows"][0]["capture_summary"])
        self.assertTrue(all(row["qualification"] == "experimental"
                            for row in self.lab.results))

    def test_per_run_scheduler_process_ids_are_evidence_not_settings(self):
        evidence = self.validate()
        pids = {
            row["effective_config"]["runtime_threads"][0]["pid"]
            for row in self.lab.results
        }
        self.assertEqual(len(pids), 3)
        self.assertEqual(len(evidence["rows"]), 6)

    def test_v4l2_path_promotes_while_source_timestamp_metrics_stay_unavailable(self):
        v4l2_readiness = ready("v4l2")
        v4l2 = bench.Bench(
            lambda *_: None, lambda _hid: {}, self.root / "v4l2",
            host_identity=lambda _hid: {
                "device_uuid": self.device_uuid, "name": "Fixture",
            },
        )
        single = v4l2.register(
            1, config("critical-path", "v4l2"), "v4l2 single", repeats=3, samples=2000,
            graphics_expected=True)
        distributed = v4l2.register(
            1, config("critical-path-distributed", "v4l2"), "v4l2 distributed",
            repeats=3, samples=2000, graphics_expected=True)
        add_rows(v4l2, single, "single", v4l2_readiness, source="v4l2")
        add_rows(v4l2, distributed, "distributed", v4l2_readiness, source="v4l2")
        evidence = v4l2.validate_physical_source(
            1, [single["id"], distributed["id"]], v4l2_readiness)
        self.assertEqual(evidence["source"], "v4l2")
        self.assertEqual(evidence["metric_scope"]["critical_host_path"], "comparison-grade")
        self.assertEqual(evidence["metric_scope"]["photon_to_memory"], "unavailable")
        self.assertEqual(evidence["metric_scope"]["sensor_readout"], "unavailable")

    def test_raw_tamper_and_mixed_graphics_fail_closed(self):
        raw = self.lab.dir / self.lab.results[0]["raw_files"][0]
        original = raw.read_bytes()
        raw.write_bytes(original + b"x")
        with self.assertRaisesRegex(ValueError, "empty or torn"):
            self.validate()

        # Restore the generation and prove a stored row cannot be relabeled as another request.
        raw.write_bytes(original)
        original_request = copy.deepcopy(self.lab.results[0]["requested_config"])
        self.lab.results[0]["requested_config"]["kernel"] = "off"
        with self.assertRaisesRegex(ValueError, "does not match its registered experiment"):
            self.validate()
        self.lab.results[0]["requested_config"] = original_request

        # Desktop state is an observed comparison axis rather than a hardcoded headless
        # requirement.
        self.lab.results[-1]["graphics_enabled"] = False
        with self.assertRaisesRegex(ValueError, "graphics|GDM"):
            self.validate()

    def test_incomplete_repeat_set_and_stale_identity_are_rejected(self):
        removed = self.lab.results.pop()
        with self.assertRaisesRegex(ValueError, "only 2/3|complete repeat set"):
            self.validate()
        self.lab.results.append(removed)
        changed = copy.deepcopy(self.readiness)
        changed["deployment_identity"]["content_manifest_sha256"] = "9" * 64
        with self.assertRaisesRegex(ValueError, "deployment manifest"):
            self.lab.validate_physical_source(
                1, [self.single["id"], self.distributed["id"]], changed)

        changed_gpu = copy.deepcopy(self.readiness)
        changed_gpu["clock_lock_attestation"]["gpu_uuid"] = (
            "GPU-99999999-8888-7777-6666-555555555555"
        )
        with self.assertRaisesRegex(ValueError, "current clock-lock GPU"):
            self.lab.validate_physical_source(
                1, [self.single["id"], self.distributed["id"]], changed_gpu)

        old_policy = self.lab.results[0]["qualification_policy_version"]
        self.lab.results[0]["qualification_policy_version"] = old_policy - 1
        with self.assertRaisesRegex(ValueError, "qualification policy is not current"):
            self.validate()
        self.lab.results[0]["qualification_policy_version"] = old_policy

    def test_atomic_artifact_reference_and_startup_staleness(self):
        evidence = self.validate()
        fingerprint = "9" * 64
        evidence["target_fingerprint_sha256"] = fingerprint
        private_root = self.root / "repo"
        registry = private_root / "dashboard" / "registry.json"
        evidence_root = private_root / "results" / "readiness" / "physical"
        entry = platform_profile.HostEntry(
            host_id=1, name="Fixture", alias="fixture", family="igx-thor-t7000",
            source="roce",
            setup_complete=True, device_uuid=self.device_uuid,
            target_fingerprint_sha256=fingerprint,
            readiness=copy.deepcopy(self.readiness),
        )
        with mock.patch.object(platform_profile, "REPO_ROOT", private_root), \
                mock.patch.object(platform_profile, "REGISTRY_PATH", registry), \
                mock.patch.object(platform_profile, "PHYSICAL_EVIDENCE_ROOT", evidence_root):
            platform_profile.save_registry([entry])
            result = platform_profile.record_physical_source_validation(
                1, self.device_uuid, evidence)
            promoted = platform_profile.load_registry()[0].readiness
            self.assertEqual(promoted["qualification_scope"], "physical_and_synthetic")
            self.assertEqual(
                promoted["source_evidence"]["hsb"]["validation"]["status"], "ready")
            artifact = private_root / result["evidence_path"]
            self.assertTrue(artifact.is_file())

            artifact.write_text("{}\n", encoding="utf-8")
            stale = platform_profile.load_registry()[0].readiness
            self.assertEqual(stale["qualification_scope"], "synthetic_only")
            self.assertEqual(
                stale["source_evidence"]["hsb"]["validation"]["status"], "stale")

            # Re-apply the same verified generation, then change a source fact without touching
            # the pointer. Startup must bind detection/smoke state into the environment digest.
            platform_profile.record_physical_source_validation(
                1, self.device_uuid, evidence)

            def change_detection(entries):
                entries[0].readiness["source_evidence"]["hsb"][
                    "detection_status"] = "not_detected"

            platform_profile.mutate_registry(change_detection)
            source_stale = platform_profile.load_registry()[0].readiness
            self.assertEqual(
                source_stale["source_evidence"]["hsb"]["validation"]["status"], "stale")
            self.assertIn(
                "validated environment",
                source_stale["source_evidence"]["hsb"]["validation"]["stale_reason"])

    def test_record_rejects_stale_qualification_and_catalog_policies(self):
        evidence = self.validate()
        evidence["target_fingerprint_sha256"] = "9" * 64
        private_root = self.root / "policy-repo"
        registry = private_root / "dashboard" / "registry.json"
        evidence_root = private_root / "results" / "readiness" / "physical"
        entry = platform_profile.HostEntry(
            host_id=1, name="Fixture", alias="fixture", family="igx-thor-t7000",
            source="roce", setup_complete=True, device_uuid=self.device_uuid,
            target_fingerprint_sha256="9" * 64,
            readiness=copy.deepcopy(self.readiness),
        )
        with mock.patch.object(platform_profile, "REPO_ROOT", private_root), \
                mock.patch.object(platform_profile, "REGISTRY_PATH", registry), \
                mock.patch.object(platform_profile, "PHYSICAL_EVIDENCE_ROOT", evidence_root):
            platform_profile.save_registry([entry])
            stale_policy = copy.deepcopy(evidence)
            stale_policy["qualification_policy_version"] -= 1
            with self.assertRaisesRegex(ValueError, "qualification policy"):
                platform_profile.record_physical_source_validation(
                    1, self.device_uuid, stale_policy)

            stale_catalog = copy.deepcopy(evidence)
            stale_catalog["catalog_sha256"] = "0" * 64
            with self.assertRaisesRegex(ValueError, "catalog"):
                platform_profile.record_physical_source_validation(
                    1, self.device_uuid, stale_catalog)

    def test_bundle_carries_post_run_readiness_separately(self):
        evidence = self.validate()
        evidence["target_fingerprint_sha256"] = "9" * 64
        evidence_payload = (json.dumps(evidence, indent=2, sort_keys=True) + "\n").encode()
        evidence_sha256 = hashlib.sha256(evidence_payload).hexdigest()
        promoted = copy.deepcopy(self.readiness)
        promoted["qualification_scope"] = "physical_and_synthetic"
        promoted["source_evidence"]["hsb"]["validation"] = (
            platform_profile.validation_reference(
                evidence,
                evidence_path="results/readiness/physical/fixture.json",
                evidence_sha256=evidence_sha256,
            )
        )
        promoted["validated_sources"] = ["synthetic", "hsb"]
        lab = bench.Bench(
            lambda *_: None, lambda _hid: {}, self.lab.dir,
            current_readiness=lambda _hid: {
                "device_uuid": self.device_uuid,
                "target_fingerprint_sha256": "9" * 64,
                "readiness": promoted,
                "physical_evidence": evidence,
                "physical_evidence_bytes": evidence_payload,
            },
        )
        lab.results.extend(copy.deepcopy(self.lab.results))
        bundle = lab.result_bundle(1)
        DashboardClient._verify_bundle(bundle)
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            manifest_name = next(
                name for name in archive.namelist() if name.endswith("/manifest.json")
            )
            archive_root = manifest_name.removesuffix("/manifest.json")
            read = lambda name: archive.read(f"{archive_root}/{name}")
            manifest = json.loads(read("manifest.json"))
            self.assertEqual(len(manifest["current_readiness_snapshots"]), 1)
            self.assertEqual(len(manifest["physical_source_evidence"]), 1)
            self.assertEqual(len(manifest["readiness_evidence_bindings"]), 1)
            current = json.loads(read(manifest["current_readiness_snapshots"][0]))
            self.assertEqual(
                current["readiness"]["qualification_scope"], "physical_and_synthetic")

    def test_bundle_refuses_an_unbound_current_physical_readiness_claim(self):
        promoted = copy.deepcopy(self.readiness)
        promoted["qualification_scope"] = "physical_and_synthetic"
        promoted["source_evidence"]["hsb"]["validation"] = {
            "status": "ready", "evidence_sha256": "e" * 64,
        }
        lab = bench.Bench(
            lambda *_: None, lambda _hid: {}, self.lab.dir,
            current_readiness=lambda _hid: {
                "device_uuid": self.device_uuid,
                "target_fingerprint_sha256": "9" * 64,
                "readiness": promoted,
                "physical_evidence": None,
                "physical_evidence_bytes": None,
            },
        )
        lab.results.extend(copy.deepcopy(self.lab.results))
        with self.assertRaisesRegex(ValueError, "no verified evidence artifact"):
            lab.result_bundle(1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
