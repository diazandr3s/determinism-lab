from __future__ import annotations

import copy
import hashlib
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

from labctl import host_span
from labctl import host_span_artifact as artifact_module
from labctl.host_span_artifact import (
    HostSpanArtifactError,
    MAX_CAPTURED_OUTPUT_BYTES,
    _bounded_process,
    _executable_file,
    config_from_plan,
    load_config,
    load_manifest,
    run_instrumented,
    validate_manifest,
    verify_artifact_bytes,
    write_config,
)
from scripts.run_instrumented_app import _git_bytes, _git_identity


ROOT = pathlib.Path(__file__).resolve().parents[2]
PLAN = ROOT / "labctl/tests/fixtures/instrumentation_plan_valid.json"
FIXTURE = ROOT / "labctl/tests/fixtures/host_span_instrumented_app.py"
SCRIPT = ROOT / "scripts/run_instrumented_app.py"


def make_workspace(path: pathlib.Path) -> pathlib.Path:
    """Create a fixture workspace with the mode the runner requires of a real one.

    The runner refuses a group/world-writable workspace, so a fixture left at the mode the
    developer's umask happens to produce would fail that unrelated guard.
    """
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o755)
    return path


class HostSpanArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = pathlib.Path(self.temporary.name)
        self.config = self.directory / "run-config.json"
        write_config(PLAN, self.config, workspace=ROOT)
        self.config_sha256 = __import__("hashlib").sha256(self.config.read_bytes()).hexdigest()
        self.device_uuid = str(uuid.uuid4())
        self.run_binding = {
            "approval_request_sha256": "c" * 64,
            "source_binding_sha256": "d" * 64,
            "runtime_kind": "native",
            "runtime_image_id": None,
            "expected_executable_sha256": hashlib.sha256(
                pathlib.Path(sys.executable).resolve().read_bytes()
            ).hexdigest(),
        }

    def tearDown(self):
        self.temporary.cleanup()

    def test_executable_path_names_and_platform_symlinks_resolve_to_exact_file(self):
        resolved = _executable_file(pathlib.Path(sys.executable).name)
        self.assertTrue(resolved.is_file())
        self.assertFalse(resolved.is_symlink())
        self.assertEqual(resolved, pathlib.Path(sys.executable).resolve())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO paths are POSIX-specific")
    def test_json_and_artifact_readers_reject_fifo_paths_without_waiting_for_a_writer(self):
        fifo = self.directory / "untrusted-input"
        os.mkfifo(fifo)
        started = time.monotonic()
        with self.assertRaisesRegex(HostSpanArtifactError, "regular file"):
            load_config(fifo)
        with self.assertRaisesRegex(host_span.HostSpanError, "regular file"):
            host_span.decode_file(fifo)
        self.assertLess(time.monotonic() - started, 1.0)

    def test_source_state_digest_detects_changes_to_an_already_dirty_file(self):
        workspace = make_workspace(self.directory / "dirty-workspace")
        source = workspace / "app.py"
        source.write_text("value = 1\n", encoding="utf-8")
        commands = (
            ("init", "-q"),
            ("config", "user.email", "host-span-tests@example.invalid"),
            ("config", "user.name", "Host Span Tests"),
            ("add", "."),
            ("-c", "commit.gpgsign=false", "commit", "-qm", "fixture"),
        )
        for command in commands:
            result = subprocess.run(
                ["git", "-C", str(workspace), *command],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        source.write_text("value = 2\n", encoding="utf-8")
        first_revision, first_dirty, first_state = _git_identity(str(workspace))
        source.write_text("value = 3\n", encoding="utf-8")
        second_revision, second_dirty, second_state = _git_identity(str(workspace))
        self.assertEqual(first_revision, second_revision)
        self.assertTrue(first_dirty and second_dirty)
        self.assertNotEqual(first_state, second_state)

    @unittest.skipUnless(os.name != "nt", "fake PATH executable is POSIX-specific")
    def test_git_evidence_output_is_stopped_at_the_declared_io_bound(self):
        fake_git = self.directory / "git"
        fake_git.write_text(
            "#!/bin/sh\nexec " + __import__("shlex").quote(sys.executable)
            + " -c 'import sys; sys.stdout.buffer.write(b\"x\" * "
            + "(4 * 1024 * 1024 + 1))'\n",
            encoding="utf-8",
        )
        fake_git.chmod(0o755)
        environment = {"PATH": str(self.directory) + os.pathsep + os.environ.get("PATH", "")}
        with mock.patch.dict(os.environ, environment, clear=True), self.assertRaisesRegex(
                HostSpanArtifactError, "4 MiB evidence bound"):
            _git_bytes(self.directory, ["status"], "test output")

    def run_fixture(self, mode="valid"):
        return run_instrumented(
            config_path=self.config,
            executable=sys.executable,
            arguments=[str(FIXTURE), mode],
            results_dir=self.directory,
            host_id=7,
            device_uuid=self.device_uuid,
            effective_source="synthetic",
            expected_samples=3,
            sample_start=10,
            source_revision="a" * 40,
            source_dirty=False,
            source_state_sha256="b" * 64,
            timeout=30,
            expected_config_sha256=self.config_sha256,
            **self.run_binding,
        )

    def test_valid_run_round_trips_manifest_artifact_and_exact_samples(self):
        manifest, artifact, sidecar, rc, _stdout, _stderr = self.run_fixture()
        self.assertEqual(rc, 0)
        self.assertEqual(manifest["qualification"]["status"], "experimental")
        self.assertEqual(manifest["record_count"], 3)
        self.assertTrue(artifact.is_file() and sidecar.is_file())
        loaded = load_manifest(
            sidecar, expected_host_id=7, expected_device_uuid=self.device_uuid)
        verified, records = verify_artifact_bytes(
            loaded, artifact.read_bytes(), artifact_name=artifact.name,
            expected_host_id=7, expected_device_uuid=self.device_uuid,
        )
        self.assertEqual(verified["run_id"], artifact.stem)
        self.assertEqual([record.sample_id for record in records], [10, 11, 12])
        self.assertEqual([record.duration_ns for record in records], [250, 250, 250])

    def test_workspace_is_the_execution_directory_and_output_is_bounded(self):
        manifest, _artifact, _sidecar, rc, stdout, stderr = run_instrumented(
            config_path=self.config,
            executable=sys.executable,
            arguments=[str(FIXTURE), "cwd", str(self.directory)],
            results_dir=self.directory,
            host_id=7,
            device_uuid=self.device_uuid,
            effective_source="synthetic",
            expected_samples=3,
            sample_start=10,
            source_revision="a" * 40,
            source_dirty=False,
            source_state_sha256="b" * 64,
            timeout=30,
            working_directory=self.directory,
            expected_config_sha256=self.config_sha256,
            **self.run_binding,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(manifest["qualification"]["status"], "experimental")
        self.assertEqual((stdout, stderr), ("", ""))

        _manifest, _artifact, _sidecar, rc, stdout, stderr = self.run_fixture("noisy")
        self.assertEqual(rc, 0)
        self.assertLessEqual(len(stdout.encode("utf-8")), MAX_CAPTURED_OUTPUT_BYTES + 64)
        self.assertLessEqual(len(stderr.encode("utf-8")), MAX_CAPTURED_OUTPUT_BYTES + 64)
        self.assertTrue(stdout.startswith("[earlier output truncated]\n"))
        self.assertTrue(stderr.startswith("[earlier output truncated]\n"))

    @unittest.skipUnless(os.name != "nt", "POSIX process-group behavior")
    def test_timeout_sends_term_to_the_entire_child_process_group(self):
        marker = self.directory / "terminated.txt"
        helper = self.directory / "process-tree.py"
        helper.write_text(
            """import os, pathlib, signal, subprocess, sys, time
marker = pathlib.Path(sys.argv[1])
role = sys.argv[2] if len(sys.argv) > 2 else "parent"
def stopped(_signum, _frame):
    with marker.open("a", encoding="utf-8") as stream:
        stream.write(role + "\\n")
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stopped)
if role == "parent":
    subprocess.Popen([sys.executable, __file__, str(marker), "child"])
while True:
    time.sleep(0.05)
""",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(HostSpanArtifactError, "timed out after 1s"):
            _bounded_process(
                [sys.executable, str(helper), str(marker)],
                environment=os.environ,
                working_directory=self.directory,
                timeout=1,
            )
        self.assertEqual(set(marker.read_text(encoding="utf-8").splitlines()), {
            "parent", "child",
        })

    def test_cleanup_escalates_from_term_to_kill_with_fixed_deadlines(self):
        process = mock.Mock()
        with mock.patch.object(artifact_module, "_signal_child") as send, \
                mock.patch.object(
                    artifact_module, "_wait_for_child_cleanup", side_effect=(False, True)
                ) as wait:
            artifact_module._terminate_child(process)
        self.assertEqual(
            send.call_args_list,
            [mock.call(process, force=False), mock.call(process, force=True)],
        )
        self.assertEqual(wait.call_count, 2)
        for call in wait.call_args_list:
            self.assertGreater(call.kwargs["deadline"], time.monotonic() - 1)

    @unittest.skipUnless(os.name != "nt", "POSIX controller-signal behavior")
    def test_controller_sigterm_cleans_child_group_then_preserves_signal_exit(self):
        ready = self.directory / "ready"
        marker = self.directory / "controller-terminated.txt"
        child = self.directory / "signal-child.py"
        child.write_text(
            """import pathlib, signal, sys, time
ready, marker = map(pathlib.Path, sys.argv[1:])
def stopped(_signum, _frame):
    marker.write_text("term\\n", encoding="utf-8")
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stopped)
ready.write_text("ready\\n", encoding="utf-8")
while True:
    time.sleep(0.05)
""",
            encoding="utf-8",
        )
        controller = self.directory / "controller.py"
        controller.write_text(
            """import os, pathlib, sys
from labctl.host_span_artifact import _bounded_process
directory, child, ready, marker = sys.argv[1:]
_bounded_process(
    [sys.executable, child, ready, marker],
    environment=os.environ,
    working_directory=pathlib.Path(directory),
    timeout=30,
)
""",
            encoding="utf-8",
        )
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(ROOT) + os.pathsep + environment.get("PYTHONPATH", "")
        process = subprocess.Popen(
            [
                sys.executable, str(controller), str(self.directory), str(child),
                str(ready), str(marker),
            ],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 5
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists(), "instrumented child did not start")
        process.send_signal(signal.SIGTERM)
        _stdout, stderr = process.communicate(timeout=8)
        self.assertEqual(process.returncode, -signal.SIGTERM, stderr.decode(errors="replace"))
        self.assertEqual(marker.read_text(encoding="utf-8"), "term\n")

    def test_invalid_outcome_is_published_but_cannot_self_qualify(self):
        manifest, artifact, _sidecar, _rc, _stdout, _stderr = self.run_fixture("invalid")
        self.assertEqual(manifest["qualification"]["status"], "invalid")
        self.assertEqual(manifest["qualification"]["invalid_records"], 1)
        verify_artifact_bytes(manifest, artifact.read_bytes(), artifact_name=artifact.name)

        promoted = copy.deepcopy(manifest)
        promoted["qualification"]["status"] = "experimental"
        with self.assertRaisesRegex(HostSpanArtifactError, "does not match recomputed"):
            verify_artifact_bytes(promoted, artifact.read_bytes(), artifact_name=artifact.name)

    def test_hash_counts_identity_and_filename_tampering_fail_closed(self):
        manifest, artifact, _sidecar, _rc, _stdout, _stderr = self.run_fixture()
        cases = []
        changed = copy.deepcopy(manifest)
        changed["artifact_sha256"] = "0" * 64
        cases.append((changed, artifact.name, "SHA-256"))
        changed = copy.deepcopy(manifest)
        changed["qualification"]["valid_records"] -= 1
        changed["qualification"]["dropped_records"] += 1
        cases.append((changed, artifact.name, "outcome counts"))
        changed = copy.deepcopy(manifest)
        changed["device_uuid"] = str(uuid.uuid4())
        cases.append((changed, artifact.name, "another device"))
        cases.append((manifest, "run_wrong_host7.hspan", "filename"))
        for value, name, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(
                    HostSpanArtifactError, message):
                verify_artifact_bytes(
                    value, artifact.read_bytes(), artifact_name=name,
                    expected_device_uuid=self.device_uuid,
                )

    def test_config_and_sidecars_are_never_overwritten(self):
        with self.assertRaisesRegex(HostSpanArtifactError, "overwrite"):
            write_config(PLAN, self.config, workspace=ROOT)
        manifest, _artifact, sidecar, _rc, _stdout, _stderr = self.run_fixture()
        duplicate = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(validate_manifest(duplicate)["run_id"], manifest["run_id"])

    def test_run_requires_the_exact_prepare_digest(self):
        value = json.loads(self.config.read_text(encoding="utf-8"))
        value["producer_owner"] = "different but schema-valid producer"
        self.config.write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaisesRegex(HostSpanArtifactError, "exact SHA-256 returned by prepare"):
            self.run_fixture()

    def test_config_derivation_uses_one_validated_plan_snapshot(self):
        workspace = self.directory / "workspace"
        app = workspace / "instrumentation_app"
        shutil.copytree(ROOT / "labctl/tests/fixtures/instrumentation_app", app)
        value = json.loads(PLAN.read_text(encoding="utf-8"))
        value["application"]["root"] = "instrumentation_app"
        plan = workspace / "plan.json"
        original = (json.dumps(value, indent=2) + "\n").encode("utf-8")
        plan.parent.mkdir(parents=True, exist_ok=True)
        plan.write_bytes(original)

        import labctl.instrumentation_plan as plan_module
        reader = plan_module._read_text_file
        replaced = False

        def replace_after_read(path, *, maximum, label):
            nonlocal replaced
            raw, text = reader(path, maximum=maximum, label=label)
            if label == "plan file" and not replaced:
                changed = json.loads(text)
                changed["application"]["id"] = "replacement-id"
                pathlib.Path(path).write_text(json.dumps(changed), encoding="utf-8")
                replaced = True
            return raw, text

        with mock.patch.object(plan_module, "_read_text_file", side_effect=replace_after_read):
            config = config_from_plan(plan, workspace=workspace)
        self.assertEqual(config["application_id"], "instrumentation-fixture")
        self.assertEqual(config["approved_plan_sha256"], __import__("hashlib").sha256(original).hexdigest())

    def test_failed_provenance_check_never_publishes_a_sidecar(self):
        def reject():
            raise HostSpanArtifactError("source changed")

        with self.assertRaisesRegex(HostSpanArtifactError, "source changed"):
            run_instrumented(
                config_path=self.config,
                executable=sys.executable,
                arguments=[str(FIXTURE), "valid"],
                results_dir=self.directory,
                host_id=7,
                device_uuid=self.device_uuid,
                effective_source="synthetic",
                expected_samples=3,
                sample_start=10,
                source_revision="a" * 40,
                source_dirty=False,
                source_state_sha256="b" * 64,
                timeout=30,
                pre_publish_check=reject,
                expected_config_sha256=self.config_sha256,
                **self.run_binding,
            )
        self.assertEqual(list(self.directory.glob("run_hostspan_*.json")), [])
        self.assertEqual(len(list(self.directory.glob("run_hostspan_*.hspan"))), 1)

    def test_cli_prepare_and_run_are_cross_platform_argv_commands(self):
        prepared = self.directory / "cli-config.json"
        prepare = subprocess.run([
            sys.executable, str(SCRIPT), "prepare", "--workspace", str(ROOT),
            "--plan", str(PLAN), "--output", str(prepared),
        ], cwd=ROOT, check=False, capture_output=True, text=True)
        self.assertEqual(prepare.returncode, 0, prepare.stderr)
        self.assertTrue(json.loads(prepare.stdout)["ok"])
        prepared_sha256 = json.loads(prepare.stdout)["config_sha256"]

        workspace = make_workspace(self.directory / "cli-workspace")
        fixture = workspace / FIXTURE.name
        shutil.copy2(FIXTURE, fixture)
        for command in (
            ("init", "-q"),
            ("config", "user.email", "host-span-tests@example.invalid"),
            ("config", "user.name", "Host Span Tests"),
            ("add", "."),
            ("-c", "commit.gpgsign=false", "commit", "-qm", "fixture"),
        ):
            completed = subprocess.run(
                ["git", "-C", str(workspace), *command],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
        revision, dirty, source_state = _git_identity(str(workspace))
        run_environment = dict(os.environ)
        run_environment["PYTHONPATH"] = (
            str(ROOT) + os.pathsep + run_environment.get("PYTHONPATH", "")
        )

        run = subprocess.run([
            sys.executable, str(SCRIPT), "run", "--workspace", str(workspace),
            "--config", str(prepared), "--config-sha256", prepared_sha256,
            "--executable", sys.executable,
            "--results-dir", str(self.directory), "--host-id", "8",
            "--device-uuid", self.device_uuid, "--source", "synthetic",
            "--samples", "2", "--sample-start", "20", "--timeout", "30",
            "--expected-source-revision", revision,
            "--expected-source-dirty", "dirty" if dirty else "clean",
            "--expected-source-state-sha256", source_state,
            "--expected-executable-sha256", self.run_binding["expected_executable_sha256"],
            "--approval-request-sha256", self.run_binding["approval_request_sha256"],
            "--source-binding-sha256", self.run_binding["source_binding_sha256"],
            "--runtime-kind", "native", "--", str(fixture), "cwd", str(workspace),
        ], cwd=workspace, env=run_environment, check=False, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        payload = json.loads(run.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["qualification"]["status"], "experimental")


if __name__ == "__main__":
    unittest.main(verbosity=2)
