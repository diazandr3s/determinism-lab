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
    --sim-transport|--sim-width|--sim-height|--sim-bytes|--sim-fps|--sim-port|--sim-chunk|\
    --engine|--static-engine|--engine-sha256|--ai-model|--ai-input-size|\
    --device-uuid|--image-id|--git-revision|--git-dirty|--deployment-manifest-sha256|\
    --binary-sha256|--host-id|--frame-limit|--metrics-dir|--ai-metrics-file|\
    --role|--ucxx-host|--ucxx-port|--validate-only|--skip-reset|\
    --critical-kernel|--bodies|--knobs|--critical-core|--load-core|--dispatcher-core|\
    --critical-sms|--load-sms|--transport|--ptp-monitor|--latency-probe|\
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
MPS_PIPE_DIR=/tmp/nvidia-mps
MPS_LOG_DIR=/var/log/nvidia-mps
MPS_OWNER_FILE="$MPS_PIPE_DIR/.determinism-lab-owner"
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
if [ "$ACTION" != "stop" ]; then
  mkdir -p "$HOME_DIR/results" # InstrumentationOp writes per-run metrics here; must exist
fi

# Stable physical-target identity. HOST_ID is only a recyclable UI/registry slot and must never be
# used to join historical runs. The registry may supply DEVICE_UUID; otherwise use the host's
# machine-id (read outside the container so every device does not inherit the image's identity).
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
APP_LOG="${APP_LOG:-$HOME_DIR/results/app_host${HOST_ID}.log}"
# append:, not truncate:. The distributed topology starts four units against this one file and the
# second to start must not wipe the first; rotation on start is what bounds it instead.
LOG_PROPS=(-p "StandardOutput=append:$APP_LOG" -p "StandardError=append:$APP_LOG")
SYSTEMD_LIFETIME_ARGS=()
[ "$SMOKE_RETAIN_UNITS" = "1" ] || SYSTEMD_LIFETIME_ARGS=(--collect)

# Rotate ONE generation, and only when starting. Rotating on `stop` would throw away the log you
# stopped the app in order to read, which is the moment it is most wanted.
rotate_log() {
  [ -f "$APP_LOG" ] && mv -f "$APP_LOG" "$APP_LOG.prev"
  : > "$APP_LOG"
}

read_mps_marker() {
  local key="$1"
  sudo sed -n "s/^${key}=//p" "$MPS_OWNER_FILE" 2>/dev/null | head -1
}

mps_start_ticks() {
  sudo awk '{print $22}' "/proc/$1/stat" 2>/dev/null
}

mps_environment_value() {
  local pid="$1" key="$2"
  sudo cat "/proc/$pid/environ" 2>/dev/null | tr '\0' '\n' \
    | sed -n "s/^${key}=//p" | head -1
}

mps_process_context_matches() {
  local pid="$1" expected_start="$2" expected_uuid="$3" expected_pipe_id="$4"
  local executable actual_start actual_uuid actual_pipe actual_log actual_pipe_id
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  sudo kill -0 "$pid" 2>/dev/null || return 1
  # /proc/<pid>/comm truncates names at 15 bytes ("nvidia-cuda-mp"), so it cannot distinguish
  # the full control executable reliably. Validate the executable target instead.
  executable=$(sudo readlink -f "/proc/$pid/exe" 2>/dev/null || true)
  [ "${executable##*/}" = "nvidia-cuda-mps-control" ] || return 1
  actual_start=$(mps_start_ticks "$pid")
  [ -n "$actual_start" ] && [ "$actual_start" = "$expected_start" ] || return 1
  actual_uuid=$(mps_environment_value "$pid" CUDA_VISIBLE_DEVICES)
  actual_pipe=$(mps_environment_value "$pid" CUDA_MPS_PIPE_DIRECTORY)
  actual_log=$(mps_environment_value "$pid" CUDA_MPS_LOG_DIRECTORY)
  actual_pipe_id=$(sudo stat -Lc '%d:%i' "$MPS_PIPE_DIR" 2>/dev/null || true)
  [ "$actual_uuid" = "$expected_uuid" ] \
    && [ "$actual_pipe" = "$MPS_PIPE_DIR" ] \
    && [ "$actual_log" = "$MPS_LOG_DIR" ] \
    && [ "$actual_pipe_id" = "$expected_pipe_id" ]
}

