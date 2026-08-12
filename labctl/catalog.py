"""Validated, shared access to the repository's extensibility descriptors.

The browser, controller, collector, benchmark aggregator, and result bundle must all interpret
application topology and metric fields the same way.  Keeping that interpretation here prevents a
new descriptor from requiring a matching hard-coded switch in four Python modules.
"""

import json
import math
import re
from functools import lru_cache
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = REPO_ROOT / "catalog" / "catalog.json"
DEPENDENCY_LOCK_PATH = REPO_ROOT / "catalog" / "dependency-lock.json"

# These names are implementations, not presentation metadata. Adding an entry still requires code
# that implements it; a typo must fail startup/code generation instead of silently producing a UI
# control that the backend cannot honor.
RUNNER_CONTRACTS = {
    "systemd-container": {
        "topology": "single-process",
        "roles": {"critical", "ai", "camera-viewer", "depth-viewer"},
    },
    "systemd-container-roles": {
        "topology": "distributed",
        "roles": {"critical", "ai", "camviz", "depthviz"},
    },
    # Custom-app phase 1: the application owner/agent starts a finite run using its reviewed
    # command, then the dashboard ingests the finalized host-span artifact.  This adapter is
    # intentionally not a licence for run_app.sh to execute an arbitrary catalog binary.
    "host-span-artifact": {
        "topology": "single-process",
        "roles": {"measurement"},
    },
}
SOURCE_ADAPTER_CONTRACTS = {
    "hsb": {
        "descriptor_id": "hsb",
        "probe_adapter": "hololink-enumeration",
        "transports": {"auto", "roce", "sockets", "coe"},
        "required_capabilities": {"hololink"},
        "settings": {"transport": "enum", "digital_gain": "integer"},
    },
    "v4l2": {
        "descriptor_id": "v4l2",
        "probe_adapter": "v4l2-formats",
        "transports": {"v4l2"},
        "required_capabilities": {"v4l2"},
        "settings": {
            "device": "string", "width": "integer", "height": "integer",
            "format": "enum", "fps": "number",
        },
    },
    "sim": {
        "descriptor_id": "synthetic",
        "probe_adapter": "always-available",
        "transports": {"memory", "pcie", "udp", "tcp"},
        "required_capabilities": {"nvidia-gpu"},
        "settings": {
            "transport": "enum", "width": "integer", "height": "integer",
            "fps": "number", "chunk": "integer",
        },
    },
}
SUPPORTED_RUNNER_ADAPTERS = set(RUNNER_CONTRACTS)
SUPPORTED_TOPOLOGIES = {contract["topology"] for contract in RUNNER_CONTRACTS.values()}
SUPPORTED_METRIC_KINDS = {"span"}
SUPPORTED_METRIC_UNITS = {"ns"}
SUPPORTED_CLOCK_DOMAINS = {"source-to-host", "source", "host", "cuda-device"}
SUPPORTED_UI_GROUPS = {"pipeline", "primary", "technical"}
SUPPORTED_SETTING_TYPES = {"enum", "integer", "number", "string"}
SUPPORTED_WORKLOAD_KINDS = {"critical-kernel", "gpu-antagonist"}
SUPPORTED_CAPABILITIES = {"nvidia-gpu", "holoscan-sdk", "ucxx", "hololink", "v4l2"}
SUPPORTED_SMOKE_SCENARIOS = {
    "synthetic-baseline", "synthetic-ai-load", "finite-host-span",
}
SUPPORTED_AGGREGATIONS = {
    "n", "min", "mean", "p50", "p90", "p99", "max", "std", "abs_jitter",
}
SUPPORTED_METRIC_QUALIFICATIONS = {"comparison-grade", "experimental", "unavailable"}
EFFECTIVE_SOURCE_IDS = {"hsb": "hsb", "v4l2": "v4l2", "sim": "synthetic"}

