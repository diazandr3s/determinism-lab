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
