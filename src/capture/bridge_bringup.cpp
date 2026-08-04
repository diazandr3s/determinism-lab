#include "capture/bridge_bringup.hpp"

#include <chrono>
#include <cmath>
#include <cstdlib>
#include <iostream>
#include <stdexcept>
#include <string>
#include <thread>

#include <hololink/common/cuda_helper.hpp>
#include <hololink/core/data_channel.hpp>
#include <hololink/core/enumerator.hpp>
#include <hololink/core/hololink.hpp>
#include <hololink/sensors/camera/imx274/native_imx274_sensor.hpp>

namespace determinism_lab {

namespace {

    /*
     * ptp_synchronize() returns as soon as FPGA_PTP_SYNC_STAT says sync messages have been seen.
     * The servo keeps converging for tens of seconds after that, and after a reset it starts far
     * out. Poll offset-from-master until it stays small, so t0 and the host clock genuinely share
     * a time domain before anything is measured.
     *
     * Returns false rather than throwing on timeout: a bridge that is merely SLOW to converge
     * still produces usable frames, and refusing to run would be a worse answer than running with
     * a warning. A bridge with no master at all is a different case and is rejected in
     * establish_ptp() below.
     */
    bool wait_for_ptp_convergence(const std::shared_ptr<hololink::Hololink>& hololink,
        int32_t threshold_ns = 10000, int required_consecutive = 6, double timeout_s = 180.0)
    {
        const auto deadline
            = std::chrono::steady_clock::now() + std::chrono::duration<double>(timeout_s);
        int consecutive = 0;
        while (consecutive < required_consecutive) {
            const auto offset_ns
                = static_cast<int32_t>(hololink->read_uint32(hololink::FPGA_PTP_OFM));
            consecutive = (std::abs(offset_ns) < threshold_ns) ? consecutive + 1 : 0;
            if (std::chrono::steady_clock::now() > deadline) {
                std::cerr << "PTP offset-from-master did not converge below " << threshold_ns
                          << " ns within " << timeout_s << " s (last: " << offset_ns
                          << " ns); photon->memory numbers will be offset." << std::endl;
                return false;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(500));
        }
        return true;
    }

    void establish_ptp(const std::shared_ptr<hololink::Hololink>& hololink)
    {
        std::cout << "Waiting for PTP sync." << std::endl;
        if (!hololink->ptp_synchronize()) {
            // PTP_SYNC_STAT reports only that the FPGA has SEEN sync messages recently, and after
            // a reset it can stay 0 even while the servo is in fact tracking. Observed on this
            // bench: a cold start failed here with PTP_SYNC_STAT=0x0 while FPGA_PTP_OFM read
            // -8 ns, i.e. locked to within nanoseconds. Throwing on the status bit alone refuses
            // to start a perfectly synchronised rig -- and from the dashboard that is an app which
            // simply will not launch.
            //
            // So fall back to the measurement that actually matters: the offset from master.
            const auto offset_ns
                = static_cast<int32_t>(hololink->read_uint32(hololink::FPGA_PTP_OFM));

            // EXACTLY ZERO IS NOT "PERFECTLY LOCKED", IT IS "NO PTP AT ALL".
            //
            // This fallback used to accept |offset| < 100 us, which includes 0 -- and 0 is what
            // the register reads when the FPGA has no master and is disciplining nothing. So the
            // app read "no PTP whatsoever" as "locked to within 0 ns" and started anyway, with a
            // free-running bridge counter. Measured 2026-07-29: with the only master stopped,
            // SYNC_STAT=0x0 and OFM=0, and t0 came back as 25.8 seconds -- a counter running from
            // reset, not a wall clock -- while this message reported the clock was tracking.
            //
            // A servo genuinely locked to nanoseconds dithers around zero; it does not sit on it.
            // Requiring a NON-ZERO offset costs nothing real and closes the hole.
            //
            // 100 us is far looser than the 10 us we converge to, but decisively "not garbage".
            if (offset_ns != 0 && std::abs(offset_ns) < 100000) {
                std::cout << "PTP_SYNC_STAT is clear, but offset-from-master is " << offset_ns
                          << " ns -- the clock is tracking; continuing." << std::endl;
            } else {
                throw std::runtime_error("Failed to synchronize PTP (offset-from-master "
                    + std::to_string(offset_ns) + " ns); is ptp4l running on the host?");
            }
        }
        std::cout << "PTP sync messages seen; waiting for offset convergence." << std::endl;
        wait_for_ptp_convergence(hololink);
        std::cout << "PTP converged." << std::endl;
    }

} // namespace

// Held out of line so the header can forward-declare every hololink type it mentions.
struct BridgeSession::Impl {
    CUdevice cu_device {};
    CUcontext cu_context = nullptr;
    int cuda_device_ordinal = 0;
    bool context_retained = false;
    bool stopped = false;

