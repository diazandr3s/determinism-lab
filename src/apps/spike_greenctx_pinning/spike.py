"""Risk spike (spec §3.7): do CUDA Green Contexts + RT thread pinning compose in HSDK?

Measures per-tick latency of a small 'critical' CUDA kernel running at ~1 kHz while a
'gpu_load' operator hammers the same GPU, under four configurations:

  --load 0/1       gpu_load branch off/on
  --greenctx 0/1   both branches in separate green-context SM partitions vs default context
  --rt 0/1         critical operator on SCHED_FIFO pinned core vs default scheduling

Prints one line 'SPIKE_RESULTS {json}' with latency statistics (µs).
Run inside the hololink-demo container (needs --privileged for SCHED_FIFO).
"""

import argparse
import gc
import json
import time

import cupy as cp
import holoscan
from holoscan.conditions import CountCondition, PeriodicCondition
from holoscan.core import Application, Operator
from holoscan.resources import (
    CudaGreenContext,
    CudaGreenContextPool,
    CudaStreamPool,
)
from holoscan.schedulers import EventBasedScheduler

MS = 1_000_000  # ns


def get_op_stream(context, op):
    """Allocate a CUDA stream from the operator's stream pool (green-ctx bound if configured)."""
    # HSDK stream-handling API: ExecutionContext.allocate_cuda_stream
    handle = context.allocate_cuda_stream("work_stream")
    return cp.cuda.ExternalStream(handle)


class CriticalOp(Operator):
    """Ticks at ~1 kHz; each tick runs a small kernel and records completion latency."""

    def __init__(self, fragment, *args, results, total_ticks, skip_kernel=False, **kwargs):
        self._results = results
        self._total_ticks = total_ticks
        self._skip_kernel = skip_kernel
        self._stream = None
        self._last_tick = None
        super().__init__(fragment, *args, **kwargs)

    def setup(self, spec):
        pass

    def start(self):
        self._a = cp.random.rand(64, 4096, dtype=cp.float32)
        self._b = cp.random.rand(64, 4096, dtype=cp.float32)
        self._c = cp.empty((64, 4096), dtype=cp.float32)

    def _kernel_once(self):
        with self._stream:
            cp.multiply(self._a, self._b, out=self._c)
        # spin-wait: avoids blocking-sync wakeup latency (hundreds of us)
        while not self._stream.done:
            pass

    def compute(self, op_input, op_output, context):
        if self._stream is None:
            self._stream = get_op_stream(context, self)
            for _ in range(300):  # warmup: JIT/allocator/driver paths
                self._kernel_once()
            self._results["lat"].clear()
            self._results["gaps"].clear()
            self._last_tick = None
        t0 = time.perf_counter_ns()
        if self._last_tick is not None:
            self._results["gaps"].append(t0 - self._last_tick)
        self._last_tick = t0
        if not self._skip_kernel:
            self._kernel_once()
        t1 = time.perf_counter_ns()
        self._results["lat"].append(t1 - t0)
        if len(self._results["lat"]) >= self._total_ticks - 1:
            try:
                load_op = context.find_operator("gpu_load")
                if load_op is not None:
                    load_op.stop_execution()
            except Exception:
                pass


class GpuLoadOp(Operator):
    """Self-clocked GPU hog: large fp16 matmuls, keeps a deep queue on its stream."""

    def __init__(self, fragment, *args, **kwargs):
        self._stream = None
        super().__init__(fragment, *args, **kwargs)

    def setup(self, spec):
        pass

    def start(self):
        n = 4096
        self._x = cp.random.rand(n, n).astype(cp.float16)
        self._y = cp.random.rand(n, n).astype(cp.float16)
        self._z = cp.empty((n, n), dtype=cp.float16)

    def compute(self, op_input, op_output, context):
        if self._stream is None:
            self._stream = get_op_stream(context, self)
        with self._stream:
            for _ in range(4):
                cp.matmul(self._x, self._y, out=self._z)
        self._stream.synchronize()  # blocking sync is fine here; load cares about throughput


