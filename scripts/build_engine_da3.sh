#!/usr/bin/env bash
# Evaluate Depth Anything V3 as the AI workload, aiming for ONE dynamic-shape engine.
#
# Why DA3 over DA2 (which needs one static engine per resolution):
#   - its ONNX export advertises dynamic batch/height/width by default
#   - the Apache-2.0 variants go much further up: DA3-SMALL 80M and DA3-BASE 120M, vs DA2 where
#     only the 25M ViT-S was Apache (Base/Large were CC-BY-NC). A heavier permissively-licensed
#     model is exactly what the antagonist needs.
#
# The dynamic claim is VERIFIED, not trusted: DA2's export also declared dynamic axes and still
# only worked at the traced size (its pos-embed was constant-folded -> "broadcast 1370 by 2705").
# This script runs the exported graph under onnxruntime at several sizes and refuses to build an
# engine for a model that does not genuinely generalise.
#
# Prefer `python -m labctl build-engines`: it resolves and passes the immutable image identity.
# Expert direct invocation must run inside that exact target image with the measured GPU and set
# DETERMINISM_BUILD_IMAGE_ID=sha256:<64 hex>; an image tag alone is deliberately insufficient.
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

TARGET=dgpu
MODELS="DA3-SMALL,DA3-BASE"     # both Apache-2.0; LARGE/GIANT are CC-BY-NC, deliberately excluded
OUT_DIR=/work/models
# Resolutions must be multiples of 14 (ViT patch size). 504 is DA3's default process-res.
MIN_RES=294
OPT_RES=714
MAX_RES=1400
BENCH_RES="294,504,714,1008,1400"
while [ $# -gt 0 ]; do
  case "$1" in
    --gpu-target) TARGET="$2"; shift 2 ;;
    --models) MODELS="$2"; shift 2 ;;
    --out-dir) OUT_DIR="$2"; shift 2 ;;
    --min-res) MIN_RES="$2"; shift 2 ;;
    --opt-res) OPT_RES="$2"; shift 2 ;;
    --max-res) MAX_RES="$2"; shift 2 ;;
    *) echo "unknown arg $1" >&2; exit 1 ;;
  esac
done
if [[ ! "$TARGET" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$ ]]; then
  echo "error: --gpu-target must be a filesystem-safe architecture label" >&2
  exit 1
fi
for value in "$MIN_RES" "$OPT_RES" "$MAX_RES"; do
  if [[ ! "$value" =~ ^[0-9]+$ ]] || [ "$value" -lt 14 ] || [ "$value" -gt 4096 ] \
      || [ $((value % 14)) -ne 0 ]; then
    echo "error: engine profile sizes must be multiples of 14 between 14 and 4096" >&2
    exit 1
  fi
done
if [ "$MIN_RES" -gt "$OPT_RES" ] || [ "$OPT_RES" -gt "$MAX_RES" ]; then
  echo "error: expected --min-res <= --opt-res <= --max-res" >&2
  exit 1
fi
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

echo "== [1/5] fetch the DA3 ONNX exporter"
DA3_URL=$(lock_value repositories.depth_anything_v3_onnx.url)
DA3_REV=$(lock_value repositories.depth_anything_v3_onnx.revision)
HSDK_REV=$(lock_value repositories.holoscan_sdk.revision)
clone_pinned "$DA3_URL" "$DA3_REV" Depth-Anything-3-Onnx
cd Depth-Anything-3-Onnx
python3 -m pip install -q --constraint "$CONSTRAINTS" \
  --report "${OUT_DIR}/engine-python-install-report.json" \
  -r requirements.txt addict timm safetensors onnx-graphsurgeon onnxscript
# requirements.txt misses transitive deps of the vendored depth_anything_3 package; the export
# died on "ModuleNotFoundError: No module named 'addict'". They are explicit and constrained above.
# Prove the pinned validator can consume and execute the ONNX IR emitted by the pinned exporter
# before downloading or exporting either large model. This catches dependency resolver drift and
# the exact IR12/ORT-IR10 mismatch that a fresh T7000 qualification exposed.
python3 - <<'IR_COMPAT'
import numpy as np
import onnx
import onnxruntime as ort
from onnx import TensorProto, helper

