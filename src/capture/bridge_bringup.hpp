/*
 * Bringing the sensor bridge up: CUDA context, enumeration, FPGA reset, PTP convergence, sensor
 * configuration. Everything that must happen before a graph can be built, and nothing that is
 * part of the graph.
 *
 * WHY THIS EXISTS
 * ---------------
 * Two applications need an IMX274 on a Holoscan Sensor Bridge, and both used to do this for
 * themselves -- about eighty lines each of cuInit / find_channel / reset / ptp_synchronize /
 * setup_clock. The copies drifted, exactly as copies do, and the drift was not cosmetic:
 *
 *   critical_path learned that FPGA_PTP_OFM == 0 means "no PTP at all" rather than
 *   "locked to within 0 ns" -- a servo genuinely locked to nanoseconds dithers around zero, it
 *   does not sit on it. Measured 2026-07-29: with the only master stopped, SYNC_STAT read 0x0
 *   and OFM read 0, and t0 came back as 25.8 seconds, a counter running from reset rather than
 *   a wall clock, while the app cheerfully reported the clock was tracking.
 *
 *   critical_path_distributed never learned it. Its copy still accepted |offset| < 100 us, which includes
 *   zero, so the distributed topology would happily start against a free-running bridge and
 *   report photon->memory numbers computed from a counter.
 *
 * One implementation cannot drift from itself. That is the entire argument.
 *
 * The header is deliberately free of hololink types -- forward declarations and CUDA only -- so
 * it parses on a host with no sensor-bridge stack. The IMPLEMENTATION is compiled only when
 * HAVE_HOLOLINK is on; see src/capture/CMakeLists.txt.
 */
#ifndef DETERMINISM_LAB_CAPTURE_BRIDGE_BRINGUP_HPP
#define DETERMINISM_LAB_CAPTURE_BRIDGE_BRINGUP_HPP

#include <memory>
#include <string>

#include <cuda.h>

namespace hololink {
class DataChannel;
class Hololink;
namespace sensors {
    class NativeImx274Sensor;
} // namespace sensors
} // namespace hololink

namespace determinism_lab {

struct BridgeOptions {
    std::string hololink_ip = "192.168.0.3";
    int expander_configuration = 1;
    int camera_mode = 0;

    // Warm restart: skip the FPGA reset/full convergence wait, then perform a fast multi-sample
    // lock check. Saves the cold reset time without assuming the previous lock survived.
    bool skip_reset = false;

    // Sensor test pattern, or negative for "off" (a real image).
    int pattern = -1;

    // IMAGE CONTROLS. Register values applied after configure(), so they override the mode's
    // defaults rather than being overwritten by them. -1 = leave the mode default.
    //
    // digital_gain defaults to 4 rather than -1 because that is what this bring-up has always
    // applied (copied from hololink's imx274_player); leaving it unset would silently change
    // every image this lab produces. It is a whole-frame multiply, and therefore the first thing
    // to turn down when a lit scene is blown out.
    int exposure = -1;
    int analog_gain = -1;
    int digital_gain = 4;

    // CUDA_VISIBLE_DEVICES already selects the target GPU, so this is 0 in practice.
    int cuda_device_ordinal = 0;
};

/*
 * A brought-up bridge: the objects a CaptureConfig needs, kept alive together.
 *
 * Ownership matters here and used to be handled by luck. CaptureConfig holds RAW pointers to the
 * channel and the camera, so both must outlive the application that captures them -- which they
 * did only because they happened to be locals in the same scope as the app. Bundling them in one
 * object makes the lifetime a property of the type instead of a property of where someone
 * declared a variable.
 *
 * Destruction releases the CUDA primary context and stops the Hololink session, so a caller that
 * simply lets this go out of scope does the right thing.
 */
class BridgeSession {
public:
    BridgeSession();
    ~BridgeSession();
    BridgeSession(const BridgeSession&) = delete;
    BridgeSession& operator=(const BridgeSession&) = delete;

    CUcontext cuda_context() const;
    int cuda_device_ordinal() const;
    hololink::DataChannel* channel() const;
    hololink::sensors::NativeImx274Sensor* camera() const;

    // For the PTP monitor and the latency probe, which hold onto these past bring-up.
    std::shared_ptr<hololink::sensors::NativeImx274Sensor> camera_shared() const;
    std::shared_ptr<hololink::Hololink> hololink() const;
    bool ptp_locked() const;
    bool warm_start() const;
    int32_t ptp_offset_ns() const;

    // Idempotent; also called by the destructor. Explicit so a caller can stop the bridge at a
    // chosen point after run() returns rather than at end of scope.
    void stop();

    // Defined in the .cpp, where the hololink types are complete. That is what keeps this header
    // parseable on a machine with no sensor-bridge stack.
    struct Impl;

private:
    // The factory is the only thing that fills a session in; everything else reads it through the
    // accessors above.
    friend std::unique_ptr<BridgeSession> bring_up_bridge(const struct BridgeOptions&);

    std::unique_ptr<Impl> impl_;
};

/*
 * Reach the bridge and leave it ready to stream.
 *
 * Retains the CUDA primary context, enumerates the channel, constructs the sensor, applies the
 * mode, and -- unless opts.skip_reset -- resets the FPGA and waits for the PTP servo to converge
 * before returning. On return the sensor is configured and the frames it produces carry
 * timestamps in the host's time domain.
 *
 * Throws std::runtime_error if PTP cannot be established, naming the offset it measured. Failing
 * here is the point: photon->memory is meaningless without it, and the alternative is a plausible
 * number computed from a free-running counter.
 */
std::unique_ptr<BridgeSession> bring_up_bridge(const BridgeOptions& opts);

} // namespace determinism_lab

#endif // DETERMINISM_LAB_CAPTURE_BRIDGE_BRINGUP_HPP
