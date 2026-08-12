"""Versioned scheduling and branch-flow contract shared by every run path.

The public request is deliberately semantic.  It describes the scheduler, Linux policies,
operator-role ownership and queue behavior without exposing GXF component names.  Launch adapters
translate this object to typed native flags and effective manifests replay the same shape.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Iterable, Mapping


SCHEDULING_SCHEMA = "determinism-lab/scheduling/v1"
ROLE_POLICIES = frozenset({"other", "fifo", "rr", "deadline"})
DISPATCHER_POLICIES = frozenset({"other", "fifo", "rr"})
FLOW_MODES = frozenset({"backpressure", "drop_new", "keep_latest"})


def _default_role() -> dict[str, Any]:
    return {"pool": "shared", "policy": "other", "cpu_set": []}


def default_scheduling(*, roles: Iterable[str] = ("critical", "ai")) -> dict[str, Any]:
    """Return the safe, comparison-compatible standard runtime request."""
    role_names = tuple(dict.fromkeys(roles))
    return {
        "schema": SCHEDULING_SCHEMA,
        "scheduler": {
            "type": "event_based",
            "event_based": {
                "worker_threads": 3,
                "queue_stealing": True,
                "worker_postcheck_fastpath": True,
                "log_perf_stats": False,
            },
        },
        "dispatcher": {"policy": "other", "cpu": None},
        "roles": {name: _default_role() for name in role_names},
        "branch_flow": {
            name: {"mode": "backpressure", "capacity": 1} for name in role_names
        },
        "pm_qos_latency_us": None,
    }


def legacy_scheduling(
    knobs: str = "", scheduler: str = "busypoll", workers: int = 3,
    *, roles: Iterable[str] = ("critical", "ai"),
) -> dict[str, Any]:
    """Translate released K1/K2 and busypoll/simple requests without changing their meaning."""
    result = default_scheduling(roles=roles)
    ebs = result["scheduler"]["event_based"]
    ebs["worker_threads"] = workers
    tuned = scheduler != "simple"
    ebs["queue_stealing"] = tuned
    ebs["worker_postcheck_fastpath"] = tuned

    tokens = {token for token in knobs.split(",") if token}
    k1, k2 = "k1" in tokens, "k2" in tokens
    if k1:
        result["dispatcher"] = {"policy": "fifo", "priority": 80, "cpu": 5}
        result["roles"]["critical"].update({"pool": "dedicated", "policy": "fifo",
                                                       "priority": 80})
        result["pm_qos_latency_us"] = 0
    if k2:
        result["roles"]["critical"].update({"pool": "dedicated", "cpu_set": [7]})
        if "ai" in result["roles"]:
            result["roles"]["ai"].update({"pool": "dedicated", "cpu_set": [9]})
    return result


def _integer(value: Any, name: str, lower: int, upper: int) -> int:
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{name} must be an integer between {lower} and {upper}")
    return value


def _keys(value: Mapping[str, Any], allowed: set[str], name: str) -> None:
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ValueError(f"unknown {name} field(s): {', '.join(unknown)}")


def _object(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be an object")
    return value


def _cpu_set(value: Any, name: str) -> list[int]:
    if not isinstance(value, list) or len(value) > 256:
        raise ValueError(f"{name} must be a list of at most 256 CPU numbers")
    cpus = [_integer(cpu, name, 0, 65535) for cpu in value]
    if len(cpus) != len(set(cpus)):
        raise ValueError(f"{name} must not contain duplicate CPUs")
    return sorted(cpus)


def normalize_scheduling(
    value: Any,
    *,
    allowed_roles: Iterable[str] = ("critical", "ai"),
    allow_legacy_equal_priority: bool = False,
) -> dict[str, Any]:
    """Validate and return one complete canonical scheduling request.

    No values are clamped or silently dropped.  Runtime feasibility (online/allowed CPUs,
    PREEMPT_RT, admission and actual thread state) is checked on the measured device.
    """
    allowed = tuple(dict.fromkeys(allowed_roles))
    if not allowed:
        raise ValueError("scheduling requires at least one declared role")
    root = _object(value, "scheduling")
    _keys(root, {"schema", "scheduler", "dispatcher", "roles", "branch_flow",
                 "pm_qos_latency_us"}, "scheduling")
    if root.get("schema", SCHEDULING_SCHEMA) != SCHEDULING_SCHEMA:
        raise ValueError(f"scheduling.schema must be {SCHEDULING_SCHEMA!r}")

    result = default_scheduling(roles=allowed)
    scheduler = _object(root.get("scheduler", result["scheduler"]), "scheduling.scheduler")
    _keys(scheduler, {"type", "greedy", "event_based"}, "scheduling.scheduler")
    scheduler_type = scheduler.get("type", "event_based")
    if scheduler_type not in ("greedy", "event_based"):
        raise ValueError("scheduling.scheduler.type must be greedy or event_based")
    if scheduler_type == "greedy":
        if "event_based" in scheduler:
            raise ValueError("event_based settings are not valid for the greedy scheduler")
        greedy = _object(scheduler.get("greedy", {}), "scheduling.scheduler.greedy")
        _keys(greedy, {"check_recession_period_ms"}, "scheduling.scheduler.greedy")
        period = greedy.get("check_recession_period_ms", 0.0)
        if (isinstance(period, bool) or not isinstance(period, (int, float))
                or not 0 <= float(period) <= 60_000):
            raise ValueError(
                "scheduling.scheduler.greedy.check_recession_period_ms must be between 0 and 60000")
        result["scheduler"] = {
            "type": "greedy", "greedy": {"check_recession_period_ms": float(period)}}
    else:
        if "greedy" in scheduler:
            raise ValueError("greedy settings are not valid for the event_based scheduler")
        ebs = _object(scheduler.get("event_based", {}), "scheduling.scheduler.event_based")
        _keys(ebs, {"worker_threads", "queue_stealing", "worker_postcheck_fastpath",
                    "log_perf_stats"}, "scheduling.scheduler.event_based")
        normalized_ebs = {
            "worker_threads": _integer(ebs.get("worker_threads", 3),
                                       "scheduling.scheduler.event_based.worker_threads", 1, 256),
        }
        for key, fallback in (("queue_stealing", True),
                              ("worker_postcheck_fastpath", True),
                              ("log_perf_stats", False)):
            setting = ebs.get(key, fallback)
            if not isinstance(setting, bool):
                raise ValueError(f"scheduling.scheduler.event_based.{key} must be a boolean")
            normalized_ebs[key] = setting
        result["scheduler"] = {"type": "event_based", "event_based": normalized_ebs}

    dispatcher = _object(root.get("dispatcher", {}), "scheduling.dispatcher")
    _keys(dispatcher, {"policy", "priority", "cpu"}, "scheduling.dispatcher")
    dispatcher_policy = dispatcher.get("policy", "other")
    if dispatcher_policy not in DISPATCHER_POLICIES:
        raise ValueError("scheduling.dispatcher.policy must be other, fifo, or rr")
    normalized_dispatcher: dict[str, Any] = {"policy": dispatcher_policy}
    cpu = dispatcher.get("cpu")
    if cpu is not None:
        normalized_dispatcher["cpu"] = _integer(cpu, "scheduling.dispatcher.cpu", 0, 65535)
    else:
        normalized_dispatcher["cpu"] = None
    if dispatcher_policy in {"fifo", "rr"}:
        normalized_dispatcher["priority"] = _integer(
            dispatcher.get("priority"), "scheduling.dispatcher.priority", 2, 99)
    elif "priority" in dispatcher:
        raise ValueError("scheduling.dispatcher.priority is valid only for fifo or rr")
    result["dispatcher"] = normalized_dispatcher

    roles = _object(root.get("roles", {}), "scheduling.roles")
    if set(roles) - set(allowed):
        raise ValueError("scheduling.roles contains an application-undeclared role")
    normalized_roles: dict[str, Any] = {}
    max_rt_priority = 0
    for name in allowed:
        role = _object(roles.get(name, {}), f"scheduling.roles.{name}")
        _keys(role, {"pool", "policy", "priority", "cpu_set", "deadline"},
              f"scheduling.roles.{name}")
        pool = role.get("pool", "shared")
        policy = role.get("policy", "other")
        if pool not in ("shared", "dedicated"):
            raise ValueError(f"scheduling.roles.{name}.pool must be shared or dedicated")
        if policy not in ROLE_POLICIES:
            raise ValueError(
                f"scheduling.roles.{name}.policy must be other, fifo, rr, or deadline")
        item: dict[str, Any] = {
            "pool": pool, "policy": policy,
            "cpu_set": _cpu_set(role.get("cpu_set", []),
                                f"scheduling.roles.{name}.cpu_set"),
        }
        if pool != "dedicated" and (policy != "other" or item["cpu_set"]):
            raise ValueError(
                f"scheduling.roles.{name} policy and CPU affinity require a dedicated pool")
        if policy in {"fifo", "rr"}:
            item["priority"] = _integer(
                role.get("priority"), f"scheduling.roles.{name}.priority", 1, 98)
            max_rt_priority = max(max_rt_priority, item["priority"])
            if "deadline" in role:
                raise ValueError(f"scheduling.roles.{name}.deadline is valid only for deadline")
        elif policy == "deadline":
            if "priority" in role:
                raise ValueError(f"scheduling.roles.{name}.priority is not valid for deadline")
            deadline = _object(role.get("deadline"), f"scheduling.roles.{name}.deadline")
            _keys(deadline, {"runtime_us", "deadline_us", "period_us"},
                  f"scheduling.roles.{name}.deadline")
            runtime = _integer(deadline.get("runtime_us"),
                               f"scheduling.roles.{name}.deadline.runtime_us", 1, 3_600_000_000)
            due = _integer(deadline.get("deadline_us"),
                           f"scheduling.roles.{name}.deadline.deadline_us", 1, 3_600_000_000)
            period = _integer(deadline.get("period_us"),
                              f"scheduling.roles.{name}.deadline.period_us", 1, 3_600_000_000)
            if not runtime <= due <= period:
                raise ValueError(
                    f"scheduling.roles.{name}.deadline must satisfy runtime <= deadline <= period")
            if pool != "dedicated" or not item["cpu_set"]:
                raise ValueError(
                    f"scheduling.roles.{name} deadline requires a dedicated pool and CPU affinity")
            item["deadline"] = {
                "runtime_us": runtime, "deadline_us": due, "period_us": period}
        else:
            if "priority" in role or "deadline" in role:
                raise ValueError(
                    f"scheduling.roles.{name} normal policy accepts neither priority nor deadline")
        normalized_roles[name] = item
    result["roles"] = normalized_roles

    branch_flow = _object(root.get("branch_flow", {}), "scheduling.branch_flow")
    if set(branch_flow) - set(allowed):
        raise ValueError("scheduling.branch_flow contains an application-undeclared role")
    normalized_flow: dict[str, Any] = {}
    for name in allowed:
        flow = _object(branch_flow.get(name, {}), f"scheduling.branch_flow.{name}")
        _keys(flow, {"mode", "capacity"}, f"scheduling.branch_flow.{name}")
        mode = flow.get("mode", "backpressure")
        if mode not in FLOW_MODES:
            raise ValueError(
                f"scheduling.branch_flow.{name}.mode must be backpressure, drop_new, or keep_latest")
        capacity = _integer(flow.get("capacity", 1),
                            f"scheduling.branch_flow.{name}.capacity", 1, 64)
        if mode == "keep_latest" and capacity != 1:
            raise ValueError(
                f"scheduling.branch_flow.{name}.capacity must be 1 for keep_latest")
        normalized_flow[name] = {"mode": mode, "capacity": capacity}
    result["branch_flow"] = normalized_flow

    pm_qos = root.get("pm_qos_latency_us")
    result["pm_qos_latency_us"] = None if pm_qos is None else _integer(
        pm_qos, "scheduling.pm_qos_latency_us", 0, 1_000_000)

    if scheduler_type == "greedy":
        if result["dispatcher"] != {"policy": "other", "cpu": None}:
            raise ValueError("dispatcher controls are unavailable with the greedy scheduler")
        if any(role != _default_role() for role in result["roles"].values()):
            raise ValueError(
                "operator pool, policy, and affinity controls are unavailable with greedy")
    elif max_rt_priority:
        if result["dispatcher"]["policy"] not in {"fifo", "rr"}:
            raise ValueError("real-time operator roles require a real-time dispatcher")
        if (result["dispatcher"]["priority"] < max_rt_priority
                or (result["dispatcher"]["priority"] == max_rt_priority
                    and not allow_legacy_equal_priority)):
            raise ValueError(
                "dispatcher priority must be greater than every fifo/rr operator-role priority")

    return result


def scheduling_from_request(
    request: Mapping[str, Any], *, allowed_roles: Iterable[str] = ("critical", "ai")
) -> dict[str, Any]:
    """Return structured scheduling, migrating a released request when necessary."""
    if "scheduling" in request:
        return normalize_scheduling(request["scheduling"], allowed_roles=allowed_roles)
    legacy = legacy_scheduling(
        str(request.get("knobs") or ""), str(request.get("scheduler") or "busypoll"),
        int(request.get("workers") or 3), roles=allowed_roles)
    return normalize_scheduling(
        deepcopy(legacy), allowed_roles=allowed_roles, allow_legacy_equal_priority=True)


def requires_preempt_rt(scheduling: Mapping[str, Any]) -> bool:
    """Return product-policy RT-kernel requirement for FIFO/RR/Deadline requests."""
    if scheduling["dispatcher"]["policy"] in {"fifo", "rr"}:
        return True
    return any(role["policy"] in {"fifo", "rr", "deadline"}
               for role in scheduling["roles"].values())


def format_cpu_set(cpus: Iterable[int]) -> str:
    """Format a canonical compact CPU-set accepted by the native launcher."""
    numbers = sorted(set(cpus))
    ranges: list[str] = []
    start = end = None
    for cpu in numbers:
        if start is None:
            start = end = cpu
        elif cpu == end + 1:
            end = cpu
        else:
            ranges.append(str(start) if start == end else f"{start}-{end}")
            start = end = cpu
    if start is not None:
        ranges.append(str(start) if start == end else f"{start}-{end}")
    return ",".join(ranges)


def scheduling_summary(value: Mapping[str, Any]) -> str:
    """Create the stable human configuration label used by UI and exports."""
    cfg = normalize_scheduling(value, allowed_roles=value.get("roles", {}).keys())
    scheduler = cfg["scheduler"]
    if scheduler["type"] == "greedy":
        bits = ["Greedy"]
    else:
        bits = [f"EBS {scheduler['event_based']['worker_threads']} workers"]
        dispatcher = cfg["dispatcher"]
        label = "normal" if dispatcher["policy"] == "other" else (
            f"{dispatcher['policy'].upper()} {dispatcher['priority']}")
        if dispatcher.get("cpu") is not None:
            label += f"@CPU{dispatcher['cpu']}"
        bits.append(f"dispatcher {label}")
    for name, role in cfg["roles"].items():
        label = "dedicated " if role["pool"] == "dedicated" else ""
        label += "normal" if role["policy"] == "other" else role["policy"].upper()
        if "priority" in role:
            label += f" {role['priority']}"
        if role["cpu_set"]:
            label += f"@CPU{format_cpu_set(role['cpu_set'])}"
        label += f"/{cfg['branch_flow'][name]['mode'].replace('_', ' ')}"
        role_label = "AI" if name == "ai" else name.title()
        bits.append(f"{role_label} {label}")
    pm_qos = cfg["pm_qos_latency_us"]
    bits.append("PM-QoS off" if pm_qos is None else f"PM-QoS {pm_qos}\N{MICRO SIGN}s")
    return " \N{MIDDLE DOT} ".join(bits)


def launcher_environment(value: Mapping[str, Any]) -> dict[str, str]:
    """Flatten a canonical request into shell-safe, typed launcher environment values."""
    cfg = normalize_scheduling(value, allowed_roles=value.get("roles", {}).keys())
    scheduler = cfg["scheduler"]
    env: dict[str, str] = {"SCHEDULER_TYPE": scheduler["type"]}
    if scheduler["type"] == "greedy":
        env["GREEDY_RECESSION_MS"] = str(
            scheduler["greedy"]["check_recession_period_ms"])
    else:
        ebs = scheduler["event_based"]
        env.update({
            "EBS_WORKERS": str(ebs["worker_threads"]),
            "EBS_QUEUE_STEALING": "1" if ebs["queue_stealing"] else "0",
            "EBS_POSTCHECK_FASTPATH": "1" if ebs["worker_postcheck_fastpath"] else "0",
            "EBS_LOG_PERF_STATS": "1" if ebs["log_perf_stats"] else "0",
        })
    dispatcher = cfg["dispatcher"]
    env["DISPATCHER_POLICY"] = dispatcher["policy"]
    env["DISPATCHER_CPU"] = "" if dispatcher["cpu"] is None else str(dispatcher["cpu"])
    env["DISPATCHER_PRIORITY"] = str(dispatcher.get("priority", 0))
    for name, role in cfg["roles"].items():
        prefix = name.upper()
        env[f"{prefix}_POOL"] = role["pool"]
        env[f"{prefix}_POLICY"] = role["policy"]
        env[f"{prefix}_PRIORITY"] = str(role.get("priority", 0))
        env[f"{prefix}_CPUS"] = format_cpu_set(role["cpu_set"])
        deadline = role.get("deadline", {})
        env[f"{prefix}_RUNTIME_US"] = str(deadline.get("runtime_us", 0))
        env[f"{prefix}_DEADLINE_US"] = str(deadline.get("deadline_us", 0))
        env[f"{prefix}_PERIOD_US"] = str(deadline.get("period_us", 0))
        flow = cfg["branch_flow"][name]
        env[f"{prefix}_FLOW"] = flow["mode"]
        env[f"{prefix}_FLOW_CAPACITY"] = str(flow["capacity"])
    env["PM_QOS_LATENCY_US"] = (
        "" if cfg["pm_qos_latency_us"] is None else str(cfg["pm_qos_latency_us"]))
    return env