assert onnx.__version__ == "1.19.1", onnx.__version__
assert ort.__version__ == "1.24.4", ort.__version__
x = helper.make_tensor_value_info("x", TensorProto.FLOAT, [1])
y = helper.make_tensor_value_info("y", TensorProto.FLOAT, [1])
graph = helper.make_graph([helper.make_node("Identity", ["x"], ["y"])],
                          "determinism_lab_ir12_probe", [x], [y])
model = helper.make_model(
    graph, opset_imports=[helper.make_operatorsetid("", 17)], ir_version=12)
onnx.checker.check_model(model, full_check=True)
session = ort.InferenceSession(model.SerializeToString(), providers=["CPUExecutionProvider"])
actual = session.run(None, {"x": np.array([3], dtype=np.float32)})[0]
np.testing.assert_array_equal(actual, np.array([3], dtype=np.float32))
print("ONNX IR12 compatibility probe: PASS (onnx 1.19.1, onnxruntime 1.24.4)")
IR_COMPAT
python3 -m pip freeze --all > "${OUT_DIR}/engine-python-freeze.txt"

IFS=',' read -r -a MODEL_LIST <<< "$MODELS"
FAILED_MODELS=()
for M in "${MODEL_LIST[@]}"; do
  case "$M" in
    DA3-SMALL|DA3-BASE) ;;
    *) echo "error: unsupported or non-field-approved model '$M'" >&2; exit 1 ;;
  esac
  echo ""
  echo "############ ${M} ############"
  ONNX="${OUT_DIR}/da3_${M}.onnx"

  echo "== [2/5] export ONNX (dynamic axes are the default; opset 17)"
  MODEL_REPO=$(lock_value "models.${M}.repository")
  MODEL_REV=$(lock_value "models.${M}.revision")
  HF_HOME="${HF_HOME:-${OUT_DIR}/.hf-cache}"
  export HF_HOME
  MODEL_DIR=$(python3 - "$MODEL_REPO" "$MODEL_REV" <<'PY'
import sys
from huggingface_hub import snapshot_download
print(snapshot_download(repo_id=sys.argv[1], revision=sys.argv[2]))
PY
)
  if ! python3 export_onnx.py --model "$MODEL_DIR" --process-res "${OPT_RES}" \
       --output "${ONNX}" 2>&1 | tail -5; then
    echo "   EXPORT FAILED for ${M}" >&2; FAILED_MODELS+=("${M}:export"); continue
  fi
  if [ ! -s "${ONNX}" ]; then
    echo "   no ONNX produced for ${M}" >&2; FAILED_MODELS+=("${M}:onnx"); continue
  fi

  # HSDK's InferenceOp feeds tensors in Holoscan's layout; without this the model rejects the
  # FormatConverter output with "Input tensor preprocessed has rank: 3, Model expects rank 4".
  # The DA2 path always did this; the DA3 path originally skipped it.
  echo "== [2b/5] graph_surgeon for HSDK InferenceOp compatibility"
  if [ ! -f graph_surgeon.py ]; then
    curl --fail --location --retry 3 -o graph_surgeon.py \
      "https://raw.githubusercontent.com/nvidia-holoscan/holoscan-sdk/${HSDK_REV}/scripts/graph_surgeon.py"
  fi
  python3 ./graph_surgeon.py "${ONNX}" "${ONNX}" >/dev/null

  # Make the graph input RANK 3 (H,W,C) to match what Holoscan actually hands to holoinfer.
  #
  # Why: on the DYNAMIC path holoinfer forwards the Holoscan tensor's dims to
  # IExecutionContext::setInputShape verbatim. Holoscan tensors are HWC (rank 3) while the
  # engine binding is (1,H,W,C) (rank 4), so TRT rejects it:
  #     setInputShape: Error Code 3: condition: engineDims.nbDims == dims.nbDims
  # The STATIC path never calls setInputShape, which is why the DA2 static engines tolerate the
  # same mismatch and this only bites the one-engine dynamic build.
  #
  # So we expose a rank-3 input and immediately Unsqueeze it back to the rank-4 the network
  # wants. The batch dim is reintroduced INSIDE the graph, costing one no-op reshape, and
  # height/width stay symbolic — we keep exactly one engine across all resolutions.
  python3 - "${ONNX}" <<'RANK3'
import sys, numpy as np, onnx
from onnx import helper, numpy_helper