_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+\-]{0,79}")
_BINARY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+\-]{0,127}")
_COLOR_PATTERN = re.compile(r"#[0-9A-Fa-f]{6}")
_TIMESTAMP_FIELDS = {"t0_ns", "tm_ns", "t1_ns"}
_TIMESTAMP_DIAGNOSTICS = {
    "cross_clock_source_after_receiver", "negative_source_to_memory",
    "negative_sensor_readout", "cross_clock_metadata_after_receiver",
    "negative_post_receiver_segment", "missing_split_timestamp",
}
_SETTING_FIELDS = {"id", "type", "default", "minimum", "maximum", "step"}


def _read_object(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{Path(path).name} must contain a JSON object")
    return value


def _rows(catalog, section):
    rows = catalog.get(section)
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"catalog section {section!r} must be a non-empty array")
    seen = set()
    for index, row in enumerate(rows):
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not _ID_PATTERN.fullmatch(row["id"])):
            raise ValueError(f"{section}[{index}] has no non-empty string id")
        if row["id"] in seen:
            raise ValueError(f"duplicate {section} id {row['id']!r}")
        seen.add(row["id"])
        for nested in ("settings", "models"):
            values = row.get(nested)
            if values is None:
                continue
            if not isinstance(values, list):
                raise ValueError(f"{section} {row['id']!r} {nested} must be an array")
            nested_ids = [value.get("id") for value in values if isinstance(value, dict)]
            if (len(nested_ids) != len(values)
                    or any(not isinstance(v, str) or not _ID_PATTERN.fullmatch(v)
                           for v in nested_ids)
                    or len(nested_ids) != len(set(nested_ids))):
                raise ValueError(f"{section} {row['id']!r} has duplicate/invalid {nested} ids")
    return rows, seen


def _nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def _string_list(value, *, allowed=None, exact=None):
    if (not isinstance(value, list) or not value
            or any(not isinstance(item, str) or not _ID_PATTERN.fullmatch(item)
                   for item in value)
            or len(value) != len(set(value))):
        return False
    values = set(value)
    if allowed is not None and not values <= set(allowed):
        return False
    return exact is None or values == set(exact)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _validate_setting(setting, owner):
    """Validate the small settings schema rendered by the browser and consumed by launchers."""
    setting_id = setting["id"]
    if set(setting) - _SETTING_FIELDS:
        raise ValueError(f"{owner} setting {setting_id!r} has unsupported fields")
    setting_type = setting.get("type")
    if not isinstance(setting_type, str) or setting_type not in SUPPORTED_SETTING_TYPES:
        raise ValueError(f"{owner} setting {setting_id!r} has unsupported type")
    if "default" not in setting:
        raise ValueError(f"{owner} setting {setting_id!r} has no default")
    default = setting["default"]
    if setting_type == "integer":
        valid_default = type(default) is int
    elif setting_type == "number":
        valid_default = _number(default)
    else:
        valid_default = _nonempty_string(default)
    if not valid_default:
        raise ValueError(f"{owner} setting {setting_id!r} has invalid default")

    bounds = {key: setting[key] for key in ("minimum", "maximum", "step") if key in setting}
    if bounds and setting_type not in {"integer", "number"}:
        raise ValueError(f"{owner} setting {setting_id!r} has bounds for a non-numeric type")
    numeric_check = ((lambda value: type(value) is int)
                     if setting_type == "integer" else _number)
    if any(not numeric_check(value) for value in bounds.values()):
        raise ValueError(f"{owner} setting {setting_id!r} has invalid numeric bounds")
    minimum = setting.get("minimum")
    maximum = setting.get("maximum")
    step = setting.get("step")
    if minimum is not None and maximum is not None and minimum > maximum:
        raise ValueError(f"{owner} setting {setting_id!r} has inverted bounds")
    if minimum is not None and default < minimum:
        raise ValueError(f"{owner} setting {setting_id!r} default is below minimum")
    if maximum is not None and default > maximum:
        raise ValueError(f"{owner} setting {setting_id!r} default is above maximum")
    if step is not None and step <= 0:
        raise ValueError(f"{owner} setting {setting_id!r} step must be positive")


