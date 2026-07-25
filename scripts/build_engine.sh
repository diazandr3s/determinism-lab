#!/usr/bin/env bash
# Build a persisted Depth Anything V2 (ViT-S, Apache-2.0) TensorRT engine for the
# GPU-load branch. We deviate from the holohub app (which lets InferenceOp build the
# engine at runtime): the fast-restart knob choreography (Stage E) cannot pay a TRT
# build on every toggle, so we build once per GPU target and persist the .engine.
#
# DYNAMIC SHAPES (default): the AI branch is the antagonist, and its input resolution is the
# dial that decides how much of each 16.7 ms frame period it occupies. One engine built with an
# optimization profile covers the whole range, so changing resolution is a restart, not a rebuild.
# TRT tunes kernels around --opt-size, so set that where the demo normally runs.
#
# Run INSIDE the hololink-demo:2.7.0 container on the target host (needs the GPU:
# engines are arch-specific — build on the box that will run it).
#   ssh t7000 'docker run --rm --gpus all --runtime=nvidia -v ~/determinism-lab:/work \
#     hololink-demo:2.7.0 bash /work/scripts/build_engine.sh --gpu-target dgpu'
#
# Output: /work/models/depth_anything_v2_vits_<target>.engine (+ the intermediate ONNX)
set -euo pipefail

TARGET=dgpu           # dgpu (RTX PRO 6000) or igpu (Thor) — affects only the output name
MODEL=vits            # ViT-S: the only Apache-2.0 weights variant
OUT_DIR=/work/models
DYNAMIC=1             # 0 => single static shape at --opt-size (fallback if dynamic export fails)
# Sizes must be multiples of 14 (ViT patch size). 518 = the model's native size.
MIN_SIZE=518
OPT_SIZE=728          # where TRT tunes: the resolution we expect to demo at
MAX_SIZE=1036
while [ $# -gt 0 ]; do
  case "$1" in
    --gpu-target) TARGET="$2"; shift 2 ;;
    --out-dir) OUT_DIR="$2"; shift 2 ;;
    --min-size) MIN_SIZE="$2"; shift 2 ;;
    --opt-size) OPT_SIZE="$2"; shift 2 ;;
    --max-size) MAX_SIZE="$2"; shift 2 ;;
    --static) DYNAMIC=0; shift ;;
    *) echo "unknown arg $1" >&2; exit 1 ;;
  esac
done
for s in "$MIN_SIZE" "$OPT_SIZE" "$MAX_SIZE"; do
  if [ $((s % 14)) -ne 0 ]; then
    echo "error: size $s is not a multiple of the ViT patch size (14)" >&2; exit 1
  fi
done
mkdir -p "$OUT_DIR"
WORK=$(mktemp -d)
cd "$WORK"

echo "== [1/5] fetch Depth Anything V2 (${MODEL}) + exporter"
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

if [ "$DYNAMIC" = 1 ]; then
  echo "== [2/5] patch exporter for dynamic H/W (upstream exports fixed ${MIN_SIZE}^2)"
  # Upstream calls torch.onnx.export with no dynamic_axes, so H/W are baked in. Declare them
  # dynamic and raise the opset (11 cannot express dynamic Resize scales properly).
  python3 - <<'PATCH'
import re, pathlib
p = pathlib.Path("export_v2.py")
s = p.read_text()
assert "dynamic_axes" not in s, "exporter already handles dynamic axes; re-check this patch"
s = s.replace(
    'torch.onnx.export(depth_anything, dummy_input, onnx_path, opset_version=11,'
    ' input_names=["input"], output_names=["output"], verbose=True)',
    'dyn = {"input": {2: "height", 3: "width"}}\n    '
    'dyn["output"] = ({1: "height", 2: "width"} if example_output.dim() == 3'
    ' else {2: "height", 3: "width"})\n    '
    'torch.onnx.export(depth_anything, dummy_input, onnx_path, opset_version=17,'
    ' input_names=["input"], output_names=["output"], verbose=False, dynamic_axes=dyn)')
assert "dynamic_axes=dyn" in s, "export call not found — upstream exporter changed"
p.write_text(s)
print("exporter patched: dynamic H/W, opset 17")
PATCH
fi

echo "== [3/5] export ONNX (traced at ${OPT_SIZE}x${OPT_SIZE})"
PYTHONPATH="$PWD" python3 export_v2.py --encoder ${MODEL} --input-size ${OPT_SIZE}

if [ "$DYNAMIC" = 1 ]; then
  echo "== [3b/5] VERIFY the graph really accepts other sizes (tracing can constant-fold shapes)"
  # Declaring dynamic_axes is not enough: DINOv2 derives its patch grid from the input dims, and
  # tracing may bake those in. Run the exported graph at min and max to prove it generalises.
  python3 - "$MODEL" "$MIN_SIZE" "$MAX_SIZE" <<'VERIFY'
import sys, numpy as np, onnxruntime as ort
model, lo, hi = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
sess = ort.InferenceSession(f"depth_anything_v2_{model}.onnx", providers=["CPUExecutionProvider"])
name = sess.get_inputs()[0].name
print("declared input shape:", sess.get_inputs()[0].shape)
for s in (lo, hi):
    out = sess.run(None, {name: np.zeros((1, 3, s, s), np.float32)})[0]
    print(f"  {s}x{s} -> output {out.shape}  OK")
print("dynamic shapes VERIFIED")
VERIFY
fi

echo "== [4/5] graph_surgeon for HSDK InferenceOp compatibility"
curl -sLO https://raw.githubusercontent.com/nvidia-holoscan/holoscan-sdk/refs/heads/main/scripts/graph_surgeon.py
python3 ./graph_surgeon.py depth_anything_v2_${MODEL}.onnx depth_anything_v2_${MODEL}.onnx
cp depth_anything_v2_${MODEL}.onnx "${OUT_DIR}/depth_anything_v2_${MODEL}.onnx"

echo "== [5/5] build fp16 TensorRT engine (persisted, arch-specific)"
ENGINE="${OUT_DIR}/depth_anything_v2_${MODEL}_${TARGET}.engine"
SHAPE_ARGS=()
if [ "$DYNAMIC" = 1 ]; then
  SHAPE_ARGS=(--minShapes="input:1x3x${MIN_SIZE}x${MIN_SIZE}"
              --optShapes="input:1x3x${OPT_SIZE}x${OPT_SIZE}"
              --maxShapes="input:1x3x${MAX_SIZE}x${MAX_SIZE}")
  echo "   profile: min ${MIN_SIZE} / opt ${OPT_SIZE} / max ${MAX_SIZE}"
fi
trtexec --onnx="${OUT_DIR}/depth_anything_v2_${MODEL}.onnx" \
        --saveEngine="${ENGINE}" \
        "${SHAPE_ARGS[@]}" \
        --fp16 --skipInference
echo "engine: ${ENGINE}"
ls -la "${ENGINE}"

if [ "$DYNAMIC" = 1 ]; then
  echo "== timing the engine across the profile (this is the antagonist's intensity dial) =="
  for s in "$MIN_SIZE" "$OPT_SIZE" "$MAX_SIZE"; do
    ms=$(trtexec --loadEngine="${ENGINE}" --shapes="input:1x3x${s}x${s}" --iterations=30 2>/dev/null \
         | grep -oE "median: [0-9.]+ ms" | head -1 | grep -oE "[0-9.]+")
    echo "   ${s}x${s}: ${ms:-?} ms/inference   (16.7 ms frame budget)"
  done
fi
rm -rf "$WORK"