owned_mps_context_matches() {
  local expected_uuid="${1:-}" schema pid start uuid pipe_dir log_dir pipe_id pipe_owner_mode
  local marker_mode actual_pipe_owner_mode
  sudo test -r "$MPS_OWNER_FILE" 2>/dev/null || return 1
  marker_mode=$(sudo stat -Lc '%u:%a' "$MPS_OWNER_FILE" 2>/dev/null || true)
  [ "$marker_mode" = "0:600" ] || return 1
  schema=$(read_mps_marker schema)
  pid=$(read_mps_marker pid)
  start=$(read_mps_marker start_ticks)
  uuid=$(read_mps_marker gpu_uuid)
  pipe_dir=$(read_mps_marker pipe_dir)
  log_dir=$(read_mps_marker log_dir)
  pipe_id=$(read_mps_marker pipe_dev_inode)
  pipe_owner_mode=$(read_mps_marker pipe_owner_mode)
  actual_pipe_owner_mode=$(sudo stat -Lc '%u:%g:%a' "$MPS_PIPE_DIR" 2>/dev/null || true)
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
  local existing
  resolve_mps_gpu_uuid
  existing=$(pidof nvidia-cuda-mps-control 2>/dev/null || true)
  [ -n "$existing" ] || return 0
  if owned_mps_context_matches "$MPS_RESOLVED_GPU_UUID"; then
    return 0
  fi
  echo "run_app.sh: an MPS daemon exists but its owner marker, GPU, pipe, or process identity is ambiguous." >&2
  echo "Leaving it untouched; resolve the external MPS owner before launching this benchmark." >&2
  return 1
}

start_mps() {
  local owned_pid start_ticks pipe_identity pipe_owner_mode existing marker_tmp
  resolve_mps_gpu_uuid
  sudo install -d -o root -g root -m 0755 "$MPS_PIPE_DIR" "$MPS_LOG_DIR"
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
  sudo rm -f "$MPS_OWNER_FILE"
  # Pin the daemon to the GPU BY UUID. Clients inherit the server's device, so getting this
  # wrong is silent and total: a daemon on the Thor iGPU makes every client sm_110, and the
  # sm_120 TRT engine then fails to deserialize with "expecting compute 11.0 got compute 12.0".
  # Do NOT use a bare index here -- nvidia-smi and CUDA number these GPUs differently (the dGPU
  # is nvidia-smi 1 but CUDA 0), which is exactly how this went wrong the first time.
  CUDA_VISIBLE_DEVICES="$MPS_RESOLVED_GPU_UUID" \
  CUDA_MPS_PIPE_DIRECTORY="$MPS_PIPE_DIR" CUDA_MPS_LOG_DIRECTORY="$MPS_LOG_DIR" \
    sudo -E nvidia-cuda-mps-control -d >/dev/null 2>&1
  for _ in $(seq 20); do
    existing=$(pidof nvidia-cuda-mps-control 2>/dev/null || true)
    [ -n "$existing" ] && break
    sleep 0.1
  done
  # Exactly one new control process is required. Multiple PIDs make ownership unknowable, so do
  # not create a marker and, critically, do not kill any of them.
  set -- $existing
  if [ "$#" -ne 1 ]; then
    echo "run_app.sh: MPS start did not produce exactly one identifiable control daemon." >&2
    return 1
  fi
  owned_pid="$1"
  start_ticks=$(mps_start_ticks "$owned_pid")
  pipe_identity=$(sudo stat -Lc '%d:%i' "$MPS_PIPE_DIR" 2>/dev/null || true)
  pipe_owner_mode=$(sudo stat -Lc '%u:%g:%a' "$MPS_PIPE_DIR" 2>/dev/null || true)
  if [ -z "$start_ticks" ] || [ -z "$pipe_identity" ] || [ "$pipe_owner_mode" != "0:0:755" ] \
      || ! mps_process_context_matches "$owned_pid" "$start_ticks" \
           "$MPS_RESOLVED_GPU_UUID" "$pipe_identity"; then
    echo "run_app.sh: the new MPS process does not match the requested GPU/pipe context; refusing ownership." >&2
    return 1
  fi
  marker_tmp="${MPS_OWNER_FILE}.tmp.$$"
  printf '%s\n' \
    'schema=determinism-lab/mps-owner/v1' \
    "pid=$owned_pid" \
    "start_ticks=$start_ticks" \
    "gpu_uuid=$MPS_RESOLVED_GPU_UUID" \
    "pipe_dir=$MPS_PIPE_DIR" \
    "log_dir=$MPS_LOG_DIR" \
    "pipe_dev_inode=$pipe_identity" \
    "pipe_owner_mode=$pipe_owner_mode" \
    | sudo tee "$marker_tmp" >/dev/null
  sudo chmod 600 "$marker_tmp"
  sudo mv -f "$marker_tmp" "$MPS_OWNER_FILE"
  owned_mps_context_matches "$MPS_RESOLVED_GPU_UUID" || {
    echo "run_app.sh: MPS ownership marker could not be verified; refusing to continue." >&2
    return 1
  }
  echo "MPS daemon pinned to $MPS_RESOLVED_GPU_UUID" >&2
}

