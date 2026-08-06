"""One pure validation contract for capture-bracketing GDM evidence."""

from __future__ import annotations

import math
from typing import Any, Mapping


GRAPHICS_ATTESTATION_SCHEMA = "determinism-lab/graphics-attestation/v2"
GRAPHICS_ATTESTATION_SOURCES = frozenset({"host_probe", "control_verified"})
GRAPHICS_OBSERVATION_MAX_AGE = 15.0
GRAPHICS_POST_OBSERVATION_TIMEOUT = 20.0


def verified_graphics_attestation_error(row: Mapping[str, Any]) -> str | None:
    """Return why a claimed verified attestation is invalid, or ``None`` when sound."""
    attestation = row.get("graphics_attestation")
    if not isinstance(attestation, Mapping):
        return "capture has no structured GDM graphics attestation"
    if attestation.get("schema") != GRAPHICS_ATTESTATION_SCHEMA:
        return "capture GDM graphics attestation schema is unsupported"
    if attestation.get("status") != "verified":
        return (
            "capture GDM graphics attestation is "
            f"{attestation.get('status') or 'unverified'}"
        )
    expected = attestation.get("expected")
    before = attestation.get("before")
    after = attestation.get("after")
    if any(type(value) is not bool for value in (expected, before, after)):
        return "verified GDM attestation has non-boolean state evidence"
    if before != expected or after != expected:
        return "GDM state did not match the registered expectation around capture"
    timestamps = tuple(attestation.get(field) for field in (
        "before_observed_at", "capture_started_at", "capture_ended_at",
        "after_observed_at",
    ))
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not math.isfinite(value) or value < 0 for value in timestamps):
        return "verified GDM attestation has invalid capture timestamps"
    before_at, capture_started_at, capture_ended_at, after_at = timestamps
    if not (before_at <= capture_started_at < capture_ended_at < after_at):
        return "verified GDM attestation does not bracket the capture window"
    if capture_started_at - before_at > GRAPHICS_OBSERVATION_MAX_AGE:
        return "verified pre-capture GDM observation was stale at capture start"
    if after_at - capture_ended_at > GRAPHICS_POST_OBSERVATION_TIMEOUT:
        return "verified post-capture GDM observation was too late"
    if any(attestation.get(field) not in GRAPHICS_ATTESTATION_SOURCES
           for field in ("before_source", "after_source")):
        return "verified GDM attestation has an unsupported observation source"
    if row.get("graphics_enabled") != expected:
        return "row graphics state conflicts with its GDM attestation"
    if row.get("graphics_expected") != expected:
        return "row graphics expectation conflicts with its GDM attestation"
    return None
