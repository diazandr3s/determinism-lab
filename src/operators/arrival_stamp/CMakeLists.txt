add_library(arrival_stamp STATIC
  arrival_stamp.cpp
)

target_include_directories(arrival_stamp PUBLIC ${CMAKE_SOURCE_DIR})

target_link_libraries(arrival_stamp
  PUBLIC
    holoscan::core
    frame_prep_timing
    CUDA::cudart
)
