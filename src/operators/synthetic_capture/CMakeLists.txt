# The synthetic front-end's generator. Needs nothing but Holoscan and CUDA -- deliberately, since
# the whole point is a machine with no sensor bridge, no camera and no RDMA stack.
add_library(synthetic_capture STATIC
  synthetic_capture.cpp
  synthetic_capture_kernel.cu
)

target_include_directories(synthetic_capture PUBLIC ${CMAKE_SOURCE_DIR})

target_link_libraries(synthetic_capture
  PUBLIC
    holoscan::core
    CUDA::cudart
)

# The udp/tcp transports run their producer on their own thread.
find_package(Threads REQUIRED)
target_link_libraries(synthetic_capture PUBLIC Threads::Threads)
