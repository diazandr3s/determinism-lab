# V2 distributed build: the critical branch and the AI antagonist as separate fragments, which
# Holoscan runs as separate processes over UCX. Only built where the HSB stack is available.
if(HAVE_HOLOLINK AND HAVE_ROCE)
  add_executable(critical_distributed main.cpp)

  target_link_libraries(critical_distributed
    PRIVATE
      holoscan::core
      holoscan::ops::format_converter
      holoscan::ops::inference
      holoscan::ops::bayer_demosaic
      roi_reduce
      nbody
      instrumentation
      prep_stamp
      ai_benchmark
      gpu_load
      hololink::common
      hololink::core
      hololink::operators::csi_to_bayer
      hololink::operators::image_processor
      hololink::operators::roce_receiver
      hololink::sensors::native_imx274_camera_sensor
      CUDA::cuda_driver
  )
  target_compile_definitions(critical_distributed PRIVATE HAVE_HOLOLINK=1)
endif()
