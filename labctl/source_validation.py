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
PHYSICAL_SOURCE_POLICY = "physical-baseline-2topology-3x2000/v1"
PHYSICAL_SOURCE_POLICY_VERSION = 1
PHYSICAL_SOURCES = frozenset({"hsb", "v4l2"})


def _mapping(value: Any) -> Mapping[str, Any]:
    """Treat malformed persisted nested values as absent instead of raising during recovery."""
    return value if isinstance(value, Mapping) else {}


def canonical_sha256(value: Any) -> str:
    """Hash one JSON-compatible value using one stable, cross-platform encoding."""
    payload = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def readiness_environment(readiness: Mapping[str, Any]) -> dict[str, Any]:
    """Return only immutable/current fields that physical evidence is allowed to inherit.

    Mutable presentation and physical-validation fields are excluded so applying validation does
    not invalidate its own digest.  Changes to deployment, image, binaries, engines, clocks,
    selected source, platform, or mandatory synthetic smoke produce a different identity.
    """
    readiness = _mapping(readiness)
    sources = _mapping(readiness.get("source_evidence"))
    source_environment = {}
    for source in ("hsb", "v4l2", "synthetic"):
        state = dict(_mapping(sources.get(source)))
        # The pointer is derived from this environment, so including it would make applying a
        # pointer invalidate its own hash. Detection/smoke facts remain part of the identity.
        state.pop("validation", None)
        if state:
            source_environment[source] = state
    if "selected" in sources:
        source_environment["selected"] = sources.get("selected")
    return {
        "status": readiness.get("status"),
        "selected_source": readiness.get("selected_source"),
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


def readiness_environment_sha256(readiness: Mapping[str, Any]) -> str:
    return canonical_sha256(readiness_environment(readiness))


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
    readiness["validated_sources"] = [
        item for item in ("synthetic", source)
        if item == source or synthetic_smoke_ready(readiness)
    ]
