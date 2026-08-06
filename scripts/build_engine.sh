#!/usr/bin/env bash
# Build a persisted Depth Anything V2 (ViT-S, Apache-2.0) TensorRT engine for the
# GPU-load branch. We deviate from the holohub app (which lets InferenceOp build the
# engine at runtime): the fast-restart knob choreography (Stage E) cannot pay a TRT
# build on every toggle, so we build once per GPU target and persist the .engine.
#
# RESOLUTION DIAL: the AI branch runs at frame rate, so its input resolution decides how much of
# each 16.7 ms frame period it occupies -- that is the antagonist's intensity dial. We build ONE
# STATIC ENGINE PER SIZE and select at launch.
#
# Why not a single dynamic-shape engine (which was tried first): DINOv2 derives its positional
# embedding from the input dims, and torch tracing CONSTANT-FOLDS that. The exported ONNX
# declares dynamic axes -- input shape reads [1,3,'height','width'] -- but running it at any
# other size fails in the pos-embed Add:
#     "broadcast 1370 by 2705"   = (518/14)^2+1 tokens vs (728/14)^2+1 baked in
# Making it truly dynamic needs surgery on interpolate_pos_encoding inside a vendored
# dependency, which would have to be redone on every upstream bump. Per-size engines cost a
# one-off build and are exact at every size, with no dynamic-shape performance penalty.
#
# Prefer `python -m labctl build-engines`: it resolves and passes the immutable image identity.
# Expert direct invocation must run inside that exact target image with the measured GPU and set
# DETERMINISM_BUILD_IMAGE_ID=sha256:<64 hex>; an image tag alone is deliberately insufficient.
#
# Output: /work/models/depth_anything_v2_vits_<target>.engine (+ the intermediate ONNX)
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
LOCK_FILE="${REPO_ROOT}/catalog/dependency-lock.json"
CONSTRAINTS="${REPO_ROOT}/scripts/engine-python-constraints.txt"
DEPENDENCY_LOCK_SHA256=$(sha256sum "$LOCK_FILE" | awk '{print $1}')
CONSTRAINTS_SHA256=$(sha256sum "$CONSTRAINTS" | awk '{print $1}')
BUILD_IMAGE_ID="${DETERMINISM_BUILD_IMAGE_ID:-unknown}"
if [[ ! "$BUILD_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "error: DETERMINISM_BUILD_IMAGE_ID must be the immutable sha256 image ID" >&2
  echo "Use 'labctl build-engines' so image provenance is resolved automatically." >&2
  exit 1
fi
lock_value() {
  python3 - "$LOCK_FILE" "$1" <<'PY'
import json, sys
value = json.load(open(sys.argv[1], encoding="utf-8"))
for key in sys.argv[2].split("."):
    value = value[key]
print(value)
PY
}
clone_pinned() {
  local url="$1" revision="$2" destination="$3"
  git init -q "$destination"
  git -C "$destination" remote add origin "$url"
  git -C "$destination" fetch -q --depth 1 origin "$revision"
  git -C "$destination" checkout -q --detach FETCH_HEAD
  [ "$(git -C "$destination" rev-parse HEAD)" = "$revision" ] || {
    echo "error: fetched revision does not match dependency lock" >&2; exit 1;
  }
}

# CUDA DEVICE SELECTION IS NOT OPTIONAL HERE. On IGX Thor, CUDA enumerates ONE device per
# process (a documented mixed-coherency restriction), and with CUDA_VISIBLE_DEVICES UNSET that
# device is the Thor iGPU (sm_110) -- NOT the dGPU. The app runs with CUDA_VISIBLE_DEVICES=0,
# which selects the RTX PRO 6000 (sm_120). Building without pinning it produces an sm_110 engine
# that the app refuses at load:
#     "engine plan file is generated on an incompatible device, expecting compute 12.0 got 11.0"
# and, worse, silently benchmarks the wrong GPU.
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-0}"
if [ "$CUDA_VISIBLE_DEVICES" != "0" ]; then
  echo "error: field build contract requires CUDA_VISIBLE_DEVICES=0; got '$CUDA_VISIBLE_DEVICES'" >&2
  exit 1
fi
# NOTE: do NOT resolve this with `nvidia-smi -i`. nvidia-smi and CUDA index the GPUs
# DIFFERENTLY on this platform (nvidia-smi 0 = Thor iGPU, CUDA 0 = dGPU), so an nvidia-smi
# lookup reports the wrong device and reads like the build went to the iGPU when it did not.
echo "CUDA_VISIBLE_DEVICES=${CUDA_VISIBLE_DEVICES} (CUDA indexing: 0 = dGPU / sm_120, unset = Thor iGPU / sm_110)"

TARGET=dgpu           # dgpu (RTX PRO 6000) or igpu (Thor) — affects only the output name
MODEL=vits            # ViT-S: the only Apache-2.0 weights variant
OUT_DIR=/work/models
# Sizes must be multiples of 14 (ViT patch size). 518 = the model's native size.
SIZES=518,728,1036
while [ $# -gt 0 ]; do
  case "$1" in
    --gpu-target) TARGET="$2"; shift 2 ;;
    --out-dir) OUT_DIR="$2"; shift 2 ;;
    --sizes) SIZES="$2"; shift 2 ;;
    *) echo "unknown arg $1" >&2; exit 1 ;;
  esac
