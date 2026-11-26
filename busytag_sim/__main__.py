"""busytag-sim: a BusyTag serial-protocol simulator with an on-screen device."""
from __future__ import annotations

import argparse
import re
import logging
import threading
from pathlib import Path

from .device import DEFAULT_MAC, Device
from .protocol import Protocol


def main() -> int:
    ap = argparse.ArgumentParser(prog="busytag-sim", description=__doc__)
    ap.add_argument("--port", default="/dev/ttyGS0",
                    help="device side of the serial link (default: %(default)s)")
    ap.add_argument("--storage", type=Path,
                    default=Path.home() / ".local/share/busytag-sim",
                    help="files and settings (default: %(default)s)")
    ap.add_argument("--mac", default=DEFAULT_MAC,
                    help="station MAC, 12 hex digits: AT+GID, and the device name ends in "
                         "its last 6 (default: %(default)s; gadget.sh uses the same)")
    ap.add_argument("--firmware", default="3.0",
                    help="reported firmware; keep >= 2.0 so files go over serial")
    ap.add_argument("--flash-speed", type=float, default=100.0, metavar="KB_PER_S",
                    help="flash write speed in KiB/s; uploads are received no faster "
                         "(default: %(default)s)")
    ap.add_argument("--wis-events", action="store_true",
                    help="send +evn:WIS,1/WIS,0 around upload completion, as BusyTag.Lib "
                         "expects from some firmware; v3.0 does not send them")
    ap.add_argument("--headless", action="store_true", help="no window")
    ap.add_argument("--minimal", action="store_true",
                    help="show only the device front plate (no LED readout, status line or halo)")
    ap.add_argument("--scale", type=int, default=2, metavar="N",
                    help="initial window size: N screen pixels per LCD pixel (default: "
                         "%(default)s); the LCD is always drawn at a whole-number scale")
    ap.add_argument("-v", "--verbose", action="count", default=0)
    args = ap.parse_args()
    if not re.fullmatch(r"[0-9A-Fa-f]{12}", args.mac):
        ap.error("--mac must be 12 hex digits")
    if args.scale < 1:
        ap.error("--scale must be at least 1")
    if args.flash_speed <= 0:
        ap.error("--flash-speed must be positive")

    logging.basicConfig(level=logging.WARNING - 10 * min(args.verbose, 2),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    device = Device(args.storage, args.firmware, args.mac)
    proto = Protocol(device, args.port, flash_speed=args.flash_speed * 1024,
                     wis_events=args.wis_events)
    try:
        proto.lock()
    except (OSError, RuntimeError) as e:
        ap.exit(1, f"busytag-sim: {e}\n")
    stop = threading.Event()
    threading.Thread(target=proto.run, args=(stop,), daemon=True, name="serial").start()
    threading.Thread(target=device.run_led_thread, args=(stop,), daemon=True, name="leds").start()
    threading.Thread(target=device.run_toolbar_task, args=(stop,), daemon=True,
                     name="toolbar").start()

    try:
        if args.headless:
            stop.wait()
            return 0
        from .gui import run
        return run(device, args.port, args.minimal, max(1, args.scale))
    except KeyboardInterrupt:
        return 0
    finally:
        stop.set()


if __name__ == "__main__":
    raise SystemExit(main())
