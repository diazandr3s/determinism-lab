# The GPU antagonist, behind one interface (see gpu_workload.hpp).
#
# Holoscan-only: a workload contends for the GPU and knows nothing about sensors, so this builds
# on every host including one with no hololink at all. Adding a model is one .cpp here plus a
# branch in make_gpu_workload -- not an edit to two application graphs, which is what it was.
add_library(workload STATIC
    depth_anything.cpp
)
target_include_directories(workload PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/..)
target_link_libraries(workload
    PUBLIC holoscan::core
    PRIVATE holoscan::ops::bayer_demosaic
            holoscan::ops::format_converter
            holoscan::ops::inference
)
