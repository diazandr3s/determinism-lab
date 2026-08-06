"""OpenSSH subprocess adapter.

No SSH implementation is bundled.  The system client is intentional: it honors Host aliases,
IdentityFile, ProxyJump, agents, and enterprise configuration identically on Windows, macOS and
Linux.
"""

from __future__ import annotations

import pathlib
import subprocess
from dataclasses import dataclass
from typing import BinaryIO

from .errors import RemoteError, ValidationError
from .util import validate_ssh_target


@dataclass(frozen=True)
class SSHOptions:
    executable: str = "ssh"
    config_file: pathlib.Path | None = None
    identity_file: pathlib.Path | None = None
    port: int | None = None
    proxy_jump: str | None = None
    connect_timeout: int = 10

    def argv(self, target: str, command: str | None = None) -> list[str]:
        validate_ssh_target(target)
        args = [
            self.executable,
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={self.connect_timeout}",
        ]
        if self.config_file is not None:
            args.extend(["-F", str(self.config_file)])
        if self.identity_file is not None:
            args.extend(["-i", str(self.identity_file)])
        if self.port is not None:
            if not 1 <= self.port <= 65535:
                raise ValidationError("SSH port must be between 1 and 65535")
            args.extend(["-p", str(self.port)])
        if self.proxy_jump is not None:
            validate_ssh_target(self.proxy_jump)
            args.extend(["-J", self.proxy_jump])
        args.append(target)
        if command is not None:
            args.append(command)
        return args


@dataclass
class CompletedRemote:
    returncode: int
    stdout: str
    stderr: str


class OpenSSH:
    def __init__(self, options: SSHOptions | None = None):
        self.options = options or SSHOptions()

    def run(
        self,
        target: str,
        command: str,
        *,
        timeout: int = 120,
        input_bytes: bytes | None = None,
        check: bool = True,
    ) -> CompletedRemote:
        try:
            proc = subprocess.run(
                self.options.argv(target, command),
                input=input_bytes,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RemoteError(f"SSH to {target} failed: {exc}") from exc
        result = CompletedRemote(
            proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"),
        )
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[-2000:]
            raise RemoteError(
                f"remote command on {target} exited {result.returncode}"
                + (f": {detail}" if detail else "")
            )
        return result

    def stream_file(
        self,
        target: str,
        command: str,
        source: BinaryIO,
        *,
        timeout: int = 900,
    ) -> CompletedRemote:
        """Stream an archive without requiring rsync/scp or buffering it in memory."""
        try:
            proc = subprocess.Popen(
                self.options.argv(target, command),
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.communicate()
            raise RemoteError(f"archive transfer to {target} timed out") from exc
        except OSError as exc:
            raise RemoteError(f"could not start OpenSSH: {exc}") from exc
        result = CompletedRemote(
            proc.returncode,
            stdout.decode("utf-8", "replace"),
            stderr.decode("utf-8", "replace"),
        )
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()[-2000:]
            raise RemoteError(f"archive transfer failed ({result.returncode}): {detail}")
        return result

    def resolved_config(self, target: str) -> dict[str, str]:
        """Ask OpenSSH how an alias resolves; no connection is made."""
        argv = self.options.argv(target)
        argv.insert(1, "-G")
        try:
            proc = subprocess.run(argv, capture_output=True, timeout=10, check=False, text=True)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RemoteError(f"could not resolve SSH configuration for {target}: {exc}") from exc
        if proc.returncode:
            raise RemoteError(proc.stderr.strip() or f"ssh -G failed for {target}")
        config: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            key, sep, value = line.partition(" ")
            if sep and key not in config:
                config[key] = value
        return config