def _validate_policy(policy, owner):
    if (not isinstance(policy, dict)
            or set(policy) != {"status", "interpretation", "reason"}
            or not isinstance(policy.get("status"), str)
            or policy["status"] not in SUPPORTED_METRIC_QUALIFICATIONS
            or not _nonempty_string(policy.get("interpretation"))
            or not _nonempty_string(policy.get("reason"))):
        raise ValueError(f"{owner} has invalid qualification policy")


def validate_catalog(catalog):
    """Validate every backend-consumed descriptor field and cross-reference."""
    if (not isinstance(catalog, dict) or type(catalog.get("schema_version")) is not int
            or catalog["schema_version"] != 1):
        raise ValueError("catalog.json with schema_version 1 is required")
    if (not isinstance(catalog.get("catalog_id"), str)
            or not _ID_PATTERN.fullmatch(catalog["catalog_id"])):
        raise ValueError("catalog_id must be a non-empty identifier")
    ids = {}
    for section in ("applications", "sources", "workloads", "metrics", "platforms"):
        _values, ids[section] = _rows(catalog, section)
        for row in _values:
            if not _nonempty_string(row.get("label")):
                raise ValueError(f"{section} {row['id']!r} has no label")

    priorities = []
    known_transports = set()
    for source in catalog["sources"]:
        source_id = source["id"]
        factory_id = source.get("factory_id")
        contract = (SOURCE_ADAPTER_CONTRACTS.get(factory_id)
                    if isinstance(factory_id, str) else None)
        if contract is None:
            raise ValueError(f"source {source_id!r} has unsupported factory_id {factory_id!r}")
        if source_id != contract["descriptor_id"]:
            raise ValueError(
                f"source {source_id!r} is not the registered descriptor for factory_id "
                f"{factory_id!r}")
        probe_adapter = source.get("probe_adapter")
        if probe_adapter != contract["probe_adapter"]:
            raise ValueError(
                f"source {source_id!r} has unsupported probe_adapter {probe_adapter!r} "
                f"for factory_id {factory_id!r}")
        priority = source.get("priority")
        if type(priority) is not int or priority < 0:
            raise ValueError(f"source {source_id!r} has invalid priority")
        priorities.append(priority)
        transports = source.get("transports")
        if not _string_list(transports, exact=contract["transports"]):
            raise ValueError(f"source {source_id!r} has unsupported/malformed transports")
        known_transports.update(transports)
        capabilities = source.get("required_capabilities")
        if not _string_list(capabilities, exact=contract["required_capabilities"]):
            raise ValueError(f"source {source_id!r} has invalid required_capabilities")

        settings = source.get("settings")
        if not isinstance(settings, list) or not settings:
            raise ValueError(f"source {source_id!r} has invalid settings")
        actual_setting_types = {
            setting["id"]: setting.get("type") for setting in settings
            if isinstance(setting, dict) and "id" in setting
        }
        if actual_setting_types != contract["settings"]:
            raise ValueError(f"source {source_id!r} has unsupported/malformed settings")
        for setting in settings:
            _validate_setting(setting, f"source {source_id!r}")
        transport_setting = next(
            (setting for setting in settings if setting["id"] == "transport"), None)
        if (transport_setting is not None
                and transport_setting.get("default") not in set(transports)):
            raise ValueError(f"source {source_id!r} has invalid transport default")
        for positive_setting in ("width", "height", "fps"):
            setting = next((item for item in settings if item["id"] == positive_setting), None)
            if setting is not None and setting["default"] <= 0:
                raise ValueError(
                    f"source {source_id!r} setting {positive_setting!r} must be positive")
    if len(priorities) != len(set(priorities)):
        raise ValueError("source priority values must be unique")

    for workload in catalog["workloads"]:
        workload_id = workload["id"]
        kind = workload.get("kind")
        if not isinstance(kind, str) or kind not in SUPPORTED_WORKLOAD_KINDS:
            raise ValueError(f"workload {workload_id!r} has unsupported kind {kind!r}")
        settings = workload.get("settings", [])
        if not isinstance(settings, list):
            raise ValueError(f"workload {workload_id!r} settings must be an array")
        for setting in settings:
            _validate_setting(setting, f"workload {workload_id!r}")

        model_fields = {
            "models", "default_model_id", "input_sizes", "input_multiple",
            "minimum_input_size", "maximum_input_size",
        }
        if kind == "critical-kernel":
            if any(field in workload for field in model_fields):
                raise ValueError(
                    f"critical-kernel workload {workload_id!r} has GPU model fields")
            continue
        if settings:
            raise ValueError(f"gpu-antagonist workload {workload_id!r} has unsupported settings")
        models = workload.get("models")
        if (not isinstance(models, list) or not models
                or any(not _nonempty_string(model.get("label")) for model in models)):
            raise ValueError(f"gpu-antagonist workload {workload_id!r} has invalid models")
        model_ids = {model["id"] for model in models}
        if (not isinstance(workload.get("default_model_id"), str)
                or workload["default_model_id"] not in model_ids):
            raise ValueError(f"workload {workload_id!r} default_model_id is unresolved")
        input_sizes = workload.get("input_sizes")
        multiple = workload.get("input_multiple")
        minimum = workload.get("minimum_input_size")
        maximum = workload.get("maximum_input_size")
        if (not isinstance(input_sizes, list) or not input_sizes
                or any(type(size) is not int or size <= 0 for size in input_sizes)
                or input_sizes != sorted(set(input_sizes))
                or type(multiple) is not int or multiple <= 0
                or type(minimum) is not int or type(maximum) is not int
                or minimum <= 0 or maximum < minimum
                or input_sizes[0] != minimum or input_sizes[-1] != maximum
                or any(size % multiple for size in input_sizes)):
            raise ValueError(f"gpu-antagonist workload {workload_id!r} has invalid input sizes")

    wire_ids = [metric.get("wire_id") for metric in catalog["metrics"]]
    if (any(type(value) is not int or value <= 0 for value in wire_ids)
            or len(wire_ids) != len(set(wire_ids))):
        raise ValueError("metric wire_id values must be unique positive integers")

    state_fields = []
    ui_keys = []
    for metric in catalog["metrics"]:
        metric_id = metric["id"]
        kind = metric.get("kind")
        if not isinstance(kind, str) or kind not in SUPPORTED_METRIC_KINDS:
            raise ValueError(f"metric {metric_id!r} has unsupported kind {kind!r}")
        unit = metric.get("unit")
        if not isinstance(unit, str) or unit not in SUPPORTED_METRIC_UNITS:
            raise ValueError(f"metric {metric_id!r} has unsupported unit {unit!r}")
        clock_domain = metric.get("clock_domain")
        if not isinstance(clock_domain, str) or clock_domain not in SUPPORTED_CLOCK_DOMAINS:
            raise ValueError(
                f"metric {metric_id!r} has unsupported clock_domain {clock_domain!r}")
        ui_group = metric.get("ui_group")
        if not isinstance(ui_group, str) or ui_group not in SUPPORTED_UI_GROUPS:
            raise ValueError(f"metric {metric_id!r} has unsupported ui_group {ui_group!r}")
        aggregations = metric.get("aggregations")
        if (not isinstance(aggregations, list) or not aggregations
                or any(not isinstance(value, str) or value not in SUPPORTED_AGGREGATIONS
                       for value in aggregations)
                or len(aggregations) != len(set(aggregations))):
            raise ValueError(f"metric {metric_id!r} has unsupported aggregations")
        field = metric.get("state_field")
        if not isinstance(field, str) or not _ID_PATTERN.fullmatch(field):
            raise ValueError(f"span metric {metric_id!r} has no valid state_field")
        state_fields.append(field)
        ui_key = metric.get("ui_key")
        if not isinstance(ui_key, str) or not re.fullmatch(r"[A-Za-z0-9]{1,24}", ui_key):
            raise ValueError(f"span metric {metric_id!r} has invalid ui_key")
        ui_keys.append(ui_key)
        if (not isinstance(metric.get("ui_color"), str)
                or not _COLOR_PATTERN.fullmatch(metric["ui_color"])):
            raise ValueError(f"span metric {metric_id!r} has invalid ui_color")
        for field_name in ("ui_subtitle", "chart_label"):
            if not _nonempty_string(metric.get(field_name)):
                raise ValueError(f"span metric {metric_id!r} has invalid {field_name}")

        if "availability_field" in metric:
            availability = metric["availability_field"]
            if (not isinstance(availability, str) or not _ID_PATTERN.fullmatch(availability)
                    or not _nonempty_string(metric.get("unavailable_reason"))):
                raise ValueError(f"metric {metric_id!r} has invalid availability metadata")
        elif "unavailable_reason" in metric:
            raise ValueError(f"metric {metric_id!r} has unavailable_reason without a field")
        for field_name in ("empty_reason", "observation_semantics"):
            if field_name in metric and not _nonempty_string(metric[field_name]):
                raise ValueError(f"metric {metric_id!r} has invalid {field_name}")
        if "lock_scale" in metric and type(metric["lock_scale"]) is not bool:
            raise ValueError(f"metric {metric_id!r} has invalid lock_scale")
        if "deadline_role" in metric and metric["deadline_role"] != "host_path":
            raise ValueError(f"metric {metric_id!r} has unsupported deadline_role")
        if "diagnostic_only" in metric and type(metric["diagnostic_only"]) is not bool:
            raise ValueError(f"metric {metric_id!r} has invalid diagnostic_only")

        default_qualification = metric.get("default_qualification")
        if default_qualification is not None:
            _validate_policy(default_qualification,
                             f"metric {metric_id!r} default qualification")
        topology_qualification = metric.get("topology_qualification")
        if topology_qualification is not None:
            if (not isinstance(topology_qualification, dict)
                    or not topology_qualification
                    or any(topology not in SUPPORTED_TOPOLOGIES
                           for topology in topology_qualification)):
                raise ValueError(
                    f"metric {metric_id!r} has invalid topology_qualification keys")
            for topology, policy in topology_qualification.items():
                _validate_policy(policy, f"metric {metric_id!r} topology {topology!r}")
        derived_from = metric.get("derived_from")
        if derived_from is not None and (not _string_list(
                derived_from, allowed=ids["metrics"])
                or metric_id in derived_from):
            raise ValueError(f"metric {metric_id!r} has invalid derived_from references")

        source_qualification = metric.get("source_qualification")
        source_validity = metric.get("source_validity")
        transport_qualification = metric.get("transport_qualification")
        if source_qualification is not None or source_validity is not None:
            if (not isinstance(source_qualification, dict)
                    or set(source_qualification) != ids["sources"]):
                raise ValueError(f"metric {metric_id!r} source_qualification must cover sources")
            if not isinstance(source_validity, dict) or set(source_validity) != ids["sources"]:
                raise ValueError(f"metric {metric_id!r} source_validity must cover sources")
            for source_id, policy in source_qualification.items():
                _validate_policy(policy, f"metric {metric_id!r} source {source_id!r}")
            for source_id, validity in source_validity.items():
                required = (validity.get("required_timestamps")
                            if isinstance(validity, dict) else None)
                diagnostics = (validity.get("invalid_diagnostics")
                               if isinstance(validity, dict) else None)
                informational = (validity.get("informational_diagnostics", [])
                                 if isinstance(validity, dict) else None)
                if (not isinstance(validity, dict)
                        or not {"required_timestamps", "coherence_rule", "invalid_diagnostics"}
                        <= set(validity)
                        or set(validity) - {
                            "required_timestamps", "coherence_rule", "invalid_diagnostics",
                            "informational_diagnostics",
                        }
                        or not _nonempty_string(validity.get("coherence_rule"))
                        or not isinstance(required, list)
                        or any(not isinstance(value, str) or value not in _TIMESTAMP_FIELDS
                               for value in required)
                        or len(required) != len(set(required))
                        or not isinstance(diagnostics, list)
                        or any(not isinstance(value, str)
                               or value not in _TIMESTAMP_DIAGNOSTICS for value in diagnostics)
                        or len(diagnostics) != len(set(diagnostics))
                        or not isinstance(informational, list)
                        or any(not isinstance(value, str)
                               or value not in _TIMESTAMP_DIAGNOSTICS for value in informational)
                        or len(informational) != len(set(informational))
                        or set(diagnostics) & set(informational)):
                    raise ValueError(
                        f"metric {metric_id!r} has invalid validity for source {source_id!r}")
        elif clock_domain in {"source", "source-to-host"}:
            raise ValueError(f"metric {metric_id!r} has no source qualification/validity contract")
        if transport_qualification is not None:
            if (not isinstance(transport_qualification, dict)
                    or not transport_qualification
                    or any(transport not in known_transports
                           for transport in transport_qualification)):
                raise ValueError(
                    f"metric {metric_id!r} has invalid transport_qualification keys")
            for transport, policy in transport_qualification.items():
                _validate_policy(policy, f"metric {metric_id!r} transport {transport!r}")
    if len(state_fields) != len(set(state_fields)):
        raise ValueError("span metric state_field values must be unique")
    if len(ui_keys) != len(set(ui_keys)):
        raise ValueError("span metric ui_key values must be unique")
    metric_by_id = {metric["id"]: metric for metric in catalog["metrics"]}
    for metric in catalog["metrics"]:
        for dependency in metric.get("derived_from") or ():
            if metric_by_id[dependency].get("kind") != "span":
                raise ValueError(
                    f"metric {metric['id']!r} derives from non-span metric {dependency!r}")
    deadline_metrics = [metric["id"] for metric in catalog["metrics"]
                        if metric.get("deadline_role") == "host_path"]
    if len(deadline_metrics) != 1:
        raise ValueError("catalog must declare exactly one host-path deadline metric")

    references = (("source_ids", "sources"), ("workload_ids", "workloads"),
                  ("metric_ids", "metrics"))
    gpu_workload_ids = {
        workload["id"] for workload in catalog["workloads"]
        if workload["kind"] == "gpu-antagonist"
    }
    for app in catalog["applications"]:
        app_id = app["id"]
        topology = app.get("topology")
        if not isinstance(topology, str) or topology not in SUPPORTED_TOPOLOGIES:
            raise ValueError(f"application {app['id']!r} has unsupported topology")
        runner_adapter = app.get("runner_adapter")
        contract = (RUNNER_CONTRACTS.get(runner_adapter)
                    if isinstance(runner_adapter, str) else None)
        if contract is None:
            raise ValueError(f"application {app_id!r} has unsupported runner_adapter")
        if topology != contract["topology"]:
            raise ValueError(f"application {app_id!r} topology conflicts with runner_adapter")
        runtime_kind = app.get("runtime_kind")
        if runner_adapter == "host-span-artifact":
            if runtime_kind not in {"native", "managed-hololink-container"}:
                raise ValueError(
                    f"application {app_id!r} has invalid custom runtime_kind")
        elif runtime_kind is not None:
            raise ValueError(
                f"application {app_id!r} cannot declare custom runtime_kind")
        binary = app.get("binary")
        if not isinstance(binary, str) or not _BINARY_PATTERN.fullmatch(binary):
            raise ValueError(f"application {app_id!r} has invalid binary")
        if not _string_list(app.get("roles"), exact=contract["roles"]):
            raise ValueError(f"application {app_id!r} has invalid roles")
        scheduling_roles = app.get("scheduling_roles")
        if (not isinstance(scheduling_roles, list)
                or any(not isinstance(role, str) or role not in app["roles"]
                       for role in scheduling_roles)
                or len(scheduling_roles) != len(set(scheduling_roles))):
            raise ValueError(f"application {app_id!r} has invalid scheduling_roles")
        if runner_adapter != "host-span-artifact" and not scheduling_roles:
            raise ValueError(f"application {app_id!r} has no scheduling roles")
        if runner_adapter == "host-span-artifact" and scheduling_roles:
            raise ValueError(
                f"observe-only application {app_id!r} cannot declare scheduling roles")
        capabilities = app.get("required_capabilities")
        required_capabilities = {"nvidia-gpu", "holoscan-sdk"}
        if topology == "distributed":
            required_capabilities.add("ucxx")
        if (not _string_list(capabilities, allowed=SUPPORTED_CAPABILITIES)
                or not required_capabilities <= set(capabilities)):
            raise ValueError(f"application {app_id!r} has invalid required_capabilities")
        smoke_scenarios = app.get("smoke_scenarios")
        required_smoke = ("finite-host-span" if runner_adapter == "host-span-artifact"
                          else "synthetic-baseline")
        if (not _string_list(smoke_scenarios, allowed=SUPPORTED_SMOKE_SCENARIOS)
                or required_smoke not in smoke_scenarios):
            raise ValueError(f"application {app_id!r} has invalid smoke_scenarios")
        for field, section in references:
            values = app.get(field)
            if (not isinstance(values, list) or not values
                    or any(not isinstance(value, str) or value not in ids[section]
                           for value in values)
                    or len(values) != len(set(values))):
                raise ValueError(f"application {app_id!r} has unresolved/invalid {field}")
        if (runner_adapter != "host-span-artifact"
                and gpu_workload_ids & set(app["workload_ids"])
                and "synthetic-ai-load" not in smoke_scenarios):
            raise ValueError(
                f"application {app_id!r} must smoke-test its GPU antagonist workload")
    default_app = catalog.get("default_application_id")
    if not isinstance(default_app, str) or default_app not in ids["applications"]:
        raise ValueError("default_application_id does not resolve to an application")
    if application := next((row for row in catalog["applications"] if row["id"] == default_app), None):
        if application.get("topology") != "single-process":
            raise ValueError("default_application_id must select a single-process application")
    for platform in catalog["platforms"]:
        qualification = platform.get("qualification")
        if (not isinstance(qualification, str)
                or qualification not in {"qualified", "experimental"}):
            raise ValueError(f"platform {platform['id']!r} has invalid qualification")
        profile = platform.get("build_profile")
        if qualification == "qualified":
            if (not isinstance(profile, dict)
                    or set(profile) != {"gpu_mode", "engine_target", "hololink", "cuda_arch"}
                    or not isinstance(profile.get("gpu_mode"), str)
                    or profile["gpu_mode"] not in {"igpu", "dgpu"}
                    or not isinstance(profile.get("engine_target"), str)
                    or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}",
                                        profile["engine_target"])
                    or type(profile.get("hololink")) is not bool
                    or not isinstance(profile.get("cuda_arch"), str)
                    or not re.fullmatch(r"[0-9]{2,3}", profile["cuda_arch"])):
                raise ValueError(f"qualified platform {platform['id']!r} has invalid build_profile")
            clock = platform.get("clock_profile")
            if (not isinstance(clock, dict)
                    or set(clock) != {"backend", "profile", "nvsmi_index",
                                      "target_sm_mhz", "target_mem_mhz"}
                    or clock.get("backend") not in {"nvidia-smi", "devfreq"}
                    or not isinstance(clock.get("profile"), str)
                    or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}", clock["profile"])
                    or type(clock.get("nvsmi_index")) is not int
                    or clock["nvsmi_index"] < 0
                    or type(clock.get("target_sm_mhz")) is not int
                    or clock["target_sm_mhz"] <= 0
                    or (clock.get("target_mem_mhz") is not None
                        and (type(clock["target_mem_mhz"]) is not int
                             or clock["target_mem_mhz"] <= 0))):
                raise ValueError(
                    f"qualified platform {platform['id']!r} has invalid clock_profile"
                )
        elif profile is not None:
            raise ValueError(
                f"experimental platform {platform['id']!r} must not imply a build_profile"
            )
    return catalog