stop_mps() {
  local owned_pid owned_start active_control_pids
  # Be forceful. A wedged MPS daemon takes DOCKER DOWN WITH IT on this box: containers stick in
  # Created forever and even `docker rm -f` hangs, while dockerd looks active and nvidia-smi
  # answers fine. `echo quit` did NOT clear it; SIGKILL did, immediately.
  #
  # Note pidof, not pgrep: `pgrep -f nvidia-cuda-mps` matches the ssh command line running the
  # check itself, so it always reports a false positive.
  # Never stop a daemon merely because it exists: another workload may own it. start_mps writes
  # this marker only when the lab created the control daemon itself.
  sudo test -e "$MPS_OWNER_FILE" 2>/dev/null || return 0
  owned_pid=$(read_mps_marker pid)
  owned_start=$(read_mps_marker start_ticks)
  active_control_pids=" $(pidof nvidia-cuda-mps-control 2>/dev/null || true) "
  # A dead recorded PID is an ordinary stale marker. A live PID with mismatched start time,
  # environment, directory identity, or marker permissions may belong to somebody else: never
  # turn that ambiguity into a kill.
  if [[ "$owned_pid" =~ ^[0-9]+$ ]] \
      && { [[ "$active_control_pids" != *" $owned_pid "* ]] \
           || ! sudo kill -0 "$owned_pid" 2>/dev/null; }; then
    sudo rm -f "$MPS_OWNER_FILE"
    return 0
  fi
  if ! owned_mps_context_matches; then
    if [ -z "${active_control_pids// }" ]; then
      sudo rm -f "$MPS_OWNER_FILE"
      return 0
    fi
    echo "run_app.sh: refusing to stop MPS: the live daemon no longer matches determinism-lab ownership." >&2
    return 1
  fi
  echo quit | sudo env CUDA_MPS_PIPE_DIRECTORY="$MPS_PIPE_DIR" \
    timeout 10 nvidia-cuda-mps-control >/dev/null 2>&1 || true
  sleep 1
  # Only the control PID we recorded is safe to target. The quit request normally removes its
  # server too; an unrelated MPS server must never be swept up by a global pidof/kill loop.
  if sudo kill -0 "$owned_pid" 2>/dev/null \
      && [ "$(mps_start_ticks "$owned_pid")" = "$owned_start" ]; then
    sudo kill -9 "$owned_pid" 2>/dev/null || true
  fi
  sudo rm -f "$MPS_OWNER_FILE"
  sleep 1
}

