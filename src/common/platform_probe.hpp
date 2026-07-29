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

// The CUDA driver API directly, NOT hololink's cuda_helper.hpp: that header lives behind
// #ifdef HAVE_HOLOLINK and is simply absent on a host with no sensor bridge, so including it here
// broke the Spark build for both apps. Everything used below (CUdevice, cuInit, cuDeviceGet,
// cuDeviceGetAttribute) comes from cuda.h, which both apps already link via CUDA::cuda_driver.
#include <cuda.h>

namespace determinism_lab {

// Wire codes, mirrored in dashboard/server/metrics_wire.py SOURCE_NAMES / GPU_NAMES.
enum : int64_t {
    kSourceUsb = 0,
    kSourceLinux = 1,
    kSourceCoe = 2,
    kSourceRoce = 3,
    kSourceSim = 4,
};
enum : int64_t {
    kGpuUnknown = 0,
    kGpuIntegrated = 1,
    kGpuDiscrete = 2,
};

/*
 * Which HSB receiver did this binary get built with?
 *
 * The choice is made at CONFIGURE time, not run time: src/CMakeLists.txt probes for hololink's
 * roce_receiver target and turns HAVE_ROCE off when the host has no RDMA NIC, after which the
 * apps instantiate LinuxReceiverOp instead. So the build flag is the honest answer, and asking
 * it here keeps the label in step with the operator that is actually in the graph.
 */
// SUPERSEDED by CaptureSource::source_code(); remove once both apps are wired to the capture
// layer. It answers a RUNTIME question ("which receiver is actually in the graph?") with a
// BUILD-TIME constant, which is wrong the moment a machine can build more than one transport --
// the Spark compiles RoCE but is not cabled to the sensor bridge, so this would report roce for
// a run that is really taking sockets or the webcam.
inline int64_t hsb_source_code()
{
#ifdef HAVE_ROCE
    return kSourceRoce;
#else
    return kSourceLinux;
#endif
}

/*
 * Integrated or discrete?
 *
 * Ask the driver rather than infer it from the host, so this stays correct on a machine that has
 * both (the T7000 has a Thor iGPU alongside the RTX PRO 6000) and follows CUDA_VISIBLE_DEVICES
 * -- the apps are launched with the device they are meant to measure pinned to ordinal 0.
 *
 * On failure this returns kGpuDiscrete rather than kGpuUnknown: every host that reaches this
 * path today is measuring on a real GPU, and reporting "-" would be a worse lie than the
 * historical default.
 */
inline int64_t gpu_target_code(int device_ordinal = 0)
{
    CUdevice dev {};
    int integrated = 0;
    if (cuInit(0) != CUDA_SUCCESS) {
        return kGpuDiscrete;
    }
    if (cuDeviceGet(&dev, device_ordinal) != CUDA_SUCCESS) {
        return kGpuDiscrete;
    }
    if (cuDeviceGetAttribute(&integrated, CU_DEVICE_ATTRIBUTE_INTEGRATED, dev) != CUDA_SUCCESS) {
        return kGpuDiscrete;
    }
    return integrated ? kGpuIntegrated : kGpuDiscrete;
}

} // namespace determinism_lab

#endif // DETERMINISM_LAB_PLATFORM_PROBE_HPP
