"""Focused regressions for benchmark stop and teardown terminal states.

All launch/state hooks are local fakes. No measured device, SSH connection, or remote file is
accessed by this test.
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import threading
import time
import unittest


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))
import bench as B  # noqa: E402


def wait_until(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class BenchmarkTerminalStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original_timing = (
            B.SETTLE_SECONDS,
            B.LAUNCH_TIMEOUT_COLD,
            B.LAUNCH_TIMEOUT_WARM,
        )
        B.SETTLE_SECONDS = 0.0
        B.LAUNCH_TIMEOUT_COLD = 1.0
        B.LAUNCH_TIMEOUT_WARM = 1.0

    @classmethod
    def tearDownClass(cls):
        (
            B.SETTLE_SECONDS,
            B.LAUNCH_TIMEOUT_COLD,
            B.LAUNCH_TIMEOUT_WARM,
        ) = cls.original_timing

    def test_stop_during_only_priming_wait_remains_stopped(self):
        entered_start = threading.Event()
        actions = []

        def launch(_host_id, action, _config):
            actions.append(action)
            if action == "start":
                entered_start.set()
            return True

        def host_state(_host_id):
            return {"run_id": None, "status": "down", "graphics_enabled": False}

        with tempfile.TemporaryDirectory() as store:
            bench = B.Bench(launch, host_state, store)
            bench.register(1, {"kernel": "roi"}, "only point", samples=100)
            ok, error = bench.start([1])
            self.assertTrue(ok, error)
            self.assertTrue(entered_start.wait(2), bench.run)

            bench.stop()
            self.assertTrue(wait_until(lambda: not bench.run["active"]), bench.run)
            self.assertEqual("stopped", bench.run["phase"])
            self.assertEqual("stopped by user", bench.run["message"])
            self.assertEqual([], bench.results)
            self.assertEqual("stop", actions[-1])

    def test_stop_during_only_warm_wait_remains_stopped(self):
        entered_restart = threading.Event()
        actions = []

        def launch(_host_id, action, _config):
            actions.append(action)
            if action == "restart":
                entered_restart.set()
            return True

        def host_state(_host_id):
            # The old run stays live, so _wait_live must wait for a changed run_id.
            return {
                "run_id": "old-run",
                "status": "live",
                "run_started_at": time.time(),
                "graphics_enabled": False,
            }

        with tempfile.TemporaryDirectory() as store:
            bench = B.Bench(launch, host_state, store)
            bench.register(1, {"kernel": "roi"}, "only point", samples=100)
            ok, error = bench.start([1])
            self.assertTrue(ok, error)
            self.assertTrue(entered_restart.wait(2), bench.run)

            bench.stop()
            self.assertTrue(wait_until(lambda: not bench.run["active"]), bench.run)
            self.assertEqual("stopped", bench.run["phase"])
            self.assertEqual("stopped by user", bench.run["message"])
            self.assertEqual([], bench.results)
            self.assertEqual("stop", actions[-1])

    def test_final_stop_rejections_fail_after_preserving_rows(self):
        stop_outcomes = (
            ("false", False),
            ("structured", {"ok": False, "error": "stop was rejected"}),
            ("exception", RuntimeError("stop transport failed")),
        )
        for name, stop_outcome in stop_outcomes:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as store:
                state = {"run_id": None, "status": "down", "started": None}
                actions = []

                def launch(_host_id, action, _config):
                    actions.append(action)
                    if action == "stop":
                        if isinstance(stop_outcome, Exception):
                            raise stop_outcome
                        return stop_outcome
                    state["run_id"] = f"run-{len(actions)}"
                    state["status"] = "live"
                    state["started"] = time.time()
                    return True

                def host_state(_host_id):
                    return {
                        "run_id": state["run_id"],
                        "status": state["status"],
                        "run_started_at": state["started"],
                        "clocks": {"locked": True},
                        "source": "sim",
                        "gpu": "fake",
                        "graphics_enabled": False,
                    }

                def read_records(_host_id, **_kwargs):
                    base = 1_000_000_000_000
                    records = []
                    for index in range(100):
                        t1 = base + index * 1_000_000
                        tf = t1 + 400_000
                        t2 = tf + 700_000
                        records.append((index, t1 - 200_000, t1, tf, t2, 0, 0, 0,
                                        75_000))
                    return records

                bench = B.Bench(
                    launch,
                    host_state,
                    store,
                    quiet=(lambda _host_id: True, lambda _host_id: None),
                    read_records=read_records,
                )
                bench.register(1, {"kernel": "roi"}, "captured row", samples=100)

                save_states = []
                original_save = bench._save

                def tracked_save():
                    if bench.run:
                        save_states.append((bench.run.get("phase"), bench.run.get("active")))
                    original_save()

                bench._save = tracked_save
                ok, error = bench.start([1])
                self.assertTrue(ok, error)
                self.assertTrue(wait_until(lambda: not bench.run["active"]), bench.run)

                self.assertEqual("failed", bench.run["phase"])
                self.assertIn("final device stop failed", bench.run["message"])
                self.assertEqual(1, len(bench.results), bench.results)
                self.assertFalse(bench.results[0].get("aborted"), bench.results[0])
                self.assertEqual("stop", actions[-1])
                # The final durable save sees the failed state while the run is still active;
                # inactive is published only after teardown and persistence are complete.
                self.assertEqual(("failed", True), save_states[-1])

                durable = json.loads((pathlib.Path(store) / "state.json").read_text())
                self.assertEqual(1, len(durable["results"]), durable)


if __name__ == "__main__":
    unittest.main(verbosity=2)