path = sys.argv[1]
m = onnx.load(path)
g = m.graph
inp = g.input[0]
dims = list(inp.type.tensor_type.shape.dim)
if len(dims) != 4:
    print(f"   input is already rank {len(dims)}; leaving it alone")
    sys.exit(0)

outer = inp.name                 # what holoinfer will bind (rank 3)
inner = outer + "_batched"       # what the network consumes (rank 4)

# every consumer of the old input now reads the unsqueezed tensor instead
for node in g.node:
    for i, x in enumerate(node.input):
        if x == outer:
            node.input[i] = inner

# rank-3 view of the original shape, dropping the leading batch dim
tail = [(d.dim_value if d.HasField("dim_value") else (d.dim_param or None)) for d in dims[1:]]
new_in = helper.make_tensor_value_info(outer, inp.type.tensor_type.elem_type, tail)
g.input.remove(inp)
g.input.insert(0, new_in)

# Unsqueeze(axis=0). Opset >= 13 takes axes as an input tensor, not an attribute.
axes = numpy_helper.from_array(np.array([0], dtype=np.int64), name=outer + "_axes0")
g.initializer.append(axes)
g.node.insert(0, helper.make_node("Unsqueeze", [outer, outer + "_axes0"], [inner],
                                  name="batchify_for_holoinfer"))

opsets = [(item.domain, item.version) for item in m.opset_import]
if m.ir_version != 12 or opsets != [("", 17)]:
    raise SystemExit(
        f"unexpected post-surgery ONNX contract: IR={m.ir_version}, opsets={opsets}")
onnx.checker.check_model(m, full_check=True)
onnx.save(m, path)
print(f"   input {outer} is now rank 3 {tail}; batch restored inside the graph")
RANK3

  # NOTE the ordering: verification runs on the POST-surgery graph, because that is what actually
  # gets built into the engine — graph_surgeon could in principle re-freeze the dynamic axes.
  echo "== [3/5] inspect I/O + VERIFY the graph really accepts other sizes"
  # Prints the input name TRT needs for its profile, and proves the graph generalises before we
  # spend minutes building an engine that might only work at one size.
  if ! python3 - "${ONNX}" "${MIN_RES}" "${OPT_RES}" "${MAX_RES}" <<'VERIFY'
import sys, numpy as np, onnxruntime as ort
onnx_path, lo, opt, hi = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
sess = ort.InferenceSession(onnx_path, providers=["CPUExecutionProvider"])
ins, outs = sess.get_inputs(), sess.get_outputs()
for i in ins:
    print(f"   input : {i.name} {i.shape} {i.type}")
for o in outs:
    print(f"   output: {o.name} {o.shape}")
if len(ins) != 1:
    print(f"   NOTE: {len(ins)} inputs — the InferenceOp config will need all of them")
name = ins[0].name
# Build the probe tensor from the DECLARED shape rather than assuming NCHW: graph_surgeon
# rewrites the model to Holoscan's NHWC layout (and renames the input), so a hard-coded
# (1,3,s,s) probe reports a false failure on a perfectly good graph.
decl = ins[0].shape
def probe_shape(side):
    out = []
    for d in decl:
        if isinstance(d, int):
            out.append(d)              # fixed dim (e.g. the channel count)
        elif "batch" in str(d).lower():
            out.append(1)              # batch, wherever it sits
        else:
            out.append(side)           # symbolic height/width
    return tuple(out)
ok = True
for s in (lo, opt, hi):
    shp = probe_shape(s)
    try:
        out = sess.run(None, {name: np.zeros(shp, np.float32)})[0]
        print(f"   {s}x{s} (fed {shp}) -> {out.shape}  OK")
    except Exception as e:
        print(f"   {s}x{s} (fed {shp}) FAILED: {str(e)[:150]}")
        ok = False
