add_library(roi_reduce STATIC
  roi_reduce.cpp
  roi_reduce_kernel.cu
)

target_include_directories(roi_reduce PUBLIC ${CMAKE_SOURCE_DIR})

target_link_libraries(roi_reduce
  PUBLIC
    holoscan::core
    CUDA::cudart
)
