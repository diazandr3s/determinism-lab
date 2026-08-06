/*
 * SyntheticCaptureOp: frames with no sensor behind them, at a chosen size, over a chosen
 * transport.
 *
 * WHY
 * ---
 * A machine with neither a sensor bridge nor a webcam cannot run the lab at all, which makes
 * "does this platform hold its tail under GPU load" unanswerable on exactly the machines someone
 * is most likely to be evaluating -- a bare devkit on a desk. This operator manufactures the one
 * thing that was missing: a paced stream of frames carrying the four timestamps the measurement
 * spine reads.
 *
 * WHAT MAKES IT MORE THAN A STAND-IN
 * ----------------------------------
 * Every source stamp is taken from ONE clock (host CLOCK_MONOTONIC). ArrivalStampOp later projects
 * t0/tm onto its t1 realtime anchor solely for wire compatibility. On the sensor-bridge path t0/tm
 * come from the FPGA and t1 from the host, so photon->memory is elapsed time PLUS however far two
 * free-running crystals have drifted -- 0.36-2.6 ppm on this bench, which is what made that span
 * read 330 ms with the bridge behaving perfectly. Here:
 *
 *     tm - t0    generation ("readout")     drift-free
 *     t1 - tm    transport                  drift-free
 *     t1 - t0    scheduled source -> observation  drift-free
 *
 * So this path is also the control case for the drift argument, on a machine that HAS a bridge.
 *
 * TWO RULES IT MUST NOT BREAK
 * ---------------------------
 * 1. t0 is the SCHEDULED frame instant, not the moment this thread woke up. Stamping after waking
 *    hides every scheduling delay inside the source, and photon->memory would then measure
 *    nothing. Real photons arrive on the sensor's schedule, not on ours.
 *
 * 2. The bytes are genuinely written every frame, with a frame-dependent pattern. A memset or a
 *    reused buffer would make `memory` transport look free AND would feed the critical kernel a
 *    constant -- the ROI mean and the N-body seed would stop varying and this would stop being a
 *    sensor->compute path in anything but name.
 *
 * WHAT IT IS NOT
 * --------------
 * Not a sensor model. No lens, no exposure, no rolling shutter, no photon noise; "readout" is how
 * long a fill kernel takes, not 15.8 ms of IMX274 line-by-line scan. Numbers from this source
 * answer "what does this machine's compute path do when frames of size X arrive over transport Y"
 * and must never be quoted as sensor latency.
 */
#ifndef DETERMINISM_LAB_OPERATORS_SYNTHETIC_CAPTURE_HPP
#define DETERMINISM_LAB_OPERATORS_SYNTHETIC_CAPTURE_HPP

#include <atomic>
#include <cstdint>
#include <string>
#include <thread>
#include <vector>

#include <cuda_runtime.h>

#include <holoscan/holoscan.hpp>
#include <holoscan/core/resources/gxf/cuda_stream_pool.hpp>

namespace determinism_lab {

// Fills an RGBA8888 frame with a frame-dependent pattern. Declared here, defined in the .cu, so
// this header stays includable from plain C++ translation units.
void launch_synthetic_fill(
    uint8_t* rgba, int width, int height, uint32_t frame_index, cudaStream_t stream);

/*
 * How the manufactured frame reaches GPU memory. Deliberately the same decomposition a real
 * front-end has, so the synthetic path is comparable with the real ones rather than a separate
 * universe:
 *
 *   kMemory  fill straight into device memory        the floor: no copy, no syscall
 *   kPcie    fill pinned host memory, then H2D       the staging copy every non-RDMA path pays
 *   kUdp     sender thread -> loopback datagrams     kernel network stack, lossy
 *   kTcp     the same over SOCK_STREAM               kernel network stack, reliable, queued
 */
enum class SimTransport { kMemory, kPcie, kUdp, kTcp };

// Parse a transport name; returns false (leaving `out` untouched) on anything unknown, so the
// caller can name what it received rather than silently running the default.
bool parse_sim_transport(const std::string& name, SimTransport& out);
std::string sim_transport_name(SimTransport t);

class SyntheticCaptureOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(SyntheticCaptureOp)

    SyntheticCaptureOp() = default;

