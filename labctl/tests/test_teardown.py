from __future__ import annotations

import unittest

from labctl.errors import ValidationError
from labctl.ssh import CompletedRemote
from labctl.teardown import teardown_target


FINGERPRINT = "9" * 64
IMAGE_ID = "sha256:" + "c" * 64


class RecordingSSH:
    def __init__(self):
        self.calls = []

    def run(self, target, command, **kwargs):
        self.calls.append((target, command, kwargs))
        if len(self.calls) == 1:
            return CompletedRemote(
                0,
                "root_bytes=100\nresults_bytes=20\nbuild_bytes=30\n"
                "model_bytes=40\nclock_service=enabled\nimage=" + IMAGE_ID + "\n",
                "",
            )
        return CompletedRemote(0, "preserved_results=/home/user/result-archive\n", "")


def host(*, image_id=IMAGE_ID, fingerprint=FINGERPRINT):
    return {
        "device_uuid": "device-fixture",
        "target_fingerprint_sha256": fingerprint,
        "readiness": {"image_identity": {"image_id": image_id}},
    }


class TeardownContractTest(unittest.TestCase):
    def test_preview_is_inventory_only_and_names_exact_actions(self):
        ssh = RecordingSSH()
        result = teardown_target(
            ssh, "fixture", host(), apply=False,
            remove_builds=True, remove_engines=False, remove_image=True,
            remove_clock_service=False, remove_deployment=False, approve_sudo=False,
        )
        self.assertFalse(result["applied"])
        self.assertEqual(len(ssh.calls), 1)
        command = ssh.calls[0][1]
        self.assertIn(".labctl-root-owner", command)
        self.assertIn("wc -l", command)
        self.assertIn("docker image inspect", command)
        self.assertNotIn("run_app.sh\" stop", command)
        self.assertTrue(any("build artifacts" in action for action in result["actions"]))
        self.assertTrue(any(IMAGE_ID in action for action in result["actions"]))

    def test_apply_preserves_results_and_uses_bounded_owned_targets(self):
        ssh = RecordingSSH()
        result = teardown_target(
            ssh, "fixture", host(), apply=True,
            remove_builds=True, remove_engines=True, remove_image=True,
            remove_clock_service=True, remove_deployment=True, approve_sudo=True,
        )
        self.assertTrue(result["applied"])
        self.assertEqual(len(ssh.calls), 2)
        command = ssh.calls[1][1]
        self.assertIn("TARGET_FINGERPRINT_SHA256=" + FINGERPRINT, command)
        self.assertIn('run_app.sh\" stop', command)
        self.assertIn('find "$HOME/determinism-lab/build" -mindepth 1 -delete', command)
        self.assertIn('find "$HOME/determinism-lab/models" -mindepth 1 -delete', command)
        self.assertIn("docker image rm " + IMAGE_ID, command)
        self.assertIn("actual_uuid=$(nvidia-smi", command)
        self.assertIn('test ! -L "$HOME/determinism-lab/results"', command)
        self.assertIn('find "$HOME/determinism-lab" -xdev -depth -delete', command)
        self.assertNotIn("docker system prune", command)
        self.assertNotIn("rm -rf", command)

    def test_missing_immutable_identity_or_sudo_approval_fails_before_mutation(self):
        with self.assertRaisesRegex(ValidationError, "immutable lab image ID"):
            teardown_target(
                RecordingSSH(), "fixture", host(image_id="latest"), apply=False,
                remove_builds=False, remove_engines=False, remove_image=True,
                remove_clock_service=False, remove_deployment=False, approve_sudo=False,
            )
        ssh = RecordingSSH()
        with self.assertRaisesRegex(ValidationError, "requires --approve-sudo"):
            teardown_target(
                ssh, "fixture", host(), apply=True,
                remove_builds=False, remove_engines=False, remove_image=False,
                remove_clock_service=True, remove_deployment=False, approve_sudo=False,
            )
        self.assertEqual(len(ssh.calls), 1, "sudo refusal must happen after preview, before mutation")

    def test_missing_onboarding_fingerprint_fails_closed(self):
        ssh = RecordingSSH()
        with self.assertRaisesRegex(ValidationError, "onboarding fingerprint"):
            teardown_target(
                ssh, "fixture", host(fingerprint=""), apply=False,
                remove_builds=False, remove_engines=False, remove_image=False,
                remove_clock_service=False, remove_deployment=False, approve_sudo=False,
            )
        self.assertEqual(ssh.calls, [])


if __name__ == "__main__":
    unittest.main()
