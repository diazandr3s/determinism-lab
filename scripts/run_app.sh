#!/usr/bin/env bash
# Launch/stop the critical_path app on THIS devkit as a systemd unit, so it
# survives the controlling SSH session. Driven by the controller dashboard's /control API
# (dashboard/server/) for the fast-restart choreography: toggling Depth Anything load or
# a knob is a clean stop + relaunch with new flags, with the dashboard trace persisting.
#
# Usage:
#   run_app.sh stop
#   run_app.sh start [--load] [extra app flags...]
# Env: HOST_ID (default 1), GPU (default 0 = dGPU), FRAMES (default 0 = unlimited)
set -Eeuo pipefail
umask 077

ACTION="${1:-start}"; shift || true
case "$ACTION" in
  start|restart|stop) ;;
  *)
    echo "usage: run_app.sh stop | start | restart [--load] [flags]" >&2
    exit 1
    ;;
esac

# The launcher owns every value that identifies what was measured.  Raw application arguments
# are still useful for graph-only controls such as --load and --show-camera, but they must never
# be able to override the source, output destination, role, or immutable provenance assembled
# below.  getopt uses the last occurrence, so merely putting these flags before "$@" is unsafe.
# Reject both `--name value` and `--name=value` spellings before doing any discovery or mutation.
for raw_arg in "$@"; do
  raw_option="${raw_arg%%=*}"
  case "$raw_option" in
    --source|--pattern|--hololink|--expander-configuration|--exposure|--analog-gain|--digital-gain|\
    --video-device|--video-width|--video-height|--video-format|--video-fps|\
    --v4l2-endpoint-fingerprint-sha256|\
    --sim-transport|--sim-width|--sim-height|--sim-bytes|--sim-fps|--sim-port|--sim-chunk|\
    --engine|--static-engine|--engine-sha256|--ai-model|--ai-input-size|\
    --device-uuid|--image-id|--git-revision|--git-dirty|--deployment-manifest-sha256|\
    --binary-sha256|--host-id|--frame-limit|--metrics-dir|--ai-metrics-file|\
    --role|--ucxx-host|--ucxx-port|--validate-only|--skip-reset|\
    --critical-kernel|--bodies|--knobs|--critical-core|--load-core|--dispatcher-core|\
    --critical-sms|--load-sms|--transport|--ptp-monitor|--latency-probe|\
    --scheduler|--workers|--greedy-recession-ms|--ebs-workers|--ebs-queue-stealing|\
    --ebs-postcheck-fastpath|--ebs-log-perf-stats|--dispatcher-policy|\
    --dispatcher-priority|--dispatcher-cpu|--critical-pool|--critical-policy|\
    --critical-priority|--critical-cpus|--critical-runtime-us|--critical-deadline-us|\
    --critical-period-us|--ai-pool|--ai-policy|--ai-priority|--ai-cpus|--ai-runtime-us|\
    --ai-deadline-us|--ai-period-us|--pm-qos-latency-us|--critical-flow|\
    --critical-flow-capacity|--ai-flow|--ai-flow-capacity|\
    --cuda-mps-requested|--cuda-mps-active)
      echo "run_app.sh: $raw_option is launcher-owned; configure it through the documented environment/registry field." >&2
      exit 2
      ;;
  esac
done
UNIT=critical-path
# Topology: DISTRIBUTED=1 runs the critical_path_distributed TWO-PROCESS build (role critical + role ai,
# joined by the holohub UCXX operators over CUDA IPC) instead of the single-process
# critical_path. Two extra units, so stop_app has to clean up all three.
DISTRIBUTED="${DISTRIBUTED:-}"
EXPECTED_APPLICATION_ID=critical-path
[ -n "$DISTRIBUTED" ] && EXPECTED_APPLICATION_ID=critical-path-distributed
if [ "$ACTION" != "stop" ] && [ -n "${APPLICATION_ID:-}" ] \
   && [ "$APPLICATION_ID" != "$EXPECTED_APPLICATION_ID" ]; then
  echo "run_app.sh: APPLICATION_ID '$APPLICATION_ID' conflicts with selected topology '$EXPECTED_APPLICATION_ID'." >&2
  exit 2
fi
APPLICATION_ID="${APPLICATION_ID:-$EXPECTED_APPLICATION_ID}"
# CUDA MPS. Host-level state like gdm, not an app flag: clients bind to MPS when their CUDA
# context is created, so the daemon must already be up before the apps start. Verified on this
# box that two CONTAINERISED clients attach to one MPS server given --ipc=host, --pid=host and
# the pipe directory mounted in.
MPS="${MPS:-}"
MPS_REQUESTED=0
if [ "$ACTION" != "stop" ]; then
  case "$MPS" in
    ""|0) MPS_REQUESTED=0 ;;
    1) MPS_REQUESTED=1 ;;
    *)
      echo "run_app.sh: MPS must be exactly 0 or 1 (empty also means disabled)." >&2
      exit 2
      ;;
  esac
fi
# Graphical desktop is a RUN LIFECYCLE choice, not an immediate dashboard mutation.  A run may
# temporarily stop the desktop to keep its rendering off the measured GPU, but every terminal path
# must leave the colleague's machine usable.  The primary transient unit therefore carries an
# ExecStopPost recovery action, and explicit stop/failed launch recover it as well.
GRAPHICAL_DESKTOP="${GRAPHICAL_DESKTOP:-1}"
case "$GRAPHICAL_DESKTOP" in
  0|1) ;;
  *)
    echo "run_app.sh: GRAPHICAL_DESKTOP must be exactly 0 or 1." >&2
    exit 2
    ;;
esac
# Which service owns the desktop is host policy, not a lab constant: an Ubuntu machine runs gdm3 or
# lightdm, KDE runs sddm, and a server install has none.  systemd's own display-manager.service
# alias is the authority, so resolve it once instead of naming gdm.  Naming gdm starts a SECOND
# display manager beside the one already driving the colleague's session, which takes their desktop
# down and leaves them unable to log back in.
resolve_display_manager_unit() {
  local unit
  unit=$(systemctl show display-manager.service -p Id --value 2>/dev/null || true)
  # systemctl echoes the requested name back when the alias does not exist, so that is the sentinel
  # for "this host has no display manager" rather than a unit to act on.
  [ -n "$unit" ] && [ "$unit" != display-manager.service ] || return 0
  printf '%s' "$unit"
}
DISPLAY_MANAGER_UNIT="$(resolve_display_manager_unit)"
DESKTOP_RESTORE_PROPS=()
if [ "$GRAPHICAL_DESKTOP" = 0 ] && [ -n "$DISPLAY_MANAGER_UNIT" ]; then
  DESKTOP_RESTORE_PROPS+=("--property=ExecStopPost=/usr/bin/systemctl start $DISPLAY_MANAGER_UNIT")
fi
# Finite smoke tests need the transient unit result to remain inspectable after the container
# exits. Normal interactive/dashboard launches keep --collect so completed units do not linger.
SMOKE_RETAIN_UNITS="${SMOKE_RETAIN_UNITS:-0}"
if [ "$ACTION" != "stop" ]; then
  case "$SMOKE_RETAIN_UNITS" in
    0|1) ;;
    *)
      echo "run_app.sh: SMOKE_RETAIN_UNITS must be exactly 0 or 1." >&2
      exit 2
      ;;
  esac
fi
MPS_PIPE_DIR=/run/determinism-lab/mps
MPS_LOG_DIR=/var/log/determinism-lab/mps
MPS_OWNER_FILE="$MPS_PIPE_DIR/.determinism-lab-owner"
UNIT_CRIT=dist-critical
UNIT_AI=dist-ai
UNIT_CAM=dist-cam
UNIT_DEPTH=dist-depth
# Unit names before 2026-07-29, torn down by stop_app so a host that ran the old launcher does
# not keep a container holding the camera or the RoCE queue pair. Safe to delete once every
# device has been through one stop with this version.
LEGACY_UNITS="cul-app ucxx-critical ucxx-ai ucxx-cam ucxx-depth"
OWNER_MARKER=determinism-lab-v1
OWNER_LABEL=io.determinism-lab.owner
APPROVE_UNMARKED_TAKEOVER="${APPROVE_UNMARKED_TAKEOVER:-0}"
case "$APPROVE_UNMARKED_TAKEOVER" in
  0|1) ;;
  *)
    echo "run_app.sh: APPROVE_UNMARKED_TAKEOVER must be exactly 0 or 1." >&2
    exit 2
    ;;
esac
UCXX_PORT="${UCXX_PORT:-13337}"
HOST_ID="${HOST_ID:-1}"
if [ "$ACTION" != "stop" ] \
   && { ! [[ "$HOST_ID" =~ ^[0-9]+$ ]] || (( 10#$HOST_ID < 1 || 10#$HOST_ID > 255 )); }; then
  echo "run_app.sh: HOST_ID must be an integer in the wire range 1..255." >&2
  exit 2
fi
GPU="${GPU:-0}"
FRAMES="${FRAMES:-0}"
IMAGE="${IMAGE:-hololink-demo:2.7.0}"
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
if [ "$ACTION" != "stop" ]; then
  case "$SOURCE" in
    roce|v4l2|sim) ;;
    *)
      echo "run_app.sh: unknown SOURCE='$SOURCE' (expected roce | v4l2 | sim)." >&2
      echo "If the dashboard sent a source this script does not list, this copy is out of date --" >&2
      echo "re-run determinism-lab-setup to sync scripts/ to this device." >&2
      exit 2
      ;;
  esac
fi

# HSB cold starts intentionally reset the FPGA and wait for PTP convergence before the app can
# publish its sidecar.  Scheduler attestation is synchronous so the controller never measures a
# merely requested policy; give that physical initialization a bounded allowance while keeping
# synthetic and V4L2 launch failures fast.  SOURCE is initialized and validated immediately above.
RUNTIME_SIDECAR_TIMEOUT=10
[ "$SOURCE" = roce ] && RUNTIME_SIDECAR_TIMEOUT=120

# Bind every managed mutation to the hardware onboarding verified. This check deliberately runs
# before HSB discovery because discovery starts Docker; an alias repoint must fail before even a
# read-only peripheral container is launched on the wrong machine.
if [ -n "${TARGET_FINGERPRINT_SHA256:-}" ]; then
  if ! [[ "$TARGET_FINGERPRINT_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
    echo "run_app.sh: TARGET_FINGERPRINT_SHA256 must be 64 lowercase hex." >&2
    exit 2
  fi
  machine_id=$({ cat /etc/machine-id 2>/dev/null || true; } | tr -d '[:space:]')
  product_uuid=$({ cat /sys/class/dmi/id/product_uuid 2>/dev/null || true; } \
    | tr -d '[:space:]')
  if [ -z "$machine_id" ]; then
    echo "run_app.sh: target machine-id is unavailable; refusing a hardware-bound mutation." >&2
    exit 2
  fi
  actual_target_fingerprint=$(
    printf 'machine-id=%s\nproduct-uuid=%s\n' "$machine_id" "$product_uuid" \
      | sha256sum | { read -r fingerprint rest; printf '%s' "$fingerprint"; }
  )
  if [ "$actual_target_fingerprint" != "$TARGET_FINGERPRINT_SHA256" ]; then
    echo "run_app.sh: target fingerprint mismatch; refusing to mutate this machine." >&2
    exit 2
  fi
fi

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
  timeout 30 docker run --rm --net host "$IMAGE" python3 -c "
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
    echo "no sensor bridge announced itself; refusing to guess an address or camera." >&2
    echo "Check the cable/link, or supply the registry's HOLOLINK_IP and EXPANDER explicitly." >&2
    exit 2
  fi
fi
# A partial announcement or partially supplied pair is not enough to identify physical hardware.
# Never revive the old bench-specific 192.168.0.3/camera-1 guesses: the wrong expander can bring
# up the link and then produce zero frames without an actionable error.
HOLOLINK_IP="${HOLOLINK_IP:-}"
EXPANDER="${EXPANDER:-}"
if [ "$ACTION" != "stop" ] && [ "$SOURCE" = "roce" ]; then
  if ! [[ "$HOLOLINK_IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "run_app.sh: HSB starts require an announced or explicit IPv4 HOLOLINK_IP." >&2
    exit 2
  fi
  IFS=. read -r _ip1 _ip2 _ip3 _ip4 <<< "$HOLOLINK_IP"
  for _octet in "$_ip1" "$_ip2" "$_ip3" "$_ip4"; do
    if ! [[ "$_octet" =~ ^[0-9]{1,3}$ ]] || ((10#$_octet > 255)); then
      echo "run_app.sh: HOLOLINK_IP='$HOLOLINK_IP' is not a valid IPv4 address." >&2
      exit 2
    fi
  done
  if ! [[ "$EXPANDER" =~ ^[0-7]$ ]]; then
    echo "run_app.sh: HSB starts require an announced or explicit EXPANDER in 0..7." >&2
    exit 2
  fi
fi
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

# Fine-grained runtime controls are optional so released manual K1/K2 commands retain their exact
# behavior. When SCHEDULER_TYPE is present the controller sends the complete structured contract.
SCHEDULER_TYPE="${SCHEDULER_TYPE:-}"
if [ "$ACTION" != "stop" ] && [ -n "$SCHEDULER_TYPE" ]; then
  case "$SCHEDULER_TYPE" in greedy|event_based) ;; *) echo "run_app.sh: invalid scheduler type." >&2; exit 2;; esac
  case "${DISPATCHER_POLICY:-other}" in other|fifo|rr) ;; *) echo "run_app.sh: invalid dispatcher policy." >&2; exit 2;; esac
  for runtime_role in CRITICAL AI; do
    runtime_name="${runtime_role}_POOL"; runtime_pool="${!runtime_name:-shared}"
    runtime_name="${runtime_role}_POLICY"; runtime_policy="${!runtime_name:-other}"
    runtime_name="${runtime_role}_CPUS"; runtime_cpus="${!runtime_name:-}"
    runtime_name="${runtime_role}_FLOW"; runtime_flow="${!runtime_name:-backpressure}"
    case "$runtime_pool" in shared|dedicated) ;; *) echo "run_app.sh: invalid $runtime_role pool." >&2; exit 2;; esac
    case "$runtime_policy" in other|fifo|rr|deadline) ;; *) echo "run_app.sh: invalid $runtime_role policy." >&2; exit 2;; esac
    case "$runtime_flow" in backpressure|drop_new|keep_latest) ;; *) echo "run_app.sh: invalid $runtime_role flow." >&2; exit 2;; esac
    if [ -n "$runtime_cpus" ] && ! [[ "$runtime_cpus" =~ ^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*$ ]]; then
      echo "run_app.sh: invalid $runtime_role CPU set." >&2; exit 2
    fi
  done
