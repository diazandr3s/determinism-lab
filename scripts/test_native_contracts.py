#!/usr/bin/env python3
"""Host-runnable checks for native benchmark contracts (no Holoscan/CUDA required)."""

from __future__ import annotations

import json
import hashlib
import os
import re
import subprocess
import tempfile
import textwrap
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def test_sidecar_and_synthetic_contract() -> None:
    harness = r'''
#include <fstream>
#include <iostream>
#include <string>

#include "common/cpu_contract.hpp"
#include "common/run_sidecar.hpp"
#include "common/synthetic_contract.hpp"

int main(int argc, char** argv) {
    determinism_lab::RunDescription run;
    run.host_id = 255;
    run.application_id = "critical-path-distributed";
    run.device_uuid = "0123456789abcdef0123456789abcdef";
    run.source = 4;
    run.gpu_target = 1;
    run.knobs = 9;
    run.knobs_effective = 9;
    run.critical_sms = 16;
    run.load_sms = 32;
    run.load = true;
    run.distributed = true;
    run.topology = "distributed";
    run.requested_source = "sim";
    run.effective_source = "sim";
    run.transport = "sim";
    run.sim_transport = "udp";
    run.width = 1920;
    run.height = 1080;
    run.fps = 30.0;
    run.deadline_ms = 1000.0 / 30.0;
    run.sim_chunk = determinism_lab::effective_sim_chunk_bytes("udp", 1920LL * 1080 * 4, 0);
    run.engine_path = "/work/models/engine\"name.engine";
    run.engine_sha256 = std::string(64, 'a');
    run.ai_model = "DA3-BASE";
    run.git_revision = std::string(40, 'd');
    run.git_dirty = true;
    run.deployment_manifest_sha256 = std::string(64, 'e');
    run.binary_sha256 = std::string(64, 'b');
    run.image_id = "sha256:" + std::string(64, 'c');
    run.gpu_uuid = "GPU-01234567-89ab-cdef-0123-456789abcdef";
    run.gpu_name = "Test GPU \\\"quoted\\\"";
    run.cuda_driver_version = 12080;
    run.kernel_release = "6.12-test";
    auto prepared = determinism_lab::prepare_run_sidecar(argv[1], run);
    if (std::ifstream(prepared.sidecar_file).good()) {
        return 2; // prepare must not publish a knob/provenance claim before graph composition
    }
    determinism_lab::publish_run_sidecar(prepared);
    std::cout << prepared.metrics_file << "\n";
    std::cout << determinism_lab::write_run_sidecar(argv[1], run) << "\n";
    try {
        run.device_uuid = "not-a-device-uuid";
        (void)determinism_lab::write_run_sidecar(argv[1], run);
        return 3;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED malformed device identity\n";
    }
    try {
        run.device_uuid = "0123456789abcdef0123456789abcdef";
        run.source = 3;
        run.effective_source = "hsb";
        run.transport = "roce";
        run.ptp_locked = false;
        (void)determinism_lab::write_run_sidecar(argv[1], run);
        return 4;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED unqualified PTP state\n";
    }
    try {
        run.source = 4;
        run.effective_source = "sim";
        run.transport = "sim";
        run.load = false;
        (void)determinism_lab::write_run_sidecar(argv[1], run);
        return 5;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED model identity without load\n";
    }
    run.ai_model.clear();
    run.engine_path.clear();
    run.engine_sha256.clear();
    run.knobs = 8;
    run.knobs_effective = 8;
    try {
        run.host_id = 0;
        (void)determinism_lab::write_run_sidecar(argv[1], run);
        return 6;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED reserved host zero\n";
    }
    run.host_id = 255;
    try {
        run.ptp_warm_start = true;
        (void)determinism_lab::write_run_sidecar(argv[1], run);
        return 7;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED PTP state on non-HSB source\n";
    }
    run.ptp_warm_start = false;
    try {
        run.transport = "v4l2";
        (void)determinism_lab::write_run_sidecar(argv[1], run);
        return 8;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED inconsistent source identity\n";
    }
    run.transport = "sim";
    try {
        run.cuda_mps_requested = true;
        (void)determinism_lab::write_run_sidecar(argv[1], run);
        return 9;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED requested/effective MPS mismatch\n";
    }
    run.cuda_mps_active = true;
    try {
        (void)determinism_lab::write_run_sidecar(argv[1], run);
        return 10;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED MPS claim on integrated GPU\n";
    }
    run.cuda_mps_requested = false;
    run.cuda_mps_active = false;
    try {
        run.knobs = 0;
        run.knobs_effective = 0;
        (void)determinism_lab::write_run_sidecar(argv[1], run);
        return 11;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED inactive K3 with nonzero SM allocation\n";
    }
    run.critical_sms = 0;
    run.load_sms = 0;
    run.source = 0;
    run.requested_source = "v4l2";
    run.effective_source = "v4l2";
    run.transport = "v4l2";
    run.sim_transport.clear();
    run.sim_chunk = 0;
    try {
        (void)determinism_lab::write_run_sidecar(argv[1], run);
        return 12;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED V4L2 sidecar without FOURCC\n";
    }
    run.video_format = "MJPG";
    run.v4l2_endpoint_fingerprint_sha256 = std::string(64, 'b');
    std::cout << determinism_lab::write_run_sidecar(argv[1], run) << "\n";
    run.source = 3;
    run.requested_source = "roce";
    run.effective_source = "hsb";
    run.transport = "roce";
    run.video_format.clear();
    run.v4l2_endpoint_fingerprint_sha256.clear();
    run.sim_transport.clear();
    run.sim_chunk = 0;
    run.ptp_locked = true;
    run.ptp_warm_start = true;
    // Exactly zero is the best possible locked PTP offset, not missing evidence.
    run.ptp_offset_ns = 0;
    std::cout << determinism_lab::write_run_sidecar(argv[1], run) << "\n";
    const std::vector<int> available {3, 5};
    determinism_lab::validate_cpu_roles_against_online_ids(
        {{"critical", 3}, {"dispatcher", 5}}, available);
    determinism_lab::validate_cpu_roles_against_online_ids(
        {{"critical", 3}, {"critical", 5}}, available);
    try {
        determinism_lab::validate_cpu_roles_against_online_ids(
            {{"critical", 3}, {"load", 3}}, available);
        return 13;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED duplicate CPU roles\n";
    }
    try {
        determinism_lab::validate_cpu_roles_against_online_ids({{"critical", 7}}, available);
        return 14;
    } catch (const std::runtime_error&) {
        std::cout << "REJECTED unavailable CPU role\n";
    }
    if (determinism_lab::sim_chunk_count(10000, 4096) != 3
        || !determinism_lab::valid_sim_packet_fields(10000, 4096, 0, 3, 4096, 10, 20)
        || !determinism_lab::valid_sim_packet_fields(10000, 4096, 2, 3, 1808, 10, 20)
        || determinism_lab::valid_sim_packet_fields(10000, 4096, 2, 2, 1808, 10, 20)
        || determinism_lab::valid_sim_packet_fields(10000, 4096, 2, 3, 1807, 10, 20)
        || determinism_lab::valid_sim_packet_fields(10000, 4096, 2, 3, 1808, 20, 10)) {
        return 15;
    }
    std::cout << determinism_lab::effective_sim_chunk_bytes("memory", 100000, 8192) << " "
              << determinism_lab::effective_sim_chunk_bytes("tcp", 100000, 0) << " "
              << determinism_lab::effective_sim_chunk_bytes("udp", 100000, 0) << " "
              << determinism_lab::effective_sim_chunk_bytes("udp", 100000, 8192) << "\n";
}
'''
    with tempfile.TemporaryDirectory(prefix="detlab-native-contract-") as temp:
        temp_path = Path(temp)
        source = temp_path / "contract_test.cpp"
        binary = temp_path / "contract_test"
        results = temp_path / "results"
        results.mkdir()
        source.write_text(harness, encoding="utf-8")
        compiler = subprocess.run(
            [
                "c++",
                "-std=c++17",
                f"-I{ROOT / 'src'}",
                str(source),
                str(ROOT / "src/common/run_sidecar.cpp"),
                "-o",
                str(binary),
            ],
            text=True,
            capture_output=True,
        )
        require(compiler.returncode == 0, f"sidecar contract compile failed:\n{compiler.stderr}")
        run = subprocess.run([str(binary), str(results)], text=True, capture_output=True)
        require(run.returncode == 0, f"sidecar contract executable failed:\n{run.stderr}")
        lines = [line for line in run.stdout.splitlines() if line]
        # write_run_sidecar logs the metrics path before returning it; the harness then prints
        # the returned value. Count only the latter so the test verifies two distinct writes.
        metrics_paths = [
            Path(line)
            for line in lines
            if line.endswith(".bin") and not line.startswith("metrics run: ")
        ]
        require(len(metrics_paths) == 4, f"expected four metrics paths, got: {lines}")
        require(len(set(metrics_paths)) == 4, "rapid sidecar writes collided")
        require(lines[-1] == "0 100000 65467 8192", f"unexpected chunk contract: {lines[-1]}")

        sidecars = sorted(results.glob("*.json"))
        require(len(sidecars) == 4, "expected four atomically published sidecars")
        require(not list(results.glob("*.tmp.*")), "temporary sidecar was left behind")
        uuids: set[str] = set()
        for sidecar in sidecars:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
            require(data["schema_version"] == 1 and data["wire_version"] == 4,
                    "sidecar schema/wire version mismatch")
            require(type(data["cuda_mps_requested"]) is bool
                    and type(data["cuda_mps_active"]) is bool
                    and data["cuda_mps_requested"] is False
                    and data["cuda_mps_active"] is False,
                    "CUDA MPS requested/effective provenance missing")
            require(data["application_id"] == "critical-path-distributed",
                    "application identity missing")
            require(data["manifest_complete"] is True, "manifest is not marked complete")
            require(data["host_id"] == 255, "upper wire host-ID boundary changed")
            require(data["device_uuid"] == "0123456789abcdef0123456789abcdef",
                    "stable device identity changed")
            require(data["fps"] == 30 and abs(data["deadline_ms"] - 1000 / 30) < 1e-9,
                    "effective deadline is not derived from FPS")
            require(data["timestamp_contract"] == "determinism-lab/timestamps/v1"
                    and data["t1_clock"] == "host_realtime"
                    and data["t1_semantics"] == "post_receiver_observation"
                    and data["host_duration_clock"] == "host_monotonic"
                    and data["tf_t2_encoding"] == "t1_plus_monotonic_delta"
                    and data["ai_duration_clock"] == "host_monotonic",
                    "host timestamp semantics envelope is incomplete")
            if data["effective_source"] == "sim":
                require(data["transport"] == "sim" and data["sim_transport"] == "udp"
                        and data["sim_chunk"] == 65467,
                        "effective synthetic source/transport missing")
                require(data["t0_clock"] == "host_realtime_projected"
                        and data["t0_semantics"] == "scheduled_frame_time"
                        and data["tm_clock"] == "host_realtime_projected"
                        and data["tm_semantics"] == "producer_payload_complete",
                        "synthetic timestamp semantics are not explicit")
                require(data["video_format"] == "" and data["critical_sms"] == 16
                        and data["load_sms"] == 32,
                        "effective K3 allocation or non-V4L2 format invariant missing")
            elif data["effective_source"] == "v4l2":
                require(data["transport"] == "v4l2" and data["sim_transport"] == ""
                        and data["video_format"] == "MJPG"
                        and data["v4l2_endpoint_fingerprint_sha256"] == "b" * 64
                        and data["critical_sms"] == 0 and data["load_sms"] == 0,
                        "effective V4L2 FOURCC or inactive K3 allocation missing")
            else:
                require(data["effective_source"] == "hsb" and data["transport"] == "roce"
                        and data["sim_transport"] == "",
                        "effective HSB source/transport missing")
                require(data["ptp_locked"] is True and data["ptp_offset_ns"] == 0,
                        "an exact zero locked PTP offset was not preserved")
                require(data["t0_clock"] == "fpga_ptp"
                        and data["t0_semantics"] == "hsb_frame_timestamp"
                        and data["tm_clock"] == "fpga_ptp"
                        and data["tm_semantics"] == "hsb_payload_timestamp",
                        "HSB timestamp semantics are not explicit")
                require(data["video_format"] == "" and data["critical_sms"] == 0
                        and data["load_sms"] == 0
                        and data["v4l2_endpoint_fingerprint_sha256"] == "",
                        "non-V4L2/K3 inactive sidecar defaults are not exact")
            if data["load"]:
                require(data["engine_sha256"] == "a" * 64
                        and data["ai_model"] == "DA3-BASE",
                        "load artifact/model provenance missing")
            else:
                require(data["engine_path"] == "" and data["engine_sha256"] == ""
                        and data["ai_model"] == "",
                        "no-load sidecar claims an AI artifact or model")
            require(data["image_id"] == "sha256:" + "c" * 64
                    and data["image_digest"] == data["image_id"],
                    "artifact provenance missing")
            require(data["binary_sha256"] == "b" * 64
                    and data["git_revision"] == "d" * 40
                    and data["git_dirty"] is True
                    and data["deployment_manifest_sha256"] == "e" * 64
                    and data["gpu_uuid"].startswith("GPU-")
                    and data["gpu_name"] == 'Test GPU \\"quoted\\"'
                    and data["cuda_driver_version"] == 12080,
                    "binary/platform provenance missing")
            require(re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                                 data["run_uuid"]) is not None,
                    "run_uuid is not RFC4122 v4")
            uuids.add(data["run_uuid"])
        require(len(uuids) == 4, "run UUIDs collided")


