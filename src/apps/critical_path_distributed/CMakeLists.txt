# V2 done properly: ordinary Holoscan apps (--role critical | ai | camviz | depthviz) with the
# holohub UCXX operators carrying the frame between them. No AppDriver, so nothing force-disables
# CUDA IPC -- see main.cpp's header and AGENTS.md for why the target boundary matters.
#
# Built on EVERY host. The V4L2 front-end and the whole UCXX/inference/benchmark tail need no
# hololink at all; only the HSB/RoCE front-end is conditional. Gating the whole app on RoCE would
# have excluded exactly the hosts (Spark, Mini) that the V4L2 path exists to serve.
add_executable(critical_path_distributed main.cpp)

target_link_libraries(critical_path_distributed
  PRIVATE
    holoscan::core
    holoscan::ops::format_converter
    holoscan::ops::inference
    holoscan::ops::bayer_demosaic
    holoscan::ops::holoviz
    holoscan::ops::v4l2
    capture
    workload
    common
    depth_colorize
    determinism_lab::ucxx_send_receive
    roi_reduce
    nbody
    instrumentation
    arrival_stamp
    prep_stamp
    ai_benchmark
    branch_flow
    knobs
    gpu_load
    CUDA::cuda_driver
)

# Only the BRING-UP is conditional now: enumeration, the PTP registers and the IMX274 itself. The
# receivers and the CSI converter moved into the `capture` library above, which carries its own
# hololink link lines and its own HAVE_ROCE / HAVE_COE decisions -- so which receiver this binary
# can use is settled in exactly one place instead of being restated per app.
if(HAVE_HOLOLINK)
  target_link_libraries(critical_path_distributed
    PRIVATE
      hololink::common
      hololink::core
      hololink::sensors::native_imx274_camera_sensor
  )
  target_compile_definitions(critical_path_distributed PRIVATE HAVE_HOLOLINK=1)
endif()
