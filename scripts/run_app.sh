#!/usr/bin/env bash
# Launch/stop the critical_path app on THIS devkit as a systemd unit, so it
# survives the controlling SSH session. Driven by the Mac dashboard's /control API
# (dashboard/server/) for the fast-restart choreography: toggling Depth Anything load or
# a knob is a clean stop + relaunch with new flags, with the dashboard trace persisting.
#
# Usage:
#   run_app.sh stop
#   run_app.sh start [--load] [extra app flags...]
# Env: HOST_ID (default 1), GPU (default 0 = dGPU), FRAMES (default 0 = unlimited)
set -u

ACTION="${1:-start}"; shift || true
UNIT=critical-path
# Topology: DISTRIBUTED=1 runs the critical_path_distributed TWO-PROCESS build (role critical + role ai,
# joined by the holohub UCXX operators over CUDA IPC) instead of the single-process
# critical_path. Two extra units, so stop_app has to clean up all three.
DISTRIBUTED="${DISTRIBUTED:-}"
# CUDA MPS. Host-level state like gdm, not an app flag: clients bind to MPS when their CUDA
# context is created, so the daemon must already be up before the apps start. Verified on this
# box that two CONTAINERISED clients attach to one MPS server given --ipc=host, --pid=host and
# the pipe directory mounted in.
MPS="${MPS:-}"
MPS_PIPE_DIR=/tmp/nvidia-mps
MPS_LOG_DIR=/var/log/nvidia-mps
UNIT_CRIT=dist-critical
UNIT_AI=dist-ai
UNIT_CAM=dist-cam
UNIT_DEPTH=dist-depth
# Unit names before 2026-07-29, torn down by stop_app so a host that ran the old launcher does
# not keep a container holding the camera or the RoCE queue pair. Safe to delete once every
# device has been through one stop with this version.
LEGACY_UNITS="cul-app ucxx-critical ucxx-ai ucxx-cam ucxx-depth"
UCXX_PORT="${UCXX_PORT:-13337}"
HOST_ID="${HOST_ID:-1}"
GPU="${GPU:-0}"
FRAMES="${FRAMES:-0}"
# Camera source: "off" = real IMX274 sensor pixels (default); a number N = built-in test
# pattern N (11 = color bars) for lighting-independent bring-up. Latency is identical either way.
PATTERN="${PATTERN:-off}"
# Per-host HSB facts. The two cameras are NOT interchangeable: the T7000's needs
# expander_configuration=1 and the Mini's needs 0 -- with the wrong value the link comes up, PTP
# converges, the receiver starts, and then ZERO frames arrive with no error at all.
# Front-end: "roce" = HSB/IMX274 (default); "v4l2" = USB webcam (DGX Spark baseline);
# "sim" = synthetic frames, for a machine with neither attached.
SOURCE="${SOURCE:-roce}"
# REFUSE A SOURCE THIS SCRIPT DOES NOT KNOW, rather than falling through to the bridge branch.
#
# The dispatch below is `if v4l2 / elif sim / else roce`, so ANY unrecognised value lands on the
# sensor bridge. That is not hypothetical: a DGX Spark running a stale copy of this file -- one
# predating the synthetic front-end -- was sent SOURCE=sim by the dashboard, fell through to the
# bridge branch, and died with "Device with 192.168.0.3 not found." on a machine that has no
# bridge and never had one. The registry said sim, the experiment had captured sim, and the only
# thing that disagreed was a script nobody had redeployed.
#
# Failing here names the actual problem in one line. Falling through produces a confusing error
# about hardware that was never involved, and on a machine that DOES have a bridge it would be
# worse: a silent measurement of the wrong front-end.
case "$SOURCE" in
  roce|v4l2|sim) ;;
  *)
    echo "run_app.sh: unknown SOURCE='$SOURCE' (expected roce | v4l2 | sim)." >&2
    echo "If the dashboard sent a source this script does not list, this copy is out of date --" >&2
    echo "re-run determinism-lab-setup to sync scripts/ to this device." >&2
    exit 2
    ;;
esac

# THE BRIDGE ANNOUNCES ITSELF; ASK IT RATHER THAN DEFAULTING.
#
# These used to default to 192.168.0.3 / expander 1, which is one bench's cabling written into a
# script every bench runs. On a bridge that answers at .2 with camera 0 -- ours -- a hand-run of
# this script died with "Device with 192.168.0.3 not found" on a machine that plainly has a
# bridge, and a wrong expander is WORSE because it fails silently: link up, PTP converged,
# receiver started, zero frames, no error anywhere.
#
# Enumeration is hololink's own broadcast protocol, so it needs the container and costs ~8 s. It
# therefore runs ONLY when the value was not supplied. The dashboard always supplies both from the
# registry, so its restart choreography is untouched; a hand-run gets the right answer instead of
# a stale constant. Explicit env still wins over both.
hsb_enumerate() {
  timeout 30 docker run --rm --net host "${IMAGE:-hololink-demo:2.7.0}" python3 -c "
import hololink as hl, json
seen = []
def cb(md):
    d = dict(md); seen.append((d.get('peer_ip'), d.get('sensor_number'))); return False
try:
    hl.Enumerator('').enumerated(cb, hl.Timeout(8))
except Exception:
    pass
print(json.dumps(seen[0] if seen else [None, None]))
" 2>/dev/null | tail -1
}

