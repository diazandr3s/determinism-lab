#include "synthetic_capture.hpp"

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <ctime>
#include <stdexcept>

#include <arpa/inet.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <unistd.h>

#include <gxf/std/tensor.hpp>

namespace determinism_lab {

namespace {

constexpr int64_t kNsPerSecond = 1000000000LL;

// The largest payload a single UDP datagram can carry: 65535 minus the 8-byte UDP header and the
// 20-byte IPv4 header. A hard protocol ceiling, not a choice -- so a whole-frame UDP send is
// impossible for any frame worth measuring, and the chunk size is clamped against it at start().
constexpr int64_t kMaxUdpPayload = 65507;

// Marks a datagram as ours, so a stray packet on the port is dropped rather than parsed as a
// frame header full of nonsense timestamps.
constexpr uint32_t kSimPacketMagic = 0x314D4953; // 'SIM1'

#pragma pack(push, 1)
struct SimPacketHeader {
    uint32_t magic;
    uint32_t chunk_index;
    uint32_t chunk_count;
    uint32_t payload_bytes;
    uint64_t frame_index;
    int64_t t0_ns; // scheduled frame instant, host clock
    int64_t tm_ns; // producer finished the payload, host clock
};
#pragma pack(pop)

inline int64_t now_ns()
{
    struct timespec ts {};
    // CLOCK_REALTIME, not MONOTONIC: t1/tf/t2 are all stamped from REALTIME elsewhere, and a span
    // between two different clocks is not a span at all.
    clock_gettime(CLOCK_REALTIME, &ts);
    return static_cast<int64_t>(ts.tv_sec) * kNsPerSecond + static_cast<int64_t>(ts.tv_nsec);
}

void sleep_until_ns(int64_t when_ns)
{
    if (when_ns <= now_ns()) {
        return;
    }
    struct timespec ts {};
    ts.tv_sec = static_cast<time_t>(when_ns / kNsPerSecond);
    ts.tv_nsec = static_cast<long>(when_ns % kNsPerSecond);
    // Absolute deadline rather than a relative sleep: a relative one accumulates every wake-up's
    // overshoot into the frame rate, so the stream would drift slower than requested and the
    // "sensor" would be running at a rate nobody asked for.
    while (clock_nanosleep(CLOCK_REALTIME, TIMER_ABSTIME, &ts, nullptr) == EINTR) {
    }
}

// Host-side equivalent of the fill kernel, for the transports whose payload starts in host memory.
// Same reasoning as the kernel: a real write of frame-dependent bytes, so the copy costs what a
// copy costs and the critical kernel sees a moving picture.
void fill_host_pattern(uint8_t* dst, int64_t bytes, uint32_t frame_index)
{
    auto* words = reinterpret_cast<uint32_t*>(dst);
    const int64_t n = bytes / 4;
    for (int64_t i = 0; i < n; ++i) {
        const uint32_t v = static_cast<uint32_t>(i) + frame_index;
        words[i] = 0xFF000000u | ((v & 0xFFu) << 16) | (((v >> 3) & 0xFFu) << 8) | (v & 0xFFu);
    }
}

inline void cuda_check(cudaError_t result, const char* what)
{
    if (result != cudaSuccess) {
        throw std::runtime_error(std::string(what) + ": " + cudaGetErrorString(result));
    }
}

// Read exactly n bytes, or fail. TCP is a stream: a single read() returning less than asked for is
// normal, and treating a short read as a frame is how a synthetic source starts reporting
// beautifully stable nonsense.
bool read_exactly(int fd, void* buf, size_t n)
{
    auto* p = static_cast<uint8_t*>(buf);
    while (n > 0) {
        const ssize_t got = ::recv(fd, p, n, 0);
        if (got == 0) {
            return false; // peer closed
        }
        if (got < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        p += got;
        n -= static_cast<size_t>(got);
    }
    return true;
}

bool write_exactly(int fd, const void* buf, size_t n)
{
    const auto* p = static_cast<const uint8_t*>(buf);
    while (n > 0) {
        const ssize_t put = ::send(fd, p, n, MSG_NOSIGNAL);
        if (put <= 0) {
            if (put < 0 && errno == EINTR) {
                continue;
            }
            return false;
        }
        p += put;
        n -= static_cast<size_t>(put);
    }
    return true;
}

} // namespace

bool parse_sim_transport(const std::string& name, SimTransport& out)
{
    if (name == "memory") {
        out = SimTransport::kMemory;
    } else if (name == "pcie") {
        out = SimTransport::kPcie;
    } else if (name == "udp") {
        out = SimTransport::kUdp;
    } else if (name == "tcp") {
        out = SimTransport::kTcp;
    } else {
        return false;
    }
    return true;
}

std::string sim_transport_name(SimTransport t)
{
    switch (t) {
    case SimTransport::kMemory:
        return "memory";
    case SimTransport::kPcie:
        return "pcie";
    case SimTransport::kUdp:
        return "udp";
    case SimTransport::kTcp:
        return "tcp";
    }
    return "?";
}

void SyntheticCaptureOp::setup(holoscan::OperatorSpec& spec)
{
    spec.output<holoscan::gxf::Entity>("output");

    spec.param(transport_name_, "transport", "Transport",
        "How the manufactured frame reaches GPU memory: memory | pcie | udp | tcp",
        std::string("memory"));
    spec.param(width_, "width", "Width", "Frame width in pixels", 1920);
    spec.param(height_, "height", "Height", "Frame height in pixels", 1080);
    spec.param(fps_, "fps", "FPS", "Frames per second to generate", 60.0F);
    spec.param(tensor_name_, "tensor_name", "Tensor name",
        "Name of the emitted tensor; the critical kernels need a named one to get a TensorMap",
        std::string("frame"));
    spec.param(port_, "port", "Port", "Loopback port for the udp/tcp transports", 55200);
    spec.param(chunk_bytes_, "chunk_bytes", "Chunk bytes",
        "Payload per datagram/write for udp/tcp. 0 or >= frame size sends the whole frame in one "
        "piece; 1472 is the largest that fits a 1500-byte Ethernet MTU unfragmented.",
        static_cast<int64_t>(8192));
    // Optional (K3): the fill kernel is on the critical branch, so it must be bindable to the
    // green-context SM partition like every other operator there. Default null => a stream from
    // the default pool, exactly as before.
    spec.param(cuda_stream_pool_, "cuda_stream_pool", "CudaStreamPool",
        "Optional CUDA stream pool (green-context bound for K3 SM partitioning)",
        std::shared_ptr<holoscan::CudaStreamPool>(nullptr));
}

void SyntheticCaptureOp::start()
{
    if (!parse_sim_transport(transport_name_.get(), transport_)) {
        throw std::runtime_error("SyntheticCaptureOp: unknown transport '" + transport_name_.get()
            + "'; expected memory | pcie | udp | tcp");
    }
    if (width_.get() <= 0 || height_.get() <= 0) {
        throw std::runtime_error("SyntheticCaptureOp: width and height must be positive");
    }
    if (fps_.get() <= 0.0F) {
        throw std::runtime_error("SyntheticCaptureOp: fps must be positive");
    }

    frame_bytes_ = static_cast<int64_t>(width_.get()) * height_.get() * 4; // RGBA8888
    period_ns_ = static_cast<int64_t>(kNsPerSecond / static_cast<double>(fps_.get()));

    // ONE PIECE is the natural meaning of both 0 and "bigger than the frame", so both resolve to
    // the frame size and the loop below then runs exactly once. Making that explicit here rather
    // than special-casing it downstream keeps the sender and receiver on one arithmetic.
    //
    // The UDP ceiling is real and not ours: a single datagram cannot carry more than 65507 bytes
    // of payload, so a whole-frame UDP send is impossible for any frame worth measuring. Silently
    // clamping would leave the operator claiming a chunk size it did not use, so this reports
    // what it is doing instead.
    {
        const int64_t want = chunk_bytes_.get();
        wire_chunk_ = (want <= 0 || want > frame_bytes_) ? frame_bytes_ : want;
        if (transport_ == SimTransport::kUdp) {
            const int64_t max_dgram = kMaxUdpPayload - static_cast<int64_t>(sizeof(SimPacketHeader));
            if (wire_chunk_ > max_dgram) {
                HOLOSCAN_LOG_INFO(
                    "synthetic capture: udp chunk {} exceeds the {}-byte datagram limit; using {}",
                    wire_chunk_, kMaxUdpPayload, max_dgram);
                wire_chunk_ = max_dgram;
            }
        }
    }

    for (int i = 0; i < kRingSize; ++i) {
        cuda_check(cudaMalloc(&device_ring_[i], static_cast<size_t>(frame_bytes_)),
            "cudaMalloc(SyntheticCaptureOp frame ring)");
    }
    if (transport_ != SimTransport::kMemory) {
        // Pinned, not pageable: a pageable H2D copy is staged through a driver bounce buffer, so
        // its cost would be an artefact of that staging rather than of the transport under test --
        // and the whole point of this axis is to compare transports.
        cuda_check(cudaHostAlloc(reinterpret_cast<void**>(&host_staging_),
                       static_cast<size_t>(frame_bytes_), cudaHostAllocDefault),
            "cudaHostAlloc(SyntheticCaptureOp staging)");
    }

    if (transport_ == SimTransport::kUdp || transport_ == SimTransport::kTcp) {
        open_sockets();
        stop_.store(false);
        sender_ = std::thread([this] { sender_loop(); });
    }

    next_due_ns_ = 0;
    frame_index_ = 0;
    dropped_ = 0;
    stream_ = nullptr; // re-acquired on the first tick; the pool is not live yet in start()
    HOLOSCAN_LOG_INFO("synthetic capture: {}x{} RGBA ({} bytes/frame) @{} fps over {}",
        width_.get(), height_.get(), frame_bytes_, fps_.get(), sim_transport_name(transport_));
}

void SyntheticCaptureOp::stop()
{
    stop_.store(true);
    close_sockets();
    if (sender_.joinable()) {
        sender_.join();
    }
    for (int i = 0; i < kRingSize; ++i) {
        if (device_ring_[i]) {
            cudaFree(device_ring_[i]);
            device_ring_[i] = nullptr;
        }
    }
    if (host_staging_) {
        cudaFreeHost(host_staging_);
        host_staging_ = nullptr;
    }
    if (dropped_ > 0) {
        HOLOSCAN_LOG_WARN("synthetic capture: {} frame(s) dropped -- the generator could not keep "
                          "up with {} fps at {} bytes over {}",
            dropped_, fps_.get(), frame_bytes_, sim_transport_name(transport_));
    }
}

// ---- socket transports -------------------------------------------------------------------------
//
// Note where the PACING lives. For memory/pcie there is no separate producer, so compute() paces
// itself. For udp/tcp the SENDER paces and compute() blocks on the socket -- which is the honest
// arrangement, because that is what a real receiver does: the sensor decides when a frame exists
// and the host finds out when it arrives.

void SyntheticCaptureOp::open_sockets()
{
    const uint16_t port = static_cast<uint16_t>(port_.get());
    sockaddr_in addr {};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);