fi

v4l2_endpoint_fingerprint() {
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
}
if [ "$ACTION" != "stop" ] && [ "$SOURCE" = "v4l2" ]; then
  if ! [[ "${V4L2_ENDPOINT_FINGERPRINT_SHA256:-}" =~ ^[0-9a-f]{64}$ ]]; then
    echo "run_app.sh: V4L2 launch requires a recorded endpoint fingerprint; probe it first." >&2
    exit 2
  fi
  actual_v4l2_fingerprint=$(v4l2_endpoint_fingerprint "$VIDEO_DEVICE") || {
    echo "run_app.sh: cannot fingerprint V4L2 endpoint $VIDEO_DEVICE; refusing launch." >&2
    exit 2
  }
  if [ "$actual_v4l2_fingerprint" != "$V4L2_ENDPOINT_FINGERPRINT_SHA256" ]; then
    echo "run_app.sh: V4L2 endpoint fingerprint mismatch; re-probe after camera/node changes." >&2
    exit 2
  fi
fi
if [ -n "${SMOKE_MARKER:-}" ]; then
  if ! [[ "$SMOKE_MARKER" =~ ^/tmp/determinism-lab-smoke-[0-9a-f]{32}$ ]]; then
    echo "run_app.sh: SMOKE_MARKER is not a launcher-owned /tmp marker path." >&2
    exit 2
  fi
fi

# Stable lab identity. HOST_ID is only a recyclable UI/registry slot and must never be used to join
# historical runs. Registered launches supply DEVICE_UUID; direct/manual launches fall back to the
# host machine-id. TARGET_FINGERPRINT_SHA256 above is the separate physical-hardware binding.
if [ -z "${DEVICE_UUID:-}" ]; then
  for id_file in /etc/machine-id /var/lib/dbus/machine-id /sys/class/dmi/id/product_uuid; do
    if [ -r "$id_file" ]; then
      DEVICE_UUID=$(tr -d '[:space:]' < "$id_file")
      [ -n "$DEVICE_UUID" ] && break
    fi
  done
fi
if [ "$ACTION" != "stop" ] && [ -z "${DEVICE_UUID:-}" ]; then
  echo "run_app.sh: no stable DEVICE_UUID and no readable host machine-id; refusing to record." >&2
  exit 2
fi
if [ "$ACTION" != "stop" ] \
   && ! [[ "$DEVICE_UUID" =~ ^[0-9a-fA-F]{32}$|^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]]; then
  echo "run_app.sh: DEVICE_UUID must be a canonical UUID or 32-hex machine-id." >&2
  exit 2
fi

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
RUN_LOG_TOKEN="${RUN_LOG_TOKEN:-}"
if [ -n "$RUN_LOG_TOKEN" ] && ! [[ "$RUN_LOG_TOKEN" =~ ^[0-9a-f]{32}$ ]]; then
  echo "run_app.sh: RUN_LOG_TOKEN must be exactly 32 lowercase hexadecimal characters" >&2
  exit 2
fi
if [ -n "$RUN_LOG_TOKEN" ]; then
  APP_LOG="${APP_LOG:-$HOME_DIR/results/logs/run-${RUN_LOG_TOKEN}.log}"
  UNIQUE_APP_LOG=1
else
  APP_LOG="${APP_LOG:-$HOME_DIR/results/app_host${HOST_ID}.log}"
  UNIQUE_APP_LOG=0
fi
# append:, not truncate:. The distributed topology starts four units against this one file and the
# second to start must not wipe the first; rotation on start is what bounds it instead.
LOG_PROPS=(-p "StandardOutput=append:$APP_LOG" -p "StandardError=append:$APP_LOG")
SYSTEMD_OWNER_PROPS=(-p "Environment=DETERMINISM_LAB_OWNER=$OWNER_MARKER")
DOCKER_OWNER_ARGS=(--label "$OWNER_LABEL=$OWNER_MARKER")
SYSTEMD_LIFETIME_ARGS=()
[ "$SMOKE_RETAIN_UNITS" = "1" ] || SYSTEMD_LIFETIME_ARGS=(--collect)
# --expand-environment= exists from systemd 254. Older service managers (Ubuntu 22.04 ships 249)
# always expand, so the launcher keeps its command lines correct under both behaviours instead of
# requiring the option. See launch_after_loopback_port.
SYSTEMD_RUN_NO_EXPAND=()
if systemd-run --help 2>/dev/null | grep -q -- '--expand-environment=BOOL'; then
  SYSTEMD_RUN_NO_EXPAND=(--expand-environment=no)
fi

# Rotate ONE generation, and only when starting. Rotating on `stop` would throw away the log you
# stopped the app in order to read, which is the moment it is most wanted.
rotate_log() {
  mkdir -p "$(dirname "$APP_LOG")"
  if [ "$UNIQUE_APP_LOG" = 1 ]; then
    [ ! -e "$APP_LOG" ] || {
      echo "run_app.sh: refusing to overwrite unique run log $APP_LOG" >&2
      return 1
    }
  else
    [ -f "$APP_LOG" ] && mv -f "$APP_LOG" "$APP_LOG.prev"
  fi
  : > "$APP_LOG"
}

read_mps_marker() {
  local key="$1"
  sudo -n sed -n "s/^${key}=//p" "$MPS_OWNER_FILE" 2>/dev/null | head -1
}

