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
    pathlib.Path("labctl"),
    pathlib.Path("external/operators"),
    pathlib.Path("external/hololink"),
)
OPTIONAL_ROOTS = (pathlib.Path("catalog"),)
REQUIRED_SENTINELS = (
    pathlib.Path("src/CMakeLists.txt"),
    pathlib.Path("scripts/run_app.sh"),
    pathlib.Path("scripts/with_target_lock.sh"),
    pathlib.Path("scripts/build_engine_da3.sh"),
    pathlib.Path("scripts/build_engines_transactional.sh"),
    pathlib.Path("scripts/build_apps_transactional.sh"),
    pathlib.Path("scripts/smoke_test.py"),
    pathlib.Path("scripts/run_instrumented_app.py"),
    pathlib.Path("labctl/__init__.py"),
    pathlib.Path("labctl/custom_app.py"),
    pathlib.Path("labctl/host_span.py"),
    pathlib.Path("labctl/host_span_artifact.py"),
    pathlib.Path("labctl/instrumentation_plan.py"),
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
    return (not any(part in _EXCLUDED_PARTS for part in rel.parts)
            and rel.parts[:2] != ("labctl", "tests")
            and path.name != ".DS_Store")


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
        for path in base.rglob("*"):
            if not path.is_file() or not _include(path, repo):
                continue
            rel_text = path.relative_to(repo).as_posix()
            if any(char in rel_text for char in ("\n", "\r", "\t", "\\")) or "  " in rel_text:
                raise ValidationError(
                    f"deployment path cannot be represented safely in checksum manifests: {rel_text!r}"
                )
            files.append(path)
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
        _generated_file(
            ".labctl-root-owner",
            b"schema=determinism-lab/deployment-root/v1\n",
        ),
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

safe_user_directory() {
  local path="$1" owner mode
  test ! -L "$path" || { echo "labctl: refusing symlink directory $path" >&2; return 1; }
  test -d "$path" || { echo "labctl: expected a directory at $path" >&2; return 1; }
  owner=$(stat -c '%u' "$path")
  mode=$(stat -c '%a' "$path")
  test "$owner" = "$(id -u)" || {
    echo "labctl: directory is not owned by the deployment user: $path" >&2; return 1;
  }
  if [[ "$mode" =~ [2367][0-7]$ || "$mode" =~ [0-7][2367]$ ]]; then
    echo "labctl: refusing group/world-writable deployment directory $path ($mode)" >&2
    return 1
  fi
}

exact_line_file() {
  local path="$1" expected="$2" byte_count
  test ! -L "$path" && test -f "$path" || return 1
  byte_count=$(wc -c < "$path" | tr -d '[:space:]')
  test "$byte_count" = "$(( ${#expected} + 1 ))" \
    && grep -Fxq "$expected" "$path"
}

resolved_home=$(cd -P -- "$HOME" && pwd)
safe_user_directory "$resolved_home"
target="$resolved_home/determinism-lab"
target_created=0
target_identity=
generation_root="$target/.labctl-generations"
generation_root_created=0
generation_root_identity=
deploy_lock="$target/.labctl-operation.lock"
deploy_lock_created=0
lock_identity=
lock_record=
lock_record_written=0
lock_acquired=0
external_created=0
external_identity=
stage=
stage_identity=

created_lock_is_unchanged() {
  test "$deploy_lock_created" = 1 \
    && test ! -L "$deploy_lock" \
    && test -f "$deploy_lock" \
    && test -n "$lock_identity" \
    && test "$(stat -c '%d:%i' "$deploy_lock")" = "$lock_identity" \
    && test "$(stat -c '%u:%a' "$deploy_lock")" = "$(id -u):600" \
    || return 1
  if [ "$lock_record_written" = 1 ]; then
    exact_line_file "$deploy_lock" "$lock_record"
  else
    test ! -s "$deploy_lock"
  fi
}

early_cleanup() {
  local rc=$? cleanup_failed=0 cleanup_owns_lock="$lock_acquired"
  trap - EXIT HUP INT TERM
  set +e

  # If this attempt created the lock but failed before acquiring it, take that exact inode before
  # cleaning. A concurrent holder wins: its deployment now owns bootstrap cleanup and this process
  # leaves every shared path untouched.
  if [ "$deploy_lock_created" = 1 ] \
      && { [ -e "$deploy_lock" ] || [ -L "$deploy_lock" ]; }; then
    if ! created_lock_is_unchanged; then
      cleanup_failed=1
    elif [ "$cleanup_owns_lock" != 1 ]; then
      exec 8<>"$deploy_lock"
      if test "$(stat -Lc '%d:%i' /proc/$$/fd/8 2>/dev/null)" = "$lock_identity" \
          && flock -n 8 \
          && test "$(stat -c '%d:%i' "$deploy_lock" 2>/dev/null)" = "$lock_identity"; then
        cleanup_owns_lock=1
      else
        # Another process may have opened the just-created inode first. It must be allowed to
        # finish rather than having its bootstrap paths unlinked underneath it.
        exit "$rc"
      fi
    fi
  fi

  if [ "$cleanup_failed" -eq 0 ] && [ "$cleanup_owns_lock" = 1 ]; then
    if [ "$generation_root_created" = 1 ] \
        && { [ -e "$generation_root" ] || [ -L "$generation_root" ]; }; then
      if test ! -L "$generation_root" \
          && test -d "$generation_root" \
          && test "$(stat -c '%d:%i' "$generation_root")" = "$generation_root_identity"; then
        rmdir -- "$generation_root" || cleanup_failed=1
      else
        cleanup_failed=1
      fi
    fi
    if [ "$deploy_lock_created" = 1 ] \
        && { [ -e "$deploy_lock" ] || [ -L "$deploy_lock" ]; }; then
      if created_lock_is_unchanged; then
        rm -- "$deploy_lock" || cleanup_failed=1
      else
        cleanup_failed=1
      fi
    fi
  fi

  # Before a lock exists, only the exact empty root created by this process can be reclaimed.
  # `rmdir` is atomic and refuses any concurrent or user-created contents.
  if [ "$cleanup_failed" -eq 0 ] && [ "$target_created" = 1 ] \
      && { [ -e "$target" ] || [ -L "$target" ]; }; then
    if { [ "$cleanup_owns_lock" = 1 ] \
          || { ! [ -e "$deploy_lock" ] && ! [ -L "$deploy_lock" ]; }; } \
        && test ! -L "$target" \
        && test -d "$target" \
        && test -n "$target_identity" \
        && test "$(stat -c '%d:%i' "$target")" = "$target_identity"; then
      rmdir -- "$target" || cleanup_failed=1
    elif [ "$cleanup_owns_lock" = 1 ]; then
      cleanup_failed=1
    fi
  fi
  if [ "$cleanup_failed" -ne 0 ]; then
    echo "labctl: ERROR: deployment bootstrap cleanup failed; quarantine $target until inspected" >&2
    rc=76
  fi
  exit "$rc"
}
trap early_cleanup EXIT HUP INT TERM

if test -L "$target"; then
  echo "labctl: refusing symlink deployment root $target" >&2
  exit 72
fi
if ! test -e "$target"; then
  mkdir -m 0700 -- "$target"
  target_created=1
  target_identity=$(stat -c '%d:%i' "$target")
fi
safe_user_directory "$target"
root_owner="$target/.labctl-root-owner"
if test -L "$root_owner"; then
  echo "labctl: refusing symlink deployment-root marker $root_owner" >&2
  exit 72
fi
if test -e "$root_owner"; then
  test -f "$root_owner" \
    && test "$(stat -c '%u:%a' "$root_owner")" = "$(id -u):644" \
    && exact_line_file "$root_owner" 'schema=determinism-lab/deployment-root/v1' || {
      echo "labctl: deployment-root marker is malformed or unsafe" >&2
      exit 72
    }
elif find "$target" -mindepth 1 -maxdepth 1 -print -quit | grep -q .; then
  if test "${APPROVE_TARGET_ROOT_TAKEOVER:-0}" != 1; then
    echo "labctl: nonempty unmarked $target requires --approve-target-root-takeover" >&2
    exit 77
  fi
  echo "labctl: approved one-time takeover of nonempty unmarked deployment root" >&2
fi
# A persistent advisory-lock file has no stale-lock failure mode: the kernel releases it on every
# exit, including SIGKILL. Keeping the inode avoids the unlink-and-recreate race between deployers.
if test -L "$deploy_lock"; then
  echo "labctl: refusing symlink deployment lock $deploy_lock" >&2
  exit 72
fi
# noclobber creates the first persistent inode with O_EXCL. Concurrent losers leave it intact and
# open that same inode below; unlike `install`, no creator can replace a lock another process has
# already opened.
if ! test -e "$deploy_lock"; then
  if (set -o noclobber; : > "$deploy_lock") 2>/dev/null; then
    deploy_lock_created=1
    lock_identity=$(stat -c '%d:%i' "$deploy_lock")
  fi
fi
test -f "$deploy_lock" && test "$(stat -c '%u:%a' "$deploy_lock")" = "$(id -u):600" || {
  echo "labctl: deployment lock is not a user-owned 0600 regular file" >&2
  exit 72
}
lock_identity=$(stat -c '%d:%i' "$deploy_lock")
exec 9<>"$deploy_lock"
test "$(stat -Lc '%d:%i' /proc/$$/fd/9)" = "$lock_identity" || {
  echo "labctl: deployment lock inode changed while opening it" >&2
  exit 72
}
if ! flock -n 9; then
  echo "labctl: another deployment holds $deploy_lock" >&2
  exit 73
fi
test "$(stat -c '%d:%i' "$deploy_lock")" = "$lock_identity" || {
  echo "labctl: deployment lock pathname changed while acquiring it" >&2
  exit 72
}
lock_acquired=1
start_ticks=$(awk '{print $22}' /proc/$$/stat 2>/dev/null || printf unavailable)
lock_record="pid=$$ start_ticks=$start_ticks"
printf '%s\n' "$lock_record" >&9
lock_record_written=1

if test -L "$generation_root"; then
  echo "labctl: refusing symlink generation root $generation_root" >&2
  exit 72
fi
if ! test -e "$generation_root"; then
  mkdir -m 0700 -- "$generation_root"
  generation_root_created=1
  generation_root_identity=$(stat -c '%d:%i' "$generation_root")
fi
safe_user_directory "$generation_root"

backup=
commit_started=0
committed=0
installed_log=
moved_log=
items='src scripts labctl external/operators external/hololink catalog .labctl-root-owner .labctl-source-provenance .labctl-deployment.json .labctl-modes .labctl-manifest.sha256'
cleanup() {
  rc=$? restore_failed=0
  trap - EXIT HUP INT TERM
  set +e
  if [ "$commit_started" = 1 ] && [ "$committed" != 1 ]; then
    # Remove only paths whose staged replacement was attempted. During the preceding backup
    # phase, untouched active paths must survive even if an earlier `mv` failed.
    if [ -n "$installed_log" ] && [ -f "$installed_log" ]; then
      while IFS= read -r rel; do
        [ -n "$rel" ] || continue
        if [ -e "$target/$rel" ] || [ -L "$target/$rel" ]; then
          rm -rf -- "$target/$rel" || restore_failed=1
        fi
      done < "$installed_log"
    fi
    # A move is journaled before it is attempted. Restore only entries that actually reached the
    # backup, leaving a failed move's still-active source untouched.
    if [ -n "$moved_log" ] && [ -f "$moved_log" ]; then
      while IFS= read -r rel; do
        [ -n "$rel" ] || continue
        if [ -e "$backup/$rel" ] || [ -L "$backup/$rel" ]; then
          if [ -e "$target/$rel" ] || [ -L "$target/$rel" ]; then
            rm -rf -- "$target/$rel" || restore_failed=1
          fi
          mkdir -p "$(dirname "$target/$rel")" || restore_failed=1
          mv -- "$backup/$rel" "$target/$rel" || restore_failed=1
        fi
      done < "$moved_log"
    fi
    if [ "$restore_failed" -eq 0 ] \
        && [ "${backup#"$generation_root/"}" != "$backup" ] \
        && exact_line_file "$backup/.labctl-generation-owner" \
             'schema=determinism-lab/deployment-generation/v1' 2>/dev/null; then
      rm -rf -- "$backup" || restore_failed=1
    fi
  fi
  if [ -n "$stage" ]; then
    stage_name=${stage#"$target/.labctl-stage."}
    if [ "$stage_name" != "$stage" ] \
        && [[ "$stage_name" =~ ^[A-Za-z0-9]{6}$ ]] \
        && test ! -L "$stage" \
        && test -d "$stage" \
        && test -n "$stage_identity" \
        && test "$(stat -c '%d:%i' "$stage")" = "$stage_identity"; then
      rm -rf -- "$stage" || restore_failed=1
    else
      restore_failed=1
    fi
  fi
  if [ "$committed" != 1 ] && [ "$restore_failed" -eq 0 ]; then
    # A failed first deployment must not turn an absent/empty root into a nonempty unmarked root
    # that requires takeover on retry. Remove only empty directories and the exact lock inode
    # created by this attempt. Identity/content checks fail closed if another actor touched them.
    if [ "$external_created" = 1 ] \
        && { [ -e "$target/external" ] || [ -L "$target/external" ]; }; then
      if test ! -L "$target/external" \
          && test -d "$target/external" \
          && test "$(stat -c '%d:%i' "$target/external")" = "$external_identity"; then
        rmdir -- "$target/external" || restore_failed=1
      else
        restore_failed=1
      fi
    fi
    if [ "$generation_root_created" = 1 ] \
        && { [ -e "$generation_root" ] || [ -L "$generation_root" ]; }; then
      if test ! -L "$generation_root" \
          && test -d "$generation_root" \
          && test "$(stat -c '%d:%i' "$generation_root")" = "$generation_root_identity"; then
        rmdir -- "$generation_root" || restore_failed=1
      else
        restore_failed=1
      fi
    fi
    if [ "$deploy_lock_created" = 1 ] \
        && { [ -e "$deploy_lock" ] || [ -L "$deploy_lock" ]; }; then
      if test ! -L "$deploy_lock" \
          && test -f "$deploy_lock" \
          && test "$(stat -c '%d:%i' "$deploy_lock")" = "$lock_identity" \
          && test "$(stat -c '%u:%a' "$deploy_lock")" = "$(id -u):600" \
          && exact_line_file "$deploy_lock" "$lock_record"; then
        rm -- "$deploy_lock" || restore_failed=1
      else
        restore_failed=1
      fi
    fi
    if [ "$target_created" = 1 ] \
        && { [ -e "$target" ] || [ -L "$target" ]; }; then
      if test ! -L "$target" \
          && test -d "$target" \
          && test "$(stat -c '%d:%i' "$target")" = "$target_identity"; then
        rmdir -- "$target" || restore_failed=1
      else
        restore_failed=1
      fi
    fi
  fi
  if [ "$restore_failed" -ne 0 ]; then
    echo "labctl: ERROR: deployment rollback/cleanup failed; quarantine $target until inspected" >&2
    rc=76
  fi
  exit "$rc"
}
trap cleanup EXIT HUP INT TERM
stage=$(mktemp -d "$target/.labctl-stage.XXXXXX")
stage_identity=$(stat -c '%d:%i' "$stage")

# Transfer and checksum verification happen wholly in staging. A truncated stream never touches
# the active managed roots, and controller archives may not smuggle in unverified links.
tar -xzf - --no-same-owner -C "$stage"
if find "$stage" -type l -print -quit | grep -q .; then
  echo "labctl: staged deployment contains a symlink" >&2
  exit 74
fi
for required in src scripts labctl external/operators external/hololink .labctl-root-owner .labctl-source-provenance .labctl-deployment.json .labctl-modes .labctl-manifest.sha256; do
  test -e "$stage/$required" || { echo "labctl: staged deployment is missing $required" >&2; exit 74; }
done
(cd "$stage" && sha256sum -c .labctl-manifest.sha256)
# GNU tar applies the installer's restrictive umask to archived modes. Normalize the five
# generated metadata files explicitly after their bytes are verified; otherwise a first deploy
# installs a 0600 ownership marker that both preflight and the next deploy correctly reject.
for generated in .labctl-root-owner .labctl-source-provenance .labctl-deployment.json \
                 .labctl-modes .labctl-manifest.sha256; do
  test -f "$stage/$generated" || {
    echo "labctl: generated deployment metadata is not a regular file: $generated" >&2
    exit 74
  }
  chmod 0644 -- "$stage/$generated"
  test "$(stat -c '%a' "$stage/$generated")" = 644 || {
    echo "labctl: generated metadata mode mismatch for $generated" >&2
    exit 74
  }
done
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
stage_kib=$(du -sk "$stage" | awk '{print $1}')
free_kib=$(df -Pk "$target" | awk 'END {print $4}')
printf 'labctl_deployment_stage_kib=%s\n' "$stage_kib"
printf 'labctl_deployment_free_kib=%s\n' "$free_kib"

# Refuse active symlinks before either no-op verification or replacement. In particular,
# `external` is a persistent parent rather than one replace-item and must never redirect the
# nested operators/hololink moves outside the managed root.
for active in "$target/src" "$target/scripts" "$target/labctl" "$target/catalog" \
              "$target/external" "$target/external/operators" "$target/external/hololink"; do
  test ! -L "$active" || { echo "labctl: refusing symlink managed path $active" >&2; exit 72; }
done
for metadata in .labctl-root-owner .labctl-source-provenance .labctl-deployment.json \
                .labctl-modes .labctl-manifest.sha256; do
  test ! -L "$target/$metadata" || {
    echo "labctl: refusing symlink managed metadata $target/$metadata" >&2
    exit 72
  }
  if test -e "$target/$metadata" && ! test -f "$target/$metadata"; then
    echo "labctl: refusing non-regular managed metadata $target/$metadata" >&2
    exit 72
  fi
done
if test -e "$target/external"; then
  safe_user_directory "$target/external"
fi
for root in "$target/src" "$target/scripts" "$target/labctl" "$target/catalog" \
            "$target/external/operators" "$target/external/hololink"; do
  if test -e "$root" && find "$root" -type l -print -quit | grep -q .; then
    echo "labctl: refusing symlink inside active managed root $root" >&2
    exit 72
  fi
  if test -e "$root" && find "$root" ! -type f ! -type d -print -quit | grep -q .; then
    echo "labctl: refusing special file inside active managed root $root" >&2
    exit 72
  fi
done

# Exact retries are no-ops only after checking bytes, modes, and the complete managed file set.
# A stale manifest beside modified/deleted/extra files is not current-deployment evidence.
active_exact=0
if test -f "$target/.labctl-manifest.sha256" \
    && cmp -s "$stage/.labctl-manifest.sha256" "$target/.labctl-manifest.sha256" \
    && (cd "$target" && sha256sum -c .labctl-manifest.sha256 >/dev/null); then
  modes_ok=1
  while read -r expected rel; do
    test -f "$target/$rel" && test "$(stat -c '%a' "$target/$rel")" = "${expected#0}" \
      || { modes_ok=0; break; }
  done < "$target/.labctl-modes"
  for generated in .labctl-root-owner .labctl-source-provenance .labctl-deployment.json \
                   .labctl-modes .labctl-manifest.sha256; do
    test -f "$target/$generated" && test "$(stat -c '%a' "$target/$generated")" = 644 \
      || modes_ok=0
  done
  sed -E 's/^[0-9a-f]{64}  //' "$target/.labctl-manifest.sha256" \
    | sort > "$stage/.labctl-expected-paths"
  (
    cd "$target"
    for root in src scripts labctl catalog external/operators external/hololink; do
      test ! -d "$root" || find "$root" -type f -print
    done
    printf '%s\n' .labctl-root-owner .labctl-source-provenance .labctl-deployment.json .labctl-modes
  ) | sort > "$stage/.labctl-actual-paths"
  if [ "$modes_ok" = 1 ] \
      && cmp -s "$stage/.labctl-expected-paths" "$stage/.labctl-actual-paths"; then
    active_exact=1
  fi
fi
if [ "$active_exact" = 1 ]; then
  committed=1
  printf 'labctl_deployment_generation=unchanged\n'
  printf 'labctl_deployment_backup=none\n'
  printf 'labctl_deployment_pruned=0\n'
  exit 0
fi

if ! test -e "$target/external"; then
  mkdir -m 0700 -- "$target/external"
  external_created=1
  external_identity=$(stat -c '%d:%i' "$target/external")
fi
safe_user_directory "$target/external"

generation_prefix="$(date -u +%Y%m%dT%H%M%SZ)-${manifest%${manifest#????????????}}"
backup=$(mktemp -d "$generation_root/$generation_prefix.XXXXXXXXXXXX")
generation=${backup##*/}
printf 'schema=determinism-lab/deployment-generation/v1\n' > "$backup/.labctl-generation-owner"
chmod 0600 "$backup/.labctl-generation-owner"
commit_started=1
moved_log="$backup/.labctl-moved"
installed_log="$backup/.labctl-installed"
: > "$moved_log"
: > "$installed_log"
chmod 0600 "$moved_log" "$installed_log"

# Replace every managed root from one verified generation. Removed controller files disappear;
# build/, models/, results/ and any other target-owned state are deliberately untouched. If a
# move fails, the EXIT trap restores the prior managed generation from this backup.
for rel in $items; do
  if [ -e "$target/$rel" ] || [ -L "$target/$rel" ]; then
    mkdir -p "$(dirname "$backup/$rel")"
    printf '%s\n' "$rel" >> "$moved_log"
    mv -- "$target/$rel" "$backup/$rel"
  fi
done
for rel in $items; do
  if [ -e "$stage/$rel" ] || [ -L "$stage/$rel" ]; then
    mkdir -p "$(dirname "$target/$rel")"
    printf '%s\n' "$rel" >> "$installed_log"
    mv -- "$stage/$rel" "$target/$rel"
  fi
done
# Keep current + two owned rollback generations. Pre-marker/foreign directories are never
# deleted automatically; they are reported by inventory and require explicit owner review.
pruned=0
owned_generations=()
for candidate in "$generation_root"/*; do
  test -e "$candidate" || continue
  name=${candidate##*/}
  [[ "$name" =~ ^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\.[A-Za-z0-9]{12}$ ]] || continue
  test ! -L "$candidate" && test -d "$candidate" || continue
  test "$(stat -c '%u' "$candidate")" = "$(id -u)" || continue
  exact_line_file "$candidate/.labctl-generation-owner" \
    'schema=determinism-lab/deployment-generation/v1' 2>/dev/null || continue
  [ "$candidate" = "$backup" ] && continue
  owned_generations+=("$name")
done
if [ "${#owned_generations[@]}" -gt 1 ]; then
  mapfile -t owned_generations < <(printf '%s\n' "${owned_generations[@]}" | sort)
  # The in-flight `$backup` is always retained, plus the newest prior owned generation.
  remove_count=$((${#owned_generations[@]} - 1))
  for ((index=0; index<remove_count; index+=1)); do
    candidate="$generation_root/${owned_generations[$index]}"
    test ! -L "$candidate" && test -d "$candidate" \
      && test "$(stat -c '%u' "$candidate")" = "$(id -u)" \
      && exact_line_file "$candidate/.labctl-generation-owner" \
           'schema=determinism-lab/deployment-generation/v1' \
      || { echo "labctl: refusing to prune unverifiable generation $candidate" >&2; exit 75; }
    rm -rf -- "$candidate"
    pruned=$((pruned + 1))
  done
fi
committed=1
printf 'labctl_deployment_generation=%s\n' "$generation"
printf 'labctl_deployment_backup=%s\n' "$backup"
printf 'labctl_deployment_pruned=%s\n' "$pruned"
'''

# OpenSSH supplies the archive on stdin; quote the installer as one bash -c argument so the
# login shell cannot reinterpret it and stdin remains available to tar.
REMOTE_EXTRACT_COMMAND = "bash -c " + shlex.quote(_REMOTE_INSTALL_SCRIPT)