    if (transport_ == SimTransport::kUdp) {
        recv_fd_ = ::socket(AF_INET, SOCK_DGRAM, 0);
        if (recv_fd_ < 0) {
            throw std::runtime_error(
                std::string("SyntheticCaptureOp: socket(UDP): ") + std::strerror(errno));
        }
        // A frame is many datagrams and the receiver is not always in recv() -- it is also
        // wrapping and emitting. Without a large receive buffer the kernel drops the tail of every
        // frame under load, and the source would report a loss rate that is an artefact of this
        // operator rather than of the transport.
        //
        // ASK, THEN CHECK WHAT YOU GOT. setsockopt SUCCEEDS while silently clamping to
        // net.core.rmem_max, so the request above is a wish, not a setting. On a stock kernel
        // rmem_max is 208 KB and this asks for 16 MB -- 80x short, with no error anywhere.
        //
        // That is not a tuning detail, it decides whether this transport works at all. A 1080p
        // RGBA frame is 1013 datagrams at the default chunk; a 208 KB buffer holds about 25 of
        // them, so essentially every frame loses a piece, assembly restarts, and the path
        // collapses -- measured here at 127 completed frames out of 11232 sent, i.e. 1%, over
        // three minutes. It looks exactly like "UDP is slow" rather than like a misconfigured
        // host, which is why this now says so in the log instead of leaving it to be rediscovered.
        //
        // The kernel reports back TWICE what it stored, for its own bookkeeping overhead, so the
        // comparison halves it. hololink's LinuxReceiverOp prints the same warning for the same
        // reason; the wording deliberately matches, including the sysctl.
        const int rcvbuf = 16 * 1024 * 1024;
        ::setsockopt(recv_fd_, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));
        int got = 0;
        socklen_t got_len = sizeof(got);
        if (::getsockopt(recv_fd_, SOL_SOCKET, SO_RCVBUF, &got, &got_len) == 0
            && got / 2 < rcvbuf) {
            HOLOSCAN_LOG_WARN(
                "synthetic capture: UDP receive buffer is {} B, not the {} B requested -- capped "
                "by net.core.rmem_max. Frames will be lost and the measured loss rate will be an "
                "artefact of this host, not of the transport.",
                got / 2, rcvbuf);
            HOLOSCAN_LOG_WARN(
                "synthetic capture: raise it with \"echo {} | sudo tee /proc/sys/net/core/rmem_max"
                "\", or use a larger --sim-chunk so a frame is fewer datagrams.",
                rcvbuf);
        }
        if (::bind(recv_fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) < 0) {
            throw std::runtime_error(std::string("SyntheticCaptureOp: bind(UDP port ")
                + std::to_string(port) + "): " + std::strerror(errno));
        }
        send_fd_ = ::socket(AF_INET, SOCK_DGRAM, 0);
        if (send_fd_ < 0 || ::connect(send_fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr))
                < 0) {
            throw std::runtime_error(
                std::string("SyntheticCaptureOp: UDP sender setup: ") + std::strerror(errno));
        }
        return;
    }

    // TCP: bind/listen here, on the operator's thread, so a port already in use fails at start()
    // with a clear message instead of leaving the sender thread spinning on connect.
    listen_fd_ = ::socket(AF_INET, SOCK_STREAM, 0);
    if (listen_fd_ < 0) {
        throw std::runtime_error(
            std::string("SyntheticCaptureOp: socket(TCP): ") + std::strerror(errno));
    }
    const int reuse = 1;
    ::setsockopt(listen_fd_, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    if (::bind(listen_fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) < 0
        || ::listen(listen_fd_, 1) < 0) {
        throw std::runtime_error(std::string("SyntheticCaptureOp: bind/listen(TCP port ")
            + std::to_string(port) + "): " + std::strerror(errno));
    }
    send_fd_ = ::socket(AF_INET, SOCK_STREAM, 0);
    if (send_fd_ < 0) {
        throw std::runtime_error(
            std::string("SyntheticCaptureOp: socket(TCP sender): ") + std::strerror(errno));
    }
    if (::connect(send_fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) < 0) {
        throw std::runtime_error(
            std::string("SyntheticCaptureOp: connect(TCP): ") + std::strerror(errno));
    }
    recv_fd_ = ::accept(listen_fd_, nullptr, nullptr);
    if (recv_fd_ < 0) {
        throw std::runtime_error(
            std::string("SyntheticCaptureOp: accept(TCP): ") + std::strerror(errno));
    }
    // Nagle would batch small writes and add up to 40 ms of its own latency to the span under
    // test. This transport is being MEASURED, so it must not be silently optimised.
    const int nodelay = 1;
    ::setsockopt(send_fd_, IPPROTO_TCP, TCP_NODELAY, &nodelay, sizeof(nodelay));
}

