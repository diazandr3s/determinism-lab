add_library(ai_benchmark STATIC
  ai_benchmark.cpp
)

target_include_directories(ai_benchmark PUBLIC ${CMAKE_SOURCE_DIR})

target_link_libraries(ai_benchmark
  PUBLIC
    holoscan::core
    branch_flow
    CUDA::cudart
)
