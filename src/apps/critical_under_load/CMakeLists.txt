add_executable(critical_under_load
  main.cpp
)

# Always linked: the V4L2/USB critical path AND the Depth Anything load/viz branch,
# which runs on every platform. This is the full feature set on the DGX Spark.
target_link_libraries(critical_under_load
  PRIVATE
    holoscan::core
    holoscan::ops::format_converter
    holoscan::ops::v4l2
    holoscan::ops::inference
    holoscan::ops::holoviz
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
if(HAVE_HOLOLINK AND HAVE_ROCE)
  target_compile_definitions(critical_under_load PRIVATE HAVE_HOLOLINK=1)
  target_link_libraries(critical_under_load
    PRIVATE
      hololink::common                             # libhololink.a (Enumerator, DataChannel, Hololink)
      hololink::core
      hololink::operators::csi_to_bayer
      hololink::operators::image_processor
      hololink::operators::roce_receiver
      hololink::sensors::native_imx274_camera_sensor
      holoscan::ops::bayer_demosaic
  )
endif()
