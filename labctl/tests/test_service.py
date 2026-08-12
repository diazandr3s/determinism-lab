from __future__ import annotations

import subprocess
import unittest
from unittest import mock

from labctl.errors import ValidationError
from labctl.service import (
    DeviceService, parse_runtime_integrity, runtime_integrity_command,
)


class DeviceServiceTest(unittest.TestCase):
    @staticmethod
    def _readiness():
        return {
            "deployment_identity": {"content_manifest_sha256": "a" * 64},
            "image_identity": {"image_id": "sha256:" + "b" * 64},
            "application_identities": {
                "single_process": "c" * 64, "distributed": "d" * 64,
            },
            "engine_identities": {
                model: {
                    "path": f"/work/models/da3_{model}_gb10.engine",
                    "engine_sha256": digest * 64,
                }
                for model, digest in (("DA3-SMALL", "e"), ("DA3-BASE", "f"))
            },
        }

    def test_runtime_integrity_contract_checks_all_pinned_artifacts(self):
        command = runtime_integrity_command(self._readiness())
        self.assertIn("docker image inspect", command)
        self.assertIn("critical_path_distributed", command)
        self.assertIn("da3_DA3-BASE_gb10.engine", command)
        output = "\n".join(
            f"labctl_runtime_{component}=ready" for component in (
                "deployment", "image", "application_single", "application_distributed",
                "engine_small", "engine_base",
            )
        )
        self.assertTrue(parse_runtime_integrity(output)["ok"])
        broken = output.replace("labctl_runtime_image=ready", "labctl_runtime_image=missing")
        parsed = parse_runtime_integrity(broken)
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["issues"], [{"component": "image", "status": "missing"}])

    def test_runtime_integrity_rejects_incomplete_readiness_or_evidence(self):
        with self.assertRaises(ValidationError):
            runtime_integrity_command({})
        with self.assertRaises(ValidationError):
            parse_runtime_integrity("labctl_runtime_image=ready\n")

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
