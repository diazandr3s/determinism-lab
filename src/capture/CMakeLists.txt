# The capture layer: one implementation per ingest path, behind CaptureSource.
#
# V4L2 and the factory build EVERYWHERE -- they need nothing but Holoscan, which is what lets a
# machine join the demo before its sensor bridge is wired. The HSB sources are added only where
# hololink exists, so a host without the sensor stack still gets a working binary rather than a
# configure error.
add_library(capture STATIC
    capture_factory.cpp
    v4l2_source.cpp
)
target_include_directories(capture PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/..)
target_link_libraries(capture
    PUBLIC holoscan::core
    PRIVATE holoscan::ops::v4l2 holoscan::ops::format_converter arrival_stamp CUDA::cuda_driver
)

if(HAVE_HOLOLINK)
    target_sources(capture PRIVATE hsb_source.cpp)
    target_compile_definitions(capture PUBLIC HAVE_HOLOLINK=1)
    target_link_libraries(capture
        PRIVATE hololink::common
                hololink::core
                hololink::operators::csi_to_bayer
                hololink::operators::image_processor
                hololink::operators::linux_receiver_op
                hololink::sensors::native_imx274_camera_sensor
                holoscan::ops::bayer_demosaic
    )
    if(HAVE_ROCE)
        target_link_libraries(capture PRIVATE hololink::operators::roce_receiver)
        target_compile_definitions(capture PUBLIC HAVE_ROCE=1)
    endif()
    # HAVE_COE is intentionally NOT set yet: FusaCoeCaptureOp needs the sensor bridge's MAC and
    # a bound interface, neither of which is configured on the bench. The code path is written
    # and compiles the moment this is enabled.
endif()
