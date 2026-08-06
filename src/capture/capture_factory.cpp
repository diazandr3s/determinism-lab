/*
 * Choosing the ingest path.
 *
 * The whole point of this file is that AVAILABILITY and SELECTION are different questions:
 *
 *   availability  what did this build compile in?      -> #ifdef, decided once, at build time
 *   selection     what is cabled to this box today?    -> a probe, decided at every startup
 *
 * They used to be the same thing. `HAVE_ROCE` decided both, so a machine that gains an RDMA
 * link keeps "no RoCE" baked into its binary until somebody rebuilds -- which is precisely the
 * Spark's situation: it has a ConnectX-7 that is simply not connected to the sensor bridge yet.
 * Under the old scheme, plugging the cable in would change nothing. Under this one it changes
 * everything and requires no rebuild.
 */
#include "capture/capture_source.hpp"

#include <stdexcept>
#include <string>
#include <vector>

#include "capture/synthetic_source.hpp"
#include "capture/v4l2_source.hpp"
#ifdef HAVE_HOLOLINK
#include "capture/hsb_source.hpp"
#endif

namespace determinism_lab {

std::string available_transports()
{
    // "sim" first because it is the only one that is ALWAYS available -- it needs no sensor
    // bridge, no camera, no RDMA stack and no cable. On a machine where nothing else works, this
    // list should lead with the thing that does.
    std::string s = "sim, v4l2";
#ifdef HAVE_HOLOLINK
    s += ", sockets";
#ifdef HAVE_ROCE
    s += ", roce";
#endif
#ifdef HAVE_COE
    s += ", coe";
#endif
#endif
    return s;
}

std::unique_ptr<CaptureSource> make_capture_source(const CaptureConfig& cfg)
{
    const std::string& want = cfg.transport;

    // Checked before the #ifdef, and never selected by "auto". Both deliberate: the synthetic
    // source compiles everywhere, so it must not sit inside a build guard; and it must never be
    // chosen for you, because a machine that quietly measured manufactured frames instead of its
    // sensor would produce numbers that look entirely real. Asking for it is the only way to get
    // it.
    if (want == "sim") {
        return std::make_unique<SyntheticSource>(cfg);
    }

    if (want == "v4l2") {
        return std::make_unique<V4l2Source>(cfg);
    }

#ifdef HAVE_HOLOLINK
    // "auto" means: the best HSB transport this machine can actually use right now.
    std::string transport = want;
    if (transport.empty() || transport == "auto") {
        transport = hsb_probe_transport(cfg.ibv_name, cfg.ibv_port);
    }
    if (transport == "v4l2") {
        return std::make_unique<V4l2Source>(cfg);
    }
    if (!hsb_transport_built(transport)) {
        throw std::runtime_error("transport '" + transport
            + "' is not in this build; available: " + available_transports());
    }
    if (transport == "roce" && !hsb_rdma_port_active(cfg.ibv_name, cfg.ibv_port)) {
        throw std::runtime_error("RoCE device '" + cfg.ibv_name + "' port "
            + std::to_string(cfg.ibv_port)
            + " is not an active Ethernet link; use --transport sockets or fix the link");
    }
    return std::make_unique<HsbSource>(cfg, transport);
#else
    // No sensor-bridge stack here. Fall back to the webcam rather than failing, so the machine
    // can still take part in the demo -- but say so, because silently measuring a different
    // front-end than the one that was asked for is exactly how the Spark ended up reporting
    // itself as a RoCE machine.
    if (!want.empty() && want != "auto") {
        throw std::runtime_error("transport '" + want
            + "' requested, but this build has no hololink front-end; available: "
            + available_transports());
    }
    return std::make_unique<V4l2Source>(cfg);
#endif
}

} // namespace determinism_lab
