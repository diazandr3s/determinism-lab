add_library(instrumentation STATIC
  instrumentation.cpp
)

target_include_directories(instrumentation PUBLIC ${CMAKE_SOURCE_DIR})

target_link_libraries(instrumentation
  PUBLIC
    holoscan::core
    ai_benchmark
    frame_prep_timing
    CUDA::cudart
)
