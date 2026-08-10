"""Shared physical-source readiness state and evidence identity helpers.

Physical-source validation is deliberately narrower than scientific metric qualification.  It
records that the selected HSB or V4L2 path completed the reviewed fixed-N matrix under the current
deployment identities.  It never upgrades an intrinsically experimental or unavailable metric.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping


PHYSICAL_SOURCE_EVIDENCE_SCHEMA = "determinism-lab/physical-source-evidence/v1"
PHYSICAL_SOURCE_POLICY = "physical-baseline-2topology-3x2000/v4"
PHYSICAL_SOURCE_POLICY_VERSION = 4
# Shared by the benchmark qualifier and readiness loader so an evidence pointer created under an
# older row/catalog interpretation cannot remain active merely because its JSON is intact.
RESULT_QUALIFICATION_POLICY_VERSION = 7
PHYSICAL_SOURCES = frozenset({"hsb", "v4l2"})
LIFECYCLE_VALIDATION_SNAPSHOT_SCHEMA = (
    "determinism-lab/lifecycle-validation-snapshot/v1"
)
_LIFECYCLE_VALIDATION_TOKEN_FIELD = "pending_lifecycle_token"


def _mapping(value: Any) -> Mapping[str, Any]:
    """Treat malformed persisted nested values as absent instead of raising during recovery."""
    return value if isinstance(value, Mapping) else {}


def canonical_sha256(value: Any) -> str:
    """Hash one JSON-compatible value using one stable, cross-platform encoding."""
    payload = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def readiness_environment(
    readiness: Mapping[str, Any], physical_source: str | None = None,
) -> dict[str, Any]:
    """Return only immutable/current fields that physical evidence is allowed to inherit.

    Mutable presentation and physical-validation fields are excluded so applying validation does
    not invalidate its own digest. When ``physical_source`` is supplied, unrelated peripheral
    probes and the currently selected source are excluded. This lets one device retain independent
    HSB and V4L2 evidence while still binding each pointer to its own detection/configuration facts.
    """
    readiness = _mapping(readiness)
    sources = _mapping(readiness.get("source_evidence"))
    if physical_source is not None and physical_source not in PHYSICAL_SOURCES:
        raise ValueError(f"unsupported physical source {physical_source!r}")
    source_environment = {}
    included_sources = (
        (physical_source, "synthetic")
        if physical_source is not None else ("hsb", "v4l2", "synthetic")
    )
    for source in included_sources:
        state = dict(_mapping(sources.get(source)))
        # The pointer is derived from this environment, so including it would make applying a
        # pointer invalidate its own hash. Detection/smoke facts remain part of the identity.
        state.pop("validation", None)
        if state:
            source_environment[source] = state
    if physical_source is not None:
        source_environment["selected"] = physical_source
    elif "selected" in sources:
        source_environment["selected"] = sources.get("selected")
    return {
        "status": readiness.get("status"),
        "selected_source": physical_source or readiness.get("selected_source"),
        "source_probe": readiness.get("source_probe"),
        "source_evidence": source_environment,
        "platform_qualification": readiness.get("platform_qualification"),
        "family": readiness.get("family"),
        "deployment_identity": readiness.get("deployment_identity") or {},
        "image_identity": readiness.get("image_identity") or {},
        "image_mode": readiness.get("image_mode"),
        "application_identities": readiness.get("application_identities") or {},
        "engine_identities": readiness.get("engine_identities") or {},
        "clock_lock": readiness.get("clock_lock"),
        "clock_lock_attestation": readiness.get("clock_lock_attestation") or {},
        "source_clean": readiness.get("source_clean"),
        "smoke": readiness.get("smoke") or {},
    }


def readiness_environment_sha256(
    readiness: Mapping[str, Any], physical_source: str | None = None,
) -> str:
    return canonical_sha256(readiness_environment(readiness, physical_source))


def synthetic_smoke_ready(readiness: Mapping[str, Any]) -> bool:
    readiness = _mapping(readiness)
    smoke = _mapping(readiness.get("smoke"))
    synthetic = _mapping(_mapping(readiness.get("source_evidence")).get("synthetic"))
    return (
        smoke.get("single_process") == "ready"
        and smoke.get("distributed") == "ready"
        and smoke.get("load") is True
        and synthetic.get("smoke_status") == "ready"
    )


def derive_qualification_scope(readiness: Mapping[str, Any]) -> str:
    """Derive the legacy scope label without implying metric-level qualification."""
    readiness = _mapping(readiness)
    selected = readiness.get("selected_source")
    if selected == "synthetic":
        return "synthetic" if synthetic_smoke_ready(readiness) else "none"
    source_state = _mapping(_mapping(readiness.get("source_evidence")).get(selected))
    validation = _mapping(source_state.get("validation"))
    if (selected in PHYSICAL_SOURCES and synthetic_smoke_ready(readiness)
            and validation.get("status") == "ready"):
        return "physical_and_synthetic"
    return "synthetic_only" if synthetic_smoke_ready(readiness) else "none"


def current_validated_sources(readiness: Mapping[str, Any]) -> list[str]:
    """Return every independently current source in stable UI/export order."""
    readiness = _mapping(readiness)
    sources = _mapping(readiness.get("source_evidence"))
    validated = ["synthetic"] if synthetic_smoke_ready(readiness) else []
    for source in ("hsb", "v4l2"):
        validation = _mapping(_mapping(sources.get(source)).get("validation"))
        if validation.get("status") == "ready":
            validated.append(source)
    return validated


def invalidate_physical_validation(readiness: dict[str, Any], reason: str) -> None:
    """Mark active physical evidence stale while retaining its audit pointer."""
    selected = readiness.get("selected_source")
    sources = dict(_mapping(readiness.get("source_evidence")))
    for source in PHYSICAL_SOURCES:
        current = dict(_mapping(sources.get(source)))
        validation = dict(_mapping(current.get("validation")))
        if validation:
            validation.update({"status": "stale", "stale_reason": reason})
            current["validation"] = validation
            sources[source] = current
    readiness["source_evidence"] = sources
    readiness["qualification_scope"] = (
        "synthetic_only" if selected in PHYSICAL_SOURCES and synthetic_smoke_ready(readiness)
        else derive_qualification_scope(readiness)
    )
    readiness["validated_sources"] = current_validated_sources(readiness)


def invalidate_physical_source_validation(
    readiness: dict[str, Any], source: str, reason: str,
) -> None:
    """Stale one peripheral without discarding another independently proven path."""
    if source not in PHYSICAL_SOURCES:
        raise ValueError(f"unsupported physical source {source!r}")
    sources = dict(_mapping(readiness.get("source_evidence")))
    current = dict(_mapping(sources.get(source)))
    validation = dict(_mapping(current.get("validation")))
    if validation:
        validation.update({"status": "stale", "stale_reason": reason})
        current["validation"] = validation
        sources[source] = current
    readiness["source_evidence"] = sources
    readiness["qualification_scope"] = derive_qualification_scope(readiness)
    readiness["validated_sources"] = current_validated_sources(readiness)


def begin_lifecycle_physical_invalidation(
    readiness: dict[str, Any], reason: str, token: str,
) -> dict[str, Any]:
    """Stale only physical pointers that are ready when one lifecycle attempt begins.

    The returned snapshot is persisted beside the pending action.  A verified no-op may restore
    only an exact stale representation of one of these pointers, carrying this attempt's token.
    Already-stale pointers retain their original reason and are deliberately absent from the
    snapshot.
    """
    if (not isinstance(token, str) or len(token) != 32
            or any(character not in "0123456789abcdef" for character in token)):
        raise ValueError("lifecycle validation token must be 32 lowercase hex")
    if not isinstance(reason, str) or not reason:
        raise ValueError("lifecycle validation reason must be non-empty")

    sources = dict(_mapping(readiness.get("source_evidence")))
    snapshots: dict[str, dict[str, Any]] = {}
    for source in sorted(PHYSICAL_SOURCES):
        current = dict(_mapping(sources.get(source)))
        validation = dict(_mapping(current.get("validation")))
        # A later lifecycle attempt supersedes an abandoned pending action, but must not change
        # the audit reason of the already-stale pointer that action left behind.
        validation.pop(_LIFECYCLE_VALIDATION_TOKEN_FIELD, None)
        if validation.get("status") == "ready":
            snapshots[source] = dict(validation)
            validation.update({
                "status": "stale",
                "stale_reason": reason,
                _LIFECYCLE_VALIDATION_TOKEN_FIELD: token,
            })
        if validation:
            current["validation"] = validation
            sources[source] = current
    readiness["source_evidence"] = sources
    readiness["qualification_scope"] = derive_qualification_scope(readiness)
    readiness["validated_sources"] = current_validated_sources(readiness)
    return {
        "schema": LIFECYCLE_VALIDATION_SNAPSHOT_SCHEMA,
        "token": token,
        "reason": reason,
        "validations": snapshots,
    }


def restore_lifecycle_physical_validation(
    readiness: dict[str, Any], snapshot: Mapping[str, Any],
) -> bool:
    """Restore only pointers exactly invalidated by the matching lifecycle attempt."""
    snapshot = _mapping(snapshot)
    token = snapshot.get("token")
    reason = snapshot.get("reason")
    originals = _mapping(snapshot.get("validations"))
    if (snapshot.get("schema") != LIFECYCLE_VALIDATION_SNAPSHOT_SCHEMA
            or not isinstance(token, str) or len(token) != 32
            or any(character not in "0123456789abcdef" for character in token)
            or not isinstance(reason, str) or not reason):
        return False

    sources = dict(_mapping(readiness.get("source_evidence")))
    restored = False
    for source in sorted(PHYSICAL_SOURCES):
        original = originals.get(source)
        if not isinstance(original, Mapping) or original.get("status") != "ready":
            continue
        original = dict(original)
        expected_stale = dict(original)
        expected_stale.update({
            "status": "stale",
            "stale_reason": reason,
            _LIFECYCLE_VALIDATION_TOKEN_FIELD: token,
        })
        current = dict(_mapping(sources.get(source)))
        validation = dict(_mapping(current.get("validation")))
        if validation != expected_stale:
            continue
        current["validation"] = original
        sources[source] = current
        restored = True

    if restored:
        readiness["source_evidence"] = sources
        readiness["qualification_scope"] = derive_qualification_scope(readiness)
        readiness["validated_sources"] = current_validated_sources(readiness)
    return restored


def clear_lifecycle_physical_invalidation(
    readiness: dict[str, Any], snapshot: Mapping[str, Any],
) -> None:
    """Remove this completed attempt's private token without changing stale audit state."""
    snapshot = _mapping(snapshot)
    token = snapshot.get("token")
    if not isinstance(token, str):
        return
    sources = dict(_mapping(readiness.get("source_evidence")))
    changed = False
    for source in sorted(PHYSICAL_SOURCES):
        current = dict(_mapping(sources.get(source)))
        validation = dict(_mapping(current.get("validation")))
        if validation.get(_LIFECYCLE_VALIDATION_TOKEN_FIELD) != token:
            continue
        validation.pop(_LIFECYCLE_VALIDATION_TOKEN_FIELD, None)
        current["validation"] = validation
        sources[source] = current
        changed = True
    if changed:
        readiness["source_evidence"] = sources


