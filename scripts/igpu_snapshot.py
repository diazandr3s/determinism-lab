"""Capture frames from the HSB camera on a chosen CUDA device and save one as PPM.

Visual evidence for GPU targets that cannot present to a display
(e.g. Thor iGPU on the T7000, where the monitor is driven by the dGPU).
Pipeline mirrors imx274_player.py with HolovizOp replaced by a snapshot sink.

Run inside the hololink-demo container:
  CUDA_VISIBLE_DEVICES=1 python3 igpu_snapshot.py --hololink 192.168.0.3 \
      --ibv-name roceP4p3s0f1 --expander-configuration 1 --pattern 11 --out /tmp/igpu.ppm
"""

import argparse
import ctypes
import logging

import cuda.bindings.driver as cuda
import cupy as cp
import holoscan

import hololink as hololink_module


class SnapshotSinkOp(holoscan.core.Operator):
    def __init__(self, *args, out_path, frame_target, **kwargs):
        self._out_path = out_path
        self._frame_target = frame_target
        self._count = 0
        super().__init__(*args, **kwargs)

    def setup(self, spec):
        spec.input("input")

    def compute(self, op_input, op_output, context):
        tensors = op_input.receive("input")
        self._count += 1
        if self._count != self._frame_target:
            return
        name, tensor = next(iter(tensors.items()))
        rgba = cp.from_dlpack(tensor)
        host = cp.asnumpy(rgba)
        logging.info(f"snapshot: tensor '{name}' shape={host.shape} dtype={host.dtype}")
        if host.ndim == 3 and host.shape[2] >= 3:
            rgb = host[:, :, :3]
        else:
            raise RuntimeError(f"unexpected tensor shape {host.shape}")
        if rgb.dtype.name != "uint8":
            maxv = max(int(rgb.max()), 1)
            rgb = (rgb.astype("float32") / maxv * 255).astype("uint8")
        h, w, _ = rgb.shape
        with open(self._out_path, "wb") as f:
            f.write(f"P6\n{w} {h}\n255\n".encode())
            f.write(rgb.tobytes())
        logging.info(f"snapshot written to {self._out_path} ({w}x{h})")


class SnapshotApplication(holoscan.core.Application):
    def __init__(self, cu_context, cu_device_ordinal, hololink_channel, ibv_name, camera, camera_mode, out_path, frames):
        super().__init__()
        self._cu_context = cu_context
        self._cu_device_ordinal = cu_device_ordinal
        self._hololink_channel = hololink_channel
        self._ibv_name = ibv_name
        self._camera = camera
        self._camera_mode = camera_mode
        self._out_path = out_path
        self._frames = frames

    def compose(self):
        self._camera.set_mode(self._camera_mode)

        csi_to_bayer_pool = holoscan.resources.BlockMemoryPool(
            self,
            name="pool",
            storage_type=1,
            block_size=self._camera._width * ctypes.sizeof(ctypes.c_uint16) * self._camera._height,
            num_blocks=2,
        )
        csi_to_bayer_operator = hololink_module.operators.CsiToBayerOp(
            self,
            name="csi_to_bayer",
            allocator=csi_to_bayer_pool,
            cuda_device_ordinal=self._cu_device_ordinal,
        )
        self._camera.configure_converter(csi_to_bayer_operator)

        frame_size = csi_to_bayer_operator.get_csi_length()
        receiver_operator = hololink_module.operators.RoceReceiverOp(
            self,
            holoscan.conditions.CountCondition(self, count=self._frames),
            name="receiver",
            frame_size=frame_size,
            frame_context=self._cu_context,
            ibv_name=self._ibv_name,
            ibv_port=1,
            hololink_channel=self._hololink_channel,
            device=self._camera,
        )

        pixel_format = self._camera.pixel_format()
        bayer_format = self._camera.bayer_format()
        image_processor_operator = hololink_module.operators.ImageProcessorOp(
            self,
            name="image_processor",
            optical_black=50,
            bayer_format=bayer_format.value,
            pixel_format=pixel_format.value,
            cuda_device_ordinal=self._cu_device_ordinal,
        )

        demosaic_pool = holoscan.resources.BlockMemoryPool(
            self,
            name="demosaic_pool",
            storage_type=1,
            block_size=self._camera._width * self._camera._height * ctypes.sizeof(ctypes.c_uint16) * 4,
            num_blocks=2,
        )
        demosaic = holoscan.operators.BayerDemosaicOp(
            self,
            name="demosaic",
            pool=demosaic_pool,
            generate_alpha=True,
            alpha_value=65535,
            bayer_grid_pos=bayer_format.value,
            interpolation_mode=0,
        )

        sink = SnapshotSinkOp(self, name="sink", out_path=self._out_path, frame_target=min(self._frames // 2, self._frames - 1) or 1)

        self.add_flow(receiver_operator, csi_to_bayer_operator, {("output", "input")})
        self.add_flow(csi_to_bayer_operator, image_processor_operator, {("output", "input")})
        self.add_flow(image_processor_operator, demosaic, {("output", "receiver")})
        self.add_flow(demosaic, sink, {("transmitter", "input")})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hololink", required=True,
                        help="announced/registered HSB IPv4 address (no bench default)")
    parser.add_argument("--ibv-name", default="roceP4p3s0f1")
    parser.add_argument("--expander-configuration", type=int, required=True,
                        choices=range(8), help="announced camera index 0..7")
    parser.add_argument("--pattern", type=int, default=None)
    parser.add_argument("--camera-mode", type=int, default=0)
    parser.add_argument("--out", default="/tmp/igpu.ppm")
    parser.add_argument("--frames", type=int, default=60)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    (cu_result,) = cuda.cuInit(0)
    assert cu_result == cuda.CUresult.CUDA_SUCCESS
    cu_device_ordinal = 0
    cu_result, cu_device = cuda.cuDeviceGet(cu_device_ordinal)
    assert cu_result == cuda.CUresult.CUDA_SUCCESS
    cu_result, cu_context = cuda.cuDevicePrimaryCtxRetain(cu_device)
    assert cu_result == cuda.CUresult.CUDA_SUCCESS

    channel_metadata = hololink_module.Enumerator.find_channel(
        channel_ip=args.hololink, timeout=hololink_module.Timeout(10)
    )
    hololink_channel = hololink_module.DataChannel(channel_metadata)
    camera = hololink_module.sensors.imx274.dual_imx274.Imx274Cam(
        hololink_channel, expander_configuration=args.expander_configuration
    )
    camera_mode = hololink_module.sensors.imx274.imx274_mode.Imx274_Mode(args.camera_mode)

    application = SnapshotApplication(
        cu_context, cu_device_ordinal, hololink_channel, args.ibv_name, camera, camera_mode, args.out, args.frames
    )

    hololink = hololink_channel.hololink()
    hololink.start()
    try:
        hololink.reset()
        camera.setup_clock()
        camera.configure(camera_mode)
        camera.set_digital_gain_reg(0x4)
        if args.pattern is not None:
            camera.test_pattern(args.pattern)
        application.run()
    finally:
        hololink.stop()

    (cu_result,) = cuda.cuDevicePrimaryCtxRelease(cu_device)
    assert cu_result == cuda.CUresult.CUDA_SUCCESS


if __name__ == "__main__":
    main()
