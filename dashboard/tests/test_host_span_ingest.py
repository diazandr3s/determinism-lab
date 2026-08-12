#!/usr/bin/env python3
"""Finalized custom-application artifact ingestion contracts."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "dashboard" / "server"))

from labctl import catalog as descriptor_catalog  # noqa: E402
import host_span_ingest  # noqa: E402
import collector  # noqa: E402
from labctl.host_span_artifact import run_instrumented, write_config  # noqa: E402


PLAN = ROOT / "labctl/tests/fixtures/instrumentation_plan_valid.json"
FIXTURE = ROOT / "labctl/tests/fixtures/host_span_instrumented_app.py"


def observer_catalog():
    catalog = copy.deepcopy(descriptor_catalog.canonical_catalog())
    catalog["metrics"].append({
        "id": "source-to-sink-host", "wire_id": 1001,
        "label": "Source to Sink Host Span", "kind": "span", "unit": "ns",
        "clock_domain": "host", "state_field": "source_to_sink_host",
        "ui_key": "fx", "ui_color": "#8b5cf6", "ui_group": "pipeline",
        "ui_subtitle": "approved source emit to approved sink receive",
        "chart_label": "source emit to sink receive (ms)",
        "observation_semantics": "Same-process host-monotonic start to completion.",
        "default_qualification": {
            "status": "experimental", "interpretation": "owner-reviewed-host-span",
            "reason": "Instrumentation overhead has not yet been qualified.",
        },
        "aggregations": ["p50", "p90", "p99", "mean", "std", "min", "max",
                         "abs_jitter"],
    })
    catalog["applications"].append({
        "id": "instrumentation-fixture", "label": "Instrumentation Fixture",
        "topology": "single-process", "runner_adapter": "host-span-artifact",
        "runtime_kind": "native",
        "binary": "instrumentation_fixture", "roles": ["measurement"],
        "scheduling_roles": [],
        "source_ids": ["synthetic"], "workload_ids": ["off"],
        "metric_ids": ["source-to-sink-host"],
        "required_capabilities": ["nvidia-gpu", "holoscan-sdk"],
        "smoke_scenarios": ["finite-host-span"],
    })
    descriptor_catalog.validate_catalog(catalog)
    return catalog


class HostSpanIngestTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.config = self.directory / "run-config.json"
        write_config(PLAN, self.config, workspace=ROOT)
        self.config_sha256 = hashlib.sha256(self.config.read_bytes()).hexdigest()
        self.device_uuid = str(uuid.uuid4())

    def tearDown(self):
        self.temporary.cleanup()

    def artifact(self, mode="valid"):
        manifest, artifact, _sidecar, *_unused = run_instrumented(
            config_path=self.config,
            executable=sys.executable,
            arguments=[str(FIXTURE), mode],
            results_dir=self.directory,
            host_id=7,
            device_uuid=self.device_uuid,
            effective_source="synthetic",
            expected_samples=3,
            sample_start=10,
            source_revision="a" * 40,
            source_dirty=False,
            source_state_sha256="b" * 64,
            expected_config_sha256=self.config_sha256,
            approval_request_sha256="c" * 64,
            source_binding_sha256="d" * 64,
            runtime_kind="native",
            runtime_image_id=None,
            expected_executable_sha256=hashlib.sha256(
                Path(sys.executable).resolve().read_bytes()
            ).hexdigest(),
            timeout=30,
        )
        return manifest, artifact

    def ingest(self, manifest, artifact, catalog=None):
        return host_span_ingest.ingest_host_span(
            manifest,
            artifact.read_bytes(),
            artifact_name=artifact.name,
            expected_host_id=7,
            expected_device_uuid=self.device_uuid,
            catalog=catalog or observer_catalog(),
        )

    def test_valid_artifact_binds_to_catalog_and_emits_milliseconds(self):
        manifest, artifact = self.artifact()
        result = self.ingest(manifest, artifact)
        self.assertEqual(result["application"]["runner_adapter"], "host-span-artifact")
        self.assertEqual(result["custom_spans"], {"source_to_sink_host": [0.00025] * 3})
        self.assertEqual(result["sample_ids"], [10, 11, 12])
        self.assertEqual(result["observed_sample_ids"], [10, 11, 12])
        self.assertEqual(result["qualification"]["status"], "experimental")

    def test_invalid_outcome_is_visible_and_never_becomes_a_latency_sample(self):
        manifest, artifact = self.artifact("invalid")
        result = self.ingest(manifest, artifact)
        self.assertEqual(result["qualification"]["status"], "invalid")
        self.assertEqual(result["invalid_records"], 1)
        self.assertEqual(result["dropped_records"], 0)
        self.assertEqual(result["custom_spans"]["source_to_sink_host"], [0.00025] * 2)

    def test_wrong_device_and_artifact_bytes_fail_closed(self):
        manifest, artifact = self.artifact()
        with self.assertRaisesRegex(host_span_ingest.HostSpanIngestError, "another device"):
            host_span_ingest.ingest_host_span(
                manifest, artifact.read_bytes(), artifact_name=artifact.name,
                expected_host_id=7, expected_device_uuid=str(uuid.uuid4()),
                catalog=observer_catalog(),
            )
        with self.assertRaisesRegex(host_span_ingest.HostSpanIngestError, "SHA-256"):
            host_span_ingest.ingest_host_span(
                manifest, artifact.read_bytes()[:-1] + b"x", artifact_name=artifact.name,
                expected_host_id=7, expected_device_uuid=self.device_uuid,
                catalog=observer_catalog(),
            )

    def test_catalog_application_source_metric_and_wire_bindings_fail_closed(self):
        manifest, artifact = self.artifact()
        cases = []

        wrong_adapter = observer_catalog()
        wrong_adapter["applications"][-1]["runner_adapter"] = "systemd-container"
        wrong_adapter["applications"][-1].pop("runtime_kind")
        wrong_adapter["applications"][-1]["roles"] = [
            "critical", "ai", "camera-viewer", "depth-viewer",
        ]
        wrong_adapter["applications"][-1]["scheduling_roles"] = ["critical", "ai"]
        wrong_adapter["applications"][-1]["smoke_scenarios"] = ["synthetic-baseline"]
        cases.append((wrong_adapter, "observe-only"))

        wrong_source = observer_catalog()
        wrong_source["applications"][-1]["source_ids"] = ["v4l2"]
        cases.append((wrong_source, "does not declare source"))

        extra_metric = observer_catalog()
        extra_metric["applications"][-1]["metric_ids"].append("critical_compute")
        cases.append((extra_metric, "exactly match"))

        wrong_wire = observer_catalog()
        wrong_wire["metrics"][-1]["wire_id"] = 1002
        cases.append((wrong_wire, "wire_id"))

        for catalog, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(
                    host_span_ingest.HostSpanIngestError, message):
                self.ingest(manifest, artifact, catalog)

    def test_dashboard_record_limit_is_independent_of_runtime_hard_limit(self):
        manifest, artifact = self.artifact()
        with mock.patch.object(host_span_ingest, "MAX_DASHBOARD_RECORDS", 2), \
                mock.patch.object(host_span_ingest, "verify_artifact_bytes") as verify:
            with self.assertRaisesRegex(host_span_ingest.HostSpanIngestError, "record bound"):
                self.ingest(manifest, artifact)
        verify.assert_not_called()

    def test_remote_reader_enforces_closed_bounded_transfer_envelope(self):
        payload = b"x" * 64
        completed = subprocess.CompletedProcess(
            [], 0,
            (f"DLSIZE:{len(payload)}\nDLDATA:".encode("ascii")
             + __import__("base64").b64encode(payload)
             + b"\nDLEND\n"),
            b"",
        )
        with mock.patch.object(collector, "_bounded_command", return_value=completed) as run:
            self.assertEqual(
                collector.read_host_span_artifact(
                    "target", "/tmp/run_host1.hspan",
                    target_fingerprint_sha256="a" * 64,
                ), payload
            )
        command = run.call_args.args[0][-1]
        self.assertIn('exec 8<"/tmp/run_host1.hspan"', command)
        self.assertIn("stat -Lc '%F|%s|%d|%i' /proc/$$/fd/8", command)
        self.assertIn("base64 -w0 <&8", command)
        self.assertNotIn("base64 -w0 /tmp/run_host1.hspan", command)
        self.assertIn(str(64 + host_span_ingest.MAX_DASHBOARD_RECORDS * 48), command)

        completed = subprocess.CompletedProcess(
            [], 0, b"DLSIZE:65\nDLDATA:"
            + __import__("base64").b64encode(payload) + b"\nDLEND\n", b"")
        with mock.patch.object(collector, "_bounded_command", return_value=completed):
            with self.assertRaisesRegex(
                    host_span_ingest.HostSpanIngestError, "does not match"):
                collector.read_host_span_artifact(
                    "target", "/tmp/run_host1.hspan",
                    target_fingerprint_sha256="a" * 64,
                )
        with self.assertRaisesRegex(host_span_ingest.HostSpanIngestError, "unsafe"):
            collector.read_host_span_artifact(
                "target", "/tmp/run host1.hspan",
                target_fingerprint_sha256="a" * 64,
            )

    def test_remote_capture_rejects_output_beyond_its_local_memory_bound(self):
        with self.assertRaisesRegex(ValueError, "exceeds the 64-byte bound"):
            collector._bounded_command(
                [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 4096)"],
                stdout_limit=64,
                timeout=10,
            )

    def test_verified_custom_run_replaces_reference_state_without_claiming_liveness(self):
        manifest, artifact = self.artifact()
        ingested = self.ingest(manifest, artifact)
        state = collector.state.default_factory()
        state["compute"].append(99.0)
        state["ai"].append(98.0)
        collector.apply_host_span_run_state(state, ingested, "/tmp/" + artifact.name)
        self.assertFalse(state["compute"])
        self.assertFalse(state["ai"])
        self.assertEqual(state["runner_adapter"], "host-span-artifact")
        self.assertEqual(state["custom_stats"]["source_to_sink_host"]["p50"], 0.00025)
        self.assertEqual(state["custom_stats"]["source_to_sink_host"]["n"], 3)
        self.assertTrue(state["artifact_finalized"])
        self.assertEqual(collector.activation_view(state)["status"], "ready")
        self.assertEqual(state["last_rx"], 0.0)

        profile = mock.Mock()
        profile.source = "sim"
        profile.device_uuid = self.device_uuid
        profile.readiness = {}
        profile.greenctx = None
        profile.nvsmi_index = 0
        profile.ui_dict.return_value = {"host_id": 7, "source": "sim"}
        bench_driver = mock.Mock()
        bench_driver.snapshot.return_value = {"queue": [], "results": []}
        with (mock.patch.object(collector, "state", {7: state}),
              mock.patch.object(collector, "PROFILES", {7: profile}),
              mock.patch.object(collector, "BENCH", bench_driver)):
            payload = collector.snapshot()["hosts"][7]
        self.assertEqual(payload["status"], "offline")
        self.assertEqual(payload["application_id"], "instrumentation-fixture")
        self.assertEqual(payload["stats_source_to_sink_host"]["n"], 3)
        self.assertEqual(payload["chart_source_to_sink_host"], [0.00025] * 3)
        self.assertEqual(payload["host_span_qualification"]["status"], "experimental")
        self.assertTrue(payload["artifact_finalized"])

    def test_run_handoff_cannot_lose_new_generation_or_overwrite_it_on_quiet_retry(self):
        handoff = collector._RunHandoff()
        handoff.announce("/tmp/run_a.hspan", {"run": "a"})
        claimed_a = handoff.claim(now=10.0)
        self.assertEqual(claimed_a.newest, "/tmp/run_a.hspan")

        handoff.announce("/tmp/run_b.hspan", {"run": "b"})
        self.assertFalse(handoff.retry(claimed_a, delay=0.2, now=10.0))
        claimed_b = handoff.claim(now=10.0)
        self.assertEqual(claimed_b.newest, "/tmp/run_b.hspan")
        self.assertEqual(claimed_b.config, {"run": "b"})

    def test_invalid_custom_run_has_explicit_observer_identity_without_trusting_sidecar(self):
        custom_state = collector.state.default_factory()
        custom_state["_device_uuid"] = self.device_uuid
        with mock.patch.object(collector, "state", {7: custom_state}):
            self.assertTrue(collector._mark_host_span_run_invalid(
                7, self.device_uuid, "/tmp/untrusted.hspan", "bad sidecar"))
        self.assertEqual(custom_state["runner_adapter"], "host-span-artifact")
        self.assertEqual(custom_state["manifest_status"], "invalid")
        self.assertEqual(custom_state["application_id"], "")
        self.assertEqual(custom_state["manifest_error"], "bad sidecar")

    def test_transient_custom_read_is_retried_once_then_can_succeed(self):
        handoff = collector._RunHandoff()
        retries = collector._CustomReadRetries(maximum=3)
        handoff.announce("/tmp/run_a.hspan", {})
        first = handoff.claim(now=20.0)

        self.assertEqual(retries.failed(handoff, first, now=20.0), "scheduled")
        self.assertIsNone(handoff.claim(now=20.24))
        second = handoff.claim(now=20.25)
        self.assertEqual(second.newest, first.newest)
        retries.succeeded(second.newest)
        self.assertEqual((retries.path, retries.failures), (None, 0))

    def test_custom_read_retries_are_bounded_and_sidecar_failures_request_refresh(self):
        handoff = collector._RunHandoff()
        retries = collector._CustomReadRetries(maximum=2)
        handoff.announce("/tmp/run_a.hspan", {})
        pending = handoff.claim(now=30.0)
        self.assertEqual(
            retries.failed(handoff, pending, refresh_sidecar=True, now=30.0),
            "scheduled",
        )
        self.assertTrue(handoff.consume_refresh())

        handoff.announce("/tmp/run_a.hspan", {})
        pending = handoff.claim(now=31.0)
        self.assertEqual(retries.failed(handoff, pending, now=31.0), "scheduled")
        pending = handoff.claim(now=31.5)
        self.assertEqual(retries.failed(handoff, pending, now=31.5), "exhausted")

    def test_latest_run_accepts_only_bound_bin_or_host_span_paths(self):
        sidecar = subprocess.CompletedProcess([], 0, b"{}\n", b"")
        for suffix in ("bin", "hspan"):
            with self.subTest(suffix=suffix):
                newest = mock.Mock(
                    returncode=0, stdout=f"/tmp/run_20200101_host7.{suffix}\n"
                )
                with mock.patch.object(collector.subprocess, "run", return_value=newest) as run, \
                        mock.patch.object(
                            collector, "_bounded_command", return_value=sidecar) as bounded:
                    path, config = collector.latest_run(
                        "target", "/tmp", 7, target_fingerprint_sha256="a" * 64)
                self.assertEqual(path, f"/tmp/run_20200101_host7.{suffix}")
                self.assertEqual(config, {})
                self.assertIn(".bin", run.call_args.args[0][-1])
                self.assertIn(".hspan", run.call_args.args[0][-1])
                self.assertIn('${candidate%.*}.json', run.call_args.args[0][-1])
                self.assertIn('[ ! -L "$sidecar" ]', run.call_args.args[0][-1])
                sidecar_command = bounded.call_args.args[0][-1]
                self.assertIn("exec 8<", sidecar_command)
                self.assertIn("cat <&8", sidecar_command)
                self.assertNotIn(f"cat /tmp/run_20200101_host7.json", sidecar_command)

        unsafe = mock.Mock(returncode=0, stdout="/tmp/run_20200101_host7.zip\n")
        with mock.patch.object(collector.subprocess, "run", return_value=unsafe):
            path, config = collector.latest_run(
                "target", "/tmp", 7, target_fingerprint_sha256="a" * 64)
        self.assertIsNone(path)
        self.assertIn("unsafe", config["_manifest_error"])

        orphan = mock.Mock(returncode=0, stdout="")
        with mock.patch.object(collector.subprocess, "run", return_value=orphan) as run:
            self.assertEqual(
                collector.latest_run(
                    "target", "/tmp", 7, target_fingerprint_sha256="a" * 64),
                (None, {}),
            )
        self.assertIn("sidecar=", run.call_args.args[0][-1])

    def test_latest_run_rejects_duplicate_sidecar_keys(self):
        newest = mock.Mock(returncode=0, stdout="/tmp/run_20200101_host7.hspan\n")
        duplicate = subprocess.CompletedProcess(
            [], 0, b'{"application_id":"one","application_id":"two"}', b"")
        with mock.patch.object(collector.subprocess, "run", return_value=newest), \
                mock.patch.object(collector, "_bounded_command", return_value=duplicate):
            path, config = collector.latest_run(
                "target", "/tmp", 7, target_fingerprint_sha256="a" * 64)
        self.assertEqual(path, "/tmp/run_20200101_host7.hspan")
        self.assertIn("duplicate JSON key", config["_manifest_error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
