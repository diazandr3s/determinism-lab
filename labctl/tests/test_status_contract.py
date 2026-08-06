"""Fail-closed regressions for the agent-facing benchmark status contract."""

from __future__ import annotations

import unittest
from unittest import mock

from labctl.api import DashboardClient
from labctl.errors import LabctlError


def _status(*, active: bool, phase: str, run: bool = True):
    details = None
    if run:
        details = {
            "active": active,
            "phase": phase,
            "current_host_id": 1,
            "point": "baseline",
            "repeat": 1,
            "total_points": 1,
            "completed_points": 1,
            "scope_completed_points": 1,
            "captured": 2_000,
            "target": 2_000,
            "started_at": 123.0,
            "message": "",
        }
    return {
        "ok": True,
        "schema": "determinism-lab/benchmark-status/v1",
        "host_id": None,
        "active": active,
        "phase": phase,
        "run": details,
        "graphics": None,
        "queue": {"experiments": 0, "planned_points": 0},
        "results": {
            "total": 0,
            "comparison-grade": 0,
            "experimental": 0,
            "invalid": 0,
            "unknown": 0,
            "aborted": 0,
            "legacy_unverified": 0,
        },
    }


class BenchmarkStatusContractTests(unittest.TestCase):
    def test_unknown_and_nonterminal_inactive_run_phases_fail_closed(self):
        client = DashboardClient("http://127.0.0.1:8000")
        for phase, message in (
            ("unknown", "phase is invalid"),
            ("capturing", "inactive run phase is not terminal"),
        ):
            with self.subTest(phase=phase), self.assertRaisesRegex(LabctlError, message):
                client._validate_status_payload(
                    _status(active=False, phase=phase), None
                )

    def test_idle_is_valid_only_without_run_details(self):
        client = DashboardClient("http://127.0.0.1:8000")
        idle = _status(active=False, phase="idle", run=False)
        self.assertEqual(client._validate_status_payload(idle, None), idle)
        with self.assertRaisesRegex(LabctlError, "idle status must not include"):
            client._validate_status_payload(
                _status(active=False, phase="idle"), None
            )

    def test_wait_does_not_trust_a_nonterminal_inactive_adapter_result(self):
        client = DashboardClient("http://127.0.0.1:8000")
        malformed = _status(active=False, phase="capturing")
        with mock.patch.object(client, "benchmark_status", return_value=malformed), \
                self.assertRaisesRegex(LabctlError, "unsupported inactive phase"):
            client.benchmark_wait(timeout=10, poll=1)


if __name__ == "__main__":
    unittest.main()