root_directory_chain() {
  local target="$1" create_missing="$2" current="" component owner_mode owner rest group mode
  local -a components
  [[ "$target" = /* ]] || return 1
  IFS=/ read -r -a components <<< "${target#/}"
  for component in "${components[@]}"; do
    [ -n "$component" ] || continue
    current="$current/$component"
    if sudo -n test -L "$current" 2>/dev/null; then
      echo "run_app.sh: refusing symlink in root MPS directory chain: $current" >&2
      return 1
    fi
    if sudo -n test -e "$current" 2>/dev/null; then
      sudo -n test -d "$current" 2>/dev/null || {
        echo "run_app.sh: non-directory blocks MPS path: $current" >&2; return 1;
      }
      owner_mode=$(sudo -n stat -Lc '%u:%g:%a' "$current" 2>/dev/null || true)
      owner="${owner_mode%%:*}"
      rest="${owner_mode#*:}"
      group="${rest%%:*}"
      mode="${owner_mode##*:}"
      if [ "$owner" != 0 ] || [ "$group" != 0 ] || [ "$rest" = "$owner_mode" ] \
          || ! [[ "$mode" =~ ^[0-7]*[0145][0145]$ ]]; then
        echo "run_app.sh: unsafe owner or permissions in MPS path: $current ($owner_mode)" >&2
        return 1
      fi
    else
      if [ "$create_missing" = 1 ]; then
        sudo -n install -d -o root -g root -m 0755 "$current"
      else
        break
      fi
    fi
  done
}

ensure_root_directory_chain() { root_directory_chain "$1" 1; }
validate_root_directory_chain() { root_directory_chain "$1" 0; }

mps_start_ticks() {
  sudo -n awk '{print $22}' "/proc/$1/stat" 2>/dev/null
}

mps_environment_value() {
  local pid="$1" key="$2"
  sudo -n cat "/proc/$pid/environ" 2>/dev/null | tr '\0' '\n' \
    | sed -n "s/^${key}=//p" | head -1
}

mps_process_context_matches() {
  local pid="$1" expected_start="$2" expected_uuid="$3" expected_pipe_id="$4"
  local executable actual_start actual_uuid actual_pipe actual_log actual_pipe_id
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  sudo -n kill -0 "$pid" 2>/dev/null || return 1
  # /proc/<pid>/comm truncates names at 15 bytes ("nvidia-cuda-mp"), so it cannot distinguish
  # the full control executable reliably. Validate the executable target instead.
  executable=$(sudo -n readlink -f "/proc/$pid/exe" 2>/dev/null || true)
  [ "${executable##*/}" = "nvidia-cuda-mps-control" ] || return 1
  actual_start=$(mps_start_ticks "$pid")
  [ -n "$actual_start" ] && [ "$actual_start" = "$expected_start" ] || return 1
  actual_uuid=$(mps_environment_value "$pid" CUDA_VISIBLE_DEVICES)
  actual_pipe=$(mps_environment_value "$pid" CUDA_MPS_PIPE_DIRECTORY)
  actual_log=$(mps_environment_value "$pid" CUDA_MPS_LOG_DIRECTORY)
  actual_pipe_id=$(sudo -n stat -Lc '%d:%i' "$MPS_PIPE_DIR" 2>/dev/null || true)
  [ "$actual_uuid" = "$expected_uuid" ] \
    && [ "$actual_pipe" = "$MPS_PIPE_DIR" ] \
    && [ "$actual_log" = "$MPS_LOG_DIR" ] \
    && [ "$actual_pipe_id" = "$expected_pipe_id" ]
}

mps_minimal_context_matches() {
  local pid="$1" expected_start="$2" expected_uuid="$3" executable actual_start
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  sudo -n kill -0 "$pid" 2>/dev/null || return 1
  executable=$(sudo -n readlink -f "/proc/$pid/exe" 2>/dev/null || true)
  [ "${executable##*/}" = "nvidia-cuda-mps-control" ] || return 1
  actual_start=$(mps_start_ticks "$pid")
  [ -n "$actual_start" ] && [ "$actual_start" = "$expected_start" ] || return 1
  [ "$(mps_environment_value "$pid" CUDA_VISIBLE_DEVICES)" = "$expected_uuid" ] \
    && [ "$(mps_environment_value "$pid" CUDA_MPS_PIPE_DIRECTORY)" = "$MPS_PIPE_DIR" ] \
    && [ "$(mps_environment_value "$pid" CUDA_MPS_LOG_DIRECTORY)" = "$MPS_LOG_DIR" ]
}

terminate_exact_new_mps() {
  local pid="$1" start="$2" uuid="$3"
  # This helper is used before a durable owner marker exists.  Kill only the exact process
  # generation whose executable and complete CUDA/MPS environment match this invocation.
  mps_minimal_context_matches "$pid" "$start" "$uuid" || return 1
  echo quit | sudo -n env CUDA_MPS_PIPE_DIRECTORY="$MPS_PIPE_DIR" \
    timeout 5 nvidia-cuda-mps-control >/dev/null 2>&1 || true
  sleep 0.2
  if mps_minimal_context_matches "$pid" "$start" "$uuid"; then
    sudo -n kill -9 "$pid" 2>/dev/null || true
  fi
  sleep 0.2
  if sudo -n kill -0 "$pid" 2>/dev/null \
      && [ "$(mps_start_ticks "$pid")" = "$start" ]; then
    echo "run_app.sh: exact newly started MPS process $pid survived rollback." >&2
    return 1
  fi
}

mps_process_generation_matches() {
  local pid="$1" start="$2" basename="$3" executable
  [[ "$pid" =~ ^[0-9]+$ && "$start" =~ ^[0-9]+$ ]] || return 1
  sudo -n kill -0 "$pid" 2>/dev/null || return 1
  executable=$(sudo -n readlink -f "/proc/$pid/exe" 2>/dev/null || true)
  [ "${executable##*/}" = "$basename" ] \
    && [ "$(mps_start_ticks "$pid")" = "$start" ]
}

mps_server_uses_lab_pipe() {
  local pid="$1" executable
  executable=$(sudo -n readlink -f "/proc/$pid/exe" 2>/dev/null || true)
  [ "${executable##*/}" = nvidia-cuda-mps-server ] \
    && [ "$(mps_environment_value "$pid" CUDA_MPS_PIPE_DIRECTORY)" = "$MPS_PIPE_DIR" ]
}

lab_pipe_mps_server_exists() {
  local pid
  for pid in $(pidof nvidia-cuda-mps-server 2>/dev/null || true); do
    mps_server_uses_lab_pipe "$pid" && return 0
  done
  return 1
}

owned_mps_context_matches() {
  local expected_uuid="${1:-}" schema pid start uuid pipe_dir log_dir pipe_id pipe_owner_mode
  local marker_mode actual_pipe_owner_mode
  sudo -n test -r "$MPS_OWNER_FILE" 2>/dev/null || return 1
  marker_mode=$(sudo -n stat -Lc '%u:%a' "$MPS_OWNER_FILE" 2>/dev/null || true)
  [ "$marker_mode" = "0:600" ] || return 1
  schema=$(read_mps_marker schema)
  pid=$(read_mps_marker pid)
  start=$(read_mps_marker start_ticks)
  uuid=$(read_mps_marker gpu_uuid)
  pipe_dir=$(read_mps_marker pipe_dir)
  log_dir=$(read_mps_marker log_dir)
  pipe_id=$(read_mps_marker pipe_dev_inode)
  pipe_owner_mode=$(read_mps_marker pipe_owner_mode)
  actual_pipe_owner_mode=$(sudo -n stat -Lc '%u:%g:%a' "$MPS_PIPE_DIR" 2>/dev/null || true)
  [ "$schema" = "determinism-lab/mps-owner/v1" ] \
    && [ "$pipe_dir" = "$MPS_PIPE_DIR" ] \
    && [ "$log_dir" = "$MPS_LOG_DIR" ] \
    && [ "$pipe_owner_mode" = "0:0:755" ] \
    && [ "$actual_pipe_owner_mode" = "$pipe_owner_mode" ] \
    && { [ -z "$expected_uuid" ] || [ "$uuid" = "$expected_uuid" ]; } \
    && mps_process_context_matches "$pid" "$start" "$uuid" "$pipe_id"
}

resolve_mps_gpu_uuid() {
  local row uuid name
  local candidates=() mps_inventory=()
  mapfile -t mps_inventory < <(
    nvidia-smi --query-gpu=uuid,name --format=csv,noheader,nounits 2>/dev/null || true
  )
  for row in "${mps_inventory[@]}"; do
    uuid="${row%%,*}"
    name="${row#*, }"
    [[ "$name" =~ Thor|GB10 ]] || candidates+=("$uuid")
  done
  if [ -n "${MPS_GPU_UUID:-}" ]; then
    MPS_RESOLVED_GPU_UUID=""
    for uuid in "${candidates[@]}"; do
      [ "$uuid" = "$MPS_GPU_UUID" ] && MPS_RESOLVED_GPU_UUID="$uuid"
    done
  elif [ "${#candidates[@]}" -eq 1 ]; then
    MPS_RESOLVED_GPU_UUID="${candidates[0]}"
  else
    MPS_RESOLVED_GPU_UUID=""
  fi
  if ! [[ "$MPS_RESOLVED_GPU_UUID" =~ ^GPU-[A-Za-z0-9-]+$ ]]; then
    echo "run_app.sh: MPS requires exactly one live non-integrated GPU (or a matching MPS_GPU_UUID)." >&2
    return 1
  fi
}

preflight_mps() {
  local existing tool
  for tool in nvidia-smi nvidia-cuda-mps-control pidof sudo stat awk cat tr sed head \
              readlink install mktemp timeout sleep env grep; do
    command -v "$tool" >/dev/null 2>&1 || {
      echo "run_app.sh: MPS prerequisite is missing: $tool" >&2
      return 1
    }
  done
  sudo -n true >/dev/null 2>&1 || {
    echo "run_app.sh: MPS requires noninteractive sudo." >&2
    return 1
  }
  if ! DETERMINISM_MPS_ENV_PROBE=preserved sudo -n -E env 2>/dev/null \
      | grep -Fxq DETERMINISM_MPS_ENV_PROBE=preserved; then
    echo "run_app.sh: sudo policy does not preserve the requested MPS environment." >&2
    return 1
  fi
  validate_root_directory_chain "$MPS_PIPE_DIR"
  validate_root_directory_chain "$MPS_LOG_DIR"
  resolve_mps_gpu_uuid
  existing=$(pidof nvidia-cuda-mps-control 2>/dev/null || true)
  if [ -z "$existing" ]; then
    if lab_pipe_mps_server_exists; then
      echo "run_app.sh: orphaned MPS server is bound to the lab pipe; recover it manually before launch." >&2
      return 1
    fi
    return 0
  fi
  if owned_mps_context_matches "$MPS_RESOLVED_GPU_UUID"; then
    return 0
  fi
  echo "run_app.sh: an MPS daemon exists but its owner marker, GPU, pipe, or process identity is ambiguous." >&2
  echo "Leaving it untouched; resolve the external MPS owner before launching this benchmark." >&2
  return 1
}

start_mps() {
  local owned_pid start_ticks pipe_identity pipe_owner_mode existing marker_tmp pid cleanup_rc=0
  resolve_mps_gpu_uuid
  ensure_root_directory_chain "$MPS_PIPE_DIR"
  ensure_root_directory_chain "$MPS_LOG_DIR"
  existing=$(pidof nvidia-cuda-mps-control 2>/dev/null || true)
  if [ -n "$existing" ]; then
    if owned_mps_context_matches "$MPS_RESOLVED_GPU_UUID"; then
      echo "reusing determinism-lab MPS daemon pinned to $MPS_RESOLVED_GPU_UUID" >&2
      return 0
    fi
    echo "run_app.sh: refusing to use an MPS daemon with ambiguous ownership or context." >&2
    return 1
  fi
  # With no live control daemon, a marker can only describe a dead process. Remove that stale
  # claim before creating a new one; a live but mismatched process is never modified here.
  sudo -n rm -f "$MPS_OWNER_FILE"
  # Pin the daemon to the GPU BY UUID. Clients inherit the server's device, so getting this
  # wrong is silent and total: a daemon on the Thor iGPU makes every client sm_110, and the
  # sm_120 TRT engine then fails to deserialize with "expecting compute 11.0 got compute 12.0".
  # Do NOT use a bare index here -- nvidia-smi and CUDA number these GPUs differently (the dGPU
  # is nvidia-smi 1 but CUDA 0), which is exactly how this went wrong the first time.
  if ! CUDA_VISIBLE_DEVICES="$MPS_RESOLVED_GPU_UUID" \
      CUDA_MPS_PIPE_DIRECTORY="$MPS_PIPE_DIR" CUDA_MPS_LOG_DIRECTORY="$MPS_LOG_DIR" \
      sudo -n -E nvidia-cuda-mps-control -d >/dev/null 2>&1; then
    echo "run_app.sh: MPS control command failed to start." >&2
    sleep 0.2
    existing=$(pidof nvidia-cuda-mps-control 2>/dev/null || true)
    for pid in $existing; do
      start_ticks=$(mps_start_ticks "$pid")
      [ -n "$start_ticks" ] \
        && terminate_exact_new_mps "$pid" "$start_ticks" "$MPS_RESOLVED_GPU_UUID" \
        || cleanup_rc=1
    done
    [ "$cleanup_rc" -eq 0 ] || echo \
      "run_app.sh: ERROR: failed MPS start left an ambiguous process; quarantine target." >&2
    return 1
  fi
  for _ in $(seq 20); do
    existing=$(pidof nvidia-cuda-mps-control 2>/dev/null || true)
    [ -n "$existing" ] && break
    sleep 0.1
  done
  # Exactly one new control process is required. If the launch produced more, clean only process
  # generations whose executable and full MPS environment prove they came from this invocation.
  set -- $existing
  if [ "$#" -ne 1 ]; then
    echo "run_app.sh: MPS start did not produce exactly one identifiable control daemon." >&2
    for pid in "$@"; do
      start_ticks=$(mps_start_ticks "$pid")
      [ -n "$start_ticks" ] \
        && terminate_exact_new_mps "$pid" "$start_ticks" "$MPS_RESOLVED_GPU_UUID" \
        || cleanup_rc=1
    done
    [ "$cleanup_rc" -eq 0 ] \
      || echo "run_app.sh: at least one ambiguous MPS process was left untouched." >&2
    return 1
  fi
  owned_pid="$1"
  start_ticks=$(mps_start_ticks "$owned_pid")
  pipe_identity=$(sudo -n stat -Lc '%d:%i' "$MPS_PIPE_DIR" 2>/dev/null || true)
  pipe_owner_mode=$(sudo -n stat -Lc '%u:%g:%a' "$MPS_PIPE_DIR" 2>/dev/null || true)
  if [ -z "$start_ticks" ] || [ -z "$pipe_identity" ] || [ "$pipe_owner_mode" != "0:0:755" ] \
      || ! mps_process_context_matches "$owned_pid" "$start_ticks" \
           "$MPS_RESOLVED_GPU_UUID" "$pipe_identity"; then
    echo "run_app.sh: the new MPS process does not match the requested GPU/pipe context; refusing ownership." >&2
    if [ -n "$start_ticks" ] \
        && ! terminate_exact_new_mps "$owned_pid" "$start_ticks" "$MPS_RESOLVED_GPU_UUID"; then
      echo "run_app.sh: ERROR: exact MPS rollback could not be verified; quarantine target." >&2
    fi
    return 1
  fi
  if ! marker_tmp=$(sudo -n mktemp "$MPS_PIPE_DIR/.determinism-lab-owner.tmp.XXXXXX"); then
    terminate_exact_new_mps "$owned_pid" "$start_ticks" "$MPS_RESOLVED_GPU_UUID" || echo \
      "run_app.sh: ERROR: unmarked MPS process survived marker failure; quarantine target." >&2
    return 1
  fi
  if ! printf '%s\n' \
    'schema=determinism-lab/mps-owner/v1' \
    "pid=$owned_pid" \
    "start_ticks=$start_ticks" \
    "gpu_uuid=$MPS_RESOLVED_GPU_UUID" \
    "pipe_dir=$MPS_PIPE_DIR" \
    "log_dir=$MPS_LOG_DIR" \
    "pipe_dev_inode=$pipe_identity" \
    "pipe_owner_mode=$pipe_owner_mode" \
    | sudo -n tee "$marker_tmp" >/dev/null; then
    terminate_exact_new_mps "$owned_pid" "$start_ticks" "$MPS_RESOLVED_GPU_UUID" || echo \
      "run_app.sh: ERROR: unmarked MPS process survived marker failure; quarantine target." >&2
    return 1
  fi
  if ! sudo -n chmod 600 "$marker_tmp" || ! sudo -n mv -f "$marker_tmp" "$MPS_OWNER_FILE"; then
    sudo -n rm -f "$marker_tmp" "$MPS_OWNER_FILE" 2>/dev/null || true
    terminate_exact_new_mps "$owned_pid" "$start_ticks" "$MPS_RESOLVED_GPU_UUID" || echo \
      "run_app.sh: ERROR: unmarked MPS process survived marker failure; quarantine target." >&2
    return 1
  fi
  owned_mps_context_matches "$MPS_RESOLVED_GPU_UUID" || {
    echo "run_app.sh: MPS ownership marker could not be verified; refusing to continue." >&2
    sudo -n rm -f "$MPS_OWNER_FILE" 2>/dev/null || true
    terminate_exact_new_mps "$owned_pid" "$start_ticks" "$MPS_RESOLVED_GPU_UUID" || echo \
      "run_app.sh: ERROR: unmarked MPS process survived marker verification failure; quarantine target." >&2
    return 1
  }
  echo "MPS daemon pinned to $MPS_RESOLVED_GPU_UUID" >&2
}

stop_mps() {
  local owned_pid owned_start active_control_pids server_pid server_start server_parent record
  local -a owned_servers=()
  # Be forceful. A wedged MPS daemon takes DOCKER DOWN WITH IT on this box: containers stick in
  # Created forever and even `docker rm -f` hangs, while dockerd looks active and nvidia-smi
  # answers fine. `echo quit` did NOT clear it; SIGKILL did, immediately.
  #
  # Note pidof, not pgrep: `pgrep -f nvidia-cuda-mps` matches the ssh command line running the
  # check itself, so it always reports a false positive.
  # Never stop a daemon merely because it exists: another workload may own it. start_mps writes
  # this marker only when the lab created the control daemon itself.
  if sudo -n test -L "$MPS_PIPE_DIR" 2>/dev/null; then
    echo "run_app.sh: refusing symlink at the lab MPS directory $MPS_PIPE_DIR" >&2
    return 1
  fi
  sudo -n test -e "$MPS_PIPE_DIR" 2>/dev/null || return 0
  ensure_root_directory_chain "$MPS_PIPE_DIR" || return 1
  if ! sudo -n test -e "$MPS_OWNER_FILE" 2>/dev/null; then
    if lab_pipe_mps_server_exists; then
      echo "run_app.sh: unowned MPS server is bound to the lab pipe; refusing teardown." >&2
      return 1
    fi
    return 0
  fi
  owned_pid=$(read_mps_marker pid)
  owned_start=$(read_mps_marker start_ticks)
  active_control_pids=" $(pidof nvidia-cuda-mps-control 2>/dev/null || true) "
  # A dead recorded PID is an ordinary stale marker. A live PID with mismatched start time,
  # environment, directory identity, or marker permissions may belong to somebody else: never
  # turn that ambiguity into a kill.
  if [[ "$owned_pid" =~ ^[0-9]+$ ]] \
      && { [[ "$active_control_pids" != *" $owned_pid "* ]] \
           || ! sudo -n kill -0 "$owned_pid" 2>/dev/null; }; then
    for server_pid in $(pidof nvidia-cuda-mps-server 2>/dev/null || true); do
      if mps_server_uses_lab_pipe "$server_pid"; then
        echo "run_app.sh: orphaned lab-pipe MPS server exists; retaining marker." >&2
        return 1
      fi
    done
    sudo -n rm -f "$MPS_OWNER_FILE"
    return 0
  fi
  if ! owned_mps_context_matches; then
    if [ -z "${active_control_pids// }" ]; then
      if lab_pipe_mps_server_exists; then
        echo "run_app.sh: corrupt/stale marker accompanies a live lab-pipe MPS server." >&2
        return 1
      fi
      sudo -n rm -f "$MPS_OWNER_FILE"
      return 0
    fi
    echo "run_app.sh: refusing to stop MPS: the live daemon no longer matches determinism-lab ownership." >&2
    return 1
  fi
  for server_pid in $(pidof nvidia-cuda-mps-server 2>/dev/null || true); do
    server_start=$(mps_start_ticks "$server_pid")
    server_parent=$(sudo -n awk '{print $4}' "/proc/$server_pid/stat" 2>/dev/null || true)
    if [ "$server_parent" = "$owned_pid" ] \
        && mps_process_generation_matches "$server_pid" "$server_start" \
             nvidia-cuda-mps-server; then
      owned_servers+=("$server_pid:$server_start")
    fi
  done
  echo quit | sudo -n env CUDA_MPS_PIPE_DIRECTORY="$MPS_PIPE_DIR" \
    timeout 10 nvidia-cuda-mps-control >/dev/null 2>&1 || true
  sleep 1
  # Only the control PID we recorded is safe to target. The quit request normally removes its
  # server too; an unrelated MPS server must never be swept up by a global pidof/kill loop.
  if sudo -n kill -0 "$owned_pid" 2>/dev/null \
      && [ "$(mps_start_ticks "$owned_pid")" = "$owned_start" ]; then
    sudo -n kill -9 "$owned_pid" 2>/dev/null || true
  fi
  sleep 1
  if sudo -n kill -0 "$owned_pid" 2>/dev/null \
      && [ "$(mps_start_ticks "$owned_pid")" = "$owned_start" ]; then
    echo "run_app.sh: verified lab-owned MPS process survived stop; retaining its owner marker." >&2
    return 1
  fi
  for record in "${owned_servers[@]}"; do
    server_pid=${record%%:*}; server_start=${record#*:}
    if mps_process_generation_matches "$server_pid" "$server_start" \
        nvidia-cuda-mps-server; then
      sudo -n kill -9 "$server_pid" 2>/dev/null || true
    fi
  done
  sleep 0.5
  for record in "${owned_servers[@]}"; do
    server_pid=${record%%:*}; server_start=${record#*:}
    if mps_process_generation_matches "$server_pid" "$server_start" \
        nvidia-cuda-mps-server; then
      echo "run_app.sh: verified lab-owned MPS server survived stop; retaining marker." >&2
      return 1
    fi
  done
  for server_pid in $(pidof nvidia-cuda-mps-server 2>/dev/null || true); do
    if mps_server_uses_lab_pipe "$server_pid"; then
      echo "run_app.sh: a lab-pipe MPS server appeared during stop; retaining marker." >&2
      return 1
    fi
  done
  sudo -n rm -f "$MPS_OWNER_FILE"
}

stop_app() {
  # Always tear down BOTH topologies: the user can switch between them, and a leftover
  # container from the other one would hold the camera / the RoCE queue pair.
  # Teardown commands are best-effort because an already-absent unit/container is normal. The
  # postcondition is not best-effort: builds call this function to establish exclusive ownership
  # of the application files and GPU, so an active unit, residual container, or unverifiable
  # daemon state must fail closed.
  local u active containers residual=0 load environment label
  for u in "$UNIT" "$UNIT_CRIT" "$UNIT_AI" "$UNIT_CAM" "$UNIT_DEPTH" $LEGACY_UNITS; do
    load=$(sudo -n systemctl show "$u" -p LoadState --value 2>/dev/null || true)
    case "$load" in
      not-found) ;;
      loaded)
        environment=$(sudo -n systemctl show "$u" -p Environment --value 2>/dev/null || true)
        if [[ " $environment " != *" DETERMINISM_LAB_OWNER=$OWNER_MARKER "* ]]; then
          if [ "$APPROVE_UNMARKED_TAKEOVER" != "1" ]; then
            echo "run_app.sh: refusing to stop unowned/unmarked systemd unit $u." >&2
            echo "Obtain the device owner's approval, then repeat once with --approve-unmarked-takeover." >&2
            residual=1
            continue
          fi
          echo "run_app.sh: explicit takeover approval accepted for unmarked unit $u." >&2
        fi
        timeout 20 sudo -n systemctl stop "$u" 2>/dev/null || true
        timeout 10 sudo -n systemctl reset-failed "$u" 2>/dev/null || true
        ;;
      *)
        echo "run_app.sh: cannot establish ownership of systemd unit $u (LoadState=${load:-empty})." >&2
        residual=1
        ;;
    esac

  done
  # Prove every client unit is down before removing its owned container. MPS is stopped only after
  # both postconditions hold, so no surviving client can race a new server into existence while
  # stop_mps inventories the owned control daemon's children.
  for u in "$UNIT" "$UNIT_CRIT" "$UNIT_AI" "$UNIT_CAM" "$UNIT_DEPTH" $LEGACY_UNITS; do
    load=$(sudo -n systemctl show "$u" -p LoadState --value 2>/dev/null || true)
    [ "$load" = not-found ] && continue
    active=$(sudo -n systemctl show "$u" -p ActiveState --value 2>/dev/null || true)
    case "$active" in inactive|failed) ;; *) residual=1 ;; esac
  done
  if [ "$residual" -ne 0 ]; then
    echo "run_app.sh: unit stop/ownership precondition failed before MPS teardown." >&2
    return 1
  fi
  for u in "$UNIT" "$UNIT_CRIT" "$UNIT_AI" "$UNIT_CAM" "$UNIT_DEPTH" $LEGACY_UNITS; do
    if ! containers=$(docker container ls -a --filter "name=^/${u}$" \
        --format '{{.Names}}' 2>/dev/null); then
      echo "run_app.sh: cannot enumerate Docker container $u for ownership." >&2
      residual=1
    elif [ -n "$containers" ]; then
      label=$(docker container inspect -f \
        '{{ index .Config.Labels "io.determinism-lab.owner" }}' "$u" 2>/dev/null || true)
      if [ "$label" != "$OWNER_MARKER" ] && [ "$APPROVE_UNMARKED_TAKEOVER" != "1" ]; then
        echo "run_app.sh: refusing to remove unowned/unmarked Docker container $u." >&2
        residual=1
      else
        timeout 20 docker rm -f "$u" 2>/dev/null || true
      fi
    fi
  done
  for u in "$UNIT" "$UNIT_CRIT" "$UNIT_AI" "$UNIT_CAM" "$UNIT_DEPTH" $LEGACY_UNITS; do
    load=$(sudo -n systemctl show "$u" -p LoadState --value 2>/dev/null || true)
    if [ "$load" = not-found ]; then
      active=inactive
    elif ! active=$(sudo -n systemctl show "$u" -p ActiveState --value 2>/dev/null); then
      echo "run_app.sh: cannot verify systemd state for managed unit $u after stop." >&2
      residual=1
    else
      case "$active" in
        active|activating|deactivating|reloading)
          echo "run_app.sh: managed unit $u is still ${active} after stop." >&2
          residual=1
          ;;
        inactive|failed) ;;
        *)
          echo "run_app.sh: managed unit $u has unverifiable state '${active:-empty}' after stop." >&2
          residual=1
          ;;
      esac
    fi
    if ! containers=$(docker container ls -a --filter "name=^/${u}$" \
        --format '{{.Names}}' 2>/dev/null); then
      echo "run_app.sh: cannot verify Docker state for managed container $u after stop." >&2
      residual=1
    elif [ -n "$containers" ]; then
      echo "run_app.sh: managed container $u still exists after stop." >&2
      residual=1
    fi
  done
  if [ "$residual" -ne 0 ]; then
    echo "run_app.sh: application stop postcondition failed; refusing subsequent mutation." >&2
    return 1
  fi
  stop_mps || return 1
}