def test_single_option_parser() -> None:
    """Compile the real single-app parser against a tiny Holoscan log-level stub."""
    harness = r'''
#include "apps/critical_path/options.hpp"

int main(int argc, char** argv) {
    determinism_lab::Options options;
    const auto result = determinism_lab::parse_options(argc, argv, options);
    return result == determinism_lab::ParseOutcome::Failure ? 2 : 0;
}
'''
    holoscan_stub = r'''
#pragma once
namespace holoscan {
enum class LogLevel { TRACE, DEBUG, INFO, WARN, ERROR };
}
'''
    with tempfile.TemporaryDirectory(prefix="detlab-options-contract-") as temp:
        temp_path = Path(temp)
        include = temp_path / "include" / "holoscan"
        include.mkdir(parents=True)
        (include / "holoscan.hpp").write_text(holoscan_stub, encoding="utf-8")
        source = temp_path / "options_test.cpp"
        binary = temp_path / "options_test"
        source.write_text(harness, encoding="utf-8")
        compiler = subprocess.run(
            [
                "c++",
                "-std=c++17",
                f"-I{temp_path / 'include'}",
                f"-I{ROOT / 'src'}",
                str(source),
                str(ROOT / "src/apps/critical_path/options.cpp"),
                "-o",
                str(binary),
            ],
            text=True,
            capture_output=True,
        )
        require(compiler.returncode == 0, f"option parser compile failed:\n{compiler.stderr}")

        engine = temp_path / "test.engine"
        engine.write_bytes(b"engine")

        valid_cases = [
            ["--source", "sim", "--exposure", "-1"],
            ["--source=sim", "--sim-fps=59.94", "--knobs=k1,k2"],
            ["--source", "v4l2", "--gpu-target", "auto",
             "--v4l2-endpoint-fingerprint-sha256", "b" * 64],
            ["--source", "v4l2", "--video-format", "GREY",
             "--v4l2-endpoint-fingerprint-sha256", "b" * 64,
             "--cuda-mps-requested", "0", "--cuda-mps-active", "0"],
            ["--source", "sim", "--validate-only",
             "--cuda-mps-requested", "1", "--cuda-mps-active", "1"],
            ["--source", "sim", "--host-id", "255"],
            ["--source", "sim", "--load", "--engine", str(engine),
             "--ai-model", "DA3-SMALL"],
        ]
        invalid_cases = [
            ["--source", "roce"],
            ["--source", "roce", "--hololink", "999.1.1.1",
             "--expander-configuration", "0"],
            ["--source", "roce", "--hololink", "192.168.0.2",
             "--expander-configuration", "8"],
            ["--source", "sim", "--transp", "sim"],
            ["--source", "sim", "--transport", "roce"],
            ["--source", "sim", "--sim-fps", "nan"],
            ["--source", "sim", "--sim-fps", "60fps"],
            ["--source", "sim", "--pattern", "256"],
            ["--source", "sim", "--ibv-port", "4294967297"],
            ["--source", "sim", "--ibv-port", "-1"],
            ["--source", "sim", "--knobs", "none,k1"],
            ["--source", "sim", "--knobs", "k4"],
            ["--source", "sim", "--gpu-target", "mystery"],
            ["--source", "sim", "--host-id", "0"],
            ["--source", "sim", "--host-id", "256"],
            ["--source", "sim", "--host-id", "1junk"],
            ["--source", "sim", "--host-id", " 1"],
            ["--source", "sim", "--load", "--engine", str(engine),
             "--ai-model", "DA3-TYPO"],
            ["--source", "sim", "--ai-model", "DA3-BASE"],
            ["--source", "v4l2", "--video-format", "TOO-LONG"],
            ["--source", "v4l2", "--video-format", "YUY!"],
            ["--source", "v4l2", "--v4l2-endpoint-fingerprint-sha256", "B" * 63],
            ["--source", "v4l2", "--v4l2-endpoint-fingerprint-sha256", "B" * 64],
            ["--source", "sim", "--cuda-mps-requested", "yes",
             "--cuda-mps-active", "0"],
            ["--source", "sim", "--validate-only",
             "--cuda-mps-requested", "1", "--cuda-mps-active", "0"],
            ["--source", "sim", "--cuda-mps-requested", "1",
             "--cuda-mps-active", "1"],
            ["--source", "sim", "positional"],
        ]
        for args in valid_cases:
            run = subprocess.run([str(binary), *args], text=True, capture_output=True)
            require(run.returncode == 0, f"valid arguments rejected: {args}\n{run.stderr}")
        mps_pipe = temp_path / "mps-pipe"
        mps_pipe.mkdir()
        (mps_pipe / "control").touch()
        active_mps = subprocess.run(
            [str(binary), "--source", "sim", "--cuda-mps-requested", "1",
             "--cuda-mps-active", "1"],
            env=dict(os.environ, CUDA_MPS_PIPE_DIRECTORY=str(mps_pipe)),
            text=True,
            capture_output=True,
        )
        require(active_mps.returncode == 0,
                f"verified active MPS endpoint was rejected:\n{active_mps.stderr}")
        for args in invalid_cases:
            run = subprocess.run([str(binary), *args], text=True, capture_output=True)
            require(run.returncode != 0, f"invalid arguments accepted: {args}")


