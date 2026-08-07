#!/usr/bin/env python3
"""Prepare and run a finite custom application using host-span/v1 evidence.

Commands are always executed as an argv vector without a shell.  The application receives its
artifact path, capacity, sample range, and span IDs through ``DETERMINISM_LAB_*`` environment
variables and must finalize the versioned recorder before returning success.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import stat
import subprocess
import sys
import threading
import time


ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from labctl.host_span_artifact import (  # noqa: E402
    HostSpanArtifactError,
    evidence_file_sha256,
    executable_identity,
    run_instrumented,
    write_config,
)


_MAX_GIT_LIST_BYTES = 4 * 1024 * 1024
_MAX_SOURCE_FILES = 20_000
_MAX_SOURCE_TOTAL_BYTES = 512 * 1024 * 1024
_MAX_SOURCE_FILE_BYTES = 32 * 1024 * 1024


def _git_bytes(root: pathlib.Path, arguments: list[str], label: str) -> bytes:
    """Return bounded Git evidence without allowing an unbounded temp file.

    Git path/status output is controlled by the inspected checkout.  Draining both pipes in
    parallel avoids the usual subprocess deadlock, while killing at the first over-limit chunk
    makes the 4 MiB promise a real I/O bound rather than a post-hoc size check.
    """
    argv = ["git", "-C", str(root), *arguments]
    try:
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise HostSpanArtifactError(f"workspace {label} is unavailable: {exc}") from exc

    buffers = [bytearray(), bytearray()]
    exceeded = threading.Event()

    def drain(index: int, stream) -> None:
        try:
            while stream is not None:
                chunk = stream.read(64 * 1024)
                if not chunk:
                    return
                room = _MAX_GIT_LIST_BYTES - len(buffers[index])
                if len(chunk) > room:
                    if room > 0:
                        buffers[index].extend(chunk[:room])
                    exceeded.set()
                    return
                buffers[index].extend(chunk)
        except (OSError, ValueError):
            # The controller may close a pipe after terminating an over-limit/timed-out child.
            return

    readers = [
        threading.Thread(target=drain, args=(0, process.stdout), daemon=True),
        threading.Thread(target=drain, args=(1, process.stderr), daemon=True),
    ]
    for reader in readers:
        reader.start()

    deadline = time.monotonic() + 30
    timed_out = False
    while process.poll() is None and not exceeded.is_set():
        if time.monotonic() >= deadline:
            timed_out = True
            break
        time.sleep(0.01)
    if process.poll() is None:
        process.kill()
    try:
        returncode = process.wait(timeout=5)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.wait()
        raise HostSpanArtifactError(
            f"workspace {label} did not stop after its evidence deadline"
        ) from exc
    for reader in readers:
        reader.join(timeout=2)
    for reader, stream in zip(readers, (process.stdout, process.stderr), strict=True):
        if not reader.is_alive() and stream is not None:
            stream.close()

    if timed_out:
        raise HostSpanArtifactError(f"workspace {label} timed out after 30 seconds")
    if exceeded.is_set():
        raise HostSpanArtifactError(f"workspace {label} exceeds the 4 MiB evidence bound")
    if any(reader.is_alive() for reader in readers):
        raise HostSpanArtifactError(f"workspace {label} output did not close")
    stdout, stderr = bytes(buffers[0]), bytes(buffers[1])
    if returncode != 0:
        detail = stderr[-2000:].decode("utf-8", errors="replace").strip()
        raise HostSpanArtifactError(
            f"workspace {label} failed with exit {returncode}"
            + (f": {detail}" if detail else "")
        )
    return stdout


def _validate_directory_chain(root: pathlib.Path, path: pathlib.Path) -> None:
    """Reject writable/unowned POSIX parents that could swap a reviewed path."""
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise HostSpanArtifactError("workspace path escapes its root") from exc
    if not hasattr(os, "getuid"):
        return
    current = root
    directories = [root, *(root / pathlib.Path(*relative.parts[:index])
                            for index in range(1, len(relative.parts)))]
    for current in directories:
        try:
            info = current.lstat()
        except OSError as exc:
            raise HostSpanArtifactError(
                f"workspace directory is unavailable: {current}: {exc}") from exc
        if (not stat.S_ISDIR(info.st_mode) or current.is_symlink()
                or info.st_uid != os.getuid() or info.st_mode & 0o022):
            raise HostSpanArtifactError(
                f"workspace directory must be user-owned and not group/world writable: {current}"
            )


def _hash_source_file(
    root: pathlib.Path, path: pathlib.Path, label: str,
) -> tuple[int, bytes]:
    _validate_directory_chain(root, path)
    flags = (os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise HostSpanArtifactError(f"workspace source is unavailable: {label}: {exc}") from exc
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise HostSpanArtifactError(f"workspace source path is not regular: {label}")
        if before.st_size > _MAX_SOURCE_FILE_BYTES:
            raise HostSpanArtifactError(
                f"workspace source file exceeds {_MAX_SOURCE_FILE_BYTES} bytes: {label}"
            )
        digest = hashlib.sha256()
        remaining = before.st_size
        while remaining:
            chunk = os.read(descriptor, min(1024 * 1024, remaining))
            if not chunk:
                raise HostSpanArtifactError(f"workspace source was truncated: {label}")
            remaining -= len(chunk)
            digest.update(chunk)
        if os.read(descriptor, 1):
            raise HostSpanArtifactError(f"workspace source grew while hashing: {label}")
        after = os.fstat(descriptor)
        if ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)):
            raise HostSpanArtifactError(f"workspace source changed while hashing: {label}")
        return before.st_size, digest.digest()
    finally:
        os.close(descriptor)


def _git_identity(workspace: str) -> tuple[str, bool, str]:
    """Bind HEAD and the exact bounded non-ignored working-tree bytes.

    A porcelain status alone cannot detect a second edit to a file that was already dirty before
    the run. Hashing every tracked and untracked, non-ignored path closes that gap while retaining
    strict file-count/byte bounds. Dirty nested submodules are rejected because the parent status
    cannot bind their changing bytes safely.
    """
    root = pathlib.Path(workspace)
    if root.is_symlink() or not root.is_dir():
        raise HostSpanArtifactError("workspace must be an existing non-symlink directory")
    try:
        root = root.resolve(strict=True)
        _validate_directory_chain(root, root)
        revision = _git_bytes(
            root, ["rev-parse", "--verify", "HEAD^{commit}"], "Git revision",
        ).strip().decode("ascii")
        status = _git_bytes(
            root, ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
            "Git status",
        )
        listed = _git_bytes(
            root, ["ls-files", "-co", "--exclude-standard", "-z"],
            "Git source listing",
        )
    except (OSError, UnicodeDecodeError) as exc:
        raise HostSpanArtifactError(f"workspace Git identity is unavailable: {exc}") from exc
    if (len(revision) not in {40, 64}
            or any(character not in "0123456789abcdef" for character in revision)):
        raise HostSpanArtifactError("workspace Git revision is not a lowercase commit identity")

    raw_paths = [item for item in listed.split(b"\0") if item]
    if len(raw_paths) > _MAX_SOURCE_FILES:
        raise HostSpanArtifactError(
            f"workspace source state exceeds the {_MAX_SOURCE_FILES}-file bound"
        )
    try:
        paths = sorted({item.decode("utf-8") for item in raw_paths})
    except UnicodeDecodeError as exc:
        raise HostSpanArtifactError("workspace source paths must be UTF-8") from exc
    if len(paths) != len(raw_paths):
        raise HostSpanArtifactError("workspace Git source listing contains duplicate paths")

    state = hashlib.sha256()
    state.update(b"determinism-lab/source-state/v1\0")
    state.update(revision.encode("ascii") + b"\0")
    state.update(hashlib.sha256(status).digest())
    total_bytes = 0
    for value in paths:
        relative = pathlib.PurePosixPath(value)
        if (not value or relative.is_absolute() or ".." in relative.parts
                or relative.as_posix() != value
                or any(ord(character) < 32 or ord(character) == 127 for character in value)):
            raise HostSpanArtifactError(f"workspace Git path is unsafe: {value!r}")
        candidate = root.joinpath(*relative.parts)
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise HostSpanArtifactError("workspace Git path escapes its root") from exc
        state.update(value.encode("utf-8") + b"\0")
        if candidate.is_symlink():
            raise HostSpanArtifactError(
                f"workspace source symlinks are unsupported in phase 1: {value}"
            )
        if not candidate.exists():
            state.update(b"missing\0")
            continue
        info = candidate.stat()
        if stat.S_ISDIR(info.st_mode):
            _validate_directory_chain(root, candidate)
            if (hasattr(os, "getuid")
                    and (info.st_uid != os.getuid() or info.st_mode & 0o022)):
                raise HostSpanArtifactError(
                    "nested Git workspace must be user-owned and not group/world writable: "
                    f"{value}"
                )
            sub_revision = _git_bytes(
                candidate, ["rev-parse", "--verify", "HEAD^{commit}"],
                f"submodule revision for {value}",
            ).strip()
            sub_status = _git_bytes(
                candidate, ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
                f"submodule status for {value}",
            )
            if sub_status:
                raise HostSpanArtifactError(
                    f"dirty nested Git workspace is unsupported during a finite run: {value}"
                )
            state.update(b"submodule\0" + sub_revision + b"\0")
            continue
        size, digest = _hash_source_file(root, candidate, value)
        total_bytes += size
        if total_bytes > _MAX_SOURCE_TOTAL_BYTES:
            raise HostSpanArtifactError(
                f"workspace source state exceeds {_MAX_SOURCE_TOTAL_BYTES} bytes"
            )
        state.update(b"file\0" + str(size).encode("ascii") + b"\0" + digest)
    return revision, bool(status), state.hexdigest()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser(
        "prepare", help="bind an approved pre-patch instrumentation plan to a run config")
    prepare.add_argument("--workspace", required=True)
    prepare.add_argument("--plan", required=True)
    prepare.add_argument("--output", required=True)

    inspect = commands.add_parser(
        "inspect", help="read one bounded Git/executable identity without running it")
    inspect.add_argument("--workspace", required=True)
    inspect.add_argument("--executable", required=True)
    inspect.add_argument("--expected-source-revision")
    inspect.add_argument(
        "--expected-source-dirty", choices=("clean", "dirty"))
    inspect.add_argument("--expected-source-state-sha256")
    inspect.add_argument("--expected-executable-sha256")

    run = commands.add_parser("run", help="execute one finite instrumented argv")
    run.add_argument("--workspace", required=True)
    run.add_argument("--config", required=True)
    run.add_argument(
        "--config-sha256", required=True,
        help="exact lowercase SHA-256 printed by prepare for this no-overwrite config",
    )
    run.add_argument("--executable", required=True)
    run.add_argument("--results-dir", required=True)
    run.add_argument("--host-id", required=True, type=int)
    run.add_argument("--device-uuid", required=True)
    run.add_argument("--source", required=True, choices=("hsb", "v4l2", "synthetic"))
    run.add_argument("--samples", required=True, type=int)
    run.add_argument("--sample-start", type=int, default=0)
    run.add_argument("--timeout", type=int, default=3600)
    run.add_argument("--expected-source-revision", required=True)
    run.add_argument(
        "--expected-source-dirty", required=True, choices=("clean", "dirty"))
    run.add_argument("--expected-source-state-sha256", required=True)
    run.add_argument("--expected-executable-sha256", required=True)
    run.add_argument("--approval-request-sha256", required=True)
    run.add_argument("--source-binding-sha256", required=True)
    run.add_argument(
        "--runtime-kind", required=True,
        choices=("native", "managed-hololink-container"),
    )
    run.add_argument("--runtime-image-id")
    run.add_argument("arguments", nargs=argparse.REMAINDER)
    return root


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "prepare":
            config = write_config(args.plan, args.output, workspace=args.workspace)
            config_sha256 = hashlib.sha256(pathlib.Path(args.output).read_bytes()).hexdigest()
            print(json.dumps({
                "ok": True, "action": "prepare", "output": args.output,
                "application_id": config["application_id"],
                "span_ids": [row["id"] for row in config["spans"]],
                "config_sha256": config_sha256,
            }, sort_keys=True))
            return 0

        if args.command == "inspect":
            revision, dirty, source_state = _git_identity(args.workspace)
            executable, executable_sha256 = executable_identity(
                args.executable, working_directory=args.workspace,
            )
            workspace = pathlib.Path(args.workspace).resolve(strict=True)
            try:
                executable.relative_to(workspace)
            except ValueError as exc:
                raise HostSpanArtifactError(
                    "instrumented executable escapes its workspace") from exc
            _validate_directory_chain(workspace, executable)
            expected_values = (
                args.expected_source_revision, args.expected_source_dirty,
                args.expected_source_state_sha256, args.expected_executable_sha256,
            )
            if any(value is not None for value in expected_values):
                if any(value is None for value in expected_values):
                    raise HostSpanArtifactError(
                        "target identity comparison requires all expected fields")
                expected_dirty = args.expected_source_dirty == "dirty"
                if (revision != args.expected_source_revision or dirty is not expected_dirty
                        or source_state != args.expected_source_state_sha256
                        or executable_sha256 != args.expected_executable_sha256):
                    raise HostSpanArtifactError(
                        "target app identity differs from the approved inspection")
            print(json.dumps({
                "ok": True,
                "action": "inspect",
                "source_revision": revision,
                "source_dirty": dirty,
                "source_state_sha256": source_state,
                "executable_sha256": executable_sha256,
            }, sort_keys=True))
            return 0

        revision, dirty, before = _git_identity(args.workspace)
        expected_dirty = args.expected_source_dirty == "dirty"
        if (revision != args.expected_source_revision or dirty is not expected_dirty
                or before != args.expected_source_state_sha256):
            raise HostSpanArtifactError(
                "workspace Git/source state differs from the approved target inspection"
            )
        approved_executable, observed_executable_sha256 = executable_identity(
            args.executable, working_directory=args.workspace,
        )
        workspace_root = pathlib.Path(args.workspace).resolve(strict=True)
        try:
            approved_executable.relative_to(workspace_root)
        except ValueError:
            # Local/manual Python runs may intentionally bind the interpreter outside the app
            # workspace. The typed target workflow resolves and checks an in-workspace wrapper
            # before it invokes this runner.
            pass
        else:
            _validate_directory_chain(workspace_root, approved_executable)
        if observed_executable_sha256 != args.expected_executable_sha256:
            raise HostSpanArtifactError(
                "instrumented executable differs from the approved target inspection"
            )
        if args.runtime_kind == "managed-hololink-container":
            if not args.runtime_image_id:
                raise HostSpanArtifactError(
                    "managed container runs require an immutable runtime image ID")
            def runtime_image_unchanged():
                try:
                    observed = subprocess.run(
                        ["docker", "image", "inspect", "--format", "{{.Id}}",
                         args.runtime_image_id],
                        check=True, capture_output=True, text=True, timeout=15,
                    ).stdout.strip()
                except (OSError, subprocess.SubprocessError) as exc:
                    raise HostSpanArtifactError(
                        f"approved runtime image is unavailable: {exc}") from exc
                if observed != args.runtime_image_id:
                    raise HostSpanArtifactError("approved runtime image identity changed")
        else:
            if args.runtime_image_id is not None:
                raise HostSpanArtifactError("native custom runs cannot bind a runtime image")
            def runtime_image_unchanged():
                return None
        runtime_image_unchanged()
        forwarded = list(args.arguments)
        if forwarded[:1] == ["--"]:
            forwarded = forwarded[1:]
        def source_unchanged():
            after_revision, after_dirty, after = _git_identity(args.workspace)
            if (after_revision, after_dirty, after) != (revision, dirty, before):
                raise HostSpanArtifactError(
                    "workspace source state changed during the run; sidecar was not published"
                )
            runtime_image_unchanged()

        manifest, artifact, sidecar, _rc, _stdout, _stderr = run_instrumented(
            config_path=args.config,
            executable=args.executable,
            arguments=forwarded,
            results_dir=args.results_dir,
            host_id=args.host_id,
            device_uuid=args.device_uuid,
            effective_source=args.source,
            expected_samples=args.samples,
            sample_start=args.sample_start,
            source_revision=revision,
            source_dirty=dirty,
            source_state_sha256=before,
            timeout=args.timeout,
            pre_publish_check=source_unchanged,
            working_directory=args.workspace,
            expected_config_sha256=args.config_sha256,
            expected_executable_sha256=args.expected_executable_sha256,
            approval_request_sha256=args.approval_request_sha256,
            source_binding_sha256=args.source_binding_sha256,
            runtime_kind=args.runtime_kind,
            runtime_image_id=args.runtime_image_id,
        )
        result = {
            "ok": manifest["qualification"]["status"] != "invalid",
            "action": "run", "artifact": str(artifact), "sidecar": str(sidecar),
            "run_id": manifest["run_id"], "application_id": manifest["application_id"],
            "qualification": manifest["qualification"],
            "artifact_sha256": manifest["artifact_sha256"],
            "sidecar_sha256": evidence_file_sha256(sidecar),
        }
        print(json.dumps(result, sort_keys=True))
        return 0 if result["ok"] else 3
    except (HostSpanArtifactError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
