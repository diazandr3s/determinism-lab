from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import unittest
import zlib

from labctl import host_span


ROOT = pathlib.Path(__file__).resolve().parents[2]
CPP_FIXTURE = ROOT / "labctl/tests/fixtures/host_span_cpp_fixture.cpp"


def artifact_bytes(records, *, capacity=None):
    capacity = capacity if capacity is not None else max(1, len(records))
    payload = b"".join(records)
    header = host_span.HEADER.pack(
        host_span.MAGIC,
        host_span.VERSION,
        host_span.HEADER_SIZE,
        host_span.RECORD_SIZE,
        host_span.CLOCK_HOST_MONOTONIC,
        host_span.STATE_COMPLETE,
        capacity,
        len(records),
        zlib.crc32(payload) & 0xFFFFFFFF,
        bytes(28),
    )
    return header + payload


def raw_record(
    sequence,
    sample_id,
    span_id,
    status=host_span.Status.VALID,
    start_ns=100,
    end_ns=200,
    reason=0,
    flags=0,
    reserved=0,
):
    return host_span.RECORD.pack(
        sequence,
        sample_id,
        span_id,
        int(status),
        flags,
        start_ns,
        end_ns,
        reason,
        reserved,
    )


class PythonRecorderTests(unittest.TestCase):
    def test_python_round_trip_and_exact_cardinality(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "spans.bin"
            with host_span.Recorder(path, max_records=4) as recorder:
                recorder.record(7, 1, 100, 175)
                recorder.record(7, 2, 200, 300)
                recorder.record(8, 1, 400, 425)
                recorder.record(8, 2, 500, 550)
            self.assertTrue(recorder.finalized)
            self.assertEqual(recorder.record_count, 4)
            decoded = host_span.decode_file(path)
            self.assertEqual([record.sequence for record in decoded], [0, 1, 2, 3])
            self.assertEqual([record.duration_ns for record in decoded], [75, 100, 25, 50])
            self.assertEqual(
                host_span.qualify_records(
                    decoded, expected_span_ids=(1, 2), expected_sample_ids=(7, 8)
                ),
                decoded,
            )

    def test_statuses_round_trip_but_do_not_qualify(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "spans.bin"
            with host_span.Recorder(path, max_records=3) as recorder:
                recorder.record(1, 1, 10, 20)
                recorder.record_invalid(1, 2, host_span.Reason.ENDPOINT_INVALID)
                recorder.record_dropped(2, 1, host_span.Reason.UPSTREAM_DROP)
            decoded = host_span.decode_file(path)
            self.assertEqual(
                [record.status for record in decoded],
                [host_span.Status.VALID, host_span.Status.INVALID, host_span.Status.DROPPED],
            )
            self.assertEqual(decoded[0].duration_ns, 10)
            self.assertIsNone(decoded[1].duration_ns)
            with self.assertRaisesRegex(host_span.HostSpanError, "invalid"):
                host_span.qualify_records(decoded, expected_span_ids=(1, 2))

    def test_exception_and_capacity_failure_leave_incomplete_files(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = pathlib.Path(directory)
            exception_path = directory / "exception.bin"
            with self.assertRaisesRegex(RuntimeError, "application failed"):
                with host_span.Recorder(exception_path, max_records=1):
                    raise RuntimeError("application failed")
            with self.assertRaisesRegex(host_span.HostSpanError, "not finalized"):
                host_span.decode_file(exception_path)

            capacity_path = directory / "capacity.bin"
            recorder = host_span.Recorder(capacity_path, max_records=1)
            recorder.record(1, 1, 10, 20)
            with self.assertRaisesRegex(host_span.HostSpanError, "capacity exceeded"):
                recorder.record(2, 1, 20, 30)
            with self.assertRaisesRegex(host_span.HostSpanError, "previously failed"):
                recorder.finalize()
            with self.assertRaisesRegex(host_span.HostSpanError, "not finalized"):
                host_span.decode_file(capacity_path)

    def test_existing_artifact_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "spans.bin"
            path.write_bytes(b"owner data")
            with self.assertRaises(FileExistsError):
                host_span.Recorder(path, max_records=1)
            self.assertEqual(path.read_bytes(), b"owner data")

    def test_invalid_record_poisoning_and_single_producer_enforcement(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = pathlib.Path(directory)
            invalid_path = directory / "invalid.bin"
            recorder = host_span.Recorder(invalid_path, max_records=1)
            with self.assertRaisesRegex(host_span.HostSpanError, "ordered timestamps"):
                recorder.record(1, 1, 20, 10)
            with self.assertRaisesRegex(host_span.HostSpanError, "previously failed"):
                recorder.finalize()

            thread_path = directory / "thread.bin"
            recorder = host_span.Recorder(thread_path, max_records=1)
            errors = []

            def wrong_thread():
                try:
                    recorder.record(1, 1, 10, 20)
                except Exception as error:  # capture assertion evidence from the worker
                    errors.append(error)

            worker = threading.Thread(target=wrong_thread)
            worker.start()
            worker.join()
            self.assertEqual(len(errors), 1)
            self.assertRegex(str(errors[0]), "one producer thread")
            with self.assertRaisesRegex(host_span.HostSpanError, "previously failed"):
                recorder.finalize()

    def test_monotonic_helper_and_constructor_bounds(self):
        self.assertGreater(host_span.monotonic_now_ns(), 0)
        for value in (0, True, host_span.HARD_MAX_RECORDS + 1):
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as directory:
                    with self.assertRaises(host_span.HostSpanError):
                        host_span.Recorder(pathlib.Path(directory) / "spans.bin", value)

    def test_manually_constructed_records_remain_strict(self):
        with self.assertRaisesRegex(host_span.HostSpanError, "ordered timestamps"):
            host_span.HostSpanRecord(
                sequence=0,
                sample_id=1,
                span_id=1,
                status=host_span.Status.VALID,
                start_ns=20,
                end_ns=10,
                reason=0,
            )


class StrictDecoderTests(unittest.TestCase):
    def assertRejected(self, data, message):
        with self.assertRaisesRegex(host_span.HostSpanError, message):
            host_span.decode_bytes(data)

    def test_header_corruption_is_rejected(self):
        valid_record = raw_record(0, 1, 1)
        valid = artifact_bytes([valid_record])
        fields = list(host_span.HEADER.unpack_from(valid))
        cases = (
            (0, b"BADMAGIC", "magic"),
            (1, 2, "unsupported"),
            (2, host_span.HEADER_SIZE + 1, "size"),
            (3, host_span.RECORD_SIZE + 1, "size"),
            (4, 2, "clock"),
            (5, host_span.STATE_INCOMPLETE, "not finalized"),
            (5, 9, "unknown completion"),
            (6, 0, "invalid max_records"),
            (7, 2, "exceeds its declared capacity"),
            (9, b"\x01" + bytes(27), "reserved"),
        )
        for index, value, message in cases:
            with self.subTest(index=index, value=value):
                changed = list(fields)
                changed[index] = value
                self.assertRejected(host_span.HEADER.pack(*changed) + valid_record, message)

    def test_size_checksum_and_reader_bounds_are_rejected(self):
        first = raw_record(0, 1, 1)
        valid = artifact_bytes([first])
        self.assertRejected(b"short", "shorter")
        self.assertRejected(valid[:-1], "size mismatch")
        self.assertRejected(valid + b"x", "size mismatch")
        corrupted = bytearray(valid)
        corrupted[-1] ^= 1
        self.assertRejected(corrupted, "CRC32")
        with self.assertRaisesRegex(host_span.HostSpanError, "configured reader"):
            host_span.decode_bytes(
                artifact_bytes([first, raw_record(1, 2, 1)]), max_records=1
            )

    def test_malformed_records_and_duplicates_are_rejected(self):
        cases = (
            ([raw_record(1, 1, 1)], "sequence mismatch"),
            ([raw_record(0, host_span.INVALID_SAMPLE_ID, 1)], "invalid sample"),
            ([raw_record(0, 1, 0)], "span_id zero"),
            ([raw_record(0, 1, 1, status=99)], "unknown status"),
            ([raw_record(0, 1, 1, flags=1)], "reserved"),
            ([raw_record(0, 1, 1, reserved=1)], "reserved"),
            ([raw_record(0, 1, 1, start_ns=0)], "timestamp/reason"),
            ([raw_record(0, 1, 1, start_ns=200, end_ns=100)], "timestamp/reason"),
            ([raw_record(0, 1, 1, reason=1)], "timestamp/reason"),
            ([raw_record(0, 1, 1, status=host_span.Status.INVALID)], "unavailable"),
            ([raw_record(0, 1, 1, status=host_span.Status.INVALID,
                         start_ns=0, end_ns=0, reason=0)], "unavailable"),
            ([raw_record(0, 1, 1), raw_record(1, 1, 1)], "duplicate"),
        )
        for records, message in cases:
            with self.subTest(message=message):
                self.assertRejected(artifact_bytes(records), message)

    def test_cardinality_rejects_missing_unexpected_and_missing_samples(self):
        decoded = host_span.decode_bytes(
            artifact_bytes([raw_record(0, 7, 1), raw_record(1, 8, 1)])
        )
        with self.assertRaisesRegex(host_span.HostSpanError, r"missing=\[2\]"):
            host_span.qualify_records(decoded, expected_span_ids=(1, 2))
        with self.assertRaisesRegex(host_span.HostSpanError, r"unexpected=\[1\]"):
            host_span.qualify_records(decoded, expected_span_ids=(2,))
        with self.assertRaisesRegex(host_span.HostSpanError, r"missing=\[9\]"):
            host_span.qualify_records(
                decoded, expected_span_ids=(1,), expected_sample_ids=(7, 8, 9)
            )
        with self.assertRaisesRegex(host_span.HostSpanError, "expected 3, got 2"):
            host_span.qualify_records(
                decoded, expected_span_ids=(1,), expected_sample_count=3
            )

    def test_file_decoder_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = pathlib.Path(directory)
            target = directory / "target.bin"
            target.write_bytes(artifact_bytes([raw_record(0, 1, 1)]))
            link = directory / "link.bin"
            try:
                link.symlink_to(target)
            except (OSError, NotImplementedError) as error:
                self.skipTest(f"symlinks unavailable: {error}")
            with self.assertRaisesRegex(host_span.HostSpanError, "symlink"):
                host_span.decode_file(link)


class CppAgreementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.directory = pathlib.Path(cls.temporary.name)
        cls.binary = cls.directory / ("host_span_fixture.exe" if os.name == "nt" else "host_span_fixture")
        compiler = next(
            (candidate for name in ("c++", "g++", "clang++")
             if (candidate := shutil.which(name))),
            None,
        )
        if compiler is None:
            raise unittest.SkipTest("a C++17 compiler is unavailable")
        command = [
            compiler,
            "-std=c++17",
            "-I",
            str(ROOT / "src"),
            str(CPP_FIXTURE),
            "-o",
            str(cls.binary),
        ]
        result = subprocess.run(command, check=False, capture_output=True, text=True)
        if result.returncode:
            raise AssertionError(f"C++ host-span fixture failed to compile:\n{result.stderr}")

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def run_fixture(self, mode):
        output = self.directory / f"{mode}.bin"
        result = subprocess.run(
            [str(self.binary), str(output), mode],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return output

    def test_cpp_records_decode_and_qualify_in_python(self):
        decoded = host_span.decode_file(self.run_fixture("valid"))
        self.assertEqual([record.duration_ns for record in decoded], [40, 40, 45, 50])
        host_span.qualify_records(
            decoded, expected_span_ids=(1, 2), expected_sample_ids=(10, 11)
        )

    def test_cpp_status_and_crc_agree_with_python(self):
        decoded = host_span.decode_file(self.run_fixture("statuses"))
        self.assertEqual(
            [(record.status, record.reason) for record in decoded],
            [
                (host_span.Status.VALID, 0),
                (host_span.Status.INVALID, int(host_span.Reason.ENDPOINT_INVALID)),
                (host_span.Status.DROPPED, int(host_span.Reason.UPSTREAM_DROP)),
            ],
        )

    def test_cpp_invalid_input_cannot_finalize(self):
        output = self.run_fixture("invalid")
        with self.assertRaisesRegex(host_span.HostSpanError, "not finalized"):
            host_span.decode_file(output)


if __name__ == "__main__":
    unittest.main()
