# HSB: two cameras, two cables, and what actually fits

Measured on the T7000 against the bench bridge, 2026-08-05, plus NVIDIA's own documentation.

## The bandwidth question, settled

Read from the NIC's hardware RDMA counter (`rx_vport_rdma_unicast_bytes` via `ethtool -S`) over a
10 s window with the pipeline live at a confirmed 60.3 fps:

| camera mode | theory | **measured** | two of them |
|---|---|---|---|
| 4K, 3840×2160 RAW10 @60 | 4.98 Gb/s | **5.28 Gb/s** | **10.6 Gb/s — does NOT fit a 10 GbE link** |
| 1080p, 1920×1080 RAW10 @60 | 1.24 Gb/s | **1.32 Gb/s** | 2.6 Gb/s — fits easily |

Measured/theory agrees within 6%, and the ratio between the modes is 4.00× — exactly the pixel
ratio. This matches NVIDIA's statement directly: *"The 10Gbps network port on HSB doesn't have the
bandwidth to support two 4K 60FPS video streams, so support is limited to cameras in 1080p mode."*

**Counter caveat.** Do not measure this with `/sys/class/net/<if>/statistics/rx_bytes` — RoCE
writes straight into GPU memory and bypasses the kernel stack, so that counter reads **zero** while
5 Gb/s is flowing. `rx_bytes_phy` also under-reports here (1.27 Gb/s against the RDMA counter's
5.28). The RDMA counter is the one that matches both theory and the mode ratio.

## The configuration matrix

| cables | cameras | mode | on the wire | fits? | supported by |
|---|---|---|---|---|---|
| 1 | 1 | 4K @60 | 5.3 Gb/s | yes | **this lab today** |
| 1 | 1 | 1080p @60 | 1.3 Gb/s | yes | this lab today |
| 1 | 2 (stereo) | 4K @60 | 10.6 Gb/s | **NO** | nothing — over the link |
| 1 | 2 (stereo) | 1080p @60 | 2.6 Gb/s | yes | `linux_single_network_stereo_imx274_player` |
| 2 | 2 (stereo) | 4K @60 | 5.3 Gb/s per link | yes | **the reason for the second cable** |
| 2 | 2 (stereo) | 1080p @60 | 1.3 Gb/s per link | yes | works, but one cable would do |
| 2 | 1 | any | one link idle | — | no benefit |
| 2, to **two hosts** | 1 each | any | — | yes | the old bench setup — **and a PTP hazard**, see `ptp_two_hosts_one_bridge.md` |

The last row is the one that cost days: two hosts on one bridge share a single PTP domain, BMCA
elects one grandmaster, and the other host measures its arrival times against a clock it does not
control. Both cables into **one** host, which is the current cabling, does not have that problem.

## How stereo is actually configured

From `linux_single_network_stereo_imx274_player.cpp`. Note that everything comes from **one**
enumeration and **one** address — the second camera is selected on a *copy of the metadata*, not by
finding a second bridge:

```cpp
auto meta = Enumerator::find_channel(hololink_ip);      // ONE enumeration
for (int i : {0, 1}) {
    Metadata m(meta);
    DataChannel::use_sensor(m, i);                      // <- selects the sensor
    channels.push_back(make_shared<DataChannel>(m));
    cameras.push_back(make_shared<NativeImx274Sensor>(*channels[i],
                                                      /*expander_configuration=*/ i));
}
hololink->write_uint32(0x8, 0x0);   // stereo off while clocking
cameras[0]->setup_clock();          // ONE camera clocks both
hololink->write_uint32(0x8, 0x3);   // <- enables stereo
// then one receiver operator per channel, distinct tensor names
```

Four things that are easy to get wrong:

- `use_sensor(metadata, N)` is the mechanism. Not a second `find_channel`, not a second IP.
- `expander_configuration` **is the sensor index**: 0 and 1. This bench's registry holds 0, so
  every measurement this lab has ever taken came from the *first* camera.
- **Clock setup happens once**, from camera 0 — not per camera.
- Register `0x8` is an explicit stereo enable. Until it is written, the second sensor stays dark
  no matter what is cabled.

## Why the second camera did not "just work"

Nothing is broken. Three independent reasons, none of them a hardware or hololink defect:

1. **Our app asks for one camera.** One `find_channel`, one `DataChannel`, one sensor. There is no
   code path that builds a second. A missing feature, not a bug.
2. **Stereo needs the `0x8` enable.** Cabling cannot do that.
3. **The newly cabled NIC has no IP.** Link up at 10 Gb/s, invisible at layer 3, so it cannot even
   carry the enumeration broadcast.

## Gap found while measuring

**Neither `run_app.sh` nor the dashboard can select the camera mode.** `--camera-mode` exists on the
app and defaults to 0 (4K); nothing above it passes the flag, so 1080p is unreachable except by
appending the flag by hand.

That matters more than it looks: **1080p is the mode single-cable stereo requires.** Anyone
following the supported single-network stereo path would have no way to get there from the
launcher or the UI.
