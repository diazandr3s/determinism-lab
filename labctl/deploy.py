"""Checksummed, manifest-driven deployment over an OpenSSH stream."""

from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import shlex
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass

from .errors import ValidationError
from . import __version__


REQUIRED_ROOTS = (
    pathlib.Path("src"),
    pathlib.Path("scripts"),
    pathlib.Path("external/operators"),
    pathlib.Path("external/hololink"),
)
OPTIONAL_ROOTS = (pathlib.Path("catalog"),)
REQUIRED_SENTINELS = (
    pathlib.Path("src/CMakeLists.txt"),
    pathlib.Path("scripts/run_app.sh"),
    pathlib.Path("scripts/build_engine_da3.sh"),
    pathlib.Path("scripts/smoke_test.py"),
    pathlib.Path("external/operators/ucxx_send_receive/CMakeLists.txt"),
    pathlib.Path("external/hololink/docker/build.sh"),
)
_EXCLUDED_PARTS = {".git", "__pycache__", "build", "node_modules"}
_NORMALIZED_TEXT_SUFFIXES = {
    ".bb", ".bbappend", ".c", ".cfg", ".cmake", ".cmd", ".conf", ".cpp", ".csh",
    ".css", ".cu", ".cuh", ".dts", ".dtsi", ".grc", ".h", ".hh", ".hpp", ".hxx",
    ".html", ".in", ".ini", ".js", ".json", ".ld", ".lua", ".md", ".mdx", ".patch",
    ".ps1", ".py", ".sdc", ".sh", ".sv", ".svg", ".svh", ".tcl", ".toml", ".txt",
    ".v", ".xdc", ".yaml", ".yml",
}
_NORMALIZED_TEXT_NAMES = {
    ".clang-format", ".dockerignore", ".flake8", ".gitattributes", ".gitignore",
    "CMakeLists.txt", "Dockerfile", "LICENSE", "Makefile", "VERSION", "verdi_config_file",
}


@dataclass(frozen=True)
class ArchiveSummary:
    path: pathlib.Path
    file_count: int
    byte_count: int
    manifest_sha256: str
    content_manifest_sha256: str
    git_revision: str
    git_dirty: bool | None


def _include(path: pathlib.Path, repo: pathlib.Path) -> bool:
    rel = path.relative_to(repo)
    return not any(part in _EXCLUDED_PARTS for part in rel.parts) and path.name != ".DS_Store"


def deployment_files(repo: pathlib.Path) -> list[pathlib.Path]:
    missing = [str(path) for path in REQUIRED_SENTINELS if not (repo / path).is_file()]
    if missing:
        extra = (
            "; initialize submodules with `git submodule update --init --recursive`"
            if any(item.startswith("external/hololink") for item in missing)
            else ""
        )
        raise ValidationError("deployment prerequisites missing: " + ", ".join(missing) + extra)
    files: list[pathlib.Path] = []
    for root in (*REQUIRED_ROOTS, *OPTIONAL_ROOTS):
        base = repo / root
        if not base.exists():
            continue
        if base.is_symlink():
            raise ValidationError(f"deployment root {root} is a symlink; links are not deployable")
        links = [path.relative_to(repo) for path in base.rglob("*") if path.is_symlink()]
        if links:
            sample = ", ".join(path.as_posix() for path in links[:5])
            raise ValidationError(
                "deployment contains unverified symlink(s): " + sample
                + (" ..." if len(links) > 5 else "")
            )
        files.extend(
            path for path in base.rglob("*") if path.is_file() and _include(path, repo)
        )
    ordered = sorted(set(files), key=lambda path: path.as_posix())
    return ordered


def _normalise(info: tarfile.TarInfo, mode: int = 0o644) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mtime = 0
    info.mode = mode
    return info


