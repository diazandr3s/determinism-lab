add_library(depth_colorize STATIC
  depth_colorize.cpp
  depth_colorize_kernel.cu
)

target_include_directories(depth_colorize PUBLIC ${CMAKE_SOURCE_DIR})

target_link_libraries(depth_colorize
  PUBLIC
    holoscan::core
    CUDA::cudart
)
