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

# Generic application instrumentation is header-only and deliberately carries no Holoscan/CUDA
# dependency.  A third-party CMake target can link `host_span` for the include contract without
# also adopting the standard application's run-sidecar implementation.
add_library(host_span INTERFACE)
target_include_directories(host_span INTERFACE ${CMAKE_CURRENT_SOURCE_DIR}/..)
add_library(determinism_lab::host_span ALIAS host_span)