def _deployment_bytes(path: pathlib.Path) -> bytes:
    """Return platform-independent payload bytes.

    Git-for-Windows may materialize text from either repository as CRLF, and the parent
    repository's attributes do not govern the nested Hololink checkout. The target is Linux, so
    normalize the reviewed source/config/document formats (and shebang entrypoints) at the archive
    boundary. Binary formats are never content-sniffed into this set and remain byte-for-byte.
    """
    data = path.read_bytes()
    text_payload = (path.suffix.lower() in _NORMALIZED_TEXT_SUFFIXES
                    or path.name in _NORMALIZED_TEXT_NAMES
                    or path.name.startswith("Dockerfile.")
                    or data.startswith(b"#!"))
    if text_payload and b"\0" not in data:
        return data.replace(b"\r\n", b"\n")
    return data


def _git_index_modes(repo: pathlib.Path) -> dict[str, int]:
    """Read executable intent from Git indexes, including the pinned Hololink checkout."""
    modes: dict[str, int] = {}
    repositories = ((repo, pathlib.Path()),
                    (repo / "external/hololink", pathlib.Path("external/hololink")))
    for checkout, prefix in repositories:
        if not (checkout / ".git").exists():
            continue
        try:
            result = subprocess.run(
                ["git", "-C", str(checkout), "ls-files", "--stage", "-z"],
                capture_output=True, timeout=30, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode:
            continue
        for entry in result.stdout.split(b"\0"):
            if not entry or b"\t" not in entry:
                continue
            metadata, raw_name = entry.split(b"\t", 1)
            raw_mode = metadata.split(b" ", 1)[0]
            if raw_mode not in (b"100644", b"100755"):
                continue
            name = raw_name.decode("utf-8", "surrogateescape")
            rel = (prefix / pathlib.PurePosixPath(name)).as_posix()
            modes[rel] = 0o755 if raw_mode == b"100755" else 0o644
    return modes


def _payload_mode(path: pathlib.Path, repo: pathlib.Path, index_modes: dict[str, int]) -> int:
    rel = path.relative_to(repo).as_posix()
    # The Git index is the reviewed executable intent and survives Windows filesystems that do not
    # represent POSIX mode bits. Only genuinely untracked script entrypoints need a safe fallback.
    if rel in index_modes:
        return index_modes[rel]
    if path.suffix.lower() == ".sh" or path.read_bytes().startswith(b"#!"):
        return 0o755
    return 0o644


def _git_provenance(repo: pathlib.Path) -> tuple[str, bool | None]:
    """Return the controller checkout identity without ever pretending a dirty tree is clean."""
    try:
        revision = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if revision.returncode or not revision.stdout.strip():
            return "unknown", None
        dirty = subprocess.run(
            [
                "git", "-C", str(repo), "status", "--porcelain",
                "--untracked-files=normal", "--ignore-submodules=none", "--",
                *[root.as_posix() for root in (*REQUIRED_ROOTS, *OPTIONAL_ROOTS)],
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        states: list[bool | None] = [
            bool(dirty.stdout.strip()) if dirty.returncode == 0 else None
        ]
        # Parent status above catches a clean nested checkout at the wrong gitlink commit. Inspect
        # each deployed nested checkout too so edited/untracked Hololink inputs are equally visible.
        for root in (*REQUIRED_ROOTS, *OPTIONAL_ROOTS):
            nested = repo / root
            if not (nested / ".git").exists():
                continue
            result = subprocess.run(
                [
                    "git", "-C", str(nested), "status", "--porcelain",
                    "--untracked-files=normal", "--ignore-submodules=all", "--", ".",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            states.append(bool(result.stdout.strip()) if result.returncode == 0 else None)
        dirty_value = True if True in states else (False if all(v is False for v in states) else None)
        return revision.stdout.strip(), dirty_value
    except (OSError, subprocess.TimeoutExpired):
        return "unknown", None


def _generated_file(name: str, data: bytes) -> tuple[str, bytes, str]:
    return name, data, hashlib.sha256(data).hexdigest()


def deployment_content_identity(
    repo: pathlib.Path,
) -> tuple[list[pathlib.Path], list[str], int, str]:
    """Return the exact managed payload and its stable content identity."""
    repo = repo.resolve()
    files = deployment_files(repo)
    index_modes = _git_index_modes(repo)
    checksums: list[str] = []
    identity_lines: list[str] = []
    total = 0
    for path in files:
        data = _deployment_bytes(path)
        digest = hashlib.sha256(data).hexdigest()
        rel = path.relative_to(repo).as_posix()
        checksums.append(f"{digest}  {rel}")
        identity_lines.append(f"{_payload_mode(path, repo, index_modes):04o}  {digest}  {rel}")
        total += len(data)
    identity_text = "\n".join(identity_lines) + "\n"
    return files, checksums, total, hashlib.sha256(identity_text.encode()).hexdigest()


def build_archive(repo: pathlib.Path, output: pathlib.Path | None = None) -> ArchiveSummary:
    repo = repo.resolve()
    files, content_checksums, total, content_manifest_hash = deployment_content_identity(repo)
    index_modes = _git_index_modes(repo)
    mode_text = "".join(
        f"{_payload_mode(path, repo, index_modes):04o}  {path.relative_to(repo).as_posix()}\n"
        for path in files
    ).encode()
    git_revision, git_dirty = _git_provenance(repo)
    dirty_marker = "1" if git_dirty is True else ("0" if git_dirty is False else "unknown")
    provenance = (
        f"GIT_REVISION={git_revision}\n"
        f"GIT_DIRTY={dirty_marker}\n"
        f"CONTENT_MANIFEST_SHA256={content_manifest_hash}\n"
    ).encode()
    deployment = (json.dumps({
        "schema": "determinism-lab/deployment/v3",
        "labctl_version": __version__,
        "managed_file_count": len(content_checksums),
        "managed_content_bytes": total,
        "content_manifest_sha256": content_manifest_hash,
        "git_revision": git_revision,
        "git_dirty": git_dirty,
    }, indent=2, sort_keys=True) + "\n").encode()
    generated = (
        _generated_file(".labctl-source-provenance", provenance),
        _generated_file(".labctl-deployment.json", deployment),
        _generated_file(".labctl-modes", mode_text),
    )
    checksums = list(content_checksums)
    for name, data, digest in generated:
        checksums.append(f"{digest}  {name}")
        total += len(data)
    checksum_text = "\n".join(checksums) + "\n"
    manifest_hash = hashlib.sha256(checksum_text.encode()).hexdigest()
    if output is None:
        fd, raw = tempfile.mkstemp(prefix="determinism-lab-deploy-", suffix=".tar.gz")
        os.close(fd)
        pathlib.Path(raw).unlink()
        output = pathlib.Path(raw)
    with tarfile.open(output, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
        for path in files:
            data = _deployment_bytes(path)
            info = tarfile.TarInfo(path.relative_to(repo).as_posix())
            info.size = len(data)
            _normalise(info, _payload_mode(path, repo, index_modes))
            archive.addfile(info, io.BytesIO(data))
        for name, data in (
            *((item[0], item[1]) for item in generated),
            (".labctl-manifest.sha256", checksum_text.encode()),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            _normalise(info, 0o644)
            archive.addfile(info, io.BytesIO(data))
    return ArchiveSummary(
        output, len(checksums), total, manifest_hash,
        content_manifest_hash, git_revision, git_dirty,
    )


_REMOTE_INSTALL_SCRIPT = r'''set -Eeuo pipefail
umask 077
target="$HOME/determinism-lab"
mkdir -p "$target/.labctl-generations"
deploy_lock="$target/.labctl-deploy.lock"
if ! mkdir "$deploy_lock" 2>/dev/null; then
  echo "labctl: deployment lock exists at $deploy_lock; verify no deployment is active before removing it" >&2
  exit 73
fi
printf 'pid=%s\n' "$$" > "$deploy_lock/owner"
stage=$(mktemp -d "$target/.labctl-stage.XXXXXX")
backup=
commit_started=0
committed=0
items='src scripts external/operators external/hololink catalog .labctl-source-provenance .labctl-deployment.json .labctl-modes .labctl-manifest.sha256'
cleanup() {
  rc=$?
  trap - EXIT HUP INT TERM
  if [ "$commit_started" = 1 ] && [ "$committed" != 1 ]; then
    set +e
    for rel in $items; do
      if [ -e "$target/$rel" ] || [ -L "$target/$rel" ]; then
        rm -rf -- "$target/$rel"
      fi
      if [ -e "$backup/$rel" ] || [ -L "$backup/$rel" ]; then
        mkdir -p "$(dirname "$target/$rel")"
        mv -- "$backup/$rel" "$target/$rel"
      fi
    done
  fi
  rm -rf -- "$stage"
  rm -rf -- "$deploy_lock"
  exit "$rc"
}
trap cleanup EXIT HUP INT TERM

# Transfer and checksum verification happen wholly in staging. A truncated stream never touches
# the active managed roots, and controller archives may not smuggle in unverified links.
tar -xzf - --no-same-owner -C "$stage"
if find "$stage" -type l -print -quit | grep -q .; then
  echo "labctl: staged deployment contains a symlink" >&2
  exit 74
fi
for required in src scripts external/operators external/hololink .labctl-source-provenance .labctl-deployment.json .labctl-modes .labctl-manifest.sha256; do
  test -e "$stage/$required" || { echo "labctl: staged deployment is missing $required" >&2; exit 74; }
done
(cd "$stage" && sha256sum -c .labctl-manifest.sha256)
while read -r expected rel; do
  case "$expected:$rel" in
    0644:*|0755:*) ;;
    *) echo "labctl: invalid mode manifest entry" >&2; exit 74 ;;
  esac
  case "$rel" in
    /*|../*|*/../*|*/..) echo "labctl: unsafe mode manifest path" >&2; exit 74 ;;
  esac
  test -f "$stage/$rel" || { echo "labctl: mode target is not a file: $rel" >&2; exit 74; }
  chmod "$expected" -- "$stage/$rel"
  actual=$(stat -c '%a' "$stage/$rel")
  test "$actual" = "${expected#0}" || {
    echo "labctl: mode mismatch for $rel ($actual != ${expected#0})" >&2
    exit 74
  }
done < "$stage/.labctl-modes"
manifest=$(sha256sum "$stage/.labctl-manifest.sha256" | awk '{print $1}')
generation="$(date -u +%Y%m%dT%H%M%SZ)-${manifest%${manifest#????????????}}-$$"
backup="$target/.labctl-generations/$generation"
mkdir -p "$backup"

# Replace every managed root from one verified generation. Removed controller files disappear;
# build/, models/, results/ and any other target-owned state are deliberately untouched. If a
# move fails, the EXIT trap restores the prior managed generation from this backup.
commit_started=1
for rel in $items; do
  if [ -e "$target/$rel" ] || [ -L "$target/$rel" ]; then
    mkdir -p "$(dirname "$backup/$rel")"
    mv -- "$target/$rel" "$backup/$rel"
  fi
done
for rel in $items; do
  if [ -e "$stage/$rel" ] || [ -L "$stage/$rel" ]; then
    mkdir -p "$(dirname "$target/$rel")"
    mv -- "$stage/$rel" "$target/$rel"
  fi
done
committed=1
printf 'labctl_deployment_generation=%s\n' "$generation"
printf 'labctl_deployment_backup=%s\n' "$backup"
'''

# OpenSSH supplies the archive on stdin; quote the installer as one bash -c argument so the
# login shell cannot reinterpret it and stdin remains available to tar.
REMOTE_EXTRACT_COMMAND = "bash -c " + shlex.quote(_REMOTE_INSTALL_SCRIPT)