def validate_dependency_lock(lock):
    if not isinstance(lock, dict) or lock.get("schema_version") != 1:
        raise ValueError("dependency-lock.json with schema_version 1 is required")
    return lock


@lru_cache(maxsize=1)
def canonical_catalog():
    return validate_catalog(_read_object(CATALOG_PATH))


@lru_cache(maxsize=1)
def _dependency_lock_artifact():
    """Return one validated parsed/raw snapshot of the immutable dependency lock.

    Engine build metadata hashes the repository file's exact bytes.  Consumers that need a
    shareable provenance artifact must therefore use the bytes from the same read that was
    validated, rather than serializing the parsed object into a different byte representation.
    """
    raw = DEPENDENCY_LOCK_PATH.read_bytes()
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"dependency-lock.json is not valid UTF-8 JSON: {exc}") from exc
    return validate_dependency_lock(value), raw


def dependency_lock():
    return _dependency_lock_artifact()[0]


def dependency_lock_bytes():
    """Return the validated dependency lock without changing its byte identity."""
    return _dependency_lock_artifact()[1]


def load_artifacts():
    """Return the public API payload below ``ok`` using the canonical file shapes."""
    return {
        "catalog": canonical_catalog(),
        "artifacts": {"dependency_lock": dependency_lock()},
    }


