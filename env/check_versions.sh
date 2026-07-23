#!/usr/bin/env bash
# Stage 0 version gate — run FROM the Mac: ./check_versions.sh [host ...]
# Verifies each devkit satisfies the pinned versions in README.md.
set -u
cd "$(dirname "$0")"
HOSTS=("${@:-}")
[ -z "${HOSTS[0]}" ] && HOSTS=(t7000 mini)

FAIL=0
for h in "${HOSTS[@]}"; do
  echo "=== $h ==="
  ssh -o BatchMode=yes -o ConnectTimeout=10 "$h" '
    fail=0
    k=$(uname -r)
    case "$(hostname)" in
      spark-648b) echo "kernel: $k (non-RT by design)" ;;
      *) echo "$k" | grep -q rt && echo "kernel: $k (RT OK)" || { echo "kernel: $k MISSING -rt"; fail=1; } ;;
    esac
    d=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -1)
    [ "${d%%.*}" -ge 560 ] 2>/dev/null && echo "driver: $d (>=560 OK)" || { echo "driver: $d TOO OLD (<560)"; fail=1; }
    docker image inspect hololink-demo:2.7.0 >/dev/null 2>&1 && echo "container: hololink-demo:2.7.0 OK" || { echo "container: hololink-demo:2.7.0 MISSING"; fail=1; }
    exit $fail
  ' || FAIL=1
  # in-container checks (HSDK version + the APIs all four knobs need)
  ssh -o BatchMode=yes "$h" '
    docker run --rm --ulimit stack=33554432 hololink-demo:2.7.0 python3 - << "EOF" 2>/dev/null
import holoscan, hololink
from holoscan.resources import CudaGreenContextPool, CudaGreenContext, CudaStreamPool, ThreadPool
from holoscan.schedulers import EventBasedScheduler, MultiThreadScheduler
v = tuple(int(x) for x in holoscan.__version__.split(".")[:2])
assert v >= (4, 4), f"HSDK {holoscan.__version__} < 4.4"
print(f"HSDK {holoscan.__version__} + GreenContext/EBS/ThreadPool APIs OK")
EOF
  ' || { echo "in-container gate FAILED"; FAIL=1; }
done
exit $FAIL
