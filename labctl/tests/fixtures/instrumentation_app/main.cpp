#include <cstdint>
#include <memory>

#include <holoscan/holoscan.hpp>

namespace fixture {

struct FrameToken {
    std::uint64_t sample_id;
};

class FixtureSourceOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(FixtureSourceOp)

    void setup(holoscan::OperatorSpec& spec) override { spec.output<FrameToken>("out"); }

    void compute(holoscan::InputContext&, holoscan::OutputContext& output,
                 holoscan::ExecutionContext&) override
    {
        const FrameToken token{next_sample_id_++};
        output.emit(token, "out");
    }

private:
    std::uint64_t next_sample_id_ = 0;
};

class FixtureSinkOp : public holoscan::Operator {
public:
    HOLOSCAN_OPERATOR_FORWARD_ARGS(FixtureSinkOp)

    void setup(holoscan::OperatorSpec& spec) override { spec.input<FrameToken>("in"); }

    void compute(holoscan::InputContext& input, holoscan::OutputContext&,
                 holoscan::ExecutionContext&) override
    {
        const FrameToken token = input.receive<FrameToken>("in").value();
        consume(token);
    }

private:
    static void consume(const FrameToken&) {}
};

class FixtureApp : public holoscan::Application {
public:
    void compose() override
    {
        auto source = make_operator<FixtureSourceOp>("source");
        auto sink = make_operator<FixtureSinkOp>("sink");
        add_flow(source, sink, {{"out", "in"}});
    }
};

}  // namespace fixture

int main()
{
    auto app = holoscan::make_application<fixture::FixtureApp>();
    app->run();
    return 0;
}