def application_descriptor(application_id):
    for descriptor in canonical_catalog()["applications"]:
        if descriptor["id"] == application_id:
            return descriptor
    raise ValueError(f"unknown application_id {application_id!r}")


def default_application_id():
    return canonical_catalog()["default_application_id"]


def application_id_for_topology(distributed):
    if not distributed:
        return default_application_id()
    candidates = [row["id"] for row in canonical_catalog()["applications"]
                  if row["topology"] == "distributed"]
    if len(candidates) != 1:
        raise ValueError("legacy distributed flag is ambiguous; send application_id explicitly")
    return candidates[0]


def sidecar_topology(application_id):
    topology = application_descriptor(application_id)["topology"]
    return "distributed" if topology == "distributed" else "single"


def application_is_distributed(application_id):
    return sidecar_topology(application_id) == "distributed"


def span_metrics():
    return tuple(metric for metric in canonical_catalog()["metrics"]
                 if metric.get("kind") == "span" and metric.get("state_field"))


def metric_descriptor(metric_id):
    for descriptor in canonical_catalog()["metrics"]:
        if descriptor["id"] == metric_id:
            return descriptor
    raise ValueError(f"unknown metric id {metric_id!r}")


def metric_source_policy(metric_id, effective_source):
    source_id = EFFECTIVE_SOURCE_IDS.get(effective_source)
    if source_id is None:
        raise ValueError(f"unknown effective source {effective_source!r}")
    metric = metric_descriptor(metric_id)
    policy = (metric.get("source_qualification") or {}).get(source_id)
    validity = (metric.get("source_validity") or {}).get(source_id)
    return source_id, policy, validity


def workload_descriptor(workload_id):
    for descriptor in canonical_catalog()["workloads"]:
        if descriptor["id"] == workload_id:
            return descriptor
    raise ValueError(f"unknown workload id {workload_id!r}")


def ai_model_ids():
    return tuple(model["id"] for model in
                 (workload_descriptor("depth-anything-v3").get("models") or ()))


def default_ai_model_id():
    return workload_descriptor("depth-anything-v3")["default_model_id"]
