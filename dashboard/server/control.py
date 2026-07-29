"""Acting ON a device: starting and stopping the measurement app, and asking a box what it is.

The other half of talking to a machine. `collector` READS from devices continuously; this WRITES
to them, on request, and it is worth the separation because the two have opposite risk profiles:
a collector fault loses a chart, a control fault leaves a camera held open or an app running that
nobody meant to start.

Everything here interpolates into an ssh command line, so every value taken from a client is
coerced to a known-good literal rather than forwarded. That is not a general precaution -- the
dashboard's POST body is attacker-shaped by construction (it is JSON from a browser), and one
un-coerced field is a shell injection.
"""

import subprocess
import time

import platform_profile
from platform_profile import AI_MODELS, PROFILES, greenctx_split

DEFAULT_AI_MODEL = "DA3-BASE"


_addr_cache = {}


def resolve_address(alias):
    """The real IP behind an ssh alias, or the alias itself if it is already an address.

    The registry stores WHAT YOU TYPED, which for the original three hosts is an ssh alias -- so
    Settings showed "IP: mini", which is not an IP and not what anyone wants to read. The address
    itself lives in ~/.ssh/config, and `ssh -G` is how you ask for it without connecting.

    Deliberately NOT written back to the registry. It is derived, it changes when the ssh config
    or DHCP changes, and one fewer place holding a management address on disk is worth having.

    Cached because it is a per-render lookup that cannot change while the process runs without
    someone editing ssh config, and shelling out per host per repaint would be silly.
    """
    if not alias:
        return ""
    if alias in _addr_cache:
        return _addr_cache[alias]
    host = alias.rsplit("@", 1)[-1]
    out = host
    try:
        p = subprocess.run(["ssh", "-G", alias], capture_output=True, text=True, timeout=6)
        for line in p.stdout.splitlines():
            if line.startswith("hostname "):
                out = line.split(None, 1)[1].strip() or host
                break
    except (subprocess.SubprocessError, OSError):
        pass  # no ssh, or a malformed config: fall back to whatever was typed
    _addr_cache[alias] = out
    return out


def ssh_probe(alias):
    """Ask a machine what GPU and board it is. Read-only, short timeout, never raises.

    Used by onboarding so an operator supplies an address and nothing else. A box that is off,
    unreachable or has no nvidia-smi returns a non-zero rc and an empty answer, which the caller
    reports as "unrecognised" rather than treating as an error -- an unknown platform is still a
    usable one, just with K3 off.

    Four facts, each on its own labelled line so a missing one is distinguishable from an empty
    one. Order matches platform_profile.recognise()'s tiers: board SKU, product name, model, GPUs.

    /proc/device-tree/* is NUL-separated and NUL-terminated, hence the tr. It does not exist at
    all on an ACPI-booted machine -- the DGX Spark has no device tree, which is exactly why DMI is
    collected too rather than relying on the Tegra path alone.
    """
    cmd = (
        "echo \"compatible=$(cat /proc/device-tree/compatible 2>/dev/null | tr '\\000' ',')\"; "
        "echo \"product=$(cat /sys/class/dmi/id/product_name 2>/dev/null)\"; "
        "echo \"model=$(cat /proc/device-tree/model 2>/dev/null | tr -d '\\000')\"; "
        "echo \"gpus=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null "
        "| paste -sd'|' -)\""
    )
    try:
        p = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", alias, cmd],
            capture_output=True, text=True, timeout=20)
    except (subprocess.SubprocessError, OSError) as e:
        return 1, {"error": f"{type(e).__name__}: {e}"}
    fields = {}
    for line in p.stdout.splitlines():
        k, _, v = line.partition("=")
        if k:
            fields[k.strip()] = v.strip()
    return p.returncode, fields