done
if [[ ! "$TARGET" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$ ]]; then
  echo "error: --gpu-target must be a filesystem-safe architecture label" >&2
  exit 1
fi
IFS=',' read -r -a SIZE_LIST <<< "$SIZES"
for s in "${SIZE_LIST[@]}"; do
  if [[ ! "$s" =~ ^[0-9]+$ ]] || [ "$s" -lt 14 ] || [ "$s" -gt 4096 ] \
      || [ $((s % 14)) -ne 0 ]; then
    echo "error: size $s must be a multiple of 14 between 14 and 4096" >&2; exit 1
  fi
done
echo "building ${#SIZE_LIST[@]} engine(s) for sizes: ${SIZES}"
mkdir -p "$OUT_DIR"
WORK=$(mktemp -d)
CANDIDATE=
CANDIDATE_METADATA=
PUBLISH_IN_PROGRESS=0
PUBLISH_ENGINE=
PUBLISH_METADATA=
BACKUP_ENGINE=
BACKUP_METADATA=
rollback_publication() {
  [ "$PUBLISH_IN_PROGRESS" -eq 1 ] || return 0
  rm -f -- "$PUBLISH_ENGINE" "$PUBLISH_METADATA"
  [ -z "$BACKUP_ENGINE" ] || mv -f -- "$BACKUP_ENGINE" "$PUBLISH_ENGINE"
  [ -z "$BACKUP_METADATA" ] || mv -f -- "$BACKUP_METADATA" "$PUBLISH_METADATA"
  PUBLISH_IN_PROGRESS=0
  BACKUP_ENGINE=
  BACKUP_METADATA=
}
cleanup() {
  rollback_publication
  [ -z "${CANDIDATE:-}" ] || rm -f -- "$CANDIDATE"
  [ -z "${CANDIDATE_METADATA:-}" ] || rm -f -- "$CANDIDATE_METADATA"
  rm -rf -- "$WORK"
}
trap cleanup EXIT

verify_engine_pair() {
  python3 - "$1" "$2" "$3" <<'PY'
import hashlib, json, pathlib, sys
engine, metadata, advertised_name = map(pathlib.Path, sys.argv[1:])
try:
    value = json.loads(metadata.read_text(encoding="utf-8"))
    digest = hashlib.sha256(engine.read_bytes()).hexdigest()
except (OSError, json.JSONDecodeError):
    raise SystemExit(1)
raise SystemExit(0 if (
    engine.is_file() and engine.stat().st_size > 0
    and value.get("schema") == "determinism-lab/engine-build/v1"
    and value.get("engine") == advertised_name.name
    and value.get("engine_sha256") == digest
) else 1)
PY
}