void SyntheticCaptureOp::close_sockets()
{
    // Shut the read side down first so a compute() blocked in recv() returns instead of waiting
    // for a sender that is about to stop.
    if (recv_fd_ >= 0) {
        ::shutdown(recv_fd_, SHUT_RDWR);
        ::close(recv_fd_);
        recv_fd_ = -1;
    }
    if (send_fd_ >= 0) {
        ::close(send_fd_);
        send_fd_ = -1;
    }
    if (listen_fd_ >= 0) {
        ::close(listen_fd_);
        listen_fd_ = -1;
    }
}

void SyntheticCaptureOp::sender_loop()
{
    send_buffer_.resize(static_cast<size_t>(frame_bytes_));
    // ONE arithmetic for both transports now. TCP used to send the whole frame unconditionally
    // while UDP chunked; the chunk size is an axis for both, so both honour it and TCP simply
    // treats it as a write size rather than a message boundary.
    const int64_t chunk = wire_chunk_;
    const uint32_t chunk_count = static_cast<uint32_t>((frame_bytes_ + chunk - 1) / chunk);
    std::vector<uint8_t> packet(sizeof(SimPacketHeader) + static_cast<size_t>(chunk));

    int64_t due = now_ns();
    uint64_t index = 0;
    while (!stop_.load()) {
        const int64_t t0 = due;
        sleep_until_ns(t0);
        if (stop_.load()) {
            break;
        }
        fill_host_pattern(send_buffer_.data(), frame_bytes_, static_cast<uint32_t>(index));
        const int64_t tm = now_ns();

        bool ok = true;
        for (uint32_t c = 0; c < chunk_count && ok; ++c) {
            const int64_t offset = static_cast<int64_t>(c) * chunk;
            const int64_t bytes = std::min<int64_t>(chunk, frame_bytes_ - offset);
            SimPacketHeader h {};
            h.magic = kSimPacketMagic;
            h.chunk_index = c;
            h.chunk_count = chunk_count;
            h.payload_bytes = static_cast<uint32_t>(bytes);
            h.frame_index = index;
            h.t0_ns = t0;
            h.tm_ns = tm;
            std::memcpy(packet.data(), &h, sizeof(h));
            std::memcpy(packet.data() + sizeof(h), send_buffer_.data() + offset,
                static_cast<size_t>(bytes));
            const size_t total = sizeof(h) + static_cast<size_t>(bytes);
            if (transport_ == SimTransport::kUdp) {
                ok = ::send(send_fd_, packet.data(), total, MSG_NOSIGNAL)
                    == static_cast<ssize_t>(total);
            } else {
                ok = write_exactly(send_fd_, packet.data(), total);
            }
        }
        if (!ok && !stop_.load()) {
            // The receiver has gone, or the socket buffer is full and stayed full. Either way the
            // run is over for this transport; say so once rather than spinning.
            HOLOSCAN_LOG_WARN("synthetic capture: sender stopped ({})", std::strerror(errno));
            break;
        }

        ++index;
        due += period_ns_;
        const int64_t after = now_ns();
        if (due < after - period_ns_) {
            due = after; // more than a full period behind: resync rather than spiral
        }
    }
}