set_graphical_desktop() {
  local want="$1" observed expected
  if [ "$want" = 1 ]; then expected=active; else expected=inactive; fi
  if [ -z "$DISPLAY_MANAGER_UNIT" ]; then
    # No display manager: this host has no desktop to stage and none to restore, which satisfies an
    # OFF run and leaves an ON run nothing to do.  Report it rather than failing every run here.
    printf 'graphics_state=%s\ngraphics_display_manager=%s\n' inactive none
    return 0
  fi
  observed=$(systemctl is-active "$DISPLAY_MANAGER_UNIT" 2>/dev/null || true)
  # Transition only when the host is not already in the requested state.  The default ON run must
  # not touch a desktop that is already up: that is host state the colleague is currently using.
  if [ "$observed" != "$expected" ]; then
    if [ "$want" = 1 ]; then
      sudo -n systemctl start "$DISPLAY_MANAGER_UNIT"
    else
      sudo -n systemctl stop "$DISPLAY_MANAGER_UNIT"
    fi
    observed=$(systemctl is-active "$DISPLAY_MANAGER_UNIT" 2>/dev/null || true)
  fi
  printf 'graphics_state=%s\ngraphics_display_manager=%s\n' "$observed" "$DISPLAY_MANAGER_UNIT"
  [ "$observed" = "$expected" ] || {
    echo "run_app.sh: graphical desktop transition failed (unit=$DISPLAY_MANAGER_UNIT wanted=$expected observed=${observed:-unknown})." >&2
    return 1
  }
}

restore_graphical_desktop() {
  # Recovery is intentionally called on every terminal path, because an OFF run may have failed
  # before its transient unit (and ExecStopPost) existed. A host whose desktop is already up is
  # left alone by the state guard in set_graphical_desktop.
  set_graphical_desktop 1
}

