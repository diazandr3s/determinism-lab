# Determinism Lab -- C++ apps and operators.
# Build INSIDE the hololink-demo:2.7.0 container on t7000 (see
# apps/critical_path/README.md for the exact commands).

cmake_minimum_required(VERSION 3.24)
project(determinism_lab LANGUAGES CXX CUDA)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()
if(NOT CMAKE_CUDA_ARCHITECTURES)
  # Field builds run on the target with its GPU exposed to the container. Compile for that live
  # device instead of maintaining an architecture list that already omitted GB10 (sm_121).
  # `native` also fails explicitly when the installed CUDA compiler cannot target the detected
  # GPU; silently producing a binary without the target's cubin is never shippable.
  # Known field targets today: Thor sm_110, RTX PRO 6000 sm_120, GB10 sm_121.
  set(CMAKE_CUDA_ARCHITECTURES "native" CACHE STRING
      "CUDA architectures (defaults to the GPU visible on this field target)")
endif()
message(STATUS "Determinism Lab CUDA architectures: ${CMAKE_CUDA_ARCHITECTURES}")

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
  # NOTE ON WHAT THIS ACTUALLY DETECTS: hololink only builds its RoCE receiver when libibverbs
  # was present in the IMAGE at hololink's own build time. So a missing target means "this
  # container has no RDMA userspace", which is not the same as "this machine has no RDMA NIC".
  # The DGX Spark has a ConnectX-7 and libibverbs on the host, but its image has neither, so it
  # lands here despite being RDMA-capable. Cabling has no bearing on it either way.
  if(NOT TARGET hololink::operators::roce_receiver)
    message(STATUS "no hololink::operators::roce_receiver in this image (no RDMA userspace at "
                   "hololink build time) -- building without the RoCE front-end")
    set(HAVE_ROCE OFF)
  endif()
  # CoE (P1772B Camera-over-Ethernet) via the Tegra FuSa capture path. Only images built with
  # the FuSa capture stack ship this; on the bench that is the Thor Mini, whose HSB link is a
  # Tegra MGBE interface (mgbe0_0) -- exactly what FusaCoeCaptureOp binds to.
  if(TARGET hololink::operators::fusa_coe_capture)
    set(HAVE_COE ON)
    message(STATUS "hololink::operators::fusa_coe_capture found -- CoE front-end available")
  else()
    set(HAVE_COE OFF)
    message(STATUS "no hololink::operators::fusa_coe_capture in this image -- "
                   "building without the CoE front-end")
  endif()
else()
  set(HAVE_ROCE OFF)
  set(HAVE_COE OFF)
endif()

add_subdirectory(common)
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
# The synthetic front-end's frame generator. Holoscan + CUDA only, on purpose: it is the ingest
# path for a machine that has no sensor bridge, no camera and no RDMA stack, so it must not be
# able to acquire a dependency that would make it unavailable on exactly those machines.
add_subdirectory(operators/synthetic_capture)
# Ingest paths behind the CaptureSource interface (see src/capture/capture_source.hpp).
add_subdirectory(capture)
# The GPU antagonist behind one interface (see src/workload/gpu_workload.hpp). Holoscan-only, so
# it builds everywhere -- a workload contends for the GPU and knows nothing about sensors.
add_subdirectory(workload)
# THE app: the measured pipeline in one process.
add_subdirectory(apps/critical_path)

# apps/critical_distributed is GONE. It was V2's first attempt -- the same pipeline split across
# Holoscan FRAGMENTS, UCX via AppDriver -- and it measured ~86x worse than the single-process
# build because AppDriver force-disables CUDA IPC on iGPU platforms. It was kept "for reference"
# long after the UCXX version superseded it, which meant a third copy of the ingest chain that
# every capability change had to keep compiling and that nothing ever ran. The finding it exists
# to record is written down in docs/findings/distributed_ucx_findings.md, where it belongs; the code
# is in git history if anyone needs to see the fragments version again.

# The SAME pipeline, split across processes joined by the holohub UCXX operators. Vendored under
# external/operators/ so upstream's own include paths resolve unmodified.
include(${CMAKE_CURRENT_SOURCE_DIR}/../external/operators/ucxx_send_receive/determinism_lab.cmake)
add_subdirectory(apps/critical_path_distributed)
