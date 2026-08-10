/*
 * HSB / IMX274 ingest. See hsb_source.hpp for why the three transports share one class.
 *
 * TWO STAGES, because the transports do not all reach raw Bayer the same way:
 *
 *   stage 1  get to raw Bayer
 *     roce/sockets : <receiver> -> CsiToBayerOp
 *     coe          : FusaCoeCaptureOp ALONE -- it is declared
 *                    `public holoscan::Operator, public csi::CsiConverter`, so it is both the
 *                    receiver and the CSI converter and there is no separate CsiToBayerOp.
 *   stage 2  identical on every transport
 *                    ImageProcessorOp -> BayerDemosaicOp
 *
 * That difference is real and worth stating plainly: the frame-preparation span (t1 -> tf) on
 * CoE does not decompose the same way as on the packet transports, so Mini-on-CoE numbers are
 * not directly comparable with Mini-on-sockets numbers. Same measurement definition, different
 * work inside it.
 *
 * t1 is stamped by our ArrivalStampOp immediately after the receiver. Vendor `received_*`
 * metadata is intentionally not trusted because its event semantics are not a stable application
 * contract. FPGA t0/tm metadata passes through unchanged.
 *
 * The ImageProcessorOp built here is THE ONLY ONE in the process. It works in place on the
 * buffer it is handed and re-emits the same entity, so a second instance downstream silently
 * corrupts the first one's output -- consumers attach at `tee` and demosaic for themselves,
 * they must not correct again.
 */
#include "capture/hsb_source.hpp"

#include <algorithm>
#include <cctype>
#include <fstream>
#include <stdexcept>
#include <vector>

#include <holoscan/operators/bayer_demosaic/bayer_demosaic.hpp>

#include <hololink/core/data_channel.hpp>
#include <hololink/operators/csi_to_bayer/csi_to_bayer.hpp>
#include <hololink/operators/image_processor/image_processor.hpp>
#include <hololink/operators/linux_receiver/linux_receiver_op.hpp>
#include <hololink/sensors/camera/imx274/native_imx274_sensor.hpp>
#ifdef HAVE_ROCE
#include <hololink/operators/roce_receiver/roce_receiver_op.hpp>
#endif
#ifdef HAVE_COE
#include <hololink/operators/fusa_coe_capture/fusa_coe_capture.hpp>
#endif

#include "common/metrics_wire.hpp"
#include "operators/arrival_stamp/arrival_stamp.hpp"

