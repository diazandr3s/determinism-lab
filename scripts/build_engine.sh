#!/usr/bin/env bash
# Build a persisted Depth Anything V2 (ViT-S, Apache-2.0) TensorRT engine for the
# GPU-load branch. We deviate from the holohub app (which lets InferenceOp build the
# engine at runtime): the fast-restart knob choreography (Stage E) cannot pay a TRT
# build on every toggle, so we build once per GPU target and persist the .engine.
#
# Run INSIDE the hololink-demo:2.7.0 container on the target host (needs the GPU:
# engines are arch-specific — build on the box that will run it).
#   ssh t7000 'docker run --rm --gpus all --runtime=nvidia -v ~/determinism-lab:/work \
#     hololink-demo:2.7.0 bash /work/scripts/build_engine.sh --gpu-target dgpu'
#
# Output: /work/models/depth_anything_v2_vits_<target>.engine (+ the intermediate ONNX)
set -euo pipefail

TARGET=dgpu           # dgpu (RTX PRO 6000) or igpu (Thor) — affects only the output name
INPUT_SIZE=518
MODEL=vits            # ViT-S: the only Apache-2.0 weights variant
OUT_DIR=/work/models
while [ $# -gt 0 ]; do
  case "$1" in
    --gpu-target) TARGET="$2"; shift 2 ;;
    --out-dir) OUT_DIR="$2"; shift 2 ;;
    *) echo "unknown arg $1" >&2; exit 1 ;;
  esac
done
mkdir -p "$OUT_DIR"
WORK=$(mktemp -d)
cd "$WORK"

echo "== [1/4] fetch Depth Anything V2 (${MODEL}) + exporter"
# The FULL depth_anything_v2 package (with the dinov2 backbone) is only in the official
# DepthAnything repo; the tensorrt repo ships a stripped copy + the export_v2.py exporter.
pip install -q onnx==1.19.1 onnx-graphsurgeon==0.5.8 onnxscript opencv-python-headless torch torchvision
git clone --depth 1 https://github.com/DepthAnything/Depth-Anything-V2.git
git clone --depth 1 https://github.com/spacewalk01/depth-anything-tensorrt.git
cp depth-anything-tensorrt/depth_anything_v2/export_v2.py Depth-Anything-V2/
cd Depth-Anything-V2                 # full package (incl. dinov2) importable from here
mkdir -p checkpoints
curl -L -o checkpoints/depth_anything_v2_${MODEL}.pth \
  "https://huggingface.co/depth-anything/Depth-Anything-V2-Small/resolve/main/depth_anything_v2_${MODEL}.pth?download=true"

echo "== [2/4] export ONNX @ ${INPUT_SIZE}x${INPUT_SIZE} (input='input', output='output', NCHW 1x3x${INPUT_SIZE}x${INPUT_SIZE})"
PYTHONPATH="$PWD" python3 export_v2.py --encoder ${MODEL} --input-size ${INPUT_SIZE}

echo "== [3/4] graph_surgeon for HSDK InferenceOp compatibility"
curl -sLO https://raw.githubusercontent.com/nvidia-holoscan/holoscan-sdk/refs/heads/main/scripts/graph_surgeon.py
python3 ./graph_surgeon.py depth_anything_v2_${MODEL}.onnx depth_anything_v2_${MODEL}.onnx
cp depth_anything_v2_${MODEL}.onnx "${OUT_DIR}/depth_anything_v2_${MODEL}.onnx"

echo "== [4/4] build fp16 TensorRT engine (persisted, arch-specific)"
ENGINE="${OUT_DIR}/depth_anything_v2_${MODEL}_${TARGET}.engine"
trtexec --onnx="${OUT_DIR}/depth_anything_v2_${MODEL}.onnx" \
        --saveEngine="${ENGINE}" \
        --fp16 --skipInference
echo "engine: ${ENGINE}"
ls -la "${ENGINE}"
echo "== engine I/O bindings (for InferenceOp config) =="
trtexec --loadEngine="${ENGINE}" --dumpLayerInfo 2>/dev/null | grep -iE "input|output|binding|dimensions" | head -10 || true
rm -rf "$WORK"
