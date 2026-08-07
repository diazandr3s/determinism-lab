"""OpenSSH subprocess adapter.

No SSH implementation is bundled.  The system client is intentional: it honors Host aliases,
IdentityFile, ProxyJump, agents, and enterprise configuration identically on Windows, macOS and
Linux.
"""

from __future__ import annotations

import pathlib
import subprocess
import threading
import time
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
        max_output_bytes: int | None = None,
    ) -> CompletedRemote:
        if max_output_bytes is not None and not 1 <= max_output_bytes <= 16 * 1024 * 1024:
            raise ValidationError("SSH output bound must be between 1 byte and 16 MiB")
        try:
            if max_output_bytes is None:
                proc = subprocess.run(
                    self.options.argv(target, command), input=input_bytes,
                    capture_output=True, timeout=timeout, check=False,
                )
                returncode, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
            else:
                process = subprocess.Popen(
                    self.options.argv(target, command),
                    stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                # Start the deadline before touching any pipe.  A synchronous write can block
                # forever when ssh (or its remote command) stops consuming stdin, which would
                # otherwise prevent the timeout loop below from ever starting.
                deadline = time.monotonic() + timeout
                buffers = [bytearray(), bytearray()]
                exceeded = threading.Event()

                def drain(index, stream):
                    while stream is not None:
                        chunk = stream.read(64 * 1024)
                        if not chunk:
                            break
                        if len(buffers[index]) + len(chunk) > max_output_bytes:
                            exceeded.set()
                        if len(buffers[index]) < max_output_bytes:
                            buffers[index].extend(
                                chunk[:max_output_bytes - len(buffers[index])]
                            )

                readers = [
                    threading.Thread(target=drain, args=(0, process.stdout), daemon=True),
                    threading.Thread(target=drain, args=(1, process.stderr), daemon=True),
                ]
                for reader in readers:
                    reader.start()
                writer = None
                if input_bytes is not None and process.stdin is not None:
                    def feed_stdin():
                        try:
                            process.stdin.write(input_bytes)
                        except (BrokenPipeError, OSError):
                            # The child exit status/response remains authoritative.  In
                            # particular, Windows may report a closed pipe as OSError(EINVAL)
                            # rather than BrokenPipeError.
                            pass
                        finally:
                            try:
                                process.stdin.close()
                            except (BrokenPipeError, OSError):
                                pass

                    writer = threading.Thread(target=feed_stdin, daemon=True)
                    writer.start()
                timed_out = False
                while process.poll() is None and not exceeded.is_set():
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    exceeded.wait(min(0.01, max(0.0, deadline - time.monotonic())))
                try:
                    if (timed_out or exceeded.is_set()) and process.poll() is None:
                        process.kill()
                    returncode = process.wait(timeout=5)
                finally:
                    if writer is not None:
                        writer.join(timeout=2)
                    for reader in readers:
                        reader.join(timeout=2)
                    # Once the child is reaped, ordinary pipe readers have reached EOF.  Closing
                    # their local handles avoids descriptor leaks without racing a live reader.
                    for reader, stream in zip(
                        readers, (process.stdout, process.stderr), strict=True,
                    ):
                        if not reader.is_alive() and stream is not None:
                            stream.close()
                stdout, stderr = bytes(buffers[0]), bytes(buffers[1])
                if timed_out:
                    raise subprocess.TimeoutExpired(process.args, timeout)
                if exceeded.is_set():
                    raise RemoteError(
                        f"SSH to {target} exceeded the {max_output_bytes}-byte output bound"
                    )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RemoteError(f"SSH to {target} failed: {exc}") from exc
        result = CompletedRemote(
            returncode,
            stdout.decode("utf-8", "replace"),
            stderr.decode("utf-8", "replace"),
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
