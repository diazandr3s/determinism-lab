"""Generic, bounded host-monotonic span ABI for instrumented applications.

``determinism-lab/host-span/v1`` is separate from the standard application's source-specific
``MetricsRecord`` ABI.  C++ applications use :file:`src/common/host_span.hpp`; Python applications
can use :class:`Recorder` below.  Both produce the same fixed little-endian format.

A strict reader accepts only a finalized, exact-sized, CRC-matched file whose reserved fields,
record sequence, timestamp/status encoding, and sample/span uniqueness are valid.  Qualification
adds the instrumentation plan's expected sample and span cardinality and rejects invalid/dropped
records.  Structural decoding alone never promotes a run to qualified evidence.
"""

from __future__ import annotations

import dataclasses
import enum
import os
import pathlib
import stat
import struct
import threading
import time
import zlib
from collections import defaultdict
from collections.abc import Iterable, Sequence


SCHEMA = "determinism-lab/host-span/v1"
MAGIC = b"DLHSPAN1"
VERSION = 1
CLOCK_HOST_MONOTONIC = 1
STATE_INCOMPLETE = 0
STATE_COMPLETE = 1
HARD_MAX_RECORDS = 10_000_000
PILOT_MAX_RECORDS = 200_000
DEFAULT_READ_MAX_RECORDS = 1_000_000
INVALID_SAMPLE_ID = (1 << 64) - 1

# magic, version, header_size, record_size, clock, state, max_records, record_count,
# payload_crc32, reserved.  The C++ mirror has static assertions for both sizes.
HEADER = struct.Struct("<8sHHHBBQQI28s")
RECORD = struct.Struct("<QQIHHQQII")
HEADER_SIZE = HEADER.size
RECORD_SIZE = RECORD.size


class Status(enum.IntEnum):
    VALID = 1
    INVALID = 2
    DROPPED = 3


class Reason(enum.IntEnum):
    UNSPECIFIED = 1
    ENDPOINT_INVALID = 2
    CORRELATION_MISSING = 3
    CLOCK_FAILURE = 4
    UPSTREAM_DROP = 5
    INSTRUMENTATION_DROP = 6


class HostSpanError(ValueError):
    """Raised when runtime usage or host-span evidence violates the closed v1 contract."""


@dataclasses.dataclass(frozen=True, slots=True)
class HostSpanRecord:
    sequence: int
    sample_id: int
    span_id: int
    status: Status
    start_ns: int
    end_ns: int
    reason: int

    def __post_init__(self) -> None:
        # Keep manually constructed records subject to the same closed contract as decoded ones.
        _record_bytes(
            sequence=self.sequence,
            sample_id=self.sample_id,
            span_id=self.span_id,
            status=self.status,
            start_ns=self.start_ns,
            end_ns=self.end_ns,
            reason=self.reason,
        )

    @property
    def duration_ns(self) -> int | None:
        return self.end_ns - self.start_ns if self.status is Status.VALID else None


def monotonic_now_ns() -> int:
    """Read the host-monotonic clock used by this contract."""
    value = time.monotonic_ns()
    if value <= 0:
        raise HostSpanError("host-span/v1 monotonic clock returned a non-positive value")
    return value


