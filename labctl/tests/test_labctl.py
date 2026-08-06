from __future__ import annotations

import contextlib
import base64
import email.message
import io
import json
import os
import pathlib
import platform
import struct
import subprocess
import tarfile
import tempfile
import unittest
import uuid
import zipfile
from unittest import mock

import agent.sync_skills as sync_skills
import tools.check_docs as check_docs
from labctl.api import DashboardClient
from labctl.cli import main
from labctl.deploy import REMOTE_EXTRACT_COMMAND, build_archive, deployment_files
from labctl.evidence import validate_smoke_evidence
from labctl.errors import LabctlError, RemoteError, ValidationError
from labctl.registry import HostRegistry, RegistryFileLock
from labctl.ssh import CompletedRemote, OpenSSH, SSHOptions
from labctl.util import validate_ssh_target
from labctl.workflow import LabWorkflow


REPO = pathlib.Path(__file__).resolve().parents[2]


class FakeSSH:
    def __init__(self, *, hsb=False, usb=False, image=False, hsb_json=None,
                 nvidia_runtime=True, v4l2_ctl=True):
        self.options = SSHOptions()
        self.hsb = hsb
        self.usb = usb
        self.image = image
        self.hsb_json = hsb_json
        self.nvidia_runtime = nvidia_runtime
        self.v4l2_ctl = v4l2_ctl
        self.calls = []

    def run(self, target, command, **kwargs):
        self.calls.append((target, command, kwargs))
        if "labctl_step=system" in command:
            image = "present" if self.image else "missing"
            return CompletedRemote(0, (
                "labctl_kernel=6.8.0-rt\n"
                "labctl_tool_docker=yes\nlabctl_tool_tar=yes\n"
                "labctl_tool_sha256sum=yes\nlabctl_tool_base64=yes\nlabctl_tool_git=yes\n"
                "labctl_tool_bash=yes\nlabctl_tool_timeout=yes\n"
                "labctl_tool_find=yes\nlabctl_tool_stat=yes\n"
                f"labctl_tool_v4l2-ctl={'yes' if self.v4l2_ctl else 'no'}\n"
                "labctl_tool_nvidia-smi=yes\nlabctl_docker_access=yes\n"
                f"labctl_nvidia_runtime={'yes' if self.nvidia_runtime else 'no'}\n"
                f"labctl_image={image}\nlabctl_gpu_names=NVIDIA RTX\n"
                "labctl_rdma=yes\nlabctl_ptp_active=yes\nlabctl_clock_service=yes\n"
            ), "")
        if "labctl_step=hsb" in command:
            if self.hsb_json is not None:
                return CompletedRemote(0, (
                    "labctl_hsb_status=detected\n"
                    f"labctl_hsb_json={self.hsb_json}\n"
                ), "")
            if self.hsb:
                return CompletedRemote(0, (
                    'labctl_hsb_status=detected\n'
                    'labctl_hsb_json={"ip":"192.168.0.2","sensor_number":0}\n'
                ), "")
            return CompletedRemote(0, "labctl_hsb_status=not_detected\n", "")
        if "labctl_step=usb" in command:
            if not self.v4l2_ctl:
                return CompletedRemote(
                    0,
                    "labctl_usb_status=probe_unavailable\n"
                    "labctl_usb_reason=v4l2-ctl_missing\n",
                    "",
                )
            if self.usb:
                return CompletedRemote(0, "labctl_usb_status=detected\nlabctl_usb_device=/dev/video2\n", "")
            return CompletedRemote(0, "labctl_usb_status=not_detected\n", "")
        if command.startswith("docker image inspect"):
            return CompletedRemote(0 if self.image else 1, "", "")
        return CompletedRemote(0, "", "")

    def stream_file(self, target, command, source, **kwargs):
        self.calls.append((target, command, kwargs))
        self.streamed = source.read()
        return CompletedRemote(0, "all files: OK\n", "")


def make_deploy_repo(root: pathlib.Path) -> None:
    files = {
        "src/CMakeLists.txt": "project(test)\n",
        "src/main.cpp": "int main() {}\n",
        "scripts/run_app.sh": "#!/bin/sh\n",
        "scripts/build_engine_da3.sh": "#!/bin/sh\n",
        "scripts/smoke_test.py": "print('ok')\n",
        "external/operators/ucxx_send_receive/CMakeLists.txt": "# operator\n",
        "external/hololink/docker/build.sh": "#!/bin/sh\n",
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def git(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args], text=True, capture_output=True, check=False
    )


def initialise_git(root: pathlib.Path) -> None:
    for args in (
        ("init", "-q"),
        ("config", "user.email", "labctl-tests@example.invalid"),
        ("config", "user.name", "Labctl Tests"),
        ("config", "commit.gpgsign", "false"),
        ("add", "."),
        ("commit", "-qm", "fixture"),
    ):
        result = git(root, *args)
        if result.returncode:
            raise RuntimeError(result.stderr)


def valid_sidecar(
    device_uuid: str,
    *,
    host_id: int = 1,
    distributed: bool = False,
    load: bool = False,
    frames: int = 30,
    image_id: str = "sha256:" + "c" * 64,
    deployment_hash: str = "d" * 64,
    engine_path: str = "/work/models/da3_DA3-BASE_dgpu.engine",
    engine_sha: str = "e" * 64,
) -> dict:
    return {
        "schema_version": 1,
        "wire_version": 3,
        "run_uuid": str(uuid.uuid4()),
        "host_id": host_id,
        "device_uuid": device_uuid,
        "application_id": "critical-path-distributed" if distributed else "critical-path",
        "topology": "distributed" if distributed else "single",
        "distributed": distributed,
        "requested_source": "sim",
        "effective_source": "sim",
        "transport": "sim",
        "sim_transport": "memory",
        "manifest_complete": True,
        "load": load,
        "frame_limit": frames,
        "fps": 60,
        "deadline_ms": 1000 / 60,
        "binary_sha256": "b" * 64,
        "image_id": image_id,
        "image_digest": image_id,
        "git_revision": "a" * 40,
        "git_dirty": False,
        "deployment_manifest_sha256": deployment_hash,
        "engine_path": engine_path if load else "",
        "engine_sha256": engine_sha if load else "",
        "ai_model": "DA3-BASE" if load else "",
    }


def encoded_records(count: int, *, ai_only: bool = False, with_ai: bool = False,
                    ai_drops: list[int] | None = None) -> str:
    record = struct.Struct("<QqqqqqQq")
    payload = bytearray()
    for frame in range(count):
        if ai_only:
            aux = ai_drops[frame] if ai_drops is not None else 0
            values = (frame, 0, 0, 0, 0, 1000 + frame, aux, 0)
        else:
            values = (frame, 100 + frame, 200 + frame, 250 + frame,
                      300 + frame, (1000 + frame) if with_ai else 0, 0, 150 + frame)
        payload.extend(record.pack(*values))
    return base64.b64encode(payload).decode()


def encoded_sidecar(value: object) -> str:
    return base64.b64encode(json.dumps(value).encode()).decode()


class TargetValidationTests(unittest.TestCase):
    def test_accepts_alias_user_host_and_ipv6(self):
        for target in ("t7000", "user@device.example", "user@[2001:db8::1]"):
            self.assertEqual(validate_ssh_target(target), target)

    def test_rejects_options_spaces_and_shell(self):
        for target in ("-oProxyCommand=bad", "host name", "host;id", "$(id)", ""):
            with self.assertRaises(ValidationError):
                validate_ssh_target(target)

    def test_ssh_argv_preserves_openssh_features(self):
        options = SSHOptions(
            config_file=pathlib.Path("cfg"), identity_file=pathlib.Path("key"),
            port=2222, proxy_jump="bastion",
        )
        argv = options.argv("device", "uname -a")
        self.assertIn("BatchMode=yes", argv)
        self.assertEqual(argv[-2:], ["device", "uname -a"])
        self.assertIn("-J", argv)
        self.assertIn("bastion", argv)


class AgentAdapterTests(unittest.TestCase):
    def test_generated_adapter_rejects_extra_references_or_scripts(self):
        with tempfile.TemporaryDirectory() as raw:
            adapters = pathlib.Path(raw) / ".claude/skills"
            skill = adapters / "example"
            (skill / "references").mkdir(parents=True)
            (skill / "SKILL.md").write_text("canonical adapter\n")
            wanted = {skill / "SKILL.md": "canonical adapter\n"}
            with mock.patch.object(sync_skills, "ADAPTERS", adapters):
                extras = sync_skills.unexpected_paths(wanted)
            self.assertEqual(extras, [skill / "references"])


