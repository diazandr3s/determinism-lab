from __future__ import annotations

import hashlib
import json
import os
import pathlib
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

from labctl import host_span
from labctl.custom_app import (
    MAX_CATALOG_BYTES, bind_target_app_identity, prepare_custom_run, remote_relative_path,
)
from labctl.cli import build_parser
from labctl.errors import ApprovalRequired, ValidationError
from labctl.registry import HostRegistry
from labctl.ssh import CompletedRemote, SSHOptions
from labctl.workflow import (
    LabWorkflow,
    _CUSTOM_APP_CONFIG_CLEANUP_BEFORE_EXEC,
    _CUSTOM_APP_CONFIG_CLEANUP_TRAPS,
    _CUSTOM_APP_SYMLINK_COMPONENT_GUARD,
)


ROOT = pathlib.Path(__file__).resolve().parents[2]


class CustomSSH:
    def __init__(self):
        self.options = SSHOptions()
        self.calls = []

    def run(self, target, command, **kwargs):
        self.calls.append((target, command, kwargs))
        if kwargs.get("input_bytes") is None:
            return CompletedRemote(0, json.dumps({
                "ok": True, "action": "inspect",
                "source_revision": "1" * 40, "source_dirty": False,
                "source_state_sha256": "2" * 64,
                "executable_sha256": "3" * 64,
            }) + "\n", "")
        run_id = "run_hostspan_20260807T120000Z_123456789abc_host1"
        response = {
            "ok": True,
            "action": "run",
            "artifact": f"/home/lab/determinism-lab/results/{run_id}.hspan",
            "sidecar": f"/home/lab/determinism-lab/results/{run_id}.json",
            "run_id": run_id,
            "application_id": "my-app",
            "qualification": {
                "status": "experimental", "reason": "fixture",
                "valid_records": 2, "invalid_records": 0, "dropped_records": 0,
            },
            "artifact_sha256": "4" * 64,
            "sidecar_sha256": "5" * 64,
        }
        return CompletedRemote(0, json.dumps(response) + "\n", "")


class CustomAppContractTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = pathlib.Path(self.temporary.name)
        (self.root / "catalog").mkdir()
        (self.root / "catalog/catalog.json").write_text(json.dumps({
            "applications": [{
                "id": "my-app", "label": "My App", "topology": "single-process",
                "runner_adapter": "host-span-artifact", "runtime_kind": "native",
                "binary": "my_app",
                "roles": ["measurement"], "source_ids": ["synthetic", "v4l2"],
                "workload_ids": ["off"], "metric_ids": ["capture-to-publish"],
                "required_capabilities": ["holoscan-sdk"],
                "smoke_scenarios": ["finite-host-span"],
            }],
        }) + "\n", encoding="utf-8")
        self.config = self.root / "run-config.json"
        self.config.write_text(json.dumps({
            "schema": "determinism-lab/host-span-run-config/v1",
            "application_id": "my-app",
            "approved_plan_sha256": "a" * 64,
            "producer_owner": "fixture owner",
            "instrumentation_control": "runtime-toggle",
            "spans": [{
                "id": "capture-to-publish", "wire_id": 71001,
                "label": "Capture to publish",
            }],
        }, sort_keys=True) + "\n", encoding="utf-8")
        self.config_sha = hashlib.sha256(self.config.read_bytes()).hexdigest()
        self.content_sha = "b" * 64
        self.registry = HostRegistry(self.root / "registry.json")
        host = self.registry.add(alias="device", name="Device", source="synthetic")
        self.registry.update(
            str(host["device_uuid"]), target_fingerprint_sha256="c" * 64,
        )
        self.registry.mutate_readiness(
            str(host["device_uuid"]),
            lambda readiness: readiness.update({
                "deployment": "ready",
                "deployment_identity": {"content_manifest_sha256": self.content_sha},
                "selected_source": "synthetic",
                "source_evidence": {"synthetic": {"smoke_status": "ready"}},
            }),
        )
        self.host = self.registry.resolve("device")

    def prepare(self, **overrides):
        values = {
            "repo": self.root,
            "target": "device",
            "host": self.host,
            "config_path": self.config,
            "expected_config_sha256": self.config_sha,
            "remote_workspace": "apps/my-app",
            "executable": "build/my-app",
            "source": "synthetic",
            "samples": 2,
            "sample_start": 10,
            "timeout": 30,
            "arguments": ["--input", "fixture data"],
            "local_content_manifest_sha256": self.content_sha,
        }
        values.update(overrides)
        return prepare_custom_run(**values)

    def bind(self, prepared=None, **identity):
        values = {
            "source_revision": "1" * 40, "source_dirty": False,
            "source_state_sha256": "2" * 64, "executable_sha256": "3" * 64,
        }
        values.update(identity)
        return bind_target_app_identity(prepared or self.prepare(), values)

    def test_preview_binds_target_identity_and_discloses_typed_argv(self):
        prepared = self.bind()
        preview = prepared.preview()
        self.assertRegex(preview["request_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(preview["argument_count"], 2)
        self.assertEqual(preview["arguments"], ["--input", "fixture data"])
        self.assertEqual(preview["source_revision"], "1" * 40)
        changed = self.bind(self.prepare(arguments=["--input", "other data"]))
        self.assertNotEqual(prepared.request_sha256, changed.request_sha256)
        changed_executable = self.bind(executable_sha256="9" * 64)
        self.assertNotEqual(prepared.request_sha256, changed_executable.request_sha256)
        takeover = self.bind(self.prepare(approve_unmarked_takeover=True))
        self.assertNotEqual(prepared.request_sha256, takeover.request_sha256)

    def test_cli_keeps_controller_options_and_post_marker_app_argv_separate(self):
        parsed = build_parser().parse_args([
            "custom-app", "run", "device", "--config", str(self.config),
            "--config-sha256", self.config_sha,
            "--remote-workspace", "apps/my-app", "--executable", "build/my-app",
            "--samples", "2", "--", "--input", "fixture data",
        ])
        self.assertEqual(parsed.host, "device")
        self.assertEqual(parsed.arguments, ["--input", "fixture data"])
        self.assertEqual(parsed.samples, 2)

    def test_config_and_catalog_are_exact_approval_inputs(self):
        with self.assertRaisesRegex(ValidationError, "exact SHA-256"):
            self.prepare(expected_config_sha256="d" * 64)
        catalog = json.loads((self.root / "catalog/catalog.json").read_text())
        catalog["applications"][0]["metric_ids"] = ["wrong"]
        (self.root / "catalog/catalog.json").write_text(json.dumps(catalog))
        with self.assertRaisesRegex(ValidationError, "metric_ids"):
            self.prepare()

    def test_catalog_snapshot_is_bounded_and_preserves_duplicate_key_rejection(self):
        catalog = self.root / "catalog/catalog.json"
        catalog.write_bytes(b" " * (MAX_CATALOG_BYTES + 1))
        with self.assertRaisesRegex(ValidationError, "regular file between"):
            self.prepare()

        catalog.write_bytes(b'{"applications":[],"applications":[]}\n')
        with self.assertRaisesRegex(ValidationError, "duplicate JSON key"):
            self.prepare()

    def test_catalog_snapshot_rejects_symlink(self):
        catalog = self.root / "catalog/catalog.json"
        target = self.root / "catalog/actual-catalog.json"
        target.write_bytes(catalog.read_bytes())
        catalog.unlink()
        try:
            catalog.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        with self.assertRaisesRegex(ValidationError, "regular file"):
            self.prepare()

    def test_catalog_snapshot_rejects_fifo_without_blocking(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("FIFOs are unavailable")
        catalog = self.root / "catalog/catalog.json"
        catalog.unlink()
        try:
            os.mkfifo(catalog)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"FIFOs are unavailable: {exc}")
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import pathlib, sys\n"
                    "from labctl.custom_app import _catalog_snapshot\n"
                    "from labctl.errors import ValidationError\n"
                    "try:\n"
                    "    _catalog_snapshot(pathlib.Path(sys.argv[1]))\n"
                    "except ValidationError as exc:\n"
                    "    print(exc)\n"
                    "    raise SystemExit(0)\n"
                    "raise SystemExit(3)\n"
                ),
                str(catalog),
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertIn("regular file", probe.stdout)

    def test_remote_paths_and_argument_controls_fail_closed(self):
        for value in (
            "/tmp/app", "../app", "~/apps/app", "apps//app", "apps/./app", "apps\napp",
            "apps/\u202ereversed",
        ):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                remote_relative_path(value, label="workspace")
        with self.assertRaisesRegex(ValidationError, "control"):
            self.prepare(arguments=["line\nbreak"])

    def test_phase_one_typed_custom_run_rejects_physical_sources(self):
        with self.assertRaisesRegex(ValidationError, "synthetic input only"):
            self.prepare(source="v4l2")

    def test_preview_rejects_dashboard_incompatible_record_capacity(self):
        spans = json.loads(self.config.read_text())["spans"]
        spans.extend({"id": f"span-{index}", "wire_id": 72000 + index,
                      "label": f"Span {index}"} for index in range(1, 64))
        config = json.loads(self.config.read_text())
        config["spans"] = spans
        self.config.write_text(json.dumps(config, sort_keys=True) + "\n")
        self.config_sha = hashlib.sha256(self.config.read_bytes()).hexdigest()
        catalog = json.loads((self.root / "catalog/catalog.json").read_text())
        catalog["applications"][0]["metric_ids"] = [row["id"] for row in spans]
        (self.root / "catalog/catalog.json").write_text(json.dumps(catalog) + "\n")
        with self.assertRaisesRegex(ValidationError, "dashboard pilot record limit"):
            self.prepare(samples=host_span.PILOT_MAX_RECORDS // len(spans) + 1)

    def test_workflow_requires_exact_digest_and_streams_only_config_bytes(self):
        prepared = self.prepare()
        ssh = CustomSSH()
        workflow = LabWorkflow(self.root, ssh, self.registry)
        dry_run = workflow.run_custom_app("device", prepared=prepared, apply=False)
        self.assertFalse(dry_run["applied"])
        self.assertEqual(len(ssh.calls), 1)
        self.assertNotIn("input_bytes", ssh.calls[-1][2])
        inspect_command = ssh.calls[-1][1]
        self.assertIn("reject_symlink_components", inspect_command)
        self.assertIn(
            'reject_symlink_components "$resolved_home" "$workspace_relative" '
            '"custom workspace"',
            inspect_command,
        )
        self.assertIn(
            'reject_symlink_components "$workspace" "$executable_relative" '
            '"custom executable"',
            inspect_command,
        )
        self.assertIn(
            'require_owned_safe_directory "$resolved_home" "target home"',
            inspect_command,
        )
        self.assertIn(
            'require_owned_safe_directory_path "$resolved_home" "$workspace_relative" '
            '"custom workspace"',
            inspect_command,
        )
        self.assertIn(
            'require_owned_safe_parent_path "$workspace" "$executable_relative" '
            '"custom executable"',
            inspect_command,
        )
        with self.assertRaises(ApprovalRequired):
            workflow.run_custom_app(
                "device", prepared=prepared, apply=True,
                approve_request_sha256="f" * 64,
            )
        result = workflow.run_custom_app(
            "device", prepared=prepared, apply=True,
            approve_request_sha256=dry_run["request_sha256"],
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["applied"])
        self.assertEqual(ssh.calls[-1][2]["input_bytes"], self.config.read_bytes())
        command = ssh.calls[-1][1]
        self.assertIn("with_target_lock.sh", command)
        self.assertIn("run_instrumented_app.py", command)
        self.assertIn("run_app.sh", command)
        self.assertIn(self.content_sha, command)
        self.assertIn(self.config_sha, command)
        self.assertIn('executable "$resolved_executable"', command)
        self.assertNotIn("install -d", command)
        self.assertLess(
            command.index("with_target_lock.sh"),
            command.index("sha256sum -c .labctl-manifest.sha256"),
        )
        self.assertEqual(command.count("sha256sum -c .labctl-manifest.sha256"), 1)
        self.assertIn("handle_config_signal 143", command)
        self.assertLess(
            command.index("trap cleanup_incoming_config EXIT"),
            command.index('incoming=$(mktemp "$config_dir/.incoming.XXXXXX")'),
        )
        self.assertLess(
            command.index("cleanup_incoming_config\nincoming="),
            command.index("run_app.sh"),
        )
        self.assertEqual(result["artifact_sha256"], "4" * 64)
        self.assertEqual(result["sidecar_sha256"], "5" * 64)

    def test_remote_component_guard_rejects_workspace_and_executable_symlinks(self):
        if shutil.which("bash") is None:
            self.skipTest("bash is unavailable")
        home = self.root / "home"
        workspace = home / "apps/my-app"
        executable_directory = workspace / "build"
        executable_directory.mkdir(parents=True)

        def guard(base: pathlib.Path, relative: str, label: str):
            environment = os.environ.copy()
            environment.update({
                "GUARD_BASE": str(base), "GUARD_RELATIVE": relative,
                "GUARD_LABEL": label,
            })
            return subprocess.run(
                ["bash", "-c", (
                    "set -Eeuo pipefail\n"
                    + _CUSTOM_APP_SYMLINK_COMPONENT_GUARD
                    + 'reject_symlink_components "$GUARD_BASE" '
                    '"$GUARD_RELATIVE" "$GUARD_LABEL"\n'
                )],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

        self.assertEqual(guard(home, "apps/my-app", "custom workspace").returncode, 0)
        workspace_alias = home / "workspace-alias"
        executable_alias = workspace / "build-alias"
        try:
            workspace_alias.symlink_to(home / "apps", target_is_directory=True)
            executable_alias.symlink_to(executable_directory, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")

        workspace_result = guard(
            home, "workspace-alias/my-app", "custom workspace",
        )
        self.assertEqual(workspace_result.returncode, 2)
        self.assertIn("custom workspace path contains a symlink component", workspace_result.stderr)
        executable_result = guard(
            workspace, "build-alias/my-app", "custom executable",
        )
        self.assertEqual(executable_result.returncode, 2)
        self.assertIn(
            "custom executable path contains a symlink component", executable_result.stderr,
        )

    def test_remote_component_guard_rejects_writable_workspace_and_executable_ancestors(self):
        if shutil.which("bash") is None:
            self.skipTest("bash is unavailable")
        guard_root = self.root / "directory-guard"
        home = guard_root / "home"
        workspace = home / "apps/my-app"
        build = workspace / "build/release"
        build.mkdir(parents=True)
        # The guard under test refuses a group/world-writable ancestor, so every level this
        # fixture creates states its mode instead of inheriting the developer's umask.
        for level in (guard_root, home, home / "apps", workspace, workspace / "build", build):
            level.chmod(0o755)
        stat_shim_dir = guard_root / "bin"
        stat_shim_dir.mkdir()
        stat_shim = stat_shim_dir / "stat"
        stat_shim.write_text(
            "#!/usr/bin/env python3\n"
            "import os, pathlib, stat, sys\n"
            "info = os.stat(pathlib.Path(sys.argv[-1]))\n"
            "if sys.argv[-2] == '%u':\n"
            "    value = info.st_uid\n"
            "    if os.environ.get('FORCE_WRONG_OWNER') == sys.argv[-1]:\n"
            "        value += 1\n"
            "    print(value)\n"
            "elif sys.argv[-2] == '%a':\n"
            "    print(format(stat.S_IMODE(info.st_mode), 'o'))\n"
            "else:\n"
            "    raise SystemExit(2)\n",
            encoding="utf-8",
        )
        stat_shim.chmod(0o755)

        def guard(body: str, *, wrong_owner: pathlib.Path | None = None):
            environment = os.environ.copy()
            environment["PATH"] = str(stat_shim_dir) + os.pathsep + environment["PATH"]
            environment.update({"GUARD_HOME": str(home), "GUARD_WORKSPACE": str(workspace)})
            if wrong_owner is not None:
                environment["FORCE_WRONG_OWNER"] = str(wrong_owner)
            return subprocess.run(
                [
                    "bash", "-c",
                    "set -Eeuo pipefail\n" + _CUSTOM_APP_SYMLINK_COMPONENT_GUARD + body,
                ],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

        safe = guard(
            'require_owned_safe_directory "$GUARD_HOME" "target home"\n'
            'require_owned_safe_directory_path "$GUARD_HOME" "apps/my-app" '
            '"custom workspace"\n'
            'require_owned_safe_parent_path "$GUARD_WORKSPACE" "build/release/app" '
            '"custom executable"\n'
        )
        self.assertEqual(safe.returncode, 0, safe.stderr)

        apps = home / "apps"
        apps.chmod(0o777)
        writable_workspace_parent = guard(
            'require_owned_safe_directory_path "$GUARD_HOME" "apps/my-app" '
            '"custom workspace"\n'
        )
        self.assertEqual(writable_workspace_parent.returncode, 2)
        self.assertIn("group/world writable", writable_workspace_parent.stderr)
        apps.chmod(0o755)

        build.chmod(0o777)
        writable_executable_parent = guard(
            'require_owned_safe_parent_path "$GUARD_WORKSPACE" "build/release/app" '
            '"custom executable"\n'
        )
        self.assertEqual(writable_executable_parent.returncode, 2)
        self.assertIn("group/world writable", writable_executable_parent.stderr)
        build.chmod(0o755)

        wrong_owner = guard(
            'require_owned_safe_directory_path "$GUARD_HOME" "apps/my-app" '
            '"custom workspace"\n',
            wrong_owner=apps,
        )
        self.assertEqual(wrong_owner.returncode, 2)
        self.assertIn("not owned by the target user", wrong_owner.stderr)

    def test_config_cleanup_traps_are_signal_equivalent_and_repeat_safe(self):
        if shutil.which("bash") is None:
            self.skipTest("bash is unavailable")
        incoming = self.root / "incoming-config"
        environment = os.environ.copy()
        environment["INCOMING_PATH"] = str(incoming)
        signal_result = subprocess.run(
            [
                "bash", "-c",
                (
                    "set -Eeuo pipefail\n"
                    'incoming="$INCOMING_PATH"\n'
                    'printf data > "$incoming"\n'
                    + _CUSTOM_APP_CONFIG_CLEANUP_TRAPS
                    + "kill -TERM $$\n"
                    + "exit 99\n"
                ),
            ],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
        )
        self.assertEqual(signal_result.returncode, 143, signal_result.stderr)
        self.assertFalse(incoming.exists())

        for _ in range(2):
            success = subprocess.run(
                [
                    "bash", "-c",
                    (
                        "set -Eeuo pipefail\n"
                        'incoming="$INCOMING_PATH"\n'
                        'printf data > "$incoming"\n'
                        + _CUSTOM_APP_CONFIG_CLEANUP_TRAPS
                        + _CUSTOM_APP_CONFIG_CLEANUP_BEFORE_EXEC
                        + '[ ! -e "$INCOMING_PATH" ]\n'
                    ),
                ],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
            self.assertEqual(success.returncode, 0, success.stderr)
            self.assertFalse(incoming.exists())

        # Cleanup happens before the reference-app stop.  Signal traps must remain active in
        # that window so cancellation cannot fall through and launch the custom application.
        blocking = subprocess.Popen(
            [
                "bash", "-c",
                (
                    "set -Eeuo pipefail\n"
                    'incoming="$INCOMING_PATH"\n'
                    'printf data > "$incoming"\n'
                    + _CUSTOM_APP_CONFIG_CLEANUP_TRAPS
                    + _CUSTOM_APP_CONFIG_CLEANUP_BEFORE_EXEC
                    + 'printf ready > "$READY_PATH"\n'
                    + "while :; do sleep 1; done\n"
                    + 'printf launched > "$LAUNCHED_PATH"\n'
                ),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={
                **environment,
                "READY_PATH": str(self.root / "cleanup-ready"),
                "LAUNCHED_PATH": str(self.root / "cleanup-launched"),
            },
        )
        ready = self.root / "cleanup-ready"
        deadline = time.monotonic() + 3
        while not ready.exists() and blocking.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(ready.exists(), "cleanup-window fixture did not become ready")
        blocking.send_signal(signal.SIGTERM)
        _stdout, stderr = blocking.communicate(timeout=3)
        self.assertEqual(blocking.returncode, 143, stderr)
        self.assertFalse((self.root / "cleanup-launched").exists())
        self.assertFalse(incoming.exists())

    def test_target_lock_explicitly_preserves_streamed_stdin_for_background_child(self):
        script = ROOT / "scripts/with_target_lock.sh"
        source = script.read_text(encoding="utf-8")
        self.assertIn('"$@" <&0 &', source)
        if os.name == "nt" or not pathlib.Path("/proc/self/fd").is_dir():
            self.skipTest("target lock runtime contract requires Linux /proc")
        if shutil.which("bash") is None or shutil.which("flock") is None:
            self.skipTest("target lock runtime contract requires bash and flock")
        probe = subprocess.run(
            ["stat", "-c", "%a", str(self.root)],
            check=False, capture_output=True, text=True,
        )
        if probe.returncode != 0:
            self.skipTest("target lock runtime contract requires GNU stat")

        home = self.root / "target-home"
        target = home / "determinism-lab"
        target.mkdir(parents=True)
        home.chmod(0o755)
        target.chmod(0o755)
        captured = self.root / "captured-config"
        payload = b"exact streamed config bytes\n"
        result = subprocess.run(
            [
                "bash", str(script), "bash", "-c", 'cat > "$1"', "fixture",
                str(captured),
            ],
            input=payload,
            check=False,
            capture_output=True,
            env={**os.environ, "HOME": str(home)},
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertEqual(captured.read_bytes(), payload)

    def test_dirty_target_identity_is_not_approvable(self):
        with self.assertRaisesRegex(ValidationError, "clean and committed"):
            self.bind(source_dirty=True)


if __name__ == "__main__":
    unittest.main()
