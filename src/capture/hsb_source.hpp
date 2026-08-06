#ifndef DETERMINISM_LAB_CAPTURE_HSB_SOURCE_HPP
#define DETERMINISM_LAB_CAPTURE_HSB_SOURCE_HPP

#include "capture/capture_source.hpp"

namespace determinism_lab {

/*
 * Lattice HSB + IMX274 ingest, over whichever transport this machine actually has.
 *
 * ONE class, not three, because the transport is the only thing that differs: all three
 * receivers carry the same FPGA metadata and feed the same repository-owned ArrivalStampOp, and
 * everything downstream (CSI unpack -> optical-black -> demosaic) is identical. Making
 * them separate CaptureSources would duplicate that tail three times for no gain -- exactly the
 * drift this refactor exists to prevent.
 *
 * Transport is chosen at RUNTIME:
 *
 *   coe      P1772B Camera-over-Ethernet. The Thor Mini's native path and its default.
 *   roce     RDMA. The T7000's default; also the Spark's once its ConnectX-7 is cabled to the
 *            sensor bridge -- which must be a config change, not a rebuild.
 *   sockets  Plain UDP via LinuxReceiverOp. Works anywhere the HSB is reachable, so it is the
 *            universal fallback and the bring-up path when a faster transport misbehaves.
 *
 * Only transports COMPILED INTO this build are offered; availability is a build question,
 * selection is not. See capture_source.hpp.
 */
class HsbSource : public CaptureSource {
public:
    // `transport` is already resolved to a concrete value by make_capture_source (never "auto").
    HsbSource(CaptureConfig cfg, std::string transport)
        : cfg_(std::move(cfg))
        , transport_(std::move(transport))
    {
    }

    CaptureGraph compose(holoscan::Application& app) override;
    int64_t wire_bytes() const override;
    int frame_width() const override;
    int frame_height() const override;
    int bayer_format() const override;
    std::string tee_tensor_name() const override;
    int64_t source_code() const override;
    std::string description() const override;

private:
    const CaptureConfig cfg_;
    const std::string transport_;
};

// Is this transport present in THIS BUILD? (Not: is it cabled.)
bool hsb_transport_built(const std::string& transport);

// Best transport this machine can use right now, or "" if the HSB stack is absent entirely.
// Probes the system -- an RDMA device that exists but is not attached must not be chosen.
std::string hsb_probe_transport(const std::string& ibv_name, uint32_t ibv_port);

// True only for the exact RoCE device/port when sysfs reports logical ACTIVE, physical LinkUp,
// and Ethernet link-layer state. Device-directory existence alone is not readiness.
bool hsb_rdma_port_active(const std::string& ibv_name, uint32_t ibv_port);

} // namespace determinism_lab

#endif // DETERMINISM_LAB_CAPTURE_HSB_SOURCE_HPP
