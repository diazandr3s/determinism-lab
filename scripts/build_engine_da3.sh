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
# Run INSIDE the container on the target host (engines are arch-specific):
#   ssh <device> 'docker run --rm --gpus all --runtime=nvidia -v ~/determinism-lab:/work \
#     hololink-demo:2.7.0 bash /work/scripts/build_engine_da3.sh'
set -euo pipefail

# CUDA DEVICE SELECTION IS NOT OPTIONAL HERE. On IGX Thor, CUDA enumerates ONE device per
# process (a documented mixed-coherency restriction), and with CUDA_VISIBLE_DEVICES UNSET that
# device is the Thor iGPU (sm_110) -- NOT the dGPU. The app runs with CUDA_VISIBLE_DEVICES=0,
# which selects the RTX PRO 6000 (sm_120). Building without pinning it produces an sm_110 engine
# that the app refuses at load:
#     "engine plan file is generated on an incompatible device, expecting compute 12.0 got 11.0"
# and, worse, silently benchmarks the wrong GPU.
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-0}"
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
mkdir -p "$OUT_DIR"
WORK=$(mktemp -d); cd "$WORK"

echo "== [1/5] fetch the DA3 ONNX exporter"
pip install -q onnxruntime 2>/dev/null || true
git clone --depth 1 https://github.com/devin-lai/Depth-Anything-3-Onnx.git
cd Depth-Anything-3-Onnx
pip install -q -r requirements.txt
# requirements.txt misses transitive deps of the vendored depth_anything_3 package; the export
# died on "ModuleNotFoundError: No module named 'addict'". Install them explicitly.
pip install -q addict einops timm huggingface_hub safetensors || true
# graph_surgeon.py needs onnx_graphsurgeon (the DA2 build installs it; this one did not).
pip install -q onnx onnx-graphsurgeon || true

IFS=',' read -r -a MODEL_LIST <<< "$MODELS"
for M in "${MODEL_LIST[@]}"; do
  echo ""
  echo "############ ${M} ############"
  ONNX="${OUT_DIR}/da3_${M}.onnx"

  echo "== [2/5] export ONNX (dynamic axes are the default; opset 17)"
  if ! python3 export_onnx.py --model "depth-anything/${M}" --process-res "${OPT_RES}" \
       --output "${ONNX}" 2>&1 | tail -5; then
    echo "   EXPORT FAILED for ${M}" >&2; continue
  fi
  [ -s "${ONNX}" ] || { echo "   no ONNX produced for ${M}" >&2; continue; }

  # HSDK's InferenceOp feeds tensors in Holoscan's layout; without this the model rejects the
  # FormatConverter output with "Input tensor preprocessed has rank: 3, Model expects rank 4".
  # The DA2 path always did this; the DA3 path originally skipped it.
  echo "== [2b/5] graph_surgeon for HSDK InferenceOp compatibility"
  if [ ! -f graph_surgeon.py ]; then
    curl -sLO https://raw.githubusercontent.com/nvidia-holoscan/holoscan-sdk/refs/heads/main/scripts/graph_surgeon.py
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

onnx.checker.check_model(m, full_check=False)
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
  if ! trtexec --onnx="${ONNX}" --saveEngine="${ENGINE}" --fp16 --skipInference \
        --minShapes="${IN_NAME}:$(shape_for ${MIN_RES})" \
        --optShapes="${IN_NAME}:$(shape_for ${OPT_RES})" \
        --maxShapes="${IN_NAME}:$(shape_for ${MAX_RES})" >/tmp/trt_${M}.log 2>&1; then
    echo "   TRT BUILD FAILED — tail of log:" >&2; tail -15 /tmp/trt_${M}.log >&2; continue
  fi
  [ -s "${ENGINE}" ] || { echo "   engine empty for ${M}" >&2; continue; }
  echo "   engine: $(basename "${ENGINE}")  ($(du -h "${ENGINE}" | cut -f1))"

  echo "== [5/5] benchmark across the profile (duty cycle at 60 fps = ms / 16.7)"
  IFS=',' read -r -a BR <<< "$BENCH_RES"
  for s in "${BR[@]}"; do
    [ "$s" -lt "$MIN_RES" ] && continue
    [ "$s" -gt "$MAX_RES" ] && continue
    # This trtexec prints "GPU latency: X ms" per interval and no "median:" line -- matching on
    # "median:" silently produced FAIL for every size. Take the median of the samples instead.
    ms=$(trtexec --loadEngine="${ENGINE}" --shapes="${IN_NAME}:$(shape_for ${s})" \
         --iterations=50 2>&1 | grep -oE "GPU latency: [0-9.]+" | grep -oE "[0-9.]+$" \
         | python3 -c "
import sys
v = sorted(float(x) for x in sys.stdin if x.strip())
print(f'{v[len(v)//2]:.2f}' if v else '')" 2>/dev/null || true)
    duty=$(python3 -c "print(f'{100*${ms:-0}/16.7:.0f}')" 2>/dev/null || echo "?")
    printf "   %-5s : %-8s ms/inference -> ~%s%% of the 16.7 ms frame budget\n" \
           "${s}" "${ms:-FAIL}" "${duty}"
  done
done

echo ""
echo "== DA3 engines built =="
ls -la "${OUT_DIR}"/da3_*.engine 2>/dev/null || echo "   (none)"
echo "== DA3 EVAL DONE =="
rm -rf "$WORK"