# Not on the stop path: tearing units down needs neither the address nor the camera, and an
# 8 s enumeration in front of every stop would be pure latency.
if [ "$ACTION" != "stop" ] && [ "$SOURCE" = "roce" ] \
   && { [ -z "${HOLOLINK_IP:-}" ] || [ -z "${EXPANDER:-}" ]; }; then
  _enum=$(hsb_enumerate)
  _ip=$(printf '%s' "$_enum" | sed -n 's/.*\["\([0-9.]*\)".*/\1/p')
  _sn=$(printf '%s' "$_enum" | sed -n 's/.*, *\([0-9]*\)\].*/\1/p')
  if [ -n "$_ip" ]; then
    echo "sensor bridge announced: $_ip camera $_sn" >&2
    HOLOLINK_IP="${HOLOLINK_IP:-$_ip}"
    EXPANDER="${EXPANDER:-$_sn}"
  else
    echo "no sensor bridge announced itself; falling back to the documented defaults." >&2
    echo "If this host has a bridge, check the cable and the link before reading the error below." >&2
  fi
fi
# Fallbacks, used only when nothing was supplied AND nothing answered.
HOLOLINK_IP="${HOLOLINK_IP:-192.168.0.3}"
EXPANDER="${EXPANDER:-1}"
# Synthetic front-end dials. Two axes, because they are the two things that decide what ingest
# costs: how much data, and what carries it.
#   SIM_TRANSPORT  memory (floor) | pcie (H2D staging) | udp | tcp (kernel network stack)
#   SIM_BYTES      payload size; overrides SIM_HEIGHT when set, so you can dial "8 MB" without
#                  working out that 8 MB of RGBA at 1920 wide is 1092 rows
# 1920x1080 RGBA @60 is ~8.3 MB/frame, close to the HSB's 4K 16-bit Bayer (16.6 MB) in order of
# magnitude, so the default is a plausible stand-in rather than a toy.
SIM_TRANSPORT="${SIM_TRANSPORT:-memory}"
SIM_WIDTH="${SIM_WIDTH:-1920}"
SIM_HEIGHT="${SIM_HEIGHT:-1080}"
SIM_BYTES="${SIM_BYTES:-}"
SIM_FPS="${SIM_FPS:-60}"
SIM_PORT="${SIM_PORT:-55200}"
# Bytes per datagram/write on udp|tcp. 0 sends the whole frame in ONE piece -- the floor for a
# socket path, and the cleanest way to separate per-CALL overhead from per-BYTE cost. 1472 is the
# largest that fits a 1500-byte Ethernet MTU without IP fragmentation. The 8192 default is neither
# of those: on loopback (MTU 65536) it is still one datagram, so it reproduces a similar NUMBER of
# send() calls per frame and nothing about fragmentation. A middle point, not a realistic one.
SIM_CHUNK="${SIM_CHUNK:-8192}"

# IMX274 image controls, HSB path only. Empty = leave the sensor mode's default, which is what the
# vendor's tables chose and what this lab has always used.
#
# DIGITAL_GAIN is the exception and defaults to 4, because that is what bring-up has always applied
# -- it is a whole-frame multiply, so it is the first thing to turn DOWN when a lit scene is blown
# out. `DIGITAL_GAIN=1 ./run_app.sh start` is the one-line experiment.
EXPOSURE="${EXPOSURE:-}"
ANALOG_GAIN="${ANALOG_GAIN:-}"
DIGITAL_GAIN="${DIGITAL_GAIN:-}"

VIDEO_DEVICE="${VIDEO_DEVICE:-/dev/video0}"
# 1080p@30 needs MJPG (uncompressed YUYV caps ~5fps at 1080p over USB). The Holoscan
# V4L2 op decodes MJPG->RGBA internally. Closest the C615 gets to the HSB 4K@60 path.
VIDEO_WIDTH="${VIDEO_WIDTH:-1920}"
VIDEO_HEIGHT="${VIDEO_HEIGHT:-1080}"
VIDEO_FORMAT="${VIDEO_FORMAT:-MJPG}"
VIDEO_FPS="${VIDEO_FPS:-30}"
HOME_DIR="$HOME/determinism-lab"
mkdir -p "$HOME_DIR/results"   # InstrumentationOp writes per-run metrics here; must exist

