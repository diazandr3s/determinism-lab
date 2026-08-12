"""Pure, shared validation for replayable benchmark run requests.

This module deliberately has no dashboard, registry, or network imports.  Both the local
``labctl`` preview and the dashboard apply path call the same code, so a reviewed dry-run cannot
accept a typo or silently reinterpret a value that the server later rejects.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from typing import Any

from .scheduling import normalize_scheduling, scheduling_from_request


RUN_REQUEST_FIELDS = frozenset({
    "application_id", "distributed", "source", "transport", "sim_transport",
    "kernel", "bodies", "load", "ai_model", "ai_size", "show_camera", "show_depth",
    "knobs", "scheduler", "workers", "scheduling", "critical_sms", "mps",
    "graphical_desktop",
    "video_format", "video_width", "video_height",
    "video_fps", "sim_width", "sim_height", "sim_bytes", "sim_fps", "sim_chunk",
    "hsb_digital_gain", "digital_gain", "exposure", "analog_gain",
    # Browser-only presentation aliases. Canonical agent requests should omit them.
    "rtos", "pin", "greenctx", "cam", "depth",
})
BENCHMARK_REPEATS_RANGE = (1, 20)
BENCHMARK_SAMPLES_RANGE = (100, 50_000)
BENCHMARK_DEFAULT_SAMPLES = 2_000
BENCHMARK_LABEL_MAX_LENGTH = 120
BENCHMARK_STATUS_SCHEMA = "determinism-lab/benchmark-status/v1"
BENCHMARK_WAIT_DEFAULT_TIMEOUT = 3_600.0
BENCHMARK_WAIT_DEFAULT_POLL = 2.0
BENCHMARK_WAIT_TIMEOUT_RANGE = (1.0, 86_400.0)
BENCHMARK_WAIT_POLL_RANGE = (0.1, 60.0)

# Run-request values intentionally remain the executable vocabulary used by both native launchers.
# The catalog IDs are presentation/extension identities.  Keep this one explicit adapter at the
# shared schema boundary so an application that advertises a subset cannot accept a source or
# workload it does not implement.
REQUEST_SOURCE_IDS = {"roce": "hsb", "v4l2": "v4l2", "sim": "synthetic"}


def validate_benchmark_count(name: str, value: Any) -> int:
    """Validate one public benchmark count without bool/string coercion or clamping."""
    bounds = {
        "repeats": BENCHMARK_REPEATS_RANGE,
        "samples": BENCHMARK_SAMPLES_RANGE,
    }.get(name)
    if bounds is None:
        raise ValueError(f"unknown benchmark count {name!r}")
    lower, upper = bounds
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{name} must be an integer between {lower} and {upper}")
    return value


def validate_benchmark_counts(repeats: Any, samples: Any) -> tuple[int, int]:
    return (validate_benchmark_count("repeats", repeats),
            validate_benchmark_count("samples", samples))


def validate_benchmark_wait(timeout: Any, poll: Any) -> tuple[float, float]:
    """Validate one bounded asynchronous wait without bool/string/NaN coercion."""
    values = []
    for name, value, bounds in (
        ("timeout", timeout, BENCHMARK_WAIT_TIMEOUT_RANGE),
        ("poll", poll, BENCHMARK_WAIT_POLL_RANGE),
    ):
        lower, upper = bounds
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not lower <= float(value) <= upper):
            raise ValueError(
                f"{name} must be a finite number between {lower:g} and {upper:g} seconds"
            )
        values.append(float(value))
    return values[0], values[1]


def validate_benchmark_label(value: Any) -> str:
    """Return one bounded label without coercing attacker-shaped JSON values."""
    if not isinstance(value, str):
        raise ValueError("label must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("label must be valid UTF-8 text") from exc
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("label must not contain control characters")
    if len(value) > BENCHMARK_LABEL_MAX_LENGTH:
        raise ValueError(
            f"label must contain at most {BENCHMARK_LABEL_MAX_LENGTH} characters")
    return value


def application_contract(
    applications: Iterable[Mapping[str, Any]], default_application_id: str
) -> tuple[dict[str, bool], dict[bool, str]]:
    """Return all explicit IDs plus unambiguous defaults for the legacy topology selector."""
    topologies: dict[str, bool] = {}
    grouped: dict[bool, list[str]] = {False: [], True: []}
    for application in applications:
        app_id = application.get("id")
        topology = application.get("topology")
        if not isinstance(app_id, str) or topology not in ("single-process", "distributed"):
            raise ValueError("catalog application has an invalid id or topology")
        if app_id in topologies:
            raise ValueError(f"catalog has duplicate application id {app_id!r}")
        distributed = topology == "distributed"
        topologies[app_id] = distributed
        grouped[distributed].append(app_id)
    if default_application_id not in topologies or topologies[default_application_id]:
        raise ValueError("catalog default application must be a known single-process application")
    legacy = {False: default_application_id}
    if len(grouped[True]) == 1:
        legacy[True] = grouped[True][0]
    return topologies, legacy


def application_support_contract(
    applications: Iterable[Mapping[str, Any]],
) -> dict[str, dict[str, frozenset[str]]]:
    """Return the executable source/workload/metric subsets declared by every application."""
    output: dict[str, dict[str, frozenset[str]]] = {}
    for application in applications:
        app_id = application.get("id")
        if not isinstance(app_id, str) or not app_id or app_id in output:
            raise ValueError("catalog application has an invalid or duplicate id")
        support: dict[str, frozenset[str]] = {}
        for field in ("source_ids", "workload_ids", "metric_ids"):
            values = application.get(field)
            if (not isinstance(values, list) or not values
                    or any(not isinstance(value, str) or not value for value in values)
                    or len(values) != len(set(values))):
                raise ValueError(f"catalog application {app_id!r} has invalid {field}")
            support[field] = frozenset(values)
        scheduling_roles = application.get("scheduling_roles", [])
        if (not isinstance(scheduling_roles, list)
                or any(not isinstance(value, str) or not value for value in scheduling_roles)
                or len(scheduling_roles) != len(set(scheduling_roles))):
            raise ValueError(
                f"catalog application {app_id!r} has invalid scheduling_roles")
        support["scheduling_roles"] = frozenset(scheduling_roles)
        output[app_id] = support
    return output


def resolve_application_id(
    body: Mapping[str, Any],
    application_topologies: Mapping[str, bool],
    legacy_application_ids: Mapping[bool, str],
) -> str:
    """Resolve canonical/legacy application selectors without type coercion."""
    explicit = body.get("application_id")
    if explicit is not None and not isinstance(explicit, str):
        raise ValueError("application_id must be a string")
    legacy = bool(body.get("distributed"))
    app_id = explicit if explicit is not None else legacy_application_ids.get(legacy)
    if app_id is None:
        raise ValueError("legacy distributed flag is ambiguous; send application_id explicitly")
    if app_id not in application_topologies:
        raise ValueError(f"unknown application_id {app_id!r}")
    if explicit is not None and "distributed" in body \
            and legacy != application_topologies[app_id]:
        raise ValueError("application_id conflicts with legacy distributed flag")
    return app_id


def canonicalize_run_request(body: Mapping[str, Any]) -> dict[str, Any]:
    """Add canonical controls to an alias-only request written by pre-schema releases."""
    result = dict(body)
    if "knobs" not in result and any(key in result for key in ("rtos", "pin", "greenctx")):
        result["knobs"] = ",".join(
            token for alias, token in (("rtos", "k1"), ("pin", "k2"), ("greenctx", "k3"))
            if result.get(alias) is True
        )
    for alias, canonical in (("cam", "show_camera"), ("depth", "show_depth")):
        if canonical not in result and alias in result:
            result[canonical] = result[alias]
    return result


def validate_run_request(
    body: Any,
    *,
    application_topologies: Mapping[str, bool],
    legacy_application_ids: Mapping[bool, str],
    application_support: Mapping[str, Mapping[str, Iterable[str]]] | None = None,
    ai_models: Iterable[str],
    default_source: str = "roce",
    scheduling_roles: Iterable[str] | None = None,
) -> str:
    """Return an empty string for a valid request, otherwise one stable operator error."""
    if not isinstance(body, dict):
        return "run request must be an object"
    unknown = sorted(str(key) for key in body if key not in RUN_REQUEST_FIELDS)
    if unknown:
        return "unknown run request field(s): " + ", ".join(unknown)
    normalized = canonicalize_run_request(body)
    try:
        application_id = resolve_application_id(
            normalized, application_topologies, legacy_application_ids)
    except ValueError as exc:
        return str(exc)
    for key in ("load", "show_camera", "show_depth", "mps", "graphical_desktop", "distributed",
                "rtos", "pin", "greenctx", "cam", "depth"):
        if key in normalized and not isinstance(normalized[key], bool):
            return f"{key} must be a boolean"
    if "knobs" in normalized and not isinstance(normalized["knobs"], str):
        return "knobs must be a string"
    knobs = [token for token in (normalized.get("knobs") or "").split(",") if token]
    if len(knobs) != len(set(knobs)) or any(token not in ("k1", "k2", "k3") for token in knobs):
        return "knobs must be a unique comma-list of k1, k2, and k3"
    for alias, token in (("rtos", "k1"), ("pin", "k2"), ("greenctx", "k3")):
        if alias in normalized and normalized[alias] != (token in knobs):
            return f"{alias} conflicts with canonical knobs"
    if "scheduler" in body and body["scheduler"] not in ("busypoll", "simple"):
        return "scheduler must be busypoll or simple"
    if "workers" in body:
        if type(body["workers"]) is not int or not 1 <= body["workers"] <= 256:
            return "workers must be an integer between 1 and 256"
    declared_scheduling_roles = (tuple(scheduling_roles)
        if scheduling_roles is not None
        else tuple((application_support or {}).get(application_id, {}).get(
            "scheduling_roles", ("critical", "ai"))))
    try:
        if "scheduling" in normalized:
            if not declared_scheduling_roles:
                return f"application {application_id!r} does not support runtime scheduling"
            normalize_scheduling(
                normalized["scheduling"], allowed_roles=declared_scheduling_roles)
        elif declared_scheduling_roles:
            scheduling_from_request(normalized, allowed_roles=declared_scheduling_roles)
    except ValueError as exc:
        return str(exc)
    for alias, canonical_key in (("cam", "show_camera"), ("depth", "show_depth")):
        if alias in normalized and normalized[alias] != bool(normalized.get(canonical_key)):
            return f"{alias} conflicts with {canonical_key}"
    if normalized.get("graphical_desktop") is False \
            and (normalized.get("show_camera") or normalized.get("show_depth")):
        return "camera and depth viewers require Graphical Desktop ON"
    enums = {
        "source": ("roce", "v4l2", "sim"),
        "transport": ("auto", "roce", "sockets", "coe"),
        "sim_transport": ("memory", "pcie", "udp", "tcp"),
        "kernel": ("off", "roi", "nbody"),
        "ai_model": tuple(ai_models),
    }
    for key, allowed in enums.items():
        if key in normalized and normalized[key] not in (None, "") \
                and normalized[key] not in allowed:
            return f"{key} must be one of {', '.join(allowed)}"
    ranges = {
        "bodies": (4096, 524288), "ai_size": (294, 1400), "critical_sms": (1, 10000),
        "video_width": (32, 7680), "video_height": (32, 4320),
        "sim_width": (64, 16384), "sim_height": (64, 16384), "sim_bytes": (0, 268435456),
        "sim_chunk": (0, 65467), "digital_gain": (0, 255),
        "hsb_digital_gain": (0, 255), "exposure": (-1, 65535), "analog_gain": (-1, 65535),
    }
    for key, (lower, upper) in ranges.items():
        if key not in normalized or normalized[key] in (None, ""):
            continue
        if isinstance(normalized[key], bool) or not isinstance(normalized[key], int):
            return f"{key} must be an integer"
        value = normalized[key]
        if not lower <= value <= upper:
            return f"{key} must be between {lower} and {upper}"
    for key, (lower, upper) in {"video_fps": (1, 480), "sim_fps": (1, 1000)}.items():
        if key not in normalized or normalized[key] in (None, ""):
            continue
        value = normalized[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(float(value)):
            return f"{key} must be a finite number"
        if not lower <= float(value) <= upper:
            return f"{key} must be between {lower} and {upper}"
    if normalized.get("ai_size") not in (None, "") and int(normalized["ai_size"]) % 14:
        return "ai_size must be a multiple of 14"
    if normalized.get("video_format") not in (None, ""):
        if not isinstance(normalized["video_format"], str):
            return "video_format must be a string"
        if not re.fullmatch(r"[A-Za-z0-9]{1,4}", normalized["video_format"]):
            return "video_format must be a one-to-four character FOURCC"
    if ("digital_gain" in normalized and "hsb_digital_gain" in normalized
            and normalized["digital_gain"] != normalized["hsb_digital_gain"]):
        return "digital_gain conflicts with hsb_digital_gain"
    requested_gain = normalized.get("hsb_digital_gain", normalized.get("digital_gain"))
    if requested_gain is not None and requested_gain not in (0, 1, 2, 4, 8, 16, 32, 64):
        return "hsb_digital_gain must be one of 0, 1, 2, 4, 8, 16, 32, and 64"
    if normalized.get("exposure") is not None and normalized["exposure"] != -1 \
            and not 12 <= normalized["exposure"] <= 65535:
        return "exposure must be -1 or between 12 and 65535"
    source = normalized.get("source") or default_source
    if source != "roce" and normalized.get("transport") not in (None, "", "auto"):
        return "transport is only valid for the HSB source"
    if application_support is not None:
        support = application_support.get(application_id)
        if not isinstance(support, Mapping):
            return f"application {application_id!r} has no executable support contract"
        source_id = REQUEST_SOURCE_IDS.get(source)
        if source_id not in set(support.get("source_ids") or ()):
            return f"application {application_id!r} does not support source {source_id!r}"
        kernel = normalized.get("kernel") or "roi"
        if kernel not in set(support.get("workload_ids") or ()):
            return f"application {application_id!r} does not support workload {kernel!r}"
        if (normalized.get("load") or normalized.get("show_depth")) \
                and "depth-anything-v3" not in set(support.get("workload_ids") or ()):
            return (f"application {application_id!r} does not support workload "
                    "'depth-anything-v3'")
    return ""
