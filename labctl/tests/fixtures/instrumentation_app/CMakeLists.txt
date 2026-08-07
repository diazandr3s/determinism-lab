cmake_minimum_required(VERSION 3.24)
project(instrumentation_fixture LANGUAGES CXX)

find_package(holoscan CONFIG REQUIRED)

add_executable(instrumentation_fixture main.cpp)
target_link_libraries(instrumentation_fixture PRIVATE holoscan::core)
target_compile_features(instrumentation_fixture PRIVATE cxx_std_17)
