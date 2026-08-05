#!/usr/bin/env bash
# Install PTP as REAL systemd units: survive reboots, restart on failure.
#
# WHY THIS EXISTS
# ---------------
# PTP was previously started with `systemd-run --collect`, which creates TRANSIENT units. Those
# have no Restart policy and do not survive a reboot. On 2026-07-29 that cost a full day:
#
#   - the HSB cable was pulled from the Mini to power-cycle the bridge
#   - the interface reset re-created /dev/ptp5
#   - phc2sys died holding a stale handle: "ioctl PTP_SYS_OFFSET: No such device"
#   - nothing restarted it, and nothing said so
#
# The Mini's NIC clock then free-ran at its crystal's natural +36.65 ppm, reaching 845 ms of error.
# The Mini's ptp4l kept mastering the sensor bridge FROM that free-running clock -- it needs no
# application running, only the daemon. So the bridge stamped every frame from a clock that was
# wrong and getting worse, and the T7000 -- a different machine, perfectly disciplined, untouched --
# reported photon->memory climbing past 685 ms. Five wrong diagnoses came out of that.
#
# A clock-discipline daemon that can die silently and never return is not an acceptable foundation
# for a latency lab. Hence Restart=always and WantedBy=multi-user.target.
#
# THE TOPOLOGY THIS ASSUMES
# -------------------------
# Host is PTP grandmaster toward the bridge; the HSB FPGA is receiver-only. phc2sys copies the host
# system clock into the NIC's PHC, so the bridge's frame timestamps land in the host's own time
# domain and t1 - t0 is a real latency rather than a clock comparison.
#
# WITH TWO HOSTS ON ONE BRIDGE, THIS IS NOT SUFFICIENT ON ITS OWN. Each host masters its own port,
# but the bridge appears to stamp frame metadata from ONE of them for both ports. If the two hosts
# disagree about the time, the other host's photon->memory drifts at exactly their difference. The
# hosts must therefore also be synchronised TO EACH OTHER -- see
# docs/findings/two_masters_one_counter.md.
#
#   ./install_ptp_service.sh          # run ON the devkit
set -eu

# WHICH INTERFACE FACES THE BRIDGE.
#
# Detected, not tabulated. This used to be a case statement listing the hostnames of the three
# machines it was developed on, which meant it published those names and hard-failed on anyone
# else's devkit with "add its HSB-facing interface here" -- an instruction to edit a script you
# have just been told to run.
#
# The bridge sits on a dedicated point-to-point link and answers on 192.168.0.2 by default, so the
# route to it names the interface. That is the same question the script was answering by hand, and
# the kernel already knows the answer.
#
# IFACE=... overrides, for a bridge on a different subnet or a host with an unusual routing table.
HSB_IP="${HSB_IP:-192.168.0.2}"
IFACE="${IFACE:-$(ip -o route get "$HSB_IP" 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')}"
if [ -z "${IFACE:-}" ]; then
  echo "could not work out which interface faces the sensor bridge at $HSB_IP." >&2
  echo "Is the cable in and the link configured? Check with:  ip -br addr" >&2
  echo "Then re-run as:  IFACE=<interface> $0        (or HSB_IP=<addr> $0)" >&2
  exit 1
fi
echo "sensor bridge at $HSB_IP is reachable via $IFACE"

CONF=/etc/linuxptp/hsb-ptp.conf
sudo mkdir -p /etc/linuxptp
sudo tee "$CONF" >/dev/null <<'CONFEOF'
# NVIDIA Holoscan sensor bridge: PTP over L2 at a 1/2 second interval.
[global]
logSyncInterval -1
logMinDelayReqInterval -1
network_transport L2
CONFEOF

sudo tee /etc/systemd/system/hsb-ptp4l.service >/dev/null <<UNITEOF
[Unit]
Description=PTP grandmaster toward the Holoscan sensor bridge (${IFACE})
# The interface must exist. Pulling the HSB cable re-creates it, which is exactly the event that
# killed the old transient unit.
Wants=network.target
After=network.target

[Service]
Type=simple
ExecStart=/usr/sbin/ptp4l -i ${IFACE} -f ${CONF}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNITEOF

sudo tee /etc/systemd/system/hsb-phc2sys.service >/dev/null <<UNITEOF
[Unit]
Description=Discipline the ${IFACE} PHC from CLOCK_REALTIME (keeps HSB stamps in the host domain)
Wants=hsb-ptp4l.service
After=hsb-ptp4l.service

[Service]
Type=simple
# -O 0: PHC and CLOCK_REALTIME share an epoch here, so no UTC offset.
# -S 0.0001: step rather than slew past 100 us, so a large accumulated error is corrected in one
# go instead of taking hours -- 845 ms of slew is not a recovery, it is an outage.
ExecStart=/usr/sbin/phc2sys -c ${IFACE} -s CLOCK_REALTIME -O 0 -S 0.0001
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNITEOF

sudo systemctl daemon-reload
# Stop any transient predecessors of the same name before enabling the real ones.
sudo systemctl stop hsb-ptp4l.service hsb-phc2sys.service 2>/dev/null || true
sudo systemctl reset-failed hsb-ptp4l.service hsb-phc2sys.service 2>/dev/null || true
sudo systemctl enable --now hsb-ptp4l.service hsb-phc2sys.service

sleep 8
echo "--- state ---"
systemctl is-enabled hsb-ptp4l hsb-phc2sys
systemctl is-active hsb-ptp4l hsb-phc2sys
echo "--- phc2sys (want 's2' and a small offset) ---"
sudo journalctl -u hsb-phc2sys -n 3 --no-pager -o cat
