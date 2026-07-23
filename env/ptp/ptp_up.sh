#!/usr/bin/env bash
# Start ptp4l (host = PTP master toward HSB; FPGA is receiver-only) and phc2sys
# (disciplines the NIC PHC from CLOCK_REALTIME so HSB timestamps share the host clock).
# Run ON the devkit: ./ptp_up.sh   (reads iface from hostname, must match env/hosts.yaml)
set -eu
HOST="${1:-$(hostname)}"
case "$HOST" in
  t7000|zhijinl-igx-thor)  IFACE=enP4p3s0f1np1 ;;
  mini|zhijinl)            IFACE=mgbe0_0 ;;
  *) echo "unknown host: $HOST" >&2; exit 1 ;;
esac

sudo cp "$(dirname "$0")/hsb-ptp.conf" /etc/linuxptp/hsb-ptp.conf

# systemd-run keeps daemons alive across SSH sessions; restart cleanly if already up
sudo systemctl stop hsb-ptp4l.service hsb-phc2sys.service 2>/dev/null || true
sudo systemd-run --unit=hsb-ptp4l --collect /usr/sbin/ptp4l -i "$IFACE" -f /etc/linuxptp/hsb-ptp.conf
sudo systemd-run --unit=hsb-phc2sys --collect /usr/sbin/phc2sys -c "$IFACE" -s CLOCK_REALTIME -O 0 -S 0.0001
sleep 3
systemctl is-active hsb-ptp4l hsb-phc2sys
sudo journalctl -u hsb-ptp4l -n 5 --no-pager | tail -3
