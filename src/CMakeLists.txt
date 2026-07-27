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
  # 110 = Thor iGPU, 120 = RTX PRO 6000 (Blackwell) dGPU, 121 = DGX Spark GB10
  set(CMAKE_CUDA_ARCHITECTURES "110;120")
endif()

# hololink (HSB/RoCE + IMX274) is the T7000/Mini front-end. The DGX Spark uses a
# USB webcam via Holoscan's V4L2 op and has no hololink stack, so make it optional:
# build the Spark with -DHAVE_HOLOLINK=OFF to get the V4L2-only critical path.
option(HAVE_HOLOLINK "Build with hololink (HSB/IMX274) support" ON)
# The IGX Thor Mini has hololink but NO ConnectX/RDMA, so its install exports no
# hololink::operators::roce_receiver target and anything referencing it fails to configure.
# Detected rather than assumed, so a host either has the RoCE front-end or it does not.
option(HAVE_ROCE "Build the RoCE (RDMA) receive path" ON)

find_package(holoscan REQUIRED CONFIG PATHS "/opt/nvidia/holoscan/lib/cmake/holoscan")
find_package(CUDAToolkit REQUIRED)
# hololink's exported targets reference fmt::fmt-header-only; holoscan ships fmt.
if(NOT TARGET fmt::fmt-header-only)
  find_package(fmt REQUIRED CONFIG
    PATHS "/opt/nvidia/holoscan/lib/cmake/fmt" "/usr/lib/aarch64-linux-gnu/cmake/fmt")
endif()

if(HAVE_HOLOLINK)
  # The full hololink install (core + operators + sensors) lives in the python
  # dist-packages prefix inside the container; /usr/local/lib/cmake/hololink is a
  # native-only subset without the operators. Point at the full one explicitly.
  set(HOLOLINK_CMAKE_DIR "/usr/local/lib/python3.12/dist-packages/lib/cmake/hololink"
      CACHE PATH "Directory containing HololinkConfig.cmake (full install)")
  list(APPEND CMAKE_MODULE_PATH "${HOLOLINK_CMAKE_DIR}") # provides Findibverbs.cmake
  find_package(Hololink REQUIRED CONFIG PATHS "${HOLOLINK_CMAKE_DIR}" NO_DEFAULT_PATH)
  if(NOT TARGET hololink::operators::roce_receiver)
    message(STATUS "hololink has no roce_receiver target here (no RDMA NIC) -- "
                   "building without the RoCE front-end")
    set(HAVE_ROCE OFF)
  endif()
else()
  set(HAVE_ROCE OFF)
endif()

add_subdirectory(knobs)
add_subdirectory(operators/roi_reduce)
add_subdirectory(operators/nbody)
add_subdirectory(operators/instrumentation)
add_subdirectory(operators/arrival_stamp)
add_subdirectory(operators/prep_stamp)
add_subdirectory(operators/ai_benchmark)
# gpu_load (Depth Anything antagonist sink) and depth_colorize (depth Holoviz) are
# Holoscan-only and used by the load/viz branches on every platform (HSB and USB).
add_subdirectory(operators/gpu_load)
add_subdirectory(operators/depth_colorize)
# Ingest paths behind the CaptureSource interface (see src/capture/capture_source.hpp).
add_subdirectory(capture)
add_subdirectory(apps/critical_under_load)
# V2, first attempt: the same pipeline split across Holoscan FRAGMENTS (UCX via AppDriver).
# Measured at ~86x worse than the single-app build because AppDriver force-disables CUDA IPC on
# iGPU platforms; kept for reference and for the write-up. See env/distributed_ucx_findings.md.
add_subdirectory(apps/critical_distributed)

# V2, done properly: two ordinary Holoscan apps joined by the holohub UCXX operators. Vendored
# under external/operators/ so upstream's own include paths resolve unmodified.
include(${CMAKE_CURRENT_SOURCE_DIR}/../external/operators/ucxx_send_receive/determinism_lab.cmake)
add_subdirectory(apps/critical_ucxx)
