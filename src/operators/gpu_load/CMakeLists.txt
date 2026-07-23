add_library(gpu_load STATIC
  null_sink.cpp
)

target_include_directories(gpu_load PUBLIC ${CMAKE_SOURCE_DIR})

target_link_libraries(gpu_load
  PUBLIC
    holoscan::core
)
