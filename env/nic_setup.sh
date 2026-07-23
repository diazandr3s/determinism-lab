#!/usr/bin/env bash
# Configure the HSB-facing NIC on a devkit (run ON the devkit, or via: ssh <host> 'bash -s' < nic_setup.sh <host>)
# Per hololink user guide: static IP, host route to camera, MTU 4096, ring-rx 4096.
# Values must match env/hosts.yaml.
set -eu

HOST="${1:-$(hostname)}"
case "$HOST" in
  t7000|zhijinl-igx-thor)  IFACE=enP4p3s0f1np1; HOST_IP=192.168.0.101/24; CAM_IP=192.168.0.3 ;;
  mini|zhijinl)            IFACE=mgbe0_0;       HOST_IP=192.168.0.102/24; CAM_IP=192.168.0.2 ;;
  spark|spark-648b)        echo "spark: no HSB link until Config 2 rewire"; exit 0 ;;
  *) echo "unknown host: $HOST" >&2; exit 1 ;;
esac

CON="hololink-$IFACE"
if ! nmcli -t -f NAME con show | grep -qx "$CON"; then
  sudo nmcli con add con-name "$CON" ifname "$IFACE" type ethernet ip4 "$HOST_IP"
fi
sudo nmcli con modify "$CON" ipv4.method manual ipv4.addresses "$HOST_IP"
sudo nmcli con modify "$CON" +ipv4.routes "$CAM_IP/32"
sudo nmcli con modify "$CON" 802-3-ethernet.mtu 4096
# ring-rx 4096 improves burst tolerance; not all NICs support it (MGBE may not) — warn, don't fail
sudo nmcli con modify "$CON" ethtool.ring-rx 4096 || echo "WARN: ring-rx 4096 not supported on $IFACE"
sudo nmcli con up "$CON"

echo "--- $HOST: $IFACE configured ---"
ip -4 addr show "$IFACE" | grep inet
ip route | grep "$CAM_IP" || true
ethtool -g "$IFACE" 2>/dev/null | grep -A4 "Current hardware" || true
ping -c 3 -W 2 "${CAM_IP%%/*}" && echo "HSB camera ${CAM_IP} REACHABLE" || echo "HSB camera ${CAM_IP} NOT reachable (check link/camera power)"
