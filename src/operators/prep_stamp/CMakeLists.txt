add_library(prep_stamp STATIC
  prep_stamp.cpp
)

target_include_directories(prep_stamp PUBLIC ${CMAKE_SOURCE_DIR})

target_link_libraries(prep_stamp
  PUBLIC
    holoscan::core
    frame_prep_timing
    CUDA::cudart
)
