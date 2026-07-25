#!/usr/bin/env bash
# Benchmark every built engine across resolutions. Reports median GPU latency and what fraction
# of the 16.7 ms frame budget it consumes -- i.e. the AI branch's duty cycle at 60 fps, which is
# the number the whole antagonist exercise exists to raise.
set -u
M=/work/models
bench() {  # $1=engine  $2=label  $3=shape-arg (may be empty for static engines)
  local out ms
  out=$(trtexec --loadEngine="$1" $3 --iterations=50 2>&1) || true
  ms=$(echo "$out" | grep -oE "GPU latency: [0-9.]+ ms" | grep -oE "^GPU latency: [0-9.]+" \
       | grep -oE "[0-9.]+$" | python3 -c "
import sys
v = sorted(float(x) for x in sys.stdin if x.strip())
print(f'{v[len(v)//2]:.2f}' if v else '')" 2>/dev/null)
  if [ -z "$ms" ]; then printf '  %-34s  %s\n' "$2" "FAILED"; return; fi
  local duty; duty=$(python3 -c "print(f'{100*$ms/16.7:.0f}')")
  printf '  %-34s  %7s ms   %3s%% of frame budget\n' "$2" "$ms" "$duty"
}

echo "=== DA2 ViT-S (25M, Apache-2.0) — one STATIC engine per size ==="
for s in 518 728 1036; do
  e="$M/depth_anything_v2_vits_dgpu_${s}.engine"
  [ -s "$e" ] && bench "$e" "DA2-ViT-S @ ${s}" "" || printf '  %-34s  %s\n' "DA2-ViT-S @ ${s}" "(no engine)"
done

for model in DA3-SMALL DA3-BASE; do
  e="$M/da3_${model}_dgpu.engine"
  [ -s "$e" ] || { echo "=== ${model}: no engine ==="; continue; }
  echo "=== ${model} — ONE DYNAMIC engine, profile 294..1008 ==="
  for s in 294 504 714 1008; do
    bench "$e" "${model} @ ${s}" "--shapes=image:1x3x${s}x${s}"
  done
done
echo "=== BENCH DONE ==="
