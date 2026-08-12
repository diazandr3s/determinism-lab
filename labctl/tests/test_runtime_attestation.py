import importlib.util
import pathlib
import unittest
from unittest import mock

from labctl.scheduling import default_scheduling


SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts/attest_runtime.py"
SPEC = importlib.util.spec_from_file_location("determinism_lab_attest_runtime", SCRIPT)
attest_runtime = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(attest_runtime)


class RuntimeAttestationTests(unittest.TestCase):
    def test_default_request_is_verified(self):
        request = default_scheduling()
        differences, effective = attest_runtime.attest(request, [], [123])
        self.assertEqual(differences, [])
        self.assertEqual(effective, request)

    def test_observed_dispatcher_and_role_match(self):
        request = default_scheduling()
        request["dispatcher"] = {"policy": "fifo", "priority": 90, "cpu": 5}
        request["roles"]["critical"] = {
            "pool": "dedicated", "policy": "fifo", "priority": 80, "cpu_set": [7]}
        request["pm_qos_latency_us"] = 0
        rows = [
            {"container": "critical-path", "pid": 123, "tid": 1,
             "name": "dispatcher", "policy": "fifo", "priority": 90, "cpu_set": [5]},
            {"container": "critical-path", "pid": 123, "tid": 2,
             "name": "WorkerThread-1", "policy": "fifo", "priority": 80,
             "cpu_set": [7]},
        ]
        with mock.patch.object(attest_runtime, "has_pm_qos", return_value=True):
            differences, effective = attest_runtime.attest(request, rows, [123])
        self.assertEqual(differences, [])
        self.assertEqual(effective, request)

    def test_mismatch_never_echoes_request_as_effective(self):
        request = default_scheduling()
        request["dispatcher"] = {"policy": "fifo", "priority": 90, "cpu": 5}
        differences, effective = attest_runtime.attest(request, [], [123])
        self.assertIn("dispatcher", differences[0])
        self.assertIsNone(effective)

    def test_every_distributed_dispatcher_must_match(self):
        request = default_scheduling()
        request["dispatcher"] = {"policy": "fifo", "priority": 90, "cpu": 5}
        rows = [
            {"container": "dist-critical", "pid": 100, "tid": 1,
             "name": "dispatcher", "policy": "fifo", "priority": 90, "cpu_set": [5]},
            {"container": "dist-ai", "pid": 200, "tid": 2,
             "name": "dispatcher", "policy": "other", "priority": 0, "cpu_set": [5]},
        ]
        differences, effective = attest_runtime.attest(request, rows, [100, 200])
        self.assertEqual(
            differences,
            ["EBS dispatcher policy/priority/affinity was not observed in PID 200"])
        self.assertIsNone(effective)

    def test_lossy_flow_stays_experimental_without_counters(self):
        request = default_scheduling()
        request["branch_flow"]["ai"] = {"mode": "keep_latest", "capacity": 1}
        differences, effective = attest_runtime.attest(request, [], [123])
        self.assertEqual(
            differences, ["ai branch-flow runtime counters are not yet observable"])
        self.assertIsNone(effective)

    def test_pm_qos_fallback_inspects_root_container_context(self):
        completed = mock.Mock(returncode=0)
        rows = [{"container": "critical-path", "pid": 999999}]
        with mock.patch.object(attest_runtime.subprocess, "run", return_value=completed) as run:
            self.assertTrue(attest_runtime.has_pm_qos([999999], rows))
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3], ["docker", "exec", "critical-path"])
        self.assertIn("/proc/999999/fd", argv[-1])


if __name__ == "__main__":
    unittest.main()
