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
runtime_dir=""
cidfile=""
docker_pid=""
run_token=""
container_name=""
container_owner="determinism-lab-host-span-v1"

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

cleanup_container() {
  local cidfile_id="" container_id="" observed_owner="" observed_token=""
  local observed_image="" _attempt max_attempts=1
  if [ -n "$cidfile" ] && [ -s "$cidfile" ]; then
    IFS= read -r cidfile_id < "$cidfile" || true
    if [ -n "$cidfile_id" ] && ! [[ "$cidfile_id" =~ ^[0-9a-f]{64}$ ]]; then
      echo "run-in-container.sh: partial/invalid cidfile; checking the labeled container name" >&2
      cidfile_id=""
    fi
  fi
  [ -n "$container_name" ] || return 0

  # The Docker client can be killed while the daemon is still creating the container.  Retry the
  # exact random name briefly, then validate both labels and the immutable image before removal.
  [ -z "$docker_pid" ] || max_attempts=10
  for ((_attempt = 1; _attempt <= max_attempts; _attempt++)); do
    container_id=$(timeout --signal=TERM --kill-after=1s 2s \
      docker container inspect --format '{{.Id}}' "$container_name" 2>/dev/null || true)
    [ -n "$container_id" ] && break
    [ "$_attempt" -eq "$max_attempts" ] || sleep 0.1
  done
  [ -n "$container_id" ] || return 0
  if ! [[ "$container_id" =~ ^[0-9a-f]{64}$ ]]; then
    echo "run-in-container.sh: labeled container returned an invalid identity" >&2
    return 1
  fi
  observed_owner=$(timeout --signal=TERM --kill-after=1s 2s \
    docker container inspect --format \
      '{{ index .Config.Labels "io.determinism-lab.owner" }}' \
      "$container_name" 2>/dev/null || true)
  observed_token=$(timeout --signal=TERM --kill-after=1s 2s \
    docker container inspect --format \
      '{{ index .Config.Labels "io.determinism-lab.run-token" }}' \
      "$container_name" 2>/dev/null || true)
  observed_image=$(timeout --signal=TERM --kill-after=1s 2s \
    docker container inspect --format '{{.Image}}' "$container_name" 2>/dev/null || true)
  if [ "$observed_owner" != "$container_owner" ] \
      || [ "$observed_token" != "$run_token" ] \
      || [ "$observed_image" != "$image" ] \
      || { [ -n "$cidfile_id" ] && [ "$cidfile_id" != "$container_id" ]; }; then
    echo "run-in-container.sh: refusing to remove a container whose bound identity changed" >&2
    return 1
  fi
  timeout --signal=TERM --kill-after=1s 2s \
    docker rm --force "$container_id" >/dev/null 2>&1
}

cleanup() {
  local status=$? cleanup_ok=1
  trap - EXIT HUP INT TERM
  stop_docker_client
  if ! cleanup_container; then
    cleanup_ok=0
    echo "run-in-container.sh: container cleanup failed; retaining runtime evidence" >&2
  fi
  if [ "$cleanup_ok" -eq 1 ]; then
    [ -z "$cidfile" ] || rm -f -- "$cidfile"
    [ -z "$runtime_dir" ] || rmdir -- "$runtime_dir" 2>/dev/null || true
  elif [ "$status" -eq 0 ]; then
    status=1
  fi
  return "$status"
}

trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

runtime_dir=$(mktemp -d "$temporary_base/determinism-lab-holoscan.XXXXXXXX")
cidfile="$runtime_dir/container.cid"
run_token=${runtime_dir##*.}
if ! [[ "$run_token" =~ ^[A-Za-z0-9]{8}$ ]]; then
  echo "run-in-container.sh: temporary directory did not provide a safe run token" >&2
  exit 2
fi
container_name="determinism-lab-host-span-$run_token"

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

docker run --rm --cidfile "$cidfile" --name "$container_name" \
  --label "io.determinism-lab.owner=$container_owner" \
  --label "io.determinism-lab.run-token=$run_token" \
  --runtime=nvidia --network=none \
  --ulimit stack=33554432 \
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
