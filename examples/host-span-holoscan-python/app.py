#!/usr/bin/env python3
"""Finite two-operator Holoscan graph used to qualify the custom-app adapter."""

from __future__ import annotations

import argparse
import os
import re

from holoscan.conditions import CountCondition
from holoscan.core import Application, Operator, OperatorSpec

from labctl.host_span import Recorder, monotonic_now_ns


class TokenSource(Operator):
    def __init__(self, *args, sample_start: int, **kwargs):
        super().__init__(*args, **kwargs)
        self._next_sample_id = sample_start

    def setup(self, spec: OperatorSpec):
        spec.output("out")

    def compute(self, op_input, op_output, context):
        sample_id = self._next_sample_id
        self._next_sample_id += 1
        start_ns = monotonic_now_ns()
        op_output.emit({"sample_id": sample_id, "start_ns": start_ns}, "out")


class MeasuredSink(Operator):
    def __init__(
        self, *args, instrumented: bool, expected_samples: int,
        span_id: int, work_iterations: int, **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._instrumented = instrumented
        self._expected_samples = expected_samples
        self._span_id = span_id
        self._work_iterations = work_iterations
        self._recorder = None
        self._received = 0
        self._checksum = 0

    def setup(self, spec: OperatorSpec):
        spec.input("in")

    def compute(self, op_input, op_output, context):
        token = op_input.receive("in")
        value = token["sample_id"] & 0xFFFFFFFF
        for index in range(self._work_iterations):
            value = ((value * 1664525) + index + 1013904223) & 0xFFFFFFFF
        self._checksum ^= value
        end_ns = monotonic_now_ns()
        if self._instrumented:
            if self._recorder is None:
                self._recorder = Recorder(
                    os.environ["DETERMINISM_LAB_HOST_SPAN_PATH"],
                    int(os.environ["DETERMINISM_LAB_HOST_SPAN_MAX_RECORDS"]),
                )
            self._recorder.record(
                token["sample_id"], self._span_id, token["start_ns"], end_ns,
            )
        self._received += 1
        if self._received == self._expected_samples and self._recorder is not None:
            self._recorder.finalize()

    @property
    def complete(self) -> bool:
        return self._received == self._expected_samples and (
            not self._instrumented
            or (self._recorder is not None and self._recorder.finalized)
        )


class HostSpanExample(Application):
    def __init__(
        self, *, instrumented: bool, sample_start: int, samples: int,
        span_id: int, work_iterations: int,
    ):
        super().__init__()
        self._instrumented = instrumented
        self._sample_start = sample_start
        self._samples = samples
        self._span_id = span_id
        self._work_iterations = work_iterations
        self.sink = None

    def compose(self):
        count = CountCondition(self, name="finite_count", count=self._samples)
        source = TokenSource(
            self, count, name="token_source", sample_start=self._sample_start,
        )
        self.sink = MeasuredSink(
            self,
            name="measured_sink",
            instrumented=self._instrumented,
            expected_samples=self._samples,
            span_id=self._span_id,
            work_iterations=self._work_iterations,
        )
        self.add_flow(source, self.sink, {("out", "in")})


def _runtime() -> tuple[bool, int, int, int]:
    enabled = os.environ.get("DETERMINISM_LAB_INSTRUMENTATION") == "1"
    if not enabled:
        return False, 0, 100, 10001
    if os.environ.get("DETERMINISM_LAB_EFFECTIVE_SOURCE") != "synthetic":
        raise RuntimeError("the phase-1 example accepts synthetic input only")
    for name in (
        "DETERMINISM_LAB_SOURCE_BINDING_SHA256",
        "DETERMINISM_LAB_APPROVAL_REQUEST_SHA256",
    ):
        if not re.fullmatch(r"[0-9a-f]{64}", os.environ.get(name, "")):
            raise RuntimeError(f"the example received an invalid {name} binding")
    if not re.fullmatch(
        r"sha256:[0-9a-f]{64}",
        os.environ.get("DETERMINISM_LAB_RUNTIME_IMAGE_ID", ""),
    ):
        raise RuntimeError("the example requires its approved immutable runtime image ID")
    samples = int(os.environ["DETERMINISM_LAB_EXPECTED_SAMPLES"])
    sample_start = int(os.environ["DETERMINISM_LAB_SAMPLE_START"])
    spans = os.environ["DETERMINISM_LAB_HOST_SPAN_IDS"].split(",")
    if len(spans) != 1 or "=" not in spans[0]:
        raise RuntimeError("the example requires exactly one approved host-span ID")
    name, wire_id = spans[0].split("=", 1)
    if name != "example_source_to_sink" or int(wire_id) != 10001:
        raise RuntimeError("the example received an unexpected host-span mapping")
    return True, sample_start, samples, int(wire_id)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--work-iterations", type=int, default=1000)
    args = parser.parse_args()
    instrumented, sample_start, samples, span_id = _runtime()
    if not instrumented:
        samples = args.samples
    if not 1 <= samples <= 1_000_000 or not 0 <= sample_start < (1 << 64) - samples:
        raise RuntimeError("sample range is invalid")
    if not 0 <= args.work_iterations <= 1_000_000:
        raise RuntimeError("work iterations must be between 0 and 1000000")
    app = HostSpanExample(
        instrumented=instrumented,
        sample_start=sample_start,
        samples=samples,
        span_id=span_id,
        work_iterations=args.work_iterations,
    )
    app.run()
    if app.sink is None or not app.sink.complete:
        raise RuntimeError("Holoscan graph ended without the exact finite sample cardinality")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
