"""Small, platform-neutral helpers shared by the CLI."""

from __future__ import annotations

import json
import os
import pathlib
import re
import tempfile
from typing import Any

from .errors import ValidationError


_TARGET_RE = re.compile(r"[A-Za-z0-9_.:@%+\-\[\]]{1,255}")


def validate_ssh_target(value: str) -> str:
    """Accept an OpenSSH alias/address without allowing it to become an option or shell text."""
    value = value.strip()
    if not value or value.startswith("-") or not _TARGET_RE.fullmatch(value):
        raise ValidationError(
            "SSH target must be an OpenSSH alias or user@host without spaces or shell syntax"
        )
    return value


def validate_slug(value: str, *, label: str = "value") -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", value):
        raise ValidationError(f"{label} must contain only letters, digits, '.', '_' or '-'")
    return value


def atomic_write_json(path: pathlib.Path, value: Any) -> None:
    """Replace a JSON file atomically without leaving a half-written registry/report."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = pathlib.Path(raw_tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        try:
            path.chmod(0o600)
        except OSError:
            pass  # Windows may not provide meaningful POSIX permission bits.
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def load_json(path: pathlib.Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot read valid JSON from {path}: {exc}") from exc


def print_payload(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, (dict, list)):
                print(f"{key}: {json.dumps(value, sort_keys=True)}")
            else:
                print(f"{key}: {value}")
        return
    print(payload)