publish_engine_pair() {
  local final_engine="$1" candidate_engine="$2" candidate_metadata="$3"
  local final_metadata="${final_engine}.build.json"
  verify_engine_pair "$candidate_engine" "$candidate_metadata" "$final_engine" || return 1

  PUBLISH_ENGINE="$final_engine"
  PUBLISH_METADATA="$final_metadata"
  BACKUP_ENGINE=
  BACKUP_METADATA=
  if [ -e "$final_engine" ]; then
    BACKUP_ENGINE="${final_engine}.previous.$$"
    rm -f -- "$BACKUP_ENGINE"
    ln -- "$final_engine" "$BACKUP_ENGINE" || return 1
  fi
  if [ -e "$final_metadata" ]; then
    BACKUP_METADATA="${final_metadata}.previous.$$"
    rm -f -- "$BACKUP_METADATA"
    if ! ln -- "$final_metadata" "$BACKUP_METADATA"; then
      rm -f -- "$BACKUP_ENGINE"
      BACKUP_ENGINE=
      return 1
    fi
  fi
  PUBLISH_IN_PROGRESS=1
  if ! mv -f -- "$candidate_engine" "$final_engine"; then
    rollback_publication
    return 1
  fi
  CANDIDATE=
  if ! mv -f -- "$candidate_metadata" "$final_metadata"; then
    rollback_publication
    return 1
  fi
  CANDIDATE_METADATA=
  if ! verify_engine_pair "$final_engine" "$final_metadata" "$final_engine"; then
    rollback_publication
    return 1
  fi
  rm -f -- "$BACKUP_ENGINE" "$BACKUP_METADATA"
  BACKUP_ENGINE=
  BACKUP_METADATA=
  PUBLISH_IN_PROGRESS=0
}
cd "$WORK"

echo "== [1/3] fetch Depth Anything V2 (${MODEL}) + exporter"
# The FULL depth_anything_v2 package (with the dinov2 backbone) is only in the official
# DepthAnything repo; the tensorrt repo ships a stripped copy + the export_v2.py exporter.
python3 -m pip install -q --constraint "$CONSTRAINTS" --report "${OUT_DIR}/engine-python-install-report.json" \
  onnx onnx-graphsurgeon onnxscript opencv-python-headless torch torchvision onnxruntime
python3 -m pip freeze --all > "${OUT_DIR}/engine-python-freeze.txt"
DA2_URL=$(lock_value repositories.depth_anything_v2.url)
DA2_REV=$(lock_value repositories.depth_anything_v2.revision)
EXPORTER_URL=$(lock_value repositories.depth_anything_v2_tensorrt.url)
EXPORTER_REV=$(lock_value repositories.depth_anything_v2_tensorrt.revision)
clone_pinned "$DA2_URL" "$DA2_REV" Depth-Anything-V2
clone_pinned "$EXPORTER_URL" "$EXPORTER_REV" depth-anything-tensorrt
cp depth-anything-tensorrt/depth_anything_v2/export_v2.py Depth-Anything-V2/
cd Depth-Anything-V2                 # full package (incl. dinov2) importable from here
mkdir -p checkpoints
MODEL_REPO=$(lock_value models.depth_anything_v2_vits.repository)
MODEL_REV=$(lock_value models.depth_anything_v2_vits.revision)
MODEL_SHA=$(lock_value models.depth_anything_v2_vits.sha256)
curl --fail --location --retry 3 -o checkpoints/depth_anything_v2_${MODEL}.pth \
  "https://huggingface.co/${MODEL_REPO}/resolve/${MODEL_REV}/depth_anything_v2_${MODEL}.pth?download=true"
printf '%s  %s\n' "$MODEL_SHA" "checkpoints/depth_anything_v2_${MODEL}.pth" | sha256sum -c -

echo "== [2/4] force the legacy ONNX tracer"
# Newer torch defaults to the dynamo exporter, which internally converts the graph to opset 17
# no matter what opset_version you ask for -- and onnx's version converter has no Resize adapter
# for 17, so the export dies with:
#     RuntimeError: adapter_lookup: No Adapter To Version $17 for Resize
# The legacy TorchScript exporter honours opset 11 directly. Signature-guarded so this still
# works on torch versions predating the `dynamo` kwarg.
python3 - <<'PATCH'
import pathlib
p = pathlib.Path("export_v2.py")
s = p.read_text()
old = ('torch.onnx.export(depth_anything, dummy_input, onnx_path, opset_version=11,'
       ' input_names=["input"], output_names=["output"], verbose=True)')
assert old in s, "export call not found — upstream exporter changed"
s = s.replace(old,
    'import inspect as _insp\n    '
    '_kw = {"dynamo": False} if "dynamo" in'
    ' _insp.signature(torch.onnx.export).parameters else {}\n    '
    'torch.onnx.export(depth_anything, dummy_input, onnx_path, opset_version=11,'
    ' input_names=["input"], output_names=["output"], verbose=False, **_kw)')
