# Building a RoCE-capable image before the NIC is cabled

Read this only if `roce_receiver: no` on a machine that genuinely has (or will have) an RDMA NIC.

## Why it happens

Two independent gates, both of which ask the same question in a place where it cannot be
answered correctly:

1. **`docker/build.sh`** probes `/sys/class/infiniband/` on the host at image-build time and
   passes the result as `--build-arg IBV_DEVICES`. The Dockerfile installs `libibverbs-dev`,
   `libdoca-sdk-verbs-dev` and friends only `if [ -n "$IBV_DEVICES" ]`. No cabled NIC at build
   time → no RDMA userspace in the image, permanently.

2. **`python/setup.py`** sets `-DHOLOLINK_BUILD_ROCE` by probing `/sys/class/infiniband`
   *inside the docker build*, where that path is never populated no matter what the host has.
   So the flag is effectively hardcoded `OFF` for any containerised build.

Gate 2 is the stricter one: fixing only gate 1 gets you `libibverbs: 2` and still
`roce_receiver: no`. Note that hololink's own `CMakeLists.txt` would get this right — it
defaults the option to `${ibverbs_FOUND}` — and `setup.py` explicitly overrides that.

Both look like upstream bugs: a containerised build cannot detect host RDMA, and there is no
supported way to produce a RoCE-capable image ahead of cabling. Worth reporting upstream rather
than carrying the workaround forever.

## Workaround

`IBV_DEVICES` is only ever tested for emptiness (`if [ -n "$IBV_DEVICES" ]`), never parsed, so
any non-empty value enables the packages. It is also already plumbed end to end: `build.sh` →
`--build-arg` → `ENV` in the prototype image, which the demo build inherits.

**Step 1 — a build script variant that honours a pre-set `IBV_DEVICES`.** Leave the original
`build.sh` untouched:

```bash
cd ~/determinism-lab/external/hololink/docker
cp build.sh build-roce.sh
```

In `build-roce.sh`, change:

```bash
IBV_DEVICES=""
if [ -d /sys/class/infiniband/ ]
```

to:

```bash
IBV_DEVICES="${IBV_DEVICES:-}"
if [ -z "$IBV_DEVICES" ] && [ -d /sys/class/infiniband/ ]
```

**Step 2 — let `IBV_DEVICES` also drive the wheel build.** In
`~/determinism-lab/external/hololink/python/setup.py`, keep a copy of the original, then change:

```python
f"-DHOLOLINK_BUILD_ROCE={'ON' if os.path.isdir('/sys/class/infiniband') and any(os.scandir('/sys/class/infiniband')) else 'OFF'}",
```

to:

```python
f"-DHOLOLINK_BUILD_ROCE={'ON' if os.environ.get('IBV_DEVICES') or (os.path.isdir('/sys/class/infiniband') and any(os.scandir('/sys/class/infiniband'))) else 'OFF'}",
```

The original probe stays as a fallback, so an unset `IBV_DEVICES` behaves exactly as before.

**Step 3 — build.** The value is a flag, not a device list; any non-empty string works.

```bash
cd ~/determinism-lab/external/hololink
IBV_DEVICES="mlx5_0" bash docker/build-roce.sh --igpu     # or --dgpu
```

**Step 4 — verify.** Expect `libibverbs: 2` *and* `roce_receiver: yes`. If you get the first
without the second, gate 2 was not applied.

## Afterwards

The image is now RoCE-**capable**. It does not mean RoCE is in use — selection stays a runtime
decision based on whether an RDMA device is actually present. That separation is deliberate:
cabling the NIC later should be a configuration change, not a rebuild.

Re-run the smoke test after any image rebuild. The image sits under every measurement on that
machine, so compare its numbers against the previous baseline before treating the new image as
the reference. If anything looks off:

```bash
docker tag hololink-demo:2.7.0-backup hololink-demo:2.7.0
```