# WHERE THE APP'S OUTPUT GOES, as a plain file.
#
# StandardOutput=append REPLACES journal capture, it does not duplicate it: from here on the app's
# own output is in THIS FILE and `journalctl -u critical-path` shows only systemd's lines about
# starting and stopping the unit. (An earlier version of this comment claimed both; it was wrong,
# and it was wrong in the direction that sends someone to an empty journal while debugging.)
#
# That trade is deliberate. Reading the journal is what costs the measured host: `journalctl -n
# 200` is 0.18 s wall and 0.06 s of CPU on an IGX Thor, because journald decodes a binary journal
# and a sudo is forked to do it. `tail -n 200` on this file is below the resolution of
# /usr/bin/time -- same text, ~60x less disturbance to the machine whose latency tail is the thing
# being measured.
#
# Defined here, AFTER HOME_DIR: under `set -u` a forward reference is not a wrong path, it is an
# immediate abort.
APP_LOG="${APP_LOG:-$HOME_DIR/results/app_host${HOST_ID}.log}"
# append:, not truncate:. The distributed topology starts four units against this one file and the
# second to start must not wipe the first; rotation on start is what bounds it instead.
LOG_PROPS=(-p "StandardOutput=append:$APP_LOG" -p "StandardError=append:$APP_LOG")

# Rotate ONE generation, and only when starting. Rotating on `stop` would throw away the log you
# stopped the app in order to read, which is the moment it is most wanted.
rotate_log() {
  [ -f "$APP_LOG" ] && mv -f "$APP_LOG" "$APP_LOG.prev"
  : > "$APP_LOG"
}

start_mps() {
  sudo mkdir -p "$MPS_PIPE_DIR" "$MPS_LOG_DIR"
  if pidof nvidia-cuda-mps-control >/dev/null 2>&1; then
    return 0   # already up; leave it alone
  fi
  # Pin the daemon to the GPU BY UUID. Clients inherit the server's device, so getting this
  # wrong is silent and total: a daemon on the Thor iGPU makes every client sm_110, and the
  # sm_120 TRT engine then fails to deserialize with "expecting compute 11.0 got compute 12.0".
  # Do NOT use a bare index here -- nvidia-smi and CUDA number these GPUs differently (the dGPU
  # is nvidia-smi 1 but CUDA 0), which is exactly how this went wrong the first time.
  local uuid="${MPS_GPU_UUID:-$(nvidia-smi --query-gpu=uuid,name --format=csv,noheader \
      | awk -F', ' '$2 !~ /Thor/ {print $1; exit}')}"
  CUDA_VISIBLE_DEVICES="$uuid" \
  CUDA_MPS_PIPE_DIRECTORY="$MPS_PIPE_DIR" CUDA_MPS_LOG_DIRECTORY="$MPS_LOG_DIR" \
    sudo -E nvidia-cuda-mps-control -d >/dev/null 2>&1
  echo "MPS daemon pinned to $uuid" >&2
  sleep 1
}

stop_mps() {
  # Be forceful. A wedged MPS daemon takes DOCKER DOWN WITH IT on this box: containers stick in
  # Created forever and even `docker rm -f` hangs, while dockerd looks active and nvidia-smi
  # answers fine. `echo quit` did NOT clear it; SIGKILL did, immediately.
  #
  # Note pidof, not pgrep: `pgrep -f nvidia-cuda-mps` matches the ssh command line running the
  # check itself, so it always reports a false positive.
  pidof nvidia-cuda-mps-control >/dev/null 2>&1 || pidof nvidia-cuda-mps-server >/dev/null 2>&1 \
    || return 0
  echo quit | sudo CUDA_MPS_PIPE_DIRECTORY="$MPS_PIPE_DIR" \
    timeout 10 nvidia-cuda-mps-control >/dev/null 2>&1 || true
  sleep 1
  for p in $(pidof nvidia-cuda-mps-server nvidia-cuda-mps-control 2>/dev/null); do
    sudo kill -9 "$p" 2>/dev/null || true
  done
  sleep 1
}

stop_app() {
  # Always tear down BOTH topologies: the user can switch between them, and a leftover
  # container from the other one would hold the camera / the RoCE queue pair.
  for u in "$UNIT" "$UNIT_CRIT" "$UNIT_AI" "$UNIT_CAM" "$UNIT_DEPTH" $LEGACY_UNITS; do
    sudo systemctl stop "$u" 2>/dev/null || true
    sudo systemctl reset-failed "$u" 2>/dev/null || true
    docker rm -f "$u" 2>/dev/null || true
  done
}

