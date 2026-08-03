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
# Run INSIDE the hololink-demo:2.7.0 container on the target host (needs the GPU:
# engines are arch-specific — build on the box that will run it).
#   ssh <device> 'docker run --rm --gpus all --runtime=nvidia -v ~/determinism-lab:/work \
#     hololink-demo:2.7.0 bash /work/scripts/build_engine.sh --gpu-target dgpu'
#
# Output: /work/models/depth_anything_v2_vits_<target>.engine (+ the intermediate ONNX)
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
IFS=',' read -r -a SIZE_LIST <<< "$SIZES"
for s in "${SIZE_LIST[@]}"; do
  if [ $((s % 14)) -ne 0 ]; then
    echo "error: size $s is not a multiple of the ViT patch size (14)" >&2; exit 1
  fi
done
echo "building ${#SIZE_LIST[@]} engine(s) for sizes: ${SIZES}"
mkdir -p "$OUT_DIR"
WORK=$(mktemp -d)
cd "$WORK"

echo "== [1/3] fetch Depth Anything V2 (${MODEL}) + exporter"
# The FULL depth_anything_v2 package (with the dinov2 backbone) is only in the official
# DepthAnything repo; the tensorrt repo ships a stripped copy + the export_v2.py exporter.
pip install -q onnx==1.19.1 onnx-graphsurgeon==0.5.8 onnxscript opencv-python-headless torch torchvision onnxruntime
git clone --depth 1 https://github.com/DepthAnything/Depth-Anything-V2.git
git clone --depth 1 https://github.com/spacewalk01/depth-anything-tensorrt.git
cp depth-anything-tensorrt/depth_anything_v2/export_v2.py Depth-Anything-V2/
cd Depth-Anything-V2                 # full package (incl. dinov2) importable from here
mkdir -p checkpoints
curl -L -o checkpoints/depth_anything_v2_${MODEL}.pth \
  "https://huggingface.co/depth-anything/Depth-Anything-V2-Small/resolve/main/depth_anything_v2_${MODEL}.pth?download=true"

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
curl -sLO https://raw.githubusercontent.com/nvidia-holoscan/holoscan-sdk/refs/heads/main/scripts/graph_surgeon.py

echo "== [4/4] export + build one fp16 engine per size"
for SIZE in "${SIZE_LIST[@]}"; do
  echo "-- ${SIZE}x${SIZE} --------------------------------------------------"
  ENGINE="${OUT_DIR}/depth_anything_v2_${MODEL}_${TARGET}_${SIZE}.engine"
  if [ -s "${ENGINE}" ]; then echo "   already built, skipping"; continue; fi
  # export_v2.py bakes the traced size into the graph (see the header note), so each size needs
  # its own export as well as its own engine.
  PYTHONPATH="$PWD" python3 export_v2.py --encoder ${MODEL} --input-size ${SIZE} >/dev/null
  ONNX="${OUT_DIR}/depth_anything_v2_${MODEL}_${SIZE}.onnx"
  python3 ./graph_surgeon.py depth_anything_v2_${MODEL}.onnx "${ONNX}" >/dev/null

  ENGINE="${OUT_DIR}/depth_anything_v2_${MODEL}_${TARGET}_${SIZE}.engine"
  trtexec --onnx="${ONNX}" --saveEngine="${ENGINE}" --fp16 --skipInference >/dev/null 2>&1
  if [ ! -s "${ENGINE}" ]; then   # -s not -f: a failed trtexec leaves a 0-byte file behind
    echo "   FAILED to build engine for ${SIZE}" >&2; continue
  fi
  # Median inference time = how much of the 16.7 ms frame budget this resolution consumes,
  # i.e. the AI branch's duty cycle at 60 fps.
  # `|| true`: with `set -e -o pipefail`, a grep that finds no match aborts the whole script.
  # That silently killed a 3-size build after the first engine.
  ms=$(trtexec --loadEngine="${ENGINE}" --iterations=50 2>/dev/null \
       | grep -oE "median: [0-9.]+ ms" | head -1 | grep -oE "[0-9.]+" || true)
  duty=$(python3 -c "print(f'{100*${ms:-0}/16.7:.0f}')" 2>/dev/null || echo "?")
  printf "   engine: %s\n   %sx%s: %s ms/inference -> ~%s%% of the 16.7 ms frame budget\n" \
         "$(basename "${ENGINE}")" "${SIZE}" "${SIZE}" "${ms:-?}" "${duty}"
done

echo "== built engines =="
ls -la "${OUT_DIR}"/depth_anything_v2_${MODEL}_${TARGET}_*.engine 2>/dev/null || true
rm -rf "$WORK"
