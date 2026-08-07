from __future__ import annotations

import json
import os
import pathlib
import signal
import subprocess
import tempfile
import time
import unittest

from labctl.host_span_artifact import write_config
from labctl.instrumentation_plan import validate_plan_file


REPO = pathlib.Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "examples/host-span-holoscan-python"


def git_index_mode(path: pathlib.Path) -> str:
    """Return the portable executable-mode contract recorded by Git for one file."""
    relative = path.relative_to(REPO).as_posix()
    result = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "--stage", "--", relative],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    fields = result.stdout.strip().split()
    if len(fields) != 4 or fields[3] != relative:
        raise AssertionError(f"Git index returned no unique entry for {relative}")
    return fields[0]


class HoloscanExampleTests(unittest.TestCase):
    def test_plan_source_catalog_and_config_are_one_current_contract(self):
        plan = validate_plan_file(EXAMPLE / "instrumentation-plan.json", workspace=REPO)
        self.assertEqual(plan["application"]["id"], "host-span-holoscan-example")
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / "config.json"
            config = write_config(
                EXAMPLE / "instrumentation-plan.json", output, workspace=REPO,
            )
        catalog = json.loads((REPO / "catalog/catalog.json").read_text(encoding="utf-8"))
        app = next(row for row in catalog["applications"]
                   if row["id"] == config["application_id"])
        self.assertEqual(app["runner_adapter"], "host-span-artifact")
        self.assertEqual(app["runtime_kind"], "managed-hololink-container")
        self.assertEqual(app["source_ids"], ["synthetic"])
        self.assertEqual(app["metric_ids"], [row["id"] for row in config["spans"]])
        metric_by_id = {row["id"]: row for row in catalog["metrics"]}
        for span in config["spans"]:
            self.assertEqual(metric_by_id[span["id"]]["wire_id"], span["wire_id"])

    def test_wrapper_and_app_are_executable_finite_and_pinned(self):
        app = EXAMPLE / "app.py"
        wrapper = EXAMPLE / "run-in-container.sh"
        # Windows worktrees do not reliably materialize POSIX executable bits. The deployer uses
        # the Git index as its portable source of truth and restores those bits on Linux targets.
        self.assertEqual(git_index_mode(app), "100755")
        self.assertEqual(git_index_mode(wrapper), "100755")
        if os.name != "nt":
            self.assertTrue(app.stat().st_mode & 0o111)
            self.assertTrue(wrapper.stat().st_mode & 0o111)
        app_text = app.read_text(encoding="utf-8")
        wrapper_text = wrapper.read_text(encoding="utf-8")
        self.assertIn("CountCondition", app_text)
        self.assertIn("self.add_flow", app_text)
        self.assertIn("Recorder", app_text)
        self.assertIn("DETERMINISM_LAB_RUNTIME_IMAGE_ID", wrapper_text)
        self.assertIn("docker image inspect", wrapper_text)
        self.assertIn("--network=none", wrapper_text)
        self.assertIn("--ulimit stack=33554432", wrapper_text)
        self.assertIn('--cidfile "$cidfile"', wrapper_text)
        self.assertIn('--name "$container_name"', wrapper_text)
        self.assertIn('io.determinism-lab.run-token=$run_token', wrapper_text)
        self.assertIn('docker rm --force "$container_id"', wrapper_text)
        self.assertNotIn("exec docker run", wrapper_text)

    @unittest.skipUnless(os.name != "nt", "POSIX wrapper signal behavior")
    def test_wrapper_signal_recovers_from_partial_cidfile_via_labeled_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            home = root / "home"
            state = root / "state"
            fake_bin = root / "bin"
            (home / "determinism-lab/labctl").mkdir(parents=True)
            (home / "determinism-lab/results").mkdir()
            state.mkdir()
            fake_bin.mkdir()
            container_id = "a" * 64
            docker = fake_bin / "docker"
            docker.write_text(
                f"""#!/usr/bin/env bash
set -Eeuo pipefail
case "${{1:-}}" in
  image)
    printf '%s\\n' 'sha256:{'b' * 64}'
    ;;
  run)
    shift
    cidfile=''
    container_name=''
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --cidfile) cidfile=$2; shift 2 ;;
        --name) container_name=$2; shift 2 ;;
        --label)
          case "$2" in
            io.determinism-lab.owner=*)
              printf '%s' "${{2#*=}}" > "$TEST_STATE/owner" ;;
            io.determinism-lab.run-token=*)
              printf '%s' "${{2#*=}}" > "$TEST_STATE/token" ;;
          esac
          shift 2
          ;;
        *) shift ;;
      esac
    done
    [ -n "$cidfile" ] && [ -n "$container_name" ]
    printf '%s' partial > "$cidfile"
    printf '%s' "$container_name" > "$TEST_STATE/container-name"
    printf '%s\\n' "$cidfile" > "$TEST_STATE/cidpath"
    trap 'printf term > "$TEST_STATE/docker-signal"; exit 143' HUP INT TERM
    : > "$TEST_STATE/ready"
    while :; do sleep 0.05; done
    ;;
  container)
    [ "${{2:-}}" = inspect ] && [ "${{3:-}}" = --format ]
    format=${{4:-}}
    [ "${{5:-}}" = "$(cat "$TEST_STATE/container-name")" ]
    case "$format" in
      *'.Id'*) printf '%s\\n' '{container_id}' ;;
      *'io.determinism-lab.owner'*) cat "$TEST_STATE/owner" ;;
      *'io.determinism-lab.run-token'*) cat "$TEST_STATE/token" ;;
      *'.Image'*) printf '%s\\n' 'sha256:{'b' * 64}' ;;
      *) exit 92 ;;
    esac
    ;;
  rm)
    shift
    printf '%s\\n' "$@" > "$TEST_STATE/rm-args"
    ;;
  *)
    exit 91
    ;;
esac
""",
                encoding="utf-8",
            )
            timeout = fake_bin / "timeout"
            timeout.write_text(
                """#!/usr/bin/env bash
set -Eeuo pipefail
[ "$1" = '--signal=TERM' ]
[ "$2" = '--kill-after=1s' ]
[ "$3" = '2s' ]
shift 3
exec "$@"
""",
                encoding="utf-8",
            )
            docker.chmod(0o755)
            timeout.chmod(0o755)
            environment = dict(os.environ)
            environment.update({
                "HOME": str(home),
                "PATH": str(fake_bin) + os.pathsep + environment["PATH"],
                "TEST_STATE": str(state),
                "TMPDIR": str(root),
                "DETERMINISM_LAB_RUNTIME_IMAGE_ID": "sha256:" + "b" * 64,
            })
            process = subprocess.Popen(
                [str(EXAMPLE / "run-in-container.sh")],
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            ready = state / "ready"
            deadline = time.monotonic() + 5
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            if not ready.exists():
                _stdout, stderr = process.communicate(timeout=2)
                self.fail(
                    "fake container did not start: " + stderr.decode(errors="replace")
                )
            process.send_signal(signal.SIGTERM)
            _stdout, stderr = process.communicate(timeout=8)
            self.assertIn(
                process.returncode, (143, -signal.SIGTERM),
                stderr.decode(errors="replace"),
            )
            self.assertIn("partial/invalid cidfile", stderr.decode(errors="replace"))
            self.assertEqual((state / "rm-args").read_text(encoding="utf-8"),
                             f"--force\n{container_id}\n")
            cidpath = pathlib.Path((state / "cidpath").read_text(encoding="utf-8").strip())
            self.assertFalse(cidpath.exists())
            self.assertFalse(cidpath.parent.exists())


if __name__ == "__main__":
    unittest.main()
