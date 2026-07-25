add_library(nbody STATIC
  nbody.cpp
  nbody_kernel.cu
)

target_include_directories(nbody PUBLIC ${CMAKE_SOURCE_DIR})

# Depends on roi_reduce: the sim is seeded by the same ROI reduction the light kernel uses,
# so both critical workloads consume the frame identically.
target_link_libraries(nbody
  PUBLIC
    holoscan::core
    roi_reduce
    CUDA::cudart
)
