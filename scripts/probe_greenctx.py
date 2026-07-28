#!/usr/bin/env python3
"""Probe a GPU's green-context SM geometry: total SMs, and the smallest group the driver realizes.

The dashboard's SM slider needs three numbers per machine — total, step and minimum — and there is
no way to guess them. The step is not a property you can derive from the SM count: the dGPU splits
188 SMs into 4-SM groups while the GB10 realizes 16-SM groups, so [8,40] crashes there while
[16,32] works. And an unrealizable split does not fail politely, it dies at graph activation, well
after the point where you could report a useful error. So the slider is simply not offered for a
machine whose geometry has not been probed.

This asks the driver directly, via cuDevSmResourceSplitByCount, rather than inferring anything:
for each requested group count it reports how many groups the driver would actually create and how
many SMs each would get. What comes back is the realizable grid.

Run inside the container on the target machine:

    docker run --rm --gpus all hololink-demo:2.7.0 python3 /work/scripts/probe_greenctx.py
"""

import sys

import cuda.bindings.driver as drv


def check(name, res, *vals):
    err = res[0] if isinstance(res, tuple) else res
    if int(err) != 0:
        _, s = drv.cuGetErrorString(err)
        print(f"{name} failed: {s.decode() if isinstance(s, bytes) else s}")
        sys.exit(1)
    return res[1:] if len(res) > 2 else (res[1] if len(res) == 2 else None)


def main():
    check("cuInit", drv.cuInit(0))
    n_dev = check("cuDeviceGetCount", drv.cuDeviceGetCount())
    print(f"visible CUDA devices: {n_dev}")
    if n_dev == 1:
        print("(only one visible — on a two-GPU machine, set CUDA_VISIBLE_DEVICES or pass "
              "--gpus all so the measurement GPU is reachable)")
    for ordinal in range(n_dev):
        dev = check("cuDeviceGet", drv.cuDeviceGet(ordinal))
        name = check("cuDeviceGetName", drv.cuDeviceGetName(96, dev))
        name = name.decode().strip("\x00") if isinstance(name, bytes) else str(name)
        total = check("cuDeviceGetAttribute", drv.cuDeviceGetAttribute(
            drv.CUdevice_attribute.CU_DEVICE_ATTRIBUTE_MULTIPROCESSOR_COUNT, dev))
        print(f"\n=== GPU {ordinal}: {name} ===")
        print(f"SM count: {total}")

        res = check("cuDeviceGetDevResource", drv.cuDeviceGetDevResource(
            dev, drv.CUdevResourceType.CU_DEV_RESOURCE_TYPE_SM))

        # Ask for every plausible group count and see what the driver actually gives back. The
        # useful output is the set of DISTINCT sm-per-group values it is willing to produce; the
        # smallest of those is the slider's step.
        # cuDevSmResourceSplitByCount returns (err, result_list, nbGroups_out, remaining).
        # The list is sized by what was ASKED; nbGroups_out is what the driver would actually
        # create. Reading len(list) instead of nbGroups_out is what made an earlier version of
        # this probe report 384 SMs in use on a 48-SM device -- the numbers were never the
        # driver's, they were my own request echoed back.
        #
        # minCount is the interesting knob: it asks "give me groups of at least N SMs". Sweeping
        # it is what maps the realizable grid, because the driver rounds up to its own
        # granularity and reports the result.
        # flags=1 is CU_DEV_SM_RESOURCE_SPLIT_IGNORE_SM_COSCHEDULING, which is what Holoscan's
        # CudaGreenContextPool passes -- and it CHANGES THE GRANULARITY. With flags=0 the Thor
        # iGPU reports 8-SM groups and refuses to split 20 SMs two ways; with flags=1 the driver
        # reports min_sm_count 4 and 5 groups, and an 8/8 split runs. A probe that does not match
        # what the product does is measuring a different device.
        SPLIT_FLAGS = 1
        print(f"{'min SMs asked':>13s} | {'groups':>6s} | {'SMs/group':>9s} | {'used':>5s} | {'left':>4s}")
        grid = {}
        for min_count in range(1, total + 1):
            out = drv.cuDevSmResourceSplitByCount(total, res, SPLIT_FLAGS, min_count)
            if int(out[0]) != 0:
                continue
            groups_out, remaining = out[2], out[3]
            if not groups_out:
                continue
            per = out[1][0].sm.smCount
            left = remaining.sm.smCount
            key = (groups_out, per)
            if key not in grid:
                grid[key] = min_count
                print(f"{min_count:13d} | {groups_out:6d} | {per:9d} | "
                      f"{groups_out * per:5d} | {left:4d}")

        if not grid:
            print("driver realized no splits — green context unavailable here")
            continue
        sizes = sorted({per for _n, per in grid})
        two_way = sorted({per for n, per in grid if n >= 2})
        print(f"\nrealizable SMs-per-group: {sizes}")
        print(f"of those, splittable at least two ways: {two_way or 'NONE'}")
        if two_way:
            step = min(two_way)
            print(f"  dashboard entry:  {{total: {total}, step: {step}, min: {step}}}")
            print(f"  critical-branch choices: "
                  f"{[s for s in range(step, total - step + 1, step)]}")
        else:
            print("  -> a critical/antagonist SPLIT is not realizable on this GPU; "
                  "the knob has nothing to offer here")


if __name__ == "__main__":
    main()
