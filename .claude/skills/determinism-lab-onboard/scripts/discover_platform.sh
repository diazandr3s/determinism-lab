#!/usr/bin/env bash
# Determinism Lab: report what this machine can actually do.
#
# Everything here is read-only. Run it on a candidate host BEFORE building anything -- the
# answers decide the image build flags, the capture path, and the machine's entry in the smoke
# test and dashboard.
#
# Deliberately does NOT infer capability from the product name. Two machines with the same name
# can have different images, different cabling and different kernels, and guessing from the name
# is how a host ends up silently measuring something other than what you think.
set -u

hr() { printf '\n== %s ==\n' "$1"; }

hr "identity"
if [ -r /sys/class/dmi/id/product_name ]; then
    echo "product:       $(cat /sys/class/dmi/id/product_name)"
elif [ -r /etc/nv_tegra_release ]; then
    echo "product:       (Tegra) $(head -1 /etc/nv_tegra_release)"
else
    echo "product:       unknown"
fi
echo "arch:          $(uname -m)"
echo "kernel:        $(uname -r)"
# K1 (SCHED_FIFO) only does something real on a PREEMPT_RT kernel; elsewhere it degrades to
# plain pinning, which is worth knowing before you interpret a knob A/B.
if uname -v | grep -q PREEMPT_RT; then
    echo "rt kernel:     YES (knob K1 is meaningful)"
else
    echo "rt kernel:     no (K1 degrades to plain thread pinning)"
fi
echo "tegra:         $([ -f /etc/nv_tegra_release ] && echo yes || echo no)"

hr "GPUs"
# nvidia-smi order is NOT CUDA order on machines with both an iGPU and a dGPU. Report both the
# name and whether CUDA considers it integrated, because that decides the engine target.
nvidia-smi --query-gpu=index,name,memory.total --format=csv,noheader 2>/dev/null \
    || echo "(nvidia-smi unavailable)"
echo "note: nvidia-smi index is not necessarily the CUDA ordinal; the app pins by CUDA_VISIBLE_DEVICES."

hr "RDMA / RoCE"
# Two separate questions: does the HOST have a usable RDMA device right now, and does the IMAGE
# have the userspace to build a RoCE receiver. They are independent and both matter.
if [ -d /sys/class/infiniband ] && [ -n "$(ls -A /sys/class/infiniband 2>/dev/null)" ]; then
    echo "rdma devices:  $(ls -A /sys/class/infiniband | tr '\n' ' ')"
else
    echo "rdma devices:  NONE (uncabled or absent -- note this is what the image build probes)"
fi
echo "mlx5 modules:  $(lsmod 2>/dev/null | grep -c '^mlx5' || echo 0)"
echo "host libibverbs entries: $(ldconfig -p 2>/dev/null | grep -c libibverbs || echo 0)"

hr "CoE (Camera-over-Ethernet)"
if [ -e /dev/coe-chan-0 ]; then
    echo "coe devices:   present ($(ls /dev/coe-chan-* 2>/dev/null | wc -l) channels)"
else
    echo "coe devices:   none"
fi
echo "coe driver:    $(lsmod 2>/dev/null | grep -c tegra_capture_coe || echo 0) (tegra_capture_coe)"

hr "software prerequisites"
# VERSIONS, not just presence. A machine can have every binary and still be unable to run this,
# and the failures land far from the cause -- a driver too old for the container's CUDA shows up
# as a CUDA error inside the app, not as "your driver is old".
#
# REPORTED, NEVER CHANGED. Nothing in this file installs, upgrades or configures anything, and
# nothing downstream of it should either without asking first: a driver upgrade on a bench machine
# can require a reboot, can break a working image, and is not a decision an agent gets to make.
drv=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -1)
echo "nvidia driver: ${drv:-NOT FOUND (nvidia-smi missing or no GPU visible)}"
# The driver's max supported CUDA. The container ships its own CUDA runtime, so what matters is
# that the DRIVER is new enough for it -- a newer driver with an older container is fine, the
# reverse is not.
echo "cuda (driver): $(nvidia-smi 2>/dev/null | sed -n 's/.*CUDA Version: *\([0-9.]*\).*/\1/p' | head -1)"
echo "docker:        $(docker --version 2>/dev/null | cut -d, -f1 || echo 'NOT FOUND')"
# The app runs with --runtime=nvidia. Docker being installed says nothing about whether the
# container toolkit is wired in, and that failure ("could not select device driver") is the single
# most common blocker on a fresh machine.
if docker info 2>/dev/null | grep -qi 'Runtimes:.*nvidia'; then
    echo "nvidia runtime: present"
