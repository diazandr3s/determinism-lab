# Determinism knobs (K1 RT policy, K2 thread/core pinning, K3 CUDA green context).
#
# Lives here rather than inside critical_under_load because BOTH topologies need it. It used to
# be compiled straight into the single-process app, which meant the distributed build accepted
# --knobs and silently ignored it: the dashboard showed the knobs ON while nothing applied them.
add_library(knobs STATIC
  knobs.cpp
)

target_include_directories(knobs PUBLIC ${CMAKE_SOURCE_DIR})

target_link_libraries(knobs
  PUBLIC
    holoscan::core
    CUDA::cuda_driver
)
