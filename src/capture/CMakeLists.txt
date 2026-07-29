# The capture layer: one implementation per ingest path, behind CaptureSource.
#
# V4L2 and the factory build EVERYWHERE -- they need nothing but Holoscan, which is what lets a
# machine join the demo before its sensor bridge is wired. The HSB sources are added only where
# hololink exists, so a host without the sensor stack still gets a working binary rather than a
# configure error.
add_library(capture STATIC
    capture_factory.cpp
    synthetic_source.cpp
    v4l2_source.cpp
)
target_include_directories(capture PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/..)
target_link_libraries(capture
    PUBLIC holoscan::core
    PRIVATE holoscan::ops::v4l2 holoscan::ops::format_converter arrival_stamp synthetic_capture
            CUDA::cuda_driver
)

if(HAVE_HOLOLINK)
    # bridge_bringup is the pre-graph half of the sensor-bridge path: CUDA context, enumeration,
    # FPGA reset, PTP convergence, sensor configuration. It lives here rather than in an app
    # because BOTH apps need it, and when they each kept a copy the copies drifted -- notably over
    # what FPGA_PTP_OFM == 0 means. See the header.
    target_sources(capture PRIVATE hsb_source.cpp bridge_bringup.cpp)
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
    # CoE, where the image ships the FuSa capture stack. The interface and the bridge's MAC are
    # NOT configuration -- HsbSource reads both from the enumeration metadata it already has.
    if(HAVE_COE)
        target_link_libraries(capture PRIVATE hololink::operators::fusa_coe_capture)
        target_compile_definitions(capture PUBLIC HAVE_COE=1)
    endif()
endif()
