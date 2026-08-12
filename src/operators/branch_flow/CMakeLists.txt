add_library(branch_flow STATIC branch_flow.cpp)
target_include_directories(branch_flow PUBLIC ${CMAKE_SOURCE_DIR})
target_link_libraries(branch_flow PUBLIC holoscan::core)
