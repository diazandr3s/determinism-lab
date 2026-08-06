/*
 * SPDX-FileCopyrightText: Copyright (c) 2025-2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#include "serialize_tensor.hpp"

#include <limits>

namespace holoscan::ops::ucxx {

namespace {

uint64_t supportedPrimitiveSize(PrimitiveType type) {
  switch (type) {
    case PrimitiveType::kUnsigned8:
    case PrimitiveType::kInt8: return 1;
    case PrimitiveType::kUnsigned16:
    case PrimitiveType::kInt16:
    case PrimitiveType::kFloat16: return 2;
    case PrimitiveType::kUnsigned32:
    case PrimitiveType::kInt32:
    case PrimitiveType::kFloat32: return 4;
    case PrimitiveType::kUnsigned64:
    case PrimitiveType::kInt64:
    case PrimitiveType::kFloat64: return 8;
    default: return 0;
  }
}

bool invalidHeader(std::string* reason, const char* message) {
  if (reason) { *reason = message; }
  return false;
}

// Map DLDataType to nvidia::gxf::PrimitiveType
PrimitiveType dlTypeToPrimitive(DLDataType dtype) {
  if (dtype.lanes != 1) { return PrimitiveType::kCustom; }
  switch (dtype.code) {
    case kDLUInt:
      if (dtype.bits == 8) return PrimitiveType::kUnsigned8;
      if (dtype.bits == 16) return PrimitiveType::kUnsigned16;
      if (dtype.bits == 32) return PrimitiveType::kUnsigned32;
      if (dtype.bits == 64) return PrimitiveType::kUnsigned64;
      break;
    case kDLInt:
      if (dtype.bits == 8) return PrimitiveType::kInt8;
      if (dtype.bits == 16) return PrimitiveType::kInt16;
      if (dtype.bits == 32) return PrimitiveType::kInt32;
      if (dtype.bits == 64) return PrimitiveType::kInt64;
      break;
    case kDLFloat:
      if (dtype.bits == 16) return PrimitiveType::kFloat16;
      if (dtype.bits == 32) return PrimitiveType::kFloat32;
      if (dtype.bits == 64) return PrimitiveType::kFloat64;
      break;
    default: break;
  }
  return PrimitiveType::kCustom;
}

// Map DLDevice to nvidia::gxf::MemoryStorageType
MemoryStorageType dlDeviceToStorage(DLDevice device) {
  switch (device.device_type) {
    case kDLCUDA:
    case kDLCUDAManaged:
      return MemoryStorageType::kDevice;
    default:
      return MemoryStorageType::kHost;
  }
}

// Compute the memory span (in bytes) from data pointer to end of last element.
// Handles contiguous, padded, and permuted positive-stride layouts.
// Header strides must be in bytes. Returns 0 if any dimension is non-positive.
size_t computeMemorySpan(const TensorHeader& header) {
  if (header.rank > Shape::kMaxRank) { return 0; }
  if (header.storage_type != MemoryStorageType::kHost &&
      header.storage_type != MemoryStorageType::kDevice) {
    return 0;
  }
  const uint64_t primitive_size = supportedPrimitiveSize(header.element_type);
  if (primitive_size == 0 || header.bytes_per_element != primitive_size) { return 0; }
  size_t span = static_cast<size_t>(primitive_size);
  for (uint32_t i = 0; i < header.rank; ++i) {
    if (header.dims[i] <= 0) { return 0; }
    if (header.strides[i] > static_cast<uint64_t>(std::numeric_limits<size_t>::max())) { return 0; }
    const size_t count = static_cast<size_t>(header.dims[i] - 1);
    const size_t stride = static_cast<size_t>(header.strides[i]);
    if (count != 0 && stride > (std::numeric_limits<size_t>::max() - span) / count) { return 0; }
    span += count * stride;
  }
  return span;
}

}  // namespace

bool validateTensorHeader(const TensorHeader& header,
                          size_t buffer_capacity,
                          MemoryStorageType expected_storage,
                          std::string* reason) {
  if (header.rank > Shape::kMaxRank) {
    return invalidHeader(reason, "rank exceeds Shape::kMaxRank");
  }
  if (header.storage_type != MemoryStorageType::kHost &&
      header.storage_type != MemoryStorageType::kDevice) {
    return invalidHeader(reason, "unsupported storage type");
  }
  if (header.storage_type != expected_storage) {
    return invalidHeader(reason, "sender storage does not match receive_on_device");
  }
  const uint64_t primitive_size = supportedPrimitiveSize(header.element_type);
  if (primitive_size == 0) {
    return invalidHeader(reason, "unsupported primitive type");
  }
  if (header.bytes_per_element != primitive_size) {
    return invalidHeader(reason, "bytes_per_element does not match primitive type");
  }
  if (buffer_capacity == 0) {
    return invalidHeader(reason, "receive buffer has zero capacity");
  }

  // The farthest reachable element of a positive-stride view is the sum of
  // (dimension - 1) * stride plus one element. Check every operation before performing it so a
  // hostile header cannot wrap the span back into the configured receive buffer.
  uint64_t span = primitive_size;
  const uint64_t capacity = static_cast<uint64_t>(buffer_capacity);
  for (uint32_t i = 0; i < header.rank; ++i) {
    if (header.dims[i] <= 0) {
      return invalidHeader(reason, "tensor dimensions must be positive");
    }
    // The wire field is unsigned for compatibility, but values above INT64_MAX represent a
    // negative signed stride from a malformed/foreign sender and are not supported.
    if (header.strides[i] > static_cast<uint64_t>(std::numeric_limits<int64_t>::max())) {
      return invalidHeader(reason, "negative or unrepresentable stride");
    }
    const uint64_t count = static_cast<uint64_t>(header.dims[i] - 1);
    if (count != 0 && header.strides[i] > (std::numeric_limits<uint64_t>::max() - span) / count) {
      return invalidHeader(reason, "tensor memory span overflows uint64");
    }
    span += count * header.strides[i];
    if (span > capacity) {
      return invalidHeader(reason, "tensor memory span exceeds receive buffer");
    }
  }
  if (span > capacity) {
    return invalidHeader(reason, "tensor element exceeds receive buffer");
  }
  if (reason) { reason->clear(); }
  return true;
}

TensorHeader buildTensorHeader(const nvidia::gxf::Tensor& tensor) {
  TensorHeader header{};
  header.storage_type = tensor.storage_type();
  header.element_type = tensor.element_type();
  header.bytes_per_element = tensor.bytes_per_element();
  if (tensor.rank() > Shape::kMaxRank) { return header; }
  header.rank = tensor.rank();
  for (uint32_t i = 0; i < header.rank; ++i) {
    header.dims[i] = tensor.shape().dimension(i);
    header.strides[i] = tensor.stride(i);
  }
  return header;
}

TensorHeader buildTensorHeader(const holoscan::Tensor& tensor) {
  TensorHeader header{};
  header.storage_type = dlDeviceToStorage(tensor.device());
  header.element_type = dlTypeToPrimitive(tensor.dtype());
  header.bytes_per_element = (tensor.dtype().bits * tensor.dtype().lanes + 7) / 8;
  if (tensor.ndim() < 0 || static_cast<uint32_t>(tensor.ndim()) > Shape::kMaxRank) {
    return header;
  }
  header.rank = static_cast<uint32_t>(tensor.ndim());
  for (uint32_t i = 0; i < header.rank; ++i) {
    header.dims[i] = static_cast<int32_t>(tensor.shape()[i]);
    // Strides are int64_t; reject negative strides (flipped views not supported)
    if (tensor.strides()[i] < 0) {
      header.dims[0] = 0;
      return header;
    }
    // LOCAL FIX (determinism-lab, 2026-07-26) -- upstream multiplied by bytes_per_element here.
    //
    // holoscan::Tensor::strides() ALREADY returns BYTES, not elements. From
    // holoscan/core/domain/tensor.hpp:135 -- "Note that, unlike DLTensor.strides, the strides
    // this method returns are in number of bytes, not elements (to be consistent with
    // NumPy/CuPy's strides)."
    //
    // Multiplying again inflated every stride by bytes_per_element, so a packed 4K 16-bit Bayer
    // frame was described as (15360, 4, 4) instead of (7680, 2, 2) and its payload as 33,177,598
    // bytes instead of 16,588,800. The receiver then wrapped the buffer with those doubled
    // strides and BayerDemosaicOp rejected it: "Tensor must have a row-major memory layout".
    // Note the sibling nvidia::gxf::Tensor overload above is correct -- it assigns
    // tensor.stride(i) with no multiplication, because GXF strides are bytes too.
    header.strides[i] = static_cast<uint64_t>(tensor.strides()[i]);
  }
  return header;
}

TensorHeader buildTensorHeader(const nvidia::gxf::VideoBuffer& video_buffer) {
  const auto& info = video_buffer.video_frame_info();

  uint32_t channels = 0;
  switch (info.color_format) {
    case nvidia::gxf::VideoFormat::GXF_VIDEO_FORMAT_RGBA: channels = 4; break;
    case nvidia::gxf::VideoFormat::GXF_VIDEO_FORMAT_RGB:  channels = 3; break;
    default: break;  // channels stays 0, computeMemorySpan returns 0 (dims <= 0)
  }

  TensorHeader header{};
  header.storage_type = video_buffer.storage_type();
  header.element_type = PrimitiveType::kUnsigned8;
  header.bytes_per_element = 1;
  header.rank = 3;
  header.dims[0] = static_cast<int32_t>(info.height);
  header.dims[1] = static_cast<int32_t>(info.width);
  header.dims[2] = static_cast<int32_t>(channels);
  const auto& plane = info.color_planes[0];
  header.strides[0] = plane.stride;
  header.strides[1] = channels;  // bytes per pixel
  header.strides[2] = 1;
  return header;
}

std::optional<BufferDescriptor> resolveEntityBuffer(
    holoscan::gxf::Entity& entity, const char* tensor_name) {
  // 1. Try holoscan::Tensor (DLPack, data owned by entity)
  auto maybe_hl_tensor = entity.get<holoscan::Tensor>(tensor_name, false);
  if (maybe_hl_tensor) {
    auto& t = *maybe_hl_tensor;
    TensorHeader header = buildTensorHeader(t);
    size_t size = computeMemorySpan(header);
    if (size == 0) { return std::nullopt; }
    return BufferDescriptor{header, t.data(), size};
  }

  // 2. Try nvidia::gxf::Tensor (owned by entity)
  auto& gxf_entity = static_cast<nvidia::gxf::Entity&>(entity);
  auto maybe_tensor = gxf_entity.get<nvidia::gxf::Tensor>(tensor_name);
  if (maybe_tensor) {
    auto* t = maybe_tensor.value().get();
    TensorHeader header = buildTensorHeader(*t);
    size_t size = computeMemorySpan(header);
    if (size == 0) { return std::nullopt; }
    return BufferDescriptor{header, t->pointer(), size};
  }

  // 3. Try nvidia::gxf::VideoBuffer (packed RGB/RGBA, owned by entity)
  auto maybe_vb = gxf_entity.get<nvidia::gxf::VideoBuffer>(tensor_name);
  if (maybe_vb) {
    auto* vb = maybe_vb.value().get();
    TensorHeader header = buildTensorHeader(*vb);
    size_t size = computeMemorySpan(header);
    if (size == 0) { return std::nullopt; }
    return BufferDescriptor{header, vb->pointer(), size};
  }

  return std::nullopt;
}

}  // namespace holoscan::ops::ucxx
