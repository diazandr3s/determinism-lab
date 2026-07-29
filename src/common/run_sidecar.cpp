#include "common/run_sidecar.hpp"

#include <cstdio>
#include <ctime>
#include <iostream>

#include "common/metrics_wire.hpp"

namespace determinism_lab {

std::string write_run_sidecar(const std::string& metrics_dir, const RunDescription& run)
{
    if (metrics_dir.empty()) {
        return {};
    }

    // Each run gets its own timestamped pair so runs never mix; the dashboard tails the newest.
    // See dashboard/server/aggregator.py.
    const std::time_t now_t = std::time(nullptr);
    std::tm tm_buf {};
    localtime_r(&now_t, &tm_buf);
    char stamp[32];
    std::strftime(stamp, sizeof(stamp), "%Y%m%d_%H%M%S", &tm_buf);

    const std::string run_id
        = std::string("run_") + stamp + "_host" + std::to_string(run.host_id);
    const std::string metrics_file = metrics_dir + "/" + run_id + ".bin";
    const std::string sidecar = metrics_dir + "/" + run_id + ".json";

    if (std::FILE* j = std::fopen(sidecar.c_str(), "w")) {
        // kMetricsVersion comes from the same header InstrumentationOp writes records with, so the
        // sidecar cannot claim a layout the writer did not produce.
        std::fprintf(j,
            "{\"run_id\":\"%s\",\"start_unix_s\":%lld,\"host_id\":%lld,\"source\":%lld,"
            "\"gpu_target\":%lld,\"knobs\":%lld,\"load\":%s,\"show_camera\":%s,"
            "\"show_depth\":%s,\"camera_mode\":%d,\"frame_limit\":%lld,"
            "\"kernel\":\"%s\",\"bodies\":%d,\"ai_input_size\":%d,\"wire_version\":%d,"
            "\"distributed\":%s}\n",
            run_id.c_str(), static_cast<long long>(now_t),
            static_cast<long long>(run.host_id), static_cast<long long>(run.source),
            static_cast<long long>(run.gpu_target), static_cast<long long>(run.knobs),
            run.load ? "true" : "false", run.show_camera ? "true" : "false",
            run.show_depth ? "true" : "false", run.camera_mode,
            static_cast<long long>(run.frame_limit), run.kernel.c_str(), run.bodies,
            run.ai_input_size, static_cast<int>(kMetricsVersion),
            run.distributed ? "true" : "false");
        std::fclose(j);
    } else {
        // Not fatal: the run can still be measured, it just will not be discoverable from the
        // dashboard. Saying so beats a chart that silently never appears.
        std::cerr << "run sidecar: cannot write " << sidecar << std::endl;
    }

    std::cout << "metrics run: " << metrics_file << std::endl;
    return metrics_file;
}

} // namespace determinism_lab
