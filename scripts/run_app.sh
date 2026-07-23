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
HOME_DIR="$HOME/determinism-lab"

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
        --frame-limit "$FRAMES" --pattern 11 --metrics-dir /work/results \
        --host-id "$HOST_ID" "$@"
    echo "started (host_id=$HOST_ID gpu=$GPU frames=$FRAMES flags=$*)"
    ;;
  *)
    echo "usage: run_app.sh stop | start [--load] [flags]" >&2
    exit 1
    ;;
esac
