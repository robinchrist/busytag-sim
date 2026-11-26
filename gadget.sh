#!/bin/sh
# Create a virtual USB CDC-ACM device with the BusyTag VID/PID via dummy_hcd + configfs.
# The host side appears as /dev/ttyACMn (found by BusyTag.Lib discovery); the simulator
# talks to the device side, /dev/ttyGS0.
#
# Usage (as root): gadget.sh up [user] | down | unplug | plug | status
# The USB serial number is the device's station MAC, as on the real device; set
# BUSYTAG_MAC to match the simulator's --mac (both default to D4F98D5100A1).
set -eu

G=/sys/kernel/config/usb_gadget/busytag-sim
VID=0x303a
PID=0x81df
MAC=${BUSYTAG_MAC:-D4F98D5100A1}

udc() { ls /sys/class/udc | grep '^dummy_udc' | head -n1; }

up() {
    owner=${1:-${SUDO_USER:-}}
    # Full speed: 64-byte bulk packets, like the ESP32-S3's USB OTG.
    if ! lsmod | grep -q '^dummy_hcd'; then
        modprobe dummy_hcd is_high_speed=0 is_super_speed=0 num=1
    fi
    modprobe libcomposite
    modprobe usb_f_acm
    mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config

    if [ -d "$G" ]; then
        echo "gadget already exists; run '$0 down' first" >&2
        exit 1
    fi

    mkdir "$G"
    echo $VID > "$G/idVendor"
    echo $PID > "$G/idProduct"
    echo 0x0200 > "$G/bcdUSB"
    echo 0x0300 > "$G/bcdDevice"
    mkdir "$G/strings/0x409"
    echo "SIA BUSY TAG" > "$G/strings/0x409/manufacturer"
    echo "BUSY TAG" > "$G/strings/0x409/product"
    echo "$MAC" > "$G/strings/0x409/serialnumber"
    mkdir "$G/configs/c.1"
    mkdir "$G/configs/c.1/strings/0x409"
    echo "CDC" > "$G/configs/c.1/strings/0x409/configuration"
    echo 100 > "$G/configs/c.1/MaxPower"
    mkdir "$G/functions/acm.usb0"
    ln -s "$G/functions/acm.usb0" "$G/configs/c.1/"
    udc > "$G/UDC"

    # The device-side tty belongs to root; hand it to the user running the simulator.
    port=$(cat "$G/functions/acm.usb0/port_num")
    i=0
    while [ ! -e "/dev/ttyGS$port" ] && [ $i -lt 50 ]; do i=$((i+1)); sleep 0.1; done
    if [ -n "$owner" ]; then chown "$owner" "/dev/ttyGS$port"; fi
    wait_host
    status
}

down() {
    [ -d "$G" ] || { echo "no gadget"; return 0; }
    echo "" > "$G/UDC" 2>/dev/null || true
    rm -f "$G/configs/c.1/acm.usb0"
    rmdir "$G/configs/c.1/strings/0x409" "$G/configs/c.1" \
          "$G/functions/acm.usb0" "$G/strings/0x409" "$G"
    echo "gadget removed"
}

host_ports() {
    for t in /sys/class/tty/ttyACM*; do
        [ -e "$t" ] || continue
        d=$(readlink -f "$t")
        while [ "$d" != / ] && [ ! -e "$d/idVendor" ]; do d=$(dirname "$d"); done
        [ "$(cat "$d/idVendor" 2>/dev/null)" = "${VID#0x}" ] && \
        [ "$(cat "$d/idProduct")" = "${PID#0x}" ] && echo "/dev/$(basename "$t")"
    done
    return 0
}

# Enumeration on the host side lags binding the UDC; wait for the ttyACM to appear.
wait_host() {
    i=0
    while [ -z "$(host_ports)" ] && [ $i -lt 50 ]; do i=$((i+1)); sleep 0.1; done
}

status() {
    [ -d "$G" ] || { echo "no gadget"; return 0; }
    bound=$(cat "$G/UDC")
    echo "device side: /dev/ttyGS$(cat "$G/functions/acm.usb0/port_num")"
    echo "UDC: ${bound:-<unplugged>}"
    for p in $(host_ports); do echo "host side: $p"; done
    return 0
}

case "${1:-}" in
    up)     up "${2:-}" ;;
    down)   down ;;
    unplug) echo "" > "$G/UDC"; echo "unplugged" ;;
    plug)   udc > "$G/UDC"; wait_host; status ;;
    status) status ;;
    *) echo "usage: $0 up [user] | down | unplug | plug | status" >&2; exit 2 ;;
esac
