from __future__ import annotations

import sys
import time
import unittest
from unittest import mock

from labctl.errors import RemoteError
from labctl.ssh import OpenSSH, SSHOptions


class BoundedOpenSSHTests(unittest.TestCase):
    def run_local_child(self, source: str, **kwargs):
        argv = [sys.executable, "-c", source]
        with mock.patch.object(SSHOptions, "argv", return_value=argv):
            return OpenSSH().run("fixture", "ignored", **kwargs)

    def test_stalled_stdin_delivery_honors_command_deadline(self):
        started = time.monotonic()
        with self.assertRaisesRegex(RemoteError, "timed out"):
            self.run_local_child(
                "import time; time.sleep(3)",
                timeout=0.2,
                input_bytes=b"x" * (4 * 1024 * 1024),
                max_output_bytes=4096,
            )
        self.assertLess(time.monotonic() - started, 1.5)

    def test_threaded_stdin_delivery_preserves_normal_result(self):
        result = self.run_local_child(
            "import sys; data = sys.stdin.buffer.read(); "
            "sys.stdout.buffer.write(data.upper()); sys.stderr.write('diagnostic')",
            timeout=5,
            input_bytes=b"bounded input",
            max_output_bytes=4096,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "BOUNDED INPUT")
        self.assertEqual(result.stderr, "diagnostic")

    def test_each_output_stream_bound_still_terminates_a_noisy_child(self):
        for stream_name in ("stdout", "stderr"):
            with self.subTest(stream=stream_name):
                started = time.monotonic()
                with self.assertRaisesRegex(RemoteError, "output bound"):
                    self.run_local_child(
                        "import sys, time; "
                        f"stream = sys.{stream_name}.buffer; "
                        "stream.write(b'o' * (128 * 1024)); "
                        "stream.flush(); time.sleep(3)",
                        timeout=5,
                        max_output_bytes=1024,
                    )
                self.assertLess(time.monotonic() - started, 1.5)


if __name__ == "__main__":
    unittest.main()