def validation_reference(evidence: Mapping[str, Any], *, evidence_path: str,
                         evidence_sha256: str) -> dict[str, Any]:
    """Build the bounded registry reference; full row evidence stays in the private artifact."""
    evidence = _mapping(evidence)
    coverage = _mapping(evidence.get("coverage"))
    return {
        "schema": PHYSICAL_SOURCE_EVIDENCE_SCHEMA,
        "status": "ready",
        "policy": PHYSICAL_SOURCE_POLICY,
        "policy_version": PHYSICAL_SOURCE_POLICY_VERSION,
        "validated_at": evidence.get("created_at"),
        "environment_sha256": evidence.get("environment_sha256"),
        "configuration_sha256": evidence.get("configuration_sha256"),
        "evidence_path": evidence_path,
        "evidence_sha256": evidence_sha256,
        "coverage": {
            "single_process": dict(_mapping(coverage.get("single_process"))),
            "distributed": dict(_mapping(coverage.get("distributed"))),
        },
        "metric_scope": dict(_mapping(evidence.get("metric_scope"))),
    }


def apply_validation_reference(readiness: dict[str, Any], source: str,
                               reference: Mapping[str, Any]) -> None:
    if source not in PHYSICAL_SOURCES:
        raise ValueError(f"unsupported physical source {source!r}")
    sources = dict(_mapping(readiness.get("source_evidence")))
    current = dict(_mapping(sources.get(source)))
    current["validation"] = dict(reference)
    sources[source] = current
    readiness["source_evidence"] = sources
    readiness["qualification_scope"] = derive_qualification_scope(readiness)
    readiness["validated_sources"] = current_validated_sources(readiness)
