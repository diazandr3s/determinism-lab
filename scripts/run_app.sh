#!/usr/bin/env bash
# Launch/stop the critical_under_load app on THIS devkit as a systemd unit, so it
# survives the controlling SSH session. Driven by the Mac dashboard's /control API
# (aggregator.py) for the fast-restart choreography: toggling Depth Anything load or
# a knob is a clean stop + relaunch with new flags, with the dashboard trace persisting.
#
# Usage:
#   run_app.sh stop
#   run_app.sh start [--load] [extra app flags...]
# Env: HOST_ID (default 1), GPU (default 0 = dGPU), FRAMES (default 0 = unlimited)
set -u

ACTION="${1:-start}"; shift || true
UNIT=cul-app
HOST_ID="${HOST_ID:-1}"
GPU="${GPU:-0}"
FRAMES="${FRAMES:-0}"
# Camera source: "off" = real IMX274 sensor pixels (default); a number N = built-in test
# pattern N (11 = color bars) for lighting-independent bring-up. Latency is identical either way.
PATTERN="${PATTERN:-off}"
# Front-end: "roce" = HSB/IMX274 (default); "v4l2" = USB webcam (DGX Spark baseline).
SOURCE="${SOURCE:-roce}"
VIDEO_DEVICE="${VIDEO_DEVICE:-/dev/video0}"
# 1080p@30 needs MJPG (uncompressed YUYV caps ~5fps at 1080p over USB). The Holoscan
# V4L2 op decodes MJPG->RGBA internally. Closest the C615 gets to the HSB 4K@60 path.
VIDEO_WIDTH="${VIDEO_WIDTH:-1920}"
VIDEO_HEIGHT="${VIDEO_HEIGHT:-1080}"
VIDEO_FORMAT="${VIDEO_FORMAT:-MJPG}"
VIDEO_FPS="${VIDEO_FPS:-30}"
HOME_DIR="$HOME/determinism-lab"
mkdir -p "$HOME_DIR/results"   # InstrumentationOp writes per-run metrics here; must exist

stop_app() {
  sudo systemctl stop "$UNIT" 2>/dev/null || true
  sudo systemctl reset-failed "$UNIT" 2>/dev/null || true
  docker rm -f "$UNIT" 2>/dev/null || true
}

case "$ACTION" in
  stop)
    stop_app
    echo "stopped"
    ;;
  start|restart)
    stop_app
    sleep 2   # let the RoCE receiver / camera release before relaunch

    # When either Holoviz viz flag is passed (--show-camera / --show-depth), the container
    # must present Vulkan on the host's X server, so add the X11 display mounts/env and let
    # the container's root user connect. Otherwise run headless as before.
    # Per-source app flags: HSB uses the IMX274 test-pattern flag; V4L2 uses the webcam knobs.
    if [ "$SOURCE" = "v4l2" ]; then
      # Depth Anything engine is GPU-arch-specific; the Spark (GB10/sm_121) needs its own,
      # not the T7000 dGPU default baked into the app.
      APP_FLAGS=(--source v4l2 --video-device "$VIDEO_DEVICE" --video-width "$VIDEO_WIDTH" \
                 --video-height "$VIDEO_HEIGHT" --video-format "$VIDEO_FORMAT" --video-fps "$VIDEO_FPS" \
                 --engine "${ENGINE:-/work/models/depth_anything_v2_vits_spark.engine}")
    else
      APP_FLAGS=(--pattern "$PATTERN")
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
    [ -n "${LOAD_SMS:-}" ]        && APP_FLAGS+=(--load-sms "$LOAD_SMS")

    X11_ARGS=()
    for a in "$@"; do
      case "$a" in
        --show-camera|--show-depth)
          DISPLAY=:1 XAUTHORITY=/run/user/"$UID"/gdm/Xauthority \
            xhost +si:localuser:root >/dev/null 2>&1 || true
          X11_ARGS=(
            -v /tmp/.X11-unix:/tmp/.X11-unix
            -v /run/user/"$UID"/gdm/Xauthority:/tmp/xauth:ro
            -e DISPLAY=:1 -e XAUTHORITY=/tmp/xauth
          )
          break
          ;;
      esac
    done

    sudo systemd-run --unit="$UNIT" --collect \
      docker run --rm --name "$UNIT" --net host --gpus all --runtime=nvidia --privileged \
        --ulimit stack=33554432 \
        -v /dev:/dev -v /sys/devices:/sys/devices -v /sys/bus/pci/devices:/sys/bus/pci/devices \
        -v /sys/kernel/mm/hugepages:/sys/kernel/mm/hugepages -v "$HOME_DIR":/work \
        "${X11_ARGS[@]}" \
        -e NVIDIA_VISIBLE_DEVICES=all -e CUDA_VISIBLE_DEVICES="$GPU" \
        hololink-demo:2.7.0 \
        /work/build/apps/critical_under_load/critical_under_load \
        --frame-limit "$FRAMES" "${APP_FLAGS[@]}" --metrics-dir /work/results \
        --host-id "$HOST_ID" "$@"
    echo "started (host_id=$HOST_ID gpu=$GPU frames=$FRAMES flags=$*)"
    ;;
  *)
    echo "usage: run_app.sh stop | start [--load] [flags]" >&2
    exit 1
    ;;
esac
