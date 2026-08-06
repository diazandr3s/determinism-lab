/*
 * What front-end and what GPU is this run ACTUALLY using?
 *
 * These two facts end up in the run's JSON sidecar, and the dashboard draws the app graph and
 * names the measurement rows from them -- "ROCE receiver", "sensor readout + HSB->RoCE
 * transport", "dGPU". They used to be hardcoded to roce/dgpu with a "refine per --transport in
 * Stage F" note that was never acted on, so the Mini -- which has no RDMA NIC and no discrete
 * GPU, and takes the same HSB stream through LinuxReceiverOp over sockets -- described itself as
 * a RoCE + dGPU machine. The numbers were right; every label around them was wrong.
 *
 * Both apps need the same answer, so it lives here rather than being duplicated (and drifting).
 */
#ifndef DETERMINISM_LAB_PLATFORM_PROBE_HPP
#define DETERMINISM_LAB_PLATFORM_PROBE_HPP

#include <cstdint>
#include <cstddef>
#include <iomanip>
#include <sstream>
#include <string>

// The CUDA driver API directly, NOT hololink's cuda_helper.hpp: that header lives behind
// #ifdef HAVE_HOLOLINK and is simply absent on a host with no sensor bridge, so including it here
// broke the Spark build for both apps. Everything used below (CUdevice, cuInit, cuDeviceGet,
// cuDeviceGetAttribute) comes from cuda.h, which both apps already link via CUDA::cuda_driver.
#include <cuda.h>

namespace determinism_lab {

// Sidecar codes, mirrored in dashboard/server/metrics_wire.py SOURCE_NAMES / GPU_NAMES.
enum : int64_t {
    kSourceUsb = 0,
    kSourceLinux = 1,
    kSourceCoe = 2,
    kSourceRoce = 3,
    kSourceSim = 4,
};

inline std::string source_family_name(int64_t source)
{
    if (source == kSourceUsb) {
        return "v4l2";
    }
    if (source == kSourceSim) {
        return "sim";
    }
    if (source == kSourceLinux || source == kSourceCoe || source == kSourceRoce) {
        return "hsb";
    }
    return "unknown";
}

inline std::string source_transport_name(int64_t source)
{
    if (source == kSourceUsb) {
        return "v4l2";
    }
    if (source == kSourceSim) {
        return "sim";
    }
    if (source == kSourceLinux) {
        return "sockets";
    }
    if (source == kSourceCoe) {
        return "coe";
    }
    if (source == kSourceRoce) {
        return "roce";
    }
    return "unknown";
}
enum : int64_t {
    kGpuUnknown = 0,
    kGpuIntegrated = 1,
    kGpuDiscrete = 2,
};

/*
 * Integrated or discrete?
 *
 * Ask the driver rather than infer it from the host, so this stays correct on a machine that has
 * both (the T7000 has a Thor iGPU alongside the RTX PRO 6000) and follows CUDA_VISIBLE_DEVICES
 * -- the apps are launched with the device they are meant to measure pinned to ordinal 0.
 *
 * On failure this returns kGpuUnknown. Guessing "discrete" creates a plausible but false device
 * label and is especially unsafe on new integrated-GPU platforms.
 */
struct GpuIdentity {
    int64_t target = kGpuUnknown;
    std::string uuid;
    std::string name;
    int driver_version = 0;
};

inline GpuIdentity probe_gpu_identity(int device_ordinal = 0)
{
    GpuIdentity identity;
    CUdevice dev {};
    int integrated = 0;
    if (cuInit(0) != CUDA_SUCCESS) {
        return identity;
    }
    (void)cuDriverGetVersion(&identity.driver_version);
    if (cuDeviceGet(&dev, device_ordinal) != CUDA_SUCCESS) {
        return identity;
    }
    if (cuDeviceGetAttribute(&integrated, CU_DEVICE_ATTRIBUTE_INTEGRATED, dev) == CUDA_SUCCESS) {
        identity.target = integrated ? kGpuIntegrated : kGpuDiscrete;
    }
    char name[256] {};
    if (cuDeviceGetName(name, sizeof(name), dev) == CUDA_SUCCESS) {
        identity.name = name;
    }
    CUuuid uuid {};
    if (cuDeviceGetUuid(&uuid, dev) == CUDA_SUCCESS) {
        std::ostringstream formatted;
        formatted << "GPU-" << std::hex << std::setfill('0');
        for (size_t i = 0; i < sizeof(uuid.bytes); ++i) {
            if (i == 4 || i == 6 || i == 8 || i == 10) {
                formatted << '-';
            }
            formatted << std::setw(2)
                      << static_cast<unsigned int>(static_cast<unsigned char>(uuid.bytes[i]));
        }
        identity.uuid = formatted.str();
    }
    return identity;
}

} // namespace determinism_lab

#endif // DETERMINISM_LAB_PLATFORM_PROBE_HPP