preflight_clock_service() {
  local state fragment environment exec_start unit_mode executable_mode dropins
  local manifest modes expected_hash deployed_hash installed_hash expected_count content_identity
  state=$(systemctl is-enabled determinism-clocks.service 2>/dev/null || true)
  case "$state" in
    not-found|"") CLOCK_SERVICE_STATE=not-found; return 0 ;;
    disabled|masked)
      if systemctl is-active --quiet determinism-clocks.service 2>/dev/null; then
        echo "run_app.sh: clock service is active but $state; refusing stale/foreign state." >&2
        return 1
      fi
      CLOCK_SERVICE_STATE="$state"; return 0
      ;;
    enabled|enabled-runtime) ;;
    *) echo "run_app.sh: unexpected clock-service state: $state" >&2; return 1 ;;
  esac
  fragment=$(systemctl show determinism-clocks.service -p FragmentPath --value 2>/dev/null || true)
  environment=$(systemctl show determinism-clocks.service -p Environment --value 2>/dev/null || true)
  exec_start=$(systemctl show determinism-clocks.service -p ExecStart --value 2>/dev/null || true)
  dropins=$(systemctl show determinism-clocks.service -p DropInPaths --value 2>/dev/null || true)
  [ "$fragment" = /etc/systemd/system/determinism-clocks.service ] \
    && [[ " $environment " = *" DETERMINISM_LAB_OWNER=$OWNER_MARKER "* ]] \
    && [[ "$exec_start" = *"/usr/local/libexec/determinism-lab/lock_gpu_clocks.sh"* ]] \
    && [ -z "$dropins" ] \
    || { echo "run_app.sh: refusing unowned or unexpected determinism-clocks.service." >&2; return 1; }
  sudo -n test ! -L "$fragment" \
    && sudo -n test ! -L /usr/local/libexec/determinism-lab/lock_gpu_clocks.sh \
    || { echo "run_app.sh: refusing symlinked clock service generation." >&2; return 1; }
  unit_mode=$(sudo -n stat -Lc '%u:%g:%a' "$fragment" 2>/dev/null || true)
  executable_mode=$(sudo -n stat -Lc '%u:%g:%a' \
    /usr/local/libexec/determinism-lab/lock_gpu_clocks.sh 2>/dev/null || true)
  [ "$unit_mode" = 0:0:644 ] && [ "$executable_mode" = 0:0:755 ] || {
    echo "run_app.sh: clock service files have unsafe ownership or modes." >&2; return 1;
  }
  [[ "${EXPECTED_CLOCK_BACKEND:-}" =~ ^(nvidia-smi|devfreq)$ ]] \
    && [[ "${EXPECTED_CLOCK_INDEX:-}" =~ ^([0-9]|[12][0-9]|3[01])$ ]] \
    && [[ "${EXPECTED_CLOCK_UUID:-}" =~ ^GPU-[A-Za-z0-9-]{8,128}$ ]] \
    && [[ "${EXPECTED_CLOCK_PROFILE:-}" =~ ^[a-z0-9][a-z0-9-]{0,79}$ ]] \
    && [[ "${EXPECTED_CLOCK_SM_MHZ:-}" =~ ^[0-9]{1,5}$ ]] \
    && [[ "${EXPECTED_CLOCK_MEM_MHZ:-}" =~ ^(-|[0-9]{1,6})$ ]] || {
      echo "run_app.sh: enabled clock service requires the onboarded measurement-GPU attestation." >&2
      return 1
    }
  grep -Fxq 'ExecStart=/usr/local/libexec/determinism-lab/lock_gpu_clocks.sh' "$fragment" \
    && [ "$(grep -c '^ExecStart=' "$fragment")" = 1 ] || {
      echo "run_app.sh: clock unit does not contain the exact reviewed ExecStart." >&2; return 1;
    }
  manifest="$HOME_DIR/.labctl-manifest.sha256"
  modes="$HOME_DIR/.labctl-modes"
  sudo -n test ! -L "$manifest" && sudo -n test ! -L "$modes" \
    && sudo -n test ! -L "$HOME_DIR/scripts/lock_gpu_clocks.sh" \
    && [ -f "$manifest" ] && [ -f "$modes" ] \
    && [ -f "$HOME_DIR/scripts/lock_gpu_clocks.sh" ] || {
      echo "run_app.sh: deployed clock-helper manifest inputs are missing or symlinked." >&2
      return 1
    }
  (cd "$HOME_DIR" && sha256sum -c .labctl-manifest.sha256 >/dev/null) || {
    echo "run_app.sh: deployed source no longer matches its checksummed manifest." >&2; return 1;
  }
  content_identity=$(awk -F '  ' '
      NR == FNR { modes[$2] = $1; next }
      ($2 in modes) { print modes[$2] "  " $1 "  " $2 }
    ' "$modes" "$manifest" | sha256sum | awk '{print $1}')
  [[ "${CONTENT_MANIFEST_SHA256:-}" =~ ^[0-9a-fA-F]{64}$ ]] \
    && [ "$content_identity" = "$CONTENT_MANIFEST_SHA256" ] \
    && { [ -z "${EXPECTED_CONTENT_MANIFEST_SHA256:-}" ] \
         || [ "$content_identity" = "$EXPECTED_CONTENT_MANIFEST_SHA256" ]; } || {
      echo "run_app.sh: deployed content identity does not match the reviewed launch identity." >&2
      return 1
    }
  expected_count=$(awk -F '  ' '$2 == "scripts/lock_gpu_clocks.sh" {count += 1} END {print count + 0}' \
    "$manifest")
  expected_hash=$(awk -F '  ' '$2 == "scripts/lock_gpu_clocks.sh" {print $1}' "$manifest")
  deployed_hash=$(sha256sum "$HOME_DIR/scripts/lock_gpu_clocks.sh" | awk '{print $1}')
  installed_hash=$(sudo -n sha256sum \
    /usr/local/libexec/determinism-lab/lock_gpu_clocks.sh | awk '{print $1}')
  [ "$expected_count" = 1 ] && [[ "$expected_hash" =~ ^[0-9a-f]{64}$ ]] \
    && [ "$deployed_hash" = "$expected_hash" ] && [ "$installed_hash" = "$expected_hash" ] || {
      echo "run_app.sh: installed clock helper does not match this deployed manifest; rerun setup." >&2
      return 1
    }
  CLOCK_SERVICE_STATE="$state"
}

verify_unit_started() {
  # systemd-run only confirms that it queued `docker run`; malformed app arguments can still make
  # the container exit a few milliseconds later. Give fast failures time to surface, then require
  # either a running container/unit or a clean finite-run completion.
  local unit="$1" state result status
  sleep 2
  if [ "$(docker inspect -f '{{.State.Running}}' "$unit" 2>/dev/null || true)" = "true" ]; then
    return 0
  fi
  state=$(sudo -n systemctl show "$unit" -p ActiveState --value 2>/dev/null || true)
  result=$(sudo -n systemctl show "$unit" -p Result --value 2>/dev/null || true)
  status=$(sudo -n systemctl show "$unit" -p ExecMainStatus --value 2>/dev/null || true)
  case "$state:$result:$status" in
    active:*|activating:*|inactive:success:0) return 0 ;;
  esac
  echo "run_app.sh: unit $unit failed to stay up (state=${state:-unknown}, result=${result:-unknown}, status=${status:-unknown})." >&2
  [ -s "$APP_LOG" ] && tail -n 80 "$APP_LOG" >&2 || true
  return 1
}

launch_after_loopback_port() {
  # Run the wait inside the transient service rather than an untracked background subshell. A
  # stop now kills the waiter and its eventual docker client as one cgroup, and a requested role
  # that fails immediately is visible through the unit state/log and fails this launcher call.
  local unit="$1" port="$2" tries="$3" arg
  shift 3
  # The waiter reads its port from the unit environment so the command line is correct under both
  # service-manager behaviours: with --expand-environment=no bash expands ${WAITER_PORT} from that
  # same environment, and without the option systemd substitutes the identical value before bash
  # starts. Positional parameters are never expanded by systemd, so the role command survives
  # either way; a literal $ in that command would not, which is refused below.
  if [ "${#SYSTEMD_RUN_NO_EXPAND[@]}" -eq 0 ]; then
    for arg in "$@"; do
      case "$arg" in
        *'$'*)
          echo "run_app.sh: this systemd cannot pass a role argument containing '\$' without expanding it; systemd 254 or newer is required for such a command." >&2
          return 1
          ;;
      esac
    done
  fi
  sudo -n systemd-run "${SYSTEMD_RUN_NO_EXPAND[@]}" --unit="$unit" \
    --setenv="WAITER_PORT=$port" \
    "${SYSTEMD_LIFETIME_ARGS[@]}" "${LOG_PROPS[@]}" \
    "${SYSTEMD_OWNER_PROPS[@]}" \
    /bin/bash -c '
set -Eeuo pipefail
for ((attempt = 0; attempt < $1; attempt += 1)); do
  if (exec 3<>"/dev/tcp/127.0.0.1/${WAITER_PORT}") 2>/dev/null; then
    exec 3>&-
    shift
    exec "$@"
  fi
  sleep 1
done
echo "run_app.sh: timed out waiting for a loopback producer on port ${WAITER_PORT}" >&2
exit 1
' determinism-lab-role-waiter "$tries" "$@"
}

cleanup_failed_launch() {
  local rc=$? cleanup_rc=0
  # ERR does not run for every explicit `exit`, while EXIT does.  Clear both first so the
  # cleanup's own commands and final exit cannot recursively re-enter this handler.
  trap - ERR EXIT
  echo "run_app.sh: launch failed; removing all application units and lab-owned MPS state." >&2
  stop_app || cleanup_rc=$?
  restore_graphical_desktop || cleanup_rc=$?
  if [ "$cleanup_rc" -ne 0 ]; then
    echo "run_app.sh: launch cleanup was incomplete (cleanup rc=$cleanup_rc); preserving original failure rc=$rc." >&2
  fi
  exit "$rc"
}

acquire_lifecycle_lock() {
  local resolved_home resolved_target lock identity owner_mode mode
  for lock_tool in flock stat id; do
    command -v "$lock_tool" >/dev/null 2>&1 || {
      echo "run_app.sh: lifecycle lock prerequisite is missing: $lock_tool" >&2
      return 1
    }
  done
  resolved_home=$(cd -P -- "$HOME" && pwd) || return 1
  [ ! -L "$HOME_DIR" ] && [ -d "$HOME_DIR" ] || {
    echo "run_app.sh: deployment root is missing or symlinked: $HOME_DIR" >&2; return 1;
  }
  resolved_target=$(cd -P -- "$HOME_DIR" && pwd) || return 1
  [ "$resolved_target" = "$resolved_home/determinism-lab" ] || {
    echo "run_app.sh: deployment root escapes the canonical target home" >&2; return 1;
  }
  owner_mode=$(stat -Lc '%u:%a' "$HOME_DIR" 2>/dev/null || true)
  mode="${owner_mode#*:}"
  [ "${owner_mode%%:*}" = "$(id -u)" ] && [[ "$mode" =~ ^[0-7]*[0145][0145]$ ]] || {
    echo "run_app.sh: deployment root has unsafe ownership or permissions ($owner_mode)" >&2
    return 1
  }
  lock="$HOME_DIR/.labctl-operation.lock"
  [ ! -L "$lock" ] || { echo "run_app.sh: refusing symlink lifecycle lock" >&2; return 1; }
  if [ ! -e "$lock" ]; then
    (set -o noclobber; : > "$lock") 2>/dev/null || true
    chmod 0600 "$lock" 2>/dev/null || true
  fi
  [ -f "$lock" ] && [ ! -L "$lock" ] \
    && [ "$(stat -Lc '%u:%a' "$lock" 2>/dev/null || true)" = "$(id -u):600" ] || {
      echo "run_app.sh: lifecycle lock is not a user-owned 0600 regular file" >&2; return 1;
    }
  identity=$(stat -c '%d:%i' "$lock")
  if [ "${DETERMINISM_LIFECYCLE_LOCK_FD:-}" = 9 ] \
      && [ "$(stat -Lc '%d:%i' /proc/$$/fd/9 2>/dev/null || true)" = "$identity" ]; then
    # with_target_lock.sh deliberately passes the same open file description. Reapplying flock
    # is safe and also acquires the lock if a caller merely opened, but did not lock, fd 9.
    flock -n 9 || {
      echo "run_app.sh: inherited lifecycle descriptor is not lockable" >&2; return 1;
    }
    exec 8>&9
  else
    exec 8<>"$lock"
  fi
  [ "$(stat -Lc '%d:%i' /proc/$$/fd/8 2>/dev/null || true)" = "$identity" ] || {
    echo "run_app.sh: lifecycle lock inode changed while opening it" >&2; return 1;
  }
  flock -w 10 8 || {
    echo "run_app.sh: another agent/controller owns the target lifecycle lock" >&2; return 1;
  }
  [ "$(stat -c '%d:%i' "$lock" 2>/dev/null || true)" = "$identity" ] || {
    echo "run_app.sh: lifecycle lock pathname changed while acquiring it" >&2; return 1;
  }
  printf 'pid=%s action=%s\n' "$$" "$ACTION" >&8
}

acquire_lifecycle_lock

