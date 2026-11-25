"""busytag-sim: a BusyTag serial-protocol simulator with an on-screen device."""
from __future__ import annotations

import argparse
import logging
import threading
from pathlib import Path

from .device import Device
from .protocol import Protocol


def main() -> int:
    ap = argparse.ArgumentParser(prog="busytag-sim", description=__doc__)
    ap.add_argument("--port", default="/dev/ttyGS0",
                    help="device side of the serial link (default: %(default)s)")
    ap.add_argument("--storage", type=Path,
                    default=Path.home() / ".local/share/busytag-sim",
                    help="files and settings (default: %(default)s)")
    ap.add_argument("--name", default="busytag-5100A1", help="device name (must start with busytag-)")
    ap.add_argument("--firmware", default="3.0",
                    help="reported firmware; keep >= 2.0 so files go over serial")
    ap.add_argument("--time-unit-ms", type=float, default=10.0,
                    help="pattern speed/delay unit in ms (a guess; default: %(default)s)")
    ap.add_argument("--flash-speed", type=float, default=100.0, metavar="KB_PER_S",
                    help="flash write speed in KiB/s; the device is busy for "
                         "size/speed after each upload (default: %(default)s)")
    ap.add_argument("--headless", action="store_true", help="no window")
    ap.add_argument("--minimal", action="store_true",
                    help="show only the device front plate (no LED readout, status line or halo)")
    ap.add_argument("-v", "--verbose", action="count", default=0)
    args = ap.parse_args()
    if args.flash_speed <= 0:
        ap.error("--flash-speed must be positive")

    logging.basicConfig(level=logging.WARNING - 10 * min(args.verbose, 2),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    device = Device(args.storage, args.name, args.firmware, args.time_unit_ms)
    proto = Protocol(device, args.port, flash_speed=args.flash_speed * 1024)
    try:
        proto.lock()
    except (OSError, RuntimeError) as e:
        ap.exit(1, f"busytag-sim: {e}\n")
    stop = threading.Event()
    threading.Thread(target=proto.run, args=(stop,), daemon=True, name="serial").start()
    threading.Thread(target=device.run_led_thread, args=(stop,), daemon=True, name="leds").start()

    try:
        if args.headless:
            stop.wait()
            return 0
        from .gui import run
        return run(device, args.port, args.minimal)
    except KeyboardInterrupt:
        return 0
    finally:
        stop.set()


if __name__ == "__main__":
    raise SystemExit(main())
