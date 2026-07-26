# Build wrapper for the vendored holohub UCXX operators.
#
# The upstream CMakeLists.txt beside this file is a STANDALONE project(): it calls project(),
# find_package(holoscan), and roots its include paths at ${CMAKE_SOURCE_DIR}, which in holohub is
# the repo root (so that #include "operators/ucxx_send_receive/..." resolves). We cannot use it
# verbatim, so this file compiles the same four sources with our own include root --
# determinism-lab/external -- which is what makes those same include paths resolve here.
#
# Provenance: github.com/nvidia-holoscan/holohub, operators/ucxx_send_receive (Apache-2.0),
# fetched 2026-07-26. Vendored rather than submoduled so the demo builds without cloning holohub.
#
# ucxx/ucs/ucp ship INSIDE Holoscan SDK 4.4.0 (/opt/nvidia/holoscan/lib/libucxx.so, libucs.so,
# libucp.so), so there is no new dependency to install -- but they are not exported as CMake
# targets, so the .so files are located by hand.

set(UCXX_VENDOR_DIR "${CMAKE_CURRENT_LIST_DIR}")
get_filename_component(UCXX_INCLUDE_ROOT "${CMAKE_CURRENT_LIST_DIR}/../.." ABSOLUTE)

find_library(UCXX_LIB ucxx REQUIRED PATHS /opt/nvidia/holoscan/lib NO_DEFAULT_PATH)
find_library(UCS_LIB  ucs  REQUIRED PATHS /opt/nvidia/holoscan/lib NO_DEFAULT_PATH)
find_library(UCP_LIB  ucp  REQUIRED PATHS /opt/nvidia/holoscan/lib NO_DEFAULT_PATH)

add_library(ucxx_send_receive STATIC
  "${UCXX_VENDOR_DIR}/ucxx_endpoint.cpp"
  "${UCXX_VENDOR_DIR}/serialize_tensor.cpp"
  "${UCXX_VENDOR_DIR}/sender_op/ucxx_sender_op.cpp"
  "${UCXX_VENDOR_DIR}/receiver_op/ucxx_receiver_op.cpp"
)
set_target_properties(ucxx_send_receive PROPERTIES POSITION_INDEPENDENT_CODE ON)

target_include_directories(ucxx_send_receive PUBLIC
  "${UCXX_INCLUDE_ROOT}"          # makes operators/ucxx_send_receive/... resolve
  "/opt/nvidia/holoscan/include"  # ucxx/api.h
)

target_link_libraries(ucxx_send_receive PUBLIC
  holoscan::core
  "${UCXX_LIB}"
  "${UCS_LIB}"
  "${UCP_LIB}"
)

add_library(determinism_lab::ucxx_send_receive ALIAS ucxx_send_receive)