print("DYNAMIC_VERIFIED" if ok else "DYNAMIC_BROKEN")
sys.exit(0 if ok else 1)
VERIFY
  then
    echo "   ${M}: dynamic shapes DO NOT generalise — would need one engine per size" >&2
    FAILED_MODELS+=("${M}:dynamic-verification")
    continue
  fi

  IN_NAME=$(python3 -c "import onnxruntime as ort,sys; print(ort.InferenceSession(sys.argv[1], providers=['CPUExecutionProvider']).get_inputs()[0].name)" "${ONNX}")
  # NHWC after graph_surgeon, NCHW straight from the exporter -- ask the graph, do not assume.
  LAYOUT=$(python3 -c "
import onnxruntime as ort, sys
sh = ort.InferenceSession(sys.argv[1], providers=['CPUExecutionProvider']).get_inputs()[0].shape
print('nhwc' if isinstance(sh[-1], int) and sh[-1] == 3 else 'nchw')" "${ONNX}")
  # Build the profile shape string from the graph's own declared shape: after the rank-3
  # surgery there is no leading batch dim, and a hard-coded "1x..." would put TRT's profile at a
  # different rank than the binding -- the very mismatch this build is fixing.
  shape_for() { python3 -c "
import onnxruntime as ort, sys
side = int(sys.argv[2])
sh = ort.InferenceSession(sys.argv[1], providers=['CPUExecutionProvider']).get_inputs()[0].shape
print('x'.join(str(d) if isinstance(d, int)
                else ('1' if 'batch' in str(d).lower() else str(side)) for d in sh))" "${ONNX}" "$1"; }
  echo "   input layout: ${LAYOUT} (name ${IN_NAME}), profile shape at ${OPT_RES}: $(shape_for ${OPT_RES})"

  echo "== [4/5] build ONE fp16 engine with an optimization profile (${MIN_RES}/${OPT_RES}/${MAX_RES})"
  ENGINE="${OUT_DIR}/da3_${M}_${TARGET}.engine"
  CANDIDATE="${ENGINE}.candidate.$$"
  rm -f -- "${CANDIDATE}"
  if ! trtexec --onnx="${ONNX}" --saveEngine="${CANDIDATE}" --fp16 --skipInference \
        --minShapes="${IN_NAME}:$(shape_for ${MIN_RES})" \
        --optShapes="${IN_NAME}:$(shape_for ${OPT_RES})" \
        --maxShapes="${IN_NAME}:$(shape_for ${MAX_RES})" >"${WORK}/trt_${M}.log" 2>&1; then
    rm -f -- "${CANDIDATE}"
    echo "   TRT BUILD FAILED — tail of log:" >&2
    tail -15 "${WORK}/trt_${M}.log" >&2
    FAILED_MODELS+=("${M}:tensorrt")
    continue
  fi
  if [ ! -s "${CANDIDATE}" ]; then
    rm -f -- "${CANDIDATE}"
    echo "   engine empty for ${M}" >&2
    FAILED_MODELS+=("${M}:empty-engine")
    continue
  fi
  echo "== [5/5] benchmark across the profile (duty cycle at 60 fps = ms / 16.7)"
  IFS=',' read -r -a BR <<< "$BENCH_RES"
  RUNTIME_FAILED=0
  for s in "${BR[@]}"; do
    [ "$s" -lt "$MIN_RES" ] && continue
    [ "$s" -gt "$MAX_RES" ] && continue
    # This trtexec prints "GPU latency: X ms" per interval and no "median:" line -- matching on
    # "median:" silently produced FAIL for every size. Take the median of the samples instead.
    RUNTIME_LOG="${WORK}/trt-runtime-${M}-${s}.log"
    if ! trtexec --loadEngine="${CANDIDATE}" --shapes="${IN_NAME}:$(shape_for ${s})" \
         --iterations=50 >"${RUNTIME_LOG}" 2>&1; then
      echo "   ${s}x${s}: serialized-engine runtime validation FAILED" >&2
      tail -15 "${RUNTIME_LOG}" >&2 || true
      RUNTIME_FAILED=1
      continue
    fi
    ms=$(grep -oE "GPU latency: [0-9.]+" "${RUNTIME_LOG}" | grep -oE "[0-9.]+$" \
         | python3 -c "
import sys
v = sorted(float(x) for x in sys.stdin if x.strip())
print(f'{v[len(v)//2]:.2f}' if v else '')" 2>/dev/null || true)
    duty=$(python3 -c "print(f'{100*${ms:-0}/16.7:.0f}')" 2>/dev/null || echo "?")
    printf "   %-5s : %-8s ms/inference -> ~%s%% of the 16.7 ms frame budget\n" \
           "${s}" "${ms:-FAIL}" "${duty}"
  done
  if [ "$RUNTIME_FAILED" -ne 0 ]; then
    rm -f -- "${CANDIDATE}"
    CANDIDATE=
    FAILED_MODELS+=("${M}:runtime-validation")
    continue
  fi

  ONNX_VERSION=$(python3 -c 'import onnx; print(onnx.__version__)')
  ONNXRUNTIME_VERSION=$(python3 -c 'import onnxruntime; print(onnxruntime.__version__)')
  ONNX_IR_VERSION=$(python3 -c 'import onnx,sys; print(onnx.load(sys.argv[1], load_external_data=False).ir_version)' "${ONNX}")
  ONNX_OPSETS_JSON=$(python3 -c '
import json, onnx, sys
m = onnx.load(sys.argv[1], load_external_data=False)
print(json.dumps([{"domain": item.domain, "version": int(item.version)}
                  for item in m.opset_import], separators=(",", ":"), sort_keys=True))
' "${ONNX}")
  CANDIDATE_METADATA="${CANDIDATE}.build.json"
  if ! python3 - "$CANDIDATE_METADATA" "$CANDIDATE" "$ENGINE" "$TARGET" "$M" "$DA3_REV" "$MODEL_REPO" \
    "$MODEL_REV" "$HSDK_REV" "$MIN_RES" "$OPT_RES" "$MAX_RES" \
    "$DEPENDENCY_LOCK_SHA256" "$CONSTRAINTS_SHA256" "$BUILD_IMAGE_ID" \
    "$ONNX_VERSION" "$ONNXRUNTIME_VERSION" "$ONNX_IR_VERSION" "$ONNX_OPSETS_JSON" <<'PY'
import datetime, hashlib, json, os, pathlib, sys
(
    out, engine, advertised_engine, target, model, exporter_rev, model_repo, model_rev,
    graph_surgeon_rev, lo, opt, hi, lock_sha, constraints_sha, image_id,
    onnx_version, onnxruntime_version, onnx_ir_version, onnx_opsets_json,
) = sys.argv[1:]
path = pathlib.Path(engine)
payload = {
    "schema": "determinism-lab/engine-build/v1",
    "built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "engine": pathlib.Path(advertised_engine).name,
    "engine_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    "gpu_target": target,
    "model": model,
    "profile": {"minimum": int(lo), "optimum": int(opt), "maximum": int(hi)},
    "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
    "source_revision": exporter_rev,
    "exporter_revision": exporter_rev,
    "model_repository": model_repo,
    "model_revision": model_rev,
    "graph_surgeon_revision": graph_surgeon_rev,
    "dependency_lock_sha256": lock_sha,
    "constraints_sha256": constraints_sha,
    "image_id": image_id,
    "onnx_version": onnx_version,
    "onnxruntime_version": onnxruntime_version,
    "onnx_ir_version": int(onnx_ir_version),
    "onnx_opset_imports": json.loads(onnx_opsets_json),
}
destination = pathlib.Path(out)
temporary = destination.with_name(destination.name + f".{os.getpid()}.tmp")
temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
os.replace(temporary, destination)
PY
  then
    echo "   FAILED to create candidate metadata for ${M}" >&2
    rm -f -- "$CANDIDATE" "$CANDIDATE_METADATA"
    CANDIDATE=
    CANDIDATE_METADATA=
    FAILED_MODELS+=("${M}:metadata")
    continue
  fi
  if ! publish_engine_pair "$ENGINE" "$CANDIDATE" "$CANDIDATE_METADATA"; then
    echo "   FAILED to atomically publish the verified engine for ${M}" >&2
    rm -f -- "$CANDIDATE" "$CANDIDATE_METADATA"
    CANDIDATE=
    CANDIDATE_METADATA=
    FAILED_MODELS+=("${M}:publish")
    continue
  fi
  echo "   engine: $(basename "${ENGINE}")  ($(du -h "${ENGINE}" | cut -f1))"
done

echo ""
echo "== DA3 engines built =="
ls -la "${OUT_DIR}"/da3_*.engine 2>/dev/null || echo "   (none)"
if [ "${#FAILED_MODELS[@]}" -ne 0 ]; then
  printf 'error: requested engine build failed: %s\n' "${FAILED_MODELS[*]}" >&2
  exit 1
fi
for M in "${MODEL_LIST[@]}"; do
  test -s "${OUT_DIR}/da3_${M}_${TARGET}.engine"
  test -s "${OUT_DIR}/da3_${M}_${TARGET}.engine.build.json"
done
echo "== DA3 EVAL DONE =="
