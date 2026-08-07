#include <cstdint>
#include <exception>
#include <iostream>
#include <string>

#include "common/host_span.hpp"

namespace host_span = determinism_lab::host_span;

int main(int argc, char** argv)
{
    if (argc != 3) {
        std::cerr << "usage: host_span_cpp_fixture OUTPUT MODE\n";
        return 2;
    }
    const std::string mode = argv[2];
    try {
        if (mode == "valid") {
            host_span::Recorder recorder(argv[1], 4);
            recorder.record(10, 1, 100, 140);
            recorder.record(10, 2, 150, 190);
            recorder.record(11, 1, 200, 245);
            recorder.record(11, 2, 250, 300);
            recorder.finalize();
            return 0;
        }
        if (mode == "statuses") {
            host_span::Recorder recorder(argv[1], 3);
            recorder.record(20, 1, 1000, 1200);
            recorder.record_invalid(20, 2, host_span::Reason::kEndpointInvalid);
            recorder.record_dropped(21, 1, host_span::Reason::kUpstreamDrop);
            recorder.finalize();
            return 0;
        }
        if (mode == "invalid") {
            host_span::Recorder recorder(argv[1], 1);
            try {
                recorder.record(30, 1, 200, 100);
            } catch (const std::invalid_argument&) {
                try {
                    recorder.finalize();
                } catch (const std::runtime_error&) {
                    return 0; // expected: invalid input can never produce a complete artifact
                }
            }
            return 3;
        }
        std::cerr << "unknown mode\n";
        return 2;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
