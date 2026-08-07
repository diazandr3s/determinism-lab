#!/usr/bin/env bash
# Known-good owner wrapper for the finite Python Holoscan example.
set -Eeuo pipefail
umask 077

root="$HOME/determinism-lab"
workspace=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
results="$root/results"
[ -d "$root/labctl" ] && [ ! -L "$root" ] && [ -d "$results" ] || {
  echo "run-in-container.sh: deploy Determinism Lab before running this example" >&2
  exit 2
}
image=${DETERMINISM_LAB_RUNTIME_IMAGE_ID:-}
[[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || {
  echo "run-in-container.sh: the approved immutable runtime image ID is missing" >&2
  exit 2
}
observed_image=$(docker image inspect --format '{{.Id}}' "$image" 2>/dev/null || true)
[ "$observed_image" = "$image" ] || {
  echo "run-in-container.sh: the approved immutable runtime image is unavailable" >&2
  exit 2
}
command -v timeout >/dev/null 2>&1 || {
  echo "run-in-container.sh: GNU timeout is required for bounded container cleanup" >&2
  exit 2
}

temporary_base=${TMPDIR:-/tmp}
[ -d "$temporary_base" ] && [ ! -L "$temporary_base" ] || {
  echo "run-in-container.sh: TMPDIR must name a real directory" >&2
  exit 2
}
runtime_dir=$(mktemp -d "$temporary_base/determinism-lab-holoscan.XXXXXXXX")
cidfile="$runtime_dir/container.cid"
docker_pid=""

stop_docker_client() {
  [ -n "$docker_pid" ] && kill -0 "$docker_pid" 2>/dev/null || return 0
  kill -TERM "$docker_pid" 2>/dev/null || true
  for _attempt in 1 2 3 4 5; do
    if ! kill -0 "$docker_pid" 2>/dev/null; then
      wait "$docker_pid" 2>/dev/null || true
      return 0
    fi
    sleep 0.1
  done
  kill -KILL "$docker_pid" 2>/dev/null || true
  wait "$docker_pid" 2>/dev/null || true
}

cleanup() {
  status=$?
  trap - EXIT HUP INT TERM
  stop_docker_client
  if [ -s "$cidfile" ]; then
    IFS= read -r container_id < "$cidfile" || container_id=""
    if [[ "$container_id" =~ ^[0-9a-f]{64}$ ]]; then
      timeout --signal=TERM --kill-after=1s 2s \
        docker rm --force "$container_id" >/dev/null 2>&1 || true
    else
      echo "run-in-container.sh: refusing to remove a container with an invalid cidfile" >&2
    fi
  fi
  rm -f -- "$cidfile"
  rmdir -- "$runtime_dir" 2>/dev/null || true
  return "$status"
}

trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

environment=(--env PYTHONDONTWRITEBYTECODE=1)
for name in \
  DETERMINISM_LAB_INSTRUMENTATION DETERMINISM_LAB_HOST_SPAN_PATH \
  DETERMINISM_LAB_HOST_SPAN_MAX_RECORDS DETERMINISM_LAB_HOST_SPAN_IDS \
  DETERMINISM_LAB_EXPECTED_SAMPLES DETERMINISM_LAB_SAMPLE_START \
  DETERMINISM_LAB_RUN_ID DETERMINISM_LAB_EFFECTIVE_SOURCE \
  DETERMINISM_LAB_SOURCE_BINDING_SHA256 DETERMINISM_LAB_APPROVAL_REQUEST_SHA256 \
  DETERMINISM_LAB_RUNTIME_IMAGE_ID; do
  if [ -n "${!name:-}" ]; then
    environment+=(--env "$name")
  fi
done

docker run --rm --cidfile "$cidfile" --runtime=nvidia --network=none \
  --user "$(id -u):$(id -g)" \
  --workdir /workspace \
  --volume "$workspace:/workspace:ro" \
  --volume "$root/labctl:/opt/determinism-lab/labctl:ro" \
  --volume "$results:$results:rw" \
  --env PYTHONPATH=/opt/determinism-lab \
  --env HOME=/tmp \
  "${environment[@]}" \
  --entrypoint python3 \
  "$image" /workspace/app.py "$@" &
docker_pid=$!

if wait "$docker_pid"; then
  status=0
else
  status=$?
fi
docker_pid=""
exit "$status"
