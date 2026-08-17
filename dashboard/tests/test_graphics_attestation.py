#!/usr/bin/env python3
"""GDM state is a verified capture axis, never a stale dashboard label."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock


SERVER_DIR = pathlib.Path(__file__).resolve().parents[1] / "server"
REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SERVER_DIR))
sys.path.insert(0, str(REPO_ROOT))

import bench  # noqa: E402
import collector  # noqa: E402
import server  # noqa: E402


def observed_state(enabled=False, observed_at=None):
    return {
        "graphics_enabled": enabled,
        "graphics_observed_at": time.time() if observed_at is None else observed_at,
        "graphics_observation_source": "host_probe",
    }


class GraphicsAttestationTest(unittest.TestCase):
    def test_host_probe_accepts_only_terminal_gdm_states(self):
        fingerprint = "a" * 64
        for raw_state, expected in (("active", True), ("inactive", False)):
            with self.subTest(raw_state=raw_state), mock.patch.object(
                    collector.subprocess, "run",
                    return_value=SimpleNamespace(stdout=raw_state + "\n")):
                graphics, gpu = collector.host_probe("device", 0, fingerprint)
            self.assertIs(graphics, expected)
            self.assertTrue(gpu["_reachable"])

        for raw_state in ("failed", "activating", "deactivating", "unknown"):
            with self.subTest(raw_state=raw_state), mock.patch.object(
                    collector.subprocess, "run",
                    return_value=SimpleNamespace(stdout=raw_state + "\n")):
                graphics, gpu = collector.host_probe("device", 0, fingerprint)
            self.assertIsNone(graphics)
            self.assertTrue(gpu["_reachable"])

        with mock.patch.object(
                collector.subprocess, "run", return_value=SimpleNamespace(stdout="")):
            graphics, gpu = collector.host_probe("device", 0, fingerprint)
        self.assertIsNone(graphics)
        self.assertIsNone(gpu)

    def test_registration_captures_requested_state_without_requiring_current_match(self):
        current = observed_state(False)
        with tempfile.TemporaryDirectory() as raw:
            lab = bench.Bench(
                lambda *_: None, lambda _hid: dict(current), raw,
                graphics_attestation_required=True,
            )
            off = lab.register(
                1, {"source": "sim", "graphical_desktop": False}, samples=100)
            on = lab.register(1, {"source": "sim"}, samples=100)
            self.assertFalse(off["graphics_expected"])
            self.assertTrue(on["graphics_expected"])
            current.clear()  # registration intent does not depend on a fresh current probe
            with mock.patch.object(bench.threading, "Thread") as thread:
                ok, error = lab.start([1], [off["id"], on["id"]])
            self.assertTrue(ok, error)
            thread.assert_called_once()

    def test_post_capture_requires_a_new_matching_observation(self):
        post_state = observed_state(True, 30.0)
        with tempfile.TemporaryDirectory() as raw:
            lab = bench.Bench(
                lambda *_: None,
                lambda _hid: dict(post_state),
                raw,
            )
            experiment = {"graphics_expected": False}
            attestation, error = lab._graphics_before(
                experiment, observed_state(False, time.time()))
            self.assertEqual(error, "")
            # Use a controlled pre-observation time so the synthetic post samples can be ordered.
            attestation["before_observed_at"] = 10.0
            attestation["capture_started_at"] = 15.0
            attestation["capture_ended_at"] = 20.0
            attestation = lab._await_graphics_after(1, attestation, 20.0)
            self.assertEqual(attestation["status"], "mismatch-after")
            self.assertTrue(attestation["after"])

            timeout_attestation, error = lab._graphics_before(
                experiment, observed_state(False, time.time()))
            self.assertEqual(error, "")
            timeout_attestation["capture_started_at"] = time.time()
            timeout_attestation["capture_ended_at"] = time.time() + 0.001
            with mock.patch.object(bench, "GRAPHICS_POST_OBSERVATION_TIMEOUT", 0.01):
                timed_out = lab._await_graphics_after(
                    1, timeout_attestation, timeout_attestation["capture_ended_at"])
            self.assertEqual(timed_out["status"], "post-observation-timeout")

            too_late = dict(attestation)
            too_late.update(status="before-verified", after=None,
                            after_observed_at=None, after_source=None)
            post_state.update(observed_state(False, 50.0))
            too_late = lab._await_graphics_after(1, too_late, 20.0)
            self.assertEqual(too_late["status"], "post-observation-too-late")

    def test_qualification_validates_attestation_fields_not_only_status(self):
        attestation = {
            "schema": bench.GRAPHICS_ATTESTATION_SCHEMA,
            "expected": False, "before": False, "after": False,
            "before_observed_at": 1.0,
            "capture_started_at": 1.2, "capture_ended_at": 1.8,
            "after_observed_at": 2.0,
            "before_source": "host_probe", "after_source": "host_probe",
            "status": "verified",
        }
        base = {
            "graphics_expected": False,
            "graphics_enabled": False,
            "graphics_attestation": attestation,
        }
        invalid, _experimental = bench._environment_reasons(base)
        self.assertFalse(any("GDM" in reason or "graphics" in reason for reason in invalid))

        tampered = dict(base)
        tampered["graphics_attestation"] = dict(attestation, after=True)
        invalid, _experimental = bench._environment_reasons(tampered)
        self.assertTrue(any("GDM" in reason for reason in invalid))

        for field, value in (
            ("capture_started_at", 0.5),
            ("capture_ended_at", 2.5),
            ("after_observed_at", 30.0),
            ("before_source", "fabricated"),
        ):
            with self.subTest(field=field):
                changed = dict(base)
                changed["graphics_attestation"] = dict(attestation, **{field: value})
                invalid, _experimental = bench._environment_reasons(changed)
                self.assertTrue(any("GDM" in reason or "capture" in reason
                                    for reason in invalid), invalid)

    def test_skipped_probe_preserves_last_observation(self):
        host_id = 254
        device_uuid = "11111111-1111-4111-8111-111111111111"
        try:
            collector.state[host_id] = collector.state.default_factory()
            st = collector.state[host_id]
            st.update({
                "_device_uuid": device_uuid,
                "graphics": False,
                "graphics_observed_at": 123.0,
                "graphics_observation_source": "host_probe",
                "gpu": {"util": 7},
            })
            self.assertTrue(collector._store_host_probe(
                host_id, device_uuid, False, None, None))
            self.assertEqual(st["graphics"], False)
            self.assertEqual(st["graphics_observed_at"], 123.0)
            self.assertEqual(st["gpu"], {"util": 7})

            self.assertTrue(collector._store_host_probe(
                host_id, device_uuid, True, None, None))
            self.assertIsNone(st["graphics"])
            self.assertEqual(st["graphics_observation_source"], "host_probe_failed")

            st.update({
                "graphics": True,
                "graphics_observed_at": 300.0,
                "graphics_observation_source": "control_verified",
            })
            self.assertTrue(collector._store_host_probe(
                host_id, device_uuid, True, False, {"_reachable": True}, 200.0))
            self.assertTrue(st["graphics"])
            self.assertEqual(st["graphics_observed_at"], 300.0)
            self.assertEqual(st["graphics_observation_source"], "control_verified")
        finally:
            collector.state.pop(host_id, None)

    def test_graphics_control_records_verified_remote_state(self):
        class FakeHandler:
            def _json(self, payload, code=200):
                return code, payload

        host_id = 253
        profile = SimpleNamespace(target_fingerprint_sha256="a" * 64)
        completed = SimpleNamespace(
            returncode=0, stdout="graphics_state=inactive\n", stderr="")
        with (
            mock.patch.object(server, "HOSTS", {host_id: ("device", "results")}),
            mock.patch.object(server.platform_profile, "PROFILES", {host_id: profile}),
            mock.patch.object(server.control, "validate_ssh_target", return_value="device"),
            mock.patch.object(server.control, "ssh_argv", return_value=["ssh"]),
            mock.patch.object(server.subprocess, "run", return_value=completed) as run,
        ):
            code, payload = server.Handler._control(
                FakeHandler(), host_id, "graphics", {"enabled": False})
        try:
            self.assertEqual(code, 200, payload)
            self.assertFalse(payload["graphics_enabled"])
            self.assertEqual(payload["observation_source"], "control_verified")
            command = run.call_args.args[0][-1]
            # The desktop is whatever systemd calls the display manager on that host; naming gdm
            # here would start a second one beside a live lightdm/sddm session.
            self.assertIn(
                "dm=$(systemctl show display-manager.service -p Id --value", command)
            self.assertIn('systemctl is-active "$dm"', command)
            self.assertIn('sudo -n systemctl stop "$dm"', command)
            self.assertNotIn("gdm", command)
            self.assertEqual(
                server.state[host_id]["graphics_observation_source"], "control_verified")
        finally:
            server.state.pop(host_id, None)

    def test_graphics_control_refuses_a_target_without_a_display_manager(self):
        class FakeHandler:
            def _json(self, payload, code=200):
                return code, payload

        host_id = 254
        profile = SimpleNamespace(target_fingerprint_sha256="a" * 64)
        # Exit 44 is the target's own refusal when display-manager.service does not resolve.
        completed = SimpleNamespace(
            returncode=44, stdout="",
            stderr="no display-manager.service on this target; refusing graphics mutation")
        with (
            mock.patch.object(server, "HOSTS", {host_id: ("device", "results")}),
            mock.patch.object(server.platform_profile, "PROFILES", {host_id: profile}),
            mock.patch.object(server.control, "validate_ssh_target", return_value="device"),
            mock.patch.object(server.control, "ssh_argv", return_value=["ssh"]),
            mock.patch.object(server.subprocess, "run", return_value=completed),
        ):
            code, payload = server.Handler._control(
                FakeHandler(), host_id, "graphics", {"enabled": False})
        try:
            self.assertEqual(code, 502)
            self.assertFalse(payload["ok"])
            self.assertIn("no display-manager.service", payload["error"])
            self.assertNotIn(host_id, server.state)
        finally:
            server.state.pop(host_id, None)

    def test_host_probe_reports_the_resolved_display_manager_not_gdm(self):
        fingerprint = "a" * 64
        with mock.patch.object(
                collector.subprocess, "run",
                return_value=SimpleNamespace(stdout="active\n")) as run:
            graphics, _gpu = collector.host_probe("device", 0, fingerprint)
        self.assertIs(graphics, True)
        command = run.call_args.args[0][-1]
        self.assertIn("systemctl show display-manager.service -p Id --value", command)
        self.assertIn('systemctl is-active "$dm"', command)
        self.assertNotIn("is-active gdm", command)

    def test_strict_quiet_driver_emits_one_self_consistent_v2_attestation(self):
        with tempfile.TemporaryDirectory() as raw:
            state = {
                "run_id": None, "status": "down", "run_started_at": None,
                "graphics_enabled": False, "graphics_observed_at": time.time(),
                "graphics_observation_source": "host_probe",
                "clocks": {},
            }
            sequence = [0]
            resume_probe_at = [None]

            def launch(_host_id, action, _config):
                if action in {"start", "restart"}:
                    sequence[0] += 1
                    state.update(run_id=f"run-{sequence[0]}", status="live",
                                 run_started_at=time.time())
                elif action == "stop":
                    state["status"] = "down"
                return {"ok": True}

            def host_state(_host_id):
                if resume_probe_at[0] is not None and time.time() >= resume_probe_at[0]:
                    state.update(graphics_enabled=False, graphics_observed_at=time.time(),
                                 graphics_observation_source="host_probe")
                    resume_probe_at[0] = None
                return dict(state)

            def quiet_begin(_host_id):
                return True

            def quiet_end(_host_id):
                resume_probe_at[0] = time.time() + 0.01

            def read_records(_host_id, **_kwargs):
                base = 1_000_000_000
                records = [
                    (index, 0, base + index * 1_000_000,
                     base + index * 1_000_000 + 100_000,
                     base + index * 1_000_000 + 300_000, 0, 0, 0, 75_000)
                    for index in range(4)
                ]
                return {
                    "run_id": state["run_id"], "critical": records, "ai": [], "errors": [],
                    "capture_window": "post-baseline-fixed-n", "ai_prefix_records": 0,
                }

            lab = bench.Bench(
                launch, host_state, pathlib.Path(raw) / "bench", quiet=(quiet_begin, quiet_end),
                read_records=read_records, graphics_attestation_required=True,
            )
            experiment = lab.register(
                1, {"source": "sim", "kernel": "roi"}, repeats=1, samples=4,
                graphics_expected=False,
            )
            with (
                mock.patch.object(bench, "SETTLE_SECONDS", 0.0),
                mock.patch.object(bench, "LAUNCH_TIMEOUT_COLD", 1.0),
                mock.patch.object(bench, "LAUNCH_TIMEOUT_WARM", 1.0),
            ):
                ok, error = lab.start([1], [experiment["id"]])
                self.assertTrue(ok, error)
                deadline = time.time() + 5
                while lab.run and lab.run.get("active") and time.time() < deadline:
                    time.sleep(0.01)
            self.assertFalse(lab.run["active"], lab.run)
            self.assertEqual(len(lab.results), 1)
            row = lab.results[0]
            attestation = row["graphics_attestation"]
            self.assertEqual(attestation["status"], "verified")
            self.assertLessEqual(attestation["before_observed_at"],
                                 attestation["capture_started_at"])
            self.assertLess(attestation["capture_started_at"],
                            attestation["capture_ended_at"])
            self.assertLess(attestation["capture_ended_at"],
                            attestation["after_observed_at"])
            from labctl.graphics_attestation import verified_graphics_attestation_error
            self.assertIsNone(verified_graphics_attestation_error(row))

    def test_quiet_acknowledgement_failure_records_driver_failure(self):
        with tempfile.TemporaryDirectory() as raw:
            lab = bench.Bench(
                lambda *_: {"ok": True}, lambda _hid: {}, raw,
                quiet=(lambda _hid: False, lambda _hid: None),
                read_records=lambda *_args, **_kwargs: {},
            )
            with self.assertRaisesRegex(RuntimeError, "acknowledge quiet mode"):
                lab._quiet_begin(1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