def _bounded_integer(value: object, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise HostSpanError(f"{label} must be an integer from {minimum} through {maximum}")
    return value


def _pack_header(
    *, state: int, max_records: int, record_count: int, payload_crc32: int
) -> bytes:
    return HEADER.pack(
        MAGIC,
        VERSION,
        HEADER_SIZE,
        RECORD_SIZE,
        CLOCK_HOST_MONOTONIC,
        state,
        max_records,
        record_count,
        payload_crc32,
        bytes(28),
    )


def _record_bytes(
    *, sequence: int, sample_id: int, span_id: int, status: Status,
    start_ns: int, end_ns: int, reason: int
) -> bytes:
    _bounded_integer(sequence, "sequence", 0, INVALID_SAMPLE_ID)
    _bounded_integer(sample_id, "sample_id", 0, INVALID_SAMPLE_ID - 1)
    _bounded_integer(span_id, "span_id", 1, (1 << 32) - 1)
    if not isinstance(status, Status):
        raise HostSpanError("status must be a host-span/v1 Status")
    _bounded_integer(start_ns, "start_ns", 0, INVALID_SAMPLE_ID)
    _bounded_integer(end_ns, "end_ns", 0, INVALID_SAMPLE_ID)
    _bounded_integer(reason, "reason", 0, (1 << 32) - 1)
    if status is Status.VALID:
        if start_ns == 0 or end_ns < start_ns or reason != 0:
            raise HostSpanError(
                "valid host span requires non-zero ordered timestamps and reason zero"
            )
    elif start_ns != 0 or end_ns != 0 or reason == 0:
        raise HostSpanError(
            "invalid/dropped host span requires zero timestamps and a non-zero reason"
        )
    return RECORD.pack(
        sequence, sample_id, span_id, int(status), 0, start_ns, end_ns, reason, 0
    )


class Recorder:
    """Single-producer writer for one bounded host-span/v1 artifact.

    The output path is opened exclusively and is never overwritten.  Use :meth:`finalize`
    explicitly, or use the recorder as a context manager.  Any exception, capacity violation,
    invalid record, or cross-thread call leaves an INCOMPLETE file that strict readers reject.
    """

    def __init__(self, path: os.PathLike[str] | str, max_records: int):
        self.max_records = _bounded_integer(
            max_records, "max_records", 1, HARD_MAX_RECORDS
        )
        self.path = pathlib.Path(path)
        self._owner = threading.get_ident()
        self._count = 0
        self._crc32 = 0
        self._failed = False
        self._finalized = False
        self._file = None
        try:
            self._file = self.path.open("xb")
            written = self._file.write(
                _pack_header(
                    state=STATE_INCOMPLETE,
                    max_records=self.max_records,
                    record_count=INVALID_SAMPLE_ID,
                    payload_crc32=0,
                )
            )
            if written != HEADER_SIZE:
                raise OSError("short incomplete-header write")
            self._file.flush()
        except Exception:
            self._failed = True
            if self._file is not None:
                self._file.close()
                self._file = None
            raise

    @property
    def record_count(self) -> int:
        return self._count

    @property
    def finalized(self) -> bool:
        return self._finalized

    def __enter__(self) -> Recorder:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        if exc_type is None:
            self.finalize()
        else:
            self.abort()
        return False

    def __del__(self):
        # Destructors cannot report I/O errors, so they intentionally leave the header incomplete.
        try:
            self.abort()
        except Exception:
            pass

    def _require_owner(self) -> None:
        if self._owner != threading.get_ident():
            self._failed = True
            raise HostSpanError(
                "host-span/v1 recorder must be used by exactly one producer thread"
            )

    def _write(
        self,
        *,
        sample_id: int,
        span_id: int,
        status: Status,
        start_ns: int,
        end_ns: int,
        reason: int,
    ) -> None:
        self._require_owner()
        if self._file is None or self._finalized:
            self._failed = True
            raise HostSpanError("host-span/v1 recorder is closed")
        if self._failed:
            raise HostSpanError("host-span/v1 recorder previously failed")
        if self._count >= self.max_records:
            self._failed = True
            raise HostSpanError("host-span/v1 max_records capacity exceeded")
        try:
            raw = _record_bytes(
                sequence=self._count,
                sample_id=sample_id,
                span_id=span_id,
                status=status,
                start_ns=start_ns,
                end_ns=end_ns,
                reason=reason,
            )
            written = self._file.write(raw)
            if written != RECORD_SIZE:
                raise OSError("short record write")
        except Exception:
            self._failed = True
            raise
        self._crc32 = zlib.crc32(raw, self._crc32) & 0xFFFFFFFF
        self._count += 1

    def record(self, sample_id: int, span_id: int, start_ns: int, end_ns: int) -> None:
        self._write(
            sample_id=sample_id,
            span_id=span_id,
            status=Status.VALID,
            start_ns=start_ns,
            end_ns=end_ns,
            reason=0,
        )

    def record_invalid(
        self, sample_id: int, span_id: int, reason: int | Reason
    ) -> None:
        if isinstance(reason, bool) or not isinstance(reason, int):
            self._failed = True
            raise HostSpanError("reason must be a non-zero uint32")
        self._write(
            sample_id=sample_id,
            span_id=span_id,
            status=Status.INVALID,
            start_ns=0,
            end_ns=0,
            reason=int(reason),
        )

    def record_dropped(
        self, sample_id: int, span_id: int, reason: int | Reason
    ) -> None:
        if isinstance(reason, bool) or not isinstance(reason, int):
            self._failed = True
            raise HostSpanError("reason must be a non-zero uint32")
        self._write(
            sample_id=sample_id,
            span_id=span_id,
            status=Status.DROPPED,
            start_ns=0,
            end_ns=0,
            reason=int(reason),
        )

    def finalize(self) -> None:
        self._require_owner()
        if self._file is None or self._finalized:
            raise HostSpanError("host-span/v1 recorder is already closed")
        if self._failed:
            self.abort()
            raise HostSpanError(
                "host-span/v1 recorder previously failed; artifact remains incomplete"
            )
        try:
            self._file.flush()
            os.fsync(self._file.fileno())
            self._file.seek(0)
            raw = _pack_header(
                state=STATE_COMPLETE,
                max_records=self.max_records,
                record_count=self._count,
                payload_crc32=self._crc32,
            )
            written = self._file.write(raw)
            if written != HEADER_SIZE:
                raise OSError("short complete-header write")
            self._file.flush()
            os.fsync(self._file.fileno())
            self._file.close()
        except Exception:
            self._failed = True
            if self._file is not None:
                self._file.close()
            self._file = None
            raise
        self._file = None
        self._finalized = True

    def abort(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


def _decode_payload(
    data: bytes | bytearray | memoryview, *, max_records: int
) -> tuple[HostSpanRecord, ...]:
    max_records = _bounded_integer(
        max_records, "max_records", 1, HARD_MAX_RECORDS
    )
    view = memoryview(data)
    if len(view) < HEADER_SIZE:
        raise HostSpanError("host-span/v1 file is shorter than its 64-byte header")
    if len(view) > HEADER_SIZE + max_records * RECORD_SIZE:
        raise HostSpanError("host-span/v1 file exceeds the configured reader record limit")
    # bytearray/memoryview inputs may be owned by another thread.  Freeze one bounded snapshot so
    # header, CRC, records, and qualification all refer to identical bytes.
    if not isinstance(data, bytes):
        view = memoryview(bytes(view))
    (
        magic,
        version,
        header_size,
        record_size,
        clock,
        state,
        declared_max,
        record_count,
        payload_crc32,
        header_reserved,
    ) = HEADER.unpack_from(view)
    if magic != MAGIC:
        raise HostSpanError("host-span/v1 magic does not match")
    if version != VERSION:
        raise HostSpanError(f"unsupported host-span version {version}")
    if header_size != HEADER_SIZE or record_size != RECORD_SIZE:
        raise HostSpanError("host-span/v1 header or record size does not match v1")
    if clock != CLOCK_HOST_MONOTONIC:
        raise HostSpanError("host-span/v1 clock is not host-monotonic")
    if state == STATE_INCOMPLETE:
        raise HostSpanError("host-span/v1 artifact was not finalized")
    if state != STATE_COMPLETE:
        raise HostSpanError(f"host-span/v1 has unknown completion state {state}")
    if any(header_reserved):
        raise HostSpanError("host-span/v1 header reserved bytes are non-zero")
    if not 1 <= declared_max <= HARD_MAX_RECORDS:
        raise HostSpanError("host-span/v1 header declares an invalid max_records")
    if record_count > declared_max:
        raise HostSpanError("host-span/v1 record_count exceeds its declared capacity")
    if record_count > max_records:
        raise HostSpanError("host-span/v1 record_count exceeds the configured reader limit")
    expected_size = HEADER_SIZE + record_count * RECORD_SIZE
    if len(view) != expected_size:
        raise HostSpanError(
            f"host-span/v1 file size mismatch: expected {expected_size}, got {len(view)}"
        )
    payload = view[HEADER_SIZE:]
    actual_crc32 = zlib.crc32(payload) & 0xFFFFFFFF
    if actual_crc32 != payload_crc32:
        raise HostSpanError("host-span/v1 payload CRC32 does not match")

    records: list[HostSpanRecord] = []
    keys: set[tuple[int, int]] = set()
    for index in range(record_count):
        offset = HEADER_SIZE + index * RECORD_SIZE
        (
            sequence,
            sample_id,
            span_id,
            status_value,
            flags,
            start_ns,
            end_ns,
            reason,
            reserved,
        ) = RECORD.unpack_from(view, offset)
        if sequence != index:
            raise HostSpanError(
                f"host-span/v1 sequence mismatch at record {index}: got {sequence}"
            )
        if sample_id == INVALID_SAMPLE_ID:
            raise HostSpanError(f"host-span/v1 record {index} uses the invalid sample sentinel")
        if span_id == 0:
            raise HostSpanError(f"host-span/v1 record {index} has span_id zero")
        try:
            status_value = Status(status_value)
        except ValueError as exc:
            raise HostSpanError(
                f"host-span/v1 record {index} has unknown status {status_value}"
            ) from exc
        if flags != 0 or reserved != 0:
            raise HostSpanError(f"host-span/v1 record {index} has non-zero reserved fields")
        if status_value is Status.VALID:
            if start_ns == 0 or end_ns < start_ns or reason != 0:
                raise HostSpanError(
                    f"host-span/v1 valid record {index} has invalid timestamp/reason encoding"
                )
        elif start_ns != 0 or end_ns != 0 or reason == 0:
            raise HostSpanError(
                f"host-span/v1 unavailable record {index} has invalid timestamp/reason encoding"
            )
        key = (sample_id, span_id)
        if key in keys:
            raise HostSpanError(
                f"host-span/v1 duplicate sample/span record {sample_id}/{span_id}"
            )
        keys.add(key)
        records.append(
            HostSpanRecord(
                sequence=sequence,
                sample_id=sample_id,
                span_id=span_id,
                status=status_value,
                start_ns=start_ns,
                end_ns=end_ns,
                reason=reason,
            )
        )
    return tuple(records)


def decode_bytes(
    data: bytes | bytearray | memoryview, *, max_records: int = DEFAULT_READ_MAX_RECORDS
) -> tuple[HostSpanRecord, ...]:
    """Strictly decode one in-memory finalized host-span/v1 artifact."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise HostSpanError("host-span/v1 input must be bytes-like")
    return _decode_payload(data, max_records=max_records)


def decode_file(
    path: os.PathLike[str] | str, *, max_records: int = DEFAULT_READ_MAX_RECORDS
) -> tuple[HostSpanRecord, ...]:
    """Strictly decode one regular, non-symlink host-span/v1 file.

    The open descriptor is checked before reading so a path replacement cannot turn the bounded
    read into a device/FIFO access or bypass the exact size limit.
    """
    max_records = _bounded_integer(
        max_records, "max_records", 1, HARD_MAX_RECORDS
    )
    candidate = pathlib.Path(path)
    if candidate.is_symlink():
        raise HostSpanError("host-span/v1 input must not be a symlink")
    flags = (os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0))
    try:
        descriptor = os.open(candidate, flags)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise HostSpanError("host-span/v1 input must be a regular file")
            maximum_bytes = HEADER_SIZE + max_records * RECORD_SIZE
            if info.st_size > maximum_bytes:
                raise HostSpanError(
                    "host-span/v1 file exceeds the configured reader record limit"
                )
            chunks = []
            remaining = info.st_size
            while remaining:
                chunk = os.read(descriptor, min(1024 * 1024, remaining))
                if not chunk:
                    raise HostSpanError("host-span/v1 input was truncated while reading")
                chunks.append(chunk)
                remaining -= len(chunk)
            if os.read(descriptor, 1):
                raise HostSpanError(
                    "host-span/v1 file exceeds the configured reader record limit"
                )
            after = os.fstat(descriptor)
            if ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                    != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)):
                raise HostSpanError("host-span/v1 input changed while reading")
            data = b"".join(chunks)
        finally:
            os.close(descriptor)
    except HostSpanError:
        raise
    except OSError as exc:
        raise HostSpanError(f"host-span/v1 input cannot be read: {exc}") from exc
    return _decode_payload(data, max_records=max_records)


def _expected_ids(values: Iterable[int], label: str, maximum: int) -> tuple[int, ...]:
    result: list[int] = []
    seen: set[int] = set()
    try:
        iterator = iter(values)
    except TypeError as exc:
        raise HostSpanError(f"{label} must be an iterable of integers") from exc
    for value in iterator:
        value = _bounded_integer(value, label, 0 if label == "sample_id" else 1, maximum)
        if value in seen:
            raise HostSpanError(f"{label} expectation contains duplicate {value}")
        seen.add(value)
        result.append(value)
        if len(result) > HARD_MAX_RECORDS:
            raise HostSpanError(f"{label} expectation exceeds the hard record limit")
    if not result:
        raise HostSpanError(f"{label} expectation must not be empty")
    return tuple(result)


def qualify_records(
    records: Sequence[HostSpanRecord],
    *,
    expected_span_ids: Iterable[int],
    expected_sample_ids: Iterable[int] | None = None,
    expected_sample_count: int | None = None,
) -> tuple[HostSpanRecord, ...]:
    """Require exact planned cardinality and only valid spans.

    ``expected_span_ids`` comes from the reviewed instrumentation plan.  Supplying
    ``expected_sample_ids`` also proves that an aligned/truncated set of whole samples did not
    disappear.  ``expected_sample_count`` is a weaker alternative when an application cannot
    predict the IDs; it detects missing whole samples but cannot detect one missing ID replaced by
    an unexpected ID.  Without either, cardinality is exact only for IDs present in the file.
    """
    expected_spans = set(
        _expected_ids(expected_span_ids, "span_id", (1 << 32) - 1)
    )
    expected_samples = None
    if expected_sample_ids is not None:
        expected_samples = set(
            _expected_ids(expected_sample_ids, "sample_id", INVALID_SAMPLE_ID - 1)
        )
    if expected_sample_count is not None:
        expected_sample_count = _bounded_integer(
            expected_sample_count, "expected_sample_count", 1, HARD_MAX_RECORDS
        )
        if expected_samples is not None and len(expected_samples) != expected_sample_count:
            raise HostSpanError(
                "expected_sample_count does not match the explicit expected_sample_ids"
            )
    if not isinstance(records, Sequence):
        raise HostSpanError("records must be a decoded host-span sequence")
    if not records:
        raise HostSpanError("host-span/v1 contains no records")

    observed: dict[int, set[int]] = defaultdict(set)
    for index, record in enumerate(records):
        if not isinstance(record, HostSpanRecord):
            raise HostSpanError(f"record {index} is not a decoded HostSpanRecord")
        if record.sequence != index:
            raise HostSpanError(
                f"host-span/v1 sequence mismatch at record {index}: got {record.sequence}"
            )
        if record.status is not Status.VALID:
            raise HostSpanError(
                f"sample {record.sample_id} span {record.span_id} is {record.status.name.lower()}"
            )
        if record.span_id in observed[record.sample_id]:
            raise HostSpanError(
                f"duplicate sample/span record {record.sample_id}/{record.span_id}"
            )
        observed[record.sample_id].add(record.span_id)

    if expected_samples is not None and set(observed) != expected_samples:
        missing = sorted(expected_samples - set(observed))
        unexpected = sorted(set(observed) - expected_samples)
        raise HostSpanError(
            f"host-span/v1 sample cardinality mismatch (missing={missing}, unexpected={unexpected})"
        )
    if expected_sample_count is not None and len(observed) != expected_sample_count:
        raise HostSpanError(
            "host-span/v1 sample count mismatch: "
            f"expected {expected_sample_count}, got {len(observed)}"
        )
    for sample_id, actual_spans in observed.items():
        if actual_spans != expected_spans:
            missing = sorted(expected_spans - actual_spans)
            unexpected = sorted(actual_spans - expected_spans)
            raise HostSpanError(
                f"sample {sample_id} span cardinality mismatch "
                f"(missing={missing}, unexpected={unexpected})"
            )
    return tuple(records)


__all__ = [
    "CLOCK_HOST_MONOTONIC",
    "DEFAULT_READ_MAX_RECORDS",
    "HARD_MAX_RECORDS",
    "PILOT_MAX_RECORDS",
    "HEADER",
    "HEADER_SIZE",
    "HostSpanError",
    "HostSpanRecord",
    "INVALID_SAMPLE_ID",
    "MAGIC",
    "RECORD",
    "RECORD_SIZE",
    "Reason",
    "Recorder",
    "SCHEMA",
    "STATE_COMPLETE",
    "STATE_INCOMPLETE",
    "Status",
    "VERSION",
    "decode_bytes",
    "decode_file",
    "monotonic_now_ns",
    "qualify_records",
]
