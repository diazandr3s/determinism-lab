"""Bounded, pure helpers for V4L2 mode-enumeration evidence.

The target emits the text produced by ``v4l2-ctl --list-formats-ext``.  Parsing stays on the
controller so shell output is data rather than executable input, and both the dashboard and
``labctl probe`` interpret a camera mode identically.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any


MAX_V4L2_ENUMERATION_BYTES = 128 * 1024
MAX_V4L2_DEVICES = 256
MAX_V4L2_MODES = 256
V4L2_ENDPOINT_FINGERPRINT_SCHEMA = "determinism-lab/v4l2-endpoint-fingerprint/v1"
DEFAULT_V4L2_MODE = {
    "device": "/dev/video0",
    "fourcc": "MJPG",
    "width": 1920,
    "height": 1080,
    "fps": 30.0,
}

# This function runs entirely on the measured target. Only its SHA-256 result crosses SSH; card,
# serial, USB topology and sysfs identifiers stay private. Keep the matching launcher function in
# scripts/run_app.sh byte-for-byte equivalent and pin that agreement in native contract tests.
V4L2_ENDPOINT_FINGERPRINT_SHELL = r'''v4l2_endpoint_fingerprint() {
  local node="$1" leaf class device driver cursor depth key value
  leaf=${node##*/}
  case "$node" in /dev/video[0-9]*) ;; *) return 2 ;; esac
  class="/sys/class/video4linux/$leaf"
  test -c "$node" && test -d "$class" || return 3
  device=$(readlink -f "$class/device") || return 3
  driver=$(readlink -f "$class/device/driver" 2>/dev/null || true)
  {
    printf 'schema=determinism-lab/v4l2-endpoint-fingerprint/v1\n'
    printf 'node=%s\n' "$node"
    printf 'device=%s\n' "$device"
    printf 'driver=%s\n' "${driver##*/}"
    for key in name index; do
      value=$(cat "$class/$key" 2>/dev/null || true)
      printf '%s=%s\n' "$key" "$value"
    done
    cursor="$device"
    depth=0
    while test "$cursor" != / && test "$depth" -lt 12; do
      printf 'ancestor[%s]=%s\n' "$depth" "${cursor##*/}"
      for key in idVendor idProduct serial bInterfaceNumber interface busnum devpath; do
        if test -f "$cursor/$key"; then
          value=$(cat "$cursor/$key" 2>/dev/null || true)
          printf 'ancestor[%s].%s=%s\n' "$depth" "$key" "$value"
        fi
      done
      cursor=${cursor%/*}; test -n "$cursor" || cursor=/
      depth=$((depth + 1))
    done
  } | LC_ALL=C sha256sum | cut -d' ' -f1
}'''


def parse_endpoint_fingerprints(text: str) -> dict[str, str]:
    """Parse unique privacy-safe endpoint digests from a bounded probe envelope."""
    result: dict[str, str] = {}
    for line in text.splitlines():
        if not line.startswith("FINGERPRINT "):
            continue
        parts = line.split()
        if (len(parts) != 3 or not re.fullmatch(r"/dev/video[0-9]+", parts[1])
                or not re.fullmatch(r"[0-9a-f]{64}", parts[2])):
            raise ValueError("malformed V4L2 endpoint fingerprint evidence")
        if parts[1] in result:
            raise ValueError("duplicate V4L2 endpoint fingerprint evidence")
        result[parts[1]] = parts[2]
    return result


def recorded_capture_device(video_device: Any, readiness: Any) -> str:
    """Return a node backed by the current complete typed probe, otherwise an empty string."""
    if not isinstance(video_device, str) or not re.fullmatch(r"/dev/video[0-9]+", video_device):
        return ""
    if not isinstance(readiness, Mapping):
        return ""
    sources = readiness.get("source_evidence")
    evidence = sources.get("v4l2") if isinstance(sources, Mapping) else None
    configured = evidence.get("configured_mode") if isinstance(evidence, Mapping) else None
    if (not isinstance(configured, Mapping)
            or evidence.get("enumeration_complete") is not True
            or evidence.get("configured_mode_supported") is not True
            or configured.get("device") != video_device):
        return ""
    return video_device


def validate_mode_request(value: Mapping[str, Any]) -> dict[str, Any]:
    """Return one strict, JSON-safe V4L2 request or raise ``ValueError``."""
    device = value.get("device")
    fourcc = value.get("fourcc")
    width = value.get("width")
    height = value.get("height")
    fps = value.get("fps")
    if not isinstance(device, str) or not re.fullmatch(r"/dev/video[0-9]+", device):
        raise ValueError("V4L2 device must have the form /dev/videoN")
    if not isinstance(fourcc, str) or not re.fullmatch(r"[A-Za-z0-9]{1,4}", fourcc):
        raise ValueError("V4L2 format must be a one-to-four character FOURCC")
    if type(width) is not int or not 32 <= width <= 7680:
        raise ValueError("V4L2 width must be an integer between 32 and 7680")
    if type(height) is not int or not 32 <= height <= 4320:
        raise ValueError("V4L2 height must be an integer between 32 and 4320")
    if (isinstance(fps, bool) or not isinstance(fps, (int, float))
            or not math.isfinite(float(fps)) or not 1 <= float(fps) <= 480):
        raise ValueError("V4L2 fps must be a finite number between 1 and 480")
    return {
        "device": device,
        "fourcc": fourcc,
        "width": width,
        "height": height,
        "fps": float(fps),
    }


def parse_v4l2_modes(text: str) -> list[tuple[str, int, int, float]]:
    """Parse distinct ``(fourcc, width, height, discrete_fps)`` tuples from v4l2-ctl.

    Every enumerated discrete rate is preserved. Continuous/stepwise capabilities are deliberately
    not guessed into a discrete benchmark contract.
    """
    modes: list[tuple[str, int, int, float]] = []
    fourcc = None
    size = None
    for line in text.splitlines():
        match = re.search(r"\[\d+\]:\s*'(\w+)'", line)
        if match:
            candidate = match.group(1)
            fourcc = candidate if re.fullmatch(r"[A-Za-z0-9]{1,4}", candidate) else None
            size = None
            continue
        if "Size:" in line:
            # A stepwise/continuous range is not evidence that either endpoint is a discrete
            # benchmark mode. Reset the prior size even when this declaration is unsupported so
            # an interval beneath it cannot inherit the preceding discrete geometry.
            size = None
            match = re.search(r"Size:\s*Discrete\s+(\d+)x(\d+)\b", line)
            if not match:
                continue
            candidate = (int(match.group(1)), int(match.group(2)))
            size = candidate if 32 <= candidate[0] <= 7680 \
                and 32 <= candidate[1] <= 4320 else None
            continue
        match = re.search(
            r"Interval:\s*Discrete\b.*\(([\d.]+)\s*fps\)", line)
        if not match or not fourcc or not size:
            continue
        try:
            fps = float(match.group(1))
        except ValueError:
            continue
        if not math.isfinite(fps) or not 0 < fps <= 1000:
            continue
        candidate = (fourcc, size[0], size[1], fps)
        if candidate not in modes:
            modes.append(candidate)
    return modes


def parse_v4l2_modes_by_node(text: str) -> dict[str, list[tuple[str, int, int, float]]]:
    """Parse bounded ``FMTS /dev/videoN`` sections emitted by the controller probe."""
    per_node: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("FMTS "):
            candidate = line[5:].strip()
            current = candidate if re.fullmatch(r"/dev/video[0-9]+", candidate) else None
            if current is not None:
                per_node.setdefault(current, [])
        elif line == "ENDFMTS":
            current = None
        elif current is not None:
            per_node[current].append(line)
    return {
        device: parse_v4l2_modes("\n".join(lines))
        for device, lines in per_node.items()
    }


def choose_capture_device(
    modes_by_node: Mapping[str, list[tuple[str, int, int, float]]],
    preferred: str | None = None,
    *,
    strict_preferred: bool = False,
) -> str:
    """Resolve one capture node without silently choosing or overriding explicit intent.

    A trusted saved node may disambiguate multiple capable nodes. An unsaved/default node is
    represented by ``None`` and therefore cannot. Explicit intent uses ``strict_preferred`` so a
    missing/non-capture node never falls through to a different camera.
    """
    candidates = sorted(device for device, modes in modes_by_node.items() if modes)
    if preferred in candidates:
        return str(preferred)
    if preferred is not None and strict_preferred:
        return ""
    return candidates[0] if len(candidates) == 1 else ""


def supports_mode(
    modes: list[tuple[str, int, int, float]], request: Mapping[str, Any],
) -> bool:
    """Whether the exact format, geometry, and discrete rate were enumerated."""
    return any(
        fourcc == request.get("fourcc")
        and width == request.get("width")
        and height == request.get("height")
        and abs(fps - float(request.get("fps", 0))) <= 0.1
        for fourcc, width, height, fps in modes
    )


def mode_dicts(modes: list[tuple[str, int, int, float]]) -> list[dict[str, Any]]:
    """Return the complete bounded mode set in deterministic, human-useful order."""
    if len(modes) > MAX_V4L2_MODES:
        raise ValueError(f"V4L2 enumeration exceeds the {MAX_V4L2_MODES}-mode limit")
    return [
        {"fourcc": fourcc, "width": width, "height": height, "fps": fps}
        for fourcc, width, height, fps in sorted(
            modes, key=lambda mode: (mode[1] * mode[2], mode[3], mode[0]), reverse=True
        )
    ]
