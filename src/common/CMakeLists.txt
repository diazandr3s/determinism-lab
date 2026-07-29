# Things both applications need that are not operators and not ingest.
#
# metrics_wire.hpp and platform_probe.hpp are header-only and were reached through the include
# path alone; run_sidecar has an implementation, so `common` is now a real (tiny) library. Nothing
# here depends on Holoscan or hololink -- it is the layer both apps and, in spirit, the Python
# tools agree on.
add_library(common STATIC
    run_sidecar.cpp
)
target_include_directories(common PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/..)