def launch(host_id, action, body, hosts, state, lock):
    """Start / restart / stop the measurement app on a host with a given configuration.

    Shared by the /control endpoint and the benchmark driver, deliberately: a benchmark point has
    to be launched by EXACTLY the same path a hand-driven run uses, or the table would be
    describing a configuration the dashboard cannot reproduce. `body` is the same dict the UI
    posts, which is also what a registered experiment stores -- so replaying an experiment is
    replaying a request.

    `hosts`, `state` and `lock` are passed in rather than imported from collector, so this module
    does not depend on the collector's module-level singletons -- which is what lets the benchmark
    driver and a test drive it without starting any ssh workers.
    """
    alias, rdir = hosts[host_id]
    load = bool(body.get("load", False))
    show_camera = bool(body.get("show_camera", False))
    show_depth = bool(body.get("show_depth", False))
    if show_depth:
        load = True  # depth map comes from the Depth Anything branch
    script = rdir.rsplit("/", 1)[0] + "/scripts/run_app.sh"  # ~/determinism-lab/scripts/...
    gpu = 1 if body.get("gpu") == "igpu" else 0
    # A "restart" means the FPGA is already up and PTP already converged, so skip the ~30-40 s
    # reset + re-convergence. A cold "start" does the full sequence.
    skip_reset = "1" if action == "restart" else ""
    # Determinism knobs -> run_app KNOBS -> --knobs. Sanitize to the known knob tokens (this
    # string is interpolated into the ssh command, so never forward raw client input).
    knobs = ",".join(k for k in str(body.get("knobs", "")).split(",")
                     if k in ("k1", "k2", "k3", "k4"))
    # Critical kernel selection + its tuning dial.
    kernel = str(body.get("kernel", "roi"))
    if kernel not in ("off", "roi", "nbody"):
        kernel = "roi"
    try:
        bodies = max(4096, min(524288, int(body.get("bodies", 65536))))
    except (TypeError, ValueError):
        bodies = 65536
    # AI input resolution: the antagonist's intensity dial (multiple of 14, one dynamic
    # DA3 engine covers the range).
    try:
        ai_size = int(body.get("ai_size", 714))
    except (TypeError, ValueError):
        ai_size = 714
    if ai_size % 14 or not (98 <= ai_size <= 1400):
        ai_size = 714
    # Topology: 1 = the critical_path_distributed two-process build (critical + ai joined by
    # UCXX), empty = the single-process critical_path build. Coerced to a literal so nothing from
    # the client reaches the ssh command line.
    distributed = "1" if body.get("distributed") else ""
    # MPS is host-level state (like gdm) but restart-gated, because clients bind to the MPS
    # server when their CUDA context is created -- the daemon must be up before the app starts.
    mps = "1" if body.get("mps") else ""
    profile = PROFILES.get(host_id)
    hsb_env = ""
    if profile and profile.hsb_ip is not None:
        hsb_env = f" HOLOLINK_IP={profile.hsb_ip} EXPANDER={profile.expander}"
    # Model choice, coerced to a known value so nothing from the client reaches the ssh
    # command line. Falls back to the default rather than erroring: an unknown model should
    # start something sensible, not refuse to run.
    ai_model = str(body.get("ai_model", "") or DEFAULT_AI_MODEL)
    if ai_model not in AI_MODELS:
        ai_model = DEFAULT_AI_MODEL
    engine_env = ""
    engines = profile.engines if profile else {}
    if engines:
        engine_env = f" ENGINE={engines.get(ai_model, engines[DEFAULT_AI_MODEL])}"
    source = profile.source if profile else "roce"
    env = (f"SOURCE={source} HOST_ID={host_id} GPU={gpu} "
           f"SKIP_RESET={skip_reset} KNOBS={knobs} KERNEL={kernel} BODIES={bodies} "
           f"AI_SIZE={ai_size} DISTRIBUTED={distributed} MPS={mps}") + hsb_env + engine_env
    # Green-context split: the UI slider wins when it sends one, otherwise fall back to the
    # per-host default. Clamped server-side too -- an unrealizable split does not fail
    # politely, it dies at graph activation.
    split = greenctx_split(host_id)
    if split:
        crit_sms, load_sms = split
        total = crit_sms + load_sms
        if kernel == "nbody" and profile.nbody_critical_sms:
            crit_sms, load_sms = greenctx_split(host_id, profile.nbody_critical_sms)
        try:
            req = int(body.get("critical_sms") or 0)
        except (TypeError, ValueError):
            req = 0
        if 0 < req < total:
            crit_sms, load_sms = req, total - req
        env += f" CRITICAL_SMS={crit_sms} LOAD_SMS={load_sms}"
    with lock:
        state[host_id]["starting_requested_at"] = 0.0 if action == "stop" else time.time()
        if action != "stop":
            state[host_id]["distributed"] = bool(distributed)
            state[host_id]["mps"] = bool(mps)
            state[host_id]["ai_model"] = ai_model
    if action == "stop":
        cmd = f"{env} bash {script} stop"
    else:
        flags = " ".join(f for f, on in [("--load", load), ("--show-camera", show_camera),
                                         ("--show-depth", show_depth)] if on)
        cmd = f"{env} bash {script} start {flags}"
    # fire-and-forget; the dashboard will pick up the new run file automatically
    subprocess.Popen(["ssh", "-o", "BatchMode=yes", alias, cmd],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