    void setup(holoscan::OperatorSpec& spec) override;
    void start() override;
    void stop() override;
    void compute(holoscan::InputContext& op_input, holoscan::OutputContext& op_output,
        holoscan::ExecutionContext& context) override;

private:
    // ---- parameters --------------------------------------------------------------------------
    holoscan::Parameter<std::string> transport_name_;
    holoscan::Parameter<int32_t> width_;
    holoscan::Parameter<int32_t> height_;
    holoscan::Parameter<float> fps_;
    holoscan::Parameter<std::string> tensor_name_;
    // Loopback endpoint for the socket transports. A port rather than an address: pointing this at
    // another machine would make the two clocks disagree and silently reintroduce exactly the drift
    // this source exists to be free of.
    holoscan::Parameter<int32_t> port_;
    // How much payload goes in ONE datagram / write, for the socket transports.
    //
    // This is a real axis, not a tuning constant, which is why it is a parameter rather than the
    // 8192 it started as. It decides how many syscalls a frame costs, and therefore whether the
    // span you measure is dominated by per-CALL overhead or by per-BYTE cost:
    //
    //   0 (or >= frame)  the whole frame in ONE send. The floor for a socket path -- one
    //                    syscall, one copy. Worth measuring precisely BECAUSE it is unrealistic
    //                    on a wire: it separates "what sockets cost" from "what many packets
    //                    cost", and the gap between this and a small chunk IS the packetisation
    //                    cost.
    //   1472             the largest UDP payload that fits a standard 1500-byte Ethernet MTU
    //                    without IP fragmentation. The closest this can get to a real NIC path.
    //   8192             the old default. A compromise, and worth being honest about: on
    //                    loopback (MTU 65536) it is still ONE datagram, so it does not reproduce
    //                    fragmentation -- it only reproduces a similar ORDER of send() calls per
    //                    frame. It is not "more realistic" than the others, just middling.
    //   65507            the largest a single UDP datagram can carry at all.
    //
    // TCP is a stream, so this is a write size rather than a message boundary; the receiver
    // reassembles by length either way.
    holoscan::Parameter<int64_t> chunk_bytes_;
    // Owns each output buffer for exactly as long as its emitted entity remains alive. A bounded
    // BlockMemoryPool makes backlog explicit: allocation failure aborts the run rather than
    // silently cycling onto memory that a downstream entity still references.
    holoscan::Parameter<std::shared_ptr<holoscan::Allocator>> allocator_;
    // Optional (K3): binds the fill kernel to a green-context SM partition, like every other
    // operator on the critical branch. Without it the source would be the one part of the measured
    // path K3 did not reach.
    holoscan::Parameter<std::shared_ptr<holoscan::CudaStreamPool>> cuda_stream_pool_;

    // ---- resolved at start() -------------------------------------------------------------------
    SimTransport transport_ = SimTransport::kMemory;
    int64_t frame_bytes_ = 0;
    int64_t period_ns_ = 0;
    // chunk_bytes_ clamped against the frame: 0 means "one piece", and a value larger than the
    // frame is the same thing. Resolved ONCE so the sender and the receiver cannot disagree about
    // the chunk size -- they use it to compute the same offsets, and a mismatch would reassemble
    // frames from the wrong offsets rather than fail.
    int64_t wire_chunk_ = 0;

    // Allocated ONCE, on the first tick, not per compute(). The pools this lab creates hold 24
    // streams; asking for one every frame would exhaust that in 24 frames and fall back to GXF's
    // default pool, whose capacity is 5 -- which this bench has already seen once, as
    // "CudaStreamPool reached capacity(5)" alongside large latency spikes. It also cannot be done
    // in start(), which has no ExecutionContext.
    cudaStream_t stream_ = nullptr;

    // Pinned staging for every transport that goes through host memory. Pinned, not pageable:
    // a pageable H2D copy is staged through a driver bounce buffer, and its cost would be an
    // artefact of that rather than of the transport under test.
    uint8_t* host_staging_ = nullptr;

    // ---- pacing --------------------------------------------------------------------------------
    int64_t next_due_ns_ = 0;
    uint64_t frame_index_ = 0;
    uint64_t dropped_ = 0;

    // ---- socket transports ---------------------------------------------------------------------
    int recv_fd_ = -1;      // where compute() reads frames from
    int listen_fd_ = -1;    // TCP only: the accepting socket
    int send_fd_ = -1;      // the sender thread's socket
    std::thread sender_;
    std::atomic<bool> stop_ { false };
    std::vector<uint8_t> send_buffer_;
    bool have_last_received_frame_ = false;
    uint64_t last_received_frame_ = 0;

    void open_sockets();
    void close_sockets();
    void sender_loop();
    // Returns false if the frame was lost in transit (UDP) or the peer went away, so compute()
    // can drop it rather than emit a half-filled buffer.
    bool receive_frame(int64_t& t0_ns, int64_t& tm_ns, uint64_t& frame_index);
};

} // namespace determinism_lab

#endif // DETERMINISM_LAB_OPERATORS_SYNTHETIC_CAPTURE_HPP