case "$ACTION" in
  stop)
    stop_rc=0
    stop_app || { app_rc=$?; [ "$stop_rc" -ne 0 ] || stop_rc=$app_rc; }
    restore_graphical_desktop || { app_rc=$?; [ "$stop_rc" -ne 0 ] || stop_rc=$app_rc; }
    if [ "$stop_rc" -ne 0 ]; then
      echo "run_app.sh: stop was incomplete (rc=$stop_rc)." >&2
      exit "$stop_rc"
    fi
    [ -z "${SMOKE_MARKER:-}" ] || rm -f "$SMOKE_MARKER"
    echo "stopped"
    ;;
  start|restart)
    # Resolve requested optional roles before touching the currently running application. All
    # preflight failures below therefore leave the previous run intact.
    WANT_LOAD=""; WANT_CAM=""; WANT_DEPTH=""
    for a in "$@"; do
      [ "$a" = "--load" ]        && WANT_LOAD=1
      [ "$a" = "--show-camera" ] && WANT_CAM=1
      [ "$a" = "--show-depth" ]  && WANT_DEPTH=1
    done
    if [ -n "$WANT_DEPTH" ] && [ -z "$WANT_LOAD" ]; then
      echo "run_app.sh: --show-depth requires --load; leaving the current run untouched." >&2
      exit 2
    fi
    # Detect an incompatible/external MPS daemon before disturbing a healthy current run. The
    # daemon itself is only started after stop_app, immediately before the new CUDA contexts.
    [ "$MPS_REQUESTED" = "0" ] || preflight_mps

    IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$IMAGE")
    [ -n "$IMAGE_ID" ] || { echo "run_app.sh: could not resolve image ID for $IMAGE" >&2; exit 2; }
    if [ -n "${EXPECTED_IMAGE_ID:-}" ] && [ "$IMAGE_ID" != "$EXPECTED_IMAGE_ID" ]; then
      echo "run_app.sh: selected image does not match onboarded immutable image identity; leaving current run untouched." >&2
      exit 2
    fi
    # Launch by immutable image ID so a concurrent tag update cannot make the recorded ID a lie.
    RUN_IMAGE="$IMAGE_ID"
    if [ -n "$DISTRIBUTED" ]; then
      BINARY_HOST="$HOME_DIR/build/apps/critical_path_distributed/critical_path_distributed"
      test -x "$BINARY_HOST" || {
        echo "run_app.sh: distributed binary is missing or not executable; build it before restart." >&2
        exit 2
      }
    else
      BINARY_HOST="$HOME_DIR/build/apps/critical_path/critical_path"
      test -x "$BINARY_HOST" || {
        echo "run_app.sh: critical_path binary is missing or not executable; build it before restart." >&2
        exit 2
      }
    fi
    BINARY_SHA256=$(sha256sum "$BINARY_HOST" | awk '{print $1}')
    [[ "$BINARY_SHA256" =~ ^[0-9a-fA-F]{64}$ ]] || {
      echo "run_app.sh: failed to compute a valid SHA-256 for $BINARY_HOST" >&2
      exit 2
    }
    if [ -n "${EXPECTED_BINARY_SHA256:-}" ] \
       && [ "$BINARY_SHA256" != "$EXPECTED_BINARY_SHA256" ]; then
      echo "run_app.sh: application binary does not match current readiness; leaving current run untouched." >&2
      exit 2
    fi
    # Deployment is intentionally not a Git checkout. labctl stages this envelope alongside the
    # files and verifies it before the atomic swap; consume that exact source-of-truth instead of
    # guessing from an absent .git directory. Environment values remain an explicit escape hatch
    # for an isolated/manual deployment.
    PROVENANCE_FILE="${SOURCE_PROVENANCE_FILE:-$HOME_DIR/.labctl-source-provenance}"
    if [ -r "$PROVENANCE_FILE" ]; then
      [ -n "${GIT_REVISION:-}" ] || \
        GIT_REVISION=$(sed -n 's/^GIT_REVISION=\([0-9a-fA-F]\{40\}\)$/\1/p' \
          "$PROVENANCE_FILE" | head -1)
      [ -n "${GIT_DIRTY:-}" ] || \
        GIT_DIRTY=$(sed -n 's/^GIT_DIRTY=\([01]\)$/\1/p' "$PROVENANCE_FILE" | head -1)
      [ -n "${CONTENT_MANIFEST_SHA256:-}" ] || \
        CONTENT_MANIFEST_SHA256=$(sed -n \
          's/^CONTENT_MANIFEST_SHA256=\([0-9a-fA-F]\{64\}\)$/\1/p' \
          "$PROVENANCE_FILE" | head -1)
    fi
    [[ "${GIT_REVISION:-}" =~ ^[0-9a-fA-F]{40}$ ]] || {
      echo "run_app.sh: verified 40-hex GIT_REVISION is missing from $PROVENANCE_FILE" >&2
      exit 2
    }
    [[ "${GIT_DIRTY:-}" =~ ^[01]$ ]] || {
      echo "run_app.sh: verified GIT_DIRTY=0|1 is missing from $PROVENANCE_FILE" >&2
      exit 2
    }
    [[ "${CONTENT_MANIFEST_SHA256:-}" =~ ^[0-9a-fA-F]{64}$ ]] || {
      echo "run_app.sh: verified CONTENT_MANIFEST_SHA256 is missing from $PROVENANCE_FILE" >&2
      exit 2
    }
    if [ -n "${EXPECTED_CONTENT_MANIFEST_SHA256:-}" ] \
       && [ "$CONTENT_MANIFEST_SHA256" != "$EXPECTED_CONTENT_MANIFEST_SHA256" ]; then
      echo "run_app.sh: deployment manifest does not match current readiness; leaving current run untouched." >&2
      exit 2
    fi
    if [ -n "${EXPECTED_GIT_REVISION:-}" ] && [ "$GIT_REVISION" != "$EXPECTED_GIT_REVISION" ]; then
      echo "run_app.sh: deployment revision does not match current readiness; leaving current run untouched." >&2
      exit 2
    fi
    if [ -n "${EXPECTED_GIT_DIRTY:-}" ] && [ "$GIT_DIRTY" != "$EXPECTED_GIT_DIRTY" ]; then
      echo "run_app.sh: deployment dirty state does not match current readiness; leaving current run untouched." >&2
      exit 2
    fi
    # Record model identity independently from the engine path. An arbitrary filename is not a
    # scientific identity, and both approved models can be built for every target architecture.
    # The catalog default is BASE. A caller overriding ENGINE must also identify the model, so a
    # renamed SMALL plan can never be silently recorded as BASE.
    EFFECTIVE_AI_MODEL=""
    if [ -n "$WANT_LOAD" ]; then
      # Engine architecture is a property of the live GPU, not of the capture source. The old
      # V4L2=>gb10 / everything-else=>dgpu shortcut silently chose a T7000 plan for T5000 HSB or
      # synthetic runs and a GB10 plan for Spark only when it happened to use V4L2. Field callers
      # already resolve a catalogued engine; direct callers must be equally explicit.
      if [ -z "${ENGINE:-}" ] || [ -z "${AI_MODEL:-}" ]; then
        echo "run_app.sh: --load requires explicit ENGINE and AI_MODEL=DA3-SMALL|DA3-BASE from the platform profile." >&2
        exit 2
      fi
      EFFECTIVE_AI_MODEL="$AI_MODEL"
      case "$EFFECTIVE_AI_MODEL" in
        DA3-SMALL|DA3-BASE) ;;
        *)
          echo "run_app.sh: unknown AI_MODEL='$EFFECTIVE_AI_MODEL' (expected DA3-SMALL | DA3-BASE)." >&2
          exit 2
          ;;
      esac
    fi
    EFFECTIVE_ENGINE="${ENGINE:-}"
    if [ -n "$WANT_LOAD" ]; then
      if [[ "$EFFECTIVE_ENGINE" == /work/* ]]; then
        engine_host_path="$HOME_DIR/${EFFECTIVE_ENGINE#/work/}"
        test -r "$engine_host_path" || {
          echo "run_app.sh: requested AI engine is missing: $EFFECTIVE_ENGINE" >&2
          exit 2
        }
        ENGINE_SHA256=$(sha256sum "$engine_host_path" | awk '{print $1}')
      else
        docker run --rm -v "$HOME_DIR":/work "$RUN_IMAGE" test -r "$EFFECTIVE_ENGINE" || {
          echo "run_app.sh: requested AI engine is not readable in the image: $EFFECTIVE_ENGINE" >&2
          exit 2
        }
        ENGINE_SHA256=$(docker run --rm -v "$HOME_DIR":/work "$RUN_IMAGE" \
          sha256sum "$EFFECTIVE_ENGINE" | awk '{print $1}')
      fi
      [[ "$ENGINE_SHA256" =~ ^[0-9a-fA-F]{64}$ ]] || {
        echo "run_app.sh: failed to compute a valid SHA-256 for $EFFECTIVE_ENGINE" >&2
        exit 2
      }
      if [ -n "${EXPECTED_ENGINE_SHA256:-}" ] \
         && [ "$ENGINE_SHA256" != "$EXPECTED_ENGINE_SHA256" ]; then
        echo "run_app.sh: AI engine does not match current readiness; leaving current run untouched." >&2
        exit 2
      fi
    fi

    # Viewer capability is part of the requested graph, not an optional cosmetic afterthought.
    # Resolve it before stopping the current run so a headless or misconfigured target fails
    # closed instead of silently recording show_camera/show_depth=false (or killing a healthy run
    # and discovering the problem only when Holoviz starts).
    if [ -n "$WANT_CAM" ] || [ -n "$WANT_DEPTH" ]; then
      VIZ_DISPLAY="${VIZ_DISPLAY:-}"
      if [ -z "$VIZ_DISPLAY" ]; then
        for sock in /tmp/.X11-unix/X0 /tmp/.X11-unix/X*; do
          [ -S "$sock" ] || continue
          VIZ_DISPLAY=":${sock##*/X}"
          break
        done
      fi
      viz_number="${VIZ_DISPLAY#:}"
      viz_number="${viz_number%%.*}"
      if [ -z "$VIZ_DISPLAY" ] || ! [ -S "/tmp/.X11-unix/X${viz_number}" ]; then
        echo "run_app.sh: a viewer was requested but no local X display is available." >&2
        exit 2
      fi
      VIZ_XAUTH="${VIZ_XAUTH:-}"
      if [ -z "$VIZ_XAUTH" ]; then
        for xpid in $(pgrep -x Xorg 2>/dev/null); do
          VIZ_XAUTH=$(tr '\0' '\n' < "/proc/$xpid/cmdline" 2>/dev/null \
                      | awk 'prev=="-auth"{print; exit} {prev=$0}')
          [ -n "$VIZ_XAUTH" ] && break
        done
      fi
      [ -n "$VIZ_XAUTH" ] || VIZ_XAUTH="/run/user/$UID/gdm/Xauthority"
      # GDM's seat Xorg runs as the private system user (for example uid 126 on DGX Spark), so its
      # runtime directory correctly rejects the SSH user's direct traversal.  Docker and the
      # xhost call below use the privileged path; validate through that same path rather than
      # incorrectly rejecting a real authority file with an unprivileged `test -f`.
      if ! sudo -n test -f "$VIZ_XAUTH" || ! sudo -n test -r "$VIZ_XAUTH"; then
        echo "run_app.sh: a viewer was requested but Xauthority is unavailable at $VIZ_XAUTH." >&2
        exit 2
      fi
      if ! DISPLAY="$VIZ_DISPLAY" XAUTHORITY="$VIZ_XAUTH" \
           sudo -n -E xhost >/dev/null 2>&1; then
        echo "run_app.sh: a viewer was requested but Xauthority cannot authenticate display $VIZ_DISPLAY." >&2
        exit 2
      fi
    fi

    # When either Holoviz viz flag is passed (--show-camera / --show-depth), the container
    # must present Vulkan on the host's X server, so add the X11 display mounts/env and let
    # the container's root user connect. Otherwise run headless as before.
    # Per-source app flags: HSB uses the IMX274 test-pattern flag; V4L2 uses the webcam knobs;
    # sim uses neither and takes its own two dials.
    if [ "$SOURCE" = "sim" ]; then
      # No --pattern, no --hololink, no --video-*: there is no sensor, no bridge and no camera.
      APP_FLAGS=(--source sim --sim-transport "$SIM_TRANSPORT" --sim-width "$SIM_WIDTH" \
                 --sim-height "$SIM_HEIGHT" --sim-fps "$SIM_FPS" --sim-port "$SIM_PORT")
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
                 --v4l2-endpoint-fingerprint-sha256 "$V4L2_ENDPOINT_FINGERPRINT_SHA256")
    else
      # HSB hardware settings only. The GPU-architecture-specific engine is appended below only
      # when load is requested and after the caller supplied an explicit platform profile.
      APP_FLAGS=(--pattern "$PATTERN" --hololink "$HOLOLINK_IP"
                 --expander-configuration "$EXPANDER")
      # IMX274 image controls. HSB branch only -- there is no sensor to configure on the webcam or
      # synthetic paths. Passed ONLY when set, so a device that has not been rebuilt is never
      # handed a flag its binary does not know (that failure mode cost a run: the app prints its
      # usage and exits 1, which looks nothing like "your launcher is newer than your build").
      [ -n "$EXPOSURE" ]     && APP_FLAGS+=(--exposure "$EXPOSURE")
      [ -n "$ANALOG_GAIN" ]  && APP_FLAGS+=(--analog-gain "$ANALOG_GAIN")
      [ -n "$DIGITAL_GAIN" ] && APP_FLAGS+=(--digital-gain "$DIGITAL_GAIN")
    fi
    [ -z "$WANT_LOAD" ] || APP_FLAGS+=(--engine "$EFFECTIVE_ENGINE")

    if [ -n "${STATIC_ENGINE:-}" ]; then
      APP_FLAGS+=(--static-engine)
      # A fixed-shape engine accepts exactly the resolution it was built at. The default fixed
      # profile is 518; STATIC_ENGINE_SIZE makes a different pinned profile explicit.
      fixed_size="${STATIC_ENGINE_SIZE:-518}"
      [ "${AI_SIZE:-$fixed_size}" != "$fixed_size" ] && \
        echo "note: STATIC_ENGINE set; using fixed engine size $fixed_size instead of AI_SIZE=$AI_SIZE." >&2
      AI_SIZE="$fixed_size"
    fi
    APP_FLAGS+=(--device-uuid "$DEVICE_UUID")
    APP_FLAGS+=(--image-id "$IMAGE_ID")
    APP_FLAGS+=(--git-revision "$GIT_REVISION")
    APP_FLAGS+=(--git-dirty "$GIT_DIRTY")
    APP_FLAGS+=(--deployment-manifest-sha256 "$CONTENT_MANIFEST_SHA256")
    APP_FLAGS+=(--binary-sha256 "$BINARY_SHA256")
    # MPS is a launcher-owned host service. The daemon identity is verified before mutation and
    # its control pipe is verified again by native code before graph construction; preserve both
    # the requested and effective state explicitly in every run sidecar.
    APP_FLAGS+=(--cuda-mps-requested "$MPS_REQUESTED"
               --cuda-mps-active "$MPS_REQUESTED")
    MPS_PROVENANCE_FLAGS=(--cuda-mps-requested "$MPS_REQUESTED"
                          --cuda-mps-active "$MPS_REQUESTED")
    if [ -n "$WANT_LOAD" ]; then
      APP_FLAGS+=(--engine-sha256 "$ENGINE_SHA256" --ai-model "$EFFECTIVE_AI_MODEL")
    fi

    # Fast restart: skip the FPGA reset + PTP re-convergence (~30-40s) on a WARM restart, where
    # the FPGA is still powered and PTP is still locked. Set by the dashboard only for "restart"
    # (not a cold "start"). Harmless no-op on the V4L2/USB path (no reset there).
    [ -n "${SKIP_RESET:-}" ]      && APP_FLAGS+=(--skip-reset)

    # Determinism knobs (Stage E): KNOBS is a comma list (k1,k2,k3; empty = all off).
    # K4 is reserved but unimplemented and is rejected by both applications.
    # Optional per-host tuning of cores / green-context SM split via env (defaults in the app
    # target the T7000 dGPU). The container already runs --privileged (needed for SCHED_FIFO).
    # Critical kernel: off | roi (128^2 mean) | nbody (N^2, BODIES is the dial).
    [ -n "${KERNEL:-}" ]          && APP_FLAGS+=(--critical-kernel "$KERNEL")
    [ -n "${BODIES:-}" ]          && APP_FLAGS+=(--bodies "$BODIES")
    # AI-branch input resolution: the antagonist's intensity dial (multiple of 14).
    [ -n "${AI_SIZE:-}" ]         && APP_FLAGS+=(--ai-input-size "$AI_SIZE")

    [ -n "${KNOBS:-}" ]           && APP_FLAGS+=(--knobs "$KNOBS")
    if [ -n "$SCHEDULER_TYPE" ]; then
      APP_FLAGS+=(--scheduler "$SCHEDULER_TYPE")
      if [ "$SCHEDULER_TYPE" = greedy ]; then
        APP_FLAGS+=(--greedy-recession-ms "${GREEDY_RECESSION_MS:-0}")
      else
        APP_FLAGS+=(--ebs-workers "${EBS_WORKERS:-3}"
                    --ebs-queue-stealing "${EBS_QUEUE_STEALING:-1}"
                    --ebs-postcheck-fastpath "${EBS_POSTCHECK_FASTPATH:-1}"
                    --ebs-log-perf-stats "${EBS_LOG_PERF_STATS:-0}")
      fi
      APP_FLAGS+=(--dispatcher-policy "${DISPATCHER_POLICY:-other}"
                  --dispatcher-priority "${DISPATCHER_PRIORITY:-0}")
      [ -z "${DISPATCHER_CPU:-}" ] || APP_FLAGS+=(--dispatcher-cpu "$DISPATCHER_CPU")
      APP_FLAGS+=(--critical-pool "${CRITICAL_POOL:-shared}"
                  --critical-policy "${CRITICAL_POLICY:-other}"
                  --critical-priority "${CRITICAL_PRIORITY:-0}"
                  --critical-cpus "${CRITICAL_CPUS:-}"
                  --critical-runtime-us "${CRITICAL_RUNTIME_US:-0}"
                  --critical-deadline-us "${CRITICAL_DEADLINE_US:-0}"
                  --critical-period-us "${CRITICAL_PERIOD_US:-0}"
                  --ai-pool "${AI_POOL:-shared}"
                  --ai-policy "${AI_POLICY:-other}"
                  --ai-priority "${AI_PRIORITY:-0}"
                  --ai-cpus "${AI_CPUS:-}"
                  --ai-runtime-us "${AI_RUNTIME_US:-0}"
                  --ai-deadline-us "${AI_DEADLINE_US:-0}"
                  --ai-period-us "${AI_PERIOD_US:-0}"
                  --critical-flow "${CRITICAL_FLOW:-backpressure}"
                  --critical-flow-capacity "${CRITICAL_FLOW_CAPACITY:-1}"
                  --ai-flow "${AI_FLOW:-backpressure}"
                  --ai-flow-capacity "${AI_FLOW_CAPACITY:-1}")
      [ -z "${PM_QOS_LATENCY_US:-}" ] || \
        APP_FLAGS+=(--pm-qos-latency-us "$PM_QOS_LATENCY_US")
    fi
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
    # LATENCY_PROBE=1 steps sensor gain periodically for an independent physical correlation
    # signal. Analysis must establish which frame reflects the change; the flag itself does not
    # manufacture an end-to-end latency metric.
    [ -n "${LATENCY_PROBE:-}" ]   && APP_FLAGS+=(--latency-probe)
    [ -n "${LOAD_SMS:-}" ]        && APP_FLAGS+=(--load-sms "$LOAD_SMS")

    # Parse and live-validate the exact final argument vector inside the immutable image before
    # stopping a healthy run. --validate-only probes source/GPU/knob feasibility and the engine,
    # but returns before bridge reset, camera configuration, graph construction, or sidecar write.
    BINARY_CONTAINER="/work/${BINARY_HOST#"$HOME_DIR"/}"
    PREFLIGHT_ROLE=()
    [ -n "$DISTRIBUTED" ] && PREFLIGHT_ROLE=(--role critical)
    docker run --rm --net host --gpus all --runtime=nvidia --privileged \
      -v /dev:/dev -v /sys/devices:/sys/devices -v /sys/bus/pci/devices:/sys/bus/pci/devices \
      -v "$HOME_DIR":/work -e NVIDIA_VISIBLE_DEVICES=all -e CUDA_VISIBLE_DEVICES="$GPU" \
      "$RUN_IMAGE" "$BINARY_CONTAINER" "${PREFLIGHT_ROLE[@]}" --validate-only \
      --frame-limit "$FRAMES" "${APP_FLAGS[@]}" --metrics-dir /work/results \
      --host-id "$HOST_ID" "$@"

    preflight_clock_service
    expected_clock_service_state="$CLOCK_SERVICE_STATE"

    # These are the first start-path filesystem mutations. Keep them after every immutable
    # artifact and final argv preflight so a stale readiness identity leaves the target byte-for-
    # byte untouched.
    mkdir -p "$HOME_DIR/results"

    stop_app
    # From this point onward the previous application has been stopped. Any launch failure must
    # leave neither a partial graph nor an untracked lab-owned MPS daemon behind.
    trap cleanup_failed_launch ERR EXIT
    # Apply the staged state only after the old run is fully stopped. An OFF unit restores GDM in
    # ExecStopPost; doing this earlier would let that old unit turn the desktop back on underneath
    # the new measurement.
    set_graphical_desktop "$GRAPHICAL_DESKTOP"
    # Establish the evidence boundary only after the old graph is fully stopped. This prevents
    # final records emitted during teardown from being attributed to the new smoke run; arming
    # cleanup first also ensures a marker-creation failure cannot strand post-stop state.
    [ -z "${SMOKE_MARKER:-}" ] || touch "$SMOKE_MARKER"
    # A RemainAfterExit oneshot can stay active after a driver reset. Freshly restart it for every
    # launch; the fail-closed lock script removes stale evidence before applying exact profiles.
    preflight_clock_service
    [ "$CLOCK_SERVICE_STATE" = "$expected_clock_service_state" ] || {
      echo "run_app.sh: clock service state changed after preflight; refusing restart." >&2
      exit 2
    }
    case "$CLOCK_SERVICE_STATE" in
      enabled|enabled-runtime)
        clock_restart_started=$(date +%s)
        sudo -n systemctl restart determinism-clocks.service
        systemctl is-active --quiet determinism-clocks.service
        [ "$(systemctl show determinism-clocks.service -p ExecMainStatus --value)" = 0 ]
        clock_evidence=/run/determinism-lab/clock-lock-v1.tsv
        [ -s "$clock_evidence" ] \
          && [ "$(sudo -n stat -Lc '%u:%g:%a' "$clock_evidence" 2>/dev/null)" = 0:0:644 ] \
          && current_boot=$(cat /proc/sys/kernel/random/boot_id) \
          && awk -F '\t' -v boot="$current_boot" -v since="$clock_restart_started" \
             -v backend="$EXPECTED_CLOCK_BACKEND" -v gpu_index="$EXPECTED_CLOCK_INDEX" \
             -v uuid="$EXPECTED_CLOCK_UUID" -v profile="$EXPECTED_CLOCK_PROFILE" \
             -v sm="$EXPECTED_CLOCK_SM_MHZ" -v mem="$EXPECTED_CLOCK_MEM_MHZ" '
               $1 == "v1" && $2 == boot && $3 == backend && $4 == gpu_index \
                 && $5 == uuid && $7 == profile && $8 == sm && $9 == mem \
                 && $10 ~ /^[0-9]+$/ && $10 >= since { valid += 1 }
               END { exit(valid == 1 ? 0 : 1) }
             ' "$clock_evidence" || {
          echo "run_app.sh: clock service produced no unique fresh row for the selected GPU" >&2
          exit 2
        }
        ;;
      not-found|disabled|masked) ;;
    esac
    rotate_log
    # The AI stream has a fixed name and would otherwise survive into the next run, where the
    # dashboard would replay it as if it were live. Clear it on every launch.
    rm -f "$HOME_DIR/results/ai_host${HOST_ID}.bin" 2>/dev/null || true
    sleep 2   # let the RoCE receiver / camera release before relaunch

    # MPS must be up BEFORE any app creates its CUDA context.
    MPS_ARGS=()
    if [ "$MPS_REQUESTED" = "1" ]; then
      start_mps
      MPS_ARGS=(-v "$MPS_PIPE_DIR":"$MPS_PIPE_DIR" -v "$MPS_LOG_DIR":"$MPS_LOG_DIR"
                -e CUDA_MPS_PIPE_DIRECTORY="$MPS_PIPE_DIR")
      echo "MPS: enabled (pipe dir $MPS_PIPE_DIR)" >&2
    else
      stop_mps
    fi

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
            sudo -n -E xhost +si:localuser:root >/dev/null 2>&1 || true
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

    # This should have been caught by the preflight above, before the previous application was
    # stopped. Keep a fail-closed guard in case the display disappears during restart.
    if [ ${#X11_ARGS[@]} -gt 0 ] && [ -z "${VIZ_DISPLAY:-}" ]; then
      echo "run_app.sh: X display disappeared during viewer launch." >&2
      exit 2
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
      # Pin only when the live inventory proves this is a multi-GPU host with exactly one
      # non-integrated candidate. "Anything not named Thor" is not that proof: DGX Spark reports
      # NVIDIA GB10, which is integrated and whose CDI runtime rejects UUID pinning just like Thor.
      mapfile -t GPU_INVENTORY < <(
        nvidia-smi --query-gpu=uuid,name --format=csv,noheader,nounits 2>/dev/null || true
      )
      if [ "${#GPU_INVENTORY[@]}" -eq 0 ]; then
        echo "run_app.sh: could not resolve any live GPU for distributed launch." >&2
        exit 2
      elif [ "${#GPU_INVENTORY[@]}" -eq 1 ]; then
        if [ -n "${DGPU_UUID:-}" ]; then
          echo "run_app.sh: DGPU_UUID cannot be used on a single-GPU integrated/CDI host." >&2
          exit 2
        fi
        GPU_SELECT=(--gpus all -e NVIDIA_VISIBLE_DEVICES=all)
        GPU_DESC="single GPU ${GPU_INVENTORY[0]#*, } (no UUID pinning)"
        echo "single-GPU host; using CDI/all-device selection without UUID pinning" >&2
      else
        DGPU_CANDIDATES=()
        for gpu_row in "${GPU_INVENTORY[@]}"; do
          gpu_uuid="${gpu_row%%,*}"
          gpu_name="${gpu_row#*, }"
          [[ "$gpu_name" =~ Thor|GB10 ]] || DGPU_CANDIDATES+=("$gpu_uuid|$gpu_name")
        done
        if [ -n "${DGPU_UUID:-}" ]; then
          selected_candidate=""
          for gpu_candidate in "${DGPU_CANDIDATES[@]}"; do
            [ "${gpu_candidate%%|*}" = "$DGPU_UUID" ] && selected_candidate="$gpu_candidate"
          done
          [ -n "$selected_candidate" ] || {
            echo "run_app.sh: DGPU_UUID does not name the unique non-integrated live GPU." >&2
            exit 2
          }
        elif [ "${#DGPU_CANDIDATES[@]}" -eq 1 ]; then
          selected_candidate="${DGPU_CANDIDATES[0]}"
          DGPU_UUID="${selected_candidate%%|*}"
        else
          echo "run_app.sh: multi-GPU inventory is ambiguous; set a validated DGPU_UUID explicitly." >&2
          exit 2
        fi
        [[ "$DGPU_UUID" =~ ^GPU-[A-Za-z0-9-]+$ ]] || {
          echo "run_app.sh: resolved DGPU_UUID is malformed." >&2
          exit 2
        }
        GPU_SELECT=(--gpus "device=$DGPU_UUID" -e NVIDIA_VISIBLE_DEVICES="$DGPU_UUID")
        GPU_DESC="${selected_candidate#*|} ($DGPU_UUID)"
      fi
      DIST_DOCKER=(--net host "${GPU_SELECT[@]}" --runtime=nvidia --privileged
        --ulimit stack=33554432 --ipc=host --pid=host
        -v /dev:/dev -v /sys/devices:/sys/devices -v /sys/bus/pci/devices:/sys/bus/pci/devices
        -v /sys/kernel/mm/hugepages:/sys/kernel/mm/hugepages -v "$HOME_DIR":/work
        -e CUDA_VISIBLE_DEVICES=0
        -e UCX_TLS=all "${MPS_ARGS[@]}")
      DIST_BIN=/work/build/apps/critical_path_distributed/critical_path_distributed
      # The CONSUMER roles need to know the front-end too, not just where to connect. They were
      # given only host/port, so cfg.source fell back to "roce" and every consumer built the HSB
      # Bayer graph regardless of what was actually on the wire. On a host with no hololink those
      # operators are null pointers and add_flow segfaults the role outright (exit 139, right
      # after "Loading extensions from configs"), which is how distributed mode failed on the
      # Spark. It also sized the receive buffer for a packed 4K Bayer frame (16.5 MB) instead of
      # RGBA at capture resolution -- wrong even where it did not crash.
      CONSUMER_FORMAT=()
      run_args=("$@")
      for ((arg_i = 0; arg_i < ${#run_args[@]}; arg_i += 1)); do
        case "${run_args[$arg_i]}" in
          --camera-mode|--bayer-format|--csi-pixel-format)
            if ((arg_i + 1 < ${#run_args[@]})); then
              CONSUMER_FORMAT+=("${run_args[$arg_i]}" "${run_args[$((arg_i + 1))]}")
              arg_i=$((arg_i + 1))
            fi
            ;;
          --camera-mode=*|--bayer-format=*|--csi-pixel-format=*)
            CONSUMER_FORMAT+=("${run_args[$arg_i]}")
            ;;
        esac
      done
      CONSUMER_SRC=()
      if [ "$SOURCE" = "v4l2" ]; then
        CONSUMER_SRC=(--source v4l2 --video-width "$VIDEO_WIDTH" --video-height "$VIDEO_HEIGHT"
          --v4l2-endpoint-fingerprint-sha256 "$V4L2_ENDPOINT_FINGERPRINT_SHA256")
      elif [ "$SOURCE" = "sim" ]; then
        # Geometry only. The consumers never generate a frame, so the transport and the frame rate
        # are none of their business -- but the SIZE is, because it is what sizes their UCXX
        # receive buffer, and a buffer smaller than the payload fails every receive with
        # "Message truncated".
        CONSUMER_SRC=(--source sim --sim-width "$SIM_WIDTH" --sim-height "$SIM_HEIGHT")
        [ -n "$SIM_BYTES" ] && CONSUMER_SRC+=(--sim-bytes "$SIM_BYTES")
      else
        # Raw HSB consumers must reconstruct the exact camera mode/packing the critical role sent.
        # These flags arrive through "$@" on the producer; forward only the representation fields
        # rather than all flags (viewer roles deliberately reject measurement knobs).
        CONSUMER_SRC=(--source roce "${CONSUMER_FORMAT[@]}")
      fi

      # Start the producer, then register every requested dependent waiter before sleeping to
      # verify any unit. This ordering is load-bearing for exact-N finite synthetic smoke: at
      # 60 fps a 60-frame critical producer can finish in one second, less than the launcher's
      # two-second immediate-failure observation window.
      sudo -n systemd-run --unit="$UNIT_CRIT" "${SYSTEMD_LIFETIME_ARGS[@]}" "${LOG_PROPS[@]}" \
        "${SYSTEMD_OWNER_PROPS[@]}" "${DESKTOP_RESTORE_PROPS[@]}" \
        docker run --rm --name "$UNIT_CRIT" "${DOCKER_OWNER_ARGS[@]}" \
          "${DIST_DOCKER[@]}" "$RUN_IMAGE" \
          "$DIST_BIN" --role critical --ucxx-port "$UCXX_PORT" \
          --frame-limit "$FRAMES" "${APP_FLAGS[@]}" --metrics-dir /work/results \
          --host-id "$HOST_ID" "$@"
      REQUESTED_ROLE_UNITS=()
      # role ai: only started when the AI workload is actually requested. Without --load the
      # demo is the bare critical path, and a second idle process would just muddy the picture.
      # Dependent roles wait for the exact producer port inside their own systemd unit (see
      # launch_after_loopback_port). Keeping those waiters in managed cgroups avoids stale shell
      # processes that could otherwise launch an old role minutes after a stop/restart.
      if [ -n "${WANT_LOAD:-}" ]; then
        launch_after_loopback_port "$UNIT_AI" "$UCXX_PORT" 180 \
          docker run --rm --name "$UNIT_AI" "${DOCKER_OWNER_ARGS[@]}" \
            "${DIST_DOCKER[@]}" "$RUN_IMAGE" \
            "$DIST_BIN" --role ai --ucxx-host 127.0.0.1 --ucxx-port "$UCXX_PORT" \
            "${APP_FLAGS[@]}" \
            --ai-metrics-file "/work/results/ai_host${HOST_ID}.bin" \
            "$@"
        REQUESTED_ROLE_UNITS+=("$UNIT_AI")
      fi
      # Viewers, each its own process. They CONNECT, so they must start after their producer:
      # camviz consumes from critical, depthviz from ai. Both need the X11 mounts, which the
      # producers do not (they are headless), so DIST_DOCKER + X11_ARGS.
      if [ -n "${WANT_CAM:-}" ]; then
        launch_after_loopback_port "$UNIT_CAM" $((UCXX_PORT + 1)) 180 \
          docker run --rm --name "$UNIT_CAM" "${DOCKER_OWNER_ARGS[@]}" \
            "${DIST_DOCKER[@]}" "${X11_ARGS[@]}" \
            "$RUN_IMAGE" \
            "$DIST_BIN" --role camviz --ucxx-host 127.0.0.1 --ucxx-port "$UCXX_PORT" \
            "${MPS_PROVENANCE_FLAGS[@]}" \
            ${CONSUMER_SRC[@]+"${CONSUMER_SRC[@]}"}
        REQUESTED_ROLE_UNITS+=("$UNIT_CAM")
      fi
      if [ -n "${WANT_DEPTH:-}" ] && [ -n "${WANT_LOAD:-}" ]; then
        # 240 tries, not 180: this one waits on the AI role, which is itself waiting on the
        # critical role's ~40 s FPGA reset + PTP convergence. And it must EXIT on timeout -- the
        # open-coded loop this replaces only `break`ed, so after giving up it went on to launch a
        # viewer that could not possibly connect.
        launch_after_loopback_port "$UNIT_DEPTH" $((UCXX_PORT + 2)) 240 \
          docker run --rm --name "$UNIT_DEPTH" "${DOCKER_OWNER_ARGS[@]}" \
            "${DIST_DOCKER[@]}" "${X11_ARGS[@]}" \
            "$RUN_IMAGE" \
            "$DIST_BIN" --role depthviz --ucxx-host 127.0.0.1 --ucxx-port "$UCXX_PORT" \
            "${MPS_PROVENANCE_FLAGS[@]}" \
            ${CONSUMER_SRC[@]+"${CONSUMER_SRC[@]}"} \
            --ai-input-size "${AI_SIZE:-714}"
        REQUESTED_ROLE_UNITS+=("$UNIT_DEPTH")
      fi
      verify_unit_started "$UNIT_CRIT"
      for requested_unit in "${REQUESTED_ROLE_UNITS[@]}"; do
        verify_unit_started "$requested_unit"
      done
      if [ -n "$SCHEDULER_TYPE" ]; then
        ATTEST_CONTAINERS=(--container "$UNIT_CRIT")
        [ -z "${WANT_LOAD:-}" ] || ATTEST_CONTAINERS+=(--container "$UNIT_AI")
        python3 "$HOME_DIR/scripts/attest_runtime.py" "${ATTEST_CONTAINERS[@]}" \
          --results "$HOME_DIR/results" --host-id "$HOST_ID" \
          --sidecar-timeout "$RUNTIME_SIDECAR_TIMEOUT" || {
            echo "run_app.sh: requested runtime scheduling was not effective; check Logs." >&2
            exit 1
          }
      fi
      trap - ERR EXIT
      echo "started distributed (host_id=$HOST_ID gpu=$GPU_DESC frames=$FRAMES flags=$* load=${WANT_LOAD:-0} cam=${WANT_CAM:-0} depth=${WANT_DEPTH:-0})"
      exit 0
    fi

    # ---------------- single-process topology (default) ----------------
    sudo -n systemd-run --unit="$UNIT" "${SYSTEMD_LIFETIME_ARGS[@]}" "${LOG_PROPS[@]}" \
      "${SYSTEMD_OWNER_PROPS[@]}" "${DESKTOP_RESTORE_PROPS[@]}" \
      docker run --rm --name "$UNIT" "${DOCKER_OWNER_ARGS[@]}" \
        --net host --gpus all --runtime=nvidia --privileged \
        --ulimit stack=33554432 \
        -v /dev:/dev -v /sys/devices:/sys/devices -v /sys/bus/pci/devices:/sys/bus/pci/devices \
        -v /sys/kernel/mm/hugepages:/sys/kernel/mm/hugepages -v "$HOME_DIR":/work \
        "${X11_ARGS[@]}" \
        -e NVIDIA_VISIBLE_DEVICES=all -e CUDA_VISIBLE_DEVICES="$GPU" \
        --ipc=host --pid=host "${MPS_ARGS[@]}" \
        "$RUN_IMAGE" \
        /work/build/apps/critical_path/critical_path \
        --frame-limit "$FRAMES" "${APP_FLAGS[@]}" --metrics-dir /work/results \
        --host-id "$HOST_ID" "$@"
    verify_unit_started "$UNIT"
    if [ -n "$SCHEDULER_TYPE" ]; then
      python3 "$HOME_DIR/scripts/attest_runtime.py" --container "$UNIT" \
        --results "$HOME_DIR/results" --host-id "$HOST_ID" \
        --sidecar-timeout "$RUNTIME_SIDECAR_TIMEOUT" || {
          echo "run_app.sh: requested runtime scheduling was not effective; check Logs." >&2
          exit 1
        }
    fi
    trap - ERR EXIT
    echo "started (host_id=$HOST_ID gpu=$GPU frames=$FRAMES flags=$*)"
    ;;
  *)
    echo "usage: run_app.sh stop | start [--load] [flags]" >&2
    exit 1
    ;;
esac
