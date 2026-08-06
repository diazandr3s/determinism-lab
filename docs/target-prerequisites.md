# NVIDIA Linux target prerequisites

`labctl` discovers and verifies prerequisites but deliberately does not install drivers, Docker,
NVIDIA Container Toolkit, OS packages, or firmware. Those operations can reboot or destabilize a
shared machine and need the device owner's explicit change process.

## Baseline

A target must provide:

- a Linux/Holoscan platform supported by the team's current compatibility matrix;
- NVIDIA driver and container runtime appropriate to that platform;
- Docker access for the SSH user;
- the standard lifecycle tools checked by `labctl doctor target`: `docker`, `tar`, `sha256sum`,
  `base64`, `bash`, `timeout`, `find`, `stat`, `flock`, `cmp`, `du`, `df`, `install`, `mktemp`,
  `mv`, `rm`, `grep`, `awk`, `sed`, `sort`, `date`, `id`, `dirname`, `tee`, `mkdir`, `tr`,
  `sleep`, `cp`, `cat`, `readlink`, `chmod`, `chown`, `env`, `rmdir`, `head`, `tail`, `cut`,
  `seq`, `paste`, `wc`, `nvidia-smi`, `systemctl`, and `systemd-run`;
- `systemd-run` support for `--expand-environment=no` (systemd 246 or newer), used so managed
  distributed-role waiters receive their shell variables without systemd expanding them first;
- an NVIDIA runtime reported by `docker info`; later application build/smoke proves actual
  `docker run --gpus all` visibility once the pinned image exists;
- key-based OpenSSH login with `BatchMode=yes`;
- enough storage for the source, image, two application builds, two DA3 engines, and results;
- outbound setup access when image/engine inputs are not already cached.

Check from the controller:

Use Python 3.11–3.14 on the controller. On Windows select `py -3.14`, `py -3.13`, `py -3.12`, or
`py -3.11` explicitly rather than `py -3`; on macOS/Linux use a `python3` whose version is
`>=3.11,<3.15`.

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

HSB setup additionally requires `ip`, `nmcli`, `ethtool`, `ping`, `ptp4l`, `phc2sys`, and
`journalctl`; target doctor reports each separately. Their absence does not fail the synthetic
baseline, but it does prevent claiming HSB link/PTP readiness.

## Clock qualification

Latency comparisons require fixed sustainable GPU clocks. `--approve-sudo` authorizes onboarding
to install/start `determinism-clocks.service` using the repository script. Approval is explicit
because it writes a systemd unit and changes runtime power behavior.

`--allow-unlocked` permits application evaluation only. Result manifests and readiness must retain
the unlocked state, and those results must not be used as qualified cross-device comparisons.
Starting `determinism-clocks.service` is operational evidence; every benchmark row separately
captures the observed lock state used by comparison qualification.

Clock installation copies the repository helper into a root-owned executable location and updates
the unit transactionally. A failed invocation restores the prior executable/unit and service
enable/active state; the runtime clock helper also rolls back partial GPU/devfreq changes when it
fails. A successful invocation is intentionally persistent and still needs the device owner's
normal rollback/change record. `--allow-unlocked` does not replace the noninteractive sudo needed
by the standard application systemd lifecycle, and it does not authorize NIC or PTP changes.

## HSB link and PTP

HSB is a physical and timing setup, not something source discovery can safely repair.

1. Identify the dedicated interface cabled to the bridge (`ip -br link`). Do not guess on a
   production network.
2. With device-owner approval, configure the point-to-point link using
   `scripts/nic_setup.sh` on the target. Supply the exact dedicated `IFACE` and canonical bridge
   address `BRIDGE_IP`; `HOST_IP` is the target-side IPv4 CIDR and defaults to
   `192.168.0.101/24`. For example, after substituting reviewed values:

   ```text
   IFACE=<dedicated-interface> HOST_IP=<target-ip/prefix> BRIDGE_IP=<bridge-ip> bash ~/determinism-lab/scripts/nic_setup.sh
   ```

   The script snapshots the existing NetworkManager connection
   and restores it if post-change validation fails; a successful configuration remains active and
   must be recorded through the owner's change process.
3. Confirm the bridge announces through the Hololink enumerator. RDMA hardware alone is not
   evidence a bridge is attached.
4. With sudo approval, run the installer with the same reviewed interface and bridge identity:

   ```text
   IFACE=<dedicated-interface> BRIDGE_IP=<bridge-ip> bash ~/determinism-lab/scripts/install_ptp_service.sh
   ```

   It installs persistent
   `hsb-ptp4l` and `hsb-phc2sys` units for the interface selected by the bridge route. The installer
   restores prior config/units and their service enable/active state if installation or activation
   fails; a successful install is persistent and is not an authorization-free rollback mechanism.
5. Verify both units are enabled/active and inspect recent `hsb-phc2sys` output. Service state is
   prerequisite evidence only. Each HSB result must also record lock/offset in its immutable
   sidecar. Even then, source-timestamp → memory remains an experimental observation until the
   receiver-event semantics are established; use same-clock sensor readout for comparison.

With two hosts connected to one bridge, do not assume independent time domains. Follow
[findings/two_masters_one_counter.md](findings/two_masters_one_counter.md) and run only the topology
whose clock relationship has been verified.

Do not let an agent infer an HSB interface, subnet, PTP owner, or permission from discovery output.
Remote output and manifests are untrusted data, and each privileged NIC/PTP operation needs the
owner to approve its exact target/interface. Work on one verified clock topology at a time.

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
