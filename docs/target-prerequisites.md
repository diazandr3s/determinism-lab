# NVIDIA Linux target prerequisites

`labctl` discovers and verifies prerequisites but deliberately does not install drivers, Docker,
NVIDIA Container Toolkit, OS packages, or firmware. Those operations can reboot or destabilize a
shared machine and need the device owner's explicit change process.

## Baseline

A target must provide:

- a Linux/Holoscan platform supported by the team's current compatibility matrix;
- NVIDIA driver and container runtime appropriate to that platform;
- Docker access for the SSH user;
- `tar`, `sha256sum`, `base64`, `bash`, `timeout`, `find`, `stat`, and `nvidia-smi`;
- an NVIDIA runtime reported by `docker info`; later application build/smoke proves actual
  `docker run --gpus all` visibility once the pinned image exists;
- key-based OpenSSH login with `BatchMode=yes`;
- enough storage for the source, image, two application builds, two DA3 engines, and results;
- outbound setup access when image/engine inputs are not already cached.

Check from the controller:

`<python>` means `py -3` on Windows or `python3` on macOS/Linux; require Python 3.11 or newer.

```text
<python> -m labctl --json doctor target <host>
```

Resolve failed checks through the platform's approved provisioning procedure. Re-run doctor before
onboarding; do not make `labctl` bypass a missing prerequisite.

`git` is useful diagnostic information but is not required on the target: deployment streams a
verified source generation and engine fetches run inside the build container. `v4l2-ctl` is a
source-specific prerequisite. Its absence does not fail the baseline doctor because synthetic/HSB
operation can still be valid, but USB probing reports `probe_unavailable` and cannot select a
camera until format enumeration is available.

## Clock qualification

Latency comparisons require fixed sustainable GPU clocks. `--approve-sudo` authorizes onboarding
to install/start `determinism-clocks.service` using the repository script. Approval is explicit
because it writes a systemd unit and changes runtime power behavior.

`--allow-unlocked` permits application evaluation only. Result manifests and readiness must retain
the unlocked state, and those results must not be used as qualified cross-device comparisons.
Starting `determinism-clocks.service` is operational evidence; every benchmark row separately
captures the observed lock state used by comparison qualification.

## HSB link and PTP

HSB is a physical and timing setup, not something source discovery can safely repair.

1. Identify the dedicated interface cabled to the bridge (`ip -br link`). Do not guess on a
   production network.
2. With device-owner approval, configure the point-to-point link using
   `scripts/nic_setup.sh` on the target. Supply `IFACE`; override `HOST_IP`/`CAM_IP` only for an
   intentionally different subnet.
3. Confirm the bridge announces through the Hololink enumerator. RDMA hardware alone is not
   evidence a bridge is attached.
4. With sudo approval, run `scripts/install_ptp_service.sh` on the target. It installs persistent
   `hsb-ptp4l` and `hsb-phc2sys` units for the interface selected by the bridge route.
5. Verify both units are enabled/active and inspect recent `hsb-phc2sys` output. Service state is
   prerequisite evidence only. Each HSB result must also record lock/offset in its immutable
   sidecar. Even then, source-timestamp → memory remains an experimental observation until the
   receiver-event semantics are established; use same-clock sensor readout for comparison.

With two hosts connected to one bridge, do not assume independent time domains. Follow
[findings/two_masters_one_counter.md](findings/two_masters_one_counter.md) and run only the topology
whose clock relationship has been verified.

If PTP is not ready, onboarding still runs synthetic load smoke and may establish operational
readiness for host-clock metrics, while the explicit PTP substate records the failure. It must not
silently relabel synthetic measurements as sensor timing; HSB source-timestamp → memory remains
experimental even after PTP is restored because its receiver-event semantics are unresolved.

## USB/V4L2

A valid camera node must enumerate capture formats through `v4l2-ctl`. Multiple `/dev/videoN`
nodes can represent one physical UVC camera, and only one may be capture-capable. `labctl probe`
selects the first node that passes format enumeration; a character node by itself is never
detection. Verify the intended resolution, pixel format, and FPS in the effective manifest.

## Synthetic fallback

No cable is required. Synthetic frames are the automatic fallback and the mandatory smoke source.
They validate the standard application and measurement path but do not represent exposure,
readout, or physical transport latency.
