/*
 * CaptureSource: how pixels get from a sensor into GPU memory, with t1 stamped on them.
 *
 * WHY THIS EXISTS
 * ---------------
 * Ingest is the ONLY part of the Determinism Lab that genuinely differs between machines. The
 * measurement spine (tf, t2, ai_ns), the kernels, the knobs and the dashboard are identical
 * everywhere. Yet that one axis of variation used to be expressed as `#ifdef HAVE_ROCE` and
 * `if (source == "v4l2")` scattered through two 1000-line main.cpp files and again through
 * run_app.sh -- and essentially every defect found on this bench lived in one of those seams:
 *
 *   - consumer roles built the Bayer graph because nobody told them the front-end, and
 *     dereferenced null operators on a host with no hololink
 *   - bayer_format / pixel_format hardcoded to values that were wrong for the actual sensor
 *   - the receiver chosen at COMPILE time, so a machine that gains an RDMA NIC keeps the
 *     decision baked in until someone rebuilds
 *
 * Putting the whole ingest chain behind one interface makes those seams disappear: an app asks
 * for a prepared frame and does not know, or need to know, how it arrived.
 *
 * BUILD vs RUNTIME
 * ----------------
 * Availability is a BUILD question ("are the libraries here?"). Selection is a RUNTIME question
 * ("what is actually cabled to this box?"). Conflating them is what made HAVE_ROCE wrong: the
 * Spark has a ConnectX-7 that simply is not connected to the sensor bridge yet, so a build-time
 * probe bakes in "no RoCE" and stays wrong the moment the cable goes in. Build every receiver
 * the libraries permit; choose among them at startup; let the chosen source report what it is.
 *
 * This header is deliberately free of hololink types so it compiles on hosts that have no
 * sensor-bridge stack at all -- only forward declarations and CUDA, both of which exist
 * everywhere.
 */
#ifndef DETERMINISM_LAB_CAPTURE_CAPTURE_SOURCE_HPP
#define DETERMINISM_LAB_CAPTURE_CAPTURE_SOURCE_HPP

#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include <cuda.h>
#include <holoscan/holoscan.hpp>

#include "operators/frame_prep_timing/frame_prep_timing.hpp"

// Only ever held as pointers here, so a forward declaration is enough and this header stays
// compilable where the hololink headers do not exist.
namespace hololink {
class DataChannel;
namespace sensors {
    class NativeImx274Sensor;
} // namespace sensors
} // namespace hololink

namespace determinism_lab {

/*
 * What a CaptureSource hands back.
 *
 * `prepared` and `tee` are deliberately allowed to differ. On the HSB path the application
 * measures a fully demosaiced frame, but the extra consumers (camera viewer, AI branch, the
 * UCXX tee) want the CORRECTED BAYER instead, so each can do its own demosaic -- which is what
 * puts that GPU work in the consumer's process once the viewers move to the iGPU. On the webcam
 * path there is only RGBA and both points coincide.
 *
 * Everything downstream of `prepared` is identical on every platform: PrepStampOp (tf), the
 * critical kernel, InstrumentationOp. That is what makes the cross-platform comparison mean
 * something -- not a convention that three code paths stamp alike, but one shared spine they
 * all feed.
 */
struct CaptureGraph {
    std::shared_ptr<holoscan::Operator> prepared;  // feed this into PrepStampOp
    std::string prepared_port;
    std::shared_ptr<holoscan::Operator> tee;       // where extra consumers attach
    std::string tee_port;

    // Every operator the source built, in composition order.
    //
    // Needed because K1/K2 pin the CRITICAL BRANCH to its own worker and core, and ingest is part
    // of that branch -- the receiver and the CSI converter run per frame on the measured path. An
    // interface that exposed only the two attachment points would have quietly dropped them from
    // the pinning set the moment the app stopped constructing them itself, and the symptom would
    // have been "K2 stopped doing as much as it used to" with nothing to point at. A source knows
    // what it built; it should say so.
    std::vector<std::shared_ptr<holoscan::Operator>> operators;
};

/*
 * Everything a source might need to build itself. A union of the paths' requirements, in ONE
 * reviewable place rather than threaded through app constructors -- most of the platform bugs
 * on this bench were wrong VALUES (an engine for the wrong arch, a body count sized for a dGPU,
 * a Bayer phase that was not the sensor's), not wrong logic.
 */
struct CaptureConfig {
    // Shared by every source.
    holoscan::ArgList stream;                          // green-context or explicit stream pool
    std::shared_ptr<holoscan::Condition> condition;    // frame limit / run-forever
    int pool_blocks = 8;                               // in-flight depth; see the app's note
    std::shared_ptr<FramePrepTimingPool> frame_prep_timing;

    // Which ingest to use. "auto" resolves at runtime against what the machine actually has;
    // the explicit values force a path for bring-up and A/B comparison.
    //   auto | roce | sockets | coe | v4l2 | sim
    std::string transport = "auto";