case "$ACTION" in
  stop)
    stop_app
    stop_mps
    echo "stopped"
    ;;
  start|restart)
    stop_app
    rotate_log
    # The AI stream has a fixed name and would otherwise survive into the next run, where the
    # dashboard would replay it as if it were live. Clear it on every launch.
    rm -f "$HOME_DIR/results/ai_host${HOST_ID}.bin" 2>/dev/null || true
    sleep 2   # let the RoCE receiver / camera release before relaunch

    # When either Holoviz viz flag is passed (--show-camera / --show-depth), the container
    # must present Vulkan on the host's X server, so add the X11 display mounts/env and let
    # the container's root user connect. Otherwise run headless as before.
    # Per-source app flags: HSB uses the IMX274 test-pattern flag; V4L2 uses the webcam knobs;
    # sim uses neither and takes its own two dials.
    if [ "$SOURCE" = "sim" ]; then
      # No --pattern, no --hololink, no --video-*: there is no sensor, no bridge and no camera.
      # An engine is still worth passing -- the AI antagonist is what the machine is being measured
      # UNDER, and it has nothing to do with where the frames came from.
      APP_FLAGS=(--source sim --sim-transport "$SIM_TRANSPORT" --sim-width "$SIM_WIDTH" \
                 --sim-height "$SIM_HEIGHT" --sim-fps "$SIM_FPS" --sim-port "$SIM_PORT" \
                 --engine "${ENGINE:-/work/models/da3_DA3-BASE_dgpu.engine}")
      # Only when set: it OVERRIDES --sim-height, so passing it unconditionally would make the
      # height flag above a lie for anyone reading the command line in the logs.
      [ -n "$SIM_BYTES" ] && APP_FLAGS+=(--sim-bytes "$SIM_BYTES")
      # Only when it differs from the built-in default, for the same reason as SIM_BYTES above and
      # one more: this script is deployed by rsync while the BINARY is rebuilt separately, so for a
      # window after a sync the app on the device does not know a newly added flag. Passing it
      # unconditionally would turn "I have not rebuilt yet" into a launch that fails to parse its
      # own command line. Sending it only when someone deliberately changed it means the default
      # path keeps working against an older binary, and the one case that needs a rebuild is the
      # one where you were already changing something.
      [ "$SIM_CHUNK" != "8192" ] && APP_FLAGS+=(--sim-chunk "$SIM_CHUNK")
    elif [ "$SOURCE" = "v4l2" ]; then
      # Depth Anything engine is GPU-arch-specific; this host needs its own, not the T7000 dGPU
      # default baked into the app. DA3 now, same model family as every other platform -- the
      # benchmark is only meaningful if all three machines run the SAME network. This host used
      # to run a fixed-shape DAv2 ViT-S, which made its AI numbers incomparable with the others
      # and forced the --static-engine special case below.
      #
      # STATIC_ENGINE is opt-in now (STATIC_ENGINE=1), not the default: DA3 exports a dynamic
      # graph, so one engine serves every resolution and the dashboard's AI-resolution dial works
      # here like everywhere else. Getting this backwards fails at the FIRST INFERENCE rather than
      # at load -- a static engine treated as dynamic dies in setInputShape with
      # "engineDims.nbDims == dims.nbDims" -- so it must match the engine actually installed.
      APP_FLAGS=(--source v4l2 --video-device "$VIDEO_DEVICE" --video-width "$VIDEO_WIDTH" \
                 --video-height "$VIDEO_HEIGHT" --video-format "$VIDEO_FORMAT" --video-fps "$VIDEO_FPS" \
                 --engine "${ENGINE:-/work/models/da3_DA3-BASE_gb10.engine}")
      if [ -n "${STATIC_ENGINE:-}" ]; then
        APP_FLAGS+=(--static-engine)
        # A fixed-shape engine accepts exactly the resolution it was built at, so the intensity
        # dial cannot apply. Pin it rather than forward a value TensorRT will reject per frame.
        [ "${AI_SIZE:-518}" != "518" ] && \
          echo "note: STATIC_ENGINE set; ignoring AI_SIZE=$AI_SIZE (fixed-shape engine is 518)." >&2
        AI_SIZE=518
      fi
    else
      # --engine explicitly, per host: engines are GPU-architecture specific and the app's
      # built-in default targets the T7000's dGPU (sm_120). The Mini is a Thor iGPU (sm_110) and
      # needs its own, so leaving this to the default is what made the AI workload unstartable
      # there. The distributed path already passed --engine; this one did not, so the ENGINE env
      # var was silently ignored for single-process HSB runs.
      APP_FLAGS=(--pattern "$PATTERN" --hololink "$HOLOLINK_IP"
                 --expander-configuration "$EXPANDER"
                 --engine "${ENGINE:-/work/models/da3_DA3-BASE_dgpu.engine}")
      # IMX274 image controls. HSB branch only -- there is no sensor to configure on the webcam or
      # synthetic paths. Passed ONLY when set, so a device that has not been rebuilt is never
      # handed a flag its binary does not know (that failure mode cost a run: the app prints its
      # usage and exits 1, which looks nothing like "your launcher is newer than your build").
      [ -n "$EXPOSURE" ]     && APP_FLAGS+=(--exposure "$EXPOSURE")
      [ -n "$ANALOG_GAIN" ]  && APP_FLAGS+=(--analog-gain "$ANALOG_GAIN")
      [ -n "$DIGITAL_GAIN" ] && APP_FLAGS+=(--digital-gain "$DIGITAL_GAIN")
    fi

    # Fast restart: skip the FPGA reset + PTP re-convergence (~30-40s) on a WARM restart, where
    # the FPGA is still powered and PTP is still locked. Set by the dashboard only for "restart"
    # (not a cold "start"). Harmless no-op on the V4L2/USB path (no reset there).
    [ -n "${SKIP_RESET:-}" ]      && APP_FLAGS+=(--skip-reset)

    # Determinism knobs (Stage E): KNOBS is a comma list (k1,k2,k3,k4; empty = all off).
    # Optional per-host tuning of cores / green-context SM split via env (defaults in the app
    # target the T7000 dGPU). The container already runs --privileged (needed for SCHED_FIFO).
    # Critical kernel: off | roi (128^2 mean) | nbody (N^2, BODIES is the dial).
    [ -n "${KERNEL:-}" ]          && APP_FLAGS+=(--critical-kernel "$KERNEL")
    [ -n "${BODIES:-}" ]          && APP_FLAGS+=(--bodies "$BODIES")
    # AI-branch input resolution: the antagonist's intensity dial (multiple of 14).
    [ -n "${AI_SIZE:-}" ]         && APP_FLAGS+=(--ai-input-size "$AI_SIZE")

    [ -n "${KNOBS:-}" ]           && APP_FLAGS+=(--knobs "$KNOBS")
    [ -n "${CRITICAL_CORE:-}" ]   && APP_FLAGS+=(--critical-core "$CRITICAL_CORE")
    [ -n "${LOAD_CORE:-}" ]       && APP_FLAGS+=(--load-core "$LOAD_CORE")
    [ -n "${DISPATCHER_CORE:-}" ] && APP_FLAGS+=(--dispatcher-core "$DISPATCHER_CORE")
    [ -n "${CRITICAL_SMS:-}" ]    && APP_FLAGS+=(--critical-sms "$CRITICAL_SMS")
    # PTP_MONITOR=1 samples the FPGA's offset-from-master once a second alongside the run, which
    # is what separates clock drift from real latency growth from PTP being knocked over.
    # TRANSPORT selects the ingest at RUNTIME (auto|roce|sockets|coe|v4l2) instead of the
    # old compile-time #ifdef. "coe" is opt-in: auto deliberately never picks it, because
    # availability in the build is not evidence it works on the wire.
    [ -n "${TRANSPORT:-}" ]       && APP_FLAGS+=(--transport "$TRANSPORT")
    [ -n "${PTP_MONITOR:-}" ]     && APP_FLAGS+=(--ptp-monitor)
    # LATENCY_PROBE=1 steps the sensor gain periodically; the frame the change lands in
    # gives TRUE end-to-end latency, independent of any timestamp.
    [ -n "${LATENCY_PROBE:-}" ]   && APP_FLAGS+=(--latency-probe)
    [ -n "${LOAD_SMS:-}" ]        && APP_FLAGS+=(--load-sms "$LOAD_SMS")

    # MPS must be up BEFORE any app creates its CUDA context.
    MPS_ARGS=()
    if [ -n "$MPS" ]; then
      start_mps
      MPS_ARGS=(-v "$MPS_PIPE_DIR":"$MPS_PIPE_DIR" -v "$MPS_LOG_DIR":"$MPS_LOG_DIR"
                -e CUDA_MPS_PIPE_DIRECTORY="$MPS_PIPE_DIR")
      echo "MPS: enabled (pipe dir $MPS_PIPE_DIR)" >&2
    else
      stop_mps
    fi

    # Does this launch want the AI antagonist? The distributed topology needs to know, because
    # the ai role is a separate process it must start (or not).
    WANT_LOAD=""; WANT_CAM=""; WANT_DEPTH=""
    for a in "$@"; do
      [ "$a" = "--load" ]        && WANT_LOAD=1
      [ "$a" = "--show-camera" ] && WANT_CAM=1
      [ "$a" = "--show-depth" ]  && WANT_DEPTH=1
    done

    X11_ARGS=()
    for a in "$@"; do
      case "$a" in
        --show-camera|--show-depth)
          # Resolve the display and its auth file rather than hard-coding them. This USED to be
          # DISPLAY=:1 with /run/user/$UID/gdm/Xauthority, and both were wrong on this bench:
          # the X sockets are :0 and :1001 (no :1), and Xorg authenticates against the *gdm system
          # user's* Xauthority (/run/user/123/...), not the login user's. The viewers therefore
          # died with "Glfw Error 65550: Failed to detect any supported platform" long before the
          # distributed work touched them.
          VIZ_DISPLAY="${VIZ_DISPLAY:-}"
          if [ -z "$VIZ_DISPLAY" ]; then
            # Prefer :0 (the seat's own server) over higher numbers, which are remote-desktop
            # sessions (NoMachine takes :1001 here) and are not on the physical monitor.
            for sock in /tmp/.X11-unix/X0 /tmp/.X11-unix/X*; do
              [ -e "$sock" ] || continue
              VIZ_DISPLAY=":${sock##*/X}"; break
            done
          fi
          # Xorg's -auth argument is the authoritative location; fall back to the usual spots.
          # Read it from /proc rather than `ps -eo command | sed ...`: that pipeline MATCHED ITS
          # OWN COMMAND LINE, because the sed script text contains both "Xorg" and "-auth ", and
          # captured the literal "\([^" out of its own regex. On a host with a real Xorg the true
          # match came first and hid it; on the headless Spark it was the only match, and produced
          #     docker: create "\([^" includes invalid characters for a local volume name
          # /proc/<pid>/cmdline cannot self-match, since we only look at actual Xorg processes.
          # Initialise explicitly: with no Xorg running the loop body never executes, and under
          # `set -u` the test below would then die on an unbound variable.
          VIZ_XAUTH="${VIZ_XAUTH:-}"
          if [ -z "$VIZ_XAUTH" ]; then
            for xpid in $(pgrep -x Xorg 2>/dev/null); do
              # cmdline is NUL-separated; turn it into lines and take the token after -auth.
              VIZ_XAUTH=$(tr '\0' '\n' < "/proc/$xpid/cmdline" 2>/dev/null \
                          | awk 'prev=="-auth"{print; exit} {prev=$0}')
              [ -n "$VIZ_XAUTH" ] && break
            done
          fi
          [ -n "$VIZ_XAUTH" ] || VIZ_XAUTH="/run/user/$UID/gdm/Xauthority"
          DISPLAY="$VIZ_DISPLAY" XAUTHORITY="$VIZ_XAUTH" \
            sudo -E xhost +si:localuser:root >/dev/null 2>&1 || true
          X11_ARGS=(
            -v /tmp/.X11-unix:/tmp/.X11-unix
            -v "$VIZ_XAUTH":/tmp/xauth:ro
            -e DISPLAY="$VIZ_DISPLAY" -e XAUTHORITY=/tmp/xauth
            # GLFW needs this or it reports "Failed to detect any supported platform".
            -e XDG_RUNTIME_DIR=/run/user/"$UID"
          )
          echo "viz: DISPLAY=$VIZ_DISPLAY XAUTHORITY=$VIZ_XAUTH" >&2
          break
          ;;
      esac
    done

    # No X server at all (the Spark is headless): the Holoviz viewers cannot run here. Drop them
    # and say so, instead of launching a container with an empty DISPLAY and failing obscurely.
    if [ ${#X11_ARGS[@]} -gt 0 ] && [ -z "${VIZ_DISPLAY:-}" ]; then
      echo "note: no X display on this host; ignoring --show-camera/--show-depth." \
           "The measurement itself is unaffected." >&2
      X11_ARGS=()
      WANT_CAM=""; WANT_DEPTH=""
      viz_filtered=()
      for a in "$@"; do
        case "$a" in
          --show-camera|--show-depth) ;;
          *) viz_filtered+=("$a") ;;
        esac
      done
      set -- ${viz_filtered[@]+"${viz_filtered[@]}"}
    fi

    # ---------------- distributed (UCXX) topology ----------------
    # Two processes in two containers. Requirements learned the hard way, all load-bearing:
    #   --pid=host   : CUDA IPC validates the peer process. WITHOUT a shared PID namespace the
    #                  cuda_ipc transport is never even instantiated, UCX silently falls back to
    #                  the RoCE NIC, and every receive dies with ibv_reg_mr "Bad address" because
    #                  that NIC's memory domain cannot register device memory. --ipc=host alone
    #                  is NOT enough. This single flag is the difference between a working AI
    #                  branch and 0% GPU.
    #   --gpus by UUID: with the Thor iGPU visible, NVML memory queries fail on it and take the
    #                  run down with them.
    #   UCX_TLS=all  : let UCX choose; it picks cuda_ipc itself. Hand-restricting to
    #                  cuda_ipc,cuda_copy,sm,self strips every active-message transport and the
    #                  endpoint handshake dies with "no am bcopy".
    # The critical role LISTENS, so it comes up first (it owns the ~40 s FPGA reset + PTP
    # convergence) and measures standalone until the AI role attaches.
    if [ -n "$DISTRIBUTED" ]; then
      # Which GPU do the distributed roles run on?
      #
      # UUID pinning exists to DISAMBIGUATE on a machine with two GPUs: on the T7000 the roles must
      # land on the discrete part, because leaving the Thor iGPU visible makes NVML memory queries
      # fail and takes the run down. It is not needed where there is only one device -- and on
      # Tegra it is actively wrong: the container runtime resolves iGPUs through CDI and rejects a
      # UUID device id outright with
      #     unsupported device id: GPU-...: unknown
      # which is why the single-process path uses `--gpus all` there and works.
      #
      # Two bugs stacked here, so distributed mode had never once started on the Mini: the GPU was
      # selected as "the first one not called Thor", which on a Thor-only machine matched nothing
      # ("could not resolve a discrete GPU UUID"), and even once resolved, pinning by UUID could
      # not work on that runtime. So: pin by UUID only when there is genuinely a choice to make.
      DGPU_UUID="${DGPU_UUID:-$(nvidia-smi --query-gpu=uuid,name --format=csv,noheader \
        | awk -F', ' '$2 !~ /Thor/ {print $1; exit}')}"
      if [ -n "$DGPU_UUID" ]; then
        GPU_SELECT=(--gpus "device=$DGPU_UUID" -e NVIDIA_VISIBLE_DEVICES="$DGPU_UUID")
        GPU_DESC="$DGPU_UUID"
      else
        GPU_SELECT=(--gpus all -e NVIDIA_VISIBLE_DEVICES=all)
        GPU_DESC="integrated (single-GPU host; no UUID pinning)"
        echo "no discrete GPU here; running the distributed roles on the integrated GPU" >&2
      fi
      DIST_DOCKER=(--net host "${GPU_SELECT[@]}" --runtime=nvidia --privileged
        --ulimit stack=33554432 --ipc=host --pid=host
        -v /dev:/dev -v /sys/devices:/sys/devices -v /sys/bus/pci/devices:/sys/bus/pci/devices
        -v /sys/kernel/mm/hugepages:/sys/kernel/mm/hugepages -v "$HOME_DIR":/work
        -e CUDA_VISIBLE_DEVICES=0
        -e UCX_TLS=all "${MPS_ARGS[@]}")
      DIST_BIN=/work/build/apps/critical_path_distributed/critical_path_distributed
      # role critical: owns the camera, writes the metrics the dashboard tails.
      sudo systemd-run --unit="$UNIT_CRIT" --collect "${LOG_PROPS[@]}" \
        docker run --rm --name "$UNIT_CRIT" "${DIST_DOCKER[@]}" hololink-demo:2.7.0 \
          "$DIST_BIN" --role critical --ucxx-port "$UCXX_PORT" \
          --frame-limit "$FRAMES" "${APP_FLAGS[@]}" --metrics-dir /work/results \
          --host-id "$HOST_ID" "$@"
      # role ai: only started when the AI workload is actually requested. Without --load the
      # demo is the bare critical path, and a second idle process would just muddy the picture.
      # Wait until the critical role is actually ACCEPTING on the UCXX control port. The old
      # heuristic (grep the journal for "PTP converged", then sleep) raced: the endpoint is
      # created at the end of compose(), long after that line is printed, so consumers died with
      # "Failed to connect control socket ... (errno: 111)".
      # wait_for_ucxx_port <port> [tries]. Takes the port EXPLICITLY: the three streams listen on
      # three different ports, and waiting on the wrong one is not a wait at all. camviz used to
      # poll the base port -- which the critical role opens for the AI stream -- and then sleep 2
      # in the hope that base+1 had appeared in the meantime. base+1 is created later in
      # compose(), so that was a race dressed up as a wait.
      wait_for_ucxx_port() {
        for _ in $(seq "${2:-180}"); do
          (exec 3<>/dev/tcp/127.0.0.1/"$1") 2>/dev/null && { exec 3>&-; return 0; }
          sleep 1
        done
        echo "timed out waiting for a producer to listen on $1" >&2
        return 1
      }

      # The CONSUMER roles need to know the front-end too, not just where to connect. They were
      # given only host/port, so cfg.source fell back to "roce" and every consumer built the HSB
      # Bayer graph regardless of what was actually on the wire. On a host with no hololink those
      # operators are null pointers and add_flow segfaults the role outright (exit 139, right
      # after "Loading extensions from configs"), which is how distributed mode failed on the
      # Spark. It also sized the receive buffer for a packed 4K Bayer frame (16.5 MB) instead of
      # RGBA at capture resolution -- wrong even where it did not crash.
      CONSUMER_SRC=()
      if [ "$SOURCE" = "v4l2" ]; then
        CONSUMER_SRC=(--source v4l2 --video-width "$VIDEO_WIDTH" --video-height "$VIDEO_HEIGHT")
      elif [ "$SOURCE" = "sim" ]; then
        # Geometry only. The consumers never generate a frame, so the transport and the frame rate
        # are none of their business -- but the SIZE is, because it is what sizes their UCXX
        # receive buffer, and a buffer smaller than the payload fails every receive with
        # "Message truncated".
        CONSUMER_SRC=(--source sim --sim-width "$SIM_WIDTH" --sim-height "$SIM_HEIGHT")
        [ -n "$SIM_BYTES" ] && CONSUMER_SRC+=(--sim-bytes "$SIM_BYTES")
      fi

      if [ -n "${WANT_LOAD:-}" ]; then
        ( wait_for_ucxx_port "$UCXX_PORT" || exit 1
          sudo systemd-run --unit="$UNIT_AI" --collect "${LOG_PROPS[@]}" \
            docker run --rm --name "$UNIT_AI" "${DIST_DOCKER[@]}" hololink-demo:2.7.0 \
              "$DIST_BIN" --role ai --ucxx-host 127.0.0.1 --ucxx-port "$UCXX_PORT" \
              ${CONSUMER_SRC[@]+"${CONSUMER_SRC[@]}"} \
              ${WANT_DEPTH:+--show-depth} \
              ${KNOBS:+--knobs "$KNOBS"} \
              ${CRITICAL_SMS:+--critical-sms "$CRITICAL_SMS"} \
              ${LOAD_SMS:+--load-sms "$LOAD_SMS"} \
              --ai-metrics-file "/work/results/ai_host${HOST_ID}.bin" \
              --engine "${ENGINE:-/work/models/da3_DA3-BASE_dgpu.engine}" \
              --ai-input-size "${AI_SIZE:-714}"
        ) >/dev/null 2>&1 &
      fi
      # Viewers, each its own process. They CONNECT, so they must start after their producer:
      # camviz consumes from critical, depthviz from ai. Both need the X11 mounts, which the
      # producers do not (they are headless), so DIST_DOCKER + X11_ARGS.
      if [ -n "${WANT_CAM:-}" ]; then
        ( wait_for_ucxx_port $((UCXX_PORT + 1)) || exit 1
          sudo systemd-run --unit="$UNIT_CAM" --collect "${LOG_PROPS[@]}" \
            docker run --rm --name "$UNIT_CAM" "${DIST_DOCKER[@]}" "${X11_ARGS[@]}" \
              hololink-demo:2.7.0 \
              "$DIST_BIN" --role camviz --ucxx-host 127.0.0.1 --ucxx-port "$UCXX_PORT" \
              ${CONSUMER_SRC[@]+"${CONSUMER_SRC[@]}"}
        ) >/dev/null 2>&1 &
      fi
      if [ -n "${WANT_DEPTH:-}" ] && [ -n "${WANT_LOAD:-}" ]; then
        # 240 tries, not 180: this one waits on the AI role, which is itself waiting on the
        # critical role's ~40 s FPGA reset + PTP convergence. And it must EXIT on timeout -- the
        # open-coded loop this replaces only `break`ed, so after giving up it went on to launch a
        # viewer that could not possibly connect.
        ( wait_for_ucxx_port $((UCXX_PORT + 2)) 240 || exit 1
          sudo systemd-run --unit="$UNIT_DEPTH" --collect "${LOG_PROPS[@]}" \
            docker run --rm --name "$UNIT_DEPTH" "${DIST_DOCKER[@]}" "${X11_ARGS[@]}" \
              hololink-demo:2.7.0 \
              "$DIST_BIN" --role depthviz --ucxx-host 127.0.0.1 --ucxx-port "$UCXX_PORT" \
              ${CONSUMER_SRC[@]+"${CONSUMER_SRC[@]}"} \
              --ai-input-size "${AI_SIZE:-714}"
        ) >/dev/null 2>&1 &
      fi
      echo "started distributed (host_id=$HOST_ID gpu=$GPU_DESC frames=$FRAMES flags=$* load=${WANT_LOAD:-0} cam=${WANT_CAM:-0} depth=${WANT_DEPTH:-0})"
      exit 0
    fi

    # ---------------- single-process topology (default) ----------------
    sudo systemd-run --unit="$UNIT" --collect "${LOG_PROPS[@]}" \
      docker run --rm --name "$UNIT" --net host --gpus all --runtime=nvidia --privileged \
        --ulimit stack=33554432 \
        -v /dev:/dev -v /sys/devices:/sys/devices -v /sys/bus/pci/devices:/sys/bus/pci/devices \
        -v /sys/kernel/mm/hugepages:/sys/kernel/mm/hugepages -v "$HOME_DIR":/work \
        "${X11_ARGS[@]}" \
        -e NVIDIA_VISIBLE_DEVICES=all -e CUDA_VISIBLE_DEVICES="$GPU" \
        --ipc=host --pid=host "${MPS_ARGS[@]}" \
        hololink-demo:2.7.0 \
        /work/build/apps/critical_path/critical_path \
        --frame-limit "$FRAMES" "${APP_FLAGS[@]}" --metrics-dir /work/results \
        --host-id "$HOST_ID" "$@"
    echo "started (host_id=$HOST_ID gpu=$GPU frames=$FRAMES flags=$*)"
    ;;
  *)
    echo "usage: run_app.sh stop | start [--load] [flags]" >&2
    exit 1
    ;;
esac
