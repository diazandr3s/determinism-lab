#!/usr/bin/env python3
"""Regression tests for standalone run-artifact readers and scientific labels."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import pathlib
import struct
import sys
import tempfile
import unittest
import zipfile
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "dashboard" / "server"))

import clock_ratio  # noqa: E402
import bundle_tail_report  # noqa: E402
from labctl import metrics_wire  # noqa: E402
from labctl.source_validation import RESULT_QUALIFICATION_POLICY_VERSION  # noqa: E402
import probe_latency  # noqa: E402
import run_artifact  # noqa: E402
import span_report  # noqa: E402
import transport_soak  # noqa: E402


SOURCE_CODE = {"hsb": 3, "v4l2": 0, "sim": 4}
SOURCE_CLOCKS = {
    "hsb": {
        "t0_clock": "fpga_ptp", "t0_semantics": "hsb_frame_timestamp",
        "tm_clock": "fpga_ptp", "tm_semantics": "hsb_payload_timestamp",
    },
    "sim": {
        "t0_clock": "host_realtime_projected", "t0_semantics": "scheduled_frame_time",
        "tm_clock": "host_realtime_projected", "tm_semantics": "producer_payload_complete",
    },
    "v4l2": {
        "t0_clock": "absent", "t0_semantics": "absent",
        "tm_clock": "absent", "tm_semantics": "absent",
    },
}


def sidecar(run_id: str, source: str, *, result_sync: bool = True) -> dict:
    value = {
        "schema_version": 1,
        "wire_version": metrics_wire.VERSION,
        "manifest_complete": True,
        "run_id": run_id,
        "source": SOURCE_CODE[source],
        "effective_source": source,
        "topology": "single",
        "result_sync": result_sync,
        "fps": 60.0,
        "timestamp_contract": "determinism-lab/timestamps/v1",
        "t1_clock": "host_realtime",
        "t1_semantics": "post_receiver_observation",
        "host_duration_clock": "host_monotonic",
        "tf_t2_encoding": "t1_plus_monotonic_delta",
        "ai_duration_clock": "host_monotonic",
        **SOURCE_CLOCKS[source],
    }
    if source == "v4l2":
        value["v4l2_endpoint_fingerprint_sha256"] = "9" * 64
    return value


def records(source: str, count: int = 6, *, roi_change_at: int | None = None) -> list[tuple]:
    output = []
    for frame in range(count):
        t1 = 1_000_000_000 + frame * 20_000_000
        if source == "v4l2":
            t0 = tm = 0
        else:
            t0 = t1 - 500_000
            tm = t0 + 200_000
        roi = 150.0 if roi_change_at is not None and frame >= roi_change_at else 100.0
        aux = struct.unpack("<I", struct.pack("<f", roi))[0]
        output.append((frame, t0, t1, t1 + 100_000, t1 + 300_000, 0, aux, tm,
                       80_000))
    return output


class ArtifactToolsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="detlab-artifacts-")
        self.root = pathlib.Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def write_run(self, source: str, *, values=None, result_sync: bool = True) -> pathlib.Path:
        path = self.root / f"run_{source}.bin"
        values = records(source) if values is None else values
        path.write_bytes(b"".join(metrics_wire.RECORD.pack(*record) for record in values))
        path.with_suffix(".json").write_text(
            json.dumps(sidecar(path.stem, source, result_sync=result_sync)), encoding="utf-8"
        )
        return path

    def report(self, source: str, *, result_sync: bool = True):
        path = self.write_run(source, result_sync=result_sync)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = span_report.main(str(path), 0, "", None)
        self.assertEqual((code, stderr.getvalue()), (0, ""))
        return stdout.getvalue()

    def test_span_report_uses_source_specific_metric_semantics(self):
        sim = self.report("sim")
        self.assertIn("source->memory [comparison]", sim)
        self.assertNotIn("sensor readout", sim)
        self.assertIn("critical host path [comparison candidate]", sim)
        self.assertIn("receiver->enqueue [experimental]", sim)

        hsb = self.report("hsb")
        self.assertIn("source->memory [experimental]", hsb)
        self.assertIn("sensor readout [comparison]", hsb)

        v4l2 = self.report("v4l2")
        self.assertNotIn("source->memory", v4l2)
        self.assertNotIn("sensor readout", v4l2)

        unsynchronized = self.report("sim", result_sync=False)
        self.assertIn("critical host path [invalid: unsynchronized]", unsynchronized)
        self.assertIn("source->memory [invalid: unsynchronized]", unsynchronized)
        self.assertIn("receiver->enqueue [invalid: unsynchronized]", unsynchronized)
        self.assertNotIn("[comparison]", unsynchronized)
        self.assertNotIn("[experimental]", unsynchronized)

    def test_standalone_reports_use_the_canonical_nearest_rank_estimator(self):
        values = [1, 2, 3, 4, 5, 6]
        # nearest-rank p50 is rank ceil(.5*6)=3, zero-based index 2. The old rounded-(n-1)
        # estimator returned 4 and made standalone/native output disagree with the dashboard.
        self.assertEqual(span_report.summarize(values)["p50"], 3)
        self.assertEqual(transport_soak.summarize(values)["p50"], 3)
        self.assertEqual(span_report.summarize(values)["p99"], 6)
        self.assertEqual(transport_soak.summarize(values)["p99"], 6)

    def test_missing_conflicting_and_torn_artifacts_fail_closed(self):
        missing = self.root / "run_missing.bin"
        missing.write_bytes(metrics_wire.RECORD.pack(*records("sim", 1)[0]))
        with self.assertRaisesRegex(run_artifact.ArtifactError, "sidecar"):
            run_artifact.load_sidecar(missing)

        conflict = self.write_run("sim")
        wrong = sidecar(conflict.stem, "sim")
        wrong["source"] = SOURCE_CODE["hsb"]
        conflict.with_suffix(".json").write_text(json.dumps(wrong), encoding="utf-8")
        with self.assertRaisesRegex(run_artifact.ArtifactError, "conflicts"):
            run_artifact.load_sidecar(conflict)

        torn = self.write_run("hsb")
        torn.write_bytes(torn.read_bytes() + b"x")
        with self.assertRaisesRegex(run_artifact.ArtifactError, "evidence is torn"):
            run_artifact.read_critical_records(torn)

    def test_duplicate_or_regressing_frame_identity_is_rejected(self):
        values = records("sim", 3)
        values[2] = (values[1][0], *values[2][1:])
        path = self.write_run("sim", values=values)
        with self.assertRaisesRegex(run_artifact.ArtifactError, "strictly increasing"):
            run_artifact.read_critical_records(path)

    def test_clock_ratio_requires_sidecar_bound_hsb_evidence(self):
        sim = self.write_run("sim", values=records("sim", 120))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(clock_ratio.main(str(sim)), 1)
        self.assertIn("requires HSB evidence", stderr.getvalue())

        hsb = self.write_run("hsb", values=records("hsb", 120))
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(clock_ratio.main(str(hsb)), 0)
        self.assertIn("crosses FPGA and host clocks", stdout.getvalue())
        self.assertIn("not physical latency", stdout.getvalue())

    def test_gain_step_reports_a_bound_and_rejects_non_hsb(self):
        sim = self.write_run("sim", values=records("sim", 50, roi_change_at=25))
        probe = self.root / "probe.csv"
        probe.write_text("host_unix_ns,gain\n1400000000,20\n", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(probe_latency.main(str(sim), str(probe)), 1)
        self.assertIn("requires HSB evidence", stderr.getvalue())

        hsb = self.write_run("hsb", values=records("hsb", 60, roi_change_at=25))
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(probe_latency.main(str(hsb), str(probe)), 0)
        output = stdout.getvalue()
        self.assertIn("response bound", output)
        self.assertIn("Do not report it as exact photon-to-memory latency", output)

    def test_bundle_tail_report_verifies_v2_and_recomputes_raw_p999(self):
        root = "determinism-lab-result-bundle-test"
        raw_name = f"raw/test-critical-wire-v{metrics_wire.VERSION}.bin"
        ai_name = f"raw/test-ai-wire-v{metrics_wire.VERSION}.bin"
        values = records("sim", 10_000)
        for index in range(len(values) - 11, len(values)):
            values[index] = (
                *values[index][:4], values[index][2] + 20_000_000, *values[index][5:]
            )
        raw = b"".join(metrics_wire.RECORD.pack(*record) for record in values)
        ai_values = [
            (index, 0, 0, 0, 0, 100_000_000 if index == 0 else 1_000_000, 0, 0, 0)
            for index in range(10_001)
        ]
        ai_raw = b"".join(metrics_wire.RECORD.pack(*record) for record in ai_values)
        row = {
            "label": "tail",
            "repeat": 1,
            "run_id": "run-test",
            "samples_target": 10_000,
            "budget_ms": 10.0,
            "deadline_miss_pct": 0.11,
            "graphics_enabled": False,
            "qualification": "comparison-grade",
            "qualification_reasons": [],
            "effective_config": {
                "topology": "single", "deadline_ms": 10.0, "load": True,
            },
            "raw_files": [raw_name, ai_name],
            "ai_evidence_prefix_records": 1,
            "spans": {
                "host_path": {"n": 10_000, "p99": 0.3, "max": 20.0},
                "ai": {"n": 10_000, "p99": 1.0, "max": 1.0},
            },
        }
        files = {
            "summary.json": (json.dumps([row]) + "\n").encode(),
            raw_name: raw,
            ai_name: ai_raw,
        }
        manifest = {
            "schema": "determinism-lab/result-bundle/v2",
            "archive_root": root,
        }
        files["manifest.json"] = (json.dumps(manifest) + "\n").encode()
        bundle = self.root / "tail.zip"

        def write_bundle(*, wrapped=True):
            files.pop("SHA256SUMS", None)
            files["SHA256SUMS"] = "".join(
                f"{hashlib.sha256(payload).hexdigest()}  {name}\n"
                for name, payload in sorted(files.items())
            ).encode()
            with zipfile.ZipFile(bundle, "w") as archive:
                prefix = f"{root}/" if wrapped else ""
                for name, payload in files.items():
                    archive.writestr(f"{prefix}{name}", payload)

        write_bundle()

        report = bundle_tail_report.analyze_bundle(bundle)
        critical = report["rows"][0]["critical_host_path"]
        self.assertEqual(critical["n"], 10_000)
        self.assertAlmostEqual(critical["p99_9_ms"], 20.0)
        self.assertEqual(critical["deadline_misses"], 11)
        self.assertEqual(critical["over_two_deadlines"], 0)
        self.assertEqual(report["rows"][0]["ai_accepted_work"]["max_ms"], 1.0)

        # A shared historical v3 bundle remains analyzable with its declared 64-byte stride.
        v3_raw_name = "raw/test-critical-wire-v3.bin"
        v3_ai_name = "raw/test-ai-wire-v3.bin"
        files[v3_raw_name] = b"".join(
            metrics_wire.RECORD_V3.pack(*record[:8]) for record in values
        )
        files[v3_ai_name] = b"".join(
            metrics_wire.RECORD_V3.pack(*record[:8]) for record in ai_values
        )
        files.pop(raw_name)
        files.pop(ai_name)
        row["raw_files"] = [v3_raw_name, v3_ai_name]
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        write_bundle()
        v3_report = bundle_tail_report.analyze_bundle(bundle)
        self.assertEqual(v3_report["rows"][0]["critical_host_path"]["n"], 10_000)
        self.assertEqual(v3_report["rows"][0]["ai_accepted_work"]["max_ms"], 1.0)

        files[raw_name] = raw
        files[ai_name] = ai_raw
        files.pop(v3_raw_name)
        files.pop(v3_ai_name)
        row["raw_files"] = [raw_name, ai_name]

        # A modern bundle cannot relabel one row as an old policy to skip required GDM evidence.
        manifest.update({
            "schema": "determinism-lab/result-bundle/v3",
            "qualification_policy_version": RESULT_QUALIFICATION_POLICY_VERSION,
            "current_readiness_snapshots": [],
            "physical_source_evidence": [],
            "readiness_evidence_bindings": [],
        })
        row["qualification_policy_version"] = 5
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        files["manifest.json"] = (json.dumps(manifest) + "\n").encode()
        write_bundle()
        with self.assertRaisesRegex(
                bundle_tail_report.LabctlError, "row qualification policy does not match"):
            bundle_tail_report.analyze_bundle(bundle)
        row.pop("qualification_policy_version")
        manifest = {
            "schema": "determinism-lab/result-bundle/v2",
            "archive_root": root,
        }
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        files["manifest.json"] = (json.dumps(manifest) + "\n").encode()
        write_bundle()

        # Historical rows remain useful diagnostics when a malformed legacy attestation is
        # already reflected by an invalid qualification. The analyzer must not mistake that for
        # verified evidence or abort a raw-tail review of an old bundle.
        graphics_error = "capture has no structured GDM graphics attestation"
        row.update({
            "graphics_attestation": "legacy-non-object",
            "qualification": "invalid",
            "qualification_reasons": [graphics_error],
        })
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        write_bundle()
        self.assertIsNone(
            bundle_tail_report.analyze_bundle(bundle)["rows"][0]["graphics_attestation"]
        )
        row.pop("graphics_attestation")
        row["qualification"] = "comparison-grade"
        row["qualification_reasons"] = []

        row.update({
            "qualification_policy_version": RESULT_QUALIFICATION_POLICY_VERSION,
            "graphics_expected": False,
            "graphics_attestation": {
                "schema": "determinism-lab/graphics-attestation/v2",
                "expected": False, "before": False, "after": False,
                "before_observed_at": 1.0,
                "capture_started_at": 1.2, "capture_ended_at": 1.8,
                "after_observed_at": 2.0,
                "before_source": "host_probe", "after_source": "host_probe",
                "status": "verified",
            },
        })
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        write_bundle()
        self.assertEqual(
            bundle_tail_report.analyze_bundle(bundle)["rows"][0]["graphics_attestation"][
                "status"],
            "verified",
        )
        row["graphics_attestation"] = {"status": "unverified"}
        malformed_error = "capture GDM graphics attestation schema is unsupported"
        row["qualification"] = "invalid"
        row["qualification_reasons"] = [malformed_error]
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        write_bundle()
        reflected = bundle_tail_report.analyze_bundle(bundle)["rows"][0][
            "graphics_attestation"]
        self.assertEqual(reflected["validation_error"], malformed_error)
        row["qualification"] = "comparison-grade"
        row["qualification_reasons"] = []
        row["graphics_attestation"] = {
            "schema": "determinism-lab/graphics-attestation/v2",
            "expected": False, "before": False, "after": False,
            "before_observed_at": 1.0,
            "capture_started_at": 1.2, "capture_ended_at": 1.8,
            "after_observed_at": 2.0,
            "before_source": "host_probe", "after_source": "host_probe",
            "status": "verified",
        }
        row["graphics_attestation"]["after"] = True
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        write_bundle()
        with self.assertRaisesRegex(bundle_tail_report.LabctlError, "did not match"):
            bundle_tail_report.analyze_bundle(bundle)
        row["graphics_attestation"]["after"] = False

        row["graphics_attestation"]["after_observed_at"] = 30.0
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        write_bundle()
        with self.assertRaisesRegex(bundle_tail_report.LabctlError, "too late"):
            bundle_tail_report.analyze_bundle(bundle)
        row["graphics_attestation"]["after_observed_at"] = 2.0

        row["ai_evidence_prefix_records"] = 0
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        write_bundle()
        with self.assertRaisesRegex(bundle_tail_report.LabctlError, "prefix"):
            bundle_tail_report.analyze_bundle(bundle)
        row["ai_evidence_prefix_records"] = 1

        # A self-consistent ZIP checksum is not enough: raw and summary statistics must agree.
        row["spans"]["host_path"]["p99"] = 9.0
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        write_bundle()
        with self.assertRaisesRegex(bundle_tail_report.LabctlError, "does not match"):
            bundle_tail_report.analyze_bundle(bundle)

        # The same reader consumes legacy flat v1 bytes and never reopens the path after its one
        # bounded read, so the analyzed generation is the generation that was verified.
        row["spans"]["host_path"]["p99"] = 0.3
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        files["manifest.json"] = b'{"schema":"determinism-lab/result-bundle/v1"}\n'
        write_bundle(wrapped=False)
        original_read = pathlib.Path.read_bytes
        reads = []

        def observed_read(path):
            reads.append(path)
            return original_read(path)

        with mock.patch.object(pathlib.Path, "read_bytes", observed_read):
            flat = bundle_tail_report.analyze_bundle(bundle)
        self.assertEqual(flat["archive_root"], "")
        self.assertEqual(reads, [bundle])

        # The bytes read are bounded independently of the earlier stat, closing a
        # replacement/growth race between those two operations.
        with (
            mock.patch.object(pathlib.Path, "stat", return_value=mock.Mock(st_size=0)),
            mock.patch.object(bundle_tail_report, "MAX_BUNDLE_BYTES", bundle.stat().st_size - 1),
        ):
            with self.assertRaisesRegex(bundle_tail_report.LabctlError, "300 MiB"):
                bundle_tail_report.analyze_bundle(bundle)

        row["raw_files"] = []
        files["summary.json"] = (json.dumps([row]) + "\n").encode()
        write_bundle(wrapped=False)
        with self.assertRaisesRegex(bundle_tail_report.LabctlError, "no analyzable"):
            bundle_tail_report.analyze_bundle(bundle)

        with self.assertRaisesRegex(bundle_tail_report.LabctlError, "finite"):
            bundle_tail_report._finite_number(float("nan"), "test")

    def test_bundle_tail_report_uses_exact_deadline_not_rounded_display_budget(self):
        values = records("sim", 10_000)
        last = values[-1]
        values[-1] = (*last[:4], last[2] + 16_668_000, *last[5:])
        exact = bundle_tail_report._critical_tail(values, 1000.0 / 60.0)
        rounded = bundle_tail_report._critical_tail(values, 16.67)
        self.assertEqual(exact["deadline_misses"], 1)
        self.assertEqual(rounded["deadline_misses"], 0)


if __name__ == "__main__":
    unittest.main()