    // Synthetic front-end, for a machine with no sensor bridge and no camera. Two dials, because
    // those are the two things that decide what ingest costs: how much data, and what carries it.
    //
    //   sim_transport   memory | pcie | udp | tcp -- see operators/synthetic_capture
    //   sim_bytes       payload size; when > 0 it WINS over sim_height, which is then derived
    //   sim_fps         the frame clock; a source with no natural cadence would free-run and
    //                   measure the scheduler instead of the pipeline
    //
    // Nothing here is read unless transport == "sim", so a host that has real hardware carries
    // five unused fields and no behaviour.
    std::string sim_transport = "memory";
    int sim_width = 1920;
    int sim_height = 1080;
    int64_t sim_bytes = 0;
    double sim_fps = 60.0;
    int sim_port = 55200;
    //   sim_chunk       payload per datagram/write on udp|tcp. 0 (or >= the frame) sends the
    //                   whole frame in one piece, which is the floor for a socket path; 1472 is
    //                   one Ethernet MTU's worth. See operators/synthetic_capture for why this
    //                   is an axis rather than a constant.
    int64_t sim_chunk = 8192;

    // HSB / IMX274 front-ends.
    CUcontext cuda_context = nullptr;
    int cuda_device_ordinal = 0;
    hololink::DataChannel* channel = nullptr;
    hololink::sensors::NativeImx274Sensor* camera = nullptr;
    std::string ibv_name = "roceP4p3s0f1";
    uint32_t ibv_port = 1;
    int optical_black = 50;

    // IMX274 sensor mode index (hololink::sensors::imx274_mode::Mode). An int, so this header
    // stays free of hololink types; HsbSource casts it back.
    //
    // The mode decides the frame geometry, so it has to be applied before anything asks the
    // camera how wide a frame is. The APPLICATION used to do that, at the top of its compose() --
    // and that single call was the last reason an app needed a camera pointer at all. Selecting
    // a sensor mode is ingest work; it belongs to the source that owns the sensor.
    int camera_mode = 0;

    // CoE (P1772B Camera-over-Ethernet). FusaCoeCaptureOp binds to a NIC and filters on the
    // sensor bridge's MAC -- but NEITHER is something a human should have to supply. Both come
    // out of the enumeration metadata the app already has from discovering the bridge
    // ("interface", "mac_id"), exactly as hololink's own fusa_coe_imx274_player does. Leave this
    // empty and HsbSource reads them; set it only to force a specific NIC for bring-up.
    std::string coe_interface;

    // V4L2 / USB webcam front-end.
    std::string video_device = "/dev/video0";
    int video_width = 1920;
    int video_height = 1080;
    float video_fps = 30.0F;
    std::string video_format = "MJPG";
};

class CaptureSource {
public:
    virtual ~CaptureSource() = default;

    // Build the ingest chain into `app` and report where to attach downstream.
    virtual CaptureGraph compose(holoscan::Application& app) = 0;

    // Payload size of ONE frame as it appears at `tee`, for sizing a UCXX receive buffer.
    // Belongs here because the source is the only thing that knows its own payload shape --
    // getting this from the consumer's guess is what sized a webcam frame as 4K Bayer.
    virtual int64_t wire_bytes() const = 0;

    // Wire code for the run sidecar (metrics_wire.hpp Source). Reported by the source that was
    // actually SELECTED, so the dashboard can never again label a socket path "RoCE".
    virtual int64_t source_code() const = 0;

    // For logs and the sidecar; e.g. "RoCE receiver", "Linux receiver (UDP sockets)".
    virtual std::string description() const = 0;

    /*
     * Frame geometry, so downstream branches stop asking the CAMERA for it.
     *
     * The viewer and AI branches size their own demosaic pools and need the CFA phase. They got
     * both from `camera_`, which only exists on the sensor-bridge path -- and that is precisely
     * why the webcam needed a whole second application class. A source knows the shape of the
     * frames it produces; asking it directly is what lets one app serve every front-end.
     *
     * bayer_format() returns -1 where the frames are not Bayer at all (the webcam delivers RGBA),
     * which is a fact about the source rather than a missing value, so consumers can branch on it
     * instead of being handed a plausible wrong phase.
     */
    virtual int frame_width() const = 0;
    virtual int frame_height() const = 0;
    virtual int bayer_format() const = 0;

    /*
     * Name of the tensor a consumer will find in the message at `tee`.
     *
     * Empty on the sensor-bridge path (nothing along it names its output) and "frame" on the
     * webcam path, where the critical kernels need a NAMED tensor to get a TensorMap at all.
     * FormatConverterOp and BayerDemosaicOp default to looking up "", so a consumer written
     * against one front-end fails on the other with
     *     Tensor '' not found in message.
     * and no indication of which operator asked. Measured, not guessed: this is exactly how the
     * webcam host's AI branch broke the first time it shared the sensor-bridge graph -- the
     * critical path was fine, because those kernels iterate the map instead of naming a key.
     *
     * Like bayer_format(), this is the source stating a fact about its own output rather than
     * every consumer carrying a table of which front-end names what.
     */
    virtual std::string tee_tensor_name() const = 0;
};

/*
 * Build the source this machine should use.
 *
 * `cfg.transport` may name one explicitly, or "auto" to probe. Probing prefers the fastest
 * ingest the machine can actually do RIGHT NOW -- CoE, then RoCE, then sockets -- which is why
 * it is a runtime decision: the answer changes when a cable moves, without a rebuild.
 *
 * Throws std::runtime_error if the requested transport is not available in this build, with a
 * message naming what IS available, rather than failing later inside graph activation.
 */
std::unique_ptr<CaptureSource> make_capture_source(const CaptureConfig& cfg);

// Which transports this BUILD can offer, for diagnostics and for the "auto" message.
std::string available_transports();

} // namespace determinism_lab

#endif // DETERMINISM_LAB_CAPTURE_CAPTURE_SOURCE_HPP