def test_timestamp_projection_contract() -> None:
    harness = r'''
#include <cstdint>
#include <limits>

#include "common/timestamp_contract.hpp"

int main() {
    constexpr int64_t realtime = 1700000000000000000LL;
    constexpr int64_t monotonic = 5000000000LL;
    int64_t t0 = 0, tf = 0, t2 = 0;
    if (!determinism_lab::project_monotonic_to_realtime(
            realtime, monotonic, monotonic - 2000000, t0)
        || !determinism_lab::project_monotonic_to_realtime(
            realtime, monotonic, monotonic + 3000000, tf)
        || !determinism_lab::project_monotonic_to_realtime(
            realtime, monotonic, monotonic + 9000000, t2)) {
        return 1;
    }
    if (realtime - t0 != 2000000 || tf - realtime != 3000000
        || t2 - tf != 6000000) {
        return 2;
    }
    int64_t invalid = 0;
    if (determinism_lab::project_monotonic_to_realtime(
            std::numeric_limits<int64_t>::max() - 1, monotonic, monotonic + 2, invalid)
        || determinism_lab::project_monotonic_to_realtime(realtime, 0, monotonic, invalid)) {
        return 3;
    }
    return 0;
}
'''
    with tempfile.TemporaryDirectory(prefix="detlab-timestamp-contract-") as temp:
        temp_path = Path(temp)
        source = temp_path / "timestamp_test.cpp"
        binary = temp_path / "timestamp_test"
        source.write_text(harness, encoding="utf-8")
        compiler = subprocess.run(
            ["c++", "-std=c++17", f"-I{ROOT / 'src'}", str(source), "-o", str(binary)],
            text=True, capture_output=True,
        )
        require(compiler.returncode == 0,
                f"timestamp contract compile failed:\n{compiler.stderr}")
        run = subprocess.run([str(binary)], text=True, capture_output=True)
        require(run.returncode == 0,
                f"timestamp projection arithmetic failed with {run.returncode}")


