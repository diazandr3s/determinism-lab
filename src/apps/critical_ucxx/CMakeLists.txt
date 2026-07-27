# V2 done properly: two ordinary Holoscan apps (--role critical | ai) with the holohub UCXX
# operators carrying the frame between them. No AppDriver, so nothing force-disables CUDA IPC --
# see the header of main.cpp and env/distributed_ucx_findings.md for why that matters.
# Only built where the HSB stack is available.
if(HAVE_HOLOLINK AND HAVE_ROCE)
  add_executable(critical_ucxx main.cpp)

  target_link_libraries(critical_ucxx
    PRIVATE
      holoscan::core
      holoscan::ops::format_converter
      holoscan::ops::inference
      holoscan::ops::bayer_demosaic
      holoscan::ops::holoviz
      depth_colorize
      determinism_lab::ucxx_send_receive
      roi_reduce
      nbody
      instrumentation
      holoscan::ops::v4l2
      arrival_stamp
      knobs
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
  target_compile_definitions(critical_ucxx PRIVATE HAVE_HOLOLINK=1)
endif()
