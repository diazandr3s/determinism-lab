#ifndef DETERMINISM_LAB_CAPTURE_V4L2_SOURCE_HPP
#define DETERMINISM_LAB_CAPTURE_V4L2_SOURCE_HPP

#include "capture/capture_source.hpp"

namespace determinism_lab {

// USB webcam ingest. Built on every platform -- it needs nothing but Holoscan, and it is the
// fallback that lets a machine take part in the demo before its sensor bridge is wired.
class V4l2Source : public CaptureSource {
public:
    explicit V4l2Source(CaptureConfig cfg)
        : cfg_(std::move(cfg))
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
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_CAPTURE_V4L2_SOURCE_HPP
