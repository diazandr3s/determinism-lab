#!/usr/bin/env python3
"""Attest live scheduler/affinity/PM-QoS state before the benchmark settle window.

This helper is target-local and read-only except for atomically enriching the current run sidecar.
It never changes scheduler policy, affinity, sysctls, governors, or boot settings.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import re
import subprocess
import tempfile
import time
from pathlib import Path


POLICY_NAMES = {
    os.SCHED_OTHER: "other",
    os.SCHED_FIFO: "fifo",
    os.SCHED_RR: "rr",
    getattr(os, "SCHED_DEADLINE", 6): "deadline",
}


class SchedAttr(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32), ("sched_policy", ctypes.c_uint32),
        ("sched_flags", ctypes.c_uint64), ("sched_nice", ctypes.c_int32),
        ("sched_priority", ctypes.c_uint32), ("sched_runtime", ctypes.c_uint64),
        ("sched_deadline", ctypes.c_uint64), ("sched_period", ctypes.c_uint64),
        ("sched_util_min", ctypes.c_uint32), ("sched_util_max", ctypes.c_uint32),
    ]


def sched_attr(tid: int) -> dict:
    attr = SchedAttr()
    attr.size = ctypes.sizeof(attr)
    machine = platform.machine().lower()
    number = 315 if machine in {"x86_64", "amd64"} else 275 if machine in {
        "aarch64", "arm64"} else None
    if number is None or ctypes.CDLL(None, use_errno=True).syscall(
            number, tid, ctypes.byref(attr), attr.size, 0) != 0:
        policy = os.sched_getscheduler(tid)
        return {"policy": POLICY_NAMES.get(policy, str(policy)),
                "priority": os.sched_getparam(tid).sched_priority}
    return {
        "policy": POLICY_NAMES.get(attr.sched_policy, str(attr.sched_policy)),
        "priority": int(attr.sched_priority),
        "runtime_us": int(attr.sched_runtime // 1000),
        "deadline_us": int(attr.sched_deadline // 1000),
        "period_us": int(attr.sched_period // 1000),
    }


def container_pid(name: str) -> int:
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Pid}}", name],
        text=True, capture_output=True, timeout=10, check=False)
    if result.returncode or not result.stdout.strip().isdigit():
        raise RuntimeError(f"cannot inspect live container {name!r}")
    pid = int(result.stdout.strip())
    if pid <= 1 or not Path(f"/proc/{pid}/task").is_dir():
        raise RuntimeError(f"container {name!r} has no live process")
    return pid


def thread_rows(container: str, pid: int) -> list[dict]:
    rows = []
    for task in sorted(Path(f"/proc/{pid}/task").iterdir(), key=lambda p: int(p.name)):
        tid = int(task.name)
        try:
            row = {"container": container, "pid": pid, "tid": tid,
                   "name": (task / "comm").read_text(encoding="utf-8").strip(),
                   "cpu_set": sorted(os.sched_getaffinity(tid)), **sched_attr(tid)}
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
            continue
        rows.append(row)
    return rows


def newest_pending(results: Path, host_id: int) -> tuple[Path, dict]:
    candidates = sorted(results.glob("run_*_host%d.json" % host_id),
                        key=lambda path: path.stat().st_mtime_ns, reverse=True)
    for path in candidates[:16]:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("runtime_attestation_status") == "pending" \
                and isinstance(data.get("scheduling_requested"), dict):
            return path, data
    raise RuntimeError("no pending structured scheduling sidecar was published")


def read_text(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def os_evidence(pids: list[int]) -> dict:
    governors = {}
    for path in sorted(Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_governor")):
        governors[path.parent.parent.name] = read_text(str(path))
    cmdline = read_text("/proc/cmdline") or ""
    return {
        "schema": "determinism-lab/os-scheduling-evidence/v1",
        "kernel_release": platform.release(),
        "kernel_version": platform.version(),
        "preempt_rt": "PREEMPT_RT" in platform.version(),
        "sched_rt_runtime_us": read_text("/proc/sys/kernel/sched_rt_runtime_us"),
        "online_cpus": read_text("/sys/devices/system/cpu/online"),
        "process_allowed_cpus": {str(pid): sorted(os.sched_getaffinity(pid)) for pid in pids},
        "isolcpus": re.search(r"(?:^|\s)isolcpus=([^\s]+)", cmdline).group(1)
            if re.search(r"(?:^|\s)isolcpus=([^\s]+)", cmdline) else None,
        "nohz_full": re.search(r"(?:^|\s)nohz_full=([^\s]+)", cmdline).group(1)
            if re.search(r"(?:^|\s)nohz_full=([^\s]+)", cmdline) else None,
        "rcu_nocbs": re.search(r"(?:^|\s)rcu_nocbs=([^\s]+)", cmdline).group(1)
            if re.search(r"(?:^|\s)rcu_nocbs=([^\s]+)", cmdline) else None,
        "governors": governors,
        "pm_qos_device": Path("/dev/cpu_dma_latency").exists(),
    }


def has_pm_qos(pids: list[int], rows: list[dict]) -> bool:
    for pid in pids:
        for fd in Path(f"/proc/{pid}/fd").glob("*"):
            try:
                if os.readlink(fd) == "/dev/cpu_dma_latency":
                    return True
            except OSError:
                continue
    # The container application runs as root. On ptrace-restricted hosts the unprivileged
    # launcher can inspect its scheduler/affinity but cannot dereference /proc/<pid>/fd, which
    # otherwise creates a false PM-QoS mismatch. Inspect the same numeric host-PID path through a
    # bounded root process inside the already-running container. This happens before settle and
    # exits immediately; no process remains during measurement.
    containers = sorted({(row["container"], row["pid"]) for row in rows})
    for container, pid in containers:
        script = (
            f'for descriptor in /proc/{int(pid)}/fd/*; do '
            '[ "$(readlink "$descriptor" 2>/dev/null)" = /dev/cpu_dma_latency ] && exit 0; '
            'done; exit 1')
        result = subprocess.run(
            ["docker", "exec", container, "sh", "-c", script],
            text=True, capture_output=True, timeout=10, check=False)
        if result.returncode == 0:
            return True
    return False


def matches_role(row: dict, role: dict) -> bool:
    if row["policy"] != role["policy"]:
        return False
    if role.get("priority") is not None and row.get("priority") != role["priority"]:
        return False
    requested_cpus = set(role.get("cpu_set") or [])
    if requested_cpus and set(row["cpu_set"]) != requested_cpus:
        return False
    if role["policy"] == "deadline":
        deadline = role["deadline"]
        return all(row.get(key) == deadline[key]
                   for key in ("runtime_us", "deadline_us", "period_us"))
    return True


def attest(requested: dict, rows: list[dict], pids: list[int]) -> tuple[list[str], dict | None]:
    differences = []
    scheduler = requested["scheduler"]
    if scheduler["type"] == "event_based":
        dispatcher = requested["dispatcher"]
        workers = scheduler["event_based"]["worker_threads"]
        # Distributed roles are separate Holoscan applications and therefore have separate EBS
        # schedulers. Prove the scheduler type even for its default policy: every process must
        # expose one dispatcher plus at least the requested number of EBS workers. Seeing one
        # matching process must never bless a missing or mismatching sibling process.
        for pid in pids:
            pid_rows = [row for row in rows if row["pid"] == pid]
            matches = [row for row in pid_rows if "dispatch" in row["name"].lower()]
            if dispatcher["policy"] != "other":
                matches = [row for row in matches
                           if row["policy"] == dispatcher["policy"]
                           and row.get("priority") == dispatcher["priority"]]
            else:
                matches = [row for row in matches if row["policy"] == "other"]
            if dispatcher.get("cpu") is not None:
                matches = [row for row in matches
                           if set(row["cpu_set"]) == {dispatcher["cpu"]}]
            if not matches:
                differences.append(
                    f"EBS dispatcher policy/priority/affinity was not observed in PID {pid}")
            observed_workers = {
                row["tid"] for row in pid_rows if "workerthread" in row["name"].lower()
            }
            if len(observed_workers) < workers:
                differences.append(
                    f"EBS requested at least {workers} workers in PID {pid}; "
                    f"observed {len(observed_workers)}")
        used = set()
        for name, role in requested["roles"].items():
            if role["pool"] == "shared" and role["policy"] == "other" and not role["cpu_set"]:
                continue
            candidates = [row for row in rows if row["tid"] not in used and matches_role(row, role)]
            named = [row for row in candidates
                     if name in row["name"].lower()
                     or (name == "ai" and "load" in row["name"].lower())]
            selected = (named or candidates)[:1]
            if not selected:
                differences.append(f"{name} role policy/priority/affinity was not observed")
            else:
                used.add(selected[0]["tid"])
    else:
        # The Greedy scheduler is single-threaded: an EBS dispatcher would directly contradict
        # the requested scheduler. Require a live main process row as positive runtime evidence.
        for pid in pids:
            pid_rows = [row for row in rows if row["pid"] == pid]
            if not pid_rows:
                differences.append(f"Greedy scheduler process PID {pid} was not observable")
            if any("dispatch" in row["name"].lower() for row in pid_rows):
                differences.append(f"unexpected EBS dispatcher was observed in Greedy PID {pid}")
    qos = requested.get("pm_qos_latency_us")
    if qos is not None:
        for pid in pids:
            if not has_pm_qos([pid], [row for row in rows if row["pid"] == pid]):
                differences.append(
                    f"requested PM-QoS file descriptor was not observed in PID {pid}")
    for name, flow in requested["branch_flow"].items():
        if flow != {"mode": "backpressure", "capacity": 1}:
            differences.append(f"{name} branch-flow runtime counters are not yet observable")
    # Never echo the requested object as though it were effective after a mismatch. The observed
    # thread rows and exact differences remain in the sidecar; null means the complete v1 object
    # could not be proven, which is more honest than a partially corrected replay object.
    effective = None if differences else json.loads(json.dumps(requested))
    return differences, effective


def atomic_json(path: Path, data: dict) -> None:
    payload = json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--container", action="append", required=True)
    parser.add_argument("--results", required=True, type=Path)
    parser.add_argument("--host-id", required=True, type=int)
    parser.add_argument("--sidecar-timeout", type=float, default=5.0)
    args = parser.parse_args()
    if not 1.0 <= args.sidecar_timeout <= 180.0:
        parser.error("--sidecar-timeout must be between 1 and 180 seconds")
    pids = [container_pid(name) for name in args.container]
    last_error = None
    deadline = time.monotonic() + args.sidecar_timeout
    while time.monotonic() < deadline:
        try:
            path, sidecar = newest_pending(args.results, args.host_id)
            break
        except RuntimeError as exc:
            last_error = exc
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
    else:
        raise last_error or RuntimeError("runtime sidecar did not appear")
    # Thread creation follows container startup by a short interval. Retry the read-only
    # observation so a slow startup cannot produce a false mismatch. Non-default branch-flow
    # modes intentionally remain diagnostic until their counters are observable, so do not wait
    # out the full retry window for that known limitation.
    for _ in range(50):
        rows = [row for name, pid in zip(args.container, pids)
                for row in thread_rows(name, pid)]
        differences, effective = attest(sidecar["scheduling_requested"], rows, pids)
        only_flow_counter_gap = differences and all(
            "branch-flow runtime counters" in item for item in differences)
        if not differences or only_flow_counter_gap:
            break
        time.sleep(0.1)
    only_flow_counter_gap = differences and all(
        "branch-flow runtime counters" in item for item in differences)
    sidecar["scheduling_effective"] = effective
    sidecar["runtime_attestation_status"] = (
        "diagnostic" if only_flow_counter_gap else "mismatch" if differences else "verified")
    sidecar["runtime_attestation_differences"] = differences
    sidecar["runtime_threads"] = rows
    sidecar["os_scheduling_evidence"] = os_evidence(pids)
    atomic_json(path, sidecar)
    print(sidecar["runtime_attestation_status"])
    # A requested runtime policy that was not observed is a launch failure, not a degraded
    # success. The complete mismatch evidence is already durable in the sidecar and application
    # log; a nonzero exit lets live runs surface the error immediately and lets registered runs
    # become Failed instead of measuring a silently different policy.
    return 1 if differences and not only_flow_counter_gap else 0


if __name__ == "__main__":
    raise SystemExit(main())