p.write_text(s)
print("exporter patched: legacy tracer, opset 11")
PATCH

echo "== [3/4] fetch graph_surgeon (HSDK InferenceOp compatibility)"
HSDK_REV=$(lock_value repositories.holoscan_sdk.revision)
curl --fail --location --retry 3 -o graph_surgeon.py \
  "https://raw.githubusercontent.com/nvidia-holoscan/holoscan-sdk/${HSDK_REV}/scripts/graph_surgeon.py"

echo "== [4/4] export + build one fp16 engine per size"
FAILED_SIZES=()
for SIZE in "${SIZE_LIST[@]}"; do
  echo "-- ${SIZE}x${SIZE} --------------------------------------------------"
  ENGINE="${OUT_DIR}/depth_anything_v2_${MODEL}_${TARGET}_${SIZE}.engine"
  if [ -s "${ENGINE}" ] && [ -s "${ENGINE}.build.json" ] \
      && python3 - "$ENGINE" "${ENGINE}.build.json" "$TARGET" "$SIZE" "$DA2_REV" \
          "$EXPORTER_REV" "$MODEL_REPO" "$MODEL_REV" "$MODEL_SHA" "$HSDK_REV" \
          "$DEPENDENCY_LOCK_SHA256" "$CONSTRAINTS_SHA256" "$BUILD_IMAGE_ID" <<'VALIDATE'
import hashlib, json, pathlib, sys
(engine, metadata, target, size, source_rev, exporter_rev, model_repo, model_rev,
 model_sha, graph_surgeon_rev, lock_sha, constraints_sha, image_id) = sys.argv[1:]
path = pathlib.Path(engine)
try:
    value = json.loads(pathlib.Path(metadata).read_text(encoding="utf-8"))
except (OSError, json.JSONDecodeError):
    raise SystemExit(1)
expected = {
    "schema": "determinism-lab/engine-build/v1",
    "engine": path.name,
    "engine_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    "gpu_target": target,
    "input_size": int(size),
    "source_revision": source_rev,
    "exporter_revision": exporter_rev,
    "model_repository": model_repo,
    "model_revision": model_rev,
    "model_sha256": model_sha,
    "graph_surgeon_revision": graph_surgeon_rev,
    "dependency_lock_sha256": lock_sha,
    "constraints_sha256": constraints_sha,
    "image_id": image_id,
    "cuda_visible_devices": "0",
}
raise SystemExit(0 if all(value.get(k) == v for k, v in expected.items()) else 1)
VALIDATE
  then
    echo "   verified engine and build metadata already exist, skipping"
    continue
  fi
  # export_v2.py bakes the traced size into the graph (see the header note), so each size needs
  # its own export as well as its own engine.
  PYTHONPATH="$PWD" python3 export_v2.py --encoder ${MODEL} --input-size ${SIZE} >/dev/null
  ONNX="${OUT_DIR}/depth_anything_v2_${MODEL}_${SIZE}.onnx"
  python3 ./graph_surgeon.py depth_anything_v2_${MODEL}.onnx "${ONNX}" >/dev/null

  ENGINE="${OUT_DIR}/depth_anything_v2_${MODEL}_${TARGET}_${SIZE}.engine"
  CANDIDATE="${ENGINE}.candidate.$$"
  rm -f -- "${CANDIDATE}"
  BUILD_LOG="${WORK}/trt-build-${SIZE}.log"
  if ! trtexec --onnx="${ONNX}" --saveEngine="${CANDIDATE}" --fp16 --skipInference \
       >"${BUILD_LOG}" 2>&1 || [ ! -s "${CANDIDATE}" ]; then
    rm -f -- "${CANDIDATE}"
    echo "   FAILED to build engine for ${SIZE}" >&2
    tail -15 "${BUILD_LOG}" >&2 || true
    FAILED_SIZES+=("${SIZE}")
    continue
  fi
  # Runtime-validate the staged plan before it can replace an existing known-good engine.
  RUNTIME_LOG="${WORK}/trt-runtime-${SIZE}.log"
  if ! trtexec --loadEngine="${CANDIDATE}" --iterations=50 >"${RUNTIME_LOG}" 2>&1; then
    echo "   FAILED to load/run the newly serialized candidate for ${SIZE}" >&2
    tail -15 "${RUNTIME_LOG}" >&2 || true
    rm -f -- "${CANDIDATE}"
    CANDIDATE=
    FAILED_SIZES+=("${SIZE}:runtime")
    continue
  fi

  CANDIDATE_METADATA="${CANDIDATE}.build.json"
  if ! python3 - "$CANDIDATE_METADATA" "$CANDIDATE" "$ENGINE" "$TARGET" "$SIZE" "$DA2_REV" \
    "$EXPORTER_REV" "$MODEL_REPO" "$MODEL_REV" "$MODEL_SHA" "$HSDK_REV" "$DEPENDENCY_LOCK_SHA256" \
    "$CONSTRAINTS_SHA256" "$BUILD_IMAGE_ID" <<'PY'
