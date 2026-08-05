#!/usr/bin/env bash
# Configure the HSB-facing NIC on a devkit (run ON the devkit, or via: ssh <host> 'bash -s' < nic_setup.sh <host>)
# Per hololink user guide: static IP, host route to camera, MTU 4096, ring-rx 4096.
# CAM_IP must match the bridge address registered for this host in the dashboard.
set -eu

# PARAMETERS, not a table of the machines this was written on.
#
# It used to be a case statement over three hostnames, which published them and exited 1 on anybody
# else's devkit. This is the FIRST thing run on a new sensor-bridge host, so failing there means
# failing before the lab has done anything at all.
#
# Nothing here is detectable -- the link has no address yet, which is the point of the script -- so
# these are arguments with the hololink defaults filled in.
#
#   IFACE=<nic> ./nic_setup.sh                 the usual case: name the NIC facing the bridge
#   IFACE=<nic> HOST_IP=... CAM_IP=... ./nic_setup.sh     a bridge on a different subnet
#
# `ip -br link` lists the candidates. The HSB-facing one is the port with the cable to the bridge
# and no other traffic on it.
IFACE="${IFACE:-${1:-}}"
HOST_IP="${HOST_IP:-192.168.0.101/24}"   # this host, on the point-to-point link
CAM_IP="${CAM_IP:-192.168.0.2}"          # the bridge's own address (hololink default)
if [ -z "$IFACE" ]; then
  echo "usage: IFACE=<nic facing the sensor bridge> $0" >&2
  echo "       optionally HOST_IP=<addr/prefix> CAM_IP=<addr>  (default $HOST_IP -> $CAM_IP)" >&2
  echo >&2
  echo "Candidate interfaces on this machine:" >&2
  ip -br link 2>/dev/null | awk '{print "  " $1 "  " $2}' >&2
  exit 1
fi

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