namespace determinism_lab {

bool hsb_transport_built(const std::string& transport)
{
    if (transport == "sockets") {
        return true; // LinuxReceiverOp needs nothing beyond hololink itself
    }
#ifdef HAVE_ROCE
    if (transport == "roce") {
        return true;
    }
#endif
#ifdef HAVE_COE
    if (transport == "coe") {
        return true;
    }
#endif
    return false;
}

namespace {

bool valid_ibv_name(const std::string& name)
{
    return !name.empty() && name != "." && name != ".."
        && std::all_of(name.begin(), name.end(), [](unsigned char c) {
               return std::isalnum(c) != 0 || c == '_' || c == '-' || c == '.';
           });
}

bool read_sysfs_state_code(const std::string& path, int expected)
{
    std::ifstream input(path);
    int code = 0;
    char colon = '\0';
    return (input >> code >> colon) && colon == ':' && code == expected;
}

// "aa:bb:cc:dd:ee:ff" -> 6 bytes. Returns empty on anything malformed so the caller can report
// what it actually received rather than feeding garbage to the capture operator.
std::vector<uint8_t> parse_mac_address(const std::string& mac_str)
{
    std::vector<uint8_t> out;
    std::string hex;
    for (char c : mac_str) {
        if (c != ':' && c != '-') {
            hex.push_back(c);
        }
    }
    if (hex.size() != 12) {
        return {};
    }
    for (size_t i = 0; i < 12; i += 2) {
        out.push_back(static_cast<uint8_t>(std::stoul(hex.substr(i, 2), nullptr, 16)));
    }
    return out;
}

} // namespace

bool hsb_rdma_port_active(const std::string& ibv_name, uint32_t ibv_port)
{
    if (!valid_ibv_name(ibv_name) || ibv_port == 0) {
        return false;
    }
    const std::string base = "/sys/class/infiniband/" + ibv_name + "/ports/"
        + std::to_string(ibv_port) + "/";
    if (!read_sysfs_state_code(base + "state", 4)  // 4: ACTIVE
        || !read_sysfs_state_code(base + "phys_state", 5)) { // 5: LinkUp
        return false;
    }
    std::ifstream layer_file(base + "link_layer");
    std::string layer;
    std::getline(layer_file, layer);
    return layer == "Ethernet"; // RoCE, not an active native-InfiniBand port
}

std::string hsb_probe_transport(const std::string& ibv_name, uint32_t ibv_port)
{
    // The best ingest this machine can actually do, decided at startup rather than at build time.
    //
    // "Best" means PROVEN, not theoretically fastest. CoE is deliberately excluded from auto even
    // where the image ships it: on this bench the bridge has never emitted a single CoE frame
    // (host stack verified end to end, MAC receives nothing, -110 ETIMEDOUT with hw_write_idx=0).
    // Auto-selecting it turned the Mini,
    // which had been happily running sockets, into a machine that started up and received no frames.
    //
    // Availability in the BUILD is not evidence that a transport works on the WIRE, and auto is
    // the wrong place to discover the difference. CoE stays opt-in via --transport coe until it
    // delivers a frame; then it belongs at the top of this list.
#ifdef HAVE_ROCE
    if (hsb_rdma_port_active(ibv_name, ibv_port)) {
        return "roce";
    }
#endif
    return "sockets";
}

CaptureGraph HsbSource::compose(holoscan::Application& app)
{
    using namespace holoscan;

    auto* camera = cfg_.camera;
    if (camera == nullptr || cfg_.channel == nullptr) {
        throw std::runtime_error("HsbSource needs a camera and a hololink channel");
    }

    // Apply the sensor mode FIRST: it fixes get_width()/get_height()/csi_length(), which the
    // pool sizing and the CSI converter below all depend on, and which the app asks us for after
    // this returns. This used to be the application's first statement in compose() -- fine while
    // there was a camera in reach, and the reason a webcam host needed a whole second app class.
    camera->set_mode(static_cast<hololink::sensors::imx274_mode::Mode>(cfg_.camera_mode));

    // ---- stage 1: reach raw Bayer -------------------------------------------------------
    std::shared_ptr<Operator> bayer;
    // Collected as they are built, so the app can pin the whole ingest chain with the rest of the
    // critical branch. Which operators exist differs by transport -- CoE is its own converter and
    // has no CsiToBayerOp -- which is exactly why the app should not be maintaining this list.
    std::vector<std::shared_ptr<Operator>> built;

#ifdef HAVE_COE
    if (transport_ == "coe") {
        // The NIC and the bridge's MAC come from the ENUMERATION METADATA we already hold from
        // discovering the bridge -- the same source hololink's own fusa_coe_imx274_player uses.
        // Asking a human for them would be asking for something the machine already knows, and
        // a hand-typed MAC is a silent-wrong-answer waiting to happen.
        auto metadata = cfg_.channel->enumeration_metadata();
        const std::string interface = cfg_.coe_interface.empty()
            ? metadata.get<std::string>("interface").value_or("")
            : cfg_.coe_interface;
        const std::string mac_str = metadata.get<std::string>("mac_id").value_or("");
        const std::vector<uint8_t> mac = parse_mac_address(mac_str);
        if (interface.empty() || mac.size() != 6) {
            throw std::runtime_error("CoE: enumeration metadata did not supply a usable "
                                     "interface/mac_id (got interface='"
                + interface + "', mac_id='" + mac_str + "')");
        }
        HOLOSCAN_LOG_INFO("CoE: interface={} bridge mac={}", interface, mac_str);

        auto coe = app.make_operator<hololink::operators::FusaCoeCaptureOp>("receiver",
            cfg_.condition, Arg("interface", interface), Arg("mac_addr", mac),
            // REQUIRED, and it has no default: leaving it unset fails at graph activation with
            // "MetaParameter: value for 'timeout' is not set", which looks like a CoE/bridge
            // problem and is not. This is why CoE had never actually been given a fair test here
            // -- the graph died before the bridge was ever asked for a frame.
            //
            // Milliseconds to block waiting for a buffer. 1000 is ~60 frame periods: long enough
            // that a healthy stream never trips it, short enough that a dead one reports rather
            // than hanging. The core returns false on timeout -- "not an error, the caller may
            // simply retry" -- so this bounds the stall, it does not decide success.
            Arg("timeout", uint32_t { 1000 }),
            Arg("out_tensor_name", std::string("")),
            Arg("hololink_channel", cfg_.channel),
            Arg("device_start", std::function<void()>([camera] { camera->start(); })),
            Arg("device_stop", std::function<void()>([camera] { camera->stop(); })));
        // FusaCoeCaptureOp IS the CsiConverter, so the sensor configures it directly instead of
        // a downstream CsiToBayerOp.
        camera->configure_converter(coe);
        auto arrival_stamp = app.make_operator<ArrivalStampOp>("arrival_stamp",
            Arg("timing", cfg_.frame_prep_timing), cfg_.stream);
        app.add_flow(coe, arrival_stamp, { { "output", "input" } });
        bayer = arrival_stamp;
        built.push_back(coe);
        built.push_back(arrival_stamp);
    }
#endif

    if (!bayer) {
        auto csi_to_bayer_pool = app.make_resource<BlockMemoryPool>("csi_to_bayer_pool",
            1, // device memory
            static_cast<uint64_t>(camera->get_width()) * sizeof(uint16_t) * camera->get_height(),
            cfg_.pool_blocks);
        auto csi_to_bayer = app.make_operator<hololink::operators::CsiToBayerOp>("csi_to_bayer",
            Arg("allocator", csi_to_bayer_pool),
            Arg("cuda_device_ordinal", cfg_.cuda_device_ordinal));
        camera->configure_converter(csi_to_bayer);

        // Every packet receiver shares this: same BaseReceiverOp contract, same metadata, same t1.
        const ArgList receiver_common {
            Arg("frame_size", csi_to_bayer->get_csi_length()),
            Arg("frame_context", cfg_.cuda_context),
            Arg("hololink_channel", cfg_.channel),
            Arg("device_start", std::function<void()>([camera] { camera->start(); })),
            Arg("device_stop", std::function<void()>([camera] { camera->stop(); })),
        };

        std::shared_ptr<Operator> receiver;
#ifdef HAVE_ROCE
        if (transport_ == "roce") {
            receiver = app.make_operator<hololink::operators::RoceReceiverOp>("receiver",
                cfg_.condition, receiver_common, Arg("ibv_name", cfg_.ibv_name),
                Arg("ibv_port", cfg_.ibv_port));
        }
#endif
        if (!receiver) {
            receiver = app.make_operator<hololink::operators::LinuxReceiverOp>(
                "receiver", cfg_.condition, receiver_common);
        }
        auto arrival_stamp = app.make_operator<ArrivalStampOp>("arrival_stamp",
            Arg("timing", cfg_.frame_prep_timing), cfg_.stream);
        app.add_flow(receiver, arrival_stamp, { { "output", "input" } });
        app.add_flow(arrival_stamp, csi_to_bayer, { { "output", "input" } });
        bayer = csi_to_bayer;
        built.push_back(receiver);
        built.push_back(arrival_stamp);
        built.push_back(csi_to_bayer);
    }

    HOLOSCAN_LOG_INFO("capture: {}", description());

    // ---- stage 2: identical on every transport -------------------------------------------
    // Sensor-owned, never hardcoded. These were literals (bayer 3 = GRBG where the IMX274 is
    // RGGB = 1; pixel_format 0 = RAW_8 where every 60 fps mode is RAW_10 = 1), which
    // reconstructs colour from the wrong neighbours and mis-scales the optical-black correction.
    const auto bayer_format = static_cast<int>(camera->get_bayer_format());
    const auto pixel_format = static_cast<int>(camera->get_pixel_format());

    auto image_processor = app.make_operator<hololink::operators::ImageProcessorOp>(
        "image_processor", Arg("optical_black", cfg_.optical_black),
        Arg("bayer_format", bayer_format), Arg("pixel_format", pixel_format), cfg_.stream);

    auto demosaic_pool = app.make_resource<BlockMemoryPool>("prep_demosaic_pool", 1,
        static_cast<uint64_t>(camera->get_width()) * 4 * sizeof(uint16_t) * camera->get_height(),
        cfg_.pool_blocks);
    auto demosaic = app.make_operator<ops::BayerDemosaicOp>("prep_demosaic",
        Arg("pool", demosaic_pool), Arg("generate_alpha", true), Arg("alpha_value", 65535),
        Arg("bayer_grid_pos", bayer_format), Arg("interpolation_mode", 0), cfg_.stream);

    app.add_flow(bayer, image_processor, { { "output", "input" } });
    app.add_flow(image_processor, demosaic, { { "output", "receiver" } });

    built.push_back(image_processor);
    built.push_back(demosaic);

    // prepared = demosaiced RGBA16 for the measured path.
    // tee      = CORRECTED BAYER, so consumers demosaic in their own process/branch.
    return CaptureGraph { demosaic, "transmitter", image_processor, "output", std::move(built) };
}

int64_t HsbSource::wire_bytes() const
{
    // What travels at the tee: one packed 16-bit Bayer frame.
    return static_cast<int64_t>(cfg_.camera->get_width()) * cfg_.camera->get_height()
        * static_cast<int64_t>(sizeof(uint16_t));
}

int64_t HsbSource::source_code() const
{
    if (transport_ == "roce") {
        return static_cast<int64_t>(Source::kRoce);
    }
    if (transport_ == "coe") {
        return static_cast<int64_t>(Source::kCoe);
    }
    return static_cast<int64_t>(Source::kLinux);
}

std::string HsbSource::description() const
{
    if (transport_ == "roce") {
        return "RoCE receiver (RDMA, " + cfg_.ibv_name + ")";
    }
    if (transport_ == "coe") {
        return "CoE receiver (P1772B, " + cfg_.coe_interface + ")";
    }
    return "Linux receiver (UDP sockets)";
}

int HsbSource::frame_width() const { return cfg_.camera ? cfg_.camera->get_width() : 0; }

int HsbSource::frame_height() const { return cfg_.camera ? cfg_.camera->get_height() : 0; }

// The sensor owns its CFA phase. Hardcoding it here is what once reconstructed colour from the
// wrong neighbours (literal 3 = GRBG where the IMX274 is RGGB = 1).
int HsbSource::bayer_format() const
{
    return cfg_.camera ? static_cast<int>(cfg_.camera->get_bayer_format()) : -1;
}

// Empty: nothing along this chain names its output tensor, so consumers get the default "".
std::string HsbSource::tee_tensor_name() const { return ""; }

} // namespace determinism_lab
