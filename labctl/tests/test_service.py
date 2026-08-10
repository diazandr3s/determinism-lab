from __future__ import annotations

import subprocess
import unittest
from unittest import mock

from labctl.service import DeviceService


class DeviceServiceTest(unittest.TestCase):
    def test_probe_returns_bounded_facts_and_identity(self):
        fingerprint = "a" * 64
        completed = subprocess.CompletedProcess(
            ["ssh"], 0,
            stdout=(
                "compatible=nvidia,test\n"
                "product=Test Device\n"
                "model=Test Model\n"
                "gpus=Test GPU\n"
                f"target_fingerprint_sha256={fingerprint}\n"
                "ignored=not part of the contract\n"
            ),
            stderr="",
        )
        with mock.patch("labctl.service.subprocess.run", return_value=completed) as run:
            result = DeviceService.probe("user@test-host", lambda target, *args: ["ssh", *args, target])
        self.assertTrue(result["ok"])
        self.assertEqual(result["target_fingerprint_sha256"], fingerprint)
        self.assertNotIn("ignored", result["facts"])
        command = run.call_args.args[0]
        self.assertEqual(command[-2], "user@test-host")
        self.assertIn("target_fingerprint_sha256", command[-1])

    def test_probe_never_runs_an_invalid_target(self):
        with mock.patch("labctl.service.subprocess.run") as run:
            result = DeviceService.probe("-oProxyCommand=bad", lambda *_args: ["ssh"])
        self.assertFalse(result["ok"])
        self.assertFalse(result["reachable"])
        run.assert_not_called()

    def test_probe_requires_successful_ssh_and_valid_fingerprint(self):
        cases = [
            subprocess.CompletedProcess(["ssh"], 255, stdout="", stderr="permission denied"),
            subprocess.CompletedProcess(["ssh"], 0, stdout="product=Device\n", stderr=""),
        ]
        for completed in cases:
            with self.subTest(returncode=completed.returncode), mock.patch(
                    "labctl.service.subprocess.run", return_value=completed):
                result = DeviceService.probe("target", lambda target, *args: ["ssh", *args, target])
                self.assertFalse(result["ok"])

    def test_guidance_is_short_and_source_specific(self):
        guidance = DeviceService.guidance("target", "My Device", "v4l2")
        self.assertIn("Onboard my device at target", guidance["agent_prompt"])
        self.assertIn("using v4l2", guidance["agent_prompt"])
        self.assertIn("--source v4l2", guidance["manual_command"])


if __name__ == "__main__":
    unittest.main()
