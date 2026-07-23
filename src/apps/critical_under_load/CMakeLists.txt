add_executable(critical_under_load
  main.cpp
)

target_link_libraries(critical_under_load
  PRIVATE
    hololink::common                             # libhololink.a (Enumerator, DataChannel, Hololink)
    hololink::core
    hololink::operators::csi_to_bayer
    hololink::operators::image_processor
    hololink::operators::roce_receiver
    hololink::sensors::native_imx274_camera_sensor
    holoscan::core
    holoscan::ops::bayer_demosaic
    holoscan::ops::format_converter
    holoscan::ops::inference
    holoscan::ops::holoviz
    roi_reduce
    instrumentation
    gpu_load
    depth_colorize
    CUDA::cuda_driver
)
