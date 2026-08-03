# The synthetic UDP transport collapses at 1080p60, and it is the host's socket buffer

Measured on the T7000, 2026-08-03.

## What was seen

`--source sim --sim-transport udp` at 1920×1080 RGBA @60 completed **127 frames in 187 seconds**
while the generator sent 11 232 — a 1.1% completion rate. Every other transport on the same
machine, same frame, same rate, ran clean:

| transport | result | photon→memory p50 / p99 / std (ms) |
|---|---|---|
| `memory` | 3000/3000 | 0.076 / 0.134 / 0.015 |
| `pcie`   | 3000/3000 | 2.331 / 4.099 / 0.571 |
| `tcp`    | 3000/3000 | 10.520 / 12.500 / 0.773 |
| `udp`    | **127 of 11232** | (not usable) |

## What it is not

**Not a bug in the reassembly loop.** The same transport at 640×480 completed 900/900. The logic
that collects a frame's datagrams is fine; it is being handed a stream it cannot keep up with.

**Not "UDP is slow".** That reading is the trap here, and it is what the numbers look like if you
stop at the completion rate. TCP moves the identical payload at the identical rate on the same
machine with no losses at all, because TCP has flow control and UDP does not: the sender simply
keeps writing and the kernel drops whatever will not fit.

## What it is

The receive socket asks for a 16 MB buffer:

```cpp
const int rcvbuf = 16 * 1024 * 1024;
::setsockopt(recv_fd_, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));
```

`setsockopt` **succeeds** and the kernel silently clamps to `net.core.rmem_max`, which on this host
is **212 992 bytes** — 80× less than asked for. Nothing checked, so nothing said so.

The arithmetic that follows is decisive. A 1080p RGBA frame is 8 294 400 bytes; at the default
8 KB chunk that is **1013 datagrams**, and a 208 KB buffer holds about **25** of them. The receiver
is not sitting in `recv()` the whole time — between calls it does an H2D copy and hands the frame
downstream — so during every one of those gaps the buffer overruns. A frame needs all 1013 pieces
to complete; losing any one restarts assembly. At that ratio, completing a frame at all is the
accident, which is exactly the 1% that was measured.

The comment sitting directly above that `setsockopt` had already predicted the failure:

> *Without a large receive buffer the kernel drops the tail of every frame under load, and the
> source would report a loss rate that is an artefact of this operator rather than of the
> transport.*

It was right. The only thing missing was a check that the request had been honoured.

## Fixed

The operator now reads the buffer back with `getsockopt` and says so when it was capped, naming the
sysctl — the same thing hololink's `LinuxReceiverOp` does, deliberately worded the same:

```
synthetic capture: UDP receive buffer is 212992 B, not the 16777216 B requested -- capped by
net.core.rmem_max. Frames will be lost and the measured loss rate will be an artefact of this
host, not of the transport.
synthetic capture: raise it with "echo 16777216 | sudo tee /proc/sys/net/core/rmem_max", or use a
larger --sim-chunk so a frame is fewer datagrams.
```

This does not make UDP work. It makes the reason visible instead of leaving a misconfigured host
looking like a slow protocol.

## Still open

Raising `rmem_max` is a **host sysctl change and has not been made** — it needs sudo on a bench
machine and is somebody's decision, not a script's.

A larger chunk helps but does not rescue it: `--sim-chunk 65507` cuts a frame to 127 datagrams
(8× fewer) and reached ~1080 frames before decaying to ~0.1 fps. So the buffer is the first wall,
not the only one — 1080p RGBA at 60 fps is **500 MB/s**, and sustaining that through loopback UDP
with a single-threaded receiver may not be reachable on this machine at any buffer size.

**So: compare the four transports at a payload where all four complete.** 640×480 works today. A
row where one transport lost 99% of its frames is not a slower measurement of the same thing, it
is a different experiment, and putting it in a table next to the others invites exactly the wrong
conclusion.