import datetime, hashlib, json, os, pathlib, sys
(
    out, engine, advertised_engine, target, size, source_rev, exporter_rev, model_repo, model_rev,
    model_sha, graph_surgeon_rev, lock_sha, constraints_sha, image_id,
) = sys.argv[1:]
path = pathlib.Path(engine)
payload = {
    "schema": "determinism-lab/engine-build/v1",
    "built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "engine": pathlib.Path(advertised_engine).name,
    "engine_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    "gpu_target": target,
    "input_size": int(size),
    "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
    "source_revision": source_rev,
    "exporter_revision": exporter_rev,
    "model_repository": model_repo,
    "model_revision": model_rev,
    "model_sha256": model_sha,
    "graph_surgeon_revision": graph_surgeon_rev,
    "dependency_lock_sha256": lock_sha,
    "constraints_sha256": constraints_sha,
    "image_id": image_id,
}
destination = pathlib.Path(out)
temporary = destination.with_name(destination.name + f".{os.getpid()}.tmp")
temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
os.replace(temporary, destination)
PY
  then
    echo "   FAILED to create candidate metadata for ${SIZE}" >&2
    rm -f -- "$CANDIDATE" "$CANDIDATE_METADATA"
    CANDIDATE=
    CANDIDATE_METADATA=
    FAILED_SIZES+=("${SIZE}:metadata")
    continue
  fi
  if ! publish_engine_pair "$ENGINE" "$CANDIDATE" "$CANDIDATE_METADATA"; then
    echo "   FAILED to atomically publish the verified engine for ${SIZE}" >&2
    rm -f -- "$CANDIDATE" "$CANDIDATE_METADATA"
    CANDIDATE=
    CANDIDATE_METADATA=
    FAILED_SIZES+=("${SIZE}:publish")
    continue
  fi
  # Median inference time = how much of the 16.7 ms frame budget this resolution consumes,
  # i.e. the AI branch's duty cycle at 60 fps.
  # `|| true`: with `set -e -o pipefail`, a grep that finds no match aborts the whole script.
  # That silently killed a 3-size build after the first engine.
  ms=$(grep -oE "median: [0-9.]+ ms" "${RUNTIME_LOG}" \
       | head -1 | grep -oE "[0-9.]+" || true)
  duty=$(python3 -c "print(f'{100*${ms:-0}/16.7:.0f}')" 2>/dev/null || echo "?")
  printf "   engine: %s\n   %sx%s: %s ms/inference -> ~%s%% of the 16.7 ms frame budget\n" \
         "$(basename "${ENGINE}")" "${SIZE}" "${SIZE}" "${ms:-?}" "${duty}"
done

echo "== built engines =="
ls -la "${OUT_DIR}"/depth_anything_v2_${MODEL}_${TARGET}_*.engine 2>/dev/null || true
if [ "${#FAILED_SIZES[@]}" -ne 0 ]; then
  printf 'error: requested engine build failed for size(s): %s\n' "${FAILED_SIZES[*]}" >&2
  exit 1
fi
for SIZE in "${SIZE_LIST[@]}"; do
  test -s "${OUT_DIR}/depth_anything_v2_${MODEL}_${TARGET}_${SIZE}.engine"
  test -s "${OUT_DIR}/depth_anything_v2_${MODEL}_${TARGET}_${SIZE}.engine.build.json"
done