class DocumentationLinkTests(unittest.TestCase):
    def test_normalized_and_duplicate_heading_anchors(self):
        anchors = check_docs.heading_anchors(
            "# Setup!\n# Setup!\nC++ API\n-------\n```text\n# Not a heading\n```\n"
        )
        self.assertEqual(anchors, {"setup", "setup-1", "c-api"})

    def test_fragment_validation_accepts_real_suffix_and_rejects_missing_heading(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            target = root / "target.md"
            source = root / "source.md"
            target.write_text("# Setup\n# Setup\n## C++ API\n", encoding="utf-8")
            source.write_text("source\n", encoding="utf-8")
            self.assertIsNone(check_docs.local_link_error(
                source, "target.md#setup-1", root=root
            ))
            self.assertIsNone(check_docs.local_link_error(
                source, "target.md#c-api", root=root
            ))
            self.assertIn("dead local heading", check_docs.local_link_error(
                source, "target.md#setup-2", root=root
            ))


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = HostRegistry(pathlib.Path(self.tmp.name) / "registry.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_uses_uuid_safe_synthetic_placeholder_and_preserves_unknown_fields(self):
        first = self.registry.add(alias="t7000", name="Thor", family="igx-thor-t7000")
        self.assertEqual(first["source"], "sim")
        self.assertTrue(first["device_uuid"])
        self.registry.update(str(first["device_uuid"]), future_field={"v": 1})
        saved = self.registry.list()[0]
        self.assertEqual(saved["future_field"], {"v": 1})
        self.assertTrue(self.registry.path.with_name("registry.json.bak").is_file())

    def test_removed_wire_id_can_recur_but_uuid_cannot(self):
        first = self.registry.add(alias="a", name="A")
        self.registry.remove(str(first["device_uuid"]))
        second = self.registry.add(alias="b", name="B")
        self.assertEqual(first["host_id"], second["host_id"])
        self.assertNotEqual(first["device_uuid"], second["device_uuid"])

    def test_duplicate_alias_and_ambiguous_name_are_rejected(self):
        self.registry.add(alias="a", name="same")
        with self.assertRaises(ValidationError):
            self.registry.add(alias="a", name="other")
        self.registry.add(alias="b", name="same")
        with self.assertRaises(ValidationError):
            self.registry.resolve("same")

    def test_host_names_reject_controls_invalid_unicode_and_unbounded_values(self):
        for name, message in (
            ("line\nbreak", "control characters"),
            ("\ud800", "valid UTF-8"),
            ("x" * 61, "between 1 and 60"),
        ):
            with self.subTest(name=repr(name)), self.assertRaisesRegex(ValidationError, message):
                self.registry.add(alias="device", name=name)

    def test_probe_update_selects_runtime_source(self):
        host = self.registry.add(alias="a", name="A")
        updated = self.registry.set_probe(str(host["device_uuid"]), {
            "selected_source": "v4l2",
            "probed_at": "now",
            "capabilities": {"sources": ["v4l2", "synthetic"]},
            "hsb": {},
            "usb": {"device": "/dev/video4"},
        })
        self.assertEqual(updated["source"], "v4l2")
        self.assertEqual(updated["video_device"], "/dev/video4")

    def test_legacy_row_is_migrated_once_and_persisted(self):
        self.registry.path.write_text(json.dumps([{
            "host_id": 7, "name": "Legacy", "alias": "old", "source": "usb",
            "future": {"kept": True},
        }]))
        host = self.registry.list()[0]
        self.assertEqual(host["source"], "v4l2")
        self.assertTrue(host["setup_complete"])
        self.assertTrue(host["device_uuid"])
        self.assertEqual(host["future"], {"kept": True})
        self.assertEqual(json.loads(self.registry.path.read_text())[0]["device_uuid"],
                         host["device_uuid"])

    def test_duplicate_or_invalid_wire_and_device_ids_fail_closed(self):
        device = str(uuid.uuid4())
        cases = [
            [{"host_id": 0, "name": "A", "alias": "a", "device_uuid": device}],
            [
                {"host_id": 1, "name": "A", "alias": "a", "device_uuid": device},
                {"host_id": 1, "name": "B", "alias": "b", "device_uuid": str(uuid.uuid4())},
            ],
            [
                {"host_id": 1, "name": "A", "alias": "a", "device_uuid": device},
                {"host_id": 2, "name": "B", "alias": "b", "device_uuid": device},
            ],
        ]
        for value in cases:
            with self.subTest(value=value):
                self.registry.path.write_text(json.dumps(value))
                with self.assertRaises(ValidationError):
                    self.registry.list()

    def test_stale_lock_is_not_stolen_and_timeout_is_actionable(self):
        lock = self.registry.path.with_name("registry.json.lock")
        lock.write_text(json.dumps({"pid": 987654, "token": "old"}))
        registry = HostRegistry(self.registry.path, lock_timeout=0.03,
                                lock_poll_interval=0.005)
        with self.assertRaisesRegex(ValidationError, "verify that PID"):
            registry.list()
        self.assertTrue(lock.exists())

    def test_lock_release_does_not_remove_a_replacement_owner(self):
        lock_path = self.registry.path.with_name("registry.json.lock")
        with RegistryFileLock(self.registry.path, timeout=0.1) as owned:
            lock_path.unlink()
            lock_path.write_text(json.dumps({"pid": 2, "token": "replacement"}))
            self.assertNotEqual(owned.token, "replacement")
        self.assertTrue(lock_path.exists())

    def test_resolved_alias_and_ip_cannot_register_one_device_twice(self):
        addresses = {"bench-alias": "192.0.2.10", "192.0.2.10": "192.0.2.10"}
        resolver = addresses.__getitem__
        self.registry.add(alias="bench-alias", name="Bench", resolve_address=resolver)
        with self.assertRaisesRegex(ValidationError, "already registered"):
            self.registry.add(alias="192.0.2.10", name="Duplicate",
                              resolve_address=resolver)

    def test_probe_rejects_invalid_sensor_metadata(self):
        host = self.registry.add(alias="a", name="A")
        for sensor in (True, "0", -1, 8):
            with self.subTest(sensor=sensor), self.assertRaises(ValidationError):
                self.registry.set_probe(str(host["device_uuid"]), {
                    "selected_source": "hsb", "capabilities": {},
                    "hsb": {"ip": "192.0.2.1", "sensor_number": sensor}, "usb": {},
                })


class DeploymentTests(unittest.TestCase):
    def test_complete_manifest_and_checksum_archive(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            self.assertGreaterEqual(summary.file_count, 7)
            with tarfile.open(summary.path, "r:gz") as archive:
                names = archive.getnames()
                self.assertIn("external/hololink/docker/build.sh", names)
                self.assertIn("external/operators/ucxx_send_receive/CMakeLists.txt", names)
                self.assertIn(".labctl-manifest.sha256", names)
                self.assertIn(".labctl-source-provenance", names)
                self.assertIn(".labctl-modes", names)
                manifest = archive.extractfile(".labctl-manifest.sha256").read().decode()
                self.assertIn("src/CMakeLists.txt", manifest)
                self.assertIn(".labctl-source-provenance", manifest)
                deployment = json.loads(archive.extractfile(".labctl-deployment.json").read())
                self.assertEqual(deployment["schema"], "determinism-lab/deployment/v3")
                self.assertEqual(deployment["content_manifest_sha256"],
                                 summary.content_manifest_sha256)

    def test_missing_submodule_fails_before_remote_mutation(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            (root / "src").mkdir()
            with self.assertRaises(ValidationError) as raised:
                deployment_files(root)
            self.assertIn("submodule", str(raised.exception))

    def test_deploy_dry_run_never_calls_ssh(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            registry = HostRegistry(root / "registry.json")
            fake = FakeSSH()
            result = LabWorkflow(root, fake, registry).deploy("device", apply=False)
            self.assertEqual(result["status"], "dry_run")
            self.assertEqual(fake.calls, [])

    def test_deploy_apply_streams_archive_and_verifies(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            initialise_git(root)
            fake = FakeSSH()
            result = LabWorkflow(root, fake, HostRegistry(root / "registry.json")).deploy(
                "device", apply=True
            )
            self.assertTrue(result["applied"])
            self.assertTrue(fake.streamed.startswith(b"\x1f\x8b"))

    def test_deploy_apply_rejects_unverifiable_source_provenance(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            workflow = LabWorkflow(root, FakeSSH(), HostRegistry(root / "registry.json"))
            with self.assertRaisesRegex(ValidationError, "requires a Git checkout"):
                workflow.deploy("device", apply=True)
            self.assertEqual(workflow.ssh.calls, [])

    @unittest.skipUnless(hasattr(os, "symlink"), "platform cannot create symlinks")
    def test_symlink_is_rejected_instead_of_shipped_unverified(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            try:
                os.symlink("main.cpp", root / "src/linked.cpp")
            except OSError as exc:
                self.skipTest(str(exc))
            with self.assertRaisesRegex(ValidationError, "symlink"):
                deployment_files(root)

    def test_windows_shell_checkout_is_normalized_and_executable(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            (root / "scripts/run_app.sh").write_bytes(b"#!/bin/sh\r\necho bad\r\n")
            (root / "scripts/run_app.sh").chmod(0o644)
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            with tarfile.open(summary.path, "r:gz") as archive:
                member = archive.getmember("scripts/run_app.sh")
                self.assertEqual(member.mode, 0o755)
                self.assertEqual(archive.extractfile(member).read(), b"#!/bin/sh\necho bad\n")
                modes = archive.extractfile(".labctl-modes").read().decode()
                self.assertIn("0755  scripts/run_app.sh", modes)

    def test_text_checkout_line_endings_do_not_change_deployment_identity(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            dockerfile = root / "external/hololink/docker/Dockerfile.demo"
            dockerfile.write_text("FROM scratch\nRUN true\n", encoding="utf-8")
            (root / "src/blob.png").write_bytes(b"binary\r\n\x00payload")
            first = build_archive(root)
            self.addCleanup(first.path.unlink, missing_ok=True)
            for rel in ("src/CMakeLists.txt", "src/main.cpp", "scripts/smoke_test.py",
                        "scripts/run_app.sh", "external/hololink/docker/Dockerfile.demo"):
                path = root / rel
                path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
            second = build_archive(root)
            self.addCleanup(second.path.unlink, missing_ok=True)
            self.assertEqual(first.content_manifest_sha256, second.content_manifest_sha256)
            with tarfile.open(second.path, "r:gz") as archive:
                self.assertNotIn(b"\r\n", archive.extractfile("src/main.cpp").read())
                self.assertNotIn(
                    b"\r\n",
                    archive.extractfile("external/hololink/docker/Dockerfile.demo").read())
                self.assertEqual(
                    archive.extractfile("src/blob.png").read(), b"binary\r\n\x00payload")

    def test_git_index_restores_executable_python_and_extensionless_shebang_modes(self):
        if not __import__("shutil").which("git"):
            self.skipTest("git unavailable")
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            python_entry = root / "scripts/smoke_test.py"
            python_entry.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
            extensionless = root / "scripts/lab-helper"
            extensionless.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            python_entry.chmod(0o755)
            extensionless.chmod(0o755)
            initialise_git(root)
            # Simulate a Windows worktree that cannot represent the indexed executable bit.
            python_entry.chmod(0o644)
            extensionless.chmod(0o644)
            python_entry.write_bytes(python_entry.read_bytes().replace(b"\n", b"\r\n"))
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            with tarfile.open(summary.path, "r:gz") as archive:
                for rel in ("scripts/smoke_test.py", "scripts/lab-helper"):
                    self.assertEqual(archive.getmember(rel).mode, 0o755)
                    self.assertNotIn(b"\r\n", archive.extractfile(rel).read())

    def test_archive_provenance_uses_the_launchers_strict_dirty_encoding(self):
        if not __import__("shutil").which("git"):
            self.skipTest("git unavailable")
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            initialise_git(root)
            for expected in (b"GIT_DIRTY=0\n", b"GIT_DIRTY=1\n"):
                summary = build_archive(root)
                self.addCleanup(summary.path.unlink, missing_ok=True)
                with tarfile.open(summary.path, "r:gz") as archive:
                    provenance = archive.extractfile(".labctl-source-provenance").read()
                self.assertIn(expected, provenance)
                self.assertNotIn(b"GIT_DIRTY=false", provenance)
                self.assertNotIn(b"GIT_DIRTY=true", provenance)
                # This is the exact closed vocabulary consumed by scripts/run_app.sh.
                value = next(line.split(b"=", 1)[1] for line in provenance.splitlines()
                             if line.startswith(b"GIT_DIRTY="))
                self.assertIn(value, (b"0", b"1"))
                (root / "src/main.cpp").write_text("int changed() {}\n", encoding="utf-8")

    def test_untracked_deployed_file_marks_git_dirty(self):
        if not __import__("shutil").which("git"):
            self.skipTest("git unavailable")
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            initialise_git(root)
            (root / "scripts/untracked.sh").write_text("#!/bin/sh\n")
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            self.assertTrue(summary.git_dirty)

    def test_dirty_nested_hololink_checkout_marks_git_dirty(self):
        if not __import__("shutil").which("git"):
            self.skipTest("git unavailable")
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            nested = root / "external/hololink"
            initialise_git(nested)
            initialise_git(root)
            (nested / "docker/build.sh").write_text("#!/bin/sh\necho modified\n")
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            self.assertTrue(summary.git_dirty)

    def test_clean_nested_checkout_at_wrong_gitlink_commit_marks_git_dirty(self):
        if not __import__("shutil").which("git"):
            self.skipTest("git unavailable")
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            make_deploy_repo(root)
            nested = root / "external/hololink"
            initialise_git(nested)
            initialise_git(root)
            (nested / "docker/build.sh").write_text(
                "#!/bin/sh\necho newer\n", encoding="utf-8")
            for args in (("add", "."), ("commit", "-qm", "new nested commit")):
                result = git(nested, *args)
                self.assertEqual(result.returncode, 0, result.stderr)
            summary = build_archive(root)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            self.assertTrue(summary.git_dirty)

    def test_remote_contract_stages_replaces_managed_roots_and_preserves_state(self):
        self.assertIn(".labctl-stage.", REMOTE_EXTRACT_COMMAND)
        self.assertIn(".labctl-generations", REMOTE_EXTRACT_COMMAND)
        self.assertIn("sha256sum -c", REMOTE_EXTRACT_COMMAND)
        if platform.system() != "Linux":
            return
        with tempfile.TemporaryDirectory() as raw:
            base = pathlib.Path(raw)
            controller = base / "controller"
            controller.mkdir()
            make_deploy_repo(controller)
            (controller / "src/new.cpp").write_text("new\n")
            summary = build_archive(controller)
            self.addCleanup(summary.path.unlink, missing_ok=True)
            home = base / "home"
            target = home / "determinism-lab"
            (target / "src").mkdir(parents=True)
            (target / "src/stale.cpp").write_text("stale\n")
            for name in ("build", "models", "results"):
                (target / name).mkdir()
                (target / name / "keep").write_text(name)
            result = subprocess.run(
                ["bash", "-c", REMOTE_EXTRACT_COMMAND], input=summary.path.read_bytes(),
                capture_output=True, env={**os.environ, "HOME": str(home)}, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertFalse((target / "src/stale.cpp").exists())
            self.assertTrue((target / "src/new.cpp").is_file())
            for name in ("build", "models", "results"):
                self.assertEqual((target / name / "keep").read_text(), name)
            self.assertTrue(list((target / ".labctl-generations").glob("*/src/stale.cpp")))

    def test_failed_staged_transfer_does_not_touch_current_generation(self):
        if platform.system() != "Linux":
            return
        with tempfile.TemporaryDirectory() as raw:
            home = pathlib.Path(raw)
            current = home / "determinism-lab/src/current.cpp"
            current.parent.mkdir(parents=True)
            current.write_text("current\n")
            result = subprocess.run(
                ["bash", "-c", REMOTE_EXTRACT_COMMAND], input=b"truncated",
                capture_output=True, env={**os.environ, "HOME": str(home)}, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(current.read_text(), "current\n")


class WorkflowTests(unittest.TestCase):
    def workflow(self, fake):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        return LabWorkflow(root, fake, HostRegistry(root / "registry.json"))

    def repository_workflow(self, fake):
        registry_dir = tempfile.TemporaryDirectory()
        self.addCleanup(registry_dir.cleanup)
        return LabWorkflow(
            REPO,
            fake,
            HostRegistry(pathlib.Path(registry_dir.name) / "registry.json"),
        )

    def test_probe_always_runs_hsb_before_usb_and_prefers_hsb(self):
        fake = FakeSSH(hsb=True, usb=True, image=True)
        result = self.workflow(fake).probe("device")
        self.assertEqual(result["selected_source"], "hsb")
        commands = [call[1] for call in fake.calls]
        self.assertLess(
            next(i for i, value in enumerate(commands) if "labctl_step=hsb" in value),
            next(i for i, value in enumerate(commands) if "labctl_step=usb" in value),
        )

    def test_probe_prefers_usb_then_synthetic(self):
        usb = self.workflow(FakeSSH(usb=True)).probe("device")
        self.assertEqual(usb["selected_source"], "v4l2")
        synthetic = self.workflow(FakeSSH()).probe("device")
        self.assertEqual(synthetic["selected_source"], "synthetic")

    def test_probe_never_selects_video_node_without_format_enumerator(self):
        fake = FakeSSH(usb=True, v4l2_ctl=False)
        result = self.workflow(fake).probe("device")
        self.assertEqual(result["usb"]["status"], "probe_unavailable")
        self.assertEqual(result["usb"]["reason"], "v4l2-ctl_missing")
        self.assertEqual(result["selected_source"], "synthetic")
        usb_command = next(
            command for _target, command, _kwargs in fake.calls
            if "labctl_step=usb" in command
        )
        self.assertIn("if ! command -v v4l2-ctl", usb_command)
        self.assertNotIn("if command -v v4l2-ctl", usb_command)

    def test_probe_rejects_null_malformed_and_out_of_range_hsb_metadata(self):
        values = (
            '{"ip":null,"sensor_number":0}',
            '{"ip":"not-an-ip","sensor_number":0}',
            '{"ip":"192.0.2.3","sensor_number":true}',
            '{"ip":"192.0.2.3","sensor_number":8}',
            '[]',
        )
        for payload in values:
            with self.subTest(payload=payload):
                result = self.workflow(FakeSSH(hsb_json=payload)).probe("device")
                self.assertEqual(result["selected_source"], "synthetic")
                self.assertEqual(result["hsb"]["status"], "invalid_probe_response")

    def test_target_doctor_requires_nvidia_container_runtime(self):
        result = self.workflow(FakeSSH(nvidia_runtime=False)).doctor_target("device")
        self.assertFalse(result["ok"])
        self.assertFalse(result["checks"]["nvidia_runtime"])

    def test_target_doctor_requires_bash_timeout_find_and_stat(self):
        class MissingTimeout(FakeSSH):
            def run(self, target, command, **kwargs):
                result = super().run(target, command, **kwargs)
                result.stdout = result.stdout.replace("labctl_tool_timeout=yes",
                                                      "labctl_tool_timeout=no")
                return result
        result = self.workflow(MissingTimeout()).doctor_target("device")
        self.assertFalse(result["ok"])
        self.assertFalse(result["checks"]["timeout"])

    def test_target_doctor_reports_v4l2_as_source_specific(self):
        result = self.workflow(FakeSSH(v4l2_ctl=False)).doctor_target("device")
        self.assertTrue(result["ok"])
        self.assertFalse(result["source_prerequisites"]["v4l2"]["ready"])

    def test_mutating_workflows_are_dry_run_by_default(self):
        fake = FakeSSH()
        workflow = self.workflow(fake)
        apps = workflow.build_apps(
            "device", apply=False, have_hololink=True, cuda_arch="120"
        )
        smoke = workflow.smoke(
            "device", host_id=1, device_uuid=str(uuid.uuid4()), apply=False
        )
        self.assertEqual(apps["status"], "dry_run")
        self.assertEqual(smoke["topologies"], ["single_process", "distributed"])
        self.assertEqual(fake.calls, [])

    def test_applied_smoke_requires_exact_complete_evidence_and_unit_success(self):
        class SmokeSSH(FakeSSH):
            def __init__(self):
                super().__init__()
                self.distributed = False

            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                if "run_app.sh\" start" in command:
                    self.distributed = "DISTRIBUTED=1" in command
                    return CompletedRemote(0, "", "")
                if "labctl_smoke_critical_b64=" in command:
                    sidecar = valid_sidecar(
                        device,
                        distributed=self.distributed,
                        load=True,
                        frames=frames,
                        image_id=image_id,
                        deployment_hash=manifest_sha,
                        engine_path=engine_path,
                        engine_sha=engine_sha,
                    )
                    sidecar["binary_sha256"] = identities[
                        "distributed" if self.distributed else "single_process"
                    ]
                    return CompletedRemote(
                        0,
                        "\n".join((
                            "labctl_smoke_file=/tmp/run.bin",
                            f"labctl_smoke_critical_b64={encoded_records(frames)}",
                            f"labctl_smoke_sidecar_b64={encoded_sidecar(sidecar)}",
                            # AI admission is intentionally soft real-time: the release gate
                            # needs a bounded valid sample, not a fabricated one-to-one stream.
                            f"labctl_smoke_ai_b64={encoded_records(30, ai_only=True)}",
                        )) + "\n",
                        "",
                    )
                return CompletedRemote(0, "", "")

        device = str(uuid.uuid4())
        frames = 37
        image_id = "sha256:" + "c" * 64
        manifest_sha = "d" * 64
        engine_path = "/work/models/da3_DA3-BASE_dgpu.engine"
        engine_sha = "e" * 64
        identities = {"single_process": "a" * 64, "distributed": "b" * 64}
        fake = SmokeSSH()
        with tempfile.TemporaryDirectory() as raw:
            workflow = LabWorkflow(
                REPO, fake, HostRegistry(pathlib.Path(raw) / "registry.json")
            )
            result = workflow.smoke(
                "device",
                host_id=1,
                device_uuid=device,
                apply=True,
                frames=frames,
                load=True,
                image_id=image_id,
                deployment_manifest_sha256=manifest_sha,
                engine_path=engine_path,
                engine_sha256=engine_sha,
                binary_identities=identities,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(
            [item["evidence"]["records"] for item in result["topologies"]],
            [frames, frames],
        )
        checks = [command for _target, command, _kwargs in fake.calls
                  if "labctl_smoke_critical_b64=" in command]
        self.assertEqual(len(checks), 2)
        for command in checks:
            self.assertIn("SMOKE_RETAIN_UNITS=1", next(
                start for _target, start, _kwargs in fake.calls
                if "run_app.sh\" start" in start
                and (("DISTRIBUTED=1" in start) == ("dist-critical" in command))
            ))
            self.assertIn(f"expected={frames * struct.calcsize('<QqqqqqQq')}", command)
            self.assertIn('stat -c %s "$found")" -eq "$expected"', command)
            self.assertIn('show -p ActiveState --value "$unit"', command)
            self.assertIn('show -p Result --value "$unit"', command)
            self.assertIn('show -p ExecMainStatus --value "$unit"', command)
            self.assertIn(f"-ge {30 * struct.calcsize('<QqqqqqQq')}", command)
            self.assertIn('base64 "$found"', command)
            self.assertNotIn("tail -c", command)

    def test_applied_smoke_surfaces_post_run_stop_failure(self):
        class CleanupFailureSSH(FakeSSH):
            def __init__(self):
                super().__init__()
                self.stop_calls = 0

            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                if 'run_app.sh" stop' in command:
                    self.stop_calls += 1
                    if self.stop_calls == 2:
                        return CompletedRemote(
                            19, "", "managed container critical-path remains"
                        )
                    return CompletedRemote(0, "", "")
                if 'run_app.sh" start' in command:
                    return CompletedRemote(0, "", "")
                if "labctl_smoke_critical_b64=" in command:
                    sidecar = valid_sidecar(device, frames=frames)
                    sidecar["binary_sha256"] = identities["single_process"]
                    return CompletedRemote(
                        0,
                        "\n".join((
                            "labctl_smoke_file=/tmp/run.bin",
                            f"labctl_smoke_critical_b64={encoded_records(frames)}",
                            f"labctl_smoke_sidecar_b64={encoded_sidecar(sidecar)}",
                        )) + "\n",
                        "",
                    )
                return CompletedRemote(0, "", "")

        device = str(uuid.uuid4())
        frames = 30
        identities = {"single_process": "a" * 64, "distributed": "b" * 64}
        fake = CleanupFailureSSH()
        workflow = self.repository_workflow(fake)

        with self.assertRaisesRegex(
            RemoteError,
            "post-smoke application cleanup on device exited 19: "
            "managed container critical-path remains",
        ):
            workflow.smoke(
                "device",
                host_id=1,
                device_uuid=device,
                apply=True,
                frames=frames,
                image_id="sha256:" + "c" * 64,
                deployment_manifest_sha256="d" * 64,
                binary_identities=identities,
            )

        self.assertEqual(fake.stop_calls, 2)
        self.assertTrue(any(command.startswith("rm -f /tmp/determinism-lab-smoke-")
                            for _target, command, _kwargs in fake.calls))

    def test_applied_smoke_preserves_evidence_failure_when_cleanup_also_fails(self):
        class EvidenceAndCleanupFailureSSH(FakeSSH):
            def __init__(self):
                super().__init__()
                self.stop_calls = 0

            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                if 'run_app.sh" stop' in command:
                    self.stop_calls += 1
                    if self.stop_calls == 2:
                        return CompletedRemote(23, "", "managed unit remains active")
                    return CompletedRemote(0, "", "")
                if 'run_app.sh" start' in command:
                    return CompletedRemote(0, "", "")
                if "labctl_smoke_critical_b64=" in command:
                    # Exercise the real evidence validator: an empty critical stream is the
                    # primary failure and must not be replaced by the later cleanup error.
                    return CompletedRemote(
                        0,
                        "labctl_smoke_file=/tmp/run.bin\n"
                        "labctl_smoke_critical_b64=\n"
                        "labctl_smoke_sidecar_b64=\n",
                        "",
                    )
                return CompletedRemote(0, "", "")

        device = str(uuid.uuid4())
        identities = {"single_process": "a" * 64, "distributed": "b" * 64}
        fake = EvidenceAndCleanupFailureSSH()
        workflow = self.repository_workflow(fake)

        with self.assertRaisesRegex(
            ValidationError, "critical smoke payload has 0 bytes"
        ) as caught:
            workflow.smoke(
                "device",
                host_id=1,
                device_uuid=device,
                apply=True,
                frames=30,
                image_id="sha256:" + "c" * 64,
                deployment_manifest_sha256="d" * 64,
                binary_identities=identities,
            )

        notes = getattr(caught.exception, "__notes__", [])
        self.assertTrue(any(
            "post-smoke application cleanup on device exited 23: "
            "managed unit remains active" in note
            for note in notes
        ), notes)
        self.assertEqual(fake.stop_calls, 2)
        self.assertTrue(any(command.startswith("rm -f /tmp/determinism-lab-smoke-")
                            for _target, command, _kwargs in fake.calls))

    def test_onboard_failure_is_visible_in_registry_without_setup_complete(self):
        fake = FakeSSH()
        workflow = self.workflow(fake)
        host = workflow.registry.add(alias="device", name="Device", family="igx-thor-t5000")
        with self.assertRaisesRegex(Exception, "controller doctor failed"):
            workflow.onboard(
                host, apply=True, allow_network=False, approve_image_replace=False,
                approve_sudo=False, allow_unlocked=True, gpu_mode="igpu", gpu_target="igpu",
                hololink_mode="on", cuda_arch="110",
                rebuild_image=False, rebuild_engines=False,
            )
        saved = workflow.registry.resolve(str(host["device_uuid"]))
        self.assertFalse(saved["setup_complete"])
        self.assertEqual(saved["readiness"]["status"], "failed")
        self.assertEqual(saved["readiness"]["steps"]["controller_doctor"], "failed")
        self.assertIn("report", saved["readiness"])

    def test_onboard_success_records_component_readiness(self):
        class SuccessfulWorkflow(LabWorkflow):
            def platform_build_profile(self, family):
                return {
                    "gpu_mode": "igpu", "engine_target": "igpu",
                    "hololink": True, "cuda_arch": "110",
                } if family == "igx-thor-t5000" else None

            def platform_qualification(self, family):
                return "qualified" if family == "igx-thor-t5000" else "experimental"

            def doctor_controller(self):
                return {"ok": True}

            def doctor_target(self, target):
                return {"ok": True, "facts": {}}

            def deploy(self, target, *, apply):
                return {"status": "deployed", "applied": True}

            def build_image(self, target, **kwargs):
                return {"status": "built", "applied": True,
                        "identity": {"image_id": "sha256:" + "c" * 64}}

            def probe(self, target):
                return {
                    "selected_source": getattr(self, "probe_source", "synthetic"),
                    "probed_at": "now",
                    "hsb": {}, "usb": {},
                    "capabilities": {
                        "ptp_active": getattr(self, "probe_ptp_active", False),
                        "rt_kernel": False,
                    },
                }

            def build_apps(self, target, **kwargs):
                return {"status": "built", "applied": True, "identities": {
                    "single_process": "a" * 64, "distributed": "b" * 64,
                }}

            def build_engines(self, target, **kwargs):
                return {"status": "built", "applied": True, "identities": {
                    model: {"path": f"/work/models/da3_{model}_igpu.engine",
                            "engine_sha256": ("d" if model == "DA3-SMALL" else "e") * 64}
                    for model in ("DA3-SMALL", "DA3-BASE")
                }}

            def smoke(self, target, **kwargs):
                return {"ok": True, "applied": True, "topologies": [
                    {"topology": "single_process", "evidence": {"git_dirty": False}},
                    {"topology": "distributed", "evidence": {"git_dirty": False}},
                ]}

        base = self.workflow(FakeSSH())
        workflow = SuccessfulWorkflow(base.repo, base.ssh, base.registry)
        host = workflow.registry.add(alias="device", name="Device", family="igx-thor-t5000")
        workflow.onboard(
            host, apply=True, allow_network=True, approve_image_replace=False,
            approve_sudo=False, allow_unlocked=True, gpu_mode="igpu", gpu_target="igpu",
            hololink_mode="on", cuda_arch="110",
            rebuild_image=False, rebuild_engines=False,
        )
        saved = workflow.registry.resolve(str(host["device_uuid"]))
        self.assertTrue(saved["setup_complete"])
        self.assertEqual(saved["readiness"]["status"], "experimental")
        self.assertEqual(saved["readiness"]["applications"]["distributed"], "ready")
        self.assertEqual(saved["readiness"]["smoke"]["single_process"], "ready")
        self.assertEqual(saved["readiness"]["engine_target"], "igpu")
        self.assertEqual(
            saved["readiness"]["engine_paths"]["DA3-BASE"],
            "/work/models/da3_DA3-BASE_igpu.engine",
        )

        # HSB PTP is qualified per result row.  It must not make an otherwise qualified platform
        # permanently unpromotable merely because onboarding uses a synthetic safety smoke.
        workflow.probe_source = "hsb"
        workflow.probe_ptp_active = True
        hsb_host = workflow.registry.add(
            alias="hsb-device", name="HSB Device", family="igx-thor-t5000"
        )
        workflow.onboard(
            hsb_host, apply=True, allow_network=True, approve_image_replace=False,
            approve_sudo=True, allow_unlocked=False, gpu_mode="igpu", gpu_target="igpu",
            hololink_mode="on", cuda_arch="110",
            rebuild_image=False, rebuild_engines=False,
        )
        hsb_saved = workflow.registry.resolve(str(hsb_host["device_uuid"]))
        self.assertEqual(hsb_saved["readiness"]["status"], "ready")
        self.assertEqual(hsb_saved["readiness"]["family"], "igx-thor-t5000")
        self.assertEqual(hsb_saved["readiness"]["platform_qualification"], "qualified")
        self.assertEqual(
            hsb_saved["readiness"]["ptp"]["status"], "run_verification_required"
        )
        self.assertFalse(hsb_saved["readiness"]["ptp"]["qualified"])


class BuildProfileTests(unittest.TestCase):
    def test_known_family_profiles_and_unknown_override(self):
        expected = {
            "igx-thor-t7000": {
                "gpu_mode": "dgpu", "engine_target": "dgpu",
                "hololink": True, "cuda_arch": "120",
            },
            "igx-thor-t5000": {
                "gpu_mode": "igpu", "engine_target": "igpu",
                "hololink": True, "cuda_arch": "110",
            },
            "dgx-spark": {
                "gpu_mode": "igpu", "engine_target": "gb10",
                "hololink": False, "cuda_arch": "121",
            },
        }
        with tempfile.TemporaryDirectory() as raw:
            workflow = LabWorkflow(REPO, FakeSSH(), HostRegistry(pathlib.Path(raw) / "registry.json"))
            for family, profile in expected.items():
                with self.subTest(family=family):
                    self.assertEqual(workflow.platform_build_profile(family), profile)
                    self.assertEqual(
                        workflow.application_build_options(family, "auto", None),
                        (profile["hololink"], profile["cuda_arch"]),
                    )
                    self.assertEqual(
                        workflow.image_cuda_arch(family, None), profile["cuda_arch"]
                    )
            with self.assertRaises(ValidationError):
                workflow.application_build_options("", "auto", None)
            self.assertEqual(
                workflow.application_build_options("", "off", "125"), (False, "125")
            )
            with self.assertRaises(ValidationError):
                workflow.application_build_options("", "off", "121;$(id)")

    def test_active_ptp_service_is_not_clock_lock_evidence(self):
        qualification = LabWorkflow._ptp_qualification({
            "selected_source": "hsb", "capabilities": {"ptp_active": True},
        })
        self.assertFalse(qualification["qualified"])
        self.assertEqual(qualification["status"], "run_verification_required")

    def test_build_command_contains_explicit_feature_and_architecture(self):
        class BuildSSH(FakeSSH):
            def run(self, target, command, **kwargs):
                self.calls.append((target, command, kwargs))
                return CompletedRemote(0, (
                    "labctl_app_single_sha256=" + "a" * 64 + "\n"
                    "labctl_app_distributed_sha256=" + "b" * 64 + "\n"
                ), "")

        class Workflow(LabWorkflow):
            def _build_inputs(self):
                return {"source_revision": "1" * 40, "hololink_tree_sha256": "2" * 64}

            def _inspect_image(self, target):
                return {
                    "present": True, "schema": "v1", "source_revision": "1" * 40,
                    "hololink_tree_sha256": "2" * 64, "gpu_mode": "igpu",
                    "cuda_arch": "121", "image_id": "sha256:" + "c" * 64,
                }

        with tempfile.TemporaryDirectory() as raw:
            ssh = BuildSSH()
            workflow = Workflow(pathlib.Path(raw), ssh,
                                HostRegistry(pathlib.Path(raw) / "registry.json"))
            result = workflow.build_apps(
                "spark", apply=True, have_hololink=False, cuda_arch="121"
            )
            command = ssh.calls[-1][1]
            self.assertIn("-DHAVE_HOLOLINK=OFF", command)
            self.assertIn("-DCMAKE_CUDA_ARCHITECTURES=121", command)
            self.assertIn("--gpus all --runtime=nvidia", command)
            self.assertIn("sha256:" + "c" * 64, command)
            stop = 'bash "$HOME/determinism-lab/scripts/run_app.sh" stop'
            self.assertIn(stop, command)
            self.assertLess(command.index(stop), command.index("docker run"))
            self.assertNotIn(stop + " || true", command)
            self.assertEqual(result["identities"]["distributed"], "b" * 64)

    def test_image_rebuild_command_restores_backup_and_selects_t7000_dgpu(self):
        class Workflow(LabWorkflow):
            def __post_init__(self):
                pass

            def _build_inputs(self):
                return {
                    "source_revision": "1" * 40,
                    "hololink_tree_sha256": "2" * 64,
                    "content_manifest_sha256": "3" * 64,
                }

            def _inspect_image(self, target):
                return self.identities.pop(0)

        with tempfile.TemporaryDirectory() as raw:
            ssh = FakeSSH()
            workflow = Workflow(pathlib.Path(raw), ssh,
                                HostRegistry(pathlib.Path(raw) / "registry.json"))
            workflow.identities = [
                {"present": True, "image_id": "sha256:" + "9" * 64},
                {
                    "present": True, "schema": "v1", "source_revision": "1" * 40,
                    "hololink_tree_sha256": "2" * 64, "gpu_mode": "dgpu",
                    "cuda_arch": "120", "image_id": "sha256:" + "c" * 64,
                },
            ]
            workflow.build_image(
                "t7000", apply=True, allow_network=True, approve_replace=True,
                gpu_mode="dgpu", cuda_arch="120", force=True,
            )
            command = ssh.calls[-1][1]
            self.assertIn("restore_image", command)
            self.assertIn("trap restore_image EXIT", command)
            self.assertIn("labctl-candidate", command)
            self.assertIn("CUDA_VISIBLE_DEVICES=0 bash docker/build.sh --dgpu", command)
            stop = 'bash "$HOME/determinism-lab/scripts/run_app.sh" stop'
            self.assertIn(stop, command)
            self.assertLess(command.index(stop), command.index("docker/build.sh"))
            self.assertNotIn(stop + " || true", command)

    def test_fresh_auto_onboarding_recognises_and_persists_t7000(self):
        class Workflow(LabWorkflow):
            def platform_build_profile(self, family):
                return {
                    "gpu_mode": "dgpu", "engine_target": "dgpu",
                    "hololink": True, "cuda_arch": "120",
                } if family == "igx-thor-t7000" else None

            def platform_qualification(self, family):
                return "qualified" if family == "igx-thor-t7000" else "experimental"

            def doctor_controller(self): return {"ok": True}
            def doctor_target(self, target):
                return {"ok": True, "facts": {
                    "product": "NVIDIA IGX Thor Developer Kit",
                    "compatible": "nvidia,p3740-0002",
                }}
            def deploy(self, target, **kwargs):
                return {"content_manifest_sha256": "d" * 64, "git_dirty": False}
            def build_image(self, target, **kwargs):
                self.image_args = kwargs
                return {"identity": {"image_id": "sha256:" + "c" * 64}}
            def probe(self, target):
                return {"selected_source": "synthetic", "probed_at": "now", "hsb": {},
                        "usb": {}, "capabilities": {"ptp_active": False, "rt_kernel": False}}
            def build_apps(self, target, **kwargs):
                self.app_args = kwargs
                return {"identities": {"single_process": "a" * 64,
                                       "distributed": "b" * 64}}
            def build_engines(self, target, **kwargs):
                return {"identities": {
                    model: {"path": f"/work/models/da3_{model}_dgpu.engine",
                            "engine_sha256": "e" * 64}
                    for model in ("DA3-SMALL", "DA3-BASE")}}
            def smoke(self, target, **kwargs):
                return {"topologies": [
                    {"topology": "single_process", "evidence": {"git_dirty": False}},
                    {"topology": "distributed", "evidence": {"git_dirty": False}},
                ], "ok": True}

        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            registry = HostRegistry(root / "registry.json")
            host = registry.add(alias="new-device", name="New")
            workflow = Workflow(root, FakeSSH(), registry)
            workflow.onboard(
                host, apply=True, allow_network=True, approve_image_replace=False,
                approve_sudo=False, allow_unlocked=True, gpu_mode="auto", gpu_target="auto",
                hololink_mode="auto", cuda_arch=None,
                rebuild_image=False, rebuild_engines=False,
            )
            saved = registry.resolve(str(host["device_uuid"]))
            self.assertEqual(saved["family"], "igx-thor-t7000")
            self.assertEqual(workflow.image_args["gpu_mode"], "dgpu")
            self.assertEqual(workflow.image_args["cuda_arch"], "120")
            self.assertTrue(workflow.app_args["have_hololink"])
            self.assertEqual(workflow.app_args["cuda_arch"], "120")


class EngineProvenanceTests(unittest.TestCase):
    def metadata(self, model: str, profile=None) -> dict:
        return {
            "schema": "determinism-lab/engine-build/v1",
            "engine": f"da3_{model}_dgpu.engine",
            "engine_sha256": ("a" if model == "DA3-SMALL" else "b") * 64,
            "gpu_target": "dgpu", "model": model,
            "source_revision": "3" * 40, "exporter_revision": "3" * 40,
            "graph_surgeon_revision": "4" * 40,
            "model_repository": f"repo/{model}",
            "model_revision": ("5" if model == "DA3-SMALL" else "6") * 40,
            "dependency_lock_sha256": "7" * 64,
            "constraints_sha256": "8" * 64,
            "image_id": "sha256:" + "c" * 64,
            "cuda_visible_devices": "0",
            "profile": profile or {"minimum": 294, "optimum": 714, "maximum": 1400},
        }

    def workflow(self, metadata):
        class SSH(FakeSSH):
            def run(inner, target, command, **kwargs):
                inner.calls.append((target, command, kwargs))
                lines = []
                for model, key in (("DA3-SMALL", "small"), ("DA3-BASE", "base")):
                    value = metadata[model]
                    lines.extend([
                        f"labctl_engine_{key}_status=present",
                        f"labctl_engine_{key}_sha256={value['engine_sha256']}",
                        f"labctl_engine_{key}_metadata_b64="
                        + base64.b64encode(json.dumps(value).encode()).decode(),
                    ])
                return CompletedRemote(0, "\n".join(lines) + "\n", "")

        class Workflow(LabWorkflow):
            def _build_inputs(self):
                return {
                    "source_revision": "1" * 40, "hololink_tree_sha256": "2" * 64,
                    "exporter_revision": "3" * 40,
                    "graph_surgeon_revision": "4" * 40,
                    "model_repositories": {m: f"repo/{m}" for m in metadata},
                    "model_revisions": {"DA3-SMALL": "5" * 40, "DA3-BASE": "6" * 40},
                    "dependency_lock_sha256": "7" * 64,
                    "constraints_sha256": "8" * 64,
                }
            def _inspect_image(self, target):
                return {"present": True, "schema": "v1", "source_revision": "1" * 40,
                        "hololink_tree_sha256": "2" * 64, "gpu_mode": "dgpu",
                        "cuda_arch": "120", "image_id": "sha256:" + "c" * 64}

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = pathlib.Path(temp.name)
        return Workflow(root, SSH(), HostRegistry(root / "registry.json"))

    def test_exact_engine_provenance_is_reused_and_identity_returned(self):
        metadata = {model: self.metadata(model) for model in ("DA3-SMALL", "DA3-BASE")}
        result = self.workflow(metadata).build_engines(
            "device", apply=False, allow_network=False, gpu_target="dgpu"
        )
        self.assertEqual(result["status"], "already_verified")
        self.assertEqual(result["identities"]["DA3-BASE"]["engine_sha256"], "b" * 64)

    def test_custom_or_stale_profile_is_not_reused(self):
        metadata = {model: self.metadata(model) for model in ("DA3-SMALL", "DA3-BASE")}
        metadata["DA3-BASE"]["profile"] = {"minimum": 14, "optimum": 14, "maximum": 14}
        result = self.workflow(metadata).build_engines(
            "device", apply=False, allow_network=False, gpu_target="dgpu"
        )
        self.assertEqual(result["status"], "provenance_invalid")
        self.assertIn("field-approved", " ".join(result["errors"]))

    def test_engine_built_on_wrong_visible_device_is_not_reused(self):
        metadata = {model: self.metadata(model) for model in ("DA3-SMALL", "DA3-BASE")}
        metadata["DA3-BASE"]["cuda_visible_devices"] = "1"
        result = self.workflow(metadata).build_engines(
            "device", apply=False, allow_network=False, gpu_target="dgpu"
        )
        self.assertEqual(result["status"], "provenance_invalid")
        self.assertIn("cuda_visible_devices", " ".join(result["errors"]))

    def test_engine_build_requires_verified_stop_before_gpu_mutation(self):
        metadata = {model: self.metadata(model) for model in ("DA3-SMALL", "DA3-BASE")}
        workflow = self.workflow(metadata)
        result = workflow.build_engines(
            "device", apply=True, allow_network=True, gpu_target="dgpu", force=True
        )
        self.assertEqual(result["status"], "built")
        commands = [command for _target, command, _kwargs in workflow.ssh.calls
                    if "build_engine_da3.sh" in command]
        self.assertEqual(len(commands), 1)
        command = commands[0]
        stop = 'bash "$HOME/determinism-lab/scripts/run_app.sh" stop'
        self.assertIn(stop, command)
        self.assertLess(command.index(stop), command.index("docker run"))
        self.assertNotIn(stop + " || true", command)


class SmokeEvidenceTests(unittest.TestCase):
    def validate(self, sidecar, *, records=None, ai=None, frames=30, **overrides):
        device_uuid = overrides.pop("device_uuid", sidecar.get("device_uuid", str(uuid.uuid4())))
        load = overrides.pop("load", bool(sidecar.get("load")))
        return validate_smoke_evidence(
            REPO,
            critical_b64=records or encoded_records(frames),
            sidecar_b64=encoded_sidecar(sidecar),
            ai_b64=(ai if ai is not None else
                    (encoded_records(frames, ai_only=True) if load else None)),
            device_uuid=device_uuid,
            host_id=overrides.pop("host_id", 1),
            distributed=overrides.pop("distributed", bool(sidecar.get("distributed"))),
            load=load,
            expected_frames=frames,
            expected_image_id=overrides.pop("expected_image_id", "sha256:" + "c" * 64),
            expected_deployment_manifest_sha256=overrides.pop(
                "expected_deployment_manifest_sha256", "d" * 64
            ),
            expected_binary_sha256=overrides.pop("expected_binary_sha256", "b" * 64),
            expected_engine_path=overrides.pop("expected_engine_path", None),
            expected_engine_sha256=overrides.pop("expected_engine_sha256", None),
            **overrides,
        )

    def test_valid_fixed_n_single_process_evidence(self):
        device = str(uuid.uuid4())
        result = self.validate(valid_sidecar(device), device_uuid=device)
        self.assertEqual(result["records"], 30)
        self.assertFalse(result["git_dirty"])

    def test_load_smoke_reports_and_validates_observed_ai_admission_drops(self):
        device = str(uuid.uuid4())
        sidecar = valid_sidecar(device, load=True)
        drops = [i // 3 for i in range(30)]
        result = self.validate(
            sidecar, device_uuid=device, load=True,
            ai=encoded_records(30, ai_only=True, ai_drops=drops),
            expected_engine_path=sidecar["engine_path"],
            expected_engine_sha256=sidecar["engine_sha256"],
        )
        self.assertEqual(result["ai_admission_drops_observed"], 9)
        self.assertEqual(result["ai_input_attempts_observed"], 39)

        regressed = list(drops)
        regressed[20] = 0
        with self.assertRaisesRegex(ValidationError, "regressed"):
            self.validate(
                sidecar, device_uuid=device, load=True,
                ai=encoded_records(30, ai_only=True, ai_drops=regressed),
                expected_engine_path=sidecar["engine_path"],
                expected_engine_sha256=sidecar["engine_sha256"],
            )

    def test_garbage_records_and_empty_sidecar_fail_closed(self):
        device = str(uuid.uuid4())
        with self.assertRaises(ValidationError):
            self.validate(valid_sidecar(device), device_uuid=device,
                          records=base64.b64encode(b"garbage").decode())
        with self.assertRaises(ValidationError):
            self.validate({}, device_uuid=device, records=encoded_records(30))

    def test_identity_hash_and_engine_mismatches_are_rejected(self):
        device = str(uuid.uuid4())
        sidecar = valid_sidecar(device, distributed=True, load=True)
        ai = encoded_records(30, ai_only=True)
        common = {
            "device_uuid": device, "distributed": True, "load": True, "ai": ai,
            "expected_engine_path": sidecar["engine_path"],
            "expected_engine_sha256": sidecar["engine_sha256"],
        }
        self.validate(sidecar, **common)
        for key, value in (
            ("device_uuid", str(uuid.uuid4())),
            ("image_id", "sha256:" + "f" * 64),
            ("deployment_manifest_sha256", "f" * 64),
            ("engine_sha256", "f" * 64),
        ):
            changed = dict(sidecar)
            changed[key] = value
            if key == "image_id":
                changed["image_digest"] = value
            with self.subTest(key=key), self.assertRaises(ValidationError):
                self.validate(changed, **common)

    def test_short_run_wrong_types_git_revision_and_uuid_version_are_rejected(self):
        device = str(uuid.uuid4())
        base = valid_sidecar(device, frames=40)
        with self.assertRaises(ValidationError):
            self.validate(base, device_uuid=device, frames=40, records=encoded_records(30))
        for key, value in (
            ("manifest_complete", 1),
            ("host_id", True),
            ("git_revision", "a" * 64),
            ("run_uuid", str(uuid.uuid1())),
            ("git_dirty", 0),
            ("fps", "60"),
        ):
            changed = dict(base)
            changed[key] = value
            with self.subTest(key=key), self.assertRaises(ValidationError):
                self.validate(changed, device_uuid=device, frames=40,
                              host_id=True if key == "host_id" else 1)

    def test_synthetic_frame_gaps_and_wrong_ai_model_are_rejected(self):
        device = str(uuid.uuid4())
        raw = base64.b64decode(encoded_records(30))
        record = struct.Struct("<QqqqqqQq")
        values = list(record.unpack_from(raw, 10 * record.size))
        values[0] += 1
        changed = bytearray(raw)
        record.pack_into(changed, 10 * record.size, *values)
        with self.assertRaisesRegex(ValidationError, "contiguous"):
            self.validate(valid_sidecar(device), device_uuid=device,
                          records=base64.b64encode(changed).decode())
        load = valid_sidecar(device, load=True)
        load["ai_model"] = "DA3-SMALL"
        with self.assertRaisesRegex(ValidationError, "DA3-BASE"):
            self.validate(
                load, device_uuid=device, load=True,
                expected_engine_path=load["engine_path"],
                expected_engine_sha256=load["engine_sha256"],
            )

    def test_smoke_host_id_boundaries(self):
        with tempfile.TemporaryDirectory() as raw:
            workflow = LabWorkflow(pathlib.Path(raw), FakeSSH(),
                                   HostRegistry(pathlib.Path(raw) / "registry.json"))
            device = str(uuid.uuid4())
            for value in (0, 256, -1, True):
                with self.subTest(value=value), self.assertRaises(ValidationError):
                    workflow.smoke("device", host_id=value, device_uuid=device, apply=False)
            self.assertEqual(workflow.smoke(
                "device", host_id=255, device_uuid=device, apply=False
            )["status"], "dry_run")


class LegacyClient(DashboardClient):
    def __init__(self, payload):
        super().__init__("http://127.0.0.1:8000")
        self.payload = payload

    def request(self, method, path, payload=None, **kwargs):
        if "bundle" in path:
            return b"legacy csv", "text/csv"
        return json.dumps(self.payload).encode(), "application/json"


class DashboardClientTests(unittest.TestCase):
    def test_legacy_export_becomes_explicitly_unverified_bundle(self):
        with tempfile.TemporaryDirectory() as raw:
            destination = pathlib.Path(raw) / "bundle.zip"
            LegacyClient([{"p99": 3.0}]).export_bundle(destination)
            with __import__("zipfile").ZipFile(destination) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual(manifest["verification"], "legacy_unverified")
                self.assertIn("SHA256SUMS", archive.namelist())

    def test_primary_session_token_meta_and_header(self):
        class Response:
            status = 200

            def __init__(self, body, content_type="text/html"):
                self.body = body
                self.headers = email.message.Message()
                self.headers["Content-Type"] = content_type

            def read(self, _limit=None):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        requests = []

        def open_fake(request, timeout=None):
            requests.append(request)
            if request.full_url.endswith("/api/session"):
                return Response(b"{}", "application/json")
            if request.get_method() == "GET":
                return Response(b'<meta name="determinism-token" content="secret">')
            return Response(b'{"ok":true}', "application/json")

        client = DashboardClient("http://127.0.0.1:8000")
        with mock.patch("urllib.request.urlopen", side_effect=open_fake):
            client.post_json("/benchmark", {"action": "stop"})
        post = requests[-1]
        self.assertEqual(post.get_header("X-determinism-token"), "secret")

    def test_v4l2_is_canonical_probe_output(self):
        fake = FakeSSH(usb=True)
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            workflow = LabWorkflow(root, fake, HostRegistry(root / "registry.json"))
            self.assertEqual(workflow.probe("device")["selected_source"], "v4l2")

    def test_dashboard_url_is_strictly_loopback_origin(self):
        for url in (
            "https://example.com:8000", "http://user@127.0.0.1:8000",
            "https://127.0.0.1:8000",
            "http://127.0.0.1:8000/path", "http://127.0.0.1:99999",
            "http://localhost:8000/#token",
        ):
            with self.subTest(url=url), self.assertRaises(LabctlError):
                DashboardClient(url, token="secret")
        for url in ("http://localhost:8000", "http://127.0.0.1", "http://[::1]:8000"):
            DashboardClient(url)

    def test_host_and_experiment_selection_is_never_silently_widened(self):
        client = DashboardClient("http://127.0.0.1:8000")
        with self.assertRaisesRegex(LabctlError, "either --host or --experiment-id"):
            client.benchmark_run(1, [7])

    def test_invalid_benchmark_registration_counts_never_reach_the_dashboard(self):
        client = DashboardClient("http://127.0.0.1:8000")
        cases = (
            (0, 2000, "repeats must be an integer between 1 and 20"),
            (21, 2000, "repeats must be an integer between 1 and 20"),
            (True, 2000, "repeats must be an integer between 1 and 20"),
            (3, 99, "samples must be an integer between 100 and 50000"),
            (3, 50001, "samples must be an integer between 100 and 50000"),
        )
        with mock.patch.object(client, "post_json") as post:
            for repeats, samples, message in cases:
                with self.subTest(repeats=repeats, samples=samples), \
                        self.assertRaisesRegex(LabctlError, message):
                    client.benchmark_register(1, {}, "", repeats, samples)
            post.assert_not_called()

    def test_invalid_benchmark_labels_never_reach_the_dashboard(self):
        client = DashboardClient("http://127.0.0.1:8000")
        cases = (
            (7, "label must be a string"),
            ("line\nbreak", "control characters"),
            ("x" * 121, "at most 120"),
            ("\ud800", "valid UTF-8"),
        )
        with mock.patch.object(client, "post_json") as post:
            for label, message in cases:
                with self.subTest(label=repr(label)), self.assertRaisesRegex(LabctlError, message):
                    client.benchmark_register(1, {}, label, 1, 2000)
            post.assert_not_called()

    def test_bundle_verifier_rejects_missing_mismatch_and_path_traversal(self):
        def bundle(files):
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w") as archive:
                for name, data in files.items():
                    archive.writestr(name, data)
            return output.getvalue()

        manifest = b'{"schema":"determinism-lab/result-bundle/v1"}'
        with self.assertRaises(LabctlError):
            DashboardClient._verify_bundle(bundle({"manifest.json": manifest}))
        mismatch = bundle({
            "manifest.json": manifest,
            "SHA256SUMS": b"0" * 64 + b"  manifest.json\n",
        })
        with self.assertRaisesRegex(LabctlError, "mismatch"):
            DashboardClient._verify_bundle(mismatch)
        traversal_payload = b"bad"
        traversal = bundle({
            "manifest.json": manifest,
            "../secret": traversal_payload,
            "SHA256SUMS": (
                f"{__import__('hashlib').sha256(manifest).hexdigest()}  manifest.json\n"
                f"{__import__('hashlib').sha256(traversal_payload).hexdigest()}  ../secret\n"
            ).encode(),
        })
        with self.assertRaisesRegex(LabctlError, "unsafe path"):
            DashboardClient._verify_bundle(traversal)

    def test_invalid_download_does_not_replace_existing_bundle(self):
        class BrokenClient(DashboardClient):
            def request(self, method, path, payload=None, **kwargs):
                return b"PK\x03\x04broken", "application/zip"

        with tempfile.TemporaryDirectory() as raw:
            destination = pathlib.Path(raw) / "bundle.zip"
            destination.write_bytes(b"keep")
            with self.assertRaises(LabctlError):
                BrokenClient("http://127.0.0.1:8000").export_bundle(destination)
            self.assertEqual(destination.read_bytes(), b"keep")


class CliTests(unittest.TestCase):
    def test_benchmark_run_selectors_are_mutually_exclusive_before_preview_or_apply(self):
        for apply in (False, True):
            with self.subTest(apply=apply):
                argv = ["benchmark", "run", "--host", "device",
                        "--experiment-id", "7"]
                if apply:
                    argv.append("--apply")
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                    main(argv)
                self.assertEqual(raised.exception.code, 2)
                self.assertIn("--host", stderr.getvalue())
                self.assertIn("--experiment-id", stderr.getvalue())

    def test_benchmark_registration_bounds_match_in_preview_and_apply(self):
        cases = (
            ("--repeats", "0", "repeats must be an integer between 1 and 20"),
            ("--repeats", "21", "repeats must be an integer between 1 and 20"),
            ("--samples", "99", "samples must be an integer between 100 and 50000"),
            ("--samples", "50001", "samples must be an integer between 100 and 50000"),
        )
        for flag, value, message in cases:
            for apply in (False, True):
                with self.subTest(flag=flag, value=value, apply=apply):
                    argv = ["benchmark", "register", "device", "--config", "{}",
                            flag, value]
                    if apply:
                        argv.append("--apply")
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        rc = main(argv)
                    self.assertEqual(rc, 2)
                    self.assertIn(message, stderr.getvalue())

    def test_benchmark_label_contract_matches_in_preview_and_apply(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            HostRegistry(registry_path).add(alias="device", name="Device")
            for label, message in (
                ("line\nbreak", "control characters"),
                ("x" * 121, "at most 120"),
                ("\ud800", "valid UTF-8"),
            ):
                for apply in (False, True):
                    argv = ["--registry", str(registry_path), "benchmark", "register", "device",
                            "--config", "{}", "--label", label]
                    if apply:
                        argv.append("--apply")
                    stderr = io.StringIO()
                    with self.subTest(label=repr(label), apply=apply), \
                            contextlib.redirect_stderr(stderr):
                        self.assertEqual(main(argv), 2)
                    self.assertIn(message, stderr.getvalue())

    def test_benchmark_registration_preview_matches_submitted_counts(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            host = HostRegistry(registry_path).add(alias="device", name="Device")
            common = [
                "--json", "--registry", str(registry_path), "benchmark", "register", "device",
                "--config", '{"source":"sim"}', "--label", "boundary",
                "--repeats", "20", "--samples", "50000",
            ]
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(main(common), 0)
            preview = json.loads(stdout.getvalue())
            self.assertEqual(
                (preview["repeats"], preview["samples"], preview["label"]),
                (20, 50000, "boundary"),
            )

            with (
                mock.patch.object(
                    DashboardClient, "benchmark_register", return_value={"ok": True}
                ) as register,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(main([*common, "--apply"]), 0)
            register.assert_called_once_with(
                int(host["host_id"]), {"source": "sim"}, "boundary", 20, 50000)

    def test_benchmark_config_schema_matches_in_preview_and_apply(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            HostRegistry(registry_path).add(alias="device", name="Device")
            common = [
                "--repo", str(REPO), "--registry", str(registry_path),
                "benchmark", "register", "device", "--config", '{"sim_fsp":60}',
            ]
            with mock.patch.object(DashboardClient, "benchmark_register") as register:
                for apply in (False, True):
                    stderr = io.StringIO()
                    argv = [*common, "--apply"] if apply else common
                    with self.subTest(apply=apply), contextlib.redirect_stderr(stderr):
                        self.assertEqual(main(argv), 2)
                    self.assertIn("unknown run request field(s): sim_fsp", stderr.getvalue())
            register.assert_not_called()

    def test_benchmark_config_file_accepts_windows_bom_encodings(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            registry_path = root / "registry.json"
            HostRegistry(registry_path).add(alias="device", name="Device")
            for name, payload in (
                ("utf8-bom.json", b"\xef\xbb\xbf{\"source\":\"sim\"}"),
                ("utf16.json", '{"source":"sim"}'.encode("utf-16")),
            ):
                path = root / name
                path.write_bytes(payload)
                with self.subTest(name=name), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(main([
                        "--repo", str(REPO), "--registry", str(registry_path),
                        "benchmark", "register", "device", "--config-file", str(path),
                    ]), 0)

    def test_dashboard_forwards_registry_and_every_openssh_option(self):
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            registry = root / "custom registry.json"
            config = root / "ssh config"
            identity = root / "identity key"
            completed = mock.Mock(returncode=0)
            with mock.patch("labctl.cli.subprocess.run", return_value=completed) as run:
                rc = main([
                    "--repo", str(REPO), "--registry", str(registry),
                    "--ssh-config", str(config), "--identity", str(identity),
                    "--port", "2222", "--proxy-jump", "jump-host",
                    "dashboard", "--http-port", "8123", "--hosts", "1,2",
                ])
            self.assertEqual(rc, 0)
            command = run.call_args.args[0]
            self.assertEqual(command[:2], [__import__("sys").executable,
                                           str(REPO / "dashboard/server/server.py")])
            expected = {
                "--registry": str(registry.resolve()),
                "--ssh-config": str(config.resolve()),
                "--identity": str(identity.resolve()),
                "--ssh-port": "2222",
                "--proxy-jump": "jump-host",
                "--http-port": "8123",
                "--hosts": "1,2",
            }
            for flag, value in expected.items():
                self.assertEqual(command[command.index(flag) + 1], value)
            self.assertEqual(
                run.call_args.kwargs["env"]["DETERMINISM_LAB_REGISTRY"],
                str(registry.resolve()),
            )

    def test_dashboard_ctrl_c_exits_cleanly_without_a_traceback(self):
        stderr = io.StringIO()
        with mock.patch("labctl.cli.subprocess.run", side_effect=KeyboardInterrupt), \
                contextlib.redirect_stderr(stderr):
            rc = main(["--repo", str(REPO), "dashboard", "--http-port", "8123"])
        self.assertEqual(rc, 130)
        self.assertEqual(stderr.getvalue(), "labctl: interrupted\n")

    def test_host_add_dry_run_does_not_create_registry(self):
        with tempfile.TemporaryDirectory() as raw:
            registry = pathlib.Path(raw) / "registry.json"
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                rc = main(["--registry", str(registry), "host", "add", "device",
                           "--name", "Device"])
            self.assertEqual(rc, 0)
            self.assertFalse(registry.exists())
            self.assertIn("dry_run", output.getvalue())

    def test_host_add_apply_creates_uuid(self):
        with tempfile.TemporaryDirectory() as raw:
            registry = pathlib.Path(raw) / "registry.json"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = main(["--registry", str(registry), "host", "add", "device",
                           "--name", "Device", "--apply"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(registry.read_text())[0]["device_uuid"])

    def test_corrupt_registry_never_falls_through_to_raw_ssh_target(self):
        with tempfile.TemporaryDirectory() as raw:
            registry = pathlib.Path(raw) / "registry.json"
            registry.write_text("{broken")
            with mock.patch("labctl.ssh.OpenSSH.run") as remote, \
                    contextlib.redirect_stderr(io.StringIO()):
                rc = main(["--registry", str(registry), "probe", "device"])
            self.assertEqual(rc, 2)
            remote.assert_not_called()

    def test_explicit_zero_smoke_host_id_is_not_replaced_by_registry_id(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            registry = HostRegistry(registry_path)
            registry.add(alias="device", name="Device")
            with contextlib.redirect_stderr(io.StringIO()):
                rc = main(["--registry", str(registry_path), "smoke", "device",
                           "--host-id", "0"])
            self.assertEqual(rc, 2)

    def test_standalone_lifecycle_composes_current_identities_for_load_smoke(self):
        with tempfile.TemporaryDirectory() as raw:
            registry_path = pathlib.Path(raw) / "registry.json"
            registry = HostRegistry(registry_path)
            host = registry.add(
                alias="device", name="Device", family="igx-thor-t5000"
            )
            registry.set_probe(str(host["device_uuid"]), {
                "selected_source": "synthetic", "probed_at": "now",
                "capabilities": {"rt_kernel": False}, "hsb": {}, "usb": {},
            })

            def seed(readiness):
                readiness["clock_lock"] = "ready"
                return False

            registry.mutate_readiness(str(host["device_uuid"]), seed)
            deployment = {
                "status": "deployed", "applied": True,
                "manifest_sha256": "a" * 64,
                "content_manifest_sha256": "d" * 64,
                "git_revision": "1" * 40, "git_dirty": False,
            }
            image_identity = {
                "image_id": "sha256:" + "c" * 64,
                "gpu_mode": "igpu", "cuda_arch": "110",
            }
            applications = {"single_process": "2" * 64, "distributed": "3" * 64}
            engines = {
                model: {
                    "path": f"/work/models/da3_{model}_igpu.engine",
                    "engine_sha256": ("4" if model == "DA3-SMALL" else "5") * 64,
                }
                for model in ("DA3-SMALL", "DA3-BASE")
            }
            smoke_arguments = {}

            def smoke(_workflow, _target, **kwargs):
                smoke_arguments.update(kwargs)
                return {"ok": True, "applied": True, "topologies": [
                    {"topology": "single_process", "evidence": {"git_dirty": False}},
                    {"topology": "distributed", "evidence": {"git_dirty": False}},
                ]}

            common = ["--repo", str(REPO), "--registry", str(registry_path)]
            with mock.patch.object(LabWorkflow, "deploy", return_value=deployment), \
                    mock.patch.object(LabWorkflow, "build_image", return_value={
                        "status": "built", "applied": True, "gpu_mode": "igpu",
                        "cuda_arch": "110", "identity": image_identity,
                    }), \
                    mock.patch.object(LabWorkflow, "build_apps", return_value={
                        "status": "built", "applied": True, "have_hololink": True,
                        "cuda_arch": "110", "identities": applications,
                    }), \
                    mock.patch.object(LabWorkflow, "build_engines", return_value={
                        "status": "built", "applied": True, "gpu_target": "igpu",
                        "identities": engines,
                    }), \
                    mock.patch.object(LabWorkflow, "smoke", autospec=True, side_effect=smoke), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(common + ["deploy", "device", "--apply"]), 0)
                after_deploy = registry.resolve(str(host["device_uuid"]))["readiness"]
                self.assertEqual(after_deploy["applications"]["single_process"], "stale")
                self.assertNotIn("application_identities", after_deploy)
                self.assertEqual(main(common + [
                    "build-image", "device", "--gpu-mode", "igpu", "--apply",
                    "--allow-network",
                ]), 0)
                after_image = registry.resolve(str(host["device_uuid"]))["readiness"]
                self.assertEqual(after_image["engines"]["DA3-BASE"], "stale")
                self.assertNotIn("engine_identities", after_image)
                self.assertEqual(main(common + ["build-apps", "device", "--apply"]), 0)
                after_apps = registry.resolve(str(host["device_uuid"]))["readiness"]
                self.assertEqual(after_apps["application_identities"], applications)
                self.assertEqual(after_apps["smoke"]["single_process"], "stale")
                self.assertEqual(main(common + [
                    "build-engines", "device", "--gpu-target", "igpu", "--apply",
                    "--allow-network",
                ]), 0)
                after_engines = registry.resolve(str(host["device_uuid"]))["readiness"]
                self.assertEqual(after_engines["engine_identities"], engines)
                self.assertEqual(after_engines["smoke"]["distributed"], "stale")
                self.assertEqual(main(common + ["smoke", "device", "--load", "--apply"]), 0)

            self.assertEqual(smoke_arguments["image_id"], image_identity["image_id"])
            self.assertEqual(
                smoke_arguments["deployment_manifest_sha256"],
                deployment["content_manifest_sha256"],
            )
            self.assertEqual(smoke_arguments["binary_identities"], applications)
            self.assertEqual(
                smoke_arguments["engine_sha256"], engines["DA3-BASE"]["engine_sha256"]
            )
            saved = registry.resolve(str(host["device_uuid"]))
            self.assertTrue(saved["setup_complete"])
            self.assertEqual(saved["readiness"]["status"], "ready")
            self.assertEqual(saved["readiness"]["smoke"]["load"], True)
            self.assertEqual(
                set(saved["readiness"]["smoke_evidence"]),
                {"single_process", "distributed"},
            )


if __name__ == "__main__":
    unittest.main()
