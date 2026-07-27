# V2 done properly: ordinary Holoscan apps (--role critical | ai | camviz | depthviz) with the
# holohub UCXX operators carrying the frame between them. No AppDriver, so nothing force-disables
# CUDA IPC -- see the header of main.cpp and env/distributed_ucx_findings.md for why that matters.
#
# Built on EVERY host. The V4L2 front-end and the whole UCXX/inference/benchmark tail need no
# hololink at all; only the HSB/RoCE front-end is conditional. Gating the whole app on RoCE would
# have excluded exactly the hosts (Spark, Mini) that the V4L2 path exists to serve.
add_executable(critical_ucxx main.cpp)

target_link_libraries(critical_ucxx
  PRIVATE
    holoscan::core
    holoscan::ops::format_converter
    holoscan::ops::inference
    holoscan::ops::bayer_demosaic
    holoscan::ops::holoviz
    holoscan::ops::v4l2
    depth_colorize
    determinism_lab::ucxx_send_receive
    roi_reduce
    nbody
    instrumentation
    arrival_stamp
    prep_stamp
    ai_benchmark
    knobs
    gpu_load
    CUDA::cuda_driver
)

if(HAVE_HOLOLINK AND HAVE_ROCE)
  target_link_libraries(critical_ucxx
    PRIVATE
      hololink::common
      hololink::core
      hololink::operators::csi_to_bayer
      hololink::operators::image_processor
      hololink::operators::roce_receiver
      hololink::sensors::native_imx274_camera_sensor
  )
  target_compile_definitions(critical_ucxx PRIVATE HAVE_HOLOLINK=1)
endif()
