#!/usr/bin/env bash
#
# Build the Determinism Lab in the capability configurations NO BENCH HOST USES.
#
# Why this exists
# ---------------
# Every machine on this bench builds with the full capability set, so a
# `#ifdef HAVE_HOLOLINK` / `#ifdef HAVE_ROCE` mistake compiles everywhere we normally look
# and fails on the leanest host -- a host that, by definition, is the one we do not have.
#
# That is not hypothetical. Merging UsbBaselineApp into CriticalUnderLoadApp left the one graph
# naming BayerDemosaicOp in a branch a webcam host compiles but never takes, while
# `holoscan::ops::bayer_demosaic` was linked only under HAVE_HOLOLINK. Every bench host built and
# ran fine; a HAVE_HOLOLINK=OFF build failed at LINK with `undefined reference to vtable for
# holoscan::ops::BayerDemosaicOp`. Only building it deliberately found it.
#
# The configurations are chosen to be REAL deployments, not arbitrary flag combinations:
#
#   full          what the T7000 and Mini run
#   no-roce       a sensor bridge over UDP sockets, no RDMA NIC -- the Mini's actual capability
#   no-hololink   a Holoscan-only image, webcam front-end only -- an x86 box or a lean Spark image
#
# Usage:
#   scripts/build_matrix.sh [ssh-host]        # default: the first argument or $BUILD_HOST
#
# The build directories are scratch (build_matrix_<config>) and are removed on success, so this
# leaves the host's real ./build untouched. Run it after any change to a capability guard, to a
# CMakeLists target_link_libraries block, or to an app's operator set.

set -uo pipefail

# No default: a build host is a real machine somebody has to name. It used to default to one
# of ours, which on another lab means an ssh failure with a confusing hostname in it.
HOST="${1:-${BUILD_HOST:-}}"
if [ -z "$HOST" ]; then
  echo "usage: $0 <host>   (or BUILD_HOST=<host> $0)" >&2; exit 1
fi
IMAGE="${IMAGE:-hololink-demo:2.7.0}"
JOBS="${JOBS:-6}"

# name:cmake-flags. Empty flags means "let cmake probe", which is the normal path.
CONFIGS=(
  "full:"
  "no-roce:-DHAVE_ROCE=OFF"
  "no-hololink:-DHAVE_HOLOLINK=OFF"
)

echo "build matrix on ${HOST} (image ${IMAGE})"
echo

failed=0
for entry in "${CONFIGS[@]}"; do
  name="${entry%%:*}"
  flags="${entry#*:}"
  dir="build_matrix_${name}"

  printf '%-14s ' "${name}"

  # Configure and build in one container invocation: a second `docker run` would re-pull the
  # image cache and roughly double the wall clock for no benefit.
  log=$(ssh -o BatchMode=yes "${HOST}" \
    "docker run --rm --gpus all --runtime=nvidia -e CUDA_VISIBLE_DEVICES=0 \
      -v \$HOME/determinism-lab:/work -w /work ${IMAGE} bash -lc \
      'mkdir -p /work/${dir} && cd /work/${dir} && cmake /work/src ${flags} && cmake --build . -j ${JOBS}'" 2>&1)
  rc=$?

  if [ ${rc} -eq 0 ]; then
    echo "OK"
    # Remove from INSIDE the container. The build runs as root there, so every object it wrote is
    # root-owned on the host and a plain `ssh rm -rf` returns several hundred lines of
    # "Permission denied" while leaving the tree behind.
    ssh -o BatchMode=yes "${HOST}" \
      "docker run --rm -v \$HOME/determinism-lab:/work ${IMAGE} rm -rf /work/${dir}" >/dev/null 2>&1
  else
    echo "FAIL"
    failed=$((failed + 1))
    # Only the lines that say what broke. A full cmake log buries one `undefined reference`
    # under two hundred lines of "Built target", which is how this class of defect stays
    # unnoticed even when someone does run the build.
    echo "${log}" | grep -E "error:|undefined reference|No rule to make target|Error [0-9]" \
      | head -15 | sed 's/^/               /'
    # Left in place deliberately: the next step is always to look at it.
    echo "               (kept ~/determinism-lab/${dir} on ${HOST} for inspection)"
  fi
done

echo
if [ ${failed} -eq 0 ]; then
  echo "all ${#CONFIGS[@]} configurations build"
else
  echo "${failed}/${#CONFIGS[@]} configurations FAILED"
fi
exit ${failed}
