add_library(frame_prep_timing STATIC frame_prep_timing.cpp)
target_include_directories(frame_prep_timing PUBLIC ${CMAKE_SOURCE_DIR})
target_link_libraries(frame_prep_timing PUBLIC holoscan::core CUDA::cudart)