def test_nearest_rank_contract() -> None:
    harness = r'''
#include <stdexcept>
#include "common/statistics.hpp"

int main() {
    if (determinism_lab::nearest_rank_index(6, 50) != 2) return 1;
    if (determinism_lab::nearest_rank_index(6, 99) != 5) return 2;
    if (determinism_lab::nearest_rank_index(4, 90) != 3) return 3;
    try {
        (void)determinism_lab::nearest_rank_index(0, 50);
        return 4;
    } catch (const std::invalid_argument&) {
    }
    return 0;
}
'''
    with tempfile.TemporaryDirectory(prefix="detlab-nearest-rank-") as temp:
        temp_path = Path(temp)
        source = temp_path / "nearest_rank.cpp"
        binary = temp_path / "nearest_rank"
        source.write_text(harness, encoding="utf-8")
        compiler = subprocess.run(
            ["c++", "-std=c++17", f"-I{ROOT / 'src'}", str(source), "-o", str(binary)],
            text=True, capture_output=True,
        )
        require(compiler.returncode == 0,
                f"nearest-rank contract compile failed:\n{compiler.stderr}")
        run = subprocess.run([str(binary)], text=True, capture_output=True)
        require(run.returncode == 0,
                f"nearest-rank arithmetic failed with {run.returncode}")


def test_platform_probe_contract() -> None:
    """Compile the CUDA-driver-only probe against a deterministic driver stub."""
    cuda_stub = r'''
#pragma once
#include <cstring>
typedef int CUdevice;
typedef int CUresult;
struct CUuuid { char bytes[16]; };
#define CUDA_SUCCESS 0
#define CU_DEVICE_ATTRIBUTE_INTEGRATED 1
inline CUresult cuInit(unsigned int) { return CUDA_SUCCESS; }
inline CUresult cuDriverGetVersion(int* value) { *value = 12080; return CUDA_SUCCESS; }
inline CUresult cuDeviceGet(CUdevice* device, int ordinal) { *device = ordinal; return CUDA_SUCCESS; }
inline CUresult cuDeviceGetAttribute(int* value, int, CUdevice) { *value = 1; return CUDA_SUCCESS; }
inline CUresult cuDeviceGetName(char* value, int size, CUdevice) {
    std::strncpy(value, "Stub GPU", static_cast<unsigned long>(size));
    return CUDA_SUCCESS;
}
inline CUresult cuDeviceGetUuid(CUuuid* value, CUdevice) {
    for (int i = 0; i < 16; ++i) value->bytes[i] = static_cast<char>(i);
    return CUDA_SUCCESS;
}
'''
    harness = r'''
#include <iostream>
#include "common/platform_probe.hpp"
int main() {
    const auto gpu = determinism_lab::probe_gpu_identity();
    std::cout << gpu.target << "\n" << gpu.uuid << "\n" << gpu.name << "\n"
              << gpu.driver_version << "\n";
}
'''
    with tempfile.TemporaryDirectory(prefix="detlab-platform-contract-") as temp:
        temp_path = Path(temp)
        (temp_path / "cuda.h").write_text(cuda_stub, encoding="utf-8")
        source = temp_path / "platform_test.cpp"
        binary = temp_path / "platform_test"
        source.write_text(harness, encoding="utf-8")
        compiler = subprocess.run(
            [
                "c++",
                "-std=c++17",
                f"-I{temp_path}",
                f"-I{ROOT / 'src'}",
                str(source),
                "-o",
                str(binary),
            ],
            text=True,
            capture_output=True,
        )
        require(compiler.returncode == 0, f"platform probe compile failed:\n{compiler.stderr}")
        run = subprocess.run([str(binary)], text=True, capture_output=True)
        require(run.returncode == 0, f"platform probe failed:\n{run.stderr}")
        require(
            run.stdout.splitlines()
            == ["1", "GPU-00010203-0405-0607-0809-0a0b0c0d0e0f", "Stub GPU", "12080"],
            f"unexpected platform identity: {run.stdout}",
        )