    hololink::Metadata channel_metadata;
    std::unique_ptr<hololink::DataChannel> channel;
    std::shared_ptr<hololink::sensors::NativeImx274Sensor> camera;
    std::shared_ptr<hololink::Hololink> hololink_device;
};

BridgeSession::BridgeSession()
    : impl_(std::make_unique<Impl>())
{
}

BridgeSession::~BridgeSession()
{
    stop();
}

CUcontext BridgeSession::cuda_context() const { return impl_->cu_context; }

int BridgeSession::cuda_device_ordinal() const { return impl_->cuda_device_ordinal; }

hololink::DataChannel* BridgeSession::channel() const { return impl_->channel.get(); }

hololink::sensors::NativeImx274Sensor* BridgeSession::camera() const
{
    return impl_->camera.get();
}

std::shared_ptr<hololink::sensors::NativeImx274Sensor> BridgeSession::camera_shared() const
{
    return impl_->camera;
}

std::shared_ptr<hololink::Hololink> BridgeSession::hololink() const
{
    return impl_->hololink_device;
}

void BridgeSession::stop()
{
    if (impl_->stopped) {
        return;
    }
    impl_->stopped = true;
    // Both of these can throw, and this runs from a destructor. A bridge that is already gone is
    // not a reason to terminate the process on the way out.
    try {
        if (impl_->hololink_device) {
            impl_->hololink_device->stop();
        }
    } catch (const std::exception& e) {
        std::cerr << "bridge: stop failed (" << e.what() << "); continuing" << std::endl;
    }
    if (impl_->context_retained) {
        try {
            CudaCheck(cuDevicePrimaryCtxRelease(impl_->cu_device));
        } catch (const std::exception& e) {
            std::cerr << "bridge: CUDA context release failed (" << e.what() << ")" << std::endl;
        }
        impl_->context_retained = false;
    }
}

std::unique_ptr<BridgeSession> bring_up_bridge(const BridgeOptions& opts)
{
    auto session = std::make_unique<BridgeSession>();
    auto& s = *session->impl_;

    // Get a handle to the GPU. CUDA_VISIBLE_DEVICES has already selected which one.
    CudaCheck(cuInit(0));
    s.cuda_device_ordinal = opts.cuda_device_ordinal;
    CudaCheck(cuDeviceGet(&s.cu_device, s.cuda_device_ordinal));
    CudaCheck(cuDevicePrimaryCtxRetain(&s.cu_context, s.cu_device));
    s.context_retained = true;

    // Data channel and sensor.
    s.channel_metadata = hololink::Enumerator::find_channel(opts.hololink_ip);
    s.channel = std::make_unique<hololink::DataChannel>(s.channel_metadata);
    s.camera = std::make_shared<hololink::sensors::NativeImx274Sensor>(
        *s.channel, opts.expander_configuration);
    s.hololink_device = s.channel->hololink();

    s.hololink_device->start();
    if (!opts.skip_reset) {
        // reset() drops the PTP lock, so establishing it has to follow rather than precede.
        s.hololink_device->reset();
        establish_ptp(s.hololink_device);
    } else {
        std::cout << "Skipping reset (fast restart); assuming PTP already converged." << std::endl;
    }

    // Sensor configuration, mirroring hololink's examples/imx274_player.cpp. set_mode() also
    // fixes get_width()/get_height()/csi_length(), which HsbSource reads when it builds the graph.
    const auto mode = static_cast<hololink::sensors::imx274_mode::Mode>(opts.camera_mode);
    s.camera->set_mode(mode);
    s.camera->setup_clock();
    s.camera->configure(mode);
    // IMAGE CONTROLS, after configure() so these override the mode's defaults rather than being
    // overwritten by them.
    //
    // -1 means "leave what configure() chose". Exposure and analog gain default to that because
    // the mode tables are the vendor's and we have no better number; digital gain defaults to 4
    // because that is what this bring-up has always applied, copied from hololink's
    // imx274_player, and changing it silently would move every image this lab has produced.
    //
    // Digital gain is a whole-frame multiply, so a scene that blows out when you add light is
    // usually this rather than exposure -- try --digital-gain=1 before anything else.
    if (opts.exposure >= 0) {
        s.camera->set_exposure_reg(static_cast<uint32_t>(opts.exposure));
    }
    if (opts.analog_gain >= 0) {
        s.camera->set_analog_gain_reg(static_cast<uint32_t>(opts.analog_gain));
    }
    if (opts.digital_gain >= 0) {
        s.camera->set_digital_gain_reg(static_cast<uint32_t>(opts.digital_gain));
    }
    std::cout << "sensor: exposure=" << (opts.exposure >= 0 ? std::to_string(opts.exposure)
                                                            : std::string("mode default"))
              << " analog_gain=" << (opts.analog_gain >= 0 ? std::to_string(opts.analog_gain)
                                                           : std::string("mode default"))
              << " digital_gain=" << opts.digital_gain << std::endl;
    if (opts.pattern >= 0) {
        s.camera->test_pattern(static_cast<uint8_t>(opts.pattern));
    }

    return session;
}

} // namespace determinism_lab