class SpikeApp(Application):
    def __init__(self, cfg, results):
        super().__init__()
        self._cfg = cfg
        self._results = results

    def compose(self):
        cfg = self._cfg
        ticks = cfg.duration * 1000

        critical_args = [
            PeriodicCondition(self, recess_period=1 * MS, name="tick_1khz"),
            CountCondition(self, count=ticks, name="tick_count"),
        ]
        load_args = []

        if cfg.greenctx:
            gc_pool = CudaGreenContextPool(
                self,
                dev_id=0,
                num_partitions=2,
                sms_per_partition=[cfg.critical_sms, cfg.load_sms],  # explicit; each a multiple of min_sm_size*2
                name="green_pool",
            )
            gc_critical = CudaGreenContext(self, cuda_green_context_pool=gc_pool, index=0, name="gc_critical")
            gc_load = CudaGreenContext(self, cuda_green_context_pool=gc_pool, index=1, name="gc_load")
            critical_args.append(
                CudaStreamPool(self, dev_id=0, reserved_size=1, max_size=4, cuda_green_context=gc_critical, name="sp_critical")
            )
            load_args.append(
                CudaStreamPool(self, dev_id=0, reserved_size=1, max_size=4, cuda_green_context=gc_load, name="sp_load")
            )
        else:
            critical_args.append(CudaStreamPool(self, dev_id=0, reserved_size=1, max_size=4, name="sp_critical"))
            load_args.append(CudaStreamPool(self, dev_id=0, reserved_size=1, max_size=4, name="sp_load"))

        critical = CriticalOp(self, *critical_args, results=self._results, total_ticks=ticks, skip_kernel=bool(cfg.nokernel), name="critical")
        ops = [critical]
        if cfg.load:
            load = GpuLoadOp(self, *load_args, name="gpu_load")
            ops.append(load)

        # dummy edge-free graph: add operators individually
        for op in ops:
            self.add_operator(op)

        pool_critical = self.make_thread_pool("pool_critical", 1)
        if cfg.rt:
            pool_critical.add_realtime(
                critical,
                "SCHED_FIFO",
                pin_operator=True,
                pin_cores=[cfg.critical_core],
                sched_priority=80,
            )
        else:
            pool_critical.add(critical, True)
        if cfg.load:
            pool_load = self.make_thread_pool("pool_load", 1)
            pool_load.add(load, True, [cfg.load_core])


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--load", type=int, default=0)
    p.add_argument("--greenctx", type=int, default=0)
    p.add_argument("--rt", type=int, default=0)
    p.add_argument("--duration", type=int, default=15, help="seconds (ticks = duration*1000)")
    p.add_argument("--critical-sms", type=int, default=16)
    p.add_argument("--load-sms", type=int, default=168)
    p.add_argument("--nokernel", type=int, default=0)
    p.add_argument("--critical-core", type=int, default=7)
    p.add_argument("--load-core", type=int, default=9)
    cfg = p.parse_args()

    gc.disable()  # GC pauses are multi-ms and pollute the latency tail
    results = {"lat": [], "gaps": []}
    app = SpikeApp(cfg, results)
    app.scheduler(EventBasedScheduler(app, worker_thread_number=4, name="ebs"))
    t_start = time.time()
    app.run()
    wall = time.time() - t_start

    def stats(v):
        if not v:
            return {}
        s = sorted(v)
        n = len(s)
        us = lambda x: round(x / 1000.0, 1)
        mean = sum(s) / n
        var = sum((x - mean) ** 2 for x in s) / n
        nearest_rank = lambda percentile: s[max(0, (n * percentile - 1) // 100)]
        return {
            "n": n,
            "min": us(s[0]),
            "mean": us(mean),
            "p50": us(nearest_rank(50)),
            "p99": us(nearest_rank(99)),
            "max": us(s[-1]),
            "std": us(var ** 0.5),
        }

    out = {
        "cfg": {"load": cfg.load, "greenctx": cfg.greenctx, "rt": cfg.rt},
        "wall_s": round(wall, 1),
        "kernel_latency_us": stats(results["lat"]),
        "tick_gap_us": stats(results["gaps"]),
    }
    print("SPIKE_RESULTS " + json.dumps(out))


if __name__ == "__main__":
    main()
