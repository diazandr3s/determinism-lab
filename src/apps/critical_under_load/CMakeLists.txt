add_executable(critical_under_load
  main.cpp
  # The command-line surface, split out of main(). See options.hpp for why.
  options.cpp
)
target_include_directories(critical_under_load PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/../..)

# Always linked: the V4L2/USB critical path AND the Depth Anything load/viz branch,
# which runs on every platform. This is the full feature set on the DGX Spark.
target_link_libraries(critical_under_load
  PRIVATE
    holoscan::core
    holoscan::ops::format_converter
    holoscan::ops::v4l2
    holoscan::ops::inference
    holoscan::ops::holoviz
    # Bayer demosaic is a CORE Holoscan op with no hololink dependency. It was linked only under
    # HAVE_HOLOLINK because only the sensor-bridge path used it -- and once the app stopped having
    # a separate webcam class, the one graph names BayerDemosaicOp in a branch that a webcam host
    # compiles but never takes, so a HAVE_HOLOLINK=OFF build failed to LINK. Availability is a
    # build question and selection is a runtime one; this is the same conflation HAVE_ROCE made.
    holoscan::ops::bayer_demosaic
    capture
    common
    roi_reduce
    nbody
    instrumentation
    arrival_stamp
    knobs
    prep_stamp
    ai_benchmark
    gpu_load
    depth_colorize
    CUDA::cuda_driver
)

# HSB/RoCE front-end (IMX274 capture + Bayer). T7000 / Mini only.
if(HAVE_HOLOLINK)
  target_compile_definitions(critical_under_load PRIVATE HAVE_HOLOLINK=1)
  target_link_libraries(critical_under_load
    PRIVATE
      hololink::common                             # libhololink.a (Enumerator, DataChannel, Hololink)
      hololink::core
      hololink::operators::csi_to_bayer
      hololink::operators::image_processor
      hololink::operators::linux_receiver_op
      hololink::sensors::native_imx274_camera_sensor
  )
  # RDMA receive, where the hardware has it. WITHOUT this block the app silently falls back to
  # LinuxReceiverOp on a host that has a ConnectX -- sockets cannot sustain 4K@60, so the receiver
  # drops packets and the app dies, which from the dashboard looks like an endless "restarting".
  if(HAVE_ROCE)
    target_link_libraries(critical_under_load PRIVATE hololink::operators::roce_receiver)
    target_compile_definitions(critical_under_load PRIVATE HAVE_ROCE=1)
  endif()
endif()