bool SyntheticCaptureOp::receive_frame(int64_t& t0_ns, int64_t& tm_ns, uint64_t& frame_index)
{
    std::vector<uint8_t> packet(sizeof(SimPacketHeader) + static_cast<size_t>(wire_chunk_));

    if (transport_ == SimTransport::kTcp) {
        // REASSEMBLES, like the UDP path below. It used to require one header carrying the whole
        // frame -- correct while TCP always sent frames whole, and instantly wrong the moment the
        // chunk size became an axis for both transports: the sender started writing 1013 pieces of
        // 8192 bytes, every payload_bytes != frame_bytes_ check failed, and the operator returned
        // false on every call. That does not look like an error from outside. The frame-limit
        // condition still counted each no-op call, so the app "ran" 3000 frames in 37 ms and
        // exited reporting zero -- a clean-looking run with no data in it.
        //
        // Simpler than UDP because TCP is reliable and ordered: the chunks cannot arrive out of
        // order or go missing, so there is nothing to detect and no partial frame to abandon. Read
        // them in sequence until the last one lands.
        uint32_t have = 0;
        uint32_t want = 0;
        do {
            SimPacketHeader h {};
            if (!read_exactly(recv_fd_, &h, sizeof(h)) || h.magic != kSimPacketMagic) {
                return false;
            }
            const int64_t offset = static_cast<int64_t>(h.chunk_index) * wire_chunk_;
            // Bounds-checked against the buffer we are about to write into, not against what the
            // sender claims. This length arrives over a socket, and host_staging_ is a fixed
            // frame-sized allocation.
            if (offset < 0 || h.payload_bytes > wire_chunk_
                || offset + static_cast<int64_t>(h.payload_bytes) > frame_bytes_) {
                return false;
            }
            if (!read_exactly(recv_fd_, host_staging_ + offset, h.payload_bytes)) {
                return false;
            }
            t0_ns = h.t0_ns;
            tm_ns = h.tm_ns;
            frame_index = h.frame_index;
            want = h.chunk_count;
            ++have;
        } while (have < want);
        return true;
    }

    // UDP: collect the chunks of ONE frame. A datagram belonging to a different frame means the
    // one we were assembling lost a chunk -- start again on the new frame rather than splicing two
    // together, which is the same rule the run_id guard applies to benchmark captures.
    uint64_t current = 0;
    uint32_t have = 0;
    uint32_t want = 0;
    bool started = false;
    while (true) {
        const ssize_t got = ::recv(recv_fd_, packet.data(), packet.size(), 0);
        if (got < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        if (got < static_cast<ssize_t>(sizeof(SimPacketHeader))) {
            continue;
        }
        SimPacketHeader h {};
        std::memcpy(&h, packet.data(), sizeof(h));
        if (h.magic != kSimPacketMagic) {
            continue; // not ours
        }
        if (!started || h.frame_index != current) {
            if (started) {
                ++dropped_; // the previous frame never completed
            }
            started = true;
            current = h.frame_index;
            have = 0;
            want = h.chunk_count;
            t0_ns = h.t0_ns;
            tm_ns = h.tm_ns;
            frame_index = h.frame_index;
        }
        const int64_t offset = static_cast<int64_t>(h.chunk_index) * wire_chunk_;
        if (offset + h.payload_bytes <= frame_bytes_) {
            std::memcpy(host_staging_ + offset, packet.data() + sizeof(h), h.payload_bytes);
            ++have;
        }
        if (have == want) {
            return true;
        }
    }
}

// ---- the measured path -------------------------------------------------------------------------

void SyntheticCaptureOp::compute(holoscan::InputContext& /*op_input*/,
    holoscan::OutputContext& op_output, holoscan::ExecutionContext& context)
{
    // From the operator's own stream pool, so K3's green context binds the fill kernel like it
    // binds every other operator on the critical branch. A source that quietly ran on the default
    // stream would be the one part of the measured path the SM partition did not reach.
    //
    // Once, then reused -- see the note on stream_ for why allocating per frame is a trap here.
    if (stream_ == nullptr) {
        // Returns holoscan::expected<cudaStream_t, RuntimeError>, not a bare stream -- so it has
        // to be unwrapped, and a failure has to be reported rather than silently yielding a null
        // stream. A null here would run the fill kernel on the default stream, which is exactly
        // the "K3 quietly does not reach this operator" failure the pool exists to prevent.
        auto s = context.allocate_cuda_stream("synthetic_capture");
        if (!s) {
            throw std::runtime_error("SyntheticCaptureOp: could not allocate a CUDA stream from "
                                     "the operator's pool");
        }
        stream_ = s.value();
    }
    const cudaStream_t stream = stream_;

    uint8_t* frame = device_ring_[ring_index_];
    ring_index_ = (ring_index_ + 1) % kRingSize;

    int64_t t0_ns = 0;
    int64_t tm_ns = 0;
    uint64_t index = 0;

    switch (transport_) {
    case SimTransport::kMemory: {
        // t0 is the SCHEDULED instant, taken BEFORE the sleep. Stamping it after waking would hide
        // every scheduling delay inside the source and photon->memory would measure nothing.
        if (next_due_ns_ == 0) {
            next_due_ns_ = now_ns();
        }
        t0_ns = next_due_ns_;
        sleep_until_ns(t0_ns);
        launch_synthetic_fill(frame, width_.get(), height_.get(),
            static_cast<uint32_t>(frame_index_), stream);
        cuda_check(cudaGetLastError(), "synthetic fill kernel launch");
        cuda_check(cudaStreamSynchronize(stream), "cudaStreamSynchronize(synthetic fill)");
        // Generation and arrival coincide: the frame was written straight into device memory, so
        // there is no transport leg at all. That zero is the point of this mode -- it is the floor
        // the other three are measured against.
        tm_ns = now_ns();
        index = frame_index_;
        break;
    }
    case SimTransport::kPcie: {
        if (next_due_ns_ == 0) {
            next_due_ns_ = now_ns();
        }
        t0_ns = next_due_ns_;
        sleep_until_ns(t0_ns);
        fill_host_pattern(host_staging_, frame_bytes_, static_cast<uint32_t>(frame_index_));
        tm_ns = now_ns(); // readout complete: the frame exists in host memory
        cuda_check(cudaMemcpyAsync(frame, host_staging_, static_cast<size_t>(frame_bytes_),
                       cudaMemcpyHostToDevice, stream),
            "cudaMemcpyAsync(synthetic H2D)");
        cuda_check(cudaStreamSynchronize(stream), "cudaStreamSynchronize(synthetic H2D)");
        index = frame_index_;
        break;
    }
    case SimTransport::kUdp:
    case SimTransport::kTcp: {
        // The sender paces; this blocks until a whole frame has arrived. t0/tm travel in the
        // packet header because they belong to the producer, not to us -- reading our own clock
        // here would measure the receive path twice and the send path not at all.
        if (!receive_frame(t0_ns, tm_ns, index)) {
            // Socket closed (we are stopping) or a malformed frame. Emitting nothing is right:
            // the scheduler will call us again, and stop() will tear the socket down.
            return;
        }
        cuda_check(cudaMemcpyAsync(frame, host_staging_, static_cast<size_t>(frame_bytes_),
                       cudaMemcpyHostToDevice, stream),
            "cudaMemcpyAsync(synthetic H2D)");
        cuda_check(cudaStreamSynchronize(stream), "cudaStreamSynchronize(synthetic H2D)");
        break;
    }
    }

    const int64_t t1_ns = now_ns();

    // Advance the schedule for the transports that own it here. Falling behind is left VISIBLE as
    // a growing t1 - t0 -- that is the honest signal that this machine cannot generate at the rate
    // asked for. Only a lag of more than a full period resyncs, so the source cannot spiral into
    // measuring its own backlog (the failure mode the HSB's egress buffer taught us to watch for).
    if (transport_ == SimTransport::kMemory || transport_ == SimTransport::kPcie) {
        next_due_ns_ += period_ns_;
        if (next_due_ns_ < t1_ns - period_ns_) {
            ++dropped_;
            next_due_ns_ = t1_ns;
        }
    }
    ++frame_index_;

    // The same four metadata keys every other front-end publishes, read by InstrumentationOp. The
    // difference is that all four come from ONE clock here, which is what makes photon->memory a
    // trustworthy absolute number on this path and on no other.
    if (auto meta = metadata()) {
        meta->set("timestamp_s", static_cast<int64_t>(t0_ns / kNsPerSecond)); // t0
        meta->set("timestamp_ns", static_cast<int64_t>(t0_ns % kNsPerSecond));
        meta->set("metadata_s", static_cast<int64_t>(tm_ns / kNsPerSecond)); // tm
        meta->set("metadata_ns", static_cast<int64_t>(tm_ns % kNsPerSecond));
        meta->set("received_s", static_cast<int64_t>(t1_ns / kNsPerSecond)); // t1
        meta->set("received_ns", static_cast<int64_t>(t1_ns % kNsPerSecond));
        meta->set("frame_number", static_cast<int64_t>(index));
    }

    auto out_message = nvidia::gxf::Entity::New(context.context());
    if (!out_message) {
        throw std::runtime_error("SyntheticCaptureOp: failed to create output entity");
    }
    auto gxf_tensor = out_message.value().add<nvidia::gxf::Tensor>(tensor_name_.get().c_str());
    if (!gxf_tensor) {
        throw std::runtime_error("SyntheticCaptureOp: failed to add output tensor");
    }
    const nvidia::gxf::Shape shape { height_.get(), width_.get(), 4 };
    const auto element_type = nvidia::gxf::PrimitiveType::kUnsigned8;
    const uint64_t element_size = nvidia::gxf::PrimitiveTypeSize(element_type);
    // wrapMemory with a no-op deleter: the ring owns these buffers and stop() frees them. A real
    // deleter here would hand the ring's memory to GXF and free it twice.
    if (!gxf_tensor.value()->wrapMemory(shape, element_type, element_size,
            nvidia::gxf::ComputeTrivialStrides(shape, element_size),
            nvidia::gxf::MemoryStorageType::kDevice, frame,
            [](void*) { return nvidia::gxf::Success; })) {
        throw std::runtime_error("SyntheticCaptureOp: failed to wrap output memory");
    }

    op_output.set_cuda_stream(stream, "output");
    auto result = holoscan::gxf::Entity(std::move(out_message.value()));
    op_output.emit(result, "output");
}

} // namespace determinism_lab
