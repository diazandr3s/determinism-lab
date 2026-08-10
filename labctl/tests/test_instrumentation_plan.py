from __future__ import annotations

import copy
import hashlib
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

from labctl.instrumentation_plan import (
    HARD_MAX_FILES,
    INVENTORY_SCHEMA,
    MAX_PLAN_BYTES,
    PLAN_SCHEMA,
    InstrumentationPlanError,
    inventory_tree,
    load_plan,
    validate_plan,
    validate_plan_file,
)


ROOT = pathlib.Path(__file__).resolve().parents[2]
FIXTURE_ROOT = ROOT / "labctl/tests/fixtures/instrumentation_app"
FIXTURE_PLAN = ROOT / "labctl/tests/fixtures/instrumentation_plan_valid.json"
INVENTORY_SCRIPT = (
    ROOT / ".agents/skills/determinism-lab-instrument-app/scripts/inventory.py"
)
VALIDATE_SCRIPT = (
    ROOT / ".agents/skills/determinism-lab-instrument-app/scripts/validate_plan.py"
)


def fixture_plan():
    return json.loads(FIXTURE_PLAN.read_text(encoding="utf-8"))


def initialize_git_workspace(workspace: pathlib.Path) -> None:
    try:
        result = subprocess.run(
            ["git", "init", "--quiet", str(workspace)],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise unittest.SkipTest("Git is unavailable") from exc
    if result.returncode != 0:
        raise AssertionError(result.stderr)


class InstrumentationPlanValidationTests(unittest.TestCase):
    def test_repository_fixture_is_current_and_valid(self):
        plan = validate_plan_file(FIXTURE_PLAN, workspace=ROOT)
        self.assertEqual(plan["schema"], PLAN_SCHEMA)
        self.assertEqual(plan["application"]["id"], "instrumentation-fixture")
        self.assertEqual(len(plan["spans"]), 1)

    def test_validator_is_closed_and_rejects_duplicate_json_keys(self):
        plan = fixture_plan()
        plan["unexpected"] = "not allowed"
        with self.assertRaisesRegex(InstrumentationPlanError, "closed schema"):
            validate_plan(plan, workspace=ROOT)

        with tempfile.TemporaryDirectory() as directory:
            duplicate = pathlib.Path(directory) / "duplicate.json"
            duplicate.write_text('{"schema":"a","schema":"b"}', encoding="utf-8")
            with self.assertRaisesRegex(InstrumentationPlanError, "duplicate key"):
                load_plan(duplicate)

    def test_loader_accepts_a_windows_utf8_bom(self):
        with tempfile.TemporaryDirectory() as directory:
            bom_plan = pathlib.Path(directory) / "bom.json"
            bom_plan.write_bytes(b"\xef\xbb\xbf" + FIXTURE_PLAN.read_bytes())
            self.assertEqual(load_plan(bom_plan)["schema"], PLAN_SCHEMA)

    def test_validator_rejects_oversized_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            oversized = pathlib.Path(directory) / "oversized.json"
            oversized.write_bytes(b" " * (MAX_PLAN_BYTES + 1))
            with self.assertRaisesRegex(InstrumentationPlanError, "per-file limit"):
                load_plan(oversized)

    def test_phase_one_unsupported_gates_fail_closed(self):
        cases = (
            (("application", "topology"), "distributed"),
            (("measurement", "clock"), "mixed"),
            (("measurement", "process_scope"), "cross-process"),
            (("measurement", "host_scope"), "cross-host"),
            (("measurement", "producer_model"), "multi-thread"),
            (("measurement", "producer_count"), 2),
            (("measurement", "async_handoffs"), "unkeyed"),
            (("measurement", "cuda_timing"), "cuda-event"),
            (("spans", 0, "clock"), "device"),
        )
        for path, value in cases:
            with self.subTest(path=path, value=value):
                plan = fixture_plan()
                cursor = plan
                for part in path[:-1]:
                    cursor = cursor[part]
                cursor[path[-1]] = value
                with self.assertRaises(InstrumentationPlanError):
                    validate_plan(plan, workspace=ROOT)

    def test_endpoint_bytes_anchor_and_path_are_bound(self):
        cases = (
            ("source_sha256", "0" * 64, "does not match"),
            ("anchor", "}", "exactly once"),
            ("path", "../main.cpp", "escape"),
            ("path", "./main.cpp", "normalized"),
        )
        for field, value, message in cases:
            with self.subTest(field=field, value=value):
                plan = fixture_plan()
                plan["spans"][0]["start"][field] = value
                with self.assertRaisesRegex(InstrumentationPlanError, message):
                    validate_plan(plan, workspace=ROOT)

    def test_distinct_endpoints_require_explicit_sample_id(self):
        plan = fixture_plan()
        plan["spans"][0]["correlation"] = "none"
        with self.assertRaisesRegex(InstrumentationPlanError, "stable sample-id"):
            validate_plan(plan, workspace=ROOT)

    def test_plan_and_endpoint_symlinks_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = pathlib.Path(directory)
            application = workspace / "app"
            application.mkdir()
            source = application / "main.cpp"
            source.write_bytes((FIXTURE_ROOT / "main.cpp").read_bytes())
            plan = fixture_plan()
            plan["application"]["root"] = "app"
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            for endpoint in ("start", "end"):
                plan["spans"][0][endpoint]["source_sha256"] = digest
            real_plan = workspace / "plan.json"
            real_plan.write_text(json.dumps(plan), encoding="utf-8")
            linked_plan = workspace / "linked-plan.json"
            linked_source = application / "linked.cpp"
            try:
                linked_plan.symlink_to(real_plan)
                linked_source.symlink_to(source)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlinks unavailable: {exc}")

            with self.assertRaisesRegex(InstrumentationPlanError, "symlink"):
                validate_plan_file(linked_plan, workspace=workspace)
            plan["spans"][0]["start"]["path"] = "linked.cpp"
            with self.assertRaisesRegex(InstrumentationPlanError, "symlink"):
                validate_plan(plan, workspace=workspace)

    def test_plan_file_must_be_inside_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(InstrumentationPlanError, "workspace"):
                validate_plan_file(FIXTURE_PLAN, workspace=directory)

    def test_cli_wrappers_produce_machine_and_human_results(self):
        inventory = subprocess.run(
            [
                sys.executable,
                str(INVENTORY_SCRIPT),
                "--workspace",
                str(ROOT),
                "--root",
                "labctl/tests/fixtures/instrumentation_app",
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(inventory.returncode, 0, inventory.stderr)
        self.assertEqual(json.loads(inventory.stdout)["schema"], INVENTORY_SCHEMA)

        validation = subprocess.run(
            [
                sys.executable,
                str(VALIDATE_SCRIPT),
                "--workspace",
                str(ROOT),
                str(FIXTURE_PLAN.relative_to(ROOT)),
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(validation.returncode, 0, validation.stderr)
        self.assertIn(f"valid {PLAN_SCHEMA}", validation.stdout)


class InstrumentationInventoryTests(unittest.TestCase):
    def test_inventory_is_deterministic_relative_and_review_neutral(self):
        first = inventory_tree(FIXTURE_ROOT, workspace=ROOT)
        second = inventory_tree(
            "labctl/tests/fixtures/instrumentation_app", workspace=ROOT
        )
        self.assertEqual(first, second)
        self.assertEqual(first["schema"], INVENTORY_SCHEMA)
        self.assertEqual(
            [item["path"] for item in first["files"]],
            ["CMakeLists.txt", "main.cpp"],
        )
        self.assertEqual(first["summary"]["review_required"], [])
        self.assertNotIn(str(ROOT), json.dumps(first))

    def test_inventory_flags_cuda_async_distributed_and_mixed_clocks(self):
        source_text = """\
auto start = std::chrono::steady_clock::now();
cudaEventCreate(&event);
co_await next_frame();
MPI_Send(buffer, count, type, destination, tag, communicator);
auto wall = std::chrono::system_clock::now();
"""
        with tempfile.TemporaryDirectory() as directory:
            workspace = pathlib.Path(directory)
            source = workspace / "source.cpp"
            source.write_text(source_text, encoding="utf-8")
            result = inventory_tree(workspace, workspace=workspace)
        self.assertEqual(
            result["summary"]["review_required"],
            ["async", "cuda", "distributed", "mixed-clock"],
        )
        self.assertEqual(
            [signal["kind"] for signal in result["files"][0]["signals"]],
            ["clock-monotonic", "cuda-event", "cuda-api", "async", "distributed", "clock-wall"],
        )

    def test_inventory_recognizes_python_holoscan_graph_signals(self):
        source_text = """\
from holoscan.core import Application, Operator

class SourceOp(Operator):
    pass

class DemoApp(Application):
    def compose(self):
        pass
"""
        with tempfile.TemporaryDirectory() as directory:
            workspace = pathlib.Path(directory)
            (workspace / "app.py").write_text(source_text, encoding="utf-8")
            result = inventory_tree(workspace, workspace=workspace)
        kinds = [signal["kind"] for signal in result["files"][0]["signals"]]
        self.assertEqual(set(kinds), {
            "holoscan-python-application", "holoscan-python-operator", "holoscan-compose",
        })
        self.assertEqual(kinds.count("holoscan-compose"), 1)

    def test_inventory_enforces_each_configured_bound(self):
        cases = (
            ({"max_files": 1}, "file limit"),
            ({"max_total_bytes": 1}, "aggregate limit"),
            ({"max_file_bytes": 1}, "per-file limit"),
            ({"max_signals": 1}, "signal limit"),
            ({"max_files": HARD_MAX_FILES + 1}, "must be an integer"),
        )
        for arguments, message in cases:
            with self.subTest(arguments=arguments):
                with self.assertRaisesRegex(InstrumentationPlanError, message):
                    inventory_tree(FIXTURE_ROOT, workspace=ROOT, **arguments)

    def test_inventory_rejects_binary_and_non_utf8_files(self):
        payloads = ((b"text\0binary", "NUL"), (b"\xff\xfe", "not UTF-8"))
        for payload, message in payloads:
            with self.subTest(payload=payload):
                with tempfile.TemporaryDirectory() as directory:
                    workspace = pathlib.Path(directory)
                    (workspace / "source.cpp").write_bytes(payload)
                    with self.assertRaisesRegex(InstrumentationPlanError, message):
                        inventory_tree(workspace, workspace=workspace)

    def test_inventory_rejects_root_escape_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = pathlib.Path(directory) / "workspace"
            workspace.mkdir()
            application = workspace / "app"
            application.mkdir()
            (application / "source.cpp").write_text("int main() {}\n", encoding="utf-8")

            with self.assertRaisesRegex(InstrumentationPlanError, "escapes the workspace"):
                inventory_tree(workspace.parent, workspace=workspace)

            linked_root = workspace / "linked-root"
            linked_file = application / "linked.cpp"
            try:
                linked_root.symlink_to(application, target_is_directory=True)
                linked_file.symlink_to(application / "source.cpp")
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlinks unavailable: {exc}")
            with self.assertRaisesRegex(InstrumentationPlanError, "symlink"):
                inventory_tree(linked_root, workspace=workspace)
            with self.assertRaisesRegex(InstrumentationPlanError, "symlink"):
                inventory_tree(application, workspace=workspace)

    def test_inventory_ignores_only_declared_generated_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = pathlib.Path(directory)
            (workspace / "main.cpp").write_text("int main() {}\n", encoding="utf-8")
            ignored = workspace / "build"
            ignored.mkdir()
            (ignored / "binary").write_bytes(b"\0")
            result = inventory_tree(workspace, workspace=workspace)
        self.assertEqual([item["path"] for item in result["files"]], ["main.cpp"])
        self.assertEqual(result["limits"]["ignored_directories"], [
            ".git", "__pycache__", "build", "node_modules",
        ])
        self.assertEqual(result["limits"]["selection_mode"], "bounded-walk-non-git")

    def test_git_inventory_skips_standard_ignored_environment_and_generated_trees(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = pathlib.Path(directory)
            initialize_git_workspace(workspace)
            (workspace / ".gitignore").write_text(
                ".venv/\nvenv/\nbuild-debug/\ngenerated/\n", encoding="utf-8",
            )
            (workspace / "main.cpp").write_text("int main() {}\n", encoding="utf-8")
            for ignored_name in (".venv", "venv", "build-debug", "generated"):
                ignored = workspace / ignored_name
                ignored.mkdir()
                (ignored / "unsafe-binary").write_bytes(b"ignored\0payload")

            result = inventory_tree(workspace, workspace=workspace)

        self.assertEqual(
            [item["path"] for item in result["files"]],
            [".gitignore", "main.cpp"],
        )
        self.assertEqual(
            result["limits"]["selection_mode"],
            "git-tracked-and-nonignored-untracked",
        )

    def test_git_inventory_still_rejects_nonignored_unsafe_file_and_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = pathlib.Path(directory)
            initialize_git_workspace(workspace)
            (workspace / "main.cpp").write_text("int main() {}\n", encoding="utf-8")
            unsafe = workspace / "unsafe.bin"
            unsafe.write_bytes(b"not-text\0payload")
            with self.assertRaisesRegex(InstrumentationPlanError, "NUL"):
                inventory_tree(workspace, workspace=workspace)

            unsafe.unlink()
            linked = workspace / "linked.cpp"
            try:
                linked.symlink_to(workspace / "main.cpp")
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlinks unavailable: {exc}")
            with self.assertRaisesRegex(InstrumentationPlanError, "symlink"):
                inventory_tree(workspace, workspace=workspace)


if __name__ == "__main__":
    unittest.main()
