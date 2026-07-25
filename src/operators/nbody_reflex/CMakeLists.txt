add_library(nbody_reflex STATIC
  nbody_reflex.cpp
  nbody_reflex_kernel.cu
)

target_include_directories(nbody_reflex PUBLIC ${CMAKE_SOURCE_DIR})

# Depends on roi_reduce: the sim is seeded by the same ROI reduction the light kernel uses,
# so both critical workloads consume the frame identically.
target_link_libraries(nbody_reflex
  PUBLIC
    holoscan::core
    roi_reduce
    CUDA::cudart
)