def test_launcher_early_validation() -> None:
    launcher = ROOT / "scripts/run_app.sh"
    invalid_action = subprocess.run(
        ["bash", str(launcher), "not-an-action"], text=True, capture_output=True
    )
    require(invalid_action.returncode != 0 and "usage:" in invalid_action.stderr,
            "launcher accepted an unknown action")

    for host_id in ("0", "256", "true"):
        env = dict(os.environ, HOST_ID=host_id, SOURCE="sim")
        run = subprocess.run(
            ["bash", str(launcher), "start"], env=env, text=True, capture_output=True
        )
        require(run.returncode != 0 and "wire range 1..255" in run.stderr,
                f"launcher accepted invalid HOST_ID={host_id!r}")

    env = dict(os.environ, HOST_ID="255", SOURCE="typo")
    invalid_source = subprocess.run(
        ["bash", str(launcher), "start"], env=env, text=True, capture_output=True
    )
    require(invalid_source.returncode != 0 and "unknown SOURCE" in invalid_source.stderr,
            "launcher fell through to HSB for an unknown source")

    invalid_retain = subprocess.run(
        ["bash", str(launcher), "start"],
        env=dict(os.environ, SOURCE="sim", SMOKE_RETAIN_UNITS="yes"),
        text=True,
        capture_output=True,
    )
    require(invalid_retain.returncode == 2 and "must be exactly 0 or 1" in invalid_retain.stderr,
            "launcher accepted an ambiguous smoke unit-retention mode")

    invalid_mps = subprocess.run(
        ["bash", str(launcher), "start"],
        env=dict(os.environ, SOURCE="sim", MPS="true"),
        text=True,
        capture_output=True,
    )
    require(invalid_mps.returncode == 2 and "MPS must be exactly 0 or 1" in invalid_mps.stderr,
            "launcher accepted an ambiguous MPS request")

    # product_uuid is legitimately absent on Arm targets (including T7000).  A PATH-local cat
    # lets this host-runnable test exercise the actual launcher without making identity paths
    # configurable (which would weaken the target binding).
    with tempfile.TemporaryDirectory(prefix="detlab-missing-dmi-") as temp:
        temp_path = Path(temp)
        fake_cat = temp_path / "cat"
        known_machine_id = "0123456789abcdef0123456789abcdef"
        fake_cat.write_text(
            "#!/usr/bin/env bash\n"
            "case \"${1:-}\" in\n"
            f"  /etc/machine-id) printf '%s\\n' '{known_machine_id}' ;;\n"
            "  /sys/class/dmi/id/product_uuid) exit 1 ;;\n"
            "  *) exec /bin/cat \"$@\" ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        fake_cat.chmod(0o700)
        expected_fingerprint = hashlib.sha256(
            f"machine-id={known_machine_id}\nproduct-uuid=\n".encode()
        ).hexdigest()
        missing_dmi = subprocess.run(
            ["bash", str(launcher), "start"],
            env=dict(
                os.environ,
                HOME=temp,
                PATH=f"{temp}{os.pathsep}{os.environ.get('PATH', '')}",
                SOURCE="sim",
                DEVICE_UUID="00000000-0000-0000-0000-000000000000",
                TARGET_FINGERPRINT_SHA256=expected_fingerprint,
            ),
            text=True,
            capture_output=True,
        )
        require(
            missing_dmi.returncode != 0
            and (
                "lifecycle lock prerequisite is missing" in missing_dmi.stderr
                or "deployment root is missing" in missing_dmi.stderr
            )
            and "target fingerprint mismatch" not in missing_dmi.stderr,
            "a missing optional DMI UUID prevented the hardware fingerprint preflight: "
            f"rc={missing_dmi.returncode}, stderr={missing_dmi.stderr!r}",
        )
        fake_cat.write_text(
            "#!/usr/bin/env bash\n"
            "case \"${1:-}\" in\n"
            "  /etc/machine-id|/sys/class/dmi/id/product_uuid) exit 1 ;;\n"
            "  *) exec /bin/cat \"$@\" ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        missing_machine_id = subprocess.run(
            ["bash", str(launcher), "start"],
            env=dict(
                os.environ,
                HOME=temp,
                PATH=f"{temp}{os.pathsep}{os.environ.get('PATH', '')}",
                SOURCE="sim",
                DEVICE_UUID="00000000-0000-0000-0000-000000000000",
                TARGET_FINGERPRINT_SHA256="0" * 64,
            ),
            text=True,
            capture_output=True,
        )
        require(
            missing_machine_id.returncode == 2
            and "target machine-id is unavailable" in missing_machine_id.stderr,
            "a missing mandatory machine-id bypassed the explicit fail-closed diagnostic",
        )

    # `index` is an awk built-in and GNU awk refuses it as a -v variable name.  Exercise the
    # portable spelling used by the target clock-attestation filter.
    awk_clock_filter = subprocess.run(
        [
            "awk",
            "-F",
            "\t",
            "-v",
            "gpu_index=1",
            "$4 == gpu_index { found += 1 } END { exit(found == 1 ? 0 : 1) }",
        ],
        input="v1\tboot\tnvidia-smi\t1\n",
        text=True,
        capture_output=True,
    )
    require(
        awk_clock_filter.returncode == 0,
        f"portable awk clock-index filter failed: {awk_clock_filter.stderr}",
    )

    for protected in (
        ["--source", "roce"],
        ["--device-uuid=00000000-0000-0000-0000-000000000000"],
        ["--git-revision", "0" * 40],
        ["--metrics-dir=/tmp/forged"],
        ["--role", "ai"],
        ["--cuda-mps-active", "1"],
    ):
        protected_run = subprocess.run(
            ["bash", str(launcher), "start", *protected],
            env=dict(os.environ, SOURCE="sim"), text=True, capture_output=True,
        )
        require(
            protected_run.returncode == 2 and "launcher-owned" in protected_run.stderr,
            f"launcher accepted protected raw arguments: {protected}",
        )

    for address, expander, expected in (
        ("999.1.1.1", "1", "not a valid IPv4"),
        ("192.168.0.3", "8", "EXPANDER in 0..7"),
    ):
        env = dict(
            os.environ,
            HOST_ID="1",
            SOURCE="roce",
            HOLOLINK_IP=address,
            EXPANDER=expander,
        )
        invalid_hsb = subprocess.run(
            ["bash", str(launcher), "start"], env=env, text=True, capture_output=True
        )
        require(
            invalid_hsb.returncode != 0 and expected in invalid_hsb.stderr,
            f"launcher accepted invalid HSB identity {address!r}/camera {expander!r}",
        )


def test_static_fail_closed_contracts() -> None:
    single_options = (ROOT / "src/apps/critical_path/options.cpp").read_text(encoding="utf-8")
    distributed = (ROOT / "src/apps/critical_path_distributed/main.cpp").read_text(encoding="utf-8")
    knobs = (ROOT / "src/knobs/knobs.cpp").read_text(encoding="utf-8")
    launcher = (ROOT / "scripts/run_app.sh").read_text(encoding="utf-8")
    instrumentation = (ROOT / "src/operators/instrumentation/instrumentation.cpp").read_text(
        encoding="utf-8"
    )
    ai = (ROOT / "src/operators/ai_benchmark/ai_benchmark.cpp").read_text(encoding="utf-8")
    ai_header = (ROOT / "src/operators/ai_benchmark/ai_benchmark.hpp").read_text(
        encoding="utf-8"
    )
    bridge = (ROOT / "src/capture/bridge_bringup.cpp").read_text(encoding="utf-8")
    arrival = (ROOT / "src/operators/arrival_stamp/arrival_stamp.cpp").read_text(
        encoding="utf-8"
    )
    prep = (ROOT / "src/operators/prep_stamp/prep_stamp.cpp").read_text(encoding="utf-8")
    frame_prep_timing = (
        ROOT / "src/operators/frame_prep_timing/frame_prep_timing.cpp"
    ).read_text(encoding="utf-8")
    hsb = (ROOT / "src/capture/hsb_source.cpp").read_text(encoding="utf-8")
    synthetic_source = (ROOT / "src/capture/synthetic_source.cpp").read_text(encoding="utf-8")
    synthetic_op = (ROOT / "src/operators/synthetic_capture/synthetic_capture.cpp").read_text(
        encoding="utf-8"
    )
    synthetic_header = (
        ROOT / "src/operators/synthetic_capture/synthetic_capture.hpp"
    ).read_text(encoding="utf-8")
    capture_factory = (ROOT / "src/capture/capture_factory.cpp").read_text(encoding="utf-8")
    ucxx_receiver = (
        ROOT / "external/operators/ucxx_send_receive/receiver_op/ucxx_receiver_op.cpp"
    ).read_text(encoding="utf-8")
    ucxx_serialization = (
        ROOT / "external/operators/ucxx_send_receive/serialize_tensor.cpp"
    ).read_text(encoding="utf-8")
    smoke_test = (ROOT / "scripts/smoke_test.py").read_text(encoding="utf-8")
    app_builder = (ROOT / "scripts/build_apps_transactional.sh").read_text(encoding="utf-8")
    span_report = (ROOT / "scripts/span_report.py").read_text(encoding="utf-8")
    workflow = (ROOT / "labctl/workflow.py").read_text(encoding="utf-8")

    declared_single = set(re.findall(r'\{ "([a-z0-9-]+)",', single_options))
    declared_distributed = set(re.findall(r'\{ "([a-z0-9-]+)",', distributed))
    missing_distributed = sorted(declared_single - declared_distributed)
    require(not missing_distributed,
            f"distributed app is missing shared options: {missing_distributed}")

    shared = {
        "transport",
        "ibv-port",
        "sim-chunk",
        "static-engine",
        "no-result-sync",
        "scheduler",
        "workers",
        "load",
        "show-camera",
        "show-depth",
        "pattern",
        "device-uuid",
        "engine-sha256",
        "ai-model",
        "git-revision",
        "git-dirty",
        "deployment-manifest-sha256",
        "binary-sha256",
        "image-id",
        "validate-only",
    }
    for option in shared:
        needle = f'{{ "{option}",'
        require(needle in single_options, f"single app is missing --{option}")
        require(needle in distributed, f"distributed app is missing --{option}")

    require('Unknown option --' in single_options and 'Unknown option --' in distributed,
            "unknown long options are not fail-closed")
    require(
        'CONSUMER_SRC=(--source v4l2 --video-width "$VIDEO_WIDTH" '
        '--video-height "$VIDEO_HEIGHT"' in launcher
        and '--v4l2-endpoint-fingerprint-sha256 "$V4L2_ENDPOINT_FINGERPRINT_SHA256")'
        in launcher,
        "distributed V4L2 consumer roles do not receive the endpoint fingerprint",
    )
    require('K4 is not implemented' in single_options and 'K4 is not implemented' in distributed,
            "K4 is not rejected in both topologies")
    require(
        launcher.count(
            'run_app.sh: requested runtime scheduling was not effective; check Logs.') == 2,
        "both reference topologies must fail the launch when runtime attestation mismatches",
    )
    require('validate_knob_config(knobs)' in (ROOT / "src/apps/critical_path/main.cpp").read_text(),
            "single app does not preflight knobs")
    require('validate_knob_config(cfg.knob_cfg)' in distributed,
            "distributed app does not preflight knobs")
    require('throw std::runtime_error("K3:' in knobs,
            "unrealizable K3 still silently degrades")
    require('if (cfg.pm_qos_latency_us < 0)' in knobs,
            "PM-QoS cannot be disabled independently")
    require('could not activate PM QoS' in knobs
            and 'int32_t target = cfg.pm_qos_latency_us' in knobs
            and 'HOLOSCAN_LOG_WARN("K1:' not in knobs,
            "PM-QoS can still publish effective provenance after activation fails")
    require('cfg_.dynamic_input_dims' in distributed
            and 'capture_cfg.sim_chunk = cfg.sim_chunk' in distributed,
            "distributed static-engine or sim-chunk setting is not applied")
    require('bridge_opts.pattern = cfg.pattern_set' in distributed,
            "distributed camera pattern is parsed but not applied")
    require('invalid_metadata_count_++' in instrumentation and 'frame_number >= 0' in instrumentation,
            "invalid frame metadata is not rejected")
    require('cuda_check(cudaStreamSynchronize' in ai,
            "AI CUDA synchronization errors are ignored")
    require('CLOCK_MONOTONIC' in ai and 'CLOCK_REALTIME' not in ai,
            "AI duration timing is vulnerable to wall-clock steps")
    require('try_push_entry' in ai and 'if (!channel_.get()->try_push_entry' in ai
            and 'return;' in ai[ai.index('if (!channel_.get()->try_push_entry'):],
            "AI overflow can enter inference without a matching timestamp reservation")
    require('static constexpr uint64_t kRingSize' not in ai_header
            and 'std::atomic<uint8_t> state_' in ai_header
            and 'std::lock_guard<std::mutex> guard(mutex_)' in ai
            and 'r.frame_idx = stamp.frame_idx' in ai
            and 'out.cumulative_drops = admission_drops_.load' in ai
            and 'r.aux = stamp.cumulative_drops' in ai,
            "AI samples are not single-reservation, contiguous, and drop-accounted")
    require('ai_channel_' not in instrumentation and '->latency()' not in instrumentation
            and 'slot.ai_ns = ai_ns' in instrumentation,
            "critical records still attach an unkeyed latest AI latency")
    require('CLOCK_MONOTONIC' in prep and 'CLOCK_REALTIME' not in prep
            and 'kPreparedMonotonicMetadata' in prep,
            "preparation timing does not enforce the monotonic metadata contract")
    require('frame_prep_timing_started' in arrival
            and 'frame_prep_timing_completed' not in arrival
            and 'frame_prep_timing_started' in prep
            and 'frame_prep_timing_completed' in prep
            and 'frame_prep_timing_completed' in instrumentation,
            "CUDA preparation correlation overwrites metadata or skips a boundary")
    require('spec.param(cuda_stream_pool_' in arrival
            and 'spec.param(cuda_stream_pool_' in prep,
            "CUDA preparation stamps do not declare their explicit stream-pool argument")
    require('cudaEventRecord(slot.begin, stream)' in frame_prep_timing
            and 'cudaEventRecord(slot.end, stream)' in frame_prep_timing
            and 'cudaEventElapsedTime' in frame_prep_timing
            and 'cudaEventSynchronize' not in frame_prep_timing
            and 'cudaStreamSynchronize' not in frame_prep_timing,
            "CUDA preparation timing is not paired or introduced a synchronization")
    require('CLOCK_MONOTONIC' in instrumentation and 'CLOCK_REALTIME' not in instrumentation
            and 'project_monotonic_to_realtime' in instrumentation
            and 'kArrivalMonotonicMetadata' in instrumentation,
            "critical host spans do not use anchored monotonic timing")
    require('CLOCK_MONOTONIC' in arrival and 'CLOCK_REALTIME' in arrival
            and 'kArrivalMonotonicMetadata' in arrival,
            "arrival operator does not create a paired realtime/monotonic anchor")
    received_s_check = arrival.index('meta->has_key("received_s")')
    received_ns_check = arrival.index('meta->has_key("received_ns")')
    received_s_erase = arrival.index('meta->erase("received_s")')
    received_ns_erase = arrival.index('meta->erase("received_ns")')
    received_s_set = arrival.index('meta->set("received_s"')
    received_ns_set = arrival.index('meta->set("received_ns"')
    require(received_s_check < received_s_erase < received_s_set
            and received_ns_check < received_ns_erase < received_ns_set
            and 'upstream_received_s != upstream_received_ns' in arrival
            and 'metadata_policy(' not in arrival,
            "arrival t1 does not precisely replace a complete vendor timestamp pair")
    require(hsb.count('make_operator<ArrivalStampOp>("arrival_stamp",') == 2
            and 'app.add_flow(receiver, arrival_stamp' in hsb
            and 'app.add_flow(coe, arrival_stamp' in hsb,
            "HSB transports do not stamp t1 immediately after their receivers")
    require('make_operator<ArrivalStampOp>("arrival_stamp",' in synthetic_source
            and 'app.add_flow(generator, stamp' in synthetic_source,
            "synthetic frames bypass the repository arrival anchor")
    require('CLOCK_MONOTONIC' in synthetic_op and 'CLOCK_REALTIME' not in synthetic_op
            and 'kSyntheticT0MonotonicMetadata' in synthetic_op,
            "synthetic pacing/source timing is vulnerable to wall-clock steps")
    require('device_ring_' not in synthetic_header and 'allocator->allocate' in synthetic_op
            and '[owned_frame](void*) mutable' in synthetic_op
            and 'output pool exhausted; refusing to overwrite' in synthetic_op
            and '[](void*) { return nvidia::gxf::Success; }' not in synthetic_op,
            "synthetic output buffers are not entity-owned and fail-closed under backlog")
    require('MSG_TRUNC' in synthetic_op and 'valid_packet_header' in synthetic_op
            and 'std::vector<bool> seen' in synthetic_op
            and 'TCP chunks disagree on frame identity or timestamps' in synthetic_op
            and 'std::exchange(recv_fd_, -1)' in synthetic_op,
            "synthetic socket framing or descriptor lifetime is not fail-closed")
    require('hsb_rdma_port_active(cfg.ibv_name, cfg.ibv_port)' in capture_factory
            and 'base + "state", 4' in hsb and 'base + "phys_state", 5' in hsb
            and 'layer == "Ethernet"' in hsb,
            "RoCE readiness does not prove the requested active Ethernet port")
    require('throw std::runtime_error("PTP offset-from-master did not converge' in bridge
            and 'verify_warm_ptp' in bridge and 's.ptp_locked = true' in bridge,
            "cold/warm PTP qualification does not fail closed")
    single_main = (ROOT / "src/apps/critical_path/main.cpp").read_text(encoding="utf-8")
    require('.detach()' not in single_main and 'class InstrumentThreads' in single_main
            and 'instruments.stop_and_join()' in single_main,
            "optional instrument threads can outlive the bridge session")
    require('load_ops.push_back(std::static_pointer_cast<Operator>(ai_stamp))' in single_main
            and 'load_ops.push_back(std::static_pointer_cast<Operator>(ai_bench))' in single_main
            and 'apply_thread_pinning(*this, cfg_.knob_cfg, {}, all_ops)' in distributed,
            "K2 does not cover both AI measurement endpoints in both topologies")
    require('validate_cpu_roles_against_online_ids' in (
                ROOT / "src/common/cpu_contract.hpp").read_text()
            and 'roles must use disjoint CPU sets' in (
                ROOT / "src/common/cpu_contract.hpp").read_text()
            and 'sched_getaffinity' in knobs and 'validate_cpu_roles(cfg)' in knobs,
            "runtime CPU roles are not checked against online disjoint CPU sets")
    require('holoscan::Arg("log_perf_stats", cfg.ebs_log_perf_stats)' in knobs
            and 'holoscan::Arg("stop_on_deadlock", false)' not in knobs,
            "EBS controls use an unknown argument or prevent finite runs from terminating")
    require('cfg.role == "critical" || cfg.role == "ai"' in distributed
            and 'apply_dispatcher_env(cfg.knob_cfg)' in distributed
            and 'apply_pm_qos(cfg.knob_cfg)' in distributed
            and 'apply_branch_flow_environment(cfg.knob_cfg)' in distributed,
            "distributed measured roles do not apply the same process-local scheduling controls")
    require(single_main.index('application->compose_graph()')
            < single_main.index('publish_run_sidecar(prepared_sidecar)')
            and distributed.index('app->compose_graph()', distributed.index('role == "critical"'))
            < distributed.index('publish_run_sidecar(prepared_sidecar)'),
            "run provenance is published before requested graph resources are composed")
    require('set -Eeuo pipefail' in launcher and 'verify_unit_started' in launcher,
            "launcher does not propagate failures")
    require("machine_id=$({ cat /etc/machine-id 2>/dev/null || true; } "
            "| tr -d '[:space:]')" in launcher
            and "product_uuid=$({ cat /sys/class/dmi/id/product_uuid 2>/dev/null "
                "|| true; }" in launcher,
            "optional hardware identity reads can abort silently under pipefail")
    require('-v backend="$EXPECTED_CLOCK_BACKEND" -v gpu_index="$EXPECTED_CLOCK_INDEX"'
            in launcher
            and '$4 == gpu_index' in launcher
            and '-v index="$EXPECTED_CLOCK_INDEX"' not in launcher,
            "clock attestation uses an awk built-in name as a variable")
    stop_app = launcher[launcher.index("stop_app() {"):launcher.index("verify_unit_started() {")]
    require('systemctl show "$u" -p ActiveState --value' in stop_app
            and 'docker container ls -a --filter "name=^/${u}$"' in stop_app
            and "application stop postcondition failed" in stop_app
            and "return 1" in stop_app,
            "launcher stop does not fail closed on residual or unverifiable app state")
    cleanup_start = launcher.index("cleanup_failed_launch() {")
    cleanup_block = launcher[cleanup_start:
                             launcher.index('case "$ACTION" in', cleanup_start)]
    stop_case = launcher[launcher.index("  stop)"):launcher.index("  start|restart)")]
    require('stop_app || cleanup_rc=$?' in cleanup_block
            and 'trap - ERR EXIT' in cleanup_block
            and 'stop_mps || return 1' in stop_app
            and stop_app.index("application stop postcondition failed")
                < stop_app.index("stop_mps || return 1")
            and 'stop_app || {' in stop_case
            and 'exit "$stop_rc"' in stop_case,
            "launcher can skip lab-owned MPS cleanup or lose a stop failure")
    require('10#$HOST_ID < 1' in launcher and '10#$HOST_ID > 255' in launcher,
            "launcher accepts the reserved wire host ID 0")
    require('HOLOLINK_IP="${HOLOLINK_IP:-}"' in launcher
            and 'EXPANDER="${EXPANDER:-}"' in launcher
            and 'EXPANDER in 0..7' in launcher,
            "launcher still guesses a bench-specific HSB address or camera")
    require('--validate-only' in launcher
            and launcher.index('--validate-only', launcher.index('  start|restart)'))
            < launcher.index('    stop_app\n', launcher.index('  start|restart)')),
            "launcher does not validate the final application arguments before stopping")
    require('--engine-sha256' in launcher and '--ai-model' in launcher
            and 'AI_MODEL=DA3-SMALL|DA3-BASE' in launcher and '--image-id' in launcher
            and '--device-uuid' in launcher and '--binary-sha256' in launcher
            and '.labctl-source-provenance' in launcher
            and '--deployment-manifest-sha256' in launcher,
            "launcher does not pass immutable provenance")
    protected_scan = launcher.index('raw_option="${raw_arg%%=*}"')
    first_image_inspect = launcher.index("IMAGE_ID=$(docker image inspect")
    require(protected_scan < first_image_inspect
            and "--source|--pattern|--hololink" in launcher
            and "--device-uuid|--image-id|--git-revision" in launcher
            and "--role|--ucxx-host|--ucxx-port|--validate-only" in launcher,
            "launcher-owned identity/source/provenance flags are not rejected before preflight")
    start_case = launcher.index("  start|restart)")
    mps_preflight_call = launcher.index(
        '[ "$MPS_REQUESTED" = "0" ] || preflight_mps', start_case)
    mutating_stop = launcher.index("    stop_app\n", start_case)
    require(mps_preflight_call < mutating_stop
            and "mps_process_context_matches" in launcher
            and "start_ticks=" in launcher
            and "pipe_dev_inode=" in launcher
            and "pipe_owner_mode=" in launcher
            and "CUDA_MPS_PIPE_DIRECTORY" in launcher
            and '--cuda-mps-requested "$MPS_REQUESTED"' in launcher
            and '--cuda-mps-active "$MPS_REQUESTED"' in launcher
            and launcher.count('"${MPS_PROVENANCE_FLAGS[@]}"') == 2
            and "refusing to stop MPS" in launcher,
            "MPS ownership/context is not verified before mutation and shutdown")
    runtime_provenance = (
        ROOT / "src/common/runtime_provenance.hpp"
    ).read_text(encoding="utf-8")
    sidecar = (ROOT / "src/common/run_sidecar.cpp").read_text(encoding="utf-8")
    require("valid_v4l2_fourcc" in runtime_provenance
            and 'control_path += "control"' in runtime_provenance
            and "requested != active" in runtime_provenance
            and "run.cuda_mps_requested != run.cuda_mps_active" in sidecar
            and "run.critical_sms == 0 && run.load_sms == 0" in sidecar
            and 'string_field(json, "video_format", run.video_format)' in sidecar
            and '"v4l2_endpoint_fingerprint_sha256"' in sidecar
            and "run.cuda_mps_requested = o.cuda_mps_requested" in single_main
            and "run.cuda_mps_requested = cfg.cuda_mps_requested" in distributed,
            "effective MPS/SM/V4L2 provenance is not shared, exact, and fail-closed")
    require("launch_after_loopback_port" in launcher
            and "determinism-lab-role-waiter" in launcher
            and 'sudo -n systemd-run "${SYSTEMD_RUN_NO_EXPAND[@]}" --unit="$unit"' in launcher
            and ") >/dev/null 2>&1 &" not in launcher
            and "trap cleanup_failed_launch ERR EXIT" in launcher
            and launcher.count("trap - ERR EXIT") == 3,
            "distributed optional roles can fail invisibly or leave unmanaged waiters")
    require("SYSTEMD_RUN_NO_EXPAND=(--expand-environment=no)" in launcher
            and '--setenv="WAITER_PORT=$port"' in launcher
            and '"/dev/tcp/127.0.0.1/${WAITER_PORT}"' in launcher
            and "--expand-environment=no --unit=" not in launcher,
            "the managed waiter's port is not correct under both systemd expansion behaviours")
    require('critical host path [' in span_report
            and 'receiver->enqueue [experimental]' in span_report
            and 'enqueue->result [experimental]' in span_report
            and 'read_critical_records' in span_report
            and '"the application kernel"' not in span_report,
            "standalone span report still mislabels asynchronous components or omits host path")
    distributed_launch = launcher.index('sudo -n systemd-run --unit="$UNIT_CRIT"', start_case)
    first_waiter = launcher.index('launch_after_loopback_port "$UNIT_AI"', distributed_launch)
    critical_observation = launcher.index('verify_unit_started "$UNIT_CRIT"', first_waiter)
    require(distributed_launch < first_waiter < critical_observation
            and 'REQUESTED_ROLE_UNITS+=("$UNIT_AI")' in launcher
            and 'for requested_unit in "${REQUESTED_ROLE_UNITS[@]}"' in launcher,
            "finite distributed producers can finish before requested dependent waiters are registered")
    require('SMOKE_RETAIN_UNITS="${SMOKE_RETAIN_UNITS:-0}"' in launcher
            and 'SYSTEMD_LIFETIME_ARGS=(--collect)' in launcher
            and launcher.count('"${SYSTEMD_LIFETIME_ARGS[@]}"') == 3
            and '"$UNIT_AI" "$UNIT_CAM" "$UNIT_DEPTH"' in launcher,
            "finite smoke runs cannot retain and clean every requested unit for exit verification")
    require(distributed.count('Arg("hostname", std::string("127.0.0.1"))') == 3
            and 'Arg("hostname", std::string("0.0.0.0"))' not in distributed,
            "distributed UCXX listeners are exposed beyond host loopback")
    require('mapfile -t GPU_INVENTORY' in launcher
            and '"${#GPU_INVENTORY[@]}" -eq 1' in launcher
            and '[[ "$gpu_name" =~ Thor|GB10 ]]' in launcher
            and 'DGPU_UUID cannot be used on a single-GPU' in launcher,
            "DGX Spark/GB10 can be misclassified as a UUID-pinned discrete GPU")
    require('if [ -z "${ENGINE:-}" ] || [ -z "${AI_MODEL:-}" ]' in launcher
            and '--load requires explicit ENGINE and AI_MODEL' in launcher
            and 'V4L2=>gb10' in launcher
            and 'da3_${EFFECTIVE_AI_MODEL:-DA3-BASE}' not in launcher,
            "launcher still derives GPU-specific engine identity from the capture source")
    require("labctl smoke" in smoke_test and "retired" in smoke_test.lower(),
            "legacy smoke wrapper does not direct users to the guarded labctl workflow")
    require('ENGINE=str(engine_path), AI_MODEL="DA3-BASE"' in workflow
            and 'expected_engine_path=engine_path' in workflow
            and 'expected_engine_sha256=engine_sha256' in workflow
            and 'engines_result["identities"]["DA3-BASE"]["path"]' in workflow
            and 'engines_result["identities"]["DA3-BASE"]["engine_sha256"]' in workflow,
            "guarded smoke workflow supplies an engine without its explicit model identity")
    validation_call = ucxx_receiver.index("validateTensorHeader(")
    shape_construction = ucxx_receiver.index("std::vector<int32_t> dims")
    require(validation_call < shape_construction
            and "std::memcpy(&header, header_buffer_.data()" in ucxx_receiver
            and "buffer_size must be positive" in ucxx_receiver,
            "UCXX receiver trusts wire header fields before validation")
    require("rank > Shape::kMaxRank" in ucxx_serialization
            and "supportedPrimitiveSize" in ucxx_serialization
            and "sender storage does not match receive_on_device" in ucxx_serialization
            and "numeric_limits<uint64_t>::max() - span" in ucxx_serialization
            and "span > capacity" in ucxx_serialization,
            "UCXX tensor header validation lacks bounds/type/storage/overflow checks")

    cmake = (ROOT / "src/CMakeLists.txt").read_text(encoding="utf-8")
    require('CMAKE_CUDA_ARCHITECTURES "native"' in cmake and 'sm_121' in cmake,
            "target-native CUDA architecture contract does not cover GB10")
    catalog = json.loads((ROOT / "catalog/catalog.json").read_text(encoding="utf-8"))
    platform_arches = {
        platform["id"]: (platform.get("build_profile") or {}).get("cuda_arch")
        for platform in catalog["platforms"]
    }
    require(platform_arches.get("igx-thor-t7000") == "120"
            and platform_arches.get("igx-thor-t5000") == "110"
            and platform_arches.get("dgx-spark") == "121",
            "registered platform families do not map to explicit CUDA architectures")
    require('f"CUDA_ARCH={shlex.quote(cuda_arch)}' in workflow
            and '-DCMAKE_CUDA_ARCHITECTURES=$CUDA_ARCH' in app_builder
            and '--gpus all --runtime=nvidia -e CUDA_VISIBLE_DEVICES=0' in app_builder
            and '-v "$root:/work:ro" -v "$candidate:/build" -w /build' in app_builder
            and '$candidate:/work/build' not in app_builder
            and 'platform was not recognised safely' in workflow,
            "labctl build does not apply or fail closed on the resolved GPU architecture")


def main() -> None:
    tests = [
        test_sidecar_and_synthetic_contract,
        test_single_option_parser,
        test_timestamp_projection_contract,
        test_nearest_rank_contract,
        test_platform_probe_contract,
        test_launcher_early_validation,
        test_static_fail_closed_contracts,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print(f"PASS {len(tests)} native contract groups")


if __name__ == "__main__":
    main()
