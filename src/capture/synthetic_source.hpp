/*
 * SyntheticSource: the ingest path for a machine with nothing plugged into it.
 *
 * The third CaptureSource, and the one that proves the interface was worth building: it shares no
 * hardware, no library and no assumption with the other two, and yet neither application's
 * compose() changed to accommodate it.
 *
 * Its graph deliberately mirrors the V4L2 path -- generator -> FormatConverterOp -> tee -- rather
 * than emitting the final tensor directly. Skipping the converter would leave frame preparation
 * structurally zero, one of the four charts permanently empty, and this platform quietly
 * incomparable with every other. A passthrough that costs what a passthrough costs is a real
 * measurement; an absent stage is not.
 *
 * See operators/synthetic_capture/synthetic_capture.hpp for what the generator does and does not
 * claim to be, and docs/findings/synthetic_source_design.md for the reasoning behind the two axes.
 */
#ifndef DETERMINISM_LAB_CAPTURE_SYNTHETIC_SOURCE_HPP
#define DETERMINISM_LAB_CAPTURE_SYNTHETIC_SOURCE_HPP

#include <string>

#include "capture/capture_source.hpp"

namespace determinism_lab {

/*
 * Resolve the requested geometry.
 *
 * `sim_bytes` wins when set: someone dialling payload size does not want to do arithmetic, and
 * asking for "8 MB" should not require knowing that 8 MB of RGBA at 1920 wide is 1092 rows. The
 * width is held and the height derived, so the frame stays a real image and every downstream
 * operator keeps working on it.
 *
 * Rounds UP to a whole row, so the achieved size can exceed the request by up to one row. That
 * difference is reported rather than swallowed -- a transport study whose x-axis is silently
 * wrong is worse than one that refuses to run. Never rounds DOWN: the distributed topology sizes
 * its UCXX receive buffer from this, and a buffer under the payload fails every receive with
 * "Message truncated".
 *
 * MIRRORED in dashboard/server/platform_profile.py sim_geometry(), because the UI has to label a
 * chart before any run exists. dashboard/tests/test_sim_geometry.py pins the rule for both.
 */
void resolve_sim_geometry(int64_t sim_bytes, int& width, int& height);

class SyntheticSource : public CaptureSource {
public:
    explicit SyntheticSource(const CaptureConfig& cfg);

    CaptureGraph compose(holoscan::Application& app) override;
    int64_t wire_bytes() const override;
    int64_t source_code() const override;
    std::string description() const override;
    int frame_width() const override;
    int frame_height() const override;
    int bayer_format() const override;
    std::string tee_tensor_name() const override;

private:
    CaptureConfig cfg_;
    int width_ = 0;
    int height_ = 0;
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_CAPTURE_SYNTHETIC_SOURCE_HPP
