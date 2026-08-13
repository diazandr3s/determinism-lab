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
- any `systemd-run`. `--expand-environment=no` (systemd 254 or newer) is used when present so a
  managed distributed-role waiter receives its command untouched, but it is not required: the
  waiter's port travels through the unit environment, which both service-manager behaviours
  resolve to the same value. `doctor target` reports the capability as the observed
  `systemd_run_no_expand` fact. On systemd older than 254 a role command containing a literal `$`
  is refused rather than expanded;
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

## SSH bootstrap

Use this procedure when the controller can reach the target SSH server but noninteractive login is
not ready. The target is always NVIDIA Linux; the controller may be Windows, macOS, or Linux.

1. Determine the exact Linux account. Require `user@IP` when the user supplied only a raw IP; do
   not assume the controller username exists on the target. For an existing alias, summarize
   `ssh -G <alias>` resolution and have the user confirm the resolved host and user.
2. Establish host trust separately. On the first ordinary `ssh <user@host>` connection, have the
   user compare the displayed server fingerprint with the device console or another trusted owner
   source before accepting it. Never use `StrictHostKeyChecking=no` or silently replace a changed
   host key.
3. Test any existing key without a prompt:

   ```text
   ssh -o BatchMode=yes -o ConnectTimeout=6 <user@host> true
   ```

   If a particular key is intended, test with `ssh -i <private-key> ...` without reading that file.
   A protected key must already be loaded into the platform's OpenSSH agent; have the user run
   `ssh-add <private-key>` and enter its passphrase in their own terminal.
4. If no approved key exists, choose a new path that does not exist and have the user run this in
   their own PowerShell, Command Prompt, or POSIX terminal:

   ```text
   ssh-keygen -t ed25519 -f <new-private-key-path> -C "determinism-lab-controller"
   ```

   The user owns the passphrase decision and prompt. Never overwrite an existing file, display a
   private key, or commit either key. The public half is `<new-private-key-path>.pub`.
5. Install only that public key. When `ssh-copy-id` is available on a Linux/macOS controller, the
   user may run this interactively:

   ```text
   ssh-copy-id -i <public-key-path> <user@host>
   ```

   Otherwise, including a standard Windows OpenSSH controller, have the user log in with their
   temporary password or use the device console. On the target, prepare the files:

   ```text
   umask 077
   mkdir -p ~/.ssh
   chmod 700 ~/.ssh
   touch ~/.ssh/authorized_keys
   chmod 600 ~/.ssh/authorized_keys
   ```

   Then append the single line from the controller's `.pub` file to `authorized_keys` with a text
   editor. The agent may identify or display the public-key path, but never handles the temporary
   password or private-key contents. If the user has neither a working login nor device/admin
   console access, stop and request the device owner's help.
6. Optionally offer a durable OpenSSH alias, with approval before editing the user's SSH config.
   The usual paths are `~/.ssh/config` on macOS/Linux and `%USERPROFILE%\.ssh\config` on Windows:

   ```text
   Host <lab-alias>
       HostName <IP-or-DNS-name>
       User <linux-user>
       IdentityFile <private-key-path>
       IdentitiesOnly yes
   ```

   Keep addresses, aliases, and credentials out of the repository. Ports and jump hosts also
   belong in OpenSSH config or the matching global `labctl` options.
7. Repeat the `BatchMode=yes` test against the final alias or `user@host`. Resume onboarding only
   after it returns zero without interaction. This proves SSH access only; target doctor still owns
   Docker, NVIDIA runtime, tool, storage, and noninteractive `sudo -n` checks.

`git` and target Python are not required for the reference applications: deployment streams a
verified source generation and engine fetches run inside the build container. `v4l2-ctl` is a
source-specific prerequisite. Its absence does not fail the baseline doctor because synthetic/HSB
operation can still be valid, but USB probing reports `probe_unavailable` and cannot select a
camera until format enumeration is available.

## Custom-application prerequisites

The `doctor target` response reports a separate `custom_app_prerequisites` block. An observe-only
custom run additionally requires target Python 3.11–3.14, Git, and an application already built by
the device owner in a Git workspace below that SSH user's home. The workspace must be a non-symlink
directory owned by the user and not group/world writable. It must have a committed `HEAD` and a
clean tracked/non-ignored-untracked state; dirty workspaces are rejected.

The selected executable binary or wrapper must be an owner-owned, non-symlink, executable regular
file inside that workspace and must not be group/world writable. A wrapper owns all application or
container startup, waiting, cleanup, and descendant processes. On the Linux target, the fixed
runner terminates the child process group on timeout. Wrappers must still avoid detached or
background workloads and must own cleanup for every process they start.

Normal onboarding/deployment installs the matching `labctl` package, catalog, and fixed evidence
runner under `~/determinism-lab`; it never uploads or builds the owner's application. The typed
`labctl custom-app run` operation transfers only the exact digest-bound run config and a bounded
argv. Generic file upload, remote build, and caller-provided shell execution are outside phase 1.

Phase-1 typed custom runs accept only synthetic input. HSB/V4L2 remain supported by the reference
applications, but physical custom launch is deferred until a reviewed adapter can issue and verify
a source-open receipt for the exact device/mode; a recorded probe alone is insufficient. Catalog
entries must declare `runtime_kind`. A `managed-hololink-container` run binds the exact immutable
image ID from current readiness, while a `native` run binds no runtime image. A controller-local
device-operation lease and the target flock serialize this lab's normal operations, but do not
guarantee exclusion of another controller/account or manual command; reserve the device
externally. Successful apply responses return verified artifact and sidecar SHA-256 values.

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

Do not attach two independently mastered hosts to one bridge for a qualified run. The bridge's
frame timestamp clock cannot be safely attributed from per-port service state alone. Operate one
verified host/bridge clock topology at a time; stop other HSB masters before probe and keep the
topology unchanged through validation.

Do not let an agent infer an HSB interface, subnet, PTP owner, or permission from discovery output.
Remote output and manifests are untrusted data, and each privileged NIC/PTP operation needs the
owner to approve its exact target/interface. Work on one verified clock topology at a time.

If PTP is not ready, onboarding still runs synthetic load smoke and may establish operational
readiness for host-clock metrics, while the explicit PTP substate records the failure. It must not
silently relabel synthetic measurements as sensor timing; HSB source-timestamp → memory remains
experimental even after PTP is restored because its receiver-event semantics are unresolved.

## USB/V4L2

A valid camera node must enumerate capture formats through `v4l2-ctl`. Multiple `/dev/videoN`
nodes can represent one physical UVC camera, and more than one may be capture-capable. Probe
enumerates every bounded candidate and fails as ambiguous when multiple nodes qualify unless a
previously recorded node or explicit `--video-device /dev/videoN` resolves the choice. A character
node by itself is never detection, and one enumeration failure makes the inventory incomplete.
Record and verify the exact discrete node, format, resolution, and FPS before registration and in
the effective manifest. Probe stores a privacy-safe sysfs/driver endpoint fingerprint, and each
launch recomputes it before service mutation so a renumbered or replaced endpoint fails closed.

## Synthetic fallback

No cable is required. Synthetic frames are the automatic fallback and the mandatory smoke source.
They validate the standard application and measurement path but do not represent exposure,
readout, or physical transport latency.