else
    echo "nvidia runtime: NOT REGISTERED -- 'docker run --runtime=nvidia' will fail."
    echo "                needs nvidia-container-toolkit; ask before installing it"
fi
echo "python3:       $(python3 --version 2>/dev/null || echo 'NOT FOUND')"
# The image build and the TensorRT engines are large. Running out of space mid-build leaves a
# half-made image that looks present in `docker images`.
echo "disk free:     $(df -h "$HOME" 2>/dev/null | awk 'NR==2{print $4" on "$6}')  (want >= 40G for image + engines)"

hr "capture sources present RIGHT NOW"
# WHICH FRONT-END THIS MACHINE CAN ACTUALLY USE. The onboard skill turns these three answers into
# a choice; this only reports them, because a host that quietly measured manufactured frames
# instead of its camera would produce numbers that look entirely real.
#
# 1. USB camera. A UVC device exposes SEVERAL /dev/videoN with the same name and only one of them
#    captures, so the count is not the interesting part -- which node enumerates formats is, and
#    that is what the dashboard's own probe answers later.
vids=$(ls /dev/video* 2>/dev/null | tr '\n' ' ')
if [ -n "$vids" ]; then
    echo "usb camera:    nodes $vids"
    for v in /dev/video*; do
        n=$(v4l2-ctl -d "$v" --info 2>/dev/null | sed -n 's/\s*Card type\s*:\s*//p' | head -1)
        f=$(v4l2-ctl -d "$v" --list-formats 2>/dev/null | grep -c "\[")
        [ -n "$n" ] && echo "               $v  $n  ($f format(s))"
    done
    [ -z "$(command -v v4l2-ctl)" ] && echo "               (install v4l-utils to see which node captures -- ask first)"
else
    echo "usb camera:    none"
fi
# 2. Sensor bridge. Presence of an RDMA NIC is NOT the question -- the question is whether a bridge
#    is on the other end of the cable and announcing itself. That needs hololink's own protocol, so
#    it can only be answered from inside the image; if the image is not built yet, say so rather
#    than guess.
IMG="${IMAGE:-hololink-demo:2.7.0}"
if docker image inspect "$IMG" >/dev/null 2>&1; then
    enum=$(timeout 25 docker run --rm --net host "$IMG" python3 -c "
import hololink as hl
seen=[]
def cb(md):
    d=dict(md); seen.append(d.get('peer_ip')); return False
try: hl.Enumerator('').enumerated(cb, hl.Timeout(6))
except Exception: pass
print(seen[0] if seen else '')" 2>/dev/null | tail -1)
    if [ -n "$enum" ]; then
        echo "sensor bridge: ANNOUNCING at $enum"
    else
        echo "sensor bridge: nothing announced (no bridge, cable out, or wrong port)"
    fi
else
    echo "sensor bridge: cannot tell yet -- image $IMG not built, and enumeration is hololink's"
    echo "               own protocol. Re-run this after the image build."
fi
echo "synthetic:     always available (needs no hardware at all)"

hr "network"
echo "interfaces:    $(ls /sys/class/net | tr '\n' ' ')"
# If a sensor bridge IP is known, pass it as $1 to see which NIC reaches it -- that is the
# interface CoE would bind to.
if [ $# -ge 1 ]; then
    echo "route to $1:"
    ip route get "$1" 2>/dev/null | head -2 || echo "  (unreachable)"
else
    echo "(pass a sensor-bridge IP as an argument to see which NIC reaches it)"
fi

hr "display"
# The Holoviz viewers need an X server. A headless host is fine -- it just cannot show the
# camera/depth windows, and the launcher will drop those flags rather than fail.
socks=$(ls /tmp/.X11-unix/ 2>/dev/null | tr '\n' ' ')
if [ -n "$socks" ]; then
    echo "x sockets:     $socks"
    echo "Xorg pids:     $(pgrep -x Xorg | tr '\n' ' ')"
else
    echo "x sockets:     none (headless -- viewers unavailable, measurement unaffected)"
fi

hr "container images"
docker images --format '{{.Repository}}:{{.Tag}}  {{.ID}}  {{.Size}}' 2>/dev/null \
    | grep -i hololink || echo "(no hololink images yet -- build one, see the onboard skill)"

hr "summary"
echo "Record these answers. determinism-lab-setup needs the GPU and capture-path facts, and"
echo "determinism-lab-smoke-test needs them to describe this host by CAPABILITY rather than name."