stop_app() {
  # Always tear down BOTH topologies: the user can switch between them, and a leftover
  # container from the other one would hold the camera / the RoCE queue pair.
  # Teardown commands are best-effort because an already-absent unit/container is normal. The
  # postcondition is not best-effort: builds call this function to establish exclusive ownership
  # of the application files and GPU, so an active unit, residual container, or unverifiable
  # daemon state must fail closed.
  local u active containers residual=0
  for u in "$UNIT" "$UNIT_CRIT" "$UNIT_AI" "$UNIT_CAM" "$UNIT_DEPTH" $LEGACY_UNITS; do
    sudo systemctl stop "$u" 2>/dev/null || true
    sudo systemctl reset-failed "$u" 2>/dev/null || true
    docker rm -f "$u" 2>/dev/null || true
  done
  for u in "$UNIT" "$UNIT_CRIT" "$UNIT_AI" "$UNIT_CAM" "$UNIT_DEPTH" $LEGACY_UNITS; do
    if ! active=$(sudo systemctl show "$u" -p ActiveState --value 2>/dev/null); then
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
  state=$(sudo systemctl show "$unit" -p ActiveState --value 2>/dev/null || true)
  result=$(sudo systemctl show "$unit" -p Result --value 2>/dev/null || true)
  status=$(sudo systemctl show "$unit" -p ExecMainStatus --value 2>/dev/null || true)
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
  local unit="$1" port="$2" tries="$3"
  shift 3
  sudo systemd-run --unit="$unit" "${SYSTEMD_LIFETIME_ARGS[@]}" "${LOG_PROPS[@]}" \
    /bin/bash -c '
set -Eeuo pipefail
port="$1"; tries="$2"; shift 2
for ((attempt = 0; attempt < tries; attempt += 1)); do
  if (exec 3<>"/dev/tcp/127.0.0.1/${port}") 2>/dev/null; then
    exec 3>&-
    exec "$@"
  fi
  sleep 1
done
echo "run_app.sh: timed out waiting for a loopback producer on port ${port}" >&2
exit 1
' determinism-lab-role-waiter "$port" "$tries" "$@"
}

cleanup_failed_launch() {
  local rc=$? cleanup_rc=0
  trap - ERR
  echo "run_app.sh: launch failed; removing all application units and lab-owned MPS state." >&2
  stop_app || cleanup_rc=$?
  stop_mps || cleanup_rc=$?
  if [ "$cleanup_rc" -ne 0 ]; then
    echo "run_app.sh: launch cleanup was incomplete (cleanup rc=$cleanup_rc); preserving original failure rc=$rc." >&2
  fi
  exit "$rc"
}

case "$ACTION" in
  stop)
    stop_rc=0
    stop_app || stop_rc=$?
    stop_mps || { mps_rc=$?; [ "$stop_rc" -ne 0 ] || stop_rc=$mps_rc; }
    if [ "$stop_rc" -ne 0 ]; then
      echo "run_app.sh: stop was incomplete (rc=$stop_rc)." >&2
      exit "$stop_rc"
    fi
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
      if ! [ -f "$VIZ_XAUTH" ]; then
        echo "run_app.sh: a viewer was requested but Xauthority is unavailable at $VIZ_XAUTH." >&2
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
                 --video-height "$VIDEO_HEIGHT" --video-format "$VIDEO_FORMAT" --video-fps "$VIDEO_FPS")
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

    stop_app
    # From this point onward the previous application has been stopped. Any launch failure must
    # leave neither a partial graph nor an untracked lab-owned MPS daemon behind.
    trap cleanup_failed_launch ERR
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
        CONSUMER_SRC=(--source v4l2 --video-width "$VIDEO_WIDTH" --video-height "$VIDEO_HEIGHT")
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
      sudo systemd-run --unit="$UNIT_CRIT" "${SYSTEMD_LIFETIME_ARGS[@]}" "${LOG_PROPS[@]}" \
        docker run --rm --name "$UNIT_CRIT" "${DIST_DOCKER[@]}" "$RUN_IMAGE" \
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
          docker run --rm --name "$UNIT_AI" "${DIST_DOCKER[@]}" "$RUN_IMAGE" \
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
          docker run --rm --name "$UNIT_CAM" "${DIST_DOCKER[@]}" "${X11_ARGS[@]}" \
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
          docker run --rm --name "$UNIT_DEPTH" "${DIST_DOCKER[@]}" "${X11_ARGS[@]}" \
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
      trap - ERR
      echo "started distributed (host_id=$HOST_ID gpu=$GPU_DESC frames=$FRAMES flags=$* load=${WANT_LOAD:-0} cam=${WANT_CAM:-0} depth=${WANT_DEPTH:-0})"
      exit 0
    fi

    # ---------------- single-process topology (default) ----------------
    sudo systemd-run --unit="$UNIT" "${SYSTEMD_LIFETIME_ARGS[@]}" "${LOG_PROPS[@]}" \
      docker run --rm --name "$UNIT" --net host --gpus all --runtime=nvidia --privileged \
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
    trap - ERR
    echo "started (host_id=$HOST_ID gpu=$GPU frames=$FRAMES flags=$*)"
    ;;
  *)
    echo "usage: run_app.sh stop | start [--load] [flags]" >&2
    exit 1
    ;;
esac
