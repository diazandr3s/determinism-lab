# Determinism Lab -- C++ apps and operators.
# Build INSIDE the hololink-demo:2.7.0 container on t7000 (see
# apps/critical_under_load/README.md for the exact commands).

cmake_minimum_required(VERSION 3.24)
project(determinism_lab LANGUAGES CXX CUDA)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()
if(NOT CMAKE_CUDA_ARCHITECTURES)
  # 110 = Thor iGPU, 120 = RTX PRO 6000 (Blackwell) dGPU
  set(CMAKE_CUDA_ARCHITECTURES "110;120")
endif()

find_package(holoscan REQUIRED CONFIG PATHS "/opt/nvidia/holoscan/lib/cmake/holoscan")
find_package(CUDAToolkit REQUIRED)
# hololink's exported targets reference fmt::fmt-header-only; holoscan ships fmt.
if(NOT TARGET fmt::fmt-header-only)
  find_package(fmt REQUIRED CONFIG
    PATHS "/opt/nvidia/holoscan/lib/cmake/fmt" "/usr/lib/aarch64-linux-gnu/cmake/fmt")
endif()

# The full hololink install (core + operators + sensors) lives in the python
# dist-packages prefix inside the container; /usr/local/lib/cmake/hololink is a
# native-only subset without the operators. Point at the full one explicitly.
set(HOLOLINK_CMAKE_DIR "/usr/local/lib/python3.12/dist-packages/lib/cmake/hololink"
    CACHE PATH "Directory containing HololinkConfig.cmake (full install)")
list(APPEND CMAKE_MODULE_PATH "${HOLOLINK_CMAKE_DIR}") # provides Findibverbs.cmake
find_package(Hololink REQUIRED CONFIG PATHS "${HOLOLINK_CMAKE_DIR}" NO_DEFAULT_PATH)

add_subdirectory(operators/roi_reduce)
add_subdirectory(operators/instrumentation)
add_subdirectory(operators/gpu_load)
add_subdirectory(operators/depth_colorize)
add_subdirectory(apps/critical_under_load)
